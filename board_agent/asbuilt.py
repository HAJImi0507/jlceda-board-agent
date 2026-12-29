"""Local, opt-in ledger for a physical specimen. Never edits a design or certifies a repair."""
from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time

from .casework import atomic_json
from .runtime import redact_sensitive_text

_lock = threading.RLock()
KINDS = {"replace": "换件", "remove": "拆件", "jumper": "飞线", "firmware": "固件", "other": "其他"}
STATES = {"planned": "待实施", "applied": "已实施", "verified": "已人工复核", "undone": "已撤回"}
ACTIVE = ("applied", "verified")


def _path(store):
    return store.root / "physical_boards.json"


def _read(store):
    path = _path(store)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and all(isinstance(b, dict) and b.get("id") == k and
                                         type(b.get("version")) is int and isinstance(b.get("entries"), list)
                                         for k, b in data.items()):
            return data
    except (OSError, ValueError):
        pass
    raise ValueError("实物板档案读取失败，原文件已保留，请先检查 physical_boards.json。")


def _text(data, key, limit, required=True):
    s = data.get(key, "")
    if not isinstance(s, str) or (required and not s.strip()) or len(s) > limit:
        raise ValueError(f"请核对返修记录字段 {key}，最多 {limit} 字。")
    return redact_sensitive_text(" ".join(s.split()))[0]


def _get(boards, key, version=None):
    board = boards.get(str(key))
    if board is None:
        raise ValueError("找不到这块实物板，请刷新档案。")
    if version is not None and (type(version) is not int or version != board["version"]):
        raise ValueError("另一处已更新实物板档案，请刷新返修面板，核对后重试。")
    return board


def _proof(store, board, entry, data):
    sid = data.get("session_id")
    session = store.load(sid)
    if session.state.get("physical_id") != board["id"] or session.state["source"] != board["source"]:
        raise ValueError("复核记录必须来自同一块实物板。")
    for m in session.state.get("measurements", []):
        if m["id"] != data.get("measurement_id"):
            continue
        if (not m.get("active", True) or m.get("stale_reason") or not m.get("verified")
                or m.get("binding", {}).get("specimen") != token(board)
                or (m["metric"] == "sw_retest" and not m.get("passed"))):
            break
        if entry["epoch"] > board["epoch"]:
            break
        return {"session_id": sid, "round": m["round"], "measurement_id": m["id"],
                "reading": redact_sensitive_text(m["label"])[0], "epoch": board["epoch"]}
    raise ValueError("请先提交本次返修后的有效实测读数，再人工复核。")


def token(board):
    return f"{board['id']}:{board['epoch']}" if board else ""


def change(store, data):
    """List, read or atomically append to a versioned ledger; never accept a supplied history."""
    action = data.get("action")
    with _lock:
        boards = _read(store)
        if action in ("list", "create"):
            source = data.get("source")
            if source not in ("measured", "synthetic"):
                raise ValueError("请选择实测或模拟来源。")
            same = [b for b in boards.values() if b["source"] == source]
            if action == "list":
                return {"boards": [{k: b[k] for k in ("id", "name", "epoch", "version", "scope_label")}
                                   for b in sorted(same, key=lambda b: b["updated"], reverse=True)]}
            name = _text(data, "name", 64)
            if any(b["name"].casefold() == name.casefold() for b in same):
                raise ValueError("此名称已登记，请选用已有实物板或补充唯一编号。")
            key = secrets.token_hex(12)
            board = boards[key] = {"id": key, "name": name, "source": source, "version": 0,
                                   "epoch": 0, "scope": "", "scope_label": "", "entries": []}
        elif action == "get":
            return _get(boards, data.get("id"))
        else:
            if type(data.get("version")) is not int:
                raise ValueError("请刷新实物板版本。")
            board = _get(boards, data.get("id"), data["version"])
            entries = board["entries"]
            if action == "add":
                kind = data.get("kind")
                if kind not in tuple(KINDS) or len(entries) >= 500:
                    raise ValueError("返修类型无效或此板记录已达 500 项。")
                entry = {"id": secrets.token_hex(8), "kind": kind,
                         "target": _text(data, "target", 64), "before": _text(data, "before", 160),
                         "after": _text(data, "after", 240), "note": _text(data, "note", 320, False),
                         "events": []}
                entries.append(entry)
                state = "applied" if data.get("state") == "applied" else "planned"
            elif action == "transition":
                entry = next((e for e in entries if e["id"] == data.get("entry")), None)
                state = data.get("state")
                allowed = {"planned": ("applied", "undone"), "applied": ("verified", "undone"),
                           "verified": ("undone",)}
                if not entry or state not in allowed.get(entry["state"], ()):
                    raise ValueError("返修状态已变化，不能执行这次操作。")
            else:
                raise ValueError("无效的实物板操作。")
            if state == "applied" and any(e.get("state") in ACTIVE and
                                          e["target"].casefold() == entry["target"].casefold() for e in entries):
                raise ValueError("此位置已有生效中的改动。请先核实并撤回原改动，或使用更精确的测点名。")
            if state == "applied" or (state == "undone" and entry.get("state") in ACTIVE):
                board["epoch"] += 1
            if state == "verified":
                entry["proof"] = _proof(store, board, entry, data)
            entry.update(state=state, epoch=board["epoch"])
            entry["events"].append({"state": state, "time": time.time(), "epoch": board["epoch"]})
        board["version"] += 1
        board["updated"] = time.time()
        atomic_json(_path(store), boards)
        return board


def resolve(store, session, data):
    previous = session.state.get("physical_id", "")
    key = data.get("physical_id", previous)
    if previous and key != previous:
        raise ValueError("每次诊断仅绑定一块实物板，换板请新建诊断。")
    if not key:
        return None
    with _lock:
        if type(data.get("physical_version")) is not int:
            raise ValueError("请先读取实物板档案并确认当前版本。")
        board = _get(_read(store), key, data["physical_version"])
        if board["source"] != session.state["source"]:
            raise ValueError("模拟板与实物板的返修记录不能混用。")
        return board


def scope(board, ir, items):
    """Tie a specimen to one design group. Anonymous exports require an identical design."""
    if not board or not ir:
        return
    groups = list(ir.groups())
    if not groups:
        return
    if len(groups) > 1:
        raise ValueError("登记实物板前请先在附件中选定唯一目标板。")
    key = groups[0]
    parts = key[:2] if key[0] else sorted(i["sha256"] for i in items if i["kind"] == "design")
    digest = hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()
    if board["scope"] and board["scope"] != digest:
        raise ValueError("当前工程与实物板档案不符，已阻止混用。请核对目标板或新建诊断。")
    board["scope"] = digest
    board["scope_label"] = str(key[1] or "未命名板")[:100] + " · " + digest[:6]


def commit(store, session, board):
    if not board:
        return
    with _lock:
        boards = _read(store)
        live = _get(boards, board["id"], board["version"])
        if board["scope"] and not live["scope"]:
            live.update(scope=board["scope"], scope_label=board["scope_label"])
            atomic_json(_path(store), boards)
        if live["scope"] != board["scope"]:
            raise ValueError("实物板关联的工程发生变化，请核对后重试。")
        session.state["physical_id"] = board["id"]
        session.state["physical_epoch"] = board["epoch"]

def prior_captures(session, board):
    """Keep old captures available for comparison without interpreting them as post-repair proof."""
    if not board or not board["epoch"] or session.state.get("physical_epoch") == board["epoch"]:
        return set()
    if len(session.rounds) < 2:
        return set()
    kinds = {"csv", "image", "runtime_log", "runtime_trace", "crash_dump", "register_snapshot"}
    last = session.rounds[-2]
    return {c["sha256"] for c in last.get("evidence", []) if c.get("kind") in kinds and c.get("sha256")}


def snapshot(board, ir):
    if not board:
        return None
    entries = []
    for e in board["entries"]:
        if e["state"] not in ACTIVE:
            continue
        design = sorted({str(c.value or c.part) for c in ir.find(e["target"].upper())
                         if c.value or c.part}) if ir and e["kind"] in ("replace", "remove") else []
        entries.append({k: e[k] for k in ("id", "target", "before", "after", "kind", "state", "epoch")} |
                       {"design": design[:4], "proof": e.get("proof")})
    return {k: board[k] for k in ("id", "name", "source", "version", "epoch", "scope_label")} | {
        "active": entries, "planned": sum(e["state"] == "planned" for e in board["entries"]),
        "undone": sum(e["state"] == "undone" for e in board["entries"])}


def context(view):
    """Only relevant fields leave the ledger. Never send a board serial, private note or evidence ID."""
    return [{k: e[k] for k in ("target", "before", "after", "kind", "design")}
            for e in (view or {}).get("active", [])]


def register(view, store):
    if not view or not view["active"]:
        return
    index = 1 + max((int(k[1:]) for k in store.ids() if k.startswith("E") and k[1:].isdigit()), default=0)
    view["evidence_id"] = f"E{index}"
    store.add({"id": view["evidence_id"], "name": f"人工登记的实物改动 · {len(view['active'])} 项",
               "kind": "text", "verified": False, "detail": {"physical_changes": context(view)}})


def explain(report, view):
    """Annotate relevant local checks with the physical delta; retain design-grounded citations."""
    if not view:
        return
    for e in view["active"]:
        target = e["target"].upper()
        for h in report.get("hypotheses", []):
            loc = h.get("location") or {}
            if target in (str(loc.get("ref") or "").upper(), str(loc.get("net") or "").upper()):
                h["as_built"] = {"target": e["target"], "before": e["before"], "after": e["after"]}
    if not view["active"]:
        return
    # Only add an observation, never change a validated confidence or diagnostic verdict.
    changed = [h["as_built"]["target"] for h in report.get("hypotheses", []) if h.get("as_built")]
    view["affected"] = list(dict.fromkeys(changed))
    e = next((item for item in view["active"] if item["target"] in changed), view["active"][-1])
    prompts = {
        "replace": "核对实装器件的标识、方向和连接，并在相同工况下复测关联网络。",
        "remove": "核对拆除位置是否仍有连锡或并联支路，确认关联网络当前状态。",
        "jumper": "断电后核对飞线两端和相邻网络的通断，再记录实测结果。",
        "firmware": "核对实际运行的固件版本、编译选项和本次复测日志。",
        "other": "核对返修后的实际状态与本次测量工况。"}
    view["next"] = e["target"] + " · " + prompts[e["kind"]]
    from .report import MAX_CHECKS
    check_id = "physical_" + e["id"]
    if (len(report["checks"]) < MAX_CHECKS and view.get("evidence_id") and
            not any(x["id"] == check_id for x in report["checks"])):
        report["checks"].append({
            "id": check_id, "instruction": view["next"], "point": e["target"],
            "expected_if_true": "与登记状态一致，保留改后证据，再单独验证原故障现象。",
            "expected_if_false": "先复核实物与档案的差异，再重测。不要沿用改动前的判断。",
            "evidence": [view["evidence_id"]]})


def markdown(view):
    if not view:
        return []
    lines = ["### 本轮实物板快照", "",
             f"{view['name']} · 第 {view['epoch']} 次变更 · {len(view['active'])} 项生效，"
             f"{view['planned']} 项待实施，{view['undone']} 项已撤回。", "",
             "返修来自人工登记。原工程保持不变，人工复核不等于故障已确认。", ""]
    for e in view["active"]:
        design = " / ".join(e["design"]) or "未匹配"
        proof = e.get("proof") or {}
        note = (f" · 复核于变更 {proof['epoch']}，第 {proof['round']} 轮 {proof['measurement_id']}"
                if proof else "")
        lines.append(f"- {e['target']} · {KINDS[e['kind']]} · 设计 {design} · "
                     f"登记 {e['before']} → {e['after']} · {STATES[e['state']]}{note}")
    if view.get("next"):
        lines += ["", "建议复核 · " + view["next"]]
    return lines + [""]
