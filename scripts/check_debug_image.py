"""Cross-check local source mappings with an installed ARM GNU toolchain.

Only the supplied minimal pulse.c test fixture is compiled. It is never run.
"""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from board_agent.debug_image import parse_debug_image  # noqa: E402


def check(bin_dir, version, fixture_dir=None):
    with tempfile.TemporaryDirectory() as work:
        folder = Path(work)

        def tool(name, *args):
            command = str(bin_dir / ("arm-none-eabi-" + name))
            return subprocess.check_output([command, *args], cwd=folder, encoding="utf8", errors="replace")

        shutil.copyfile(ROOT / "examples/I/pulse.c", folder / "pulse.c")
        tool("gcc", "-mcpu=cortex-m3", "-mthumb", "-O0", "-g", "-gdwarf-" + str(version),
             "-fdebug-prefix-map=" + str(folder) + "=.", "-ffile-prefix-map=" + str(folder) + "=.",
             "-fno-record-gcc-switches", "-nostdlib",
             "-Wl,-e,sample_window,-Ttext=0x08004000,--build-id=sha1", "pulse.c", "-o", "pulse.elf")
        binary = (folder / "pulse.elf").read_bytes()
        image = parse_debug_image("E1", "pulse.elf", binary)
        asm = tool("objdump", "-d", "pulse.elf")
        code = re.findall(r"^\s*([0-9a-f]+):\s+[0-9a-f]+\s+(?:[0-9a-f]{4}\s+)?([a-z][\w.]+)\s+", asm, re.M)
        addresses = [int(a, 16) for a, _ in code]
        assert addresses and image["rows"], image["notes"]
        truth = tool("addr2line", "-e", "pulse.elf", "-f", *map(hex, addresses)).splitlines()
        for idx, pc in enumerate(addresses):
            line = int(truth[2 * idx + 1].split(":")[-1].split()[0])
            hits = [(r[2], r[3]) for r in image["rows"] if r[0] <= pc < r[1]]
            assert hits == [("pulse.c", line)], (hex(pc), hits, line)
            names = [s["name"] for s in image["symbols"] if s["addr"] <= pc < s["addr"] + s["size"]]
            assert names == [truth[2 * idx]], (hex(pc), names, truth[2 * idx])
        print(f"DWARF {version} · {len(addresses)} instruction addresses checked")
        if fixture_dir and version == 5:
            pc = next(int(a, 16) for a, ins in code if ins == "udiv")
            assert b"Users" not in binary and str(folder).encode() not in binary
            snapshot = {"build_id": image["gnu_build_id"], "run_id": "pulse-demo-1",
                        "registers": {"CFSR": "0x02000000", "HFSR": "0x40000000",
                                      "PC": f"0x{pc:08X}", "LR": "0xFFFFFFF9"}}
            fixture_dir.mkdir(exist_ok=False)
            (fixture_dir / "pulse.elf").write_bytes(binary)
            (fixture_dir / "fault.snapshot.json").write_text(json.dumps(snapshot, indent=2) + "\n", "utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bin_dir", type=Path, help="GNU Arm Embedded bin directory")
    parser.add_argument("--fixture-dir", type=Path, help="Optional new folder for a synthetic fault fixture")
    args = parser.parse_args()
    for v in (2, 3, 4, 5):
        check(args.bin_dir.resolve(), v, args.fixture_dir)
