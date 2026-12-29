"""Controlled repair ledger and measurement binding regressions."""
import base64
import tempfile
import unittest

from board_agent import asbuilt
from board_agent.agent import build_briefing
from board_agent.intake import review, validate_measurements
from board_agent.session import SessionStore
from board_agent.tools import ToolBox


class FieldTests(unittest.TestCase):
    def setUp(self):
        self.store = SessionStore(self.enterContext(tempfile.TemporaryDirectory()))
        self.board = asbuilt.change(self.store, dict(action="create", name="S01", source="measured"))
        self.reading = dict(point="TP1", metric="voltage", value=0.8, unit="V")
        self.repair = dict(kind="replace", target="R10", before="100k", after="10k")

    def change(self, action, **fields):
        self.board = asbuilt.change(self.store, dict(action=action, id=self.board["id"],
                                                      version=self.board["version"], **fields))
        return self.board["entries"][-1]

    def review(self, **fields):
        return review(dict(mode="offline", description="上电异常", physical_id=self.board["id"],
                           physical_version=self.board["version"], **fields), session_store=self.store)

    def test_reference_checked_by_server(self):
        m = dict(self.reading, check_id="measure_en", check_answer="no", check_round=1)
        bounds = dict(low=2, high=3.3, unit="V", within=True)
        item = validate_measurements([dict(m, reference=bounds)], round_index=2)[0]
        self.assertFalse(item["reference"]["within"])
        self.assertEqual(item["check_answer"], "no")
        for bad in [dict(low=4), dict(unit="mV"), dict(high=True), dict(low=float("nan")), dict(low=None)]:
            with self.assertRaises(ValueError):
                validate_measurements([dict(m, reference={**bounds, **bad})])

    def test_repair_retest_and_undo(self):
        a = self.review(measurements=[self.reading])
        sid = a["session_id"]
        entry = self.change("add", **self.repair)
        b = self.review(session_id=sid)
        self.assertNotIn("stale_reason", b["measurements"][0])
        self.assertFalse(b["report"]["diagnostic"]["as_built"]["active"])
        self.change("transition", entry=entry["id"], state="applied")
        proof = dict(entry=entry["id"], session_id=sid, measurement_id="M1", state="verified")
        with self.assertRaises(ValueError):
            self.change("transition", **proof)
        c = self.review(session_id=sid, measurements=[dict(self.reading, value=3.2)])
        self.assertIn("实物板", c["measurements"][0]["stale_reason"])
        self.assertIn("100k", c["markdown"])
        step = c["report"]["checks"][-1]
        self.assertTrue(step["id"].startswith("physical_"))
        self.assertEqual(step["point"], "R10")
        src = next(i for i in c["evidence"] if i["id"] in step["evidence"])
        self.assertEqual(src["kind"], "text")
        self.assertFalse(src["verified"])
        self.assertEqual(c["report"]["diagnostic"]["as_built"]["active"][0]["after"], "10k")
        self.assertNotEqual(c["report"]["conclusion_status"], "confirmed")
        proof["measurement_id"] = "M2"
        verified = self.change("transition", **proof)
        self.assertEqual(verified["proof"]["round"], 3)
        d = self.review(session_id=sid)
        self.assertNotIn("stale_reason", d["measurements"][1])
        self.change("transition", entry=entry["id"], state="undone")
        e = self.review(session_id=sid)
        self.assertTrue(e["measurements"][1]["stale_reason"])
        self.assertFalse(e["report"]["diagnostic"]["as_built"]["active"])
        self.assertEqual(len(self.board["entries"][0]["events"]), 4)
        self.assertIn("100k", self.store.load(sid).rounds[2]["markdown"])

    def test_no_cross_specimen_or_fake_proof(self):
        first = self.review(measurements=[self.reading])
        self.board = asbuilt.change(self.store, dict(action="create", name="S02", source="measured"))
        with self.assertRaises(ValueError):
            self.review(session_id=first["session_id"])
        with self.assertRaises(ValueError):
            self.review(source="synthetic")
        entry = self.change("add", **self.repair, state="applied")
        with self.assertRaises(ValueError):
            self.change("transition", entry=entry["id"], session_id=first["session_id"],
                        measurement_id="M1", state="verified")

    def test_prior_wave_is_historical(self):
        raw = b"time_us,EN_V\n0,0\n1,1\n2,0\n3,3\n"
        a = self.review(files=[dict(name="test.csv", data=base64.b64encode(raw).decode())])
        self.change("add", **self.repair, state="applied")
        b = self.review(session_id=a["session_id"])
        self.assertEqual(len(b["historical_shas"]), 1)
        self.assertNotIn("csv", [e["kind"] for e in b["evidence"]])
        self.assertIn("csv", [e["kind"] for e in a["evidence"]])

    def test_closed_and_stale_entries(self):
        stale = self.board["version"]
        entry = self.change("add", **self.repair, state="applied")
        with self.assertRaises(ValueError):
            self.change("add", **self.repair, state="applied")
        with self.assertRaises(ValueError):
            asbuilt.change(self.store, dict(action="transition", id=self.board["id"], version=stale,
                                            entry=entry["id"], state="undone"))
        with self.assertRaises(ValueError):
            asbuilt.change(self.store, dict(action="create", source="measured", name="s01"))

    def test_ledger_only_sends_active_delta(self):
        self.change("add", **self.repair, state="applied", note="PRIVATE_NOTE")
        self.change("add", **dict(self.repair, target="D3", after="NOT_IMPLEMENTED"))
        box = ToolBox()
        box.as_built = asbuilt.context(asbuilt.snapshot(self.board, None))
        msg = build_briefing("", box.store, None, [], toolbox=box.for_model())["text"]
        self.assertIn("100k", msg)
        for s in ["PRIVATE_NOTE", "NOT_IMPLEMENTED", self.board["id"], "S01"]:
            self.assertNotIn(s, msg)

    def test_project_guard_and_component_override(self):
        from board_agent.intake import prepare, uploads
        from board_agent.web import sample_bundle
        a, b = sample_bundle("A", 1), sample_bundle("B", 1)
        self.board = asbuilt.change(self.store, dict(action="create", name="Example A #01", source="synthetic"))
        self.change("add", **self.repair, state="applied")
        result = self.review(source="synthetic", files=a["files"], target_board=a["target_board"])
        view = result["report"]["diagnostic"]["as_built"]
        self.assertIn("30K", view["active"][0]["design"])
        _, _, _, evidence, ir = prepare("", uploads(a["files"]), target_board=a["target_board"])
        box = ToolBox(ir=ir, store=evidence)
        box.as_built = asbuilt.context(view)
        comp = box.for_model().query_components(designator="R10")
        self.assertTrue(comp["matches"])
        self.assertEqual(comp["matches"][0]["physical_override"]["after"], "10k")
        self.assertTrue(all(c.value == "30K" for c in ir.find("R10")))
        net = box.for_model().trace_net_topology("AGND")
        self.assertEqual(net["physical_overrides"][0]["target"], "R10")
        with self.assertRaisesRegex(ValueError, "不符"):
            self.review(source="synthetic", files=b["files"], target_board=b["target_board"])
        with self.assertRaisesRegex(ValueError, "唯一目标板"):
            self.review(source="synthetic", files=a["files"])

    def test_damaged_ledger_does_not_overwrite_or_block_unbound_review(self):
        ledger = self.store.root / "physical_boards.json"
        ledger.write_bytes(b"{broken")
        with self.assertRaisesRegex(ValueError, "原文件已保留"):
            self.change("add", **self.repair)
        review(dict(mode="offline", description="无输出"), session_store=self.store)
        self.assertEqual(ledger.read_bytes(), b"{broken")

    def test_reference_unit_and_negative_ranges(self):
        for metric, unit in [("voltage", "mV"), ("current", "mA"), ("resistance", "kΩ")]:
            raw = dict(self.reading, metric=metric, value=12, unit=unit,
                       reference=dict(low=10, high=12, unit=unit))
            record = validate_measurements([raw])[0]
            self.assertTrue(record["reference"]["within"])
            self.assertIn("范围内", record["label"])
            raw["reference"]["low"] = -1
            if metric != "voltage":
                with self.assertRaises(ValueError):
                    validate_measurements([raw])
            else:
                self.assertTrue(validate_measurements([raw])[0]["reference"]["within"])
