"""Hard validation of the model-produced diagnosis report.

The model may *propose*; this module decides what is allowed to reach the user.
Anything that fails here never becomes a report — the orchestrator retries once
and then falls back to the deterministic evidence it already extracted.
"""
from __future__ import annotations

import json
import re

from .runtime import redact_sensitive_text

from .insights import format_readings
from .verification import measurement_conflict

CATEGORIES = (
    "漏件", "虚焊", "设计缺陷", "引脚配置",
    "固件配置", "驱动与协议", "运行逻辑", "其他",
)
STATUSES = ("confirmed", "hypothesis", "ruled_out")
CONFIDENCES = ("high", "medium", "low")
CONCLUSIONS = ("confirmed", "hypothesis", "out_of_scope")
MAX_HYPOTHESES = 4
MAX_CHECKS = 4
# Evidence that can support a confirmed conclusion: only electrical
# measurements, controlled comparisons or retest captures — never E0, static
# design files, PDFs, firmware text, runtime logs, or photos alone.
MEASURED_KINDS = ("csv", "measured", "retest")

_DOMAIN_PATTERNS = {
    "uart": re.compile(
        r"(?:uart|usart|lpuart|串口|波特率|baud|位宽|8n1|rx_hex|收发速率|\btx\b|\brx\b|_tx\b|_rx\b)",
        re.I,
    ),
    "i2c": re.compile(
        r"(?:i2c|i²c|iic|scl|sda|nack|ack|上拉|上升时间|死锁|时钟延展|地址左移|地址移位)",
        re.I,
    ),
    "clock_tree": re.compile(
        r"(?:时钟树|sysclk|hse_value|hse|hsi|pll|分频|倍频|\brcc\b|晶振频率)",
        re.I,
    ),
    "spi": re.compile(
        r"(?:\bspi\d*\b|mosi|miso|sclk|cpol|cpha|片选|\bcs\d*\b)",
        re.I,
    ),
    "can": re.compile(
        r"(?:\b(?:fd)?can\d*\b|canh|canl|bus[_\s-]?off|终端电阻|差分显性)",
        re.I,
    ),
    "rs485": re.compile(
        r"(?:rs485|485|方向脚|de_?pin|提前拉低|半双工)",
        re.I,
    ),
    "usb": re.compile(
        r"(?:\busb\d*\b|vbus|d\+|d-|枚举|48\s*mhz|上拉\s*1\.5)",
        re.I,
    ),
    "dma": re.compile(
        r"(?:\bdma\d*\b|直接内存|传输计数|ccmram|d-?cache)",
        re.I,
    ),
    "software_runtime": re.compile(
        r"(?:hardfault|memmanage|busfault|usagefault|看门狗|iwdg|wwdg|watchdog|nvic|中断|rtos|freertos|栈溢出|优先级反转|死锁|状态机|vtor|bootloader|flash|eeprom|panic|backtrace)",
        re.I,
    ),
    "power_elec": re.compile(
        r"(?:短路|低阻|阻值|开路|通断|虚焊|连锡|纹波|峰峰值|vpp|电压|电流|供电|电源|使能|\ben\b|vin|vout|vcc|vdd|3v3|5v|电平|跌落|压降|去耦|过流|限流|电阻|电容|漏件)",
        re.I,
    ),
}
_GENERIC_TARGET_TOKENS = {"ch1", "ch2", "ch3", "ch4", "x", "y", "data", "value", "out", "in", "signal"}


def _hypothesis_domains(location: dict, observation: str) -> set[str]:
    text = " ".join(str(x) for x in (
        location.get("label", ""), location.get("net", ""),
        location.get("ref", ""), observation or "",
    ) if x)
    return {dom for dom, pat in _DOMAIN_PATTERNS.items() if pat.search(text)}


_SOFTWARE_ROOT_CAUSE_CATEGORIES = ("固件配置", "驱动与协议", "运行逻辑")
_LOCATABLE_SOFTWARE_KINDS = ("firmware", "runtime_log", "runtime_trace", "crash_dump", "register_snapshot")
# Catch software/firmware root-cause claims even if an LLM labels category="其他" and omits rule_id/software
_SOFTWARE_ROOT_CAUSE_TEXT_RE = re.compile(
    r"(?:PLL\s*分频|时钟树|时钟配置|位时序配置|过滤器(?:未启用|禁用)|回环模式|驱动释放|DE\s*提前拉低|"
    r"CS\s*提前拉高|固件配置|代码配置|中断优先级|栈溢出|VTOR|向量表|软件看门狗|漏加\s*volatile|"
    r"地址左移|波特率配置错误|未调用\s*[A-Za-z0-9_]*Init|FromISR|HAL_Delay\s*死锁|CCMRAM|DTCM)",
    re.I,
)


def _evidence_domains(meta: dict) -> set[str]:
    domains: set[str] = set()
    kind = meta.get("kind")
    if kind == "csv":
        for task in meta.get("tasks") or ():
            if task == "uart":
                domains.add("uart")
            elif task == "i2c":
                domains.add("i2c")
            elif task == "spi":
                domains.add("spi")
            elif task == "can":
                domains.add("can")
            elif task == "rs485":
                domains.add("rs485")
            elif task == "usb":
                domains.add("usb")
            elif task == "pwm":
                domains.add("clock_tree")
            elif task == "reset":
                # Reset/rail waveform directly measures physical power/reset behavior, never arbitrary software crashes
                domains.add("power_elec")
            elif task in ("dc", "ripple"):
                domains.add("power_elec")
    elif kind in ("measured", "retest"):
        metric = meta.get("metric")
        if metric == "uart_rx":
            domains.add("uart")
        elif metric in ("resistance", "continuity", "voltage", "current"):
            domains.add("power_elec")
        # Note: sw_retest alone never unlocks domain-level confirmation without backend eligible_confirmations!
    return domains


def _evidence_targets(meta: dict) -> list[str]:
    raw_items = [meta.get("point")] + list(meta.get("channels") or ())
    out = []
    for item in raw_items:
        tok = str(item or "").strip()
        if len(tok) >= 2 and tok.lower() not in _GENERIC_TARGET_TOKENS:
            out.append(tok)
    return out


def _evidence_supports_hypothesis(location: dict, observation: str,
                                  measured_ids: list[str],
                                  evidence_context: dict | None,
                                  *, category: str = "",
                                  rule_id: str | None = None,
                                  fact_ids: list[str] | None = None,
                                  all_evidence: list[str] | None = None) -> tuple[bool, str | None]:
    if evidence_context is None:
        return True, None
    hyp_text = " ".join(str(x) for x in (
        location.get("label", ""), location.get("net", ""),
        location.get("ref", ""), observation or "",
    ) if x)
    sw_locs = location.get("software") or []
    is_software_root_cause = (
        category in _SOFTWARE_ROOT_CAUSE_CATEGORIES
        or bool(sw_locs)
        or (bool(rule_id) and str(rule_id).startswith("FW_"))
        or bool(_SOFTWARE_ROOT_CAUSE_TEXT_RE.search(hyp_text))
    )

    # Backend-verified cross-check confirmation eligibility requires strict match on:
    # rule_id, category, evidence subset, target relevance, and fact_ids subset.
    meta_block = evidence_context.get("__meta__") if isinstance(evidence_context, dict) else None
    if isinstance(meta_block, dict) and rule_id:
        cited = set(all_evidence or measured_ids)
        for elig in meta_block.get("eligible_confirmations") or ():
            if elig.get("rule_id") != rule_id:
                continue
            if elig.get("category") and category and elig["category"] != category:
                continue
            elig_ev = set(elig.get("evidence_ids") or ())
            if not (elig_ev and elig_ev.issubset(cited)):
                continue
            if any(e not in measured_ids for e in elig_ev
                   if evidence_context.get(e, {}).get("kind") in MEASURED_KINDS):
                continue
            elig_target = str(elig.get("target") or "").strip()
            if elig_target:
                target_ok = (
                    bool(re.search(r"(?<![A-Za-z0-9_])" + re.escape(elig_target) + r"(?![A-Za-z0-9_])", hyp_text, re.I))
                    or any(str(s.get("peripheral") or "").upper() == elig_target.upper() for s in sw_locs)
                )
                if not target_ok:
                    continue
            elig_facts = set(elig.get("fact_ids") or ())
            if elig_facts != set(fact_ids or ()) or not elig_facts:
                continue
            return True, None

    # Software root-cause claims (固件配置/驱动与协议/运行逻辑 or software-located claims) MUST
    # pass a backend-verified controlled retest rule; single waveforms or unbound sw_retest never suffice.
    if is_software_root_cause:
        return False, "软件根因确认必须匹配后端已验证的受控单变量复测闭环规则（含有效 rule_id、目标与绑定波形哈希）"

    hyp_domains = _hypothesis_domains(location, observation)
    reason = measurement_conflict(location, observation, measured_ids, evidence_context, category)
    if reason:
        return False, reason
    saw_known_context = False
    for eid in measured_ids:
        meta = evidence_context.get(eid)
        if not isinstance(meta, dict):
            continue
        saw_known_context = True
        ev_domains = _evidence_domains(meta)
        ev_targets = _evidence_targets(meta)
        target_hit = any(
            re.search(r"(?<![A-Za-z0-9_])" + re.escape(tok) + r"(?![A-Za-z0-9_])", hyp_text, re.I)
            for tok in ev_targets
        )
        if hyp_domains:
            if hyp_domains & ev_domains:
                return True, None
            continue
        if target_hit:
            return True, None
    if not saw_known_context:
        return True, None
    if hyp_domains:
        dom_str = "、".join(sorted(hyp_domains))
        return False, f"所引用的已校验实测证据与该假设声称的故障域（{dom_str}）不匹配或缺少必要绑定条件"
    return False, "所引用的已校验实测证据未与该假设的测点或故障域建立明确对应关系"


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


def _software_locations(value, field, evidence_ids, evidence_context):
    if not isinstance(value, list) or len(value) > 8:
        raise ReportError(f"{field}.software 必须是最多 8 项的数组")
    cleaned = []
    for idx, entry in enumerate(value):
        sub = f"{field}.software[{idx}]"
        if not isinstance(entry, dict):
            raise ReportError(f"{sub} 必须是对象")
        eid = _text(entry.get("evidence_id"), f"{sub}.evidence_id")
        if evidence_ids is not None and eid not in evidence_ids:
            raise ReportError(f"{sub}.evidence_id 引用了本轮不存在的证据 {eid}")
        line_start = entry.get("line_start")
        if isinstance(line_start, bool) or not isinstance(line_start, int) or line_start < 1:
            raise ReportError(f"{sub}.line_start 必须是正整数")
        line_end = entry.get("line_end", line_start)
        if isinstance(line_end, bool) or not isinstance(line_end, int) or line_end < line_start:
            raise ReportError(f"{sub}.line_end 必须是大于等于 line_start 的整数")
        ctx_meta = (evidence_context or {}).get(eid) if isinstance(evidence_context, dict) else None
        if isinstance(ctx_meta, dict):
            ev_kind = ctx_meta.get("kind")
            if ev_kind not in _LOCATABLE_SOFTWARE_KINDS:
                raise ReportError(
                    f"{sub}.evidence_id {eid}（类型 {ev_kind}）不支持源码/日志行号定位"
                )
            if not ctx_meta.get("line_count"):
                raise ReportError(f"{sub} 无法核验证据 {eid} 的真实行数")
            max_ln = int(ctx_meta["line_count"])
            if line_start > max_ln or line_end > max_ln:
                raise ReportError(
                    f"{sub} 行号 {line_start}–{line_end} 超出证据 {eid} 实际行数（{max_ln}）"
                )
            if entry.get("file") not in (None, "") and ctx_meta.get("name"):
                declared_f = str(entry["file"]).strip().replace("\\", "/")
                actual_f = str(ctx_meta["name"]).strip().replace("\\", "/")
                if declared_f != actual_f and declared_f != actual_f.rsplit("/", 1)[-1]:
                    raise ReportError(
                        f"{sub}.file {declared_f} 与证据 {eid} 真实文件名 {actual_f} 不符"
                    )
            if entry.get("function") not in (None, "") and ctx_meta.get("functions") is not None:
                decl_fn = str(entry["function"]).strip()
                if decl_fn not in ctx_meta["functions"]:
                    raise ReportError(
                        f"{sub}.function {decl_fn} 未在证据 {eid} 解析出的函数列表中找到"
                    )
        out_entry = {"evidence_id": eid, "line_start": line_start, "line_end": line_end}
        for key in ("file", "function", "peripheral", "field"):
            if entry.get(key) not in (None, ""):
                out_entry[key] = str(entry[key]).strip()[:120]
        if "file" not in out_entry and isinstance(ctx_meta, dict) and ctx_meta.get("name"):
            out_entry["file"] = ctx_meta["name"]
        cleaned.append(out_entry)
    return cleaned


def _location(value, field, ir, evidence_ids=None, evidence_context=None):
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
    if value.get("software") is not None:
        out["software"] = _software_locations(
            value["software"], field, evidence_ids, evidence_context
        )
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
        refs = [r.strip() for r in re.split(r"[,，、/\s]+", ref) if r.strip()]
        if 1 < len(refs) <= 12 and all(ir.find(r) for r in refs):
            raise ReportError(f"{field}.ref 仅允许一个位号。{ref} 分别存在，请选一个主位号，其他写入 label")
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


def validate(report, evidence_ids, ir=None, evidence_kinds=None,
             verified_evidence_ids=None, evidence_context=None):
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
        location = _location(item.get("location"), f"{field}.location", ir,
                             evidence_ids=evidence_ids, evidence_context=evidence_context)
        observation = _text(item.get("observation"), f"{field}.observation")
        rule_id = str(item.get("rule_id") or "").strip()[:80] or None
        fact_ids = None
        if item.get("fact_ids") is not None:
            if not isinstance(item["fact_ids"], list) or not all(isinstance(f, str) for f in item["fact_ids"]):
                raise ReportError(f"{field}.fact_ids 必须是字符串数组")
            fact_ids = [f.strip() for f in item["fact_ids"] if f.strip()][:16]
            if isinstance(evidence_context, dict):
                known_facts = set((evidence_context.get("__meta__") or {}).get("verified_fact_ids") or ())
                unknown_facts = [fid for fid in fact_ids if fid not in known_facts]
                if unknown_facts:
                    raise ReportError(f"{field}.fact_ids 包含未经后端工具产出的事实编号：{unknown_facts}")
                sources = (evidence_context.get("__meta__") or {}).get("fact_sources") or {}
                for fid in fact_ids:
                    if not set(sources.get(fid) or ()).issubset(evidence):
                        raise ReportError(f"{field} 未引用事实 {fid} 的全部来源证据")
        if any(loc.get("evidence_id") not in evidence for loc in location.get("software", ())):
            raise ReportError(f"{field} 软件定位的来源文件必须列入证据")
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
            else:
                supported, reason = _evidence_supports_hypothesis(
                    location, observation, measured, evidence_context,
                    category=category, rule_id=rule_id, fact_ids=fact_ids, all_evidence=evidence,
                )
                if not supported:
                    status = "hypothesis"
                    warnings.append(
                        f"{field} 标为 confirmed 但{reason}，已自动降级为 hypothesis。"
                    )
        cleaned_item = {
            "category": category, "status": status, "confidence": confidence,
            "location": location,
            "observation": observation,
            "evidence": evidence,
            "counter_evidence": _text(item.get("counter_evidence") or "无",
                                       f"{field}.counter_evidence"),
            "repair": _text(item.get("repair"), f"{field}.repair"),
            "revision": _text(item.get("revision"), f"{field}.revision"),
            "verify": _text(item.get("verify"), f"{field}.verify"),
        }
        if rule_id:
            cleaned_item["rule_id"] = rule_id
        if fact_ids:
            cleaned_item["fact_ids"] = fact_ids
        cleaned_h.append(cleaned_item)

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
        summary = "【待验证】当前证据不足以确认根因，请按下方步骤复测。"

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


def _plain(value):
    """Render untrusted names and observations as text, never embedded HTML or images."""
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, str):
        s = " ".join(redact_sensitive_text(value)[0].splitlines())
        return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                .replace("[", "&#91;").replace("]", "&#93;").replace("`", "&#96;"))
    return value


def _label(report):
    view = report.get("diagnostic") or {}
    if view.get("controlled_retest"):
        return "模拟受控复测通过" if view.get("source") == "synthetic" else "受控复测通过"
    if view.get("observation_only"):
        return "读数已核对，根因待验证"
    return STATUS_LABELS.get(report["conclusion_status"], report["conclusion_status"])


def session_markdown(state):
    """Rebuild the history from saved reports. E-numbers are local to a round."""
    rounds = [item for item in state.get("rounds", ()) if item.get("report")]
    if not rounds:
        raise ValueError("当前会话没有已完成的诊断轮次")
    lines = ["# 首板故障诊断历程", ""]
    if state.get("source") == "synthetic":
        lines.extend(["> 模拟数据，仅供流程演示，不代表实板验收结果。", ""])
    lines += [f"共 {len(rounds)} 轮。按时间先后排列，以最后一轮的有效证据为准。",
              "证据编号仅在对应轮次内有效。跨轮次可通过文件 SHA-256 和测量编号核对来源。",
              "", "## 结论演变", ""]
    for item in rounds:
        report = item["report"]
        title = (report.get("diagnostic") or {}).get("title") or report["summary"]
        lines.append(f"- 第 {item['round']} 轮 · {_label(report)} · {_plain(title)}")
    for item in rounds:
        lines += ["", "---", "", f"## 第 {item['round']} 轮", ""]
        if item.get("description"):
            lines += ["**本轮记录**　" + _plain(item["description"]), ""]
        body = markdown(item["report"], item.get("evidence"), item.get("warnings"))
        for line in body.splitlines()[2:]:
            lines.append("#" + line if line.startswith("##") else line)
    return "\n".join(lines).rstrip() + "\n"


def markdown(report, evidence_cards=None, warnings=None):
    """Render a validated report as a Markdown engineering report."""
    report = _plain(report)
    evidence_cards, warnings = _plain(evidence_cards), _plain(warnings)
    trace = report.get("model_trace") or {}
    view = report.get("diagnostic") or {}
    from . import asbuilt, inspection
    lines = ["# 首板故障联合诊断报告", ""]
    if view.get("source") == "synthetic":
        lines += ["> 模拟数据 · 仅用于复算诊断流程，不能作为实板验收记录。", ""]
    if view.get("title"):
        lines += ["## " + view["title"], ""]
    if view.get("board"):
        lines += [f"目标板号：{view['board']}", ""]
    label = _label(report)
    summary = report["summary"]
    if trace.get("mode") == "offline":
        summary = re.sub(r"^【[^】]+】", "", summary)
    lines += [f"结论状态：**{label}**", "", summary, ""]
    lines += asbuilt.markdown(view.get("as_built"))
    lines += inspection.describe(view.get("inspection"))
    change = view.get("changes")
    if change:
        lines += [f"### 相比第 {change['previous_round']} 轮", ""]
        for key, name in (("added", "新增"), ("removed", "移除"), ("settings_changed", "条件变化")):
            if change[key]:
                lines.append(f"- {name}：{'、'.join(change[key])}")
        if change["board_changed"]:
            lines.append("- 已切换目标板，前一轮结论不能直接沿用。")
        lines += [f"- 状态：{STATUS_LABELS.get(change['previous_status'], '待核对')} → {label}", ""]
    if view.get("crash_sites"):
        lines += ["### 崩溃地址定位", ""]
        for site in view["crash_sites"]:
            evidence = [site["runtime_id"], site["map_evidence_id"]]
            if site.get("source_id"):
                evidence.append(site["source_id"])
            matched = "构建编号匹配" if site.get("build_id_match") else "构建版本待核对"
            dest = (f"{site['source_file']}:{site['line']}" if site.get("line") else "仅定位到函数")
            lines.append(f"- {' / '.join(evidence)} · {site['role']} {site['address']} → "
                         f"{site['symbol']}{site['offset_hex']} · {dest} · {matched}")
        lines += ["", "地址来自异常现场。行号取自编译映像的调试行表，返回地址不等同于触发异常的指令。", ""]
    if view.get("signals"):
        lines += ["### 波形读数", ""]
        for wave in view["signals"]:
            window = wave.get("selected_window")
            interval = f"{window[0]:g} ～ {window[1]:g} {wave['time_unit']} · " if window else ""
            lines.append(f"- {wave['id']} · {wave['name']} · {wave['task'].upper()} · "
                         f"{interval}{wave['samples']} 点 · {format_readings(wave['readings'])}")
        lines.append("")
    for timing in view.get("timelines", ()):
        lines += [f"### 复位时序 · {timing['wave_id']}", ""]
        if "log_id" in timing:
            lines.append(f"日志 {timing['log_id']} 平移 {timing['offset_ms']:+g} ms，"
                         f"允许延迟 {timing['max_delay_ms']:g} ms，匹配 {timing['matched']}/{timing['count']}。")
        lines += [timing["note"], ""]
        for event in timing["events"]:
            end = "窗口结束时未释放" if event["clipped_end"] else f"{event['end_ms']:g} ms 释放"
            details = [f"{event['start_ms']:g} ms 低电平", end]
            if "rail_min_V" in event:
                details.append(f"邻域最低 {event['rail_min_V']:g} V")
            if "dip_delta_ms" in event:
                details.append(f"首个低压采样相对复位 {event['dip_delta_ms']:+g} ms")
            if "boot_line" in event:
                details.append(f"启动日志 L{event['boot_line']}，对齐 {event['boot_ms']:g} ms，延迟 {event['delay_ms']:g} ms")
            elif timing.get("log_id"):
                details.append(event.get("reason", "未匹配"))
            lines.append("- " + " · ".join(details))
        lines.append("")
    if report["checks"]:
        lines += [f"**优先检查**　{report['checks'][0]['instruction']}", ""]
    lines += [f"- 后端：{trace.get('provider', 'unknown')} / {trace.get('model', 'unknown')}"
              f"（{trace.get('mode', 'unknown')}）"]
    lines.append("")
    if report["hypotheses"]:
        lines += ["## 候选原因", ""]
        for item in report["hypotheses"]:
            location = item["location"]
            lines.append(f"### {item['category']} · {location['label']} "
                         f"（{STATUS_LABELS.get(item['status'], item['status'])}，"
                         f"置信度 {item['confidence']}）")
            sw_locs = location.get("software") or []
            if item.get("rule_id"):
                lines.append(f"- 判读规则：{item['rule_id']} · {'、'.join(item.get('fact_ids') or [])}")
            if location.get("net"):
                lines.append(f"- PCB 网络：{location['net']}")
            if sw_locs:
                sw_parts = []
                for s in sw_locs:
                    ln = (f"L{s['line_start']}" if s.get("line_end", s["line_start"]) == s["line_start"]
                          else f"L{s['line_start']}–L{s['line_end']}")
                    extra = " · ".join(str(s[k]) for k in ("function", "peripheral", "field") if s.get(k))
                    fname = s.get("file") or s["evidence_id"]
                    sw_parts.append(f"{fname}:{ln}" + (f"（{extra}）" if extra else ""))
                lines += ["", f"- 软件定位：{'；'.join(sw_parts)}"]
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
    if view.get("facts"):
        lines += ["## 规则引用的事实", ""]
        for fact in view["facts"]:
            value = fact.get("value", "")
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False)
            lines.append(f"- {fact['fact_id']} · {'、'.join(fact.get('evidence_ids', []))} · "
                         f"{fact['type']} · {value} {fact.get('unit', '')}".rstrip())
        lines.append("")
    if trace.get("tool_calls"):
        lines += ["## 工具记录", ""]
        for number, step in enumerate(trace["tool_calls"], 1):
            source = "本机预检" if step.get("provider") == "offline" else "模型请求"
            if step.get("ok") is False:
                source += "（失败）"
            lines.append(f"- {number} · {source} · {step.get('tool')} · {step.get('summary', '')}")
        lines.append("")
    if evidence_cards:
        lines += ["## 证据索引", ""]
        for card in evidence_cards:
            suffix = f" · SHA-256 {card['sha256']}" if card.get("sha256") else ""
            mid = f" · {card['measurement_id']}" if card.get("measurement_id") else ""
            stale = " · 已失效" if card.get("stale") else ""
            lines.append(f"- {card['id']}{mid} · {card['name']}{stale}{suffix}")
        lines.append("")
    if warnings:
        lines += ["## 读取范围与告警", ""] + [f"- {w}" for w in warnings] + [""]
    return "\n".join(lines).rstrip() + "\n"
