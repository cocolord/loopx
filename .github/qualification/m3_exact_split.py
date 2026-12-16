"""Qualify the current split wheels and the reported browser regression on native runners."""

from contextlib import contextmanager
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
from time import monotonic
from zipfile import ZipFile


VERSION = "2.4.3"
FLOOR = "24.21.0"
WINDOWS_NODE_SHA = "ba4e6d110e8c1592a1ecd390f6b05f3da124b13871a5be62b341a07a853c6c32"
UPSTREAM_BROWSER_ASSETS_SHA = "5cbbf0295e99e4320bbb164455d083187e642a21110e9b22b0d5b968c1725438"
COMPANIONS = (
    "loopx-cli-compat",
    "loopx-workspace",
    "loopx-capability-agent-turn-recall",
    "loopx-capability-benchmark-toolkit",
    "loopx-capability-issue-fix",
    "loopx-capability-pull-request-review",
    "loopx-capability-research",
)
DISTRIBUTIONS = ("loopx-core", *COMPANIONS, "loopx")
CANDIDATE = (Path.cwd() / "candidate").resolve(strict=True)
ROOT = Path(os.environ["RUNNER_TEMP"]).resolve()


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


def build_wheels(scope):
    wheels = scope / "wheels"
    wheels.mkdir()
    dependency_wheels = scope / "dependencies"
    dependency_wheels.mkdir()
    run([sys.executable, "-m", "pip", "download", "--disable-pip-version-check", "--no-deps",
         "--only-binary=:all:", "--dest", dependency_wheels, "packaging==26.4", "tzdata==2026.6"])
    # Use the same retained Chat assets as the macOS and Linux tag checks.
    wheel = scope / f"loopx-{VERSION}-py3-none-any.whl"
    release = f"https://github.com/loopx-project/loopx/releases/download/v{VERSION}"
    run(["curl.exe", "--fail", "--silent", "--show-error", "--location", "--retry", "2",
         "--output", wheel, f"{release}/{wheel.name}"], timeout=240)
    assert digest(wheel) == "57f0338dabf187ab86c93925ab2e4ff7144d87e0045e90bb82802fc5bbfefc2d"
    run([sys.executable, "scripts/chat_bundle.py", "extract-wheel", wheel, "loopx/web/chat"], cwd=CANDIDATE)
    run([sys.executable, "scripts/chat_bundle.py", "verify", "--source"], cwd=CANDIDATE)
    for distribution in DISTRIBUTIONS:
        with tempfile.TemporaryDirectory(prefix="stage-", dir=scope) as stage:
            run([sys.executable, "packages/loopx-core/prepare.py", "--distribution", distribution,
                 "--output", stage], cwd=CANDIDATE)
            run(["uv", "build", "--wheel", "--python", sys.executable, stage, "--out-dir", wheels],
                cwd=CANDIDATE, timeout=300)
    built = sorted(wheels.glob("*.whl"))
    assert len(built) == len(DISTRIBUTIONS) and all(f"-{VERSION}-" in wheel.name for wheel in built)
    with ZipFile(next(wheels.glob("loopx_core-*.whl"))) as archive:
        for member in ("loopx/doctor.py", "loopx/python_install_owner.py", "loopx/release_candidate.py"):
            assert archive.read(member) == (CANDIDATE / member).read_bytes()
    with ZipFile(next(wheels.glob("loopx_cli_compat-*.whl"))) as archive:
        for member in ("loopx/cli.py", "loopx/canary/runner.py"):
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
    assert len(rows) == companions and all(row["installed"] and row["ready"] and row["version"] == VERSION for row in rows)
    return packet["service_runtime_identity"]["package_fingerprint"]




def cli_routes(python):
    return {
        "console": (python.with_name("loopx.exe"),),
        "module": (python, "-I", "-m", "loopx.entrypoint"),
        "legacy_module": (python, "-I", "-m", "loopx.cli"),
    }


def presets(python, home, environment, routes):
    return {
        name: json.loads(run([*cli_routes(python)[name], "--format", "json", "preset", "list"],
                             cwd=home, env=environment))
        for name in routes
    }


def refuses_full_dispatch(python, home, environment):
    routes = cli_routes(python)
    for name in ("console", "module"):
        run([*routes[name], "--format", "json", "preset", "list"],
            cwd=home, env=environment, expected=2)


def diagnose_missing(meta, home, env, wheels, dependencies, fingerprint, original, result):
    for distribution in COMPANIONS:
        run([meta, "-I", "-m", "pip", "uninstall", "-y", distribution], cwd=home, env=env)
        missing = doctor(meta, home, env, expected=1, deep=True)
        row, = [entry for entry in missing["companion_distributions"] if entry["distribution"] == distribution]
        required, = [check for check in missing["checks"] if check["id"] == "companion_distributions_compatible"]
        assert not row["installed"] and not row["ready"] and "not_installed" in row["reasons"]
        assert required["required"] and not required["ok"]
        refuses_full_dispatch(meta, home, env)
        pip_install(meta, wheels, dependencies, f"{distribution}=={VERSION}", cwd=home, env=env)
        run([meta, "-I", "-m", "pip", "check"], cwd=home, env=env)
        assert healthy(doctor(meta, home, env, deep=True), 7) == fingerprint
        assert presets(meta, home, env, cli_routes(meta)) == original
        result.append(distribution)
        print(f"Verified removal and recovery of {distribution}", flush=True)


def diagnose_metadata(meta, home, env, fingerprint, original):
    site = Path(run([meta, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                    cwd=home, env=env).strip())
    assert site.is_relative_to(meta.parent.parent)
    metadata, = site.glob("loopx_workspace-*.dist-info/METADATA")
    contents = metadata.read_bytes()
    try:
        metadata.write_bytes(contents + b"\n\xff\n")
        damaged = doctor(meta, home, env, expected=1, deep=True)
        row, = [entry for entry in damaged["companion_distributions"]
                if entry["distribution"] == "loopx-workspace"]
        assert row["installed"] and not row["ready"] and "invalid_companion_metadata" in row["reasons"]
        refuses_full_dispatch(meta, home, env)
    finally:
        metadata.write_bytes(contents)
    assert healthy(doctor(meta, home, env, deep=True), 7) == fingerprint
    assert presets(meta, home, env, cli_routes(meta)) == original


def qualify_windows(report):
    assert sys.platform == "win32" and platform.machine().upper() == "AMD64"
    node = Path(shutil.which("node.exe") or "").resolve(strict=True)
    assert node.is_file() and digest(node) == WINDOWS_NODE_SHA
    assert report["node"] == f"v{FLOOR}"
    # The repository owns the authenticated retirement of the Effect runtime
    # started by each isolated installed application.
    sys.path.insert(0, str(CANDIDATE))
    with tempfile.TemporaryDirectory(prefix="m3-split-", dir=ROOT) as directory:
        scope = Path(directory)
        wheels, dependencies, report["wheel_sha256"] = build_wheels(scope)
        print(f"Built nine {VERSION} wheels on Windows", flush=True)
        core = provision(scope, "bare-core", "loopx-core", wheels, dependencies)
        meta = provision(scope, "split-meta", "loopx", wheels, dependencies)
        with session(scope, "core-with-node", node.parent) as (home, env):
            report["bare_core_fingerprint"] = healthy(doctor(core, home, env, deep=True), 0)
            refuses_full_dispatch(core, home, env)
        with session(scope, "core-without-node", None) as (home, env):
            assert shutil.which("node.exe", path=env["PATH"]) is None
            state = json.loads(console(core, ["--format", "json", "status"], home, env))
            assert state["ok"] and state["goal_count"] == 0 and state["diagnostic_code"] == "node_unavailable"
            report["bare_core_without_node"] = state["diagnostic_code"]
        with session(scope, "meta-with-node", node.parent) as (home, env):
            fingerprint = healthy(doctor(meta, home, env, deep=True), 7)
            original = presets(meta, home, env, cli_routes(meta))
            assert original["console"] == original["module"] == original["legacy_module"]
            console_payload = original["console"]
            assert len(console_payload["presets"] if isinstance(console_payload, dict) else console_payload) == 5
            report["meta_fingerprint"] = fingerprint
            report["preset_routes"] = list(original)
            report["preset_count"] = 5
            diagnose_missing(meta, home, env, wheels, dependencies, fingerprint, original,
                             report.setdefault("companions_removed_and_restored", []))
            diagnose_metadata(meta, home, env, fingerprint, original)
            report["invalid_workspace_metadata_rejected_and_restored"] = True


def browser_environment(private_home, temporary, port):
    env = {name: value for name, value in os.environ.items() if not name.startswith("LOOPX_")}
    env.update(
        HOME=str(private_home), CODEX_HOME=str(private_home / ".codex"), TMPDIR=str(temporary),
        XDG_STATE_HOME=str(private_home / ".local/state"), XDG_CONFIG_HOME=str(private_home / ".config"),
        XDG_CACHE_HOME=str(private_home / ".cache"), XDG_DATA_HOME=str(private_home / ".local/share"),
        LOOPX_RUNTIME_ROOT=str(private_home / ".loopx"), LOOPX_REGISTRY=str(private_home / ".loopx/registry.json"),
        LOOPX_TEST_PYTHON=sys.executable,
        LOOPX_PLAYWRIGHT_PACKAGE=str(CANDIDATE / "apps/presentation/dashboard/node_modules/playwright"),
        LOOPX_PERSONAL_WORKSPACE_SCENARIO="attached-host-follow-up",
        LOOPX_PERSONAL_WORKSPACE_PACKAGED="1", LOOPX_PERSONAL_WORKSPACE_PORT=str(port),
        LOOPX_USAGE_PING="0", PYTHONDONTWRITEBYTECODE="1",
    )
    browsers = ROOT / "m3-browser-binaries"
    chromium, = sorted(path for path in browsers.rglob("chrome-headless-shell") if path.is_file())
    env["PLAYWRIGHT_BROWSERS_PATH"] = str(browsers)
    env["LOOPX_CHROME_HEADLESS_SHELL"] = str(chromium)
    return env


def qualify_browser(report):
    assert sys.platform == "linux" and platform.machine() == "x86_64"
    expected = os.environ["BASELINE_SHA"]
    baseline = (Path.cwd() / "baseline").resolve(strict=True)
    assert run(["git", "rev-parse", "HEAD"], cwd=baseline).strip() == expected
    bundle = CANDIDATE / "loopx/web/chat"
    assets = [(file.relative_to(bundle).as_posix(), digest(file))
              for file in sorted((bundle / "assets").rglob("*")) if file.is_file()]
    assert assets and (bundle / "bundle-manifest.json").is_file()
    assets_sha = sha256(json.dumps(assets, separators=(",", ":")).encode()).hexdigest()
    report["assets_sha256"] = assets_sha
    report["assets_equal_to_previous_upstream_run"] = assets_sha == UPSTREAM_BROWSER_ASSETS_SHA
    shutil.copytree(bundle, baseline / "loopx/web/chat")
    assert all(digest(baseline / "loopx/web/chat" / name) == asset_hash for name, asset_hash in assets)
    report["scenario"] = "attached-host-follow-up"
    report["baseline"] = expected
    samples = report.setdefault("samples", [])
    with tempfile.TemporaryDirectory(prefix="m3-browser-", dir=ROOT) as directory:
        scope = Path(directory)
        for label, source in (("main", baseline), ("candidate", CANDIDATE)):
            home, temporary = scope / label, scope / (label + "-temporary")
            home.mkdir()
            temporary.mkdir()
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            env = browser_environment(home, temporary, port)
            start = monotonic()
            process = subprocess.run(["node", "examples/personal-workspace-browser-smoke.mjs"],
                                     cwd=source, env=env, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=185)
            artifact = source / "output/playwright/personal-workspace/acceptance-results.json"
            row = json.loads(artifact.read_text())["scenarios"].get(report["scenario"], {}) if artifact.is_file() else {}
            samples.append({
                "variant": label, "returncode": process.returncode, "scenario_status": row.get("status"),
                "seconds": round(monotonic() - start, 3),
                "feedback_chooser_timeout": "verifyReportFeedback" in process.stderr and "locator.waitFor" in process.stderr,
            })
            print(json.dumps(samples[-1]), flush=True)
            if process.returncode:
                print(process.stderr[-2400:].replace(str(source), "<checkout>"), file=sys.stderr)
    assert all(sample["returncode"] == 0 and sample["scenario_status"] == "PASS" for sample in samples)


def main():
    mode, = sys.argv[1:]
    checks = {"windows": qualify_windows, "browser": qualify_browser}
    report = {"status": "started", "mode": mode, "platform": platform.system(),
              "architecture": platform.machine(), "python": platform.python_version()}
    try:
        report["head"] = run(["git", "rev-parse", "HEAD"], cwd=CANDIDATE).strip()
        report["tree"] = run(["git", "rev-parse", "HEAD^{tree}"], cwd=CANDIDATE).strip()
        assert report["head"] == os.environ["CANDIDATE_SHA"]
        assert report["tree"] == os.environ["CANDIDATE_TREE"]
        report["node"] = run(["node", "--version"]).strip()
        checks[mode](report)
        report["status"] = "passed"
    except Exception as error:
        report.update(status="failed", failure_kind=type(error).__name__)
        raise
    finally:
        (ROOT / f"m3-exact-split-{mode}.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8",
        )


if __name__ == "__main__":
    main()
