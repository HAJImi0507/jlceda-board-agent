"""Read exported projects and capture files without changing the originals.

Everything here is deterministic and read-only.  Design files go through the
unified :mod:`board_agent.eda_parser` kernel so that the CLI, the web desk and
the agent tool loop all see exactly the same board model.
"""
import csv
import hashlib
import io
import json
import math
import statistics
from pathlib import Path

from .eda_parser import AmbiguousDesignator, parse_path

TIME_FACTORS = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "µs": 1e-6, "ns": 1e-9}
VALUE_FACTORS = {"V": 1.0, "mV": 1e-3, "logic": 1.0}
STANDARD_BAUDS = (9600, 19200, 38400, 57600, 115200, 921600)
UNIT_TOKENS = {
    "time": ("s", "ms", "us", "µs", "ns", "sec", "second"),
    "volt": ("v", "mv", "uv", "volt"),
}


def number(value):
    if isinstance(value, bool):
        raise ValueError("需要数值，收到布尔值")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("读数必须是有限数值")
    return result


def _header_unit(column):
    """Unit token embedded in a column header such as ``time_ms`` or ``vin (V)``."""
    token = str(column or "").strip().lower()
    for group in UNIT_TOKENS.values():
        for unit in group:
            if token.endswith("_" + unit) or token.endswith("(" + unit + ")") \
                    or token.endswith("[" + unit + "]") or token == unit:
                return unit
    return None


def project_evidence(base, case):
    """Resolve the declared probe points against one board of one project."""
    path = Path(base) / case["project"]
    ir = parse_path(path)
    board = case["board"]
    documents = ir.documents_for(board)
    if not documents:
        available = "、".join(ir.board_names()) or "无"
        raise ValueError(f"工程中没有板 {board}，可用的板：{available}")
    pcb_docs = [d for d in documents if d.domain == "PCB"]
    if not pcb_docs:
        raise ValueError(f"板 {board} 没有可读的 PCB 文档")
    pcb = pcb_docs[0]
    sheets = [d.uuid for d in documents if d.domain in ("SCH", "SCH_PAGE")]
    if not sheets:
        raise ValueError("所选板缺少原理图页")
    objects = {}
    for label, (ref, pin) in case["points"].items():
        try:
            pad = ir.resolve_pad_in_doc(pcb, ref, str(pin))
        except AmbiguousDesignator as exc:
            raise ValueError(f"测点 {label} 无法唯一确定：{exc}") from exc
        items = [t.id for t in pcb.traces if t.net == pad["net"]]
        items += [v.id for v in pcb.vias if v.net == pad["net"]]
        objects[label] = {"pad": f"{ref}-{pin}", "net": pad["net"],
                          "component_id": pad["id"], "pad_id": pad["pad_id"],
                          "trace_via_ids": items}
    pcb_ref = (pcb.identity or {}).get("archive_member") or f"{pcb.title or pcb.uuid}.epcb2"
    return {"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "board": board, "pcb": pcb_ref, "pcb_uuid": pcb.uuid, "sheets": sheets,
            "units": pcb.units, "format_version": pcb.format_version,
            "identity": pcb.identity, "warnings": list(ir.warnings) + list(pcb.warnings),
            "points": objects}


def _open_csv(path):
    """Open a capture with the same encoding and delimiter rules as the desk."""
    raw = path.read_bytes()
    text = None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode("utf-8", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    return io.StringIO(text), dialect


def _read_series(path, spec):
    times, values = [], []
    previous = -math.inf
    source, dialect = _open_csv(path)
    with source:
        reader = csv.DictReader(source, dialect=dialect)
        for column in (spec["time"], spec["channel"]):
            if column not in (reader.fieldnames or []):
                raise ValueError(f"{path.name} 缺少列 {column}")
        for row in reader:
            t = number(row[spec["time"]])
            if t <= previous:
                raise ValueError(f"{path.name} 时间列必须严格递增")
            previous = t
            times.append(t)
            values.append(number(row[spec["channel"]]))
    return times, values


def _uart_analysis(times, values):
    edges = [(times[i], values[i]) for i in range(1, len(times)) if values[i] != values[i - 1]]
    out = {}
    if len(edges) < 2:
        return out
    intervals = [b[0] - a[0] for a, b in zip(edges, edges[1:])]
    shortest = min(intervals)
    if shortest > 0:
        estimate = 1 / shortest
        candidates = sorted(
            ({"baud": rate, "error_pct": round(abs(estimate / rate - 1) * 100, 3)}
             for rate in STANDARD_BAUDS), key=lambda c: c["error_pct"])
        out.update(shortest_pulse_us=shortest * 1e6, baud_estimate=estimate,
                   baud_candidates=candidates[:3])
    # The declared stimulus is 0x55, 8N1: start through stop gives ten alternating edges.
    for i in range(len(edges) - 9):
        frame = edges[i:i + 10]
        if frame[0][1] != 0:
            continue
        spans = [b[0] - a[0] for a, b in zip(frame, frame[1:])]
        bit = statistics.median(spans)
        if any(abs(dt / bit - 1) > .10 for dt in spans):
            continue
        stop_end = edges[i + 10][0] if i + 10 < len(edges) else times[-1]
        if stop_end - frame[-1][0] < .85 * bit:
            continue
        idle_before = frame[0][0] - (edges[i - 1][0] if i else times[0])
        if idle_before < .85 * bit:
            continue
        out.update(bit_us=bit * 1e6, baud=1 / bit, frame="0x55 / 8N1",
                   frame_start_s=frame[0][0], idle_before_frame_us=idle_before * 1e6)
        break
    return out


def capture(base, spec, task="auto"):
    """Read an inclusive time window. Headers, units and probe identity are explicit.

    ``task`` selects the analysis: ``auto`` decides from the declared unit,
    ``dc`` / ``ripple`` / ``uart`` force one.  A missing time or value unit is
    reported as ``missing_units`` instead of silently producing unitless numbers.
    """
    path = Path(base) / spec["file"]
    declared_time = spec.get("time_unit")
    declared_unit = spec.get("unit")
    missing = []
    if not declared_time:
        missing.append({"field": "time_unit", "column": spec.get("time"),
                        "header_unit": _header_unit(spec.get("time"))})
    if not declared_unit:
        missing.append({"field": "unit", "column": spec.get("channel"),
                        "header_unit": _header_unit(spec.get("channel"))})
    meta = {"file": spec["file"], "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "channel": spec["channel"], "point": spec.get("point"),
            "time_column": spec["time"]}
    if missing:
        meta["missing_units"] = missing
        meta["warning"] = ("缺少时间或电压单位声明，未输出任何数值；"
                           "请在 captures 中补齐 time_unit 与 unit，或改用带单位的列名。")
        return meta
    time_factor = TIME_FACTORS[declared_time]
    factor = VALUE_FACTORS[declared_unit]
    start, end = map(number, spec["window"])
    if start >= end:
        raise ValueError("时间窗起点应小于终点")
    all_times, all_values = _read_series(path, spec)
    pairs = [(t, v) for t, v in zip(all_times, all_values) if start <= t <= end]
    if len(pairs) < 2:
        raise ValueError(f"{path.name} 选窗至少需要两个样本")
    times = [t * time_factor for t, _ in pairs]
    values = [v * factor for _, v in pairs]
    meta.update(unit=declared_unit, window=[start, end], time_unit=declared_time,
                samples=len(values))
    step = statistics.median([b - a for a, b in zip(times, times[1:])])
    meta.update(sample_interval_s=step,
                actual_sample_rate_Hz=round(1 / step, 3) if step > 0 else None,
                window_duration_s=round(times[-1] - times[0], 9))
    mode = task if task in ("dc", "ripple", "uart") else (
        "uart" if declared_unit == "logic" else "dc")
    meta["task"] = mode
    if mode != "uart":
        meta.update(mean_V=statistics.fmean(values), vpp_mV=(max(values) - min(values)) * 1000,
                    rms_mV=statistics.fmean([v * v for v in values]) ** .5 * 1000)
        if mode == "ripple":
            declared_rate = spec.get("sample_rate_Hz")
            if declared_rate:
                meta["declared_sample_rate_Hz"] = declared_rate
                meta["sample_rate_mismatch_pct"] = round(
                    abs(meta["actual_sample_rate_Hz"] / declared_rate - 1) * 100, 3)
        return meta
    if any(v not in (0, 1) for v in values):
        raise ValueError("逻辑通道只接受 0 和 1")
    meta.update(_uart_analysis(times, values))
    return meta


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))
