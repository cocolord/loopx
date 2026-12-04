"""Qualify the composed release wheels in isolated native Windows environments."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile


SOURCE = "b6b9a910655e3a2f17dd14e2cb7bbc0f208bb0a9"
TREE = "552edac371affddbbb2f4cbec604d07078986c6c"
VERSION = "2.4.1"
STABLE_SHA256 = "69f855512a01a79504e3ad14f7bcf0652135ba4782124f02bd4673888b12e007"
COMPAT = "loopx-cli-compat"
COMPANIONS = (
    COMPAT,
    "loopx-workspace",
    "loopx-capability-agent-turn-recall",
    "loopx-capability-benchmark-toolkit",
    "loopx-capability-issue-fix",
    "loopx-capability-pull-request-review",
    "loopx-capability-research",
)
HERE = Path(__file__).resolve().parent


def run(*arguments, cwd=None, env=None, timeout=120):
    return subprocess.run(
        [str(argument) for argument in arguments], cwd=cwd, env=env, capture_output=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


def output(*arguments, expected=0, **options):
    process = run(*arguments, **options)
    assert process.returncode == expected, (
        Path(arguments[0]).name, process.returncode, expected, process.stdout[-3500:], process.stderr[-2500:],
    )
    return process.stdout


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build(source: Path, root: Path, candidate: Path, stable: Path) -> dict:
    for name in ("loopx", "loopx-core", *COMPANIONS):
        staging = root / "build" / name
        output(sys.executable, source / "packages/loopx-core/prepare.py",
               "--distribution", name, "--output", staging, cwd=source, timeout=180)
        output("uv", "build", "--wheel", "--out-dir", candidate, staging, cwd=source, timeout=220)
    packages = sorted(candidate.glob("*.whl"))
    assert len(packages) == 9
    download = (sys.executable, "-I", "-m", "pip", "download", "--only-binary=:all:",
                "--disable-pip-version-check", "--dest")
    output(*download, candidate, "packaging==26.4", "tzdata==2026.6")
    output(*download, stable, f"loopx=={VERSION}")
    [public] = stable.glob("loopx-*.whl")
    assert sha256(public) == STABLE_SHA256
    return {"candidate": {wheel.name: sha256(wheel) for wheel in packages}, "stable": sha256(public)}


class Installed:
    def __init__(self, root: Path, wheels: Path) -> None:
        self.root = root
        self.wheels = wheels
        self.root.mkdir()
        temporary = root / "temp"
        temporary.mkdir()
        self.env = os.environ.copy()
        for name in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "LOOPX_REGISTRY", "LOOPX_RUNTIME_ROOT"):
            self.env.pop(name, None)
        self.env.update(PYTHONUTF8="1", TEMP=str(temporary), TMP=str(temporary), TMPDIR=str(temporary))
        assert shutil.which("loopx", path=self.env["PATH"]) is None
        assert shutil.which("node", path=self.env["PATH"]) is not None
        venv = root / "isolated environment"
        output(sys.executable, "-I", "-m", "venv", venv, cwd=root, env=self.env)
        self.python = venv / "Scripts" / "python.exe"
        self.command = venv / "Scripts" / "loopx.exe"
        self.registry = root / "registry.json"
        self.runtime = root / "runtime"
        self.runtime.mkdir()
        self.original_registry = b'{"schema_version":1,"goals":[]}\n'
        self.registry.write_bytes(self.original_registry)

    def pip(self, *arguments):
        return output(self.python, "-I", "-m", "pip", "--disable-pip-version-check", *arguments,
                      cwd=self.root, env=self.env)

    def install(self, name):
        self.pip("install", "--no-index", "--only-binary=:all:", "--find-links", self.wheels, f"{name}=={VERSION}")
        self.pip("check")

    def invoke(self, *arguments, executable=None, env=None, expected=0):
        route = executable if executable is not None else (self.command,)
        return output(*route, "--registry", self.registry, "--runtime-root", self.runtime,
                      *arguments, expected=expected, env=self.env if env is None else env, cwd=self.root)

    def doctor(self, executable=None, expected=0):
        note = json.loads(self.invoke("--format", "json", "doctor", "--installation-only", "--deep",
                                      executable=executable, expected=expected))
        assert note["ok"] is (expected == 0)
        return note


def healthy(installation: Installed, route=None) -> str:
    note = installation.doctor(route)
    assert note["release_candidate"]["ok"]
    invocation = Path(note["path"]["loopx"]).resolve()
    if route is None:
        assert invocation == installation.command.resolve()
    else:
        assert invocation.name == "entrypoint.py" and invocation.is_relative_to(installation.root)
    rows = note["companion_distributions"]
    assert {row["distribution"] for row in rows} == set(COMPANIONS)
    assert all(row["ready"] and row["version"] == VERSION for row in rows), rows
    fingerprint = note["service_runtime_identity"]["package_fingerprint"]
    assert fingerprint.startswith("sha256:")
    return fingerprint


def qualify_removals(installation: Installed, fingerprint: str, results: list) -> None:
    for name in COMPANIONS:
        installation.pip("uninstall", "--yes", name)
        note = installation.doctor(expected=1)
        [row] = [row for row in note["companion_distributions"] if row["distribution"] == name]
        [check] = [check for check in note["checks"] if check["id"] == "companion_distributions_compatible"]
        assert row["reason"] == "not_installed" and not row["installed"] and not row["ready"]
        assert check["required"] and not check["ok"]
        assert f"{name}=={VERSION}" in note["fix"] and "uninstall" not in note["fix"]
        refused = []
        if name == COMPAT:
            for path in ("canary", "project-skill", "goal-channel"):
                command = (installation.command, "--registry", installation.registry,
                           "--runtime-root", installation.runtime, path, "--help")
                response = run(*command, cwd=installation.root, env=installation.env)
                assert response.returncode == 2 and "unavailable in the standalone core" in response.stderr, (
                    path, response.returncode, response.stderr[-900:],
                )
                refused.append(path)
        installation.install(name)
        assert healthy(installation) == fingerprint, name
        results.append({"distribution": name, "exit": 1, "same_fingerprint": True, "legacy_refused": refused})
        print(f"Removed and restored {name}.", flush=True)


def qualify_help(installation: Installed, stable: Installed, source_python: Path, source: Path, report: dict) -> None:
    previous = set(json.loads((HERE / "retained_routes.json").read_text(encoding="utf-8")))
    current_info = json.loads(output(source_python, "-I", HERE / "inventory.py", cwd=source))
    stable_info = json.loads(output(stable.python, "-I", HERE / "inventory.py", cwd=stable.root, env=stable.env))
    assert Path(current_info["parser"]).resolve().is_relative_to(source)
    assert stable_info["owner"] == "loopx" and Path(stable_info["parser"]).is_relative_to(stable.root)
    assert current_info["version"] == stable_info["version"] == VERSION
    current, reference = current_info["routes"], stable_info["routes"]
    shared = set(current) & set(reference)
    assert len(previous) == 260 and previous <= shared

    def describe(path):
        result = run(installation.command, *path.split(), "--help", cwd=installation.root, env=installation.env)
        help_found = result.returncode == 0 and result.stdout.lstrip().lower().startswith("usage:")
        flags = current[path]["flags"]
        missing = [
            name for name in flags
            if not re.search(r"(?<![A-Za-z0-9_-])" + re.escape(name) + r"(?![A-Za-z0-9_-])", result.stdout)
        ] if help_found else []
        return path, help_found, missing

    failures, missing_flags = [], {}
    with ThreadPoolExecutor(max_workers=5) as executor:
        for index, (path, found, missing) in enumerate(executor.map(describe, sorted(current)), 1):
            if not found:
                failures.append(path)
            if missing:
                missing_flags[path] = missing
            if index % 100 == 0:
                print(f"Checked {index} of {len(current)} installed CLI help routes.", flush=True)

    report.update(current=len(current), stable=len(reference), common=len(shared),
                  passed=len(current) - len(failures), previously_refused_passed=len(previous - set(failures)),
                  refused=failures, missing_flags=missing_flags,
                  stable_only=sorted(set(reference) - set(current)), current_only=sorted(set(current) - set(reference)))
    assert not failures and not missing_flags, (failures, missing_flags)
    for name, lane in (("split", installation), ("public", stable)):
        presets = json.loads(lane.invoke("--format", "json", "preset", "list"))
        assert len(presets.get("presets", []) if isinstance(presets, dict) else presets) == 5
        lane.invoke("rfc-v3-nonexistent-command", "--help", expected=2)
        lane.invoke("version", "--rfc-v3-bad-option", expected=2)
        report[name] = {"presets": 5, "unknown_command_exit": 2, "unknown_option_exit": 2}


def qualify_bare(installation: Installed) -> dict:
    installation.pip("uninstall", "--yes", "loopx", *COMPANIONS)
    installation.pip("check")
    module = (installation.python, "-I", "-m", "loopx.entrypoint")
    assert not installation.doctor().get("companion_distributions")
    assert installation.doctor(module)["release_candidate"]["ok"]
    copied = installation.root / "loopx.exe"
    shutil.copyfile(installation.command, copied)
    command = installation.doctor((copied,), expected=1)["release_candidate"]["distribution_command"]
    assert not command["ok"] and Path(command["command"]).resolve() == copied.resolve()
    assert installation.command.resolve() in {Path(item).resolve() for item in command["recorded_commands"]}
    # A new locator directory excludes the Effect runtime started by Deep Doctor.
    cold = installation.root / "cold"
    empty_path = cold / "bin"
    empty_path.mkdir(parents=True)
    temporary = cold / "temp"
    temporary.mkdir()
    no_node = dict(installation.env, PATH=str(empty_path), TMPDIR=str(temporary),
                   TEMP=str(temporary), TMP=str(temporary))
    assert shutil.which("node", path=no_node["PATH"]) is None
    cold_options = ("--runtime-root", cold / "runtime", "--format", "json")
    status = json.loads(output(
        installation.command, *cold_options, "--registry", installation.registry, "status",
        env=no_node, cwd=cold,
    ))
    assert status["ok"] and status["goal_count"] == 0 and status.get("diagnostic_code") == "node_unavailable", status

    project = cold / "project"
    project.mkdir()
    registry = cold / "registry.json"
    result = json.loads(output(
        installation.command, *cold_options, "--registry", registry, "connect",
        "--project", project, "--goal-id", "cold-native-wheel", "--no-global-sync",
        expected=1, env=no_node, cwd=cold,
    ))
    assert result.get("diagnostic_code") == "node_unavailable", result
    assert not registry.exists() and not (project / ".loopx").exists()
    assert installation.registry.read_bytes() == installation.original_registry
    return {"console_and_module": True, "copied_launcher_refused": True,
            "node_free_status": "node_unavailable", "node_free_connect_exit": 1,
            "cold_runtime_locator": True, "registry_unchanged": True, "connect_created_state": False}


def main():
    assert sys.platform == "win32" and platform.machine().upper() == "AMD64"
    source = Path.cwd().resolve()
    temp = Path(os.environ["RUNNER_TEMP"])
    evidence = {"status": "started", "source": SOURCE, "tree": TREE,
                "harness": output("git", "rev-parse", "HEAD").strip(),
                "platform": {"system": platform.system(), "machine": platform.machine(),
                             "python": platform.python_version(), "node": output("node", "--version").strip()}}
    try:
        output("git", "merge-base", "--is-ancestor", SOURCE, "HEAD")
        assert output("git", "rev-parse", f"{SOURCE}^{{tree}}").strip() == TREE
        overlay_paths = output("git", "diff", "--name-only", SOURCE, "HEAD").splitlines()
        assert overlay_paths and all(
            path.startswith(".github/qualification/m3_nine_wheel/") or path == ".github/workflows/m3-windows-nine-wheel.yml"
            for path in overlay_paths
        ), overlay_paths
        root = Path(tempfile.mkdtemp(prefix="m3-nine-", dir=temp))
        output("uv", "sync", "--extra", "test", "--python", sys.executable, cwd=source, timeout=300)
        source_python = source / ".venv" / "Scripts" / "python.exe"
        output(source_python, "scripts/chat_bundle.py", "build", "--install", cwd=source, timeout=280)
        output(source_python, "scripts/chat_bundle.py", "verify", "--source", cwd=source)
        candidate, stable = root / "candidate-wheels", root / "stable-wheels"
        evidence["wheel_sha256"] = build(source, root, candidate, stable)
        print("Built and hash-checked the nine candidate wheels and public control.", flush=True)

        split, public = Installed(root / "split", candidate), Installed(root / "public", stable)
        split.install("loopx")
        public.install("loopx")
        fingerprint = healthy(split)
        assert healthy(split, (split.python, "-I", "-m", "loopx.entrypoint")) == fingerprint
        evidence["full_meta"] = {"fingerprint": fingerprint, "console_and_module": True}
        qualify_removals(split, fingerprint, evidence.setdefault("missing_and_restored", []))
        qualify_help(split, public, source_python, source, evidence.setdefault("cli_help", {}))
        evidence["bare_core"] = qualify_bare(split)
        assert public.registry.read_bytes() == public.original_registry
        evidence["status"] = "passed"
    except Exception as error:
        evidence.update(status="failed", failure_kind=type(error).__name__)
        raise
    finally:
        (temp / "m3-windows-nine-wheel-receipt.json").write_text(
            json.dumps(evidence, indent=2) + "\n", encoding="utf-8",
        )


if __name__ == "__main__":
    main()
