"""Hard validation of the model-produced diagnosis report.

The model may *propose*; this module decides what is allowed to reach the user.
Anything that fails here never becomes a report — the orchestrator retries once
and then falls back to the deterministic evidence it already extracted.
"""
from __future__ import annotations

CATEGORIES = ("漏件", "虚焊", "设计缺陷", "引脚配置", "其他")
STATUSES = ("confirmed", "hypothesis", "ruled_out")
CONFIDENCES = ("high", "medium", "low")
CONCLUSIONS = ("confirmed", "hypothesis", "out_of_scope")
MAX_HYPOTHESES = 4
MAX_CHECKS = 4
# Evidence that can support a confirmed conclusion: only electrical
# measurements, controlled comparisons or retest captures — never E0, static
# design files, PDFs, firmware text, or photos alone.
MEASURED_KINDS = ("csv", "measured", "retest")


class ReportError(ValueError):
    """The report does not satisfy the output protocol."""


def _text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ReportError(f"{field} 必须是非空字符串")
    return value.strip()


def _evidence_list(value, field, ids):
    if not isinstance(value, list) or not value:
        raise ReportError(f"{field} 必须是非空数组")
    out = []
    for item in value:
        if not isinstance(item, str):
            raise ReportError(f"{field} 只能包含证据编号字符串")
        if item not in ids:
            raise ReportError(f"{field} 引用了本轮不存在的证据 {item}")
        out.append(item)
    return out


def _location(value, field, ir):
    if isinstance(value, str):
        raise ReportError(f"{field} 必须是对象，包含 label/ref/pin/net")
    if not isinstance(value, dict):
        raise ReportError(f"{field} 必须是对象")
    label = _text(value.get("label"), f"{field}.label")
    out = {"label": label}
    for key in ("ref", "pin", "net", "document_uuid"):
        if value.get(key) not in (None, ""):
            out[key] = str(value[key])
    if value.get("object_ids"):
        if not isinstance(value["object_ids"], list) or \
                not all(isinstance(o, str) for o in value["object_ids"]):
            raise ReportError(f"{field}.object_ids 必须是字符串数组")
        out["object_ids"] = list(value["object_ids"])
    if ir is not None:
        _check_location_consistency(out, field, ir)
    return out


def _board_key(doc):
    ident = (doc.identity or {}) if doc is not None else {}
    return (ident.get("project_uuid"), ident.get("board_name"))


def _check_location_consistency(location, field, ir):
    """Every part of a location must resolve to the same board and object."""
    ref = location.get("ref")
    pin = location.get("pin")
    net = location.get("net")
    document_uuid = location.get("document_uuid")
    object_ids = location.get("object_ids") or []
    boards = set()
    doc_by_uuid = {d.uuid: d for d in ir.documents if d.uuid}

    if document_uuid and document_uuid not in doc_by_uuid:
        raise ReportError(f"{field}.document_uuid 声称的图页 {document_uuid} 不在本轮工程中")

    candidates = ir.find(ref) if ref else []
    if ref and not candidates:
        raise ReportError(f"{field}.ref 声称的位号 {ref} 不在本轮工程中")
    if document_uuid:
        candidates = [c for c in candidates if c.document_uuid == document_uuid]
        if ref and not candidates:
            raise ReportError(f"{field}.document_uuid 与位号 {ref} 不在同一图页")
    if pin and ref:
        owned = [c for c in candidates if pin in c.pins or pin in c.pads]
        if not owned:
            raise ReportError(f"{field}.pin {pin} 不属于位号 {ref}")
        candidates = owned
    if net:
        if not ir.net_exists(net):
            raise ReportError(f"{field}.net 声称的网络 {net} 不在本轮工程中")
        if ref:
            if pin:
                on_net = [c for c in candidates
                          if c.pins.get(pin) == net
                          or (c.pads.get(pin) or {}).get("net") == net]
                if not on_net:
                    raise ReportError(
                        f"{field}.pin {pin} 与网络 {net} 不属于同一对象")
                candidates = on_net
            else:
                on_net = [c for c in candidates
                          if net in c.pins.values()
                          or net in {p.get("net") for p in c.pads.values()}]
                if not on_net:
                    raise ReportError(f"{field}.net {net} 与位号 {ref} 不属于同一对象")
                candidates = on_net
        else:
            if document_uuid:
                doc_hits = [d for d in ir.documents if d.uuid == document_uuid]
                if not doc_hits or not any(net in d.net_names() for d in doc_hits):
                    raise ReportError(f"{field}.document_uuid 所指图页不包含网络 {net}")
                boards |= {_board_key(d) for d in doc_hits}
            else:
                boards |= {_board_key(doc_by_uuid.get(comp.document_uuid))
                           if comp.document_uuid in doc_by_uuid else (None, comp.board)
                           for comp, _, _ in ir.pins_on(net)}
    if ref:
        boards |= {_board_key(doc_by_uuid.get(c.document_uuid))
                   if c.document_uuid in doc_by_uuid else (None, c.board)
                   for c in candidates}
    if document_uuid and not ref and not net and not object_ids:
        boards.add(_board_key(doc_by_uuid[document_uuid]))

    candidate_ids = {c.id for c in candidates}
    for object_id in object_ids:
        hits = ir.locate_object_details(object_id) if hasattr(ir, "locate_object_details") else [
            (doc, board, None, None) for doc, board in ir.locate_object(object_id)
        ]
        if not hits:
            raise ReportError(f"{field}.object_ids 中的 {object_id} 不在本轮工程中")
        if document_uuid:
            hits = [h for h in hits if h[0].uuid == document_uuid]
            if not hits:
                raise ReportError(f"{field}.object_ids 中的 {object_id} 与 document_uuid 不符")
        if ref:
            matched = [
                h for h in hits
                if h[2] == ref or object_id in candidate_ids
                or (net and h[2] is None and h[3] == net)
            ]
            if not matched:
                raise ReportError(
                    f"{field}.object_ids 中的 {object_id} 不属于位号 {ref}"
                    + (f" 或网络 {net}" if net else ""))
            hits = matched
        elif net:
            matched = []
            for h in hits:
                if h[3] == net:
                    matched.append(h)
                elif h[3] is None and h[0].components.get(object_id) is not None:
                    comp_obj = h[0].components[object_id]
                    if net in comp_obj.pins.values() or net in {
                            p.get("net") for p in comp_obj.pads.values()}:
                        matched.append(h)
            if not matched:
                raise ReportError(f"{field}.object_ids 中的 {object_id} 不属于网络 {net}")
            hits = matched
        boards |= {_board_key(h[0]) for h in hits}

    if len(boards) > 1:
        raise ReportError(
            f"{field} 的 ref/net/object_ids 来自不同板 {sorted(map(str, boards))}，"
            "禁止跨板定位；请补充 document_uuid 或 object_ids 以消除歧义。")


def validate(report, evidence_ids, ir=None, evidence_kinds=None, verified_evidence_ids=None):
    """Return ``(cleaned, warnings)`` or raise :class:`ReportError`."""
    if not isinstance(report, dict):
        raise ReportError("报告必须是 JSON 对象")
    warnings = []
    kinds = evidence_kinds or {}
    summary = _text(report.get("summary"), "summary")
    conclusion = report.get("conclusion_status")
    if conclusion not in CONCLUSIONS:
        raise ReportError(f"conclusion_status 必须属于 {CONCLUSIONS}")

    hypotheses = report.get("hypotheses")
    if not isinstance(hypotheses, list):
        raise ReportError("hypotheses 必须是数组")
    if len(hypotheses) > MAX_HYPOTHESES:
        raise ReportError(f"hypotheses 最多 {MAX_HYPOTHESES} 项，收到 {len(hypotheses)} 项")
    cleaned_h = []
    for index, item in enumerate(hypotheses):
        field = f"hypotheses[{index}]"
        if not isinstance(item, dict):
            raise ReportError(f"{field} 必须是对象")
        category = item.get("category")
        if category not in CATEGORIES:
            raise ReportError(f"{field}.category 必须属于 {CATEGORIES}")
        status = item.get("status")
        if status not in STATUSES:
            raise ReportError(f"{field}.status 必须属于 {STATUSES}")
        confidence = item.get("confidence")
        if confidence not in CONFIDENCES:
            raise ReportError(f"{field}.confidence 必须属于 {CONFIDENCES}")
        evidence = _evidence_list(item.get("evidence"), f"{field}.evidence", evidence_ids)
        if status == "confirmed":
            measured = []
            for e in evidence:
                if e == "E0":
                    continue
                k = kinds.get(e, "text")
                if k in ("measured", "retest", "csv"):
                    if verified_evidence_ids is None or e in verified_evidence_ids:
                        measured.append(e)
            if not measured:
                status = "hypothesis"
                warnings.append(
                    f"{field} 标为 confirmed 但没有引用任何已完成校验的实测/对照/复测证据"
                    "（只引用了描述、静态设计文件、未校验备注或未计算/缺单位的波形），已自动降级为 hypothesis。")
        cleaned_h.append({
            "category": category, "status": status, "confidence": confidence,
            "location": _location(item.get("location"), f"{field}.location", ir),
            "observation": _text(item.get("observation"), f"{field}.observation"),
            "evidence": evidence,
            "counter_evidence": _text(item.get("counter_evidence") or "无",
                                       f"{field}.counter_evidence"),
            "repair": _text(item.get("repair"), f"{field}.repair"),
            "revision": _text(item.get("revision"), f"{field}.revision"),
            "verify": _text(item.get("verify"), f"{field}.verify"),
        })

    checks = report.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ReportError("checks 必须是 1 至 4 条的非空数组")
    if len(checks) > MAX_CHECKS:
        raise ReportError(f"checks 最多 {MAX_CHECKS} 条，收到 {len(checks)} 条")
    cleaned_c = []
    for index, item in enumerate(checks):
        field = f"checks[{index}]"
        if not isinstance(item, dict):
            raise ReportError(f"{field} 必须是对象")
        cleaned_c.append({
            "id": _text(item.get("id") or f"check_{index + 1}", f"{field}.id"),
            "instruction": _text(item.get("instruction"), f"{field}.instruction"),
            "expected_if_true": _text(item.get("expected_if_true"),
                                      f"{field}.expected_if_true"),
            "expected_if_false": _text(item.get("expected_if_false"),
                                       f"{field}.expected_if_false"),
            "evidence": _evidence_list(item.get("evidence") or ["E0"],
                                       f"{field}.evidence", evidence_ids),
        })

    notes = report.get("out_of_scope_notes", [])
    if not isinstance(notes, list) or not all(isinstance(n, str) for n in notes):
        raise ReportError("out_of_scope_notes 必须是字符串数组")

    trace = report.get("model_trace")
    if not isinstance(trace, dict):
        raise ReportError("model_trace 必须是对象")

    # The top-level status is derived, never trusted: without a confirmed
    # candidate the round cannot claim a confirmed conclusion.
    if conclusion == "confirmed" and not any(h["status"] == "confirmed"
                                             for h in cleaned_h):
        conclusion = "hypothesis"
        if not summary.startswith("【待验证】"):
            summary = "【待验证】" + summary
        warnings.append("没有任何候选通过 confirmed 校验，顶层 conclusion_status "
                        "已同步降级为 hypothesis。")

    cleaned = {
        "summary": summary, "conclusion_status": conclusion,
        "hypotheses": cleaned_h, "checks": cleaned_c,
        "out_of_scope_notes": [n.strip() for n in notes if n.strip()],
        "model_trace": trace,
    }
    return cleaned, warnings


STATUS_LABELS = {"confirmed": "已验证结论", "hypothesis": "待验证假设",
                 "ruled_out": "已排除", "out_of_scope": "超出范围"}


def markdown(report, evidence_cards=None, warnings=None):
    """Render a validated report as a Markdown engineering report."""
    trace = report.get("model_trace") or {}
    lines = ["# 首板故障联合诊断报告", "",
             f"结论状态：**{STATUS_LABELS.get(report['conclusion_status'], report['conclusion_status'])}**",
             "", report["summary"], ""]
    lines += [f"- 后端：{trace.get('provider', 'unknown')} / {trace.get('model', 'unknown')}"
              f"（{trace.get('mode', 'unknown')}）"]
    if trace.get("tool_calls"):
        lines.append("- 工具调用轨迹：")
        for step in trace["tool_calls"]:
            lines.append(f"  - {step.get('step')} · {step.get('tool')} · "
                         f"{step.get('summary', '')}")
    lines.append("")
    if report["hypotheses"]:
        lines += ["## 候选原因", ""]
        for item in report["hypotheses"]:
            location = item["location"]
            lines.append(f"### {item['category']} · {location['label']} "
                         f"（{STATUS_LABELS.get(item['status'], item['status'])}，"
                         f"置信度 {item['confidence']}）")
            lines += ["", f"- 观察：{item['observation']}",
                      f"- 证据：{'、'.join(item['evidence'])}",
                      f"- 反证：{item['counter_evidence']}",
                      f"- 本板处理：{item['repair']}",
                      f"- 下版对策：{item['revision']}",
                      f"- 复测验收：{item['verify']}", ""]
    lines += ["## 下一步检查", ""]
    for check in report["checks"]:
        lines += [f"### {check['id']}", "", f"- 操作：{check['instruction']}",
                  f"- 若成立：{check['expected_if_true']}",
                  f"- 若不成立：{check['expected_if_false']}",
                  f"- 证据：{'、'.join(check['evidence'])}", ""]
    if report["out_of_scope_notes"]:
        lines += ["## 超出当前材料可确认范围", ""]
        lines += [f"- {note}" for note in report["out_of_scope_notes"]] + [""]
    if evidence_cards:
        lines += ["## 证据索引", ""]
        for card in evidence_cards:
            suffix = f" · SHA-256 {card['sha256']}" if card.get("sha256") else ""
            lines.append(f"- {card['id']} · {card['name']}{suffix}")
        lines.append("")
    if warnings:
        lines += ["## 读取范围与告警", ""] + [f"- {w}" for w in warnings] + [""]
    return "\n".join(lines).rstrip() + "\n"
