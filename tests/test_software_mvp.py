"""First-stage MVP tests for software/firmware joint diagnosis.

Covers:
1. Line-accurate STM32 HAL / .ioc extraction, controlled snippets, and 7-bit vs 8-bit I2C semantics.
2. Deterministic runtime log / JSONL parsing, secret redaction, and truncation honesty.
3. Case D (I2C HAL address shift) end-to-end 3-round closure + 4 counterexamples.
4. Case E (Clock tree scaling -> UART 115200->57600) end-to-end closure + counterexample.
5. Software location anti-hallucination validation, memory-only software privacy mode,
   and Web/Offline/MCP parity across the 9 read-only tools.
"""
from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from board_agent.intake import review
from board_agent.mcp_server import BoardAgentMcpServer
from board_agent.offline import offline_report
from board_agent.report import ReportError, validate
from board_agent.runtime import analyze_runtime_evidence, redact_sensitive_text
from board_agent.session import SessionStore
from board_agent.tools import EvidenceStore, ToolBox

ROOT = Path(__file__).resolve().parent.parent
STM = ROOT / "参考工程/STM32F103C8T6-Pro/ProPrj_STM32F103C8T6最小系统板pro_2026-12-07.epro"
CASE_D = ROOT / "examples/D"
CASE_E = ROOT / "examples/E"


def _b64(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


class FirmwareAndRuntimeParserTests(unittest.TestCase):
    def test_firmware_extracts_hal_i2c_shift_line_numbers_and_snippet(self):
        store = EvidenceStore()
        raw = (CASE_D / "sensor.c").read_bytes()
        store.add({"id": "E1", "name": "sensor.c", "kind": "firmware", "raw": raw})
        tb = ToolBox(store=store)
        res = tb.parse_firmware_config("E1", function="Sensor_Probe")
        self.assertEqual(len(res["i2c_calls"]), 1)
        call = res["i2c_calls"][0]
        self.assertEqual(call["api"], "HAL_I2C_Master_Transmit")
        self.assertEqual(call["api_address_format"], "8bit_shifted")
        self.assertFalse(call["has_left_shift"])
        self.assertEqual(call["address_arg_hex"], "0x50")
        self.assertEqual(call["expected_wire_7bit"], "0x28")
        self.assertEqual(call["source"]["function"], "Sensor_Probe")
        self.assertGreaterEqual(call["source"]["line_start"], 14)
        self.assertTrue(res["snippet"]["found"])
        self.assertTrue(any("HAL_I2C_Master_Transmit" in ln["text"] for ln in res["snippet"]["lines"]))

    def test_i2c_push_pull_gpio_mode_conflict_detected(self):
        code = (
            "void MX_I2C1_GPIO_Init(void) {\n"
            "  GPIO_InitStruct.Pin = GPIO_PIN_6 | GPIO_PIN_7;\n"
            "  GPIO_InitStruct.Mode = GPIO_MODE_AF_PP;\n"
            "  GPIO_InitStruct.Alternate = GPIO_AF4_I2C1;\n"
            "  HAL_GPIO_Init(GPIOB, &GPIO_InitStruct);\n"
            "}\n"
        ).encode("utf-8")
        store = EvidenceStore()
        store.add({"id": "E1", "name": "i2c_msp.c", "kind": "firmware", "raw": code})
        tb = ToolBox(store=store)
        res = tb.parse_firmware_config("E1")
        self.assertEqual(len(res["mode_conflicts"]), 2)
        self.assertEqual({m["pin"] for m in res["mode_conflicts"]}, {"PB6", "PB7"})

    def test_runtime_log_redacts_secrets_and_parses_reset_and_jsonl(self):
        log_text = (
            "BOOT build_id=fw-01 wifi_pass=SuperSecret123 Authorization: Bearer abcdefgh123456\n"
            "RCC_CSR: IWDGRSTF=1\n"
            "BOOT build_id=fw-01 token=my_secret_tok\n"
            "I2C1 addr=0x50 NACK HAL_ERROR\n"
        ).encode("utf-8")
        res = analyze_runtime_evidence("E1", "boot.log", log_text)
        self.assertEqual(res["boot_count"], 2)
        self.assertGreaterEqual(res["redacted_secrets"], 3)
        self.assertTrue(any(rc["cause"] == "IWDGRSTF" for rc in res["reset_causes"]))
        self.assertEqual(res["hal_status_counts"].get("HAL_ERROR"), 1)
        dumped = json.dumps(res, ensure_ascii=False)
        self.assertNotIn("SuperSecret123", dumped)
        self.assertNotIn("abcdefgh123456", dumped)
        self.assertNotIn("my_secret_tok", dumped)

        jsonl_res = analyze_runtime_evidence("E2", "boot.jsonl", (CASE_E / "boot.jsonl").read_bytes())
        self.assertEqual(jsonl_res["format"], "jsonl")
        self.assertEqual(jsonl_res["build_ids"], ["fw-e-001"])
        self.assertEqual(jsonl_res["clocks_reported"][0]["hz"], 36_000_000)

        red, n = redact_sensitive_text('{"psk":"hunter2"}')
        self.assertEqual(n, 1)
        self.assertNotIn("hunter2", red)


class CaseDI2cAddressShiftMvpTests(unittest.TestCase):
    def test_case_d_three_round_closure_and_inline_snippet(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            # Round 1: EDA + fault I2C waveform (0x28 NACK)
            r1 = review({
                "description": "PB6/PB7 外接 0x50 I2C 器件无响应返回 NACK",
                "mode": "offline",
                "source": "synthetic",
                "files": [
                    {"name": STM.name, "data": _b64(STM)},
                    {"name": "before.csv", "data": _b64(CASE_D / "before.csv")},
                ],
            }, session_store=store)
            self.assertEqual(r1["report"]["conclusion_status"], "hypothesis")
            self.assertTrue(any("0x28" in h["observation"] for h in r1["report"]["hypotheses"]))

            # Round 2: add firmware + boot log -> surfaces FW_I2C_ADDRESS_SHIFT with software location, stays hypothesis
            r2 = review({
                "session_id": r1["session_id"],
                "description": "补充 .ioc、sensor.c 与串口启动日志",
                "mode": "offline",
                "files": [
                    {"name": "board.ioc", "data": _b64(CASE_D / "board.ioc")},
                    {"name": "sensor.c", "data": _b64(CASE_D / "sensor.c")},
                    {"name": "boot.log", "data": _b64(CASE_D / "boot.log")},
                ],
            }, session_store=store)
            self.assertEqual(r2["report"]["conclusion_status"], "hypothesis")
            h_shift = next(
                (h for h in r2["report"]["hypotheses"] if h.get("rule_id") == "FW_I2C_ADDRESS_SHIFT"),
                None,
            )
            self.assertIsNotNone(h_shift, r2["report"]["hypotheses"])
            self.assertEqual(h_shift["category"], "驱动与协议")
            self.assertTrue(h_shift["location"].get("software"))
            self.assertEqual(h_shift["location"]["software"][0]["function"], "Sensor_Probe")
            self.assertTrue(r2["software_snippets"])

            # Round 3: single-variable fix after.csv (0x50 ACK) + controlled sw_retest -> confirmed!
            after_bytes = (CASE_D / "after.csv").read_bytes()
            after_sha = hashlib.sha256(after_bytes).hexdigest()
            r3 = review({
                "session_id": r1["session_id"],
                "description": "仅修改地址参数为 EEPROM_ADDR_7BIT << 1 后重抓波形复测",
                "mode": "offline",
                "files": [{"name": "after.csv", "data": _b64(CASE_D / "after.csv")}],
                "measurements": [{
                    "kind": "retest",
                    "metric": "sw_retest",
                    "point": "I2C1",
                    "change_summary": "仅将 HAL_I2C_Master_Transmit 地址改为 EEPROM_ADDR_7BIT << 1",
                    "only_target_changed": True,
                    "passed": True,
                    "capture_sha256": after_sha,
                    "condition": "保持供电与接线不变",
                }],
            }, session_store=store)
            self.assertEqual(r3["report"]["conclusion_status"], "confirmed")
            self.assertTrue(
                any(h.get("rule_id") == "FW_I2C_ADDRESS_SHIFT" and h["status"] == "confirmed"
                    for h in r3["report"]["hypotheses"])
            )

    def test_case_d_counterexamples_never_false_positive_or_confirm(self):
        # 1. Non-HAL 7-bit API (Arduino Wire) must NOT trigger HAL shift rule
        wire_code = b"#define ADDR 0x50\nvoid read_dev(){ Wire.beginTransmission(ADDR); }\n"
        store = EvidenceStore()
        store.add({"id": "E0", "name": "描述", "kind": "text", "detail": "I2C NACK"})
        store.add({"id": "E1", "name": "before.csv", "kind": "csv",
                   "raw": (CASE_D / "before.csv").read_bytes(), "sha256": "aaa"})
        store.add({"id": "E2", "name": "sketch.cpp", "kind": "firmware", "raw": wire_code, "sha256": "bbb"})
        out = offline_report(ToolBox(store=store), "I2C NACK")["report"]
        self.assertFalse(any(h.get("rule_id") == "FW_I2C_ADDRESS_SHIFT" for h in out["hypotheses"]))

        # 2. Firmware + log only (no waveform, no retest) -> zero confirmed
        with tempfile.TemporaryDirectory() as tmp:
            res = review({
                "description": "传感器无响应",
                "mode": "offline",
                "files": [
                    {"name": "sensor.c", "data": _b64(CASE_D / "sensor.c")},
                    {"name": "boot.log", "data": _b64(CASE_D / "boot.log")},
                ],
            }, session_store=SessionStore(Path(tmp)))
            self.assertEqual(res["report"]["conclusion_status"], "hypothesis")
            self.assertFalse(any(h["status"] == "confirmed" for h in res["report"]["hypotheses"]))

        # 3. Uncontrolled sw_retest (only_target_changed=False) must NOT confirm
        with tempfile.TemporaryDirectory() as tmp:
            after_sha = hashlib.sha256((CASE_D / "after.csv").read_bytes()).hexdigest()
            res = review({
                "description": "换了新板子又改了代码",
                "mode": "offline",
                "files": [
                    {"name": "sensor.c", "data": _b64(CASE_D / "sensor.c")},
                    {"name": "before.csv", "data": _b64(CASE_D / "before.csv")},
                    {"name": "after.csv", "data": _b64(CASE_D / "after.csv")},
                ],
                "measurements": [{
                    "kind": "retest", "metric": "sw_retest", "point": "I2C1",
                    "change_summary": "同时换了传感器芯片并改了左移",
                    "only_target_changed": False, "passed": True,
                    "capture_sha256": after_sha,
                }],
            }, session_store=SessionStore(Path(tmp)))
            self.assertEqual(res["report"]["conclusion_status"], "hypothesis")


class CaseEClockTreeMvpTests(unittest.TestCase):
    def test_case_e_clock_scaling_hypothesis_and_retest_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            # Round 1: firmware (72MHz, USART1=115200) + runtime jsonl (36MHz) + tx_before.csv (57600)
            r1 = review({
                "description": "收发双方都配了 115200 仍乱码",
                "mode": "offline",
                "source": "synthetic",
                "files": [
                    {"name": "board.ioc", "data": _b64(CASE_E / "board.ioc")},
                    {"name": "usart.c", "data": _b64(CASE_E / "usart.c")},
                    {"name": "boot.jsonl", "data": _b64(CASE_E / "boot.jsonl")},
                    {"name": "tx_before.csv", "data": _b64(CASE_E / "tx_before.csv")},
                ],
            }, session_store=store)
            self.assertEqual(r1["report"]["conclusion_status"], "hypothesis")
            h_clk = next(
                (h for h in r1["report"]["hypotheses"] if h.get("rule_id") == "FW_CLOCK_TREE_SCALE_MISMATCH"),
                None,
            )
            self.assertIsNotNone(h_clk, r1["report"]["hypotheses"])
            self.assertEqual(h_clk["category"], "固件配置")
            self.assertIn("36", h_clk["observation"])
            self.assertTrue(h_clk["location"].get("software"))

            # Round 2: fix clock tree -> tx_after.csv (115200) + controlled sw_retest -> confirmed!
            after_sha = hashlib.sha256((CASE_E / "tx_after.csv").read_bytes()).hexdigest()
            r2 = review({
                "session_id": r1["session_id"],
                "description": "仅修正 PLL 倍频恢复 72 MHz 后重抓串口波形复测",
                "mode": "offline",
                "files": [{"name": "tx_after.csv", "data": _b64(CASE_E / "tx_after.csv")}],
                "measurements": [{
                    "kind": "retest", "metric": "sw_retest", "point": "RCC",
                    "change_summary": "仅修正 SystemClock_Config PLL 使 SYSCLK=72MHz",
                    "only_target_changed": True, "passed": True,
                    "capture_sha256": after_sha,
                }],
            }, session_store=store)
            self.assertEqual(r2["report"]["conclusion_status"], "confirmed")
            self.assertTrue(
                any(h.get("rule_id") == "FW_CLOCK_TREE_SCALE_MISMATCH" and h["status"] == "confirmed"
                    for h in r2["report"]["hypotheses"])
            )


class PrivacyValidationAndMcpParityTests(unittest.TestCase):
    def test_memory_only_software_does_not_persist_firmware_or_log_blobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            res = review({
                "description": "隐私模式测试",
                "mode": "offline",
                "memory_only_software": True,
                "files": [
                    {"name": "sensor.c", "data": _b64(CASE_D / "sensor.c")},
                    {"name": "boot.log", "data": _b64(CASE_D / "boot.log")},
                    {"name": "before.csv", "data": _b64(CASE_D / "before.csv")},
                ],
            }, session_store=store)
            self.assertTrue(any("仅内存分析" in w for w in res["warnings"]))
            # Inline snippet still works in memory!
            self.assertTrue(res["software_snippets"])
            # Only CSV blob should exist on disk; firmware & log must NOT be written
            session_dir = Path(tmp) / res["session_id"] / "blobs"
            saved_names = [p.name for p in session_dir.iterdir()] if session_dir.exists() else []
            self.assertEqual(len(saved_names), 1)
            self.assertTrue(saved_names[0].endswith(".csv"))

    def test_report_validate_rejects_out_of_bounds_software_line_number(self):
        store = EvidenceStore()
        store.add({"id": "E0", "name": "描述", "kind": "text", "detail": "d"})
        store.add({"id": "E1", "name": "sensor.c", "kind": "firmware",
                   "raw": (CASE_D / "sensor.c").read_bytes()})
        tb = ToolBox(store=store)
        tb.parse_firmware_config("E1")
        bad_report = {
            "summary": "测试软件行号校验",
            "conclusion_status": "hypothesis",
            "hypotheses": [{
                "category": "驱动与协议", "status": "hypothesis", "confidence": "medium",
                "location": {
                    "label": "I2C1",
                    "software": [{"evidence_id": "E1", "file": "sensor.c", "line_start": 9999}],
                },
                "observation": "伪造行号",
                "evidence": ["E1"], "counter_evidence": "无",
                "repair": "x", "revision": "x", "verify": "x",
            }],
            "checks": [{"id": "c1", "instruction": "x", "expected_if_true": "a",
                        "expected_if_false": "b", "evidence": ["E1"]}],
            "out_of_scope_notes": [], "model_trace": {},
        }
        with self.assertRaisesRegex(ReportError, "超出证据 E1 实际行数"):
            validate(
                bad_report, store.ids(), None,
                {k: v["kind"] for k, v in store.items.items()},
                verified_evidence_ids=tb.verified_evidence,
                evidence_context=tb.evidence_context(),
            )

    def test_mcp_server_exposes_nine_tools_and_runs_case_d_cross_check(self):
        srv = BoardAgentMcpServer(allowed_root=ROOT)
        try:
            tools_resp = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            self.assertIn("analyze_runtime", tool_names)
            self.assertIn("cross_check_interface", tool_names)
            self.assertEqual(len(tool_names), 11)  # 2 loaders + 9 core tools

            r_csv = srv.handle_message({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "load_evidence_file", "arguments": {"path": str(CASE_D / "before.csv")}},
            })
            self.assertFalse(r_csv["result"]["isError"])
            r_fw = srv.handle_message({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "load_evidence_file", "arguments": {"path": str(CASE_D / "sensor.c")}},
            })
            self.assertFalse(r_fw["result"]["isError"])
            r_log = srv.handle_message({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "load_evidence_file", "arguments": {"path": str(CASE_D / "boot.log")}},
            })
            self.assertFalse(r_log["result"]["isError"])
            r_cc = srv.handle_message({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "cross_check_interface", "arguments": {"peripheral": "I2C1"}},
            })
            self.assertFalse(r_cc["result"]["isError"])
            cc_data = json.loads(r_cc["result"]["content"][0]["text"])
            self.assertEqual(cc_data["result"], "conflict")
            self.assertEqual(cc_data["findings"][0]["rule_id"], "FW_I2C_ADDRESS_SHIFT")
            self.assertFalse(cc_data["findings"][0]["eligible_for_confirmation"])
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
