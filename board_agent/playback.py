"""Read-only historical playback. An archive and a fresh offline computation are distinct."""
from __future__ import annotations

import copy
import hashlib
import re
import threading

from . import asbuilt, blind
from .bindings import bind_retest_support
from .insights import diagnostic_view
from .intake import _prior_rounds_note, prepare
from .offline import offline_report
from .session import SessionStore
from .tools import ToolBox


def _plan(session, record):
    if "replay" in record:
        plan = record.get("replay") or {}
        return plan if plan.get("version") == 1 else None
    # A 2.8 round may have enough information for exact input recovery. Never
    # backfill from future CSV settings, images/pages or today's client metadata.
    view = record.get("report", {}).get("diagnostic") or {}
    if (not view or session.state.get("eda_meta") or
            any(k not in record for k in ("csv_specs", "target_board", "measurements", "evidence"))):
        return None
    files, readings = [], []
    for c in record["evidence"]:
        if c["id"] == "E0" or c["id"] == (view.get("as_built") or {}).get("evidence_id"):
            continue
        if c.get("measurement_id"):
            readings.append(c["measurement_id"])
        elif c.get("kind") in ("image", "pdf") or not c.get("sha256"):
            return None
        else:
            files.append({"name": c["name"], "sha256": c["sha256"]})
    return {"version": 0, "source": view.get("source", session.state.get("source", "measured")),
            "files": files, "readings": readings, "eda_meta": {}, "regions": {}, "pdf_pages": {}, "pages": ""}


def _reason(session, record):
    if record.get("memory_only_shas"):
        return "当轮有仅在内存中读取的原件，无法完整复算。"
    if not _plan(session, record):
        return "旧版未记录完整的采集设置和原件顺序，仅展示存档。"
    return ""


def history(session):
    rows = []
    for r in session.rounds:
        if not r.get("report"):
            continue
        item = blind.snapshot(r["round"], r["description"], r["report"], r.get("evidence", ()))
        rows.append({**item, "reason": _reason(session, r), "legacy": "replay" not in r})
    return {"source": session.state.get("source", "measured"), "rounds": rows}


def _verified_files(session, files):
    folder = session.path.resolve()
    if (folder / "blobs").resolve() != folder / "blobs":
        raise ValueError("原件目录已改变，无法复算。")
    for item in files:
        digest = item["sha256"]
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or not session.has_blob(digest):
            raise ValueError(f"找不到当轮原件 {item['name']}，无法完整复算。")
        path = session.blob_path(digest).resolve()
        if path.parent != folder / "blobs" or path.stem != digest or not path.is_file():
            raise ValueError(f"当轮原件 {item['name']} 不存在或位置已改变。")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"当轮原件 {item['name']} 内容已改变，已停止复算。")
        yield item["name"], raw


def repeat(session, index):
    """Reconstruct only the chosen round, using neither later readings nor today's repair ledger."""
    if type(index) is not int or not 1 <= index <= len(session.rounds):
        raise ValueError("请指定已有的诊断轮次。")
    record = session.rounds[index-1]
    if record.get("round") != index or not record.get("report"):
        raise ValueError("找不到当轮诊断报告。")
    reason = _reason(session, record)
    if reason:
        raise ValueError(reason)
    plan = _plan(session, record)
    description = record["description"]
    files = list(_verified_files(session, plan["files"]))
    readings = {m["id"]: m for step in session.rounds[:index] for m in step.get("measurements", [])}
    if any(key not in readings for key in plan["readings"]):
        raise ValueError("当轮读数记录已不完整，无法复算。")
    active = [copy.deepcopy(readings[k]) for k in plan["readings"]]
    board = record.get("target_board", "")
    built = copy.deepcopy(record["report"].get("diagnostic", {}).get("as_built"))
    specs = record.get("csv_specs", {})
    _, _, _, store, ir = prepare(
        description, files, plan["pages"], plan["regions"], plan["pdf_pages"], plan["eda_meta"],
        measurements=active, csv_specs=specs, target_board=board,
        current_round=index, specimen=asbuilt.token(built))
    asbuilt.register(built, store)
    box = ToolBox(ir=ir, store=store)
    box.as_built = asbuilt.context(built)
    prior = _prior_rounds_note(session, index)
    prompt = description if not prior else f"{description}\n\n【历史轮次】\n{prior}"
    # Exactly the local engine used before any online attempt. No writes, no provider.
    report = offline_report(box, prompt, ir=ir, evidence_cards=store.cards())["report"]
    bind_retest_support(active, store, report, index)
    cards = store.cards()
    report["diagnostic"] = diagnostic_view(report, box, cards, None, specs, board, plan["source"])
    if built:
        asbuilt.explain(report, built)
    now = blind.snapshot(index, description, report, cards)
    old = blind.snapshot(index, description, record["report"], record["evidence"])
    keys = {"title": "首要判断", "status": "结论等级", "evidence": "首项引用",
            "summary": "结论说明", "next": "优先检查"}
    def compared(item, source_report):
        # The bracketed prefix is a presentation category. Compare the unabridged
        # body and first instruction, even when the display projection is shorter.
        checks = source_report.get("checks") or []
        return {**item, "summary": re.sub(r"^【[^】]+】", "", source_report.get("summary", "")),
                "next": checks[0].get("instruction", "") if checks else ""}

    prior_values, now_values = compared(old, record["report"]), compared(now, report)
    differences = [title for key, title in keys.items() if prior_values[key] != now_values[key]]
    heading_changed = (prior_values["summary"] == now_values["summary"]
                       and record["report"].get("summary") != report.get("summary"))
    return {"current": now, "differences": differences, "heading_changed": heading_changed,
            "verified_files": len(files),
            "readings": len(active), "source": plan["source"], "legacy": plan["version"] == 0}


_run_lock = threading.Lock()


def request(data, store=None):
    action = data.get("action")
    if action == "history":
        return history((store or SessionStore()).load(data.get("session_id")))
    if action not in ("run", "repeat"):
        raise ValueError("未知的回放操作。")
    if not _run_lock.acquire(blocking=False):
        raise ValueError("已有一项本地复算正在运行，请稍后重试。")
    try:
        if action == "run":
            return blind.run(data.get("seed"))
        return repeat((store or SessionStore()).load(data.get("session_id")), data.get("round"))
    finally:
        _run_lock.release()
