"""Phase 4 (P1) software runtime & protocol diagnostics test suite.

Covers:
1. Cortex-M HardFault / CFSR / HFSR / MMFAR / BFAR / EXC_RETURN decoding + GCC/Keil .map resolution
2. ESP32 Guru Meditation / Reset Reason / Backtrace decoding & .snapshot.json register snapshots
3. SPI waveform analysis (CPOL + premature CS deassertion) + firmware cross-check + controlled closure
4. PWM waveform measurement (frequency, duty cycle, pulse width, jitter)
5. NVIC / ISR HAL_Delay deadlock & DMA direction / CCMRAM non-DMA buffer hazards
6. Case F1 (hardware power-rail brownout) vs Case F2 (stable rail + IWDG reset loop + closure)
7. Anti-hallucination counterexamples, memory_only_software privacy, knowledge catalog (82 entries), MCP parity
"""
from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from board_agent import intake
from board_agent.evidence import capture
from board_agent.firmware import parse_firmware
from board_agent.knowledge import load_catalog
from board_agent.mcp_server import BoardAgentMcpServer
from board_agent.report import validate as validate_report
from board_agent.runtime import analyze_runtime_evidence, parse_symbol_map
from board_agent.session import SessionStore
from board_agent.tools import TOOL_NAMES, EvidenceStore, ToolBox

ROOT = Path(__file__).resolve().parent.parent


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _file_payload(path: Path) -> dict:
    return {"name": path.name, "data": _b64(path.read_bytes())}


def _make_spi_csv(*, prefix: str = "SPI1", cpol: int = 0, premature_cs: bool = False,
                  bytes_to_send=(0x9F, 0xA5), include_miso: bool = False,
                  two_frames: bool = False, cs_never_low: bool = False) -> bytes:
    """Generate deterministic SCLK + MOSI (+ optional MISO) + CS logic CSV at 1 us step."""
    if include_miso:
        lines = [f"time_us,{prefix}_SCLK,{prefix}_MOSI,{prefix}_MISO,{prefix}_CS", "us,logic,logic,logic,logic"]
    else:
        lines = [f"time_us,{prefix}_SCLK,{prefix}_MOSI,{prefix}_CS", "us,logic,logic,logic"]

    def _row(t_v, sclk, mosi, cs):
        return f"{t_v},{sclk},{mosi},1,{cs}" if include_miso else f"{t_v},{sclk},{mosi},{cs}"

    t = 0
    for _ in range(5):
        lines.append(_row(t, cpol, 0, 1))
        t += 1

    frames = [bytes_to_send[:1], bytes_to_send[1:2] or (0xA5,)] if two_frames else [bytes_to_send]
    active = 1 - cpol
    for f_idx, frame_bytes in enumerate(frames):
        bits = [(b >> shift) & 1 for b in frame_bytes for shift in range(7, -1, -1)]
        lines.append(_row(t, cpol, 0, 1 if cs_never_low else 0))
        t += 1
        for idx, bit in enumerate(bits):
            cs_lvl = 1 if (cs_never_low or (premature_cs and idx >= 5)) else 0
            lines.append(_row(t, cpol, bit, cs_lvl))
            t += 1
            lines.append(_row(t, active, bit, cs_lvl))
            t += 1
        # Inter-frame idle gap (4 us)
        for _ in range(4):
            lines.append(_row(t, cpol, 0, 1))
            t += 1
    return ("\n".join(lines) + "\n").encode("utf-8")


def _make_pwm_csv(freq_hz: float = 1000.0, duty: float = 0.25, cycles: int = 6) -> bytes:
    """Generate deterministic 3.3V PWM CSV."""
    lines = ["time_us,TIM1_CH1_V"]
    period_us = 1e6 / freq_hz
    high_us = period_us * duty
    step_us = 10.0
    total_steps = int((cycles * period_us) / step_us)
    for k in range(total_steps + 1):
        t = k * step_us
        phase = t % period_us
        v = 3.30 if phase < high_us else 0.02
        lines.append(f"{t:.1f},{v:.2f}")
    return ("\n".join(lines) + "\n").encode("utf-8")


class SoftwareP1Tests(unittest.TestCase):
    def test_cortex_m_hardfault_and_gcc_map_symbol_resolution(self):
        gcc_map = (
            " .text.Sensor_ReadReg\n"
            " .text.Sensor_ReadReg 0x08001200 0x48 build/sensor.o\n"
            "                0x08001200                Sensor_ReadReg\n"
            " .text.App_TaskLoop 0x08001300 0x80 build/app.o\n"
            "                0x08001300                App_TaskLoop\n"
        ).encode("utf-8")
        crash_log = (
            "=== HardFault Handler ===\n"
            "CFSR=0x02008200 HFSR=0x40000000 BFAR=0x20020004\n"
            "PC=0x08001219 LR=0xFFFFFFFD SP=0x20004F00\n"
        ).encode("utf-8")

        smap = parse_symbol_map("E2", "firmware.map", gcc_map)
        self.assertEqual(smap["format"], "gnu_ld")
        self.assertFalse(smap["source_line_available"])
        self.assertGreaterEqual(smap["symbol_count"], 2)

        rt = analyze_runtime_evidence("E1", "fault.crash", crash_log, symbol_maps={"E2": smap})
        cm = rt["cortex_m_fault"]
        self.assertIsNotNone(cm)
        flag_bits = {f["bit"] for f in cm["flags"]}
        self.assertIn("PRECISERR", flag_bits)
        self.assertIn("BFARVALID", flag_bits)
        self.assertIn("DIVBYZERO", flag_bits)
        self.assertIn("FORCED", flag_bits)
        self.assertEqual(cm["fault_address"], "0x20020004")
        self.assertEqual(cm["fault_address_source"], "BFAR")
        self.assertIn("PSP", cm["exc_return_mode"])
        syms = cm["resolved_symbols"]
        self.assertEqual(len(syms), 1)
        self.assertEqual(syms[0]["symbol"], "Sensor_ReadReg")
        self.assertEqual(syms[0]["offset_hex"], "+0x18")
        self.assertFalse(syms[0]["source_line_available"])

        # End-to-end intake must surface FW_HARDFAULT_CONTEXT as hypothesis, never confirmed
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            res = intake.review({
                "mode": "offline",
                "description": "板上运行到传感器采样时直接死机，上传 HardFault 崩溃转储和 .map 符号表。",
                "files": [
                    {"name": "fault.crash", "data": _b64(crash_log)},
                    {"name": "firmware.map", "data": _b64(gcc_map)},
                ],
            }, session_store=store)
            report = res["report"]
            self.assertEqual(report["conclusion_status"], "hypothesis")
            rules = [h.get("rule_id") for h in report["hypotheses"]]
            self.assertIn("FW_HARDFAULT_CONTEXT", rules)
            hf_hyp = next(h for h in report["hypotheses"] if h.get("rule_id") == "FW_HARDFAULT_CONTEXT")
            self.assertEqual(hf_hyp["status"], "hypothesis")
            self.assertIn("Sensor_ReadReg", hf_hyp["observation"])
            self.assertIn("不含源码行号", hf_hyp["observation"])

    def test_keil_map_and_register_snapshot_json(self):
        keil_map = (
            "    DMA_TransferISR    0x08002401   Thumb Code    64  dma.o(.text)\n"
        ).encode("utf-8")
        snap = json.dumps({
            "build_id": "rel-2.3.1",
            "registers": {
                "CFSR": "0x00000082",
                "HFSR": "0x40000000",
                "MMFAR": "0x00000000",
                "PC": "0x08002415",
                "RCC_CSR": "0x20000000",
            },
        }).encode("utf-8")

        smap = parse_symbol_map("E2", "keil.map", keil_map)
        self.assertEqual(smap["format"], "keil_armcc")
        rt = analyze_runtime_evidence("E1", "mcu.snapshot.json", snap, symbol_maps={"E2": smap})
        self.assertEqual(rt["format"], "register_snapshot")
        self.assertEqual(rt["cortex_m_fault"]["fault_address"], "0x00000000")
        self.assertEqual(rt["cortex_m_fault"]["fault_address_source"], "MMFAR")
        self.assertEqual(rt["resolved_symbols"][0]["symbol"], "DMA_TransferISR")
        self.assertIn("IWDGRSTF", [rc["cause"] for rc in rt["reset_causes"]])

    def test_esp32_guru_meditation_and_backtrace(self):
        esp_log = (
            "ets Jun  8 2016 00:22:57\n"
            "rst:0x0c (SW_CPU_RESET),boot:0x13 (SPI_FAST_FLASH_BOOT)\n"
            "Guru Meditation Error: Core  1 panic'ed (LoadProhibited). Exception was unhandled.\n"
            "PC      : 0x400d1234  PS      : 0x00060030  A0      : 0x800d2000\n"
            "EXCVADDR: 0x00000004  LBEG    : 0x400014fd\n"
            "Backtrace: 0x400d1234:0x3ffb1230 0x400d2000:0x3ffb1250\n"
        ).encode("utf-8")
        rt = analyze_runtime_evidence("E1", "esp32.log", esp_log)
        self.assertIsNotNone(rt["esp32_fault"])
        self.assertEqual(rt["esp32_fault"]["panics"][0]["reason"], "LoadProhibited")
        self.assertEqual(rt["esp32_fault"]["excvaddr"], "0x00000004")
        self.assertEqual(len(rt["esp32_fault"]["backtrace"]), 2)
        self.assertIn("SW_CPU_RESET", [rc["cause"] for rc in rt["reset_causes"]])

    def test_spi_premature_cs_and_controlled_retest_closure(self):
        spi_c = (
            "void MX_SPI1_Init(void) {\n"
            "  hspi1.Instance = SPI1;\n"
            "  hspi1.Init.CLKPolarity = SPI_POLARITY_LOW;\n"
            "  hspi1.Init.CLKPhase = SPI_PHASE_1EDGE;\n"
            "  hspi1.Init.NSS = SPI_NSS_SOFT;\n"
            "}\n"
            "void Flash_ReadID(uint8_t *tx, uint8_t *rx) {\n"
            "  HAL_GPIO_WritePin(GPIOA, GPIO_PIN_4, GPIO_PIN_RESET);\n"
            "  HAL_SPI_TransmitReceive_DMA(&hspi1, tx, rx, 2);\n"
            "  HAL_GPIO_WritePin(GPIOA, GPIO_PIN_4, GPIO_PIN_SET);\n"
            "}\n"
        ).encode("utf-8")
        before_csv = _make_spi_csv(cpol=0, premature_cs=True)
        after_csv = _make_spi_csv(cpol=0, premature_cs=False)
        after_sha = hashlib.sha256(after_csv).hexdigest()

        # Verify raw SPI capture metrics
        m_before = capture(Path("."), {
            "file": "spi_before.csv", "time": "time_us",
            "channel": "SPI1_SCLK", "window": [0, 100],
        }, task="auto", raw_bytes=before_csv)
        self.assertEqual(m_before["task"], "spi")
        self.assertEqual(m_before["inferred_cpol"], 0)
        self.assertTrue(m_before["cs_premature_deassert"])
        self.assertGreater(m_before["sclk_pulses_with_cs_high"], 0)

        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            # Round 1: premature CS detected -> hypothesis with exact software line span
            r1 = intake.review({
                "mode": "offline",
                "description": "SPI1 读 Flash ID 全返回 0xFF，怀疑虚焊或芯片坏。",
                "files": [
                    {"name": "spi_flash.c", "data": _b64(spi_c)},
                    {"name": "spi_before.csv", "data": _b64(before_csv)},
                ],
            }, session_store=store)
            self.assertEqual(r1["report"]["conclusion_status"], "hypothesis")
            spi_hyp = next(h for h in r1["report"]["hypotheses"] if h.get("rule_id") == "FW_SPI_MODE_CS_TIMING")
            self.assertEqual(spi_hyp["status"], "hypothesis")
            self.assertTrue(spi_hyp["location"].get("software"))
            self.assertEqual(spi_hyp["location"]["software"][0]["function"], "Flash_ReadID")

            # Round 2: move CS high to DMA TxRxCpltCallback + new SPI capture + controlled sw_retest -> confirmed
            r2 = intake.review({
                "session_id": r1["session_id"],
                "mode": "offline",
                "description": "已将软件 CS 拉高移至 HAL_SPI_TxRxCpltCallback，重抓 SPI 波形复测恢复。",
                "files": [
                    {"name": "spi_after.csv", "data": _b64(after_csv)},
                ],
                "measurements": [{
                    "kind": "retest",
                    "metric": "sw_retest",
                    "point": "SPI1",
                    "change_summary": "仅将 CS 拉高移至 HAL_SPI_TxRxCpltCallback",
                    "only_target_changed": True,
                    "passed": True,
                    "observed_result": "CS 完整包覆 16 个 SCLK 且正确读出 JEDEC ID",
                    "capture_sha256": after_sha,
                }],
            }, session_store=store)
            self.assertEqual(r2["report"]["conclusion_status"], "confirmed")
            spi_conf = next(h for h in r2["report"]["hypotheses"] if h.get("rule_id") == "FW_SPI_MODE_CS_TIMING")
            self.assertEqual(spi_conf["status"], "confirmed")

    def test_spi_cpol_mismatch_detection(self):
        spi_c = (
            "void MX_SPI2_Init(void) {\n"
            "  hspi2.Init.CLKPolarity = SPI_POLARITY_LOW;\n"
            "  hspi2.Init.CLKPhase = SPI_PHASE_1EDGE;\n"
            "}\n"
        ).encode("utf-8")
        cpol1_csv = _make_spi_csv(prefix="SPI2", cpol=1, premature_cs=False)
        store = EvidenceStore()
        store.add({"id": "E1", "name": "spi.c", "kind": "firmware", "raw": spi_c, "sha256": hashlib.sha256(spi_c).hexdigest()})
        store.add({"id": "E2", "name": "spi2.csv", "kind": "csv", "raw": cpol1_csv, "sha256": hashlib.sha256(cpol1_csv).hexdigest()})
        tb = ToolBox(store=store)
        res = tb.cross_check_interface(peripheral="SPI2")
        self.assertEqual(res["result"], "conflict")
        self.assertTrue(any("CPOL=1" in f["observation"] and "CPOL=0" in f["observation"] for f in res["findings"]))

    def test_pwm_waveform_measurement(self):
        pwm_csv = _make_pwm_csv(freq_hz=1000.0, duty=0.25, cycles=6)
        meta = capture(Path("."), {
            "file": "pwm.csv", "time": "time_us", "channel": "TIM1_CH1_V",
            "time_unit": "us", "unit": "V", "window": [0, 6000],
        }, task="pwm", raw_bytes=pwm_csv)
        self.assertEqual(meta["task"], "pwm")
        self.assertAlmostEqual(meta["estimated_freq_Hz"], 1000.0, delta=5.0)
        self.assertAlmostEqual(meta["duty_cycle_pct"], 25.0, delta=1.5)
        self.assertAlmostEqual(meta["high_pulse_us"], 250.0, delta=15.0)

    def test_irq_hal_delay_deadlock_and_dma_hazards_never_auto_confirm(self):
        bad_c = (
            "__attribute__((section(\".ccmram\"))) static uint8_t tx_buf[64];\n"
            "void MX_DMA_Init(void) {\n"
            "  hdma_usart1_tx.Init.Direction = DMA_PERIPH_TO_MEMORY;\n"
            "  __HAL_LINKDMA(&huart1, hdmatx, hdma_usart1_tx);\n"
            "}\n"
            "void Start_Tx(void) {\n"
            "  HAL_UART_Transmit_DMA(&huart1, tx_buf, 64);\n"
            "}\n"
            "void EXTI0_IRQHandler(void) {\n"
            "  HAL_Delay(50);\n"
            "}\n"
        ).encode("utf-8")
        fw = parse_firmware("E1", "bad_irq_dma.c", bad_c)
        self.assertTrue(any(h["issue"] == "blocking_hal_delay_in_isr" for h in fw["irq_hazards"]))
        self.assertTrue(any(h["issue"] == "dma_direction_mismatch" for h in fw["dma_hazards"]))
        self.assertTrue(any(h["issue"] == "dma_buffer_in_non_dma_ram" for h in fw["dma_hazards"]))

        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            res = intake.review({
                "mode": "offline",
                "description": "按键中断触发后板子彻底死机，且串口 DMA 无输出。",
                "files": [{"name": "bad_irq_dma.c", "data": _b64(bad_c)}],
            }, session_store=store)
            self.assertEqual(res["report"]["conclusion_status"], "hypothesis")
            rules = {h.get("rule_id") for h in res["report"]["hypotheses"]}
            self.assertIn("FW_IRQ_CHAIN_BROKEN", rules)
            self.assertIn("FW_DMA_REQUEST_MISMATCH", rules)
            self.assertTrue(all(h["status"] != "confirmed" for h in res["report"]["hypotheses"]))

    def test_case_f1_brownout_not_misdiagnosed_as_watchdog(self):
        f1_dir = ROOT / "examples" / "F1"
        case_meta = json.loads((f1_dir / "case.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            res = intake.review({
                "mode": "offline",
                "description": case_meta["description"],
                "files": [
                    _file_payload(f1_dir / "boot_brownout.log"),
                    _file_payload(f1_dir / "nrst_3v3_brownout.csv"),
                ],
            }, session_store=store)
            rules = [h.get("rule_id") for h in res["report"]["hypotheses"]]
            self.assertEqual(rules[0], "HW_BROWNOUT_POWER_DROP")
            self.assertNotIn("FW_WATCHDOG_RESET_LOOP", rules)
            self.assertIn("跌落", res["report"]["hypotheses"][0]["observation"])

    def test_case_f2_watchdog_loop_and_controlled_retest_closure(self):
        f2_dir = ROOT / "examples" / "F2"
        case_meta = json.loads((f2_dir / "case.json").read_text(encoding="utf-8"))
        # The 500 ms fixture can miss a 40 ms pulse. Positive control uses the 5 ms acquisition.
        after_bytes = (f2_dir / "nrst_3v3_wdt_dense.csv").read_bytes()
        after_sha = hashlib.sha256(after_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            # Round 1: stable 3V3 rail + periodic 1000ms NRST + IWDGRSTF -> FW_WATCHDOG_RESET_LOOP hypothesis
            r1 = intake.review({
                "mode": "offline",
                "description": case_meta["description"],
                "files": [
                    _file_payload(f2_dir / "wdt_task.c"),
                    _file_payload(f2_dir / "boot_wdt.log"),
                    _file_payload(f2_dir / "nrst_3v3_wdt_before.csv"),
                ],
            }, session_store=store)
            self.assertEqual(r1["report"]["conclusion_status"], "hypothesis")
            rules = [h.get("rule_id") for h in r1["report"]["hypotheses"]]
            self.assertEqual(rules[0], "FW_WATCHDOG_RESET_LOOP")
            self.assertNotIn("HW_BROWNOUT_POWER_DROP", rules)
            self.assertIn("平稳", r1["report"]["hypotheses"][0]["observation"])

            # Round 2: single-variable fix removing blocking while + clean after waveform + sw_retest -> confirmed
            r2 = intake.review({
                "session_id": r1["session_id"],
                "mode": "offline",
                "description": "仅在 Sensor_Poll_Loop 增加超时退出，硬件与电源未动，重抓 5 秒 NRST+3V3 波形 0 次重启。",
                "files": [
                    _file_payload(f2_dir / "nrst_3v3_wdt_dense.csv"),
                ],
                "measurements": [{
                    "kind": "retest",
                    "metric": "sw_retest",
                    "point": "RESET",
                    "change_summary": "仅给 Sensor_Poll_Loop 阻塞等待增加 50ms 超时退出",
                    "only_target_changed": True,
                    "passed": True,
                    "observed_result": "连续运行 5s 电源平稳且 NRST 0 次复位脉冲",
                    "capture_sha256": after_sha,
                }],
            }, session_store=store)
            self.assertEqual(r2["report"]["conclusion_status"], "confirmed")
            wdt_conf = next(h for h in r2["report"]["hypotheses"] if h.get("rule_id") == "FW_WATCHDOG_RESET_LOOP")
            self.assertEqual(wdt_conf["status"], "confirmed")

    def test_counterexample_stale_hash_and_unrelated_wave_never_confirm_p1(self):
        # Unrelated UART CSV must NOT confirm a HardFault or SPI hypothesis
        report = {
            "summary": "试图用串口 CSV 强行确认 HardFault",
            "conclusion_status": "confirmed",
            "hypotheses": [{
                "category": "运行逻辑",
                "status": "confirmed",
                "confidence": "high",
                "location": {"label": "CPU · HardFault"},
                "observation": "出现 HardFault 异常，引用 E1 确认。",
                "evidence": ["E1"],
                "counter_evidence": "无",
                "repair": "修复空指针",
                "revision": "加判空",
                "verify": "复测无崩溃",
            }],
            "checks": [{
                "id": "c1", "instruction": "核查崩溃地址",
                "expected_if_true": "命中函数", "expected_if_false": "无", "evidence": ["E1"],
            }],
            "out_of_scope_notes": [],
            "model_trace": {"provider": "test", "model": "test", "mode": "test"},
        }
        cleaned, warns = validate_report(
            report,
            evidence_ids={"E0", "E1"},
            evidence_kinds={"E0": "text", "E1": "csv"},
            verified_evidence_ids={"E1"},
            evidence_context={"E1": {"kind": "csv", "tasks": ["uart"], "channels": ["TX"]}},
        )
        self.assertEqual(cleaned["conclusion_status"], "hypothesis")
        self.assertEqual(cleaned["hypotheses"][0]["status"], "hypothesis")
        self.assertTrue(any(("不匹配" in w or "必须匹配" in w) for w in warns))

    def test_memory_only_software_covers_map_crash_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            res = intake.review({
                "mode": "offline",
                "description": "隐私模式测试：上传崩溃日志、符号表与寄存器快照均不落盘。",
                "memory_only_software": True,
                "files": [
                    {"name": "fault.crash", "data": _b64(b"CFSR=0x00008200 HFSR=0x40000000 PC=0x08001204\n")},
                    {"name": "fw.map", "data": _b64(b" .text.Foo 0x08001200 0x20 foo.o\n")},
                    {"name": "regs.snapshot.json", "data": _b64(b'{"registers":{"RCC_CSR":"0x20000000"}}')},
                    {"name": "serial_notes.txt", "data": _b64(b"BOOT token='secret999'\n")},
                ],
            }, session_store=store)
            sess_dir = Path(tmp) / res["session_id"]
            self.assertTrue((sess_dir / "session.json").is_file())
            blobs_dir = sess_dir / "blobs"
            saved_blobs = list(blobs_dir.glob("*")) if blobs_dir.exists() else []
            self.assertEqual(saved_blobs, [])
            self.assertEqual(len(res["memory_only_shas"]), 4)
            self.assertTrue(any("仅内存分析" in w for w in res["warnings"]))

    def test_codex_high1_high2_report_confirmation_and_spoofing_blocked(self):
        from board_agent.report import ReportError
        # 1. Single SPI waveform MUST NOT confirm a software root cause without eligible_confirmations
        report_spi = {
            "summary": "试图仅用 SPI 波形确认软件 DMA 配置错误",
            "conclusion_status": "confirmed",
            "hypotheses": [{
                "category": "驱动与协议", "status": "confirmed", "confidence": "high",
                "location": {"label": "SPI1 · DMA 配置错误"},
                "observation": "SPI1 通信失败由软件配置错误引起。",
                "evidence": ["E1"], "counter_evidence": "无",
                "repair": "改配置", "revision": "模板固化", "verify": "重测",
            }],
            "checks": [{"id": "c1", "instruction": "测", "expected_if_true": "是", "expected_if_false": "否", "evidence": ["E1"]}],
            "out_of_scope_notes": [],
            "model_trace": {"provider": "t", "model": "t", "mode": "t"},
        }
        cleaned, _ = validate_report(
            report_spi, evidence_ids={"E0", "E1"},
            evidence_kinds={"E0": "text", "E1": "csv"}, verified_evidence_ids={"E1"},
            evidence_context={"E1": {"kind": "csv", "tasks": ["spi"], "channels": ["SPI1_SCLK"]}},
        )
        self.assertEqual(cleaned["conclusion_status"], "hypothesis")

        # 2. Eligible confirmation CANNOT be hijacked by omitting rule_id or forging fact_ids
        ctx = {
            "E1": {"kind": "csv", "tasks": ["i2c"], "channels": ["SCL"]},
            "E2": {"kind": "retest", "metric": "sw_retest", "point": "I2C1", "only_target_changed": True, "passed": True},
            "E3": {"kind": "firmware", "name": "sensor.c", "line_count": 20, "functions": ["Sensor_Probe"]},
            "__meta__": {
                "eligible_confirmations": [{
                    "rule_id": "FW_I2C_ADDRESS_SHIFT", "category": "驱动与协议", "target": "I2C1",
                    "evidence_ids": ["E1", "E2"], "fact_ids": ["F1"],
                }],
                "verified_fact_ids": ["F1"],
            },
        }
        hijack = {
            "summary": "冒用确认资格",
            "conclusion_status": "confirmed",
            "hypotheses": [{
                "category": "固件配置", "status": "confirmed", "confidence": "high",
                "location": {"label": "DMA · 方向错误"},
                "observation": "借用 I2C 证据强行确认 DMA 错误。",
                "evidence": ["E1", "E2"], "counter_evidence": "无",
                "repair": "改 DMA", "revision": "改 DMA", "verify": "重测",
            }],
            "checks": [{"id": "c1", "instruction": "测", "expected_if_true": "是", "expected_if_false": "否", "evidence": ["E1"]}],
            "out_of_scope_notes": [],
            "model_trace": {"provider": "t", "model": "t", "mode": "t"},
        }
        c2, _ = validate_report(
            hijack, evidence_ids={"E0", "E1", "E2", "E3"},
            evidence_kinds={"E0": "text", "E1": "csv", "E2": "retest", "E3": "firmware"},
            verified_evidence_ids={"E1", "E2"}, evidence_context=ctx,
        )
        self.assertEqual(c2["conclusion_status"], "hypothesis")

        # 3. Forged fact_ids and forged software location (non-firmware kind or fake function) raise ReportError
        hijack_facts = json.loads(json.dumps(hijack))
        hijack_facts["hypotheses"][0]["fact_ids"] = ["F999"]
        with self.assertRaises(ReportError):
            validate_report(
                hijack_facts, evidence_ids={"E0", "E1", "E2", "E3"},
                evidence_kinds={"E0": "text", "E1": "csv", "E2": "retest", "E3": "firmware"},
                verified_evidence_ids={"E1", "E2"}, evidence_context=ctx,
            )
        bad_sw_loc = json.loads(json.dumps(hijack))
        bad_sw_loc["hypotheses"][0]["location"]["software"] = [
            {"evidence_id": "E1", "file": "fake.c", "line_start": 1, "line_end": 1}
        ]
        with self.assertRaises(ReportError):
            validate_report(
                bad_sw_loc, evidence_ids={"E0", "E1", "E2", "E3"},
                evidence_kinds={"E0": "text", "E1": "csv", "E2": "retest", "E3": "firmware"},
                verified_evidence_ids={"E1", "E2"}, evidence_context=ctx,
            )

    def test_codex_high3_high4_cross_instance_and_unbound_retest_blocked(self):
        # Cross-instance SPI1 wave vs SPI2 firmware must NOT trigger CPOL conflict
        spi2_c = b"void MX_SPI2_Init(void){ hspi2.Init.CLKPolarity = SPI_POLARITY_LOW; }\n"
        spi1_csv = _make_spi_csv(prefix="SPI1", cpol=1, premature_cs=False)
        store = EvidenceStore()
        store.add({"id": "E1", "name": "spi2.c", "kind": "firmware", "raw": spi2_c, "sha256": "f1"})
        store.add({"id": "E2", "name": "spi1.csv", "kind": "csv", "raw": spi1_csv, "sha256": "w1"})
        tb = ToolBox(store=store)
        cc = tb.cross_check_interface(peripheral="auto")
        self.assertEqual(cc["matched_rules"], 0)

        # Unbound sw_retest (missing capture_sha256) or stale hash MUST NOT confirm Case F2
        f2_dir = ROOT / "examples" / "F2"
        with tempfile.TemporaryDirectory() as tmp:
            sstore = SessionStore(Path(tmp))
            res_unbound = intake.review({
                "mode": "offline",
                "description": "无波形哈希绑定的复测不能确认",
                "files": [
                    _file_payload(f2_dir / "wdt_task.c"),
                    _file_payload(f2_dir / "boot_wdt.log"),
                    _file_payload(f2_dir / "nrst_3v3_wdt_before.csv"),
                    _file_payload(f2_dir / "nrst_3v3_wdt_after.csv"),
                ],
                "measurements": [{
                    "kind": "retest", "metric": "sw_retest", "point": "RESET",
                    "change_summary": "修复阻塞", "only_target_changed": True, "passed": True,
                }],
            }, session_store=sstore)
            self.assertEqual(res_unbound["report"]["conclusion_status"], "hypothesis")

            # Stale hash (does not match active CSV) must be invalidated and never confirm
            res_stale = intake.review({
                "mode": "offline",
                "description": "过期哈希复测不能确认",
                "files": [
                    _file_payload(f2_dir / "wdt_task.c"),
                    _file_payload(f2_dir / "boot_wdt.log"),
                    _file_payload(f2_dir / "nrst_3v3_wdt_before.csv"),
                    _file_payload(f2_dir / "nrst_3v3_wdt_after.csv"),
                ],
                "measurements": [{
                    "kind": "retest", "metric": "sw_retest", "point": "RESET",
                    "change_summary": "修复阻塞", "only_target_changed": True, "passed": True,
                    "capture_sha256": "0" * 64,
                }],
            }, session_store=sstore)
            self.assertEqual(res_stale["report"]["conclusion_status"], "hypothesis")

    def test_codex_high5_secret_redaction_everywhere(self):
        from board_agent.runtime import redact_sensitive_text
        samples = [
            'BOOT password="secret123"',
            "token='secret456'",
            '{"access_token":"secret789", "wifi_password": "my_wifi_pwd"}',
            '#define API_KEY "secret_macro_999"',
        ]
        for s in samples:
            red, n = redact_sensitive_text(s)
            self.assertGreater(n, 0, s)
            for leak in ("secret123", "secret456", "secret789", "my_wifi_pwd", "secret_macro_999"):
                self.assertNotIn(leak, red)
        fw = parse_firmware("E1", "cfg.h", b'#define API_KEY "secret_macro_999"\n#define EEPROM_ADDR 0x50\n')
        self.assertEqual(fw["macros"]["API_KEY"], "***")

    def test_codex_high6_nrst_stuck_low_never_confirms_wdt_recovery(self):
        f2_dir = ROOT / "examples" / "F2"
        stuck_low_csv = (
            "time_ms,NRST_V,3V3_V\n"
            "0,0.05,3.30\n1000,0.05,3.30\n2000,0.05,3.30\n3000,0.05,3.30\n"
        ).encode("utf-8")
        stuck_sha = hashlib.sha256(stuck_low_csv).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            sstore = SessionStore(Path(tmp))
            res = intake.review({
                "mode": "offline",
                "description": "NRST 始终被拉低不能冒充看门狗恢复",
                "files": [
                    _file_payload(f2_dir / "wdt_task.c"),
                    _file_payload(f2_dir / "boot_wdt.log"),
                    _file_payload(f2_dir / "nrst_3v3_wdt_before.csv"),
                    {"name": "stuck_low.csv", "data": _b64(stuck_low_csv)},
                ],
                "measurements": [{
                    "kind": "retest", "metric": "sw_retest", "point": "RESET",
                    "change_summary": "修改代码", "only_target_changed": True, "passed": True,
                    "capture_sha256": stuck_sha,
                }],
            }, session_store=sstore)
            self.assertEqual(res["report"]["conclusion_status"], "hypothesis")

    def test_codex_mid7_mid8_spi_4wire_and_back_to_back_frames(self):
        # Standard 4-wire SCLK+MOSI+MISO+CS must keep CS and not mistake MISO for CS
        four_wire = _make_spi_csv(prefix="SPI1", cpol=0, premature_cs=False, include_miso=True, two_frames=True)
        m4 = capture(Path("."), {
            "file": "spi4.csv", "time": "time_us", "channel": "SPI1_SCLK", "window": [0, 200],
        }, task="auto", raw_bytes=four_wire)
        self.assertEqual(m4["task"], "spi")
        self.assertEqual(m4["cs_channel"], "SPI1_CS")
        self.assertEqual(m4["cs_window_count"], 2)
        self.assertFalse(m4["cs_premature_deassert"])

        # CS permanently high while SCLK toggles must be flagged as cs_never_asserted & cs_premature_deassert
        no_cs = _make_spi_csv(prefix="SPI1", cpol=0, cs_never_low=True)
        m_hi = capture(Path("."), {
            "file": "spi_nocs.csv", "time": "time_us", "channel": "SPI1_SCLK", "window": [0, 200],
        }, task="auto", raw_bytes=no_cs)
        self.assertTrue(m_hi["cs_never_asserted"])
        self.assertTrue(m_hi["cs_premature_deassert"])

    def test_codex_mid9_to_mid18_edge_cases(self):
        # Mid 10 & 11: IWDGRSTF=0 ignored; ESP32 ets+rst merged; leading-zero decimal 050 doesn't crash
        tricky_log = (
            "ets Jun  8 2016 00:22:57\n"
            "rst:0x01 (POWERON_RESET),boot:0x13\n"
            "IWDGRSTF=0 BORRSTF=1\n"
            "I2C1 addr=050 NACK\n"
        ).encode("utf-8")
        rt = analyze_runtime_evidence("E1", "tricky.log", tricky_log)
        self.assertEqual(rt["boot_count"], 1)
        causes = [rc["cause"] for rc in rt["reset_causes"]]
        self.assertNotIn("IWDGRSTF", causes)
        self.assertIn("BORRSTF", causes)
        self.assertEqual(rt["i2c_events"][0]["address_arg"], 50)

        # Mid 12 & 13: #if 0 and printf string HAL calls ignored; parenthesized macro (EEPROM_ADDR) resolves!
        tricky_c = (
            "#define EEPROM_ADDR 0x50\n"
            "void f(void) {\n"
            '  printf("HAL_I2C_Master_Transmit(&hi2c1, 0x50, buf, 1, 10);");\n'
            "#if 0\n"
            "  HAL_I2C_Master_Transmit(&hi2c1, 0x50, buf, 1, 10);\n"
            "#endif\n"
            "  HAL_I2C_Master_Transmit(&hi2c1, (EEPROM_ADDR), buf, 1, 10);\n"
            "}\n"
        ).encode("utf-8")
        fw = parse_firmware("E1", "tricky.c", tricky_c)
        self.assertEqual(len(fw["i2c_calls"]), 1)
        self.assertEqual(fw["i2c_calls"][0]["address_arg"], 0x50)

        # Mid 18: MCP explicit kind='firmware' must reject non-firmware extension (.png)
        with tempfile.TemporaryDirectory() as tmp:
            root_dir = Path(tmp)
            (root_dir / "img.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            srv = BoardAgentMcpServer(allowed_root=root_dir)
            try:
                with self.assertRaises(ValueError):
                    srv.call_tool("parse_firmware_config", {"file_path": str(root_dir / "img.png")})
            finally:
                srv.close()

    def test_mcp_server_p1_parity_and_catalog_budget(self):
        # Tool budget stays strictly 9 core read-only tools; knowledge catalog grows to 82 entries
        self.assertEqual(len(TOOL_NAMES), 9)
        catalog = load_catalog()
        fault_list = catalog["faults"]
        self.assertGreaterEqual(len(fault_list), 82)
        entry_ids = {e["id"] for e in fault_list}
        for expected_id in (
            "FW_IRQ_CHAIN_BROKEN", "FW_DMA_REQUEST_MISMATCH", "FW_SPI_MODE_CS_TIMING",
            "FW_HARDFAULT_CONTEXT", "FW_SLEEP_WAKEUP_SOURCE", "FW_DRIVER_TIMEOUT_STUCK",
            "FW_STATE_MACHINE_STALL",
        ):
            self.assertIn(expected_id, entry_ids)

        with tempfile.TemporaryDirectory() as tmp:
            root_dir = Path(tmp)
            (root_dir / "fw.map").write_text(
                " .text.CrashHere 0x08004000 0x30 app.o\n"
                "                0x08004000                CrashHere\n",
                encoding="utf-8",
            )
            (root_dir / "panic.crash").write_text(
                "CFSR=0x00008200 HFSR=0x40000000 BFAR=0xDEADBEEF PC=0x08004011\n",
                encoding="utf-8",
            )
            (root_dir / "spi.csv").write_bytes(_make_spi_csv(cpol=0, premature_cs=True))
            srv = BoardAgentMcpServer(allowed_root=root_dir)
            try:
                m_res, _ = srv.call_tool("load_evidence_file", {"path": str(root_dir / "fw.map")})
                self.assertEqual(m_res["kind"], "symbol_map")
                rt_res, _ = srv.call_tool("analyze_runtime", {"file_path": str(root_dir / "panic.crash")})
                self.assertEqual(rt_res["cortex_m_fault"]["resolved_symbols"][0]["symbol"], "CrashHere")
                spi_res, _ = srv.call_tool("analyze_waveform", {"file_path": str(root_dir / "spi.csv"), "task": "spi"})
                self.assertTrue(spi_res["cs_premature_deassert"])
                cc_res, _ = srv.call_tool("cross_check_interface", {"peripheral": "auto"})
                rule_ids = {f["rule_id"] for f in cc_res["findings"]}
                self.assertIn("FW_HARDFAULT_CONTEXT", rule_ids)
                self.assertIn("FW_SPI_MODE_CS_TIMING", rule_ids)
            finally:
                srv.close()


if __name__ == "__main__":
    unittest.main()
