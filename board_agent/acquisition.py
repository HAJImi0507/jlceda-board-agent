"""Local acquisition checks. Never rescale a capture or infer a broken component."""
from __future__ import annotations

import math


def _flat_extremes(values):
    """Look for repeated exact end stops in a varying analogue trace, not two-level logic."""
    if len(values) < 48:
        return False
    low, high = min(values), max(values)
    if low == high:
        return False
    distinct = set()
    for v in values:
        distinct.add(v)
        if len(distinct) >= 12:
            break
    if len(distinct) < 12:
        return False
    for extreme in (low, high):
        hits = plateaus = run = 0
        for value in values:
            if value == extreme:
                hits += 1
                run += 1
                if run == 4:
                    plateaus += 1
            else:
                run = 0
        if hits >= len(values)*.08 and plateaus >= 2:
            return True
    return False


def flags(meta, spec, series):
    """A screening heuristic is a reason to recheck, never proof of clipping or aliasing."""
    result = []
    if meta.get("missing_units"):
        return result
    setup = spec.get("setup") or {}
    actual, selected = setup.get("probe_factor"), setup.get("channel_factor")
    if actual and selected and not math.isclose(actual, selected, rel_tol=1e-6):
        result.append(("factor", f"探头为 {actual:g}×，仪器通道为 {selected:g}×。本轮暂停使用该波形。",
                       "核对硬件开关、通道倍率及导出比例后重采，程序不会自动缩放。"))
    times = series.get("times", ())
    step = meta.get("sample_interval_s")
    if step and len(times) >= 12 and meta.get("task") != "reset":
        largest = max(b - a for a,b in zip(times, times[1:]))
        if largest > step*4:
            result.append(("uneven", f"最大采样间隔为中位间隔的 {largest/step:.1f} 倍。",
                           "核对分段采集、抽点和缺行，间隙内的边沿可能丢失。"))
    if meta.get("task") == "ripple" and _flat_extremes(series.get("values", ())):
        result.append(("plateau", "模拟波形在相同极值多次出现长平台，可能削顶。",
                       "检查垂直量程与偏置。真实平顶信号也会触发此提示，建议换量程复测。"))
    baud = meta.get("baud")
    if step and baud and meta.get("task") in ("uart", "rs485") and 0 < 1/(step*baud) < 3.5:
        result.append(("sparse_bits", f"每位约 {1/(step*baud):.1f} 个采样点，位宽分辨率偏低。",
                       "提高采样率后再判断串口速率偏差。"))
    return result


def _opposite(a, b):
    metric = a["metric"]
    if metric == "continuity":
        return a["value"].endswith("开路") != b["value"].endswith("开路")
    if metric == "uart_config":
        return a["receiver_baud"] != b["receiver_baud"]
    if metric == "voltage":
        x, y = a["value_V"], b["value_V"]
        lo, hi = sorted([abs(x), abs(y)])
        if hi >= .1 and (lo <= hi/8 or x*y < 0):
            return True
    ra, rb = a.get("reference"), b.get("reference")
    return bool(ra and rb and all(ra[k] == rb[k] for k in ("low", "high", "unit"))
                and ra["within"] != rb["within"])


def conflicts(measurements):
    """Disagreements within one round and one declared condition require an explicit recheck."""
    grouped = {}
    for item in measurements:
        if item.get("stale_reason") or item.get("kind") != "measured":
            continue
        key = (item["round"], item["metric"], item["point"].casefold(), item["condition"].casefold())
        grouped.setdefault(key, []).append(item)
    for group in grouped.values():
        if len(group) < 2:
            continue
        if any(_opposite(a, b) for i, a in enumerate(group) for b in group[i+1:]):
            for item in group:
                item["stale_reason"] = "同轮同测点与工况下的读数冲突，请核对测点、单位及测量条件"
