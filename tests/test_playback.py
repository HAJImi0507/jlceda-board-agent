"""Offline blind runs, held-out reference checks and read-only playback."""
import base64
import copy
import hashlib
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from board_agent import asbuilt, blind, playback
from board_agent.intake import review
from board_agent.samples import bundle
from board_agent.session import SessionStore


class BlindTests(unittest.TestCase):
    def test_seeded_suite_is_reproducible_and_isolated(self):
        received = []
        def observe(data, **kwargs):
            received.append(copy.deepcopy(data))
            return review(data, **kwargs)
        with patch.object(blind, "review", side_effect=observe), \
             patch("board_agent.intake.build_auto_candidates", side_effect=AssertionError):
            result = blind.run(782)
        self.assertEqual(result, playback.request({"action": "run", "seed": 782, "mode": "auto"}))
        self.assertEqual(result["stats"], {"total": 16, "passed": 16, "rounds": 26, "passed_rounds": 26,
                         "first_pass": 16, "supplements": 10, "controls": 6, "passed_controls": 6,
                         "premature": 0, "guarded_rounds": 22})
        self.assertEqual(len(received), 26)
        self.assertEqual(sum(not p["session_id"] for p in received), 16)
        for payload in received:
            self.assertEqual(payload["mode"], "offline")
            self.assertEqual(payload["source"], "synthetic")
            self.assertFalse({"sample", "title", "case", "reference", "expected", "id"} & payload.keys())
            self.assertNotRegex(payload["description"], "案例|答案|正确|故障类型")
            for file in payload["files"]:
                self.assertNotRegex(file["name"].lower(), "brownout|wdt|before|after|case.json")
                if file["name"].endswith((".c", ".ioc")):
                    raw = base64.b64decode(file["data"])
                    self.assertNotIn(b"BUG:", raw.upper())
                    self.assertNotIn(b"synthetic", raw.lower())

    def test_mutating_an_outcome_really_fails_the_scorer(self):
        cases, settings = blind._fixtures(random.Random(12))
        ref = blind._references(settings)["serial"][1][0]
        with tempfile.TemporaryDirectory() as folder:
            result = review(cases["serial"][0], session_store=SessionStore(folder))
        self.assertTrue(blind._score(result, ref)["passed"])
        report = result["report"]
        report["conclusion_status"] = "confirmed"
        report["hypotheses"][0]["evidence"] = ["E999"]
        report["diagnostic"]["signals"][0]["readings"][0]["value"] = 123
        finding = blind._score(result, ref)
        self.assertFalse(finding["passed"])
        self.assertTrue(finding["premature"])
        self.assertEqual(len(finding["failures"]), 3)

    def test_suite_rejects_ambiguous_seeds_and_unknown_actions(self):
        for seed in [True, -1, 2**31, "4", 10.2, {}]:
            with self.assertRaises(ValueError):
                blind.run(seed)
        with self.assertRaises(ValueError):
            playback.request({"action": "update"})


class PlaybackTests(unittest.TestCase):
    def setUp(self):
        self.store = SessionStore(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def submit(self, data):
        return review({**data, "mode": "offline"}, session_store=self.store)

    def state(self):
        return {f: hashlib.sha256(f.read_bytes()).hexdigest()
                for f in self.store.root.rglob("*") if f.is_file()}

    def test_old_round_does_not_inherit_a_later_verdict_or_prompt(self):
        sid = ""
        for stage in range(1,4):
            sid = self.submit(dict(bundle("B", stage), session_id=sid))["session_id"]
        before = self.state()
        history = playback.request({"action": "history", "session_id": sid}, self.store)
        self.assertEqual(len(history["rounds"]),3)
        for i in (3, 1, 2):
            res = playback.request({"action": "repeat", "session_id": sid, "round": i}, self.store)
            self.assertFalse(res["differences"])
            self.assertEqual(res["current"]["status"], "confirmed" if i == 3 else "hypothesis")
            self.assertEqual(res["readings"], i-1)
        self.assertEqual(self.state(), before)

    def test_file_replacement_and_changed_blob(self):
        def file(volts):
            data = f"time_ms,rail_V\n0,{volts}\n1,{volts}\n2,{volts}\n"
            return {"name":"capture.csv", "data":base64.b64encode(data.encode()).decode()}
        first = self.submit({"files":[file(3.3)], "description":"采集一"})
        sid = first["session_id"]
        self.submit({"session_id":sid,"files":[file(1.8)], "description":"采集二"})
        sess = self.store.load(sid)
        self.assertIn("3.300",playback.repeat(sess,1)["current"]["summary"])
        self.assertIn("1.800",playback.repeat(sess,2)["current"]["summary"])
        old = first["evidence"][1]["sha256"]
        sess.blob_path(old).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError,"已改变"):
            playback.repeat(sess,1)
        self.assertFalse(playback.repeat(sess,2)["differences"])

    def test_missing_memory_only_inputs_cannot_be_backfilled(self):
        req = dict(bundle("E"),memory_only_software=True,provider_config={"key":"not-retained"})
        before = self.submit(req)
        session = self.store.load(before["session_id"])
        self.assertNotIn("not-retained",json.dumps(session.state))
        self.assertNotIn("data",session.rounds[0]["replay"]["files"][0])
        self.assertIn("内存",playback.history(session)["rounds"][0]["reason"])
        with self.assertRaisesRegex(ValueError,"内存"):
            playback.repeat(session,1)

    def test_legacy_round_requires_enough_evidence(self):
        sess = self.store.load(self.submit(bundle("C"))["session_id"])
        r = sess.rounds[0]
        r.pop("replay")
        self.assertTrue(playback.repeat(sess,1)["legacy"])
        self.assertFalse(playback.repeat(sess,1)["differences"])
        r.pop("csv_specs")
        self.assertIn("旧版",playback.history(sess)["rounds"][0]["reason"])
        with self.assertRaisesRegex(ValueError,"旧版"):
            playback.repeat(sess,1)

    def test_replay_uses_original_specimen_epoch(self):
        board = asbuilt.change(self.store,{"action":"create","name":"unit 12","source":"measured"})
        first = self.submit({"description":"检查读数","physical_id":board["id"],
                             "physical_version":board["version"], "measurements":[
                             {"metric":"continuity","value":"开路","point":"JP1","condition":"断电"}]})
        board = asbuilt.change(self.store,{"action":"add","id":board["id"],"version":board["version"],
                       "target":"JP1","kind":"replace","before":"旧件","after":"新件","state":"applied"})
        result = self.submit({"description":"查看变化","session_id":first["session_id"],
                              "physical_version":board["version"]})
        session = self.store.load(result["session_id"])
        before = self.state()
        for i in [1,2]:
            self.assertFalse(playback.repeat(session,i)["differences"])
        self.assertNotEqual(playback.repeat(session,1)["current"]["status"],
                            playback.repeat(session,2)["current"]["status"])
        self.assertEqual(before,self.state())

    def test_missing_round_and_external_paths_fail_closed(self):
        sess = self.store.load(self.submit(bundle("F2"))["session_id"])
        for index in [True, 2, 0, -1, "1"]:
            with self.assertRaises(ValueError):
                playback.repeat(sess,index)
        item = sess.rounds[0]["replay"]["files"][0]
        sess.state["blobs"][item["sha256"]] = "../unrelated.txt"
        with self.assertRaisesRegex(ValueError,"原件"):
            playback.repeat(sess,1)
