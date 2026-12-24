import copy
import json
import tempfile
import unittest
from pathlib import Path

from board_agent.__main__ import diagnose, load
from board_agent.diagnose import assess
from board_agent.evidence import capture, project_evidence


ROOT = Path(__file__).resolve().parent.parent / "examples"


def run(case, *extra):
    folder = ROOT / case
    return diagnose(folder/"case.json", [folder/(f+".json") for f in extra], True)


class DiagnosticsTests(unittest.TestCase):
    def test_enable_missing_then_supplied(self):
        self.assertEqual(run("A")["next"]["id"], "measure_en")
        report = run("A","followup")
        self.assertEqual(report["evidence"]["pcb"]["points"]["en"]["pad"], "R7-1")
        self.assertEqual(report["next"]["id"], "compare_en")

    def test_uart_evidence_changes_decision(self):
        first = run("B")
        self.assertAlmostEqual(first["evidence"]["tx"]["baud"], 9600, delta=50)
        self.assertEqual(first["next"]["id"], "read_receiver")
        self.assertEqual(run("B","followup")["next"]["id"], "match_receiver")
        self.assertEqual(run("B","followup","retest")["next"]["id"], "complete")

    def test_bad_reception_is_not_recovery(self):
        folder = ROOT/"B"
        notes = {"receiver_baud":115200, "retest":{"receiver_baud":9600,"format":"8N1",
                                                  "only_receiver_changed":True,"rx_hex":"FE 55 55"}}
        _, checks = assess(load(folder/"case.json"), {"tx":run("B")["evidence"]["tx"]}, notes)
        self.assertEqual(checks[0]["id"], "match_receiver")

    def test_ripple_requires_matching_conditions(self):
        self.assertEqual(run("C")["next"]["id"], "align_setup")
        report = run("C","followup")
        self.assertAlmostEqual(report["evidence"]["suspect"]["vpp_mV"], 80)
        self.assertAlmostEqual(report["evidence"]["baseline"]["vpp_mV"], 20)
        notes = copy.deepcopy(report["evidence"]["setups"]["value"])
        notes["suspect"]["probe"] = "长地线"
        facts, checks = assess({"kind":"ripple"},report["evidence"],{"setups":notes})
        self.assertEqual(checks[0]["id"], "align_setup")
        self.assertEqual(len(facts), 2)

    def test_unknown_pad_and_unit_are_rejected(self):
        folder = ROOT/"B"
        case = load(folder/"case.json")
        case["points"]["tx"] = ["H4","999"]
        with self.assertRaisesRegex(ValueError, "H4-999"):
            project_evidence(folder,case)
        with self.assertRaises(KeyError):
            capture(folder, {**case["captures"]["tx"], "time_unit":"unknown"})

    def test_refuse_another_cases_supplement(self):
        with self.assertRaisesRegex(ValueError, "来源不符"):
            diagnose(ROOT/"A/case.json", [ROOT/"C/followup.json"], True)

    def test_missing_csv_requests_new_capture(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "case.json"
            case = load(ROOT/"B/case.json")
            case["project"] = str((ROOT/"B"/case["project"]).resolve())
            path.write_text(json.dumps(case), encoding="utf-8")
            result = diagnose(path, [], True)
            self.assertTrue(result["issues"])
            self.assertEqual(result["next"]["id"], "capture_tx")
            self.assertNotIn("tx", result["evidence"])

    def test_no_dangling_evidence_references(self):
        for name in ("A","B","C"):
            for supplements in ((), ("followup",)):
                report = run(name, *supplements)
                for entry in [*report["findings"], report["next"]]:
                    self.assertTrue(set(entry["evidence"]).issubset(report["evidence"]))
