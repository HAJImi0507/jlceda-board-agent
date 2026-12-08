"""Read exported projects and capture files without changing the originals."""
import csv
import hashlib
import json
import math
import statistics
import zipfile
from pathlib import Path


def number(value):
    if isinstance(value, bool):
        raise ValueError("需要数值，收到布尔值")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("读数必须是有限数值")
    return result


def project_evidence(base, case):
    path = base / case["project"]
    with zipfile.ZipFile(path) as archive:
        board = json.loads(archive.read("project.json"))["boards"][case["board"]]
        pcb = f"PCB/{board['pcb']}.epcb"
        sheets = [n for n in archive.namelist()
                  if n.startswith(f"SHEET/{board['schematic']}/") and n.endswith(".esch")]
        if not sheets or not all(archive.getinfo(n).file_size for n in sheets):
            raise ValueError("所选板缺少原理图页")
        rows = [json.loads(line) for line in archive.read(pcb).splitlines() if line.strip()]
    refs = {r[3]: r[8] for r in rows if r[0] == "ATTR" and r[7] == "Designator"}
    pads = {(refs[r[1]], str(r[2])): r[3] for r in rows if r[0] == "PAD_NET" and r[1] in refs}
    objects = {}
    for label, (ref, pin) in case["points"].items():
        net = pads.get((ref, str(pin)))
        if not net:
            raise ValueError(f"请核对 {label} 的测点映射：{ref}-{pin} 在所选 PCB 无已连接焊盘")
        items = [r for r in rows if r[0] in ("LINE", "VIA") and r[3] == net]
        objects[label] = {"pad": f"{ref}-{pin}", "net": net, "trace_via_ids": [r[1] for r in items]}
    return {"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "board": case["board"], "pcb": pcb, "sheets": sheets, "points": objects}


def capture(base, spec):
    """Read an inclusive time window. Headers, units and probe identity are explicit."""
    path = base / spec["file"]
    time_factor = {"s": 1, "ms": 1e-3, "us": 1e-6}[spec["time_unit"]]
    unit = spec["unit"]
    factor = {"V": 1, "mV": .001, "logic": 1}[unit]
    start, end = map(number, spec["window"])
    if start >= end:
        raise ValueError("时间窗起点应小于终点")
    times, values = [], []
    previous = -math.inf
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        for column in (spec["time"], spec["channel"]):
            if column not in (reader.fieldnames or []):
                raise ValueError(f"{path.name} 缺少列 {column}")
        for row in reader:
            t = number(row[spec["time"]])
            if t <= previous:
                raise ValueError(f"{path.name} 时间列必须严格递增")
            previous = t
            if start <= t <= end:
                times.append(t * time_factor)
                values.append(number(row[spec["channel"]]) * factor)
    if len(values) < 2:
        raise ValueError(f"{path.name} 选窗至少需要两个样本")
    meta = {"file": spec["file"], "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "channel": spec["channel"], "point": spec["point"], "unit": unit,
            "window": [start, end], "time_unit": spec["time_unit"], "samples": len(values)}
    if unit != "logic":
        meta.update(mean_V=statistics.fmean(values), vpp_mV=(max(values)-min(values))*1000)
        return meta
    if any(v not in (0, 1) for v in values):
        raise ValueError("逻辑通道只接受 0 和 1")
    edges = [(times[i], values[i]) for i in range(1, len(times)) if values[i] != values[i-1]]
    # The declared stimulus is 0x55, 8N1: start through stop gives ten alternating edges.
    for i in range(len(edges)-9):
        frame = edges[i:i+10]
        if frame[0][1] != 0:
            continue
        intervals = [b[0]-a[0] for a,b in zip(frame, frame[1:])]
        bit = statistics.median(intervals)
        if any(abs(dt/bit-1) > .10 for dt in intervals):
            continue
        stop_end = edges[i+10][0] if i+10 < len(edges) else times[-1]
        if stop_end-frame[-1][0] < .85*bit:
            continue
        meta.update(bit_us=bit*1e6, baud=1/bit, frame="0x55 / 8N1",
                    frame_start_s=frame[0][0])
        break
    return meta
