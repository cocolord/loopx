"""Verify release and candidate wheels without using a real Claude profile."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
from zipfile import ZipFile


COMPOSED = "e6a0ccb36b1a1a5d5017e0c1acb8425967cc9469"
COMPOSED_TREE = "856f3e39449ef56a7c92b11a65b0b0e151a00032"
REPAIRED = "0d5767bb4b5bd355169301b5c2b4a24b52a24adf"
REPAIRED_TREE = "b07d4600cca4a698be96c69ebd3a37396ce9f193"
STABLE_SHA256 = "69f855512a01a79504e3ad14f7bcf0652135ba4782124f02bd4673888b12e007"
EXPECTED_TOOLS = ["claim_task", "complete_task", "host_prompt", "list_todos", "review_task_vision", "should_run"]
HERE = Path(__file__).resolve().parent
ALIAS_PROBE = """
import importlib, json, warnings
from importlib.metadata import distribution
from pathlib import Path
import sys

import loopx
assert Path(loopx.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
records = {}
for host, exported in (("claude", "hooks"), ("kunluncode", "cli"), ("zcode", "bridge")):
    name = f"loopx.{host}_goal_mode"
    target = importlib.import_module(f"loopx.hosts.{host}.{exported}")
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always", DeprecationWarning)
        module = importlib.import_module(name)
        assert module is importlib.import_module(name)
        importlib.reload(module)
        assert getattr(module, exported) is target
    notices = [str(row.message) for row in seen if row.category is DeprecationWarning and name in str(row.message)]
    assert all(f"loopx.hosts.{host}" in notice for notice in notices)
    records[host] = len(notices)
script = next(row for row in distribution("loopx-core").entry_points if row.name == "loopx-kunluncode")
print(json.dumps({"notices": records, "launcher_target": script.value, "package_dir": str(Path(loopx.__file__).parent)}))
"""


def result(*argv, cwd=None, env=None, timeout=100):
    return subprocess.run(
        [str(value) for value in argv], cwd=cwd, env=env, capture_output=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


def call(*argv, cwd=None, env=None, timeout=100):
    process = result(*argv, cwd=cwd, env=env, timeout=timeout)
    assert process.returncode == 0, (Path(argv[0]).name, process.returncode, process.stdout[-2500:], process.stderr[-2200:])
    return process.stdout


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def build_core(source: Path, staging: Path, wheels: Path) -> Path:
    call(sys.executable, source / "packages/loopx-core/prepare.py", "--distribution", "loopx-core",
         "--output", staging, cwd=source, timeout=150)
    call("uv", "build", "--wheel", "--out-dir", wheels, staging, cwd=source, timeout=200)
    [wheel] = wheels.glob("loopx_core-*.whl")
    return wheel


def venv(root: Path, wheel: Path, dependencies: Path, *, mcp: bool, env: dict) -> Path:
    call(sys.executable, "-I", "-m", "venv", root, env=env)
    python = root / "Scripts" / "python.exe"
    call(python, "-I", "-m", "pip", "install", "--disable-pip-version-check", "--no-index",
         "--find-links", dependencies, wheel, *(["mcp==1.30.0"] if mcp else []), env=env, timeout=180)
    call(python, "-I", "-m", "pip", "check", env=env)
    return python


def compare_shims(python: Path, project: Path, env: dict, *, repaired: bool) -> dict:
    note = json.loads(call(python, "-I", "-c", ALIAS_PROBE, cwd=project, env=env))
    assert set(note["notices"]) == {"claude", "kunluncode", "zcode"}
    assert set(note["notices"].values()) == ({1} if repaired else {0}), note
    target = "loopx.hosts.kunluncode.cli:main" if repaired else "loopx.kunluncode_goal_mode.cli:main"
    assert note["launcher_target"] == target
    package = Path(note.pop("package_dir")).resolve()
    assert package.is_relative_to(python.parent.parent.resolve())
    for old, new in (
        ("claude_goal_mode/scripts/install.py", "hosts/claude/scripts/install.py"),
        ("claude_goal_mode/scripts/connect.py", "hosts/claude/scripts/connect.py"),
        ("kunluncode_goal_mode/cli.py", "hosts/kunluncode/cli.py"),
        ("zcode_goal_mode/bridge.py", "hosts/zcode/bridge.py"),
    ):
        old_help = call(python, "-I", package / old, "--help", cwd=project, env=env)
        new_help = call(python, "-I", package / new, "--help", cwd=project, env=env)
        assert old_help == new_help and old_help.casefold().lstrip().startswith("usage:"), old
    launcher = python.with_name("loopx-kunluncode.exe")
    before = call(launcher, "--help", cwd=project, env=env)
    shim = package / "kunluncode_goal_mode"
    retired = shim.with_name("retired-kunluncode-shim")
    shim.rename(retired)
    try:
        after = result(launcher, "--help", cwd=project, env=env)
        if repaired:
            assert after.returncode == 0 and after.stdout == before
        else:
            assert after.returncode != 0 and "loopx.kunluncode_goal_mode" in after.stderr
    finally:
        retired.rename(shim)
    note.update(direct_file_pairs=4, launcher_worked_before_retirement=True,
                launcher_worked_without_shim=after.returncode == 0)
    return note


def migration(python: Path, project: Path, registry: Path, home: Path, env: dict, *, preview=False) -> dict:
    cli = python.with_name("loopx.exe")
    response = json.loads(call(
        cli, "--registry", registry, "--runtime-root", home / "runtime", "--format", "json",
        "slash-commands", "--install", "--surface", "claude-code", "--claude-home", home / "claude",
        *(["--dry-run"] if preview else []), cwd=project, env=env,
    ))
    assert response["ok"] is True
    rows = [
        entry for entry in response["installed"]
        if entry.get("mechanism") == "claude_goal_mode_legacy_migration"
        and Path(entry.get("path", "")).name == ".mcp.json"
    ]
    [row] = rows
    return row


def inspect_mcp(client_python: Path, project: Path, environment: dict) -> dict:
    answer = json.loads(call(client_python, "-I", HERE / "mcp_probe.py", project, cwd=project, env=environment, timeout=80))
    assert answer == {"server": "loopx", "tools": EXPECTED_TOOLS}, answer
    return answer


def round_trip(published: Path, original: Path, candidate: Path, project: Path, home: Path, env: dict, evidence: dict):
    registry = project / ".loopx" / "registry.json"
    registry.parent.mkdir()
    registry.write_text(json.dumps({"schema_version": "0.1", "goals": []}), encoding="utf-8")
    original_registry = registry.read_bytes()
    installed_path = Path(call(published, "-I", "-c", "import loopx, pathlib; print(pathlib.Path(loopx.__file__).parent)",
                               cwd=project, env=env).strip())
    assert installed_path.resolve().is_relative_to(published.parent.parent.resolve())
    old_script = installed_path / "claude_goal_mode/mcp/loopx_mcp.py"
    assert old_script.is_file()
    config = project / ".mcp.json"
    settings = project / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text('{"permissions":{"deny":["Read(private.txt)"]}}\n', encoding="utf-8")
    saved_settings = settings.read_bytes()
    data = {"mcpServers": {
        "loopx": {"command": str(published), "args": ["-I", str(old_script)], "env": {"LOOPX_USAGE_PING": "0"}},
        "user-owned": {"command": "local-user-command", "args": ["keep-this-entry"]},
    }}
    config.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    saved = config.read_bytes()
    evidence["published"] = inspect_mcp(candidate, project, env)

    relocated = json.loads(saved)
    missing_python = project / "retired environment" / "Scripts" / "python.exe"
    relocated["mcpServers"]["loopx"]["command"] = str(missing_python)
    config.write_text(json.dumps(relocated, indent=2), encoding="utf-8")
    untouched = config.read_bytes()
    absent = migration(original, project, registry, home, env)
    assert absent["status"] == "skipped_mcp_dependency_missing" and config.read_bytes() == untouched, absent
    assert "mcp.server.fastmcp" in absent["reason"]
    evidence["missing_dependency_preserved_config"] = True

    preview = migration(candidate, project, registry, home, env, preview=True)
    assert preview["status"] == "would_write" and config.read_bytes() == untouched, preview
    changed = migration(candidate, project, registry, home, env)
    assert changed["status"] == "updated", changed
    migrated = json.loads(config.read_bytes())
    entry = migrated["mcpServers"]["loopx"]
    assert Path(entry["command"]).resolve() == candidate.resolve()
    assert entry["args"][0] == "-I" and len(entry["args"]) == 2, entry
    script = Path(entry["args"][1])
    assert script.parts[-4:] == ("hosts", "claude", "mcp", "loopx_mcp.py")
    assert script.resolve().is_relative_to(candidate.parent.parent.resolve()) and script.is_file()
    assert migrated["mcpServers"]["user-owned"] == data["mcpServers"]["user-owned"]
    assert entry["env"] == data["mcpServers"]["loopx"]["env"]
    evidence["switched_interpreter_preserved_flags"] = True
    evidence["candidate"] = inspect_mcp(candidate, project, env)

    invalid = json.loads(untouched)
    invalid["mcpServers"]["loopx"]["args"].insert(0, "-S")
    invalid["mcpServers"]["loopx"]["command"] = str(candidate)
    config.write_text(json.dumps(invalid, indent=2), encoding="utf-8")
    bytes_before = config.read_bytes()
    refusal = migration(candidate, project, registry, home, env)
    assert refusal["status"] == "manual_migration_required" and config.read_bytes() == bytes_before, refusal
    assert "preserved Python options" in refusal["reason"]
    evidence["invalid_flags_preserved_config"] = True

    config.write_bytes(saved)
    assert config.read_bytes() == saved and registry.read_bytes() == original_registry
    assert settings.read_bytes() == saved_settings
    evidence["rollback"] = inspect_mcp(candidate, project, env)
    evidence["other_configuration_preserved"] = True


def main():
    assert sys.platform == "win32" and platform.machine().upper() == "AMD64"
    source = Path.cwd().resolve()
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    root = Path(tempfile.mkdtemp(prefix="m2-host-", dir=runner_temp))
    receipt = runner_temp / "m2-native-host-receipt.json"
    evidence = {"status": "started", "harness": call("git", "rev-parse", "HEAD").strip(),
                "unrepaired_source": COMPOSED, "repaired_source": REPAIRED,
                "platform": {"system": platform.system(), "architecture": platform.machine(),
                             "python": platform.python_version(), "node": call("node", "--version").strip()}}
    try:
        assert call("git", "rev-parse", "HEAD^").strip() == REPAIRED
        assert call("git", "rev-parse", COMPOSED + "^{tree}").strip() == COMPOSED_TREE
        assert call("git", "rev-parse", REPAIRED + "^{tree}").strip() == REPAIRED_TREE
        overlay = call("git", "diff", "--name-only", REPAIRED, "HEAD").splitlines()
        assert overlay and all(
            name.startswith(".github/qualification/m2_native_host/") or
            name == ".github/workflows/m2-native-host-compatibility.yml" for name in overlay
        )
        baseline = root / "baseline"
        call("git", "worktree", "add", "--detach", baseline, COMPOSED, timeout=80)
        try:
            original_wheel = build_core(baseline, root / "stage-original", root / "original")
        finally:
            call("git", "worktree", "remove", baseline, timeout=80)
        repaired_wheel = build_core(source, root / "stage-repaired", root / "repaired")
        with ZipFile(original_wheel) as before, ZipFile(repaired_wheel) as after:
            assert set(before.namelist()) == set(after.namelist())
            changed = {name for name in before.namelist() if before.read(name) != after.read(name)}
        assert changed == {
            "loopx/claude_goal_mode/__init__.py", "loopx/kunluncode_goal_mode/__init__.py",
            "loopx/zcode_goal_mode/__init__.py", "loopx_core-2.4.1.dist-info/entry_points.txt",
            "loopx_core-2.4.1.dist-info/RECORD",
        }, sorted(changed)
        public = root / "public"
        call(sys.executable, "-I", "-m", "pip", "download", "--disable-pip-version-check",
             "--only-binary=:all:", "--dest", public, "loopx==2.4.1", "mcp==1.30.0", "tzdata==2026.6", timeout=180)
        [published_wheel] = public.glob("loopx-*.whl")
        assert sha256(published_wheel) == STABLE_SHA256
        evidence["sha256"] = {"original_core": sha256(original_wheel), "repaired_core": sha256(repaired_wheel),
                              "published": STABLE_SHA256}
        evidence["changed_wheel_members"] = sorted(changed)
        print("Built both Core candidates and verified the released control.", flush=True)

        home = root / "test home"
        home.mkdir()
        temp = root / "test temp"
        temp.mkdir()
        project = root / "project with spaces"
        project.mkdir()
        env = {key: value for key, value in os.environ.items() if key not in (
            "PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "LOOPX_REGISTRY", "LOOPX_RUNTIME_ROOT", "CLAUDE_CONFIG_DIR",
        )}
        env.update(HOME=str(home), USERPROFILE=str(home), TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp),
                   LOOPX_USAGE_PING="0", PYTHONUTF8="1")
        original = venv(root / "proposal environment", original_wheel, public, mcp=False, env=env)
        candidate = venv(root / "repaired environment", repaired_wheel, public, mcp=True, env=env)
        published = venv(root / "published environment", published_wheel, public, mcp=True, env=env)
        evidence["original_shims"] = compare_shims(original, project, env, repaired=False)
        evidence["repaired_shims"] = compare_shims(candidate, project, env, repaired=True)
        print("Both launcher controls completed on native Windows.", flush=True)
        round_trip(published, original, candidate, project, home, env, evidence.setdefault("claude_mcp", {}))
        evidence["status"] = "passed"
    except Exception as error:
        evidence.update(status="failed", failure_kind=type(error).__name__)
        raise
    finally:
        receipt.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
