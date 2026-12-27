"""Counterexamples for model grounding and the web desk's independent baseline."""
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from board_agent import evidence
from board_agent.agent import AgentError, build_briefing, run_agent
from board_agent.grounding import bounded_json
from board_agent.intake import review
from board_agent.providers import ScriptedProvider
from board_agent.report import ReportError, session_markdown, validate
from board_agent.samples import bundle
from board_agent.session import SessionStore
from board_agent.tools import EvidenceStore, ToolBox, ToolError


def proposal(label="USART1_TX", observation="发送速率约 9615 baud", ids=("E1",)):
    return {
        "summary": "已确认该原因", "conclusion_status": "confirmed", "model_trace": {},
        "hypotheses": [{
            "status": "confirmed", "confidence": "high", "category": "引脚配置",
            "location": {"label": label}, "evidence": list(ids), "observation": observation,
            "counter_evidence": "未知", "repair": "先复测", "revision": "保留测试点", "verify": "复测",
        }],
        "checks": [{"id": "repeat", "instruction": "记录复测波形", "expected_if_true": "正常",
                    "expected_if_false": "仍异常", "evidence": list(ids)}],
    }


def data():
    demo = bundle("B")
    spec = dict(demo["csv_specs"]["tx.csv"])
    spec.pop("probe")
    return {"description": "串口收到乱码", "files": [demo["files"][1]],
            "csv_specs": {"tx.csv": {**spec, "point": "USART1_TX"}}}


def wavebox():
    item = data()
    store = EvidenceStore()
    store.add({"id": "E0", "kind": "text", "name": "描述"})
    store.add({"id": "E1", "kind": "csv", "name": "tx.csv",
               "raw": base64.b64decode(item["files"][0]["data"]),
               "sha256": bundle("B", 3)["measurements"][0]["capture_sha256"],
               "spec": item["csv_specs"]["tx.csv"]})
    box = ToolBox(store=store)
    box.analyze_waveform("E1")
    return box


def checked(report, box):
    return validate(report, box.store.ids(), None, {k: i["kind"] for k, i in box.store.items.items()},
                    box.verified_evidence, box.evidence_context())[0]


class ConfirmationTests(unittest.TestCase):
    def test_accepts_decoded_tx_and_rejects_unrelated_instance_or_number(self):
        box = wavebox()
        self.assertEqual(checked(proposal(), box)["conclusion_status"], "confirmed")
        for claim in (proposal("USART2_TX"), proposal(observation="发送速率是 115200 baud"),
                      proposal(observation="接收端连续收到 55，复测通过")):
            with self.subTest(claim=claim["hypotheses"][0]["observation"]):
                verdict = checked(claim, box)
                self.assertEqual(verdict["conclusion_status"], "hypothesis")
                self.assertNotIn("已确认", verdict["summary"])

    def test_retest_cannot_piggyback_on_a_real_wave(self):
        for change in ({}, {"capture_sha256": "0" * 64}, {"only_receiver_changed": False},
                       {"receiver_baud": 115200}, {"rx_hex": "55 00 55"}, {"point": "USART2_RX"}):
            box = wavebox()
            record = {**bundle("B", 3)["measurements"][0], **change}
            box.store.add({"kind": "retest", "id": "E2", "name": "RX", "verified": True, "detail": record})
            box.verified_evidence.add("E2")
            result = checked(proposal("USART1", "串口接收复测通过", ("E1", "E2")), box)
            self.assertEqual(result["conclusion_status"], "hypothesis" if change else "confirmed", change)
            self.assertEqual(checked(proposal("USART1", "串口接收复测通过", ("E2",)), box)
                             ["conclusion_status"], "hypothesis")

    def test_different_rail_or_assembly_conclusion(self):
        store = EvidenceStore()
        store.add({"kind": "measured", "verified": True, "id": "E1", "name": "输出电压",
                   "detail": {"point": "VOUT", "metric": "voltage", "value_V": 0.08}})
        box = ToolBox(store=store)
        self.assertEqual(checked(proposal("VOUT", "输出电压接近零"), box)["conclusion_status"], "confirmed")
        self.assertEqual(checked(proposal("VIN", "输入电压接近零"), box)["conclusion_status"], "hypothesis")
        fake = proposal("VOUT", "VOUT 电压低，确认是焊盘虚焊")
        fake["hypotheses"][0]["category"] = "虚焊"
        self.assertEqual(checked(fake, box)["conclusion_status"], "hypothesis")

    def test_claimed_electrical_readings_require_the_same_value_unit_and_rail(self):
        store = EvidenceStore()
        for eid, point, reading in [("E1", "VOUT", .08), ("E2", "VIN", 5)]:
            store.add({"kind": "measured", "verified": True, "id": eid, "name": point,
                       "detail": {"point": point, "metric": "voltage", "value_V": reading}})
        box = ToolBox(store=store)
        for text, verdict in [
            ("VOUT 实测 80 mV，预期 3.3 V", "confirmed"),
            ("VOUT 测得 8e-2 V，VIN 实测 5 V", "confirmed"),
            ("VOUT 实测 5 V", "hypothesis"),
            ("VOUT 实测 0.08 mV", "hypothesis"),
            ("VOUT 实测 80 mVpp", "hypothesis"),
            ("VOUT 实测 -80 mV", "hypothesis"),
            ("VOUT 实测 80 mA", "hypothesis"),
        ]:
            with self.subTest(observation=text):
                result = checked(proposal("VOUT", text, ("E1", "E2")), box)
                self.assertEqual(result["conclusion_status"], verdict)

    def test_resistance_prefix_and_continuity_cannot_be_swapped(self):
        store = EvidenceStore()
        store.add({"kind": "measured", "verified": True, "id": "E1", "name": "阻值",
                   "detail": {"point": "VIN", "metric": "resistance", "value_ohm": 1000}})
        store.add({"kind": "measured", "verified": True, "id": "E2", "name": "通断",
                   "detail": {"point": "VIN", "metric": "continuity", "value": "高阻开路"}})
        box = ToolBox(store=store)
        for reading, expected in [("1 kΩ", "confirmed"), ("0.001 MΩ", "confirmed"),
                                  ("1 mΩ", "hypothesis"), ("1 Ω", "hypothesis")]:
            result = checked(proposal("VIN", "实测阻值为 " + reading), box)
            self.assertEqual(result["conclusion_status"], expected, reading)
        for reading, expected in [("开路", "confirmed"), ("导通", "hypothesis")]:
            result = checked(proposal("VIN", "通断实测" + reading, ("E2",)), box)
            self.assertEqual(result["conclusion_status"], expected, reading)

    def test_synchronous_rail_means_and_ripple_use_separate_quantities(self):
        from board_agent.verification import measurement_conflict
        context = {"E1": {"rails": ["VIN", "VOUT"], "rail_values": {"VIN": 5.0, "VOUT": .03}},
                   "E2": {"point": "VOUT", "vpp_mV": 80.0}}
        for observation, valid in [
            ("VIN 均值 5 V，VOUT 均值 30 mV", True),
            ("VIN 均值 30 mV，VOUT 均值 5 V", False),
            ("VOUT 纹波峰峰值 0.08 Vpp", True),
            ("VOUT 纹波峰峰值 0.08 mVpp", False),
        ]:
            with self.subTest(observation=observation):
                reason = measurement_conflict({"label": "VIN / VOUT"}, observation,
                                              list(context), context, "其他")
                self.assertEqual(reason is None, valid)

    def test_scaled_resistance_must_still_be_finite(self):
        from board_agent.intake import validate_measurements
        with self.assertRaisesRegex(ValueError, "换算后超出范围"):
            validate_measurements([{"metric": "resistance", "point": "VIN",
                                    "value": 1e307, "unit": "MΩ"}])

    def test_rule_cannot_borrow_another_fact_or_skip_sources(self):
        box = wavebox()
        box.verified_facts = {"F1": {"evidence_ids": ["E1"]}, "F2": {"evidence_ids": ["E1"]}}
        box.cross_check_findings = [{"eligible_for_confirmation": True, "category": "固件配置",
                                     "rule_id": "FW_TEST", "target": "USART1",
                                     "evidence_ids": ["E1"], "fact_ids": ["F1"]}]
        claim = proposal("USART1")
        h = claim["hypotheses"][0]
        h.update(category="固件配置", rule_id="FW_TEST")
        for ids in ([], ["F2"], ["F1", "F2"]):
            h["fact_ids"] = ids
            self.assertEqual(checked(claim, box)["conclusion_status"], "hypothesis")
        box.verified_facts["F1"]["evidence_ids"].append("E0")
        h["fact_ids"] = ["F1"]
        with self.assertRaises(ReportError):
            checked(claim, box)

    def test_reparse_retracts_dependent_facts_without_changing_original(self):
        box = wavebox()
        box.verified_facts.update(F1={"evidence_ids": ["E1"]}, F2={"evidence_ids": ["E0"]})
        box.cross_check_findings = [{"fact_ids": ["F1"]}, {"evidence_ids": ["E1"]}, {"fact_ids": ["F2"]}]
        fork = box.for_model()
        with self.assertRaises(ToolError):
            fork.analyze_waveform("E1", channel="not a real column")
        self.assertNotIn("E1", fork.verified_evidence)
        self.assertEqual(set(fork.verified_facts), {"F2"})
        self.assertEqual(fork.cross_check_findings, [{"fact_ids": ["F2"]}])
        self.assertIn("E1", box.verified_evidence)
        self.assertIn("F1", box.verified_facts)
        self.assertEqual(len(box.cross_check_findings), 3)

    def test_single_parse_even_with_automatic_span(self):
        with patch("board_agent.tools.parse_csv_table", wraps=evidence.parse_csv_table) as parse, \
                patch("board_agent.evidence.parse_csv_table", side_effect=AssertionError("parsed twice")):
            wavebox()
            self.assertEqual(parse.call_count, 1)


class AgentIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sessions = SessionStore(Path(tmp.name))

    def test_web_briefing_contains_actual_values_without_model_tool_calls(self):
        provider = ScriptedProvider([{"text": json.dumps(proposal())}])
        result = review(data(), provider=provider, session_store=self.sessions)
        self.assertEqual(result["engine"], "agent_loop")
        self.assertEqual(result["report"]["conclusion_status"], "confirmed")
        self.assertGreater(result["report"]["model_trace"]["local_steps"], 0)
        intro = json.loads(provider.calls[0]["messages"][0]["text"])
        self.assertEqual(intro["本机预检"]["waves"][0]["id"], "E1")
        self.assertIn("9615", str(intro["本机预检"]))
        self.assertEqual(intro["证据目录"][1]["spec"]["channel"], "tx")
        self.assertEqual(len(result["report"]["diagnostic"]["signals"]), 1)

    def test_failed_model_does_not_poison_local_measurements(self):
        bad = {"tool_calls": [{"name": "analyze_waveform",
                               "arguments": {"evidence_id": "E1", "channel": "lost"}}]}
        for turns in ([bad], [{"text": json.dumps(proposal(ids=("E0",)))}],
                      [{"tool_calls": ["bad"]}, {"text": ""}]):
            result = review(data(), provider=ScriptedProvider(turns), session_store=self.sessions)
            self.assertEqual(result["engine"], "offline")
            self.assertEqual(result["report"]["diagnostic"]["signals"][0]["task"], "uart")
            self.assertTrue(any("回退" in w for w in result["warnings"]))

    def test_model_cannot_erase_or_rewrite_bound_reception_results(self):
        for accept in (True, False):
            with self.subTest(accept=accept):
                result = review({**bundle("B"), "mode": "offline"}, session_store=self.sessions)
                shared = {"session_id": result["session_id"]}
                review({**bundle("B", 2), **shared, "mode": "offline"}, session_store=self.sessions)
                answer = proposal("PA9_TX", "接收复测通过，错误地声称收到 AA AA AA", ("E4", "E2", "E1"))
                if not accept:
                    answer["hypotheses"][0]["status"] = "hypothesis"
                    answer["conclusion_status"] = "hypothesis"
                provider = ScriptedProvider([{"text": json.dumps(answer)}])
                outcome = review({**bundle("B", 3), **shared, "mode": "auto"},
                                 provider=provider, session_store=self.sessions)
                self.assertEqual(outcome["engine"], "agent_loop" if accept else "offline")
                report = outcome["report"]
                self.assertTrue(report["diagnostic"]["controlled_retest"])
                self.assertIn("55 55 55 55", report["hypotheses"][0]["observation"])
                self.assertNotIn("AA AA AA", report["summary"])
                if accept:
                    self.assertEqual(report["model_trace"]["local_retests"], 1)
                    self.assertEqual(report["checks"][0]["id"], "repeat")

    def test_tool_payload_is_valid_redacted_json_after_truncation(self):
        output = bounded_json({"note": 'token="sample secret"', "API_KEY": "sensitive",
                               "lines": [{"source": "abc" * 5000}] * 40}, 3000)
        self.assertLessEqual(len(output), 3000)
        self.assertTrue(json.loads(output)["truncated"])
        self.assertNotIn("sample secret", output)
        self.assertNotIn("sensitive", output)

    def test_malformed_or_duplicate_tool_calls_do_not_run(self):
        for calls in ([None], [{"name": ["bad"]}], [{"name": "bad", "arguments": [1]}],
                      [{"id": "x", "name": "bad"}] * 2, [{"name": "large"}] * 1000):
            with self.assertRaises(AgentError):
                run_agent(ScriptedProvider([{"tool_calls": calls}]), wavebox(), "测试")

    def test_header_logic_units_on_a_fresh_upload(self):
        for header in ("time_us,USART1_TX_logic", "Time (μs),USART1_TX [logic]"):
            raw = header + "\n" + "\n".join(f"{n * 104},{(n + 1) % 2 if n < 11 else 1}" for n in range(12))
            result = review({"description": "串口乱码", "mode": "offline",
                             "files": [{"name": "user.csv", "data": base64.b64encode(raw.encode()).decode()}]},
                            session_store=self.sessions)
            self.assertIn("9615", result["report"]["summary"])
            self.assertEqual(result["report"]["diagnostic"]["signals"][0]["task"], "uart")

    def test_manual_en_followup_and_safe_history(self):
        first = review({**bundle("A"), "mode": "offline"}, session_store=self.sessions)
        second = review({"session_id": first["session_id"], "mode": "offline",
                         "description": "补测 EN ![x](https://example.invalid/1) <img src=x>",
                         "measurements": [{"point": "EN", "metric": "voltage", "unit": "mV", "value": 43}]},
                        session_store=self.sessions)
        self.assertEqual(second["report"]["checks"][0]["id"], "compare_en")
        self.assertEqual(second["report"]["conclusion_status"], "hypothesis")
        history = session_markdown(self.sessions.load(first["session_id"]).state)
        self.assertLess(history.index("## 第 1 轮"), history.index("## 第 2 轮"))
        self.assertIn("模拟数据", history[:100])
        self.assertIn("补测 EN 为 0.043 V", history)
        self.assertNotIn("![x]", history)
        self.assertNotIn("<img", history)
        self.assertIn("SHA-256", history)

    def test_image_labels_correspond_to_actual_pixels(self):
        images = [{"name": f"page {i}", "data": str(i)} for i in range(8)]
        msg = build_briefing("测试", EvidenceStore(), None, images)
        self.assertEqual(json.loads(msg["text"])["随附图像顺序"], [f"page {i}" for i in msg["images"]])
