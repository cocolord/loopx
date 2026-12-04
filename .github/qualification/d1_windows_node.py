"""Run the D1 installed launcher comparison on a disposable Windows runner."""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile


REVISIONS = {
    "base": "ca020c4cf0638088d3f6a9497afc7c17b832e4cf",
    "candidate": "d37c9b4e15ce4e37e162159271475acd5aa39322",
}
CHANGED_MODULES = {"loopx/control_plane/runtime/node_probe.py", "loopx/entrypoint.py"}
NODE_VERSION = "22.22.3"
NODE_ARCHIVE_SHA = "6c8d54f635feff4df76c2ca80f45332eb2ff57d25226edce36592e51a177ee33"
NODE_EXE_SHA = "780f44f2c53c108bae261ada21a525b4bfe733c020ac85e41bfe94479090ac9b"
OLDER_EXE_SHA = "ae1a50511be58e987483fdbc12125407443926d2d394669ade2352776e920dd3"
CORE = "loopx-core==2.4.1"
EXTRA = "loopx-core[runtime]==2.4.1"
CORE_INFO = "loopx_core-2.4.1.dist-info"
COMPANION = "loopx_d1_node_fixture-22.22.3"
TAG = "py3-none-win_amd64"
IMPROVED_CASES = {
    "pip/extra_absolute_launcher",
    "pipx/exported_launcher",
    "uv-tool/exported_launcher",
    "bundled/bundled_absolute_launcher",
}


def run(*args, cwd=None, env=None, expected=0, timeout=120):
    result = subprocess.run(
        [str(arg) for arg in args], cwd=cwd, env=env, capture_output=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    assert result.returncode == expected, (
        Path(str(args[0])).name, result.returncode, expected,
        result.stdout[-2400:], result.stderr[-1600:],
    )
    return result.stdout


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(url: str, destination: Path, checksum: str) -> None:
    with urlopen(url, timeout=60) as response, destination.open("wb") as stream:
        shutil.copyfileobj(response, stream)
    assert digest(destination) == checksum, destination.name


def write_wheel(path: Path, members: dict[str, bytes], info_dir: str) -> None:
    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    record_name = f"{info_dir}/RECORD"
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        for name, content in sorted(members.items()):
            if name == record_name:
                continue
            archive.writestr(name, content)
            checksum = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
            writer.writerow((name, f"sha256={checksum}", len(content)))
        writer.writerow((record_name, "", ""))
        archive.writestr(record_name, record.getvalue())


def make_variants(core: Path, node: Path, license_text: bytes, root: Path, tools: Path) -> dict:
    bare = root / "bare"
    extra = root / "extra"
    bundled = root / "bundled"
    timezone_wheel, = tools.glob("tzdata-*.whl")
    for folder in (bare, extra, bundled):
        folder.mkdir()
        shutil.copyfile(timezone_wheel, folder / timezone_wheel.name)
    shutil.copyfile(core, bare / core.name)
    with ZipFile(core) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    metadata = f"{CORE_INFO}/METADATA"
    first_header = members[metadata].splitlines(keepends=True)[0]
    line_end = b"\r\n" if first_header.endswith(b"\r\n") else b"\n"
    header, separator, body = members[metadata].partition(line_end * 2)
    assert separator and b"Provides-Extra: runtime" not in header.splitlines()
    extra_metadata = line_end.join((
        b"",
        b"Provides-Extra: runtime",
        b'Requires-Dist: loopx-d1-node-fixture==22.22.3; extra == "runtime"',
    ))
    write_wheel(extra / core.name, {**members, metadata: header + extra_metadata + separator + body}, CORE_INFO)
    node_bytes = node.read_bytes()
    node_info = f"{COMPANION}.dist-info"
    wheel_info = f"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: {TAG}\n".encode()
    write_wheel(extra / f"{COMPANION}-{TAG}.whl", {
        f"{node_info}/METADATA": (
            "Metadata-Version: 2.4\nName: loopx-d1-node-fixture\nVersion: 22.22.3\n"
            "License-File: LICENSE\n\n"
        ).encode(),
        f"{node_info}/WHEEL": wheel_info,
        f"{node_info}/licenses/LICENSE": license_text,
        f"{COMPANION}.data/scripts/node.exe": node_bytes,
    }, node_info)
    bundled_wheel = bundled / f"loopx_core-2.4.1-{TAG}.whl"
    write_wheel(bundled_wheel, {
        **members,
        f"{CORE_INFO}/WHEEL": wheel_info,
        f"{CORE_INFO}/licenses/Node-LICENSE": license_text,
        "loopx_core-2.4.1.data/scripts/node.exe": node_bytes,
    }, CORE_INFO)
    return {
        label: {wheel.name: {"sha256": digest(wheel), "size_bytes": wheel.stat().st_size}
                for wheel in sorted(folder.glob("loopx*.whl"))}
        for label, folder in (("bare", bare), ("extra", extra), ("bundled", bundled))
    }


def build_core(repo: Path, root: Path, commit: str) -> Path:
    checkout = root / "checkout"
    run("git", "worktree", "add", "--detach", checkout, commit, cwd=repo)
    try:
        assert run("git", "rev-parse", "HEAD", cwd=checkout).strip() == commit
        stage = root / "staged-core"
        run(sys.executable, checkout / "packages/loopx-core/prepare.py", "--output", stage, cwd=checkout)
        output = root / "wheels"
        run("uv", "build", "--wheel", "--out-dir", output, stage, cwd=checkout, timeout=180)
        wheel, = output.glob("loopx_core-*.whl")
        with ZipFile(wheel) as archive:
            for name in CHANGED_MODULES:
                assert archive.read(name) == (checkout / name).read_bytes(), name
        return wheel
    finally:
        run("git", "worktree", "remove", checkout, cwd=repo)


def package_env(root: Path, tools: Path) -> dict:
    root.mkdir()
    return {
        **os.environ,
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_NO_INDEX": "1",
        "PIP_FIND_LINKS": str(tools),
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIPX_DISABLE_SHARED_LIBS_AUTO_UPGRADE": "1",
        "UV_CACHE_DIR": str(root / "uv-cache"),
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_OFFLINE": "true",
        "LOOPX_USAGE_PING": "0",
        "PYTHONUTF8": "1",
        "TEMP": str(root),
        "TMP": str(root),
        "TMPDIR": str(root),
    }


def compare_launchers(root: Path, tools: Path, node: Path, old_node: Path, revised: bool, cases: dict) -> None:
    env = package_env(root / "temp", tools)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    system_path = Path(os.environ["SystemRoot"]) / "System32"
    assert shutil.which("node", path=str(system_path)) is None
    uv = shutil.which("uv")
    assert uv is not None

    def case(label, launcher, directory, *, success, installer_env=None):
        fixture = root / ("case-" + label.replace("/", "-"))
        project = fixture / "project"
        scratch = fixture / "temp"
        project.mkdir(parents=True)
        scratch.mkdir()
        paths = [system_path] if directory is None else [directory, system_path]
        native_env = {
            **env, **(installer_env or {}), "PATH": os.pathsep.join(map(str, paths)), "TEMP": str(scratch),
            "TMP": str(scratch), "TMPDIR": str(scratch),
        }
        has_node = shutil.which("node", path=native_env["PATH"]) is not None
        assert has_node == (directory is not None and (directory / "node.exe").is_file()), label
        registry = project / ".loopx" / "registry.json"
        rt = fixture / "rt"
        command = [*launcher, "--format", "json", "--runtime-root", rt]
        help_text = run(*launcher, "--help", env=native_env, cwd=project)
        assert "LoopX" in help_text, label
        empty = fixture / "empty.json"
        empty.write_text('{"schema_version":1,"goals":[]}', encoding="utf-8")
        status = json.loads(run(*command, "--registry", empty, "status", env=native_env, cwd=project))
        assert status["ok"] and status["goal_count"] == 0, status
        exit_code = 0 if success else 1
        result = json.loads(run(
            *command, "--registry", registry, "connect", "--project", project,
            "--goal-id", "d1-node-fixture", "--objective", "Retain an installation smoke marker.",
            "--write-scope", "docs/**", "--no-global-sync", env=native_env, cwd=project, expected=exit_code,
        ))
        row = {"path_has_node": has_node, "connect_exit": exit_code, "registry_created": registry.exists()}
        if success:
            assert registry.is_file(), label
            readback = json.loads(run(*command, "--registry", registry, "status", env=native_env, cwd=project))
            assert readback["ok"] and readback["goal_count"] == 1
            assert "d1-node-fixture" in json.dumps(readback)
            assert result["storage_selection"]["provider"] == "sqlite"
            row.update(status_readback=1, provider="sqlite")
        else:
            assert not registry.exists() and result["diagnostic_code"] == "node_unavailable", result
            assert status["diagnostic_code"] == "node_unavailable", status
            row["diagnostic_code"] = result["diagnostic_code"]
        cases[label] = row
        print(json.dumps({label: row}), flush=True)

    def scripts(venv):
        return venv / "Scripts"

    def install(venv, wheelhouse, requirement):
        python = scripts(venv) / "python.exe"
        if not python.is_file():
            run(sys.executable, "-m", "venv", venv, env=env)
        run(python, "-I", "-m", "pip", "install", "--no-index", "--find-links", wheelhouse,
            "--force-reinstall", requirement, env=env)
        run(python, "-I", "-m", "pip", "check", env=env)
        return python

    def assert_private_node(venv):
        installed_node = scripts(venv) / "node.exe"
        assert digest(installed_node) == NODE_EXE_SHA
        assert run(installed_node, "--version", env=env).strip() == f"v{NODE_VERSION}"

    def verify_selected_node(python, versioned_node):
        code = "from loopx.control_plane.runtime.node_probe import probe_node; print(probe_node().executable)"
        node_env = {**env, "PATH": os.pathsep.join(map(str, (versioned_node.parent, system_path)))}
        assert Path(run(python, "-I", "-c", code, env=node_env, cwd=root).strip()).resolve() == versioned_node.resolve()

    pip_venv = root / "pip-env"
    pip_python = install(pip_venv, root / "bare", CORE)
    launcher = [scripts(pip_venv) / "loopx.exe"]
    case("pip/absent", launcher, None, success=False)
    case("pip/official_external", launcher, node.parent, success=True)
    install(pip_venv, root / "extra", EXTRA)
    assert_private_node(pip_venv)
    case("pip/extra_absolute_launcher", launcher, None, success=revised)
    case("pip/extra_venv_on_path", launcher, scripts(pip_venv), success=True)
    verify_selected_node(pip_python, node)
    case("pip/external_path_first", launcher, node.parent, success=True)
    verify_selected_node(pip_python, old_node)
    case("pip/old_external_rejected", launcher, old_node.parent, success=False)
    run(pip_python, "-I", "-m", "pip", "uninstall", "--yes", "loopx-d1-node-fixture", env=env)
    assert not (scripts(pip_venv) / "node.exe").exists()
    case("pip/after_companion_uninstall", launcher, scripts(pip_venv), success=False)

    bundled = root / "bundled-env"
    install(bundled, root / "bundled", CORE)
    assert_private_node(bundled)
    launcher = [scripts(bundled) / "loopx.exe"]
    case("bundled/bundled_absolute_launcher", launcher, None, success=revised)
    case("bundled/bundled_venv_on_path", launcher, scripts(bundled), success=True)

    manager = root.parent / "pipx-manager" / "Scripts" / "python.exe"
    pipx_env = {
        **env, "PIPX_HOME": str(root / "pipx"), "PIPX_BIN_DIR": str(root / "pipx-bin"),
        "PIPX_MAN_DIR": str(root / "pipx-man"),
    }
    run(manager, "-I", "-m", "pipx", "install", "--backend", "pip", "--python", sys.executable,
        "--fetch-python", "never", "--pip-args", f"--no-index --find-links={(root / 'extra').as_uri()}",
        EXTRA, env=pipx_env)
    pipx_venv = root / "pipx" / "venvs" / "loopx-core"
    assert_private_node(pipx_venv)
    pipx_bin = root / "pipx-bin"
    assert not (pipx_bin / "node.exe").exists()
    launcher = [pipx_bin / "loopx.exe"]
    case("pipx/exported_launcher", launcher, pipx_bin, success=revised)
    case("pipx/private_environment_on_path", launcher, scripts(pipx_venv), success=True)

    uv_env = {**env, "UV_TOOL_DIR": str(root / "uv-tool"), "UV_TOOL_BIN_DIR": str(root / "uv-bin")}
    options = ["--offline", "--no-config", "--no-index", "--find-links", root / "extra", "--python", sys.executable]
    run(uv, "tool", "install", *options, EXTRA, env=uv_env)
    uv_venv = root / "uv-tool" / "loopx-core"
    assert_private_node(uv_venv)
    uv_bin = root / "uv-bin"
    assert not (uv_bin / "node.exe").exists()
    launcher = [uv_bin / "loopx.exe"]
    case("uv-tool/exported_launcher", launcher, uv_bin, success=revised)
    case("uv-tool/private_environment_on_path", launcher, scripts(uv_venv), success=True)
    launcher = [uv, "tool", "run", *options, "--isolated", "--from", EXTRA, "loopx"]
    case("uv-run/isolated_invocation", launcher, None, success=True, installer_env=uv_env)


def main() -> None:
    assert sys.platform == "win32" and platform.machine().lower() == "amd64"
    repo = Path.cwd()
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    root = Path(tempfile.mkdtemp(prefix="d1-", dir=runner_temp))
    result_file = runner_temp / "d1-windows-receipt.json"
    evidence = {
        "test_harness_head": run("git", "rev-parse", "HEAD").strip(),
        "revisions": REVISIONS,
        "platform": {"system": platform.system(), "machine": platform.machine(), "python": platform.python_version()},
        "node": {"minimum_version": NODE_VERSION, "archive_sha256": NODE_ARCHIVE_SHA,
                 "exe_sha256": NODE_EXE_SHA, "older_exe_sha256": OLDER_EXE_SHA},
        "wheel_layouts": {},
        "cases": {"base": {}, "candidate": {}},
        "status": "started",
    }
    try:
        for commit in REVISIONS.values():
            run("git", "fetch", "--no-tags", "--depth=1", "https://github.com/loopx-project/loopx.git", commit)
        tool_wheels = root / "tool-wheels"
        run(sys.executable, "-I", "-m", "pip", "download", "--only-binary=:all:", "--dest", tool_wheels,
            "pipx==1.12.0", "pip==25.1.1", "tzdata==2026.6")
        manager = root / "pipx-manager"
        run(sys.executable, "-m", "venv", manager)
        run(manager / "Scripts" / "python.exe", "-I", "-m", "pip", "install", "--no-index",
            "--find-links", tool_wheels, "pipx==1.12.0")
        node_dir = root / "node-new"
        old_dir = root / "node-old"
        node_dir.mkdir()
        old_dir.mkdir()
        artifact = f"node-v{NODE_VERSION}-win-x64"
        archive = root / (artifact + ".zip")
        fetch(f"https://nodejs.org/dist/v{NODE_VERSION}/{archive.name}", archive, NODE_ARCHIVE_SHA)
        node = node_dir / "node.exe"
        with ZipFile(archive) as package:
            node.write_bytes(package.read(f"{artifact}/node.exe"))
            license_text = package.read(f"{artifact}/LICENSE")
        assert digest(node) == NODE_EXE_SHA
        old_node = old_dir / "node.exe"
        fetch("https://nodejs.org/dist/v22.22.2/win-x64/node.exe", old_node, OLDER_EXE_SHA)
        assert run(node, "--version").strip() == f"v{NODE_VERSION}"
        assert run(old_node, "--version").strip() == "v22.22.2"
        evidence["node"]["runtime"] = json.loads(run(node, "-p", "JSON.stringify({arch:process.arch,platform:process.platform,sqlite:process.versions.sqlite})"))
        assert evidence["node"]["runtime"]["arch"] == "x64" and evidence["node"]["runtime"]["platform"] == "win32"
        evidence["installers"] = {"uv": run("uv", "--version").strip(),
                                  "pipx": run(manager / "Scripts" / "python.exe", "-I", "-m", "pipx", "--version").strip()}
        archive_members = {}
        for revision, commit in REVISIONS.items():
            version_root = root / revision
            version_root.mkdir()
            wheel = build_core(repo, version_root, commit)
            with ZipFile(wheel) as package:
                archive_members[revision] = {name: hashlib.sha256(package.read(name)).hexdigest()
                                             for name in package.namelist()}
            evidence["wheel_layouts"][revision] = make_variants(wheel, node, license_text, version_root, tool_wheels)
            compare_launchers(version_root, tool_wheels, node, old_node, revision == "candidate", evidence["cases"][revision])
        before = archive_members["base"]
        after = archive_members["candidate"]
        assert before.keys() == after.keys()
        changed = sorted(name for name in before if before[name] != after[name])
        assert set(changed) == CHANGED_MODULES | {f"{CORE_INFO}/RECORD"}, changed
        cases = evidence["cases"]
        assert set(cases["base"]) == set(cases["candidate"]) and len(cases["base"]) == 14
        differences = {key for key in cases["base"] if cases["base"][key] != cases["candidate"][key]}
        assert differences == IMPROVED_CASES, differences
        evidence["source_wheel_changed_members"] = changed
        evidence["comparison"] = {"paired": 14, "improved": sorted(differences), "unchanged": 10}
        evidence["status"] = "passed"
    except Exception as error:
        evidence["status"] = "failed"
        evidence["failure"] = {"kind": type(error).__name__}
        raise
    finally:
        result_file.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
