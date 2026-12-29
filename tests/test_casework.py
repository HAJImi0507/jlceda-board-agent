"""User marks are not evidence. Waveform review only opens retained CSV captures."""
import tempfile
import unittest

from board_agent.casework import checklist_marks, mark_check, retained_csv
from board_agent.session import SessionStore


class CaseworkTests(unittest.TestCase):
    def setUp(self):
        path = self.enterContext(tempfile.TemporaryDirectory())
        self.store = SessionStore(path)
        self.session = self.store.create()
        row = self.session.new_round("readings")
        row["report"] = {"checks": [{"id":"measure_en"}]}
        self.raw = b"time_us,EN_V\n0,2\n10,3"
        self.record = self.session.attach("trace.CSV", self.raw)
        self.digest = self.record["sha256"]
        row["evidence"] = [{"id":"E1","kind":"csv","sha256":self.digest}]
        self.session.save()
        self.request = {"session_id": self.session.id, "round": 1, "sha256": self.digest}

    def test_tick_undo_and_separate_rounds(self):
        self.session.new_round("another")["report"] = {"checks":[{"id":"measure_en"}]}
        self.session.save()
        state = self.session.path / "session.json"
        original = state.read_bytes()
        for index in (1, 2):
            mark_check(self.store, dict(self.request, round=index, checked=True, check_id="measure_en"))
        mark_check(self.store, dict(self.request, checked=False, check_id="measure_en"))
        self.assertEqual(checklist_marks(self.store.load(self.session.id)), {"2":["measure_en"]})
        self.assertEqual(state.read_bytes(), original)

    def test_invalid_marks_are_not_persisted(self):
        for fields in [dict(checked=True, check_id="not_here"), dict(checked=1, check_id="measure_en"),
                       dict(checked=True, check_id="measure_en", round=False)]:
            with self.assertRaises(ValueError):
                mark_check(self.store, {**self.request, **fields})
        self.assertEqual(checklist_marks(self.session), {})

    def test_read_retained_and_inherited_capture(self):
        self.assertEqual(retained_csv(self.store, self.request), self.raw)
        self.session.new_round("same CSV").update(report={"checks":[]},
                                                evidence=self.session.rounds[0]["evidence"])
        self.session.save()
        self.assertEqual(retained_csv(self.store, dict(self.request, round=2)), self.raw)

    def test_capture_must_belong_to_finished_round_and_have_correct_kind(self):
        for changes in [dict(round=2), dict(session_id=self.store.create().id),
                        dict(sha256=".."), dict(sha256="0"*64)]:
            with self.assertRaises(ValueError):
                retained_csv(self.store, {**self.request, **changes})
        for field, value in [("memory_only_shas",[self.digest]),
                             ("evidence",[{"kind":"firmware","sha256":self.digest}]),
                             ("report", None)]:
            session = self.store.load(self.session.id)
            session.current_round().update(self.session.current_round())
            session.current_round()["memory_only_shas"] = []
            session.current_round()[field] = value
            session.save()
            with self.assertRaises(ValueError):
                retained_csv(self.store, self.request)

    def test_inconsistent_missing_or_moved_bytes_are_rejected(self):
        blob = self.session.blob_path(self.digest)
        blob.write_bytes(b"test")
        with self.assertRaisesRegex(ValueError, "不一致"):
            retained_csv(self.store, self.request)
        blob.unlink()
        with self.assertRaises(ValueError):
            retained_csv(self.store, self.request)
        sibling = self.store.root / (self.digest+".csv")
        sibling.write_bytes(self.raw)
        self.session.state["blobs"][self.digest] = str(sibling)
        self.session.save()
        with self.assertRaises(ValueError):
            retained_csv(self.store, self.request)
