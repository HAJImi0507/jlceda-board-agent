"""Session persistence for multi-round diagnosis.

Every round keeps its own attachments, so a second ``board.jpg`` or ``tx.csv``
never overwrites the first one and before/after comparisons stay traceable.
Attachments are content-addressed by SHA-256, so re-uploading the same file in
a later round costs nothing.

A ``retest`` conclusion is bound to the SHA-256 of the capture it was derived
from; replacing that capture automatically marks the old retest stale.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from pathlib import Path

DEFAULT_ROOT = Path(".board_agent_sessions")
SAFE_NAME = re.compile(r"[^A-Za-z0-9._\-一-鿿]+")


def _safe(name: str) -> str:
    cleaned = SAFE_NAME.sub("_", Path(name).name).strip("._") or "attachment"
    return cleaned[:120]


class SessionError(ValueError):
    pass


class Session:
    def __init__(self, path: Path, state: dict):
        self.path = path
        self.state = state

    # -- lifecycle ---------------------------------------------------------- #
    @property
    def id(self):
        return self.state["id"]

    @property
    def rounds(self):
        return self.state["rounds"]

    def new_round(self, description):
        index = len(self.state["rounds"]) + 1
        record = {"round": index, "description": description, "attachments": [],
                  "report": None, "trace": [], "warnings": [], "created": time.time()}
        self.state["rounds"].append(record)
        return record

    def current_round(self):
        return self.state["rounds"][-1] if self.state["rounds"] else None

    # -- attachments -------------------------------------------------------- #
    def attach(self, name: str, raw: bytes, round_index: int | None = None) -> dict:
        digest = hashlib.sha256(raw).hexdigest()
        blobs = self.path / "blobs"
        blobs.mkdir(parents=True, exist_ok=True)
        suffix = Path(name).suffix.lower()
        blob = blobs / f"{digest}{suffix}"
        if not blob.exists():
            blob.write_bytes(raw)
        index = round_index or (self.current_round() or {}).get("round", 1)
        alias = self.path / f"R{index}-{_safe(name)}"
        if alias.exists():
            alias = self.path / f"R{index}-{digest[:8]}-{_safe(name)}"
        alias.write_bytes(raw)
        record = {"name": name, "sha256": digest, "round": index,
                  "blob": str(blob.relative_to(self.path)),
                  "stored": alias.name, "bytes": len(raw)}
        round_record = next((r for r in self.state["rounds"] if r["round"] == index), None)
        if round_record is not None:
            round_record["attachments"].append(record)
        self.state["blobs"][digest] = record["blob"]
        return record

    def has_blob(self, digest: str) -> bool:
        return digest in self.state.get("blobs", {})

    def blob_path(self, digest: str) -> Path:
        return self.path / self.state["blobs"][digest]

    # -- retest binding ----------------------------------------------------- #
    def bind_retest(self, capture_key: str, capture_sha256: str, result: dict):
        self.state["retest"] = {"capture": capture_key, "sha256": capture_sha256,
                                "result": result, "bound_at": time.time(),
                                "stale": False}

    def retest(self, capture_key: str, capture_sha256: str):
        """Return the stored retest only when it still matches the capture."""
        record = self.state.get("retest")
        if not record or record["capture"] != capture_key:
            return None
        if record["sha256"] != capture_sha256:
            record["stale"] = True
            return None
        return record

    def stale_retest(self):
        record = self.state.get("retest")
        return record if record and record.get("stale") else None

    # -- persistence -------------------------------------------------------- #
    def save(self):
        import os
        self.path.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.state, ensure_ascii=False, indent=2)
        tmp = self.path / f"session.{secrets.token_hex(4)}.tmp"
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path / "session.json")


class SessionStore:
    def __init__(self, root=None):
        import os
        self.root = Path(root or os.getenv("BOARD_AGENT_SESSIONS") or DEFAULT_ROOT)

    def create(self, meta=None):
        session_id = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(4)
        path = self.root / session_id
        path.mkdir(parents=True, exist_ok=True)
        state = {"id": session_id, "created": time.time(), "meta": meta or {},
                 "rounds": [], "blobs": {}, "retest": None}
        session = Session(path, state)
        session.save()
        return session

    def load(self, session_id):
        if not re.fullmatch(r"[0-9A-Za-z\-]{8,64}", str(session_id or "")):
            raise SessionError("会话编号无效")
        path = self.root / session_id
        state_file = path / "session.json"
        if not state_file.is_file():
            raise SessionError("会话不存在或已清理")
        return Session(path, json.loads(state_file.read_text(encoding="utf-8")))

    def get_or_create(self, session_id, meta=None):
        if session_id:
            try:
                return self.load(session_id)
            except SessionError:
                pass
        return self.create(meta)

    def list_sessions(self, limit=20):
        """Return completed summaries, newest first. None is for the local project browser."""
        if not self.root.is_dir():
            return []
        entries = []
        for child in self.root.iterdir():
            if not child.is_dir() or not re.fullmatch(r"[0-9A-Za-z\-]{8,64}", child.name):
                continue
            state_file = child / "session.json"
            if not state_file.is_file():
                continue
            try:
                state = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(state, dict):
                continue
            raw_rounds = state.get("rounds")
            if not isinstance(raw_rounds, list) or state.get("id", child.name) != child.name:
                continue
            rounds = [r for r in raw_rounds if isinstance(r, dict) and isinstance(r.get("report"), dict)
                      and r["report"]]
            if not rounds:
                continue
            latest = rounds[-1]
            report = latest.get("report") or {}
            board_names = []
            consistency = latest.get("consistency")
            boards = consistency.get("per_board") if isinstance(consistency, dict) else []
            boards = [b for b in boards if isinstance(b, dict)] if isinstance(boards, list) else []
            meta = state.get("eda_meta")
            documents = [b for b in meta.values() if isinstance(b, dict)] if isinstance(meta, dict) else []
            for b in boards:
                label = " / ".join(str(x) for x in (b.get("project"), b.get("board")) if x)
                if label and label not in board_names:
                    board_names.append(label)
            if not board_names:
                for meta_val in documents:
                    label = " / ".join(str(x) for x in (meta_val.get("projectName"), meta_val.get("boardName")) if x)
                    if label and label not in board_names:
                        board_names.append(label)
            updated = latest.get("created") or state.get("created") or 0
            if not isinstance(updated, (float, int)):
                updated = 0
            entries.append({
                "id": str(state.get("id") or child.name),
                "created": state.get("created") or 0,
                "updated": updated,
                "rounds": len(rounds),
                "board": " · ".join(board_names[:2]) or "未载入工程",
                "summary": str(report.get("summary") or "")[:140],
                "conclusion_status": str(report.get("conclusion_status") or "hypothesis"),
                "source": str(state.get("source") or "measured"),
            })
            if limit is None:
                sample = state.get("sample") if isinstance(state.get("sample"), dict) else {}
                ids = {str(b.get("projectUuid")) for b in documents if b.get("projectUuid")}
                ids.update(str(b.get("project_uuid")) for b in boards if b.get("project_uuid"))
                names = [b.get("projectName") for b in documents] + [b.get("project") for b in boards]
                names = list(dict.fromkeys(str(name).strip().lstrip("/") for name in names if name))
                diagnostic = rounds[0]["report"].get("diagnostic")
                title = diagnostic.get("title") if isinstance(diagnostic, dict) else ""
                entries[-1].update(
                    initial_title=str(title or rounds[0]["report"].get("summary") or "")[:64],
                    sample_id=str(sample.get("id") or "")[:10],
                    sample_name=str(sample.get("title") or "")[:70],
                    project_name=" · ".join(names[:2])[:100],
                    project_ref=next(iter(ids))[:100] if len(ids) == 1 else "",
                )
        entries.sort(key=lambda item: item["updated"], reverse=True)
        if limit is None:
            return entries
        return entries[:max(1, min(int(limit), 50))]
