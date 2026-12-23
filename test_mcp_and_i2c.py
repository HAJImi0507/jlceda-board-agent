import base64
import io
import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from board_agent.evidence import capture, parse_csv_table
from board_agent.intake import review, wave
from board_agent.mcp_server import BoardAgentMcpServer, serve
from board_agent.session import SessionStore
from board_agent.tools import EvidenceStore, ToolBox

ROOT = Path(__file__).resolve().parent
STM = ROOT / "参考工程/STM32F103C8T6-Pro/ProPrj_STM32F103C8T6最小系统板pro_2026-12-07.epro"


def _synthesize_i2c_analog(frames, freq_hz=400_000, vdd=3.3, tau_s=80e-9,
                           sample_rate_hz=20_000_000):
    """Generate realistic analog SCL/SDA waveforms with RC exponential rise edges.

    ``frames`` is a list of ``(address_7bit, rw_bit, addr_ack, [(byte, ack), ...], repeated_next)``.
    For RC rise: ``t_r(30%-70%) = tau * ln(0.7 / 0.3) ≈ 0.8473 * tau``.
    """
    dt = 1.0 / sample_rate_hz
    half_period = 0.5 / freq_hz
    q_period = 0.25 / freq_hz
    # Build piecewise target logic states (duration_s, scl, sda)
    segments = [(2 * half_period, 1, 1)]  # initial idle high
    for idx, (addr, rw, addr_ack, data_list, repeated_next) in enumerate(frames):
        # START (or Repeated START): ensure SCL=1, SDA 1->0
        if idx > 0:
            segments.append((q_period, 0, 1))
            segments.append((q_period, 1, 1))
        segments.append((q_period, 1, 0))
        segments.append((q_period, 0, 0))
        byte_seq = [((addr << 1) | (1 if rw else 0), addr_ack), *data_list]
        for byte_val, ack in byte_seq:
            bits = [((byte_val >> (7 - b)) & 1) for b in range(8)]
            bits.append(0 if ack else 1)  # ACK=0, NACK=1
            for bit in bits:
                segments.append((q_period, 0, bit))
                segments.append((half_period, 1, bit))
                segments.append((q_period, 0, bit))
        if not repeated_next:
            # STOP: SCL=0,SDA=0 -> SCL=1,SDA=0 -> SCL=1,SDA=1
            segments.append((q_period, 0, 0))
            segments.append((q_period, 1, 0))
            segments.append((2 * half_period, 1, 1))

    times, scl_v, sda_v = [], [], []
    v_scl = vdd
    v_sda = vdd
    t = 0.0
    fall_tau = max(dt * 0.5, 10e-9)
    for dur, tgt_scl, tgt_sda in segments:
        steps = max(2, int(round(dur / dt)))
        for _ in range(steps):
            times.append(t)
            scl_v.append(v_scl)
            sda_v.append(v_sda)
            target_s = vdd if tgt_scl else 0.02
            target_d = vdd if tgt_sda else 0.02
            alpha_s = 1.0 - math.exp(-dt / (tau_s if target_s > v_scl else fall_tau))
            alpha_d = 1.0 - math.exp(-dt / (tau_s if target_d > v_sda else fall_tau))
            v_scl += (target_s - v_scl) * alpha_s
            v_sda += (target_d - v_sda) * alpha_d
            t += dt
    return times, scl_v, sda_v


class NativeScopeCsvTests(unittest.TestCase):
    def test_rigol_sequence_start_increment_reconstruction(self):
        raw = (
            "X,CH1,CH2,Start,Increment,\n"
            "Sequence,Volt,Volt,-2.000000e-04,1.000000e-05,\n"
            "0,3.28,0.02,\n"
            "1,3.30,0.03,\n"
            "2,3.31,3.29,\n"
            "3,3.29,3.30,\n"
        ).encode("utf-8")
        table = parse_csv_table(raw)
        self.assertEqual(table["instrument_format"], "rigol")
        self.assertTrue(table["reconstructed_time"])
        self.assertEqual(table["headers"], ["X", "CH1", "CH2"])
        self.assertEqual(table["unit_row"], ["s", "V", "V"])
        self.assertAlmostEqual(float(table["rows"][0][0]), -2.0e-4, places=9)
        self.assertAlmostEqual(float(table["rows"][1][0]), -1.9e-4, places=9)

        w = wave(raw)
        self.assertFalse(w["missing_units"])
        self.assertEqual(w["instrument_format"], "rigol")
        self.assertTrue(w["reconstructed_time"])
        self.assertAlmostEqual(w["channels"][0]["peak_to_peak"], 0.03, places=4)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rigol_seq.csv"
            p.write_bytes(raw)
            res = capture(Path(tmp), {"file": "rigol_seq.csv", "time": "X",
                                      "channel": "CH1", "window": [-2.0e-4, -1.7e-4]},
                          task="ripple")
            self.assertEqual(res["instrument_format"], "rigol")
            self.assertTrue(res["reconstructed_time"])
            self.assertEqual(res["time_unit"], "s")
            self.assertEqual(res["unit"], "V")
            self.assertAlmostEqual(res["vpp_mV"], 30.0, places=2)

    def test_siglent_headerless_unit_row_and_preamble(self):
        raw = (
            "Record Length,4\n"
            "Sample Interval,1.000000E-06\n"
            "Source,C1\n"
            "Second,Volt\n"
            "0.000000E+00,3.30\n"
            "1.000000E-06,3.34\n"
            "2.000000E-06,3.28\n"
            "3.000000E-06,3.31\n"
        ).encode("utf-8")
        table = parse_csv_table(raw)
        self.assertEqual(table["instrument_format"], "siglent")
        self.assertEqual(table["headers"], ["Time", "C1"])
        self.assertEqual(table["unit_row"], ["s", "V"])
        w = wave(raw)
        self.assertFalse(w["missing_units"])
        self.assertAlmostEqual(w["channels"][0]["peak_to_peak"], 0.06, places=4)

    def test_tektronix_side_by_side_five_column_csv(self):
        raw = (
            "Record Length,4,,0.000000e+00,3.30\n"
            "Sample Interval,1.000000e-06,,1.000000e-06,3.25\n"
            "Horizontal Units,s,,2.000000e-06,3.35\n"
            "Vertical Units,V,,3.000000e-06,3.30\n"
            "Source,CH2,,4.000000e-06,3.28\n"
        ).encode("utf-8")
        table = parse_csv_table(raw)
        self.assertEqual(table["instrument_format"], "tektronix")
        self.assertEqual(table["headers"], ["TIME", "CH2"])
        self.assertEqual(table["unit_row"], ["s", "V"])
        self.assertEqual(len(table["rows"]), 5)
        w = wave(raw)
        self.assertFalse(w["missing_units"])
        self.assertAlmostEqual(w["channels"][0]["peak_to_peak"], 0.10, places=4)

    def test_tektronix_preamble_units_and_strict_missing_units(self):
        with_units = (
            "Model,TBS1102B\n"
            "Horizontal Units,ms\n"
            "Vertical Units,mV\n"
            "TIME,CH1\n"
            "0.0,10.0\n"
            "1.0,35.0\n"
            "2.0,15.0\n"
        ).encode("utf-8")
        table = parse_csv_table(with_units)
        self.assertEqual(table["instrument_format"], "tektronix")
        self.assertEqual(table["unit_row"], ["ms", "mV"])
        w = wave(with_units)
        self.assertFalse(w["missing_units"])

        # Side-by-side without unit keys must still trigger missing_units (no guessing).
        without_units = (
            "Record Length,3,,0.0,1.0\n"
            "Trigger Point,0,,1.0,2.0\n"
            ",,,2.0,3.0\n"
        ).encode("utf-8")
        w2 = wave(without_units)
        self.assertTrue(w2["missing_units"])

    def test_keysight_and_pulseview_semicolon_comments(self):
        ks = (
            "x-axis,1,2\n"
            "second,Volt,Volt\n"
            "0.0,3.30,1.80\n"
            "0.001,3.28,1.82\n"
        ).encode("utf-8")
        t_ks = parse_csv_table(ks)
        self.assertEqual(t_ks["instrument_format"], "keysight")
        self.assertEqual(t_ks["unit_row"], ["s", "V", "V"])

        pv = (
            "; PulseView / sigrok export\n"
            "; Sample rate: 1 MHz\n"
            "Time [s],SCL (V),SDA (V)\n"
            "0.0,3.3,3.3\n"
            "1e-6,3.3,0.0\n"
        ).encode("utf-8")
        t_pv = parse_csv_table(pv)
        self.assertEqual(t_pv["instrument_format"], "pulseview")
        self.assertEqual(t_pv["headers"], ["Time [s]", "SCL (V)", "SDA (V)"])
        self.assertFalse(wave(pv)["missing_units"])


class I2cWaveformTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def _run_tool(self, name, csv_text, **kwargs):
        target = self.path / name
        target.write_text(csv_text, encoding="utf-8")
        store = EvidenceStore()
        store.add({"id": "E1", "name": name, "kind": "csv",
                   "raw": target.read_bytes(), "path": str(target), "sha256": "abc"})
        return ToolBox(store=store).analyze_waveform("E1", **kwargs)

    def test_i2c_fast_mode_protocol_decode_and_rise_time(self):
        # Fast-mode 400 kHz, tau=100 ns -> t_r(30-70%) ≈ 84.7 ns (< 300 ns spec limit)
        times, scl, sda = _synthesize_i2c_analog(
            frames=[
                (0x3C, 0, True, [(0xA5, True)], True),   # Write 0xA5 + Repeated START
                (0x3C, 1, True, [(0x5A, False)], False),  # Read 0x5A + NACK + STOP
            ],
            freq_hz=400_000,
            tau_s=100e-9,
            sample_rate_hz=20_000_000,
        )
        lines = ["time_us,SCL_V,SDA_V"]
        for t, s, d in zip(times, scl, sda):
            lines.append(f"{t * 1e6:.4f},{s:.4f},{d:.4f}")
        # task="auto" auto-detects paired SCL+SDA columns!
        res = self._run_tool("i2c_ok.csv", "\n".join(lines) + "\n")
        self.assertEqual(res["task"], "i2c")
        self.assertEqual(res["scl_channel"], "SCL_V")
        self.assertEqual(res["sda_channel"], "SDA_V")
        self.assertFalse(res["bus_stuck_low"])
        self.assertAlmostEqual(res["scl_freq_kHz"], 400.0, delta=20.0)
        self.assertEqual(res["speed_grade"], "Fast (≤400 kHz)")
        self.assertAlmostEqual(res["rise_time_ns"], 84.7, delta=30.0)
        self.assertFalse(res["slow_rise_time"])
        self.assertEqual(res["start_count"], 2)
        self.assertEqual(res["repeated_start_count"], 1)
        self.assertEqual(res["stop_count"], 1)
        self.assertEqual(res["address_acks"], ["0x3C"])
        self.assertEqual(res["address_nacks"], [])
        self.assertEqual(len(res["transactions"]), 2)
        self.assertEqual(res["transactions"][0]["rw"], "W")
        self.assertEqual(res["transactions"][0]["data_bytes"], [{"hex": "0xA5", "ack": True}])
        self.assertEqual(res["transactions"][1]["rw"], "R")
        self.assertEqual(res["transactions"][1]["data_bytes"], [{"hex": "0x5A", "ack": False}])

    def test_i2c_slow_rise_time_and_address_nack_detection_plus_offline_report(self):
        # 400 kHz with weak pull-up: tau=750 ns -> t_r(30-70%) ≈ 635 ns (> 300 ns Fast limit)
        # Address 0x68 returns NACK.
        times, scl, sda = _synthesize_i2c_analog(
            frames=[(0x68, 0, False, [], False)],
            freq_hz=400_000,
            tau_s=750e-9,
            sample_rate_hz=20_000_000,
        )
        lines = ["time_us,SCL_V,SDA_V"]
        for t, s, d in zip(times, scl, sda):
            lines.append(f"{t * 1e6:.4f},{s:.4f},{d:.4f}")
        raw = ("\n".join(lines) + "\n").encode("utf-8")

        res = self._run_tool("i2c_slow_nack.csv", raw.decode("utf-8"), task="i2c")
        self.assertTrue(res["slow_rise_time"])
        self.assertGreater(res["rise_time_ns"], 300.0)
        self.assertEqual(res["address_nacks"], ["0x68"])
        self.assertTrue(any("上升时间" in f for f in res["i2c_findings"]))
        self.assertTrue(any("0x68" in f for f in res["i2c_findings"]))

        # Verify offline review turns these deterministic I2C findings into hypotheses!
        store = SessionStore(self.path / "sessions")
        out = review({
            "description": "I2C 传感器读取无应答",
            "mode": "offline",
            "files": [{"name": "i2c_slow_nack.csv", "data": base64.b64encode(raw).decode("ascii")}],
        }, session_store=store)
        labels = [h["location"]["label"] for h in out["report"]["hypotheses"]]
        self.assertTrue(any("上升沿过缓" in lb for lb in labels))
        self.assertTrue(any("0x68" in lb for lb in labels))

    def test_i2c_sda_stuck_low_deadlock_with_rigol_sequence_csv(self):
        # Rigol Sequence format with CH1=SCL (idle 3.3V) and CH2=SDA (stuck low 0.04V)
        rows = [
            "X,CH1,CH2,Start,Increment,",
            "Sequence,Volt,Volt,0.0,1.0e-6,",
        ]
        for i in range(40):
            rows.append(f"{i},3.30,0.04,")
        raw = ("\n".join(rows) + "\n").encode("utf-8")
        res = self._run_tool(
            "rigol_i2c_deadlock.csv", raw.decode("utf-8"),
            channel="CH1", secondary_channel="CH2", task="i2c",
        )
        self.assertEqual(res["instrument_format"], "rigol")
        self.assertTrue(res["bus_stuck_low"])
        self.assertFalse(res["scl_stuck_low"])
        self.assertTrue(res["sda_stuck_low"])
        self.assertTrue(any("9 个 SCL 脉冲" in f for f in res["i2c_findings"]))

        # Offline report prioritizes 9-clock recovery check when task="i2c"
        store = SessionStore(self.path / "sessions2")
        out = review({
            "description": "I2C 死锁排查",
            "mode": "offline",
            "files": [{"name": "rigol_i2c_deadlock.csv", "data": base64.b64encode(raw).decode("ascii")}],
            "csv_specs": {"rigol_i2c_deadlock.csv": {
                "channel": "CH1", "secondary_channel": "CH2", "task": "i2c"}},
        }, session_store=store)
        self.assertEqual(out["report"]["checks"][0]["id"], "check_i2c_stuck_low")


class McpServerTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.dir.name)
        self.server = BoardAgentMcpServer()

    def tearDown(self):
        self.server.close()
        self.dir.cleanup()

    def _rpc(self, method, params=None, req_id=1):
        req = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            req["params"] = params
        return self.server.handle_message(req)

    def test_initialize_ping_tools_list_and_resources(self):
        init = self._rpc("initialize", {"protocolVersion": "2025-03-26", "clientInfo": {"name": "test"}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init["result"]["serverInfo"]["name"], "board-agent")
        self.assertIsNone(self.server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(self._rpc("ping", req_id=2)["result"], {})

        tools = self._rpc("tools/list", req_id=3)["result"]["tools"]
        names = {t["name"] for t in tools}
        self.assertEqual(names, {
            "load_eda_project", "load_evidence_file",
            "query_components", "trace_net_topology", "check_design_consistency",
            "analyze_waveform", "parse_firmware_config", "inspect_image_roi",
            "lookup_fault_knowledge",
        })
        self.assertTrue(all(t["annotations"]["readOnlyHint"] is True for t in tools))

        res_list = self._rpc("resources/list", req_id=4)["result"]["resources"]
        uris = {r["uri"] for r in res_list}
        self.assertIn("board-agent://knowledge/catalog", uris)
        self.assertIn("board-agent://session/overview", uris)

        cat_resp = self._rpc("resources/read", {"uri": "board-agent://knowledge/catalog"}, req_id=5)
        catalog_data = json.loads(cat_resp["result"]["contents"][0]["text"])
        self.assertEqual(catalog_data["total_faults"], 68)

    def test_end_to_end_eda_waveform_and_knowledge_calls(self):
        # 1. Load real STM32 .epro
        loaded = self._rpc("tools/call", {
            "name": "load_eda_project",
            "arguments": {"path": str(STM)},
        })["result"]
        self.assertFalse(loaded["isError"])
        loaded_data = json.loads(loaded["content"][0]["text"])
        self.assertTrue(loaded_data["loaded"]["boards"])

        # 2. Query component & trace net
        comp = self._rpc("tools/call", {
            "name": "query_components",
            "arguments": {"designator": "U1"},
        })["result"]
        self.assertFalse(comp["isError"])
        self.assertTrue(json.loads(comp["content"][0]["text"])["matches"])

        # 3. One-shot waveform I2C analysis with file_path convenience
        times, scl, sda = _synthesize_i2c_analog(
            [(0x50, 0, True, [(0x12, True)], False)], freq_hz=100_000, tau_s=120e-9,
            sample_rate_hz=4_000_000,
        )
        csv_path = self.tmp / "i2c_eeprom.csv"
        csv_path.write_text(
            "time_us,SCL_V,SDA_V\n" + "\n".join(
                f"{t * 1e6:.3f},{s:.4f},{d:.4f}" for t, s, d in zip(times, scl, sda)),
            encoding="utf-8",
        )
        wave_resp = self._rpc("tools/call", {
            "name": "analyze_waveform",
            "arguments": {"file_path": str(csv_path), "task": "i2c"},
        })["result"]
        self.assertFalse(wave_resp["isError"])
        wave_data = json.loads(wave_resp["content"][0]["text"])
        self.assertEqual(wave_data["address_acks"], ["0x50"])
        self.assertEqual(wave_data["transactions"][0]["data_bytes"], [{"hex": "0x12", "ack": True}])

        # 4. Fault knowledge base query
        kb_resp = self._rpc("tools/call", {
            "name": "lookup_fault_knowledge",
            "arguments": {"symptom": "I2C 死锁 SDA 被拉低"},
        })["result"]
        self.assertFalse(kb_resp["isError"])
        kb_data = json.loads(kb_resp["content"][0]["text"])
        self.assertEqual(kb_data["matches"][0]["id"], "PHY_I2C_BUS_LOCKUP_SDA_LOW")

    def test_allowed_root_jail_blocks_traversal(self):
        jailed = BoardAgentMcpServer(allowed_root=self.tmp)
        try:
            resp = jailed.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "load_eda_project", "arguments": {"path": str(STM)}},
            })
            self.assertTrue(resp["result"]["isError"])
            self.assertIn("安全限制", resp["result"]["content"][0]["text"])
        finally:
            jailed.close()

    def test_stdio_transport_both_line_and_lsp_framing(self):
        # Test Content-Length framing in-process via serve()
        req = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode("utf-8")
        in_buf = io.BytesIO(f"Content-Length: {len(req)}\r\n\r\n".encode("ascii") + req)
        out_buf = io.BytesIO()
        self.assertEqual(serve(self.server, in_buf, out_buf), 0)
        raw_out = out_buf.getvalue().decode("utf-8")
        self.assertTrue(raw_out.startswith("Content-Length: "))
        body = raw_out.split("\r\n\r\n", 1)[1]
        self.assertEqual(json.loads(body), {"jsonrpc": "2.0", "id": 7, "result": {}})

        # Real subprocess newline-delimited MCP stdio smoke test
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "lookup_fault_knowledge", "arguments": {"query": "MLCC 偏压", "limit": 1}}},
        ]
        stdin_payload = "\n".join(json.dumps(m, ensure_ascii=False) for m in messages) + "\n"
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "board_agent.mcp_server"],
            input=stdin_payload.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(ROOT),
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        lines = [ln for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0])["id"], 1)
        second = json.loads(lines[1])
        self.assertEqual(second["id"], 2)
        self.assertFalse(second["result"]["isError"])
        self.assertIn("PHY_MLCC_DC_BIAS", second["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
