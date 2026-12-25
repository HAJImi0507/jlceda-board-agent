"""Stage 3 (Phase 5 / P2) software & protocol joint diagnosis tests.

Covers:
1. RTOS stack overflow, non-FromISR API in ISR, NVIC priority > MaxSysCall, Task WDT / deadlock
2. State-machine stall detection & missing volatile on ISR-shared flags
3. Bootloader -> App VTOR mismatch (.ld + C + .map + .snapshot.json, Case H) & jump hazards
4. Flash / EEPROM write-timing (t_WR) & power-loss error flags
5. CAN / RS485 / USB waveform analysis & electrical-vs-firmware cross-checks (including Case G closure)
6. Multi-MCU platform extractors (ESP-IDF / Arduino / Zephyr DTS / Kconfig) with zero I2C false positives
7. Anti-hallucination counterexamples & 90-entry fault catalog + MCP/Web extension parity
"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from board_agent import intake
from board_agent.evidence import capture
from board_agent.firmware import parse_firmware
from board_agent.mcp_server import BoardAgentMcpServer
from board_agent.runtime import analyze_runtime_evidence, parse_symbol_map
from board_agent.session import SessionStore
from board_agent.tools import EvidenceStore, ToolBox

ROOT = Path(__file__).resolve().parent.parent


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _file_payload(name: str, data: bytes) -> dict:
    return {"name": name, "data": _b64(data)}


class SoftwareP2Tests(unittest.TestCase):

    # ------------------------------------------------------------------ #
    # 1. RTOS: Stack Overflow, ISR Priority/API & Deadlock
    # ------------------------------------------------------------------ #
    def test_rtos_stack_overflow_with_xtaskcreate_anchor(self):
        fw_c = (
            b'#include "FreeRTOS.h"\n'
            b'#include "task.h"\n'
            b'void App_Init(void) {\n'
            b'    xTaskCreate(vSensorTask, "SensorTask", 96, NULL, 2, NULL);\n'
            b'}\n'
        )
        rt_log = (
            b"[100ms] SYSTEM BOOT\n"
            b"[240ms] Stack overflow in task SensorTask (HighWaterMark=0)\n"
        )
        store = EvidenceStore()
        store.add({"id": "E1", "name": "app_rtos.c", "kind": "firmware", "raw": fw_c,
                   "sha256": hashlib.sha256(fw_c).hexdigest()})
        store.add({"id": "E2", "name": "rtos.log", "kind": "runtime_log", "raw": rt_log,
                   "sha256": hashlib.sha256(rt_log).hexdigest()})
        tb = ToolBox(None, store)
        res = tb.cross_check_interface(peripheral="RTOS")
        rule_ids = [f["rule_id"] for f in res["findings"]]
        self.assertIn("FW_RTOS_STACK_OVERFLOW", rule_ids)
        so = next(f for f in res["findings"] if f["rule_id"] == "FW_RTOS_STACK_OVERFLOW")
        self.assertFalse(so["eligible_for_confirmation"])
        self.assertTrue(any(loc.get("file") == "app_rtos.c" and loc.get("line_start") == 4
                            for loc in so["software_locations"]))

    def test_rtos_non_fromisr_api_and_nvic_priority_hazard(self):
        fw_c = (
            b"#define configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY 5\n"
            b"void Init_Irq(void) {\n"
            b"    HAL_NVIC_SetPriority(DMA1_Channel1_IRQn, 2, 0);\n"
            b"}\n"
            b"void USART1_IRQHandler(void) {\n"
            b"    xQueueSend(rxQueue, &ch, 10);\n"
            b"}\n"
            b"void DMA1_Channel1_IRQHandler(void) {\n"
            b"    xSemaphoreGiveFromISR(dmaSem, &woken);\n"
            b"}\n"
        )
        parsed = parse_firmware("E1", "rtos_isr.c", fw_c)
        issues = {h["issue"] for h in parsed["rtos_hazards"]}
        self.assertIn("non_fromisr_api_in_isr", issues)
        self.assertIn("isr_priority_above_max_syscall", issues)

        store = EvidenceStore()
        store.add({"id": "E1", "name": "rtos_isr.c", "kind": "firmware", "raw": fw_c,
                   "sha256": hashlib.sha256(fw_c).hexdigest()})
        tb = ToolBox(None, store)
        res = tb.cross_check_interface(peripheral="RTOS")
        isr_findings = [f for f in res["findings"] if f["rule_id"] == "FW_RTOS_ISR_PRIORITY_API"]
        self.assertGreaterEqual(len(isr_findings), 2)
        self.assertTrue(all(not f["eligible_for_confirmation"] for f in isr_findings))

    def test_rtos_task_wdt_and_binary_semaphore_deadlock(self):
        fw_c = (
            b"void Sync_Init(void) {\n"
            b"    busLock = xSemaphoreCreateBinary();\n"
            b"    xSemaphoreTake(busLock, portMAX_DELAY);\n"
            b"}\n"
        )
        rt_log = (
            b"E (5200) task_wdt: Task watchdog got triggered. The following tasks did not reset the watchdog in time:\n"
            b"E (5201) task_wdt:  - IDLE0 (CPU 0)\n"
        )
        store = EvidenceStore()
        store.add({"id": "E1", "name": "sync.c", "kind": "firmware", "raw": fw_c,
                   "sha256": hashlib.sha256(fw_c).hexdigest()})
        store.add({"id": "E2", "name": "esp_wdt.log", "kind": "runtime_log", "raw": rt_log,
                   "sha256": hashlib.sha256(rt_log).hexdigest()})
        tb = ToolBox(None, store)
        res = tb.cross_check_interface(peripheral="RTOS")
        self.assertTrue(any(f["rule_id"] == "FW_RTOS_PRIORITY_INVERSION" for f in res["findings"]))
        self.assertTrue(all(not f["eligible_for_confirmation"] for f in res["findings"]))

    # ------------------------------------------------------------------ #
    # 2. State-Machine Stall & Missing volatile on ISR Flag
    # ------------------------------------------------------------------ #
    def test_state_machine_stall_and_missing_volatile(self):
        fw_c = (
            b"static uint8_t rx_done_flag = 0;\n"
            b"void HAL_UART_RxCpltCallback(void *huart) {\n"
            b"    rx_done_flag = 1;\n"
            b"}\n"
            b"void Poll_Frame(void) {\n"
            b"    while (!rx_done_flag) {}\n"
            b"}\n"
        )
        trace_jsonl = (
            b'{"t_ms": 100, "event": "state_transition", "state": "WAIT_ACK", "waiting_for": "rx_done_flag"}\n'
            b'{"t_ms": 200, "event": "state_wait", "state": "WAIT_ACK", "waiting_for": "rx_done_flag"}\n'
            b'{"t_ms": 300, "event": "state_wait", "state": "WAIT_ACK", "waiting_for": "rx_done_flag"}\n'
            b'{"t_ms": 400, "event": "state_wait", "state": "WAIT_ACK", "waiting_for": "rx_done_flag"}\n'
        )
        store = EvidenceStore()
        store.add({"id": "E1", "name": "fsm.c", "kind": "firmware", "raw": fw_c,
                   "sha256": hashlib.sha256(fw_c).hexdigest()})
        store.add({"id": "E2", "name": "fsm.jsonl", "kind": "runtime_trace", "raw": trace_jsonl,
                   "sha256": hashlib.sha256(trace_jsonl).hexdigest()})
        tb = ToolBox(None, store)
        rt = tb.analyze_runtime(evidence_id="E2")
        self.assertIsNotNone(rt["state_machine_stall"])
        self.assertEqual(rt["state_machine_stall"]["state"], "WAIT_ACK")
        self.assertEqual(rt["state_machine_stall"]["repeat_count"], 4)

        res = tb.cross_check_interface(peripheral="STATE_MACHINE")
        sm = [f for f in res["findings"] if f["rule_id"] == "FW_STATE_MACHINE_STALL"]
        self.assertEqual(len(sm), 1)
        self.assertFalse(sm[0]["eligible_for_confirmation"])
        self.assertIn("volatile", sm[0]["observation"])

    # ------------------------------------------------------------------ #
    # 3. Bootloader -> App VTOR Mismatch (Case H) & Jump Hazards
    # ------------------------------------------------------------------ #
    def test_case_h_bootloader_vtor_mismatch_ld_map_snapshot(self):
        case_dir = ROOT / "examples" / "H"
        with tempfile.TemporaryDirectory() as tmp:
            res = intake.review({
                "mode": "offline",
                "description": "通过 Bootloader 跳转到 0x08008000 后首次开中断即触发 HardFault。",
                "files": [
                    _file_payload("STM32F103C8_APP.ld", (case_dir / "STM32F103C8_APP.ld").read_bytes()),
                    _file_payload("system_stm32f1xx.c", (case_dir / "system_stm32f1xx.c").read_bytes()),
                    _file_payload("app.map", (case_dir / "app.map").read_bytes()),
                    _file_payload("crash.snapshot.json", (case_dir / "crash.snapshot.json").read_bytes()),
                ],
            }, SessionStore(Path(tmp)))
        report = res["report"]
        self.assertEqual(report["conclusion_status"], "hypothesis")
        self.assertTrue(all(h["status"] != "confirmed" for h in report["hypotheses"]))
        rule_ids = [h.get("rule_id") for h in report["hypotheses"]]
        self.assertIn("FW_BOOTLOADER_VTOR_MISMATCH", rule_ids)
        vtor_hyp = next(h for h in report["hypotheses"] if h.get("rule_id") == "FW_BOOTLOADER_VTOR_MISMATCH")
        self.assertIn("0x08008000", vtor_hyp["observation"])
        self.assertTrue(vtor_hyp["location"].get("software"))

        # Verify .map vector_table_addr extraction and source_line_available == False
        mdata = parse_symbol_map("E3", "app.map", (case_dir / "app.map").read_bytes())
        self.assertEqual(mdata["vector_table_addr"], 0x08008000)
        self.assertFalse(mdata["source_line_available"])

    def test_bootloader_jump_without_irq_systick_disable(self):
        boot_c = (
            b"void JumpToApp(uint32_t app_addr) {\n"
            b"    uint32_t msp = *(volatile uint32_t *)app_addr;\n"
            b"    __set_MSP(msp);\n"
            b"    ((void (*)(void))(*(volatile uint32_t *)(app_addr + 4)))();\n"
            b"}\n"
        )
        parsed = parse_firmware("E1", "boot.c", boot_c)
        self.assertTrue(any(h["issue"] == "bootloader_jump_without_irq_systick_disable"
                            for h in parsed["bootloader_vtor"]["hazards"]))

    # ------------------------------------------------------------------ #
    # 4. Flash / EEPROM Write Timing & Power-Loss
    # ------------------------------------------------------------------ #
    def test_eeprom_missing_twr_and_flash_sr_error(self):
        fw_c = (
            b"void Save_Params(void) {\n"
            b"    HAL_I2C_Mem_Write(&hi2c1, 0x50 << 1, 0x00, 1, buf1, 16, 100);\n"
            b"    HAL_I2C_Mem_Write(&hi2c1, 0x50 << 1, 0x10, 1, buf2, 16, 100);\n"
            b"}\n"
        )
        rt_log = b"[500ms] FLASH_SR=0x00000004 CRC mismatch on config sector 0xFFFFFFFF\n"
        store = EvidenceStore()
        store.add({"id": "E1", "name": "storage.c", "kind": "firmware", "raw": fw_c,
                   "sha256": hashlib.sha256(fw_c).hexdigest()})
        store.add({"id": "E2", "name": "storage.log", "kind": "runtime_log", "raw": rt_log,
                   "sha256": hashlib.sha256(rt_log).hexdigest()})
        tb = ToolBox(None, store)
        res = tb.cross_check_interface(peripheral="FLASH")
        self.assertTrue(any(f["rule_id"] == "FW_FLASH_EEPROM_POWERLOSS" for f in res["findings"]))
        self.assertTrue(all(not f["eligible_for_confirmation"] for f in res["findings"]))

    # ------------------------------------------------------------------ #
    # 5. CAN / RS485 / USB Waveforms & Joint Diagnosis (Case G closure!)
    # ------------------------------------------------------------------ #
    def test_can_polarity_swap_vs_bitrate_mismatch_and_loopback(self):
        # 5a. Swapped CANH/CANL differential waveform (-2V dominant)
        lines = ["time_us,CANH,CANL", "us,V,V"]
        t = 0.0
        for bit in [0, 0, 1, 0, 1, 0, 0, 1, 0, 0]:
            # Swapped: dominant has CANH=1.5V, CANL=3.5V => Vdiff = -2.0V
            h, l = (1.5, 3.5) if bit else (2.5, 2.5)
            for _ in range(4):
                lines.append(f"{t:.2f},{h},{l}")
                t += 0.5  # 2 us per bit => 500 kbps
        swapped_csv = ("\n".join(lines) + "\n").encode("utf-8")
        w_swap = capture(Path("."), {
            "file": "can_swap.csv", "time": "time_us", "channel": "CANH",
            "time_unit": "us", "unit": "V", "window": [0.0, t],
        }, task="auto", raw_bytes=swapped_csv)
        self.assertEqual(w_swap["task"], "can")
        self.assertTrue(w_swap["can_polarity_swapped"])

        # 5b. Valid 250 kbps CAN waveform vs 500 kbps firmware + LOOPBACK + Filter DISABLE
        lines2 = ["time_us,CANH,CANL", "us,V,V"]
        t2 = 0.0
        for bit in [0, 0, 1, 0, 1, 0, 1, 0, 0, 1, 0]:
            h, l = (3.5, 1.5) if bit else (2.5, 2.5)
            for _ in range(4):
                lines2.append(f"{t2:.2f},{h},{l}")
                t2 += 1.0  # 4 us per bit => 250 kbps
        can_250k_csv = ("\n".join(lines2) + "\n").encode("utf-8")
        ioc_bytes = b"RCC.APB1Freq_Value=36000000\n"
        can_c = (
            b"void MX_CAN1_Init(void) {\n"
            b"    hcan1.Init.Prescaler = 4;\n"
            b"    hcan1.Init.TimeSeg1 = CAN_BS1_13TQ;\n"
            b"    hcan1.Init.TimeSeg2 = CAN_BS2_4TQ;\n"  # 36M / (4 * 18) = 500 kbps!
            b"    hcan1.Init.Mode = CAN_MODE_LOOPBACK;\n"
            b"    sFilter.FilterActivation = DISABLE;\n"
            b"}\n"
        )
        store = EvidenceStore()
        store.add({"id": "E1", "name": "board.ioc", "kind": "firmware", "raw": ioc_bytes,
                   "sha256": hashlib.sha256(ioc_bytes).hexdigest()})
        store.add({"id": "E2", "name": "can.c", "kind": "firmware", "raw": can_c,
                   "sha256": hashlib.sha256(can_c).hexdigest()})
        store.add({"id": "E3", "name": "can_250k.csv", "kind": "csv", "raw": can_250k_csv,
                   "sha256": hashlib.sha256(can_250k_csv).hexdigest(),
                   "spec": {"time": "time_us", "channel": "CANH", "time_unit": "us", "unit": "V", "task": "can"}})
        tb = ToolBox(None, store)
        res = tb.cross_check_interface(peripheral="CAN1")
        rule_ids = [f["rule_id"] for f in res["findings"]]
        self.assertIn("FW_CAN_BITTIMING_FILTER", rule_ids)
        fact_types = {ft["type"] for ft in res["verified_facts"]}
        self.assertIn("can_bitrate_mismatch", fact_types)
        self.assertIn("fw_can_loopback_mode_active", fact_types)
        self.assertIn("fw_can_filter_disabled", fact_types)
        self.assertTrue(all(not f["eligible_for_confirmation"] for f in res["findings"]))

    def test_case_g_rs485_de_premature_deassert_and_controlled_retest_closure(self):
        case_dir = ROOT / "examples" / "G"
        fw_bytes = (case_dir / "rs485.c").read_bytes()
        before_bytes = (case_dir / "rs485_before.csv").read_bytes()
        after_bytes = (case_dir / "rs485_after.csv").read_bytes()
        before_sha = hashlib.sha256(before_bytes).hexdigest()
        after_sha = hashlib.sha256(after_bytes).hexdigest()

        # Round 1: fault firmware + before RS485 waveform -> hypothesis, NOT confirmed
        with tempfile.TemporaryDirectory() as tmp:
            r1 = intake.review({
                "mode": "offline",
                "description": "RS485 发送 Modbus 帧丢最后字节并频报 CRC 错误。",
                "files": [
                    _file_payload("rs485.c", fw_bytes),
                    _file_payload("rs485_before.csv", before_bytes),
                ],
                "csv_specs": {"rs485_before.csv": {"task": "rs485", "point": "USART2_RS485"}},
            }, SessionStore(Path(tmp)))
        self.assertEqual(r1["report"]["conclusion_status"], "hypothesis")
        self.assertTrue(any(h.get("rule_id") == "FW_RS485_DE_TIMING" for h in r1["report"]["hypotheses"]))

        # Counterexample: sw_retest bound to OLD before_sha must NOT confirm!
        with tempfile.TemporaryDirectory() as tmp:
            r_stale = intake.review({
                "mode": "offline",
                "description": "RS485 复测但错误绑定了旧故障波形哈希。",
                "files": [
                    _file_payload("rs485.c", fw_bytes),
                    _file_payload("rs485_before.csv", before_bytes),
                    _file_payload("rs485_after.csv", after_bytes),
                ],
                "csv_specs": {
                    "rs485_before.csv": {"task": "rs485", "point": "USART2_RS485"},
                    "rs485_after.csv": {"task": "rs485", "point": "USART2_RS485"},
                },
                "measurements": [{
                    "kind": "retest", "metric": "sw_retest", "point": "RS485",
                    "change_summary": "将 DE 释放移至 TC 回调",
                    "only_target_changed": True, "passed": True,
                    "capture_sha256": before_sha,
                }],
            }, SessionStore(Path(tmp)))
        self.assertEqual(r_stale["report"]["conclusion_status"], "hypothesis")

        # Round 2: controlled single-variable sw_retest bound to clean after_sha -> CONFIRMED!
        with tempfile.TemporaryDirectory() as tmp:
            r2 = intake.review({
                "mode": "offline",
                "description": "仅将 RS485 DE 释放移至 HAL_UART_TxCpltCallback 后重抓波形复测。",
                "files": [
                    _file_payload("rs485.c", fw_bytes),
                    _file_payload("rs485_before.csv", before_bytes),
                    _file_payload("rs485_after.csv", after_bytes),
                ],
                "csv_specs": {
                    "rs485_before.csv": {"task": "rs485", "point": "USART2_RS485"},
                    "rs485_after.csv": {"task": "rs485", "point": "USART2_RS485"},
                },
                "measurements": [{
                    "kind": "retest", "metric": "sw_retest", "point": "RS485",
                    "change_summary": "仅将 DE 释放移至 HAL_UART_TxCpltCallback",
                    "observed_result": "DE 完整包覆整帧停止位且 Modbus CRC 零错误",
                    "only_target_changed": True, "passed": True,
                    "capture_sha256": after_sha,
                }],
            }, SessionStore(Path(tmp)))
        self.assertEqual(r2["report"]["conclusion_status"], "confirmed")
        conf = [h for h in r2["report"]["hypotheses"] if h["status"] == "confirmed"]
        self.assertTrue(any(h.get("rule_id") == "FW_RS485_DE_TIMING" for h in conf))

    def test_usb_dp_dm_swap_vs_48mhz_clock_mismatch_and_no_pullup(self):
        # 5c. USB D+/D- swapped (D- high 3.2V, D+ low 0.05V)
        swap_csv = (
            "time_ms,USB_DP,USB_DM\n"
            "ms,V,V\n"
            "0.0,0.05,3.22\n"
            "1.0,0.04,3.21\n"
            "2.0,0.05,3.23\n"
            "3.0,0.05,3.22\n"
        ).encode("utf-8")
        w_usb = capture(Path("."), {
            "file": "usb_swap.csv", "time": "time_ms", "channel": "USB_DP",
            "time_unit": "ms", "unit": "V", "window": [0.0, 3.0],
        }, task="auto", raw_bytes=swap_csv)
        self.assertEqual(w_usb["task"], "usb")
        self.assertTrue(w_usb["usb_ls_pullup_detected"])

        # 5d. Firmware USB clock = 72 MHz (deviates from 48 MHz!)
        usb_c = (
            b"#define HSE_VALUE 8000000U\n"
            b"void SystemClock_Config(void) {\n"
            b"    RCC_OscInitStruct.PLL.PLLMUL = RCC_PLL_MUL9;\n"
            b"    PeriphClkInit.UsbClockSelection = RCC_USBCLKSOURCE_PLL;\n"
            b"}\n"
        )
        store = EvidenceStore()
        store.add({"id": "E1", "name": "usb_clk.c", "kind": "firmware", "raw": usb_c,
                   "sha256": hashlib.sha256(usb_c).hexdigest()})
        store.add({"id": "E2", "name": "usb_swap.csv", "kind": "csv", "raw": swap_csv,
                   "sha256": hashlib.sha256(swap_csv).hexdigest(),
                   "spec": {"time": "time_ms", "channel": "USB_DP", "time_unit": "ms", "unit": "V", "task": "usb"}})
        tb = ToolBox(None, store)
        res = tb.cross_check_interface(peripheral="USB")
        rule_ids = {f["rule_id"] for f in res["findings"]}
        self.assertIn("HW_USB_DP_DM_SWAPPED", rule_ids)
        self.assertIn("FW_USB_ENUM_CLOCK_PULLUP", rule_ids)
        self.assertTrue(all(not f["eligible_for_confirmation"] for f in res["findings"]))

    # ------------------------------------------------------------------ #
    # 6. Multi-MCU Platform Extractors & Zero I2C False Positives
    # ------------------------------------------------------------------ #
    def test_multi_mcu_esp_idf_arduino_zephyr_no_i2c_false_positive(self):
        esp_c = (
            b'#include "driver/uart.h"\n'
            b'#include "driver/i2c.h"\n'
            b"esp_err_t app_main(void) {\n"
            b"    uart_config_t cfg = { .baud_rate = 115200 };\n"
            b"    uart_param_config(UART_NUM_1, &cfg);\n"
            b"    spi_device_interface_config_t devcfg = { .mode = 3 };\n"
            b"    i2c_master_write_to_device(I2C_NUM_0, 0x50, buf, 2, 100);\n"
            b'    xTaskCreatePinnedToCore(worker, "net_task", 2048, NULL, 5, NULL, 1);\n'
            b"}\n"
        )
        esp_parsed = parse_firmware("E1", "main.c", esp_c)
        self.assertEqual(esp_parsed["platform"], "esp_idf")
        self.assertEqual(esp_parsed["uarts"]["USART1"]["baud"], 115200)
        self.assertEqual(esp_parsed["spi_configs"]["SPI2"]["spi_mode"], 3)
        self.assertEqual(esp_parsed["i2c_calls"][0]["api_address_format"], "7bit")
        self.assertEqual(esp_parsed["rtos_tasks"][0]["stack_unit"], "bytes")

        ino_bytes = (
            b"void setup() {\n"
            b"    Serial.begin(115200);\n"
            b"    Serial1.begin(57600);\n"
            b"    SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE2));\n"
            b"    Wire.beginTransmission(0x50);\n"
            b"}\n"
        )
        ino_parsed = parse_firmware("E2", "sketch.ino", ino_bytes)
        self.assertEqual(ino_parsed["platform"], "arduino")
        self.assertEqual(ino_parsed["uarts"]["USART0"]["baud"], 115200)
        self.assertEqual(ino_parsed["uarts"]["USART1"]["baud"], 57600)
        self.assertEqual(ino_parsed["spi_configs"]["SPI1"]["spi_mode"], 2)
        self.assertEqual(ino_parsed["i2c_calls"][0]["api_address_format"], "7bit")

        dts_bytes = (
            b"&usart2 {\n"
            b"    current-speed = <115200>;\n"
            b"};\n"
            b"&can1 {\n"
            b"    bus-speed = <500000>;\n"
            b"};\n"
        )
        dts_parsed = parse_firmware("E3", "board.dts", dts_bytes)
        self.assertEqual(dts_parsed["platform"], "zephyr_dts")
        self.assertEqual(dts_parsed["uarts"]["USART2"]["baud"], 115200)
        self.assertEqual(dts_parsed["can_configs"]["CAN1"]["bitrate_bps"]["value"], 500000)

        kconf_bytes = b"CONFIG_ESP_MAIN_TASK_STACK_SIZE=3584\nCONFIG_CAN_DEFAULT_BITRATE=250000\n"
        kconf_parsed = parse_firmware("E4", "prj.conf", kconf_bytes)
        self.assertEqual(kconf_parsed["platform"], "kconfig")
        self.assertEqual(kconf_parsed["rtos_config"]["CONFIG_ESP_MAIN_TASK_STACK_SIZE"]["value"], 3584)
        self.assertEqual(kconf_parsed["can_configs"]["CAN1"]["bitrate_bps"]["value"], 250000)

    # ------------------------------------------------------------------ #
    # 7. ESP32 Deepening (Strapping / v5 I2C / TWAI / RISC-V) & STM32 F4/H7/LL
    # ------------------------------------------------------------------ #
    def test_esp32_strapping_v5_i2c_twai_and_riscv_c3_panic(self):
        esp_c = (
            b'#include "driver/gpio.h"\n'
            b'#include "driver/i2c_master.h"\n'
            b'#include "driver/twai.h"\n'
            b"void board_init(void) {\n"
            b"    gpio_config_t io_conf = { .pin_bit_mask = (1ULL << GPIO_NUM_12), .pull_up_en = GPIO_PULLUP_ENABLE };\n"
            b"    gpio_config(&io_conf);\n"
            b"    i2c_device_config_t dev_cfg = { .device_address = 0x50 };\n"
            b"    i2c_master_bus_add_device(bus_handle, &dev_cfg, &dev_handle);\n"
            b"    twai_timing_config_t t_config = TWAI_TIMING_CONFIG_500KBITS();\n"
            b"    twai_general_config_t g_config = { .mode = TWAI_MODE_NO_ACK };\n"
            b"}\n"
        )
        rv_log = (
            b"Guru Meditation Error: Core 0 panic'ed (Load access fault).\n"
            b"MEPC    : 0x42001014  RA      : 0x42001208  MCAUSE  : 0x00000005  MTVAL   : 0x00000000\n"
        )
        rv_map = (
            b".text.sensor_read 0x42001000 0x40 build/sensor.o\n"
            b"                  0x42001000 sensor_read\n"
        )
        parsed = parse_firmware("E1", "esp_board.c", esp_c)
        self.assertEqual(parsed["platform"], "esp_idf")
        self.assertEqual(parsed["can_configs"]["CAN1"]["bitrate_bps"]["value"], 500_000)
        self.assertEqual(parsed["i2c_calls"][0]["api_address_format"], "7bit")
        self.assertTrue(any(h["pin"] == "GPIO_NUM_12" for h in parsed["esp32_strapping_hazards"]))

        store = EvidenceStore()
        store.add({"id": "E1", "name": "esp_board.c", "kind": "firmware", "raw": esp_c,
                   "sha256": hashlib.sha256(esp_c).hexdigest()})
        store.add({"id": "E2", "name": "c3_panic.log", "kind": "runtime_log", "raw": rv_log,
                   "sha256": hashlib.sha256(rv_log).hexdigest()})
        store.add({"id": "E3", "name": "c3.map", "kind": "symbol_map", "raw": rv_map,
                   "sha256": hashlib.sha256(rv_map).hexdigest()})
        tb = ToolBox(None, store)
        res = tb.cross_check_interface(peripheral="auto")
        rule_ids = {f["rule_id"] for f in res["findings"]}
        self.assertIn("FW_ESP32_STRAPPING_PIN_CONFLICT", rule_ids)
        self.assertIn("FW_CAN_BITTIMING_FILTER", rule_ids)
        self.assertIn("FW_HARDFAULT_CONTEXT", rule_ids)
        hf = next(f for f in res["findings"] if f["rule_id"] == "FW_HARDFAULT_CONTEXT")
        self.assertIn("sensor_read", hf["observation"])
        self.assertTrue(all(not f["eligible_for_confirmation"] for f in res["findings"]))

    def test_stm32_f4_h7_multistage_pll_rcc_rsr_and_ll_library(self):
        f4_c = (
            b"#define HSE_VALUE 8000000U\n"
            b"void SystemClock_Config(void) {\n"
            b"    RCC_OscInitStruct.PLL.PLLSource = RCC_PLLSOURCE_HSE;\n"
            b"    RCC_OscInitStruct.PLL.PLLM = 8;\n"
            b"    RCC_OscInitStruct.PLL.PLLN = 336;\n"
            b"    RCC_OscInitStruct.PLL.PLLP = RCC_PLLP_DIV2;\n"  # 168 MHz
            b"    RCC_OscInitStruct.PLL.PLLQ = 5;\n"             # 67.2 MHz != 48 MHz!
            b"}\n"
            b"void MX_LL_Init(void) {\n"
            b"    LL_APB2_GRP1_EnableClock(LL_APB2_GRP1_PERIPH_USART1);\n"
            b"    LL_USART_SetBaudRate(USART1, 84000000, LL_USART_OVERSAMPLING_16, 115200);\n"
            b"    LL_IWDG_ReloadCounter(IWDG);\n"
            b"}\n"
        )
        parsed = parse_firmware("E1", "stm32f4_clk.c", f4_c)
        self.assertEqual(parsed["clock_params"]["sysclk_hz_estimated"]["value"], 168_000_000)
        self.assertEqual(parsed["usb_config"]["usb_clk_hz"]["value"], 67_200_000)
        self.assertEqual(parsed["uarts"]["USART1"]["baud"], 115200)
        self.assertTrue(any(r["peripheral"] == "USART1" for r in parsed["rcc_enabled"]))
        self.assertEqual(len(parsed["watchdog_config"]["refresh_calls"]), 1)

        # STM32H7 RCC_RSR reset register decoding (bit 26 = IWDG1RSTF)
        h7_snap = json.dumps({"registers": {"RCC_RSR": "0x04000000"}}).encode("utf-8")
        rt = analyze_runtime_evidence("E2", "h7.snapshot.json", h7_snap)
        self.assertTrue(any(rc["cause"] == "IWDG1RSTF" for rc in rt["reset_causes"]))

        # Verify USB 48 MHz conflict fires from F4 multi-stage PLLQ=5 (67.2 MHz)
        store = EvidenceStore()
        store.add({"id": "E1", "name": "stm32f4_clk.c", "kind": "firmware", "raw": f4_c,
                   "sha256": hashlib.sha256(f4_c).hexdigest()})
        tb = ToolBox(None, store)
        res = tb.cross_check_interface(peripheral="USB")
        self.assertTrue(any(f["rule_id"] == "FW_USB_ENUM_CLOCK_PULLUP" for f in res["findings"]))

    # ------------------------------------------------------------------ #
    # 8. Catalog v2.3.0 (92 Entries) & MCP P2 Parity
    # ------------------------------------------------------------------ #
    def test_fault_catalog_v230_has_92_entries_and_mcp_supports_p2(self):
        cat_path = ROOT / "board_agent" / "knowledge" / "fault_catalog.json"
        cat = json.loads(cat_path.read_text(encoding="utf-8"))
        self.assertEqual(cat["version"], "2.3.0")
        self.assertEqual(len(cat["faults"]), 92)
        ids = {e["id"] for e in cat["faults"]}
        for expected_id in (
            "FW_RTOS_STACK_OVERFLOW", "FW_RTOS_ISR_PRIORITY_API",
            "FW_RTOS_PRIORITY_INVERSION", "FW_BOOTLOADER_VTOR_MISMATCH",
            "FW_FLASH_EEPROM_POWERLOSS", "FW_CAN_BITTIMING_FILTER",
            "FW_RS485_DE_TIMING", "FW_USB_ENUM_CLOCK_PULLUP",
            "FW_ESP32_STRAPPING_PIN_CONFLICT", "FW_STM32_PLL_MULTISTAGE_MISMATCH",
        ):
            self.assertIn(expected_id, ids)

        # Verify MCP server supports .ld, .ino, .dts, and RS485 waveform + cross_check_interface
        srv = BoardAgentMcpServer(allowed_root=ROOT)
        try:
            ld_res = srv.load_evidence_file(str(ROOT / "examples" / "H" / "STM32F103C8_APP.ld"))
            self.assertEqual(ld_res["kind"], "firmware")
            c_res = srv.load_evidence_file(str(ROOT / "examples" / "H" / "system_stm32f1xx.c"))
            snap_res = srv.load_evidence_file(str(ROOT / "examples" / "H" / "crash.snapshot.json"))
            cc, is_err = srv.call_tool("cross_check_interface", {"peripheral": "BOOTLOADER"})
            self.assertFalse(is_err)
            self.assertTrue(any(f["rule_id"] == "FW_BOOTLOADER_VTOR_MISMATCH" for f in cc["findings"]))

            rs_res = srv.load_evidence_file(str(ROOT / "examples" / "G" / "rs485_before.csv"), task="rs485")
            w_rs, is_err2 = srv.call_tool("analyze_waveform", {"evidence_id": rs_res["evidence_id"], "task": "rs485"})
            self.assertFalse(is_err2)
            self.assertTrue(w_rs["de_premature_deassert"])
        finally:
            srv.close()

        # Verify MCP loads .ino, .dts, and extensionless sdkconfig
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            (tpath / "app.ino").write_text("void setup(){ Serial.begin(9600); }\n", encoding="utf-8")
            (tpath / "board.dts").write_text("&usart1 { current-speed = <115200>; };\n", encoding="utf-8")
            (tpath / "sdkconfig").write_text('CONFIG_WIFI_PASS="supersecret"\nCONFIG_FREERTOS_HZ=1000\n', encoding="utf-8")
            srv2 = BoardAgentMcpServer(allowed_root=tpath)
            try:
                r_ino = srv2.load_evidence_file(str(tpath / "app.ino"))
                r_dts = srv2.load_evidence_file(str(tpath / "board.dts"))
                r_sdk = srv2.load_evidence_file(str(tpath / "sdkconfig"))
                self.assertEqual(r_ino["kind"], "firmware")
                self.assertEqual(r_dts["kind"], "firmware")
                self.assertEqual(r_sdk["kind"], "firmware")
                parsed_sdk, err_sdk = srv2.call_tool("parse_firmware_config", {"evidence_id": r_sdk["evidence_id"]})
                self.assertFalse(err_sdk)
                self.assertNotIn("supersecret", json.dumps(parsed_sdk))
            finally:
                srv2.close()

    # ------------------------------------------------------------------ #
    # 9. Codex Independent Review Hardening Regressions
    # ------------------------------------------------------------------ #
    def test_codex_review_regressions_anti_hallucination_and_boundaries(self):
        from board_agent.firmware import spi_instance_label
        from board_agent.report import validate as validate_report
        from board_agent.runtime import redact_sensitive_text

        # #1 & #3: RS485 cross-instance USART3 wave or unrelated change_summary MUST NOT confirm USART2 fault
        case_dir = ROOT / "examples" / "G"
        fw_bytes = (case_dir / "rs485.c").read_bytes()
        before_bytes = (case_dir / "rs485_before.csv").read_bytes()
        after_bytes = (case_dir / "rs485_after.csv").read_bytes()
        after_sha = hashlib.sha256(after_bytes).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            r_xinst = intake.review({
                "mode": "offline",
                "description": "USART2 RS485 故障，误绑 USART3 正常波形。",
                "files": [
                    _file_payload("rs485.c", fw_bytes),
                    _file_payload("rs485_before.csv", before_bytes),
                    _file_payload("rs485_after.csv", after_bytes),
                ],
                "csv_specs": {
                    "rs485_before.csv": {"task": "rs485", "point": "USART2_RS485"},
                    "rs485_after.csv": {"task": "rs485", "point": "USART3_RS485"},
                },
                "measurements": [{
                    "kind": "retest", "metric": "sw_retest", "point": "RS485",
                    "change_summary": "将 DE 释放移至 TC 回调",
                    "only_target_changed": True, "passed": True,
                    "capture_sha256": after_sha,
                }],
            }, SessionStore(Path(tmp)))
        self.assertEqual(r_xinst["report"]["conclusion_status"], "hypothesis")

        with tempfile.TemporaryDirectory() as tmp:
            r_bad_chg = intake.review({
                "mode": "offline",
                "description": "RS485 复测填写无关修改项。",
                "files": [
                    _file_payload("rs485.c", fw_bytes),
                    _file_payload("rs485_before.csv", before_bytes),
                    _file_payload("rs485_after.csv", after_bytes),
                ],
                "csv_specs": {
                    "rs485_before.csv": {"task": "rs485", "point": "USART2_RS485"},
                    "rs485_after.csv": {"task": "rs485", "point": "USART2_RS485"},
                },
                "measurements": [{
                    "kind": "retest", "metric": "sw_retest", "point": "RS485",
                    "change_summary": "仅修改串口波特率",
                    "only_target_changed": True, "passed": True,
                    "capture_sha256": after_sha,
                }],
            }, SessionStore(Path(tmp)))
        self.assertEqual(r_bad_chg["report"]["conclusion_status"], "hypothesis")

        # #2: RS485 non-overlapping TX (DE=0) + idle DE pulse must have de_covers_full_tx == False
        non_ov_lines = ["time_us,RS485_TX,RS485_DE", "us,logic,logic"]
        for i in range(40):
            tx = (i // 2) % 2 if i < 20 else 1
            de = 1 if 25 <= i < 35 else 0
            non_ov_lines.append(f"{i * 50.0},{tx},{de}")
        w_non_ov = capture(Path("."), {
            "file": "non_ov.csv", "time": "time_us", "channel": "RS485_TX",
            "time_unit": "us", "unit": "logic", "window": [0.0, 2000.0],
        }, task="rs485", raw_bytes=("\n".join(non_ov_lines) + "\n").encode("utf-8"))
        self.assertFalse(w_non_ov["de_covers_full_tx"])
        self.assertTrue(w_non_ov["de_premature_deassert"])

        # #4: Single USB CSV with category="其他" claiming PLL clock config error MUST downgrade to hypothesis
        rep_bypass = {
            "summary": "尝试用单路 USB 波形绕过软件根因门控。",
            "conclusion_status": "confirmed",
            "hypotheses": [{
                "category": "其他", "status": "confirmed", "confidence": "high",
                "location": {"label": "USB"},
                "observation": "USB 的 PLL 分频配置错误导致枚举失败。",
                "evidence": ["E1"],
                "counter_evidence": "无", "repair": "改分频", "revision": "改分频", "verify": "复测",
            }],
            "checks": [{"id": "c1", "instruction": "测时钟", "expected_if_true": "错", "expected_if_false": "对", "evidence": ["E1"]}],
            "out_of_scope_notes": [],
            "model_trace": {},
        }
        cleaned_rep, warns = validate_report(
            rep_bypass, {"E0", "E1"}, None, {"E0": "text", "E1": "csv"},
            verified_evidence_ids={"E1"},
            evidence_context={"E1": {"kind": "csv", "tasks": ["usb"], "channels": ["USB_DP"]}},
        )
        self.assertEqual(cleaned_rep["conclusion_status"], "hypothesis")
        self.assertEqual(cleaned_rep["hypotheses"][0]["status"], "hypothesis")

        # #5: WiFi.begin & Kconfig PWD redaction
        red_wifi, n_w = redact_sensitive_text('WiFi.begin("office_net", "TopSecret99!");')
        self.assertGreaterEqual(n_w, 1)
        self.assertNotIn("TopSecret99!", red_wifi)
        kc_parsed = parse_firmware("E1", "app.conf", b'CONFIG_WIFI_PASS="sec1"\nCONFIG_DATABASE_PWD="sec2"\n')
        self.assertNotIn("sec1", json.dumps(kc_parsed))
        self.assertNotIn("sec2", json.dumps(kc_parsed))

        # #7: .txt runtime log auto-promoted to runtime_log passes full intake.review validation
        with tempfile.TemporaryDirectory() as tmp:
            r_txt = intake.review({
                "mode": "offline",
                "description": "RTOS 崩溃排查。",
                "files": [_file_payload("serial.txt", b"[100ms] Stack overflow in task SensorTask\n")],
            }, SessionStore(Path(tmp)))
        self.assertTrue(any(h.get("rule_id") == "FW_RTOS_STACK_OVERFLOW" for h in r_txt["report"]["hypotheses"]))

        # #8 & #27: peripheral="CAN" works and CAN_ESR=0x04 decodes BOFF
        snap_can = json.dumps({"registers": {"CAN_ESR": "0x00000004"}}).encode("utf-8")
        st_can = EvidenceStore()
        st_can.add({"id": "E1", "name": "can.snapshot.json", "kind": "register_snapshot", "raw": snap_can,
                    "sha256": hashlib.sha256(snap_can).hexdigest()})
        cc_can = ToolBox(None, st_can).cross_check_interface(peripheral="CAN")
        self.assertTrue(any(f["rule_id"] == "FW_CAN_BITTIMING_FILTER" for f in cc_can["findings"]))

        # #12 & #14: USB 90% SE0 + 10% recovered FS pullup is NOT usb_no_pullup; 48.192 MHz (0.4%) triggers >0.25%
        se0_lines = ["time_ms,USB_DP,USB_DM", "ms,V,V"]
        for i in range(100):
            dp, dm = (0.05, 0.05) if i < 90 else (3.25, 0.05)
            se0_lines.append(f"{i * 0.1:.2f},{dp},{dm}")
        w_se0 = capture(Path("."), {
            "file": "se0.csv", "time": "time_ms", "channel": "USB_DP",
            "time_unit": "ms", "unit": "V", "window": [0.0, 10.0],
        }, task="usb", raw_bytes=("\n".join(se0_lines) + "\n").encode("utf-8"))
        self.assertTrue(w_se0["usb_fs_pullup_detected"])
        self.assertTrue(w_se0["usb_se0_reset_detected"])
        self.assertFalse(w_se0["usb_no_pullup"])

        ioc_48192 = b"RCC.USBFreq_Value=48192000\n"
        st_u = EvidenceStore()
        st_u.add({"id": "E1", "name": "u.ioc", "kind": "firmware", "raw": ioc_48192, "sha256": hashlib.sha256(ioc_48192).hexdigest()})
        cc_u = ToolBox(None, st_u).cross_check_interface(peripheral="USB")
        self.assertTrue(any(f["rule_id"] == "FW_USB_ENUM_CLOCK_PULLUP" for f in cc_u["findings"]))

        # #25 & #26: STM32F1 FLASH_SR=0x20 (EOP) is NOT an error; MEPC without MCAUSE does NOT fabricate INST_ADDR_MISALIGNED
        rt_eop = analyze_runtime_evidence("E1", "eop.log", b"FLASH_SR=0x00000020\nRS485 CRC mismatch\nMEPC=0x42001014\n")
        self.assertEqual(rt_eop["flash_eeprom_errors"], [])
        self.assertIsNone(rt_eop["esp32_fault"])

        # #28, #30, #31: malformed .dts/.ioc no crash; RESET_Pin not RS485 DE; SPI_BUS_SPI2 -> SPI2
        self.assertEqual(spi_instance_label("SPI_BUS_SPI2"), "SPI2")
        p_bad = parse_firmware("E1", "bad.dts", b"&usart1 { current-speed = < >; };\n")
        self.assertEqual(p_bad["platform"], "zephyr_dts")
        p_inf = parse_firmware("E2", "bad.ioc", b"RCC.USBFreq_Value=1e999\n")
        self.assertNotIn("usb_clk_hz", p_inf["usb_config"])
        p_rst = parse_firmware("E3", "uart_rst.c", (
            b"void Send(void) {\n"
            b"    HAL_UART_Transmit_DMA(&huart1, buf, 4);\n"
            b"    HAL_GPIO_WritePin(GPIOA, RESET_Pin, GPIO_PIN_RESET);\n"
            b"}\n"
        ))
        self.assertEqual(p_rst["rs485_hazards"], [])



if __name__ == "__main__":
    unittest.main()
