"""Build an offline-capable Windows folder from the same data allowlist as the wheel.

Run with Python 3.11+, PyInstaller 6, Pillow and PyMuPDF in an isolated build
environment. Use PyMuPDF >=1.24.3,<2 for the lightweight build. The output directory must be new. No project sessions are copied.
"""
from __future__ import annotations

import argparse
from importlib import metadata
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def data_files():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["tool"]["setuptools"]
    for package, patterns in config["package-data"].items():
        target = Path(*package.split("."))
        source = ROOT / config["package-dir"].get(package, target)
        for pattern in patterns:
            matches = sorted(source.glob(pattern))
            if not matches:
                raise FileNotFoundError(source / pattern)
            for f in matches:
                if not f.is_file() or not f.resolve().is_relative_to(ROOT):
                    raise ValueError(f"打包清单路径有误 {f.name}")
                yield f, target / f.relative_to(source)


def include_notices(dest):
    notices = dest / "licenses"
    notices.mkdir()
    shutil.copy2(ROOT / "LICENSE", notices / "BoardAgent.txt")
    python_license = Path(sys.base_prefix) / "LICENSE.txt"
    if python_license.is_file():
        shutil.copy2(python_license, notices / "Python.txt")
    versions = [f"Python {sys.version.split()[0]}"]
    for name in ("PyInstaller", "Pillow", "PyMuPDF"):
        dist = metadata.distribution(name)
        versions.append(f"{name} {dist.version}")
        for file in dist.files or ():
            if (".dist-info" in str(file) and
                    file.name.lower().startswith(("license", "copying", "notice", "authors"))):
                shutil.copy2(dist.locate_file(file), notices / (name + "-" + file.name))
    (notices / "versions.txt").write_text("\n".join(versions) + "\n", encoding="utf-8")


def build(destination):
    if os.name != "nt":
        raise RuntimeError("请在 Windows 上构建 Windows 版。")
    if destination.exists():
        raise FileExistsError(f"请选择新的输出目录，保留已有版本 {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="board-build-", dir=destination.parent) as temp:
        root = Path(temp)
        assets = root / "resources"
        for src, rel in data_files():
            target = assets / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--onedir", "--console", "--noupx",
            "--name", "BoardAgent", "--log-level", "WARN",
            "--workpath", str(root / "work"), "--distpath", str(root / "out"),
            "--specpath", str(root), "--paths", str(ROOT),
            "--add-data", f"{assets}{os.pathsep}.", "--collect-all", "pymupdf",
            "--exclude-module", "onnxruntime", "--exclude-module", "numpy",
            str(ROOT / "scripts" / "desktop_entry.py")], check=True, cwd=root)
        folder = root / "out" / "BoardAgent"
        include_notices(folder)
        shutil.copy2(ROOT / "board_agent/bundled/board-agent.eext", folder / "board-agent.eext")
        shutil.copy2(ROOT / "docs/便携版使用说明.md", folder / "使用说明.md")
        shutil.copy2(ROOT / "docs/首板实测与返修-2.8.md", folder / "首板实测与返修-2.8.md")
        shutil.copy2(ROOT / "docs/证据体检与盲测回放-2.9.md", folder / "证据体检与盲测回放-2.9.md")
        subprocess.run([str(folder / "BoardAgent.exe"), "--blind", "--seed", "20261228"],
                       cwd=folder, stdout=subprocess.DEVNULL, check=True, timeout=120)
        subprocess.run([str(folder / "BoardAgent.exe"), "--self-test"], cwd=folder,
                       check=True, timeout=180)
        folder.rename(destination)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="构建并验证 Board Agent Windows 便携目录")
    parser.add_argument("output", type=Path, help="未使用的输出目录")
    print(build(parser.parse_args().output.resolve()))
