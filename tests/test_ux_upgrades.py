import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
import urllib.error
import urllib.request
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from board_agent import __main__ as cli, web
from board_agent.agent import ReviewCancelled, build_briefing, run_agent
from board_agent.evidence import capture, parse_csv_table
from board_agent.intake import review, wave
from board_agent.providers import ScriptedProvider
from board_agent.session import SessionStore
from board_agent.tools import EvidenceStore, ToolBox, ToolError
from board_agent.web import Handler, sample_bundle, trigger_cancel


class StructuredMeasurementTests(unittest.TestCase):
    def test_unit_normalized_resistance_and_confirmed_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            # 5 kΩ must NOT be misread as < 10 Ω short!
            r_high = review({
                "description": "",
                "mode": "offline",
                "measurements": [{
                    "kind": "measured", "point": "3V3", "metric": "resistance",
                    "value": 5, "unit": "kΩ", "condition": "断电",
                }],
            }, session_store=store)
            self.assertEqual(r_high["report"]["conclusion_status"], "hypothesis")
            self.assertEqual(len(r_high["measurements"]), 1)
            self.assertEqual(r_high["measurements"][0]["value_ohm"], 5000.0)

            # 2.1 Ω on 3V3 confirms low-resistance electrical fault
            r_low = review({
                "session_id": r_high["session_id"],
                "description": "",
                "mode": "offline",
                "measurements": [{
                    "kind": "measured", "point": "3V3", "metric": "resistance",
                    "value": 2.1, "unit": "Ω", "condition": "断电",
                }],
                "excluded_measurement_ids": [r_high["measurements"][0]["id"]],
            }, session_store=store)
            self.assertEqual(r_low["report"]["conclusion_status"], "confirmed")
            self.assertEqual(len(r_low["measurements"]), 1)
            self.assertEqual(r_low["measurements"][0]["value"], 2.1)
            # Deleted measurement must stay excluded across rounds
            loaded = store.load(r_high["session_id"])
            active = [m for m in loaded.state["measurements"] if m.get("active", True)]
            self.assertEqual(len(active), 1)
            self.assertEqual(active[0]["value"], 2.1)

    def test_other_freetext_measurement_cannot_unlock_confirmed_and_briefing_exposes_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            fake_confirmed = {
                "summary": "已确认 U1 损坏。",
                "conclusion_status": "confirmed",
                "hypotheses": [{
                    "category": "其他", "status": "confirmed", "confidence": "high",
                    "location": {"label": "U1"}, "observation": "用户备注说坏了",
                    "evidence": ["E1"], "counter_evidence": "无",
                    "repair": "换件", "revision": "无", "verify": "复测",
                }],
                "checks": [{"id": "c1", "instruction": "测电压", "expected_if_true": "a",
                            "expected_if_false": "b", "evidence": ["E1"]}],
                "out_of_scope_notes": [], "model_trace": {},
            }
            provider = ScriptedProvider([{"text": json.dumps(fake_confirmed, ensure_ascii=False)}])
            out = review({
                "description": "不工作",
                "measurements": [{
                    "kind": "measured", "point": "U1", "metric": "other",
                    "value": "我感觉芯片烧了", "unit": "",
                }],
            }, provider=provider, session_store=store)
            # Free-text 'other' is never verified -> must downgrade confirmed to hypothesis
            self.assertEqual(out["report"]["conclusion_status"], "hypothesis")
            self.assertEqual(out["report"]["hypotheses"][0]["status"], "hypothesis")

            # Verify build_briefing actually exposes structured reading values to LLM
            ev_store = EvidenceStore()
            ev_store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": "无输出"})
            ev_store.add({
                "id": "E1", "name": "实测 · U3-2 · 电压 12 V", "kind": "measured",
                "measurement_id": "M1", "verified": True,
                "detail": {"point": "U3-2", "metric": "voltage", "value": 12.0, "unit": "V"},
            })
            briefing = build_briefing("无输出", ev_store, None, [])
            self.assertIn("12.0", briefing["text"])
            self.assertIn("U3-2", briefing["text"])

    def test_retest_stale_binding_invalidates_confirmation(self):
        csv_a = b"time_us,tx\n0,1\n104,0\n208,1\n"
        csv_b = b"time_us,tx\n0,1\n52,0\n104,1\n"
        import hashlib
        sha_a = hashlib.sha256(csv_a).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            # Round 1: csv_a + retest bound to sha_a
            r1 = review({
                "description": "复测",
                "mode": "offline",
                "files": [{"name": "tx.csv", "data": base64.b64encode(csv_a).decode("ascii")}],
                "measurements": [{
                    "kind": "retest", "point": "PA9_TX", "metric": "uart_rx",
                    "rx_hex": "55 55 55 55", "receiver_baud": 9600,
                    "only_receiver_changed": True, "capture_sha256": sha_a,
                }],
            }, session_store=store)
            self.assertFalse(any("已作废" in w for w in r1["warnings"]))

            # Round 2: exclude csv_a, upload csv_b -> retest bound to sha_a must be marked stale!
            r2 = review({
                "session_id": r1["session_id"],
                "description": "换新波形",
                "mode": "offline",
                "excluded_shas": [sha_a],
                "files": [{"name": "tx.csv", "data": base64.b64encode(csv_b).decode("ascii")}],
            }, session_store=store)
            self.assertTrue(any("已作废" in w for w in r2["warnings"]))
            self.assertEqual(r2["report"]["conclusion_status"], "hypothesis")


class ScopeCsvAndAnalogUartTests(unittest.TestCase):
    def test_rigol_preamble_and_second_unit_row_parsed_cleanly(self):
        raw = (
            "# Rigol DS1104Z Export\n"
            "Model,DS1104Z\n"
            "Increment,1.0e-6\n"
            "\n"
            "X,CH1,CH2\n"
            "(us),(mV),(V)\n"
            "0,10,3.30\n"
            "10,25,3.28\n"
            "20,15,3.31\n"
        ).encode("utf-8")
        table = parse_csv_table(raw)
        self.assertEqual(table["headers"], ["X", "CH1", "CH2"])
        self.assertEqual(table["unit_row"], ["us", "mV", "V"])
        self.assertEqual(len(table["rows"]), 3)
        self.assertGreater(table["skipped_preamble"], 0)

        w = wave(raw)
        self.assertFalse(w["missing_units"])
        self.assertEqual(w["channels"][0]["peak_to_peak"], 15.0)
        self.assertAlmostEqual(w["channels"][1]["peak_to_peak"], 0.03, places=4)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "scope.csv"
            p.write_bytes(raw)
            res = capture(Path(tmp), {"file": "scope.csv", "time": "X", "channel": "CH1",
                                      "window": [0, 20]}, task="ripple")
            self.assertAlmostEqual(res["vpp_mV"], 15.0, places=3)
            self.assertEqual(res["time_unit"], "us")
            self.assertEqual(res["unit"], "mV")

    def test_csv_specs_override_and_channel_selection(self):
        raw = b"t,chA,chB\n0,12.0,0.05\n1,12.0,0.04\n2,12.0,0.06\n"
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            out = review({
                "description": "查看 chB",
                "mode": "offline",
                "files": [{"name": "dual.csv", "data": base64.b64encode(raw).decode("ascii")}],
                "csv_specs": {"dual.csv": {"time_unit": "ms", "unit": "V",
                                           "channel": "chB", "point": "VOUT"}},
            }, session_store=store)
            self.assertFalse(any("missing_units" in w for w in out["warnings"]))
            self.assertTrue(any("VOUT" in h["location"]["label"] for h in out["report"]["hypotheses"]))
            self.assertIn("dual.csv", out["csv_specs"])

            # Resetting all controls back to auto ({}) must clear persisted override
            out2 = review({
                "session_id": out["session_id"],
                "description": "恢复自动单位",
                "mode": "offline",
                "csv_specs": {"dual.csv": {}},
            }, session_store=store)
            self.assertNotIn("dual.csv", out2["csv_specs"])
            self.assertTrue(any("missing_units" in w for w in out2["warnings"]))

    def test_analog_voltage_uart_binarization_with_spike_and_low_swing_rejection(self):
        rows = ["time_us,CH1_V"]
        t = 0.0
        bits = (1, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 1, 1)
        for idx, level in enumerate(bits):
            for s in range(10):
                v = 3.28 if level else 0.04
                # Inject one sharp glitch spike to verify percentile robustness
                if idx == 0 and s == 2:
                    v = 5.5
                rows.append(f"{t:.1f},{v:.3f}")
                t += 10.4
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "analog_tx.csv"
            p.write_text("\n".join(rows) + "\n", encoding="utf-8")
            meta = capture(Path(tmp), {
                "file": "analog_tx.csv", "time": "time_us", "channel": "CH1_V",
                "time_unit": "us", "unit": "V", "window": [0, t],
            }, task="uart")
            self.assertTrue(meta["binarized_from_voltage"])
            self.assertAlmostEqual(meta["baud"], 9615.0, delta=80.0)
            self.assertEqual(meta["frame"], "0x55 / 8N1")

            # Low-swing 0.2V noise must NOT be falsely decoded as UART
            noise = "time_us,CH1_V\n0,0.05\n10,0.20\n20,0.08\n30,0.18\n"
            pn = Path(tmp) / "noise.csv"
            pn.write_text(noise, encoding="utf-8")
            meta_n = capture(Path(tmp), {
                "file": "noise.csv", "time": "time_us", "channel": "CH1_V",
                "time_unit": "us", "unit": "V", "window": [0, 30],
            }, task="uart")
            self.assertFalse(meta_n["binarized_from_voltage"])
            self.assertNotIn("baud", meta_n)

    def test_failed_forced_mode_discards_stale_verified_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "tx.csv"
            p.write_text("time_us,tx\n0,1\n104,0\n208,1\n", encoding="utf-8")
            ev = EvidenceStore()
            ev.add({"id": "E1", "name": "tx.csv", "kind": "csv",
                    "raw": p.read_bytes(), "path": str(p)})
            box = ToolBox(store=ev)
            box.analyze_waveform("E1")
            self.assertIn("E1", box.verified_evidence)
            with self.assertRaises(ToolError):
                box.analyze_waveform("E1", task="dc")
            self.assertNotIn("E1", box.verified_evidence)


class CancelHistoryAndSampleTests(unittest.TestCase):
    def test_cooperative_cancel_prevents_saving_partial_round(self):
        cancel = threading.Event()
        cancel.set()
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            with self.assertRaises(ReviewCancelled):
                review({"description": "上电无输出", "mode": "offline"},
                       session_store=store, cancel_event=cancel)
            self.assertEqual(store.list_sessions(), [])

    def test_session_list_skips_empty_and_corrupt_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SessionStore(root)
            # Empty session -> skipped
            store.create()
            # Corrupt session -> skipped
            bad_dir = root / "20261221-000000-deadbeef"
            bad_dir.mkdir()
            (bad_dir / "session.json").write_text("{corrupt", encoding="utf-8")
            # Valid completed session -> listed
            res = review({"description": "电源纹波偏大", "mode": "offline"}, session_store=store)
            listed = store.list_sessions(limit=10)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["id"], res["session_id"])
            self.assertEqual(listed[0]["rounds"], 1)
            self.assertNotIn("blobs", listed[0])

    def test_sample_bundle_and_http_endpoints(self):
        bundle = sample_bundle("B")
        self.assertEqual(bundle["source"], "synthetic")
        self.assertTrue(any(f["name"].endswith(".epro") for f in bundle["files"]))
        self.assertTrue(any(f["name"] == "tx.csv" for f in bundle["files"]))

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/api/sessions", timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.assertIn("sessions", data)
            with urllib.request.urlopen(f"{base}/api/sample/B", timeout=5) as resp:
                sample = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(sample["id"], "B")
                self.assertEqual(sample["source"], "synthetic")
            req = urllib.request.Request(
                f"{base}/api/review/cancel",
                data=json.dumps({"request_id": "nonexistent"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": base},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                cancelled = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(cancelled["ok"])
                self.assertFalse(cancelled["cancelling"])
            # Cross-origin POST to cancel must be blocked with 403
            bad_req = urllib.request.Request(
                f"{base}/api/review/cancel",
                data=b'{"request_id":"x"}',
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            server.shutdown()
            server.server_close()


class InstallationTests(unittest.TestCase):
    def test_offline_review_without_visual_dependencies(self):
        script = textwrap.dedent("""
            import sys
            sys.modules["PIL"] = sys.modules["pymupdf"] = None
            from board_agent import web, intake
            from board_agent.session import SessionStore

            store = SessionStore(sys.argv[1])
            def check(files):
                return intake.review({"description": "串口乱码", "mode": "offline",
                                      "files": files}, session_store=store)

            assert check([])["engine"] == "offline"
            files = web.sample_bundle("B")["files"]
            csv_only = [f for f in files if f["name"].endswith(".csv")]
            assert any(e["kind"] == "csv" for e in check(csv_only)["evidence"])
            result = check(files)
            assert result["engine"] == "offline" and result["overview"]
            for name, dependency in [("x.png", "Pillow"), ("x.pdf", "PyMuPDF>=1.24.3")]:
                try:
                    check([{"name": name, "data": "YWJj"}])
                except ValueError as exc:
                    assert dependency in str(exc) and "请安装" in str(exc), str(exc)
                    assert "jlceda-board-agent[web]" in str(exc), str(exc)
                else:
                    raise AssertionError(name)
        """)
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run([sys.executable, "-X", "utf8", "-S", "-c", script, tmp],
                                  cwd=Path(__file__).resolve().parent.parent, capture_output=True,
                                  encoding="utf-8", timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_case_b_on_gbk_console(self):
        case = Path(__file__).resolve().parent.parent / "examples/B/case.json"
        raw = io.BytesIO()
        with io.TextIOWrapper(raw, encoding="gbk", errors="strict") as out, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                patch.object(sys, "argv", ["board-agent", str(case), "--offline"]):
            self.assertEqual(cli.main(), 0)
            out.flush()
            self.assertIn("诊断报告", raw.getvalue().decode("gbk"))
            self.assertEqual(out.errors, "replace")

    def test_env_file_is_explicit_outside_checkout(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(tmp), \
                patch.dict(os.environ), patch.object(web, "ThreadingHTTPServer"), \
                contextlib.redirect_stdout(io.StringIO()):
            key = "BOARD_AGENT_MODEL"
            os.environ.pop(key, None)
            root = Path(tmp) / "installed"
            root.mkdir()
            (root / ".env").write_text(f"{key}=checkout", encoding="utf-8")
            Path(".env").write_text(f"{key}=cwd", encoding="utf-8")
            with patch.object(web, "ROOT", root):
                web.main([])
                self.assertNotIn(key, os.environ)
                web.main(["--env-file", ".env"])
                self.assertEqual(os.environ.pop(key), "cwd")
                (root / "pyproject.toml").touch()
                web.main([])
                self.assertEqual(os.environ.pop(key), "checkout")
                web.main(["--env-file", ".env"])
                self.assertEqual(os.environ[key], "cwd")

    def test_web_listen_warnings(self):
        with patch.object(web, "ThreadingHTTPServer"), patch.object(web, "load_dotenv"), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            web.main(["--host", "localhost"])
            self.assertEqual(err.getvalue(), "")
            web.main(["--host", "0.0.0.0", "--port", "9000"])
            self.assertIn("127.0.0.1:8765", err.getvalue())
            self.assertIn("仅放行回环访问", err.getvalue())

    def test_missing_examples_and_extension_fallback(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(web, "ROOT", root))
        self.enterContext(patch.object(web, "__file__", str(root / "board_agent/web.py")))
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        host, port = server.server_address

        def request(path, data=None):
            with contextlib.closing(HTTPConnection(host, port, timeout=5)) as conn:
                headers = {"Origin": f"http://{host}:{port}", "Content-Type": "application/json"}
                if data is None:
                    conn.request("GET", path)
                else:
                    conn.request("POST", path, json.dumps(data), headers)
                response = conn.getresponse()
                return response.status, response.read()

        data = {"case": "B", "stage": 0, "mode": "offline"}
        for missing in ("case.json", "project.epro"):
            with self.subTest(missing=missing):
                if missing == "project.epro":
                    folder = root / "examples/B"
                    folder.mkdir(parents=True)
                    (folder / "case.json").write_text('{"project":"project.epro"}', encoding="utf-8")
                for func, arg in [(web.sample_bundle, "B"), (web.case_preview, "B"),
                                  (web.run_case, data)]:
                    with self.assertRaisesRegex(ValueError, "未包含内置示例工程"):
                        func(arg)
                for path in ("/api/case/B", "/api/sample/B", "/api/run"):
                    status, body = request(path, data if path == "/api/run" else None)
                    self.assertEqual(status, 404)
                    self.assertIn("未包含内置示例工程", json.loads(body)["error"])
        self.assertEqual(request("/api/run", dict(data, stage=-1))[0], 400)
        status, body = request("/board-agent.eext")
        self.assertEqual(status, 404)
        self.assertIn("board-agent.eext", json.loads(body)["error"])
        for folder in ("board_agent/bundled", "eda_extension"):
            target = root / folder / "board-agent.eext"
            target.parent.mkdir(parents=True)
            target.write_bytes(folder.encode())
            self.assertEqual(request("/board-agent.eext"), (200, folder.encode()))


if __name__ == "__main__":
    unittest.main()
