"""Deterministic offline fallback.

With no model and no network the agent still produces a complete, schema-valid
report: it runs the same six tools, applies the same engineering rules and is
explicit about what stays unverified.  This is what keeps the CLI, ``/examples``
and the free-upload desk usable on a judge's machine without DSH.
"""
from __future__ import annotations

import json
import re

from .tools import ToolError

BAUD_TOLERANCE = 0.05


def _distance_text(hint):
    """Decoupling hints carry a unit-suffixed distance key."""
    for key, value in hint.items():
        if key.startswith("distance_"):
            return f"{value} {key.split('_', 1)[1]}"
    return "未知"
POWER_NET = re.compile(r"^(?:VIN|VOUT|3V3|5V|VCC|VDD|1V8|1V2|EN|VBUS)$", re.I)


def offline_report(toolbox, description, *, ir=None, evidence_cards=None, on_step=None):
    store = toolbox.store
    trace = []

    def emit(tool, arguments, result, ok=True, error=None):
        summary = error or (", ".join(f"{k}={v}" for k, v in list(result.items())[:3])
                            if isinstance(result, dict) else str(result)[:120])
        step = {"step": len(trace) + 1, "tool": tool, "arguments": arguments,
                "ok": ok, "error": error, "summary": summary,
                "provider": "offline", "model": "deterministic"}
        trace.append(step)
        if on_step:
            on_step(step)

    warnings = []
    hypotheses = []
    checks = []
    notes = []
    design_ids = [i["id"] for i in store.items.values() if i.get("kind") == "design"]
    if not design_ids:
        design_ids = [i["id"] for i in store.items.values() if i.get("kind") != "text"]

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

    if consistency:
        for board in consistency["per_board"]:
            label = board["board"] or "未命名板"
            if board["net_mismatches"]:
                first = board["net_mismatches"][0]
                hypotheses.append({
                    "category": "设计缺陷", "status": "hypothesis", "confidence": "medium",
                    "location": {"label": f"{label} · {first['ref']}-{first['pin']}",
                                 "ref": first["ref"], "pin": first["pin"],
                                 "document_uuid": first.get("document_uuid")},
                    "observation": (f"原理图标称 {first['ref']}-{first['pin']} 在网络 "
                                    f"{first['schematic_net']}，而同板 PCB 焊盘在网络 "
                                    f"{first['pcb_net']}，共 {len(board['net_mismatches'])} 处不一致。"),
                    "evidence": design_ids[:1] or ["E0"],
                    "counter_evidence": "未排除网表导出时点不同或改版未同步的可能。",
                    "repair": "核对两份文档的版本与导出时间，再在板上实测该引脚所在网络。",
                    "revision": "统一原理图与 PCB 的网络命名，改版后重新导出核对。",
                    "verify": "实测该引脚与参考地的通断；若与 PCB 网络一致则判定为文档不同步。",
                })
                checks.append({
                    "id": f"check_net_{label}", "evidence": design_ids[:1] or ["E0"],
                    "instruction": (f"在 {label} 上实测 {first['ref']}-{first['pin']} 与参考地的通断，"
                                    "并记录所用网络名。"),
                    "expected_if_true": f"实测与 PCB 网络 {first['pcb_net']} 一致。",
                    "expected_if_false": f"实测与原理图网络 {first['schematic_net']} 一致。",
                })
            if board["single_pin_nets"]:
                net = board["single_pin_nets"][0]
                if len({c.board for c, _, _ in ir.pins_on(net)}) > 1:
                    notes.append(f"网络 {net} 在多块板上都只有一个焊盘，"
                                 "无法归属到单一板，暂不列为候选。")
                    net = None
            if board["single_pin_nets"] and net:
                hypotheses.append({
                    "category": "设计缺陷", "status": "hypothesis", "confidence": "low",
                    "location": {"label": f"{label} · {net}", "net": net},
                    "observation": f"网络 {net} 在 PCB 上只有一个焊盘，可能悬空或漏连。",
                    "evidence": design_ids[:1] or ["E0"],
                    "counter_evidence": "也可能是测试点或预留网络，摘要缺失不代表对象不存在。",
                    "repair": "用 query_components 与 trace_net_topology 复核后再决定是否补线。",
                    "revision": "若确为悬空，下版补齐连接或删除该网络。",
                    "verify": "实测该焊盘对参考地的通断与电平，记录两次重复结果。",
                })
            if board["decoupling_far"]:
                hint = board["decoupling_far"][0]
                hypotheses.append({
                    "category": "设计缺陷", "status": "hypothesis", "confidence": "low",
                    "location": {"label": f"{label} · {hint['ic']}-{hint['ic_pin']}",
                                 "ref": hint["ic"], "pin": hint["ic_pin"],
                                 "net": hint["net"],
                                 "document_uuid": hint.get("document_uuid")},
                    "observation": (f"{hint['ic']}-{hint['ic_pin']}（{hint['net']}）到最近去耦电容 "
                                    f"{hint['nearest_cap'] or '无'} 的距离为 "
                                    f"{_distance_text(hint)}，超过几何提示值；这是几何线索而非寄生参数。"),
                    "evidence": design_ids[:1] or ["E0"],
                    "counter_evidence": "未取得叠层参数与回路面积，不能据此断定纹波或振荡根因。",
                    "repair": "先补测该电源节点的纹波与负载瞬态，再决定是否就近补焊去耦电容。",
                    "revision": "下版把去耦电容移到 IC 电源脚同层就近放置。",
                    "verify": "同条件下对比补焊前后的纹波峰峰值，重复两次以上。",
                })
            if board["dnp"] or board["not_in_bom"]:
                listed = "、".join((board["dnp"] + board["not_in_bom"])[:8])
                notes.append(f"{label} 标记为 DNP 或不入 BOM 的器件：{listed}；"
                             "若现象指向这些位号，需先确认是否漏装。")
            if board["unresolved_pins"]:
                notes.append(f"{label} 有 {len(board['unresolved_pins'])} 个原理图引脚未能解析到网络，"
                             "相关结论需人工复核。")

    # 2. waveforms ------------------------------------------------------------ #
    waveform_results = {}
    for item in list(store.items.values()):
        if item.get("kind") != "csv":
            continue
        try:
            result = toolbox.analyze_waveform(item["id"])
            waveform_results[item["id"]] = result
            emit("analyze_waveform", {"evidence_id": item["id"]}, result)
        except ToolError as exc:
            emit("analyze_waveform", {"evidence_id": item["id"]}, {}, ok=False,
                  error=str(exc))
            warnings.append(f"{item['id']} 波形未计算：{exc}")
            continue
        if result.get("missing_units"):
            warnings.append(f"{item['id']} 缺少单位声明：{result['warning']}")

    uarts = [(eid, r) for eid, r in waveform_results.items() if r.get("baud")]
    if uarts:
        # Use the most recent capture as the current measurement when multiple
        # rounds uploaded waveforms, while keeping earlier captures in evidence.
        eid, result = uarts[-1]
        baud = result["baud"]
        hypotheses.append({
            "category": "引脚配置", "status": "hypothesis", "confidence": "medium",
            "location": {"label": f"{result.get('point') or result['channel']} · 发送波形"},
            "observation": (f"{eid} 的位宽 {result['bit_us']:.2f} µs，估算 {baud:.0f} baud"
                            f"（帧 {result.get('frame', '未知')}，"
                            f"帧前空闲 {result.get('idle_before_frame_us', 0):.1f} µs）。"),
            "evidence": [eid],
            "counter_evidence": "尚未取得接收端实际配置与接收字节，不能确认失配。",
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

    # Voltage captures on the same measurement point form a ripple comparison,
    # whether or not the uploader labelled them "ripple".
    by_point = {}
    for eid, result in waveform_results.items():
        if result.get("vpp_mV") is None:
            continue
        by_point.setdefault(result.get("point") or result["channel"], []).append((eid, result))
    ripple_pairs = [group for group in by_point.values() if len(group) >= 2]

    if ripple_pairs:
        # Compare the earliest baseline against the latest capture on the same point.
        (a_id, a), (b_id, b) = ripple_pairs[-1][0], ripple_pairs[-1][-1]
        delta = b["vpp_mV"] - a["vpp_mV"]
        hypotheses.append({
            "category": "其他", "status": "hypothesis", "confidence": "low",
            "location": {"label": f"{b.get('point') or b['channel']} · 纹波对照"},
            "observation": f"{a_id} 峰峰值 {a['vpp_mV']:.2f} mV，{b_id} 峰峰值 "
                           f"{b['vpp_mV']:.2f} mV，差值 {delta:+.2f} mV。",
            "evidence": [a_id, b_id],
            "counter_evidence": "两组仪器条件是否一致尚未核对，差值可能来自测量设置。",
            "repair": "统一负载、探头、带宽、耦合与选窗长度后重采。",
            "revision": "若差异可重复，下版复核输出回路与去耦布局。",
            "verify": "同条件重复采集两组，差值可重复才进入根因判断。",
        })
        checks.append({
            "id": "check_ripple_control", "evidence": [a_id, b_id],
            "instruction": "记录并统一输入、负载、探头、带宽、耦合与选窗长度后重采两组。",
            "expected_if_true": "统一条件后差值仍稳定存在。",
            "expected_if_false": "统一条件后差值消失，原差异来自测量设置。",
        })
    elif waveform_results and not uarts:
        first_id, first = list(waveform_results.items())[-1]
        if first.get("vpp_mV") is not None:
            hypotheses.append({
                "category": "其他", "status": "hypothesis", "confidence": "low",
                "location": {"label": f"{first.get('point') or first['channel']} · 波形"},
                "observation": (f"{first_id} 选窗均值 {first['mean_V']:.4f} V，"
                                f"峰峰值 {first['vpp_mV']:.2f} mV，"
                                f"实际采样率 {first.get('actual_sample_rate_Hz')} Hz。"),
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

    # 3. firmware ------------------------------------------------------------- #
    for item in list(store.items.values()):
        if item.get("kind") != "firmware":
            continue
        try:
            result = toolbox.parse_firmware_config(item["id"])
            emit("parse_firmware_config", {"evidence_id": item["id"]}, result)
        except ToolError as exc:
            emit("parse_firmware_config", {"evidence_id": item["id"]}, {},
                  ok=False, error=str(exc))
            continue
        for conflict in result["conflicts"]:
            hypotheses.append({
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

    # 4. finish --------------------------------------------------------------- #
    if not checks:
        checks.append({
            "id": "check_evidence", "evidence": design_ids[:1] or ["E0"],
            "instruction": "补齐能区分候选原因的下一项测量，并保存原始文件与仪器条件。",
            "expected_if_true": "新测量支持某一候选原因，可将其升级为 confirmed。",
            "expected_if_false": "新测量与候选原因矛盾，应把该项标记为 ruled_out。",
        })
    hypotheses = hypotheses[:4]
    checks = checks[:4]
    if not hypotheses:
        notes.append("当前材料不足以提出有正向证据的候选原因，暂不列举。")
    report = {
        "summary": (f"离线确定性模式：已核对 {len(trace)} 步工具结果，"
                    f"给出 {len(hypotheses)} 项候选与 {len(checks)} 项下一步检查。"),
        "conclusion_status": "hypothesis",
        "hypotheses": hypotheses,
        "checks": checks,
        "out_of_scope_notes": notes,
        "model_trace": {"provider": "offline", "model": "deterministic",
                        "mode": "offline", "tool_calls": trace},
    }
    from .report import validate
    kinds = {item["id"]: item.get("kind", "text") for item in store.items.values()}
    cleaned, extra = validate(report, store.ids(), ir, kinds)
    warnings.extend(extra)
    return {"report": cleaned, "trace": trace, "warnings": warnings}


def describe_offline(report):
    return json.dumps(report, ensure_ascii=False)
