"""Bound model inputs without sending full design files or cutting JSON mid-token."""
from __future__ import annotations

import json
import math
import re

from .insights import tool_summary, wave_readings
from .runtime import redact_sensitive_text


def safe_value(value):
    """Redact scalar text before serializing. Keep quotes and JSON structure intact."""
    if isinstance(value, str):
        return redact_sensitive_text(value)[0]
    if isinstance(value, dict):
        return {str(k): ("***" if re.search(
            r"(?:password|passwd|api[_-]?key|secret|(?:access|auth|refresh)[_-]?token|private[_-]?key|^token$|^psk$|^pwd$)",
            str(k), re.I) else safe_value(v)) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [safe_value(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def bounded_json(result, limit=60000):
    """Prefer complete fields. Make omissions explicit and keep replies parseable."""
    def encode(data):
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

    def narrow(part, size, depth=0):
        if isinstance(part, (dict, list)) and depth >= 8:
            return "…"
        if isinstance(part, dict):
            return {k: narrow(v, size, depth + 1)
                    for k, v in list(part.items())[:max(12, size)]}
        if isinstance(part, list):
            return [narrow(v, size, depth + 1) for v in part[:size]]
        if isinstance(part, str) and len(part) > size * 40:
            return part[:size * 40] + "…"
        return part

    data = safe_value(result)
    encoded = encode(data)
    if len(encoded) <= limit:
        return encoded
    partial = {"truncated": True, "summary": tool_summary(data),
               "notice": "仅展示部分条目。请限定测点、位号或代码范围重新查询，不可用缺省项排除故障。"}
    for size in (24, 8, 3, 1):
        encoded = encode({**partial, "preview": narrow(data, size)})
        if len(encoded) <= limit:
            return encoded
    return encode(partial)


def local_readings(toolbox):
    """Supply observations and rule bindings, without passing a prior diagnosis as truth."""
    waves = []
    for eid, wave in toolbox.waveform_analyses.items():
        waves.append({"id": eid, "task": wave["task"], "channel": wave["channel"],
                      "point": wave.get("point"), "samples": wave.get("samples"),
                      "readings": wave_readings(wave)})
    findings = []
    for finding in toolbox.cross_check_findings:
        entry = {key: finding[key] for key in (
            "rule_id", "category", "target", "evidence_ids", "fact_ids", "eligible_for_confirmation",
            "result", "observation", "missing", "software_locations") if key in finding}
        findings.append(entry)
    findings.sort(key=lambda f: not f.get("eligible_for_confirmation"))
    from .timing import reset_timeline
    timelines = [reset_timeline(eid, wave, toolbox.runtime_analyses, toolbox.store.items)
                 for eid, wave in toolbox.waveform_analyses.items() if wave.get("task") == "reset"
                 and wave.get("reset_pulses")]
    condensed = [{**{k: t[k] for k in ("wave_id", "log_id", "status", "matched", "count", "note") if k in t},
                  "events": t["events"][:3]} for t in timelines[:3]]
    return {"verified": sorted(toolbox.verified_evidence), "waves": waves[:12], "reset_timelines": condensed,
            "cross_checks": findings[:8], "truncated": len(waves) > 12 or len(findings) > 8}
