"""Loopback start checks. Tests never open a visible browser or stop foreign services."""
import io
import json
import tempfile
import threading
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from board_agent import __version__, launcher, web
from board_agent.mcp_server import SERVER_VERSION
from scripts.build_windows import data_files

ROOT = Path(__file__).resolve().parents[1]


class LocalStartTests(unittest.TestCase):
    def server(self, handler):
        srv = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), handler))
        thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(srv.shutdown)
        return srv.server_port

    def test_release_versions_and_data_allowlist_match(self):
        metadata = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
        self.assertEqual(SERVER_VERSION, metadata["version"])
        self.assertEqual(SERVER_VERSION, __version__)
        paths = [str(p.as_posix()) for _, p in data_files()]
        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(len([p for p in paths if p.endswith("/case.json")]), 10)
        self.assertEqual(len([p for p in paths if p.endswith(".epro")]), 2)
        self.assertFalse(any("sessions" in p or ".env" in p or p.endswith(".md") for p in paths))

    def test_health_reuses_compatible_app_only(self):
        port = self.server(web.Handler)
        with patch.object(launcher.webbrowser, "open", return_value=True) as browser, \
                patch.object(launcher.subprocess, "Popen") as child, redirect_stdout(io.StringIO()):
            self.assertEqual(launcher.main(["--port", str(port), "--background"]), 0)
            browser.assert_called_once_with(f"http://127.0.0.1:{port}/")
            child.assert_not_called()

    def test_port_in_use_never_opens_foreign_site(self):
        class Other(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<html>some other web application</html>")

        port = self.server(Other)
        with patch.object(launcher.webbrowser, "open") as browser, redirect_stderr(io.StringIO()):
            self.assertEqual(launcher.main(["--port", str(port)]), 1)
            browser.assert_not_called()
        port = self.server(web.Handler)
        with patch.object(web, "capabilities", return_value={"service": launcher.APP, "version": "0.0"}):
            self.assertEqual(launcher.probe(port), "incompatible")

    def test_check_needs_no_media_dependencies_or_service(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), web.Handler) as srv:
            port = srv.server_port
        output = io.StringIO()
        with patch.object(launcher.importlib.util, "find_spec", return_value=None), redirect_stdout(output):
            self.assertEqual(launcher.main(["--check", "--port", str(port)]), 0)
        reply = json.loads(output.getvalue())
        self.assertEqual(reply["listener"], "absent")
        self.assertTrue(reply["offline"])
        self.assertFalse(reply["photos"] or reply["pdf"])
        self.assertEqual(set(reply), {"port", "listener", "service", "version", "offline", "photos", "pdf"})

    def test_ephemeral_listener_announces_real_bound_port(self):
        with patch.object(web.ThreadingHTTPServer, "serve_forever"), redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()), tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(web.main(["--port", "0", "--env-file", str(Path(tmp)/"missing.env")]), 0)
        self.assertRegex(out.getvalue(), r"http://127\.0\.0\.1:[1-9][0-9]+/")
