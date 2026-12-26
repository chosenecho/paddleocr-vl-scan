import argparse
import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from hypothesis import given, settings, strategies as st
import pymupdf
import requests

from book_quality.routing import add_mode_arguments, inspect_page, precheck_exclusions, resolve_route, summarize_routes
from main import scan_single_pdf
from ocr_client import AutoDlOcrClient, ScanClientError, _detect_repetition_loop
from splitter import ChunkPlan, PYMUPDF_LOCK
from test_properties import identity

SHORT = "The apparatus measures light intensity across the spectrum."
LONG = SHORT + "\nThe relative intensity is obtained by comparing measurements."
CHINESE = ("我们在实验室中观察光线通过不同透明介质时发生的变化。\n"
           "为了准确描述实验现象，需要先记录仪器的位置和观察方向。\n"
           "接着改变光源的方向，比较每次观察得到的结果并整理记录。\n"
           "这些记录可以帮助我们理解光线在介质边界上的传播规律。")


class RoutingTests(unittest.TestCase):
    def test_arguments(self):
        parser = argparse.ArgumentParser()
        add_mode_arguments(parser)
        self.assertEqual(resolve_route(parser.parse_args([])), "full")
        for mode, route in [("quality", "full"), ("balanced", "hybrid"), ("economy", "economy")]:
            self.assertEqual(resolve_route(parser.parse_args(["--mode", mode])), route)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["--mode", "balanced", "--routing", "shadow"])

    @given(st.sampled_from([" = x", " 12", " x+y", " x/y", " f(x)", " a_b", " m^n", " [data]"]))
    @settings(deadline=None)
    def test_symbols_block_local_extraction(self, suffix):
        with PYMUPDF_LOCK, pymupdf.open() as doc:
            page = doc.new_page()
            page.insert_text((40, 60), LONG + suffix)
            self.assertIsNone(inspect_page(page, _detect_repetition_loop)[1])

    def test_complex_pages(self):
        with PYMUPDF_LOCK, pymupdf.open() as doc:
            for kind in ("hidden", "faint", "table", "columns", "script", "rotated", "noisy", "overprint"):
                with self.subTest(kind=kind):
                    page = doc.new_page(width=850, height=600)
                    page.insert_text((40, 60), LONG, render_mode=3 if kind == "hidden" else 0,
                                     fill_opacity=0.3 if kind == "faint" else 1)
                    if kind == "table":
                        page.draw_rect((30, 35, 450, 100))
                    if kind == "columns":
                        page.insert_text((460, 60), LONG)
                    if kind == "script":
                        page.insert_text((350, 55), "x", fontsize=7)
                    if kind == "rotated":
                        page.set_rotation(90)
                    if kind == "noisy":
                        page.insert_image(page.rect, stream=b"P5\n2 2\n255\n" + bytes([0, 255, 30, 153]))
                    if kind == "overprint":
                        page.insert_text((40, 60), LONG)
                    self.assertIsNone(inspect_page(page, _detect_repetition_loop)[1])

    def test_modes_and_original_page_numbers(self):
        with tempfile.TemporaryDirectory() as td:
            pdf = Path(td) / "book.pdf"
            with PYMUPDF_LOCK, pymupdf.open() as doc:
                for text in (LONG, SHORT, CHINESE, "", "x = 2", "x = 2"):
                    page = doc.new_page()
                    page.insert_text((40, 60), text, fontname="china-s" if text == CHINESE else "helv")
                doc.save(pdf)
            for route, actions in (("full", "rrrrrr"), ("shadow", "rrrrrr"),
                                   ("hybrid", "lrllrd"), ("economy", "llllrd")):
                with self.subTest(route=route):
                    client = AutoDlOcrClient(routing=route, batch_pages=6)
                    def post(body, **kwargs):
                        texts = [LONG, "mismatch", CHINESE, "", "x = 2", "x = 2"] if route == "shadow" else [
                            "remote" for _ in body["files"]]
                        return {"result": {"layoutParsingResults": [dict(markdown=dict(text=t)) for t in texts]}}, 1, 1
                    dest = Path(td) / "book.zip"
                    with patch.object(client, "_post_layout_parsing", side_effect=post):
                        _, _, bw = client.process_chunk_to_zip(pdf, dest, global_start_page=21)
                    routes = bw["pageRoutes"]
                    self.assertEqual([r["page"] for r in routes], list(range(21, 27)))
                    self.assertEqual([r["action"] for r in routes],
                                     [dict(l="local", d="reuse", r="remote")[c] for c in actions])
                    self.assertEqual(bw["remotePages"], actions.count("r"))
                    if "d" in actions:
                        self.assertEqual(routes[-1]["fromPage"], 25)
                        with zipfile.ZipFile(dest) as z:
                            self.assertEqual(z.read("doc_2.md").decode(), CHINESE)
                    if route == "shadow":
                        self.assertEqual(bw["shadowMatches"], 3)
                        self.assertEqual(routes[1]["candidateMode"], "economy")
                        self.assertFalse(routes[1]["match"])

    def test_precheck_overrides_and_cache(self):
        with tempfile.TemporaryDirectory() as td, redirect_stdout(io.StringIO()):
            pdf = Path(td) / "book.pdf"
            with PYMUPDF_LOCK, pymupdf.open() as doc:
                doc.new_page().insert_text((40, 60), LONG)
                doc.save(pdf)
            client = AutoDlOcrClient(routing="hybrid", model_identity=identity("v1.8"))
            profile = dict(preCheckedAt="today", fileSizeBytes=pdf.stat().st_size, status="done")
            def run():
                return scan_single_pdf(client, pdf, Path(td) / "out", book_profile=profile)
            reply = {"result": {"layoutParsingResults": [dict(markdown=dict(text="remote"))]}}
            with patch.object(client, "_post_layout_parsing", return_value=(reply, 1, 1)) as post:
                self.assertEqual(run()["chunks"][0]["bandwidth"]["localPages"], 1)
                post.assert_not_called()
                profile.update(visualOcrOnly=True)
                self.assertEqual(run()["chunks"][0]["bandwidth"]["pageRoutes"][0]["reason"], "precheck")
                post.assert_called_once()
                self.assertTrue(run()["skipped"])
            profile.update(issues=[dict(code="GARBLED_TEXT_LAYER", pages=[2])],
                           severePages={3}, minPixelsPages={5}, unwarpPages={6})
            self.assertEqual(precheck_exclusions(profile, 8), {2, 3, 5, 6})

    def test_shadow_summary_excludes_overlap(self):
        plans = [ChunkPlan(1, 4, 5, 4, 5, 0, "first"), ChunkPlan(2, 5, 6, 6, 6, 1, "second")]
        routes = [dict(page=p, action="remote", candidateMode=mode, match=False)
                  for p, mode in [(4, "balanced"), (5, "economy"), (6, "balanced")]]
        summary = summarize_routes(plans, [dict(bandwidth=dict(pageRoutes=r)) for r in [routes[:2], routes[1:]]])
        self.assertEqual(summary["actions"]["remote"], 3)
        self.assertEqual(summary["shadow"]["balanced"], dict(candidates=2, mismatches=[4, 6]))
        self.assertEqual(summary["shadow"]["economy"], dict(candidates=3, mismatches=[4, 5, 6]))

    def test_all_local_and_enhanced_override(self):
        with tempfile.TemporaryDirectory() as td:
            pdf, dest = Path(td) / "book.pdf", Path(td) / "out.zip"
            with PYMUPDF_LOCK, pymupdf.open() as doc:
                doc.new_page().insert_text((40, 60), LONG)
                doc.new_page()
                doc.save(pdf)
            client = AutoDlOcrClient(routing="economy")
            with patch.object(client, "_post_layout_parsing", side_effect=ScanClientError("remote")) as post:
                _, _, bw = client.process_chunk_to_zip(pdf, dest)
                self.assertEqual((bw["localPages"], bw["batches"]), (2, 0))
                post.assert_not_called()
                with self.assertRaisesRegex(ScanClientError, "remote"):
                    client.process_chunk_to_zip(pdf, dest, optional_payload={"minPixels": 2000000})
                self.assertEqual(len(post.call_args.args[0]["files"]), 2)

    def test_economy_limits_attempts_across_nodes(self):
        client = AutoDlOcrClient(base_urls=["http://a", "http://b", "http://c"], routing="economy")
        with patch.object(requests.Session, "post", side_effect=requests.Timeout()) as post, redirect_stdout(io.StringIO()):
            with self.assertRaises(ScanClientError):
                client._post_layout_parsing({}, context="test", retries=5)
            self.assertEqual(post.call_count, 2)
