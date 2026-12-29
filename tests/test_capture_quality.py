"""Conservative handling of questionable captures, original and corrected readings."""
import math
import tempfile
import unittest

from board_agent.acquisition import flags
from board_agent.inspection import caution
from board_agent.intake import review
from board_agent.samples import bundle
from board_agent.session import SessionStore
from tests.test_inspection import upload


class CaptureQualityTests(unittest.TestCase):
    def setUp(self):
        self.store = SessionStore(self.enterContext(tempfile.TemporaryDirectory()))

    def run_local(self, data, preview=False):
        return review(dict(data, mode="offline"), session_store=self.store, _preview=preview)

    def test_factor_mismatch_is_a_hold_not_a_rescale(self):
        data = bundle("B")
        spec = data["csv_specs"]["tx.csv"]
        spec["setup"] = {"probe_factor": "10", "channel_factor": 1}
        draft = self.run_local(data, True)
        self.assertIn("factor", [v["key"] for v in draft["quality"]["issues"]])
        self.assertEqual(draft["quality"]["waves"], 0)
        blocked = self.run_local(dict(data, preview_digest=draft["digest"]))
        self.assertFalse(blocked["report"]["diagnostic"]["signals"])
        spec["setup"]["channel_factor"] = 10
        corrected = self.run_local({"description":"更正仪器设置","session_id":blocked["session_id"],
                                    "csv_specs":data["csv_specs"]})
        self.assertEqual(corrected["evidence"][2]["sha256"],blocked["evidence"][2]["sha256"])
        self.assertEqual(corrected["report"]["diagnostic"]["signals"][0]["readings"][0]["value"], "9615")
        for bad in (0, -1, True, "bad", 1e9):
            spec["setup"]["probe_factor"] = bad
            with self.assertRaisesRegex(ValueError,"仪器条件"):
                self.run_local(data, True)

    def test_flat_stops_are_advisory_and_never_diagnose_logic_as_clipping(self):
        def evaluate(ys):
            raw = "time_us,out_mV\n" + "".join(f"{i},{y:.5f}\n" for i,y in enumerate(ys))
            data = {"files":[upload("v.csv",raw)],"csv_specs":{"v.csv":{"task":"ripple"}}}
            p = self.run_local(data,True)
            q = self.run_local(data)["report"]["diagnostic"]["inspection"]["quality"]
            self.assertEqual(q,p["quality"])
            return {i["key"] for i in q["issues"]}
        wave = [50*math.sin(i*math.pi/24) for i in range(240)]
        self.assertIn("plateau",evaluate([min(31,v) for v in wave]))
        self.assertNotIn("plateau",evaluate(wave))
        self.assertNotIn("plateau",evaluate([3.3 if i % 50 < 25 else 0 for i in range(240)]))
        h = {"status":"hypothesis","confidence":"high","evidence":["E1"],"counter_evidence":"待核对"}
        other = dict(h,evidence=["E2"])
        caution({"hypotheses":[h,other]},{"issues":[{"id":"E1","key":"plateau","text":"可能削顶。"}]})
        self.assertEqual([h["confidence"],other["confidence"]],["medium","high"])
        self.assertIn("可能削顶",h["counter_evidence"])

    def test_sample_interval_and_rate(self):
        raw = "time_ms,V_V\n" + "".join(f"{i},3.3\n" for i in list(range(10))+list(range(40,53)))
        p = self.run_local({"files":[upload("rail.csv",raw)],"csv_specs":{
            "rail.csv":{"task":"dc","setup":{"sample_rate_Hz":20000}}}},True)
        self.assertEqual({i["key"] for i in p["quality"]["issues"]},{"uneven","rate"})
        warnings = flags({"task":"uart","baud":5000,"sample_interval_s":1e-4},{},{})
        self.assertIn("sparse_bits",[w[0] for w in warnings])

    def test_conflicting_readings_supersede_together(self):
        ms = [{"point":"JP1","metric":"continuity","value":v,"condition":"断电"} for v in ["导通","开路"]]
        draft = self.run_local({"measurements":ms},True)
        self.assertEqual(draft["quality"]["review"],2)
        first = self.run_local({"measurements":ms})
        self.assertFalse(first["report"]["hypotheses"])
        self.assertTrue(all(e["stale"] for e in first["evidence"][1:]))
        second = self.run_local({"measurements":ms[1:],"session_id":first["session_id"]})
        self.assertEqual([bool(e.get("stale")) for e in second["evidence"][1:]],[True,True,False])
        self.assertEqual(second["report"]["conclusion_status"],"confirmed")
        ms[0]["condition"] = "跳线已闭合"
        self.assertEqual(self.run_local({"measurements":ms},True)["quality"]["measurements"],2)

    def test_millivolts_are_normalized_before_checking_for_conflict(self):
        m = {"metric":"voltage","point":"OUT","value":3.3,"unit":"V"}
        other = dict(m,unit="mV",value=3300)
        self.assertEqual(self.run_local({"measurements":[m,other]},True)["quality"]["measurements"],2)
        other["value"] = 330
        self.assertEqual(self.run_local({"measurements":[m,other]},True)["quality"]["measurements"],0)

    def test_reset_sync_must_reference_the_actual_log(self):
        data = bundle("F1")
        spec = next(iter(data["csv_specs"].values()))
        def findings():
            return [x for x in self.run_local(data,True)["quality"]["issues"] if x["key"]=="sync"]
        self.assertEqual(findings(),[])
        spec["sync"]["log_sha256"] = "f"*64
        self.assertEqual(findings()[0]["level"],"review")
        del spec["sync"]
        self.assertEqual(findings()[0]["level"],"note")

    def test_bad_axis_fails_without_persisting_the_draft(self):
        with self.assertRaisesRegex(ValueError,"递增"):
            self.run_local({"files":[upload("time.csv","time_s,OUT_V\n0,0\n0,1\n")]},True)
        self.assertEqual(list(self.store.root.iterdir()),[])
