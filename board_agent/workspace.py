"""Local project names and session organization, independent of diagnostic evidence."""
from __future__ import annotations

import json
import os
import secrets
import threading

from .session import SessionStore

_lock = threading.RLock()


def _name(value, *, optional=False):
    if not isinstance(value, str):
        raise ValueError("名称需要填写文字。")
    value = " ".join(value.split())
    if (not value and not optional) or len(value) > 64:
        raise ValueError("名称应有 1 至 64 个字符。")
    return value


class Workspace:
    def __init__(self, store: SessionStore):
        self.store = store
        self.path = store.root / "workspace.json"

    def _read(self):
        if not self.path.is_file():
            return {"projects": {}, "sessions": {}}
        state = json.loads(self.path.read_text("utf-8"))
        if not isinstance(state, dict) or not all(isinstance(state.get(key), dict)
                                                  for key in ("projects", "sessions")):
            raise ValueError("项目索引无法读取，原诊断记录已保留。")
        if not all(isinstance(x, str) for x in state["projects"].values()) or not all(
                isinstance(x, dict) for x in state["sessions"].values()):
            raise ValueError("项目索引格式错误，原诊断记录已保留。")
        for meta in state["sessions"].values():
            if (not isinstance(meta.get("project_id", ""), str)
                    or not isinstance(meta.get("title", ""), str)
                    or not isinstance(meta.get("pinned", False), bool)):
                raise ValueError("诊断索引格式错误，原诊断记录已保留。")
        return state

    def view(self):
        with _lock:
            state = self._read()
        summaries = self.store.list_sessions(limit=None)
        for row in summaries:
            meta = state["sessions"].get(row["id"], {})
            row.update(title=meta.get("title", ""), pinned=bool(meta.get("pinned")),
                       project_id=meta.get("project_id", ""))
        return {"projects": [{"id": key, "name": name} for key, name in state["projects"].items()],
                "sessions": summaries}

    def change(self, data):
        """Serialize small index edits. Never rename, delete or move a session directory."""
        with _lock:
            state = self._read()
            projects, sessions = state["projects"], state["sessions"]
            action = data.get("action")
            key = data.get("project_id", "")
            if not isinstance(key, str):
                raise ValueError("项目编号无效。")
            result = {"ok": True}
            if action in ("create", "rename", "dissolve"):
                if action != "create" and key not in projects:
                    raise ValueError("项目不存在，请刷新列表。")
                if action == "dissolve":
                    del projects[key]
                    for meta in sessions.values():
                        if meta.get("project_id") == key:
                            meta.pop("project_id")
                else:
                    name = _name(data.get("name"))
                    if name in ("我的诊断", "模拟诊断"):
                        raise ValueError("该名称已用于自动归类，请换一个名称。")
                    if action == "create":
                        key = secrets.token_hex(10)
                    if any(name.casefold() == item.casefold() for i, item in projects.items() if i != key):
                        raise ValueError("项目名已存在，请换一个名称。")
                    projects[key] = name
                    result["project_id"] = key
            elif action == "organize":
                sid = data.get("session_id")
                if not isinstance(sid, str):
                    raise ValueError("请先完成诊断。")
                session = self.store.load(sid)
                if not any(isinstance(r, dict) and r.get("report") for r in session.rounds):
                    raise ValueError("请先完成诊断。")
                if key and key not in projects:
                    raise ValueError("项目不存在，请刷新列表。")
                meta = sessions.setdefault(sid, {})
                if "project_id" in data:
                    meta["project_id"] = key
                if "title" in data:
                    meta["title"] = _name(data.get("title"), optional=True)
                if "pinned" in data:
                    if type(data["pinned"]) is not bool:
                        raise ValueError("置顶状态无效。")
                    meta["pinned"] = data["pinned"]
                if not any(meta.values()):
                    sessions.pop(sid)
            else:
                raise ValueError("未知的项目操作。")
            self.store.root.mkdir(exist_ok=True, parents=True)
            temp = self.path.with_name(f"workspace-{secrets.token_hex(6)}.tmp")
            try:
                temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), "utf-8")
                os.replace(temp, self.path)
            finally:
                temp.unlink(missing_ok=True)
            return result
