"""Read-only wave comparison. Decode from the same local bytes, units and selected window as review."""
from __future__ import annotations

import hashlib
import math
import statistics

from .casework import _completed, retained_csv
from .insights import wave_readings
from .intake import _validate_csv_specs, uploads
from .tools import ToolBox

MAX_POINTS = 8192


def _envelope(t, v):
    """Produce chronological extrema pairs. Never smooth away a narrow spike."""
    if len(t) <= MAX_POINTS:
        return list(zip(t, v))
    width = math.ceil((len(t) - 2) / ((MAX_POINTS - 2) // 2))
    indices = [0]
    for first in range(1, len(t) - 1, width):
        group = range(first, min(first + width, len(t) - 1))
        a = min(group, key=v.__getitem__)
        b = max(group, key=v.__getitem__)
        indices.extend(sorted((a, b if b != a else group[-1])))
    indices.append(len(t) - 1)
    return [(t[i], v[i]) for i in dict.fromkeys(indices)]


def _track(times, values, name, unit):
    digital = unit == "logic"
    low, high = min(values), max(values)
    mean = statistics.fmean(values)
    if not all(math.isfinite(v) for v in (low, high, mean, high-low)):
        raise ValueError("信号数值超出显示范围。")
    return {"name": name, "unit": "logic" if digital else "V", "raw_unit": unit,
            "min": low, "max": high, "mean": mean, "pp": high-low,
            "points": _envelope(times, values)}


def _events(wave, times, values, secondary):
    events = []

    def add(label, start, end=None, warn=False, detail=""):
        if start is None or len(events) >= 40:
            return
        lo = min(times[-1], max(times[0], start))
        hi = min(times[-1], max(lo, end if end is not None else start))
        events.append({"label": label, "start": lo, "end": hi, "warn": bool(warn), "detail": detail})

    task = wave["task"]
    if task == "i2c":
        for tx in wave.get("transactions", []):
            address = tx.get("address_7bit")
            ack = tx.get("address_ack")
            label = "未完整解码" if ack is None else ("ACK" if ack else "NACK")
            detail = f"地址阶段 · {tx.get('rw') or '方向未知'} · 数据 {len(tx.get('data_bytes', []))} 字节"
            add((address or "地址未知") + " " + label, tx["start_time_s"],
                tx.get("address_ack_time_s", tx.get("end_time_s")), ack is not True, detail)
            if tx.get("ended_by") == "incomplete":
                add("事务不完整", tx.get("end_time_s"), warn=True)
    elif task == "reset":
        for i, pulse in enumerate(wave.get("reset_pulses", [])[:32], 1):
            add(f"复位脉冲 {i}", pulse["start_ms"] / 1000, pulse["end_ms"] / 1000, True,
                "端点受选窗限制" if pulse.get("clipped_start") or pulse.get("clipped_end") else "观测到低有效复位")
        if secondary and wave.get("dip_before_or_at_reset"):
            add("电源轨最低点", times[secondary.index(min(secondary))], warn=True)
    elif task == "uart" and wave.get("frame_start_s") is not None:
        start = wave["frame_start_s"]
        add(str(wave.get("frame") or "UART 帧"), start, start + (wave.get("bit_us") or 0) * 1e-5,
            detail="帧起点与估算的十位帧宽")
    elif task == "rs485" and secondary and wave.get("de_premature_deassert"):
        threshold = (min(secondary) + max(secondary)) / 2
        for i in range(1, len(times)):
            if secondary[i-1] > threshold >= secondary[i]:
                add("DE 下降沿", times[i], warn=True, detail="核对发送是否已结束")
    elif task in ("dc", "ripple"):
        for fn, name in ((min, "最低点"), (max, "最高点")):
            value = fn(values)
            add(name, times[values.index(value)], detail=f"{value:.7g} V")
        if len(values) > 12:
            center = statistics.median(values)
            spread = statistics.median(abs(v-center) for v in values)
            cutoff = max(8 * spread, (max(values)-min(values)) * .25)
            if cutoff:
                start = None
                for i, v in enumerate(values):
                    if abs(v-center) > cutoff and start is None:
                        start = i
                    if start is not None and (abs(v-center) <= cutoff or i == len(values)-1):
                        end = i - 1 if abs(v-center) <= cutoff else i
                        if end - start + 1 <= max(2, len(values)//20):
                            add("短时偏离", times[start], times[end], True,
                                "偏离中位数超过 8 倍中位绝对偏差和全幅 25%，需核对工况")
                        start = None
    return events


def _warnings(wave, times):
    out = [text + action for _, text, action in wave.get("acquisition_flags", [])]
    if wave.get("rise_time_resolution_limited") or wave.get("rise_time_unverifiable"):
        out.append("采样不足以判定上升时间。")
    if wave.get("observation_window_short"):
        out.append("观察窗口较短。")
    if wave["task"] == "reset" and wave.get("max_gap_ms", 0) > 10:
        out.append("采样间隔偏大，不能排除间隔内的短复位或跌落。")
    if wave.get("warning"):
        out.append(str(wave["warning"])[:240])
    if (max(b-a for a, b in zip(times, times[1:])) > 3 * wave["sample_interval_s"]):
        out.append("采样不均匀，跨间隙连线仅作示意。")
    return out


def packet(raw, name, spec, *, origin=None):
    series = {}
    box = ToolBox()
    box.store.add({"id": "E1", "kind": "csv", "raw": raw, "spec": spec, "name": name})
    wave = box._read_waveform("E1", None, None, None, None, "auto", _series=series)
    if wave.get("missing_units"):
        raise ValueError("波形缺少时间或通道单位，请先在附件中明确单位再比较。")
    times, values, secondary = series["times"], series["values"], series["secondary"]
    if any(b <= a for a, b in zip(times, times[1:])) or not math.isfinite(times[-1]-times[0]):
        raise ValueError("时间列须严格递增，不能含重复或倒序时间。")
    tracks = [_track(times, values, wave["channel"], wave["unit"])]
    if secondary:
        tracks.append(_track(times, secondary, series["secondary_channel"], series["secondary_unit"]))
    return {"name": name, "sha256": hashlib.sha256(raw).hexdigest(), "origin": origin or {},
            "task": wave["task"], "point": spec.get("point") or "", "probe": spec.get("probe"),
            "setup": spec.get("setup") or {}, "time_unit": wave["time_unit"], "window": wave["window"],
            "first": times[0], "last": times[-1], "samples": len(times), "step": wave["sample_interval_s"],
            "max_gap": max(b-a for a, b in zip(times, times[1:])), "tracks": tracks,
            "readings": wave_readings(wave), "events": _events(wave, times, values, secondary),
            "warnings": _warnings(wave, times)}


def request(store, data):
    if "file" in data:
        # Transient upload. This route creates no session, on-disk file or diagnostic fact.
        files = uploads([data["file"]])
        if len(files) != 1 or not files[0][0].lower().endswith(".csv"):
            raise ValueError("请选择一份原始 CSV 文件。")
        name, raw = files[0]
        spec = _validate_csv_specs({name: data.get("spec") or {}}).get(name, {})
        return packet(raw, name, spec, origin={"source": "draft"})
    session, row = _completed(store, data)
    raw = retained_csv(store, data)
    digest = data["sha256"]
    card = next(e for e in row["evidence"] if e.get("sha256") == digest and e.get("kind") == "csv")
    specs = row.get("csv_specs") or {}
    spec = dict(specs.get(digest) or specs.get(card["name"]) or {})
    diagnostic = row["report"].get("diagnostic") or {}
    saved = next((i for i in diagnostic.get("signals", []) if i["id"] == card["id"]), None)
    if saved:
        for k in ("task", "channel", "secondary_channel", "time_unit"):
            if saved.get(k):
                spec[k] = saved[k]
        if saved.get("selected_window"):
            spec["window"] = saved["selected_window"]
    board = diagnostic.get("as_built") or {}
    origin = {"session_id": session.id, "round": row["round"], "evidence_id": card["id"],
              "source": diagnostic.get("source") or session.state.get("source", "measured"),
              "board": board.get("name", ""), "epoch": board.get("epoch"), "target": row.get("target_board")}
    return packet(raw, card["name"], spec, origin=origin)
