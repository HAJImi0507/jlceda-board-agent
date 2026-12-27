"""Public API regressions for changes of measurement scope between rounds."""
import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from board_agent.intake import review, uploads
from board_agent.samples import bundle
from board_agent.session import SessionStore


def file(name, contents):
    return {"name": name, "data": base64.b64encode(contents.encode()).decode()}


class RoundBindingTests(unittest.TestCase):
    def setUp(self):
        self.sessions = SessionStore(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def desk(self, sid=None, **data):
        return review({"description": "补测", "mode": "offline", "session_id": sid, **data},
                      session_store=self.sessions)

    def test_changed_window_is_used_and_exported(self):
        raw = "time_ms,VOUT_V\n" + "".join(f"{i},{5 if i < 5 else .1}\n" for i in range(11))
        a = self.desk(files=[file("step.csv", raw)], csv_specs={"step.csv": {"window": [0, 4]}})
        b = self.desk(a["session_id"], csv_specs={"step.csv": {"window": [5, 10]}})
        self.assertIn("5 ～ 10 ms", b["markdown"])
        for result, value, count in [(a, "5.000", 5), (b, "0.100", 6)]:
            wave = result["report"]["diagnostic"]["signals"][0]
            self.assertEqual(wave["samples"], count)
            self.assertEqual(wave["readings"][0]["value"], value)
        self.assertEqual(b["report"]["diagnostic"]["changes"]["settings_changed"], ["step.csv"])

    def test_bad_window_never_commits_a_round(self):
        first = self.desk(**bundle("B"))
        sid = first["session_id"]
        for window in (True, [True, 10], [1], [1, 1], [10, 0], [None, 0], [0, float("inf")]):
            with self.assertRaisesRegex(ValueError, "时间窗"):
                self.desk(sid, csv_specs={"tx.csv": {"window": window}})
        self.assertEqual(len(self.sessions.load(sid).rounds), 1)

    def test_retest_follows_channel_and_window_as_well_as_file_hash(self):
        raw = "time_us,USART1_TX_logic,USART2_TX_logic\n" + "".join(
            f"{i * 104},{v},{v}\n" for i, v in enumerate([1, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 1, 1]))
        digest = hashlib.sha256(raw.encode()).hexdigest()
        m = {**bundle("B", 3)["measurements"][0], "capture_sha256": digest}
        spec = {"channel": "USART1_TX_logic", "task": "uart"}
        first = self.desk(files=[file("uart.csv", raw)], measurements=[m], csv_specs={digest: spec})
        self.assertEqual(first["report"]["conclusion_status"], "confirmed")
        sid = first["session_id"]
        for change in ({"channel": "USART2_TX_logic"}, {"window": [1, 1352]}, {"point": "other"}):
            result = self.desk(sid, csv_specs={digest: {**spec, **change}})
            self.assertEqual(result["report"]["conclusion_status"], "hypothesis")
            self.assertTrue(any(c.get("stale") for c in result["evidence"]))
            self.assertIn("通道", result["measurements"][0]["stale_reason"])
        self.assertEqual(self.desk(sid, csv_specs={digest: spec})["report"]["conclusion_status"], "confirmed")

    def test_a_different_board_does_not_reuse_low_resistance(self):
        first = self.desk(**{**bundle("A"), "measurements": [
            {"metric": "resistance", "point": "VIN", "value": 1.3, "unit": "Ω"}]})
        other = next(o["value"] for o in first["board_options"] if o["value"] != first["target_board"])
        second = self.desk(first["session_id"], target_board=other)
        self.assertIn("目标板", second["measurements"][0]["stale_reason"])
        self.assertEqual(second["report"]["conclusion_status"], "hypothesis")
        self.assertTrue(any(c.get("stale") for c in second["evidence"]))

    def test_repeated_reading_at_same_condition_supersedes_old_fault(self):
        reading = {"metric": "voltage", "point": "VOUT", "unit": "V", "condition": "恒定负载"}
        first = self.desk(measurements=[{**reading, "value": .03}])
        self.assertTrue(first["report"]["diagnostic"]["observation_only"])
        second = self.desk(first["session_id"], measurements=[{**reading, "value": 3.3}])
        self.assertEqual(second["report"]["conclusion_status"], "hypothesis")
        self.assertIn("替代", second["measurements"][0]["stale_reason"])

    def test_unrelated_addition_preserves_retest_but_replacement_cannot(self):
        first = self.desk(**bundle("D"))
        sid = first["session_id"]
        self.desk(sid, **bundle("D", 2))
        valid = self.desk(sid, **bundle("D", 3))
        self.assertTrue(valid["report"]["diagnostic"]["controlled_retest"])
        added = self.desk(sid, files=[file("note.txt", "检验工单")])
        self.assertTrue(added["report"]["diagnostic"]["controlled_retest"])
        source = next(f for f in bundle("D", 2)["files"] if f["name"] == "sensor.c")
        replacement = base64.b64decode(source["data"]).decode() + "\n// changed build\n"
        changed = self.desk(sid, files=[file("sensor.c", replacement)])
        self.assertFalse(changed["report"]["diagnostic"]["controlled_retest"])
        self.assertIn("固件", changed["measurements"][0]["stale_reason"])
        self.assertEqual(sum(e["name"] == "sensor.c" for e in changed["evidence"]), 1)
        self.assertIn("替换", json.dumps(changed["warnings"], ensure_ascii=False))

    def test_replacement_does_not_inherit_units_or_duplicate_storage(self):
        one = file("raw.csv", "time,signal\n0,1\n1,2\n")
        second = file("raw.csv", "time,signal\n0,4\n1,5\n")
        first = self.desk(files=[one], csv_specs={"raw.csv": {"time_unit": "ms", "unit": "V"}})
        sid = first["session_id"]
        self.desk(sid, files=[one])
        self.assertFalse(self.sessions.load(sid).rounds[1]["attachments"])
        final = self.desk(sid, files=[second])
        self.assertEqual(final["report"]["diagnostic"]["signals"], [])
        self.assertTrue(any("单位" in w for w in final["warnings"]))
        with self.assertRaisesRegex(ValueError, "同名附件"):
            uploads([one, second])
