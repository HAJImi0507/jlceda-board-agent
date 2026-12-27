"""Pairing, disambiguation and acknowledgement of EDA selections."""
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from board_agent import eda_pair
from board_agent.session import SessionStore
from board_agent.web import resolve_locate


class SelectionTests(unittest.TestCase):
    def setUp(self):
        eda_pair.reset()
        self.addCleanup(eda_pair.reset)
        self.code = eda_pair.pair("start", {})["code"]
        self.request("send", type=3, uuid="pcbA", projectUuid="demo", boardName="A",
                     source='{"type":"DOCHEAD"}||{"docType":"PCB","uuid":"pcbA"}|\n')

    def request(self, action, **fields):
        return eda_pair.pair(action, {"code": self.code, **fields})

    def test_only_delivered_requests_can_be_confirmed_once(self):
        key = self.request("locate", documentUuid="pcbA", documentType=3, net="EN")["id"]
        self.assertEqual(self.request("locate-status", id=key)["state"], "queued")
        with self.assertRaises(ValueError):
            self.request("locate-result", id=key, ok=True)
        self.assertEqual(self.request("poll")["command"]["id"], key)
        self.assertEqual(self.request("locate-status", id=key)["state"], "delivered")
        with self.assertRaises(ValueError):
            self.request("locate-result", id=key, ok="true")
        result = self.request("locate-result", id=key, ok=True, detail="EN selected")
        self.assertEqual(result["state"], "selected")
        self.assertEqual(self.request("locate-result", id=key, ok=False), result)
        other = eda_pair.pair("start", {})["code"]
        with self.assertRaises(ValueError):
            eda_pair.pair("locate-status", {"code": other, "id": key})

    def test_unknown_page_and_mismatched_type_never_reach_plugin(self):
        for uid, kind in [("another", 3), ("pcbA", 1)]:
            with self.assertRaises(ValueError):
                self.request("locate", documentUuid=uid, documentType=kind, net="EN")
        self.assertTrue(self.request("poll")["pending"])

    def test_expired_command_is_skipped_and_plugin_error_is_visible(self):
        now = eda_pair.time.monotonic()
        first = self.request("locate", documentUuid="pcbA", documentType=3, ref="R1")
        with patch.object(eda_pair.time, "monotonic", return_value=now + 25):
            second = self.request("locate", documentUuid="pcbA", documentType=3, ref="U1")
            self.assertEqual(self.request("poll")["command"]["id"], second["id"])
            self.assertEqual(self.request("locate-status", id=first["id"])["state"], "expired")
            result = self.request("locate-result", id=second["id"], ok=False, detail="未找到 U1")
            self.assertEqual((result["state"], result["detail"]), ("failed", "未找到 U1"))

    def test_unique_board_and_current_round_required(self):
        with TemporaryDirectory() as folder:
            store = SessionStore(folder)
            session = store.create()
            session.state["design_index"] = {
                "documents": [{"uuid": uid, "board": uid, "project": "demo", "domain": "PCB",
                               "objects": {"U1": ["id" + uid]}} for uid in ("a", "b")],
                "refs": {"U1": ["a", "b"]}, "nets": {"EN": ["a"]},
                "object_docs": {"ida": ["a"], "idb": ["b"]},
            }
            session.save()
            data = {"session_id": session.state["id"], "round": 0, "ref": "U1"}
            for fields in [{}, {"documentUuid": "b", "net": "EN"}, {"documentUuid": "c"},
                           {"round": 1, "net": "EN"}, {"objectIds": ["idb"], "net": "EN"}]:
                with self.subTest(fields=fields), self.assertRaises(ValueError):
                    resolve_locate({**data, **fields}, store)
            selected = resolve_locate({**data, "net": "EN"}, store)
            self.assertEqual((selected["documentUuid"], selected["documentType"],
                              selected["objectIds"]), ("a", 3, ["ida"]))
