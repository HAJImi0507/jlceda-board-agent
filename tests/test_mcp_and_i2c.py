import base64
import io
import json
import math
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image

from board_agent.evidence import capture, parse_csv_table, summarize_wave
from board_agent.intake import review, wave
from board_agent.mcp_server import BoardAgentMcpServer, serve
from board_agent.session import SessionStore
from board_agent.tools import EvidenceStore, ToolBox, ToolError

ROOT = Path(__file__).resolve().parent.parent
STM = ROOT / "参考工程/STM32F103C8T6-Pro/ProPrj_STM32F103C8T6最小系统板pro_2026-12-07.epro"


def _synthesize_i2c_analog(frames, freq_hz=400_000, vdd=3.3, tau_s=80e-9,
                           sample_rate_hz=20_000_000, lead_idle_s=None, tail_idle_s=None):
    """Generate realistic analog SCL/SDA waveforms with RC exponential rise edges.

    ``frames`` is a list of ``(address_7bit, rw_bit, addr_ack, [(byte, ack), ...], repeated_next)``
    or 6-tuple with optional ``emit_stop`` bool (default ``not repeated_next``).
    For RC rise: ``t_r(30%-70%) = tau * ln(0.7 / 0.3) ≈ 0.8473 * tau``.
    """
    dt = 1.0 / sample_rate_hz
    half_period = 0.5 / freq_hz
    q_period = 0.25 / freq_hz
    segments = [(lead_idle_s if lead_idle_s is not None else 2 * half_period, 1, 1)]
    for idx, frame in enumerate(frames):
        if len(frame) == 6:
            addr, rw, addr_ack, data_list, repeated_next, emit_stop = frame
        else:
            addr, rw, addr_ack, data_list, repeated_next = frame
            emit_stop = not repeated_next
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
        if emit_stop:
            segments.append((q_period, 0, 0))
            segments.append((q_period, 1, 0))
            segments.append((2 * half_period, 1, 1))
    if tail_idle_s:
        segments.append((tail_idle_s, 1, 1))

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
    def test_rigol_sequence_start_increment_reconstruction_and_high_precision(self):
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

        # High offset Start=1000s + 1ns Increment must not collapse timestamps.
        hi_prec = (
            "X,CH1,Start,Increment,\n"
            "Sequence,Volt,1000.0,1.0e-9,\n"
            "0,3.30,\n"
            "1,3.31,\n"
            "2,3.29,\n"
        ).encode("utf-8")
        w_hp = summarize_wave(hi_prec)
        self.assertFalse(w_hp["missing_units"])
        self.assertEqual(w_hp["samples"], 3)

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

    def test_siglent_headerless_unit_row_preserves_plain_s_v_headers(self):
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

        # Plain CSV whose literal column headers are "s,V" must NOT be rewritten!
        plain_sv = b"s,V\n0.0,3.30\n0.1,3.32\n"
        t_plain = parse_csv_table(plain_sv)
        self.assertEqual(t_plain["headers"], ["s", "V"])

    def test_tektronix_side_by_side_and_partial_preamble_units(self):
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

        # Partial preamble: Horizontal Units in preamble + channel unit in header.
        partial = (
            "Model,TBS1102B\n"
            "Horizontal Units,ms\n"
            "TIME,CH1_V\n"
            "0.0,3.30\n"
            "1.0,3.35\n"
        ).encode("utf-8")
        w_part = summarize_wave(partial)
        self.assertFalse(w_part["missing_units"])

        # Side-by-side without unit keys must still trigger missing_units (no guessing).
        without_units = (
            "Record Length,3,,0.0,1.0\n"
            "Trigger Point,0,,1.0,2.0\n"
            ",,,2.0,3.0\n"
        ).encode("utf-8")
        w2 = wave(without_units)
        self.assertTrue(w2["missing_units"])

    def test_keysight_pulseview_and_semicolon_csv_malformed_row_rejected(self):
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

        # Semicolon-delimited normal CSV with a missing-timestamp "; 3.30" row MUST raise, not drop!
        bad_semi = b"time_s;ch_V\n0.0;3.30\n; 3.31\n0.2;3.29\n"
        with self.assertRaises(ValueError):
            summarize_wave(bad_semi)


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

    def test_i2c_fast_mode_protocol_decode_no_false_trailing_bits_and_read_nack(self):
        times, scl, sda = _synthesize_i2c_analog(
            frames=[
                (0x3C, 0, True, [(0xA5, True)], True),   # Write 0xA5 + Repeated START
                (0x3C, 1, True, [(0x5A, False)], False),  # Read 0x5A + normal end NACK + STOP
            ],
            freq_hz=400_000,
            tau_s=100e-9,
            sample_rate_hz=20_000_000,
        )
        lines = ["time_us,SCL_V,SDA_V"]
        for t, s, d in zip(times, scl, sda):
            lines.append(f"{t * 1e6:.4f},{s:.4f},{d:.4f}")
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
        self.assertEqual(res["write_data_nacks"], [])
        self.assertEqual(res["read_final_nacks"], 1)
        # Clean STOP & Repeated-START frames must NOT have spurious trailing_bits!
        self.assertNotIn("trailing_bits", res["transactions"][0])
        self.assertNotIn("trailing_bits", res["transactions"][1])
        self.assertTrue(res["transactions"][1]["data_bytes"][0]["normal_read_end_nack"])

    def test_secondary_channel_missing_units_and_conflict_strictly_enforced(self):
        # SDA has NO unit -> must return missing_units (never inherit V from SCL_V!).
        raw = "time_us,SCL_V,SDA\n0,3.3,3.3\n1,3.3,0.0\n2,0.0,0.0\n"
        res = self._run_tool("sec_missing.csv", raw, task="i2c")
        self.assertIn("missing_units", res)
        self.assertTrue(any(m["field"] == "secondary_unit" for m in res["missing_units"]))

        # SDA_mV conflicts with explicit secondary_unit="V" -> ToolError!
        raw_conflict = "time_us,SCL_V,SDA_mV\n0,3.3,3300\n1,3.3,0\n2,0.0,0\n"
        with self.assertRaises(ToolError):
            self._run_tool("sec_conflict.csv", raw_conflict, task="i2c", secondary_unit="V")

        # Duplicate channel or time column as secondary_channel -> ToolError!
        with self.assertRaises(ToolError):
            self._run_tool("dup_ch.csv", raw, channel="SCL_V", secondary_channel="SCL_V", task="i2c")
        with self.assertRaises(ToolError):
            self._run_tool("time_ch.csv", raw, channel="SCL_V", secondary_channel="time_us", task="i2c")

    def test_multi_bus_pairing_and_sparse_burst_detection(self):
        # Brief 100 us I2C transaction inside a long 4 ms idle-high window (<3% low samples!)
        times, scl, sda = _synthesize_i2c_analog(
            frames=[(0x48, 0, True, [(0x01, True)], False)],
            freq_hz=100_000,
            tau_s=120e-9,
            sample_rate_hz=2_000_000,
            lead_idle_s=0.002,
            tail_idle_s=0.002,
        )
        # Put bus 2 SDA before bus 1 SDA to verify bus-number matching!
        lines = ["time_us,SCL1_V,SDA2_V,SDA1_V"]
        for t, s, d in zip(times, scl, sda):
            lines.append(f"{t * 1e6:.3f},{s:.4f},3.3000,{d:.4f}")
        res = self._run_tool("sparse_multibus.csv", "\n".join(lines) + "\n")
        self.assertEqual(res["task"], "i2c")
        self.assertEqual(res["scl_channel"], "SCL1_V")
        self.assertEqual(res["sda_channel"], "SDA1_V")
        self.assertEqual(res["address_acks"], ["0x48"])
        self.assertFalse(res["bus_stuck_low"])

    def test_undersampled_rise_time_not_flagged_as_slow_rise_violation(self):
        # Coarse 250 kS/s (4 us interval) on 25 kHz I2C -> edge crosses in 1 sample (<2*dt)
        times, scl, sda = _synthesize_i2c_analog(
            frames=[(0x50, 0, True, [], False)],
            freq_hz=25_000,
            tau_s=50e-9,
            sample_rate_hz=250_000,
        )
        lines = ["time_us,SCL_V,SDA_V"]
        for t, s, d in zip(times, scl, sda):
            lines.append(f"{t * 1e6:.3f},{s:.4f},{d:.4f}")
        res = self._run_tool("coarse_i2c.csv", "\n".join(lines) + "\n", task="i2c")
        self.assertTrue(res.get("rise_time_resolution_limited"))
        self.assertTrue(res.get("rise_time_unverifiable"))
        self.assertFalse(res.get("slow_rise_time"))

    def test_i2c_scl_stuck_low_does_not_suggest_9_clocks_and_write_nack_flagged(self):
        # SCL stuck low (0.04V), SDA idle high (3.3V)
        rows = ["time_us,SCL_V,SDA_V"] + [f"{i * 10},0.04,3.30" for i in range(40)]
        raw_scl_low = ("\n".join(rows) + "\n").encode("utf-8")
        store = SessionStore(self.path / "s_scl")
        out = review({
            "description": "I2C SCL 被拉低",
            "mode": "offline",
            "files": [{"name": "scl_low.csv", "data": base64.b64encode(raw_scl_low).decode("ascii")}],
        }, session_store=store)
        first_check = out["report"]["checks"][0]
        self.assertTrue(first_check["id"].startswith("check_i2c_scl_low_"))
        self.assertNotIn("9 个恢复", first_check["instruction"])

        # Write-data NACK + missing STOP must NOT fall into normal healthy branch!
        ts, scl, sda = _synthesize_i2c_analog(
            frames=[(0x50, 0, True, [(0xFF, False)], False, False)],
            freq_hz=100_000, tau_s=100e-9, sample_rate_hz=4_000_000,
        )
        raw_wn = ("time_us,SCL_V,SDA_V\n" + "\n".join(
            f"{t * 1e6:.3f},{s:.4f},{d:.4f}" for t, s, d in zip(ts, scl, sda)) + "\n").encode("utf-8")
        store2 = SessionStore(self.path / "s_wn")
        out2 = review({
            "description": "EEPROM 写入失败",
            "mode": "offline",
            "files": [{"name": "write_nack.csv", "data": base64.b64encode(raw_wn).decode("ascii")}],
        }, session_store=store2)
        labels = [h["location"]["label"] for h in out2["report"]["hypotheses"]]
        self.assertTrue(any("写数据字节 NACK" in lb for lb in labels))
        self.assertTrue(any("缺少 STOP" in lb for lb in labels))

    def test_multiple_i2c_waveforms_have_unique_check_ids_and_persisted_channels(self):
        ts1, scl1, sda1 = _synthesize_i2c_analog(
            [(0x68, 0, False, [], False)], freq_hz=400_000, tau_s=100e-9, sample_rate_hz=20_000_000)
        ts2, scl2, sda2 = _synthesize_i2c_analog(
            [(0x69, 0, False, [], False)], freq_hz=400_000, tau_s=100e-9, sample_rate_hz=20_000_000)
        raw1 = ("time_us,SCL_V,SDA_V\n" + "\n".join(
            f"{t * 1e6:.4f},{s:.4f},{d:.4f}" for t, s, d in zip(ts1, scl1, sda1)) + "\n").encode("utf-8")
        raw2 = ("time_us,SCL_V,SDA_V\n" + "\n".join(
            f"{t * 1e6:.4f},{s:.4f},{d:.4f}" for t, s, d in zip(ts2, scl2, sda2)) + "\n").encode("utf-8")
        store = SessionStore(self.path / "s_multi")
        out = review({
            "description": "两路 I2C 均无应答",
            "mode": "offline",
            "files": [
                {"name": "bus1.csv", "data": base64.b64encode(raw1).decode("ascii")},
                {"name": "bus2.csv", "data": base64.b64encode(raw2).decode("ascii")},
            ],
        }, session_store=store)
        check_ids = [c["id"] for c in out["report"]["checks"]]
        self.assertEqual(len(check_ids), len(set(check_ids)))
        # Evidence cards persist CSV channels for session restoration!
        csv_cards = [e for e in out["evidence"] if e.get("kind") == "csv"]
        self.assertEqual(len(csv_cards), 2)
        self.assertTrue(all(len(c.get("detail", {}).get("channels", [])) == 2 for c in csv_cards))

    def test_transaction_truncation_prioritizes_anomalous_frames(self):
        # 21 normal ACK frames + 1 NACK frame at the end (index 21) -> must keep anomalous frame!
        frames = [(0x50, 0, True, [], False) for _ in range(21)] + [(0x68, 0, False, [], False)]
        ts, scl, sda = _synthesize_i2c_analog(frames, freq_hz=400_000, tau_s=80e-9, sample_rate_hz=10_000_000)
        lines = ["time_us,SCL_V,SDA_V"] + [f"{t * 1e6:.4f},{s:.4f},{d:.4f}" for t, s, d in zip(ts, scl, sda)]
        res = self._run_tool("many_tx.csv", "\n".join(lines) + "\n", task="i2c")
        self.assertTrue(res["transactions_truncated"])
        self.assertEqual(res["transaction_count"], 22)
        self.assertEqual(res["retained_transactions"], 20)
        self.assertTrue(any(tx["address_7bit"] == "0x68" and tx["address_ack"] is False for tx in res["transactions"]))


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

    def test_zero_pil_stdlib_startup_in_clean_subprocess(self):
        """MCP server must start and run non-image tools even when PIL/fitz are absent."""
        blocker = (
            "import sys\n"
            "class _Block:\n"
            "    def find_spec(self, name, path, target=None):\n"
            "        if name == 'PIL' or name.startswith('PIL.') or name == 'fitz':\n"
            "            raise ModuleNotFoundError(f'blocked {name}')\n"
            "sys.meta_path.insert(0, _Block())\n"
            "from board_agent.mcp_server import main\n"
            "raise SystemExit(main([]))\n"
        )
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "lookup_fault_knowledge", "arguments": {"query": "MLCC 偏压", "limit": 1}}},
        ]
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", blocker],
            input=("\n".join(json.dumps(m, ensure_ascii=False) for m in msgs) + "\n").encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(ROOT), timeout=15, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
        out_lines = [json.loads(ln) for ln in proc.stdout.decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(out_lines), 2)
        self.assertFalse(out_lines[1]["result"]["isError"])

    def test_zip_project_merge_idempotency_and_failed_call_atomicity(self):
        # Wrap STM32 .epro into a .zip and load via MCP
        zip_path = self.tmp / "stm32_bundle.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.write(STM, arcname=STM.name)
        loaded = self._rpc("tools/call", {
            "name": "load_eda_project", "arguments": {"path": str(zip_path)},
        })["result"]
        self.assertFalse(loaded["isError"])
        u1_before = json.loads(self._rpc("tools/call", {
            "name": "query_components", "arguments": {"designator": "U1"},
        })["result"]["content"][0]["text"])
        # Re-merging same archive must be idempotent (no duplicate ambiguous U1)
        merged = self._rpc("tools/call", {
            "name": "load_eda_project", "arguments": {"path": str(zip_path), "merge": True},
        })["result"]
        self.assertFalse(merged["isError"])
        u1_after = json.loads(self._rpc("tools/call", {
            "name": "query_components", "arguments": {"designator": "U1"},
        })["result"]["content"][0]["text"])
        self.assertEqual(len(u1_after["matches"]), len(u1_before["matches"]))
        self.assertTrue(all(not m.get("ambiguous") for m in u1_after["matches"]))

        # Failed load (empty zip) must NOT wipe existing self.ir!
        empty_zip = self.tmp / "empty.zip"
        with zipfile.ZipFile(empty_zip, "w") as zf:
            zf.writestr("readme.txt", "no eda files")
        fail = self._rpc("tools/call", {
            "name": "load_eda_project", "arguments": {"path": str(empty_zip)},
        })["result"]
        self.assertTrue(fail["isError"])
        self.assertIsNotNone(self.server.ir)

        # Trace real net to verify topology tool works end-to-end
        topo = json.loads(self._rpc("tools/call", {
            "name": "trace_net_topology", "arguments": {"net_name": "PA9_TX"},
        })["result"]["content"][0]["text"])
        self.assertTrue(topo["found"])

    def test_immutable_evidence_snapshot_survives_external_file_overwrite(self):
        csv_path = self.tmp / "scope.csv"
        csv_path.write_text("time_ms,vout_V\n0,3.30\n1,3.32\n2,3.28\n", encoding="utf-8")
        reg = json.loads(self._rpc("tools/call", {
            "name": "load_evidence_file", "arguments": {"path": str(csv_path)},
        })["result"]["content"][0]["text"])
        orig_sha = reg["sha256"]
        eid = reg["evidence_id"]

        # External scope overwrites the file on disk with completely different voltage!
        csv_path.write_text("time_ms,vout_V\n0,0.10\n1,0.12\n2,0.08\n", encoding="utf-8")
        res = json.loads(self._rpc("tools/call", {
            "name": "analyze_waveform", "arguments": {"evidence_id": eid, "task": "dc"},
        })["result"]["content"][0]["text"])
        self.assertEqual(res["sha256"], orig_sha)
        self.assertAlmostEqual(res["mean_V"], 3.30, places=2)

    def test_roi_tool_returns_mcp_image_content_block(self):
        img_path = self.tmp / "board.png"
        Image.new("RGB", (120, 80), color=(20, 140, 120)).save(img_path)
        res = self._rpc("tools/call", {
            "name": "inspect_image_roi",
            "arguments": {"file_path": str(img_path), "x1": 0.1, "y1": 0.1,
                          "x2": 0.6, "y2": 0.6, "reason": "检查焊点"},
        })["result"]
        self.assertFalse(res["isError"])
        self.assertEqual(len(res["content"]), 2)
        self.assertEqual(res["content"][0]["type"], "text")
        self.assertEqual(res["content"][1]["type"], "image")
        self.assertEqual(res["content"][1]["mimeType"], "image/jpeg")
        self.assertTrue(len(base64.b64decode(res["content"][1]["data"])) > 100)

    def test_allowed_root_blocks_direct_and_directory_symlink_escape(self):
        jailed = BoardAgentMcpServer(allowed_root=self.tmp)
        try:
            # Direct out-of-root file
            resp = jailed.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "load_eda_project", "arguments": {"path": str(STM)}},
            })
            self.assertTrue(resp["result"]["isError"])
            self.assertIn("安全限制", resp["result"]["content"][0]["text"])

            # Simulated symlink inside allowed directory pointing outside root
            proj_dir = self.tmp / "proj_dir"
            proj_dir.mkdir()
            fake_link = proj_dir / "escape.epro"
            fake_link.write_bytes(b"placeholder")
            orig_resolve = Path.resolve

            def fake_resolve(p):
                if p.name == "escape.epro":
                    return STM.resolve()
                return orig_resolve(p)

            with mock.patch.object(Path, "resolve", fake_resolve):
                resp2 = jailed.handle_message({
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "load_eda_project", "arguments": {"path": str(proj_dir)}},
                })
            self.assertTrue(resp2["result"]["isError"])
            self.assertIn("安全限制", resp2["result"]["content"][0]["text"])
        finally:
            jailed.close()

    def test_jsonrpc_strict_validation_notifications_batches_and_framing(self):
        # 1. Invalid notification (no id) must produce NO response
        self.assertIsNone(self.server.handle_message({"jsonrpc": "2.0", "method": "tools/call", "params": {}}))
        self.assertIsNone(self.server.handle_message({"jsonrpc": "2.0", "method": "ping", "params": False}))
        # 2. Request WITH id calling notifications/* must return -32601 (never hang)
        n_err = self._rpc("notifications/initialized", req_id=9)
        self.assertEqual(n_err["error"]["code"], -32601)
        # 3. Non-dict params (False / 0 / []) -> -32602
        self.assertEqual(self._rpc("ping", params=False, req_id=10)["error"]["code"], -32602)
        # 4. Batch request processes each item and omits notifications
        batch_out = self.server.handle_message([
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ])
        self.assertEqual(len(batch_out), 2)
        self.assertEqual([r["id"] for r in batch_out], [1, 2])
        # 5. Mutually exclusive file_path + evidence_id, invalid task, empty window
        csv_path = self.tmp / "w.csv"
        csv_path.write_text("time_ms,v_V\n0,3.3\n1,3.3\n", encoding="utf-8")
        err_both = self._rpc("tools/call", {
            "name": "analyze_waveform",
            "arguments": {"file_path": str(csv_path), "evidence_id": "E1"},
        })["result"]
        self.assertTrue(err_both["isError"])
        err_task = self._rpc("tools/call", {
            "name": "analyze_waveform",
            "arguments": {"file_path": str(csv_path), "task": "bogus"},
        })["result"]
        self.assertTrue(err_task["isError"])
        self.assertEqual(len(self.server.store.items), 0)  # Rolled back on failure!

        # 6. Framing: Content-Length negative length + UTF-8 byte length + JSON null does not exit serve()
        utf8_req = json.dumps({
            "jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": "lookup_fault_knowledge", "arguments": {"query": "I2C 死锁", "limit": 1}},
        }, ensure_ascii=False).encode("utf-8")
        stream_bytes = (
            b"Content-Length: -1\r\n\r\n"
            + f"Content-Length: {len(utf8_req)}\r\n\r\n".encode("ascii") + utf8_req
        )
        out_buf = io.BytesIO()
        self.assertEqual(serve(self.server, io.BytesIO(stream_bytes), out_buf), 0)
        raw_out = out_buf.getvalue()
        # Parse LSP frames properly by Content-Length byte count (exact UTF-8 byte verification!).
        frames = []
        pos = 0
        while pos < len(raw_out):
            sep = raw_out.index(b"\r\n\r\n", pos)
            hdr = raw_out[pos:sep].decode("ascii")
            self.assertTrue(hdr.startswith("Content-Length: "))
            nbytes = int(hdr.split(":", 1)[1].strip())
            body = raw_out[sep + 4:sep + 4 + nbytes]
            self.assertEqual(len(body), nbytes)
            frames.append(json.loads(body.decode("utf-8")))
            pos = sep + 4 + nbytes
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0]["error"]["code"], -32700)
        self.assertFalse(frames[1]["result"]["isError"])

        # JSON null on line stream returns -32600 and continues to handle subsequent ping!
        line_in = io.BytesIO(b'null\n{"jsonrpc":"2.0","id":11,"method":"ping"}\n')
        line_out = io.BytesIO()
        self.assertEqual(serve(self.server, line_in, line_out), 0)
        out_msgs = [json.loads(ln) for ln in line_out.getvalue().decode("utf-8").splitlines() if ln.strip()]
        self.assertEqual(out_msgs[0]["error"]["code"], -32600)
        self.assertEqual(out_msgs[1], {"jsonrpc": "2.0", "id": 11, "result": {}})


if __name__ == "__main__":
    unittest.main()
