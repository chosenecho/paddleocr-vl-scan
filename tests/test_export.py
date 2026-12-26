from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hypothesis import given, strategies as st
import pymupdf

from book_quality.artifacts import _output_digest
from book_quality.exporter import export_book, ExportError, verify_export, publish_export
from book_quality.rag import chunks, chunk_record, Markdown, rewrite_page
from main import scan_single_pdf
from splitter import PYMUPDF_LOCK
from test_scan_workflow import _MockAutoDlClient


def readlines(path):
    return [json.loads(s) for s in path.read_text(encoding="utf8").splitlines()]


def snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


class Exports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)/"book"
        self.dest = self.root/"export"
        self.source = Path(tmp.name)/"物理.pdf"
        self.enterContext(redirect_stdout(io.StringIO()))

    def fixture(self):
        pages = self.root/"pages"
        pages.mkdir(parents=True)
        img = self.root/"imgs/part_01/fig.jpg"
        img.parent.mkdir(parents=True)
        img.write_bytes(b"asset bytes")
        texts = ["示例 ![图](imgs/part_01/fig.jpg)\n\n$$\na=b\n",
                 "c+d\n$$\n\n第二段\n\n<table>\n\n<tr><td>值</td></tr>\n</table>\n",
                 "", "a\n\n```python\n\nx = 2\n\n```\n\n|x|y|\n|---|---|\n|2|3|\n"]
        for number, text in enumerate(texts, 7):
            (pages/f"page_{number:04d}.md").write_text(text, encoding="utf8")
        (self.root/"document.md").write_text("\n\n".join(t.strip() for t in texts if t.strip())+"\n", encoding="utf8")
        report = dict(sourcePdf="C:\\private\\物理.pdf", sourceKey="private", fileSizeBytes=10,
                      fileMtimeNs=42, configHash="config", modelIdentity={"pipeline": "v1.8"},
                      preQuality={"issues": [dict(code="LOW_DPI", pages=[2, 8])]},
                      plans=[dict(logical_start_page=7, logical_end_page=8),
                             dict(logical_start_page=9, logical_end_page=10)],
                      merge=dict(totalMergedPages=4, boundaryChecks=[]), outputDigest=_output_digest(self.root),
                      toc=[[1, "光学", 2], [2, "实验", 7], [1, "附录", 10]])
        (self.root/"report.json").write_text(json.dumps(report), encoding="utf8")
        return report

    def test_offline_repeat_and_references(self):
        self.fixture()
        with patch("requests.Session.request", side_effect=AssertionError("network access")):
            export_book(self.root, limit=8)
            original = snapshot(self.dest)
            export_book(self.root, limit=8)
            self.assertEqual(snapshot(self.dest), original)
        verify_export(self.dest)
        pages = readlines(self.dest/"rag/pages.jsonl")
        parts = readlines(self.dest/"rag/chunks.jsonl")
        self.assertEqual([p["page"] for p in pages], [7, 8, 9, 10])
        self.assertEqual(pages[0]["sections"], ["光学", "实验"])
        self.assertEqual(pages[-1]["sections"], ["附录"])
        self.assertEqual(pages[1]["issues"], ["LOW_DPI"])
        self.assertEqual(pages[2]["issues"], ["EMPTY_OCR_PAGE"])
        self.assertFalse(any(b"private" in data for data in original.values()))
        self.assertIn("../images/part_01/fig.jpg", (self.dest/"pages/page_0007.md").read_text(encoding="utf8"))
        self.assertEqual((self.dest/pages[0]["images"][0]).read_bytes(), b"asset bytes")
        self.assertIn("(images/part_01/fig.jpg)", (self.dest/"document.md").read_text(encoding="utf8"))
        for code in ["$$\na=b\n\n\nc+d\n$$", "<table>\n\n<tr><td>值</td></tr>\n</table>",
                     "```python\n\nx = 2\n\n```", "|x|y|\n|---|---|\n|2|3|"]:
            self.assertEqual(sum(code in part["text"] for part in parts), 1)
        cross = next(p for p in parts if "$$" in p["text"])
        self.assertEqual((cross["pageStart"], cross["pageEnd"]), (7, 8))

    def test_long_native_text_and_formula(self):
        for text in ["这是第一句。这里是第二句！这是第三句。", "The first sentence. The second sentence."]:
            page = dict(bookId="test", page=8, text=text, sections=[], issues=[], images=[])
            records = [chunk_record(block, i) for i, block in enumerate(chunks([page], 8))]
            self.assertGreater(len(records), 1)
            self.assertEqual("".join(r["text"] for r in records), text)
        for expr in [r"\[", r"\begin{align}"]:
            closer = r"\]" if expr == r"\[" else r"\end{align}"
            page["text"] = expr+"\nx=1\n\ny=2\n"+closer
            self.assertEqual(len(list(chunks([page], 1))), 1)

    def test_damaged_images_and_omitted_assets(self):
        report = self.fixture()
        (self.root/"imgs/part_01/fig.jpg").unlink()
        report.update(imageMode="none", outputDigest=_output_digest(self.root))
        (self.root/"report.json").write_text(json.dumps(report))
        export_book(self.root)
        page = readlines(self.dest/"rag/pages.jsonl")[0]
        self.assertEqual(page["images"], [])
        self.assertIn("IMAGES_OMITTED", page["issues"])
        self.assertNotIn("imgs/", page["text"])
        (self.dest/"pages/page_0007.md").write_text("bad")
        with self.assertRaises(ExportError):
            verify_export(self.dest)

    def test_separate_formats(self):
        self.fixture()
        for fmt in ("jsonl", "markdown"):
            dest = self.root.parent/fmt
            export_book(self.root, dest, fmt)
            verify_export(dest)
            self.assertEqual((dest/"document.md").exists(), fmt == "markdown")
            self.assertEqual((dest/"rag").exists(), fmt == "jsonl")
            self.assertTrue((dest/"quality/summary.md").exists())

    def test_foreign_and_changed_files_are_preserved(self):
        self.fixture()
        self.dest.mkdir()
        keep = self.dest/"notes"
        keep.write_text("mine")
        with self.assertRaises(ExportError):
            export_book(self.root)
        self.assertEqual(keep.read_text(), "mine")
        other = self.root.parent/"edited"
        export_book(self.root, other)
        (other/"document.md").write_text("manual")
        with self.assertRaises(ExportError):
            export_book(self.root, other)
        self.assertEqual((other/"document.md").read_text(), "manual")

    def test_corruption_and_rollback(self):
        report = self.fixture()
        export_book(self.root)
        before = snapshot(self.dest)
        with self.assertRaises(OSError):
            with publish_export(self.root, report, self.dest, "markdown"):
                raise OSError("commit failed")
        self.assertEqual(before, snapshot(self.dest))
        (self.root/"imgs/part_01/fig.jpg").unlink()
        with self.assertRaisesRegex(ExportError, "checksum"):
            export_book(self.root)
        report["outputDigest"] = _output_digest(self.root)
        with self.assertRaisesRegex(ExportError, "Missing"):
            with publish_export(self.root, report, self.dest):
                self.fail()
        self.assertEqual(before, snapshot(self.dest))

    def test_real_outline_and_preview(self):
        with PYMUPDF_LOCK, pymupdf.open() as doc:
            for _ in range(4):
                doc.new_page()
            doc.set_toc([[1, "Chapter", 1], [2, "Details", 3]])
            doc.save(self.source)
        scan_single_pdf(_MockAutoDlClient(), self.source, self.root, page_range=(2, 4))
        out = self.root/"preview_p2-4"/"export"
        verify_export(out)
        pages = readlines(out/"rag/pages.jsonl")
        self.assertEqual([r["page"] for r in pages], [2, 3, 4])
        self.assertEqual(pages[0]["sections"], ["Chapter"])
        self.assertEqual(pages[1]["sections"], ["Chapter", "Details"])
        self.assertFalse(self.dest.exists())

    def test_code_and_html_images(self):
        text = '`![demo](imgs/x)`\n\n```\n![demo](imgs/y)\n```\n<img src="./imgs/z.png">'
        root, local, images = rewrite_page(text, Markdown(), lambda path: "images/"+path[5:])
        self.assertEqual(images, ["images/z.png"])
        self.assertIn("imgs/x", root)
        self.assertIn("imgs/y", local)
        self.assertIn('src="../images/z.png"', local)

    @given(st.lists(st.text(max_size=120), min_size=1, max_size=6), st.integers(1, 80))
    def test_chunk_offsets_are_lossless(self, texts, limit):
        rows = [dict(page=i, text=text, sections=[], issues=[], images=[], bookId="b")
                for i, text in enumerate(texts, 1)]
        restored = [""] * len(texts)
        for number, block in enumerate(chunks(rows, limit), 1):
            item = chunk_record(block, number)
            for ref in item["sources"]:
                index = ref["page"] - 1
                self.assertEqual(len(restored[index]), ref["start"])
                restored[index] += texts[index][ref["start"]:ref["end"]]
        self.assertEqual(restored, texts)
