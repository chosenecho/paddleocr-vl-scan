from __future__ import annotations

import base64
import json
import math
import posixpath
import re
import threading
import time
import uuid
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import pymupdf
import requests
from requests.adapters import HTTPAdapter

from splitter import ChunkPlan, PYMUPDF_LOCK

# User-mandated disabled OCR parameters (always forced to False)
FORCED_DISABLED_OPTIONS: dict[str, bool] = {
    "useChartRecognition": False,
    "prettifyMarkdown": False,
    "showFormulaNumber": False,
}

_DOC_MD_RE = re.compile(r"^doc_(\d+)\.md$")
_IMG_REF_RE = re.compile(
    r"""(?:src=["']|\]\()(?:\./)?(imgs/[^\s"')]+)(?:["']|\))"""
)
_IMG_BOX_RE = re.compile(r"_box_(\d+)_(\d+)_(\d+)_(\d+)\.(jpg|jpeg|png)$", re.IGNORECASE)
_SENTENCE_END_CHARS = set("。！？.!?\"”’）》)】；;:")
_TRANSIENT_HTTP_CODES = {408, 429, 500, 502, 503, 504}


class ScanClientError(RuntimeError):
    """Raised when an API call or OCR job fails."""


class PdOcrClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        api_key: str | None = None,
        timeout: float = 120.0,
        max_retries: int = 3,
        retry_backoff: float = 5.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.max_retries = max(1, int(max_retries))
        self.retry_backoff = max(0.5, float(retry_backoff))
        self._local = threading.local()

    @property
    def session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            # Avoid keep-alive race with uvicorn's 5s default keep-alive timeout
            sess.headers["Connection"] = "close"
            if self.api_key:
                sess.headers["X-API-Key"] = self.api_key
            self._local.session = sess
        return sess

    def _get_with_retry(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
        context: str = "",
    ) -> requests.Response:
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self.session.get(
                    url,
                    params=params,
                    timeout=timeout or self.timeout,
                )
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    delay = self.retry_backoff * attempt
                    print(
                        f"[retry {attempt}/{self.max_retries}] {context} 网络异常: {exc}，{delay:.0f}s 后重试...",
                        flush=True,
                    )
                    time.sleep(delay)
                    continue
                raise ScanClientError(f"{context} failed after {attempt} attempts: {exc}") from exc

            if resp.status_code in _TRANSIENT_HTTP_CODES and attempt < self.max_retries:
                delay = self.retry_backoff * attempt
                print(
                    f"[retry {attempt}/{self.max_retries}] {context} HTTP {resp.status_code}，{delay:.0f}s 后重试...",
                    flush=True,
                )
                time.sleep(delay)
                continue
            return resp

        raise ScanClientError(f"{context} failed: {last_exc}")

    def health(self) -> dict[str, Any]:
        resp = self._get_with_retry(
            f"{self.base_url}/health",
            timeout=15,
            context="health check",
        )
        resp.raise_for_status()
        return resp.json()

    def inspect_pdf_quality(
        self,
        pdf_path: str | Path,
        quality_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        path = Path(pdf_path)
        data: dict[str, str] = {}
        if quality_config:
            data["qualityConfig"] = json.dumps(quality_config, ensure_ascii=False)
        with path.open("rb") as f:
            resp = self.session.post(
                f"{self.base_url}/api/v1/quality/pdf",
                files={"file": (path.name, f, "application/pdf")},
                data=data,
                timeout=max(self.timeout, 180.0),
            )
        resp.raise_for_status()
        return resp.json()

    def submit_upload_job(
        self,
        pdf_path: str | Path,
        *,
        optional_payload: dict[str, Any] | None = None,
        enable_quality_gate: bool = False,
        quality_config: dict[str, Any] | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        path = Path(pdf_path)
        merged_payload: dict[str, Any] = dict(optional_payload or {})
        merged_payload.update(FORCED_DISABLED_OPTIONS)

        form_data: dict[str, str] = {
            "enableQualityGate": "true" if enable_quality_gate else "false",
            "useChartRecognition": "false",
            "optionalPayload": json.dumps(merged_payload, ensure_ascii=False),
        }
        if model:
            form_data["model"] = model
        if quality_config:
            form_data["qualityConfig"] = json.dumps(quality_config, ensure_ascii=False)

        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                with path.open("rb") as f:
                    resp = self.session.post(
                        f"{self.base_url}/api/v1/ocr/jobs/upload",
                        files={"file": (path.name, f, "application/pdf")},
                        data=form_data,
                        timeout=max(self.timeout, 240.0),
                    )
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    delay = self.retry_backoff * attempt
                    print(
                        f"[retry {attempt}/{self.max_retries}] upload {path.name} 网络异常: {exc}，{delay:.0f}s 后重试...",
                        flush=True,
                    )
                    time.sleep(delay)
                    continue
                raise ScanClientError(
                    f"Upload failed for {path.name} after {attempt} attempts: {exc}"
                ) from exc

            if resp.status_code == 422:
                raise ScanClientError(
                    f"Upload rejected (HTTP 422) for {path.name}: {resp.text}"
                )
            if resp.status_code in _TRANSIENT_HTTP_CODES and attempt < self.max_retries:
                delay = self.retry_backoff * attempt * 2
                print(
                    f"[retry {attempt}/{self.max_retries}] upload {path.name} HTTP {resp.status_code}，{delay:.0f}s 后重试...",
                    flush=True,
                )
                time.sleep(delay)
                continue
            if not resp.ok:
                raise ScanClientError(
                    f"Upload failed (HTTP {resp.status_code}) for {path.name}: {resp.text}"
                )
            return resp.json()

        raise ScanClientError(f"Upload failed for {path.name}: {last_exc}")

    def get_job_status(self, job_id: str) -> dict[str, Any]:
        resp = self._get_with_retry(
            f"{self.base_url}/api/v1/ocr/jobs/{job_id}",
            timeout=30,
            context=f"status {job_id}",
        )
        if not resp.ok:
            raise ScanClientError(
                f"Status query failed (HTTP {resp.status_code}) for job {job_id}: {resp.text}"
            )
        return resp.json()

    def poll_until_done(
        self,
        job_id: str,
        *,
        poll_interval: float = 5.0,
        max_wait_seconds: float = 3600.0,
        label: str = "",
        max_consecutive_errors: int = 8,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max_wait_seconds
        last_progress_str = ""
        prefix = f"[{label}] " if label else ""
        consecutive_errors = 0

        while True:
            try:
                status = self.get_job_status(job_id)
                consecutive_errors = 0
            except ScanClientError as exc:
                consecutive_errors += 1
                if consecutive_errors >= max_consecutive_errors or time.monotonic() >= deadline:
                    raise
                wait_s = min(30.0, poll_interval * consecutive_errors)
                print(
                    f"{prefix}job={job_id} 轮询异常({consecutive_errors}/{max_consecutive_errors}): {exc}，{wait_s:.0f}s 后继续轮询...",
                    flush=True,
                )
                time.sleep(wait_s)
                continue

            state = status.get("state", "unknown")
            progress = status.get("extractProgress") or {}
            extracted = progress.get("extractedPages")
            total = progress.get("totalPages")
            prog_str = (
                f"{state} ({extracted}/{total} pages)"
                if extracted is not None and total is not None
                else state
            )
            if prog_str != last_progress_str:
                print(f"{prefix}job={job_id} -> {prog_str}", flush=True)
                last_progress_str = prog_str

            if state == "done":
                return status
            if state == "failed":
                raise ScanClientError(
                    f"{prefix}OCR job {job_id} failed: {status.get('errorMsg')}"
                )
            if time.monotonic() >= deadline:
                raise ScanClientError(
                    f"{prefix}Timed out waiting for OCR job {job_id} after {max_wait_seconds:.0f}s."
                )
            time.sleep(poll_interval)

    def get_job_quality(self, job_id: str) -> dict[str, Any]:
        resp = self._get_with_retry(
            f"{self.base_url}/api/v1/ocr/jobs/{job_id}/quality",
            timeout=self.timeout,
            context=f"quality {job_id}",
        )
        if not resp.ok:
            raise ScanClientError(
                f"Quality check failed (HTTP {resp.status_code}) for job {job_id}: {resp.text}"
            )
        return resp.json()

    def download_zip(
        self,
        job_id: str,
        save_path: str | Path,
        *,
        include_merged_md: bool = True,
        include_output_images: bool = False,
        include_quality_report: bool = True,
    ) -> dict[str, str]:
        resp = self._get_with_retry(
            f"{self.base_url}/api/v1/ocr/jobs/{job_id}/download",
            params={
                "format": "zip",
                "include_merged_md": "true" if include_merged_md else "false",
                "include_output_images": "true" if include_output_images else "false",
                "include_quality_report": "true" if include_quality_report else "false",
            },
            timeout=max(self.timeout, 300.0),
            context=f"download {job_id}",
        )
        if not resp.ok:
            raise ScanClientError(
                f"Download failed (HTTP {resp.status_code}) for job {job_id}: {resp.text}"
            )
        out = Path(save_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(out.suffix + ".tmp")
        tmp.write_bytes(resp.content)
        if not zipfile.is_zipfile(tmp):
            tmp.unlink(missing_ok=True)
            raise ScanClientError(
                f"Downloaded payload for job {job_id} is not a valid ZIP archive ({len(resp.content)} bytes)."
            )
        tmp.replace(out)
        return {
            "score": resp.headers.get("X-OCR-Quality-Score", ""),
            "verdict": resp.headers.get("X-OCR-Quality-Verdict", ""),
            "passed": resp.headers.get("X-OCR-Quality-Passed", ""),
        }


def build_effective_ocr_payload(
    recommended: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge recommendedOcrPayload with user overrides while enforcing disabled flags."""
    payload: dict[str, Any] = {}
    if recommended:
        payload.update(recommended)
    if extra:
        payload.update(extra)
    payload.update(FORCED_DISABLED_OPTIONS)
    return payload


def _rewrite_asset_paths(markdown: str, mapping: dict[str, str]) -> str:
    """Replace relative image/asset paths inside a chunk's Markdown with collision-free paths."""
    if not mapping:
        return markdown
    # Sort longest paths first to avoid prefix collisions
    for old_rel in sorted(mapping, key=len, reverse=True):
        new_rel = mapping[old_rel]
        for cand in (f"./{old_rel}", old_rel):
            markdown = markdown.replace(f"({cand})", f"({new_rel})")
            markdown = markdown.replace(f'src="{cand}"', f'src="{new_rel}"')
            markdown = markdown.replace(f"src='{cand}'", f"src='{new_rel}'")
    return markdown


def _inspect_boundary(
    prev_page_num: int,
    prev_text: str,
    next_page_num: int,
    next_text: str,
    split_reason: str,
    next_title: str | None,
) -> dict[str, Any]:
    prev_stripped = prev_text.rstrip()
    next_stripped = next_text.lstrip()

    prev_tail = prev_stripped.splitlines()[-1].strip() if prev_stripped else ""
    next_head = next_stripped.splitlines()[0].strip() if next_stripped else ""

    warnings: list[str] = []
    if prev_stripped.lower().endswith("</table>") and next_stripped.lower().startswith("<table"):
        warnings.append("POSSIBLE_CROSS_PAGE_TABLE")

    if (
        prev_tail
        and next_head
        and not next_head.startswith("#")
        and prev_tail[-1] not in _SENTENCE_END_CHARS
        and not prev_tail.endswith(">")
    ):
        warnings.append("POSSIBLE_MID_SENTENCE_BREAK")

    return {
        "betweenPages": [prev_page_num, next_page_num],
        "splitReason": split_reason,
        "nextStartTitle": next_title,
        "prevTailPreview": prev_tail[-80:],
        "nextHeadPreview": next_head[:80],
        "warnings": warnings,
    }


def merge_chunk_results(
    plans: list[ChunkPlan],
    chunk_zips: list[Path],
    output_dir: str | Path,
) -> dict[str, Any]:
    """Merge per-chunk ZIPs into one collision-free document.md + pages/ + imgs/."""
    out = Path(output_dir)
    pages_dir = out / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    doc_md_path = out / "document.md"

    canonical_pages: list[tuple[int, str, ChunkPlan]] = []
    page_records: list[dict[str, Any]] = []
    chunk_quality_reports: list[dict[str, Any]] = []
    total_assets = 0

    for plan, zip_path in zip(plans, chunk_zips, strict=True):
        part_tag = f"part_{plan.index:02d}"
        asset_mapping: dict[str, str] = {}
        doc_pages: dict[int, str] = {}
        quality_report: dict[str, Any] | None = None

        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                norm_name = posixpath.normpath(info.filename.replace("\\", "/")).lstrip("/")
                if norm_name.startswith("../") or norm_name == "..":
                    continue

                if norm_name == "document.md":
                    continue
                if norm_name == "quality_report.json":
                    quality_report = json.loads(zf.read(info).decode("utf-8"))
                    continue

                m = _DOC_MD_RE.match(norm_name)
                if m:
                    doc_pages[int(m.group(1))] = zf.read(info).decode("utf-8")
                    continue

                # Isolate image/asset under imgs/<part_tag>/... to avoid cross-chunk collisions
                if norm_name.startswith("imgs/"):
                    sub_rel = norm_name[len("imgs/") :]
                    new_rel = f"imgs/{part_tag}/{sub_rel}"
                else:
                    new_rel = f"imgs/{part_tag}/{norm_name}"

                dest_path = out / Path(*new_rel.split("/"))
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                dest_path.write_bytes(zf.read(info))
                asset_mapping[norm_name] = new_rel
                total_assets += 1

        if quality_report is not None:
            chunk_quality_reports.append(
                {
                    "partIndex": plan.index,
                    "pageRange": [plan.start_page, plan.end_page],
                    "logicalPageRange": [plan.logical_start_page, plan.logical_end_page],
                    "report": quality_report,
                }
            )

        if len(doc_pages) != plan.page_count:
            raise ScanClientError(
                f"[{part_tag}] ZIP page count mismatch for {zip_path.name}: "
                f"expected {plan.page_count} pages (p.{plan.start_page}-{plan.end_page}), "
                f"got {len(doc_pages)} doc_*.md entries."
            )

        qr_pages_by_local: dict[int, dict[str, Any]] = {}
        if quality_report is not None:
            for qp in quality_report.get("pages") or []:
                if isinstance(qp, dict) and qp.get("pageNumber") is not None:
                    qr_pages_by_local[int(qp["pageNumber"]) - 1] = qp

        chunk_key = f"part_{plan.index:02d}_p{plan.start_page:04d}-{plan.end_page:04d}"
        sorted_local_indices = sorted(doc_pages)
        for local_idx in sorted_local_indices:
            global_page = plan.start_page + local_idx
            rewritten_md = _rewrite_asset_paths(doc_pages[local_idx], asset_mapping)

            if local_idx < plan.overlap_leading_pages:
                overlap_dir = out / "overlap"
                overlap_dir.mkdir(parents=True, exist_ok=True)
                (overlap_dir / f"{part_tag}_page_{global_page:04d}.md").write_text(
                    rewritten_md, encoding="utf-8"
                )
                continue

            page_file = pages_dir / f"page_{global_page:04d}.md"
            page_file.write_text(rewritten_md, encoding="utf-8")
            canonical_pages.append((global_page, rewritten_md, plan))

            qp = qr_pages_by_local.get(local_idx) or {}
            page_records.append(
                {
                    "pageNumber": global_page,
                    "chunkIndex": plan.index,
                    "chunkKey": chunk_key,
                    "localPageNumber": local_idx + 1,
                    "pageMdPath": str(page_file),
                    "mergedMdPath": str(doc_md_path),
                    "zipPath": str(zip_path),
                    "charCount": qp.get("charCount", len(rewritten_md.strip())),
                    "imageCount": qp.get("imageCount", 0),
                    "isEmpty": bool(qp.get("isEmpty", len(rewritten_md.strip()) == 0)),
                    "garbledRatio": qp.get("garbledRatio"),
                    "hasRepetitionLoop": bool(qp.get("hasRepetitionLoop", False)),
                    "hasBrokenMarkdown": bool(qp.get("hasBrokenMarkdown", False)),
                    "avgLayoutScore": qp.get("avgLayoutScore"),
                    "minLayoutScore": qp.get("minLayoutScore"),
                    "detectedAngle": qp.get("detectedAngle"),
                    "issues": list(qp.get("issues") or []),
                }
            )

    # Inspect chunk boundaries
    boundary_checks: list[dict[str, Any]] = []
    for i in range(1, len(canonical_pages)):
        prev_pg, prev_md, prev_plan = canonical_pages[i - 1]
        cur_pg, cur_md, cur_plan = canonical_pages[i]
        if prev_plan.index != cur_plan.index:
            boundary_checks.append(
                _inspect_boundary(
                    prev_page_num=prev_pg,
                    prev_text=prev_md,
                    next_page_num=cur_pg,
                    next_text=cur_md,
                    split_reason=cur_plan.split_reason,
                    next_title=cur_plan.start_title,
                )
            )

    # Write final merged document.md
    merged_md = "\n\n".join(md.strip() for _, md, _ in canonical_pages if md.strip()) + "\n"
    doc_md_path.write_text(merged_md, encoding="utf-8")

    return {
        "documentMd": str(doc_md_path),
        "pagesDir": str(pages_dir),
        "totalMergedPages": len(canonical_pages),
        "totalAssets": total_assets,
        "boundaryChecks": boundary_checks,
        "chunkQualityReports": chunk_quality_reports,
        "pageRecords": page_records,
    }


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_HTML_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_REPEATED_PHRASE_RE = re.compile(r"([^\s|─\-=_.*#]{6,80}?)\1{4,}")
_DECORATIVE_LINE_RE = re.compile(r"^[\s\-=_*|.:#+~`]+$")


def _compute_garbled_ratio(text: str) -> tuple[int, float]:
    """Return (non_whitespace_count, garbled_ratio), matching pd_ocr quality_service."""
    stripped = "".join(ch for ch in text if not ch.isspace())
    total = len(stripped)
    if total == 0:
        return 0, 0.0

    bad = 0
    for ch in stripped:
        code = ord(ch)
        if (
            ch == "\ufffd"
            or (0xE000 <= code <= 0xF8FF)
            or (0xF0000 <= code <= 0xFFFFD)
            or (0x100000 <= code <= 0x10FFFD)
            or code < 32
            or code == 127
        ):
            bad += 1
    return total, round(bad / total, 4)


def _detect_repetition_loop(text: str) -> bool:
    """Detect degenerate VLM repetition loops in page Markdown (ignoring HTML tags)."""
    if not text:
        return False
    plain = _HTML_TAG_RE.sub(" ", text).strip()
    if not plain:
        return False

    # 1. Consecutive repeated phrases within a line/paragraph (excluding pure whitespace/markup)
    if _REPEATED_PHRASE_RE.search(plain):
        return True

    # 2. Line-level consecutive or dominant repetition
    lines = [
        line.strip()
        for line in plain.splitlines()
        if line.strip() and not _DECORATIVE_LINE_RE.match(line.strip())
    ]
    if not lines:
        return False

    streak = 1
    for i in range(1, len(lines)):
        if len(lines[i]) >= 4 and lines[i] == lines[i - 1]:
            streak += 1
            if streak >= 4:
                return True
        else:
            streak = 1

    if len(lines) >= 8:
        meaningful_lines = [line for line in lines if len(line) >= 6]
        if meaningful_lines:
            _, top_count = Counter(meaningful_lines).most_common(1)[0]
            if top_count >= 5 and (top_count / len(lines)) >= 0.35:
                return True

    return False


def _detect_broken_markdown(text: str) -> bool:
    """Check for unclosed code fences, display math blocks, or HTML tables."""
    if not text:
        return False

    fence_lines = sum(1 for line in text.splitlines() if line.strip().startswith("```"))
    if fence_lines % 2 == 1:
        return True

    math_delimiters = sum(1 for line in text.splitlines() if line.strip() == "$$")
    if math_delimiters % 2 == 1:
        return True

    open_tables = len(re.findall(r"<table\b", text, flags=re.IGNORECASE))
    close_tables = len(re.findall(r"</table\s*>", text, flags=re.IGNORECASE))
    if open_tables != close_tables:
        return True

    return False


def _extract_pruned_telemetry(
    pruned: Any,
) -> tuple[int | None, float | None, float | None, int, int | None]:
    """
    Defensively extract layout telemetry from PaddleOCR-VL `prunedResult`
    (or a server-slimmed telemetry dict):
    returns (block_count, avg_score, min_score, low_conf_count, detected_angle).
    """
    if not isinstance(pruned, dict):
        return None, None, None, 0, None

    # Fast-path for pre-aggregated / server-slimmed telemetry dicts
    if any(k in pruned for k in ("avgLayoutScore", "avgScore", "avg")):
        raw_avg = pruned.get("avgLayoutScore", pruned.get("avgScore", pruned.get("avg")))
        raw_min = pruned.get("minLayoutScore", pruned.get("minScore", pruned.get("min")))
        raw_cnt = pruned.get("blockCount", pruned.get("block_count"))
        raw_low = pruned.get("lowConfCount", pruned.get("lowConfidenceBlockCount", 0))
        raw_ang = pruned.get("detectedAngle", pruned.get("angle"))
        avg_val = round(float(raw_avg), 4) if isinstance(raw_avg, (int, float)) and not math.isnan(float(raw_avg)) else None
        min_val = round(float(raw_min), 4) if isinstance(raw_min, (int, float)) and not math.isnan(float(raw_min)) else None
        cnt_val = int(raw_cnt) if isinstance(raw_cnt, (int, float)) else None
        low_val = int(raw_low) if isinstance(raw_low, (int, float)) else 0
        ang_val = int(raw_ang) if isinstance(raw_ang, (int, float)) else None
        return cnt_val, avg_val, min_val, low_val, ang_val

    detected_angle: int | None = None
    preproc = pruned.get("doc_preprocessor_res")
    if isinstance(preproc, dict) and isinstance(preproc.get("angle"), (int, float)):
        detected_angle = int(preproc["angle"])
    elif isinstance(pruned.get("angle"), (int, float)):
        detected_angle = int(pruned["angle"])

    scores: list[float] = []
    block_count: int | None = None

    # Standard PaddleOCR-VL `layout_det_res.boxes`
    layout_det = pruned.get("layout_det_res")
    if isinstance(layout_det, dict) and isinstance(layout_det.get("boxes"), list):
        boxes = layout_det["boxes"]
        block_count = len(boxes)
        for box in boxes:
            if isinstance(box, dict) and isinstance(box.get("score"), (int, float)):
                val = float(box["score"])
                if not math.isnan(val):
                    scores.append(val)
            elif isinstance(box, (int, float)):
                val = float(box)
                if not math.isnan(val):
                    scores.append(val)

    # Fallback: `parsing_res_list`
    parsing_list = pruned.get("parsing_res_list")
    if isinstance(parsing_list, list):
        if block_count is None:
            block_count = len(parsing_list)
        if not scores:
            for item in parsing_list:
                if isinstance(item, dict) and isinstance(item.get("score"), (int, float)):
                    val = float(item["score"])
                    if not math.isnan(val):
                        scores.append(val)

    # Fallback: compact `scores` list
    if not scores and isinstance(pruned.get("scores"), list):
        raw_scores = [float(s) for s in pruned["scores"] if isinstance(s, (int, float)) and not math.isnan(float(s))]
        if raw_scores:
            scores = raw_scores
            if block_count is None:
                block_count = len(raw_scores)

    if scores:
        avg_score = round(sum(scores) / len(scores), 4)
        min_score = round(min(scores), 4)
        low_conf = sum(1 for s in scores if s < 0.5)
        return block_count, avg_score, min_score, low_conf, detected_angle

    return block_count, None, None, 0, detected_angle


def _compact_pruned_telemetry(pruned: Any) -> dict[str, Any] | None:
    """Extract only the 5 lightweight telemetry numbers and release the large prunedResult dict."""
    block_count, avg_score, min_score, low_conf, angle = _extract_pruned_telemetry(pruned)
    if block_count is None and avg_score is None and min_score is None and angle is None:
        return None
    return {
        "blockCount": block_count,
        "avgLayoutScore": avg_score,
        "minLayoutScore": min_score,
        "lowConfCount": low_conf,
        "detectedAngle": angle,
    }


def evaluate_chunk_markdown_quality(
    job_id: str,
    page_texts: list[str],
    page_image_counts: list[int],
    page_pruned_results: list[Any] | None = None,
) -> dict[str, Any]:
    """
    Build a pd-ocr `OcrQualityReport`-compatible quality_report.json locally from
    Markdown pages and optional `prunedResult` layout telemetry (1:1 rules with pd_ocr).
    """
    min_page_chars_warn = 15
    max_empty_ratio_warn = 0.2
    max_empty_ratio_reject = 0.5
    max_garbled_ratio_warn = 0.03
    max_garbled_ratio_reject = 0.15
    min_layout_conf_warn = 0.6
    min_layout_conf_reject = 0.4
    min_pass_score = 60

    total_pages = len(page_texts)
    if total_pages == 0:
        return {
            "jobId": job_id,
            "passed": False,
            "verdict": "reject",
            "score": 0,
            "summary": {
                "totalPages": 0,
                "totalChars": 0,
                "totalImages": 0,
                "emptyPages": 0,
                "emptyPageRatio": 1.0,
                "lowTextPages": 0,
                "repetitionPages": 0,
                "brokenMarkdownPages": 0,
                "avgGarbledRatio": 0.0,
                "avgLayoutScore": None,
                "minLayoutScore": None,
                "lowConfidenceBlockRatio": None,
            },
            "issues": [
                {
                    "code": "NO_OCR_PAGES",
                    "severity": "error",
                    "message": "上游未返回任何版面解析页面结果。",
                    "pages": [],
                }
            ],
            "pages": [],
            "suggestions": ["检查源文件是否损坏，或确认上游任务返回是否完整。"],
        }

    pruned_list = (
        page_pruned_results
        if page_pruned_results is not None and len(page_pruned_results) == total_pages
        else [None] * total_pages
    )

    page_reports: list[dict[str, Any]] = []
    empty_pages: list[int] = []
    low_text_pages: list[int] = []
    garbled_warn_pages: list[int] = []
    garbled_reject_pages: list[int] = []
    repetition_pages: list[int] = []
    broken_md_pages: list[int] = []
    low_conf_pages: list[int] = []

    total_chars = 0
    total_images = 0
    all_page_avg_scores: list[float] = []
    all_page_min_scores: list[float] = []
    total_scored_blocks = 0
    total_low_conf_blocks = 0

    for idx, (raw_md, img_cnt, pruned_obj) in enumerate(
        zip(page_texts, page_image_counts, pruned_list, strict=True)
    ):
        page_num = idx + 1
        image_count = int(img_cnt or 0)
        text_no_imgs = _HTML_IMG_TAG_RE.sub("", _MD_IMAGE_RE.sub("", raw_md or ""))
        char_count, garbled_ratio = _compute_garbled_ratio(text_no_imgs)
        is_empty = char_count == 0 and image_count == 0
        has_rep = _detect_repetition_loop(text_no_imgs)
        has_broken_md = _detect_broken_markdown(raw_md or "")

        block_count, avg_score, min_score, low_conf_cnt, angle = _extract_pruned_telemetry(
            pruned_obj
        )

        page_issues: list[str] = []
        if is_empty:
            empty_pages.append(page_num)
            page_issues.append("EMPTY_OCR_PAGE")
        elif char_count < min_page_chars_warn and image_count == 0:
            low_text_pages.append(page_num)
            page_issues.append("LOW_TEXT_YIELD")

        if char_count > 0:
            if garbled_ratio >= max_garbled_ratio_reject:
                garbled_reject_pages.append(page_num)
                page_issues.append("SEVERE_GARBLED_OUTPUT")
            elif garbled_ratio >= max_garbled_ratio_warn:
                garbled_warn_pages.append(page_num)
                page_issues.append("GARBLED_OUTPUT")

        if has_rep:
            repetition_pages.append(page_num)
            page_issues.append("REPETITION_LOOP_DETECTED")

        if has_broken_md:
            broken_md_pages.append(page_num)
            page_issues.append("BROKEN_MARKDOWN_SYNTAX")

        if avg_score is not None:
            all_page_avg_scores.append(avg_score)
            if min_score is not None:
                all_page_min_scores.append(min_score)
            if block_count:
                total_scored_blocks += block_count
                total_low_conf_blocks += low_conf_cnt
            if avg_score < min_layout_conf_warn:
                low_conf_pages.append(page_num)
                page_issues.append("LOW_LAYOUT_CONFIDENCE")

        total_chars += char_count
        total_images += image_count

        page_reports.append(
            {
                "pageNumber": page_num,
                "charCount": char_count,
                "imageCount": image_count,
                "isEmpty": is_empty,
                "garbledRatio": garbled_ratio,
                "hasRepetitionLoop": has_rep,
                "hasBrokenMarkdown": has_broken_md,
                "blockCount": block_count,
                "avgLayoutScore": avg_score,
                "minLayoutScore": min_score,
                "detectedAngle": angle,
                "issues": page_issues,
            }
        )

    empty_ratio = round(len(empty_pages) / total_pages, 4)
    non_empty_garbled = [p["garbledRatio"] for p in page_reports if p["charCount"] > 0]
    avg_garbled = (
        round(sum(non_empty_garbled) / len(non_empty_garbled), 4) if non_empty_garbled else 0.0
    )
    overall_avg_layout = (
        round(sum(all_page_avg_scores) / len(all_page_avg_scores), 4)
        if all_page_avg_scores
        else None
    )
    overall_min_layout = min(all_page_min_scores) if all_page_min_scores else None
    low_conf_ratio = (
        round(total_low_conf_blocks / total_scored_blocks, 4)
        if total_scored_blocks > 0
        else None
    )

    issues: list[dict[str, Any]] = []
    suggestions: list[str] = []
    score = 100
    hard_reject = False

    if empty_ratio >= max_empty_ratio_reject:
        issues.append(
            {
                "code": "EXCESSIVE_EMPTY_OCR_PAGES",
                "severity": "error",
                "message": f"空解析页占比过高（{len(empty_pages)}/{total_pages} 页，{empty_ratio:.0%}）。",
                "pages": empty_pages,
            }
        )
        suggestions.append("检查原 PDF 是否存在大面积空白/模糊页，或开启方向矫正/去弯曲后重试。")
        score -= 50
        hard_reject = True
    elif empty_ratio >= max_empty_ratio_warn and empty_pages:
        issues.append(
            {
                "code": "EMPTY_OCR_PAGES",
                "severity": "warning",
                "message": f"存在空解析结果页（{len(empty_pages)}/{total_pages} 页）。",
                "pages": empty_pages,
            }
        )
        suggestions.append("复核空结果对应页是否为纯空白页，或尝试提高渲染 DPI。")
        score -= 15

    if low_text_pages and not empty_pages:
        issues.append(
            {
                "code": "LOW_TEXT_YIELD",
                "severity": "warning",
                "message": f"部分页面识别字数极少（< {min_page_chars_warn} 字符且无配图）。",
                "pages": low_text_pages,
            }
        )
        score -= 8

    if garbled_reject_pages or avg_garbled >= max_garbled_ratio_reject:
        issues.append(
            {
                "code": "SEVERE_GARBLED_OUTPUT",
                "severity": "error",
                "message": f"OCR 输出存在严重乱码（平均乱码率 {avg_garbled:.1%}）。",
                "pages": garbled_reject_pages or garbled_warn_pages,
            }
        )
        suggestions.append("建议核查原件清晰度，或调高渲染 DPI 后重新解析。")
        score -= 45
        hard_reject = True
    elif garbled_warn_pages:
        issues.append(
            {
                "code": "GARBLED_OUTPUT",
                "severity": "warning",
                "message": f"部分页面 OCR 输出包含异常乱码字符（平均乱码率 {avg_garbled:.1%}）。",
                "pages": garbled_warn_pages,
            }
        )
        score -= 15

    if repetition_pages:
        rep_ratio = len(repetition_pages) / total_pages
        is_err = rep_ratio >= 0.5
        issues.append(
            {
                "code": "REPETITION_LOOP_DETECTED",
                "severity": "error" if is_err else "warning",
                "message": f"检测到疑似模型重复生成/幻觉循环（{len(repetition_pages)}/{total_pages} 页）。",
                "pages": repetition_pages,
            }
        )
        suggestions.append("建议调高 repetitionPenalty（如 1.15–1.3）并降低 temperature 后重试。")
        score -= 40 if is_err else 20
        if is_err:
            hard_reject = True

    if broken_md_pages:
        issues.append(
            {
                "code": "BROKEN_MARKDOWN_SYNTAX",
                "severity": "warning",
                "message": "部分页面存在未闭合的 Markdown 代码块、公式或 HTML 表格标签。",
                "pages": broken_md_pages,
            }
        )
        suggestions.append("建议在入库前对 Markdown 做结构修复。")
        score -= 8

    if overall_avg_layout is not None:
        if overall_avg_layout < min_layout_conf_reject:
            issues.append(
                {
                    "code": "VERY_LOW_LAYOUT_CONFIDENCE",
                    "severity": "error",
                    "message": f"版面检测平均置信度过低（{overall_avg_layout:.2f} < {min_layout_conf_reject:.2f}）。",
                    "pages": low_conf_pages,
                }
            )
            suggestions.append("原件版面可能严重模糊或倾斜，建议开启方向矫正/去弯曲并检查原件质量。")
            score -= 35
            hard_reject = True
        elif overall_avg_layout < min_layout_conf_warn:
            issues.append(
                {
                    "code": "LOW_LAYOUT_CONFIDENCE",
                    "severity": "warning",
                    "message": f"版面检测平均置信度偏低（{overall_avg_layout:.2f} < {min_layout_conf_warn:.2f}）。",
                    "pages": low_conf_pages,
                }
            )
            score -= 12

    score = max(0, min(100, score))

    if hard_reject or score < min_pass_score:
        verdict = "reject"
    elif any(i["severity"] in ("error", "warning") for i in issues) or score < 80:
        verdict = "warn"
    else:
        verdict = "pass"

    return {
        "jobId": job_id,
        "passed": verdict != "reject",
        "verdict": verdict,
        "score": score,
        "summary": {
            "totalPages": total_pages,
            "totalChars": total_chars,
            "totalImages": total_images,
            "emptyPages": len(empty_pages),
            "emptyPageRatio": empty_ratio,
            "lowTextPages": len(low_text_pages),
            "repetitionPages": len(repetition_pages),
            "brokenMarkdownPages": len(broken_md_pages),
            "avgGarbledRatio": avg_garbled,
            "avgLayoutScore": overall_avg_layout,
            "minLayoutScore": overall_min_layout,
            "lowConfidenceBlockRatio": low_conf_ratio,
        },
        "issues": issues,
        "pages": page_reports,
        "suggestions": suggestions,
    }


def _reencode_image_bytes(raw: bytes, target_name: str, jpg_quality: int = 85) -> bytes:
    """Convert server PNG bytes into compact JPEG when target filename is .jpg."""
    lower = target_name.lower()
    if lower.endswith((".jpg", ".jpeg")) and raw[:8] == b"\x89PNG\r\n\x1a\n":
        try:
            with PYMUPDF_LOCK:
                pix = pymupdf.Pixmap(raw)
                if pix.alpha:
                    pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                out = pix.tobytes("jpeg", jpg_quality=jpg_quality)
                del pix
                return out
        except Exception:
            return raw
    return raw


_AUTODL_PASSTHROUGH_KEYS = (
    "repetitionPenalty",
    "temperature",
    "topP",
    "minPixels",
    "maxPixels",
    "maxNewTokens",
    "vlmExtraArgs",
    "layoutThreshold",
    "layoutNms",
    "layoutUnclipRatio",
    "layoutMergeBboxesMode",
    "layoutShapeMode",
    "mergeLayoutBlocks",
    "markdownIgnoreLabels",
    "formatBlockContent",
    "useOcrForImageBlock",
    "autoCloseCodeBlocks",
    "autoDetectLowText",
    "autoRetryLowText",
    "lowTextThreshold",
    "autoRetryRepetition",
)


class AutoDlOcrClient:
    """High-throughput, bandwidth-optimized client for PaddleOCR-VL-1.6 FastDeploy Gateway (/layout-parsing)."""

    backend_name = "autodl"

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8080",
        *,
        base_urls: list[str] | None = None,
        timeout: float = 600.0,
        max_retries: int = 3,
        retry_backoff: float = 3.0,
        batch_pages: int = 6,
        upload_mode: str = "jpeg",
        render_dpi: int = 144,
        max_long_edge: int = 1800,
        jpeg_quality: int = 75,
        grayscale: bool = True,
        md_images: str = "local",
        crop_jpg_quality: int = 85,
        sub_workers: int = 6,
        return_pruned_result: bool = True,
        allow_doc_preprocessor: bool = False,
        node_cooldown_sec: float = 15.0,
        max_inflight_per_node: int | None = None,
    ) -> None:
        raw_list = list(base_urls) if base_urls else [u.strip() for u in base_url.split(",")]
        deduped: list[str] = []
        for u in raw_list:
            clean = u.strip().rstrip("/")
            if clean and clean not in deduped:
                deduped.append(clean)
        if not deduped:
            deduped = ["http://127.0.0.1:8080"]
        self.base_urls: list[str] = deduped
        self.base_url: str = self.base_urls[0]
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.retry_backoff = max(0.5, float(retry_backoff))
        self.batch_pages = max(1, int(batch_pages))
        self.upload_mode = upload_mode
        self.render_dpi = max(72, int(render_dpi))
        self.max_long_edge = max(800, int(max_long_edge))
        self.jpeg_quality = max(35, min(95, int(jpeg_quality)))
        self.grayscale = bool(grayscale)
        self.md_images = md_images  # "local" | "server" | "none"
        self.crop_jpg_quality = max(50, min(95, int(crop_jpg_quality)))
        self.sub_workers = max(1, int(sub_workers))
        self.return_pruned_result = bool(return_pruned_result)
        self.allow_doc_preprocessor = bool(allow_doc_preprocessor)
        self.node_cooldown_sec = max(1.0, float(node_cooldown_sec))
        self.max_inflight_per_node: int | None = (
            max(1, int(max_inflight_per_node))
            if max_inflight_per_node is not None and int(max_inflight_per_node) > 0
            else None
        )
        self._local = threading.local()

        # Multi-node least-inflight load balancer + per-node independent semaphores + circuit-breaker cooldown
        self._ep_lock = threading.Lock()
        self._ep_inflight: dict[str, int] = {u: 0 for u in self.base_urls}
        self._ep_cooldown_until: dict[str, float] = {u: 0.0 for u in self.base_urls}
        self._ep_rr: int = 0
        self._ep_sems: dict[str, threading.Semaphore] = (
            {u: threading.Semaphore(self.max_inflight_per_node) for u in self.base_urls}
            if self.max_inflight_per_node is not None
            else {}
        )
        self.endpoint_stats: dict[str, dict[str, int]] = {
            u: {"requests": 0, "pages": 0, "errors": 0} for u in self.base_urls
        }

        # Cumulative bandwidth telemetry across entire batch
        self._stats_lock = threading.Lock()
        self.stats: dict[str, int | float] = {
            "pages": 0,
            "raw_pdf_bytes": 0,
            "upload_binary_bytes": 0,
            "upload_http_bytes": 0,
            "download_http_bytes": 0,
            "local_cropped_images": 0,
            "server_images": 0,
            "requests": 0,
        }

    @property
    def session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("http://", adapter)
            sess.mount("https://", adapter)
            sess.headers["Connection"] = "keep-alive"
            sess.headers["Accept-Encoding"] = "gzip, deflate"
            self._local.session = sess
        return sess

    def health(self, url: str | None = None) -> dict[str, Any]:
        target = (url or self.base_url).rstrip("/")
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self.session.get(f"{target}/health", timeout=15)
                resp.raise_for_status()
                return resp.json()
            except Exception as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff * attempt)
        raise ScanClientError(f"AutoDL OCR health check failed ({target}): {last_exc}")

    def health_all(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for u in self.base_urls:
            out[u] = self.health(u)
        return out

    def _acquire_endpoint(self, exclude: set[str]) -> str:
        """Pick the least-loaded healthy endpoint (round-robin tie-break) and increment its inflight counter."""
        with self._ep_lock:
            now = time.monotonic()
            n = len(self.base_urls)
            if n == 1:
                chosen = self.base_urls[0]
                self._ep_inflight[chosen] += 1
                return chosen

            # Rotate starting order so idle nodes alternate evenly
            order = [self.base_urls[(self._ep_rr + i) % n] for i in range(n)]
            candidates = [u for u in order if u not in exclude and self._ep_cooldown_until[u] <= now]
            if not candidates:
                candidates = [u for u in order if u not in exclude]
            if not candidates:
                candidates = [u for u in order if self._ep_cooldown_until[u] <= now] or order

            chosen = min(
                candidates,
                key=lambda u: (
                    1 if self._ep_cooldown_until[u] > now else 0,
                    self._ep_inflight[u],
                    self._ep_cooldown_until[u],
                ),
            )
            self._ep_rr = (self.base_urls.index(chosen) + 1) % n
            self._ep_inflight[chosen] += 1
            return chosen

    def _release_endpoint(self, url: str, *, ok: bool, page_count: int = 0) -> None:
        with self._ep_lock:
            self._ep_inflight[url] = max(0, self._ep_inflight[url] - 1)
            if ok:
                self._ep_cooldown_until[url] = 0.0
                self.endpoint_stats[url]["requests"] += 1
                self.endpoint_stats[url]["pages"] += page_count
            else:
                self.endpoint_stats[url]["errors"] += 1
                if len(self.base_urls) > 1:
                    self._ep_cooldown_until[url] = time.monotonic() + self.node_cooldown_sec

    def inspect_pdf_quality(
        self,
        pdf_path: str | Path,
        quality_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Local fallback pre-check when --db is not provided."""
        with PYMUPDF_LOCK:
            doc = pymupdf.open(str(pdf_path))
            try:
                page_count = len(doc)
            finally:
                doc.close()
        return {
            "source": "local:pymupdf",
            "passed": True,
            "verdict": "pass",
            "score": 100,
            "documentType": "pdf",
            "pageCount": page_count,
            "issues": [],
            "recommendedOcrPayload": {},
        }

    def _compute_effective_dpi(
        self,
        page: pymupdf.Page,
        target_dpi: int,
        max_long_edge: int,
        min_long_edge: int = 1500,
    ) -> int:
        rect = page.rect
        long_pt = max(rect.width, rect.height)
        eff_dpi = float(target_dpi)
        if long_pt > 0:
            est_px = long_pt * eff_dpi / 72.0
            if min_long_edge > 0 and est_px < min_long_edge:
                eff_dpi = eff_dpi * (min_long_edge / est_px)
                est_px = float(min_long_edge)
            if max_long_edge > 0 and est_px > max_long_edge:
                eff_dpi = eff_dpi * (max_long_edge / est_px)
        return min(6000, max(12, int(round(eff_dpi))))

    def _render_batch_jpegs(
        self,
        pdf_path: Path,
        page_indices: list[int],
        *,
        target_dpi: int,
        max_long_edge: int,
        min_long_edge: int = 1500,
    ) -> tuple[list[bytes], list[tuple[int, int]]]:
        """Render selected 0-based pages into compact JPEGs and record (width, height)."""
        cs = pymupdf.csGRAY if self.grayscale else pymupdf.csRGB
        jpegs: list[bytes] = []
        dims: list[tuple[int, int]] = []
        with PYMUPDF_LOCK:
            doc = pymupdf.open(str(pdf_path))
            try:
                for idx in page_indices:
                    page = doc[idx]
                    eff_dpi = self._compute_effective_dpi(page, target_dpi, max_long_edge, min_long_edge)
                    pix = page.get_pixmap(dpi=eff_dpi, colorspace=cs, alpha=False)
                    jpegs.append(pix.tobytes("jpeg", jpg_quality=self.jpeg_quality))
                    dims.append((pix.width, pix.height))
                    del pix
            finally:
                doc.close()
        return jpegs, dims

    def _slice_batch_pdf(self, pdf_path: Path, page_indices: list[int]) -> bytes:
        with PYMUPDF_LOCK:
            src = pymupdf.open(str(pdf_path))
            dst = pymupdf.open()
            try:
                for idx in page_indices:
                    dst.insert_pdf(src, from_page=idx, to_page=idx)
                return dst.tobytes(garbage=4, deflate=True)
            finally:
                dst.close()
                src.close()

    def _crop_local_figures(
        self,
        pdf_path: Path,
        page_idx: int,
        md_text: str,
        ref_dims: tuple[int, int],
        min_crop_dpi: int = 180,
        doc: pymupdf.Document | None = None,
        pdf_page_idx: int | None = None,
    ) -> tuple[str, dict[str, bytes]]:
        """Crop color figures directly from original PDF using PaddleOCR box coordinates."""
        refs = list(dict.fromkeys(_IMG_REF_RE.findall(md_text)))
        if not refs:
            return md_text, {}

        ref_w, ref_h = ref_dims
        if ref_w <= 0 or ref_h <= 0:
            return md_text, {}

        extracted: dict[str, bytes] = {}
        rewritten = md_text
        owns_doc = doc is None
        with PYMUPDF_LOCK:
            active_doc = pymupdf.open(str(pdf_path)) if owns_doc else doc
            assert active_doc is not None
            try:
                page = active_doc[page_idx if pdf_page_idx is None else pdf_page_idx]
                rect = page.rect
                for old_rel in refs:
                    m = _IMG_BOX_RE.search(old_rel)
                    if not m:
                        continue
                    x1, y1, x2, y2 = (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
                    if x2 <= x1 or y2 <= y1:
                        continue
                    # Clamp coordinates to reference image bounds
                    fx0 = max(0.0, min(1.0, x1 / ref_w))
                    fy0 = max(0.0, min(1.0, y1 / ref_h))
                    fx1 = max(0.0, min(1.0, x2 / ref_w))
                    fy1 = max(0.0, min(1.0, y2 / ref_h))
                    if fx1 <= fx0 or fy1 <= fy0:
                        continue

                    clip = pymupdf.Rect(
                        rect.x0 + fx0 * rect.width,
                        rect.y0 + fy0 * rect.height,
                        rect.x0 + fx1 * rect.width,
                        rect.y0 + fy1 * rect.height,
                    )
                    # Render cropped figure in crisp RGB color directly from source PDF
                    # Scale DPI up for tiny MediaBox pages and cap for abnormally huge MediaBox pages
                    ref_dpi = max(ref_w / max(1.0, rect.width), ref_h / max(1.0, rect.height)) * 72.0
                    if ref_dpi < 72.0:
                        clip_dpi = max(12, int(round(ref_dpi * 1.25)))
                    else:
                        clip_dpi = min(6000, int(round(max(min_crop_dpi, self.render_dpi, ref_dpi))))
                    pix = page.get_pixmap(dpi=clip_dpi, clip=clip, colorspace=pymupdf.csRGB, alpha=False)
                    w, h = pix.width, pix.height
                    if w < 2 or h < 2:
                        del pix
                        continue
                    base_name = posixpath.basename(old_rel)
                    # Ensure unique per-page filename inside chunk ZIP (avoids repeated header/footer logo collisions)
                    new_rel = f"imgs/p{page_idx:04d}_{base_name}"
                    if new_rel.lower().endswith(".png"):
                        img_bytes = pix.tobytes("png")
                    else:
                        img_bytes = pix.tobytes("jpeg", jpg_quality=self.crop_jpg_quality)
                    del pix
                    extracted[new_rel] = img_bytes
                    for cand in (f"./{old_rel}", old_rel):
                        rewritten = rewritten.replace(f'src="{cand}"', f'src="{new_rel}"')
                        rewritten = rewritten.replace(f"src='{cand}'", f"src='{new_rel}'")
                        rewritten = rewritten.replace(f"({cand})", f"({new_rel})")
            finally:
                if owns_doc:
                    active_doc.close()

        return rewritten, extracted

    def _post_layout_parsing(
        self,
        body: dict[str, Any],
        *,
        context: str,
        retries: int | None = None,
        page_count: int = 1,
        forced_endpoint: str | None = None,
    ) -> tuple[dict[str, Any], int, int]:
        base_attempts = max(1, int(retries if retries is not None else self.max_retries))
        attempts = (
            base_attempts
            if forced_endpoint
            else (max(base_attempts, len(self.base_urls) + 1) if len(self.base_urls) > 1 else base_attempts)
        )
        payload_bytes = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        last_exc: Exception | None = None
        tried_urls: set[str] = set()

        for attempt in range(1, attempts + 1):
            if forced_endpoint:
                endpoint = forced_endpoint.rstrip("/")
                with self._ep_lock:
                    self._ep_inflight[endpoint] = self._ep_inflight.get(endpoint, 0) + 1
                    self.endpoint_stats.setdefault(endpoint, {"requests": 0, "pages": 0, "errors": 0})
            else:
                endpoint = self._acquire_endpoint(tried_urls)
            ep_tag = endpoint.rsplit("://", 1)[-1]
            ok = False
            try:
                try:
                    resp = self.session.post(
                        f"{endpoint}/layout-parsing",
                        data=payload_bytes,
                        headers={"Content-Type": "application/json"},
                        timeout=self.timeout,
                    )
                except requests.RequestException as exc:
                    last_exc = exc
                    tried_urls.add(endpoint)
                    # Reset thread-local session in case of stale keep-alive socket
                    self._local.session = None
                    if attempt < attempts:
                        failover = (not forced_endpoint) and len(tried_urls) < len(self.base_urls)
                        delay = 0.0 if failover else min(30.0, self.retry_backoff * attempt)
                        print(
                            f"[retry {attempt}/{attempts}] {context}@{ep_tag} 网络异常: {exc}，"
                            f"{'立即切换备用节点重试...' if failover else f'{delay:.0f}s 后重试...'}",
                            flush=True,
                        )
                        if delay > 0:
                            time.sleep(delay)
                        continue
                    raise ScanClientError(f"{context}@{ep_tag} failed after {attempt} attempts: {exc}") from exc

                if resp.status_code in _TRANSIENT_HTTP_CODES and attempt < attempts:
                    tried_urls.add(endpoint)
                    failover = (not forced_endpoint) and len(tried_urls) < len(self.base_urls)
                    delay = 0.0 if failover else min(30.0, self.retry_backoff * attempt * 1.5)
                    print(
                        f"[retry {attempt}/{attempts}] {context}@{ep_tag} HTTP {resp.status_code}，"
                        f"{'立即切换备用节点重试...' if failover else f'{delay:.0f}s 后重试...'}",
                        flush=True,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue

                if not resp.ok:
                    raise ScanClientError(
                        f"{context}@{ep_tag} failed (HTTP {resp.status_code}): {resp.text[:400]}"
                    )

                data = resp.json()
                if data.get("errorCode", 0) != 0:
                    err_msg = data.get("errorMsg") or str(data)
                    tried_urls.add(endpoint)
                    if attempt < attempts:
                        failover = (not forced_endpoint) and len(tried_urls) < len(self.base_urls)
                        delay = 0.0 if failover else min(30.0, self.retry_backoff * attempt)
                        print(
                            f"[retry {attempt}/{attempts}] {context}@{ep_tag} errorCode={data.get('errorCode')} ({err_msg})，"
                            f"{'立即切换备用节点重试...' if failover else f'{delay:.0f}s 后重试...'}",
                            flush=True,
                        )
                        if delay > 0:
                            time.sleep(delay)
                        continue
                    raise ScanClientError(f"{context}@{ep_tag} errorCode={data.get('errorCode')}: {err_msg}")

                ok = True
                return data, len(payload_bytes), len(resp.content)
            finally:
                self._release_endpoint(endpoint, ok=ok, page_count=page_count if ok else 0)

        raise ScanClientError(f"{context} failed: {last_exc}")

    def process_chunk_to_zip(
        self,
        chunk_pdf: Path,
        save_zip_path: Path,
        *,
        optional_payload: dict[str, Any] | None = None,
        inflight_sem: threading.Semaphore | None = None,
        submit_stagger: Any | None = None,
        retries: int | None = None,
        label: str = "",
        remote_stage: dict[str, Any] | None = None,
        global_start_page: int = 1,
        source_page_offset: int = 0,
        chunk_page_count: int | None = None,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Process a chunk PDF (or page slice of a source PDF) via mini-batched /layout-parsing calls."""
        t0 = time.monotonic()
        payload = dict(optional_payload or {})
        use_unwarp = bool(payload.get("useDocUnwarping", False)) if self.allow_doc_preprocessor else False
        use_orient = bool(payload.get("useDocOrientationClassify", False)) if self.allow_doc_preprocessor else False
        need_hi_res = bool(payload.get("minPixels"))

        eff_dpi = max(self.render_dpi, 180) if need_hi_res else self.render_dpi
        eff_max_long = max(self.max_long_edge, 2200) if need_hi_res else self.max_long_edge

        if chunk_page_count is not None and chunk_page_count > 0:
            total_pages = int(chunk_page_count)
            doc_total_pages = total_pages
        else:
            with PYMUPDF_LOCK:
                doc = pymupdf.open(str(chunk_pdf))
                try:
                    total_pages = len(doc)
                    doc_total_pages = total_pages
                finally:
                    doc.close()

        if total_pages <= 0:
            raise ScanClientError(f"[{label}] Chunk PDF has 0 pages: {chunk_pdf}")

        raw_pdf_size = chunk_pdf.stat().st_size
        if source_page_offset > 0 or (chunk_page_count is not None and doc_total_pages == total_pages):
            # Approximate proportional raw PDF size when reading directly from full book PDF
            try:
                with PYMUPDF_LOCK:
                    with pymupdf.open(str(chunk_pdf)) as _sz_doc:
                        full_pages = max(1, len(_sz_doc))
                if full_pages > total_pages:
                    raw_pdf_size = int(raw_pdf_size * (total_pages / full_pages))
            except Exception:
                pass
        batches: list[list[int]] = [
            list(range(i, min(i + self.batch_pages, total_pages)))
            for i in range(0, total_pages, self.batch_pages)
        ]

        # Check whether pre-uploaded remote JPEGs on a specific node can be used directly (zero HTTP upload!)
        staged_endpoint: str | None = None
        staged_dir: str | None = None
        staged_dims: dict[str, list[int]] | None = None
        if (
            remote_stage
            and self.upload_mode == "jpeg"
            and not use_unwarp
            and not use_orient
        ):
            ep = str(remote_stage.get("endpoint") or "").rstrip("/")
            rdir = str(remote_stage.get("remoteDir") or "").rstrip("/")
            sdims = remote_stage.get("dims")
            if ep in self.base_urls and rdir and isinstance(sdims, dict):
                needed_keys = [str(global_start_page + i) for i in range(total_pages)]
                if all(k in sdims for k in needed_keys):
                    staged_endpoint = ep
                    staged_dir = rdir
                    staged_dims = sdims

        # Decide whether local cropping is geometrically valid (no warp/rotation + known JPEG pixel dims)
        can_local_crop = (
            self.md_images == "local"
            and self.upload_mode == "jpeg"
            and not use_unwarp
            and not use_orient
        )
        want_server_imgs = (self.md_images == "server") or (
            self.md_images == "local" and not can_local_crop
        )

        def _run_batch(batch_idx: int, page_indices: list[int]) -> dict[str, Any]:
            # Prepare upload payload outside semaphore so local PyMuPDF rendering overlaps with remote GPU!
            dims_list: list[tuple[int, int]] | None = None
            forced_ep: str | None = None
            mode_used = self.upload_mode
            pdf_indices = [source_page_offset + idx for idx in page_indices]

            if staged_endpoint and staged_dir and staged_dims is not None:
                g_pages = [global_start_page + idx for idx in page_indices]
                dims_list = [(int(staged_dims[str(gp)][0]), int(staged_dims[str(gp)][1])) for gp in g_pages]
                upload_bin_bytes = 0
                req_body: dict[str, Any] = {
                    "files": [f"{staged_dir}/p{gp:04d}.jpg" for gp in g_pages],
                    "fileType": 1,
                }
                forced_ep = staged_endpoint
                mode_used = "jpeg"
            elif mode_used == "auto":
                pdf_bytes = self._slice_batch_pdf(chunk_pdf, pdf_indices)
                # Keep raw PDF only when compact (<100KB/page) and we don't need local bbox coords
                if len(pdf_bytes) <= 100 * 1024 * len(page_indices) and not can_local_crop:
                    upload_bin_bytes = len(pdf_bytes)
                    req_body = {
                        "file": base64.b64encode(pdf_bytes).decode("ascii"),
                        "fileType": 0,
                    }
                    mode_used = "pdf"
                else:
                    jpegs, dims_list = self._render_batch_jpegs(
                        chunk_pdf,
                        pdf_indices,
                        target_dpi=eff_dpi,
                        max_long_edge=eff_max_long,
                    )
                    upload_bin_bytes = sum(len(b) for b in jpegs)
                    req_body = {
                        "files": [base64.b64encode(b).decode("ascii") for b in jpegs],
                        "fileType": 1,
                    }
                    mode_used = "jpeg"
            elif mode_used == "pdf":
                pdf_bytes = self._slice_batch_pdf(chunk_pdf, pdf_indices)
                upload_bin_bytes = len(pdf_bytes)
                req_body = {
                    "file": base64.b64encode(pdf_bytes).decode("ascii"),
                    "fileType": 0,
                }
            else:
                jpegs, dims_list = self._render_batch_jpegs(
                    chunk_pdf,
                    pdf_indices,
                    target_dpi=eff_dpi,
                    max_long_edge=eff_max_long,
                )
                upload_bin_bytes = sum(len(b) for b in jpegs)
                req_body = {
                    "files": [base64.b64encode(b).decode("ascii") for b in jpegs],
                    "fileType": 1,
                }
                mode_used = "jpeg"

            batch_can_local_crop = (
                self.md_images == "local"
                and mode_used == "jpeg"
                and dims_list is not None
                and not use_unwarp
                and not use_orient
            )
            batch_server_imgs = (self.md_images == "server") or (
                self.md_images == "local" and not batch_can_local_crop
            )

            req_body.update(
                {
                    "returnPrunedResult": self.return_pruned_result,
                    "compactPrunedResult": self.return_pruned_result,
                    "returnMarkdownImages": batch_server_imgs,
                    "useDocOrientationClassify": use_orient,
                    "useDocUnwarping": use_unwarp,
                    "useChartRecognition": False,
                    "useSealRecognition": False,
                    "prettifyMarkdown": False,
                    "showFormulaNumber": False,
                }
            )
            for k in _AUTODL_PASSTHROUGH_KEYS:
                if k in payload and payload[k] is not None:
                    req_body[k] = payload[k]

            ctx = f"{label}#b{batch_idx + 1}/{len(batches)}(p{page_indices[0] + 1}-{page_indices[-1] + 1})"
            active_sem = (
                self._ep_sems[forced_ep]
                if (forced_ep is not None and forced_ep in self._ep_sems)
                else inflight_sem
            )
            if active_sem is not None:
                active_sem.acquire()
            try:
                if submit_stagger is not None:
                    submit_stagger.wait_turn()
                try:
                    resp_json, up_http_bytes, dn_http_bytes = self._post_layout_parsing(
                        req_body,
                        context=ctx,
                        retries=retries,
                        page_count=len(page_indices),
                        forced_endpoint=forced_ep,
                    )
                except ScanClientError as exc:
                    # Graceful fallback to inline Base64 upload if a staged remote file was missing/cleaned
                    if forced_ep is not None and ("Invalid file path" in str(exc) or "HTTP 400" in str(exc)):
                        jpegs, dims_list = self._render_batch_jpegs(
                            chunk_pdf,
                            pdf_indices,
                            target_dpi=eff_dpi,
                            max_long_edge=eff_max_long,
                        )
                        upload_bin_bytes = sum(len(b) for b in jpegs)
                        req_body["files"] = [base64.b64encode(b).decode("ascii") for b in jpegs]
                        resp_json, up_http_bytes, dn_http_bytes = self._post_layout_parsing(
                            req_body,
                            context=f"{ctx}[fallback]",
                            retries=retries,
                            page_count=len(page_indices),
                        )
                    else:
                        raise
            finally:
                if active_sem is not None:
                    active_sem.release()

            res = resp_json.get("result") or {}
            layout_pages = res.get("layoutParsingResults") or []
            if len(layout_pages) != len(page_indices):
                raise ScanClientError(
                    f"[{ctx}] Page count mismatch: expected {len(page_indices)}, got {len(layout_pages)}"
                )

            out_pages: list[tuple[int, str, dict[str, bytes], dict[str, Any] | None]] = []
            local_crop_cnt = 0
            server_img_cnt = 0

            crop_doc: pymupdf.Document | None = None
            crop_lock_held = False
            try:
                for local_pos, (page_idx, page_obj) in enumerate(
                    zip(page_indices, layout_pages, strict=True)
                ):
                    md_obj = page_obj.get("markdown") or {}
                    md_text = str(md_obj.get("text") or "")
                    pruned_raw = page_obj.get("prunedResult")
                    if pruned_raw is None:
                        pruned_raw = page_obj.get("layoutScore") or page_obj.get("layoutTelemetry")
                    pruned_telemetry = _compact_pruned_telemetry(pruned_raw)
                    assets: dict[str, bytes] = {}

                    if batch_can_local_crop and dims_list is not None:
                        if _IMG_REF_RE.search(md_text):
                            if not crop_lock_held:
                                PYMUPDF_LOCK.acquire()
                                crop_lock_held = True
                            if crop_doc is None:
                                crop_doc = pymupdf.open(str(chunk_pdf))
                            md_text, assets = self._crop_local_figures(
                                chunk_pdf,
                                page_idx,
                                md_text,
                                dims_list[local_pos],
                                doc=crop_doc,
                                pdf_page_idx=source_page_offset + page_idx,
                            )
                            local_crop_cnt += len(assets)
                    elif batch_server_imgs:
                        srv_imgs = md_obj.get("images") or {}
                        for old_rel, b64_val in srv_imgs.items():
                            if not isinstance(b64_val, str):
                                continue
                            norm_old = posixpath.normpath(old_rel.replace("\\", "/")).lstrip("/")
                            base_name = posixpath.basename(norm_old)
                            new_rel = f"imgs/p{page_idx:04d}_{base_name}"
                            raw_img = base64.b64decode(b64_val)
                            assets[new_rel] = _reencode_image_bytes(
                                raw_img, new_rel, jpg_quality=self.crop_jpg_quality
                            )
                            server_img_cnt += 1
                            for cand in (f"./{norm_old}", norm_old):
                                md_text = md_text.replace(f'src="{cand}"', f'src="{new_rel}"')
                                md_text = md_text.replace(f"src='{cand}'", f"src='{new_rel}'")
                                md_text = md_text.replace(f"({cand})", f"({new_rel})")

                    out_pages.append((page_idx, md_text, assets, pruned_telemetry))
            finally:
                try:
                    if crop_doc is not None:
                        crop_doc.close()
                finally:
                    if crop_lock_held:
                        PYMUPDF_LOCK.release()

            return {
                "pages": out_pages,
                "upload_bin_bytes": upload_bin_bytes,
                "upload_http_bytes": up_http_bytes,
                "download_http_bytes": dn_http_bytes,
                "local_crop_cnt": local_crop_cnt,
                "server_img_cnt": server_img_cnt,
            }

        batch_workers = max(1, min(self.sub_workers, len(batches)))
        batch_results: list[dict[str, Any]] = []
        if batch_workers == 1:
            for bi, p_idxs in enumerate(batches):
                batch_results.append(_run_batch(bi, p_idxs))
        else:
            with ThreadPoolExecutor(max_workers=batch_workers) as pool:
                futs = [pool.submit(_run_batch, bi, p_idxs) for bi, p_idxs in enumerate(batches)]
                for fut in as_completed(futs):
                    batch_results.append(fut.result())

        # Assemble pages in exact order
        pages_by_idx: dict[int, tuple[str, dict[str, bytes], dict[str, Any] | None]] = {}
        up_bin_total = 0
        up_http_total = 0
        dn_http_total = 0
        local_crop_total = 0
        server_img_total = 0

        for br in batch_results:
            up_bin_total += br["upload_bin_bytes"]
            up_http_total += br["upload_http_bytes"]
            dn_http_total += br["download_http_bytes"]
            local_crop_total += br["local_crop_cnt"]
            server_img_total += br["server_img_cnt"]
            for p_idx, md_txt, assets, pruned_tel in br["pages"]:
                pages_by_idx[p_idx] = (md_txt, assets, pruned_tel)

        ordered_texts: list[str] = []
        ordered_img_counts: list[int] = []
        ordered_pruned: list[dict[str, Any] | None] = []
        all_assets: dict[str, bytes] = {}
        for i in range(total_pages):
            txt, assets, pruned_tel = pages_by_idx[i]
            ordered_texts.append(txt)
            ordered_img_counts.append(len(assets))
            ordered_pruned.append(pruned_tel)
            all_assets.update(assets)

        job_id = f"autodl-{uuid.uuid4().hex[:12]}"
        quality_report = evaluate_chunk_markdown_quality(
            job_id,
            ordered_texts,
            ordered_img_counts,
            ordered_pruned,
        )

        # Write pd-ocr compatible ZIP atomically
        out_path = Path(save_zip_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for i, txt in enumerate(ordered_texts):
                zf.writestr(f"doc_{i}.md", txt.encode("utf-8"))
            merged_chunk_md = "\n\n".join(t.strip() for t in ordered_texts if t.strip()) + "\n"
            zf.writestr("document.md", merged_chunk_md.encode("utf-8"))
            zf.writestr(
                "quality_report.json",
                json.dumps(quality_report, ensure_ascii=False, indent=2).encode("utf-8"),
            )
            for rel_path, img_bytes in all_assets.items():
                zf.writestr(rel_path, img_bytes)
        tmp_path.replace(out_path)

        elapsed = max(0.001, time.monotonic() - t0)
        with self._stats_lock:
            self.stats["pages"] += total_pages
            self.stats["raw_pdf_bytes"] += raw_pdf_size
            self.stats["upload_binary_bytes"] += up_bin_total
            self.stats["upload_http_bytes"] += up_http_total
            self.stats["download_http_bytes"] += dn_http_total
            self.stats["local_cropped_images"] += local_crop_total
            self.stats["server_images"] += server_img_total
            self.stats["requests"] += len(batches)

        saved_pct = (1.0 - up_bin_total / max(1, raw_pdf_size)) * 100.0
        bw_info = {
            "rawPdfBytes": raw_pdf_size,
            "uploadBinaryBytes": up_bin_total,
            "uploadHttpBytes": up_http_total,
            "downloadHttpBytes": dn_http_total,
            "savedPct": round(saved_pct, 1),
            "localCroppedImages": local_crop_total,
            "serverImages": server_img_total,
            "elapsedSec": round(elapsed, 2),
            "pagesPerSec": round(total_pages / elapsed, 2),
            "batches": len(batches),
            "wantServerImgs": want_server_imgs,
            "staged": bool(staged_endpoint),
            "stagedEndpoint": staged_endpoint,
        }
        return job_id, quality_report, bw_info
