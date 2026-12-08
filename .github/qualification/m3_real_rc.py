"""Check release-candidate artifacts and installed routes on the isolated runner."""

from hashlib import file_digest
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
from zipfile import ZipFile


SOURCE = Path.cwd()
TEMP = Path(os.environ["RUNNER_TEMP"])
RELEASE = SOURCE / "dist/split-release-candidate"
WHEELS = TEMP / "split-release-wheelhouse"
META_PYTHON = TEMP / "split-release-install/bin/python"
RC_VERSION = os.environ["RC_TAG"].removeprefix("v")
OUTPUT = TEMP / "m2-m3-installed-hosts.json"
COMPANIONS = {
    "loopx-cli-compat",
    "loopx-workspace",
    "loopx-capability-agent-turn-recall",
    "loopx-capability-benchmark-toolkit",
    "loopx-capability-issue-fix",
    "loopx-capability-pull-request-review",
    "loopx-capability-research",
}
STANDARD = {
    "loopx-capability-agent-turn-recall",
    "loopx-capability-issue-fix",
    "loopx-capability-pull-request-review",
}


def execute(args, *, cwd=SOURCE, environment=None, expected=0, timeout=110):
    command = [str(arg) for arg in args]
    result = subprocess.run(command, cwd=cwd, env=environment, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode != expected:
        tail = (result.stderr[-650:] + "\n" + result.stdout[-550:]).replace(str(TEMP), "<runner-temp>")
        raise RuntimeError(f"{Path(command[0]).name} returned {result.returncode}, expected {expected}\n{tail}")
    return result.stdout, result.stderr


def canonical_distribution(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def release_manifest():
    manifest = {}
    for row in (RELEASE / "SHA256SUMS").read_text(encoding="ascii").splitlines():
        digest, name = row.split("  ", 1)
        assert Path(name).name == name and re.fullmatch(r"[0-9a-f]{64}", digest)
        assert name not in manifest and f"-{RC_VERSION}" in name
        file = RELEASE / "packages" / name
        with file.open("rb") as stream:
            assert file_digest(stream, "sha256").hexdigest() == digest
        manifest[name] = digest
    assert sum(name.endswith(".whl") for name in manifest) == 9
    assert sum(name.endswith(".tar.gz") for name in manifest) == 9
    return manifest


def install_environment(root):
    temp = root / "tmp"
    temp.mkdir(parents=True)
    env = {name: value for name, value in os.environ.items() if not name.startswith("LOOPX_")}
    for name in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME", "NODE_OPTIONS", "NODE_PATH"):
        env.pop(name, None)
    env.update(HOME=str(root), CODEX_HOME=str(root / ".codex"), TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp),
               XDG_CONFIG_HOME=str(root / ".config"), XDG_CACHE_HOME=str(root / ".cache"),
               XDG_DATA_HOME=str(root / ".local/share"), XDG_STATE_HOME=str(root / ".local/state"),
               LOOPX_USAGE_PING="0")
    return env


def pip_args(interpreter, wheelhouse):
    return [interpreter, "-I", "-m", "pip", "install", "--disable-pip-version-check",
            "--no-index", "--only-binary=:all:", "--find-links", wheelhouse]


def verify_profile(python, packages, home, environment, *, full=False, doctor=None):
    options = {"cwd": home, "environment": environment}
    execute([python, "-I", "-m", "pip", "check"], **options)
    installed = json.loads(execute([python, "-I", "-m", "pip", "list", "--format", "json"], **options)[0])
    actual = {name: entry["version"] for entry in installed
              if (name := canonical_distribution(entry["name"])) == "loopx" or name.startswith("loopx-")}
    assert actual == dict.fromkeys(packages, RC_VERSION)
    console = python.with_name("loopx")
    doctor = doctor or json.loads(execute([console, "--format", "json", "doctor",
                                         "--installation-only", "--deep"], **options)[0])
    assert doctor["ok"] and all(check["ok"] for check in doctor["checks"])
    result = {"installed_distributions": actual, "doctor": True,
              "fingerprint": doctor["service_runtime_identity"]["package_fingerprint"]}
    assert result["fingerprint"].startswith("sha256:")
    if full:
        readiness = doctor["companion_distributions"]
        assert {row["distribution"] for row in readiness} == COMPANIONS
        assert all(row["ready"] and row["version"] == RC_VERSION for row in readiness)
        options = {"cwd": home, "environment": environment}
        arguments = ("--format", "json", "preset", "list")
        routes = ([console], [python, "-I", "-m", "loopx.entrypoint"], [python, "-I", "-m", "loopx.cli"])
        outputs = [json.loads(execute([*route, *arguments], **options)[0]) for route in routes]
        assert outputs[0] == outputs[1] == outputs[2]
        presets = outputs[0]["presets"] if isinstance(outputs[0], dict) else outputs[0]
        assert len(presets) == 5
        result["preset_count"] = len(presets)
        result["cli_routes"] = 3
    return result


def verify_installed_hosts(python, home, environment, *, check_mcp=False):
    program = """
import importlib
from importlib.metadata import distribution
import json
from pathlib import Path
import warnings

import loopx

pairs = (
    ("claude", "CLAUDE_HOST_CAPABILITIES"),
    ("kunluncode", "DEFAULT_AGENT_ID"),
    ("zcode", "zcode_home"),
)
warnings_per_host = {}
for host, symbol in pairs:
    legacy_name = f"loopx.{host}_goal_mode"
    current_name = f"loopx.hosts.{host}"
    current = importlib.import_module(current_name)
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always", DeprecationWarning)
        legacy = importlib.import_module(legacy_name)
        assert getattr(legacy, symbol) == getattr(current, symbol)
        importlib.reload(legacy)
    matching = [warning for warning in seen if issubclass(warning.category, DeprecationWarning)
                and legacy_name in str(warning.message) and current_name in str(warning.message)]
    assert len(matching) == 1, (host, matching)
    warnings_per_host[host] = len(matching)
entry, = [item for item in distribution("loopx-core").entry_points
          if item.group == "console_scripts" and item.name == "loopx-kunluncode"]
assert entry.value == "loopx.hosts.kunluncode.cli:main"
root = Path(loopx.__file__).resolve().parent
assert root.is_relative_to(Path(__import__("sys").prefix).resolve())
print(json.dumps({"deprecation_warnings": warnings_per_host, "installed_root": str(root)}))
"""
    options = {"cwd": home, "environment": environment}
    result = json.loads(execute([python, "-I", "-c", program], **options)[0])
    install_root = Path(result.pop("installed_root"))
    help_output, _ = execute([python.with_name("loopx-kunluncode"), "--help"], **options)
    assert "usage:" in help_output.lower()
    result["kunluncode_launcher"] = True
    if check_mcp:
        execute([*pip_args(python, TEMP / "m2-mcp-wheelhouse"), "mcp==1.30.0"], **options)
        mcp_program = """
import asyncio
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def read_host(launcher):
    parameters = StdioServerParameters(command=sys.executable, args=["-I", str(launcher)], env=dict(os.environ))
    async with stdio_client(parameters) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            initialized = await session.initialize()
            assert initialized.serverInfo.name == "loopx"
            tools = await session.list_tools()
    names = {tool.name for tool in tools.tools}
    assert {"should_run", "complete_task"} <= names
    return names

async def main():
    root = Path(sys.argv[1])
    legacy = await read_host(root / "claude_goal_mode/mcp/loopx_mcp.py")
    current = await read_host(root / "hosts/claude/mcp/loopx_mcp.py")
    assert legacy == current
    print(json.dumps({"claude_mcp_legacy_and_canonical": True, "claude_mcp_tool_count": len(current)}))

asyncio.run(main())
"""
        result.update(json.loads(execute([python, "-I", "-c", mcp_program, install_root], timeout=55, **options)[0]))
    return result


def rebuild_core(rebuild_directory):
    original, = (RELEASE / "packages").glob("loopx_core-*.whl")
    source, = (RELEASE / "packages").glob("loopx_core-*.tar.gz")
    env = os.environ.copy()
    env["npm_config_offline"] = "true"
    env["SOURCE_DATE_EPOCH"] = execute(["git", "show", "-s", "--format=%ct", "HEAD"])[0].strip()
    execute(["uv", "build", "--offline", "--wheel", "--out-dir", rebuild_directory, source],
            environment=env, timeout=280)
    rebuilt, = rebuild_directory.glob("loopx_core-*.whl")

    def oar_payload(wheel):
        with ZipFile(wheel) as archive:
            hashes = {}
            for entry in sorted(archive.namelist()):
                if entry.startswith("loopx/control_plane/oar/") and not entry.endswith("/"):
                    with archive.open(entry) as stream:
                        hashes[entry] = file_digest(stream, "sha256").hexdigest()
            return hashes

    original_payload = oar_payload(original)
    assert original_payload and any("/node_modules/" in name for name in original_payload)
    assert original_payload == oar_payload(rebuilt)
    return rebuilt, len(original_payload)


def reject_incomplete_release(bare, root, environment, scope):
    incomplete = scope / "incomplete-wheelhouse"
    incomplete.mkdir()
    workspace, = WHEELS.glob("loopx_workspace-*.whl")
    for wheel in WHEELS.glob("*.whl"):
        if wheel != workspace:
            (incomplete / wheel.name).symlink_to(wheel)
    _, reason = execute([*pip_args(bare, incomplete), "--dry-run", f"loopx=={RC_VERSION}"],
                        cwd=root, environment=environment, expected=1)
    assert f"loopx-workspace=={RC_VERSION}" in reason


def install_profiles(scope, report):
    from loopx.canary.runner import _retire_fixture_runtimes

    meta_home = scope / "meta"
    meta_env = install_environment(meta_home)
    meta_doctor = json.loads((TEMP / "m3-rc-meta-doctor.json").read_text())
    profiles = report.setdefault("profiles", {})
    profiles["meta"] = verify_profile(META_PYTHON, {"loopx", "loopx-core", *COMPANIONS}, meta_home,
                                      meta_env, full=True, doctor=meta_doctor)
    profiles["meta"]["installed_hosts"] = verify_installed_hosts(META_PYTHON, meta_home, meta_env)
    rebuilt, count = rebuild_core(scope / "rebuilt")
    report["sdist_core_oar_files_identical"] = count
    for name, request, packages in (
        ("minimal", rebuilt, {"loopx-core"}),
        ("standard", f"loopx-core[standard]=={RC_VERSION}", {"loopx-core", *STANDARD}),
    ):
        home = scope / f"{name}-home"
        env = install_environment(home)
        venv = scope / name
        execute([sys.executable, "-m", "venv", venv])
        python = venv / "bin/python"
        try:
            execute([*pip_args(python, WHEELS), request], cwd=home, environment=env)
            profiles[name] = verify_profile(python, packages, home, env)
            if name == "minimal":
                reject_incomplete_release(python, home, env, scope)
                report["offline_meta_without_workspace_refused"] = True
                profiles[name]["installed_hosts"] = verify_installed_hosts(python, home, env, check_mcp=True)
        finally:
            _retire_fixture_runtimes(Path(env["TMPDIR"]))


def main():
    report = {"status": "started", "version": RC_VERSION, "platform": platform.system(),
              "architecture": platform.machine(), "python": platform.python_version()}
    try:
        report["head"] = execute(["git", "rev-parse", "HEAD"])[0].strip()
        report["tree"] = execute(["git", "rev-parse", "HEAD^{tree}"])[0].strip()
        report["combined_source"] = execute(["git", "rev-parse", "HEAD^"])[0].strip()
        assert report["combined_source"] == os.environ["COMBINED_SOURCE"]
        report["m2_candidate"] = os.environ["M2_CANDIDATE"]
        assert (RELEASE / "SOURCE_COMMIT").read_text().strip() == report["head"]
        assert execute(["node", "--version"])[0].strip() == "v24.21.0"
        report["node"] = "v24.21.0"
        report["artifacts"] = release_manifest()
        sys.path.insert(0, str(SOURCE))
        with tempfile.TemporaryDirectory(prefix="m3-real-rc-", dir=TEMP) as directory:
            install_profiles(Path(directory), report)
        report["status"] = "passed"
    except Exception as error:
        report.update(status="failed", failure_kind=type(error).__name__)
        raise
    finally:
        OUTPUT.write_text(json.dumps(report, indent=2) + "\n")
    print(f"Verified {len(report['artifacts'])} distributions files and {len(report['profiles'])} isolated profiles")


if __name__ == "__main__":
    main()
