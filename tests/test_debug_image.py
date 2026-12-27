"""Crash-site recovery must be address-, image- and source-specific."""
import base64
import copy
import json
from pathlib import Path
import struct
import tempfile
import unittest

from board_agent.debug_image import DebugFormatError, parse_debug_image
from board_agent.intake import review
from board_agent.runtime import analyze_runtime_evidence, parse_symbol_map, resolve_address_in_maps
from board_agent.samples import bundle, replay
from board_agent.session import SessionStore
from board_agent.tools import EvidenceStore, ToolBox

CASE = Path(__file__).resolve().parents[1] / "examples/I"
ELF = (CASE / "pulse.elf").read_bytes()
SNAP = (CASE / "fault.snapshot.json").read_bytes()
PC = int(json.loads(SNAP)["registers"]["PC"], 0)


class DebugImageTests(unittest.TestCase):
    def parse(self, raw=ELF):
        return parse_debug_image("E2", "pulse.elf", raw)

    def test_actual_gcc_image_thumb_offset_and_exclusive_end(self):
        image = self.parse()
        self.assertEqual(image["gnu_build_id"], json.loads(SNAP)["build_id"])
        self.assertNotIn("Users", str(image))
        for address in [PC, PC | 1]:
            hit = resolve_address_in_maps(address, {"E2": image})
            self.assertEqual((hit["symbol"], hit["offset"], hit["line"], hit["source_file"]),
                             ("pulse_rate", 0x1A, 8, "pulse.c"))
        end = max(s["addr"] + s["size"] for s in image["symbols"])
        self.assertIsNone(resolve_address_in_maps(end, {"E2": image}))
        self.assertIsNone(resolve_address_in_maps(PC, {"E2": image, "E3": image}))

    def test_line_program_does_not_infer_across_gaps_or_ambiguity(self):
        image = self.parse()
        for rows in [[(PC - 8, PC, "f.c", 8, 0)],
                     [(PC, PC + 4, "f.c", 8, 0), (PC, PC + 4, "g.c", 3, 0)]]:
            image["rows"] = rows
            hit = resolve_address_in_maps(PC, {"E2": image})
            self.assertFalse(hit["source_line_available"])
            self.assertNotIn("line", hit)

    def test_stripped_line_table_keeps_function(self):
        raw = ELF.replace(b".debug_line\0", b".other_line\0")
        image = parse_symbol_map("E2", "TEST.AXF", raw)
        self.assertEqual(image["format"], "elf32")
        self.assertFalse(image["source_line_available"])
        self.assertTrue(image["notes"])
        hit = resolve_address_in_maps(PC, {"E2": image})
        self.assertEqual(hit["symbol"], "pulse_rate")
        self.assertNotIn("line", hit)

    def test_bad_section_table_and_unsupported_binary_keep_registers(self):
        bad = bytearray(ELF)
        struct.pack_into("<I", bad, 32, 0xfffffff0)
        for raw in (b"not a table", ELF[:100], bytes(bad), ELF[:4] + b"\x02" + ELF[5:]):
            with self.assertRaises(DebugFormatError):
                self.parse(raw)
            image = parse_symbol_map("E2", "bad.elf", raw)
            result = analyze_runtime_evidence("E1", "fault.snapshot.json", SNAP, symbol_maps={"E2": image})
            self.assertEqual(result["resolved_symbols"], [])
            self.assertTrue(result["symbol_notes"])
            self.assertEqual(result["cortex_m_fault"]["pc"], PC)

    def test_matching_build_selected_even_with_overlapping_files(self):
        right = self.parse()
        other = dict(right, gnu_build_id="ab" * 20)
        result = analyze_runtime_evidence("E1", "fault.snapshot.json", SNAP,
                                          symbol_maps={"B": other, "A": right})
        self.assertEqual(result["selected_maps"], ["A"])
        self.assertTrue(result["resolved_symbols"][0]["build_id_match"])
        for alternative in [other, dict(right, machine="RISC-V")]:
            result = analyze_runtime_evidence("E1", "fault.snapshot.json", SNAP,
                                              symbol_maps={"wrong": alternative})
            self.assertFalse(result["resolved_symbols"])
            self.assertFalse(result["map_vector_tables"])
            self.assertTrue(result["symbol_notes"])

    def test_release_name_is_not_a_matched_build_id(self):
        payload = json.loads(SNAP)
        payload["build_id"] = "release-3"
        result = analyze_runtime_evidence("E1", "fault.snapshot.json", json.dumps(payload).encode(),
                                          symbol_maps={"E2": self.parse()})
        self.assertFalse(result["resolved_symbols"][0]["build_id_match"])
        self.assertTrue(result["symbol_notes"])

    def test_desk_replays_and_does_not_claim_a_root_cause(self):
        a, b = replay("I")
        self.assertFalse(a["report"]["diagnostic"]["crash_sites"])
        self.assertNotIn("pulse_rate", a["markdown"])
        site = b["report"]["diagnostic"]["crash_sites"][0]
        self.assertEqual(site["source_id"], "E3")
        self.assertEqual(b["report"]["conclusion_status"], "hypothesis")
        self.assertIn("pulse.c:8", b["markdown"])
        self.assertIn("分母", b["report"]["checks"][0]["instruction"])
        self.assertIn("E3:8-8", b["software_snippets"])
        self.assertNotIn("counts / elapsed_ms", b["markdown"])

    def test_removed_or_mismatched_source_is_not_quoted(self):
        with tempfile.TemporaryDirectory() as tmp:
            sessions = SessionStore(tmp)
            files = bundle("I")["files"] + bundle("I", 2)["files"]
            wrong = copy.deepcopy(files)
            wrong[-1]["data"] = base64.b64encode(b"void other(void){}\n").decode()
            result = review({"files": wrong, "mode": "offline", "source": "synthetic"}, session_store=sessions)
            frame = result["report"]["diagnostic"]["crash_sites"][0]
            self.assertNotIn("source_id", frame)
            self.assertNotIn("E3:8-8", result["software_snippets"])
            image = next(c for c in result["evidence"] if c["name"] == "pulse.elf")
            removed = review({"session_id": result["session_id"], "mode": "offline",
                              "excluded_shas": [image["sha256"]]}, session_store=sessions)
            self.assertFalse(removed["report"]["diagnostic"]["crash_sites"])

    def test_memory_only_elf_and_code_are_not_in_session_or_model_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            sessions = SessionStore(tmp)
            result = review({"files": bundle("I")["files"] + bundle("I", 2)["files"],
                             "source": "synthetic", "mode": "offline", "memory_only_software": True},
                            session_store=sessions)
            self.assertEqual(len(result["memory_only_shas"]), 3)
            self.assertNotIn("software_snippets", sessions.load(result["session_id"]).rounds[0])
            for f in Path(tmp).rglob("*"):
                if f.is_file():
                    self.assertNotIn(b"counts / elapsed_ms", f.read_bytes())
                    self.assertNotIn(ELF[:40], f.read_bytes())
            store = EvidenceStore()
            store.add({"id": "E2", "kind": "symbol_map", "name": "pulse.elf", "raw": ELF})
            store.add({"id": "E1", "kind": "register_snapshot", "name": "fault.snapshot.json", "raw": SNAP})
            box = ToolBox(store=store)
            exposed = box.analyze_runtime(evidence_id="E1")
            self.assertNotIn("line_count", box.evidence_context()["E2"])
            self.assertNotIn(".debug_line", json.dumps(exposed))
            self.assertNotIn("sample_window", json.dumps(exposed))
