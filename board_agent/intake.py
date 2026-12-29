"""Turn uploaded design, visual and measurement evidence into a cited diagnosis.

This module is the single intake path for the web desk.  It owns attachment
decoding, ZIP expansion, per-file PDF page selection, text decoding, the
evidence table handed to the tool-calling agent, and the deterministic offline
fallback.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import math
import re
import zipfile
from itertools import chain
from pathlib import PurePosixPath

from . import eda_parser
from .bindings import bind_measurements, bind_retest_support
from .agent import MAX_INITIAL_IMAGES, AgentError, ReviewCancelled, retry_once
from .evidence import (TIME_ALIASES, VALUE_ALIASES, normalize_time_unit,
                       normalize_value_unit, summarize_wave)
from .firmware import read_firmware_snippet
from .insights import diagnostic_view
from .offline import offline_report
from .providers import ProviderError, ScriptedProvider, build, build_auto_candidates
from .report import markdown as report_markdown
from . import acquisition, asbuilt, inspection
from .runtime import redact_sensitive_text
from .samples import guide
from .session import Session, SessionStore
from .tools import EvidenceStore, ToolBox

DESIGN = {".epro", ".epro2", ".eprj3", ".esch2", ".epcb2", ".esym", ".efoo"}
FIRMWARE = {".ioc", ".c", ".h", ".cpp", ".hpp", ".ino", ".ld", ".dts", ".dtsi", ".conf", ".ini"}
FIRMWARE_FILENAMES = {"sdkconfig"}
RUNTIME_LOGS = {".log", ".jsonl"}
CRASH_DUMPS = {".crash", ".dump"}
SYMBOL_MAPS = {".map", ".elf", ".axf"}
PHOTOS = {".jpg", ".jpeg", ".png", ".webp"}
TEXT = {".txt", ".json"}
FORMATS = DESIGN | FIRMWARE | RUNTIME_LOGS | CRASH_DUMPS | SYMBOL_MAPS | PHOTOS | TEXT | {".pdf", ".csv"}
_TXT_RUNTIME_LOG_HINT = re.compile(
    r"\b(?:SYSTEM\s+BOOT|CFSR|HFSR|HardFault|Guru\s+Meditation|HAL_ERROR|HAL_BUSY|HAL_TIMEOUT|IWDGRST|BORRST|RCC_CSR|RCC_RSR|Stack\s+overflow|Task\s+watchdog|configASSERT|VTOR|FLASH_SR|CAN_ESR|BUS_OFF|USBD_FAIL|HighWaterMark|MCAUSE|MEPC)\b",
    re.I,
)
LIMIT = 48 * 1024 * 1024
MAX_FILES = 160
MAX_IMAGES = 16
MAX_MEASUREMENTS = 40
TEXT_LIMIT_CHARS = 12000
PAGE_PATTERN = re.compile(r"[1-9]\d{0,3}(?:\s*,\s*[1-9]\d{0,3}){0,15}")
HEX_BYTES_PATTERN = re.compile(r"[A-Fa-f0-9]{2}(?: [A-Fa-f0-9]{2}){0,31}")
MEASUREMENT_UNITS = {
    "voltage": {"V": 1.0, "mV": 1e-3},
    "resistance": {"Ω": 1.0, "ohm": 1.0, "kΩ": 1e3, "kohm": 1e3, "MΩ": 1e6, "Mohm": 1e6},
    "current": {"A": 1.0, "mA": 1e-3},
}
CANONICAL_M_UNITS = {
    "ohm": "Ω", "Ω": "Ω", "kohm": "kΩ", "kΩ": "kΩ", "Mohm": "MΩ", "MΩ": "MΩ",
    "V": "V", "v": "V", "mV": "mV", "mv": "mV", "A": "A", "a": "A", "mA": "mA", "ma": "mA",
}
CONTINUITY_VALUES = ("导通", "开路", "低阻导通", "高阻开路")
METRIC_LABELS = {
    "voltage": "电压", "resistance": "阻值", "current": "电流",
    "continuity": "通断", "uart_rx": "串口接收", "sw_retest": "软件受控复测",
    "uart_config": "接收端设置", "other": "备注",
}


def _parse_bool_flag(value, field: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("true", "1", "yes"):
            return True
        if token in ("false", "0", "no"):
            return False
    raise ValueError(f"{field} 必须是布尔值（true/false）")


def validate_measurements(entries, existing_ids=None, round_index=1):
    """Validate structured bench measurements/retests and normalize base SI values."""
    if entries is None:
        return []
    if not isinstance(entries, list) or len(entries) > MAX_MEASUREMENTS:
        raise ValueError(f"单轮最多提交 {MAX_MEASUREMENTS} 条实测读数")
    used = set(existing_ids or ())
    next_num = 1
    for mid in used:
        m = re.fullmatch(r"M(\d+)", str(mid))
        if m:
            next_num = max(next_num, int(m.group(1)) + 1)

    cleaned = []
    for raw in entries:
        if not isinstance(raw, dict):
            raise ValueError("实测读数条目必须是对象")
        kind = str(raw.get("kind") or "measured").strip()
        if kind not in ("measured", "retest"):
            raise ValueError("实测类型必须是 measured 或 retest")
        metric = str(raw.get("metric") or "").strip()
        if metric not in METRIC_LABELS:
            raise ValueError(f"不支持的实测项目：{metric}")
        point = str(raw.get("point") or "").strip()[:120]
        if not point:
            raise ValueError("实测读数必须填写测点或网络名")
        condition = str(raw.get("condition") or "").strip()[:160]
        note = str(raw.get("note") or "").strip()[:240]
        check_id = str(raw.get("check_id") or "").strip()[:80] or None
        check_round = raw.get("check_round")
        if check_round is not None:
            if isinstance(check_round, bool) or not isinstance(check_round, int) or check_round < 1:
                raise ValueError("check_round 必须是正整数")
        capture_sha = str(raw.get("capture_sha256") or "").strip().lower() or None
        if capture_sha and not re.fullmatch(r"[0-9a-f]{64}", capture_sha):
            raise ValueError("capture_sha256 必须是 64 位十六进制哈希")

        req_id = str(raw.get("id") or "").strip()
        if req_id and re.fullmatch(r"M[0-9A-Za-z_\-]{1,24}", req_id) and req_id not in used:
            mid = req_id
        else:
            while f"M{next_num}" in used:
                next_num += 1
            mid = f"M{next_num}"
            next_num += 1
        used.add(mid)

        record = {
            "id": mid, "kind": kind, "metric": metric, "point": point,
            "condition": condition, "note": note, "round": round_index,
            "active": True,
        }
        if check_id:
            record["check_id"] = check_id
            if raw.get("check_answer") in ("yes", "no"):
                record["check_answer"] = raw["check_answer"]
        if check_round is not None:
            record["check_round"] = check_round
        if capture_sha:
            record["capture_sha256"] = capture_sha

        if metric in MEASUREMENT_UNITS:
            val_raw = raw.get("value")
            if isinstance(val_raw, bool) or val_raw in (None, ""):
                raise ValueError(f"测点 {point} 的 {METRIC_LABELS[metric]} 读数必须是有效数值")
            try:
                val = float(val_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"测点 {point} 的 {METRIC_LABELS[metric]} 读数无效") from exc
            if not math.isfinite(val):
                raise ValueError(f"测点 {point} 的读数必须是有限数值")
            if metric in ("resistance", "current") and val < 0:
                raise ValueError(f"测点 {point} 的{METRIC_LABELS[metric]}不能为负")
            unit_raw = str(raw.get("unit") or "").strip()
            unit = CANONICAL_M_UNITS.get(unit_raw, unit_raw)
            scale = MEASUREMENT_UNITS[metric].get(unit)
            if scale is None:
                allowed = "/".join(sorted({CANONICAL_M_UNITS.get(u, u) for u in MEASUREMENT_UNITS[metric]}))
                raise ValueError(f"测点 {point} 缺少或使用了不支持的单位（可用：{allowed}）")
            if not math.isfinite(val * scale):
                raise ValueError(f"测点 {point} 的读数在单位换算后超出范围")
            record["value"] = val
            record["unit"] = unit
            limits = raw.get("reference")
            if limits is not None:
                if not isinstance(limits, dict) or limits.get("unit") != unit:
                    raise ValueError("参考范围单位与读数不一致。")
                low, high = limits.get("low"), limits.get("high")
                if any(type(v) not in (int, float) or abs(v) > 1e300 or not math.isfinite(v)
                       for v in (low, high)) or low > high or (metric != "voltage" and low < 0):
                    raise ValueError("参考范围无效，请核对上下限。")
                record["reference"] = {"low": low, "high": high, "unit": unit,
                                       "within": low <= val <= high}
            record["verified"] = True
            if metric == "voltage":
                record["value_V"] = round(val * scale, 6)
            elif metric == "resistance":
                record["value_ohm"] = round(val * scale, 6)
            elif metric == "current":
                record["value_A"] = round(val * scale, 6)
            val_desc = f"{METRIC_LABELS[metric]} {val:g} {unit}"
            if "reference" in record:
                within = "范围内" if record["reference"]["within"] else "范围外"
                val_desc += f"（用户参考 {low:g}–{high:g} {unit}，{within}）"
        elif metric == "continuity":
            val = str(raw.get("value") or "").strip()
            if val not in CONTINUITY_VALUES:
                raise ValueError(f"通断结果仅支持：{' / '.join(CONTINUITY_VALUES)}")
            record["value"] = val
            record["unit"] = ""
            record["verified"] = True
            val_desc = f"通断 {val}"
        elif metric == "uart_config":
            baud = str(raw.get("receiver_baud") or raw.get("value") or "").strip()
            if not re.fullmatch(r"[1-9]\d{0,6}", baud) or int(baud) > 4_000_000:
                raise ValueError("接收波特率必须为 1–4000000 的整数")
            record.update(receiver_baud=int(baud), value=int(baud), unit="baud", verified=False)
            val_desc = f"接收端设置 {baud} baud"
        elif metric == "uart_rx":
            rx_hex = str(raw.get("rx_hex") or raw.get("value") or "").strip().upper()
            rx_hex = " ".join(rx_hex.split())
            if not HEX_BYTES_PATTERN.fullmatch(rx_hex):
                raise ValueError("串口接收记录请填写 1 至 32 个十六进制字节（如 55 55 55 55）")
            record["rx_hex"] = rx_hex
            record["value"] = rx_hex
            record["unit"] = ""
            baud = raw.get("receiver_baud")
            if baud not in (None, ""):
                if not re.fullmatch(r"[0-9]{1,7}", str(baud).strip()):
                    raise ValueError("接收波特率必须是正整数")
                try:
                    baud_int = int(baud)
                except (TypeError, ValueError) as exc:
                    raise ValueError("接收波特率必须是正整数") from exc
                if not 1 <= baud_int <= 4_000_000:
                    raise ValueError("接收波特率超出有效范围（1–4000000）")
                record["receiver_baud"] = baud_int
            if raw.get("only_receiver_changed") is not None:
                record["only_receiver_changed"] = _parse_bool_flag(
                    raw.get("only_receiver_changed"), "only_receiver_changed"
                )
            record["verified"] = True
            baud_txt = f" @ {record['receiver_baud']} baud" if record.get("receiver_baud") else ""
            val_desc = f"串口接收 {rx_hex}{baud_txt}"
        elif metric == "sw_retest":
            change = str(raw.get("change_summary") or raw.get("value") or "").strip()[:240]
            if not change:
                raise ValueError(f"测点 {point} 的软件受控复测必须填写修改项说明")
            only_target = (
                _parse_bool_flag(raw.get("only_target_changed"), "only_target_changed")
                if raw.get("only_target_changed") is not None else False
            )
            passed = (
                _parse_bool_flag(raw.get("passed"), "passed")
                if raw.get("passed") is not None else False
            )
            observed = str(raw.get("observed_result") or "").strip()[:240]
            record["change_summary"] = change
            record["only_target_changed"] = only_target
            record["passed"] = passed
            if observed:
                record["observed_result"] = observed
            record["value"] = change
            record["unit"] = ""
            # Only a single-variable passing retest can become verified retest evidence.
            record["verified"] = bool(kind == "retest" and only_target and passed)
            status_txt = "记录为已恢复" if passed else "未确认恢复"
            val_desc = f"软件复测（{status_txt}）{change[:60]}"
        else:
            val = str(raw.get("value") or "").strip()[:400]
            if not val:
                raise ValueError(f"测点 {point} 的备注内容不能为空")
            record["value"] = val
            record["unit"] = ""
            # Free-text notes never unlock confirmed status.
            record["verified"] = False
            val_desc = f"备注 {val[:80]}"

        prefix = "复测" if kind == "retest" else ("实测" if record["verified"] else "记录")
        cond_txt = f"（{condition}）" if condition else ""
        record["label"] = f"{prefix} · {point} · {val_desc}{cond_txt}"
        cleaned.append(record)
    return cleaned


def _validate_setup(setup):
    if not isinstance(setup, dict):
        raise ValueError("仪器条件必须是对象")
    result = {}
    for key in ("load_mA", "input_V", "bandwidth_MHz", "sample_rate_Hz", "probe_factor", "channel_factor"):
        value = setup.get(key)
        if value in (None, ""):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"仪器条件 {key} 数值无效") from exc
        if (isinstance(value, bool) or not math.isfinite(number)
                or number < 0 or (key != "load_mA" and not number)
                or (key.endswith("_factor") and not .01 <= number <= 100000)):
            raise ValueError(f"仪器条件 {key} 超出有效范围")
        result[key] = number
    for key in ("probe", "coupling"):
        if setup.get(key) in (None, ""):
            continue
        value = setup[key]
        if not isinstance(value, str) or not value.strip() or len(value) > 120:
            raise ValueError(f"仪器条件 {key} 无效")
        if key == "coupling" and value.upper() not in ("AC", "DC"):
            raise ValueError("耦合方式必须为 AC 或 DC")
        result[key] = value.strip() if key == "probe" else value.upper()
    return result


def _validate_csv_specs(raw_specs):
    if raw_specs is None:
        return {}
    if not isinstance(raw_specs, dict) or len(raw_specs) > MAX_FILES:
        raise ValueError("CSV 单位配置格式无效")
    cleaned = {}
    for key, spec in raw_specs.items():
        if not isinstance(key, str) or not key.strip() or len(key) > 450:
            continue
        if not isinstance(spec, dict):
            raise ValueError(f"CSV 配置 {key} 必须是对象")
        entry = {}
        t_unit = str(spec.get("time_unit") or "").strip()
        if t_unit:
            norm_t = normalize_time_unit(t_unit)
            if str(norm_t).lower() not in TIME_ALIASES:
                raise ValueError(f"不支持的时间单位：{t_unit}")
            entry["time_unit"] = TIME_ALIASES[str(norm_t).lower()]
        v_unit = str(spec.get("unit") or "").strip()
        if v_unit:
            norm_v = normalize_value_unit(v_unit)
            if str(norm_v).lower() not in VALUE_ALIASES:
                raise ValueError(f"不支持的数值单位：{v_unit}")
            entry["unit"] = VALUE_ALIASES[str(norm_v).lower()]
        task = str(spec.get("task") or "").strip()
        if task:
            if task not in ("auto", "dc", "ripple", "uart", "i2c", "spi", "pwm", "reset", "can", "rs485", "usb"):
                raise ValueError(f"不支持的波形分析模式：{task}")
            if task != "auto":
                entry["task"] = task
        sec_ch = str(spec.get("secondary_channel") or "").strip()
        if sec_ch:
            if entry.get("channel") and sec_ch == entry["channel"]:
                raise ValueError(f"第二通道不能与主通道 {sec_ch} 相同")
            entry["secondary_channel"] = sec_ch[:120]
        sec_unit = str(spec.get("secondary_unit") or "").strip()
        if sec_unit:
            norm_su = normalize_value_unit(sec_unit)
            if str(norm_su).lower() not in VALUE_ALIASES:
                raise ValueError(f"不支持的第二通道单位：{sec_unit}")
            entry["secondary_unit"] = VALUE_ALIASES[str(norm_su).lower()]
        channel = str(spec.get("channel") or "").strip()[:120]
        if channel:
            entry["channel"] = channel
            if channel == sec_ch:
                raise ValueError(f"第二通道不能与主通道 {sec_ch} 相同")
        point = str(spec.get("point") or "").strip()[:120]
        if point:
            entry["point"] = point
        if "window" in spec:
            window = spec["window"]
            if (not isinstance(window, list) or len(window) != 2
                    or any(type(v) not in (int, float) or not -1e100 < v < 1e100 for v in window)
                    or window[0] >= window[1]):
                raise ValueError("采样时间窗需填写两个有限数字，且起点小于终点")
            entry["window"] = [float(v) for v in window]
        if "sync" in spec:
            from .timing import validate_sync
            entry["sync"] = validate_sync(spec["sync"])
        if "setup" in spec:
            entry["setup"] = _validate_setup(spec["setup"])
        if "probe" in spec:
            probe = spec["probe"]
            if (not isinstance(probe, list) or len(probe) != 2 or
                    not all(isinstance(s, str) and 0 < len(s.strip()) <= 80 for s in probe)):
                raise ValueError("PCB 测点应为 [器件位号, 引脚号]")
            entry["probe"] = [s.strip() for s in probe]
        cleaned[key.strip()] = entry
    return cleaned


class UploadList(list):
    """Attachment list that also carries the names ZIP expansion had to skip."""

    def __init__(self, *args, skipped=None):
        super().__init__(*args)
        self.skipped = skipped or []


def _decode_text(raw: bytes) -> tuple[str, str]:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8/replace"


def uploads(entries):
    """Decode base64 attachments, expanding archives and reporting skipped members.

    ``.epro`` / ``.epro2`` are archives too: their uncompressed content is
    charged against the same 48 MiB budget as everything else, so a small
    archive cannot smuggle an unbounded project into memory.
    """
    if not isinstance(entries, list) or len(entries) > MAX_FILES:
        raise ValueError(f"每次最多接收 {MAX_FILES} 个文件")
    result, skipped = [], []
    total = 0

    def charge(size, what):
        nonlocal total
        total += size
        if total > LIMIT:
            raise ValueError(f"{what} 超过 48 MiB 解包预算")

    def _archive_uncompressed(member_name, raw_bytes):
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as nested:
            return sum(m.file_size for m in nested.infolist() if not m.is_dir())

    def add(name, raw, charged_size=None):
        charge(len(raw) if charged_size is None else charged_size, name)
        if len(result) >= MAX_FILES:
            raise ValueError("工程及其他附件解包后限 48 MiB、160 个文件")
        result.append((name, raw))

    for item in entries:
        if not isinstance(item, dict) or "name" not in item or not isinstance(item.get("data"), (str, bytes)):
            raise ValueError("附件结构无效")
        name = item["name"]
        if not isinstance(name, str) or not name or len(name) > 450:
            raise ValueError("文件名无效")
        raw = base64.b64decode(item["data"], validate=True)
        ext = PurePosixPath(name).suffix.lower()
        if ext == ".zip" or (ext == ".eprj3" and zipfile.is_zipfile(io.BytesIO(raw))):
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                before = len(result)
                for member in archive.infolist():
                    if member.is_dir():
                        continue
                    inner = PurePosixPath(member.filename)
                    inner_ext = inner.suffix.lower()
                    if inner_ext not in FORMATS and inner.name.lower() not in FIRMWARE_FILENAMES:
                        skipped.append(f"{name}/{member.filename}")
                        continue
                    if member.file_size > LIMIT - total or len(result) >= MAX_FILES:
                        raise ValueError("工程超过解析上限")
                    member_bytes = archive.read(member)
                    charged = len(member_bytes)
                    if inner_ext in (".epro", ".epro2") and zipfile.is_zipfile(io.BytesIO(member_bytes)):
                        charged = max(charged, _archive_uncompressed(member.filename, member_bytes))
                    add(f"{name}/{member.filename}", member_bytes, charged_size=charged)
                if before == len(result):
                    raise ValueError("压缩包内没有可用的设计、波形、图片、PDF 或固件文件")
        elif ext in (".epro", ".epro2") and zipfile.is_zipfile(io.BytesIO(raw)):
            uncompressed = _archive_uncompressed(name, raw)
            if uncompressed > LIMIT - total:
                raise ValueError(f"{name} 解压后超过 48 MiB 预算（{uncompressed} 字节）")
            add(name, raw, charged_size=max(len(raw), uncompressed))
        elif ext in FORMATS or PurePosixPath(name).name.lower() in FIRMWARE_FILENAMES:
            add(name, raw)
        else:
            raise ValueError("不支持的附件格式：" + name)
    names = {}
    for name, raw in result:
        if name in names and names[name] != raw:
            raise ValueError(f"本轮有多个内容不同的同名附件 {name}，请分别命名后再添加。")
        names[name] = raw
    return UploadList(result, skipped=skipped)


def _pillow():
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise ValueError("处理图片需要 Pillow，请安装 Pillow 或 jlceda-board-agent[web]。") from exc
    return Image, ImageOps


def image_payload(image, label):
    Image, ImageOps = _pillow()
    image = ImageOps.exif_transpose(image)
    image.thumbnail((2400, 2400))
    rgb = Image.new("RGB", image.size, "white")
    if "A" in image.getbands() or "transparency" in image.info:
        rgba = image.convert("RGBA")
        rgb.paste(rgba, mask=rgba.getchannel("A"))
    else:
        rgb.paste(image.convert("RGB"))
    output = io.BytesIO()
    rgb.save(output, "JPEG", quality=91)
    return {"name": label, "data": base64.b64encode(output.getvalue()).decode("ascii")}


wave = summarize_wave


def _parse_pages(text, label):
    if isinstance(text, (list, tuple)):
        pages = [int(n) for n in text]
        if any(n < 1 for n in pages):
            raise ValueError(f"{label} 页码必须为正整数")
        return list(dict.fromkeys(pages))
    if isinstance(text, int) and not isinstance(text, bool):
        if text < 1:
            raise ValueError(f"{label} 页码必须为正整数")
        return [text]
    text = (text or "").strip()
    if not text:
        return []
    if not PAGE_PATTERN.fullmatch(text):
        raise ValueError(f"{label} 页码用英文逗号分隔，最多 16 页")
    return list(dict.fromkeys(map(int, text.split(","))))


def _region_bounds(region, oriented):
    """Accept a legacy quadrant name or a normalised ``[x1, y1, x2, y2]`` box."""
    width, height = oriented.size
    if isinstance(region, dict):
        region = region.get("box")
    if isinstance(region, (list, tuple)) and len(region) == 4:
        x1, y1, x2, y2 = (float(v) for v in region)
        if not all(0 <= v <= 1 for v in (x1, y1, x2, y2)) or x2 <= x1 or y2 <= y1:
            raise ValueError("图片区域无效")
        return (int(x1 * width), int(y1 * height), int(x2 * width), int(y2 * height))
    quadrant = {"左上": (0, 0), "右上": (1, 0), "左下": (0, 1), "右下": (1, 1)}.get(region)
    if quadrant is None:
        raise ValueError("图片区域无效")
    x, y = quadrant
    return (x * (width // 2), y * (height // 2),
            width if x else max(1, width // 2),
            height if y else max(1, height // 2))


def _roi_bytes(image):
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, "JPEG", quality=92)
    return buffer.getvalue()


def prepare(description, files, pages=None, regions=None, pdf_pages=None, meta=None,
            measurements=None, csv_specs=None, target_board="", current_round=None, specimen=""):
    """Build the evidence table, the image payload and the parsed board model."""
    regions = regions or {}
    pdf_pages = pdf_pages or {}
    meta = meta or {}
    csv_specs = csv_specs or {}
    measurements = list(measurements or ())
    evidence = [{"id": "E0", "name": "用户描述", "kind": "text", "detail": description}]
    store = EvidenceStore()
    store.add(evidence[0])
    images, warnings = [], []
    skipped = getattr(files, "skipped", [])
    if skipped:
        warnings.append("压缩包内以下文件未被读取：" + "、".join(skipped[:20])
                        + ("…" if len(skipped) > 20 else ""))

    def attach(image, label):
        if len(images) >= MAX_IMAGES:
            raise ValueError("本轮最多分析 16 张图片或 PDF 页面，请缩小页码或分批选择材料")
        images.append(image_payload(image, label))

    design_files = [(name, raw) for name, raw in files
                    if PurePosixPath(name).suffix.lower() in DESIGN]
    ir = eda_parser.parse_files(design_files, meta) if design_files else None
    if ir is not None:
        ir = ir.scoped(target_board)
        warnings.extend(ir.warnings)

    for index, (name, raw) in enumerate(files, 1):
        ext = PurePosixPath(name).suffix.lower()
        eid = f"E{index}"
        record = {"id": eid, "name": name, "kind": "text",
                  "sha256": hashlib.sha256(raw).hexdigest(), "raw": raw}
        try:
            if ext in PHOTOS:
                record["kind"] = "image"
                Image, ImageOps = _pillow()
                try:
                    photo = Image.open(io.BytesIO(raw))
                except Image.DecompressionBombError as exc:
                    raise ValueError("图片超过 6500 万像素") from exc
                with photo as image:
                    if image.width * image.height > 65_000_000:
                        raise ValueError("图片超过 6500 万像素")
                    record["detail"] = {"pixels": image.size,
                                        "view": "完整图像，最长边 2400 像素"}
                    attach(image, eid)
                    region = regions.get(name)
                    if region:
                        oriented = ImageOps.exif_transpose(image)
                        bounds = _region_bounds(region, oriented)
                        label = f"{eid}-ROI"
                        attach(oriented.crop(bounds), label)
                        sub = {"id": label, "name": f"{name} · ROI", "kind": "image",
                               "raw": _roi_bytes(oriented.crop(bounds)),
                               "detail": {"pixel_box": bounds, "source": eid}}
                        evidence.append(sub)
                        store.add(sub)
            elif ext == ".pdf":
                try:
                    import pymupdf
                except ImportError as exc:
                    raise ValueError("处理 PDF 需要 PyMuPDF，请安装 PyMuPDF>=1.24.3 或 "
                                     "jlceda-board-agent[web]。") from exc
                Image, _ = _pillow()
                record["kind"] = "pdf"
                selected = _parse_pages(pdf_pages.get(name), f"{name} 的")
                with pymupdf.open(stream=raw, filetype="pdf") as doc:
                    if doc.needs_pass:
                        raise ValueError("请上传已解密 PDF")
                    if not selected:
                        selected = _parse_pages(pages, "PDF") or \
                            list(range(1, min(len(doc), 4) + 1))
                    if any(n > len(doc) for n in selected):
                        raise ValueError("选择的页码超出此 PDF")
                    record["detail"] = {"pages": len(doc), "reviewed": selected}
                    if len(selected) < len(doc):
                        warnings.append(f"{eid} 共 {len(doc)} 页，本轮读取 {selected}。")
                    for n in selected:
                        page = doc[n - 1]
                        label = f"{eid}-P{n}"
                        scale = min(2.2, 1800 / max(page.rect.width, page.rect.height, 1))
                        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale),
                                              colorspace=pymupdf.csRGB, alpha=False)
                        attach(Image.frombytes("RGB", (pix.width, pix.height), pix.samples),
                               label)
                        sub = {"id": label, "name": f"{name} 第 {n} 页", "kind": "pdf",
                               "detail": page.get_text()[:4000]}
                        evidence.append(sub)
                        store.add(sub)
            elif ext in DESIGN:
                record["kind"] = "design"
                if ext == ".eprj3" and not zipfile.is_zipfile(io.BytesIO(raw)):
                    manifest = json.loads(_decode_text(raw)[0])
                    if not isinstance(manifest, dict) or "profile" not in manifest:
                        raise ValueError("需要目录格式 .eprj3 工程索引")
                    profile = manifest["profile"]
                    record["detail"] = {"project": manifest.get("name"), "documents": {
                        key: [v.get("title") or v.get("name")
                              for v in profile.get(key, {}).values()]
                        for key in ("boards", "schematics", "sheets", "pcbs")}}
                    present = {PurePosixPath(n).suffix.lower() for n, _ in files}
                    for suffix in (".esch2", ".epcb2"):
                        if suffix not in present:
                            warnings.append(f"{eid} 当前只提供部分工程，缺少 {suffix}，"
                                            "可选择工程文件夹或 ZIP。")
                else:
                    mine = [doc for doc in (ir.documents if ir else [])
                            if (doc.identity or {}).get("source_file") == name]
                    record["detail"] = [eda_parser.summarize_document(doc, description)
                                        for doc in mine[:6]]
            elif ext == ".csv":
                record["kind"] = "csv"
                spec = dict(csv_specs.get(record["sha256"]) or csv_specs.get(name) or {})
                if spec.get("probe"):
                    ref, pin = spec["probe"]
                    matches = [(doc, comp) for doc in (ir.documents if ir else []) if doc.domain == "PCB"
                               for comp in doc.components.values() if comp.ref == ref and pin in comp.pads]
                    if len(matches) == 1 and len(ir.groups()) == 1:
                        doc, comp = matches[0]
                        net = comp.pads[pin].get("net")
                        if net:
                            record["probe_location"] = {
                                "ref": ref, "pin": pin, "net": net, "document_uuid": doc.uuid,
                                "object_ids": [comp.id], "source_file": (doc.identity or {}).get("source_file"),
                            }
                    if "probe_location" not in record:
                        warnings.append(f"{eid} 无法唯一匹配 PCB 测点 {ref}-{pin}，请确认板号和引脚。")
                if spec:
                    record["spec"] = spec
                record["detail"] = wave(raw, spec=spec)
                if record["detail"]["missing_units"]:
                    warnings.append(f"{eid} 的列名缺少单位，"
                                    "analyze_waveform 会返回 missing_units 而不输出数值；可在附件下方补选单位。")
            elif ext in FIRMWARE or PurePosixPath(name).name.lower() in FIRMWARE_FILENAMES:
                record["kind"] = "firmware"
                text, encoding = _decode_text(raw)
                redacted, n_red = redact_sensitive_text(text[:TEXT_LIMIT_CHARS])
                record["detail"] = redacted
                if n_red:
                    warnings.append(f"{eid} 检测到 {n_red} 处敏感凭据字段，已在摘要与模型上下文中自动脱敏。")
                if len(text) > TEXT_LIMIT_CHARS:
                    warnings.append(f"{eid} 文本摘录上限为 {TEXT_LIMIT_CHARS} 字符"
                                    f"（按字符计，当前 {len(text)} 字符，{encoding}）。")
            elif ext in RUNTIME_LOGS or ext in CRASH_DUMPS or name.lower().endswith(".snapshot.json"):
                if name.lower().endswith(".snapshot.json"):
                    record["kind"] = "register_snapshot"
                elif ext in CRASH_DUMPS:
                    record["kind"] = "crash_dump"
                elif ext == ".jsonl":
                    record["kind"] = "runtime_trace"
                else:
                    record["kind"] = "runtime_log"
                text, encoding = _decode_text(raw)
                redacted, n_red = redact_sensitive_text(text[:TEXT_LIMIT_CHARS])
                record["detail"] = redacted
                if n_red:
                    warnings.append(f"{eid} 检测到 {n_red} 处敏感凭据字段，已在摘要与模型上下文中自动脱敏。")
                if len(text) > TEXT_LIMIT_CHARS:
                    warnings.append(f"{eid} 运行日志摘录上限为 {TEXT_LIMIT_CHARS} 字符"
                                    f"（当前 {len(text)} 字符，{encoding}；完整扫描由 analyze_runtime 执行）。")
            elif ext in SYMBOL_MAPS:
                record["kind"] = "symbol_map"
                if ext == ".map":
                    text, encoding = _decode_text(raw)
                    record["detail"] = f"链接符号表 {name}（{len(text.splitlines())} 行，{encoding}；由 analyze_runtime 按需反查函数区间）"
                else:
                    record["detail"] = "固件调试映像，仅在本机读取符号、构建编号和行表。"
            else:
                text, encoding = _decode_text(raw)
                redacted, n_red = redact_sensitive_text(text[:TEXT_LIMIT_CHARS])
                # Auto-promote .txt files containing runtime/crash/RTOS signatures to runtime_log
                # so location.software validation and read-only snippet slicing work seamlessly!
                if ext == ".txt" and _TXT_RUNTIME_LOG_HINT.search(redacted):
                    record["kind"] = "runtime_log"
                else:
                    record["kind"] = "text"
                record["detail"] = redacted
                if n_red:
                    warnings.append(f"{eid} 检测到 {n_red} 处敏感凭据字段，已在摘要与模型上下文中自动脱敏。")
                if len(text) > TEXT_LIMIT_CHARS:
                    warnings.append(f"{eid} 文本摘录上限为 {TEXT_LIMIT_CHARS} 字符"
                                    f"（按字符计，当前 {len(text)} 字符，{encoding}）。")
        except (ValueError, KeyError, TypeError, IndexError, UnicodeError,
                csv.Error, RuntimeError, OSError, zipfile.BadZipFile) as exc:
            raise ValueError(f"{name} 解析失败。{exc}") from exc
        evidence.append(record)
        store.add(record)

    # Register structured bench measurements / retests AFTER file attachments so
    # evidence IDs never collide or drift onto an attachment slot.
    bind_measurements(measurements, store, ir, current_round, specimen)
    acquisition.conflicts(measurements)
    next_index = len(files) + 1
    for m in measurements:
        if not m.get("active", True):
            continue
        eid = f"E{next_index}"
        next_index += 1
        stale = bool(m.get("stale_reason"))
        verified = bool(m.get("verified", False)) and not stale
        if stale:
            warnings.append(f"{eid}（{m['id']}）{m['stale_reason']}，不再用于本轮确认。")
        ev_kind = m["kind"] if verified else "text"
        detail = {k: v for k, v in m.items()
                  if k in ("id", "kind", "metric", "point", "value", "unit", "value_V",
                           "value_ohm", "value_A", "condition", "check_id", "check_round",
                           "check_answer", "reference",
                           "rx_hex", "receiver_baud", "only_receiver_changed",
                           "change_summary", "only_target_changed", "passed", "observed_result",
                           "capture_sha256", "note", "round") and v not in (None, "")}
        if stale:
            detail["stale"] = True
        rec = {
            "id": eid,
            "name": m.get("label") or f"{m['point']} · {m['value']}",
            "kind": ev_kind,
            "measurement_id": m["id"],
            "verified": verified,
            "stale": stale, "stale_reason": m.get("stale_reason", ""),
            "detail": detail,
        }
        evidence.append(rec)
        store.add(rec)
    return evidence, images, warnings, store, ir


def extract(description, files, pages, regions=None, pdf_pages=None, meta=None):
    """Backwards compatible view of :func:`prepare`."""
    evidence, images, warnings, _, _ = prepare(description, files, pages, regions,
                                               pdf_pages, meta)
    return evidence, images, warnings


def resolve_provider(mode, config=None):
    """Pick a backend.

    ``auto`` really probes DSH, then an OpenAI-compatible endpoint, then
    Gemini, and only falls back to the deterministic engine when none of them
    is configured.  Returns ``(provider, reason)``.
    """
    if mode == "offline":
        return None, "已选择离线确定性模式"
    try:
        return build(mode, config), None
    except ProviderError as exc:
        if mode in (None, "auto"):
            return None, str(exc)
        raise


def _session_history(session, current_round, excluded):
    """Read each retained blob once. Never silently fall back to an incomplete record."""
    seen = set(excluded)
    for past in session.rounds:
        if past["round"] >= current_round:
            continue
        for attachment in past["attachments"]:
            digest = attachment["sha256"]
            if digest in seen:
                continue
            seen.add(digest)
            blob = session.path / attachment["blob"]
            if not blob.is_file():
                raise ValueError(f"历史附件 {attachment['name']} 不存在，请移除后重新上传。")
            raw = blob.read_bytes()
            if hashlib.sha256(raw).hexdigest() != digest:
                raise ValueError(f"历史附件 {attachment['name']} 内容已更改，请移除后重新上传。")
            yield attachment["name"], raw


def _prior_rounds_note(session, current_round, *, for_model=False):
    lines = []
    for past in session.rounds[max(0, current_round-5):current_round-1]:
        if past["round"] >= current_round or not past.get("report"):
            continue
        if for_model and "description" not in past.get("model_scope", inspection.GROUPS):
            continue
        lines.append(f"第 {past['round']} 轮用户记录：{past['description'][:2400]}")
    return "\n".join(lines)[-TEXT_LIMIT_CHARS:]


def _preserve_retests(local, proposed, toolbox, candidate_tools):
    """Use the recorded test result for acceptance. Keep model follow-up checks."""
    accepted = []
    for item in local["hypotheses"]:
        if item["status"] != "confirmed":
            continue
        evidence = set(item["evidence"])
        if not any(toolbox.store.get(eid).get("kind") == "retest"
                   and toolbox.store.get(eid).get("detail", {}).get("metric") in ("sw_retest", "uart_rx")
                   for eid in evidence):
            continue
        for eid in evidence:
            original = toolbox.waveform_analyses.get(eid)
            if original and candidate_tools.waveform_analyses.get(eid) != original:
                raise AgentError("模型改变了已验收复测的波形分析条件")
        match = next((h for h in proposed["hypotheses"] if h["status"] == "confirmed"
                      and item.get("rule_id") == h.get("rule_id")
                      and evidence.issubset(h["evidence"])), None)
        if not match or proposed["conclusion_status"] != "confirmed":
            raise AgentError("模型未保留已核验的受控复测结果")
        proposed["hypotheses"].remove(match)
        accepted.append(item)
    if accepted:
        proposed["hypotheses"] = accepted + proposed["hypotheses"]
        proposed["summary"] = local["summary"]
        proposed["model_trace"]["local_retests"] = len(accepted)


def review(data, provider=None, session_store=None, on_step=None, cancel_event=None, *, _preview=False):
    """Run one round of the joint diagnosis and return a validated report."""
    def check_cancelled():
        if cancel_event is not None and cancel_event.is_set():
            raise ReviewCancelled("本轮分析已取消")

    check_cancelled()
    description = data.get("description", "")
    if not isinstance(description, str) or len(description) > TEXT_LIMIT_CHARS:
        raise ValueError(f"描述上限为 {TEXT_LIMIT_CHARS} 字")
    description, redactions = redact_sensitive_text(description)
    files = uploads(data.get("files", []))
    raw_measurements = data.get("measurements")
    if raw_measurements is not None and not isinstance(raw_measurements, list):
        raise ValueError("实测读数必须是数组")
    excluded_mids = set(str(x) for x in (data.get("excluded_measurement_ids") or ()) if x)
    if (not description.strip() and not files and not raw_measurements and not excluded_mids
            and not (data.get("session_id") and data.get("excluded_shas"))):
        raise ValueError("请填写故障现象、添加附件或录入实测读数")
    regions = data.get("regions", {})
    if not isinstance(regions, dict):
        raise ValueError("图片区域无效")
    pdf_pages = data.get("pdf_pages", {})
    if not isinstance(pdf_pages, dict):
        raise ValueError("PDF 页码映射无效")
    eda_meta = data.get("eda_meta", {})
    if not isinstance(eda_meta, dict):
        raise ValueError("EDA 图页身份映射无效")
    new_csv_specs = _validate_csv_specs(data.get("csv_specs"))
    req_source = data.get("source")
    if req_source not in (None, "", "measured", "synthetic"):
        raise ValueError("source 仅支持 measured 或 synthetic")

    store_ = session_store or SessionStore()
    if data.get("session_id"):
        session = store_.load(data["session_id"])
    elif _preview:
        # Parsing and validating a draft must not create a visible session or persist bytes.
        session = Session(store_.root / "_preview", {"id": "preview0", "rounds": [], "blobs": {}, "meta": {}})
    else:
        session = store_.create({"source": req_source or "web", "mode": data.get("mode")})
    if req_source == "synthetic" or session.state.get("source") == "synthetic":
        session.state["source"] = "synthetic"
    else:
        session.state.setdefault("source", "measured")
    sample = data.get("sample")
    if sample is not None:
        if not isinstance(sample, dict) or session.state["source"] != "synthetic":
            raise ValueError("演示步骤只能用于模拟会话")
        sample = guide(sample.get("id"), sample.get("stage"))
        session.state["sample"] = sample
    target_board = data.get("target_board", session.state.get("target_board", ""))
    if not isinstance(target_board, str) or len(target_board) > 450:
        raise ValueError("目标板号无效")

    physical = asbuilt.resolve(store_, session, data)
    next_round_idx = len(session.rounds) + 1
    existing_measurements = list(session.state.get("measurements") or [])
    existing_ids = {m["id"] for m in existing_measurements if isinstance(m, dict) and m.get("id")}
    validated_new_m = validate_measurements(raw_measurements, existing_ids=existing_ids,
                                            round_index=next_round_idx)

    # Mark excluded measurements inactive permanently so deleted readings never resurrect.
    merged_measurements = []
    for item in existing_measurements:
        if not isinstance(item, dict):
            continue
        copy_item = dict(item)
        if copy_item.get("id") in excluded_mids:
            copy_item["active"] = False
        merged_measurements.append(copy_item)
    merged_measurements.extend(validated_new_m)
    active_measurements = [m for m in merged_measurements if m.get("active", True)]

    memory_only_software = _parse_bool_flag(
        data.get("memory_only_software", session.state.get("memory_only_software", False)),
        "memory_only_software")
    session.state["memory_only_software"] = memory_only_software
    skipped_sw_persist = []
    memory_only_shas: list[str] = []
    round_record = session.new_round(description)
    round_record["measurements"] = validated_new_m
    persist_files = []
    for name, raw in files:
        ext_f = PurePosixPath(name).suffix.lower()
        is_sw_privacy = (
            ext_f in (FIRMWARE | RUNTIME_LOGS | CRASH_DUMPS | SYMBOL_MAPS | TEXT)
            or PurePosixPath(name).name.lower() in FIRMWARE_FILENAMES
            or name.lower().endswith(".snapshot.json")
        )
        if memory_only_software and is_sw_privacy:
            skipped_sw_persist.append(name)
            memory_only_shas.append(hashlib.sha256(raw).hexdigest())
            continue
        persist_files.append((name, raw))

    # Persist plugin board identities and CSV overrides across rounds so a page
    # reload never strips project/board metadata or user-declared CSV units.
    persisted_meta = dict(session.state.get("eda_meta") or {})
    persisted_meta.update(eda_meta)
    session.state["eda_meta"] = persisted_meta
    persisted_csv_specs = dict(session.state.get("csv_specs") or {})
    for spec_key, spec_val in new_csv_specs.items():
        if spec_val:
            persisted_csv_specs[spec_key] = spec_val
        else:
            persisted_csv_specs.pop(spec_key, None)
    removed, restored = data.get("excluded_shas", []), data.get("restored_shas", [])
    for values in (removed, restored):
        if not isinstance(values, list) or not all(
                isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha) for sha in values):
            raise ValueError("移除或恢复附件需提供 SHA-256 列表")
    excluded = set(session.state.get("excluded_shas") or ())
    incoming = {name: hashlib.sha256(raw).hexdigest() for name, raw in files}
    # A previous file with the same name is not a second active measurement.
    # Keep the original blob in its round, but never inherit units from that name.
    replaced = set()
    for previous_round in session.rounds[:-1]:
        for attachment in previous_round.get("attachments", ()):
            name, digest = attachment["name"], attachment["sha256"]
            if name in incoming and incoming[name] != digest and digest not in excluded:
                excluded.add(digest)
                replaced.add(name)
                if name not in new_csv_specs:
                    persisted_csv_specs.pop(name, None)
                if name not in eda_meta:
                    persisted_meta.pop(name, None)
    historical = asbuilt.prior_captures(session, physical) - set(incoming.values())
    excluded.update(historical)
    excluded.difference_update(incoming.values())
    excluded.difference_update(set(restored) - historical)
    excluded.update(removed)
    session.state["excluded_shas"] = sorted(excluded.intersection(session.state["blobs"]))
    for ex_sha in excluded:
        persisted_csv_specs.pop(ex_sha, None)
    session.state["csv_specs"] = persisted_csv_specs
    session.state["measurements"] = merged_measurements

    # A follow-up round must still see the project, photos and waveforms of the
    # earlier rounds: merge them back in, deduplicated by content hash, while
    # respecting any hashes the user explicitly excluded in this round.
    merged = []
    seen = set()
    for name, raw in chain(_session_history(session, round_record["round"], excluded), files):
        digest = hashlib.sha256(raw).hexdigest()
        if digest in seen or digest in excluded:
            continue
        seen.add(digest)
        merged.append((name, raw))
    merged = UploadList(merged, skipped=getattr(files, "skipped", []))

    check_cancelled()
    evidence, images, warnings, evidence_store, ir = prepare(
        description, merged, data.get("pages", ""), regions, pdf_pages, persisted_meta,
        measurements=active_measurements, csv_specs=persisted_csv_specs, target_board=target_board,
        current_round=round_record["round"], specimen=asbuilt.token(physical))
    asbuilt.scope(physical, ir, evidence_store.items.values())
    built = asbuilt.snapshot(physical, ir)
    asbuilt.register(built, evidence_store)
    if historical:
        warnings.append(f"返修状态已变化，{len(historical)} 份旧采集记录仅保留在历史轮次，"
                        "不用于本轮判断。可在波形对比中查看。")
    if built and built["active"]:
        warnings.append("已载入实物板改动。工程标称值、网络连接与设计一致性检查仍按原图解释，"
                        "请核对实际装配和返修后读数。")
    session.state["board_options"] = ir.board_options if ir else []
    session.state["target_board"] = ir.target_board if ir else ""
    round_record["target_board"] = session.state["target_board"]
    round_record["memory_only_shas"] = list(dict.fromkeys(memory_only_shas))
    if replaced:
        warnings.append("已用新文件替换同名历史附件，原件仅保留在历史轮次：" + "、".join(sorted(replaced)[:8]))
    if redactions:
        warnings.append(f"故障描述中检测到 {redactions} 处疑似凭据，已脱敏后再分析与保存。")
    if len(session.rounds) > 1 and set(session.rounds[-2].get("memory_only_shas", ())) - seen:
        warnings.append("上轮仅在内存分析的部分软件材料当前不可用，本轮未将其作为证据。")
    if not ir:
        session.state.pop("design_index", None)
    if skipped_sw_persist:
        warnings.append(
            "已启用「软件证据仅内存分析」，以下固件/日志未落盘保存："
            + "、".join(skipped_sw_persist[:8])
        )
    if session.state.get("source") == "synthetic":
        warnings.append("本会话使用模拟演示数据（source=synthetic），仅用于流程演示与软件复算，不代表真实板件实测。")
    for item in evidence_store.items.values():
        digest = item.get("sha256")
        if digest and session.has_blob(digest):
            item["path"] = str(session.blob_path(digest))
    toolbox = ToolBox(ir=ir, store=evidence_store, workspace=None if _preview else session.path)
    toolbox.as_built = asbuilt.context(built)
    if ir is not None:
        # Remember where each designator, net and object ID lives so a later
        # locate command can always be completed with documentUuid/documentType.
        refs, nets, object_docs = {}, {}, {}
        doc_entries = []

        def remember_object(oid, uuid):
            owner = object_docs.setdefault(oid, uuid)
            if owner != uuid:
                if isinstance(owner, list):
                    if uuid not in owner:
                        owner.append(uuid)
                else:
                    object_docs[oid] = [owner, uuid]

        for doc in ir.documents:
            doc_objects = {}
            for comp in doc.components.values():
                if comp.ref:
                    refs.setdefault(comp.ref, [])
                    if doc.uuid not in refs[comp.ref]:
                        refs[comp.ref].append(doc.uuid)
                    doc_objects.setdefault(comp.ref, []).append(comp.id)
                remember_object(comp.id, doc.uuid)
                for pad in comp.pads.values():
                    if pad.get("pad_id"):
                        remember_object(pad["pad_id"], doc.uuid)
            for trace in doc.traces:
                remember_object(trace.id, doc.uuid)
            for via in doc.vias:
                remember_object(via.id, doc.uuid)
            for net_name in sorted(doc.net_names()):
                nets.setdefault(net_name, [])
                if doc.uuid not in nets[net_name]:
                    nets[net_name].append(doc.uuid)
            doc_entries.append({"uuid": doc.uuid, "domain": doc.domain,
                                "project": (doc.identity or {}).get("project_uuid") or (doc.identity or {}).get("project_name"),
                                "board": (doc.identity or {}).get("board_name"),
                                "objects": doc_objects})
        session.state["design_index"] = {
            "documents": doc_entries, "refs": refs, "nets": nets,
            "object_docs": object_docs,
        }

    note = _prior_rounds_note(session, round_record["round"])
    agent_description = description if not note else f"{description}\n\n【历史轮次】\n{note}"

    permitted_note = _prior_rounds_note(session, round_record["round"], for_model=True)
    scope = inspection.selection(data, session.state)
    plan = inspection.inventory(data, session, toolbox, description, permitted_note, images, scope,
                                memory_only_shas, files, physical, MAX_INITIAL_IMAGES)
    if _preview:
        inspection.previews(plan, toolbox, images)
        return {**plan, "quality": inspection.quality(toolbox, warnings),
                "board_options": session.state["board_options"], "warnings": warnings}
    session.state["model_scope"] = scope
    round_record["model_scope"] = scope
    mode = data.get("mode") or "auto"
    if data.get("local_only") or not any(g["present"] and g["key"] in scope for g in plan["groups"]):
        mode = "offline"
    reason = None
    candidates = []
    if mode == "offline":
        candidates = []
    elif provider is not None:
        candidates = [provider]
    elif mode in (None, "auto"):
        candidates, probe_reasons = build_auto_candidates(data.get("provider_config"))
        if not candidates:
            reason = "没有可用的模型后端（" + "；".join(probe_reasons) + "）"
    else:
        resolved, reason = resolve_provider(mode, data.get("provider_config"))
        if resolved is not None:
            candidates = [resolved]

    engine = "offline"
    check_cancelled()
    if not candidates and reason and mode != "offline":
        warnings.append(f"未使用模型后端：{reason}")
    boundary = inspection.footprint(plan, scope, bool(candidates))
    boundary["reviewed"] = bool(data.get("preview_digest"))
    if permitted_note != note and candidates:
        boundary["limited"] = True
    audit = {"scope": boundary}
    model_tools, model_description, model_images = toolbox, agent_description, images
    if boundary["limited"]:
        model_tools, model_description, model_images = inspection.limited_inputs(
            toolbox, scope, description, permitted_note, images)
        # Never seed the restricted workspace with facts computed from the full evidence.
        offline_report(model_tools, model_description, ir=model_tools.ir,
                       evidence_cards=model_tools.store.cards(), cancel_event=cancel_event)
    # Always compute the physical observations locally. A model may inspect other
    # views, but a failed attempt cannot revoke or pollute the baseline.
    baseline = offline_report(toolbox, agent_description, ir=ir,
                              evidence_cards=evidence_store.cards(),
                              on_step=on_step, cancel_event=cancel_event)
    bind_retest_support(active_measurements, evidence_store, baseline["report"], round_record["round"])
    outcome = baseline
    audit["quality"] = inspection.quality(toolbox, warnings)
    if candidates:
        if len(model_images) > MAX_INITIAL_IMAGES:
            warnings.append(f"模型首轮仅附带前 {MAX_INITIAL_IMAGES} 张图像或页面，共 {len(model_images)} 张。"
                            "其余图像未随首轮发送，关键内容请分批提交。")
        last_error = None
        for candidate in candidates:
            check_cancelled()
            candidate_tools = model_tools.for_model()
            try:
                attempt = retry_once(candidate, candidate_tools, model_description, ir=model_tools.ir,
                                     images=model_images, on_step=on_step,
                                     evidence_cards=candidate_tools.store.cards(),
                                     cancel_event=cancel_event)
                proposed = attempt["report"]
                if boundary["limited"]:
                    # A partial opinion may add questions but cannot overwrite the full local verdict.
                    audit["second_opinion"] = {
                        "summary": proposed["summary"][:1600],
                        "checks": [x["instruction"][:600] for x in proposed.get("checks", [])[:4]],
                    }
                    engine = "scoped_model"
                    outcome["warnings"] = baseline["warnings"] + attempt["warnings"]
                    step_count = len(baseline["trace"])
                    outcome["trace"] = baseline["trace"] + attempt["trace"]
                    outcome["report"]["model_trace"] = {
                        **proposed["model_trace"], "tool_calls": outcome["trace"],
                        "local_steps": step_count}
                    break
                citations = {eid for h in proposed["hypotheses"] for eid in h["evidence"]}
                local_lead = next((h for h in baseline["report"]["hypotheses"]
                                   if h["status"] == "confirmed"), None)
                if local_lead and not set(local_lead["evidence"]).issubset(citations):
                    raise AgentError("模型遗漏已验证读数或受控复测的来源证据")
                if toolbox.waveform_analyses and not citations.intersection(toolbox.waveform_analyses):
                    raise AgentError("模型未引用本轮已解析的波形")
                _preserve_retests(baseline["report"], proposed, toolbox, candidate_tools)
                toolbox = candidate_tools
                evidence_store = toolbox.store
                engine = "agent_loop"
                outcome = attempt
                outcome["warnings"] = baseline["warnings"] + attempt["warnings"]
                outcome["trace"] = baseline["trace"] + attempt["trace"]
                proposed["model_trace"]["tool_calls"] = outcome["trace"]
                proposed["model_trace"]["local_steps"] = len(baseline["trace"])
                break
            except ReviewCancelled:
                raise
            except (AgentError, ProviderError) as exc:
                last_error = redact_sensitive_text(str(exc)[:600])[0]
                if data.get("strict"):
                    raise
                warnings.append(f"后端 {candidate.name} 未产出合规报告：{last_error}")
        if engine == "offline":
            warnings.append(f"全部可用模型后端均失败，已回退到确定性模式：{last_error}")
    check_cancelled()
    report = outcome["report"]
    inspection.caution(report, audit["quality"])
    report["model_trace"]["mode"] = engine
    # Cards are taken after the loop so evidence created by a tool (an ROI crop)
    # is part of the exported index and persisted for page-reload restore.
    cards = evidence_store.cards()
    warnings = list(dict.fromkeys(w for w in warnings + outcome["warnings"] if w))
    previous = session.rounds[-2] if len(session.rounds) >= 2 else None
    round_record["csv_specs"] = persisted_csv_specs
    # Keep just the references needed to re-run this round locally. In particular, never
    # serialize provider_config, request headers or a second copy of an uploaded file.
    round_record["replay"] = {
        "version": 1, "source": session.state["source"],
        "files": [{"name": name, "sha256": hashlib.sha256(raw).hexdigest()} for name, raw in merged],
        "readings": [m["id"] for m in active_measurements], "eda_meta": persisted_meta,
        "regions": regions, "pdf_pages": pdf_pages, "pages": data.get("pages", ""),
    }
    report["diagnostic"] = diagnostic_view(
        report, toolbox, cards, previous, persisted_csv_specs, session.state["target_board"],
        session.state["source"])
    report["diagnostic"]["inspection"] = audit
    if built:
        asbuilt.explain(report, built)
        report["diagnostic"]["as_built"] = built
    md_text = report_markdown(report, cards, warnings)
    consistency_summary = None
    if ir is not None:
        try:
            consistency_summary = toolbox.check_design_consistency()
        except Exception:  # noqa: BLE001 - best-effort UI summary
            consistency_summary = None
    round_record["report"] = report
    round_record["trace"] = outcome["trace"]
    round_record["warnings"] = warnings
    round_record["evidence"] = cards
    round_record["markdown"] = md_text
    round_record["consistency"] = consistency_summary
    check_cancelled()
    roi_images = [{"id": item["id"], "name": item["name"],
                   "data": base64.b64encode(item["raw"]).decode("ascii")}
                  for item in evidence_store.items.values()
                  if "-ROI-" in item["id"] and item.get("raw")]
    software_snippets = {}
    _snippet_kinds = ("firmware", "runtime_log", "runtime_trace", "crash_dump", "register_snapshot")
    for hyp in report.get("hypotheses") or ():
        for sw in (hyp.get("location") or {}).get("software") or ():
            eid = sw.get("evidence_id")
            ln0 = sw.get("line_start")
            ln1 = sw.get("line_end", ln0)
            key = f"{eid}:{ln0}-{ln1}"
            if key in software_snippets or eid not in evidence_store.items:
                continue
            item_s = evidence_store.items[eid]
            if not item_s.get("raw") or item_s.get("kind") not in _snippet_kinds:
                continue
            software_snippets[key] = read_firmware_snippet(
                eid, item_s["name"], item_s["raw"],
                start_line=max(1, int(ln0) - 4),
                end_line=int(ln1) + 4,
                max_lines=24,
            )
    check_cancelled()
    for name, raw in persist_files:
        digest = hashlib.sha256(raw).hexdigest()
        if digest not in excluded and not session.has_blob(digest):
            session.attach(name, raw, round_record["round"])
    if not memory_only_software:
        round_record["software_snippets"] = software_snippets
    asbuilt.commit(store_, session, physical)
    session.save()
    return {
        "session_id": session.id, "round": round_record["round"], "engine": engine,
        "physical_id": physical["id"] if physical else "", "historical_shas": sorted(historical),
        "target_board": session.state["target_board"], "board_options": session.state["board_options"],
        "sample": session.state.get("sample"), "memory_only_software": memory_only_software,
        "model_scope": scope,
        "report": report, "evidence": cards, "warnings": warnings,
        "trace": outcome["trace"], "roi_images": roi_images,
        "software_snippets": software_snippets,
        "memory_only_shas": list(dict.fromkeys(memory_only_shas)),
        "overview": ir.overview() if ir is not None else None,
        "consistency": consistency_summary,
        "markdown": md_text,
        "measurements": active_measurements,
        "csv_specs": persisted_csv_specs,
        "source": session.state.get("source", "measured"),
    }


def _legacy_infer(system, prompt, images):  # pragma: no cover - compatibility helper
    """Old single-shot entry point, kept so external callers keep working."""
    provider = build("dsh")
    turn = provider.complete(system, [{"role": "user", "text": prompt,
                                      "images": [i["data"] for i in images]}], [])
    return turn["text"]


infer = _legacy_infer
ScriptedProvider = ScriptedProvider
