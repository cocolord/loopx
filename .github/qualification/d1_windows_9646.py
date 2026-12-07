"""Validate the exact split-ownership PR with the Windows Node.js 24 floor."""

from contextlib import contextmanager
from hashlib import file_digest
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
from zipfile import ZipFile


HEAD = "2c884adcaf3b6edcbd14bc1dd479e435a19f9b50"
VERSION = "2.4.2"
FLOOR = "24.21.0"
OLDER = "24.20.0"
EXECUTABLE_SHA = {
    FLOOR: "ba4e6d110e8c1592a1ecd390f6b05f3da124b13871a5be62b341a07a853c6c32",
    OLDER: "5c976096e04e5c2c1f091938926234cc9fbebfe9787ddd149351b3b0ecc707b5",
}
OLDER_ARCHIVE_SHA = "6cac9ffbca8f6a47091e4b5c772e0606049c3871cb67d900c0cedde630e545ba"
DISTRIBUTIONS = (
    "loopx-core", "loopx-workspace", "loopx-capability-agent-turn-recall",
    "loopx-capability-benchmark-toolkit", "loopx-capability-issue-fix",
    "loopx-capability-pull-request-review", "loopx-capability-research", "loopx",
)
CANDIDATE = (Path.cwd() / "candidate").resolve(strict=True)
ROOT = Path(os.environ["RUNNER_TEMP"]).resolve()
OUTPUT = ROOT / "d1-win24-9646-receipt.json"


def digest(file):
    with file.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def run(args, *, cwd=ROOT, env=None, expected=0, timeout=150):
    command = [str(value) for value in args]
    result = subprocess.run(command, cwd=cwd, env=env, text=True, encoding="utf-8",
                            errors="replace", capture_output=True, timeout=timeout)
    if result.returncode != expected:
        tail = (result.stdout[-700:] + "\n" + result.stderr[-850:]).replace(str(ROOT), "<runner-temp>")
        tail = tail.replace(str(CANDIDATE), "<exact-pr-checkout>")
        raise RuntimeError(f"{Path(command[0]).name} expected {expected}, got {result.returncode}\n{tail}")
    return result.stdout


def prepare_nodes(scope):
    supported = Path(shutil.which("node.exe") or "").resolve(strict=True)
    assert supported.is_file() and digest(supported) == EXECUTABLE_SHA[FLOOR]
    assert run([supported, "--version"]).strip() == f"v{FLOOR}"
    older_bin = scope / "older-node"
    older_bin.mkdir()
    older = older_bin / "node.exe"
    archive = scope / f"node-v{OLDER}-win-x64.zip"
    with urlopen(f"https://nodejs.org/dist/v{OLDER}/{archive.name}", timeout=60) as request:
        with archive.open("wb") as output:
            shutil.copyfileobj(request, output)
    assert digest(archive) == OLDER_ARCHIVE_SHA
    with ZipFile(archive) as package, package.open(f"node-v{OLDER}-win-x64/node.exe") as binary:
        with older.open("wb") as output:
            shutil.copyfileobj(binary, output)
    archive.unlink()
    assert digest(older) == EXECUTABLE_SHA[OLDER]
    assert run([older, "--version"]).strip() == f"v{OLDER}"
    return supported, older


def build_wheels(scope):
    wheels = scope / "wheels"
    wheels.mkdir()
    dependency_wheels = scope / "dependencies"
    dependency_wheels.mkdir()
    run([sys.executable, "-m", "pip", "download", "--disable-pip-version-check", "--no-deps",
         "--only-binary=:all:", "--dest", dependency_wheels, "packaging==26.4", "tzdata==2026.6"])
    run([sys.executable, "scripts/chat_bundle.py", "build", "--install"], cwd=CANDIDATE, timeout=360)
    for distribution in DISTRIBUTIONS:
        with tempfile.TemporaryDirectory(prefix="stage-", dir=scope) as stage:
            run([sys.executable, "packages/loopx-core/prepare.py", "--distribution", distribution,
                 "--output", stage], cwd=CANDIDATE)
            run(["uv", "build", "--wheel", "--python", sys.executable, stage, "--out-dir", wheels],
                cwd=CANDIDATE, timeout=300)
    built = sorted(wheels.glob("*.whl"))
    assert len(built) == 8 and all(f"-{VERSION}-" in wheel.name for wheel in built)
    with ZipFile(next(wheels.glob("loopx_core-*.whl"))) as archive:
        for member in ("loopx/doctor.py", "loopx/python_install_owner.py", "loopx/release_candidate.py"):
            assert archive.read(member) == (CANDIDATE / member).read_bytes()
    return wheels, dependency_wheels, {wheel.name: digest(wheel) for wheel in built}


def pip_install(python, wheels, dependencies, *requirements, cwd=ROOT, env=None):
    run([python, "-I", "-m", "pip", "install", "--disable-pip-version-check", "--no-cache-dir",
         "--no-index", "--only-binary=:all:", "--find-links", wheels, "--find-links", dependencies,
         *requirements], cwd=cwd, env=env)


def provision(scope, label, package, wheels, dependencies):
    venv = scope / label
    run([sys.executable, "-m", "venv", venv])
    python = venv / "Scripts" / "python.exe"
    pip_install(python, wheels, dependencies, f"{package}=={VERSION}")
    run([python, "-I", "-m", "pip", "check"])
    return python


@contextmanager
def session(scope, label, candidate, *, explicit=None):
    from loopx.canary.runner import _remove_fixture_root

    home = scope / label
    home.mkdir()
    runtime = home / "tmp"
    runtime.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.startswith("LOOPX_")}
    for key in ("NODE_OPTIONS", "NODE_PATH", "VIRTUAL_ENV", "PYTHONPATH"):
        env.pop(key, None)
    system = Path(env["SYSTEMROOT"]) / "System32"
    paths = (candidate, system) if candidate else (system,)
    env.update({
        "HOME": str(home), "USERPROFILE": str(home), "CODEX_HOME": str(home / ".codex"),
        "APPDATA": str(home / "roaming"), "LOCALAPPDATA": str(home / "local"),
        "TMPDIR": str(runtime), "TEMP": str(runtime), "TMP": str(runtime),
        "PATH": os.pathsep.join(map(str, paths)), "LOOPX_EFFECT_RUNTIME_TRANSPORT": "tcp",
        "LOOPX_USAGE_PING": "0",
    })
    if explicit is not None:
        env["LOOPX_NODE_BIN"] = str(explicit)
    try:
        yield home, env
    finally:
        _remove_fixture_root(runtime)


def console(python, parts, home, env, expected=0):
    return run([python.with_name("loopx.exe"), *parts], cwd=home, env=env, expected=expected, timeout=110)


def doctor(python, home, env, expected=0, deep=False):
    args = ["--format", "json", "doctor", "--installation-only"]
    if deep:
        args.append("--deep")
    return json.loads(console(python, args, home, env, expected))


def healthy(packet, companions):
    assert packet["ok"] and len(packet["checks"]) == 8 and all(c["ok"] for c in packet["checks"])
    runtime = packet["typescript_control_plane"]
    assert runtime["minimum_node_version"] == FLOOR and runtime["detected_node_version"] == FLOOR
    assert runtime["semantic_probe"] == "passed"
    assert runtime["runtime_identity"]["node_version"].removeprefix("v") == FLOOR
    assert runtime["runtime_identity"]["sqlite_authority_qualified"]
    rows = packet.get("companion_distributions", [])
    assert len(rows) == companions and all(row["installed"] and row["ready"] for row in rows)
    return packet["service_runtime_identity"]["package_fingerprint"]


def unsupported(scope, core, supported, older):
    cases = (
        ("no_node", None, None, "missing", None),
        ("missing_explicit", supported.parent, scope / "missing-node.exe", "missing", None),
        ("below_floor_explicit", supported.parent, older, "unsupported", OLDER),
    )
    findings = {}
    for label, path, explicit, status, version in cases:
        with session(scope, label, path, explicit=explicit) as (home, env):
            packet = doctor(core, home, env, expected=1)
            runtime = packet["typescript_control_plane"]
            assert not packet["ok"] and not runtime["ready"] and runtime["status"] == status
            assert runtime["detected_node_version"] == version
            assert runtime["runtime_lifecycle"]["diagnostic_code"] == "node_unavailable"
            assert runtime["runtime_lifecycle"]["locator_state"] == "missing"
            read_only = label == "no_node"
            if read_only:
                assert "start-goal" in console(core, ["--help"], home, env)
                for existing_registry in (False, True):
                    args = ["--format", "json"]
                    if existing_registry:
                        present = home / "registry.json"
                        present.write_text('{"schema_version":1,"goals":[]}', encoding="utf-8")
                        args.extend(["--registry", present])
                    report = json.loads(console(core, [*args, "status"], home, env))
                    assert report["ok"] and report["goal_count"] == 0
                    assert report["diagnostic_code"] == "node_unavailable"
            project = home / "project"
            project.mkdir()
            registry = project / ".loopx" / "registry.json"
            connect = json.loads(console(core, ["--format", "json", "--registry", registry, "connect",
                                                 "--project", project, "--goal-id", "d1-win24-check",
                                                 "--no-global-sync"], home, env, expected=1))
            assert connect["diagnostic_code"] == "node_unavailable" and not registry.exists()
            findings[label] = {"status": status, "diagnostic": "node_unavailable",
                               "detected_node": version, "read_only_checked": read_only,
                               "connect_refused_before_registry_write": True}
    return findings


def qualified(scope, core, meta, supported, older, wheels, dependencies, findings):
    private = core.with_name("node.exe")
    assert not private.exists()
    cases = (
        ("explicit_over_below_floor_path", older.parent, supported, core, 0),
        ("external_path", supported.parent, None, core, 0),
        ("private_python_scripts", None, None, core, 0),
        ("matched_meta_explicit", None, supported, meta, 6),
    )
    for label, path, explicit, python, count in cases:
        with session(scope, label, path, explicit=explicit) as (home, env):
            if label == "private_python_scripts":
                shutil.copy2(supported, private)
            original = healthy(doctor(python, home, env, deep=True), count)
            details = {"deep_doctor_checks": 8, "node": FLOOR,
                       "ready_companions": count, "fingerprint": original}
            if python == meta:
                run([meta, "-I", "-m", "pip", "uninstall", "--yes", "loopx-workspace"], cwd=home, env=env)
                missing = doctor(meta, home, env, expected=1, deep=True)
                row, = [r for r in missing["companion_distributions"] if r["distribution"] == "loopx-workspace"]
                assert not row["installed"] and "not_installed" in row["reasons"]
                pip_install(meta, wheels, dependencies, f"loopx-workspace=={VERSION}", cwd=home, env=env)
                site = Path(run([meta, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                cwd=home, env=env).strip())
                assert site.is_relative_to(meta.parent.parent)
                metadata, = site.glob("loopx_capability_issue_fix-*.dist-info/METADATA")
                original_bytes = metadata.read_bytes()
                try:
                    metadata.write_bytes(original_bytes + b"\n\xff\n")
                    damaged = doctor(meta, home, env, expected=1, deep=True)
                    row, = [r for r in damaged["companion_distributions"]
                             if r["distribution"] == "loopx-capability-issue-fix"]
                    assert row["installed"] and not row["ready"] and "invalid_companion_metadata" in row["reasons"]
                finally:
                    metadata.write_bytes(original_bytes)
                run([meta, "-I", "-m", "pip", "check"], cwd=home, env=env)
                assert healthy(doctor(meta, home, env, deep=True), count) == original
                details.update(missing_workspace=True, corrupt_issue_fix_metadata=True, restored_fingerprint=True)
        # The Windows executable can be unlinked after the fixture retires its runtime.
        if label == "private_python_scripts":
            private.unlink()
        findings[label] = details


def main():
    assert sys.platform == "win32" and platform.machine().lower() == "amd64"
    assert run(["git", "-C", CANDIDATE, "rev-parse", "HEAD"]).strip() == HEAD
    sys.path.insert(0, str(CANDIDATE))
    receipt = {
        "head": HEAD, "harness_head": os.environ["GITHUB_SHA"], "status": "failed",
        "platform": {"system": platform.system(), "machine": platform.machine(), "python": platform.python_version()},
        "node": {"floor": FLOOR, "older": OLDER, "executables": EXECUTABLE_SHA, "older_archive": OLDER_ARCHIVE_SHA},
        "stage": "verify_node_archives",
    }
    try:
        with tempfile.TemporaryDirectory(prefix="lx-win24-", dir=ROOT) as temporary:
            scope = Path(temporary)
            supported, older = prepare_nodes(scope)
            receipt["node"]["executable_sizes_bytes"] = {FLOOR: supported.stat().st_size, OLDER: older.stat().st_size}
            receipt["stage"] = "build_wheels"
            wheels, dependencies, hashes = build_wheels(scope)
            receipt["wheel_sha256"] = hashes
            receipt["wheel_sizes_bytes"] = {wheel.name: wheel.stat().st_size for wheel in wheels.glob("*.whl")}
            receipt["stage"] = "offline_install"
            core = provision(scope, "bare-core", "loopx-core", wheels, dependencies)
            meta = provision(scope, "matched-meta", "loopx", wheels, dependencies)
            receipt["pip_check"] = {"core": True, "meta": True}
            receipt["stage"] = "node_refusal"
            receipt["negative_cases"] = unsupported(scope, core, supported, older)
            receipt["stage"] = "node_and_companion_recovery"
            receipt["positive_cases"] = {}
            qualified(scope, core, meta, supported, older, wheels, dependencies, receipt["positive_cases"])
            receipt["stage"] = "complete"
            receipt["status"] = "passed"
    finally:
        OUTPUT.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
