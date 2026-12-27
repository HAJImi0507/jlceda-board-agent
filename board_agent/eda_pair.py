"""Pairing and transport between the 嘉立创 EDA extension and the local desk.

Design changes over the first prototype:

* Documents are **acknowledged**, not popped.  ``receive`` hands a document to
  the browser and keeps it until ``ack`` arrives, so a dropped HTTP response can
  never lose a page.
* One pairing code accepts several documents, which is what the "sync whole
  project" menu entry needs.
* Every document carries its board identity (``projectUuid`` / ``projectName`` /
  ``boardName`` / ``documentUuid`` / ``documentType`` / ``title``) so the parser
  can refuse cross-board assertions.
* A single size limit (48 MiB) is shared by the plugin and the web upload path.
"""
from __future__ import annotations

import base64
import secrets
import threading
import time

TTL_SECONDS = 180
SESSION_MAX_SECONDS = 1800
MAX_SESSIONS = 24
MAX_DOCUMENTS = 64
SIZE_LIMIT = 48 * 1024 * 1024
SUFFIX = {1: "esch2", 3: "epcb2"}

_lock = threading.Lock()
_sessions: dict[str, dict] = {}


def _expire(now):
    for key in list(_sessions):
        if _sessions[key]["expires"] < now:
            del _sessions[key]


def _session(token):
    slot = _sessions.get(token)
    if slot is None:
        raise ValueError("连接码无效或已过期，请在诊断台重新连接")
    return slot


def bind_client(code, session):
    """Bind an existing upload to a selected window. Never exposed by the CORS pairing API."""
    with _lock:
        now = time.monotonic()
        _expire(now)
        slot = _session(code)
        if not slot.get("project") or not slot["batch_done"] or slot.get("client"):
            raise ValueError("只有完整同步的新工程才能绑定客户端")
        slot["client"] = session
        slot["expires"] = slot["created"] + SESSION_MAX_SECONDS
        return int(slot["expires"] - now)


def client_for(code, project, board):
    with _lock:
        _expire(time.monotonic())
        slot = _session(code if isinstance(code, str) else "")
        identity = slot.get("project") or {}
        if not slot.get("client") or not project or project != identity.get("projectUuid"):
            raise ValueError("当前诊断与已连接的工程不符，请重新同步并分析。")
        if (identity.get("boardName") or "") != (board or ""):
            raise ValueError("当前诊断与已连接的板号不符，请重新同步并分析。")
        return slot["client"]


def drop_client(code):
    with _lock:
        _sessions.pop(code, None)


def disconnect_client(code):
    """Release a native binding only. Never close or save the user's window."""
    with _lock:
        slot = _sessions.get(code) if isinstance(code, str) else None
        if slot and slot.get("client"):
            del _sessions[code]
        return {"ok": True}


def pair(action, data):
    if not isinstance(data, dict):
        raise ValueError("请求结构无效")
    with _lock:
        now = time.monotonic()
        _expire(now)
        if action == "start":
            if len(_sessions) >= MAX_SESSIONS:
                raise ValueError("待连接页面过多，请稍后重试")
            token = secrets.token_hex(12)
            _sessions[token] = {"created": now, "expires": now + TTL_SECONDS, "documents": [],
                                "delivered": {}, "commands": [], "size": 0,
                                "project": None, "batch_done": False,
                                "document_types": {}, "results": {}}
            return {"code": token, "seconds": TTL_SECONDS}

        token = data.get("code", "")
        if not isinstance(token, str) or not token:
            raise ValueError("连接码无效或已过期，请在诊断台重新连接")
        slot = _session(token)

        if action == "send":
            return _send(slot, data, now)
        if action == "receive":
            return _receive(slot, now)
        if action == "ack":
            return _ack(slot, data)
        if action == "locate":
            return _locate(slot, data, now)
        if action == "poll":
            return _poll(slot, now)
        if action in ("locate-result", "locate-status"):
            return _receipt(slot, action, data, now)
        if action == "status":
            return {"documents": len(slot["documents"]),
                    "pending": len(slot["documents"]),
                    "commands": len(slot["commands"]),
                    "batch_done": slot["batch_done"],
                    "expires_in": max(0, int(slot["expires"] - now)),
                    "project": slot["project"]}
        if action == "batch":
            # The plugin finished pushing one batch; the browser may stop
            # polling once the queue is drained.
            slot["batch_done"] = True
            slot["expires"] = now + TTL_SECONDS
            return {"ok": True, "batch_done": True}
        raise ValueError("未知的配对操作")


def _send(slot, data, now):
    suffix = SUFFIX.get(data.get("type"))
    source = data.get("source")
    if not suffix or not isinstance(source, str) or '"DOCHEAD"' not in source[:4096]:
        raise ValueError("请切换到原理图页或 PCB，再导入")
    uid = str(data.get("uuid", ""))
    if not uid.isalnum() or len(uid) > 90:
        raise ValueError("图页标识无效")
    size = len(source.encode("utf-8"))
    if size > SIZE_LIMIT or slot["size"] + size > SIZE_LIMIT:
        raise ValueError("图页超过 48 MiB 传输上限，请先保存并清理未使用的图页")
    if len(slot["documents"]) >= MAX_DOCUMENTS:
        raise ValueError("本次配对已接收过多图页，请重新连接")
    if uid not in slot["document_types"] and len(slot["document_types"]) >= MAX_DOCUMENTS:
        raise ValueError("本次配对已达到图页上限，请重新连接")
    if uid in slot["document_types"] and slot["document_types"][uid] != data.get("type"):
        raise ValueError("同一图页的文档类型与已同步记录不一致")
    identity = {
        "projectUuid": _short(data.get("projectUuid"), 90),
        "projectName": _short(data.get("projectName"), 200),
        "boardName": _short(data.get("boardName"), 200),
        "documentUuid": uid,
        "documentType": data.get("type"),
        "title": _short(data.get("title"), 200),
    }
    if slot["project"] is None:
        slot["project"] = {k: identity[k] for k in ("projectUuid", "projectName", "boardName")}
    else:
        bound = slot["project"]
        if bound["projectUuid"] and identity["projectUuid"] \
                and bound["projectUuid"] != identity["projectUuid"]:
            raise ValueError("本次配对已绑定另一个工程，请重新连接后再同步")
        if bound["boardName"] and identity["boardName"] \
                and bound["boardName"] != identity["boardName"]:
            raise ValueError("本次配对已绑定另一块板，请重新连接后再同步")
        for key in ("projectUuid", "projectName", "boardName"):
            if not bound[key] and identity[key]:
                bound[key] = identity[key]
    document = {"id": secrets.token_hex(8), "name": f"EDA-{uid}.{suffix}",
                "data": base64.b64encode(source.encode()).decode(),
                "identity": identity, "bytes": size}
    slot["document_types"][uid] = data["type"]
    slot["documents"].append(document)
    slot["size"] += size
    slot["batch_done"] = False
    slot["expires"] = now + TTL_SECONDS
    return {"ok": True, "count": len(slot["documents"]), "id": document["id"]}


def _receive(slot, now=None):
    """Hand out the oldest un-acknowledged document.

    A document stays in the session until ``ack`` arrives, so a browser whose
    HTTP response was lost simply receives the same page again instead of
    losing it.  When the queue is empty, batch_done and expiry are returned
    atomically under the same lock so the browser cannot race with ``batch``.
    """
    if not slot["documents"]:
        expires_in = max(0, int(slot["expires"] - (now if now is not None else time.monotonic())))
        return {"pending": True, "batch_done": slot["batch_done"],
                "expires_in": expires_in, "project": slot["project"]}
    document = slot["documents"][0]
    slot["delivered"][document["id"]] = time.monotonic()
    return {"name": document["name"], "data": document["data"], "id": document["id"],
            "identity": document["identity"], "remaining": len(slot["documents"]) - 1,
            "batch_done": slot["batch_done"]}


def _ack(slot, data):
    ids = data.get("ids")
    if isinstance(ids, str):
        ids = [ids]
    if not isinstance(ids, list) or not ids:
        raise ValueError("ack 需要图页 id")
    removed = 0
    for document in list(slot["documents"]):
        if document["id"] in ids:
            slot["documents"].remove(document)
            slot["delivered"].pop(document["id"], None)
            slot["size"] -= document["bytes"]
            removed += 1
    return {"ok": True, "removed": removed}


def _touch_active(slot, now):
    if slot.get("project") is not None:
        cap = slot.get("created", now) + SESSION_MAX_SECONDS
        slot["expires"] = min(cap, max(slot["expires"], now + TTL_SECONDS))


def _locate(slot, data, now):
    command = {
        "action": "locate",
        "projectUuid": (slot.get("project") or {}).get("projectUuid") or "",
        "documentUuid": _short(data.get("documentUuid"), 90),
        "documentType": data.get("documentType"),
        "ref": _short(data.get("ref"), 60),
        "pin": _short(data.get("pin"), 30),
        "net": _short(data.get("net"), 120),
        "objectIds": [str(o)[:90] for o in (data.get("objectIds") or [])][:40],
        "summary": _short(data.get("summary"), 400),
        "id": secrets.token_hex(8),
    }
    if not command["documentUuid"]:
        raise ValueError("定位指令需要有效的 documentUuid（请先完成工程解析或选择目标图页）")
    types = slot["document_types"]
    if types and command["documentUuid"] not in types:
        raise ValueError("目标图页未在此次配对中同步，请核对当前板号或重新同步。")
    if types and types[command["documentUuid"]] != command["documentType"]:
        raise ValueError("定位文档类型与已同步图页不一致。")
    if len(slot["commands"]) >= 32:
        raise ValueError("定位指令队列已满，请先在 EDA 中处理现有提示")
    # Retain only small status records. Full project source is discarded on ack.
    records = slot["results"]
    if len(records) >= 64:
        oldest = next((key for key, value in records.items() if value["state"] != "queued"), None)
        if oldest:
            records.pop(oldest)
    records[command["id"]] = {"state": "queued", "created": now}
    slot["commands"].append(command)
    _touch_active(slot, now)
    return {"ok": True, "queued": len(slot["commands"]), "id": command["id"]}


def _poll(slot, now=None):
    if now is not None:
        _touch_active(slot, now)
    while slot["commands"]:
        command = slot["commands"].pop(0)
        record = slot["results"][command["id"]]
        if now is not None and now - record["created"] > 20:
            record.update(state="expired", detail="定位请求已过期，未发送到 EDA。")
            continue
        record["state"] = "delivered"
        return {"command": command, "remaining": len(slot["commands"])}
    return {"pending": True}


def _receipt(slot, action, data, now):
    key = data.get("id")
    record = slot["results"].get(key) if isinstance(key, str) else None
    if not record:
        raise ValueError("未找到本次配对的定位请求")
    if action == "locate-result":
        if type(data.get("ok")) is not bool:
            raise ValueError("定位反馈必须带布尔型执行结果")
        if record["state"] == "delivered":
            record.update(state="selected" if data["ok"] else "failed",
                          detail=_short(data.get("detail"), 240))
            _touch_active(slot, now)
        elif record["state"] not in ("selected", "failed"):
            raise ValueError("插件尚未领取这条定位请求")
    return {"id": key, "state": record["state"], "detail": record.get("detail", "")}


def _short(value, limit):
    if value is None:
        return ""
    return str(value)[:limit]


def reset():
    """Test helper."""
    with _lock:
        _sessions.clear()
