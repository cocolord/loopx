"""Qualify Core ownership and launcher recovery on an isolated Windows runner."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from xml.etree import ElementTree
from zipfile import ZipFile


OWNER = "c045e12a71018da168e574558feda35664ceca9d"
PRIOR = "f9e3350467550b0400c367c04eb34925e065220a"
LAUNCHER = "1e1c424f936e05c02c716c85f8715c714726effb"
LAUNCHER_PARENT = "6248a6d50e8caf4089d40dd65907b95f95fbc7f7"
COMBINED_TREE = "924493a6a5c3fde71b34194207f2e4fa70f10141"
VERSION = "2.4.1"
WORKSPACE = "loopx-workspace"
COMPANIONS = (
    WORKSPACE,
    "loopx-capability-agent-turn-recall",
    "loopx-capability-benchmark-toolkit",
    "loopx-capability-issue-fix",
    "loopx-capability-pull-request-review",
    "loopx-capability-research",
)


def call(*args, cwd=None, env=None, expected=0, timeout=120):
    commands = [str(arg) for arg in args]
    result = subprocess.run(commands, cwd=cwd, env=env, capture_output=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
    if expected is not None:
        assert result.returncode == expected, (
            Path(commands[0]).name, result.returncode, expected, result.stdout[-3200:], result.stderr[-2600:],
        )
    return result.stdout


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build_wheel(source: Path, work: Path, distribution: str, output: Path) -> Path:
    workspace = work / distribution
    call(sys.executable, source / "packages/loopx-core/prepare.py", "--distribution",
         distribution, "--output", workspace, cwd=source)
    call("uv", "build", "--wheel", "--out-dir", output, workspace, cwd=source, timeout=220)
    wheel, = output.glob(distribution.replace("-", "_") + "-*.whl")
    return wheel


def wheel_differences(before: Path, after: Path) -> set[str]:
    with ZipFile(before) as old, ZipFile(after) as new:
        assert set(old.namelist()) == set(new.namelist())
        return {name for name in old.namelist() if old.read(name) != new.read(name)}


def native_tests(source: Path, env_python: Path, name: str, paths: list[str], root: Path) -> dict:
    result = root / f"{name}.xml"
    command = [
        env_python, "-m", "pytest", "-q", "--loopx-min-free-tmp-mib=0", f"--junitxml={result}", *paths,
    ]
    print(call(*command, cwd=source, timeout=180).strip(), flush=True)
    suites = ElementTree.parse(result).getroot().findall("testsuite")
    totals = {key: sum(int(suite.attrib[key]) for suite in suites)
              for key in ("tests", "failures", "errors", "skipped")}
    assert totals["tests"] and not (totals["failures"] or totals["errors"] or totals["skipped"]), totals
    return totals


def qualify(root: Path, shared: Path, prior: Path, owner: Path, combined: Path, evidence: dict) -> None:
    case = root / "installation"
    case.mkdir()
    temporary = case / "temp"
    temporary.mkdir()
    venv = case / "venv"
    env = {key: value for key, value in os.environ.items() if key not in (
        "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "LOOPX_REGISTRY", "LOOPX_RUNTIME_ROOT",
    )}
    env.update(TEMP=str(temporary), TMP=str(temporary), TMPDIR=str(temporary), LOOPX_USAGE_PING="0")
    assert shutil.which("loopx", path=env["PATH"]) is None
    assert shutil.which("node", path=env["PATH"]) is not None
    call(sys.executable, "-I", "-m", "venv", venv, cwd=case, env=env)
    python = venv / "Scripts" / "python.exe"
    launcher = venv / "Scripts" / "loopx.exe"
    registry = case / "registry.json"
    runtime = case / "runtime"
    runtime.mkdir()
    registry_bytes = json.dumps({"schema_version": "0.1", "common_runtime_root": str(runtime), "goals": []}).encode()
    registry.write_bytes(registry_bytes)
    module = [python, "-I", "-m", "loopx.entrypoint"]
    console = [launcher]

    def pip(*args):
        return call(python, "-I", "-m", "pip", "--disable-pip-version-check", *args, cwd=case, env=env)

    def doctor(route, *, expected=0, deep=True):
        arguments = ["--registry", registry, "--runtime-root", runtime, "--format", "json", "doctor"]
        if deep:
            arguments += ["--installation-only", "--deep"]
        answer = json.loads(call(*route, *arguments, cwd=case, env=env, expected=expected if deep else None))
        if deep:
            assert answer["ok"] == (expected == 0)
        return answer

    def set_core(wheel):
        pip("install", "--no-index", "--no-deps", "--force-reinstall", str(wheel))
        code = (
            "import hashlib,json,pathlib,loopx; root=pathlib.Path(loopx.__file__).parent; "
            "print(json.dumps({name:hashlib.sha256((root/name).read_bytes()).hexdigest() "
            "for name in ('doctor.py','release_candidate.py')}))"
        )
        actual = json.loads(call(python, "-I", "-c", code, cwd=case, env=env))
        with ZipFile(wheel) as archive:
            assert all(value == hashlib.sha256(archive.read("loopx/" + name)).hexdigest()
                       for name, value in actual.items())

    def install(*names):
        return pip("install", "--no-index", "--only-binary=:all:", "--find-links", str(shared), *names)

    def healthy(route):
        note = doctor(route)
        assert note["release_candidate"]["ok"]
        assert {item["distribution"] for item in note["companion_distributions"]} == set(COMPANIONS)
        assert all(item["ready"] and item["version"] == VERSION for item in note["companion_distributions"])
        fingerprint = note["service_runtime_identity"]["package_fingerprint"]
        assert fingerprint.startswith("sha256:")
        return fingerprint

    def missing(route, name):
        response = doctor(route, expected=1)
        [row] = [row for row in response["companion_distributions"] if row["distribution"] == name]
        [check] = [check for check in response["checks"] if check["id"] == "companion_distributions_compatible"]
        assert row["reason"] == "not_installed" and not row["installed"] and not row["ready"]
        assert check["required"] and not check["ok"]
        assert f"{name}=={VERSION}" in response["fix"] and "uninstall" not in response["fix"]
        return {"distribution": name, "reason": row["reason"], "doctor_exit": 1}

    try:
        install(f"loopx=={VERSION}")
        pip("check")
        set_core(prior)
        healthy(module)
        pip("uninstall", "--yes", WORKSPACE)
        old_missing = doctor(module)
        assert all(row["distribution"] != WORKSPACE for row in old_missing["companion_distributions"])
        evidence["prior_missing_workspace"] = {"doctor_exit": 0, "workspace_reported": False}
        set_core(owner)
        evidence["owner_missing_workspace"] = missing(module, WORKSPACE)
        install(f"{WORKSPACE}=={VERSION}")
        pip("check")
        evidence["exact_owner_module_fingerprint"] = healthy(module)
        owner_console = doctor(console, expected=1)
        assert owner_console["path"]["loopx"] is None
        checks = {row["id"]: row["ok"] for row in owner_console["checks"]}
        assert not checks["command_available"] and not checks["command_package_same_distribution"], checks
        evidence["exact_owner_absolute_console"] = {"doctor_exit": 1, "command_identified": False}
        print("Verified the missing-companion and launcher controls on the original installed wheels.", flush=True)

        set_core(combined)
        fingerprint = healthy(console)
        assert healthy(module) == fingerprint
        evidence["combined_full_meta"] = {"fingerprint": fingerprint, "console_and_module": True}
        rows = evidence["combined_missing_and_restored"] = []
        for name in COMPANIONS:
            pip("uninstall", "--yes", name)
            row = missing(console, name)
            install(f"{name}=={VERSION}")
            pip("check")
            assert healthy(console) == fingerprint, name
            row["same_restored_fingerprint"] = True
            rows.append(row)
            print(f"{name} removal and restoration passed.", flush=True)

        pip("uninstall", "--yes", "loopx", *COMPANIONS)
        pip("check")
        bare = doctor(console)
        assert not bare.get("companion_distributions")
        assert Path(bare["path"]["loopx"]).resolve() == launcher.resolve()
        assert doctor(module)["release_candidate"]["ok"]
        ordinary = doctor(console, deep=False)
        assert "install --upgrade loopx-core" in ordinary["install_freshness"]["upgrade_command"]
        copy = case / "loopx.exe"
        shutil.copyfile(launcher, copy)
        bad = doctor([copy], expected=1)["release_candidate"]["distribution_command"]
        assert not bad["ok"] and Path(bad["command"]).resolve() == copy.resolve()
        assert launcher.resolve() in {Path(entry).resolve() for entry in bad["recorded_commands"]}
        evidence["bare_core"] = {"console_and_module": True, "copied_launcher_refused": True,
                                 "standalone_upgrade_guidance": True}
        install(f"{WORKSPACE}=={VERSION}")
        selected = doctor(console, deep=False)["install_freshness"]
        assert selected["upgrade_command"] is None and "rollback" in selected["upgrade_guidance"]
        evidence["selected_workspace_matched_upgrade_guidance"] = True
        assert registry.read_bytes() == registry_bytes
        evidence["registry_bytes_unchanged"] = True
    finally:
        if launcher.is_file():
            call(python, "-I", "-c",
                 "from loopx.control_plane.effect_runtime import restart_effect_runtime; restart_effect_runtime(wait_for_exit=True)",
                 cwd=case, env=env)


def main():
    assert sys.platform == "win32" and platform.machine().upper() == "AMD64"
    source = Path("product").resolve()
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    root = Path(tempfile.mkdtemp(prefix="m3-", dir=runner_temp))
    receipt = runner_temp / "m3-windows-receipt.json"
    evidence = {
        "status": "started",
        "harness": call("git", "rev-parse", "HEAD").strip(),
        "source": {"prior": PRIOR, "owner": OWNER, "launcher": LAUNCHER, "combined_tree": COMBINED_TREE},
        "platform": {"system": platform.system(), "machine": platform.machine(), "python": platform.python_version(),
                     "node": call("node", "--version").strip()},
    }
    try:
        assert call("git", "rev-parse", "HEAD", cwd=source).strip() == OWNER
        assert call("git", "rev-parse", "HEAD^", cwd=source).strip() == PRIOR
        print("Prepare the exact owner source and native PowerShell tests.", flush=True)
        call("uv", "sync", "--extra", "test", "--python", sys.executable, cwd=source, timeout=300)
        env_python = source / ".venv" / "Scripts" / "python.exe"
        platform_test = "tests/test_python_install_owner_platform.py"
        evidence["exact_owner_powershell"] = native_tests(source, env_python, "owner-native", [
            platform_test + "::test_windows_interpreter_arguments_round_trip_through_powershell",
            platform_test + "::test_windows_interpreter_line_runs_a_real_executable",
        ], root)
        assert evidence["exact_owner_powershell"]["tests"] == 3
        call(env_python, "scripts/chat_bundle.py", "build", "--install", cwd=source, timeout=280)
        call(env_python, "scripts/chat_bundle.py", "verify", "--source", cwd=source)
        print("Built and verified the Chat bundle.", flush=True)
        shared = root / "wheels"
        for distribution in ("loopx", "loopx-core", *COMPANIONS):
            build_wheel(source, root / "stage-owner", distribution, shared)
        owner, = shared.glob("loopx_core-*.whl")
        call(sys.executable, "-I", "-m", "pip", "download", "--disable-pip-version-check",
             "--only-binary=:all:", "--dest", shared, "packaging==26.4", "tzdata==2026.6")
        print("Built eight same-version wheels from the exact owner head.", flush=True)

        comparison = root / "prior"
        call("git", "worktree", "add", "--detach", "--no-checkout", comparison, PRIOR, cwd=source)
        try:
            call("git", "sparse-checkout", "set", "--cone", "loopx", "packages/loopx-core", "skills", cwd=comparison)
            call("git", "checkout", "--detach", PRIOR, cwd=comparison)
            prior = build_wheel(comparison, root / "stage-prior", "loopx-core", root / "prior-wheel")
        finally:
            call("git", "worktree", "remove", comparison, cwd=source)
        for commit in (LAUNCHER, LAUNCHER_PARENT):
            call("git", "fetch", "--no-tags", "--depth=1", "https://github.com/loopx-project/loopx.git", commit, cwd=source)
        patch = root / "launcher.patch"
        with patch.open("wb") as output:
            subprocess.run(["git", "diff", "--binary", LAUNCHER_PARENT, LAUNCHER], cwd=source, stdout=output, check=True)
        call("git", "apply", "--index", patch, cwd=source)
        assert call("git", "write-tree", cwd=source).strip() == COMBINED_TREE
        evidence["combined_launcher_tests"] = native_tests(source, env_python, "combined-shim", [
            "tests/test_doctor_install_freshness.py::test_windows_console_script_uses_the_original_executable_path",
        ], root)
        combined = build_wheel(source, root / "stage-combined", "loopx-core", root / "combined-wheel")
        changes = wheel_differences(owner, combined)
        assert changes == {"loopx/doctor.py", f"loopx_core-{VERSION}.dist-info/RECORD"}, changes
        evidence["combined_core_changed_members"] = sorted(changes)
        evidence["sha256"] = {
            "prior_core": digest(prior), "exact_core": digest(owner), "combined_core": digest(combined),
            "shared_wheelhouse": {wheel.name: digest(wheel) for wheel in sorted(shared.glob("*.whl")) if wheel != owner},
        }
        qualify(root, shared, prior, owner, combined, evidence)
        evidence["status"] = "passed"
    except Exception as error:
        evidence["status"] = "failed"
        evidence["failure_kind"] = type(error).__name__
        raise
    finally:
        receipt.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
