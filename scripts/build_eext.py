"""Pack ``eda_extension/`` into ``board-agent.eext`` and verify the result.

The ``.eext`` package is a plain ZIP holding ``extension.json`` and
``dist/index.js``.  After packing, the script re-opens the archive and checks
that both members are byte-identical to the sources, so a stale package can
never ship.

    python -X utf8 scripts/build_eext.py            # build + verify
    python -X utf8 scripts/build_eext.py --check    # verify only, never write
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "eda_extension"
PACKAGE = SOURCE / "board-agent.eext"
BUNDLED_PACKAGE = ROOT / "board_agent" / "bundled" / "board-agent.eext"
MEMBERS = (
    "extension.json",
    "dist/index.js",
    "images/logo.png",
    "README.md",
    "CHANGELOG.md",
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build() -> dict:
    missing = [m for m in MEMBERS if not (SOURCE / m).is_file()]
    if missing:
        raise SystemExit("缺少扩展源文件：" + "、".join(missing))
    with zipfile.ZipFile(PACKAGE, "w", zipfile.ZIP_DEFLATED) as archive:
        for member in MEMBERS:
            archive.write(SOURCE / member, member)
    BUNDLED_PACKAGE.parent.mkdir(parents=True, exist_ok=True)
    BUNDLED_PACKAGE.write_bytes(PACKAGE.read_bytes())
    return verify()


def verify() -> dict:
    if not PACKAGE.is_file():
        raise SystemExit(f"{PACKAGE} 不存在，请先打包。")
    report = {"package": str(PACKAGE.relative_to(ROOT)), "members": {}}
    with zipfile.ZipFile(PACKAGE) as archive:
        names = set(archive.namelist())
        if set(MEMBERS) - names:
            raise SystemExit("扩展包缺少成员：" + "、".join(sorted(set(MEMBERS) - names)))
        for member in MEMBERS:
            packed = archive.read(member)
            source = (SOURCE / member).read_bytes()
            report["members"][member] = {
                "packed_sha256": _sha(packed),
                "source_sha256": _sha(source),
                "identical": packed == source,
            }
    manifest = json.loads((SOURCE / "extension.json").read_text(encoding="utf-8"))
    report["version"] = manifest["version"]
    report["engines"] = manifest["engines"]
    report["menus"] = sorted(
        item["registerFn"]
        for group in manifest["headerMenus"].values()
        for entry in group for item in entry.get("menuItems", []))
    report["bundled_identical"] = (
        BUNDLED_PACKAGE.is_file() and BUNDLED_PACKAGE.read_bytes() == PACKAGE.read_bytes()
    )
    report["ok"] = all(m["identical"] for m in report["members"].values()) and report["bundled_identical"]
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="打包并核验 board-agent.eext")
    parser.add_argument("--check", action="store_true", help="只核验，不重新打包")
    args = parser.parse_args()
    report = verify() if args.check else build()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["ok"]:
        print("扩展包与源码不一致，请重新打包。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
