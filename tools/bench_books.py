"""Time full PDF preflight, HTTP scanning, publication and a warm resume."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import statistics
import sys
import time

import pymupdf
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from book_quality.config import PipelineConfig
from book_quality.routing import add_mode_arguments, resolve_route, MODE_NAMES
from book_quality.pipeline import run_quality_pipeline
from db import get_book_ocr_profile
from main import scan_single_pdf
from ocr_client import AutoDlOcrClient, cluster_identity, _IMG_REF_RE


def synthetic(root):
    root.mkdir()
    prose = ("The apparatus measures light intensity across the spectrum.\n"
             "The relative intensity is obtained by comparing measurements.")
    references = {}
    for name in ("optics.pdf", "physics.pdf"):
        with pymupdf.open() as doc:
            for kind in ("text", "blank", "formula", "formula", "figure", "raster"):
                page = doc.new_page(width=500, height=700)
                if kind == "text":
                    page.insert_text((40, 90), prose)
                elif kind == "formula":
                    page.draw_rect((0, 0, 50, 50), fill=(0,))
                    page.insert_text((65, 110), "Momentum conservation equation (3) p = m v.")
                elif kind == "figure":
                    page.draw_rect((0, 0, 50, 50), fill=(0.3,))
                    page.draw_rect((50, 55, 80, 95), fill=(1, 0, 0))
                    page.insert_text((60, 130), "实验数据表格", fontname="china-s")
                    page.insert_text((60, 150), "Figure 1 and measurements.")
                elif kind == "raster":
                    with pymupdf.open() as scan:
                        temp = scan.new_page(width=500, height=700)
                        temp.draw_rect((0, 0, 50, 50), fill=(0.6,))
                        temp.insert_text((60, 80), "This is a scanned page with engineering data.")
                        page.insert_image(page.rect, pixmap=temp.get_pixmap(dpi=150))
            if name == "physics.pdf":
                doc.select([0, 1, 2, 3, 4, 5, 0, 1, 2])
            doc.save(root / name, deflate=True)
        references[name] = [prose, "", "Momentum conservation equation (3) p = m v.",
                            "Momentum conservation equation (3) p = m v.",
                            "实验数据表格 Figure 1 and measurements. ![figure](imgs/part_01/p0004_img_box_40_50_300_250.jpg)",
                            "This is a scanned page with engineering data."]
    references["physics.pdf"].extend(references["optics.pdf"][:3])
    return references


def check_book(out, report, count, reference):
    files = sorted((out / "pages").glob("page_*.md"))
    if len(files) != count or report["merge"]["totalMergedPages"] != count:
        raise ValueError("Missing or extra pages")
    issues = {p["pageNumber"] for p in report["ocrProblemPages"]}
    texts, eligible = [], 0
    for n in range(1, count + 1):
        text = (out / "pages" / f"page_{n:04d}.md").read_text("utf8").strip()
        texts.append(text)
        for rel in _IMG_REF_RE.findall(text):
            if not (out / rel).stat().st_size:
                raise ValueError("Empty image")
            if reference:
                pix = pymupdf.Pixmap(str(out / rel))
                if pix.n != 3:
                    raise ValueError("Expected RGB crop")
        if reference and text != reference[n-1]:
            raise ValueError(f"Fixture mismatch on page {n}")
        eligible += n not in issues or bool(reference and not text)
    document = (out / "document.md").read_text("utf8")
    if document != "\n\n".join(t for t in texts if t) + "\n":
        raise ValueError("Merge mismatch")
    return eligible, hashlib.sha256(document.encode()).hexdigest()


def run(books, folder, url, routing, identity, refs, adaptive=True, pipeline_pages=64):
    start = time.perf_counter()
    config = PipelineConfig(db_path=folder / "scan.db", output_dir=folder / "quality",
                            profiles_json_path=folder / "profiles.json", workers=1)
    run_quality_pipeline(books, config)
    precheck = time.perf_counter() - start
    client = AutoDlOcrClient(url, model_identity=identity, routing=routing, sub_workers=1,
                             adaptive=adaptive, pipeline_pages=pipeline_pages)
    outputs, digests, counts = [], {}, {}
    for source in sorted(books.glob("*.pdf")):
        profile = get_book_ocr_profile(config.db_path, source.name)
        if not profile or not profile.get("preCheckedAt"):
            raise ValueError(f"Preflight failed for {source}")
        dest = folder / source.stem
        with pymupdf.open(source) as pdf:
            counts[source.name] = len(pdf)
        report = scan_single_pdf(client, source, dest, db_path=config.db_path, book_profile=profile,
                                 allow_reject=True, auto_export_index=False)
        outputs.append((source, dest, report))
    elapsed = time.perf_counter() - start
    if not outputs:
        raise ValueError("No PDFs")
    eligible = 0
    for source, dest, report in outputs:
        good, digests[source.name] = check_book(dest, report, counts[source.name], refs.get(source.name))
        eligible += good
    start = time.perf_counter()
    requests_before = client.stats["requests"]
    for source, dest, _ in outputs:
        result = scan_single_pdf(client, source, dest, db_path=config.db_path, allow_reject=True,
                                 book_profile=get_book_ocr_profile(config.db_path, source.name))
        if not result.get("skipped") or result.get("preserved") or client.stats["requests"] != requests_before:
            raise ValueError("Unexpected work during warm resume")
    traffic = [c["bandwidth"] for _, _, r in outputs for c in r["chunks"]]
    return dict(elapsed_sec=elapsed, precheck_sec=precheck, resume_sec=time.perf_counter() - start,
                pages=sum(counts.values()), eligible=eligible, auto_pages_hour=eligible * 3600 / elapsed,
                documents=digests, stats=client.stats, endpoints=client.endpoint_stats,
                peak_pipeline_pages=client.window.peak, next_batch_pages=client.window.size,
                merge_sec=sum(report["mergeSeconds"] for _, _, report in outputs),
                **{key: sum(item[key] for item in traffic)
                   for key in ("localPages", "remotePages", "reusedPages", "candidatePages")})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--books", type=Path)
    add_mode_arguments(parser)
    parser.add_argument("--fixed-scheduling", action="store_true")
    parser.add_argument("--pipeline-pages", type=int, default=64)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--billed-yuan", type=float, help="Actual charge for all rounds including overhead")
    args = parser.parse_args()
    args.routing = resolve_route(args)
    if args.pipeline_pages < 1 or args.rounds < 1 or args.billed_yuan is not None and args.billed_yuan < 0:
        parser.error("Invalid rounds or cost")
    url = args.url.rstrip("/")
    health = AutoDlOcrClient(url).health()
    model = cluster_identity([health])
    fixture = requests.get(url + "/fixture/health", timeout=5)
    simulated = fixture.ok and "json" in fixture.headers.get("Content-Type", "") and fixture.json().get("fixture") is True
    if args.books and simulated:
        parser.error("Never send real books to a fixture")

    args.out.mkdir(parents=True, exist_ok=False)
    books = args.books or args.out / "synthetic"
    refs = {} if args.books else synthetic(books)
    # Warm up the connection and model separately from measured cold document scans.
    import base64
    with pymupdf.open(next(books.glob("*.pdf"))) as doc:
        jpeg = doc[0].get_pixmap(dpi=144).tobytes("jpeg")
    warmup = requests.post(url + "/layout-parsing",
                           json={"file": base64.b64encode(jpeg).decode(), "fileType": 1}, timeout=600)
    warmup.raise_for_status()
    if warmup.json().get("errorCode") != 0:
        raise RuntimeError("Warm-up failed")
    runs = []
    for i in range(args.rounds):
        folder = args.out / f"round-{i+1}"
        folder.mkdir()
        runs.append(run(books, folder, url, args.routing, model, refs if simulated else {},
                        not args.fixed_scheduling, args.pipeline_pages))
    eligible = sum(r["eligible"] for r in runs)
    billed = args.billed_yuan
    rates = [r["auto_pages_hour"] for r in runs]
    result = dict(adaptive=not args.fixed_scheduling, pipeline_pages=args.pipeline_pages, simulated=simulated, synthetic=not args.books, model=model, routing=args.routing, mode=MODE_NAMES[args.routing],
                  runs=runs, median_pages_hour=statistics.median(rates), range_pages_hour=[min(rates), max(rates)],
                  billed_yuan=billed, yuan_per_10k_auto_pages=(billed * 10000 / eligible
                  if billed is not None and eligible and not simulated else None))
    (args.out / "summary.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), "utf8")
    print(json.dumps({k: v for k, v in result.items() if k != "runs"}))


if __name__ == "__main__":
    main()
