"""Deterministic hardware-software cross-check engine and verified facts builder.

Shared by ``ToolBox.cross_check_interface``, ``offline.py``, and ``mcp_server.py``.
Enforces bind-first semantics (never cross-compares unrelated peripheral instances)
and produces backend-owned ``verified_facts`` and confirmation eligibility flags.
"""
from __future__ import annotations

import re

from .firmware import (
    can_instance_label,
    i2c_instance_label,
    peripheral_instance_label,
    spi_instance_label,
    uart_instance_key,
    uart_instance_label,
)

from .verification import BAUD_TOLERANCE
from .timing import reset_timeline, retest_gap
RATIO_TOLERANCE = 0.06


def _fault_sources(rt, symbols, firmware, locations, evidence):
    """A line table can name code. Only an unambiguous uploaded body can be quoted."""
    if not symbols:
        return ("（符号表未唯一命中，请核对运行版本、映像及地址范围）" if rt.get("symbol_maps_loaded")
                else "（请加入同一构建的 .elf / .axf 或 .map 定位函数）")
    parts = []
    for s in symbols:
        text = f"{s['role']}→{s['symbol']}({s['offset_hex']})"
        if s.get("source_line_available"):
            line = s["line"]
            text += f" · {s['source_file']}:{line}"
            candidates = [(eid, fw) for eid, fw in firmware.items()
                          if fw["file"].replace("\\", "/").rsplit("/", 1)[-1] == s["source_file"]]
            if len(candidates) == 1 and len(locations) < 8:
                eid, fw = candidates[0]
                spans = [f for f in fw.get("functions", ())
                         if f["name"] == s["symbol"] and f["line_start"] <= line <= f["line_end"]]
                if len(spans) == 1 and line <= fw.get("total_lines", 0):
                    if eid not in evidence:
                        evidence.append(eid)
                    locations.append({"evidence_id": eid, "file": fw["file"], "function": s["symbol"],
                                      "line_start": line, "line_end": line, "peripheral": "CPU",
                                      "field": f"{s['role']} · DWARF 同名源码对照"})
                else:
                    text += "（同名文件的函数范围与行表不符）"
            elif len(candidates) > 1:
                text += "（存在多份同名源码）"
        parts.append(text)
    qualifier = "构建编号匹配" if rt.get("build_id_match") else "构建版本待核对"
    if not any(s.get("source_line_available") for s in symbols):
        qualifier += "，仅含函数区间，不含源码行号"
    return "，" + "、".join(parts) + f"（{qualifier}）"


def _norm_peripheral(peripheral: str | None) -> tuple[str, str]:
    """Normalize peripheral argument to ``(family, canonical_label)``."""
    raw = str(peripheral or "").strip()
    if not raw or raw.lower() == "auto":
        return "auto", "AUTO"
    if re.search(r"\b(?:rs485|485|de_?pin|dir_?pin)\b", raw, re.I):
        u_in_485 = uart_instance_label(raw)
        return "rs485", (u_in_485 or "RS485")
    c_lbl = can_instance_label(raw)
    if c_lbl:
        return "can", c_lbl
    if re.search(r"\b(?:(?:fd)?can)\b", raw, re.I):
        return "can", "CAN"
    if re.search(r"\b(?:usb|usbd|otg|dp|dm)\b", raw, re.I):
        return "usb", "USB"
    if re.search(r"\b(?:rtos|freertos|rt-?thread|task|stack|mutex|semaphore|栈溢出|任务|优先级反转)\b", raw, re.I):
        return "rtos", "RTOS"
    if re.search(r"\b(?:vtor|bootloader|vector|向量表|引导)\b", raw, re.I):
        return "bootloader", "BOOTLOADER"
    if re.search(r"\b(?:flash|eeprom|nvs|掉电写|擦写)\b", raw, re.I):
        return "flash", "FLASH"
    if re.search(r"\b(?:fsm|state_?machine|状态机)\b", raw, re.I):
        return "state_machine", "STATE_MACHINE"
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
                  else ("can" if "CAN" in lbl
                        else ("uart" if "UART" in lbl else "other")))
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


def _infer_wave_can_inst(eid: str, wave_res: dict, store_items: dict) -> str | None:
    item = store_items.get(eid) or {}
    for text in (wave_res.get("point"), wave_res.get("canh_channel"), wave_res.get("canl_channel"),
                 wave_res.get("channel"), item.get("name")):
        lbl = can_instance_label(text)
        if lbl:
            return lbl
    return None


def _infer_wave_rs485_inst(eid: str, wave_res: dict, store_items: dict) -> str | None:
    item = store_items.get(eid) or {}
    for text in (wave_res.get("point"), wave_res.get("tx_channel"), wave_res.get("de_channel"),
                 wave_res.get("channel"), item.get("name")):
        lbl = uart_instance_label(text)
        if lbl:
            return lbl
    return None


def _sw_retests_for(store_items: dict, family: str, target_label: str) -> list[tuple[str, dict]]:
    out = []
    tgt_up = str(target_label or "").upper()
    _inst_pat = re.compile(r"^(?:USART|UART|LPUART|I2C|SPI|(?:FD)?CAN|TIM)\d+$")
    tgt_has_inst = bool(_inst_pat.match(tgt_up))
    for eid, item in store_items.items():
        if item.get("kind") != "retest" or item.get("verified") is not True:
            continue
        d = item.get("detail") or {}
        if d.get("metric") != "sw_retest":
            continue
        pt = str(d.get("point") or "").upper()
        pf, pl = _norm_peripheral(pt)
        pl_has_inst = bool(_inst_pat.match(pl))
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
                    definitions = call.get("definitions") or []
                    origins = list(dict.fromkeys([fid, *(d["evidence_id"] for d in definitions)]))
                    f_fw = next_fact(
                        "fw_i2c_address_arg", origins,
                        {"api": call["api"], "arg": intended_7, "has_shift": False, "wire_7bit": wire_7},
                        trust="static_intent",
                        target={"peripheral": eff_inst},
                    )
                    f_wave = next_fact(
                        "i2c_address_nack", [eid_w], wire_7,
                        target={"peripheral": eff_inst, "point": w.get("point") or w.get("scl_channel")},
                    )
                    facts.extend([f_fw, f_wave])
                    ev_ids = [eid_w, *origins]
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
                            "fact_ids": [f_fw["fact_id"], f_wave["fact_id"], f_ret["fact_id"]],
                            "evidence_ids": list(dict.fromkeys(ev_ids)),
                            "software_locations": [sw_loc, *definitions],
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
                            "software_locations": [sw_loc, *definitions],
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
        has_c = any(fr.get("file", "").lower().endswith((".c", ".cpp", ".ino")) for fr in firmware_analyses.values())
        for fid, fr in firmware_analyses.items():
            if has_c and fr.get("file", "").lower().endswith((".h", ".hpp")):
                continue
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
                    for baud in firmware_analyses[cw[5]].get("baud", ()):
                        if baud.get("source") == cw[6]:
                            for loc in baud.get("definitions", ()):
                                ev_ids.append(loc["evidence_id"])
                                sw_locs.append(loc)
                            break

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
            and w.get("dip_before_or_at_reset") is True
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
                        bor_note = f"。日志 {rid} 也记录了复位标志 {bor_causes[0]['cause']}（启动记录 {rt.get('boot_count', 0)} 次）"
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
                    f"波形 {bw_eid} 的供电轨 {rail_lbl} 采样基线为 {nom_v:.2f} V，最低 {min_v:.2f} V"
                    f"（压降 {dip_v:.2f} V）{bor_note}。"
                    + ("至少一次电压跌落出现在复位拉低前或同一采样点，优先核查欠压门限和负载瞬态。"
                       if bw.get("dip_before_or_at_reset") else
                       "当前未同步采集复位线，不能据此确定压降与复位的先后关系。")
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
                    f"。波形 {sw_eid} 中，复位期间电源轨 {sw_w.get('rail_channel')} 的采样值平稳"
                    f"（标称 {sw_w['rail_nominal_V']:.2f} V，最低 {sw_w['rail_min_V']:.2f} V，NRST 脉冲 {sw_w['reset_pulse_count']} 次{p_str}），"
                    "本次采样未见同步欠压，仍需注意采样间隔内的短时跌落"
                )
            elif stable_rail_only:
                sr_eid, sr_w = stable_rail_only[0]
                # A DC-only trace has no reset edge and cannot serve as a retest baseline.
                ev_ids.append(sr_eid)
                f_rail = next_fact(
                    "power_rail_stable", [sr_eid],
                    {"mean_V": round(sr_w["mean_V"], 3), "vpp_mV": round(sr_w["vpp_mV"], 1)},
                    target={"peripheral": "RESET", "point": sr_w.get("point") or sr_w.get("channel")},
                )
                facts.append(f_rail)
                fact_ids.append(f_rail["fact_id"])
                rail_txt = (
                    f"。电源轨波形 {sr_eid} 实测平稳（均值 {sr_w['mean_V']:.2f} V，峰峰值 {sr_w['vpp_mV']:.0f} mV），"
                    "缺少同步复位线，无法排除复位瞬间的供电跌落"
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
            gaps = {}
            if stable_wave_id is not None:
                timing = reset_timeline(stable_wave_id, sw_w, runtime_analyses, store_items)
                for ew2, w2 in reset_waves:
                    reason = None
                    if ew2 == stable_wave_id or not w2.get("nrst_released") or w2.get("reset_pulse_count"):
                        reason = "复测需绑定新的复位波形，确认复位线释放且没有再次拉低"
                    elif len(stable_reset_waves) != 1 or len(wdt_rt_hits) != 1:
                        reason = "存在多组复位记录，请仅保留同一故障的原始波形和看门狗日志"
                    elif timing["status"] not in ("linked", "unlinked") or timing.get("log_id", rid) != rid:
                        reason = "指定的启动日志与原始复位波形尚未完整对齐"
                    elif not orig_period_ms or float(w2.get("window_duration_ms") or 0) < min_after_window_ms:
                        reason = "原始复位周期未知或复测观测时间不足"
                    else:
                        reason = retest_gap(sw_w, w2)
                    gaps[ew2] = reason
            rejected = ""
            for r_eid, rd in _sw_retests_for(store_items, "reset", "RESET"):
                bound_sha = rd.get("capture_sha256")
                if rd.get("only_target_changed") is True and rd.get("passed") is True and bound_sha:
                    matched_after = [
                        ew2 for ew2 in gaps
                        if (store_items.get(ew2) or {}).get("sha256") == bound_sha
                    ]
                    if matched_after and gaps[matched_after[0]]:
                        rejected = gaps[matched_after[0]]
                        ev_ids.extend([r_eid, matched_after[0]])
                        continue
                    if matched_after and stable_wave_id is not None:
                        confirmed = True
                        retest_ev = (r_eid, matched_after[0])
                        f_ret = next_fact(
                            "wdt_retest_no_reset", [r_eid, matched_after[0]],
                            {"reset_pulse_count": 0, "max_gap_ms": valid_waves[matched_after[0]]["max_gap_ms"],
                             "window_ms": valid_waves[matched_after[0]]["window_duration_ms"]}, trust="controlled_retest",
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
                    ["controlled_sw_retest_with_after_waveform"] if stable_wave_id else ["synchronized_nrst_and_power_waveform", "controlled_retest"]
                ),
                "eligible_for_confirmation": confirmed,
                "observation": (
                    f"日志 {rid} 有 {rt['boot_count']} 条启动记录{period_txt}，包含看门狗复位标志 {first_wdt['cause']}"
                    f"{rail_txt}。建议排查软件任务阻塞、死循环或喂狗超时。"
                    + (f"调整任务逻辑后的受控复测 {retest_ev[0]} 与新波形 {retest_ev[1]} 在观测窗口内未检出复位脉冲。"
                       if confirmed and retest_ev else "复测证据不足，暂不通过验收。" if rejected else "")
                ),
                "repair": (
                    "保留本轮固件和采样设置，继续观察更长时段及不同负载。"
                    if confirmed else
                    rejected + "。" if rejected else
                    "同步采集 NRST 和电源轨波形，先核对复位时刻的供电，再排查看门狗超时。" if not stable_wave_id else
                    "排查主循环/中断中的死等阻塞点与 IWDG 喂狗周期配置；仅修改该软件路径后重抓 NRST+电源轨波形复测。"
                ),
                "revision": "启动读取 RCC_CSR 后及时调用 __HAL_RCC_CLEAR_RESET_FLAGS()，并为阻塞外设等待增加硬超时上限。",
                "verify": "单独调整阻塞逻辑后，在相同工况下延长复测，覆盖至少 5 个原重启周期。核对 NRST 和串口启动记录。",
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
                sym_txt = _fault_sources(rt, syms, firmware_analyses, sw_locs, ev_ids)
                division = "UFSR.DIVBYZERO" in flag_names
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
                        "若映像、源码与板上运行程序版本不同，符号和源码定位可能偏移",
                    ],
                    "missing": ([] if syms else ["symbol_map"]) + ["controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"崩溃日志 {rid} 确定性解码出 Cortex-M 异常（{'/'.join(cm.get('fault_classes') or ['HardFault'])}）："
                        f"置位 {', '.join(flag_names) or '见寄存器'}，PC={cm.get('pc_hex') or '未知'}"
                        f"{addr_txt}{exc_txt}{sym_txt}。"
                    ),
                    "repair": ("在对应除法指令前记录分母、输入和调用路径，检查首次采样、计时回绕或未初始化时分母能否为零。"
                               if division and syms else
                               "请加入同一次编译的 ELF 和源文件，核对 PC 与除法指令，记录触发时的分母。"
                               if division else
                               "优先对照异常类型与命中函数排查空指针、越界访问、栈溢出、非对齐访问或未开外设时钟。"),
                    "revision": "在 HardFault_Handler 中固化 CFSR/HFSR/MMFAR/BFAR/PC/LR 与构建版本号输出，保留对应发布 .map 归档。",
                    "verify": ("对比零分母、最小非零值和正常输入的结果，保留修正前后异常快照与构建编号。"
                               if division else "修复疑似越界、指针或栈大小问题后单变量复测，确认长时运行不再触发 HardFault。"),
                })

            esp = rt.get("esp32_fault")
            if esp and (esp.get("panics") or esp.get("riscv_fault")):
                rv = esp.get("riscv_fault")
                p0 = (esp.get("panics") or [{}])[0]
                has_core = "core" in p0 and p0.get("core") is not None
                syms = esp.get("resolved_symbols") or []
                reason = p0.get("reason") or (f"RISC-V {rv.get('exception_name')}（{rv.get('meaning')}）" if rv else "Panic")
                f_esp = next_fact(
                    "esp32_panic_decoded", [rid] + [s["map_evidence_id"] for s in syms],
                    {
                        "core": p0.get("core") if has_core else None, "reason": reason,
                        "excvaddr": esp.get("excvaddr"), "pc": esp.get("pc_hex"),
                        "riscv": rv,
                        "backtrace_depth": len(esp.get("backtrace") or ()),
                    },
                    trust="runtime_log", target={"peripheral": "CPU"},
                )
                facts.append(f_esp)
                ev_ids = list(dict.fromkeys([rid] + [s["map_evidence_id"] for s in syms]))
                line_f = p0.get("line") or (rt.get("register_lines") or {}).get("MEPC") or (rt.get("register_lines") or {}).get("MCAUSE") or 1
                sw_locs = [{
                    "evidence_id": rid, "file": rt["file"],
                    "line_start": line_f, "line_end": line_f,
                    "peripheral": "CPU", "field": "RISCV_Panic" if rv and not esp.get("panics") else "GuruMeditation",
                }]
                addr_txt = (
                    f"，MEPC={rv.get('mepc_hex')}，MTVAL={rv.get('mtval_hex')}"
                    if rv and not esp.get("excvaddr") else
                    (f"，EXCVADDR={esp['excvaddr']}" if esp.get("excvaddr") else "")
                )
                bt_txt = f"，含 {len(esp['backtrace'])} 层 Backtrace" if esp.get("backtrace") else ""
                sym_txt = _fault_sources(rt, syms, firmware_analyses, sw_locs, ev_ids)
                core_lbl = f"Core {p0['core']} " if has_core else ""
                findings.append({
                    "rule_id": "FW_HARDFAULT_CONTEXT",
                    "category": "运行逻辑",
                    "target": "CPU",
                    "result": "conflict",
                    "facts": [f_esp],
                    "fact_ids": [f_esp["fact_id"]],
                    "evidence_ids": ev_ids,
                    "software_locations": sw_locs,
                    "alternatives": ["PSRAM/Flash 电源纹波或焊接虚焊亦可能触发 LoadProhibited/InstrFetchProhibited/LoadAccessFault"],
                    "missing": ["controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"运行日志 {rid} 解析到 ESP32 {core_lbl}Panic（{reason}），"
                        f"PC={esp.get('pc_hex') or '未知'}{addr_txt}{bt_txt}{sym_txt}。"
                    ),
                    "repair": "结合 EXCVADDR/MTVAL（如 0x00000000 多为空指针解引用）与 Backtrace/MEPC 命中函数排查对应任务或驱动。",
                    "revision": "归档每次发布的 .elf/.map 符号表并开启任务栈水位监测。",
                    "verify": "单变量修复异常路径后复测连续运行不再出现 Guru Meditation / RISC-V Panic。",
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

    # ------------------------------------------------------------------ #
    # 9. Stage 3 (P2): RTOS Stack Overflow, ISR Priority/API & Deadlock
    # ------------------------------------------------------------------ #
    if family in ("rtos", "irq", "fault", "auto"):
        # 9a. RTOS stack overflow / critically low high-water mark
        rt_overflows = []
        for rid, rt in runtime_analyses.items():
            for ev in rt.get("rtos_events") or ():
                if ev.get("type") in ("rtos_stack_overflow", "rtos_low_stack_hwm"):
                    rt_overflows.append((rid, rt, ev))
        fw_small_stacks = [
            (fid, hz) for fid, fr in firmware_analyses.items()
            for hz in (fr.get("rtos_hazards") or ())
            if hz.get("issue") == "small_task_stack"
        ]
        if rt_overflows:
            rid0, rt0, ev0 = rt_overflows[0]
            raw_task = ev0.get("task")
            task_nm = raw_task.strip() if isinstance(raw_task, str) and raw_task.strip() else "RTOS"
            ev_ids = [rid0]
            sw_locs = [{
                "evidence_id": rid0, "file": rt0["file"],
                "line_start": ev0["line"], "line_end": ev0["line"],
                "peripheral": "RTOS", "field": ev0["type"],
            }]
            if isinstance(raw_task, str) and raw_task.strip():
                matched_fw = next(
                    ((fid, t) for fid, fr in firmware_analyses.items()
                     for t in (fr.get("rtos_tasks") or ())
                     if raw_task.strip().lower() in str(t.get("name") or "").lower()),
                    None,
                )
            else:
                matched_fw = fw_small_stacks[0] if fw_small_stacks else None
            extra_txt = ""
            if matched_fw:
                mf_id, mf_obj = matched_fw
                ev_ids.append(mf_id)
                if mf_obj.get("source"):
                    sw_locs.append({**mf_obj["source"], "peripheral": "RTOS", "field": "stack_size"})
                extra_txt = f"；对照固件 {mf_id} 任务栈配置为 {mf_obj.get('stack')} {mf_obj.get('stack_unit', 'words')}"
            f_so = next_fact(
                "rtos_stack_overflow", ev_ids,
                {"task": task_nm, "event": ev0["type"], "high_water_mark": ev0.get("high_water_mark")},
                trust="runtime_log", target={"peripheral": "RTOS", "task": task_nm},
            )
            facts.append(f_so)
            findings.append({
                "rule_id": "FW_RTOS_STACK_OVERFLOW",
                "category": "运行逻辑",
                "target": task_nm,
                "result": "conflict",
                "facts": [f_so],
                "fact_ids": [f_so["fact_id"]],
                "evidence_ids": list(dict.fromkeys(ev_ids)),
                "software_locations": sw_locs,
                "alternatives": [
                    "大数组局部变量或 printf/snprintf 递归格式化也会耗尽任务栈",
                    "若同时存在硬件供电跌落，可能引发随机内存损坏而非纯栈不足",
                ],
                "missing": ["controlled_retest"],
                "eligible_for_confirmation": False,
                "observation": (
                    f"运行日志 {rid0} 记录到 RTOS 任务栈异常（{ev0['type']}，任务：{task_nm}）{extra_txt}，"
                    "栈溢出踩踏相邻 TCB 或主栈常表现为莫名死机或外设通信中断，极易误判为硬件不稳定。"
                ),
                "repair": f"将任务 {task_nm} 的栈空间按峰值调用链翻倍增大，并把大局部缓冲区改为静态/堆分配后重测高水位线。",
                "revision": "开启 configCHECK_FOR_STACK_OVERFLOW=2 并在测试固件定期打印各任务 uxTaskGetStackHighWaterMark。",
                "verify": "单变量增大任务栈后满负载运行，高水位线留足 ≥30% 裕量且不再触发栈溢出钩子。",
            })

        # 9b. RTOS non-FromISR API in ISR or NVIC priority > MaxSysCallPriority (single-file + cross-file!)
        rt_prio_asserts = [
            (rid, rt, ev) for rid, rt in runtime_analyses.items()
            for ev in (rt.get("rtos_events") or ())
            if ev.get("type") == "rtos_isr_priority_assert"
        ]
        reported_prio_keys: set[tuple[str, str]] = set()
        for fid, fr in firmware_analyses.items():
            for hz in fr.get("rtos_hazards") or ():
                if hz.get("issue") not in ("non_fromisr_api_in_isr", "isr_priority_above_max_syscall"):
                    continue
                if hz["issue"] == "isr_priority_above_max_syscall":
                    reported_prio_keys.add((str(hz.get("irq")), str(hz.get("isr_function"))))
                ev_ids = [fid]
                sw_locs = [{**hz["source"], "peripheral": "RTOS", "field": hz["issue"]}]
                if rt_prio_asserts:
                    ev_ids.append(rt_prio_asserts[0][0])
                tgt = hz.get("function") or hz.get("irq") or "RTOS"
                f_rt_isr = next_fact(
                    f"fw_{hz['issue']}", ev_ids, hz,
                    trust="static_intent", target={"peripheral": "RTOS", "target": tgt},
                )
                facts.append(f_rt_isr)
                if hz["issue"] == "non_fromisr_api_in_isr":
                    obs = (
                        f"固件 {fid} 的中断服务函数 {hz['function']}（L{hz['source']['line_start']}）"
                        f"直接调用了非中断安全 RTOS API `{hz['api']}()`（未使用 `*FromISR` 版本），"
                        "将破坏内核就绪链表或触发 configASSERT/HardFault。"
                    )
                    rep = f"将 {hz['function']} 中的 `{hz['api']}()` 替换为对应的 `*FromISR()` 接口并在退出时执行 `portYIELD_FROM_ISR`。"
                else:
                    obs = (
                        f"固件 {fid} 将中断 {hz['irq']} 的抢占优先级设为 {hz['preempt']}，"
                        f"高于 FreeRTOS 允许调用内核 API 的最高中断优先级阈值 configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY={hz['max_syscall_priority']}，"
                        f"在 {hz['isr_function']} 调用 `*FromISR()` 时会直接触发断言或损坏内核临界区。"
                    )
                    rep = f"将 {hz['irq']} 的抢占优先级调低（数值 ≥ {hz['max_syscall_priority']}）后复测中断与任务调度稳定性。"
                findings.append({
                    "rule_id": "FW_RTOS_ISR_PRIORITY_API",
                    "category": "运行逻辑",
                    "target": tgt,
                    "result": "conflict",
                    "facts": [f_rt_isr],
                    "fact_ids": [f_rt_isr["fact_id"]],
                    "evidence_ids": list(dict.fromkeys(ev_ids)),
                    "software_locations": sw_locs[:6],
                    "alternatives": ["若该中断在当前构建中未使能或未执行到对应分支，静态代码隐患可能暂未暴露"],
                    "missing": ["controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": obs,
                    "repair": rep,
                    "revision": "在 FreeRTOS 项目中统一设定优先级分组 NVIC_PRIORITYGROUP_4，并对调用内核 API 的中断强制校验数值下限。",
                    "verify": "修正中断 API 或抢占优先级后在高频中断压测下连续运行无 configASSERT / HardFault。",
                })

        # Cross-file RTOS MaxSysCall check (FreeRTOSConfig.h + main.c + stm32xx_it.c)
        shared_max_sys = next(
            ((fid, int(fr["rtos_config"]["configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY"]["value"]))
             for fid, fr in firmware_analyses.items()
             if isinstance(((fr.get("rtos_config") or {}).get("configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY") or {}).get("value"), int)),
            None,
        )
        all_fromisr = [
            (fid, fn) for fid, fr in firmware_analyses.items()
            for fn in (fr.get("isr_fromisr_functions") or ())
        ]
        if shared_max_sys and shared_max_sys[1] > 0 and all_fromisr:
            cfg_fid, max_p = shared_max_sys
            for np_fid, fr in firmware_analyses.items():
                for np_rec in fr.get("nvic_priorities") or ():
                    pre = np_rec.get("preempt")
                    if not isinstance(pre, int) or pre >= max_p:
                        continue
                    irq_base = re.sub(r"_?IRQn$", "", str(np_rec.get("irq") or ""), flags=re.I).lower()
                    matched = next(
                        ((isr_fid, fn) for isr_fid, fn in all_fromisr if irq_base and irq_base in fn.lower()),
                        None,
                    )
                    if not matched or (str(np_rec["irq"]), matched[1]) in reported_prio_keys:
                        continue
                    reported_prio_keys.add((str(np_rec["irq"]), matched[1]))
                    ev_ids = list(dict.fromkeys([cfg_fid, np_fid, matched[0]] + ([rt_prio_asserts[0][0]] if rt_prio_asserts else [])))
                    f_xp = next_fact(
                        "fw_isr_priority_above_max_syscall", ev_ids,
                        {"irq": np_rec["irq"], "preempt": pre, "max_syscall_priority": max_p, "isr_function": matched[1]},
                        trust="static_intent", target={"peripheral": "RTOS", "target": np_rec["irq"]},
                    )
                    facts.append(f_xp)
                    findings.append({
                        "rule_id": "FW_RTOS_ISR_PRIORITY_API",
                        "category": "运行逻辑",
                        "target": np_rec["irq"],
                        "result": "conflict",
                        "facts": [f_xp],
                        "fact_ids": [f_xp["fact_id"]],
                        "evidence_ids": ev_ids,
                        "software_locations": [{**np_rec["source"], "peripheral": "RTOS", "field": "isr_priority_above_max_syscall"}],
                        "alternatives": ["若该中断在当前构建中未使能，静态代码隐患可能暂未暴露"],
                        "missing": ["controlled_retest"],
                        "eligible_for_confirmation": False,
                        "observation": (
                            f"跨文件核对发现：固件 {np_fid} 将 {np_rec['irq']} 抢占优先级设为 {pre}，"
                            f"高于 {cfg_fid} 中 configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY={max_p}，"
                            f"而 {matched[0]} 中的 {matched[1]} 调用了 FreeRTOS `*FromISR()` API，易触发 configASSERT 或内核损坏。"
                        ),
                        "repair": f"将 {np_rec['irq']} 抢占优先级调低（数值 ≥ {max_p}）后复测。",
                        "revision": "在 FreeRTOS 项目中统一校验调用内核 API 的中断优先级下限。",
                        "verify": "修正优先级后高频中断压测下连续运行无 configASSERT / HardFault。",
                    })

        # 9c. RTOS Task Watchdog / Deadlock / Priority Inversion
        rt_deadlocks = [
            (rid, rt, ev) for rid, rt in runtime_analyses.items()
            for ev in (rt.get("rtos_events") or ())
            if ev.get("type") in ("rtos_wdt", "rtos_deadlock")
        ]
        if rt_deadlocks:
            rid0, rt0, ev0 = rt_deadlocks[0]
            ev_ids = [rid0]
            sw_locs = [{
                "evidence_id": rid0, "file": rt0["file"],
                "line_start": ev0["line"], "line_end": ev0["line"],
                "peripheral": "RTOS", "field": ev0["type"],
            }]
            bin_sem_fw = next(
                ((fid, hz) for fid, fr in firmware_analyses.items()
                 for hz in (fr.get("rtos_hazards") or ())
                 if hz.get("issue") == "binary_semaphore_without_priority_inheritance"),
                None,
            )
            extra_sem = ""
            if bin_sem_fw:
                ev_ids.append(bin_sem_fw[0])
                sw_locs.append({**bin_sem_fw[1]["source"], "peripheral": "RTOS", "field": "xSemaphoreCreateBinary"})
                extra_sem = f"；且固件 {bin_sem_fw[0]} 使用无优先级继承的二值信号量（xSemaphoreCreateBinary）配合 portMAX_DELAY，存在典型优先级反转/死锁风险"
            tgt = ev0.get("task") or "RTOS"
            f_dl = next_fact(
                "rtos_deadlock_or_wdt", ev_ids,
                {"type": ev0["type"], "task": ev0.get("task"), "detail": ev0.get("detail")},
                trust="runtime_log", target={"peripheral": "RTOS"},
            )
            facts.append(f_dl)
            findings.append({
                "rule_id": "FW_RTOS_PRIORITY_INVERSION",
                "category": "运行逻辑",
                "target": tgt,
                "result": "conflict",
                "facts": [f_dl],
                "fact_ids": [f_dl["fact_id"]],
                "evidence_ids": list(dict.fromkeys(ev_ids)),
                "software_locations": sw_locs,
                "alternatives": ["外设总线物理锁死（如 I²C SDA 常低）也会阻塞持锁任务并触发任务看门狗"],
                "missing": ["controlled_retest"],
                "eligible_for_confirmation": False,
                "observation": (
                    f"运行日志 {rid0} 记录到 RTOS 任务阻塞/死锁告警（{ev0['type']}，目标：{tgt}）{extra_sem}。"
                ),
                "repair": "将共享资源保护改用带优先级继承的互斥量（xSemaphoreCreateMutex），并为阻塞等待增加有界超时与恢复路径。",
                "revision": "禁止在多任务互斥场景使用二值信号量，统一制定加锁顺序防止 AB-BA 死锁。",
                "verify": "改用互斥量与有界超时后满负载并发测试，任务看门狗不再触发且响应延迟稳定。",
            })

    # ------------------------------------------------------------------ #
    # 10. Stage 3 (P2): State-Machine Stall & Missing volatile on ISR Flag
    # ------------------------------------------------------------------ #
    if family in ("state_machine", "rtos", "auto"):
        for fid, fr in firmware_analyses.items():
            for hz in fr.get("state_machine_hazards") or ():
                if hz.get("issue") != "missing_volatile_isr_flag":
                    continue
                ev_ids = [fid]
                sw_locs = [{**hz["source"], "peripheral": "STATE_MACHINE", "field": hz["variable"]}]
                rt_stall_note = ""
                for rid, rt in runtime_analyses.items():
                    st_s = rt.get("state_machine_stall")
                    if not st_s:
                        continue
                    wf_ev = st_s.get("waiting_for")
                    if wf_ev and wf_ev.lower() != hz["variable"].lower():
                        continue
                    ev_ids.append(rid)
                    t_cav = "（日志已截断，仅反映已扫描区间内停滞）" if st_s.get("truncated") else ""
                    rt_stall_note = f"；同时运行日志 {rid} 显示状态机连续 {st_s['repeat_count']} 次停滞在 {st_s['state']}{t_cav}"
                    break
                f_vol = next_fact(
                    "fw_missing_volatile_isr_flag", ev_ids, hz,
                    trust="static_intent", target={"peripheral": "STATE_MACHINE", "variable": hz["variable"]},
                )
                facts.append(f_vol)
                findings.append({
                    "rule_id": "FW_STATE_MACHINE_STALL",
                    "category": "运行逻辑",
                    "target": hz["variable"],
                    "result": "conflict",
                    "facts": [f_vol],
                    "fact_ids": [f_vol["fact_id"]],
                    "evidence_ids": list(dict.fromkeys(ev_ids)),
                    "software_locations": sw_locs,
                    "alternatives": ["在 -O0 调试编译下可能暂不暴露，但在 -O2/-Os 发布构建中会被优化为死循环"],
                    "missing": ["controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"固件 {fid} 中由中断 {hz['isr_function']} 置位的共享标志 `{hz['variable']}` 未声明 `volatile`，"
                        f"却在 {hz.get('wait_function') or '主循环'}（L{hz['source']['line_start']}）中被 `while` 轮询等待{rt_stall_note}，"
                        "编译器优化后将直接卡死，外观极像外设无响应。"
                    ),
                    "repair": f"为共享变量 `{hz['variable']}` 补齐 `volatile` 修饰并增加有界超时退出条件后复测。",
                    "revision": "所有 ISR 与主循环共享标志必须使用 volatile 或原子类型，并禁止无超时 while 死等。",
                    "verify": "在发布优化等级（-O2/-Os）下回归测试，外部事件触发后状态机稳定推进不卡死。",
                })
        # Pure runtime state-machine stall when no missing_volatile already flagged
        if not any(f.get("rule_id") == "FW_STATE_MACHINE_STALL" for f in findings):
            for rid, rt in runtime_analyses.items():
                st_s = rt.get("state_machine_stall")
                if not st_s:
                    continue
                f_sm = next_fact(
                    "runtime_state_machine_stall", [rid], st_s,
                    trust="runtime_log", target={"peripheral": "STATE_MACHINE", "state": st_s["state"]},
                )
                facts.append(f_sm)
                trunc_note = "（注意：日志已截断，仅反映已扫描区间内停滞）" if st_s.get("truncated") else ""
                findings.append({
                    "rule_id": "FW_STATE_MACHINE_STALL",
                    "category": "运行逻辑",
                    "target": st_s["state"],
                    "result": "conflict",
                    "facts": [f_sm],
                    "fact_ids": [f_sm["fact_id"]],
                    "evidence_ids": [rid],
                    "software_locations": [{
                        "evidence_id": rid, "file": rt["file"],
                        "line_start": st_s["first_line"], "line_end": st_s["last_line"],
                        "peripheral": "STATE_MACHINE", "field": st_s["state"],
                    }],
                    "alternatives": ["若外部传感器/引脚确实未产生预期事件，状态机等待也可能是底层硬件未响应的表现"],
                    "missing": ["bus_waveform", "controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"运行轨迹 {rid} 显示业务状态机连续 {st_s['repeat_count']} 次停滞在状态 `{st_s['state']}`"
                        + (f"（等待事件 `{st_s['waiting_for']}`）" if st_s.get("waiting_for") else "")
                        + f"{trunc_note}，未见超时回退迁移。"
                    ),
                    "repair": "核实目标外部事件引脚波形是否到达，并为该非稳态补齐有界超时迁移与状态恢复逻辑。",
                    "revision": "采用表驱动状态机，为每个等待态强制配置超时看门退出。",
                    "verify": "注入丢失事件测试，状态机应在超时后安全回退并恢复后续业务。",
                })

    # ------------------------------------------------------------------ #
    # 11. Stage 3 (P2): Bootloader -> App VTOR & Jump Handoff Mismatch
    # ------------------------------------------------------------------ #
    if family in ("bootloader", "fault", "auto"):
        # Collect App Flash ORIGIN from linker .ld files (origin > 0x08000000)
        ld_flash_origins = []
        for fid, fr in firmware_analyses.items():
            for reg in fr.get("linker_regions") or ():
                if any(k in reg["name"] for k in ("FLASH", "ROM", "APP")) and reg["origin"] > 0x08000000:
                    ld_flash_origins.append((fid, reg))

        # Collect VECT_TAB_OFFSET / SCB->VTOR writes strictly from App firmware (exclude Bootloader jump files!)
        fw_vtor_entries = []
        fw_jump_hazards = []
        for fid, fr in firmware_analyses.items():
            bv = fr.get("bootloader_vtor") or {}
            for jh in bv.get("hazards") or ():
                fw_jump_hazards.append((fid, jh))
            is_boot_file = bool(bv.get("jump_sites")) or bool(re.search(r"boot(?:loader)?", str(fr.get("file") or ""), re.I))
            if is_boot_file:
                continue
            if bv.get("vect_tab_offset") and isinstance(bv["vect_tab_offset"].get("value"), int):
                off_v = bv["vect_tab_offset"]["value"]
                base_v = (bv.get("flash_base") or {}).get("value")
                base_v = base_v if isinstance(base_v, int) else 0x08000000
                fw_vtor_entries.append((fid, base_v + off_v, off_v, bv["vect_tab_offset"]["source"], "VECT_TAB_OFFSET"))
            for vw in bv.get("vtor_writes") or ():
                if isinstance(vw.get("value"), int):
                    fw_vtor_entries.append((fid, vw["value"], vw["value"] - 0x08000000, vw["source"], "SCB->VTOR"))

        # Collect runtime VTOR registers & .map .isr_vector bases
        rt_vtors = [(rid, rt, rt["vtor"]) for rid, rt in runtime_analyses.items() if isinstance(rt.get("vtor"), int)]
        map_vectors = [
            (rid, mv) for rid, rt in runtime_analyses.items()
            for mv in (rt.get("map_vector_tables") or ())
            if isinstance(mv.get("vector_table_addr"), int)
        ]

        vtor_mismatch_found = False
        # Case A: Linker FLASH ORIGIN (>0x08000000) vs firmware VECT_TAB_OFFSET / SCB->VTOR or runtime VTOR
        for ld_fid, ld_reg in ld_flash_origins:
            expected_addr = ld_reg["origin"]
            expected_off = expected_addr - 0x08000000
            ev_ids = [ld_fid]
            sw_locs = [{**ld_reg["source"], "peripheral": "BOOTLOADER", "field": "FLASH_ORIGIN"}]
            mismatch_msgs = []
            for v_fid, v_addr, v_off, v_src, v_kind in fw_vtor_entries:
                if v_addr != expected_addr:
                    ev_ids.append(v_fid)
                    sw_locs.append({**v_src, "peripheral": "BOOTLOADER", "field": v_kind})
                    mismatch_msgs.append(
                        f"固件 {v_fid} 的 {v_kind} 指向 0x{v_addr:08X}（偏移 0x{v_off:X}）"
                    )
            for rid, rt, r_vtor in rt_vtors:
                if r_vtor != expected_addr:
                    ev_ids.append(rid)
                    r_ln = (rt.get("register_lines") or {}).get("VTOR", 1)
                    sw_locs.append({
                        "evidence_id": rid, "file": rt["file"],
                        "line_start": r_ln, "line_end": r_ln,
                        "peripheral": "BOOTLOADER", "field": "SCB_VTOR",
                    })
                    mismatch_msgs.append(f"运行态快照/日志 {rid} 实测 SCB->VTOR=0x{r_vtor:08X}")
            if mismatch_msgs:
                vtor_mismatch_found = True
                f_vtor = next_fact(
                    "bootloader_vtor_mismatch", ev_ids,
                    {"expected_app_origin": f"0x{expected_addr:08X}", "expected_offset": f"0x{expected_off:X}"},
                    trust="static_intent", target={"peripheral": "BOOTLOADER"},
                )
                facts.append(f_vtor)
                findings.append({
                    "rule_id": "FW_BOOTLOADER_VTOR_MISMATCH",
                    "category": "固件配置",
                    "target": "SCB_VTOR",
                    "result": "conflict",
                    "facts": [f_vtor],
                    "fact_ids": [f_vtor["fact_id"]],
                    "evidence_ids": list(dict.fromkeys(ev_ids)),
                    "software_locations": sw_locs[:6],
                    "alternatives": ["若 Bootloader 跳转前已替 App 写好 SCB->VTOR 且 App 未覆盖重写，则需核对跳转前后寄存器实测值"],
                    "missing": ["controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"链接脚本 {ld_fid} 将 App 起始地址链接在 {ld_reg['origin_hex']}（偏移 0x{expected_off:X}），"
                        f"但 {'；'.join(mismatch_msgs[:4])}，与 App 真实中断向量表地址冲突，"
                        "触发中断时可能从旧向量表取址。需核对跳转时序和首次异常现场。"
                    ),
                    "repair": f"将 App 中 `VECT_TAB_OFFSET` 改为相对偏移 `0x{expected_off:X}`（使 `SCB->VTOR` 指向绝对基址 `{ld_reg['origin_hex']}`），并确保满足 Cortex-M 向量表对齐要求后复测。",
                    "revision": "通过构建脚本将链接脚本 APP_ORIGIN 宏自动同步到固件 VECT_TAB_OFFSET，避免手工维护漂移。",
                    "verify": "修正 VTOR 后从 Bootloader 跳转至 App，读取 SCB->VTOR 等于预期基址且开启中断后稳定运行。",
                })
                break

        # Case B: Runtime VTOR vs .map .isr_vector mismatch (even without .ld uploaded)
        if not vtor_mismatch_found and rt_vtors and map_vectors:
            rid0, rt0, r_vtor = rt_vtors[0]
            _, mv0 = map_vectors[0]
            if r_vtor != mv0["vector_table_addr"]:
                vtor_mismatch_found = True
                ev_ids = [rid0, mv0["map_evidence_id"]]
                f_vm = next_fact(
                    "bootloader_vtor_map_mismatch", ev_ids,
                    {"runtime_vtor": f"0x{r_vtor:08X}", "map_vector_table": mv0["vector_table_addr_hex"]},
                    trust="runtime_log", target={"peripheral": "BOOTLOADER"},
                )
                facts.append(f_vm)
                r_ln = (rt0.get("register_lines") or {}).get("VTOR", 1)
                findings.append({
                    "rule_id": "FW_BOOTLOADER_VTOR_MISMATCH",
                    "category": "固件配置",
                    "target": "SCB_VTOR",
                    "result": "conflict",
                    "facts": [f_vm],
                    "fact_ids": [f_vm["fact_id"]],
                    "evidence_ids": list(dict.fromkeys(ev_ids)),
                    "software_locations": [{
                        "evidence_id": rid0, "file": rt0["file"],
                        "line_start": r_ln, "line_end": r_ln,
                        "peripheral": "BOOTLOADER", "field": "SCB_VTOR",
                    }],
                    "alternatives": ["需确认上传的 .map 文件与板上当前烧录的 App 构建一致"],
                    "missing": ["controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"运行态寄存器 {rid0} 测得 SCB->VTOR=0x{r_vtor:08X}，与符号表 {mv0['map_evidence_id']} 中 "
                        f"App 中断向量表地址 {mv0['vector_table_addr_hex']} 不一致，跳转后首次中断即会引发 HardFault。"
                    ),
                    "repair": f"在 App 启动早期将 SCB->VTOR 重定位至 {mv0['vector_table_addr_hex']} 后复测 Bootloader 跳转。",
                    "revision": "在 Bootloader 跳转与 App SystemInit 双端统一校验向量表基址。",
                    "verify": "复测跳转后 SCB->VTOR 与 .map 向量表一致且所有中断正常响应。",
                })

        # Case C: Bootloader jump without disabling IRQs / SysTick
        for fid, jh in fw_jump_hazards:
            f_jh = next_fact(
                "fw_bootloader_jump_irq_hazard", [fid], jh,
                trust="static_intent", target={"peripheral": "BOOTLOADER"},
            )
            facts.append(f_jh)
            findings.append({
                "rule_id": "FW_BOOTLOADER_VTOR_MISMATCH",
                "category": "运行逻辑",
                "target": jh.get("function") or "BOOTLOADER",
                "result": "conflict",
                "facts": [f_jh],
                "fact_ids": [f_jh["fact_id"]],
                "evidence_ids": [fid],
                "software_locations": [{**jh["source"], "peripheral": "BOOTLOADER", "field": "JumpToApp"}],
                "alternatives": ["若调用跳转函数前已在外部关闭全局中断与 SysTick，则实际可安全交接"],
                "missing": ["controlled_retest"],
                "eligible_for_confirmation": False,
                "observation": (
                    f"固件 {fid} 的 Bootloader 跳转函数 {jh.get('function') or 'Jump'}（L{jh['source']['line_start']}–L{jh['source']['line_end']}）"
                    "在调用 `__set_MSP` 跳入 App 前未见关闭全局中断（`__disable_irq`）或停止 `SysTick->CTRL=0` / `HAL_DeInit`，"
                    "跳转瞬间若触发定时中断极易 HardFault。"
                ),
                "repair": "在跳转 App 前执行 `__disable_irq()`、`SysTick->CTRL = 0`、清除 NVIC 挂起中断并 `HAL_DeInit()`，在 App 完成 VTOR 配置后再开中断。",
                "revision": "固化标准化 Bootloader→App 安全交接清单（关中断→停 SysTick→清外设→切 VTOR/MSP→跳转）。",
                "verify": "连续 50 次 Bootloader 跳转启动 App 零崩溃。",
            })

    # ------------------------------------------------------------------ #
    # 12. Stage 3 (P2): Flash vs EEPROM Separation (never mix Flash & EEPROM!)
    # ------------------------------------------------------------------ #
    if family in ("flash", "i2c", "auto"):
        fw_eeprom_hz = [(fid, hz) for fid, fr in firmware_analyses.items()
                        for hz in (fr.get("flash_eeprom_hazards") or ())
                        if hz.get("issue") == "eeprom_write_missing_twr_wait"]
        fw_flash_hz = [(fid, hz) for fid, fr in firmware_analyses.items()
                       for hz in (fr.get("flash_eeprom_hazards") or ())
                       if hz.get("issue") != "eeprom_write_missing_twr_wait"]
        rt_eeprom_err = [(rid, rt, e) for rid, rt in runtime_analyses.items()
                         for e in (rt.get("flash_eeprom_errors") or ())
                         if e.get("type") == "eeprom_error"]
        rt_flash_err = [(rid, rt, e) for rid, rt in runtime_analyses.items()
                        for e in (rt.get("flash_eeprom_errors") or ())
                        if e.get("type") != "eeprom_error"]

        if fw_eeprom_hz or rt_eeprom_err:
            ev_ids, sw_locs, obs_parts = [], [], []
            tgt = "EEPROM"
            if fw_eeprom_hz:
                fid0, hz0 = fw_eeprom_hz[0]
                ev_ids.append(fid0)
                tgt = hz0.get("instance") or "EEPROM"
                sw_locs.append({**hz0["source"], "peripheral": tgt, "field": hz0["issue"]})
                obs_parts.append(
                    f"固件 {fid0}（L{hz0['source']['line_start']}）对同一 EEPROM 地址连续调用 `HAL_I2C_Mem_Write` 但两次调用之间未等待写入周期 t_WR（约 5 ms）或轮询 `HAL_I2C_IsDeviceReady`"
                )
            if rt_eeprom_err:
                rid0, rt0, e0 = rt_eeprom_err[0]
                ev_ids.append(rid0)
                sw_locs.append({"evidence_id": rid0, "file": rt0["file"], "line_start": e0["line"], "line_end": e0["line"], "peripheral": tgt, "field": "eeprom_error"})
                obs_parts.append(f"运行日志 {rid0} 记录到 EEPROM 写入异常（{e0['detail']}）")
            f_ee = next_fact(
                "eeprom_write_timing_or_error", ev_ids,
                {"fw_hazard": fw_eeprom_hz[0][1]["issue"] if fw_eeprom_hz else None,
                 "rt_error": rt_eeprom_err[0][2]["detail"] if rt_eeprom_err else None},
                trust="runtime_log" if rt_eeprom_err else "static_intent",
                target={"peripheral": tgt},
            )
            facts.append(f_ee)
            findings.append({
                "rule_id": "FW_FLASH_EEPROM_POWERLOSS",
                "category": "驱动与协议",
                "target": tgt,
                "result": "conflict",
                "facts": [f_ee],
                "fact_ids": [f_ee["fact_id"]],
                "evidence_ids": list(dict.fromkeys(ev_ids)),
                "software_locations": sw_locs[:6],
                "alternatives": ["硬件 WP 写保护脚拉高、页边界回卷或供电跌落同样会导致 EEPROM 写失败"],
                "missing": ["bus_waveform", "controlled_retest"],
                "eligible_for_confirmation": False,
                "observation": "；".join(obs_parts) + "，易导致连续写返回 NACK 或参数写入不完整。",
                "repair": "在每次 EEPROM 页写后增加 `HAL_I2C_IsDeviceReady` ACK 轮询（或 ≥5 ms 延时）并注意跨页切分后复测。",
                "revision": "在 EEPROM 驱动层统一封装页切分、t_WR 轮询与 CRC 校验。",
                "verify": "连续 100 次背靠背读写后参数读回与 CRC 校验 100% 通过。",
            })

        if fw_flash_hz or rt_flash_err:
            ev_ids, sw_locs, obs_parts = [], [], []
            if fw_flash_hz:
                fid0, hz0 = fw_flash_hz[0]
                ev_ids.append(fid0)
                sw_locs.append({**hz0["source"], "peripheral": "FLASH", "field": hz0["issue"]})
                obs_parts.append(
                    f"固件 {fid0}（L{hz0['source']['line_start']}）在函数内调用 `{hz0['api']}` 擦写内部 Flash 前未见 `HAL_FLASH_Unlock()` 解锁"
                )
            if rt_flash_err:
                rid0, rt0, e0 = rt_flash_err[0]
                ev_ids.append(rid0)
                sw_locs.append({"evidence_id": rid0, "file": rt0["file"], "line_start": e0["line"], "line_end": e0["line"], "peripheral": "FLASH", "field": e0["type"]})
                obs_parts.append(f"运行日志/快照 {rid0} 记录到内部 Flash 擦写或校验异常（{e0['detail']}）")
            f_fl = next_fact(
                "flash_corruption_or_unlock", ev_ids,
                {"fw_hazard": fw_flash_hz[0][1]["issue"] if fw_flash_hz else None,
                 "rt_error": rt_flash_err[0][2]["detail"] if rt_flash_err else None},
                trust="runtime_log" if rt_flash_err else "static_intent",
                target={"peripheral": "FLASH"},
            )
            facts.append(f_fl)
            findings.append({
                "rule_id": "FW_FLASH_EEPROM_POWERLOSS",
                "category": "驱动与协议",
                "target": "FLASH",
                "result": "conflict",
                "facts": [f_fl],
                "fact_ids": [f_fl["fact_id"]],
                "evidence_ids": list(dict.fromkeys(ev_ids)),
                "software_locations": sw_locs[:6],
                "alternatives": ["若 Flash 擦写瞬间发生供电跌落（BOR），也会产生半页写入损坏或 0xFFFFFFFF"],
                "missing": ["power_rail_waveform", "controlled_retest"],
                "eligible_for_confirmation": False,
                "observation": "；".join(obs_parts) + "，易导致写保护错误或掉电后配置扇区损坏/CRC 校验失败。",
                "repair": "在内部 Flash 擦写前执行 `HAL_FLASH_Unlock()`、开启 BOR/PVD 掉电监测并采用双页交替 + CRC32 原子提交。",
                "revision": "参数存储统一采用「双缓冲页 + 版本号 + CRC32 + 掉电电压监控」机制，避免单页就地擦除。",
                "verify": "连续擦写及随机断电冲击测试后参数 CRC 校验 100% 通过。",
            })

    # ------------------------------------------------------------------ #
    # 13. Stage 3 (P2): CAN Bit-Timing / Filter / Mode vs Electrical (strict instance isolation!)
    # ------------------------------------------------------------------ #
    if family in ("can", "auto"):
        tgt_can_inst = target_label if re.fullmatch(r"(?:FD)?CAN\d+", target_label) else None
        can_waves = [
            (eid, w) for eid, w in valid_waves.items()
            if w.get("task") == "can"
            and (not tgt_can_inst or _infer_wave_can_inst(eid, w, store_items) in (None, tgt_can_inst))
        ]
        # 13a. Electrical CANH/CANL polarity swap or bus stuck dominant (Hardware!)
        for eid_w, w in can_waves:
            if w.get("can_polarity_swapped"):
                f_csw = next_fact(
                    "can_polarity_swapped", [eid_w],
                    {"vdiff_min_V": w.get("vdiff_min_V"), "vdiff_max_V": w.get("vdiff_max_V")},
                    target={"peripheral": _infer_wave_can_inst(eid_w, w, store_items) or "CAN", "point": w.get("point") or "CANH/CANL"},
                )
                facts.append(f_csw)
                findings.append({
                    "rule_id": "HW_CAN_POLARITY_SWAPPED",
                    "category": "设计缺陷",
                    "target": w.get("point") or _infer_wave_can_inst(eid_w, w, store_items) or "CAN",
                    "result": "conflict",
                    "facts": [f_csw],
                    "fact_ids": [f_csw["fact_id"]],
                    "evidence_ids": [eid_w],
                    "software_locations": [],
                    "alternatives": ["示波器探头夹反了 CANH 与 CANL 也会产生镜像负差分电压"],
                    "missing": ["verify_probe_and_swap_test"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"CAN 差分波形 {eid_w} 实测 CANH-CANL 显性期间为负值（最低 {w.get('vdiff_min_V')} V，最高 {w.get('vdiff_max_V')} V），"
                        "强指向硬件 CANH/CANL 线序反接（排除纯固件波特率或过滤器错误）。"
                    ),
                    "repair": "先核实示波器通道对应关系，确认无误后对调 CANH 与 CANL 接线或检查收发器引脚封装定义。",
                    "revision": "在接插件丝印明确标注 CANH/CANL 并复核收发器（如 TJA1050/SN65HVD230）引脚排列。",
                    "verify": "修正极性后复测 CANH-CANL 显性约为 +2 V、隐性约 0 V 且报文正常收发。",
                })
            elif w.get("can_stuck_dominant"):
                f_cst = next_fact(
                    "can_stuck_dominant", [eid_w],
                    {"dominant_ratio": w.get("dominant_ratio")},
                    target={"peripheral": _infer_wave_can_inst(eid_w, w, store_items) or "CAN"},
                )
                facts.append(f_cst)
                findings.append({
                    "rule_id": "HW_CAN_BUS_STUCK_DOMINANT",
                    "category": "其他",
                    "target": w.get("point") or _infer_wave_can_inst(eid_w, w, store_items) or "CAN",
                    "result": "conflict",
                    "facts": [f_cst],
                    "fact_ids": [f_cst["fact_id"]],
                    "evidence_ids": [eid_w],
                    "software_locations": [],
                    "alternatives": ["某节点 TX 引脚被固件误配为低电平推挽输出也会把收发器永久拉在显性态"],
                    "missing": ["isolate_can_node"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"CAN 波形 {eid_w} 显示总线 {round((w.get('dominant_ratio') or 0) * 100, 1)}% 时间停留在显性态，"
                        "存在总线显性卡死、收发器损坏或某节点 CAN_TX 被拉低。"
                    ),
                    "repair": "逐一断开总线节点并用万用表测终端电阻（正常双端并联约 60 Ω）与 CAN_TX 静态电平。",
                    "revision": "选用带 TXD 显性超时保护的 CAN 收发器并在总线入口增加 ESD 与共模滤波。",
                    "verify": "隔离故障节点后总线空闲恢复隐性 0 V 差分且通信恢复。",
                })

        # 13b. CAN / TWAI firmware hazards (distinct loopback vs listen-only vs no-ack vs filter disabled)
        for fid, fr in firmware_analyses.items():
            for hz in fr.get("can_hazards") or ():
                inst_c = hz.get("instance") or "CAN1"
                if tgt_can_inst and inst_c != tgt_can_inst:
                    continue
                f_chz = next_fact(
                    f"fw_{hz['issue']}", [fid], hz,
                    trust="static_intent", target={"peripheral": inst_c},
                )
                facts.append(f_chz)
                if hz["issue"] == "can_loopback_mode_active":
                    obs = f"固件 {fid} 将 {inst_c} 配为内部回环测试模式 `{hz.get('mode')}`，报文只在芯片内部回环不会正常参与外部总线仲裁。"
                    rep = f"将 {inst_c}.Init.Mode 改为 CAN_MODE_NORMAL 后重测总线波形。"
                elif hz["issue"] == "can_listen_only_mode":
                    obs = f"ESP32 固件 {fid} 将 TWAI 控制器配为只听模式 `TWAI_MODE_LISTEN_ONLY`，节点不会向总线发送帧或回 ACK。"
                    rep = "将 TWAI 工作模式切换为 `TWAI_MODE_NORMAL` 后复测总线双向通信。"
                elif hz["issue"] == "can_no_ack_mode":
                    obs = f"ESP32 固件 {fid} 将 TWAI 控制器配为自测无应答模式 `TWAI_MODE_NO_ACK`（单节点自测模式，不遵循标准外部 ACK 校验语义）。"
                    rep = "接入真实多节点总线时将 TWAI 模式切换为 `TWAI_MODE_NORMAL` 后复测。"
                else:
                    obs = f"固件 {fid} 中 {inst_c} 接收过滤器 `FilterActivation` 处于禁用态（DISABLE），将导致硬件丢弃全部接收帧，外观极像硬件收不到数据。"
                    rep = f"在 {inst_c} 初始化中配置至少一个有效接收过滤器并设置 FilterActivation = ENABLE 后复测。"
                findings.append({
                    "rule_id": "FW_CAN_BITTIMING_FILTER",
                    "category": "固件配置",
                    "target": inst_c,
                    "result": "conflict",
                    "facts": [f_chz],
                    "fact_ids": [f_chz["fact_id"]],
                    "evidence_ids": [fid],
                    "software_locations": [{**hz["source"], "peripheral": inst_c, "field": hz["issue"]}],
                    "alternatives": ["板上实际烧录固件版本可能已切回正常通信模式"],
                    "missing": ["measured_can_waveform", "controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": obs,
                    "repair": rep,
                    "revision": "在发布构建中通过编译断言禁止启用 CAN/TWAI 测试模式，并强制检查过滤器初始化返回值。",
                    "verify": "修改配置后实测外部 CAN 总线双向收发正常且无 BUS_OFF 错误。",
                })

        # 13c. CAN bitrate mismatch with strict instance binding & full APB1 evidence attribution
        apb1_sources = [
            (afid, int(fr["clock_params"]["apb1_hz"]["value"]))
            for afid, fr in firmware_analyses.items()
            if isinstance(((fr.get("clock_params") or {}).get("apb1_hz") or {}).get("value"), int)
        ]
        unique_apb1_vals = {v for _, v in apb1_sources}
        shared_apb1 = apb1_sources[0] if len(unique_apb1_vals) == 1 else None
        for eid_w, w in can_waves:
            w_bps = w.get("estimated_bitrate_bps")
            if not w_bps or w.get("can_polarity_swapped") or w.get("can_stuck_dominant"):
                continue
            w_can_inst = _infer_wave_can_inst(eid_w, w, store_items)
            for fid, fr in firmware_analyses.items():
                for c_inst, ccfg in (fr.get("can_configs") or {}).items():
                    if tgt_can_inst and c_inst != tgt_can_inst:
                        continue
                    if w_can_inst and c_inst and w_can_inst != c_inst:
                        continue
                    ev_used = [eid_w, fid]
                    fw_bps = ccfg.get("estimated_bitrate_bps") or (ccfg.get("bitrate_bps") or {}).get("value")
                    if not fw_bps and shared_apb1 and ccfg.get("prescaler_int") and ccfg.get("tq_total"):
                        fw_bps = round(shared_apb1[1] / (ccfg["prescaler_int"] * ccfg["tq_total"]), 1)
                        if shared_apb1[0] not in ev_used:
                            ev_used.append(shared_apb1[0])
                    if not isinstance(fw_bps, (int, float)) or fw_bps <= 0:
                        continue
                    err_r = abs(w_bps / fw_bps - 1.0)
                    if err_r > RATIO_TOLERANCE:
                        f_cb = next_fact(
                            "can_bitrate_mismatch", ev_used,
                            {"measured_bps": w_bps, "firmware_bps": fw_bps, "ratio": round(w_bps / fw_bps, 3)},
                            unit="bps", target={"peripheral": c_inst},
                        )
                        facts.append(f_cb)
                        src_c = (ccfg.get("Prescaler") or ccfg.get("NominalPrescaler") or ccfg.get("bitrate_bps") or {}).get("source")
                        sw_locs = [{**src_c, "peripheral": c_inst, "field": "BitTiming"}] if src_c else []
                        findings.append({
                            "rule_id": "FW_CAN_BITTIMING_FILTER",
                            "category": "固件配置",
                            "target": c_inst,
                            "result": "conflict",
                            "facts": [f_cb],
                            "fact_ids": [f_cb["fact_id"]],
                            "evidence_ids": ev_used,
                            "software_locations": sw_locs,
                            "alternatives": ["APB1 时钟源配置偏差或晶振频率与宏定义不符也会等比例偏移 CAN 波特率"],
                            "missing": ["controlled_can_retest_with_after_waveform"],
                            "eligible_for_confirmation": False,
                            "observation": (
                                f"CAN 波形 {eid_w} 实测位速率约 {w_bps:.0f} bps（最接近标准 {w.get('nearest_standard_bitrate_bps')} bps），"
                                f"与固件 {fid} {c_inst} 计算速率 {fw_bps:.0f} bps 偏差 {err_r * 100:.1f}%，将导致总线大量位错误或 BUS_OFF。"
                            ),
                            "repair": f"核对 APB1 时钟与 {c_inst} Prescaler/TimeSeg1/TimeSeg2 位时序参数（采样点建议 75%~87.5%）后重抓波形。",
                            "revision": "在 CAN 驱动头文件中按真实 PCLK1 自动静态断言校验目标波特率。",
                            "verify": "修正位时序后复测 CAN 波形速率与目标一致，且无 ACK/Stuff 错误或 BUS_OFF。",
                        })

        # 13d. Consume runtime CAN_ESR / BUS_OFF bus_errors when no CAN conflict already emitted
        if not any(f.get("rule_id") in ("FW_CAN_BITTIMING_FILTER", "HW_CAN_POLARITY_SWAPPED", "HW_CAN_BUS_STUCK_DOMINANT") for f in findings):
            for rid, rt in runtime_analyses.items():
                can_errs = [e for e in (rt.get("bus_errors") or ()) if e.get("bus") == "CAN"]
                if not can_errs:
                    continue
                e0 = can_errs[0]
                inst_e = e0.get("instance") or "CAN1"
                if tgt_can_inst and inst_e != tgt_can_inst:
                    continue
                f_ce = next_fact("runtime_can_bus_error", [rid], e0, trust="runtime_log", target={"peripheral": inst_e})
                facts.append(f_ce)
                findings.append({
                    "rule_id": "FW_CAN_BITTIMING_FILTER",
                    "category": "驱动与协议",
                    "target": inst_e,
                    "result": "conflict",
                    "facts": [f_ce],
                    "fact_ids": [f_ce["fact_id"]],
                    "evidence_ids": [rid],
                    "software_locations": [{
                        "evidence_id": rid, "file": rt["file"],
                        "line_start": e0.get("line", 1), "line_end": e0.get("line", 1),
                        "peripheral": inst_e, "field": "CAN_Error",
                    }],
                    "alternatives": ["缺少 120 Ω 终端电阻、CANH/CANL 反接或总线上无其他节点回 ACK 同样会推高 TEC 并触发 BUS_OFF"],
                    "missing": ["measured_can_waveform", "controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": f"运行日志/快照 {rid} 记录到 {inst_e} 总线错误（{e0.get('detail')}），需结合 CANH/CANL 差分波形区分位时序错配与物理层故障。",
                    "repair": "抓取 CANH/CANL 差分波形核对极性、终端电阻（约 60 Ω）与实测位宽，再对照固件 CAN 位时序配置。",
                    "revision": "在 CAN 驱动中开启 AutoBusOff 自动恢复并记录 TEC/REC 错误计数。",
                    "verify": "排除错误源后 CAN 双向收发正常且 CAN_ESR 错误标志归零。",
                })

    # ------------------------------------------------------------------ #
    # 14. Stage 3 (P2): RS485 DE Premature Deassert (strict instance & full-frame closure!)
    # ------------------------------------------------------------------ #
    if family in ("rs485", "uart", "auto"):
        tgt_485_inst = target_label if re.fullmatch(r"(?:LP)?USART?\d+", target_label) else None
        rs485_waves = [
            (eid, w) for eid, w in valid_waves.items()
            if w.get("task") == "rs485"
            and (not tgt_485_inst or _infer_wave_rs485_inst(eid, w, store_items) in (None, tgt_485_inst))
        ]
        premature_485 = [
            (eid, w) for eid, w in rs485_waves
            if w.get("de_premature_deassert") or w.get("de_never_asserted")
        ]
        fw_485_hz = [
            (fid, hz) for fid, fr in firmware_analyses.items()
            for hz in (fr.get("rs485_hazards") or ())
            if not tgt_485_inst or hz.get("instance") in (None, tgt_485_inst)
        ]
        if premature_485 or fw_485_hz:
            ev_ids = []
            sw_locs = []
            fact_ids = []
            obs_parts = []
            pw_inst = _infer_wave_rs485_inst(premature_485[0][0], premature_485[0][1], store_items) if premature_485 else None
            matched_fw_485 = [
                (fid, hz) for fid, hz in fw_485_hz
                if not (pw_inst and hz.get("instance") and pw_inst != hz.get("instance"))
            ]
            inst_485 = (
                (matched_fw_485[0][1].get("instance") if matched_fw_485 else None)
                or pw_inst
                or tgt_485_inst
                or "RS485"
            )
            if premature_485:
                pw_eid, pw = premature_485[0]
                ev_ids.append(pw_eid)
                f_485_w = next_fact(
                    "rs485_de_premature_deassert", [pw_eid],
                    {
                        "de_channel": pw.get("de_channel"),
                        "tx_edges_while_de_low": pw.get("tx_edges_while_de_low", 0),
                        "tx_edges_after_de_drop": pw.get("tx_edges_after_de_drop", 0),
                        "de_never_asserted": bool(pw.get("de_never_asserted")),
                    },
                    target={"peripheral": inst_485, "point": pw.get("de_channel") or "RS485_DE"},
                )
                facts.append(f_485_w)
                fact_ids.append(f_485_w["fact_id"])
                if pw.get("de_never_asserted"):
                    obs_parts.append(f"波形 {pw_eid} 实测 RS485 方向脚 {pw.get('de_channel') or 'DE'} 在 TX 发送期间全程未拉高")
                else:
                    obs_parts.append(
                        f"波形 {pw_eid} 实测 RS485 方向脚 {pw.get('de_channel') or 'DE'} 未完整包覆发送过程"
                        f"（DE 为低期间存在 {pw.get('tx_edges_while_de_low', 0)} 次 TX 跳变，DE 拉低后仍有 {pw.get('tx_edges_after_de_drop', 0)} 次跳变）"
                    )
            if matched_fw_485:
                hz_fid, hz = matched_fw_485[0]
                ev_ids.append(hz_fid)
                f_485_fw = next_fact(
                    "fw_rs485_de_timing_hazard", [hz_fid],
                    {"api": hz["api"], "de_pin": hz["de_pin"]},
                    trust="static_intent", target={"peripheral": inst_485},
                )
                facts.append(f_485_fw)
                fact_ids.append(f_485_fw["fact_id"])
                sw_locs.append({**hz["source"], "peripheral": inst_485, "field": "RS485_DE_Timing"})
                obs_parts.append(
                    f"固件 {hz_fid}（{hz['source'].get('function') or hz['source']['file']}:L{hz['source']['line_start']}–L{hz['source']['line_end']}）"
                    f"在异步调用 `{hz['api']}` 后未等待发送完成中断（TC）即直接拉低方向脚 `{hz['de_pin']}`"
                )

            # Controlled single-variable retest closure:
            # 1) Bound after-waveform must pass strict full-frame coverage (de_covers_full_tx == True)
            # 2) Instance must match (refuse USART3 normal wave confirming USART2 fault!)
            # 3) Change summary must actually target RS485 DE/direction/TC timing (not unrelated baud edit!)
            confirmed = False
            retest_ev = None
            is_cond_485 = bool(matched_fw_485 and matched_fw_485[0][1].get("resolution") == "conditional")
            _DE_CHANGE_RE = re.compile(r"(?:485|rs485|de|re|dir|方向|使能|tc|txcplt|回调|释放|发完|移位)", re.I)
            if premature_485 and not is_cond_485:
                pw_eid0 = premature_485[0][0]
                eff_485_inst = pw_inst or (matched_fw_485[0][1].get("instance") if matched_fw_485 else None)
                # Detect multi-instance ambiguity across premature RS485 waves
                distinct_fault_insts = {
                    inst_x for inst_x in (_infer_wave_rs485_inst(e, w, store_items) for e, w in premature_485)
                    if inst_x
                }
                clean_485 = []
                for ew2, w2 in rs485_waves:
                    if ew2 == pw_eid0 or w2.get("de_covers_full_tx") is not True:
                        continue
                    w2_inst = _infer_wave_rs485_inst(ew2, w2, store_items)
                    if eff_485_inst and w2_inst and w2_inst != eff_485_inst:
                        continue
                    clean_485.append((ew2, w2_inst))
                cand_retests = _sw_retests_for(store_items, "rs485", eff_485_inst or "RS485")
                for r_eid, rd in cand_retests:
                    bound_sha = rd.get("capture_sha256")
                    chg = str(rd.get("change_summary") or "")
                    if not (rd.get("only_target_changed") is True and rd.get("passed") is True and bound_sha):
                        continue
                    if not _DE_CHANGE_RE.search(chg):
                        continue
                    r_inst = uart_instance_label(rd.get("point"))
                    if len(distinct_fault_insts) > 1 and not r_inst:
                        continue
                    if eff_485_inst and r_inst and r_inst != eff_485_inst:
                        continue
                    matched_after = [
                        ew2 for ew2, w2_inst in clean_485
                        if (store_items.get(ew2) or {}).get("sha256") == bound_sha
                        and not (r_inst and w2_inst and r_inst != w2_inst)
                    ]
                    if matched_after:
                        confirmed = True
                        retest_ev = (r_eid, matched_after[0])
                        f_ret = next_fact(
                            "rs485_de_retest_recovered", [r_eid, matched_after[0]],
                            {"de_covers_full_tx": True, "de_premature_deassert": False},
                            trust="controlled_retest", target={"peripheral": inst_485},
                        )
                        facts.append(f_ret)
                        fact_ids.append(f_ret["fact_id"])
                        ev_ids.extend([r_eid, matched_after[0]])
                        break

            conf_obs = ""
            if confirmed and retest_ev:
                if matched_fw_485:
                    conf_obs = f"按单变量复测 {retest_ev[0]} 修改 DE 释放时机后，新波形 {retest_ev[1]} 已证实 DE 完整包覆整帧（含末位停止位）并随后释放，闭环确认。"
                else:
                    conf_obs = f"受控复测 {retest_ev[0]} 与绑定新波形 {retest_ev[1]} 已证实修改 DE 时序后 DE 完整包覆发送窗口并正常释放，闭环确认。"
            findings.append({
                "rule_id": "FW_RS485_DE_TIMING",
                "category": "驱动与协议",
                "target": inst_485,
                "result": "conflict",
                "facts": facts[-len(fact_ids):],
                "fact_ids": fact_ids,
                "evidence_ids": list(dict.fromkeys(ev_ids)),
                "software_locations": sw_locs[:6],
                "alternatives": [
                    "需确认 RS485 收发器 DE/RE 硬件电路未接反极性，且 A/B 偏置与 120 Ω 终端匹配正常",
                    "板上烧录固件构建可能与上传源码不一致",
                ],
                "missing": [] if confirmed else ["controlled_rs485_retest_with_after_waveform"],
                "eligible_for_confirmation": confirmed,
                "observation": (
                    "；".join(obs_parts) + "，导致 RS485 半双工帧尾字节或停止位被截断、从机频报 CRC/帧错误，极易误判为收发器损坏或总线干扰。"
                    + conf_obs
                ),
                "repair": (
                    "本板已完成 RS485 DE 释放时序修复并通过复测波形闭环验证，无需改动硬件。"
                    if confirmed else
                    "将 RS485 DE 拉低移至 `HAL_UART_TxCpltCallback`（硬件等待移位寄存器 TC 置位后）再释放，切勿在 DMA/IT 启动后或 TXE 置位时拉低 DE。"
                ),
                "revision": "优先使用支持硬件自动 RS485 DE 控制的 UART 外设（HAL_RS485Ex_Init）或在驱动层统一托管 TC 回调释放 DE。",
                "verify": "单变量修正 DE 释放时机后重抓 TX+DE 波形，确认 DE 完整包覆末字节停止位并随后释放，且帧 CRC 零错误。",
            })
        else:
            # Consume runtime RS485 framing/truncation bus_errors when no waveform/firmware hazard present
            for rid, rt in runtime_analyses.items():
                rs_errs = [e for e in (rt.get("bus_errors") or ()) if e.get("bus") == "RS485"]
                if not rs_errs:
                    continue
                e0 = rs_errs[0]
                f_re = next_fact("runtime_rs485_error", [rid], e0, trust="runtime_log", target={"peripheral": "RS485"})
                facts.append(f_re)
                findings.append({
                    "rule_id": "FW_RS485_DE_TIMING",
                    "category": "驱动与协议",
                    "target": e0.get("instance") or "RS485",
                    "result": "conflict",
                    "facts": [f_re],
                    "fact_ids": [f_re["fact_id"]],
                    "evidence_ids": [rid],
                    "software_locations": [{"evidence_id": rid, "file": rt["file"], "line_start": e0.get("line", 1), "line_end": e0.get("line", 1), "peripheral": "RS485", "field": "RS485_Error"}],
                    "alternatives": ["A/B 极性反接、波特率偏差或总线共模干扰同样会导致 RS485 CRC/帧错"],
                    "missing": ["measured_rs485_waveform", "controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": f"运行日志 {rid} 记录到 RS485 通信错误（{e0.get('detail')}），建议同步抓取 TX+DE 波形核查是否存在 DE 提前拉低。",
                    "repair": "同步采集 RS485 TX 与 DE 波形核查 DE 是否完整包覆末字节停止位，并核对 A/B 偏置与波特率。",
                    "revision": "在 RS485 驱动中统一由 UART TC 中断释放 DE。",
                    "verify": "复测 TX+DE 波形与 Modbus/帧 CRC 校验均正常。",
                })

    # ------------------------------------------------------------------ #
    # 15. Stage 3 (P2): USB 48 MHz Clock / Init vs D+/D- Electrical Pull-up
    # ------------------------------------------------------------------ #
    if family in ("usb", "clock", "auto"):
        usb_waves = [(eid, w) for eid, w in valid_waves.items() if w.get("task") == "usb"]
        for eid_w, w in usb_waves:
            if w.get("usb_ls_pullup_detected"):
                f_usw = next_fact(
                    "usb_dp_dm_swapped", [eid_w],
                    {"dp_high_V": w.get("dp_high_V"), "dm_high_V": w.get("dm_high_V")},
                    target={"peripheral": "USB"},
                )
                facts.append(f_usw)
                findings.append({
                    "rule_id": "HW_USB_DP_DM_SWAPPED",
                    "category": "设计缺陷",
                    "target": "USB",
                    "result": "conflict",
                    "facts": [f_usw],
                    "fact_ids": [f_usw["fact_id"]],
                    "evidence_ids": [eid_w],
                    "software_locations": [],
                    "alternatives": ["若目标芯片刻意设计为低速（LS 1.5 Mbps）USB 设备，则 D- 上拉为正常现象"],
                    "missing": ["verify_usb_dp_dm_routing"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"USB 波形 {eid_w} 实测仅 D- 被拉高至 {w.get('dm_high_V')} V 而 D+ 保持低电平（{w.get('dp_high_V')} V），"
                        "对于全速（FS）USB 设备强指向硬件 D+/D- 差分线反接或 1.5 kΩ 上拉误接至 D-。"
                    ),
                    "repair": "核对 Type-C/Micro-USB 接口到 MCU 的 D+/D- 走线与 1.5 kΩ 上拉电阻位置。",
                    "revision": "在 USB 差分对原理图严格核对 D+/D- 极性并做 90 Ω 差分阻抗匹配。",
                    "verify": "修正后复测 D+ 空闲拉高至 ~3.3 V、D- 约 0 V 且主机顺利完成枚举。",
                })
            elif w.get("vbus_low"):
                f_uvb = next_fact(
                    "usb_vbus_low", [eid_w],
                    {"vbus_min_V": w.get("vbus_min_V"), "vbus_nominal_V": w.get("vbus_nominal_V")},
                    unit="V", target={"peripheral": "USB"},
                )
                facts.append(f_uvb)
                findings.append({
                    "rule_id": "HW_USB_VBUS_DROOP",
                    "category": "其他",
                    "target": "USB_VBUS",
                    "result": "conflict",
                    "facts": [f_uvb],
                    "fact_ids": [f_uvb["fact_id"]],
                    "evidence_ids": [eid_w],
                    "software_locations": [],
                    "alternatives": ["过长 USB 线缆压降或板载浪涌电流触发限流芯片同样会拉低 VBUS"],
                    "missing": ["measure_vbus_current"],
                    "eligible_for_confirmation": False,
                    "observation": f"USB 波形 {eid_w} 实测 VBUS 跌至 {w.get('vbus_min_V')} V（低于 4.4 V），供电不足将导致 USB 反复掉线或无法枚举。",
                    "repair": "排查 VBUS 串接防反接二极管压降、自恢复保险丝阻值及板载上电浪涌电流。",
                    "revision": "优化 USB 供电通路压降并控制 VBUS 滤波电容在 USB 规范 10 µF 上限内。",
                    "verify": "复测接入瞬间 VBUS 稳定 ≥4.75 V 且设备稳定枚举。",
                })
            elif w.get("usb_no_pullup"):
                f_unp = next_fact(
                    "usb_no_pullup", [eid_w],
                    {"dp_high_V": w.get("dp_high_V"), "dm_high_V": w.get("dm_high_V")},
                    target={"peripheral": "USB"},
                )
                facts.append(f_unp)
                findings.append({
                    "rule_id": "FW_USB_ENUM_CLOCK_PULLUP",
                    "category": "固件配置",
                    "target": "USB",
                    "result": "conflict",
                    "facts": [f_unp],
                    "fact_ids": [f_unp["fact_id"]],
                    "evidence_ids": [eid_w],
                    "software_locations": [],
                    "alternatives": [
                        "硬件缺少 D+ 1.5 kΩ 上拉电阻（如 STM32F103 需外置 1.5 kΩ 上拉至 3.3V）",
                        "固件未调用 MX_USB_DEVICE_Init 或未使能内置上拉（OTG/USB_BCDR）",
                    ],
                    "missing": ["check_dp_pullup_resistor_and_usb_init"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"USB 波形 {eid_w} 实测 D+（{w.get('dp_high_V')} V）与 D-（{w.get('dm_high_V')} V）均无上拉电平，"
                        "主机无法检测到设备插入；需核查硬件 1.5 kΩ D+ 上拉电阻是否漏焊，或固件是否已初始化 USB 外设并开启上拉。"
                    ),
                    "repair": "确认该 MCU 是否需要外置 1.5 kΩ 上拉电阻至 3.3 V，并核对固件是否执行 USB 外设初始化与时钟使能。",
                    "revision": "在原理图明确标注 USB D+ 上拉方案（外置受控上拉或片内上拉）并留测试点。",
                    "verify": "补齐上拉或使能 USB 初始化后复测 D+ 上升至 ~3.3 V 且主机识别设备。",
                })

        # Check firmware USB clock != 48 MHz (strict ±0.25% USB Full-Speed requirement)
        for fid, fr in firmware_analyses.items():
            ucfg = fr.get("usb_config") or {}
            uclk = ucfg.get("usb_clk_hz")
            if uclk and isinstance(uclk.get("value"), (int, float)) and uclk["value"] > 0:
                dev_pct = abs(uclk["value"] / 48_000_000.0 - 1.0) * 100.0
                if dev_pct > 0.25:
                    f_uclk = next_fact(
                        "fw_usb_clock_not_48mhz", [fid],
                        {"usb_clk_hz": uclk["value"], "expected_hz": 48_000_000, "deviation_pct": round(dev_pct, 2)},
                        unit="Hz", trust="static_intent", target={"peripheral": "USB"},
                    )
                    facts.append(f_uclk)
                    sw_locs = [{**uclk["source"], "peripheral": "USB", "field": "USB_Clock"}] if uclk.get("source") else []
                    findings.append({
                        "rule_id": "FW_USB_ENUM_CLOCK_PULLUP",
                        "category": "固件配置",
                        "target": "USB",
                        "result": "conflict",
                        "facts": [f_uclk],
                        "fact_ids": [f_uclk["fact_id"]],
                        "evidence_ids": [fid],
                        "software_locations": sw_locs,
                        "alternatives": ["若固件在另一处重配了 PLL48CLK 分频器，需以实测时钟与枚举抓包为准"],
                        "missing": ["controlled_retest"],
                        "eligible_for_confirmation": False,
                        "observation": (
                            f"固件 {fid} 声明/推算的 USB 时钟为 {uclk['value'] / 1e6:.2f} MHz，"
                            f"偏离全速 USB 严格的 48.00 MHz（±0.25%）要求达 {dev_pct:.1f}%，将导致主机枚举失败或提示“无法识别的 USB 设备”。"
                        ),
                        "repair": "调整 RCC PLL 分频与 USB 预分频（如 STM32F1 72 MHz 须配 PLL_DIV1_5 → 48 MHz）后重新验证 USB 枚举。",
                        "revision": "在时钟树配置中锁定 48 MHz 专用分支（优先使用外部晶振 HSE 或带 CRS 的 HSI48）。",
                        "verify": "修正 USB 时钟至 48 MHz 后主机稳定枚举设备且无描述符读取失败。",
                    })

        # Consume runtime USB errors when no USB conflict already emitted
        if not any(f.get("rule_id") in ("FW_USB_ENUM_CLOCK_PULLUP", "HW_USB_DP_DM_SWAPPED", "HW_USB_VBUS_DROOP") for f in findings):
            for rid, rt in runtime_analyses.items():
                usb_errs = [e for e in (rt.get("bus_errors") or ()) if e.get("bus") == "USB"]
                if not usb_errs:
                    continue
                e0 = usb_errs[0]
                f_ue = next_fact("runtime_usb_error", [rid], e0, trust="runtime_log", target={"peripheral": "USB"})
                facts.append(f_ue)
                findings.append({
                    "rule_id": "FW_USB_ENUM_CLOCK_PULLUP",
                    "category": "固件配置",
                    "target": "USB",
                    "result": "conflict",
                    "facts": [f_ue],
                    "fact_ids": [f_ue["fact_id"]],
                    "evidence_ids": [rid],
                    "software_locations": [{"evidence_id": rid, "file": rt["file"], "line_start": e0.get("line", 1), "line_end": e0.get("line", 1), "peripheral": "USB", "field": "USB_Error"}],
                    "alternatives": ["硬件缺 1.5 kΩ D+ 上拉、D+/D- 反接或 VBUS 跌落同样会导致 USB 枚举报错"],
                    "missing": ["measured_usb_waveform", "controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": f"运行日志 {rid} 记录到 USB 异常（{e0.get('detail')}），建议核查 48 MHz 时钟与 D+/D-/VBUS 波形。",
                    "repair": "核对 USB 48 MHz（±0.25%）时钟树配置与 D+ 1.5 kΩ 上拉电平后复测枚举。",
                    "revision": "锁定 HSE/CRS 48 MHz 时钟并在 Type-C 口补齐 CC1/CC2 5.1 kΩ 下拉。",
                    "verify": "主机稳定识别 USB 设备且无描述符读取失败。",
                })

    # ------------------------------------------------------------------ #
    # 16. ESP32 / S3 / C3 Strapping Pin Conflict Check
    # ------------------------------------------------------------------ #
    if family in ("gpio", "bootloader", "reset", "auto"):
        for fid, fr in firmware_analyses.items():
            for sh in fr.get("esp32_strapping_hazards") or ():
                f_st = next_fact(
                    "fw_esp32_strapping_pin_conflict", [fid], sh,
                    trust="static_intent", target={"peripheral": "GPIO", "pin": sh["pin"]},
                )
                facts.append(f_st)
                findings.append({
                    "rule_id": "FW_ESP32_STRAPPING_PIN_CONFLICT",
                    "category": "引脚配置",
                    "target": sh["pin"],
                    "result": "conflict",
                    "facts": [f_st],
                    "fact_ids": [f_st["fact_id"]],
                    "evidence_ids": [fid],
                    "software_locations": [{**sh["source"], "peripheral": "GPIO", "field": sh["pin"]}],
                    "alternatives": ["若硬件已确保上电瞬间该脚处于默认安全电平（或已烧录 eFuse 固化 VDD_SPI 电压），则启动阶段不受影响"],
                    "missing": ["measure_strapping_pin_at_reset", "controlled_retest"],
                    "eligible_for_confirmation": False,
                    "observation": (
                        f"ESP32 固件 {fid}（L{sh['source']['line_start']}）将启动配置脚 `{sh['pin']}` 分配给普通 GPIO/外设并配置了方向或上下拉；"
                        f"{sh['risk']}，极易导致上电无法启动、误进下载模式或 Flash 供电异常。"
                    ),
                    "repair": f"测量复位释放瞬间 {sh['pin']} 对地电平，优先将外设改迁至非 Strapping 引脚，或断开外部强上下拉后复测冷启动。",
                    "revision": "在 ESP32 原理图引脚分配表严格避开 GPIO0/2/12/15（S3 避开 0/3/45/46）驱动带外部偏置的负载。",
                    "verify": "改迁引脚或去除上电偏置冲突后，连续 10 次断电冷启动与烧录均 100% 正常。",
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
