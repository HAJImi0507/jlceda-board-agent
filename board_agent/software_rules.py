"""Deterministic hardware-software cross-check engine and verified facts builder.

Shared by ``ToolBox.cross_check_interface``, ``offline.py``, and ``mcp_server.py``.
Enforces bind-first semantics (never cross-compares unrelated peripheral instances)
and produces backend-owned ``verified_facts`` and confirmation eligibility flags.
"""
from __future__ import annotations

import re

from .firmware import (
    i2c_instance_label,
    peripheral_instance_label,
    spi_instance_label,
    uart_instance_key,
    uart_instance_label,
)

BAUD_TOLERANCE = 0.05
RATIO_TOLERANCE = 0.06


def _norm_peripheral(peripheral: str | None) -> tuple[str, str]:
    """Normalize peripheral argument to ``(family, canonical_label)``."""
    raw = str(peripheral or "").strip()
    if not raw or raw.lower() == "auto":
        return "auto", "AUTO"
    u_lbl = uart_instance_label(raw)
    if u_lbl:
        return "uart", u_lbl
    if re.search(r"\b(?:uart|usart|serial|串口)\b", raw, re.I):
        return "uart", "UART"
    i_lbl = i2c_instance_label(raw)
    if i_lbl:
        return "i2c", i_lbl
    if re.search(r"\b(?:i2c|iic)\b|i²c", raw, re.I):
        return "i2c", "I2C"
    s_lbl = spi_instance_label(raw)
    if s_lbl:
        return "spi", s_lbl
    if re.search(r"\bspi\b", raw, re.I):
        return "spi", "SPI"
    if re.search(r"\b(?:rcc|clk|clock|sysclk|pll|pwm|tim\d*|时钟)\b", raw, re.I):
        return "clock", "RCC"
    if re.search(r"\b(?:reset|nrst|boot|wdt|iwdg|wwdg|bor|brownout|复位|看门狗|欠压)\b", raw, re.I):
        return "reset", "RESET"
    if re.search(r"\b(?:hardfault|memmanage|busfault|usagefault|fault|panic|crash|死机|崩溃)\b", raw, re.I):
        return "fault", "FAULT"
    if re.search(r"\b(?:nvic|irq|isr|中断)\b", raw, re.I):
        return "irq", "NVIC"
    if re.search(r"\bdma\d*\b", raw, re.I):
        return "dma", "DMA"
    if re.search(r"\b(?:gpio|pin|引脚)\b", raw, re.I):
        return "gpio", "GPIO"
    lbl = peripheral_instance_label(raw)
    if lbl:
        fam = (
            "i2c" if lbl.startswith("I2C")
            else ("spi" if lbl.startswith("SPI")
                  else ("uart" if "UART" in lbl else "other"))
        )
        return fam, lbl
    return "other", raw.upper()


def _infer_wave_uart_inst(eid: str, wave_res: dict, store_items: dict,
                          pin_to_uart: dict[str, tuple[str, int]]) -> tuple[str, int] | None:
    item = store_items.get(eid) or {}
    candidates = (wave_res.get("point"), wave_res.get("channel"), item.get("name"))
    for text in candidates:
        inst = uart_instance_key(text)
        if inst:
            return inst
    for text in candidates:
        for pin_tok in re.findall(r"(?<![A-Z0-9])(P[A-G]\d{1,2})(?![0-9])", str(text or "").upper()):
            if pin_tok in pin_to_uart:
                return pin_to_uart[pin_tok]
    return None


def _build_pin_to_uart_map(firmware_analyses: dict[str, dict]) -> dict[str, tuple[str, int]]:
    out: dict[str, tuple[str, int]] = {}
    for fr in firmware_analyses.values():
        for pin_name, rec in (fr.get("pins") or {}).items():
            fw_cfg = rec.get("firmware") or {}
            sig = " ".join(str(fw_cfg.get(k) or "") for k in ("Signal", "Alternate", "Mode", "GPIO_Label"))
            inst = uart_instance_key(sig)
            if inst:
                out[pin_name.upper()] = inst
    return out


def _infer_wave_i2c_inst(eid: str, wave_res: dict, store_items: dict) -> str | None:
    item = store_items.get(eid) or {}
    for text in (wave_res.get("point"), wave_res.get("scl_channel"), wave_res.get("sda_channel"),
                 wave_res.get("channel"), item.get("name")):
        lbl = i2c_instance_label(text)
        if lbl:
            return lbl
    return None


def _infer_wave_spi_inst(eid: str, wave_res: dict, store_items: dict) -> str | None:
    item = store_items.get(eid) or {}
    for text in (wave_res.get("point"), wave_res.get("sclk_channel"), wave_res.get("cs_channel"),
                 wave_res.get("data_channel"), wave_res.get("channel"), item.get("name")):
        lbl = spi_instance_label(text)
        if lbl:
            return lbl
    return None


def _sw_retests_for(store_items: dict, family: str, target_label: str) -> list[tuple[str, dict]]:
    out = []
    tgt_up = str(target_label or "").upper()
    tgt_has_inst = bool(re.search(r"\d+$", tgt_up))
    for eid, item in store_items.items():
        if item.get("kind") != "retest" or item.get("verified") is not True:
            continue
        d = item.get("detail") or {}
        if d.get("metric") != "sw_retest":
            continue
        pt = str(d.get("point") or "").upper()
        pf, pl = _norm_peripheral(pt)
        pl_has_inst = bool(re.search(r"\d+$", pl))
        # Reject explicit cross-instance mismatch (e.g. I2C2 retest cannot confirm I2C1)
        if tgt_has_inst and pl_has_inst and pl != tgt_up:
            continue
        if pf == family or (tgt_up and tgt_up in pt) or family == "auto":
            out.append((eid, d))
    return out


def _uart_retests(store_items: dict) -> list[tuple[str, dict]]:
    out = []
    for eid, item in store_items.items():
        if item.get("kind") != "retest" or item.get("verified") is not True:
            continue
        d = item.get("detail") or {}
        if d.get("metric") == "uart_rx":
            out.append((eid, d))
    return out


def cross_check(
    peripheral: str,
    *,
    firmware_analyses: dict[str, dict],
    runtime_analyses: dict[str, dict],
    waveform_analyses: dict[str, dict],
    store_items: dict[str, dict],
    ir=None,
    board: str | None = None,
    device_ref: str | None = None,
    fact_counter: list[int] | None = None,
) -> dict:
    """Run deterministic cross-evidence rules for one peripheral or domain."""
    counter = fact_counter if fact_counter is not None else [0]

    def next_fact(ftype: str, evidence_ids: list[str], value, unit: str = "",
                  *, target: dict | None = None, trust: str = "physical_measured") -> dict:
        counter[0] += 1
        return {
            "fact_id": f"F{counter[0]}",
            "type": ftype,
            "evidence_ids": list(dict.fromkeys(evidence_ids)),
            "target": target or {"peripheral": target_label, **({"board": board} if board else {})},
            "value": value,
            "unit": unit,
            "trust_level": trust,
            "quality": "valid",
            "analysis_version": "1",
        }

    family, target_label = _norm_peripheral(peripheral)
    findings: list[dict] = []
    facts: list[dict] = []

    pin_to_uart = _build_pin_to_uart_map(firmware_analyses)
    valid_waves = {
        eid: w for eid, w in waveform_analyses.items()
        if isinstance(w, dict) and not w.get("missing_units")
    }

    # ------------------------------------------------------------------ #
    # 1. I2C Address Shift & Open-Drain Mode Cross-Check (Case D core)
    # ------------------------------------------------------------------ #
    if family in ("i2c", "auto"):
        i2c_waves = [(eid, w) for eid, w in valid_waves.items() if w.get("task") == "i2c"]
        hal_calls = []
        for fid, fr in firmware_analyses.items():
            for call in fr.get("i2c_calls") or ():
                if target_label.startswith("I2C") and call.get("instance") != target_label:
                    continue
                hal_calls.append((fid, call))

        # Check I2C open-drain vs push-pull conflict from firmware
        for fid, fr in firmware_analyses.items():
            for mc in fr.get("mode_conflicts") or ():
                f_mode = next_fact(
                    "fw_gpio_mode_conflict", [fid],
                    f"{mc['pin']}={mc['mode']}", trust="static_intent",
                    target={"peripheral": target_label, "pin": mc["pin"]},
                )
                facts.append(f_mode)
                sw_locs = [mc["source"]] if mc.get("source") else []
                findings.append({
                    "rule_id": "FW_GPIO_I2C_PUSH_PULL",
                    "category": "引脚配置",
                    "target": mc["pin"],
                    "result": "conflict",
                    "facts": [f_mode],
                    "fact_ids": [f_mode["fact_id"]],
                    "evidence_ids": [fid],
                    "software_locations": sw_locs,
                    "alternatives": ["引脚网络命名可能与实际复用外设不一致", "板载固件版本可能与上传源码不一致"],
                    "missing": ["measured_i2c_waveform", "controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"固件 {fid} 将 I²C 引脚 {mc['pin']} 配为推挽模式 {mc['mode']}，"
                        "而 I²C 开漏总线要求使用开漏模式（GPIO_MODE_AF_OD），否则易产生高低电平争抢或拉死总线。"
                    ),
                    "repair": f"将 {mc['pin']} 初始化改为 GPIO_MODE_AF_OD 并核对外部上拉电阻后重测 SCL/SDA 波形。",
                    "revision": "在 .ioc 与 GPIO 初始化模板中强制 I²C 引脚采用 AF_OD 模式。",
                    "verify": "改配开漏后重抓 SCL/SDA 波形，电平摆幅与 ACK 应恢复正常。",
                })

        # Check HAL 8-bit address shift mismatch against decoded I2C waveform (strict instance binding)
        for eid_w, w in i2c_waves:
            nacks = list(w.get("address_nacks") or ())
            acks = list(w.get("address_acks") or ())
            if not nacks and not acks:
                continue
            w_inst = _infer_wave_i2c_inst(eid_w, w, store_items)
            if target_label.startswith("I2C") and w_inst and w_inst != target_label:
                continue
            for fid, call in hal_calls:
                if call.get("api_address_format") != "8bit_shifted":
                    continue
                if call.get("has_left_shift"):
                    continue
                c_inst = call.get("instance")
                # Enforce bind-first: refuse cross-instance comparison (e.g. I2C1 firmware vs I2C2 wave)
                if w_inst and c_inst and w_inst != c_inst:
                    continue
                eff_inst = c_inst or w_inst or "I2C1"
                # Skip 10-bit addressing mode (not 7-bit/8-bit shift bug)
                i2c_cfg = (firmware_analyses.get(fid) or {}).get("i2c_configs", {}).get(eff_inst) or {}
                if "10BIT" in str((i2c_cfg.get("AddressingMode") or {}).get("value") or "").upper():
                    continue
                arg_val = call.get("address_arg")
                wire_7 = call.get("expected_wire_7bit")
                # Valid 7-bit I2C addresses are 0x08..0x77; values >= 0x80 are likely already 8-bit shifted!
                if arg_val is None or not (0x08 <= arg_val <= 0x77) or not wire_7:
                    continue
                intended_7 = f"0x{arg_val:02X}"
                is_cond_call = call.get("resolution") == "conditional"
                # Classic HAL shift bug: code passes 0x50 without << 1; wire sees 0x28 NACK!
                if wire_7 in nacks and intended_7 not in nacks and intended_7 not in acks:
                    f_fw = next_fact(
                        "fw_i2c_address_arg", [fid],
                        {"api": call["api"], "arg": intended_7, "has_shift": False, "wire_7bit": wire_7},
                        trust="static_intent",
                        target={"peripheral": eff_inst},
                    )
                    f_wave = next_fact(
                        "i2c_address_nack", [eid_w], wire_7,
                        target={"peripheral": eff_inst, "point": w.get("point") or w.get("scl_channel")},
                    )
                    facts.extend([f_fw, f_wave])
                    ev_ids = [eid_w, fid]
                    rt_hits = []
                    for rid, rt in runtime_analyses.items():
                        for ev in rt.get("i2c_events") or ():
                            ev_inst = ev.get("instance")
                            if ev_inst and eff_inst and ev_inst != eff_inst:
                                continue
                            if ev.get("result") == "NACK":
                                rt_hits.append(rid)
                                break
                    ev_ids.extend(rt_hits)

                    # Controlled sw_retest MUST bind capture_sha256 to a matching-instance ACK after-waveform!
                    confirmed = False
                    retest_ev = None
                    ack_waves = [
                        (ew2, w2) for ew2, w2 in i2c_waves
                        if ew2 != eid_w
                        and intended_7 in (w2.get("address_acks") or ())
                        and (not eff_inst or not _infer_wave_i2c_inst(ew2, w2, store_items)
                             or _infer_wave_i2c_inst(ew2, w2, store_items) == eff_inst)
                    ]
                    if not is_cond_call:
                        for r_eid, rd in _sw_retests_for(store_items, "i2c", eff_inst):
                            bound_sha = rd.get("capture_sha256")
                            if rd.get("only_target_changed") is True and rd.get("passed") is True and bound_sha:
                                matched_after = [
                                    ew2 for ew2, _ in ack_waves
                                    if (store_items.get(ew2) or {}).get("sha256") == bound_sha
                                ]
                                if matched_after:
                                    confirmed = True
                                    retest_ev = (r_eid, matched_after[0])
                                    f_ret = next_fact(
                                        "i2c_retest_ack_recovered", [r_eid, matched_after[0]],
                                        intended_7, trust="controlled_retest",
                                        target={"peripheral": eff_inst},
                                    )
                                    facts.append(f_ret)
                                    ev_ids.extend([r_eid, matched_after[0]])
                                    break

                    sw_loc = dict(call["source"])
                    sw_loc.update({"peripheral": eff_inst, "field": "DevAddress"})
                    if confirmed and retest_ev:
                        findings.append({
                            "rule_id": "FW_I2C_ADDRESS_SHIFT",
                            "category": "驱动与协议",
                            "target": eff_inst,
                            "result": "conflict",
                            "facts": [f_fw, f_wave],
                            "fact_ids": [f["fact_id"] for f in facts[-3:]],
                            "evidence_ids": list(dict.fromkeys(ev_ids)),
                            "software_locations": [sw_loc],
                            "alternatives": ["若更换硬件或从机地址脚电平同步改变，则需重新单变量验证"],
                            "missing": [],
                            "eligible_for_confirmation": True,
                            "observation": (
                                f"故障波形 {eid_w} 解码到主机向 7-bit 地址 {wire_7} 发起事务并收到 NACK；"
                                f"固件 {fid} 调用 {call['api']} 时直接传入未左移参数 {call['address_expr']}（{intended_7}），"
                                f"按 STM32 HAL 8-bit 地址约定实际发到总线上正是 {wire_7}。"
                                f"仅修正地址左移后的受控复测 {retest_ev[0]} 与新波形 {retest_ev[1]} 已恢复为 {intended_7} ACK，闭环确认。"
                            ),
                            "repair": f"本板固件已将 {call['api']} 地址参数改为 ({intended_7} << 1) 并验证恢复，无需改动硬件。",
                            "revision": "在驱动头文件中统一区分 7-bit 器件地址常量与 HAL 8-bit 宏（ADDR_7BIT << 1）。",
                            "verify": f"长时连续读写 {intended_7} 目标寄存器零 NACK 即归档。",
                        })
                    else:
                        findings.append({
                            "rule_id": "FW_I2C_ADDRESS_SHIFT",
                            "category": "驱动与协议",
                            "target": eff_inst,
                            "result": "conflict",
                            "facts": [f_fw, f_wave],
                            "fact_ids": [f_fw["fact_id"], f_wave["fact_id"]],
                            "evidence_ids": list(dict.fromkeys(ev_ids)),
                            "software_locations": [sw_loc],
                            "alternatives": [
                                "板上实际烧录固件版本可能与上传源码不同",
                                "目标从机实际硬件地址脚（A0/A1/AD0）电平或供电状态可能异常",
                            ],
                            "missing": ["controlled_sw_retest_with_after_waveform"],
                            "eligible_for_confirmation": False,
                            "observation": (
                                f"波形 {eid_w} 解码到总线实际发出的 7-bit 地址为 {wire_7} 且收到 NACK；"
                                f"固件 {fid}（{sw_loc.get('function') or sw_loc['file']}:L{sw_loc['line_start']}）"
                                f"调用 {call['api']} 时传入未左移地址参数 {call['address_expr']}（{intended_7}），"
                                f"STM32 HAL 要求 8-bit 左移地址，直接传 {intended_7} 会被右移一位发送为 {wire_7}。"
                            ),
                            "repair": f"保持硬件供电与接线不变，仅将 {call['api']} 的地址参数修改为 ({intended_7} << 1) 后重抓 SCL/SDA 波形复测。",
                            "revision": "在 I²C 驱动接口显式注释地址位宽，并用编译期宏统一转换 7-bit → 8-bit。",
                            "verify": f"仅修改地址左移后重抓 SCL/SDA 波形，解码地址应变为 {intended_7} 且第 9 拍返回 ACK。",
                        })

    # ------------------------------------------------------------------ #
    # 2. Clock Tree Scaling & UART Instance Cross-Check (Case E core)
    # ------------------------------------------------------------------ #
    if family in ("clock", "uart", "auto"):
        uart_waves = [(eid, w) for eid, w in valid_waves.items() if w.get("baud")]
        pwm_or_freq_waves = [
            (eid, w) for eid, w in valid_waves.items()
            if w.get("estimated_freq_Hz") and not w.get("baud") and w.get("task") != "i2c"
        ]

        # Collect declared SYSCLK from firmware & reported SYSCLK from runtime logs
        fw_sysclk = None
        fw_sysclk_fid = None
        fw_sysclk_src = None
        for fid, fr in firmware_analyses.items():
            cp = fr.get("clock_params") or {}
            entry = cp.get("sysclk_hz") or cp.get("sysclk_hz_estimated")
            if entry and entry.get("value"):
                fw_sysclk = int(entry["value"])
                fw_sysclk_fid = fid
                fw_sysclk_src = entry.get("source")
                break

        rt_sysclk = None
        rt_sysclk_rid = None
        for rid, rt in runtime_analyses.items():
            for clk in rt.get("clocks_reported") or ():
                if clk.get("field") == "sysclk_hz" and clk.get("hz"):
                    rt_sysclk = int(clk["hz"])
                    rt_sysclk_rid = rid
                    break

        # Collect firmware UART bauds with instance binding
        fw_bauds = []
        for fid, fr in firmware_analyses.items():
            for b in fr.get("baud") or ():
                if b.get("baud"):
                    fw_bauds.append((
                        fid, b["key"], int(b["baud"]),
                        uart_instance_key(b.get("instance") or b["key"]),
                        b.get("source"),
                    ))

        # Pair each UART waveform with its bound firmware baud
        uart_ratios = []
        for eid_w, w in uart_waves:
            w_inst = _infer_wave_uart_inst(eid_w, w, store_items, pin_to_uart)
            if target_label.startswith(("USART", "LPUART")):
                tgt_key = uart_instance_key(target_label)
                if w_inst is not None and w_inst != tgt_key:
                    continue
            if w_inst is not None:
                matched_fw = [e for e in fw_bauds if e[3] == w_inst]
            else:
                distinct_insts = {e[3] for e in fw_bauds if e[3] is not None}
                distinct_rates = {e[2] for e in fw_bauds}
                matched_fw = [] if (len(distinct_insts) > 1 and len(distinct_rates) > 1) else fw_bauds
            for fid, key, fb, _, src in matched_fw:
                ratio = w["baud"] / fb
                if abs(ratio - 1.0) > BAUD_TOLERANCE:
                    uart_ratios.append((eid_w, w, fid, key, fb, ratio, src))
                    break

        # Clock scaling cross-check: firmware SYSCLK vs runtime SYSCLK and/or UART/PWM ratio
        clock_ratio = (rt_sysclk / fw_sysclk) if (fw_sysclk and rt_sysclk and fw_sysclk > 0) else None
        if clock_ratio is not None and abs(clock_ratio - 1.0) > RATIO_TOLERANCE:
            # Check corroborating physical waveform(s) scaling by the same ratio
            corroborating_waves = []
            for eid_w, w, fid_u, key_u, fb_u, u_ratio, src_u in uart_ratios:
                if abs(u_ratio / clock_ratio - 1.0) <= RATIO_TOLERANCE:
                    corroborating_waves.append((eid_w, "uart", w["baud"], fb_u, u_ratio, fid_u, src_u))
            if corroborating_waves:
                f_fw_clk = next_fact(
                    "fw_declared_sysclk", [fw_sysclk_fid], fw_sysclk, "Hz",
                    trust="static_intent", target={"peripheral": "RCC"},
                )
                f_rt_clk = next_fact(
                    "runtime_reported_sysclk", [rt_sysclk_rid], rt_sysclk, "Hz",
                    trust="runtime_log", target={"peripheral": "RCC"},
                )
                cw = corroborating_waves[0]
                f_u = next_fact(
                    "uart_scaled_baud", [cw[0]], round(cw[2], 1), "baud",
                    target={"peripheral": target_label},
                )
                facts.extend([f_fw_clk, f_rt_clk, f_u])
                ev_ids = [cw[0], fw_sysclk_fid, rt_sysclk_rid, cw[5]]
                sw_locs = []
                if fw_sysclk_src:
                    sw_locs.append({**fw_sysclk_src, "peripheral": "RCC", "field": "SYSCLK"})
                if cw[6]:
                    sw_locs.append({**cw[6], "peripheral": target_label, "field": "BaudRate"})

                # Do NOT claim an extra PWM/frequency waveform is "synchronously scaled" unless its target frequency is known.
                extra_freq_txt = ""
                if pwm_or_freq_waves:
                    peid, pw = pwm_or_freq_waves[0]
                    extra_freq_txt = f"（附注：波形 {peid} 另测得频率 {pw['estimated_freq_Hz']} Hz，未提供对应标称目标频率暂不作偏移佐证）"

                confirmed = False
                retest_ev = None
                orig_u_inst = _infer_wave_uart_inst(cw[0], valid_waves[cw[0]], store_items, pin_to_uart)
                # Look for controlled sw_retest + restored UART waveform matching same instance & configured baud
                restored_uarts = [
                    ew2 for ew2, w2 in uart_waves
                    if ew2 != cw[0]
                    and abs(w2["baud"] / cw[3] - 1.0) <= BAUD_TOLERANCE
                    and (orig_u_inst is None
                         or _infer_wave_uart_inst(ew2, w2, store_items, pin_to_uart) in (None, orig_u_inst))
                ]
                for r_eid, rd in _sw_retests_for(store_items, "clock", "RCC") + _sw_retests_for(store_items, "uart", target_label):
                    bound_sha = rd.get("capture_sha256")
                    if rd.get("only_target_changed") is True and rd.get("passed") is True and bound_sha:
                        matched_after = [
                            ew2 for ew2 in restored_uarts
                            if (store_items.get(ew2) or {}).get("sha256") == bound_sha
                        ]
                        if matched_after:
                            confirmed = True
                            retest_ev = (r_eid, matched_after[0])
                            f_ret = next_fact(
                                "clock_retest_recovered", [r_eid, matched_after[0]],
                                cw[3], "baud", trust="controlled_retest",
                                target={"peripheral": "RCC"},
                            )
                            facts.append(f_ret)
                            ev_ids.extend([r_eid, matched_after[0]])
                            break

                findings.append({
                    "rule_id": "FW_CLOCK_TREE_SCALE_MISMATCH",
                    "category": "固件配置",
                    "target": "RCC",
                    "result": "conflict",
                    "facts": [f_fw_clk, f_rt_clk, f_u],
                    "fact_ids": [f_fw_clk["fact_id"], f_rt_clk["fact_id"], f_u["fact_id"]],
                    "evidence_ids": list(dict.fromkeys(ev_ids)),
                    "software_locations": sw_locs,
                    "alternatives": [
                        "板上实际贴装晶振频率与原理图/固件 HSE_VALUE 不一致",
                        "时钟切换失败回退至 HSI 内部时钟",
                    ],
                    "missing": [] if confirmed else ["controlled_clock_retest_with_after_waveform"],
                    "eligible_for_confirmation": confirmed,
                    "observation": (
                        f"固件 {fw_sysclk_fid} 声明系统时钟 {fw_sysclk / 1e6:g} MHz，但运行记录 {rt_sysclk_rid} 报告实际 "
                        f"SYSCLK={rt_sysclk / 1e6:g} MHz（比例 {clock_ratio:.2f}×）；"
                        f"串口波形 {cw[0]} 实测约 {cw[2]:.0f} baud（配置 {cw[3]} baud，比例 {cw[4]:.2f}×）与之完全吻合{extra_freq_txt}。"
                        + (f"仅修正时钟树后的受控复测 {retest_ev[0]} 与新波形 {retest_ev[1]} 已恢复至 {cw[3]} baud，闭环确认。"
                           if confirmed and retest_ev else "")
                    ),
                    "repair": (
                        "本板固件已修正时钟树配置并通过复测，无需改动硬件。"
                        if confirmed else
                        "核对 SystemClock_Config 中的 PLL 倍频/分频与 HSE_VALUE 宏，仅修正时钟配置后重抓串口与定时波形。"
                    ),
                    "revision": "在启动自检中校验 HSE 就绪与 SystemCoreClock，并在原理图与固件共享晶振频率常量。",
                    "verify": f"修正时钟配置后重测串口位宽应匹配 {cw[3]} baud（误差 ≤5%）且定时输出频率恢复标称值。",
                })

    # ------------------------------------------------------------------ #
    # 3. Runtime Boot Loop / Watchdog vs Power-Rail Brownout (Case F1 vs F2)
    # ------------------------------------------------------------------ #
    if family in ("reset", "auto"):
        reset_waves = [(eid, w) for eid, w in valid_waves.items() if w.get("task") == "reset"]
        rail_dc_waves = [
            (eid, w) for eid, w in valid_waves.items()
            if w.get("task") in ("dc", "ripple")
            and w.get("min_V") is not None and w.get("max_V") is not None
            and re.search(r"(?:3v3|5v|1v8|vdd|vcc|vout|pwr|rail)", str(w.get("point") or w.get("channel") or ""), re.I)
        ]

        # Inspect whether physical waveforms prove rail brownout or rail stability
        brownout_waves = [
            (eid, w) for eid, w in reset_waves if w.get("rail_brownout_detected") is True
        ]
        stable_reset_waves = [
            (eid, w) for eid, w in reset_waves
            if w.get("rail_stable_during_reset") is True and w.get("reset_pulse_count", 0) >= 1
        ]
        stable_rail_only = [
            (eid, w) for eid, w in rail_dc_waves
            if (w.get("max_V", 0) - w.get("min_V", 0)) <= 0.20 and w.get("mean_V", 0) >= 1.5
        ]
        brownout_dc_only = [
            (eid, w) for eid, w in rail_dc_waves
            if w.get("mean_V", 0) >= 1.5 and (
                (w.get("max_V", 0) - w.get("min_V", 0)) >= 0.45
                or w.get("min_V", 99) < w.get("max_V", 0) * 0.82
            )
        ]

        # Branch F1: Hardware power-rail brownout synchronized with reset (only synchronized reset+rail captures)
        all_brownout = list(brownout_waves)
        if not all_brownout and not stable_reset_waves:
            all_brownout = list(brownout_dc_only)
        if all_brownout:
            bw_eid, bw = all_brownout[0]
            nom_v = bw.get("rail_nominal_V") or bw.get("max_V") or bw.get("mean_V")
            min_v = bw.get("rail_min_V") if bw.get("rail_min_V") is not None else bw.get("min_V")
            dip_v = bw.get("rail_dip_near_reset_V") if bw.get("rail_dip_near_reset_V") is not None else (nom_v - min_v)
            rail_lbl = bw.get("rail_channel") or bw.get("point") or bw.get("channel") or "电源轨"
            f_bo = next_fact(
                "power_rail_brownout_dip", [bw_eid],
                {"rail": rail_lbl, "nominal_V": round(nom_v, 3), "min_V": round(min_v, 3), "dip_V": round(dip_v, 3)},
                "V", target={"peripheral": "POWER", "point": rail_lbl},
            )
            facts.append(f_bo)
            ev_ids = [bw_eid]
            sw_locs = []
            bor_note = ""
            for rid, rt in runtime_analyses.items():
                bor_causes = [
                    rc for rc in (rt.get("reset_causes") or ())
                    if any(tok in rc["cause"] for tok in ("BOR", "BROWNOUT", "POR"))
                ]
                if bor_causes or rt.get("boot_count", 0) >= 2:
                    ev_ids.append(rid)
                    if bor_causes:
                        bor_note = f"；运行日志 {rid} 同步记录到欠压/掉电复位标志 {bor_causes[0]['cause']}（重启 {rt.get('boot_count', 0)} 次）"
                        sw_locs.append({
                            "evidence_id": rid, "file": rt["file"],
                            "line_start": bor_causes[0]["line"], "line_end": bor_causes[0]["line"],
                            "peripheral": "RESET",
                        })
                    break
            findings.append({
                "rule_id": "HW_BROWNOUT_POWER_DROP",
                "category": "设计缺陷",
                "target": rail_lbl,
                "result": "conflict",
                "facts": [f_bo],
                "fact_ids": [f_bo["fact_id"]],
                "evidence_ids": list(dict.fromkeys(ev_ids)),
                "software_locations": sw_locs,
                "alternatives": [
                    "外部实验室电源限流偏低或线损过大也可能导致带载压降",
                    "后级存在间歇性过流外设（如射频突发发射、电机/继电器浪涌）拉垮供电轨",
                ],
                "missing": ["power_supply_load_step_retest"],
                "eligible_for_confirmation": False,
                "observation": (
                    f"波形 {bw_eid} 实测复位期间供电轨 {rail_lbl} 从标称 {nom_v:.2f} V 跌落至最低 {min_v:.2f} V"
                    f"（压降 {dip_v:.2f} V）{bor_note}，表明反复重启的直接诱因是硬件供电带载跌落/欠压掉电（BOR），"
                    "而非单纯软件看门狗复位。"
                ),
                "repair": "优先检查电源输入限流、Buck 电感饱和电流与输出储能电容容值/ESR，并在外设突发负载前加测输入电流。",
                "revision": "按峰值脉冲电流复核 Buck/LDO 带载余量，在近端增加低 ESR 储能电容并优化电源走线宽度。",
                "verify": "补强供电储能/电源能力后同步重抓电源轨与 NRST 波形，带载跌落 <150 mV 且连续运行无欠压重启。",
            })

        # Branch F2: Software watchdog reset loop with stable power rail
        wdt_rt_hits = []
        for rid, rt in runtime_analyses.items():
            wdt_causes = [
                rc for rc in (rt.get("reset_causes") or ())
                if any(tok in rc["cause"] for tok in ("IWDG", "WWDG", "WDT"))
            ]
            if rt.get("boot_count", 0) >= 2 and wdt_causes:
                wdt_rt_hits.append((rid, rt, wdt_causes[0]))

        if wdt_rt_hits and not all_brownout:
            rid, rt, first_wdt = wdt_rt_hits[0]
            f_rst = next_fact(
                "runtime_wdt_reset_loop", [rid],
                {
                    "boot_count": rt["boot_count"],
                    "cause": first_wdt["cause"],
                    "period_ms": rt.get("boot_period_ms"),
                },
                trust="runtime_log", target={"peripheral": "RESET"},
            )
            facts.append(f_rst)
            ev_ids = [rid]
            fact_ids = [f_rst["fact_id"]]
            sw_locs = [{
                "evidence_id": rid, "file": rt["file"],
                "line_start": first_wdt["line"], "line_end": first_wdt["line"],
                "peripheral": "WDT",
            }]
            # Attach firmware watchdog config / refresh location if uploaded
            for fid, fr in firmware_analyses.items():
                wcfg = fr.get("watchdog_config") or {}
                if wcfg.get("reload") or wcfg.get("refresh_calls"):
                    ev_ids.append(fid)
                    src = (wcfg.get("reload") or {}).get("source") or (
                        wcfg["refresh_calls"][0]["source"] if wcfg.get("refresh_calls") else None
                    )
                    if src:
                        sw_locs.append({**src, "peripheral": "IWDG", "field": "Watchdog"})
                    break

            rail_txt = ""
            stable_wave_id = None
            if stable_reset_waves:
                sw_eid, sw_w = stable_reset_waves[0]
                stable_wave_id = sw_eid
                ev_ids.append(sw_eid)
                f_rail = next_fact(
                    "power_rail_stable_during_reset", [sw_eid],
                    {
                        "rail": sw_w.get("rail_channel"),
                        "nominal_V": sw_w.get("rail_nominal_V"),
                        "min_V": sw_w.get("rail_min_V"),
                        "reset_pulses": sw_w.get("reset_pulse_count"),
                        "reset_period_ms": sw_w.get("reset_period_ms"),
                    },
                    target={"peripheral": "RESET", "point": sw_w.get("rail_channel") or "NRST"},
                )
                facts.append(f_rail)
                fact_ids.append(f_rail["fact_id"])
                p_str = f"、周期约 {sw_w['reset_period_ms']:.0f} ms" if sw_w.get("reset_period_ms") else ""
                rail_txt = (
                    f"；同步波形 {sw_eid} 证实复位期间电源轨 {sw_w.get('rail_channel')} 保持平稳"
                    f"（标称 {sw_w['rail_nominal_V']:.2f} V，最低 {sw_w['rail_min_V']:.2f} V，NRST 脉冲 {sw_w['reset_pulse_count']} 次{p_str}），"
                    "已排除硬件供电跌落导致的欠压复位"
                )
            elif stable_rail_only:
                sr_eid, sr_w = stable_rail_only[0]
                stable_wave_id = sr_eid
                ev_ids.append(sr_eid)
                f_rail = next_fact(
                    "power_rail_stable", [sr_eid],
                    {"mean_V": round(sr_w["mean_V"], 3), "vpp_mV": round(sr_w["vpp_mV"], 1)},
                    target={"peripheral": "RESET", "point": sr_w.get("point") or sr_w.get("channel")},
                )
                facts.append(f_rail)
                fact_ids.append(f_rail["fact_id"])
                rail_txt = (
                    f"；电源轨波形 {sr_eid} 实测平稳（均值 {sr_w['mean_V']:.2f} V，峰峰值 {sr_w['vpp_mV']:.0f} mV），"
                    "不支持供电跌落假说"
                )

            # Controlled sw_retest confirmation: requires NRST released (not stuck low), sufficient observation window,
            # stable rail, 0 reset pulses, and explicit capture_sha256 binding!
            confirmed = False
            retest_ev = None
            orig_period_ms = None
            if stable_reset_waves:
                orig_period_ms = stable_reset_waves[0][1].get("reset_period_ms")
            if orig_period_ms is None:
                orig_period_ms = rt.get("boot_period_ms")
            min_after_window_ms = (orig_period_ms * 1.5) if orig_period_ms else 0.0
            clean_after_waves = [
                ew2 for ew2, w2 in reset_waves
                if ew2 != stable_wave_id
                and w2.get("reset_pulse_count", 0) == 0
                and w2.get("nrst_released") is True
                and not w2.get("nrst_stuck_low")
                and not w2.get("rail_brownout_detected")
                and float(w2.get("window_duration_ms") or 0.0) >= min_after_window_ms
            ]
            for r_eid, rd in _sw_retests_for(store_items, "reset", "RESET"):
                bound_sha = rd.get("capture_sha256")
                if rd.get("only_target_changed") is True and rd.get("passed") is True and bound_sha:
                    matched_after = [
                        ew2 for ew2 in clean_after_waves
                        if (store_items.get(ew2) or {}).get("sha256") == bound_sha
                    ]
                    if matched_after and stable_wave_id is not None:
                        confirmed = True
                        retest_ev = (r_eid, matched_after[0])
                        f_ret = next_fact(
                            "wdt_retest_no_reset", [r_eid, matched_after[0]],
                            {"reset_pulse_count": 0}, trust="controlled_retest",
                            target={"peripheral": "RESET"},
                        )
                        facts.append(f_ret)
                        fact_ids.append(f_ret["fact_id"])
                        ev_ids.extend([r_eid, matched_after[0]])
                        break

            period_txt = f"（日志间隔约 {rt['boot_period_ms']:.0f} ms）" if rt.get("boot_period_ms") else ""
            findings.append({
                "rule_id": "FW_WATCHDOG_RESET_LOOP",
                "category": "运行逻辑",
                "target": "RESET",
                "result": "conflict",
                "facts": [f_rst],
                "fact_ids": fact_ids,
                "evidence_ids": list(dict.fromkeys(ev_ids)),
                "software_locations": sw_locs,
                "alternatives": [
                    "若存在未捕获到的极短微秒级电源毛刺或外部复位芯片干扰，需提高采样率复核",
                    "需确认启动时已清除历史 RCC_CSR 标志以防旧复位位残留",
                ],
                "missing": [] if confirmed else (
                    ["controlled_sw_retest_with_after_waveform"] if stable_wave_id else ["power_rail_waveform", "controlled_retest"]
                ),
                "eligible_for_confirmation": confirmed,
                "observation": (
                    f"运行日志 {rid} 记录到 {rt['boot_count']} 次重启{period_txt}且包含看门狗复位标志 {first_wdt['cause']}"
                    f"{rail_txt}，优先指向软件任务阻塞、死循环或喂狗超时。"
                    + (f"仅修复软件阻塞/喂狗逻辑后的受控复测 {retest_ev[0]} 与新波形 {retest_ev[1]} 已证实连续运行 0 次复位，闭环确认。"
                       if confirmed and retest_ev else "")
                ),
                "repair": (
                    "本板固件已消除阻塞并恢复正常喂狗，无需改动电源或复位硬件。"
                    if confirmed else
                    "排查主循环/中断中的死等阻塞点与 IWDG 喂狗周期配置；仅修改该软件路径后重抓 NRST+电源轨波形复测。"
                ),
                "revision": "启动读取 RCC_CSR 后及时调用 __HAL_RCC_CLEAR_RESET_FLAGS()，并为阻塞外设等待增加硬超时上限。",
                "verify": "单变量消除阻塞后连续运行超过 5 倍看门狗周期，NRST 无周期脉冲且串口无重复 BOOT。",
            })

    # ------------------------------------------------------------------ #
    # 4. Cortex-M HardFault / ESP32 Panic + .map Symbol Resolution
    # ------------------------------------------------------------------ #
    if family in ("fault", "auto"):
        for rid, rt in runtime_analyses.items():
            cm = rt.get("cortex_m_fault")
            if cm and (cm.get("flags") or cm.get("pc_hex")):
                flag_names = [f"{fl['reg']}.{fl['bit']}" for fl in (cm.get("flags") or ())]
                syms = cm.get("resolved_symbols") or []
                f_hf = next_fact(
                    "cortex_m_fault_decoded", [rid] + [s["map_evidence_id"] for s in syms],
                    {
                        "fault_classes": cm.get("fault_classes"),
                        "flags": flag_names,
                        "pc": cm.get("pc_hex"),
                        "fault_address": cm.get("fault_address"),
                        "symbols": [f"{s['role']}={s['symbol']}{s['offset_hex']}" for s in syms],
                    },
                    trust="runtime_log", target={"peripheral": "CPU"},
                )
                facts.append(f_hf)
                ev_ids = list(dict.fromkeys([rid] + [s["map_evidence_id"] for s in syms]))
                reg_lines = rt.get("register_lines") or {}
                first_ln = min(reg_lines.values()) if reg_lines else 1
                sw_locs = [{
                    "evidence_id": rid, "file": rt["file"],
                    "line_start": first_ln, "line_end": first_ln,
                    "peripheral": "CPU", "field": "CFSR/PC",
                }]
                sym_txt = (
                    "，经符号表反查命中 " + "、".join(f"{s['role']}→{s['symbol']}({s['offset_hex']})" for s in syms)
                    + "（.map 仅含函数区间，不含源码行号）"
                    if syms else "（未上传 .map 符号表，暂无法将 PC/LR 映射至具体函数名）"
                )
                addr_txt = f"，故障地址 {cm['fault_address_source']}={cm['fault_address']}" if cm.get("fault_address") else ""
                exc_txt = f"，异常前处于 {cm['exc_return_mode']}" if cm.get("exc_return_mode") else ""
                findings.append({
                    "rule_id": "FW_HARDFAULT_CONTEXT",
                    "category": "运行逻辑",
                    "target": "CPU",
                    "result": "conflict",
                    "facts": [f_hf],
                    "fact_ids": [f_hf["fact_id"]],
                    "evidence_ids": ev_ids,
                    "software_locations": sw_locs,
                    "alternatives": [
                        "硬件电源瞬态跌落、Flash 读等待周期不足或 EMI 干扰也可能诱发指令/总线异常",
                        "若 .map 文件与板上烧录固件非同一构建，符号反查结果可能偏移",
                    ],
                    "missing": ([] if syms else ["symbol_map"]) + ["controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"崩溃日志 {rid} 确定性解码出 Cortex-M 异常（{'/'.join(cm.get('fault_classes') or ['HardFault'])}）："
                        f"置位 {', '.join(flag_names) or '见寄存器'}，PC={cm.get('pc_hex') or '未知'}"
                        f"{addr_txt}{exc_txt}{sym_txt}。"
                    ),
                    "repair": "优先对照异常类型与命中函数排查空指针/越界访问、栈溢出、非对齐访问或未开外设时钟。",
                    "revision": "在 HardFault_Handler 中固化 CFSR/HFSR/MMFAR/BFAR/PC/LR 与构建版本号输出，保留对应发布 .map 归档。",
                    "verify": "修复疑似越界/指针/栈大小问题后单变量复测，长时运行不再触发 HardFault。",
                })

            esp = rt.get("esp32_fault")
            if esp and esp.get("panics"):
                p0 = esp["panics"][0]
                syms = esp.get("resolved_symbols") or []
                f_esp = next_fact(
                    "esp32_panic_decoded", [rid] + [s["map_evidence_id"] for s in syms],
                    {
                        "core": p0["core"], "reason": p0["reason"],
                        "excvaddr": esp.get("excvaddr"), "pc": esp.get("pc_hex"),
                        "backtrace_depth": len(esp.get("backtrace") or ()),
                    },
                    trust="runtime_log", target={"peripheral": "CPU"},
                )
                facts.append(f_esp)
                ev_ids = list(dict.fromkeys([rid] + [s["map_evidence_id"] for s in syms]))
                sw_locs = [{
                    "evidence_id": rid, "file": rt["file"],
                    "line_start": p0["line"], "line_end": p0["line"],
                    "peripheral": "CPU", "field": "GuruMeditation",
                }]
                addr_txt = f"，EXCVADDR={esp['excvaddr']}" if esp.get("excvaddr") else ""
                bt_txt = f"，含 {len(esp['backtrace'])} 层 Backtrace" if esp.get("backtrace") else ""
                findings.append({
                    "rule_id": "FW_HARDFAULT_CONTEXT",
                    "category": "运行逻辑",
                    "target": "CPU",
                    "result": "conflict",
                    "facts": [f_esp],
                    "fact_ids": [f_esp["fact_id"]],
                    "evidence_ids": ev_ids,
                    "software_locations": sw_locs,
                    "alternatives": ["PSRAM/Flash 电源纹波或焊接虚焊亦可能触发 LoadProhibited/InstrFetchProhibited"],
                    "missing": ["controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"运行日志 {rid} 解析到 ESP32 Core {p0['core']} Panic（{p0['reason']}），"
                        f"PC={esp.get('pc_hex') or '未知'}{addr_txt}{bt_txt}。"
                    ),
                    "repair": "结合 EXCVADDR（如 0x00000000 多为空指针解引用）与 Backtrace 地址排查对应任务/驱动。",
                    "revision": "归档每次发布的 .elf/.map 符号表并开启任务栈水位监测。",
                    "verify": "单变量修复异常路径后复测连续运行不再出现 Guru Meditation Error。",
                })

    # ------------------------------------------------------------------ #
    # 5. SPI CPOL/CPHA & Premature CS Deassertion Cross-Check
    # ------------------------------------------------------------------ #
    if family in ("spi", "auto"):
        spi_waves = [(eid, w) for eid, w in valid_waves.items() if w.get("task") == "spi"]
        fw_spi_cfgs = []
        fw_spi_cs_hazards = []
        for fid, fr in firmware_analyses.items():
            for inst, scfg in (fr.get("spi_configs") or {}).items():
                if target_label.startswith("SPI") and inst != target_label:
                    continue
                fw_spi_cfgs.append((fid, inst, scfg))
            for hz in fr.get("spi_cs_hazards") or ():
                if target_label.startswith("SPI") and hz.get("instance") != target_label:
                    continue
                fw_spi_cs_hazards.append((fid, hz))

        # 5a. Premature CS deassertion (strict instance matching + capture_sha256 + CS actually asserted)
        premature_waves = [
            (eid, w) for eid, w in spi_waves
            if w.get("cs_premature_deassert") is True
            and (not target_label.startswith("SPI")
                 or _infer_wave_spi_inst(eid, w, store_items) in (None, target_label))
        ]
        if premature_waves or fw_spi_cs_hazards:
            ev_ids: list[str] = []
            sw_locs: list[dict] = []
            fact_ids: list[str] = []
            pw_inst = _infer_wave_spi_inst(premature_waves[0][0], premature_waves[0][1], store_items) if premature_waves else None
            matched_fw_hz = [
                (fid, hz) for fid, hz in fw_spi_cs_hazards
                if not (pw_inst and hz.get("instance") and pw_inst != hz.get("instance"))
            ]
            inst_lbl = (
                (matched_fw_hz[0][1].get("instance") if matched_fw_hz else None)
                or pw_inst
                or (target_label if target_label.startswith("SPI") else "SPI")
            )
            obs_parts: list[str] = []
            if premature_waves:
                pw_eid, pw = premature_waves[0]
                ev_ids.append(pw_eid)
                f_cs_w = next_fact(
                    "spi_cs_premature_deassert", [pw_eid],
                    {
                        "cs_channel": pw.get("cs_channel"),
                        "sclk_pulses_with_cs_high": pw.get("sclk_pulses_with_cs_high", 0),
                    },
                    target={"peripheral": inst_lbl, "point": pw.get("cs_channel") or "SPI_CS"},
                )
                facts.append(f_cs_w)
                fact_ids.append(f_cs_w["fact_id"])
                obs_parts.append(
                    f"波形 {pw_eid} 实测 SPI 片选 {pw.get('cs_channel') or 'CS'} 提前拉高"
                    f"（CS 为高期间仍有 {pw.get('sclk_pulses_with_cs_high', 0)} 个 SCLK 脉冲）"
                )
            if matched_fw_hz:
                hz_fid, hz = matched_fw_hz[0]
                ev_ids.append(hz_fid)
                f_cs_fw = next_fact(
                    "fw_spi_async_cs_hazard", [hz_fid],
                    {"api": hz["api"], "cs_pin": hz["cs_pin"]},
                    trust="static_intent", target={"peripheral": inst_lbl},
                )
                facts.append(f_cs_fw)
                fact_ids.append(f_cs_fw["fact_id"])
                sw_locs.append({**hz["source"], "peripheral": inst_lbl, "field": "CS_Timing"})
                obs_parts.append(
                    f"固件 {hz_fid}（{hz['source'].get('function') or hz['source']['file']}:L{hz['source']['line_start']}–L{hz['source']['line_end']}）"
                    f"在异步调用 {hz['api']} 后未等待传输完成回调即直接拉高软件片选 {hz['cs_pin']}"
                )

            confirmed = False
            retest_ev = None
            is_cond_hz = bool(matched_fw_hz and matched_fw_hz[0][1].get("resolution") == "conditional")
            if premature_waves and not is_cond_hz:
                pw_eid0 = premature_waves[0][0]
                clean_spi = [
                    ew2 for ew2, w2 in spi_waves
                    if ew2 != pw_eid0
                    and w2.get("cs_premature_deassert") is False
                    and not w2.get("cs_never_asserted")
                    and w2.get("cs_window_count", 0) >= 1
                    and w2.get("sclk_pulse_count", 0) >= 8
                    and (not pw_inst or _infer_wave_spi_inst(ew2, w2, store_items) in (None, pw_inst))
                ]
                for r_eid, rd in _sw_retests_for(store_items, "spi", inst_lbl):
                    bound_sha = rd.get("capture_sha256")
                    if rd.get("only_target_changed") is True and rd.get("passed") is True and bound_sha:
                        matched_after = [
                            ew2 for ew2 in clean_spi
                            if (store_items.get(ew2) or {}).get("sha256") == bound_sha
                        ]
                        if matched_after:
                            confirmed = True
                            retest_ev = (r_eid, matched_after[0])
                            f_ret = next_fact(
                                "spi_cs_retest_recovered", [r_eid, matched_after[0]],
                                {"cs_premature_deassert": False}, trust="controlled_retest",
                                target={"peripheral": inst_lbl},
                            )
                            facts.append(f_ret)
                            fact_ids.append(f_ret["fact_id"])
                            ev_ids.extend([r_eid, matched_after[0]])
                            break

            findings.append({
                "rule_id": "FW_SPI_MODE_CS_TIMING",
                "category": "驱动与协议",
                "target": inst_lbl,
                "result": "conflict",
                "facts": facts[-len(fact_ids):],
                "fact_ids": fact_ids,
                "evidence_ids": list(dict.fromkeys(ev_ids)),
                "software_locations": sw_locs,
                "alternatives": [
                    "需确认 CS 引脚未与板载其他控制信号短接或被上拉干扰",
                    "板上实际烧录构建可能与当前源码不一致",
                ],
                "missing": [] if confirmed else ["controlled_spi_retest_with_after_waveform"],
                "eligible_for_confirmation": confirmed,
                "observation": (
                    "；".join(obs_parts) + "，导致从机在完整 8-bit 移位结束前中止事务，极易误判为从机坏件或 MISO 虚焊。"
                    + (f"将 CS 拉高移至 DMA/IT 完成回调后的受控复测 {retest_ev[0]} 与新波形 {retest_ev[1]} 已恢复完整片选窗口，闭环确认。"
                       if confirmed and retest_ev else "")
                ),
                "repair": (
                    "本板固件已将软件 CS 释放移至 SPI 完成回调并通过复测，无需改动硬件。"
                    if confirmed else
                    "将软件 CS 拉高移至 HAL_SPI_TxCpltCallback / HAL_SPI_TxRxCpltCallback（并等待 BSY 位清零）后重抓 SCLK+CS 波形。"
                ),
                "revision": "在 SPI DMA 驱动封装层统一托管片选生命周期，禁止业务层在异步调用后同步释放 CS。",
                "verify": "复测 SCLK+CS 波形确认 CS 完整包覆所有 8N 个时钟脉冲且读取器件 ID 稳定正确。",
            })

        # 5b. SPI CPOL mismatch between waveform idle clock polarity and firmware CLKPolarity (strict instance binding)
        for eid_w, w in spi_waves:
            w_cpol = w.get("inferred_cpol")
            if w_cpol is None:
                continue
            w_spi_inst = _infer_wave_spi_inst(eid_w, w, store_items)
            for fid, inst, scfg in fw_spi_cfgs:
                if w_spi_inst and inst and w_spi_inst != inst:
                    continue
                fw_cpol = scfg.get("cpol")
                if fw_cpol is not None and fw_cpol != w_cpol:
                    f_cpol = next_fact(
                        "spi_cpol_mismatch", [eid_w, fid],
                        {"waveform_cpol": w_cpol, "firmware_cpol": fw_cpol},
                        target={"peripheral": inst},
                    )
                    facts.append(f_cpol)
                    cpol_src = (scfg.get("CLKPolarity") or {}).get("source")
                    sw_locs = [{**cpol_src, "peripheral": inst, "field": "CLKPolarity"}] if cpol_src else []
                    findings.append({
                        "rule_id": "FW_SPI_MODE_CS_TIMING",
                        "category": "驱动与协议",
                        "target": inst,
                        "result": "conflict",
                        "facts": [f_cpol],
                        "fact_ids": [f_cpol["fact_id"]],
                        "evidence_ids": [eid_w, fid],
                        "software_locations": sw_locs,
                        "alternatives": ["板上固件构建与源码不一致，或 SCLK 引脚存在外部上下拉电阻在三态时改变了空闲电平"],
                        "missing": ["controlled_spi_retest_with_after_waveform"],
                        "eligible_for_confirmation": False,
                        "observation": (
                            f"波形 {eid_w} 实测 {inst} SCLK 空闲极性为 CPOL={w_cpol}，"
                            f"与固件 {fid} 声明的 CLKPolarity（CPOL={fw_cpol}）冲突，易导致采样首拍错位或读回全 0x00/0xFF。"
                        ),
                        "repair": f"核对从机数据手册要求的 SPI Mode（CPOL/CPHA）并统一 {inst} 初始化参数后重抓 SCLK+MOSI/MISO 波形。",
                        "revision": "在板级驱动宏中显式标注每颗 SPI 器件的 CPOL/CPHA 模式。",
                        "verify": "统一 CPOL/CPHA 后复测波形空闲电平与采样沿对齐，且稳定读出器件 ID。",
                    })
                    break

    # ------------------------------------------------------------------ #
    # 6. NVIC / IRQ Chain & ISR Blocking Hazards (FW_IRQ_CHAIN_BROKEN)
    # ------------------------------------------------------------------ #
    if family in ("irq", "auto"):
        for fid, fr in firmware_analyses.items():
            for hz in fr.get("irq_hazards") or ():
                issue = hz["issue"]
                fn = hz["function"]
                f_irq = next_fact(
                    f"fw_{issue}", [fid],
                    {"function": fn, "issue": issue},
                    trust="static_intent", target={"peripheral": "NVIC"},
                )
                facts.append(f_irq)
                sw_loc = {**hz["source"], "peripheral": "NVIC", "field": fn}
                if issue == "blocking_hal_delay_in_isr":
                    obs = (
                        f"固件 {fid} 的中断/回调函数 {fn}（L{sw_loc['line_start']}）内直接调用了阻塞延时 HAL_Delay()；"
                        "当该中断抢占优先级高于或等于 SysTick 时会导致系统永久死锁（极易被误判为芯片死机或电源故障）。"
                    )
                    rep = f"移除 {fn} 中的 HAL_Delay()，改用标志位在主循环中处理延时或改用非阻塞定时器。"
                else:
                    obs = (
                        f"固件 {fid} 的裸中断服务函数 {fn}（L{sw_loc['line_start']}–L{sw_loc['line_end']}）"
                        "既未委托 HAL_*_IRQHandler 也未见明显清中断标志操作，易引发中断风暴锁死主循环。"
                    )
                    rep = f"在 {fn} 中补充对应外设中断标志清除语句（或调用标准 HAL_*_IRQHandler）后复测。"
                findings.append({
                    "rule_id": "FW_IRQ_CHAIN_BROKEN",
                    "category": "运行逻辑",
                    "target": fn,
                    "result": "conflict",
                    "facts": [f_irq],
                    "fact_ids": [f_irq["fact_id"]],
                    "evidence_ids": [fid],
                    "software_locations": [sw_loc],
                    "alternatives": ["若 SysTick 抢占优先级严格高于该中断或清标志封装在子函数中，实际可能暂不触发死锁"],
                    "missing": ["runtime_log_or_waveform", "controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": obs,
                    "repair": rep,
                    "revision": "在中断编码规范中严禁 ISR/Callback 调用阻塞延时与重型 I/O，统一通过状态标志交由主循环处理。",
                    "verify": "移除阻塞或补齐清标志后重测中断触发与主循环心跳波形，确认不再卡死。",
                })

    # ------------------------------------------------------------------ #
    # 7. DMA Direction Mismatch & Non-DMA RAM (CCMRAM/DTCM) Hazards
    # ------------------------------------------------------------------ #
    if family in ("dma", "auto"):
        for fid, fr in firmware_analyses.items():
            for hz in fr.get("dma_hazards") or ():
                issue = hz["issue"]
                per = hz.get("peripheral") or "DMA"
                f_dma = next_fact(
                    f"fw_{issue}", [fid], hz,
                    trust="static_intent", target={"peripheral": per},
                )
                facts.append(f_dma)
                sw_loc = {**hz["source"], "peripheral": per, "field": "DMA"}
                if issue == "dma_direction_mismatch":
                    obs = (
                        f"固件 {fid} 中 {per} 关联的 DMA 句柄 {hz['dma_handle']}（角色 {hz['role']}）"
                        f"方向配置为 {hz['direction']}，与预期 {hz['expected']} 相反，导致 DMA 无法搬运有效数据。"
                    )
                    rep = f"将 {hz['dma_handle']}.Init.Direction 修改为 {hz['expected']} 后重新验证 {per} 传输波形。"
                else:
                    obs = (
                        f"固件 {fid} 将位于 {hz['section']} 内存段的缓冲区 {hz['buffer']} 直接传入 {hz['api']}；"
                        "Cortex-M4/M7 的 CCMRAM/DTCM 通常不挂接在 DMA 总线矩阵上，会导致 DMA 传输错误（TEIF）或发出全 0 数据。"
                    )
                    rep = f"将 DMA 缓冲区 {hz['buffer']} 移回主 SRAM（如 SRAM1/AXI SRAM）并在带 Cache 的 MCU 上做好 Cache 维护后复测。"
                findings.append({
                    "rule_id": "FW_DMA_REQUEST_MISMATCH",
                    "category": "固件配置",
                    "target": per,
                    "result": "conflict",
                    "facts": [f_dma],
                    "fact_ids": [f_dma["fact_id"]],
                    "evidence_ids": [fid],
                    "software_locations": [sw_loc],
                    "alternatives": ["板上实际烧录构建可能已修复或不同型号 MCU 的总线矩阵支持存在差异"],
                    "missing": ["measured_bus_waveform", "controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": obs,
                    "repair": rep,
                    "revision": "在链接脚本与 BSP 宏中定义专用 DMA_BUFFER 段，并在启动自检核查 DMA 错误标志。",
                    "verify": "修正 DMA 方向或缓冲区段位置后重抓对应总线波形，确认数据帧完整输出且无 TEIF 错误。",
                })

    # ------------------------------------------------------------------ #
    # 8. Driver Stuck in HAL_BUSY / HAL_TIMEOUT Loop
    # ------------------------------------------------------------------ #
    if family in ("i2c", "spi", "uart", "auto"):
        for rid, rt in runtime_analyses.items():
            counts = rt.get("hal_status_counts") or {}
            stuck_cnt = int(counts.get("HAL_BUSY", 0)) + int(counts.get("HAL_TIMEOUT", 0))
            if stuck_cnt >= 2 and not any(f.get("rule_id") == "FW_I2C_ADDRESS_SHIFT" for f in findings):
                first_err = next(
                    (e for e in (rt.get("errors") or ()) if e.get("result") in ("HAL_BUSY", "HAL_TIMEOUT")),
                    None,
                )
                per = (first_err or {}).get("instance") or target_label
                f_busy = next_fact(
                    "runtime_hal_busy_timeout", [rid],
                    {"HAL_BUSY": counts.get("HAL_BUSY", 0), "HAL_TIMEOUT": counts.get("HAL_TIMEOUT", 0)},
                    trust="runtime_log", target={"peripheral": per},
                )
                facts.append(f_busy)
                sw_locs = [{
                    "evidence_id": rid, "file": rt["file"],
                    "line_start": first_err["line"], "line_end": first_err["line"],
                    "peripheral": per, "field": first_err["result"],
                }] if first_err and first_err.get("line") else []
                findings.append({
                    "rule_id": "FW_DRIVER_TIMEOUT_STUCK",
                    "category": "驱动与协议",
                    "target": per,
                    "result": "conflict",
                    "facts": [f_busy],
                    "fact_ids": [f_busy["fact_id"]],
                    "evidence_ids": [rid],
                    "software_locations": sw_locs,
                    "alternatives": ["底层总线被从机物理拉低（如 I²C SDA 死锁）同样会使 HAL 持续返回 HAL_BUSY/HAL_TIMEOUT"],
                    "missing": ["bus_waveform", "controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"运行日志 {rid} 连续记录到 {stuck_cnt} 次外设状态卡滞"
                        f"（HAL_BUSY={counts.get('HAL_BUSY', 0)}，HAL_TIMEOUT={counts.get('HAL_TIMEOUT', 0)}），"
                        "提示驱动超时后未执行外设 DeInit/恢复例程或总线状态机已锁死。"
                    ),
                    "repair": "同步抓取总线静态电平排除物理拉死，并在驱动超时分支补齐外设 DeInit/ReInit 与总线解锁例程。",
                    "revision": "为所有阻塞/异步总线驱动增加有界重试、错误计数上报与状态机自复位机制。",
                    "verify": "注入一次通信超时后驱动可自动恢复 HAL_OK，不再永久停留在 HAL_BUSY。",
                })

    overall_result = "insufficient"
    if any(f["result"] == "conflict" for f in findings):
        overall_result = "conflict"
    elif findings:
        overall_result = findings[0]["result"]

    return {
        "peripheral": target_label,
        "family": family,
        "result": overall_result,
        "matched_rules": len(findings),
        "findings": findings,
        "verified_facts": facts,
        "used_evidence_ids": sorted({
            eid for f in findings for eid in f.get("evidence_ids", ())
        }),
        "note": "软硬交叉核对遵循先绑定外设实例再比对原则；静态配置或运行日志单独不授予 confirmed 资格。",
    }
