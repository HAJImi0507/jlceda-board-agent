"""Small, reproducible result views. Derived only from current tool outputs and saved rounds."""
from __future__ import annotations

RULE_TITLES = {
    "FW_BOOTLOADER_VTOR_MISMATCH": "应用入口与中断向量表地址不一致",
    "FW_CAN_BITTIMING_FILTER": "CAN 位时序、过滤或工作模式异常",
    "FW_CLOCK_TREE_SCALE_MISMATCH": "时钟与串口速率出现同比例偏差",
    "FW_DMA_REQUEST_MISMATCH": "DMA 请求与外设配置疑点",
    "FW_DRIVER_TIMEOUT_STUCK": "驱动等待与超时路径疑点",
    "FW_ESP32_STRAPPING_PIN_CONFLICT": "启动绑带引脚与外设冲突",
    "FW_FLASH_EEPROM_POWERLOSS": "非易失存储写入时序疑点",
    "FW_GPIO_I2C_PUSH_PULL": "I²C 引脚被配置为推挽输出",
    "FW_HARDFAULT_CONTEXT": "异常寄存器与崩溃现场",
    "FW_I2C_ADDRESS_SHIFT": "I²C 地址参数与总线地址不一致",
    "FW_IRQ_CHAIN_BROKEN": "中断处理链路疑点",
    "FW_RS485_DE_TIMING": "RS485 发送尚未结束，DE 已释放",
    "FW_RTOS_ISR_PRIORITY_API": "中断优先级与 RTOS 调用疑点",
    "FW_RTOS_PRIORITY_INVERSION": "任务阻塞或优先级反转",
    "FW_RTOS_STACK_OVERFLOW": "任务栈空间不足",
    "FW_SPI_MODE_CS_TIMING": "SPI 模式或片选时序异常",
    "FW_STATE_MACHINE_STALL": "状态机停滞或共享变量异常",
    "FW_USB_ENUM_CLOCK_PULLUP": "USB 枚举、时钟与上拉配置疑点",
    "FW_WATCHDOG_RESET_LOOP": "周期重启指向看门狗超时",
    "HW_BROWNOUT_POWER_DROP": "检测到供电跌落，需核对复位时序",
    "HW_CAN_BUS_STUCK_DOMINANT": "CAN 总线持续显性",
    "HW_CAN_POLARITY_SWAPPED": "CAN 差分极性疑似接反",
    "HW_USB_DP_DM_SWAPPED": "USB 数据线极性疑点",
    "HW_USB_VBUS_DROOP": "USB 供电跌落",
}

RETEST_TITLES = {
    "FW_I2C_ADDRESS_SHIFT": "修正地址参数后，目标器件恢复应答",
    "FW_CLOCK_TREE_SCALE_MISMATCH": "修正时钟后，发送速率恢复到配置值",
    "FW_WATCHDOG_RESET_LOOP": "调整任务阻塞逻辑后，复测窗口内未见复位",
    "FW_RS485_DE_TIMING": "调整方向脚时序后，DE 覆盖完整发送过程",
    "FW_SPI_MODE_CS_TIMING": "调整片选时序后，复测未见提前释放",
}


def wave_readings(wave):
    """Show units and directly computed observables. Never fill a missing value with zero."""
    metrics = []

    def add(label, value, unit="", digits=3):
        if value is None or value == "":
            return
        if isinstance(value, float):
            value = f"{value:.{digits}f}" if digits else f"{value:.0f}"
        metrics.append({"label": label, "value": str(value), "unit": unit})

    task = wave.get("task")
    if task == "i2c":
        for label, key in (("地址 NACK", "address_nacks"), ("地址 ACK", "address_acks")):
            if wave.get(key):
                add(label, "、".join(wave[key][:6]))
        add("时钟", wave.get("scl_freq_kHz"), "kHz", 1)
        add("事务", wave.get("transaction_count"))
        if wave.get("bus_stuck_low"):
            add("总线", "持续低电平")
        if wave.get("rise_time_unverifiable"):
            add("上升沿", "采样不足")
    elif task in ("uart", "rs485"):
        add("估算速率", wave.get("baud"), "baud", 0)
        add("位宽", wave.get("bit_us"), "µs", 2)
        add("帧格式", wave.get("frame"))
        add("DE 释放后跳变", wave.get("tx_edges_after_de_drop"), "次")
        if wave.get("de_covers_full_tx") is not None:
            add("DE 覆盖发送", "完整" if wave["de_covers_full_tx"] else "不完整")
    elif task == "reset":
        add("复位脉冲", wave.get("reset_pulse_count"), "次")
        add("复位周期", wave.get("reset_period_ms"), "ms", 1)
        add("最低电压", wave.get("rail_global_min_V"), "V", 2)
        add("最大间隔", wave.get("max_gap_ms"), "ms", 3)
        add("观察时长", wave.get("window_duration_s"), "s", 2)
    elif task == "spi":
        add("时钟", wave.get("sclk_freq_kHz"), "kHz", 2)
        add("时钟脉冲", wave.get("sclk_pulse_count"))
        add("推测 CPOL", wave.get("inferred_cpol"))
        if wave.get("cs_premature_deassert") is not None:
            add("片选提前释放", "检出" if wave["cs_premature_deassert"] else "未检出")
    elif task == "can":
        add("估算位速率", wave.get("estimated_bitrate_bps"), "bps", 0)
        add("最小差分", wave.get("vdiff_min_V"), "V")
        add("最大差分", wave.get("vdiff_max_V"), "V")
    elif task == "usb":
        add("D+ 跳变", wave.get("dp_edges"))
        add("D− 跳变", wave.get("dm_edges"))
        add("VBUS 最低", wave.get("vbus_min_V"), "V")
        add("最长 SE0", wave.get("usb_se0_max_ms"), "ms")
    elif task == "pwm":
        add("频率", wave.get("estimated_freq_Hz"), "Hz", 1)
        add("占空比", wave.get("duty_cycle_pct"), "%", 2)
        add("周期", wave.get("period_us"), "µs")
    elif wave.get("supply_channels"):
        for role, entry in wave["supply_channels"].items():
            add(role + " 均值", entry["mean_V"], "V")
    else:
        add("峰峰值", wave.get("vpp_mV"), "mV", 2)
        add("均值", wave.get("mean_V"), "V")
        add("最低", wave.get("min_V"), "V")
        add("最高", wave.get("max_V"), "V")
    if wave.get("stuck_state") and task in ("uart", "spi", "pwm"):
        add("电平", "持续低" if wave["stuck_state"] == "stuck_low" else "持续高")
    return metrics


def format_readings(metrics):
    return " · ".join(f"{m['label']} {m['value']} {m['unit']}".strip() for m in metrics)


def tool_summary(result):
    """Do not copy entire boards, source excerpts or model payloads into history."""
    if not isinstance(result, dict):
        return "已完成"
    if result.get("error"):
        return str(result["error"])[:180]
    if result.get("missing_units"):
        return "缺少单位，未进行数值判读"
    if "per_board" in result:
        boards = result["per_board"]
        diffs = sum(len(b.get("net_mismatches", ())) for b in boards)
        missing = sum(len(b.get("unresolved_pins", ())) for b in boards)
        return f"{len(boards)} 块板 · 网表差异 {diffs} 处 · 未解析引脚 {missing} 个"
    if "findings" in result:
        findings = result["findings"]
        title = RULE_TITLES.get(findings[0].get("rule_id"), "") if findings else ""
        return f"交叉核对 {len(findings)} 项线索" + (f" · {title}" if title else "")
    if "samples" in result and "task" in result:
        readings = format_readings(wave_readings(result))
        return f"{result.get('evidence_id', '')} · {result['task'].upper()} · {result['samples']} 点 · {readings}"[:220]
    if "total_lines" in result:
        line = f"{result.get('evidence_id', '')} · {result['total_lines']} 行"
        if "boot_count" in result:
            line += f" · 启动记录 {result['boot_count']} 条"
        if "conflicts" in result:
            line += f" · 引脚冲突 {len(result['conflicts'])} 处"
        if result.get("truncated"):
            line += " · 扫描已截断"
        return line
    if "net" in result and "found" in result:
        return str(result["net"])[:80] + (" · 已找到" if result["found"] else " · 未命中")
    for key, label in (("matched", "匹配"), ("total", "总数"), ("matches", "匹配"),
                       ("found", "命中"), ("evidence_id", "证据")):
        if key in result:
            value = result[key]
            return f"{label} {len(value) if isinstance(value, list) else str(value)[:100]}"
    return "已返回 " + "、".join(list(result)[:4])


def _changes(previous, cards, report, csv_specs, board):
    if not previous:
        return None

    def identities(items):
        return {c.get("sha256") or c.get("measurement_id"):
                (c["name"].split("（", 1)[0][:42] if c.get("measurement_id") else c["name"]) for c in items
                if c.get("sha256") or c.get("measurement_id")}

    earlier = identities(previous.get("evidence", ()))
    current = identities(cards)
    old_report = previous["report"]
    old_specs = previous.get("csv_specs") or {}
    changed = [c["name"] for c in cards if c["kind"] == "csv" and c["sha256"] in earlier
               and (old_specs.get(c["sha256"]) or old_specs.get(c["name"]) or {})
               != (csv_specs.get(c["sha256"]) or csv_specs.get(c["name"]) or {})]
    return {
        "previous_round": previous["round"],
        "added": [current[k] for k in current if k not in earlier],
        "removed": [earlier[k] for k in earlier if k not in current],
        "settings_changed": changed,
        "board_changed": previous.get("target_board", "") != board,
        "previous_status": old_report["conclusion_status"],
        "previous_title": (old_report.get("diagnostic") or {}).get("title", ""),
    }


def crash_sites(toolbox):
    """Expose the small resolved stack only. Debug and symbol tables stay local."""
    sites = []
    for rid, rt in toolbox.runtime_analyses.items():
        for frame in rt.get("resolved_symbols", ()):
            site = {k: frame[k] for k in (
                "address", "role", "symbol", "offset_hex", "map_evidence_id", "map_file",
                "source_file", "line", "column", "gnu_build_id", "build_id_match", "machine"
            ) if k in frame}
            site["runtime_id"] = rid
            if site.get("line"):
                sources = [(eid, fw) for eid, fw in toolbox.firmware_analyses.items()
                           if fw["file"].replace("\\", "/").rsplit("/", 1)[-1] == site["source_file"]]
                if len(sources) == 1:
                    eid, fw = sources[0]
                    if any(f["name"] == site["symbol"] and f["line_start"] <= site["line"] <= f["line_end"]
                           for f in fw.get("functions", ())):
                        site["source_id"] = eid
            sites.append(site)
    return sites


def diagnostic_view(report, toolbox, cards, previous, csv_specs, board, source):
    """Compute a per-round, model-independent audit trail for UI, Markdown and JSON."""
    hypotheses = report["hypotheses"]
    lead = next((h for h in hypotheses if h["status"] == "confirmed"), None)
    if not lead:
        lead = next((h for h in hypotheses if h["status"] != "ruled_out"), None)
    title = RULE_TITLES.get(lead.get("rule_id"), lead["location"]["label"]) if lead else "需要补充证据"
    frames = crash_sites(toolbox)
    if lead and lead.get("rule_id") == "FW_HARDFAULT_CONTEXT":
        main = next((s for s in frames if s.get("line") and s["role"] in ("PC", "MEPC")
                     and s["runtime_id"] in lead["evidence"]), None)
        if main:
            title = f"{main['symbol']} · {main['source_file']} 第 {main['line']} 行"
    retest = False
    if lead and lead["status"] == "confirmed":
        retest = any(toolbox.store.get(eid)["kind"] == "retest" and
                     toolbox.store.get(eid).get("detail", {}).get("metric") in ("sw_retest", "uart_rx")
                     for eid in lead["evidence"])
        if retest:
            title = RETEST_TITLES.get(lead.get("rule_id"), title)
    waves = []
    for eid, wave in toolbox.waveform_analyses.items():
        item = toolbox.store.get(eid)
        waves.append({"id": eid, "name": item["name"], "task": wave["task"],
                      "channel": wave.get("channel"), "secondary_channel": wave.get("secondary_channel"),
                      "samples": wave.get("samples"), "duration_s": wave.get("window_duration_s"),
                      "time_unit": wave.get("time_unit"),
                      "selected_window": wave.get("window") if (item.get("spec") or {}).get("window") else None,
                      "sample_rate_Hz": wave.get("actual_sample_rate_Hz"),
                      "readings": wave_readings(wave)})
    fact_ids = dict.fromkeys(fid for h in hypotheses for fid in h.get("fact_ids", ()))
    facts = []
    for fid in fact_ids:
        fact = toolbox.verified_facts.get(fid)
        if not fact:
            continue
        facts.append({key: fact[key] for key in ("fact_id", "type", "evidence_ids", "target", "value",
                                                 "unit", "trust_level", "quality") if key in fact})
    from .timing import reset_timeline
    timelines = [reset_timeline(eid, w, toolbox.runtime_analyses, toolbox.store.items)
                 for eid, w in toolbox.waveform_analyses.items() if w.get("task") == "reset"
                 and (w.get("reset_pulses") or (toolbox.store.get(eid).get("spec") or {}).get("sync"))]
    return {
        "title": title, "controlled_retest": retest, "source": source, "board": board,
        "timelines": timelines,
        "observation_only": report["conclusion_status"] == "confirmed" and not retest,
        "signals": waves, "facts": facts,
        "crash_sites": frames,
        "changes": _changes(previous, cards, report, csv_specs, board),
    }
