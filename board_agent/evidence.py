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
VALUE_FACTORS = {"V": 1.0, "mV": 1e-3, "uV": 1e-6, "µV": 1e-6, "logic": 1.0}
STANDARD_BAUDS = (9600, 19200, 38400, 57600, 115200, 921600)
UNIT_TOKENS = {
    "time": ("s", "ms", "us", "µs", "ns", "sec", "second", "seconds"),
    "volt": ("v", "mv", "uv", "µv", "volt", "volts"),
}
TIME_ALIASES = {"s": "s", "sec": "s", "second": "s", "seconds": "s",
                "ms": "ms", "us": "us", "µs": "us", "ns": "ns"}
VALUE_ALIASES = {"v": "V", "volt": "V", "volts": "V",
                 "mv": "mV", "uv": "uV", "µv": "uV", "logic": "logic"}


def normalize_time_unit(unit):
    if unit is None:
        return None
    key = str(unit).strip().lower()
    return TIME_ALIASES.get(key, unit)


def normalize_value_unit(unit):
    if unit is None:
        return None
    key = str(unit).strip().lower()
    return VALUE_ALIASES.get(key, unit)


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


def _clean_unit_cell(cell):
    token = str(cell or "").strip()
    if len(token) >= 2 and ((token[0] == "(" and token[-1] == ")")
                            or (token[0] == "[" and token[-1] == "]")):
        token = token[1:-1].strip()
    return token


def _unit_row_tokens(cells):
    """Return canonical unit per cell if ``cells`` is a pure scope unit row, else None."""
    if len(cells) < 2:
        return None
    units = []
    recognized = 0
    for idx, cell in enumerate(cells):
        raw = _clean_unit_cell(cell)
        if not raw:
            units.append(None)
            continue
        low = raw.lower()
        if idx == 0 and low in TIME_ALIASES:
            units.append(TIME_ALIASES[low])
            recognized += 1
        elif idx > 0 and low in VALUE_ALIASES:
            units.append(VALUE_ALIASES[low])
            recognized += 1
        else:
            return None
    return units if recognized >= 2 else None


def _is_numeric_row(cells, expected_len):
    if len(cells) != expected_len or expected_len < 2:
        return False
    for cell in cells:
        s = str(cell).strip()
        if not s:
            return False
        try:
            v = float(s)
        except ValueError:
            return False
        if not math.isfinite(v):
            return False
    return True


def _decode_csv_text(raw: bytes) -> tuple[str, str]:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8/replace"


def parse_csv_table(raw: bytes) -> dict:
    """Parse oscilloscope/logic-analyzer CSV, tolerating leading metadata and unit rows.

    Leading blank lines, ``#`` comment lines, and scope preamble lines before the
    column header are skipped.  Once the header row is found, all subsequent rows
    are preserved strictly so malformed data rows are never silently dropped.
    """
    text, encoding = _decode_csv_text(raw)
    lines = text.splitlines()
    # Pick delimiter using the lower/data-bearing lines so key=value preambles
    # do not confuse csv.Sniffer.
    non_comment = [ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]
    sample = "\n".join(non_comment[-32:]) if len(non_comment) > 6 else "\n".join(non_comment[:32])
    try:
        dialect = csv.Sniffer().sniff(sample[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel

    parsed_rows = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            parsed_rows.append([])
            continue
        if stripped.startswith("#"):
            parsed_rows.append(["#COMMENT#"])
            continue
        row = next(csv.reader([raw_line], dialect), [])
        # Strip trailing empty cell caused by trailing delimiter in some scope exports
        # (e.g. Rigol "X,CH1,") consistently across header and data rows.
        while len(row) > 2 and row[-1] == "":
            row.pop()
        parsed_rows.append([c.strip() for c in row])

    # Search for a valid header row followed immediately by numeric data or a unit row + numeric data.
    header_idx = None
    unit_row = None
    max_scan = min(len(parsed_rows), 40)
    for idx in range(max_scan):
        row = parsed_rows[idx]
        if not row or row == ["#COMMENT#"] or len(row) < 2:
            continue
        if _is_numeric_row(row, len(row)):
            # Pure numeric row without header -> stop preamble scan and fall back
            break
        nxt_idx = idx + 1
        while nxt_idx < len(parsed_rows) and (not parsed_rows[nxt_idx] or parsed_rows[nxt_idx] == ["#COMMENT#"]):
            nxt_idx += 1
        if nxt_idx >= len(parsed_rows):
            continue
        nxt = parsed_rows[nxt_idx]
        if _is_numeric_row(nxt, len(row)):
            header_idx = idx
            data_start = nxt_idx
            break
        u_tokens = _unit_row_tokens(nxt)
        if u_tokens is not None and len(nxt) == len(row):
            aft_idx = nxt_idx + 1
            while aft_idx < len(parsed_rows) and (not parsed_rows[aft_idx] or parsed_rows[aft_idx] == ["#COMMENT#"]):
                aft_idx += 1
            if aft_idx < len(parsed_rows) and _is_numeric_row(parsed_rows[aft_idx], len(row)):
                header_idx = idx
                unit_row = u_tokens
                data_start = aft_idx
                break

    if header_idx is None:
        # Fallback: first non-empty non-comment row is header so malformed CSVs
        # keep exact original validation errors instead of silently disappearing.
        first_idx = next((i for i, r in enumerate(parsed_rows) if r and r != ["#COMMENT#"]), None)
        if first_idx is None:
            return {"headers": [], "unit_row": None, "rows": [],
                    "encoding": encoding, "skipped_preamble": 0}
        header_idx = first_idx
        data_start = first_idx + 1
        if data_start < len(parsed_rows) and len(parsed_rows[data_start]) == len(parsed_rows[header_idx]):
            u_tokens = _unit_row_tokens(parsed_rows[data_start])
            if u_tokens is not None:
                unit_row = u_tokens
                data_start += 1

    headers = parsed_rows[header_idx]
    data_rows = [r for r in parsed_rows[data_start:] if r and r != ["#COMMENT#"]]
    return {
        "headers": headers,
        "unit_row": unit_row,
        "rows": data_rows,
        "encoding": encoding,
        "skipped_preamble": header_idx,
    }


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
    if path.is_dir():
        digest = hashlib.sha256()
        for child in sorted(p for p in path.rglob("*") if p.is_file()):
            rel = child.relative_to(path).as_posix().encode("utf-8")
            digest.update(rel + b"\0" + hashlib.sha256(child.read_bytes()).digest())
        proj_sha = digest.hexdigest()
    else:
        proj_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"file": path.name, "sha256": proj_sha,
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
    table = parse_csv_table(path.read_bytes())
    headers = table["headers"]
    for column in (spec["time"], spec["channel"]):
        if column not in headers:
            raise ValueError(f"{path.name} 缺少列 {column}")
    t_idx = headers.index(spec["time"])
    v_idx = headers.index(spec["channel"])
    times, values = [], []
    previous = -math.inf
    for row in table["rows"]:
        if len(row) != len(headers):
            raise ValueError(f"{path.name} 列数不一致")
        t = number(row[t_idx])
        if t <= previous:
            raise ValueError(f"{path.name} 时间列必须严格递增")
        previous = t
        times.append(t)
        values.append(number(row[v_idx]))
    return times, values, table


def _percentile(sorted_vals, pct):
    if not sorted_vals:
        return 0.0
    pos = (len(sorted_vals) - 1) * pct
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def _binarize_voltage_for_uart(values):
    """Convert analog UART voltage samples (in V) to 0/1 using robust hysteresis."""
    ordered = sorted(values)
    v_low = _percentile(ordered, 0.05)
    v_high = _percentile(ordered, 0.95)
    swing = v_high - v_low
    if swing < 0.8:
        return None, {"v_low_V": round(v_low, 4), "v_high_V": round(v_high, 4),
                      "swing_V": round(swing, 4)}
    low_th = v_low + 0.35 * swing
    high_th = v_low + 0.65 * swing
    mid = (v_low + v_high) / 2.0
    state = 1 if values[0] >= mid else 0
    logic = [state]
    for v in values[1:]:
        if state == 0 and v >= high_th:
            state = 1
        elif state == 1 and v <= low_th:
            state = 0
        logic.append(state)
    return logic, {
        "binarized_from_voltage": True,
        "threshold_V": round(mid, 4),
        "v_low_V": round(v_low, 4),
        "v_high_V": round(v_high, 4),
    }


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
    raw_bytes = path.read_bytes()
    table = parse_csv_table(raw_bytes)
    headers = table["headers"]
    unit_row = table["unit_row"]
    row_time_unit = None
    row_val_unit = None
    if unit_row and spec.get("time") in headers:
        row_time_unit = unit_row[headers.index(spec["time"])]
    if unit_row and spec.get("channel") in headers:
        row_val_unit = unit_row[headers.index(spec["channel"])]

    declared_time = spec.get("time_unit") or row_time_unit
    declared_unit = spec.get("unit") or row_val_unit
    missing = []
    if not declared_time:
        missing.append({"field": "time_unit", "column": spec.get("time"),
                        "header_unit": _header_unit(spec.get("time"))})
    if not declared_unit:
        missing.append({"field": "unit", "column": spec.get("channel"),
                        "header_unit": _header_unit(spec.get("channel"))})
    meta = {"file": spec["file"], "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "channel": spec["channel"], "point": spec.get("point"),
            "time_column": spec["time"]}
    if table["skipped_preamble"]:
        meta["skipped_preamble_lines"] = table["skipped_preamble"]
    if missing:
        meta["missing_units"] = missing
        meta["warning"] = ("缺少时间或电压单位声明，未输出任何数值；"
                           "请在 captures 中补齐 time_unit 与 unit，或在网页端单位设置中补选。")
        return meta
    norm_t_decl = normalize_time_unit(declared_time)
    norm_v_decl = normalize_value_unit(declared_unit)
    hdr_t = _header_unit(spec.get("time"))
    if hdr_t and hdr_t in TIME_ALIASES and str(norm_t_decl).lower() in TIME_ALIASES \
            and TIME_ALIASES[hdr_t] != TIME_ALIASES[str(norm_t_decl).lower()]:
        raise ValueError(
            f"时间列 {spec.get('time')} 表头单位（{hdr_t}）与声明单位（{declared_time}）冲突")
    if row_time_unit and str(norm_t_decl).lower() in TIME_ALIASES \
            and TIME_ALIASES[row_time_unit.lower()] != TIME_ALIASES[str(norm_t_decl).lower()]:
        raise ValueError(
            f"时间列 {spec.get('time')} 单位行（{row_time_unit}）与声明单位（{declared_time}）冲突")
    hdr_v = _header_unit(spec.get("channel"))
    if hdr_v and hdr_v in VALUE_ALIASES:
        if norm_v_decl != VALUE_ALIASES[hdr_v]:
            raise ValueError(
                f"数值列 {spec.get('channel')} 表头单位（{hdr_v}）与声明单位（{declared_unit}）冲突")
    if row_val_unit and row_val_unit.lower() in VALUE_ALIASES:
        if norm_v_decl != VALUE_ALIASES[row_val_unit.lower()]:
            raise ValueError(
                f"数值列 {spec.get('channel')} 单位行（{row_val_unit}）与声明单位（{declared_unit}）冲突")
    if norm_v_decl == "logic" and task in ("dc", "ripple"):
        raise ValueError("逻辑通道（0/1）不能按电压 DC 或纹波模式计算")
    time_factor = TIME_FACTORS[norm_t_decl]
    factor = VALUE_FACTORS[norm_v_decl]
    start, end = map(number, spec["window"])
    if start >= end:
        raise ValueError("时间窗起点应小于终点")
    all_times, all_values, _ = _read_series(path, spec)
    pairs = [(t, v) for t, v in zip(all_times, all_values) if start <= t <= end]
    if len(pairs) < 2:
        raise ValueError(f"{path.name} 选窗至少需要两个样本")
    times = [t * time_factor for t, _ in pairs]
    values = [v * factor for _, v in pairs]
    meta.update(unit=norm_v_decl, window=[start, end], time_unit=norm_t_decl,
                samples=len(values))
    step = statistics.median([b - a for a, b in zip(times, times[1:])])
    meta.update(sample_interval_s=step,
                actual_sample_rate_Hz=round(1 / step, 3) if step > 0 else None,
                window_duration_s=round(times[-1] - times[0], 9))
    mode = task if task in ("dc", "ripple", "uart") else (
        "uart" if norm_v_decl == "logic" else "dc")
    meta["task"] = mode
    if mode != "uart":
        vmin, vmax = min(values), max(values)
        mean_v = statistics.fmean(values)
        vpp_mv = (vmax - vmin) * 1000
        meta.update(mean_V=mean_v, min_V=vmin, max_V=vmax, vpp_mV=vpp_mv,
                    rms_mV=statistics.fmean([v * v for v in values]) ** .5 * 1000)
        if len(values) >= 8:
            q = max(2, len(values) // 4)
            drift = statistics.fmean(values[-q:]) - statistics.fmean(values[:q])
            meta["dc_drift_V"] = round(drift, 4)
        if vpp_mv < 10.0:
            meta["stuck_state"] = "stuck_low" if abs(mean_v) < 0.05 else "stuck_high"
        elif vpp_mv >= 200.0:
            mid = (vmin + vmax) / 2.0
            rising = [times[i] for i in range(1, len(values))
                      if values[i - 1] < mid <= values[i]]
            high_count = sum(1 for v in values if v >= mid)
            meta["duty_cycle_pct"] = round(high_count / len(values) * 100.0, 2)
            if len(rising) >= 2:
                periods = [b - a for a, b in zip(rising, rising[1:]) if b > a]
                if periods:
                    period = statistics.median(periods)
                    if period > 0:
                        meta["estimated_freq_Hz"] = round(1.0 / period, 3)
        if mode == "ripple":
            declared_rate = spec.get("sample_rate_Hz")
            if declared_rate:
                meta["declared_sample_rate_Hz"] = declared_rate
                meta["sample_rate_mismatch_pct"] = round(
                    abs(meta["actual_sample_rate_Hz"] / declared_rate - 1) * 100, 3)
        return meta
    if norm_v_decl == "logic":
        if any(v not in (0, 1) for v in values):
            raise ValueError("逻辑通道只接受 0 和 1")
        logic_values = values
    else:
        logic_values, bin_info = _binarize_voltage_for_uart(values)
        meta.update(bin_info)
        if logic_values is None:
            mean_v = statistics.fmean(values)
            meta["binarized_from_voltage"] = False
            meta["edge_count"] = 0
            meta["stuck_state"] = "stuck_low" if abs(mean_v) < 0.4 else "stuck_high"
            meta["uart_note"] = "电压摆幅小于 0.8 V，未满足数字电平二值化条件，按常高/常低处理。"
            return meta
    uart_info = _uart_analysis(times, logic_values)
    edges = [i for i in range(1, len(logic_values)) if logic_values[i] != logic_values[i - 1]]
    meta["edge_count"] = len(edges)
    if not edges:
        meta["stuck_state"] = "stuck_high" if logic_values[0] == 1 else "stuck_low"
    meta.update(uart_info)
    return meta


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))
