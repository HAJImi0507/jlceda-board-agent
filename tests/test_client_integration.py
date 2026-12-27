"""No desktop or network model required. Exercise the actual native binding state."""
import json
import subprocess
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from board_agent import eda_client as client
from board_agent import eda_pair
from board_agent.web import Handler, resolve_locate


WINDOW = "win-123"
PROJECT = "project"
BOARD = "board1"


def send(code, kind=3, uuid="pcb1", project=PROJECT, board=BOARD):
    return eda_pair.pair("send", dict(code=code, type=kind, uuid=uuid,
                                      source='["DOCHEAD",{}]', projectUuid=project, boardName=board))


def upload(window, action, code, port):
    assert (window, action, port) == (WINDOW, "sync", 8111)
    send(code)
    send(code, 1, "page1")
    eda_pair.pair("batch", {"code": code})


class NativeClientTests(unittest.TestCase):
    def setUp(self):
        eda_pair.reset()
        self.addCleanup(eda_pair.reset)

    @patch.object(client, "_run")
    def test_window_list_does_not_contain_paths_or_stale_handles(self, run):
        run.return_value = [
            {"sessionId": "a1", "headless": True, "path": "/tmp/private/second.eprj3"},
            {"sessionId": "a2", "headless": True},
            {"sessionId": "a3", "status": "dead"},
            {"sessionId": "--switch"}, {"sessionId": "invalid\narg"}, None,
            {"sessionId": WINDOW, "status": "alive", "path": r"C:\private\first.eprj3"},
        ]
        options = client.projects()["projects"]
        self.assertEqual([d["title"] for d in options], ["first.eprj3", "second.eprj3"])
        self.assertNotIn("private", json.dumps(options))
        run.assert_called_once_with(["session", "list"])

    @patch.object(client, "_run")
    def test_only_trusted_bundle_and_paired_stdin(self, run):
        run.side_effect = [[{"sessionId": WINDOW}], {"ok": True}]
        code = "ca" * 12
        client._invoke(WINDOW, "sync", code, 8101)
        args, kwargs = run.call_args
        self.assertEqual(args[0][:5], ["invoke", "--session", WINDOW, "--code-file", "-"])
        self.assertNotIn(code, repr(args))
        self.assertIn(code, kwargs["script"])
        self.assertIn("edaEsbuildExportName.runClient()", kwargs["script"])
        self.assertIn("getAllSelectedPrimitives_PrimitiveId", kwargs["script"])

    @patch.object(client, "_run")
    def test_reject_untrusted_inputs_before_launch(self, run):
        code = "e" * 24
        for args in [("--help", "sync", code, 80), ("a/b", "sync", code, 80),
                     (None, "sync", code, 80), (WINDOW, "save", code, 80),
                     (WINDOW, "sync", "injected", 80), (WINDOW, "sync", code, True),
                     (WINDOW, "sync", code, 0), (WINDOW, "sync", code, 65536)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                client._invoke(*args)
        run.assert_not_called()

    @patch.object(client, "_run", return_value=[])
    def test_disappeared_window_is_not_invoked(self, run):
        with self.assertRaisesRegex(ValueError, "关闭"):
            client._invoke(WINDOW, "sync", "a"*24, 8111)
        run.assert_called_once_with(["session", "list"])

    @patch.object(client, "executable", return_value=Path("desktop"))
    @patch.object(subprocess, "run")
    def test_cli_diagnostics_not_returned_to_browser(self, run, _):
        for response in ["sensitive-directory", '{"ok":false,"error":{"message":"sensitive-directory"}}',
                         '{"ok":false,"error":{"message":"工程尚未就绪 sensitive-directory"}}']:
            run.return_value = SimpleNamespace(stdout=response, returncode=1)
            with self.assertRaises(ValueError) as caught:
                client._run(["session", "list"])
            self.assertNotIn("sensitive-directory", str(caught.exception))
        run.side_effect = subprocess.TimeoutExpired("secret", 1)
        with self.assertRaisesRegex(ValueError, "超时"):
            client._run(["session", "list"])

    def test_no_client_no_shell_fallback(self):
        with patch.object(client, "executable", return_value=None), self.assertRaisesRegex(ValueError, "未发现"):
            client.projects()

    def test_incomplete_and_mixed_batches_are_discarded(self):
        for failure in ("no-end", "no-project", "mixed-board", "mixed-project"):
            seen = []

            def bad_batch(window, action, code, port):
                seen.append(code)
                send(code, project="" if failure == "no-project" else PROJECT)
                if failure == "mixed-board":
                    send(code, 1, "s", board="other")
                if failure == "mixed-project":
                    send(code, 1, "s", project="other")
                if failure != "no-end":
                    eda_pair.pair("batch", {"code": code})

            with self.subTest(failure=failure), patch.object(client, "_invoke", bad_batch):
                with self.assertRaises(ValueError):
                    client.sync(WINDOW, 8111)
                with self.assertRaises(ValueError):
                    eda_pair.pair("status", {"code": seen[0]})
                self.assertFalse(client._busy.locked())

    def sync(self):
        with patch.object(client, "_invoke", upload):
            return client.sync(WINDOW, 8111)

    def test_bind_project_board_and_release(self):
        result = self.sync()
        code = result["code"]
        self.assertEqual(result["count"], 2)
        self.assertGreater(result["seconds"], 1700)
        self.assertEqual(eda_pair.client_for(code, PROJECT, BOARD), WINDOW)
        for identity in [("another", BOARD), (PROJECT, "other"), ("", BOARD)]:
            with self.assertRaises(ValueError):
                eda_pair.client_for(code, *identity)
        eda_pair.disconnect_client(code)
        eda_pair.disconnect_client(code)
        with self.assertRaises(ValueError):
            eda_pair.client_for(code, PROJECT, BOARD)

    def test_disconnect_ignores_extension_only_sessions(self):
        code = eda_pair.pair("start", {})["code"]
        eda_pair.disconnect_client(code)
        self.assertEqual(eda_pair.pair("status", {"code": code})["documents"], 0)

    def test_hard_expiry(self):
        with patch.object(eda_pair.time, "monotonic", return_value=100):
            code = self.sync()["code"]
        with patch.object(eda_pair.time, "monotonic", return_value=1901), self.assertRaises(ValueError):
            eda_pair.client_for(code, PROJECT, BOARD)

    def test_locate_requires_receipt_and_drops_stale_queue(self):
        for error in (None, ValueError("超时")):
            code = self.sync()["code"]
            resolved = dict(code=code, documentUuid="pcb1", documentType=3, projectUuid=PROJECT,
                            boardName=BOARD, ref="D2")
            with patch.object(client, "_invoke", side_effect=error), self.assertRaisesRegex(ValueError, "重新直连"):
                client.locate(resolved, 8111)
            with self.assertRaises(ValueError):
                eda_pair.pair("poll", {"code": code})

    def test_real_queue_receipt_success_and_failure(self):
        code = self.sync()["code"]
        resolved = dict(code=code, documentUuid="pcb1", documentType=3, projectUuid=PROJECT,
                        boardName=BOARD, ref="R4", objectIds=["object-r4"])
        for ok in (True, False):
            def receipt(window, action, token, port):
                self.assertEqual((window, action, token), (WINDOW, "locate", code))
                command = eda_pair.pair("poll", {"code": token})["command"]
                self.assertEqual(command["objectIds"], ["object-r4"])
                eda_pair.pair("locate-result", dict(code=code, id=command["id"], ok=ok))
            with patch.object(client, "_invoke", receipt):
                self.assertEqual(client.locate(resolved, 8111)["state"], "selected" if ok else "failed")

    def test_locate_rebinds_ref_on_each_sheet(self):
        store = Mock()
        store.load.return_value = SimpleNamespace(rounds=[{}], state={"design_index": {
            "documents": [{"domain": domain, "uuid": uid, "project": PROJECT, "board": BOARD,
                           "objects": {"R4": [uid+"-r"]}} for domain, uid in [("PCB", "p"), ("SCH_PAGE", "s")]],
            "object_docs": {"p-other": "p"}, "refs": {"R4": ["s", "p"]}}})
        query = {"session_id": "sid", "round": 1, "ref": "R4"}
        for domain, uid in [("PCB", "p"), ("SCH", "s"), ("", "p")]:
            target = resolve_locate({**query, "targetDomain": domain}, store)
            self.assertEqual((target["documentUuid"], target["objectIds"]), (uid, [uid+"-r"]))
        for bad in [{"objectIds": ["p-other"]}, {"targetDomain": "OTHER"},
                    {"targetDomain": "SCH", "documentUuid": "p"}, {"round": 2}]:
            with self.assertRaises(ValueError):
                resolve_locate({**query, **bad}, store)

    def test_only_same_origin_client_api(self):
        class Quiet(Handler):
            def log_message(self, *args):
                pass
        with ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                origin = f"http://127.0.0.1:{server.server_port}"
                with patch.object(client, "projects", return_value={"projects": []}) as projects:
                    for source, expected in [("", 403), ("https://other.invalid", 403), (origin, 200)]:
                        http = HTTPConnection("127.0.0.1", server.server_port, timeout=4)
                        try:
                            http.request("POST", "/api/client/projects", b"{}",
                                         {"Origin": source, "Content-Type": "application/json"})
                            response = http.getresponse()
                            self.assertEqual(response.status, expected)
                            self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
                            response.read()
                        finally:
                            http.close()
                    projects.assert_called_once()
            finally:
                server.shutdown()
                worker.join(4)
