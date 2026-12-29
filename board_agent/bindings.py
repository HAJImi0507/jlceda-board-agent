"""Keep user readings bound to the actual board and capture interpretation."""
from __future__ import annotations

import hashlib
import json


def _signature(value):
    packed = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(packed.encode()).hexdigest()


def _capture_spec(item):
    """Filename and UI state are not evidence. Unit, channel and scope changes are."""
    spec = item.get("spec") or {}
    return {k: v for k, v in spec.items() if v not in (None, "", {}, [])}


def bind_measurements(measurements, store, ir, current_round, specimen=""):
    """Assign origins on ingestion. Recompute validity, never rewrite an older origin."""
    boards = sorted(str(key) for key in ir.groups()) if ir else []
    items = list(store.items.values())
    design = sorted(i["sha256"] for i in items if i.get("kind") == "design")
    board_id = _signature([boards, design])
    inputs = {i["sha256"]: _signature(_capture_spec(i)) if i.get("kind") == "csv" else i.get("kind")
              for i in items if i.get("sha256")}
    waves = {i["sha256"] for i in items if i.get("kind") == "csv"}
    newest = {}
    for m in measurements:
        if not m.get("active", True):
            continue
        m.pop("stale_reason", None)
        capture = m.get("capture_sha256")
        if current_round is None or m.get("round") == current_round:
            m["binding"] = {"board": board_id}
            if specimen:
                m["binding"]["specimen"] = specimen
            if capture:
                m["binding"]["capture"] = inputs.get(capture)
        binding = m.get("binding") or {}
        is_retest = m.get("kind") == "retest"
        if binding.get("specimen", "") != specimen:
            m["stale_reason"] = "实物板或返修状态已变化，请在当前板上重新测量"
            continue
        if capture and capture not in waves:
            m["stale_reason"] = f"绑定的原始波形哈希 {capture[:12]} 已变更或移除，该复测记录已作废"
        elif not binding and is_retest:
            m["stale_reason"] = "旧版复测记录未保存板号和通道条件，请核对后重新录入"
        elif binding.get("board") and binding["board"] != board_id:
            m["stale_reason"] = "目标板或工程版本已变化，请在当前板上重新测量"
        elif capture and binding.get("capture") != inputs.get(capture):
            m["stale_reason"] = "绑定波形的通道、测点、单位或时间窗已变化，请核对后重新复测"
        elif any(inputs.get(key) != sig for key, sig in binding.get("support", {}).items()):
            m["stale_reason"] = "原复测所依据的固件、日志或对照波形已变化，需重新验证"
        elif is_retest and len(boards) > 1:
            m["stale_reason"] = "存在多个板号，请先选定目标板再录入复测"
        # A newer failing test invalidates an older pass, even if its own capture is missing.
        if binding.get("board", board_id) != board_id:
            continue
        key = (m.get("metric"), m.get("point", "").strip().casefold())
        if not is_retest:
            key += ("measured", m.get("condition", "").strip().casefold())
        prior = newest.setdefault(key, [])
        if prior and (is_retest or prior[-1].get("round") != m.get("round")):
            for old in prior:
                old["stale_reason"] = f"已由同一测点的新记录 {m['id']} 替代"
            prior.clear()
        prior.append(m)


def bind_retest_support(measurements, store, report, current_round):
    """Pin the exact sources of a successful comparison, not unrelated attachments."""
    new = {m["id"]: m for m in measurements if m.get("round") == current_round
           and m.get("kind") == "retest" and not m.get("stale_reason")}
    if not new:
        return
    for h in report.get("hypotheses", ()):
        if h.get("status") != "confirmed":
            continue
        sources = [store.get(eid) for eid in h["evidence"]]
        for evidence in sources:
            record = new.get(evidence.get("measurement_id"))
            if not record:
                continue
            support = record["binding"].setdefault("support", {})
            for item in sources:
                digest, kind = item.get("sha256"), item.get("kind")
                if digest and kind not in ("design", "image", "pdf") and digest != record.get("capture_sha256"):
                    support[digest] = _signature(_capture_spec(item)) if kind == "csv" else kind
