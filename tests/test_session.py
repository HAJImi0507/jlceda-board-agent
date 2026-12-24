import base64
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image
import pymupdf

from board_agent.__main__ import diagnose, load
from board_agent.intake import extract, prepare, uploads
from board_agent.session import SessionStore

ROOT = Path(__file__).resolve().parent.parent


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = SessionStore(Path(self.dir.name))

    def tearDown(self):
        self.dir.cleanup()

    def test_same_name_in_two_rounds_never_overwrites(self):
        session = self.store.create()
        session.new_round("第一轮")
        first = session.attach("board.jpg", b"first-image")
        session.new_round("第二轮")
        second = session.attach("board.jpg", b"second-image")
        self.assertNotEqual(first["stored"], second["stored"])
        self.assertTrue((session.path / "R1-board.jpg").is_file())
        self.assertTrue((session.path / "R2-board.jpg").is_file())
        self.assertEqual((session.path / "R1-board.jpg").read_bytes(), b"first-image")
        self.assertEqual((session.path / "R2-board.jpg").read_bytes(), b"second-image")

    def test_identical_uploads_are_deduplicated_by_sha256(self):
        session = self.store.create()
        session.new_round("第一轮")
        first = session.attach("tx.csv", b"same-bytes")
        session.new_round("第二轮")
        second = session.attach("tx.csv", b"same-bytes")
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertEqual(len(list((session.path / "blobs").iterdir())), 1)

    def test_state_survives_a_reload(self):
        session = self.store.create()
        session.new_round("第一轮")
        session.attach("board.jpg", b"x")
        session.save()
        reloaded = self.store.load(session.id)
        self.assertEqual(len(reloaded.rounds), 1)
        self.assertEqual(reloaded.rounds[0]["attachments"][0]["name"], "board.jpg")

    def test_retest_is_bound_to_the_capture_hash(self):
        session = self.store.create()
        session.bind_retest("tx", "sha-a", {"rx_hex": "55 55 55"})
        self.assertIsNotNone(session.retest("tx", "sha-a"))
        self.assertIsNone(session.retest("tx", "sha-b"))
        self.assertTrue(session.stale_retest())


class RetestBindingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.folder = Path(self.dir.name)
        self.case = load(ROOT / "examples/B/case.json")
        self.case["project"] = str((ROOT / "examples/B" / self.case["project"]).resolve())
        (self.folder / "case.json").write_text(json.dumps(self.case), encoding="utf-8")
        (self.folder / "tx.csv").write_bytes((ROOT / "examples/B/tx.csv").read_bytes())
        (self.folder / "followup.json").write_text(
            json.dumps(load(ROOT / "examples/B/followup.json")), encoding="utf-8")
        (self.folder / "retest.json").write_text(
            json.dumps(load(ROOT / "examples/B/retest.json")), encoding="utf-8")

    def tearDown(self):
        self.dir.cleanup()

    def test_retest_completes_with_the_original_capture(self):
        report = diagnose(self.folder / "case.json",
                          [self.folder / "followup.json", self.folder / "retest.json"], True)
        self.assertEqual(report["next"]["id"], "complete")
        self.assertEqual(report["retest_binding"]["capture"], "tx")
        self.assertEqual(report["retest_binding"]["sha256"],
                         report["evidence"]["tx"]["sha256"])

    def test_replacing_the_capture_invalidates_the_old_retest(self):
        replacement = dict(self.case["captures"]["tx"])
        replacement["file"] = "tx2.csv"
        (self.folder / "tx2.csv").write_text(
            "time_us,tx\n" + "\n".join(
                f"{i*10.4:.1f},{1 if (i // 10) % 2 == 0 else 0}" for i in range(400)) + "\n",
            encoding="utf-8")
        (self.folder / "newtx.json").write_text(
            json.dumps({"case": "B", "source": "synthetic",
                        "captures": {"tx": replacement}}), encoding="utf-8")
        report = diagnose(self.folder / "case.json",
                          [self.folder / "followup.json", self.folder / "retest.json",
                           self.folder / "newtx.json"], True)
        self.assertNotEqual(report["next"]["id"], "complete")
        self.assertTrue(any("复测记录作废" in issue for issue in report["issues"]))
        self.assertNotIn("retest", report["evidence"])


class AttachmentTests(unittest.TestCase):
    def test_zip_keeps_design_waveform_photo_and_firmware(self):
        buffer = io.BytesIO()
        photo = io.BytesIO()
        Image.new("RGB", (40, 30)).save(photo, "PNG")
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("project/main.eprj3", '{"profile":{}}')
            archive.writestr("project/main.esch2", "source")
            archive.writestr("project/main.epcb2", "source")
            archive.writestr("data/tx.csv", "time_us,tx\n0,1\n1,0\n")
            archive.writestr("photos/board.png", photo.getvalue())
            archive.writestr("fw/main.ioc", "PA9.Signal=USART1_TX\n")
            archive.writestr("docs/readme.docx", b"binary")
            archive.writestr("notes.txt", "hello")
        files = uploads([{"name": "bundle.zip",
                          "data": base64.b64encode(buffer.getvalue())}])
        suffixes = {Path(name).suffix.lower() for name, _ in files}
        self.assertEqual(suffixes, {".eprj3", ".esch2", ".epcb2", ".csv", ".png",
                                    ".ioc", ".txt"})
        self.assertEqual(files.skipped, ["bundle.zip/docs/readme.docx"])

    def test_unknown_extension_is_refused(self):
        with self.assertRaises(ValueError):
            uploads([{"name": "a.exe", "data": base64.b64encode(b"x")}])

    def test_each_pdf_gets_its_own_pages(self):
        with pymupdf.open() as doc:
            doc.new_page()
            doc.new_page().insert_text((20, 50), "second page of first file")
            first = doc.tobytes()
        with pymupdf.open() as doc:
            doc.new_page().insert_text((20, 50), "only page of second file")
            second = doc.tobytes()
        files = [("a.pdf", first), ("b.pdf", second)]
        evidence, images, warnings = extract(
            "", files, "", None, {"a.pdf": "2", "b.pdf": "1"})
        labels = [i["name"] for i in images]
        self.assertEqual(labels, ["E1-P2", "E2-P1"])
        self.assertTrue(any("second page of first file" in str(e.get("detail"))
                            for e in evidence))
        self.assertTrue(warnings)

    def test_global_pages_apply_when_no_mapping_is_given(self):
        with pymupdf.open() as doc:
            doc.new_page()
            doc.new_page()
            first = doc.tobytes()
        _, images, _ = extract("", [("a.pdf", first)], "2")
        self.assertEqual([i["name"] for i in images], ["E1-P2"])

    def test_out_of_range_page_is_refused(self):
        with pymupdf.open() as doc:
            doc.new_page()
            first = doc.tobytes()
        with self.assertRaises(ValueError):
            extract("", [("a.pdf", first)], "5")

    def test_gbk_text_is_decoded_and_truncation_counts_characters(self):
        text = "串口日志 " + "甲" * 13000
        raw = text.encode("gb18030")
        _, _, warnings, store, _ = prepare("", [("log.txt", raw)], "")
        item = store.items["E1"]
        self.assertIn("串口日志", item["detail"])
        self.assertEqual(len(item["detail"]), 12000)
        self.assertTrue(any("按字符计" in w for w in warnings))

    def test_utf8_text_below_the_limit_has_no_warning(self):
        _, _, warnings, store, _ = prepare("", [("log.txt", "短文本".encode("utf-8"))], "")
        self.assertFalse([w for w in warnings if "按字符计" in w])
        self.assertEqual(store.items["E1"]["detail"], "短文本")


if __name__ == "__main__":
    unittest.main()
