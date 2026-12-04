"""Qualify the installed Windows pip owner in disposable environments."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zipfile import ZipFile


SOURCE = "ba5f59cc41b0bba7c7ba4ee61ad321fe561189e6"
OFFICIAL_VERSION = "2.4.1"
OFFICIAL_SHA256 = "69f855512a01a79504e3ad14f7bcf0652135ba4782124f02bd4673888b12e007"
SPLIT_VERSION = "99.0.0rc1"
GOAL = "windows-upgrade-fixture"


def run(*args, cwd, env=None, expected=0, timeout=150):
    argv = [str(arg) for arg in args]
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if expected is not None:
        assert result.returncode == expected, (
            Path(argv[0]).name, result.returncode, expected, result.stdout[-2000:], result.stderr[-2200:],
        )
    return result


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def wheel_fixture(wheelhouse, name, version, *, requires=None, files=None):
    normalized = name.replace("-", "_")
    info = f"{normalized}-{version}.dist-info"
    entries = dict(files or {})
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    if requires:
        metadata += f"Requires-Dist: {requires}\n"
    entries[f"{info}/METADATA"] = metadata
    entries[f"{info}/WHEEL"] = "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    rows = "\n".join(f"{path},," for path in (*entries, f"{info}/RECORD"))
    entries[f"{info}/RECORD"] = rows + "\n"
    wheel = wheelhouse / f"{normalized}-{version}-py3-none-any.whl"
    with ZipFile(wheel, "w") as archive:
        for path, data in entries.items():
            archive.writestr(path, data)
    return wheel


def create_environment(case, wheel, support, index):
    case.mkdir()
    temp = case / "temp"
    temp.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("PIP_") and
           key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "LOOPX_REGISTRY", "LOOPX_RELEASE_ROOT", "LOOPX_RUNTIME_ROOT"}}
    env.update(PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1", PIP_FIND_LINKS=index.as_uri(), PIP_PRE="1",
               PIP_DISABLE_PIP_VERSION_CHECK="1", LOOPX_USAGE_PING="0", TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp),
               LOOPX_UPDATE_STATE_DIR=str(case / "update-operations"))
    venv = case / "installed"
    run(sys.executable, "-I", "-m", "venv", venv, cwd=case, env=env)
    python = venv / "Scripts" / "python.exe"
    launcher = venv / "Scripts" / "loopx.exe"
    env["PATH"] = str(python.parent) + os.pathsep + env["PATH"]
    run(python, "-I", "-m", "pip", "install", "--no-deps", *support, wheel, cwd=case, env=env)
    assert launcher.is_file()
    return python, launcher, env


def pip_command(python):
    return [python, "-I", "-m", "pip", "install", "--upgrade"]


def inventory(python, case, env):
    code = '''
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, distribution
import json
out = {}
for name in ('loopx', 'loopx-core'):
    try:
        metadata = distribution(name)
    except PackageNotFoundError:
        continue
    files = {}
    missing = []
    for row in metadata.files:
        if row.suffix == '.pyc':
            continue
        path = metadata.locate_file(row)
        if path.is_file():
            files[row.as_posix()] = sha256(path.read_bytes()).hexdigest()
        else:
            missing.append(row.as_posix())
    out[name] = {'version': metadata.version, 'files': files, 'missing': sorted(missing)}
print(json.dumps(out, sort_keys=True))
'''
    return json.loads(run(python, "-I", "-c", code, cwd=case, env=env).stdout)


def sqlite_state(runtime):
    [path] = list((runtime / "authority" / "sqlite-v0").glob("*.sqlite"))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as database:
        assert database.execute("PRAGMA quick_check").fetchone() == ("ok",)
        return sha256("\n".join(database.iterdump()).encode()).hexdigest()


def seed_goal(python, case, env):
    project = case / "project"
    project.mkdir()
    runtime = case / "runtime"
    registry = project / ".loopx" / "registry.json"
    prefix = ["--registry", registry, "--runtime-root", runtime, "--format", "json"]
    module = [python, "-I", "-m", "loopx.entrypoint", *prefix]
    connection = json.loads(run(*module, "connect", "--project", project, "--goal-id", GOAL,
                                "--objective", "Retain the original local task during update validation.",
                                "--no-global-sync", cwd=case, env=env).stdout)
    assert connection["storage_selection"]["provider"] == "sqlite"
    added = json.loads(run(*module, "todo", "add", "--goal-id", GOAL, "--role", "agent",
                           "--text", "Verify the original fixture outcome.", "--task-class", "advancement_task",
                           "--action-kind", "validate", "--operation-id", "retain-during-pip-update",
                           cwd=case, env=env).stdout)
    return prefix, registry, runtime, added["todo_id"]


def todo_state(route, prefix, todo_id, case, env):
    answer = json.loads(run(*route, *prefix, "todo", "list", "--goal-id", GOAL, "--todo-id", todo_id,
                            cwd=case, env=env).stdout)
    todo = answer["todo"]
    return {key: todo[key] for key in ("todo_id", "status", "text")}


def retire(python, case, env):
    run(python, "-I", "-c", "from loopx.control_plane.effect_runtime import restart_effect_runtime; "
        "restart_effect_runtime(wait_for_exit=True)", cwd=case, env=env)


def split_selected(python, case, env):
    response = run(*pip_command(python), "--dry-run", "--report", "-", "--quiet", "loopx", cwd=case, env=env)
    planned = {row["metadata"]["name"]: row["metadata"]["version"] for row in json.loads(response.stdout)["install"]}
    assert planned == {"loopx": SPLIT_VERSION, "loopx-core": SPLIT_VERSION}, planned


def guarded_case(root, wheel, support, index, evidence):
    case = root / "guarded"
    python, launcher, env = create_environment(case, wheel, support, index)
    module = [python, "-I", "-m", "loopx.entrypoint"]
    prefix, registry, runtime, todo_id = seed_goal(python, case, env)
    before_todo = todo_state(module, prefix, todo_id, case, env)
    before_registry, before_authority = digest(registry), sqlite_state(runtime)
    before = inventory(python, case, env)
    assert "loopx-core" not in before and not before["loopx"]["missing"]
    split_selected(python, case, env)
    resolver = """
import json, sys
from loopx.cli_commands.update_source import pin_pip_update_target
try:
    pin_pip_update_target(json.loads(sys.argv[1]), installed_version='2.4.1', timeout_seconds=60)
except ValueError as error:
    print(json.dumps({'refused': True, 'split': 'split layout' in str(error)}))
else:
    print(json.dumps({'refused': False, 'split': False}))
"""
    command = json.dumps([str(part) for part in (*pip_command(python), "loopx")])
    evidence["direct_target_resolution"] = json.loads(run(python, "-I", "-c", resolver, command,
                                                         cwd=case, env=env).stdout)
    observations = []
    evidence["guarded_installation"] = observations
    try:
        for name, route in (("installed_console", [launcher]), ("module", module)):
            operations = case / f"operations-{name}"
            result_env = {**env, "LOOPX_UPDATE_STATE_DIR": str(operations)}
            result = run(*route, *prefix, "update", "apply", cwd=case, env=result_env, expected=1)
            answer = json.loads(result.stdout)
            diagnostic = str(answer.get("error", "")).replace(str(case), "<case>").replace(case.as_posix(), "<case>")
            observation = {"entrypoint": name, "exit": result.returncode, "diagnostic": diagnostic[:350],
                           "driver": answer.get("install_lifecycle", {}).get("execution_driver"),
                           "operation_result_present": any(operations.glob("*/result.json"))}
            observations.append(observation)
            assert answer["ok"] is False and answer["changes_applied"] is False and answer["execution"] is None
            assert answer["plan"]["mutates_release_install"] is False
            assert observation["driver"] == "python_pip"
            if name == "installed_console":
                assert "running Windows console launcher" in answer["error"], observation
                action = answer["next_action"]
                assert action["kind"] == "use_installation_owner" and not observation["operation_result_present"]
                retry = action["command"]
                assert retry.startswith("& ") and str(python) in retry and "loopx.entrypoint" in retry
                assert answer["commands"]["apply"] == retry
                observation["owning_python_retry"] = True
            else:
                assert "split layout" in answer["error"] and "separate environment" in answer["error"], observation
                assert answer["next_action"]["kind"] == "review_update_target"
                [state] = operations.glob("*/result.json")
                persisted = json.loads(state.read_bytes())
                assert persisted["error"] == answer["error"] and persisted["changes_applied"] is False
                observation["terminal_receipt"] = True
            assert inventory(python, case, env) == before
            assert digest(registry) == before_registry and sqlite_state(runtime) == before_authority
            assert todo_state(route, prefix, todo_id, case, env) == before_todo
            assert f"loopx {OFFICIAL_VERSION}" in run(launcher, "--version", cwd=case, env=env).stdout
            observation.update(name_and_version_resolved=True, execution_started=False,
                               unchanged_record_entries=len(before["loopx"]["files"]), same_original_todo=True)
    finally:
        retire(python, case, env)
    return observations


def released_control(root, official, support, index):
    case = root / "released"
    python, launcher, env = create_environment(case, official, support, index)
    module = [python, "-I", "-m", "loopx.entrypoint"]
    prefix, registry, runtime, todo_id = seed_goal(python, case, env)
    before_todo = todo_state(module, prefix, todo_id, case, env)
    before_registry, before_authority = digest(registry), sqlite_state(runtime)
    before = inventory(python, case, env)
    assert before["loopx"]["version"] == OFFICIAL_VERSION and not before["loopx"]["missing"]
    split_selected(python, case, env)
    retire(python, case, env)
    result = run(*module, *prefix, "update", "apply", cwd=case, env=env, expected=None)
    answer = json.loads(result.stdout)
    assert isinstance(answer.get("execution"), dict) and answer["execution"]["install_returncode"] is not None
    after = inventory(python, case, env)
    assert digest(registry) == before_registry and sqlite_state(runtime) == before_authority
    launcher_available = launcher.is_file()
    rollback = root / "released-recovery"
    recovered_python, recovered_cli, recovered_env = create_environment(rollback, official, support, index)
    try:
        assert todo_state([recovered_cli], prefix, todo_id, rollback, recovered_env) == before_todo
    finally:
        retire(recovered_python, rollback, recovered_env)
    return {"update_exit": result.returncode, "pip_install_attempted": True,
            "pip_install_exit": answer["execution"]["install_returncode"],
            "loopx_version_after": after.get("loopx", {}).get("version"),
            "core_version_after": after.get("loopx-core", {}).get("version"),
            "core_files_missing": len(after.get("loopx-core", {}).get("missing", [])),
            "launcher_present_after": launcher_available, "original_authority_intact": True,
            "separate_official_environment_reads_original_todo": True}


def pinned_monolith_control(root, candidate, support):
    index = root / "monolithic wheel index"
    index.mkdir()
    fixture_version = "99.0.1rc1"
    marker = "windows_update_fixture.py"
    target = wheel_fixture(index, "loopx", fixture_version, files={marker: "MARKER = 'original wheel'\n"})
    original = digest(target)
    accepted = root / "verified-wheel"
    python, _, env = create_environment(accepted, candidate, support, index)
    command = [str(part) for part in (*pip_command(python), "loopx")]
    code = ("import json,sys;from loopx.cli_commands.update_source import pin_pip_update_target;"
            "print(pin_pip_update_target(json.loads(sys.argv[1]),installed_version='2.4.1',timeout_seconds=60))")
    requirement = run(python, "-I", "-c", code, json.dumps(command), cwd=accepted, env=env).stdout.strip()
    url = requirement.removeprefix("loopx @ ")
    assert requirement.startswith("loopx @ ") and urlsplit(url).scheme == "file"
    assert "%20" in url and urlsplit(url).fragment == f"sha256={original}"
    run(*pip_command(python), requirement, cwd=accepted, env=env)
    assert inventory(python, accepted, env)["loopx"]["version"] == fixture_version

    rejected = root / "replaced-wheel"
    rejected_python, rejected_launcher, rejected_env = create_environment(rejected, candidate, support, index)
    before = inventory(rejected_python, rejected, rejected_env)
    wheel_fixture(index, "loopx", fixture_version, files={marker: "MARKER = 'replaced wheel'\n"})
    assert digest(target) != original
    refusal = run(*pip_command(rejected_python), requirement, cwd=rejected, env=rejected_env, expected=1)
    assert "hash" in (refusal.stdout + refusal.stderr).lower()
    assert inventory(rejected_python, rejected, rejected_env) == before and rejected_launcher.is_file()
    return {"verified_local_file_url_with_spaces": True, "verified_wheel_installed": True,
            "replaced_same_version_refused": True, "original_installation_unchanged": True}


def selected_tests(product, root):
    run("uv", "sync", "--extra", "test", "--python", sys.executable, cwd=product, timeout=300)
    xml = root / "source-tests.xml"
    python = product / ".venv" / "Scripts" / "python.exe"
    run(python, "-m", "pytest", "-q", "--loopx-min-free-tmp-mib=0", f"--junitxml={xml}",
        "tests/test_self_update_runtime_activation.py", "-k",
        "pip_apply_refuses_split_target or pip_update_installs_the_verified_artifact", cwd=product, timeout=150)
    suites = ElementTree.parse(xml).getroot().findall("testsuite")
    totals = {name: sum(int(suite.attrib[name]) for suite in suites) for name in ("tests", "failures", "errors", "skipped")}
    assert totals == {"tests": 4, "failures": 0, "errors": 0, "skipped": 0}
    return totals


def main():
    assert sys.platform == "win32" and platform.machine().upper() == "AMD64"
    product = Path("product").resolve()
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    root = Path(tempfile.mkdtemp(prefix="m3-update-", dir=runner_temp))
    receipt = runner_temp / "m3-windows-pip-update.json"
    evidence = {"status": "started", "head": SOURCE,
                "harness": run("git", "rev-parse", "HEAD", cwd=Path.cwd()).stdout.strip(),
                "platform": {"machine": platform.machine(), "python": platform.python_version(),
                             "node": run("node", "--version", cwd=root).stdout.strip(), "pip": "25.1.1"}}
    try:
        assert run("git", "rev-parse", "HEAD", cwd=product).stdout.strip() == SOURCE
        evidence["source_tests"] = selected_tests(product, root)
        print("Passed the four native source guards.", flush=True)
        run(sys.executable, "scripts/chat_bundle.py", "build", "--install", cwd=product, timeout=300)
        run(sys.executable, "scripts/chat_bundle.py", "verify", "--source", cwd=product)
        run("uv", "build", "--wheel", "--out-dir", root / "candidate", cwd=product, timeout=220)
        [candidate] = (root / "candidate").glob("loopx-*.whl")
        released = root / "official"
        run(sys.executable, "-I", "-m", "pip", "download", "--isolated", "--only-binary=:all:", "--no-deps",
            "--index-url", "https://pypi.org/simple", "--dest", released, "loopx==2.4.1", "pip==25.1.1",
            "tzdata==2026.6", "packaging==26.4", cwd=root)
        [official] = released.glob("loopx-*.whl")
        assert digest(official) == OFFICIAL_SHA256
        support = sorted(path for path in released.glob("*.whl") if path != official)
        assert len(support) == 3
        evidence["wheel_sha256"] = {"released": digest(official), "exact_head": digest(candidate)}
        index = root / "split wheel index"
        index.mkdir()
        wheel_fixture(index, "loopx-core", SPLIT_VERSION, files={"loopx/entrypoint.py": "# Split ownership fixture.\n"})
        wheel_fixture(index, "loopx", SPLIT_VERSION, requires=f"loopx-core=={SPLIT_VERSION}")
        guarded_case(root, candidate, support, index, evidence)
        print("The guarded CLI retained its files and original Todo in both entry points.", flush=True)
        evidence["released_control"] = released_control(root, official, support, index)
        print("Read the released owner and the original Todo after isolated recovery.", flush=True)
        evidence["artifact_pin_controls"] = pinned_monolith_control(root, candidate, support)
        evidence["status"] = "passed"
    except Exception as error:
        evidence["status"] = "failed"
        evidence["failure_kind"] = type(error).__name__
        raise
    finally:
        receipt.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
