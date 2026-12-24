import json
import unittest
from pathlib import Path

from board_agent.agent import AgentError, build_briefing, retry_once, run_agent
from board_agent.eda_parser import parse_path
from board_agent.offline import offline_report
from board_agent.providers import ScriptedProvider
from board_agent.report import ReportError, validate
from board_agent.tools import EvidenceStore, ToolBox

ROOT = Path(__file__).resolve().parent.parent
STM = ROOT / "参考工程/STM32F103C8T6-Pro/ProPrj_STM32F103C8T6最小系统板pro_2026-12-07.epro"


def good_report(**overrides):
    report = {
        "summary": "发送端约 9615 baud，接收端配置为 115200，存在速率失配。",
        "conclusion_status": "hypothesis",
        "hypotheses": [{
            "category": "引脚配置", "status": "hypothesis", "confidence": "medium",
            "location": {"label": "H4-15 / PA9_TX", "ref": "H4", "pin": "15",
                         "net": "PA9_TX"},
            "observation": "波形位宽 104 µs。",
            "evidence": ["E1"],
            "counter_evidence": "尚未取得接收端实际配置。",
            "repair": "读取接收端波特率。",
            "revision": "统一速率常量。",
            "verify": "只改接收端后复测。",
        }],
        "checks": [{
            "id": "check_1", "instruction": "读取接收端波特率。",
            "expected_if_true": "与 9615 baud 相差超过 5%。",
            "expected_if_false": "与 9615 baud 一致。",
            "evidence": ["E1"],
        }],
        "out_of_scope_notes": [],
        "model_trace": {"provider": "scripted", "model": "scripted"},
    }
    report.update(overrides)
    return report


class ReportValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ir = parse_path(STM)
        cls.ids = {"E0", "E1", "E2"}

    def test_valid_report_passes(self):
        cleaned, warnings = validate(good_report(), self.ids, self.ir)
        self.assertEqual(warnings, [])
        self.assertEqual(cleaned["hypotheses"][0]["status"], "hypothesis")

    def test_empty_summary_is_rejected(self):
        with self.assertRaises(ReportError):
            validate(good_report(summary="   "), self.ids, self.ir)

    def test_more_than_four_hypotheses_is_rejected(self):
        report = good_report()
        report["hypotheses"] = [report["hypotheses"][0]] * 5
        with self.assertRaises(ReportError):
            validate(report, self.ids, self.ir)

    def test_unknown_category_is_rejected(self):
        report = good_report()
        report["hypotheses"][0]["category"] = "随便"
        with self.assertRaises(ReportError):
            validate(report, self.ids, self.ir)

    def test_unknown_status_is_rejected(self):
        report = good_report()
        report["hypotheses"][0]["status"] = "sure"
        with self.assertRaises(ReportError):
            validate(report, self.ids, self.ir)

    def test_unknown_conclusion_status_is_rejected(self):
        with self.assertRaises(ReportError):
            validate(good_report(conclusion_status="maybe"), self.ids, self.ir)

    def test_empty_checks_is_rejected(self):
        with self.assertRaises(ReportError):
            validate(good_report(checks=[]), self.ids, self.ir)

    def test_more_than_four_checks_is_rejected(self):
        report = good_report()
        report["checks"] = report["checks"] * 5
        with self.assertRaises(ReportError):
            validate(report, self.ids, self.ir)

    def test_evidence_id_must_exist(self):
        report = good_report()
        report["hypotheses"][0]["evidence"] = ["E9"]
        with self.assertRaises(ReportError):
            validate(report, self.ids, self.ir)

    def test_invented_designator_is_rejected(self):
        report = good_report()
        report["hypotheses"][0]["location"]["ref"] = "R999"
        with self.assertRaisesRegex(ReportError, "R999"):
            validate(report, self.ids, self.ir)

    def test_invented_net_is_rejected(self):
        report = good_report()
        report["hypotheses"][0]["location"]["net"] = "NOT_A_NET"
        with self.assertRaisesRegex(ReportError, "NOT_A_NET"):
            validate(report, self.ids, self.ir)

    def test_confirmed_without_measured_evidence_is_downgraded(self):
        report = good_report()
        report["hypotheses"][0]["status"] = "confirmed"
        report["hypotheses"][0]["evidence"] = ["E0"]
        cleaned, warnings = validate(report, self.ids, self.ir)
        self.assertEqual(cleaned["hypotheses"][0]["status"], "hypothesis")
        self.assertTrue(any("降级" in w for w in warnings))

    def test_location_must_be_an_object(self):
        report = good_report()
        report["hypotheses"][0]["location"] = "H4-15"
        with self.assertRaises(ReportError):
            validate(report, self.ids, self.ir)

    def test_missing_model_trace_is_rejected(self):
        report = good_report()
        del report["model_trace"]
        with self.assertRaises(ReportError):
            validate(report, self.ids, self.ir)


class AgentLoopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ir = parse_path(STM)

    def _box(self):
        store = EvidenceStore()
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": "乱码"})
        store.add({"id": "E1", "name": "tx.csv", "kind": "csv", "detail": {}})
        return ToolBox(ir=self.ir, store=store), store

    def test_briefing_is_small_and_carries_no_project_dump(self):
        box, store = self._box()
        message = build_briefing("乱码", store, self.ir, [])
        self.assertLess(len(message["text"]), 4000)
        self.assertIn("证据目录", message["text"])
        self.assertIn("工程总览", message["text"])

    def test_tool_loop_runs_and_returns_a_validated_report(self):
        box, store = self._box()
        provider = ScriptedProvider([
            {"tool_calls": [{"id": "c1", "name": "query_components",
                             "arguments": {"designator": "H4"}}]},
            {"tool_calls": [{"id": "c2", "name": "trace_net_topology",
                             "arguments": {"net_name": "PA9_TX"}}]},
            {"text": json.dumps(good_report(), ensure_ascii=False)},
        ])
        steps = []
        outcome = run_agent(provider, box, "乱码", ir=self.ir,
                            on_step=steps.append)
        self.assertEqual([s["tool"] for s in outcome["trace"]],
                         ["query_components", "trace_net_topology"])
        self.assertTrue(all(s["ok"] for s in outcome["trace"]))
        self.assertEqual(outcome["report"]["model_trace"]["mode"], "agent_loop")
        self.assertEqual(len(steps), 2)

    def test_json_action_protocol_is_accepted(self):
        box, _ = self._box()
        provider = ScriptedProvider([
            {"text": json.dumps({"action": {"name": "check_design_consistency",
                                            "arguments": {}}})},
            {"text": json.dumps(good_report(), ensure_ascii=False)},
        ])
        outcome = run_agent(provider, box, "乱码", ir=self.ir)
        self.assertEqual(outcome["trace"][0]["tool"], "check_design_consistency")

    def test_tool_errors_do_not_crash_the_loop(self):
        box, _ = self._box()
        provider = ScriptedProvider([
            {"tool_calls": [{"id": "c1", "name": "trace_net_topology",
                             "arguments": {"net_name": "NOPE"}}]},
            {"text": json.dumps(good_report(), ensure_ascii=False)},
        ])
        outcome = run_agent(provider, box, "乱码", ir=self.ir)
        self.assertTrue(outcome["trace"][0]["ok"])

    def test_unknown_tool_is_refused(self):
        box, _ = self._box()
        provider = ScriptedProvider([
            {"tool_calls": [{"id": "c1", "name": "run_shell",
                             "arguments": {"cmd": "whoami"}}]},
            {"text": json.dumps(good_report(), ensure_ascii=False)},
        ])
        outcome = run_agent(provider, box, "乱码", ir=self.ir)
        self.assertFalse(outcome["trace"][0]["ok"])
        self.assertIn("未知工具", outcome["trace"][0]["error"])

    def test_invalid_report_raises_and_retry_recovers(self):
        box, _ = self._box()
        bad = good_report()
        bad["hypotheses"][0]["location"]["ref"] = "R999"
        provider = ScriptedProvider([
            {"text": json.dumps(bad, ensure_ascii=False)},
            {"text": json.dumps(good_report(), ensure_ascii=False)},
        ])
        outcome = retry_once(provider, box, "乱码", ir=self.ir)
        self.assertEqual(outcome["report"]["hypotheses"][0]["location"]["ref"], "H4")

    def test_invalid_report_twice_raises(self):
        box, _ = self._box()
        bad = good_report()
        bad["hypotheses"][0]["location"]["ref"] = "R999"
        provider = ScriptedProvider([
            {"text": json.dumps(bad, ensure_ascii=False)},
            {"text": json.dumps(bad, ensure_ascii=False)},
        ])
        with self.assertRaises(AgentError):
            retry_once(provider, box, "乱码", ir=self.ir)

    def test_loop_is_capped_at_six_steps(self):
        box, _ = self._box()
        turns = [{"tool_calls": [{"id": f"c{i}", "name": "check_design_consistency",
                                  "arguments": {}}]} for i in range(6)]
        turns.append({"text": json.dumps(good_report(), ensure_ascii=False)})
        provider = ScriptedProvider(turns)
        outcome = run_agent(provider, box, "乱码", ir=self.ir)
        self.assertEqual(len(outcome["trace"]), 6)


class OfflineTests(unittest.TestCase):
    def test_offline_report_is_schema_valid(self):
        ir = parse_path(STM)
        store = EvidenceStore()
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": "乱码"})
        store.add({"id": "E1", "name": "board.epro", "kind": "design", "detail": []})
        box = ToolBox(ir=ir, store=store)
        outcome = offline_report(box, "乱码", ir=ir)
        report = outcome["report"]
        self.assertEqual(report["model_trace"]["mode"], "offline")
        self.assertGreaterEqual(len(report["checks"]), 1)
        self.assertLessEqual(len(report["hypotheses"]), 4)
        self.assertTrue(outcome["trace"])

    def test_offline_report_handles_decoupling_hints_on_the_dcdc_board(self):
        ir = parse_path(ROOT / "参考工程/TPS54331-DCDC/ProPrj_TPS54331降压 DCDC 3.3V_2026-12-07.epro")
        store = EvidenceStore()
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": "无输出"})
        store.add({"id": "E1", "name": "dcdc.epro", "kind": "design", "detail": []})
        box = ToolBox(ir=ir, store=store)
        steps = []
        outcome = offline_report(box, "无输出", ir=ir, on_step=steps.append)
        self.assertEqual(len(steps), len(outcome["trace"]))
        for item in outcome["report"]["hypotheses"]:
            self.assertTrue(item["observation"].strip())

    def test_offline_steps_are_streamed(self):
        ir = parse_path(STM)
        store = EvidenceStore()
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": "乱码"})
        box = ToolBox(ir=ir, store=store)
        steps = []
        offline_report(box, "乱码", ir=ir, on_step=steps.append)
        self.assertTrue(steps)
        self.assertEqual(steps[0]["tool"], "check_design_consistency")


if __name__ == "__main__":
    unittest.main()
