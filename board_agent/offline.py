"""Deterministic offline fallback.

With no model and no network the agent still produces a complete, schema-valid
report: it runs the same seven tools, applies the same engineering rules and is
explicit about what stays unverified.  This is what keeps the CLI, ``/examples``
and the free-upload desk usable on a judge's machine without DSH.
"""
from __future__ import annotations

import json
import re

from .agent import ReviewCancelled
from .insights import RULE_TITLES, tool_summary
from .bench import bind_probe, ripple_comparison, supply_check
from .tools import ToolError, uart_instance_key, uart_instance_label

from .verification import BAUD_TOLERANCE, uart_retest_matches


def _distance_text(hint):
    """Decoupling hints carry a unit-suffixed distance key."""
    for key, value in hint.items():
        if key.startswith("distance_"):
            return f"{value} {key.split('_', 1)[1]}"
    return "未知"
POWER_NET = re.compile(r"^(?:VIN|VOUT|3V3|5V|VCC|VDD|1V8|1V2|EN|VBUS)$", re.I)
SHORT_SYMPTOM = re.compile(
    r"(?:短路|发烫|发热|烧毁|冒烟|过流|限流|拉死|烧焦|击穿|保险丝|"
    r"(?<![\d.])0(?:\.\d+)?\s*Ω(?!\s*(?:电阻|跳线|隔离|串联)))", re.I)
SILENT_FAIL_SYMPTOM = re.compile(
    r"(?:表面|外观|完好|正常|灯亮|不工作|无响应|没反应|不运行|跑不起来|连不上|下载失败|乱码|卡死|复位|没输出|无输出|启动不了|无法启动)",
    re.I,
)
SHODDY_SYMPTOM = re.compile(r"(?:烂板|纹波|噪声|不稳定|偶发|带载|重启|掉电|干扰|啸叫|布局|走线|去耦)", re.I)


def _board_evidence_ids(store, board_info, fallback_ids):
    sources = set(board_info.get("source_files") or ())
    if sources:
        matched = [item["id"] for item in store.items.values()
                   if item.get("kind") == "design" and item.get("name") in sources]
        if matched:
            return matched[:2]
    return fallback_ids[:1] or ["E0"]


def _detect_triage_profile(description, consistency, waveform_results, firmware_results, store):
    text = description or ""
    has_photos = any(i.get("kind") == "image" for i in store.items.values())
    if SHORT_SYMPTOM.search(text):
        return "坏板·短路/过流/硬件损毁排查"
    if SHODDY_SYMPTOM.search(text):
        return "烂板·设计裕量/纹波与稳定性排查"
    if SILENT_FAIL_SYMPTOM.search(text):
        return "隐蔽失效·表面完好但上电功能异常排查"
    if consistency:
        for b in consistency.get("per_board", ()):
            if b.get("net_mismatches") or b.get("unrouted_nets") or b.get("similar_nets") or b.get("functional_risks"):
                return "隐蔽失效·原理图/PCB/接口结构排查"
            if b.get("decoupling_far") or b.get("decoupling_missing") or b.get("narrow_power_traces"):
                return "烂板·电源去耦与走线几何排查"
    if has_photos:
        return "坏板·实物外观与装配排查"
    return "通用首板联合排查"


def offline_report(toolbox, description, *, ir=None, evidence_cards=None, on_step=None,
                   cancel_event=None):
    store = toolbox.store
    trace = []

    def check_cancelled():
        if cancel_event is not None and cancel_event.is_set():
            raise ReviewCancelled("本轮分析已取消")

    check_cancelled()

    def emit(tool, arguments, result, ok=True, error=None):
        summary = error or tool_summary(result)
        step = {"step": len(trace) + 1, "tool": tool, "arguments": arguments,
                "ok": ok, "error": error, "summary": summary,
                "provider": "offline", "model": "deterministic"}
        trace.append(step)
        if on_step:
            on_step(step)

    warnings = []
    # Keep (priority, hypothesis) so high-value root-cause clues aren't crowded out.
    scored_hypotheses = []
    checks = []
    notes = []
    true_design_ids = [i["id"] for i in store.items.values() if i.get("kind") == "design"]
    design_ids = list(true_design_ids)
    if not design_ids:
        design_ids = [i["id"] for i in store.items.values() if i.get("kind") != "text"]

    def add_hyp(priority, item):
        scored_hypotheses.append((priority, len(scored_hypotheses), item))

    # 1. design consistency -------------------------------------------------- #
    consistency = None
    if ir is not None:
        try:
            consistency = toolbox.check_design_consistency()
            emit("check_design_consistency", {}, consistency)
        except ToolError as exc:
            emit("check_design_consistency", {}, {}, ok=False, error=str(exc))
            warnings.append(f"工程一致性核对未完成：{exc}")
        for warning in ir.warnings:
            warnings.append(warning)

        # Symptom-driven targeted lookup: inspect refs/nets explicitly mentioned in description.
        if description:
            mentioned_refs = []
            seen_refs = set()
            all_refs = {c.ref for c in ir.components() if c.ref}
            for token in re.findall(r"\b([A-Za-z]{1,4}\d{1,4})\b", description):
                up = token.upper()
                if up in all_refs and up not in seen_refs:
                    seen_refs.add(up)
                    mentioned_refs.append(up)
            for ref in mentioned_refs[:2]:
                try:
                    res = toolbox.query_components(designator=ref)
                    emit("query_components", {"designator": ref}, res)
                except ToolError as exc:
                    emit("query_components", {"designator": ref}, {}, ok=False, error=str(exc))
            if not ir.cross_board():
                all_nets = sorted({n for d in ir.documents for n in d.net_names() if n})
                for net_n in all_nets:
                    if len(net_n) < 2:
                        continue
                    if re.search(r"(?<![A-Za-z0-9_])" + re.escape(net_n) + r"(?![A-Za-z0-9_])",
                                 description, re.I):
                        try:
                            res = toolbox.trace_net_topology(net_n)
                            emit("trace_net_topology", {"net_name": net_n}, res)
                        except ToolError as exc:
                            emit("trace_net_topology", {"net_name": net_n}, {}, ok=False, error=str(exc))
                        break

    if consistency:
        for board in consistency["per_board"]:
            label = board["board"] or "未命名板"
            b_ev = _board_evidence_ids(store, board, design_ids)
            if board["net_mismatches"]:
                first = board["net_mismatches"][0]
                add_hyp(10, {
                    "category": "设计缺陷", "status": "hypothesis", "confidence": "medium",
                    "location": {"label": f"{label} · {first['ref']}-{first['pin']}",
                                 "ref": first["ref"], "pin": first["pin"],
                                 "document_uuid": first.get("document_uuid")},
                    "observation": (f"原理图标称 {first['ref']}-{first['pin']} 在网络 "
                                    f"{first['schematic_net']}，而同板 PCB 焊盘在网络 "
                                    f"{first['pcb_net']}，共 {len(board['net_mismatches'])} 处不一致。"),
                    "evidence": b_ev,
                    "counter_evidence": "未排除网表导出时点不同或改版未同步的可能。",
                    "repair": "核对两份文档的版本与导出时间，再断电在板上实测该引脚实际连通网络。",
                    "revision": "统一原理图与 PCB 的网络命名，改版后重新导出核对。",
                    "verify": (f"断电分别测 {first['ref']}-{first['pin']} 到 {first['pcb_net']} "
                               f"与 {first['schematic_net']} 已知端点的通断，确认实际连接。"),
                })
                checks.append({
                    "id": f"check_net_{label}", "evidence": b_ev,
                    "instruction": (f"断电在 {label} 上分别测量 {first['ref']}-{first['pin']} "
                                    f"到 {first['pcb_net']} 和 {first['schematic_net']} 已知端点的通断。"),
                    "expected_if_true": f"仅与 PCB 网络 {first['pcb_net']} 导通，证实网表未同步或布线接错。",
                    "expected_if_false": f"与原理图网络 {first['schematic_net']} 导通，则需核对导出的 PCB 版本。",
                })
            if board.get("unrouted_nets"):
                first = board["unrouted_nets"][0]
                add_hyp(12, {
                    "category": "设计缺陷", "status": "hypothesis", "confidence": "medium",
                    "location": {"label": f"{label} · {first['net']}（疑似漏布线）",
                                 "net": first["net"],
                                 "document_uuid": first.get("document_uuid")},
                    "observation": (f"网络 {first['net']} 在 PCB 上有 {first['pad_count']} 个焊盘"
                                    f"（{'、'.join(first['pads'][:4])}），但未检出任何走线或铺铜，"
                                    f"共 {len(board['unrouted_nets'])} 个疑似未布通网络。"),
                    "evidence": b_ev,
                    "counter_evidence": "可能通过外部跳线、排针或未导出的内电层连通，需实物导通核实。",
                    "repair": "在嘉立创 EDA 中核对飞线；若实物确未连铜，评估飞线补连后复测功能。",
                    "revision": "补齐该网络 PCB 布线并在制板前跑通完整 DRC / 未布通检查。",
                    "verify": f"断电用万用表通断档测 {first['pads'][0]} 与 {first['pads'][1]} 是否低阻导通。",
                })
                checks.append({
                    "id": f"check_unrouted_{first['net']}", "evidence": b_ev,
                    "instruction": f"断电测量 {label} 上 {first['net']} 两个焊盘（{first['pads'][0]} 与 {first['pads'][1]}）间的通断。",
                    "expected_if_true": "高阻读数支持两点间开路，仍需核对表笔接触和实际铜连接。",
                    "expected_if_false": "两焊盘实际导通，排查其他内层/铺铜记录或转向下一候选。",
                })
            if board.get("similar_nets"):
                pair = board["similar_nets"][0]
                add_hyp(14, {
                    "category": "设计缺陷", "status": "hypothesis", "confidence": "low",
                    "location": {"label": f"{label} · {pair['net_a']} / {pair['net_b']}",
                                 "net": pair["net_a"]},
                    "observation": (f"同板存在高度相似网名 {pair['net_a']} 与 {pair['net_b']}："
                                    f"{pair['reason']}（共 {len(board['similar_nets'])} 组疑点）。"),
                    "evidence": b_ev,
                    "counter_evidence": "也可能是有意区分的两个独立网络（如模拟/数字或不同供电域）。",
                    "repair": "对照原理图和接口定义确认两网的用途，核对网表与实物连通关系。",
                    "revision": "统一全图网标命名并在原理图 ERC 中开启单引脚网络检查。",
                    "verify": f"断电测 {pair['net_a']} 与 {pair['net_b']} 是否连通，并核对上电后功能是否恢复。",
                })
            if board.get("functional_risks"):
                risk = board["functional_risks"][0]
                add_hyp(16, {
                    "category": "设计缺陷", "status": "hypothesis", "confidence": "low",
                    "location": {"label": f"{label} · {risk['net']}", "net": risk["net"]},
                    "observation": risk["note"],
                    "evidence": b_ev,
                    "counter_evidence": "若依赖芯片内部上下拉或外部连接模块提供偏置，则未必构成故障。",
                    "repair": "核对芯片手册对该引脚的外部偏置要求，必要时临时补焊上拉/下拉电阻验证。",
                    "revision": "在原理图中为开漏总线与使能/复位/启动脚补齐确定的上下拉偏置。",
                    "verify": f"上电测量 {risk['net']} 静态电平与通信/启动波形，确认电平满足逻辑阈值。",
                })
            if board.get("critical_dnp"):
                item = board["critical_dnp"][0]
                add_hyp(18, {
                    "category": "漏件", "status": "hypothesis", "confidence": "low",
                    "location": {"label": f"{label} · {item['ref']}（关键路径 DNP）",
                                 "ref": item["ref"],
                                 "document_uuid": item.get("document_uuid")},
                    "observation": (f"器件 {item['ref']} 位于关键网络 {'、'.join(item['nets'])} 上，"
                                    f"但被标记为 DNP 或不入 BOM（共 {len(board['critical_dnp'])} 处）。"),
                    "evidence": b_ev,
                    "counter_evidence": "可能是预留配置电阻或分版本贴装项，需核对实物贴片状态。",
                    "repair": f"目检实物板上 {item['ref']} 焊盘是否空贴，并确认本板配置是否需要补焊。",
                    "revision": "按量产/调试版本区分 BOM 变体，避免关键路径器件误标 DNP。",
                    "verify": f"核实 {item['ref']} 贴装状态后重测其所在网络电平与整板功能。",
                })
            if board["single_pin_nets"]:
                net = board["single_pin_nets"][0]
                if len({c.board for c, _, _ in ir.pins_on(net)}) > 1:
                    notes.append(f"网络 {net} 在多块板上都只有一个焊盘，"
                                 "无法归属到单一板，暂不列为候选。")
                    net = None
                if net:
                    add_hyp(28, {
                        "category": "设计缺陷", "status": "hypothesis", "confidence": "low",
                        "location": {"label": f"{label} · {net}", "net": net},
                        "observation": f"网络 {net} 在 PCB 上只有一个焊盘，可能悬空或漏连。",
                        "evidence": b_ev,
                        "counter_evidence": "也可能是测试点或预留网络，摘要缺失不代表对象不存在。",
                        "repair": "用 query_components 与 trace_net_topology 复核后再决定是否补线。",
                        "revision": "若确为悬空，下版补齐连接或删除该网络。",
                        "verify": "实测该焊盘对参考地的通断与电平，记录两次重复结果。",
                    })
            if board["decoupling_far"]:
                hint = board["decoupling_far"][0]
                add_hyp(30, {
                    "category": "设计缺陷", "status": "hypothesis", "confidence": "low",
                    "location": {"label": f"{label} · {hint['ic']}-{hint['ic_pin']}",
                                 "ref": hint["ic"], "pin": hint["ic_pin"],
                                 "net": hint["net"],
                                 "document_uuid": hint.get("document_uuid")},
                    "observation": (f"{hint['ic']}-{hint['ic_pin']}（{hint['net']}）到最近去耦电容 "
                                    f"{hint['nearest_cap'] or '无'} 的距离为 "
                                    f"{_distance_text(hint)}，超过几何提示值；这是几何线索而非寄生参数。"),
                    "evidence": b_ev,
                    "counter_evidence": "未取得叠层参数与回路面积，不能据此断定纹波或振荡根因。",
                    "repair": "先补测该电源节点的纹波与负载瞬态，再决定是否就近补焊去耦电容。",
                    "revision": "下版把去耦电容移到 IC 电源脚同层就近放置。",
                    "verify": "同条件下对比补焊前后的纹波峰峰值，重复两次以上。",
                })
            elif board.get("decoupling_missing"):
                hint = board["decoupling_missing"][0]
                add_hyp(32, {
                    "category": "设计缺陷", "status": "hypothesis", "confidence": "low",
                    "location": {"label": f"{label} · {hint['ic']}-{hint['ic_pin']}",
                                 "ref": hint["ic"], "pin": hint["ic_pin"],
                                 "net": hint["net"],
                                 "document_uuid": hint.get("document_uuid")},
                    "observation": (f"{hint['ic']}-{hint['ic_pin']} 所在供电网络 {hint['net']} "
                                    f"未检出未标 DNP 的同网接地去耦电容（共 {len(board['decoupling_missing'])} 处供电脚）。"),
                    "evidence": b_ev,
                    "counter_evidence": "电源脚可能通过磁珠/滤波后共用远端电容，需结合实测纹波判断。",
                    "repair": f"用示波器同条件测量 {hint['ic']}-{hint['ic_pin']} 处带载纹波，必要时就近补焊 100nF 电容。",
                    "revision": "为芯片各供电脚就近配置同层去耦电容与紧邻地过孔。",
                    "verify": "对比补焊前后满载纹波与上电稳定性。",
                })
            if board.get("narrow_power_traces"):
                narrow = board["narrow_power_traces"][0]
                w_key = next((k for k in narrow if k.startswith("min_width_")), None)
                w_txt = f"{narrow[w_key]} {w_key.split('_', 2)[-1]}" if w_key else "偏细"
                add_hyp(34, {
                    "category": "设计缺陷", "status": "hypothesis", "confidence": "low",
                    "location": {"label": f"{label} · {narrow['net']}（供电走线偏细）",
                                 "net": narrow["net"],
                                 "document_uuid": narrow.get("document_uuid")},
                    "observation": f"供电网络 {narrow['net']} 检出最窄走线 {w_txt}，带载时存在压降或温升隐患（几何线索）。",
                    "evidence": b_ev,
                    "counter_evidence": "若实际负载电流很小或该段为采样/反馈分支，则未必构成过载。",
                    "repair": "带载实测电源端与负载端压差及走线温升，确认是否存在明显 IR 压降。",
                    "revision": "按最大负载电流与铜厚加宽主供电走线或改用铺铜。",
                    "verify": "满载下测量远端供电电压与芯片端压降，需在允许范围内。",
                })
            if board["dnp"] or board["not_in_bom"]:
                listed = "、".join((board["dnp"] + board["not_in_bom"])[:8])
                notes.append(f"{label} 标记为 DNP 或不入 BOM 的器件：{listed}；"
                             "若现象指向这些位号，需先确认是否漏装。")
            if board["unresolved_pins"]:
                notes.append(f"{label} 有 {len(board['unresolved_pins'])} 个原理图引脚未能解析到网络，"
                             "相关结论需人工复核。")

    # Keep uncorrelated design hints in the board panel when there are more
    # specific fault observations. A panel full of DRC clues isn't a diagnosis.
    structural = list(scored_hypotheses)
    structural_checks = list(checks)
    scored_hypotheses.clear()
    checks.clear()

    # 2. waveforms ------------------------------------------------------------ #
    check_cancelled()
    waveform_results = {}
    for item in list(store.items.values()):
        if item.get("kind") != "csv":
            continue
        check_cancelled()
        try:
            spec = item.get("spec") or {}
            result = toolbox.analyze_waveform(
                item["id"],
                channel=spec.get("channel"),
                secondary_channel=spec.get("secondary_channel"),
                secondary_unit=spec.get("secondary_unit"),
                task=spec.get("task") or "auto",
            )
            waveform_results[item["id"]] = result
            emit("analyze_waveform", {"evidence_id": item["id"],
                                      **({"channel": spec["channel"]} if spec.get("channel") else {}),
                                      **({"secondary_channel": spec["secondary_channel"]} if spec.get("secondary_channel") else {}),
                                      **({"secondary_unit": spec["secondary_unit"]} if spec.get("secondary_unit") else {}),
                                      **({"window": spec["window"]} if spec.get("window") else {}),
                                      **({"task": spec["task"]} if spec.get("task") else {})},
                 result)
        except ToolError as exc:
            emit("analyze_waveform", {"evidence_id": item["id"]}, {}, ok=False,
                 error=str(exc))
            warnings.append(f"{item['id']} 波形未计算：{exc}")
            continue
        if result.get("missing_units"):
            warnings.append(f"{item['id']} 缺少单位声明：{result['warning']}")
        warnings.extend(f"{item['id']} {msg}" for msg in result.get("channel_warnings", ()))

    # 3. firmware ------------------------------------------------------------- #
    firmware_results = {}
    for item in list(store.items.values()):
        if item.get("kind") != "firmware":
            continue
        try:
            result = toolbox.parse_firmware_config(item["id"])
            firmware_results[item["id"]] = result
            warnings.extend(f"{item['id']} {note}" for note in result.get("header_notes", ()))
            emit("parse_firmware_config", {"evidence_id": item["id"]}, result)
        except ToolError as exc:
            emit("parse_firmware_config", {"evidence_id": item["id"]}, {},
                  ok=False, error=str(exc))
            continue
        for conflict in result["conflicts"]:
            add_hyp(8, {
                "category": "引脚配置", "status": "hypothesis", "confidence": "medium",
                "location": {"label": f"{conflict['pin']} · 复用冲突"},
                "observation": (f"固件把 {conflict['pin']} 配为 "
                                f"{conflict['firmware'].get('Signal') or conflict['firmware'].get('Mode')}，"
                                f"而工程中该引脚所在网络为 {'、'.join(conflict['board_nets'])}。"),
                "evidence": [item["id"]] + design_ids[:1],
                "counter_evidence": "网络命名可能与外设功能无关，需对照原理图确认。",
                "repair": "核对初始化代码与原理图网名，必要时改用其他复用引脚。",
                "revision": "在原理图上标注每个复用引脚的目标功能。",
                "verify": "按固件配置实测该引脚波形，与预期外设功能一致即通过。",
            })

    # 3.5. runtime logs / crash dumps / register snapshots / JSONL traces ----- #
    runtime_results = {}
    _txt_log_hint = re.compile(
        r"\b(?:SYSTEM\s+BOOT|CFSR|HFSR|HardFault|Guru\s+Meditation|HAL_ERROR|HAL_BUSY|HAL_TIMEOUT|IWDGRST|BORRST|RCC_CSR|Stack\s+overflow|Task\s+watchdog|configASSERT|VTOR|FLASH_SR|BUS_OFF|USBD_FAIL|HighWaterMark)\b",
        re.I,
    )
    for item in list(store.items.values()):
        k_item = item.get("kind")
        is_txt_runtime = (
            k_item == "text"
            and item.get("id") != "E0"
            and item.get("raw") is not None
            and bool(_txt_log_hint.search(str(item.get("detail") or "")))
        )
        if k_item not in ("runtime_log", "runtime_trace", "crash_dump", "register_snapshot") and not is_txt_runtime:
            continue
        check_cancelled()
        try:
            rt_res = toolbox.analyze_runtime(evidence_id=item["id"])
            runtime_results[item["id"]] = rt_res
            warnings.extend(rt_res.get("symbol_notes", ()))
            emit("analyze_runtime", {"evidence_id": item["id"]}, rt_res)
        except ToolError as exc:
            emit("analyze_runtime", {"evidence_id": item["id"]}, {},
                 ok=False, error=str(exc))

    # 3.6. deterministic hardware-software cross-check ------------------------ #
    cross_findings = []
    has_protocol_waves = any(
        (not r.get("missing_units")) and r.get("task") in ("spi", "reset", "can", "rs485", "usb")
        for r in waveform_results.values()
    )
    if firmware_results or runtime_results or has_protocol_waves:
        check_cancelled()
        try:
            cc = toolbox.cross_check_interface(peripheral="auto")
            emit("cross_check_interface", {"peripheral": "auto"}, cc)
            cross_findings = list(cc.get("findings") or ())
        except ToolError as exc:
            emit("cross_check_interface", {"peripheral": "auto"}, {},
                 ok=False, error=str(exc))

    explained_clock_rules = {f.get("rule_id") for f in cross_findings}
    _HW_PRIORITY_RULES = {
        "HW_BROWNOUT_POWER_DROP", "HW_CAN_POLARITY_SWAPPED",
        "HW_CAN_BUS_STUCK_DOMINANT", "HW_USB_DP_DM_SWAPPED", "HW_USB_VBUS_DROOP",
    }
    for cf_idx, cf in enumerate(cross_findings, 1):
        is_conf = cf.get("eligible_for_confirmation") is True
        rule_id = cf.get("rule_id") or ""
        prio = 1 if is_conf else (3 if rule_id in _HW_PRIORITY_RULES else 4)
        if rule_id == "FW_HARDFAULT_CONTEXT":
            prio = 6  # Context explains the symptom. A specific VTOR conflict is more actionable.
        loc_obj = {"label": f"{cf.get('target') or '软件接口'} · {RULE_TITLES.get(rule_id, rule_id)}"}
        if cf.get("software_locations"):
            loc_obj["software"] = list(cf["software_locations"])[:8]
        hyp_obj = {
            "category": cf.get("category") or "固件配置",
            "status": "confirmed" if is_conf else "hypothesis",
            "confidence": "high" if is_conf or cf.get("result") == "conflict" else "medium",
            "location": loc_obj,
            "observation": cf["observation"],
            "evidence": cf.get("evidence_ids") or ["E0"],
            "counter_evidence": "；".join(cf.get("alternatives") or ()) or "仍需结合板载实际烧录版本与受控复测核实。",
            "repair": cf["repair"],
            "revision": cf["revision"],
            "verify": cf["verify"],
        }
        if cf.get("rule_id"):
            hyp_obj["rule_id"] = cf["rule_id"]
        if cf.get("fact_ids"):
            hyp_obj["fact_ids"] = cf["fact_ids"]
        add_hyp(prio, hyp_obj)
        if is_conf:
            checks.append({
                "id": f"verify_{rule_id.lower()}_{cf_idx}",
                "evidence": hyp_obj["evidence"], "instruction": cf["verify"],
                "expected_if_true": "保留本次构建、原始波形和复测条件，记录适用范围。",
                "expected_if_false": "若故障复现，保留失败样本，重新核查单变量条件和其他候选。",
            })
        else:
            safe_tgt = re.sub(r"[^a-z0-9]+", "_", str(cf.get("target") or "sw").lower()).strip("_")[:24] or "sw"
            fact_tag = (cf.get("fact_ids") or [str(cf_idx)])[0].lower()
            checks.insert(0, {
                "id": f"check_{(cf.get('rule_id') or 'sw').lower()}_{safe_tgt}_{fact_tag}",
                "evidence": cf.get("evidence_ids") or ["E0"],
                "instruction": cf["repair"],
                "expected_if_true": cf["verify"],
                "expected_if_false": "复测未恢复则排查硬件供电、焊接或板上实际运行固件版本不一致。",
            })

    # Cross-check firmware baud rates against measured UART waveform!
    uarts = [(eid, r) for eid, r in waveform_results.items() if r.get("baud") and r.get("task") != "rs485"]
    has_c = any(fr.get("file", "").lower().endswith((".c", ".cpp", ".ino")) for fr in firmware_results.values())
    fw_bauds = [(fid, b["key"], b["baud"], uart_instance_key(b.get("instance") or b["key"]))
                for fid, fr in firmware_results.items()
                if not (has_c and fr.get("file", "").lower().endswith((".h", ".hpp")))
                for b in fr.get("baud", ()) if b.get("baud")]
    pin_to_uart_inst = {}
    for fr in firmware_results.values():
        for pin_name, rec in (fr.get("pins") or {}).items():
            fw_cfg = rec.get("firmware") or {}
            sig = " ".join(str(fw_cfg.get(k) or "") for k in ("Signal", "Alternate", "Mode", "GPIO_Label"))
            inst = uart_instance_key(sig)
            if inst:
                pin_to_uart_inst[pin_name.upper()] = inst

    def _infer_waveform_uart_inst(eid_w, wave_res):
        item_w = store.items.get(eid_w) or {}
        candidates = (wave_res.get("point"), wave_res.get("channel"), item_w.get("name"))
        for text in candidates:
            inst = uart_instance_key(text)
            if inst:
                return inst
        for text in candidates:
            for pin_tok in re.findall(r"(?<![A-Z0-9])(P[A-G]\d{1,2})(?![0-9])", str(text or "").upper()):
                if pin_tok in pin_to_uart_inst:
                    return pin_to_uart_inst[pin_tok]
        return None

    if uarts and "FW_CLOCK_TREE_SCALE_MISMATCH" not in explained_clock_rules:
        eid, result = uarts[-1]
        baud = result["baud"]
        wave_inst = _infer_waveform_uart_inst(eid, result)
        comparable_fw = []
        multi_uart_ambiguous = False
        if fw_bauds:
            if wave_inst is not None:
                same_inst = [entry for entry in fw_bauds if entry[3] == wave_inst]
                if same_inst:
                    comparable_fw = same_inst
                else:
                    generic_fw = [entry for entry in fw_bauds if entry[3] is None]
                    other_named = [entry for entry in fw_bauds if entry[3] is not None]
                    if generic_fw and not other_named:
                        comparable_fw = generic_fw
            else:
                distinct_named = {entry[3] for entry in fw_bauds if entry[3] is not None}
                distinct_rates = {entry[2] for entry in fw_bauds}
                if len(distinct_named) > 1 and len(distinct_rates) > 1:
                    multi_uart_ambiguous = True
                else:
                    comparable_fw = fw_bauds

        mismatch_fw = next(
            ((fid, key, fb) for fid, key, fb, _ in comparable_fw
             if abs(baud / fb - 1.0) > BAUD_TOLERANCE),
            None,
        )
        rx_settings = [item for item in store.items.values() if item.get("measurement_id")
                       and not item.get("stale") and item.get("detail", {}).get("metric") == "uart_config"
                       and uart_instance_key(item["detail"]["point"]) in (None, wave_inst)]
        receiver = rx_settings[-1] if rx_settings and len(uarts) == 1 else None
        if receiver and abs(baud / receiver["detail"]["receiver_baud"] - 1.0) > BAUD_TOLERANCE:
            rx_baud = receiver["detail"]["receiver_baud"]
            rx_ev = [eid, receiver["id"]]
            add_hyp(5, {
                "category": "引脚配置", "status": "hypothesis", "confidence": "high",
                "location": {"label": "UART · 收发速率不一致"},
                "observation": (f"{eid} 位宽 {result['bit_us']:.2f} µs，约 {baud:.0f} baud，"
                                f"接收端 {receiver['id']} 设置为 {rx_baud} baud，两者相差超过 5%。"),
                "evidence": rx_ev, "counter_evidence": "需确认记录来自同一接口、同一配置，尚未验证改动后的接收结果。",
                "repair": "固定测试帧、接线与发送端，核对帧格式，仅调整接收端速率。",
                "revision": "在固件与终端配置中统一通信速率和帧格式。",
                "verify": "绑定原始 TX 波形，记录修改后的波特率与连续接收到的十六进制字节。",
            })
            checks.append({
                "id": "check_receiver_retest", "evidence": rx_ev,
                "instruction": f"保持发送端不变，仅将接收端调至接近 {baud:.0f} baud 的速率，记录接收字节。",
                "expected_if_true": "连续收到预期测试帧，支持速率失配。",
                "expected_if_false": "仍乱码则核查数据位、校验、停止位和电平。",
            })
        elif mismatch_fw:
            fid, key, fb = mismatch_fw
            setting = next(b for b in firmware_results[fid]["baud"] if b["key"] == key and b["baud"] == fb)
            locations = [s for s in [setting.get("source"), *setting.get("definitions", ())] if s]
            baud_ids = list(dict.fromkeys([eid, fid, *(s["evidence_id"] for s in locations)]))
            add_hyp(5, {
                "category": "引脚配置", "status": "hypothesis", "confidence": "high",
                "location": {"label": f"{result.get('point') or result['channel']} · 固件与实测波特率失配",
                             "software": locations},
                "observation": (f"实测波形 {eid} 位宽 {result['bit_us']:.2f} µs（约 {baud:.0f} baud），"
                                f"但固件 {fid}（{key}）配置为 {fb} baud，偏差超过 5%。"),
                "evidence": baud_ids,
                "counter_evidence": "可能是系统时钟树（HSE/PLL）配置与实际晶振频率不符导致波特率偏移。",
                "repair": "核对固件时钟配置（HSE 晶振频率与 PLL 分频）及串口初始化波特率。",
                "revision": "把晶振频率宏与串口波特率常量与原理图同步并在启动自检中核验。",
                "verify": "修正时钟或波特率后重新抓取 TX 波形，位宽误差应控制在 5% 以内且连续正确接收。",
            })
            checks.insert(0, {
                "id": "check_fw_clock_baud", "evidence": baud_ids,
                "instruction": f"核对固件 {key}={fb} 对应的系统时钟源与晶振实测频率，并与 {baud:.0f} baud 比对。",
                "expected_if_true": "实际系统时钟与固件假定值成比例偏差，修正时钟树后波特率恢复一致。",
                "expected_if_false": "时钟正确则排查目标串口通道映射或固件未烧录到最新构建。",
            })
        elif multi_uart_ambiguous:
            inst_summary = "、".join(
                f"{uart_instance_label(key) or key}={fb}" for _, key, fb, _ in fw_bauds[:4]
            )
            fw_ev = list(dict.fromkeys([eid] + [fid for fid, _, _, _ in fw_bauds[:2]]))
            add_hyp(9, {
                "category": "引脚配置", "status": "hypothesis", "confidence": "low",
                "location": {"label": f"{result.get('point') or result['channel']} · 多串口实例未绑定"},
                "observation": (f"实测波形 {eid} 位宽 {result['bit_us']:.2f} µs（约 {baud:.0f} baud），"
                                f"固件包含多个不同波特率的串口配置（{inst_summary}），"
                                "当前波形未声明对应串口实例或引脚，禁止跨实例比对。"),
                "evidence": fw_ev,
                "counter_evidence": "明确测点所属串口实例后，其波特率可能与对应配置完全一致。",
                "repair": "为该波形声明测点引脚或外设实例（如 USART1_TX / PA9_TX）后重新比对。",
                "revision": "采集波形时同步记录测点网络名与对应外设实例编号。",
                "verify": "绑定具体串口实例后再核对实测波特率与该实例固件配置是否一致。",
            })
            checks.append({
                "id": "check_uart_instance_bind", "evidence": fw_ev,
                "instruction": f"明确 {eid} 探测的是哪一路串口（如 USART1 / USART2 对应引脚），并与该实例的固件配置及接收端波特率比对。",
                "expected_if_true": "绑定实例后该路实测波特率与固件配置偏差超过 5%。",
                "expected_if_false": "该实例固件与波形一致，转查接收端设置或接线。",
            })
        else:
            add_hyp(9, {
                "category": "引脚配置", "status": "hypothesis", "confidence": "medium",
                "location": {"label": f"{result.get('point') or result['channel']} · 发送波形"},
                "observation": (f"{eid} 的位宽 {result['bit_us']:.2f} µs，估算 {baud:.0f} baud"
                                f"（帧 {result.get('frame', '未知')}，"
                                f"帧前空闲 {result.get('idle_before_frame_us', 0):.1f} µs）。"),
                "evidence": [eid],
                "counter_evidence": ("已记录的接收端速率与波形接近，还需核对帧格式和接线。"
                                     if receiver else "尚未取得接收端实际配置与接收字节，不能确认失配。"),
                "repair": "读取接收端实际波特率、帧格式与所用串口。",
                "revision": "把发送与接收统一到同一速率常量，并在固件中集中定义。",
                "verify": "固定同一测试帧，只改接收端速率后复测，连续收到正确字节即通过。",
            })
            checks.append({
                "id": "check_receiver", "evidence": [eid],
                "instruction": "读取接收端实际波特率与帧格式，并与波形估算速率比较。",
                "expected_if_true": f"接收端速率与 {baud:.0f} baud 相差超过 5%。",
                "expected_if_false": f"接收端速率与 {baud:.0f} baud 一致，应转查接线与帧格式。",
            })

    # Detect I2C physical-layer & protocol anomalies (deadlock, slow rise time, NACK, incomplete).
    i2cs = [(eid, r) for eid, r in waveform_results.items()
            if not r.get("missing_units") and r.get("task") == "i2c"]
    for eid, r in i2cs:
        if any(cf.get("eligible_for_confirmation") and cf.get("rule_id") == "FW_I2C_ADDRESS_SHIFT"
               and eid in cf.get("evidence_ids", ()) for cf in cross_findings):
            continue
        i2c_ev = list(dict.fromkeys([eid] + true_design_ids[:1]))
        label_base = r.get("point") or "/".join(
            ch for ch in (r.get("scl_channel"), r.get("sda_channel")) if ch) or r["channel"]
        short_win_note = "（当前观测窗短于 50 µs，可能仅截取到单拍低电平，建议展宽时基确认。）" if r.get("observation_window_short") else ""
        has_anomaly = False
        if r.get("bus_stuck_low"):
            has_anomaly = True
            scl_det = (r.get("channels_detail") or {}).get(r.get("scl_channel") or "")
            scl_confirmed_high = bool(scl_det and scl_det.get("stuck_state") == "idle_high")
            if r.get("scl_stuck_low"):
                stuck_lines = "SCL 与 SDA" if r.get("sda_stuck_low") else "SCL"
                add_hyp(4, {
                    "category": "其他", "status": "hypothesis", "confidence": "high",
                    "location": {"label": f"{label_base} · I²C {stuck_lines} 持续拉低"},
                    "observation": (f"{eid} 观测窗内 {stuck_lines} 持续处于低电平（无翻转），"
                                    f"提示时钟延展超时、上拉失效或对地短路{short_win_note}。"),
                    "evidence": i2c_ev,
                    "counter_evidence": "也可能是上拉电源未上电、上拉电阻漏贴/DNP，或观测窗过短。",
                    "repair": "SCL 被钳低时无法产生 9-clock 恢复时钟；请先测上拉轨电压与 SCL 对地阻值，再逐颗复位/隔离从机排查时钟延展或短路。",
                    "revision": "为关键 I²C 从机预留独立复位脚或隔离跳线，并核查上拉电阻焊盘与供电域一致。",
                    "verify": "消除拉低源后 SCL/SDA 空闲电平回到上拉轨电压且抓取到完整 START/ACK/STOP。",
                })
                checks.insert(0, {
                    "id": f"check_i2c_scl_low_{eid}", "evidence": [eid],
                    "instruction": f"确认 {label_base} 上拉电源轨电压正常后，断电测 SCL 对地阻值并逐颗复位从机，定位拉低源。",
                    "expected_if_true": "复位或隔离某颗从机后 SCL 恢复高电平，或断电测出对地短路。",
                    "expected_if_false": "仍为低电平则核查上拉电阻漏焊/错料或主控 GPIO 推挽输出误配。",
                })
            else:
                add_hyp(4, {
                    "category": "其他", "status": "hypothesis", "confidence": "high",
                    "location": {"label": f"{label_base} · I²C 总线 SDA 拉低死锁"},
                    "observation": (f"{eid} 观测窗内 I²C 总线 SDA 持续处于低电平"
                                    + ("且 SCL 空闲为高" if scl_confirmed_high else "（需同步确认 SCL 为高）")
                                    + f"，符合从机拉死 SDA 或对地短路特征{short_win_note}。"),
                    "evidence": i2c_ev,
                    "counter_evidence": "也可能是上拉电阻漏焊/DNP、从机未供电导致 ESD 钳位拉低，或探头接错通道。",
                    "repair": ("确认 SCL 处于高电平后，由主控以开漏方式向 SCL 发送 9 个时钟脉冲 + STOP 尝试解锁；"
                               "若仍为低，断电测 SDA 对地阻值并逐颗隔离从机。"),
                    "revision": "MCU 侧增加启动时 I²C 9-clock 总线恢复例程，必要时为从机增加独立复位脚或电源开关。",
                    "verify": "恢复后 SCL/SDA 空闲电平回到上拉轨电压且再次抓取可看到完整 START/ACK/STOP。",
                })
                checks.insert(0, {
                    "id": f"check_i2c_stuck_low_{eid}", "evidence": [eid],
                    "instruction": f"先确认 {label_base} 的 SCL 空闲为高且上拉电源正常，再以开漏方式向 SCL 发送 9 个恢复脉冲并观察 SDA 是否释放回高电平。",
                    "expected_if_true": "9 个时钟后 SDA 释放回高电平，强支持从机状态机挂死（I²C 死锁）。",
                    "expected_if_false": "仍持续拉低则断电测对地阻值，排查短路、漏贴上拉或单颗损坏从机。",
                })
        if r.get("slow_rise_time"):
            has_anomaly = True
            grade = r.get("speed_grade") or "推测速率"
            add_hyp(6, {
                "category": "设计缺陷", "status": "hypothesis", "confidence": "high",
                "location": {"label": f"{label_base} · I²C 上升沿过缓"},
                "observation": (f"{eid} 测得 {r.get('rise_time_channel') or label_base} 30%–70% 上升时间 "
                                f"{r['rise_time_ns']:.1f} ns，超过 {grade} 规范上限 {r['rise_time_limit_ns']:.0f} ns"
                                + (f"（SCL≈{r['scl_freq_kHz']:.1f} kHz）" if r.get("scl_freq_kHz") else "") + "。"),
                "evidence": i2c_ev,
                "counter_evidence": "若使用了 1X 高电容示波器探头或过长飞线，会人为抬高总线电容并拉长上升沿。",
                "repair": "换用 10X 探头复测；若仍超标，减小上拉阻值（如 10 kΩ 改 2.2 kΩ–4.7 kΩ）或先降速至 100 kHz 验证。",
                "revision": "按总线电容 Cb 与目标速率核算上拉阻值（保证 tr ≈ 0.8473·Rp·Cb 留余量且满足 IOL 灌电流上限）。",
                "verify": "调整上拉阻值后用 10X 探头复测 30%–70% 上升时间，应回落至规范上限以内且通信无 NACK。",
            })
            checks.append({
                "id": f"check_i2c_pullup_tr_{eid}", "evidence": [eid],
                "instruction": "改用 10X 探头复测 30%–70% 上升时间，并临时并联 4.7 kΩ 上拉电阻观察边沿改善与通信结果。",
                "expected_if_true": "并联上拉后上升时间明显缩短且通信恢复，确认为上拉不足或总线电容过大。",
                "expected_if_false": "边沿改善后仍无应答，转查从机地址、供电与焊点。",
            })
        elif r.get("rise_time_unverifiable"):
            has_anomaly = True
            add_hyp(14, {
                "category": "其他", "status": "hypothesis", "confidence": "low",
                "location": {"label": f"{label_base} · I²C 上升时间受采样率限制"},
                "observation": (f"{eid} 估算 30%–70% 上升时间约 {r['rise_time_ns']:.1f} ns，"
                                "但采样间隔偏粗（边沿采样点数不足），无法作确定性上升沿规范判定。"),
                "evidence": i2c_ev,
                "counter_evidence": "提高示波器采样率后可能实测上升沿完全合规。",
                "repair": "提高采样率（建议至少 10× 目标边沿倒数，如 ≥20 MS/s）并用 10X 探头重抓上升沿。",
                "revision": "留存高采样率边沿实测基线以便复核。",
                "verify": "高采样率下每条上升沿至少包含 4 个以上有效采样点后再核对 30%–70% 上升时间。",
            })
            checks.append({
                "id": f"check_i2c_samplerate_{eid}", "evidence": [eid],
                "instruction": f"提高示波器采样率后用 10X 探头重新抓取 {label_base} 上升沿，复测 30%–70% 上升时间。",
                "expected_if_true": "高采样率下仍超过对应速率上限，转查上拉阻值与总线电容。",
                "expected_if_false": "高采样率下上升时间合规，原超标疑点来自欠采样插值。",
            })
        if r.get("address_nacks"):
            has_anomaly = True
            nack_list = "、".join(r["address_nacks"])
            add_hyp(7, {
                "category": "引脚配置", "status": "hypothesis", "confidence": "high",
                "location": {"label": f"{label_base} · I²C 地址 NACK（{nack_list}）"},
                "observation": (f"{eid} 解码到 {r.get('start_count', 0)} 次 START，"
                                f"7-bit 地址 {nack_list} 返回 NACK（总 ACK {r.get('ack_count', 0)} / NACK {r.get('nack_count', 0)}）。"),
                "evidence": i2c_ev,
                "counter_evidence": "部分器件在上电初始化或写入 EEPROM 忙周期内会短暂 NACK。",
                "repair": "核对从机 7-bit 与 8-bit 地址是否漏移位、地址选择脚（A0/A1/AD0）电平、从机供电/复位以及 SCL/SDA 是否反接。",
                "revision": "在原理图标注每颗 I²C 从机的 7-bit 硬件地址及地址脚上下拉状态。",
                "verify": "修正地址或焊点后重抓 SCL+SDA 波形，目标 7-bit 地址第 9 拍应返回 ACK。",
            })
            checks.append({
                "id": f"check_i2c_nack_{eid}", "evidence": [eid],
                "instruction": f"核对目标从机数据手册 7-bit 地址、地址脚电平与供电，并用 I²C 扫描确认 {nack_list} 是否响应。",
                "expected_if_true": "修正地址/供电/地址脚后收到 ACK，定位完成。",
                "expected_if_false": "仍 NACK 则核查 SCL/SDA 反接、器件焊接虚焊或从机损坏。",
            })
        if r.get("write_data_nacks"):
            has_anomaly = True
            w_addrs = "、".join(sorted({w["address_7bit"] for w in r["write_data_nacks"] if w.get("address_7bit")})) or "从机"
            add_hyp(9, {
                "category": "引脚配置", "status": "hypothesis", "confidence": "medium",
                "location": {"label": f"{label_base} · I²C 写数据字节 NACK（{w_addrs}）"},
                "observation": (f"{eid} 地址应答后，写事务中有 {len(r['write_data_nacks'])} 个数据字节返回 NACK"
                                f"（首个：第 {r['write_data_nacks'][0]['byte_index']} 字节 {r['write_data_nacks'][0]['hex']}）。"),
                "evidence": i2c_ev,
                "counter_evidence": "部分寄存器只读或器件处于写保护/内部忙状态时也会在数据阶段 NACK。",
                "repair": "核对目标寄存器地址、写保护引脚（WP）及从机写周期延时，并检查总线噪声。",
                "revision": "在驱动中区分地址 NACK 与数据 NACK 并记录出错寄存器地址。",
                "verify": "修正寄存器序列或写保护状态后重抓写事务，数据字节第 9 拍应全部返回 ACK。",
            })
            checks.append({
                "id": f"check_i2c_write_nack_{eid}", "evidence": [eid],
                "instruction": f"核对发往 {w_addrs} 的寄存器地址与写保护引脚状态，复测该写事务是否仍返回数据 NACK。",
                "expected_if_true": "修正寄存器/写保护后返回 ACK，确认为协议或保护配置问题。",
                "expected_if_false": "仍随机出现数据 NACK 则排查总线干扰、电源跌落或从机异常复位。",
            })
        if r.get("missing_stop"):
            has_anomaly = True
            add_hyp(12, {
                "category": "其他", "status": "hypothesis", "confidence": "medium",
                "location": {"label": f"{label_base} · I²C 事务未闭合（缺少 STOP）"},
                "observation": f"{eid} 捕获到已发起 START 但未见到 STOP 结束条件的残缺事务，可能是总线异常中断或抓窗截断。",
                "evidence": i2c_ev,
                "counter_evidence": "示波器触发位置靠后或时基偏窄也会截断事务尾部的 STOP。",
                "repair": "展宽时基并以前沿 START 触发重抓完整事务，确认主机是否正常发出 STOP。",
                "revision": "固件 I²C 驱动增加超时恢复并在异常退出路径强制发出 STOP。",
                "verify": "展宽抓窗后每次 START 均能匹配到成对 STOP（或合法 Repeated START）。",
            })
            checks.append({
                "id": f"check_i2c_stop_{eid}", "evidence": [eid],
                "instruction": f"展宽时基并以 START 触发重抓 {label_base} 完整事务，确认尾部是否出现 STOP 条件。",
                "expected_if_true": "展宽后仍无 STOP，排查主机驱动卡死、中断打断或从机时钟延展超时。",
                "expected_if_false": "展宽后 STOP 正常出现，原提示仅为抓窗截断所致。",
            })
        if not has_anomaly:
            freq_s = f"SCL≈{r['scl_freq_kHz']:.1f} kHz（{r.get('speed_grade', '')}）" if r.get("scl_freq_kHz") else "单通道/无周期时钟"
            tr_s = f"，30%–70% 上升时间 {r['rise_time_ns']:.1f} ns" if r.get("rise_time_ns") is not None else ""
            addr_s = f"，已应答地址 {'、'.join(r['address_acks'])}" if r.get("address_acks") else ""
            rd_nack_s = f"（含 {r['read_final_nacks']} 次正常读末字节主机 NACK）" if r.get("read_final_nacks") else ""
            add_hyp(20, {
                "category": "其他", "status": "hypothesis", "confidence": "low",
                "location": {"label": f"{label_base} · I²C 波形"},
                "observation": (f"{eid} I²C 分析：{freq_s}{tr_s}{addr_s}，"
                                f"START {r.get('start_count', 0)} / STOP {r.get('stop_count', 0)}，"
                                f"ACK {r.get('ack_count', 0)} / NACK {r.get('nack_count', 0)}{rd_nack_s}。"),
                "evidence": [eid],
                "counter_evidence": "已捕获窗口内未见明显物理层或应答异常，故障可能发生在未触发的后续寄存器事务。",
                "repair": "扩大抓窗或以错误标志/NACK 为触发条件抓取完整故障事务。",
                "revision": "在 I²C 总线上预留便于双通道同时挂接的测试点与就近地针。",
                "verify": "抓取到故障发生时刻的完整 SCL+SDA 帧并对照寄存器协议核验。",
            })

    # Detect stuck-low / stuck-high / voltage-collapse captures.
    for eid, result in waveform_results.items():
        if result.get("missing_units"):
            continue
        if result.get("stuck_state") and result.get("task") == "uart":
            st = "常高无翻转" if result["stuck_state"] == "stuck_high" else "常低卡死"
            add_hyp(7, {
                "category": "引脚配置", "status": "hypothesis", "confidence": "medium",
                "location": {"label": f"{result.get('point') or result['channel']} · 信号{st}"},
                "observation": f"{eid} 在整个观测窗内跳变次数为 0，呈现{st}，没有有效通信波形。",
                "evidence": [eid],
                "counter_evidence": "可能是观测窗未触发到发送时刻，或芯片尚未启动/处于复位态。",
                "repair": "核对供电、复位脚电平、晶振起振与固件外设使能状态后再抓取触发波形。",
                "revision": "在关键通信与复位线上预留测试点与状态指示。",
                "verify": "重新上电并用单次边沿触发抓取，确认出现符合协议的电平翻转。",
            })
        elif result.get("dc_drift_V") is not None and abs(result["dc_drift_V"]) >= 0.3:
            add_hyp(11, {
                "category": "其他", "status": "hypothesis", "confidence": "medium",
                "location": {"label": f"{result.get('point') or result['channel']} · 电平跌落/漂移"},
                "observation": (f"{eid} 选窗内均值 {result['mean_V']:.3f} V，"
                                f"首尾电平变化 {result['dc_drift_V']:+.3f} V（范围 "
                                f"{result['min_V']:.3f}–{result['max_V']:.3f} V），存在跌落或保护抖动线索。"),
                "evidence": [eid],
                "counter_evidence": "可能是外部电源限流、负载阶跃或探头接触不良引起。",
                "repair": "记录输入电流与电源限流值，空载/轻载分段复测该电源轨稳定性。",
                "revision": "核对输入储能电容、限流保护阈值与散热余量。",
                "verify": "稳定输入电源并监测电流与电压同步波形，确认无周期跌落。",
            })

    power = supply_check(waveform_results, store, ir)
    if power:
        add_hyp(5, power[0])
        checks.append(power[1])

    # Voltage captures on the same measurement point form a ripple comparison,
    # whether or not the uploader labelled them "ripple".
    by_point = {}
    for eid, result in waveform_results.items():
        if result.get("vpp_mV") is None:
            continue
        probe = (store.get(eid).get("spec") or {}).get("probe") or ()
        point_name = result.get("point") or result["channel"]
        if not probe and re.fullmatch(r"(?:ch(?:annel)?[ _-]?\d+|data|value|signal|y)(?:[ _(].*)?", point_name, re.I):
            continue  # An instrument channel is not a physical measurement point.
        point_key = (point_name, tuple(probe))
        by_point.setdefault(point_key, []).append((eid, result))
    ripple_pairs = [group for group in by_point.values() if len(group) >= 2]

    if ripple_pairs:
        (a_id, a), (b_id, b) = ripple_pairs[-1][0], ripple_pairs[-1][-1]
        delta = b["vpp_mV"] - a["vpp_mV"]
        issues = ripple_comparison((a_id, a), (b_id, b), store)
        condition = "比较条件未对齐（" + "、".join(issues) + "）" if issues else "已核对两组记录的仪器条件、负载与采样窗"
        add_hyp(7, {
            "category": "其他", "status": "hypothesis", "confidence": "low",
            "location": {"label": f"{b.get('point') or b['channel']} · 纹波对照"},
            "observation": f"{a_id} 峰峰值 {a['vpp_mV']:.2f} mV，{b_id} 峰峰值 "
                           f"{b['vpp_mV']:.2f} mV，差值 {delta:+.2f} mV。{condition}。",
            "evidence": [a_id, b_id],
            "counter_evidence": ("差值可能来自测量设置，不能据此判断板件优劣。" if issues
                                 else "一次对比无法确认布局根因，需检查重复性和探头引入的尖峰。"),
            "repair": ("统一负载、探头、带宽、耦合与选窗长度后重采。" if issues
                       else "保持输入和负载不变，复采两组并与允许纹波比较。"),
            "revision": "若差异可重复，下版复核输出回路与去耦布局。",
            "verify": "同条件重复采集两组，差值可重复才进入根因判断。",
        })
        checks.append({
            "id": "check_ripple_control" if issues else "repeat_scope", "evidence": [a_id, b_id],
            "instruction": ("在波形设置中补齐两组仪器条件，统一工况和选窗后复采。" if issues
                            else "保持输入、负载和探头连接，重复采集两组并核对纹波容限。"),
            "expected_if_true": "统一条件后差值仍稳定存在。",
            "expected_if_false": "统一条件后差值消失，原差异来自测量设置。",
        })
    elif waveform_results and not uarts and not i2cs and not power:
        first_id, first = list(waveform_results.items())[-1]
        if first.get("vpp_mV") is not None:
            freq_txt = (f"，估算频率 {first['estimated_freq_Hz']} Hz（占空比 {first.get('duty_cycle_pct')}%）"
                        if first.get("estimated_freq_Hz") else "")
            add_hyp(25, {
                "category": "其他", "status": "hypothesis", "confidence": "low",
                "location": {"label": f"{first.get('point') or first['channel']} · 波形"},
                "observation": (f"{first_id} 选窗均值 {first['mean_V']:.4f} V，"
                                f"峰峰值 {first['vpp_mV']:.2f} mV，"
                                f"实际采样率 {first.get('actual_sample_rate_Hz')} Hz{freq_txt}。"),
                "evidence": [first_id],
                "counter_evidence": "缺少对照测量或仪器条件记录，不能判定异常。",
                "repair": "补齐仪器条件与同条件对照波形后再比较。",
                "revision": "在原理图与 PCB 上标出该测点的参考地与探头接地点。",
                "verify": "同负载、同探头、同带宽下重复采集两组，峰峰值差异需可重复。",
            })
            checks.append({
                "id": "check_reference", "evidence": [first_id],
                "instruction": "在同一测点补采一组同条件对照波形，并记录负载、探头、带宽与耦合。",
                "expected_if_true": "两组峰峰值差异稳定超过对照阈值，则存在真实差异。",
                "expected_if_false": "两组峰峰值在重复性范围内，则优先排查测量引入。",
            })

    # 4. structured bench measurements & retests ------------------------------ #
    check_cancelled()
    verified_measurements = [
        item for item in store.items.values()
        if item.get("kind") in ("measured", "retest") and item.get("verified") is True
    ]
    for item in verified_measurements:
        eid = item["id"]
        d = item.get("detail") or {}
        point = d.get("point") or "实测点"
        metric = d.get("metric")
        if metric == "voltage" and power and eid in power[0]["evidence"]:
            continue  # Already accounted for by the VIN/EN/VOUT comparison.
        cond = d.get("condition") or "未注明工况"
        if metric == "resistance" and d.get("value_ohm") is not None:
            ohm = d["value_ohm"]
            if ohm < 10.0:
                add_hyp(2, {
                    "category": "其他", "status": "confirmed", "confidence": "high",
                    "location": {"label": f"{point} · 实测低阻（{d['value']:g} {d['unit']}）"},
                    "observation": (f"结构化实测 {eid} 记录 {point} 阻值为 {d['value']:g} {d['unit']}"
                                    f"（换算 {ohm:g} Ω，工况：{cond}）。仅确认低阻读数，不能据此判定短路。"),
                    "evidence": [eid],
                    "counter_evidence": "极低阻大功率负载或未彻底放电的大容值储能电容也可能拉低万用表瞬时读数；具体故障器件仍需分段隔离确认。",
                    "repair": "保持断电并确认储能已释放，核对表笔电阻、并联负载和同型号良板读数，再按电路图分段排查。",
                    "revision": "在主电源输入与分支供电路径预留 0Ω 隔离测试点，便于首板分段排查。",
                    "verify": f"断电复测 {point}，与设计预期和同工况良板比较，检查异常低阻是否仍存在。",
                })
                checks.insert(0, {
                    "id": f"check_isolate_{d.get('id', eid)}", "evidence": [eid],
                    "instruction": f"断电并确认储能释放，核对 {point} 的正常阻值范围，利用已有隔离点分测各支路。",
                    "expected_if_true": "若低阻明显偏离基准且集中在一侧，优先检查该支路。",
                    "expected_if_false": "两侧均低阻或同时恢复，需核查共地层桥连或表笔接触。",
                })
            else:
                add_hyp(20, {
                    "category": "其他", "status": "hypothesis", "confidence": "medium",
                    "location": {"label": f"{point} · 实测阻值（{d['value']:g} {d['unit']}）"},
                    "observation": f"结构化实测 {eid} 记录 {point} 阻值为 {d['value']:g} {d['unit']}（工况：{cond}），需与设计或良板基准比较。",
                    "evidence": [eid],
                    "counter_evidence": "静态阻值正常不能排除上电后芯片内部保护或控制脚未使能。",
                    "repair": "可采用限流电源上电，逐级测量 VIN、EN、VOUT 与静态电流。",
                    "revision": "保留首板关键轨静态阻值基线，便于批次对比。",
                    "verify": "限流上电记录各电源轨电压与静态电流是否落在设计范围内。",
                })
        elif metric == "continuity":
            val = d.get("value")
            if val in ("开路", "高阻开路"):
                add_hyp(3, {
                    "category": "其他", "status": "confirmed", "confidence": "high",
                    "location": {"label": f"{point} · 实测开路"},
                    "observation": f"结构化实测 {eid} 确认 {point} 呈{val}（工况：{cond}），存在实际电气断开。",
                    "evidence": [eid],
                    "counter_evidence": "需确认表笔已可靠扎到焊盘本体而非阻焊层/氧化层。",
                    "repair": "核对两点是否应当导通，断电检查焊盘、过孔与串联器件。不要跨接保险丝等保护器件。",
                    "revision": "核对 PCB 飞线与 DRC，避免未布通或细过孔断连。",
                    "verify": f"返修后断电复测 {point} 通断档恢复低阻导通，再上电验收功能。",
                })
        elif metric == "uart_rx" and d.get("kind") == "retest":
            tokens = (d.get("rx_hex") or "").split()
            rx_baud = d.get("receiver_baud")
            has_rx_baud = isinstance(rx_baud, int) and not isinstance(rx_baud, bool) and rx_baud > 0
            bound_sha = d.get("capture_sha256")
            retest_inst = uart_instance_key(point)
            candidate_uarts = [
                (eid_u, ur) for eid_u, ur in uarts
                if (not bound_sha or (store.items.get(eid_u) or {}).get("sha256") == bound_sha)
                and (retest_inst is None
                     or _infer_waveform_uart_inst(eid_u, ur) in (None, retest_inst))
            ]
            matched_uarts = [
                eid_u for eid_u, ur in candidate_uarts
                if uart_retest_matches(d, {**ur, "channels": [ur.get("channel")]})
            ]
            if matched_uarts:
                ev_list = [eid, matched_uarts[0]]
                scored_hypotheses[:] = [
                    entry for entry in scored_hypotheses
                    if not (matched_uarts[0] in entry[2]["evidence"]
                            and entry[2]["location"]["label"].endswith(("发送波形", "收发速率不一致")))
                ]
                checks[:] = [c for c in checks if c["id"] not in ("check_receiver", "check_receiver_retest")]
                checks.append({
                    "id": "verify_uart_reception", "evidence": ev_list,
                    "instruction": "保留当前配置，用更长的混合帧复测双向接收，记录误码和丢帧。",
                    "expected_if_true": "长帧仍正常，归档本次配置和波形。",
                    "expected_if_false": "若仍有间歇误码，检查时钟误差、共地与信号完整性。",
                })
                add_hyp(1, {
                    "category": "引脚配置", "status": "confirmed", "confidence": "high",
                    "location": {"label": f"{point} · 串口复测验收通过"},
                    "observation": (f"受控复测 {eid} 在仅调整接收端配置"
                                    f"（{rx_baud} baud）后连续收到 "
                                    f"{d['rx_hex']}，并与发送波形 {matched_uarts[0]} 匹配。本次测试帧通过，支持此前收发速率失配的判断。"),
                    "evidence": ev_list,
                    "counter_evidence": "若后续更换线缆或长帧通信仍有误码，需另测晶振误差与共地噪声。",
                    "repair": "本板已按匹配波特率验证通过，无需改动硬件。",
                    "revision": "在固件与上位机文档中固化统一波特率与帧格式常量。",
                    "verify": "长时间连续收发混合测试帧，误码率为 0 即闭环归档。",
                })
            else:
                missing_parts = []
                if not bound_sha:
                    missing_parts.append("未绑定原始 TX 波形哈希")
                if not uarts:
                    missing_parts.append("缺少对应的 TX 波形捕获")
                elif bound_sha and not candidate_uarts:
                    missing_parts.append("绑定的原始 TX 波形未解析出有效波特率")
                if not has_rx_baud:
                    missing_parts.append("缺少接收端波特率设置")
                if d.get("only_receiver_changed") is not True:
                    missing_parts.append("未确认仅修改接收端单一变量")
                if len(tokens) < 3 or any(t != "55" for t in tokens):
                    missing_parts.append("未连续收到至少 3 个 55 字节")
                if candidate_uarts and has_rx_baud and all(
                    abs(ur["baud"] / rx_baud - 1.0) > BAUD_TOLERANCE for _, ur in candidate_uarts
                ):
                    missing_parts.append("接收端波特率与实测 TX 波形偏差超过 5%")
                if not missing_parts:
                    missing_parts.append("复测点、帧格式或原始波形无法对应")
                reason_txt = "（" + "；".join(missing_parts) + "）" if missing_parts else ""
                add_hyp(4, {
                    "category": "引脚配置", "status": "hypothesis", "confidence": "medium",
                    "location": {"label": f"{point} · 复测尚未完全恢复"},
                    "observation": f"复测 {eid} 记录接收字节为 {d.get('rx_hex')}（工况：{cond}），尚未满足受控复测确认条件{reason_txt}。",
                    "evidence": [eid],
                    "counter_evidence": "可能仍缺少绑定的 TX 波形、接收波特率、帧格式（校验/停止位）核对或未仅改单一变量。",
                    "repair": "补齐对应的 TX 波形捕获与接收端波特率记录，核对 8N1 帧格式与共地连接，确保仅改单一变量后重测。",
                    "revision": "统一收发端串口初始化参数。",
                    "verify": "固定发送 0x55，保留绑定 TX 波形并填写接收波特率，仅调整接收端后连续收到至少 3 字节 55。",
                })
        elif metric == "voltage" and d.get("value_V") is not None:
            v_val = d["value_V"]
            is_ctrl_or_rail = bool(re.search(r"(?<![A-Za-z0-9])(?:EN|ENABLE|NRST|RESET|3V3|5V|VOUT|VCC|VDD|VIN)(?![A-Za-z0-9])", point, re.I))
            if is_ctrl_or_rail and abs(v_val) <= 0.2:
                add_hyp(4, {
                    "category": "其他", "status": "confirmed", "confidence": "high",
                    "location": {"label": f"{point} · 实测接近零（{d['value']:g} {d['unit']}）"},
                    "observation": (f"结构化实测 {eid} 确认 {point} 电压仅为 {d['value']:g} {d['unit']}"
                                    f"（换算 {v_val:g} V，工况：{cond}）。是否异常取决于有效极性与测量时刻。"),
                    "evidence": [eid],
                    "counter_evidence": "仅凭单点低电平尚不能区分上游未供电、使能电阻漏焊/下拉或后级拉死，需结合上游节点与阻值定位根因。",
                    "repair": f"依次核对 {point} 上游供电轨、偏置/分压电阻贴装状态及断电对地阻值。",
                    "revision": "在关键使能与电源轨节点预留明确丝印测试点。",
                    "verify": f"排除阻断后复测 {point} 电压恢复至标称范围并记录稳定读数。",
                })
            else:
                add_hyp(22, {
                    "category": "其他", "status": "hypothesis", "confidence": "medium",
                    "location": {"label": f"{point} · 实测电压（{d['value']:g} {d['unit']}）"},
                    "observation": f"结构化实测 {eid} 记录 {point} 电压为 {d['value']:g} {d['unit']}（工况：{cond}）。",
                    "evidence": [eid],
                    "counter_evidence": "单点电压读数需对照该节点设计标称值及上下游级联读数综合判定。",
                    "repair": "结合原理图标称电平与负载条件继续排查上下游节点。",
                    "revision": "在原理图上明确标注各关键节点的预期电压范围。",
                    "verify": "补齐相邻上下游节点实测读数并形成前后对照。",
                })
        elif metric == "current" and d.get("value_A") is not None:
            add_hyp(19, {
                "category": "其他", "status": "hypothesis", "confidence": "medium",
                "location": {"label": f"{point} · 实测电流（{d['value']:g} {d['unit']}）"},
                "observation": f"结构化实测 {eid} 记录 {point} 电流为 {d['value']:g} {d['unit']}（工况：{cond}）。",
                "evidence": [eid],
                "counter_evidence": "需对比空载设计静态电流与芯片上电浪涌，确认是否进入限流保护。",
                "repair": "若电流显著高于空载预期，先断电测各轨阻值并分段隔离负载。",
                "revision": "在电源输入口增加电流采样或跳线帽便于首板测流。",
                "verify": "排查异常功耗支路后复测静态电流回落至预期范围。",
            })

    # 4.5. local fault knowledge playbook retrieval --------------------------- #
    # Strip prior-round agent summaries/checks so earlier recommendations cannot
    # echo back into the knowledge matcher as new fault symptoms.
    check_cancelled()
    kb_query = re.split(r"\n*【历史轮次】", description or "", maxsplit=1)[0].strip()
    kb_result = None
    if kb_query:
        try:
            kb_result = toolbox.lookup_fault_knowledge(
                symptom=kb_query, include_niche=True, limit=3,
            )
            emit("lookup_fault_knowledge", {"symptom": kb_query[:120], "limit": 3}, kb_result)
        except ToolError as exc:
            emit("lookup_fault_knowledge", {"symptom": kb_query[:120]}, {}, ok=False, error=str(exc))

    kb_attachments: dict[int, tuple[dict | None, str | None]] = {}
    if not scored_hypotheses:
        scored_hypotheses.extend(structural)
        checks.extend(structural_checks)
    if kb_result and kb_result.get("matches") and not cross_findings and not waveform_results:
        kb_added = 0
        for entry in kb_result["matches"]:
            score = float(entry.get("score") or 0.0)
            if score < 5.5 or kb_added >= 2:
                continue
            tier_tag = "小众疑难" if entry.get("tier") == "niche" else "常见故障"
            first_check = (entry.get("discriminating_checks") or [{}])[0]
            # Text-only knowledge playbooks always rank behind board-verified
            # measurements, waveform features, firmware conflicts and EDA checks.
            priority = 36 if (entry.get("tier") == "niche" and score >= 7.5) else 38
            hyp = {
                "category": entry["category"],
                "status": "hypothesis",
                "confidence": "medium" if score >= 10.0 else "low",
                "location": {"label": f"知识库线索 · {entry['name']}"},
                "observation": (f"现象匹配故障知识库 {entry['id']}（{entry['domain_label']} · {tier_tag}）："
                                f"{entry['mechanism']}"),
                "evidence": ["E0"],
                "counter_evidence": (entry.get("false_positive_guard")
                                     or "当前仅基于故障描述与知识库机理匹配，尚未取得本板实测验证。"),
                "repair": entry.get("repair") or "先按区分实验核实根因后再实施返修。",
                "revision": entry.get("revision") or "待根因实测确认后纳入下版改版清单。",
                "verify": entry.get("verify") or "完成区分实验并保存返修前后实测对照记录。",
            }
            add_hyp(priority, hyp)
            kb_chk = None
            if first_check.get("instruction"):
                kb_chk = {
                    "id": f"kb_{entry['id'].lower()}",
                    "evidence": ["E0"],
                    "instruction": first_check["instruction"],
                    "expected_if_true": first_check.get("expected_if_true") or "实测结果强支持该失效机理。",
                    "expected_if_false": first_check.get("expected_if_false") or "实测不符，暂不支持该假设并转向下一候选。",
                }
            kb_note = (f"【实验室边界 · {entry['name']}】{entry['lab_escalation']}"
                       if entry.get("lab_escalation") else None)
            kb_attachments[id(hyp)] = (kb_chk, kb_note)
            kb_added += 1

    # 5. symptom-aware triage & safe electrical checks ------------------------ #
    profile = _detect_triage_profile(kb_query, consistency, waveform_results,
                                     firmware_results, store)
    has_photos = any(i.get("kind") == "image" for i in store.items.values())
    if has_photos:
        notes.append("离线确定性模式不执行图像视觉识别；如需放大排查虚焊、连锡、反接或烧毁痕迹，请切换多模态模型后端或人工显微镜复检。")

    if SHORT_SYMPTOM.search(kb_query or description or ""):
        checks.insert(0, {
            "id": "check_power_off_short", "evidence": ["E0"] + design_ids[:1],
            "instruction": "【安全优先】先彻底断电并确认储能已释放，用万用表二极管/阻值档测量各主电源轨（VIN/5V/3V3）对地阻值，并检查保险丝、输入二极管和滤波电容是否击穿或连锡。",
            "expected_if_true": "若阻值比良板或设计基准明显偏低，保持断电，确认电容放电后按支路定位。",
            "expected_if_false": "若阻值符合预期，核查供电极性、额定值、保护与故障记录再决定下一步。",
        })
    elif SILENT_FAIL_SYMPTOM.search(kb_query) and not checks:
        checks.append({
            "id": "check_silent_powerup_chain", "evidence": ["E0"] + design_ids[:1],
            "instruction": "按「供电轨电压 → 使能/复位脚（EN/NRST）电平 → 启动模式脚（BOOT0）→ 晶振/时钟起振 → 通信总线（TX/RX/SDA/SCL）」顺序逐项实测并记录读数。",
            "expected_if_true": "在某一节点发现电平异常、卡死或无时钟，即可锁定表面完好但上电不工作的直接阻断点。",
            "expected_if_false": "供电、复位与时钟均正常，应上传固件配置（.ioc/.c/.h）与总线波形继续排查软硬错配。",
        })

    # 6. finish --------------------------------------------------------------- #
    check_cancelled()
    scored_hypotheses.sort(key=lambda entry: (entry[0], entry[1]))
    hypotheses = [item for _, _, item in scored_hypotheses[:4]]
    # A generic symptom such as "reboot" cannot identify a physical board defect.
    # Keep electrical safety triage first, then reflect the strongest actual finding.
    if hypotheses and not SHORT_SYMPTOM.search(kb_query or description or ""):
        primary = hypotheses[0].get("rule_id") or ""
        if primary.startswith("FW_"):
            profile = "软硬联合排查·" + RULE_TITLES.get(primary, "固件与运行状态")
    for hyp in hypotheses:
        bind_probe(hyp, store)
    # Attach checks and lab boundaries ONLY for knowledge-base hypotheses that
    # survived top-4 truncation so the report stays internally consistent.
    for hyp in hypotheses:
        attached = kb_attachments.get(id(hyp))
        if not attached:
            continue
        kb_chk, kb_note = attached
        if kb_chk:
            checks.append(kb_chk)
        if kb_note and kb_note not in notes:
            notes.append(kb_note)
    if not checks:
        checks.append({
            "id": "check_evidence", "evidence": design_ids[:1] or ["E0"],
            "instruction": "补齐能区分候选原因的下一项测量，并保存原始文件与仪器条件。",
            "expected_if_true": "若测量吻合，记录条件并安排对照复测，核实其他可能原因。",
            "expected_if_false": "若读数矛盾，先复核测点与单位，再调整排查方向。",
        })
    def check_rank(check):
        if check["id"] == "check_power_off_short":
            return -1
        checked = set(check["evidence"])
        for rank, hyp in enumerate(hypotheses):
            if hyp.get("rule_id") and hyp["rule_id"].lower() in check["id"]:
                return rank
            if checked == set(hyp["evidence"]) or (checked and checked < set(hyp["evidence"])):
                if "samplerate" not in check["id"]:
                    return rank
        return 10

    checks = sorted(checks, key=check_rank)[:4]
    if not hypotheses:
        notes.append("当前材料不足以提出有正向证据的候选原因，暂不列举。")
    top_status = "confirmed" if any(h["status"] == "confirmed" for h in hypotheses) else "hypothesis"
    report = {
        "summary": (f"【{profile}】" + (hypotheses[0]["observation"] if hypotheses else
                    "现有证据不足以判断原因，先补齐下方检查项。")),
        "conclusion_status": top_status,
        "hypotheses": hypotheses,
        "checks": checks,
        "out_of_scope_notes": notes,
        "model_trace": {"provider": "offline", "model": "deterministic",
                        "mode": "offline", "triage_profile": profile,
                        "tool_calls": trace},
    }
    from .report import validate
    kinds = {item["id"]: item.get("kind", "text") for item in store.items.values()}
    cleaned, extra = validate(report, store.ids(), ir, kinds,
                              verified_evidence_ids=toolbox.verified_evidence,
                              evidence_context=toolbox.evidence_context())
    warnings.extend(extra)
    return {"report": cleaned, "trace": trace, "warnings": warnings}


def describe_offline(report):
    return json.dumps(report, ensure_ascii=False)
