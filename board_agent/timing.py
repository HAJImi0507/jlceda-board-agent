"""Time-domain checks for reset captures. All event times here are milliseconds."""
from __future__ import annotations

from collections import deque
import math
import re


def validate_sync(value):
    """Both timestamps refer to one user-identified event, not inferred boot pairs."""
    if not isinstance(value, dict) or not re.fullmatch(r"[0-9a-f]{64}", str(value.get("log_sha256", ""))):
        raise ValueError("时间对齐需要选择一份已上传的启动日志")
    result = {"log_sha256": value["log_sha256"]}
    for key in ("log_ms", "wave_ms", "max_delay_ms"):
        number = value.get(key)
        if type(number) not in (float, int) or not -1e14 < number < 1e14:
            raise ValueError("请填写同一事件的日志时刻、波形时刻和允许延迟，单位为毫秒")
        result[key] = float(number)
    if not 0 < result["max_delay_ms"] <= 60_000:
        raise ValueError("允许的启动延迟应大于 0 且不超过 60 000 ms")
    return result


def pulse_power(times, rail, nominal, pulses, records, margin):
    """Compute per-pulse rail minima in one sweep of monotonically increasing samples.

    The threshold is the existing anomaly heuristic, not a chip's BOR setting.
    We record the first sampled low point, not an interpolated physical transition.
    """
    indices = deque()
    right = first = 0
    minimum = math.inf

    def dipped(v):
        return nominal - v >= .45 or (nominal >= 1.5 and v < nominal * .82)

    for record, (start, end) in zip(records, pulses):
        # Keep inclusive boundary samples after unit conversion (e.g. 10 ms - 1 ms).
        left_t = times[start] - margin - math.ulp(times[start]) - math.ulp(margin)
        right_t = times[end] + margin + math.ulp(times[end]) + math.ulp(margin)
        while indices and times[indices[0]] < left_t:
            indices.popleft()
        while right < len(times) and times[right] <= right_t:
            if times[right] >= left_t:
                while indices and rail[indices[-1]] > rail[right]:
                    indices.pop()
                indices.append(right)
            right += 1
        low = indices[0]
        minimum = min(minimum, rail[low])
        record.update(rail_min_V=round(rail[low], 4), rail_min_ms=round(times[low] * 1000, 6))
        while first < right and (times[first] < left_t or not dipped(rail[first])):
            first += 1
        if first < right:
            delta = (times[first] - times[start]) * 1000
            record.update(dip_sample_ms=round(times[first] * 1000, 6),
                          dip_delta_ms=round(delta, 6),
                          dip_order="before" if first < start else "after" if first > start else "same")
    return minimum


def _boot_ms(record):
    if record.get("unit_assumed"):
        return None
    stamps = [record[k] * scale for k, scale in (("t_s", 1000.), ("t_ms", 1.), ("t_us", .001))
              if type(record.get(k)) in (float, int)]
    if (not stamps or any(not math.isfinite(v) or abs(v) > 1e14 for v in stamps)
            or max(stamps) - min(stamps) > .000001):
        return None
    return stamps[0]


def reset_timeline(wave_id, wave, runtimes, store_items):
    """Map reset releases to subsequent boot entries using an explicit clock offset.

    No automatic nearest pairing, no re-use of boot events, no hidden time scaling.
    """
    spec = (store_items.get(wave_id) or {}).get("spec") or {}
    anchor = spec.get("sync")
    events = [dict(p) for p in wave.get("reset_pulses", ())]
    result = {"wave_id": wave_id, "events": events, "matched": 0,
              "count": wave.get("reset_pulse_count", 0),
              "max_gap_ms": wave.get("max_gap_ms"), "rail": wave.get("rail_channel")}

    def finish(status, note):
        result.update(status=status, note=note)
        return result

    if not anchor:
        return finish("unlinked", "未指定共同时间参考，仅显示同一波形内的事件。")
    anchor = validate_sync(anchor)
    matches = [(rid, rt) for rid, rt in runtimes.items()
               if rt.get("sha256") == anchor["log_sha256"]]
    if len(matches) != 1:
        return finish("invalid", "绑定的启动日志已移除、替换或不唯一，请重新选择。")
    rid, log = matches[0]
    offset = anchor["wave_ms"] - anchor["log_ms"]
    delay = anchor["max_delay_ms"]
    result.update(log_id=rid, offset_ms=round(offset, 6), max_delay_ms=delay, anchor=anchor)
    boots = log.get("boot_events") or []
    stamps = [_boot_ms(b) for b in boots]
    if len(log.get("run_ids", ())) > 1 or len(log.get("build_ids", ())) > 1:
        return finish("invalid", "日志包含多个运行批次或构建，请分开上传。")
    if not boots or None in stamps:
        return finish("invalid", "启动日志缺少可靠时间戳，请提供带单位且连续计时的启动事件。")
    if any(b <= a for a, b in zip(stamps, stamps[1:])):
        return finish("invalid", "日志时钟回退或重复，不能用一个偏移量对齐各次启动。")
    if not events:
        return finish("unmatched", "当前波形窗口内没有复位脉冲可供配对。")
    candidates = []
    for i, event in enumerate(events):
        if event.get("clipped_end"):
            candidates.append([])
            continue
        next_edge = events[i + 1]["start_ms"] if i + 1 < len(events) else math.inf
        candidates.append([j for j, stamp in enumerate(stamps)
                           if event["end_ms"] <= stamp + offset <= event["end_ms"] + delay
                           and stamp + offset < next_edge])
    used = set()
    for event, indices in zip(events, candidates):
        if len(indices) != 1 or indices[0] in used:
            event["reason"] = "启动记录不唯一" if indices else "未匹配"
            continue
        j = indices[0]
        used.add(j)
        stamp = stamps[j] + offset
        event.update(boot_line=boots[j]["line"], boot_log_ms=round(stamps[j], 6),
                     boot_ms=round(stamp, 6), delay_ms=round(stamp - event["end_ms"], 6))
    result["matched"] = len(used)
    limited = result["count"] > len(events) or log.get("boot_count", 0) > len(boots) or log.get("truncated")
    if limited:
        return finish("partial", "记录已截断，仅列出当前可见的部分事件。")
    if not used:
        return finish("unmatched", "没有唯一对应的启动记录，请核对时钟基准和允许的启动延迟。")
    if len(used) < len(events):
        return finish("partial", "部分复位事件缺少唯一对应的启动记录。")
    return finish("linked", "按指定时间参考和启动延迟匹配，时间先后不能单独证明故障原因。")


def retest_gap(before, after):
    """Reject a clean-looking resample that could miss the original reset pulse."""
    if not before or not after:
        return "缺少同步采集的原始复位与供电波形"
    for kind in ("rail_channel", "reset_channel"):
        if not before.get(kind) or before[kind] != after.get(kind):
            return "复测的复位或供电通道与原采集不一致"
    if not after.get("rail_stable_during_reset") or not math.isclose(
            before.get("rail_nominal_V") or 0, after.get("rail_nominal_V") or 0, rel_tol=.1):
        return "复测缺少可比的稳定供电轨"
    widths = [p["observed_low_ms"] for p in before.get("reset_pulses", ())
              if "observed_low_ms" in p and not p.get("clipped_start") and not p.get("clipped_end")]
    if not widths or min(widths) <= 0:
        return "原复位低电平采样点不足，无法确定可检测时长"
    gap = after.get("max_gap_ms")
    if not gap or gap >= min(widths):
        return (f"复测最大采样间隔 {gap or 0:g} ms，可能漏掉原低电平。"
                f"请将最大采样间隔缩短到 {min(widths):g} ms 以下")
    return None
