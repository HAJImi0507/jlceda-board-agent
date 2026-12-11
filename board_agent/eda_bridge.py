"""Bridge between the paired 嘉立创 EDA extension and the diagnosis engine.

Two directions:

* **inbound** — documents pushed by the extension become a :class:`BoardIR`
  carrying the project/board identity the plugin sent, so a schematic from one
  board can never be silently paired with a PCB from another;
* **outbound** — every hypothesis in a validated report becomes a read-only
  ``locate`` command that the extension executes to highlight the suspect part.
"""
from __future__ import annotations

import base64

from . import eda_parser
from .eda_pair import pair


def pairing_documents(code):
    """Drain the documents of one pairing session, acknowledging each one.

    Without the ``ack`` the oldest document is handed out again on the next
    ``receive`` (that is exactly what makes a dropped response safe), so a
    queue of two or more pages would loop forever.
    """
    documents = []
    while True:
        result = pair("receive", {"code": code})
        if result.get("pending"):
            break
        raw = base64.b64decode(result["data"])
        documents.append((result["name"], raw, result.get("identity") or {},
                          result.get("id")))
        pair("ack", {"code": code, "ids": [result["id"]]})
    return documents


def build_ir(documents):
    """Build a :class:`BoardIR` from ``[(name, raw, identity, id), ...]``."""
    files, meta = [], {}
    for name, raw, identity, _ in documents:
        files.append((name, raw))
        meta[name] = {
            "projectUuid": identity.get("projectUuid"),
            "projectName": identity.get("projectName"),
            "boardName": identity.get("boardName"),
            "documentUuid": identity.get("documentUuid"),
            "title": identity.get("title"),
        }
    return eda_parser.parse_files(files, meta)


def locate_commands(report, ir=None):
    """One locate command per hypothesis that names a board object."""
    commands = []
    for index, item in enumerate(report.get("hypotheses", []), 1):
        location = item.get("location") or {}
        document_uuid = location.get("document_uuid")
        object_ids = list(location.get("object_ids") or [])
        if ir is not None and not document_uuid:
            for doc in ir.documents:
                if location.get("ref") and any(
                        c.ref == location["ref"] for c in doc.components.values()):
                    document_uuid = doc.uuid
                    break
        if not document_uuid and not object_ids:
            continue
        commands.append({
            "documentUuid": document_uuid or "",
            "documentType": 3 if _is_pcb(ir, document_uuid) else 1,
            "ref": location.get("ref", ""),
            "net": location.get("net", ""),
            "objectIds": object_ids,
            "summary": f"{item['category']} · {location.get('label', '')} · "
                       f"{item['status']}（置信度 {item['confidence']}）",
        })
    return commands


def _is_pcb(ir, document_uuid):
    if ir is None or not document_uuid:
        return False
    return any(doc.uuid == document_uuid and doc.domain == "PCB" for doc in ir.documents)


def queue_locate(code, report, ir=None):
    """Push every locate command of a report into the pairing session."""
    queued = []
    for command in locate_commands(report, ir):
        result = pair("locate", {"code": code, **command})
        queued.append(result.get("id"))
    return queued
