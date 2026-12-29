"""The local preview, provider include list and saved report must describe the same round."""
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from board_agent.inspection import GROUPS
from board_agent.intake import review
from board_agent.providers import ScriptedProvider
from board_agent.session import SessionStore
from board_agent.web import sample_bundle
from tests.test_agent_loop import good_report


def upload(name, text):
    raw = text.encode() if isinstance(text, str) else text
    return {"name": name, "data": base64.b64encode(raw).decode()}


def response(eid="E0"):
    report = good_report(summary="建议先核对接收设置。")
    report["hypotheses"][0].update(location={"label": "接收端"}, evidence=[eid])
    report["checks"][0]["evidence"] = [eid]
    return {"text": json.dumps(report, ensure_ascii=False)}


class InspectionTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = SessionStore(Path(directory) / "sessions")

    def draft(self, data, **kwargs):
        return review(data, _preview=True, session_store=self.store, **kwargs)

    def submit(self, data, **kwargs):
        return review(data, session_store=self.store, **kwargs)

    def test_preview_has_no_output_or_model_io(self):
        data = dict(sample_bundle("E"), memory_only_software=True)
        with patch("board_agent.intake.build_auto_candidates") as probe:
            plan = self.draft(data)
            probe.assert_not_called()
        self.assertFalse(self.store.root.exists())
        self.assertEqual(plan["selected"], list(GROUPS))
        self.assertEqual(plan["quality"]["waves"], 1)
        self.assertEqual([r["storage"] for r in plan["rows"]].count("原件仅内存"), 3)
        result = self.submit(dict(data, preview_digest=plan["digest"], local_only=True))
        self.assertTrue(result["report"]["diagnostic"]["inspection"]["scope"]["reviewed"])
        self.assertIn("证据体检与模型范围", result["markdown"])
        self.assertEqual(len(self.store.load(result["session_id"]).state["blobs"]), 2)

    def test_cancel_repeat_and_stale_manifest(self):
        result = self.submit(dict(sample_bundle("B"), mode="offline"))
        session = self.store.load(result["session_id"])
        data = {"session_id": session.id, "description": "请再看一下"}
        before = (session.path / "session.json").read_bytes()
        draft = self.draft(data)
        self.assertEqual(draft, self.draft(data))
        self.assertEqual(before, (session.path / "session.json").read_bytes())
        self.assertIn("历史留存", {row["storage"] for row in draft["rows"]})
        spy = ScriptedProvider([])
        with self.assertRaisesRegex(ValueError, "体检后"):
            self.submit(dict(data, description="更改内容", preview_digest=draft["digest"]), provider=spy)
        self.submit(dict(data, local_only=True))
        with self.assertRaisesRegex(ValueError, "体检后"):
            self.submit(dict(data, preview_digest=draft["digest"]), provider=spy)
        self.assertEqual(len(self.store.load(session.id).rounds), 2)
        self.assertEqual(spy.calls, [])

    def test_bad_or_empty_policy_never_calls_providers(self):
        for policy in [None, "all", ["bad"], [None], {}, [[]]]:
            with self.subTest(policy=policy), self.assertRaisesRegex(ValueError, "范围"):
                self.draft({"description": "问题", "model_scope": policy})
        for policy in [[], ["wave"]]:
            spy = ScriptedProvider([response()])
            data = {"description": "本机记录", "model_scope": policy}
            result = self.submit(data, provider=spy)
            self.assertEqual(result["engine"], "offline")
            self.assertFalse(spy.calls)
            with patch("board_agent.intake.build_auto_candidates") as build:
                again = self.submit({"session_id": result["session_id"], "description": "继续"})
                build.assert_not_called()
            self.assertEqual(again["model_scope"], policy)

    def test_hidden_data_absent_through_tool_errors_and_retry(self):
        first = self.submit({"description": "SECRET_PREVIOUS", "mode": "offline",
                             "files": [upload("SECRET_FILE.c", "int SECRET_CONTENT = 0;")]})
        data = dict(sample_bundle("E"), source="measured", session_id=first["session_id"],
                    description="VISIBLE_TEXT", model_scope=["description"], memory_only_software=True,
                    measurements=[{"point": "SECRET_RAIL", "metric": "voltage", "unit": "V", "value": 2.5}])
        data.pop("sample")
        spy = ScriptedProvider([
            {"tool_calls": [{"id": "t1", "name": "parse_firmware_config",
                             "arguments": {"evidence_id": "E1", "start_line": 1, "end_line": 1}},
                            {"id": "t2", "name": "query_components", "arguments": {"designator": "U1"}}]},
            {"text": "{}"}, response()])
        plan = self.draft(data)
        result = self.submit(dict(data, preview_digest=plan["digest"]), provider=spy)
        self.assertEqual(len(spy.calls), 3)
        self.assertEqual(result["engine"], "scoped_model")
        for call in spy.calls:
            serialized = json.dumps(call["messages"], ensure_ascii=False)
            self.assertIn("VISIBLE_TEXT", serialized)
            for marker in ("SECRET_", "board.ioc", "boot.jsonl", "tx_before.csv", "STM32F103C8T6", "usart.c"):
                self.assertNotIn(marker, serialized)
        audit = result["report"]["diagnostic"]["inspection"]
        self.assertEqual(audit["scope"]["permitted_ids"], ["E0"])
        self.assertEqual(audit["second_opinion"]["checks"], ["读取接收端波特率。"])
        self.assertNotEqual(audit["second_opinion"]["summary"], result["report"]["summary"])
        self.assertIn("SECRET_FILE.c", [c["name"] for c in result["evidence"]])

    def test_history_cannot_resurface_a_private_description(self):
        first = self.submit({"description": "PRIVATE_ROUND", "model_scope": [], "mode": "offline"})
        values = {"session_id": first["session_id"], "description": "VISIBLE_SECOND", "model_scope": list(GROUPS)}
        spy = ScriptedProvider([response()])
        self.assertNotIn("PRIVATE_ROUND", json.dumps(self.draft(values)))
        self.submit(values, provider=spy)
        self.assertNotIn("PRIVATE_ROUND", json.dumps(spy.calls))
        third = self.draft(dict(values, description="第三轮"))
        self.assertEqual([r["preview"] for r in third["rows"] if r["id"] == "H"],
                         ["第 2 轮用户记录：VISIBLE_SECOND"])

    def test_software_allowed_without_leaking_cached_cross_checks(self):
        data = dict(sample_bundle("E"), description="SECRET_DESCRIPTION", model_scope=["software"])
        spy = ScriptedProvider([response("E2")])
        result = self.submit(data, provider=spy)
        self.assertEqual(result["engine"], "scoped_model")
        sent = json.dumps(spy.calls[0]["messages"], ensure_ascii=False)
        self.assertIn("board.ioc", sent)
        for marker in ["SECRET_DESCRIPTION", "tx_before", "boot.jsonl", "STM32F103C8T6", "同比例偏差"]:
            self.assertNotIn(marker, sent)
        self.assertIn("同比例偏差", result["report"]["summary"])

    def test_private_photos_and_crops(self):
        import io
        from PIL import Image
        photo = io.BytesIO()
        Image.new("RGB", (96, 96), "white").save(photo, "PNG")
        data = {"description": "上电无响应", "files": [upload("SECRET_PHOTO.png", photo.getvalue())],
                "model_scope": ["description"], "regions": {"SECRET_PHOTO.png": [0, 0, .5, .5]}}
        plan = self.draft(data)
        self.assertEqual(plan["image_count"], 2)
        self.assertEqual(sum(r["initial_image"] for r in plan["rows"]), 2)
        self.assertEqual(sum("thumbnail" in row for row in plan["rows"]), 2)
        spy = ScriptedProvider([{"text": "{}"}, response()])
        result = self.submit(dict(data, preview_digest=plan["digest"]), provider=spy)
        self.assertNotIn("thumbnail", json.dumps(result["report"]))
        self.assertNotIn("thumbnail", json.dumps(self.store.load(result["session_id"]).state))
        self.assertEqual(len(spy.calls), 2)
        for call in spy.calls:
            self.assertFalse(any(x.get("images") for x in call["messages"]))
            self.assertNotIn("SECRET_PHOTO", json.dumps(call["messages"]))

    def test_quality_does_not_upgrade_confidence(self):
        for case, finding in [("C", "setup"), ("D", "rise"), ("F2", "gap"), ("H", "no_bench")]:
            with self.subTest(case=case):
                plan = self.draft(sample_bundle(case))
                self.assertIn(finding, [i["key"] for i in plan["quality"]["issues"]])
        m = {"point": "VBUS", "metric": "voltage", "unit": "V", "value": 0.4,
             "reference": {"unit": "V", "low": 4.5, "high": 5.5}}
        data = {"files": [upload("untitled.csv", "Time,CH1\n0,1\n1,2\n2,3\n")], "measurements": [m]}
        plan = self.draft(data)
        self.assertEqual({i["key"] for i in plan["quality"]["issues"]}, {"outside", "units"})
        result = self.submit(dict(data, local_only=True, preview_digest=plan["digest"]))
        self.assertNotEqual(result["report"]["conclusion_status"], "confirmed")

    def test_new_file_and_changed_setup_require_new_preview(self):
        data = sample_bundle("B")
        plan = self.draft(data)
        for override in ({"files": [*data["files"], upload("extra.log", "abc")]},
                         {"csv_specs": {data["files"][-1]["name"]: {"task": "dc"}}},
                         {"memory_only_software": True}):
            with self.assertRaisesRegex(ValueError, "体检后"):
                self.submit(dict(data, **override, preview_digest=plan["digest"]), provider=ScriptedProvider([]))
