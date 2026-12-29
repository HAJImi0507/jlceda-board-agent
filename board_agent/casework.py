"""Retained waveform access and user checklist marks, separate from diagnostic facts."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
from pathlib import Path

from .session import SessionStore

_lock = threading.RLock()


def atomic_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _completed(store, data):
    sid, index = data.get("session_id"), data.get("round")
    if not isinstance(sid, str) or type(index) is not int or index <= 0:
        raise ValueError("请选择已有的诊断轮次。")
    session = store.load(sid)
    if session.path.resolve().parent != store.root.resolve() or session.id != sid:
        raise ValueError("会话目录不匹配。")
    for row in session.rounds:
        if row.get("round") == index and row.get("report"):
            return session, row
    raise ValueError("未找到已完成的诊断轮次。")


def retained_csv(store: SessionStore, data):
    """Only offer CSV bytes referenced by a completed report in this session."""
    digest = data.get("sha256")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("波形标识无效。")
    session, row = _completed(store, data)
    if not any(e.get("kind") == "csv" and e.get("sha256") == digest
               for e in row.get("evidence", [])):
        raise ValueError("这份波形不属于所选报告。")
    if digest in row.get("memory_only_shas", ()) or not session.has_blob(digest):
        raise ValueError("本机未保留该波形，请重新选择原文件。")
    blob = session.blob_path(digest)
    expected = session.path.resolve() / "blobs"
    if (blob.resolve().parent != expected or blob.is_symlink() or blob.stem != digest
            or blob.suffix.lower() != ".csv" or not blob.is_file()):
        raise ValueError("本机波形文件不可用，请重新选择原文件。")
    if blob.stat().st_size > 48 * 1024 * 1024:
        raise ValueError("波形文件过大，无法预览。")
    raw = blob.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("波形与报告记录不一致，已停止载入。")
    return raw


def checklist_marks(session):
    """The human tick is a UI bookmark. It never creates a measurement."""
    path = session.path / "checklist.json"
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text("utf-8"))
    except (ValueError, OSError) as exc:
        raise ValueError("无法读取手动检查进度，原始报告仍保留。") from exc
    if not isinstance(value, dict) or not all(
            k.isdecimal() and isinstance(v, list) and all(isinstance(c, str) for c in v)
            for k, v in value.items()):
        raise ValueError("手动检查进度格式无效。")
    return value


def mark_check(store: SessionStore, data):
    key, checked = data.get("check_id"), data.get("checked")
    if not isinstance(key, str) or not key or type(checked) is not bool:
        raise ValueError("检查项或勾选状态无效。")
    with _lock:
        session, row = _completed(store, data)
        if not any(c.get("id") == key for c in row["report"].get("checks", ())):
            raise ValueError("所选轮次没有该检查项。")
        marks = checklist_marks(session)
        index = str(row["round"])
        keys = set(marks.get(index, []))
        if checked:
            keys.add(key)
        else:
            keys.discard(key)
        if keys:
            marks[index] = sorted(keys)
        else:
            marks.pop(index, None)
        atomic_json(session.path / "checklist.json", marks)
    return {"ok": True, "checked": checked}
