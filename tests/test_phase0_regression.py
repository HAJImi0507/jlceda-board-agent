"""Phase 0 regression tests for software/firmware diagnosis guardrails.

Covers the four defects identified before expanding software diagnostics:
1. Multi-UART firmware baud rates must not cross-match an unrelated UART waveform.
2. UART retests without a verified TX waveform or explicit receiver_baud must not confirm.
3. String boolean values (e.g. ``"false"``) must not coerce to ``True``.
4. Verified evidence from an unrelated domain (e.g. UART CSV) must not confirm an
   unrelated claim (e.g. DMA / SPI / HardFault) in ``report.validate`` or ``run_agent``.
5. Multi-line block comment stripping must preserve original source line numbers and strings.
"""
from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from board_agent.agent import run_agent
from board_agent.intake import validate_measurements
from board_agent.offline import offline_report
from board_agent.providers import ScriptedProvider
from board_agent.report import validate
from board_agent.tools import EvidenceStore, ToolBox, _strip_comments

ROOT = Path(__file__).resolve().parent.parent
TX_CSV = ROOT / "examples/B/tx.csv"


def _make_uart_store(*, point="USART1_TX", firmware_name=None, firmware_text=None):
    raw = TX_CSV.read_bytes()
    store = EvidenceStore()
    store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": "串口通信异常"})
    spec = {"channel": "tx", "time_unit": "us", "unit": "logic", "task": "uart"}
    if point is not None:
        spec["point"] = point
    store.add({
        "id": "E1",
        "name": "tx.csv",
        "kind": "csv",
        "raw": raw,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "spec": spec,
    })
    if firmware_name and firmware_text is not None:
        fw_bytes = firmware_text.encode("utf-8")
        store.add({
            "id": "E2",
            "name": firmware_name,
            "kind": "firmware",
            "raw": fw_bytes,
            "sha256": hashlib.sha256(fw_bytes).hexdigest(),
        })
    return store


class MultiUartBindingRegressionTests(unittest.TestCase):
    def test_usart1_waveform_does_not_mismatch_against_usart2_ioc_baud(self):
        store = _make_uart_store(
            point="USART1_TX",
            firmware_name="board.ioc",
            firmware_text="USART1.BaudRate=9600\nUSART2.BaudRate=57600\n",
        )
        out = offline_report(ToolBox(store=store), "串口乱码")["report"]
        observations = "\n".join(h["observation"] for h in out["hypotheses"])
        self.assertNotIn("USART2", observations)
        self.assertNotIn("57600", observations)

    def test_pin_mapped_pa9_waveform_binds_to_usart1_not_usart2(self):
        store = _make_uart_store(
            point="PA9_TX",
            firmware_name="board.ioc",
            firmware_text=(
                "PA9.Signal=USART1_TX\n"
                "USART1.BaudRate=9600\n"
                "USART2.BaudRate=57600\n"
            ),
        )
        out = offline_report(ToolBox(store=store), "串口乱码")["report"]
        observations = "\n".join(h["observation"] for h in out["hypotheses"])
        self.assertNotIn("USART2", observations)
        self.assertNotIn("57600", observations)

    def test_hal_c_multi_uart_handles_keep_instance_identity(self):
        c_code = (
            "void MX_UART_Init(void) {\n"
            "  huart1.Init.BaudRate = 9600;\n"
            "  huart2.Init.BaudRate = 57600;\n"
            "}\n"
        )
        store = _make_uart_store(
            point="USART1_TX",
            firmware_name="usart.c",
            firmware_text=c_code,
        )
        tb = ToolBox(store=store)
        fw = tb.parse_firmware_config("E2")
        self.assertEqual([b.get("instance") for b in fw["baud"]], ["USART1", "USART2"])
        out = offline_report(tb, "串口乱码")["report"]
        observations = "\n".join(h["observation"] for h in out["hypotheses"])
        self.assertNotIn("57600", observations)

    def test_bound_usart1_mismatch_is_still_detected(self):
        store = _make_uart_store(
            point="USART1_TX",
            firmware_name="board.ioc",
            firmware_text="USART1.BaudRate=115200\nUSART2.BaudRate=9600\n",
        )
        out = offline_report(ToolBox(store=store), "串口乱码")["report"]
        self.assertTrue(
            any("USART1.BaudRate" in h["observation"] and "115200" in h["observation"]
                for h in out["hypotheses"])
        )

    def test_unbound_waveform_with_multiple_distinct_uarts_flags_ambiguity(self):
        store = _make_uart_store(
            point=None,
            firmware_name="board.ioc",
            firmware_text="USART1.BaudRate=9600\nUSART2.BaudRate=57600\n",
        )
        out = offline_report(ToolBox(store=store), "串口乱码")["report"]
        self.assertTrue(
            any("多串口实例未绑定" in h["location"]["label"] for h in out["hypotheses"])
        )
        self.assertFalse(
            any("固件与实测波特率失配" in h["location"]["label"] for h in out["hypotheses"])
        )


class RetestAndBoolValidationRegressionTests(unittest.TestCase):
    def test_string_false_is_parsed_as_false_not_true(self):
        parsed = validate_measurements([{
            "kind": "retest",
            "metric": "uart_rx",
            "point": "PA9_TX",
            "rx_hex": "55 55 55",
            "receiver_baud": 9600,
            "only_receiver_changed": "false",
        }])[0]
        self.assertIs(parsed["only_receiver_changed"], False)

        parsed_true = validate_measurements([{
            "kind": "retest",
            "metric": "uart_rx",
            "point": "PA9_TX",
            "rx_hex": "55 55 55",
            "receiver_baud": 9600,
            "only_receiver_changed": "true",
        }])[0]
        self.assertIs(parsed_true["only_receiver_changed"], True)

        with self.assertRaises(ValueError):
            validate_measurements([{
                "kind": "retest",
                "metric": "uart_rx",
                "point": "PA9_TX",
                "rx_hex": "55 55 55",
                "only_receiver_changed": "maybe",
            }])

    def test_retest_without_csv_or_receiver_baud_cannot_confirm(self):
        store = EvidenceStore()
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": "串口复测"})
        m = validate_measurements([{
            "kind": "retest",
            "metric": "uart_rx",
            "point": "PA9_TX",
            "rx_hex": "55 55 55",
            "only_receiver_changed": True,
        }])[0]
        store.add({"id": "E1", "name": m["label"], "kind": "retest", "verified": m["verified"], "detail": m})
        out = offline_report(ToolBox(store=store), "串口复测")["report"]
        self.assertEqual(out["conclusion_status"], "hypothesis")
        self.assertEqual(out["hypotheses"][0]["status"], "hypothesis")

    def test_retest_with_csv_but_missing_receiver_baud_cannot_confirm(self):
        store = _make_uart_store(point="PA9_TX")
        m = validate_measurements([{
            "kind": "retest",
            "metric": "uart_rx",
            "point": "PA9_TX",
            "rx_hex": "55 55 55",
            "only_receiver_changed": True,
        }])[0]
        store.add({"id": "E2", "name": m["label"], "kind": "retest", "verified": m["verified"], "detail": m})
        out = offline_report(ToolBox(store=store), "串口复测")["report"]
        self.assertEqual(out["conclusion_status"], "hypothesis")
        self.assertFalse(any(h["status"] == "confirmed" for h in out["hypotheses"]))

    def test_retest_with_matching_csv_and_receiver_baud_confirms(self):
        store = _make_uart_store(point="PA9_TX")
        sha = store.get("E1")["sha256"]
        m = validate_measurements([{
            "kind": "retest",
            "metric": "uart_rx",
            "point": "PA9_TX",
            "rx_hex": "55 55 55 55",
            "receiver_baud": 9600,
            "only_receiver_changed": True,
            "capture_sha256": sha,
        }])[0]
        store.add({"id": "E2", "name": m["label"], "kind": "retest", "verified": m["verified"], "detail": m})
        out = offline_report(ToolBox(store=store), "串口复测")["report"]
        self.assertEqual(out["conclusion_status"], "confirmed")
        self.assertEqual(out["hypotheses"][0]["status"], "confirmed")


class UnrelatedEvidenceConfirmationRegressionTests(unittest.TestCase):
    def _base_confirmed_report(self, *, label, observation, evidence, category="其他"):
        return {
            "summary": f"已确认：{observation}",
            "conclusion_status": "confirmed",
            "hypotheses": [{
                "category": category,
                "status": "confirmed",
                "confidence": "high",
                "location": {"label": label},
                "observation": observation,
                "evidence": evidence,
                "counter_evidence": "无",
                "repair": "调整配置",
                "revision": "固化配置",
                "verify": "复测确认",
            }],
            "checks": [{
                "id": "c1",
                "instruction": "复测目标信号",
                "expected_if_true": "恢复正常",
                "expected_if_false": "仍异常",
                "evidence": evidence,
            }],
            "out_of_scope_notes": [],
            "model_trace": {"provider": "test", "model": "test"},
        }

    def test_uart_csv_cannot_confirm_unrelated_dma_spi_or_hardfault_claim(self):
        store = _make_uart_store(point="USART1_TX")
        tb = ToolBox(store=store)
        tb.analyze_waveform("E1", task="uart")
        kinds = {k: v["kind"] for k, v in store.items.items()}
        ctx = tb.evidence_context()

        for label, obs in (
            ("DMA1", "DMA 配置错误导致传输计数不变"),
            ("SPI1", "SPI 模式 CPOL/CPHA 错位"),
            ("MCU Core", "HardFault 非法访问导致死机"),
            ("U1", "芯片内部功能异常"),
        ):
            with self.subTest(label=label, obs=obs):
                rep = self._base_confirmed_report(label=label, observation=obs, evidence=["E1"])
                cleaned, warnings = validate(
                    rep, store.ids(), None, kinds,
                    verified_evidence_ids=tb.verified_evidence,
                    evidence_context=ctx,
                )
                self.assertEqual(cleaned["hypotheses"][0]["status"], "hypothesis")
                self.assertEqual(cleaned["conclusion_status"], "hypothesis")
                self.assertTrue(cleaned["summary"].startswith("【待验证】"))
                self.assertTrue(warnings)

    def test_uart_csv_can_confirm_matching_uart_observation(self):
        store = _make_uart_store(point="USART1_TX")
        tb = ToolBox(store=store)
        tb.analyze_waveform("E1", task="uart")
        kinds = {k: v["kind"] for k, v in store.items.items()}
        rep = self._base_confirmed_report(
            label="USART1_TX · 发送波形",
            observation="实测 UART TX 位宽 104 µs，约 9615 baud。",
            evidence=["E1"],
            category="引脚配置",
        )
        cleaned, warnings = validate(
            rep, store.ids(), None, kinds,
            verified_evidence_ids=tb.verified_evidence,
            evidence_context=tb.evidence_context(),
        )
        self.assertEqual(cleaned["hypotheses"][0]["status"], "confirmed")
        self.assertEqual(cleaned["conclusion_status"], "confirmed")
        self.assertEqual(warnings, [])

    def test_agent_loop_downgrades_llm_dma_confirmed_citing_uart_csv(self):
        store = _make_uart_store(point="USART1_TX")
        tb = ToolBox(store=store)
        bad_claim = self._base_confirmed_report(
            label="DMA1",
            observation="DMA 请求通道映射错误。",
            evidence=["E1"],
        )
        provider = ScriptedProvider([
            {"tool_calls": [{"id": "c1", "name": "analyze_waveform",
                             "arguments": {"evidence_id": "E1", "task": "uart"}}]},
            {"text": json.dumps(bad_claim, ensure_ascii=False)},
        ])
        out = run_agent(provider, tb, "串口异常")
        self.assertEqual(out["report"]["conclusion_status"], "hypothesis")
        self.assertEqual(out["report"]["hypotheses"][0]["status"], "hypothesis")
        self.assertTrue(out["warnings"])

    def test_agent_loop_downgrades_llm_retest_confirmed_without_uart_csv(self):
        store = EvidenceStore()
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": "串口复测"})
        m = validate_measurements([{
            "kind": "retest",
            "metric": "uart_rx",
            "point": "PA9_TX",
            "rx_hex": "55 55 55",
            "only_receiver_changed": True,
        }])[0]
        store.add({"id": "E1", "name": m["label"], "kind": "retest", "verified": m["verified"], "detail": m})
        tb = ToolBox(store=store)
        claim = self._base_confirmed_report(
            label="PA9_TX · 串口复测",
            observation="串口复测连续收到 55 55 55，已确认波特率失配。",
            evidence=["E1"],
            category="引脚配置",
        )
        provider = ScriptedProvider([{"text": json.dumps(claim, ensure_ascii=False)}])
        out = run_agent(provider, tb, "串口复测")
        self.assertEqual(out["report"]["conclusion_status"], "hypothesis")
        self.assertEqual(out["report"]["hypotheses"][0]["status"], "hypothesis")


class CommentStrippingLinePreservationTests(unittest.TestCase):
    def test_multiline_block_comment_preserves_line_numbers_and_strings(self):
        source = (
            "int a = 1; // line 1\n"
            "/* block comment line 2\n"
            "   block comment line 3\n"
            "   #define BaudRate 999999 */\n"
            'const char *url = "http://example.com/*keep*/";\n'
            "int b/*inline*/= 2;\n"
        )
        stripped = _strip_comments(source)
        orig_lines = source.splitlines()
        new_lines = stripped.splitlines()
        self.assertEqual(len(new_lines), len(orig_lines))
        self.assertIn('"http://example.com/*keep*/"', new_lines[4])
        self.assertNotIn("999999", stripped)
        self.assertIn("int b = 2;", new_lines[5])


if __name__ == "__main__":
    unittest.main()
