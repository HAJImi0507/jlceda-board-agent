"""Project organization is local metadata, separate from each review's evidence."""
import json
import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from board_agent.session import SessionStore
from board_agent.web import Handler
from board_agent.workspace import Workspace


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.store = SessionStore(root)
        self.desk = Workspace(self.store)

    def project(self, name="传感器板"):
        return self.desk.change({"action": "create", "name": name})["project_id"]

    def session(self, **fields):
        review = self.store.create()
        review.state.update(fields)
        step = review.new_round("不应在索引中出现的输入")
        step["report"] = {"summary": "总线无应答", "diagnostic": {"title": "地址 NACK"}}
        review.save()
        return review

    def test_change_metadata_and_dissolve_preserve_original_evidence(self):
        review = self.session()
        evidence = review.path / "input.csv"
        evidence.write_bytes(b"t,volts\n1,3.3")
        report = review.path / "session.json"
        original = report.read_bytes()
        key = self.project("  电源   Rev A  ")
        self.assertEqual(self.desk.view()["projects"][0]["name"], "电源 Rev A")
        change = {"action": "organize", "session_id": review.id}
        self.desk.change(dict(change, project_id=key, title="上电波形", pinned=True))
        self.desk.change({"action": "rename", "project_id": key, "name": "电源 Rev B"})
        self.assertEqual(self.desk.view()["projects"], [{"id": key, "name": "电源 Rev B"}])
        second = self.project()
        self.desk.change(dict(change, project_id=second))
        self.assertEqual(self.desk.view()["sessions"][0]["project_id"], second)
        self.desk.change({"action": "dissolve", "project_id": second})
        row = Workspace(self.store).view()["sessions"][0]
        self.assertEqual((row["title"], row["pinned"], row["project_id"]), ("上电波形", True, ""))
        self.desk.change(dict(change, title=" ", pinned=False))
        self.assertFalse(self.desk.view()["sessions"][0]["pinned"])
        self.assertEqual(report.read_bytes(), original)
        self.assertEqual(evidence.read_bytes(), b"t,volts\n1,3.3")

    def test_index_is_not_created_by_reading_history(self):
        self.session(eda_meta={"file.bin": {"projectUuid": "ref-01", "projectName": "/主板", "boardName": "B1"}})
        data = self.desk.view()
        row = data["sessions"][0]
        self.assertEqual((row["project_name"], row["project_ref"]), ("主板", "ref-01"))
        self.assertNotIn("不应在索引中出现", str(data))
        self.assertNotIn("file.bin", str(data))
        self.assertNotIn("project_ref", self.store.list_sessions()[0])
        self.assertFalse(self.desk.path.exists())

    def test_first_title_is_stable_and_summary_follows_latest_round(self):
        review = self.session()
        review.new_round("补充波形")["report"] = {"summary": "已应答"}
        review.save()
        row = self.desk.view()["sessions"][0]
        self.assertEqual((row["initial_title"], row["summary"], row["rounds"]), ("地址 NACK", "已应答", 2))

    def test_history_complete_and_finished_only(self):
        self.store.create()
        for i in range(22):
            self.session(source="synthetic", sample={"id": "D", "title": "案例 " + str(i)})
        self.assertEqual(len(self.store.list_sessions()), 20)
        all_rows = self.desk.view()["sessions"]
        self.assertEqual(len(all_rows), 22)
        self.assertEqual({r["sample_id"] for r in all_rows}, {"D"})

    def test_no_writes_on_invalid_input(self):
        key = self.project("A")
        sid = self.session().id
        before = self.desk.path.read_bytes()
        bad = [{"action": "create", "name": s} for s in (" a ", " ", None, "B" * 65, "模拟诊断", "我的诊断")]
        bad += [{"action": "organize", "session_id": sid, "pinned": 1},
                {"action": "organize", "session_id": sid, "project_id": "missing"},
                {"action": "organize", "session_id": "../dir"},
                {"action": "organize", "session_id": self.store.create().id},
                {"action": "rename", "project_id": [key]},
                {"action": "remove", "project_id": key}]
        for action in bad:
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.desk.change(action)
        self.assertEqual(self.desk.path.read_bytes(), before)

    def test_corrupt_index_never_overwrites_history(self):
        review = self.session()
        for text in ("{", "[]", '{"projects":{},"sessions":{"test":{"title":2}}}'):
            self.desk.path.write_text(text, "utf-8")
            with self.assertRaises(ValueError):
                self.project()
            self.assertEqual(self.desk.path.read_text("utf-8"), text)
            self.assertEqual(self.store.list_sessions()[0]["id"], review.id)

    def test_index_serializes_independent_parallel_updates(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            keys = list(pool.map(self.project, [f"板卡 {i}" for i in range(12)]))
        self.assertEqual(set(keys), {p["id"] for p in self.desk.view()["projects"]})
        self.assertFalse(list(self.store.root.glob("workspace-*.tmp")))

    def test_http_local_origin_and_static_bundle(self):
        self.enterContext(patch.dict(os.environ, BOARD_AGENT_SESSIONS=str(self.store.root)))
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        host = "127.0.0.1:" + str(server.server_port)

        def request(path="/api/workspace", domain=host, origin=None):
            conn = HTTPConnection(host, timeout=5)
            try:
                headers = {"Host": domain, "Content-Type": "application/json"}
                if origin:
                    headers["Origin"] = origin
                conn.request("POST" if origin else "GET", path,
                             json.dumps({"action": "create", "name": "Board"}) if origin else None, headers)
                resp = conn.getresponse()
                return resp.status, resp.read()
            finally:
                conn.close()

        self.assertEqual(request("/workspace.js")[0], 200)
        self.assertEqual(request(domain="other.invalid")[0], 403)
        self.assertEqual(request(origin="http://other.invalid")[0], 403)
        self.assertEqual(request(origin="http://" + host)[0], 200)
        self.assertEqual(json.loads(request()[1])["projects"][0]["name"], "Board")
        self.desk.path.write_text("invalid", "utf-8")
        self.assertEqual(request()[0], 500)
        self.assertEqual(request("/api/sessions")[0], 200)
