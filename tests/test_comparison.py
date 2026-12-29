"""Comparison must reproduce stored evidence without altering its interpretation."""
import base64
import tempfile
import unittest

from board_agent.comparison import MAX_POINTS, packet, request
from board_agent.intake import review
from board_agent.session import SessionStore
from board_agent.web import sample_bundle


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.store = SessionStore(self.enterContext(tempfile.TemporaryDirectory()))

    def case(self, case, stage=1):
        data = sample_bundle(case, stage)
        f = next(f for f in data["files"] if f["name"].endswith(".csv"))
        return request(self.store, {"file": f, "spec": data["csv_specs"].get(f["name"], {})})

    def test_units_normalized(self):
        a = packet(b"time_us,RAIL_mV\n0,0\n1,10\n2,20\n3,30", "a.csv", {"task": "ripple"})
        b = packet(b"time_ns,RAIL_V\n0,0\n1000,0.01\n2000,0.02\n3000,0.03", "b.csv", {"task": "ripple"})
        for x in [a, b]:
            self.assertAlmostEqual(x["last"], 3e-6)
            self.assertEqual(x["tracks"][0]["unit"], "V")
            self.assertAlmostEqual(x["tracks"][0]["pp"], .03)
        self.assertFalse(list(self.store.root.iterdir()))

    def test_preserve_extrema_and_time_order(self):
        n = 3 * MAX_POINTS
        values = (f"{i},{10 if i == 19990 else -6 if i == 19991 else 0}" for i in range(n))
        data = ("time_us,RAIL_V\n" + "\n".join(values)).encode()
        wave = packet(data, "pulse.csv", {"task": "ripple"})
        track = wave["tracks"][0]
        points = track["points"]
        self.assertLessEqual(len(points), MAX_POINTS)
        self.assertEqual([v for _, v in points if v], [10, -6])
        self.assertEqual(points[0][0], 0)
        self.assertAlmostEqual(points[-1][0], (n-1)*1e-6)
        self.assertTrue(all(a[0] < b[0] for a, b in zip(points, points[1:])))
        self.assertEqual(track["pp"], 16)
        self.assertIn("短时偏离", {e["label"] for e in wave["events"]})

    def test_retained_round_and_integrity(self):
        data = sample_bundle("C", 1)
        out = review(dict(data, mode="offline"), session_store=self.store)
        session = self.store.load(out["session_id"])
        card = next(e for e in out["evidence"] if e["kind"] == "csv")
        digest = card["sha256"]
        arg = dict(session_id=session.id, round=1, sha256=digest)
        before = (session.path / "session.json").read_bytes()
        w = request(self.store, arg)
        self.assertEqual(w["origin"]["evidence_id"], card["id"])
        self.assertEqual(w["origin"]["source"], "synthetic")
        self.assertEqual(w["sha256"], digest)
        self.assertAlmostEqual(w["tracks"][0]["pp"], .02)
        self.assertEqual((session.path / "session.json").read_bytes(), before)
        with self.assertRaises(ValueError):
            request(self.store, dict(arg, round=2))
        session.blob_path(digest).write_bytes(b"not original")
        with self.assertRaisesRegex(ValueError, "不一致"):
            request(self.store, arg)

    def test_selected_window_and_limits(self):
        data = b"time_ms,RAIL_V\n0,1\n1,2\n2,3\n3,4\n4,8"
        w = packet(data, "range.csv", dict(task="ripple", window=[1, 3]))
        self.assertEqual(w["samples"], 3)
        self.assertEqual(w["tracks"][0]["max"], 4)
        self.assertEqual(w["first"], .001)
        self.assertEqual(w["last"], .003)
        with self.assertRaises(ValueError):
            packet(data, "range.csv", dict(unit="mV"))
        with self.assertRaises(ValueError):
            packet(b"time,rail\n0,1\n1,2", "range.csv", {})
        with self.assertRaises(ValueError):
            packet(b"time_ms,rail_V\n0,1\n1,2\n1,3", "bad.csv", {})

    def test_i2c_decode_annotation(self):
        for stage, expected in [(1, "0x28 NACK"), (3, "0x50 ACK")]:
            wave = self.case("D", stage)
            self.assertEqual(len(wave["tracks"]), 2)
            self.assertEqual(wave["events"][0]["label"], expected)
            self.assertTrue(wave["first"] < wave["events"][0]["start"] <
                            wave["events"][0]["end"] < wave["last"])
            self.assertTrue(wave["warnings"])

    def test_reset_and_serial(self):
        a = self.case("F2")
        self.assertEqual(len(a["events"]), 3)
        self.assertEqual(a["events"][0]["start"], 1.0)
        self.assertTrue(self.case("F2", 2)["warnings"])
        self.assertFalse(self.case("F2", 3)["events"])
        self.assertEqual(self.case("B")["tracks"][0]["unit"], "logic")
        self.assertIn("0x55", self.case("B")["events"][0]["label"])
        self.assertTrue(self.case("G")["events"][0]["warn"])
        self.assertFalse(list(self.store.root.iterdir()))

    def test_draft_filter(self):
        arg = {"file": {"name": "log.txt", "data": base64.b64encode(b"time,rail\n0,1").decode()}}
        with self.assertRaises(ValueError):
            request(self.store, arg)
