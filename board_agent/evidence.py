"""Read exported projects and capture files without changing the originals.

Everything here is deterministic and read-only.  Design files go through the
unified :mod:`board_agent.eda_parser` kernel so that the CLI, the web desk and
the agent tool loop all see exactly the same board model.
"""
import bisect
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
TIME_ALIASES = {
    "s": "s", "sec": "s", "second": "s", "seconds": "s",
    "ms": "ms", "msec": "ms", "millisecond": "ms", "milliseconds": "ms",
    "us": "us", "µs": "us", "μs": "us", "usec": "us", "microsecond": "us", "microseconds": "us",
    "ns": "ns", "nsec": "ns", "nanosecond": "ns", "nanoseconds": "ns",
}
VALUE_ALIASES = {
    "v": "V", "volt": "V", "volts": "V",
    "mv": "mV", "millivolt": "mV", "millivolts": "mV",
    "uv": "uV", "µv": "uV", "μv": "uV", "microvolt": "uV", "microvolts": "uV",
    "logic": "logic",
}
SCL_COL_RE = re.compile(r"(?<![a-z0-9])(i2c\d*_)?scl\d*(?![a-z0-9])", re.I)
SDA_COL_RE = re.compile(r"(?<![a-z0-9])(i2c\d*_)?sda\d*(?![a-z0-9])", re.I)
SPI_CLK_COL_RE = re.compile(r"(?<![a-z0-9])(spi\d*_)?(?:sclk|sck)\d*(?![a-z0-9])", re.I)
SPI_DATA_COL_RE = re.compile(r"(?<![a-z0-9])(spi\d*_)?(?:mosi|miso|sdo|sdi)\d*(?![a-z0-9])", re.I)
SPI_CS_COL_RE = re.compile(r"(?<![a-z0-9])(spi\d*_)?(?:n?cs|n?ss|ssel)\d*(?![a-z0-9])", re.I)
RESET_COL_RE = re.compile(r"(?<![a-z0-9])(?:n?rst|n?reset|reset_n)\d*(?![a-z0-9])", re.I)
RAIL_COL_RE = re.compile(r"(?<![a-z0-9])(?:3v3|5v|1v8|vdd|vcc|vout|vin|pwr|rail)\d*(?![a-z0-9])", re.I)
CANH_COL_RE = re.compile(r"(?<![a-z0-9])(can\d*_)?(?:canh|can_h|can_high|can_p)(?![a-z0-9])", re.I)
CANL_COL_RE = re.compile(r"(?<![a-z0-9])(can\d*_)?(?:canl|can_l|can_low|can_n)(?![a-z0-9])", re.I)
CAN_SINGLE_COL_RE = re.compile(r"(?<![a-z0-9])can\d*_(?:tx|rx)(?![a-z0-9])", re.I)
RS485_DE_COL_RE = re.compile(r"(?<![a-z0-9])(?:rs485_|uart\d*_)?(?:de|re_?de|de_?re|dir|tx_?en)(?![a-z0-9])", re.I)
RS485_TX_COL_RE = re.compile(r"(?<![a-z0-9])(?:rs485_|uart\d*_)?(?:tx|di|ro|txd)(?![a-z0-9])", re.I)
USB_DP_COL_RE = re.compile(r"(?<![a-z0-9])(?:usb\d*_)?(?:dp|d_?p|d\+|dplus)(?![a-z0-9])", re.I)
USB_DM_COL_RE = re.compile(r"(?<![a-z0-9])(?:usb\d*_)?(?:dm|d_?m|d-|dminus)(?![a-z0-9])", re.I)
USB_VBUS_COL_RE = re.compile(r"(?<![a-z0-9])(?:usb\d*_)?vbus(?![a-z0-9])", re.I)
STANDARD_CAN_BITRATES = (50_000, 100_000, 125_000, 250_000, 500_000, 1_000_000)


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
    """Read an explicit unit token in a header, never a substring of a signal name."""
    text = str(column or "").strip().lower()
    if text.endswith(("]", ")")):
        match = re.search(r"(?:\[([^\[\]]+)\]|\(([^()]+)\))$", text)
        if not match:
            return None
        token = (match[1] or match[2]).strip()
    else:
        token = re.split(r"[_\s]+", text)[-1]
    return token if token in TIME_ALIASES or token in VALUE_ALIASES else None


def infer_time_unit(column):
    return TIME_ALIASES.get(_header_unit(column))


def infer_value_unit(column):
    token = str(column or "").strip().lower()
    if token in ("tx", "rx", "d0", "d1", "d2", "d3", "d4", "d5", "d6", "d7"):
        return "logic"
    return VALUE_ALIASES.get(_header_unit(column))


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

    def close_frame(ended_by, end_time):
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
        current["end_time_s"] = round(end_time, 12)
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
                current["address_ack_time_s"] = round(times[i], 12)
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
                close_frame("repeated_start", times[i])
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
                close_frame("stop", times[i])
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
        close_frame("incomplete", times[-1])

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


def _binarize_digital(values, unit):
    """Convert a logic or voltage waveform into 0/1 levels for SPI/PWM/reset analysis."""
    if unit == "logic":
        if any(v not in (0, 1) for v in values):
            raise ValueError("逻辑通道只接受 0 和 1")
        return [int(v) for v in values], {"unit": "logic", "vmin_V": None, "vmax_V": None}
    vmin, vmax = min(values), max(values)
    swing = vmax - vmin
    if swing < 0.5:
        mean_v = statistics.fmean(values)
        lvl = 1 if mean_v >= 0.8 else 0
        return [lvl] * len(values), {
            "unit": unit, "vmin_V": round(vmin, 4), "vmax_V": round(vmax, 4),
            "swing_V": round(swing, 4), "stuck": "high" if lvl == 1 else "low",
        }
    vlow = _percentile(values, 0.1)
    vhigh = _percentile(values, 0.9)
    if vhigh - vlow < 0.4:
        vlow, vhigh = vmin, vmax
    mid = (vlow + vhigh) / 2.0
    return [1 if v >= mid else 0 for v in values], {
        "unit": unit, "vmin_V": round(vmin, 4), "vmax_V": round(vmax, 4),
        "threshold_V": round(mid, 4),
    }


def _pwm_analysis(times, values, unit):
    """Measure PWM frequency, duty cycle, pulse width, and period jitter."""
    logic, info = _binarize_digital(values, unit)
    out = {
        "signal_info": info,
        "high_ratio_pct": round(sum(logic) / max(len(logic), 1) * 100.0, 2),
        "duty_cycle_pct": round(sum(logic) / max(len(logic), 1) * 100.0, 2),
    }
    if unit != "logic":
        out.update(
            mean_V=round(statistics.fmean(values), 4),
            min_V=round(min(values), 4),
            max_V=round(max(values), 4),
            vpp_mV=round((max(values) - min(values)) * 1000.0, 2),
        )
    rising = [times[i] for i in range(1, len(logic)) if logic[i - 1] == 0 and logic[i] == 1]
    falling = [times[i] for i in range(1, len(logic)) if logic[i - 1] == 1 and logic[i] == 0]
    out["rising_edges"] = len(rising)
    out["falling_edges"] = len(falling)
    if not rising and not falling:
        out["stuck_state"] = "stuck_high" if logic[0] == 1 else "stuck_low"
        out["pwm_findings"] = [f"PWM 通道无跳变，呈现 {'常高' if logic[0] == 1 else '常低'}。"]
        return out

    periods = [b - a for a, b in zip(rising, rising[1:]) if b > a]
    if periods:
        med_p = statistics.median(periods)
        out["period_us"] = round(med_p * 1e6, 3)
        out["estimated_freq_Hz"] = round(1.0 / med_p, 3) if med_p > 0 else None
        if len(periods) >= 2 and med_p > 0:
            jitter = (max(periods) - min(periods)) / med_p * 100.0
            out["freq_jitter_pct"] = round(jitter, 3)

    # High pulse widths between each rising edge and the next falling edge
    high_widths = []
    f_idx = 0
    for r_t in rising:
        while f_idx < len(falling) and falling[f_idx] <= r_t:
            f_idx += 1
        if f_idx < len(falling):
            high_widths.append(falling[f_idx] - r_t)
    if high_widths:
        med_hi = statistics.median(high_widths)
        out["high_pulse_us"] = round(med_hi * 1e6, 3)
        if periods and statistics.median(periods) > 0:
            out["duty_cycle_pct"] = round(med_hi / statistics.median(periods) * 100.0, 2)
    out["pwm_findings"] = []
    return out


def _spi_analysis(times, named_channels):
    """Analyze SPI SCLK/MOSI/MISO/CS channels for CPOL, clock rate, and CS timing hazards."""
    sclk_ch = None
    cs_ch = None
    data_channels = []
    unlabelled = []
    for ch_name, vals, u in named_channels:
        if sclk_ch is None and SPI_CLK_COL_RE.search(ch_name):
            sclk_ch = (ch_name, vals, u)
        elif cs_ch is None and SPI_CS_COL_RE.search(ch_name):
            cs_ch = (ch_name, vals, u)
        elif SPI_DATA_COL_RE.search(ch_name):
            data_channels.append((ch_name, vals, u))
        else:
            unlabelled.append((ch_name, vals, u))
    # Fallback assignment ONLY from unlabelled channels (never misassign MISO/MOSI as CS!)
    if sclk_ch is None and unlabelled:
        sclk_ch = unlabelled.pop(0)
    data_ch = data_channels[0] if data_channels else (unlabelled.pop(0) if unlabelled else None)
    if cs_ch is None and unlabelled:
        cs_ch = unlabelled.pop(0)

    out: dict = {
        "sclk_channel": sclk_ch[0] if sclk_ch else None,
        "data_channel": data_ch[0] if data_ch else None,
        "data_channels": [c[0] for c in data_channels] or ([data_ch[0]] if data_ch else []),
        "cs_channel": cs_ch[0] if cs_ch else None,
    }
    if sclk_ch is None:
        out["spi_findings"] = ["缺少 SCLK 时钟通道，无法执行 SPI 分析。"]
        return out

    sclk_logic, sclk_info = _binarize_digital(sclk_ch[1], sclk_ch[2])
    cs_logic = _binarize_digital(cs_ch[1], cs_ch[2])[0] if cs_ch else None
    data_logic = _binarize_digital(data_ch[1], data_ch[2])[0] if data_ch else None

    rising_idx = [i for i in range(1, len(sclk_logic)) if sclk_logic[i - 1] == 0 and sclk_logic[i] == 1]
    falling_idx = [i for i in range(1, len(sclk_logic)) if sclk_logic[i - 1] == 1 and sclk_logic[i] == 0]
    all_edges = sorted(rising_idx + falling_idx)
    out["sclk_rising_edges"] = len(rising_idx)
    out["sclk_falling_edges"] = len(falling_idx)
    out["sclk_pulse_count"] = min(len(rising_idx), len(falling_idx))

    # Infer CPOL from CS-high idle samples (or longest static segment when CS absent)
    if cs_logic is not None:
        idle_sclk = [sclk_logic[i] for i in range(len(sclk_logic)) if cs_logic[i] == 1]
    else:
        idle_sclk = []
    if idle_sclk:
        cpol = 1 if sum(idle_sclk) > len(idle_sclk) / 2.0 else 0
    elif all_edges:
        # Use longest static run (usually before first or after last clock pulse)
        runs = [(times[all_edges[0]] - times[0], sclk_logic[0]),
                (times[-1] - times[all_edges[-1]], sclk_logic[-1])]
        cpol = max(runs, key=lambda item: item[0])[1]
    else:
        cpol = sclk_logic[0]
    out["inferred_cpol"] = cpol

    if not all_edges:
        out["stuck_state"] = "stuck_high" if sclk_logic[0] == 1 else "stuck_low"
        out["spi_findings"] = ["SCLK 在观测窗内无时钟翻转。"]
        return out

    # Estimate SCLK frequency from intra-burst clock periods
    edge_times = [times[i] for i in (rising_idx if cpol == 0 else falling_idx)]
    periods = [b - a for a, b in zip(edge_times, edge_times[1:]) if b > a]
    if periods:
        # Filter out inter-frame idle gaps (> 4x minimum period)
        min_p = min(periods)
        burst_p = [p for p in periods if p <= min_p * 4.0] or periods
        med_p = statistics.median(burst_p)
        if med_p > 0:
            out["sclk_freq_kHz"] = round(1.0 / med_p / 1e3, 3)

    findings = []
    # Analyze CS active-low windows and premature deassertion
    if cs_logic is not None:
        cs_windows = []
        in_cs = False
        start_i = 0
        for i, lvl in enumerate(cs_logic):
            if not in_cs and lvl == 0:
                in_cs = True
                start_i = i
            elif in_cs and lvl == 1:
                in_cs = False
                cs_windows.append((start_i, i))
        if in_cs:
            cs_windows.append((start_i, len(cs_logic) - 1))

        out["cs_window_count"] = len(cs_windows)
        out["cs_never_asserted"] = len(cs_windows) == 0
        premature = False
        win_details = []
        active_edges = rising_idx if cpol == 0 else falling_idx
        for w_idx, (s_i, e_i) in enumerate(cs_windows):
            pulses_in = sum(1 for idx in active_edges if s_i <= idx <= e_i)
            next_win_start = cs_windows[w_idx + 1][0] if (w_idx + 1) < len(cs_windows) else len(cs_logic)
            # Only count SCLK toggles that actually happen while CS is HIGH before the next CS window!
            post_edges = [
                idx for idx in all_edges
                if e_i < idx < next_win_start and cs_logic[idx] == 1
                and (times[idx] - times[e_i]) <= max((times[e_i] - times[s_i]) * 2.0, 50e-6)
            ]
            if post_edges or (pulses_in > 0 and pulses_in % 8 != 0):
                premature = True
            win_details.append({
                "start_us": round(times[s_i] * 1e6, 2),
                "end_us": round(times[e_i] * 1e6, 2),
                "clocks_during_cs_low": pulses_in,
                "post_cs_sclk_edges": len(post_edges),
            })
        sclk_while_cs_high = sum(1 for idx in active_edges if cs_logic[idx] == 1)
        out["cs_windows"] = win_details[:16]
        out["sclk_pulses_with_cs_high"] = sclk_while_cs_high
        out["cs_premature_deassert"] = premature or (sclk_while_cs_high > 0)
        if out["cs_never_asserted"] and sclk_while_cs_high > 0:
            findings.append(
                f"检测到 SPI 片选 {cs_ch[0]} 全程保持高电平（未拉低选中从机），但 SCLK 仍发出了 {sclk_while_cs_high} 个时钟脉冲。"
            )
        elif out["cs_premature_deassert"]:
            findings.append(
                f"检测到 SPI 片选 {cs_ch[0]} 提前拉高（CS 为高期间仍有 {sclk_while_cs_high} 个 SCLK 脉冲，或 CS 低电平内时钟非 8-bit 整数倍），"
                "典型原因为异步 DMA/中断启动后未等待传输完成回调即拉高软件 CS。"
            )

    # Decode bytes under CPHA=0 (leading edge) and CPHA=1 (trailing edge)
    if data_logic is not None:
        lead_edges = rising_idx if cpol == 0 else falling_idx
        trail_edges = falling_idx if cpol == 0 else rising_idx
        if cs_logic is not None:
            lead_edges = [i for i in lead_edges if cs_logic[i] == 0]
            trail_edges = [i for i in trail_edges if cs_logic[i] == 0]

        def _sample_bytes(edge_indices):
            bits = [data_logic[i] for i in edge_indices]
            out_b = []
            for pos in range(0, len(bits) - 7, 8):
                val = 0
                for b in bits[pos:pos + 8]:
                    val = (val << 1) | b
                out_b.append(f"0x{val:02X}")
            return out_b

        out["decoded_bytes_cpha0"] = _sample_bytes(lead_edges)[:32]
        out["decoded_bytes_cpha1"] = _sample_bytes(trail_edges)[:32]

    out["spi_findings"] = findings
    return out


def _reset_analysis(times, primary_name, primary_values, primary_unit,
                    secondary_name, secondary_values, secondary_unit):
    """Analyze periodic NRST reset pulses and optional synchronized power-rail dips."""
    # Assign NRST vs power rail roles
    rst_name, rst_vals, rst_unit = primary_name, primary_values, primary_unit
    rail_name, rail_vals, rail_unit = secondary_name, secondary_values, secondary_unit
    if secondary_name is not None and secondary_values is not None:
        if RAIL_COL_RE.search(primary_name) and RESET_COL_RE.search(secondary_name):
            rst_name, rst_vals, rst_unit = secondary_name, secondary_values, secondary_unit
            rail_name, rail_vals, rail_unit = primary_name, primary_values, primary_unit
        elif RAIL_COL_RE.search(primary_name) and not RAIL_COL_RE.search(secondary_name) and not RESET_COL_RE.search(primary_name):
            rst_name, rst_vals, rst_unit = secondary_name, secondary_values, secondary_unit
            rail_name, rail_vals, rail_unit = primary_name, primary_values, primary_unit

    rst_logic, rst_info = _binarize_digital(rst_vals, rst_unit)
    high_ratio = sum(rst_logic) / max(len(rst_logic), 1)
    nrst_stuck_low = high_ratio < 0.1
    nrst_released = (not nrst_stuck_low) and (rst_logic[-1] == 1) and (high_ratio >= 0.5)
    pulses = []
    in_low = False
    start_i = 0
    for i, lvl in enumerate(rst_logic):
        if not in_low and lvl == 0:
            in_low = True
            start_i = i
        elif in_low and lvl == 1:
            in_low = False
            if start_i > 0 or i < len(rst_logic) - 1:
                pulses.append((start_i, i))
    if in_low and start_i > 0:
        pulses.append((start_i, len(rst_logic) - 1))

    pulse_records = []
    starts = []
    for s_i, e_i in pulses:
        w_us = round((times[e_i] - times[s_i]) * 1e6, 2)
        starts.append(times[s_i])
        pulse_records.append({
            "start_ms": round(times[s_i] * 1e3, 6),
            "end_ms": round(times[e_i] * 1e3, 6),
            "clipped_start": s_i == 0,
            "clipped_end": not rst_logic[e_i],
            "observed_low_ms": round((times[e_i - 1 if rst_logic[e_i] else e_i] - times[s_i]) * 1e3, 6),
            "width_us": w_us,
        })

    intervals_ms = [round((b - a) * 1e3, 2) for a, b in zip(starts, starts[1:]) if b > a]
    period_ms = round(statistics.median(intervals_ms), 2) if intervals_ms else None
    is_periodic = False
    if len(intervals_ms) >= 2 and period_ms and period_ms > 0:
        max_dev = max(abs(iv - period_ms) / period_ms for iv in intervals_ms)
        is_periodic = max_dev <= 0.12
    window_dur_ms = round((times[-1] - times[0]) * 1e3, 3) if len(times) >= 2 else 0.0

    out: dict = {
        "reset_channel": rst_name,
        "rail_channel": rail_name,
        "reset_pulse_count": len(pulse_records),
        "reset_pulses": pulse_records[:20],
        "max_gap_ms": round(max((b - a for a, b in zip(times, times[1:])), default=0) * 1000, 6),
        "reset_intervals_ms": intervals_ms[:16],
        "reset_period_ms": period_ms,
        "is_periodic": is_periodic,
        "nrst_stuck_low": nrst_stuck_low,
        "nrst_released": nrst_released,
        "window_duration_ms": window_dur_ms,
        "reset_signal_info": rst_info,
    }
    findings = []
    if nrst_stuck_low:
        findings.append(f"复位线 {rst_name} 在观测窗内几乎全程被拉低（未释放），MCU 可能一直处于复位态。")
    elif len(pulse_records) >= 2:
        p_txt = f"，周期约 {period_ms:.1f} ms" if period_ms else ""
        findings.append(f"在 {rst_name} 捕获到 {len(pulse_records)} 次低有效复位脉冲{p_txt}。")

    if rail_name is not None and rail_vals is not None and rail_unit != "logic":
        rail_nom = _percentile(rail_vals, 0.75)
        rail_min = min(rail_vals)
        rail_max = max(rail_vals)
        global_max_dip = max(0.0, rail_nom - rail_min)
        from .timing import pulse_power
        win_margin = min(max((times[-1] - times[0]) * 0.03, 1e-3), 0.05)
        near_min = pulse_power(times, rail_vals, rail_nom, pulses, pulse_records, win_margin) if pulses else rail_min
        near_dip = max(0.0, rail_nom - near_min)
        brownout = (near_dip >= 0.45) or (rail_nom >= 1.5 and near_min < rail_nom * 0.82)
        stable = (not brownout) and (near_dip <= 0.20) and (rail_nom >= 1.5)
        out["rail_margin_ms"] = round(win_margin * 1000, 6)
        out["dip_before_or_at_reset"] = any(
            p.get("dip_order") in ("before", "same") and not p["clipped_start"] for p in pulse_records)
        out.update({
            "rail_nominal_V": round(rail_nom, 4),
            "rail_min_V": round(near_min, 4),
            "rail_global_min_V": round(rail_min, 4),
            "rail_max_V": round(rail_max, 4),
            "rail_vpp_mV": round((rail_max - rail_min) * 1000.0, 2),
            "rail_max_dip_V": round(global_max_dip, 4),
            "rail_dip_near_reset_V": round(near_dip, 4),
            "rail_brownout_detected": brownout,
            "rail_stable_during_reset": stable,
        })
        if brownout:
            findings.append(
                f"电源轨 {rail_name} 的采样基线 {rail_nom:.2f} V，最低 {near_min:.2f} V（变化 {near_dip:.2f} V）。"
                "请核对跌落与复位的先后关系、芯片欠压门限和探头接地。"
            )
        elif stable and pulses:
            findings.append(
                f"复位期间电源轨 {rail_name} 的基线为 {rail_nom:.2f} V，复位邻域最低 {near_min:.2f} V，"
                "本次采样未见明显跌落，仍不能排除采样间隙内的毛刺。"
            )
    out["reset_findings"] = findings
    return out


def _spi_bus_key(column):
    m = re.search(r"(?<![a-z0-9])(spi\d+)_", str(column or ""), re.I)
    return m.group(1).lower() if m else None


def _infer_spi_partner_channels(headers, primary):
    """Return additional SPI channels (prioritizing same-bus CS, SCLK, DATA) up to 3 partners."""
    if not (SPI_CLK_COL_RE.search(primary) or SPI_DATA_COL_RE.search(primary) or SPI_CS_COL_RE.search(primary)):
        return []
    primary_bus = _spi_bus_key(primary)
    sclk_cands, cs_cands, data_cands = [], [], []
    for h in headers:
        if h == primary:
            continue
        h_bus = _spi_bus_key(h)
        if primary_bus and h_bus and h_bus != primary_bus:
            continue
        if SPI_CLK_COL_RE.search(h):
            sclk_cands.append(h)
        elif SPI_CS_COL_RE.search(h):
            cs_cands.append(h)
        elif SPI_DATA_COL_RE.search(h):
            data_cands.append(h)
    # Prioritize SCLK + CS + MOSI/MISO so 4-wire CSVs never drop CS!
    ordered = sclk_cands[:1] + cs_cands[:1] + data_cands[:2]
    return ordered[:3]


def _infer_reset_partner_channel(headers, primary):
    """Auto-pair NRST/RESET with a power rail channel (3V3/VDD/VCC/VOUT) if present."""
    if RESET_COL_RE.search(primary):
        rails = [h for h in headers if h != primary and RAIL_COL_RE.search(h)]
        return rails[0] if len(rails) == 1 else None
    if RAIL_COL_RE.search(primary):
        rsts = [h for h in headers if h != primary and RESET_COL_RE.search(h)]
        return rsts[0] if len(rsts) == 1 else None
    return None


def _can_bus_key(column):
    m = re.search(r"(?<![a-z0-9])((?:fd)?can\d+)(?![0-9])", str(column or ""), re.I)
    return m.group(1).lower() if m else None


def _rs485_bus_key(column):
    m = re.search(r"(?<![a-z0-9])((?:lp)?usart?\d+|rs485_?\d+)(?![0-9])", str(column or ""), re.I)
    return m.group(1).lower() if m else None


def _usb_bus_key(column):
    m = re.search(r"(?<![a-z0-9])(usb\d+)(?![0-9])", str(column or ""), re.I)
    return m.group(1).lower() if m else None


def _infer_can_partner_channel(headers, primary):
    """Auto-pair CANH with CANL on the same bus instance (refuse cross-instance pairing)."""
    p_bus = _can_bus_key(primary)
    if CANH_COL_RE.search(primary):
        cands = [
            h for h in headers if h != primary and CANL_COL_RE.search(h)
            and not (p_bus and _can_bus_key(h) and p_bus != _can_bus_key(h))
        ]
        return cands[0] if len(cands) == 1 else None
    if CANL_COL_RE.search(primary):
        cands = [
            h for h in headers if h != primary and CANH_COL_RE.search(h)
            and not (p_bus and _can_bus_key(h) and p_bus != _can_bus_key(h))
        ]
        return cands[0] if len(cands) == 1 else None
    return None


def _infer_rs485_partner_channel(headers, primary):
    """Auto-pair RS485 DE/DIR with TX/DI on the same bus instance."""
    p_bus = _rs485_bus_key(primary)
    if RS485_DE_COL_RE.search(primary):
        cands = [
            h for h in headers if h != primary and RS485_TX_COL_RE.search(h)
            and not (p_bus and _rs485_bus_key(h) and p_bus != _rs485_bus_key(h))
        ]
        return cands[0] if len(cands) == 1 else None
    if RS485_TX_COL_RE.search(primary):
        cands = [
            h for h in headers if h != primary and RS485_DE_COL_RE.search(h)
            and not (p_bus and _rs485_bus_key(h) and p_bus != _rs485_bus_key(h))
        ]
        return cands[0] if len(cands) == 1 else None
    return None


def _infer_usb_partner_channel(headers, primary):
    """Auto-pair USB D+ with D- on the same USB bus instance."""
    p_bus = _usb_bus_key(primary)
    if USB_DP_COL_RE.search(primary):
        cands = [
            h for h in headers if h != primary and USB_DM_COL_RE.search(h)
            and not (p_bus and _usb_bus_key(h) and p_bus != _usb_bus_key(h))
        ]
        return cands[0] if len(cands) == 1 else None
    if USB_DM_COL_RE.search(primary):
        cands = [
            h for h in headers if h != primary and USB_DP_COL_RE.search(h)
            and not (p_bus and _usb_bus_key(h) and p_bus != _usb_bus_key(h))
        ]
        return cands[0] if len(cands) == 1 else None
    return None


def _can_analysis(times, col1, vals1, unit1, col2=None, vals2=None, unit2=None):
    """Analyze CAN differential (CANH/CANL) or single-ended (CANH/CANL/CAN_TX/CAN_RX) waveform."""
    out = {"bus": "CAN", "differential": False}
    findings: list[str] = []
    if col2 is not None and vals2 is not None and unit1 != "logic" and unit2 != "logic":
        out["differential"] = True
        if CANL_COL_RE.search(col1) and CANH_COL_RE.search(col2):
            canh_name, canh, canl_name, canl = col2, vals2, col1, vals1
        else:
            canh_name, canh, canl_name, canl = col1, vals1, col2, vals2
        vdiff = [h - l for h, l in zip(canh, canl)]
        vmin, vmax = min(vdiff), max(vdiff)
        swapped = (vmin <= -1.1) and (vmax < 0.6)
        eff_diff = [-v for v in vdiff] if swapped else vdiff
        dom_bits = [1 if v >= 0.9 else 0 for v in eff_diff]
        dom_ratio = sum(dom_bits) / max(len(dom_bits), 1)
        stuck_dom = dom_ratio >= 0.85
        no_act = max(abs(v) for v in vdiff) < 0.5
        out.update({
            "canh_channel": canh_name,
            "canl_channel": canl_name,
            "vdiff_min_V": round(vmin, 4),
            "vdiff_max_V": round(vmax, 4),
            "dominant_ratio": round(dom_ratio, 4),
            "can_polarity_swapped": swapped,
            "can_stuck_dominant": stuck_dom,
            "can_no_activity": no_act,
        })
        if swapped:
            findings.append(
                f"差分电压 {canh_name}-{canl_name} 呈反向显性（最低 {vmin:.2f} V，最高 {vmax:.2f} V），"
                "强指向 CANH 与 CANL 极性反接。"
            )
        if stuck_dom:
            findings.append(f"CAN 总线 {dom_ratio * 100:.1f}% 时间处于显性电平，存在总线显性卡死或某节点拉死总线。")
        elif no_act:
            findings.append("CAN 差分幅值始终小于 0.5 V，总线处于静默隐性或未驱动。")
    else:
        bits, _ = _binarize_digital(vals1, unit1)
        if bits is None:
            dom_bits = [0] * len(vals1)
            out["can_no_activity"] = True
            out["can_stuck_dominant"] = False
            out["can_polarity_swapped"] = False
        else:
            # CANH is active-high dominant; CANL / CAN_TX / CAN_RX are active-low dominant
            is_canh_single = bool(CANH_COL_RE.search(col1) and not CANL_COL_RE.search(col1))
            dom_bits = list(bits) if is_canh_single else [1 - b for b in bits]
            dom_ratio = sum(dom_bits) / max(len(dom_bits), 1)
            out["dominant_ratio"] = round(dom_ratio, 4)
            out["can_stuck_dominant"] = dom_ratio >= 0.85
            out["can_no_activity"] = dom_ratio == 0.0
            out["can_polarity_swapped"] = False

    # Estimate CAN bit rate strictly from interior runs (excluding partial window-boundary runs)
    edge_indices = [i for i in range(1, len(dom_bits)) if dom_bits[i] != dom_bits[i - 1]]
    out["edge_count"] = len(edge_indices)
    interior_runs = [
        times[edge_indices[k]] - times[edge_indices[k - 1]]
        for k in range(1, len(edge_indices))
        if times[edge_indices[k]] > times[edge_indices[k - 1]]
    ]
    step_s = statistics.median([b - a for a, b in zip(times, times[1:]) if b > a]) if len(times) >= 2 else 0.0
    if len(interior_runs) >= 4:
        runs_sorted = sorted(interior_runs)
        bit_s = runs_sorted[max(0, int(len(runs_sorted) * 0.15))]
        if bit_s > 0 and (step_s <= 0 or bit_s >= step_s * 1.9):
            est_bps = round(1.0 / bit_s, 1)
            nearest = min(STANDARD_CAN_BITRATES, key=lambda b: abs(b - est_bps))
            err_pct = round(abs(est_bps / nearest - 1.0) * 100.0, 2)
            out.update({
                "bit_time_us": round(bit_s * 1e6, 3),
                "estimated_bitrate_bps": est_bps,
                "nearest_standard_bitrate_bps": nearest,
                "bitrate_error_pct": err_pct,
            })
    out["can_findings"] = findings
    return out


def _rs485_analysis(times, col1, vals1, unit1, col2=None, vals2=None, unit2=None):
    """Analyze RS485 TX + DE/DIR timing in O(N) time with full-frame DE coverage verification."""
    out = {"bus": "RS485"}
    findings: list[str] = []
    if col2 is not None and vals2 is not None:
        if RS485_DE_COL_RE.search(col1) and not RS485_DE_COL_RE.search(col2):
            de_col, de_vals, de_u, tx_col, tx_vals, tx_u = col1, vals1, unit1, col2, vals2, unit2
        elif RS485_DE_COL_RE.search(col2) and not RS485_DE_COL_RE.search(col1):
            de_col, de_vals, de_u, tx_col, tx_vals, tx_u = col2, vals2, unit2, col1, vals1, unit1
        else:
            tx_col, tx_vals, tx_u, de_col, de_vals, de_u = col1, vals1, unit1, col2, vals2, unit2
    else:
        tx_col, tx_vals, tx_u = col1, vals1, unit1
        de_col, de_vals, de_u = None, None, None

    out["tx_channel"] = tx_col
    tx_bits, _ = _binarize_digital(tx_vals, tx_u)
    tx_edge_indices: list[int] = []
    bit_s = None
    if tx_bits is not None:
        tx_edge_indices = [i for i in range(1, len(tx_bits)) if tx_bits[i] != tx_bits[i - 1]]
        out["tx_edge_count"] = len(tx_edge_indices)
        if len(tx_edge_indices) >= 2:
            uinfo = _uart_analysis(times, tx_bits)
            out.update({k: v for k, v in uinfo.items() if k in ("baud", "nearest_standard", "bit_us", "min_run_us")})
            if uinfo.get("bit_us"):
                bit_s = float(uinfo["bit_us"]) * 1e-6
    else:
        out["tx_edge_count"] = 0

    if de_col is not None and de_vals is not None:
        out["de_channel"] = de_col
        de_bits, _ = _binarize_digital(de_vals, de_u)
        if de_bits is None:
            mean_de = statistics.fmean(de_vals)
            de_thresh = 0.5 if de_u == "logic" else 1.2
            de_high = [1 if mean_de >= de_thresh else 0] * len(de_vals)
        else:
            de_high = de_bits
        # Detect DE active-high windows in O(N)
        de_windows: list[tuple[int, int, bool]] = []  # (start_idx, end_idx, observed_release)
        in_win = False
        w_start = 0
        for idx, b in enumerate(de_high):
            if b == 1 and not in_win:
                in_win = True
                w_start = idx
            elif b == 0 and in_win:
                de_windows.append((w_start, idx, True))
                in_win = False
        if in_win:
            de_windows.append((w_start, len(de_high) - 1, False))
        out["de_window_count"] = len(de_windows)
        out["de_never_asserted"] = (len(de_windows) == 0 and len(tx_edge_indices) > 0)
        out["de_stuck_high"] = (len(de_windows) == 1 and not de_windows[0][2] and de_high[0] == 1)

        # O(N) verification of TX edges vs DE windows using bisect
        tx_edges_while_de_low = sum(1 for ei in tx_edge_indices if de_high[ei] == 0)
        tx_edges_after_de_drop = 0
        tx_mid_low_at_de_drop = 0
        guard_s = (bit_s * 12.0) if bit_s else max((times[-1] - times[0]) * 0.25, 1e-4)
        for ws, we, released in de_windows:
            if not released or we >= len(de_high) - 1:
                continue
            t_drop = times[we]
            if tx_bits is not None and tx_bits[we] == 0:
                tx_mid_low_at_de_drop += 1
            pos = bisect.bisect_left(tx_edge_indices, we)
            while pos < len(tx_edge_indices):
                ei = tx_edge_indices[pos]
                if (times[ei] - t_drop) > guard_s:
                    break
                if de_high[ei] == 0:
                    tx_edges_after_de_drop += 1
                pos += 1

        # Verify full-frame coverage: every TX edge occurs while DE=1, DE stays high past
        # the final TX edge + stop-bit margin (>= 0.8 * bit_s), and DE is then observed releasing to 0!
        de_covers_stop_bit = False
        de_released_after_tx = False
        if tx_edge_indices and tx_edges_while_de_low == 0 and bit_s and bit_s > 0:
            last_tx_idx = tx_edge_indices[-1]
            last_tx_t = times[last_tx_idx]
            for ws, we, released in de_windows:
                if ws <= last_tx_idx < we and released:
                    de_released_after_tx = True
                    if (times[we] - last_tx_t) >= bit_s * 0.8:
                        de_covers_stop_bit = True
                    break

        stop_bit_clipped = bool(
            tx_edge_indices and tx_edges_while_de_low == 0 and bit_s and bit_s > 0
            and de_released_after_tx and not de_covers_stop_bit
        )
        premature = (
            tx_edges_after_de_drop >= 1
            or (tx_mid_low_at_de_drop >= 1 and len(tx_edge_indices) >= 2)
            or (len(de_windows) >= 1 and tx_edges_while_de_low >= 1)
            or stop_bit_clipped
        )
        out["tx_edges_while_de_low"] = tx_edges_while_de_low
        out["tx_edges_after_de_drop"] = tx_edges_after_de_drop
        out["de_covers_stop_bit"] = de_covers_stop_bit
        out["de_released_after_tx"] = de_released_after_tx
        out["de_premature_deassert"] = premature
        out["de_covers_full_tx"] = bool(
            not premature
            and not out["de_never_asserted"]
            and not out["de_stuck_high"]
            and len(tx_edge_indices) >= 4
            and tx_edges_while_de_low == 0
            and de_released_after_tx
            and de_covers_stop_bit
        )
        if out["de_never_asserted"]:
            findings.append(f"RS485 发送引脚 {tx_col} 有数据翻转，但方向使能脚 {de_col} 全程保持低电平未拉高。")
        elif premature:
            findings.append(
                f"RS485 方向脚 {de_col} 未完整包覆 {tx_col} 发送过程"
                f"（DE 为低期间存在 {tx_edges_while_de_low} 次 TX 跳变，DE 拉低后仍有 {tx_edges_after_de_drop} 次跳变），"
                "将导致数据帧尾部字节或停止位被截断、从机频报 CRC 校验失败。"
            )
    out["rs485_findings"] = findings
    return out


def _usb_analysis(times, col1, vals1, unit1, col2=None, vals2=None, unit2=None):
    """Analyze USB D+/D- (or VBUS) pull-up speed, polarity swap, and SE0 reset with unit awareness."""
    out = {"bus": "USB"}
    findings: list[str] = []
    dp_col = dm_col = vbus_col = None
    dp_vals = dm_vals = vbus_vals = None
    dp_u = dm_u = vbus_u = None
    for cname, cvals, cunit in ((col1, vals1, unit1), (col2, vals2, unit2)):
        if cname is None or cvals is None:
            continue
        if USB_VBUS_COL_RE.search(cname):
            vbus_col, vbus_vals, vbus_u = cname, cvals, cunit
        elif USB_DP_COL_RE.search(cname) and dp_col is None:
            dp_col, dp_vals, dp_u = cname, cvals, cunit
        elif USB_DM_COL_RE.search(cname) and dm_col is None:
            dm_col, dm_vals, dm_u = cname, cvals, cunit
        elif dp_col is None:
            dp_col, dp_vals, dp_u = cname, cvals, cunit
        else:
            dm_col, dm_vals, dm_u = cname, cvals, cunit

    if vbus_col and vbus_vals:
        if vbus_u == "logic":
            out.update({
                "vbus_channel": vbus_col, "vbus_unit": "logic",
                "vbus_low": False, "vbus_voltage_verified": False,
            })
        else:
            vmin = min(vbus_vals)
            vnom = _percentile(vbus_vals, 0.8)
            out.update({
                "vbus_channel": vbus_col,
                "vbus_nominal_V": round(vnom, 3),
                "vbus_min_V": round(vmin, 3),
                "vbus_low": vmin < 4.4,
                "vbus_voltage_verified": True,
            })
            if vmin < 4.4:
                findings.append(f"USB VBUS 最低跌至 {vmin:.2f} V（低于 4.4 V），存在供电不足或限流跌落。")

    if dp_col and dp_vals is not None:
        dp_max = max(dp_vals)
        dp_min = min(dp_vals)
        dp_bits, _ = _binarize_digital(dp_vals, dp_u or "V")
        dp_edges = sum(1 for i in range(1, len(dp_bits)) if dp_bits[i] != dp_bits[i - 1]) if dp_bits else 0
        out.update({
            "dp_channel": dp_col, "dp_high_V": round(dp_max, 3),
            "dp_low_V": round(dp_min, 3), "dp_edges": dp_edges,
        })
    if dm_col and dm_vals is not None:
        dm_max = max(dm_vals)
        dm_min = min(dm_vals)
        dm_bits, _ = _binarize_digital(dm_vals, dm_u or "V")
        dm_edges = sum(1 for i in range(1, len(dm_bits)) if dm_bits[i] != dm_bits[i - 1]) if dm_bits else 0
        out.update({
            "dm_channel": dm_col, "dm_high_V": round(dm_max, 3),
            "dm_low_V": round(dm_min, 3), "dm_edges": dm_edges,
        })

    if dp_vals is not None and dm_vals is not None:
        is_logic = (dp_u == "logic" or dm_u == "logic")
        low_th = 0.5 if is_logic else 0.6
        high_th = 0.5 if is_logic else 2.4
        out["usb_voltage_level_verified"] = not is_logic

        # Detect SE0 intervals (both D+ and D- <= low_th) and non-SE0 idle/recovered samples
        se0_max_ms = 0.0
        se0_start = None
        non_se0_dp: list[float] = []
        non_se0_dm: list[float] = []
        for idx, (vp, vm) in enumerate(zip(dp_vals, dm_vals)):
            if vp <= low_th and vm <= low_th:
                if se0_start is None:
                    se0_start = times[idx]
            else:
                non_se0_dp.append(vp)
                non_se0_dm.append(vm)
                if se0_start is not None:
                    se0_max_ms = max(se0_max_ms, (times[idx] - se0_start) * 1000.0)
                    se0_start = None
        if se0_start is not None:
            se0_max_ms = max(se0_max_ms, (times[-1] - se0_start) * 1000.0)

        if non_se0_dp:
            dp_act = _percentile(non_se0_dp, 0.85)
            dm_act = _percentile(non_se0_dm, 0.85)
            if is_logic:
                fs_pullup = dp_act >= high_th and dm_act < low_th
                ls_pullup = dm_act >= high_th and dp_act < low_th
                no_pullup = False
            else:
                fs_pullup = dp_act >= high_th and dm_act <= low_th and dp_act > dm_act + 1.0
                ls_pullup = dm_act >= high_th and dp_act <= low_th and dm_act > dp_act + 1.0
                no_pullup = dp_act <= 0.8 and dm_act <= 0.8
        else:
            fs_pullup = False
            ls_pullup = False
            no_pullup = True

        out.update({
            "usb_fs_pullup_detected": fs_pullup,
            "usb_ls_pullup_detected": ls_pullup,
            "usb_no_pullup": no_pullup,
            "usb_se0_max_ms": round(se0_max_ms, 3),
            "usb_se0_reset_detected": (not no_pullup) and se0_max_ms >= 2.5,
        })
        if no_pullup:
            findings.append("USB D+ 与 D- 全程处于低电平，未检出 1.5 kΩ 上拉，主机无法感知设备接入。")
        elif ls_pullup:
            findings.append(
                f"USB 仅 D- 存在高电平上拉（{out['dm_high_V']:.2f}）而 D+ 为低，"
                "若目标器件为全速（FS）USB 设备，强指向 D+/D- 差分线反接或上拉错接至 D-。"
            )
    out["usb_findings"] = findings
    return out


_SUPPLY_COLUMN = re.compile(
    r"^(VIN|VOUT|EN|ENABLE|VDD|VCC|3V3|5V|1V8)(?:[_ (\[]+(?:[muµ]?V|volts?)[)\]]?)?$", re.I)


def _supply_columns(table, spec, primary_unit):
    """Group clearly labelled DC rails only. No unit inheritance between channels."""
    cols = {}
    errors = []
    for i, column in enumerate(table["headers"]):
        if column == spec["time"]:
            continue
        main = column == spec["channel"]
        label = str(spec.get("point") or "") if main else ""
        match = _SUPPLY_COLUMN.fullmatch(label.strip() or column.strip())
        if not match:
            continue
        role = match[1].upper()
        if role == "ENABLE":
            role = "EN"
        units = {u for u in (
            primary_unit if main else None,
            normalize_value_unit(spec.get("secondary_unit")) if column == spec.get("secondary_channel") else None,
            infer_value_unit(column),
            normalize_value_unit(table["unit_row"][i]) if table["unit_row"] else None,
        ) if u}
        if len(units) != 1 or not units.issubset({"V", "mV", "uV", "µV"}):
            errors.append(f"{column} 电压单位缺失或冲突，未纳入电源分析")
            continue
        if role in cols:
            errors.append(f"{role} 存在多个同名测点，未合并通道")
            cols[role] = None
        else:
            cols[role] = (column, units.pop())
    return {k: v for k, v in cols.items() if v}, errors


def capture(base, spec, task="auto", raw_bytes: bytes | None = None, *, _parsed_table=None, _series=None):
    """Read an inclusive time window. Headers, units and probe identity are explicit.

    ``task`` selects the analysis: ``auto`` decides from the declared unit and
    bus column pairing, ``dc`` / ``ripple`` / ``uart`` / ``i2c`` / ``spi`` /
    ``pwm`` / ``reset`` / ``can`` / ``rs485`` / ``usb`` force one.
    A missing time or value unit is reported as ``missing_units`` instead of
    silently producing unitless numbers.  Passing ``raw_bytes`` ensures the
    analysis uses a single immutable snapshot without re-reading disk.
    """
    if task not in ("auto", "dc", "ripple", "uart", "i2c", "spi", "pwm", "reset", "can", "rs485", "usb"):
        raise ValueError(f"不支持的波形分析模式：{task}")
    if raw_bytes is None:
        path = Path(base) / spec["file"]
        raw_bytes = path.read_bytes()
        file_label = path.name
    else:
        file_label = Path(spec.get("file") or "capture.csv").name
    table = _parsed_table if _parsed_table is not None else parse_csv_table(raw_bytes)
    headers = table["headers"]
    unit_row = table["unit_row"]
    row_time_unit = None
    row_val_unit = None
    if unit_row and spec.get("time") in headers:
        row_time_unit = unit_row[headers.index(spec["time"])]
    if unit_row and spec.get("channel") in headers:
        row_val_unit = unit_row[headers.index(spec["channel"])]

    # Auto-detect paired SCL+SDA, SPI SCLK/DATA/CS, or NRST+RAIL columns
    secondary_channel = spec.get("secondary_channel")
    extra_spi_channels: list[str] = []
    if secondary_channel:
        if secondary_channel == spec.get("time"):
            raise ValueError(f"第二通道不能与时间列 {secondary_channel} 相同")
        if secondary_channel == spec.get("channel"):
            raise ValueError(f"第二通道不能与主通道 {secondary_channel} 相同")
    elif spec.get("channel") in headers:
        partner = _infer_i2c_partner_channel(headers, spec["channel"])
        if partner and task in ("auto", "i2c"):
            secondary_channel = partner
        elif task in ("auto", "spi"):
            spi_partners = _infer_spi_partner_channels(headers, spec["channel"])
            if spi_partners:
                secondary_channel = spi_partners[0]
                extra_spi_channels = spi_partners[1:]
        if secondary_channel is None and task in ("auto", "reset"):
            rst_partner = _infer_reset_partner_channel(headers, spec["channel"])
            if rst_partner:
                secondary_channel = rst_partner
        if secondary_channel is None and task in ("auto", "can"):
            can_partner = _infer_can_partner_channel(headers, spec["channel"])
            if can_partner:
                secondary_channel = can_partner
        if secondary_channel is None and task in ("auto", "rs485"):
            rs485_partner = _infer_rs485_partner_channel(headers, spec["channel"])
            if rs485_partner:
                secondary_channel = rs485_partner
        if secondary_channel is None and task in ("auto", "usb"):
            usb_partner = _infer_usb_partner_channel(headers, spec["channel"])
            if usb_partner:
                secondary_channel = usb_partner

    effective_mode_hint = task
    if task == "auto":
        ch0 = spec.get("channel") or ""
        if secondary_channel and (
            (SCL_COL_RE.search(ch0) and SDA_COL_RE.search(secondary_channel))
            or (SDA_COL_RE.search(ch0) and SCL_COL_RE.search(secondary_channel))
        ):
            effective_mode_hint = "i2c"
        elif secondary_channel and (
            (SPI_CLK_COL_RE.search(ch0) and (SPI_DATA_COL_RE.search(secondary_channel) or SPI_CS_COL_RE.search(secondary_channel)))
            or (SPI_CLK_COL_RE.search(secondary_channel) and (SPI_DATA_COL_RE.search(ch0) or SPI_CS_COL_RE.search(ch0)))
        ):
            effective_mode_hint = "spi"
        elif secondary_channel and (
            (RESET_COL_RE.search(ch0) and RAIL_COL_RE.search(secondary_channel))
            or (RAIL_COL_RE.search(ch0) and RESET_COL_RE.search(secondary_channel))
        ):
            effective_mode_hint = "reset"
        elif (secondary_channel and (
            (CANH_COL_RE.search(ch0) and CANL_COL_RE.search(secondary_channel))
            or (CANL_COL_RE.search(ch0) and CANH_COL_RE.search(secondary_channel))
        )) or CAN_SINGLE_COL_RE.search(ch0):
            effective_mode_hint = "can"
        elif secondary_channel and (
            (RS485_DE_COL_RE.search(ch0) and RS485_TX_COL_RE.search(secondary_channel))
            or (RS485_TX_COL_RE.search(ch0) and RS485_DE_COL_RE.search(secondary_channel))
        ):
            effective_mode_hint = "rs485"
        elif secondary_channel and (
            (USB_DP_COL_RE.search(ch0) and USB_DM_COL_RE.search(secondary_channel))
            or (USB_DM_COL_RE.search(ch0) and USB_DP_COL_RE.search(secondary_channel))
        ):
            effective_mode_hint = "usb"
    if effective_mode_hint == "spi" and not extra_spi_channels and spec.get("channel") in headers:
        spi_partners = [
            c for c in _infer_spi_partner_channels(headers, spec["channel"])
            if c != secondary_channel
        ]
        if secondary_channel is None and spi_partners:
            secondary_channel = spi_partners.pop(0)
        extra_spi_channels = spi_partners[:2]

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
    if effective_mode_hint in ("i2c", "spi", "reset", "can", "rs485", "usb") and secondary_channel:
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

    mode = effective_mode_hint if effective_mode_hint in ("dc", "ripple", "uart", "i2c", "spi", "pwm", "reset", "can", "rs485", "usb") else (
        "uart" if norm_v_decl == "logic" else "dc")

    extra_channels_data: list[tuple[str, list[float], str]] = []
    if mode in ("i2c", "spi", "reset", "can", "rs485", "usb") and secondary_channel:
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
        # Optional 3rd/4th SPI channels (e.g. CS + MOSI + MISO alongside SCLK) with full unit validation
        extra_cols: list[tuple[str, str, float]] = []
        if mode == "spi" and extra_spi_channels:
            for cand_c in extra_spi_channels:
                if cand_c not in headers:
                    continue
                uc_row = unit_row[headers.index(cand_c)] if unit_row else None
                uc_hdr = _header_unit(cand_c)
                uc_raw = uc_row or (VALUE_ALIASES.get(uc_hdr) if uc_hdr else None)
                if not uc_raw:
                    continue
                norm_c = normalize_value_unit(uc_raw)
                if norm_c not in VALUE_FACTORS:
                    raise ValueError(f"不支持的 SPI 通道 {cand_c} 单位：{uc_raw}")
                if uc_hdr and uc_hdr in VALUE_ALIASES and norm_c != VALUE_ALIASES[uc_hdr]:
                    raise ValueError(f"通道列 {cand_c} 表头单位（{uc_hdr}）与单位行（{uc_row}）冲突")
                extra_cols.append((cand_c, norm_c, VALUE_FACTORS[norm_c]))
        cols_to_read = [spec["channel"], secondary_channel] + [c[0] for c in extra_cols]
        all_times, series_list = _series_from_table(table, file_label, spec["time"], cols_to_read)
        win_indices = [idx for idx, t in enumerate(all_times) if start <= t <= end]
        if len(win_indices) < 2:
            raise ValueError(f"{file_label} 选窗至少需要两个样本")
        times = [all_times[i] * time_factor for i in win_indices]
        values = [series_list[0][i] * factor for i in win_indices]
        sec_values = [series_list[1][i] * sec_factor for i in win_indices]
        for e_idx, (ec_name, ec_unit, ec_factor) in enumerate(extra_cols):
            extra_channels_data.append(
                (ec_name, [series_list[2 + e_idx][i] * ec_factor for i in win_indices], ec_unit)
            )
    else:
        norm_sec_unit = None
        sec_values = None
        rails, omissions = _supply_columns(table, spec, norm_v_decl) if mode == "dc" else ({}, [])
        dc_columns = list(dict.fromkeys([spec["channel"]] + [col for col, _ in rails.values()]))
        all_times, series_list = _series_from_table(
            table, file_label, spec["time"], dc_columns)
        pairs = [(t, v) for t, v in zip(all_times, series_list[0]) if start <= t <= end]
        if len(pairs) < 2:
            raise ValueError(f"{file_label} 选窗至少需要两个样本")
        times = [t * time_factor for t, _ in pairs]
        values = [v * factor for _, v in pairs]
        if omissions:
            meta["channel_warnings"] = omissions
        if rails:
            meta["supply_channels"] = {}
            for role, (col, unit) in rails.items():
                samples = series_list[dc_columns.index(col)]
                volts = [v * VALUE_FACTORS[unit] for t, v in zip(all_times, samples) if start <= t <= end]
                meta["supply_channels"][role] = {
                    "channel": col, "unit": unit, "mean_V": statistics.fmean(volts),
                    "min_V": min(volts), "max_V": max(volts),
                }

    meta.update(unit=norm_v_decl, window=[start, end], time_unit=norm_t_decl,
                samples=len(values))
    step = statistics.median([b - a for a, b in zip(times, times[1:])])
    meta.update(sample_interval_s=step,
                actual_sample_rate_Hz=round(1 / step, 3) if step > 0 else None,
                window_duration_s=round(times[-1] - times[0], 9))
    meta["task"] = mode
    if _series is not None:
        # Opt-in, transient values for the local comparison viewer only. Never return in reports.
        _series.update(times=times, values=values, secondary=sec_values,
                       secondary_unit=norm_sec_unit, secondary_channel=secondary_channel)
    if mode == "i2c":
        if secondary_channel:
            meta["secondary_channel"] = secondary_channel
            meta["secondary_unit"] = norm_sec_unit
        meta.update(_i2c_analysis(
            times, spec["channel"], values, norm_v_decl,
            secondary_channel, sec_values, norm_sec_unit, step,
        ))
        return meta
    if mode == "spi":
        if secondary_channel:
            meta["secondary_channel"] = secondary_channel
            meta["secondary_unit"] = norm_sec_unit
        named = [(spec["channel"], values, norm_v_decl)]
        if secondary_channel and sec_values is not None:
            named.append((secondary_channel, sec_values, norm_sec_unit))
        named.extend(extra_channels_data)
        meta.update(_spi_analysis(times, named))
        return meta
    if mode == "pwm":
        meta.update(_pwm_analysis(times, values, norm_v_decl))
        return meta
    if mode == "reset":
        if secondary_channel:
            meta["secondary_channel"] = secondary_channel
            meta["secondary_unit"] = norm_sec_unit
        meta.update(_reset_analysis(
            times, spec["channel"], values, norm_v_decl,
            secondary_channel, sec_values, norm_sec_unit,
        ))
        return meta
    if mode == "can":
        if secondary_channel:
            meta["secondary_channel"] = secondary_channel
            meta["secondary_unit"] = norm_sec_unit
        meta.update(_can_analysis(
            times, spec["channel"], values, norm_v_decl,
            secondary_channel, sec_values, norm_sec_unit,
        ))
        return meta
    if mode == "rs485":
        if secondary_channel:
            meta["secondary_channel"] = secondary_channel
            meta["secondary_unit"] = norm_sec_unit
        meta.update(_rs485_analysis(
            times, spec["channel"], values, norm_v_decl,
            secondary_channel, sec_values, norm_sec_unit,
        ))
        return meta
    if mode == "usb":
        if secondary_channel:
            meta["secondary_channel"] = secondary_channel
            meta["secondary_unit"] = norm_sec_unit
        meta.update(_usb_analysis(
            times, spec["channel"], values, norm_v_decl,
            secondary_channel, sec_values, norm_sec_unit,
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
