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
import re
import statistics
from pathlib import Path

from .eda_parser import AmbiguousDesignator, parse_path

TIME_FACTORS = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "µs": 1e-6, "ns": 1e-9}
VALUE_FACTORS = {"V": 1.0, "mV": 1e-3, "uV": 1e-6, "µV": 1e-6, "logic": 1.0}
STANDARD_BAUDS = (9600, 19200, 38400, 57600, 115200, 921600)
UNIT_TOKENS = {
    "time": ("s", "ms", "us", "µs", "ns", "sec", "second", "seconds",
             "millisecond", "milliseconds", "microsecond", "microseconds",
             "nanosecond", "nanoseconds"),
    "volt": ("v", "mv", "uv", "µv", "volt", "volts",
             "millivolt", "millivolts", "microvolt", "microvolts"),
}
TIME_ALIASES = {
    "s": "s", "sec": "s", "second": "s", "seconds": "s",
    "ms": "ms", "msec": "ms", "millisecond": "ms", "milliseconds": "ms",
    "us": "us", "µs": "us", "usec": "us", "microsecond": "us", "microseconds": "us",
    "ns": "ns", "nsec": "ns", "nanosecond": "ns", "nanoseconds": "ns",
}
VALUE_ALIASES = {
    "v": "V", "volt": "V", "volts": "V",
    "mv": "mV", "millivolt": "mV", "millivolts": "mV",
    "uv": "uV", "µv": "uV", "microvolt": "uV", "microvolts": "uV",
    "logic": "logic",
}
SCL_COL_RE = re.compile(r"(?<![a-z0-9])(i2c\d*_)?scl\d*(?![a-z0-9])", re.I)
SDA_COL_RE = re.compile(r"(?<![a-z0-9])(i2c\d*_)?sda\d*(?![a-z0-9])", re.I)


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


def infer_time_unit(column):
    token = str(column or "").strip().lower()
    for suffix, canonical in (
        ("milliseconds", "ms"), ("millisecond", "ms"), ("msec", "ms"),
        ("microseconds", "us"), ("microsecond", "us"), ("usec", "us"),
        ("nanoseconds", "ns"), ("nanosecond", "ns"), ("nsec", "ns"),
        ("seconds", "s"), ("second", "s"), ("sec", "s"),
        ("ns", "ns"), ("us", "us"), ("µs", "us"), ("ms", "ms"), ("s", "s"),
    ):
        if token.endswith("_" + suffix) or token.endswith("(" + suffix + ")") \
                or token.endswith("[" + suffix + "]"):
            return canonical
    return None


def infer_value_unit(column):
    token = str(column or "").strip().lower()
    for suffix, canonical in (
        ("millivolts", "mV"), ("millivolt", "mV"),
        ("microvolts", "uV"), ("microvolt", "uV"),
        ("mv", "mV"), ("uv", "uV"), ("µv", "uV"),
        ("volts", "V"), ("volt", "V"), ("v", "V"),
    ):
        if token.endswith("_" + suffix) or token.endswith("(" + suffix + ")") \
                or token.endswith("[" + suffix + "]"):
            return canonical
    if token in ("tx", "rx", "logic", "d0", "d1", "d2", "d3", "d4", "d5", "d6", "d7"):
        return "logic"
    return None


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


_PREAMBLE_KEYS = {
    "record length", "sample interval", "source", "model", "firmware version",
    "memory length", "trigger point", "horizontal units", "vertical units",
    "x units", "y units", "time units", "waveform type", "channel",
    "vertical scale", "vertical offset", "horizontal scale", "increment", "start",
}


def _detect_instrument(lines, headers=None):
    """Best-effort identification of oscilloscope / logic-analyzer CSV vendor."""
    head_text = "\n".join(lines[:16]).lower()
    # Explicit vendor identifiers first.
    if "rigol" in head_text or ("sequence" in head_text and "increment" in head_text):
        return "rigol"
    if "siglent" in head_text or ("record length" in head_text and "second,volt" in head_text):
        return "siglent"
    if "tektronix" in head_text or "horizontal units" in head_text or "vertical units" in head_text:
        return "tektronix"
    if "keysight" in head_text or "agilent" in head_text:
        return "keysight"
    if "sigrok" in head_text or "pulseview" in head_text:
        return "pulseview"
    if "saleae" in head_text:
        return "saleae"
    # Structural fallbacks when vendor banner is absent.
    if headers and str(headers[0]).strip().lower() == "x-axis":
        return "keysight"
    if any(ln.lstrip().startswith("; ") for ln in lines[:12]):
        return "pulseview"
    if headers and str(headers[0]).strip().lower() == "time [s]":
        return "saleae"
    return None


def _try_parse_tektronix_side_by_side(parsed_rows, encoding, raw_lines):
    """Parse Tektronix 5+ column side-by-side CSV (key,val,,time,volt[,ch2...])."""
    non_empty = [r for r in parsed_rows if r and r != ["#COMMENT#"]]
    if len(non_empty) < 2:
        return None
    # Tektronix side-by-side layout places an empty separator at column 2
    # while columns 3.. carry numeric time + channel samples.
    width = len(non_empty[0])
    if width < 5:
        return None
    sample_check = non_empty[:min(6, len(non_empty))]
    if not all(len(r) == width and r[2] == "" and _is_numeric_row(r[3:], width - 3)
               for r in sample_check):
        return None
    meta = {}
    data_rows = []
    for r in non_empty:
        if len(r) != width or r[2] != "":
            return None
        key = r[0].strip().lower()
        val = r[1].strip()
        if key and val:
            meta[key] = val
        data_rows.append(r[3:])
    n_channels = width - 3 - 1
    source = meta.get("source") or meta.get("channel") or "CH1"
    if n_channels == 1:
        headers = ["TIME", source]
    else:
        headers = ["TIME"] + [f"CH{i}" for i in range(1, n_channels + 1)]
    t_unit = TIME_ALIASES.get(_clean_unit_cell(
        meta.get("horizontal units") or meta.get("x units") or meta.get("time units") or "").lower())
    v_unit = VALUE_ALIASES.get(_clean_unit_cell(
        meta.get("vertical units") or meta.get("y units") or "").lower())
    unit_row = None
    if t_unit or v_unit:
        unit_row = [t_unit] + [v_unit] * n_channels
    return {
        "headers": headers,
        "unit_row": unit_row,
        "rows": data_rows,
        "encoding": encoding,
        "skipped_preamble": 0,
        "instrument_format": "tektronix",
        "reconstructed_time": False,
    }


def _try_parse_rigol_sequence(parsed_rows, idx, encoding):
    """Parse Rigol ``X,CH1[,CH2],Start,Increment`` + ``Sequence,Volt,...`` exports."""
    row = parsed_rows[idx]
    if len(row) < 4:
        return None
    if row[-2].strip().lower() != "start" or row[-1].strip().lower() != "increment":
        return None
    nxt_idx = idx + 1
    while nxt_idx < len(parsed_rows) and (
            not parsed_rows[nxt_idx] or parsed_rows[nxt_idx] == ["#COMMENT#"]):
        nxt_idx += 1
    if nxt_idx >= len(parsed_rows):
        return None
    meta_row = parsed_rows[nxt_idx]
    if len(meta_row) != len(row):
        return None
    if meta_row[0].strip().lower() not in ("sequence", "seq", "index", "point"):
        return None
    try:
        start_s = number(meta_row[-2])
        inc_s = number(meta_row[-1])
    except ValueError:
        return None
    if inc_s <= 0:
        return None
    val_units = []
    for cell in meta_row[1:-2]:
        token = _clean_unit_cell(cell).lower()
        if token not in VALUE_ALIASES:
            return None
        val_units.append(VALUE_ALIASES[token])
    if not val_units:
        return None
    data_cols = len(row) - 2
    aft_idx = nxt_idx + 1
    while aft_idx < len(parsed_rows) and (
            not parsed_rows[aft_idx] or parsed_rows[aft_idx] == ["#COMMENT#"]):
        aft_idx += 1
    if aft_idx >= len(parsed_rows):
        return None
    first_data = parsed_rows[aft_idx][:data_cols]
    if not _is_numeric_row(first_data, data_cols):
        return None
    headers = list(row[:-2])
    unit_row = ["s"] + val_units
    reconstructed = []
    for raw_r in parsed_rows[aft_idx:]:
        if not raw_r or raw_r == ["#COMMENT#"]:
            continue
        cells = list(raw_r)
        while len(cells) > data_cols and cells[-1] == "":
            cells.pop()
        if len(cells) != data_cols:
            # Keep malformed row so _read_series / wave raise consistent errors.
            reconstructed.append(cells)
            continue
        try:
            seq = number(cells[0])
        except ValueError:
            reconstructed.append(cells)
            continue
        t_val = start_s + seq * inc_s
        reconstructed.append([repr(t_val)] + cells[1:])
    return {
        "headers": headers,
        "unit_row": unit_row,
        "rows": reconstructed,
        "encoding": encoding,
        "skipped_preamble": idx,
        "instrument_format": "rigol",
        "reconstructed_time": True,
    }


def parse_csv_table(raw: bytes) -> dict:
    """Parse oscilloscope/logic-analyzer CSV, tolerating leading metadata and unit rows.

    Supports generic CSVs plus native exports from Rigol (``Sequence/Start/Increment``),
    Siglent (preamble + headerless ``Second,Volt`` unit row), Tektronix (preamble
    ``Horizontal/Vertical Units`` and 5-column side-by-side format), Keysight
    (``x-axis`` + ``second,Volt``), Saleae Logic 2 (``Time [s]``), and PulseView/sigrok
    (``; `` comment lines).  Once the header row is found, all subsequent rows are
    preserved strictly so malformed data rows are never silently dropped.
    """
    text, encoding = _decode_csv_text(raw)
    lines = text.splitlines()
    # Pick delimiter using the lower/data-bearing lines so key=value preambles
    # and leading PulseView "; " comment headers do not confuse csv.Sniffer.
    non_comment = [
        ln for ln in lines
        if ln.strip() and not ln.lstrip().startswith("#") and not ln.lstrip().startswith("; ")
    ]
    sample = "\n".join(non_comment[-32:]) if len(non_comment) > 6 else "\n".join(non_comment[:32])
    try:
        dialect = csv.Sniffer().sniff(sample[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel

    allow_semicolon_comments = (dialect.delimiter != ";")
    in_leading_comments = True
    parsed_rows = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            parsed_rows.append([])
            continue
        if stripped.startswith("#"):
            parsed_rows.append(["#COMMENT#"])
            continue
        if allow_semicolon_comments and in_leading_comments and raw_line.lstrip().startswith("; "):
            parsed_rows.append(["#COMMENT#"])
            continue
        in_leading_comments = False
        row = next(csv.reader([raw_line], dialect), [])
        # Strip trailing empty cell caused by trailing delimiter in some scope exports
        # (e.g. Rigol "X,CH1,") consistently across header and data rows.
        while len(row) > 2 and row[-1] == "":
            row.pop()
        parsed_rows.append([c.strip() for c in row])

    # Check Tektronix side-by-side format before standard preamble scan.
    tek = _try_parse_tektronix_side_by_side(parsed_rows, encoding, lines)
    if tek is not None:
        return tek

    # Search for a valid header row followed immediately by numeric data or a unit row + numeric data.
    header_idx = None
    unit_row = None
    synthesized_headers = None
    preamble_meta = {}
    max_scan = min(len(parsed_rows), 40)
    for idx in range(max_scan):
        row = parsed_rows[idx]
        if not row or row == ["#COMMENT#"] or len(row) < 2:
            continue
        rigol = _try_parse_rigol_sequence(parsed_rows, idx, encoding)
        if rigol is not None:
            return rigol
        if _is_numeric_row(row, len(row)):
            # Pure numeric row without header -> stop preamble scan and fall back
            break
        # Known key-value preamble metadata row (e.g. Siglent "Source,C1" before "Second,Volt").
        if len(row) == 2 and row[0].strip().lower() in _PREAMBLE_KEYS:
            preamble_meta[row[0].strip().lower()] = row[1].strip()
            continue
        nxt_idx = idx + 1
        while nxt_idx < len(parsed_rows) and (not parsed_rows[nxt_idx] or parsed_rows[nxt_idx] == ["#COMMENT#"]):
            nxt_idx += 1
        if nxt_idx >= len(parsed_rows):
            continue
        nxt = parsed_rows[nxt_idx]
        if _is_numeric_row(nxt, len(row)):
            # Siglent-style headerless unit row directly above numeric samples (e.g. "Second,Volt")
            # ONLY when preceded by instrument preamble metadata, so plain "s,V" CSV headers stay intact.
            direct_units = _unit_row_tokens(row)
            if direct_units is not None and len(direct_units) == len(row) and preamble_meta:
                source = preamble_meta.get("source") or preamble_meta.get("channel")
                if len(row) == 2 and source:
                    synthesized_headers = ["Time", source]
                else:
                    synthesized_headers = ["Time"] + [f"CH{i}" for i in range(1, len(row))]
                unit_row = direct_units
                header_idx = idx
                data_start = nxt_idx
                break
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
        # Record key-value preamble metadata (Tektronix/Siglent) while scanning.
        if len(row) >= 2 and row[0] and row[1]:
            preamble_meta[row[0].strip().lower()] = row[1].strip()

    if header_idx is None:
        # Fallback: first non-empty non-comment row is header so malformed CSVs
        # keep exact original validation errors instead of silently disappearing.
        first_idx = next((i for i, r in enumerate(parsed_rows) if r and r != ["#COMMENT#"]), None)
        if first_idx is None:
            return {"headers": [], "unit_row": None, "rows": [],
                    "encoding": encoding, "skipped_preamble": 0,
                    "instrument_format": None, "reconstructed_time": False}
        header_idx = first_idx
        data_start = first_idx + 1
        if data_start < len(parsed_rows) and len(parsed_rows[data_start]) == len(parsed_rows[header_idx]):
            u_tokens = _unit_row_tokens(parsed_rows[data_start])
            if u_tokens is not None:
                unit_row = u_tokens
                data_start += 1

    headers = synthesized_headers if synthesized_headers is not None else parsed_rows[header_idx]
    if unit_row is None and preamble_meta:
        pt = TIME_ALIASES.get(_clean_unit_cell(
            preamble_meta.get("horizontal units")
            or preamble_meta.get("x units")
            or preamble_meta.get("time units") or "").lower())
        pv = VALUE_ALIASES.get(_clean_unit_cell(
            preamble_meta.get("vertical units")
            or preamble_meta.get("y units") or "").lower())
        if (pt or pv) and len(headers) >= 2:
            unit_row = [pt] + [pv] * (len(headers) - 1)
    data_rows = [r for r in parsed_rows[data_start:] if r and r != ["#COMMENT#"]]
    return {
        "headers": headers,
        "unit_row": unit_row,
        "rows": data_rows,
        "encoding": encoding,
        "skipped_preamble": header_idx,
        "instrument_format": _detect_instrument(lines, headers),
        "reconstructed_time": False,
    }


def summarize_wave(raw: bytes, spec: dict | None = None) -> dict:
    """Pure-stdlib CSV column statistics and explicit unit check (used by Web and MCP)."""
    table = parse_csv_table(raw)
    encoding = table["encoding"]
    headers = table["headers"]
    unit_row = table["unit_row"]
    if len(headers) < 2 or len(headers) > 32:
        raise ValueError("波形 CSV 需含时间列和至少一个通道，最多 32 列")
    low = [math.inf] * len(headers)
    high = [-math.inf] * len(headers)
    changes = [0] * len(headers)
    prev = None
    count = 0
    gaps = []
    first = None
    for row in table["rows"]:
        if not any(row):
            continue
        if len(row) != len(headers):
            raise ValueError("CSV 列数不一致")
        values = list(map(float, row))
        if not all(map(math.isfinite, values)):
            raise ValueError("CSV 含无效数值")
        if prev:
            if values[0] <= prev[0]:
                raise ValueError("CSV 第一列必须为严格递增的时间")
            if len(gaps) < 32 and values[1] != prev[1]:
                gaps.append(values[0])
        if first is None:
            first = values
        for i, v in enumerate(values):
            low[i] = min(low[i], v)
            high[i] = max(high[i], v)
            if prev and v != prev[i]:
                changes[i] += 1
        prev = values
        count += 1
    if count < 2:
        raise ValueError("CSV 至少需要两个采样点")
    spec = spec or {}
    time_unit = spec.get("time_unit") or infer_time_unit(headers[0]) or (unit_row[0] if unit_row else None)
    missing = []
    if not time_unit:
        missing.append({"field": "time_unit", "column": headers[0]})
    selected_channel = spec.get("channel")
    secondary_channel = spec.get("secondary_channel")
    for idx, header in enumerate(headers[1:], 1):
        row_u = unit_row[idx] if unit_row and idx < len(unit_row) else None
        if selected_channel:
            if header == selected_channel:
                col_u = spec.get("unit") or infer_value_unit(header) or row_u
                if not col_u:
                    missing.append({"field": "unit", "column": header})
            elif secondary_channel and header == secondary_channel:
                sec_u = spec.get("secondary_unit") or infer_value_unit(header) or row_u
                if not sec_u:
                    missing.append({"field": "secondary_unit", "column": header})
            continue
        if secondary_channel and header == secondary_channel:
            sec_u = spec.get("secondary_unit") or infer_value_unit(header) or row_u
            if not sec_u:
                missing.append({"field": "secondary_unit", "column": header})
            continue
        col_u = spec.get("unit") or infer_value_unit(header) or row_u
        if not col_u:
            missing.append({"field": "unit", "column": header})
    if missing:
        out = {"samples": count, "time_column": headers[0],
               "encoding": encoding, "missing_units": missing,
               "channels": [{"name": headers[i]} for i in range(1, len(headers))]}
        if table["skipped_preamble"]:
            out["skipped_preamble_lines"] = table["skipped_preamble"]
        if table.get("instrument_format"):
            out["instrument_format"] = table["instrument_format"]
        if table.get("reconstructed_time"):
            out["reconstructed_time"] = True
        return out
    out = {"samples": count, "start": first[0], "end": prev[0], "time_column": headers[0],
           "encoding": encoding, "missing_units": missing,
           "channels": [{"name": headers[i], "min": low[i], "max": high[i],
                         "peak_to_peak": high[i] - low[i], "changes": changes[i]}
                        for i in range(1, len(headers))],
           "first_channel_first_change_times": gaps}
    if table["skipped_preamble"]:
        out["skipped_preamble_lines"] = table["skipped_preamble"]
    if table.get("instrument_format"):
        out["instrument_format"] = table["instrument_format"]
    if table.get("reconstructed_time"):
        out["reconstructed_time"] = True
    return out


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


def _series_from_table(table, name, time_col, channels):
    """Extract time and one or more channels from an already-parsed CSV table."""
    headers = table["headers"]
    for column in (time_col, *channels):
        if column not in headers:
            raise ValueError(f"{name} 缺少列 {column}")
    t_idx = headers.index(time_col)
    v_idxs = [headers.index(ch) for ch in channels]
    times = []
    series = [[] for _ in channels]
    previous = -math.inf
    for row in table["rows"]:
        if len(row) != len(headers):
            raise ValueError(f"{name} 列数不一致")
        t = number(row[t_idx])
        if t <= previous:
            raise ValueError(f"{name} 时间列必须严格递增")
        previous = t
        times.append(t)
        for slot, idx in enumerate(v_idxs):
            series[slot].append(number(row[idx]))
    return times, series


def _read_multi_series(path, time_col, channels):
    """Read time and one or more named channels with identical strict validation."""
    table = parse_csv_table(path.read_bytes())
    times, series = _series_from_table(table, path.name, time_col, channels)
    return times, series, table


def _read_series(path, spec):
    times, series, table = _read_multi_series(path, spec["time"], [spec["channel"]])
    return times, series[0], table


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


def _interp_crossing(t0, v0, t1, v1, level):
    if v1 == v0:
        return t0
    frac = (level - v0) / (v1 - v0)
    return t0 + max(0.0, min(1.0, frac)) * (t1 - t0)


def _measure_i2c_edges(times, values, v_low, v_high, sample_interval_s):
    """Measure I2C 30%-70% rise time and 70%-30% fall time per NXP UM10204."""
    swing = v_high - v_low
    lo_th = v_low + 0.30 * swing
    hi_th = v_low + 0.70 * swing
    rise_dts = []
    fall_dts = []
    t_rise_start = None
    t_fall_start = None
    for i in range(1, len(values)):
        v0, v1 = values[i - 1], values[i]
        t0, t1 = times[i - 1], times[i]
        if v0 <= lo_th < v1:
            t_rise_start = _interp_crossing(t0, v0, t1, v1, lo_th)
        if t_rise_start is not None:
            if v1 >= hi_th:
                t_end = _interp_crossing(t0, v0, t1, v1, hi_th) if v0 < hi_th else t1
                dt = t_end - t_rise_start
                if dt > 0:
                    rise_dts.append(dt)
                t_rise_start = None
            elif v1 < lo_th:
                t_rise_start = None
        if v0 >= hi_th > v1:
            t_fall_start = _interp_crossing(t0, v0, t1, v1, hi_th)
        if t_fall_start is not None:
            if v1 <= lo_th:
                t_end = _interp_crossing(t0, v0, t1, v1, lo_th) if v0 > lo_th else t1
                dt = t_end - t_fall_start
                if dt > 0:
                    fall_dts.append(dt)
                t_fall_start = None
            elif v1 > hi_th:
                t_fall_start = None
    out = {"rise_edge_count": len(rise_dts), "fall_edge_count": len(fall_dts)}
    if rise_dts:
        med_r = statistics.median(rise_dts)
        out["rise_time_ns"] = round(med_r * 1e9, 2)
        out["rise_time_max_ns"] = round(max(rise_dts) * 1e9, 2)
        out["_rise_times_ns"] = [dt * 1e9 for dt in rise_dts]
        if sample_interval_s and med_r < 2.0 * sample_interval_s:
            out["rise_time_resolution_limited"] = True
    if fall_dts:
        out["fall_time_ns"] = round(statistics.median(fall_dts) * 1e9, 2)
    return out


def _binarize_i2c_channel(times, values, unit, sample_interval_s):
    """Convert an analog or logic I2C signal into 0/1 plus physical-layer stats.

    Uses split-level estimation around the global midpoint (requiring >= 2 samples
    on each side) so brief I2C bursts inside a long idle-high window are detected
    instead of being hidden by 5%/95% global percentiles.
    """
    if unit == "logic":
        if any(v not in (0, 1) for v in values):
            raise ValueError("逻辑通道只接受 0 和 1")
        logic = [int(v) for v in values]
        edges = sum(1 for i in range(1, len(logic)) if logic[i] != logic[i - 1])
        info = {"unit": "logic", "edge_count": edges}
        if edges == 0:
            info["stuck_state"] = "stuck_low" if logic[0] == 0 else "idle_high"
        return logic, info
    ordered = sorted(values)
    v_min, v_max = ordered[0], ordered[-1]
    mean_v = statistics.fmean(values)
    mid_raw = (v_min + v_max) / 2.0
    low_cluster = [v for v in ordered if v < mid_raw]
    high_cluster = [v for v in ordered if v >= mid_raw]
    if (v_max - v_min) >= 0.8 and len(low_cluster) >= 2 and len(high_cluster) >= 2:
        v_low = _percentile(low_cluster, 0.20)
        v_high = _percentile(high_cluster, 0.80)
    else:
        v_low = _percentile(ordered, 0.05)
        v_high = _percentile(ordered, 0.95)
    swing = v_high - v_low
    info = {
        "unit": unit,
        "v_low_V": round(v_low, 4),
        "v_high_V": round(v_high, 4),
        "swing_V": round(swing, 4),
        "mean_V": round(mean_v, 4),
    }
    if swing < 0.8:
        info["edge_count"] = 0
        info["stuck_state"] = "stuck_low" if mean_v < 0.8 else "idle_high"
        return None, info
    lo_th = v_low + 0.30 * swing
    hi_th = v_low + 0.70 * swing
    mid = (v_low + v_high) / 2.0
    state = 1 if values[0] >= mid else 0
    logic = [state]
    edges = 0
    for v in values[1:]:
        if state == 0 and v >= hi_th:
            state = 1
            edges += 1
        elif state == 1 and v <= lo_th:
            state = 0
            edges += 1
        logic.append(state)
    info["edge_count"] = edges
    info["threshold_low_V"] = round(lo_th, 4)
    info["threshold_high_V"] = round(hi_th, 4)
    info.update(_measure_i2c_edges(times, values, v_low, v_high, sample_interval_s))
    return logic, info


def _classify_i2c_speed(freq_khz):
    if freq_khz <= 100.5:
        return "Standard (≤100 kHz)", 1000.0
    if freq_khz <= 402.0:
        return "Fast (≤400 kHz)", 300.0
    if freq_khz <= 1005.0:
        return "Fast-Plus (≤1 MHz)", 120.0
    return "Non-standard (>1 MHz)", None


def _estimate_i2c_scl_freq(times, scl_logic):
    rising = [times[i] for i in range(1, len(scl_logic))
              if scl_logic[i - 1] == 0 and scl_logic[i] == 1]
    if len(rising) < 2:
        return None
    dts = sorted(b - a for a, b in zip(rising, rising[1:]) if b > a)
    if not dts:
        return None
    # Active I2C clocks come in 9-bit bursts separated by much longer idle gaps.
    ref_dt = _percentile(dts, 0.25)
    active = [dt for dt in dts if 0.4 * ref_dt <= dt <= 2.5 * ref_dt]
    period = statistics.median(active or dts)
    if period <= 0:
        return None
    return round(1.0 / (period * 1000.0), 3)


def _decode_i2c_transactions(times, scl_logic, sda_logic):
    """Decode START/Repeated-START/STOP, 7-bit addresses, bytes and ACK/NACK.

    Uses a byte-boundary ``pending_bit`` latch so the SCL rising edge preparing
    a STOP or Repeated START is discarded instead of producing a false
    ``trailing_bits=1``.
    """
    transactions = []
    current = None
    bits = []
    pending_bit = None
    start_count = 0
    repeated_start_count = 0
    stop_count = 0
    ack_count = 0
    nack_count = 0
    simultaneous_edges = 0
    write_data_nacks = []
    read_final_nacks = 0

    def close_frame(ended_by):
        nonlocal current, bits, pending_bit, read_final_nacks
        if current is None:
            return
        # On STOP / Repeated START, a single pending bit latched on the setup SCL
        # rising edge is the bus-condition setup clock, not a partial data bit.
        if ended_by == "incomplete" and pending_bit is not None:
            bits.append(pending_bit)
        pending_bit = None
        if bits:
            current["trailing_bits"] = len(bits)
        current["ended_by"] = ended_by
        total_bytes = len(current["data_bytes"])
        if current["rw"] == "R" and total_bytes > 0 and current["data_bytes"][-1]["ack"] is False:
            read_final_nacks += 1
            current["data_bytes"][-1]["normal_read_end_nack"] = True
        if total_bytes > 64:
            current["data_bytes"] = current["data_bytes"][:64]
            current["data_bytes_truncated"] = True
            current["total_data_bytes"] = total_bytes
        transactions.append(current)
        current = None
        bits = []

    def push_bit(bit_val):
        nonlocal ack_count, nack_count
        bits.append(bit_val)
        if len(bits) == 9:
            byte_val = 0
            for b in bits[:8]:
                byte_val = (byte_val << 1) | b
            ack = (bits[8] == 0)
            if ack:
                ack_count += 1
            else:
                nack_count += 1
            if current["address_7bit"] is None:
                current["address_7bit"] = f"0x{byte_val >> 1:02X}"
                current["rw"] = "R" if (byte_val & 1) else "W"
                current["address_ack"] = ack
            else:
                idx = len(current["data_bytes"])
                current["data_bytes"].append({"hex": f"0x{byte_val:02X}", "ack": ack})
                if current["rw"] == "W" and not ack:
                    write_data_nacks.append({
                        "address_7bit": current["address_7bit"],
                        "byte_index": idx,
                        "hex": f"0x{byte_val:02X}",
                    })
            bits.clear()

    for i in range(1, len(times)):
        scl_prev, scl_now = scl_logic[i - 1], scl_logic[i]
        sda_prev, sda_now = sda_logic[i - 1], sda_logic[i]
        if scl_prev != scl_now and sda_prev != sda_now:
            simultaneous_edges += 1
        # START or Repeated START: SDA falling while SCL is high.
        if scl_prev == 1 and scl_now == 1 and sda_prev == 1 and sda_now == 0:
            if current is not None:
                repeated_start_count += 1
                close_frame("repeated_start")
            start_count += 1
            current = {
                "start_time_s": round(times[i], 9),
                "address_7bit": None,
                "rw": None,
                "address_ack": None,
                "data_bytes": [],
                "ended_by": None,
            }
            bits = []
            pending_bit = None
            continue
        # STOP: SDA rising while SCL is high.
        if scl_prev == 1 and scl_now == 1 and sda_prev == 0 and sda_now == 1:
            if current is not None:
                stop_count += 1
                close_frame("stop")
            continue
        if current is None:
            continue
        # SCL falling commits a pending byte-boundary bit (it was not STOP/Repeated-START).
        if scl_prev == 1 and scl_now == 0 and pending_bit is not None:
            committed = pending_bit
            pending_bit = None
            push_bit(committed)
            continue
        # Sample SDA on SCL rising edge inside an active frame.
        if scl_prev == 0 and scl_now == 1:
            if not bits and pending_bit is None:
                pending_bit = sda_now
            else:
                if pending_bit is not None:
                    committed = pending_bit
                    pending_bit = None
                    push_bit(committed)
                push_bit(sda_now)

    if current is not None:
        close_frame("incomplete")

    addr_acks = sorted({tx["address_7bit"] for tx in transactions
                        if tx["address_7bit"] and tx["address_ack"] is True})
    addr_nacks = sorted({tx["address_7bit"] for tx in transactions
                         if tx["address_7bit"] and tx["address_ack"] is False})
    missing_stop = any(tx["ended_by"] == "incomplete" for tx in transactions)

    # Prioritize anomalous transactions if truncating above 20 frames.
    def _is_anomalous(tx):
        if tx["address_ack"] is False or tx["ended_by"] == "incomplete":
            return True
        if tx["rw"] == "W" and any(not b["ack"] for b in tx["data_bytes"]):
            return True
        return False

    if len(transactions) > 20:
        anomalous = [(idx, tx) for idx, tx in enumerate(transactions) if _is_anomalous(tx)]
        normal = [(idx, tx) for idx, tx in enumerate(transactions) if not _is_anomalous(tx)]
        chosen = (anomalous[:12] + normal)[:20]
        chosen.sort(key=lambda pair: pair[0])
        kept = [{**tx, "frame_index": idx} for idx, tx in chosen]
        truncated = True
    else:
        kept = transactions
        truncated = False

    out = {
        "start_count": start_count,
        "repeated_start_count": repeated_start_count,
        "stop_count": stop_count,
        "ack_count": ack_count,
        "nack_count": nack_count,
        "address_acks": addr_acks,
        "address_nacks": addr_nacks,
        "write_data_nacks": write_data_nacks[:20],
        "read_final_nacks": read_final_nacks,
        "missing_stop": missing_stop,
        "transaction_count": len(transactions),
        "retained_transactions": len(kept),
        "transactions_truncated": truncated,
        "transactions": kept,
    }
    if simultaneous_edges:
        out["simultaneous_edge_warnings"] = simultaneous_edges
    return out


def _i2c_bus_key(column_name: str) -> str:
    """Extract normalized bus identifier (e.g. '1' from 'I2C1_SCL' or 'SCL1')."""
    m = re.search(r"i2c(\d+)", column_name, re.I)
    if m:
        return m.group(1)
    m2 = re.search(r"(?:scl|sda)(\d+)", column_name, re.I)
    if m2:
        return m2.group(1)
    return ""


def _infer_i2c_partner_channel(headers, primary_channel):
    """Find complementary SCL/SDA column on the same bus if unambiguous."""
    other_cols = [h for h in headers[1:] if h != primary_channel]
    if SCL_COL_RE.search(primary_channel):
        candidates = [h for h in other_cols if SDA_COL_RE.search(h)]
    elif SDA_COL_RE.search(primary_channel):
        candidates = [h for h in other_cols if SCL_COL_RE.search(h)]
    else:
        return None
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    key = _i2c_bus_key(primary_channel)
    if key:
        matched = [c for c in candidates if _i2c_bus_key(c) == key]
        if len(matched) == 1:
            return matched[0]
    # Ambiguous multi-bus CSV: require explicit secondary_channel instead of guessing.
    return None


def _i2c_analysis(times, primary_name, primary_values, primary_unit,
                  secondary_name, secondary_values, secondary_unit, sample_interval_s):
    """Run I2C physical-layer health checks and (when paired) protocol decoding."""
    p_logic, p_info = _binarize_i2c_channel(times, primary_values, primary_unit, sample_interval_s)
    s_logic, s_info = (None, None)
    if secondary_name is not None and secondary_values is not None:
        s_logic, s_info = _binarize_i2c_channel(
            times, secondary_values, secondary_unit, sample_interval_s)

    scl_name = sda_name = None
    scl_logic = sda_logic = None
    scl_info = sda_info = None
    role_assumed = False
    if secondary_name is not None:
        if SDA_COL_RE.search(primary_name) and not SDA_COL_RE.search(secondary_name):
            sda_name, sda_logic, sda_info = primary_name, p_logic, p_info
            scl_name, scl_logic, scl_info = secondary_name, s_logic, s_info
        elif SCL_COL_RE.search(secondary_name) and not SCL_COL_RE.search(primary_name):
            sda_name, sda_logic, sda_info = primary_name, p_logic, p_info
            scl_name, scl_logic, scl_info = secondary_name, s_logic, s_info
        else:
            if not (SCL_COL_RE.search(primary_name) or SDA_COL_RE.search(secondary_name)):
                role_assumed = True
            scl_name, scl_logic, scl_info = primary_name, p_logic, p_info
            sda_name, sda_logic, sda_info = secondary_name, s_logic, s_info
    elif SDA_COL_RE.search(primary_name):
        sda_name, sda_logic, sda_info = primary_name, p_logic, p_info
    else:
        scl_name, scl_logic, scl_info = primary_name, p_logic, p_info

    # Extract raw edge lists before stripping private keys from output dict.
    edge_lists = {}
    for ch_name, det in ((scl_name, scl_info), (sda_name, sda_info)):
        if ch_name and det and "_rise_times_ns" in det:
            edge_lists[ch_name] = det.pop("_rise_times_ns")

    window_dur_s = times[-1] - times[0] if len(times) >= 2 else 0.0
    out = {
        "scl_channel": scl_name,
        "sda_channel": sda_name,
        "channels_detail": {
            k: v for k, v in ((scl_name, scl_info), (sda_name, sda_info)) if k and v
        },
        "scl_stuck_low": bool(scl_info and scl_info.get("stuck_state") == "stuck_low"),
        "sda_stuck_low": bool(sda_info and sda_info.get("stuck_state") == "stuck_low"),
        "observation_window_short": window_dur_s < 50e-6,
    }
    if role_assumed:
        out["role_assumed"] = True
    out["bus_stuck_low"] = out["scl_stuck_low"] or out["sda_stuck_low"]

    freq_khz = _estimate_i2c_scl_freq(times, scl_logic) if scl_logic is not None else None
    tr_limit_ns = None
    if freq_khz is not None:
        grade, tr_limit_ns = _classify_i2c_speed(freq_khz)
        out["scl_freq_kHz"] = freq_khz
        out["speed_grade"] = grade
        if tr_limit_ns is not None:
            out["rise_time_limit_ns"] = tr_limit_ns

    # Report worst (slowest) 30%-70% rise time across measured analog I2C lines.
    rise_candidates = [
        (ch, det["rise_time_ns"])
        for ch, det in out["channels_detail"].items()
        if det.get("rise_time_ns") is not None
    ]
    if rise_candidates:
        worst_ch, worst_tr = max(rise_candidates, key=lambda item: item[1])
        out["rise_time_ns"] = worst_tr
        out["rise_time_channel"] = worst_ch
        res_limited = any(det.get("rise_time_resolution_limited")
                          for det in out["channels_detail"].values())
        if res_limited:
            out["rise_time_resolution_limited"] = True
            out["rise_time_unverifiable"] = True
            out["slow_rise_time"] = False
        elif tr_limit_ns is not None:
            out["slow_rise_time"] = worst_tr > tr_limit_ns
            exceed_cnt = sum(1 for dt in edge_lists.get(worst_ch, ()) if dt > tr_limit_ns)
            out["rise_time_exceed_count"] = exceed_cnt
        else:
            out["slow_rise_time"] = False

    if scl_logic is not None and sda_logic is not None:
        out.update(_decode_i2c_transactions(times, scl_logic, sda_logic))

    findings = []
    if out["sda_stuck_low"] and not out["scl_stuck_low"]:
        if scl_info and scl_info.get("stuck_state") == "idle_high":
            findings.append("SCL 为高而 SDA 持续被拉低（疑似从机死锁或对地短路），建议先以开漏方式向 SCL 发送 9 个恢复脉冲并核查是否释放。")
        else:
            findings.append("SDA 在观测窗内持续处于低电平（未确认 SCL 空闲为高，需先核查 SCL 电平、上拉电源与对地阻值）。")
    if out["scl_stuck_low"]:
        findings.append("SCL 在观测窗内持续被拉低（疑似时钟延展超时、上拉缺失或对地短路；SCL 被钳低时不可依赖 9 个恢复时钟解锁，应先排查硬件拉低原因）。")
    if out["bus_stuck_low"] and out["observation_window_short"]:
        findings.append("当前观测窗短于 50 µs，常低表现可能仅截取到单拍低电平，建议展宽时基复测。")
    if out.get("rise_time_unverifiable"):
        findings.append(
            f"测得 30%–70% 上升时间约 {out['rise_time_ns']:.1f} ns，但采样间隔受限（<2 点/边沿），无法作确定性规范超标判定，请提高采样率复测。"
        )
    elif out.get("slow_rise_time"):
        findings.append(
            f"{out['rise_time_channel']} 30%–70% 上升时间 {out['rise_time_ns']:.1f} ns "
            f"超过 {out['speed_grade']} 上限 {out['rise_time_limit_ns']:.0f} ns，"
            "提示上拉电阻偏大/缺失或总线电容过大。"
        )
    if out.get("address_nacks"):
        findings.append(
            f"检测到 7-bit 从机地址 NACK：{', '.join(out['address_nacks'])}（核对 7-bit/8-bit 地址移位、从机供电/复位及焊点）。"
        )
    if out.get("write_data_nacks"):
        addrs = sorted({w["address_7bit"] for w in out["write_data_nacks"] if w.get("address_7bit")})
        findings.append(
            f"检测到写数据字节 NACK（目标地址 {', '.join(addrs) or '未知'}，共 {len(out['write_data_nacks'])} 处），提示寄存器地址无效、从机忙或总线干扰。"
        )
    if out.get("missing_stop"):
        findings.append("捕获到未闭合的 I²C 事务（缺少 STOP 条件），可能是总线中途异常复位或抓窗截断。")
    if role_assumed:
        findings.append(f"列名未包含 SCL/SDA 标识，已默认将 {scl_name} 视作 SCL、{sda_name} 视作 SDA；若通道接反请互换主/第二通道。")
    out["i2c_findings"] = findings
    return out


def capture(base, spec, task="auto", raw_bytes: bytes | None = None):
    """Read an inclusive time window. Headers, units and probe identity are explicit.

    ``task`` selects the analysis: ``auto`` decides from the declared unit and
    I2C column pairing, ``dc`` / ``ripple`` / ``uart`` / ``i2c`` force one.
    A missing time or value unit is reported as ``missing_units`` instead of
    silently producing unitless numbers.  Passing ``raw_bytes`` ensures the
    analysis uses a single immutable snapshot without re-reading disk.
    """
    if task not in ("auto", "dc", "ripple", "uart", "i2c"):
        raise ValueError(f"不支持的波形分析模式：{task}")
    if raw_bytes is None:
        path = Path(base) / spec["file"]
        raw_bytes = path.read_bytes()
        file_label = path.name
    else:
        file_label = Path(spec.get("file") or "capture.csv").name
    table = parse_csv_table(raw_bytes)
    headers = table["headers"]
    unit_row = table["unit_row"]
    row_time_unit = None
    row_val_unit = None
    if unit_row and spec.get("time") in headers:
        row_time_unit = unit_row[headers.index(spec["time"])]
    if unit_row and spec.get("channel") in headers:
        row_val_unit = unit_row[headers.index(spec["channel"])]

    # Auto-detect paired SCL+SDA columns when task="i2c" or task="auto" with both present.
    secondary_channel = spec.get("secondary_channel")
    if secondary_channel:
        if secondary_channel == spec.get("time"):
            raise ValueError(f"第二通道不能与时间列 {secondary_channel} 相同")
        if secondary_channel == spec.get("channel"):
            raise ValueError(f"第二通道不能与主通道 {secondary_channel} 相同")
    elif spec.get("channel") in headers:
        partner = _infer_i2c_partner_channel(headers, spec["channel"])
        if partner and task in ("auto", "i2c"):
            secondary_channel = partner
    effective_mode_hint = task
    if task == "auto" and secondary_channel and (
        (SCL_COL_RE.search(spec.get("channel") or "") and SDA_COL_RE.search(secondary_channel))
        or (SDA_COL_RE.search(spec.get("channel") or "") and SCL_COL_RE.search(secondary_channel))
    ):
        effective_mode_hint = "i2c"

    declared_time = spec.get("time_unit") or row_time_unit
    declared_unit = spec.get("unit") or row_val_unit
    missing = []
    if not declared_time:
        missing.append({"field": "time_unit", "column": spec.get("time"),
                        "header_unit": _header_unit(spec.get("time"))})
    if not declared_unit:
        missing.append({"field": "unit", "column": spec.get("channel"),
                        "header_unit": _header_unit(spec.get("channel"))})

    sec_row_unit = None
    sec_hdr_u = None
    sec_declared_unit = None
    if effective_mode_hint == "i2c" and secondary_channel:
        if secondary_channel not in headers:
            raise ValueError(f"{file_label} 缺少第二通道列 {secondary_channel}")
        if unit_row:
            sec_row_unit = unit_row[headers.index(secondary_channel)]
        sec_hdr_u = _header_unit(secondary_channel)
        sec_inferred = VALUE_ALIASES.get(sec_hdr_u) if sec_hdr_u else None
        # Never guess secondary channel unit from the primary channel!
        sec_declared_unit = spec.get("secondary_unit") or sec_row_unit or sec_inferred
        if not sec_declared_unit:
            missing.append({"field": "secondary_unit", "column": secondary_channel,
                            "header_unit": sec_hdr_u})

    meta = {"file": spec["file"], "sha256": hashlib.sha256(raw_bytes).hexdigest(),
            "channel": spec["channel"], "point": spec.get("point"),
            "time_column": spec["time"]}
    if table["skipped_preamble"]:
        meta["skipped_preamble_lines"] = table["skipped_preamble"]
    if table.get("instrument_format"):
        meta["instrument_format"] = table["instrument_format"]
    if table.get("reconstructed_time"):
        meta["reconstructed_time"] = True
    if missing:
        meta["missing_units"] = missing
        meta["warning"] = ("缺少时间或通道电压/逻辑单位声明，未输出任何数值；"
                           "请在 captures 中补齐 time_unit、unit（及双通道 secondary_unit），或在网页端单位设置中补选。")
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

    mode = effective_mode_hint if effective_mode_hint in ("dc", "ripple", "uart", "i2c") else (
        "uart" if norm_v_decl == "logic" else "dc")

    if mode == "i2c" and secondary_channel:
        norm_sec_unit = normalize_value_unit(sec_declared_unit)
        if norm_sec_unit not in VALUE_FACTORS:
            raise ValueError(f"不支持的第二通道单位：{sec_declared_unit}")
        if sec_hdr_u and sec_hdr_u in VALUE_ALIASES and norm_sec_unit != VALUE_ALIASES[sec_hdr_u]:
            raise ValueError(
                f"第二通道列 {secondary_channel} 表头单位（{sec_hdr_u}）与声明单位（{sec_declared_unit}）冲突")
        if sec_row_unit and sec_row_unit.lower() in VALUE_ALIASES \
                and norm_sec_unit != VALUE_ALIASES[sec_row_unit.lower()]:
            raise ValueError(
                f"第二通道列 {secondary_channel} 单位行（{sec_row_unit}）与声明单位（{sec_declared_unit}）冲突")
        sec_factor = VALUE_FACTORS[norm_sec_unit]
        all_times, series_list = _series_from_table(
            table, file_label, spec["time"], [spec["channel"], secondary_channel])
        rows_in_win = [
            (t, v1, v2)
            for t, v1, v2 in zip(all_times, series_list[0], series_list[1])
            if start <= t <= end
        ]
        if len(rows_in_win) < 2:
            raise ValueError(f"{file_label} 选窗至少需要两个样本")
        times = [t * time_factor for t, _, _ in rows_in_win]
        values = [v1 * factor for _, v1, _ in rows_in_win]
        sec_values = [v2 * sec_factor for _, _, v2 in rows_in_win]
    else:
        norm_sec_unit = None
        sec_values = None
        all_times, series_list = _series_from_table(
            table, file_label, spec["time"], [spec["channel"]])
        pairs = [(t, v) for t, v in zip(all_times, series_list[0]) if start <= t <= end]
        if len(pairs) < 2:
            raise ValueError(f"{file_label} 选窗至少需要两个样本")
        times = [t * time_factor for t, _ in pairs]
        values = [v * factor for _, v in pairs]

    meta.update(unit=norm_v_decl, window=[start, end], time_unit=norm_t_decl,
                samples=len(values))
    step = statistics.median([b - a for a, b in zip(times, times[1:])])
    meta.update(sample_interval_s=step,
                actual_sample_rate_Hz=round(1 / step, 3) if step > 0 else None,
                window_duration_s=round(times[-1] - times[0], 9))
    meta["task"] = mode
    if mode == "i2c":
        if secondary_channel:
            meta["secondary_channel"] = secondary_channel
            meta["secondary_unit"] = norm_sec_unit
        meta.update(_i2c_analysis(
            times, spec["channel"], values, norm_v_decl,
            secondary_channel, sec_values, norm_sec_unit, step,
        ))
        return meta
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
