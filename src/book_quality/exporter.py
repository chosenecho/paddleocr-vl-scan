"""Portable, deterministic exports from a verified scan. No PDF or gateway required."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager, ExitStack
import json
from pathlib import Path, PurePosixPath
import shutil
import tempfile

from book_quality.artifacts import _digest, _output_digest, _stable_hash
from book_quality.page_journal import writer_lock
from book_quality.rag import Markdown, chunks, chunk_record, rewrite_page


SCHEMA = "paddleocr-scan-export/1"
DEFAULT_CHARS = 1200


class ExportError(ValueError):
    pass


def _line(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf8", newline="\n")


def _files(folder):
    result = {}
    for file in sorted(folder.rglob("*")):
        if file.is_symlink() or file.is_junction():
            raise ExportError(f"Linked paths are not supported: {file}")
        if file.is_file() and file != folder / "manifest.json":
            result[file.relative_to(folder).as_posix()] = _digest(file)
    return result


def _check_destination(dest, source=None):
    if dest.is_symlink() or dest.is_junction():
        raise ExportError(f"Refusing to replace linked directory: {dest}")
    if not dest.exists():
        return
    manifest = dest / "manifest.json"
    if not manifest.is_file() or manifest.is_symlink():
        raise ExportError(f"Choose an unused export directory: {dest}")
    info = json.loads(manifest.read_text(encoding="utf8"))
    if not isinstance(info, dict) or info.get("schema") != SCHEMA or info.get("sha256") != _files(dest):
        raise ExportError(f"Export contains changes. Choose a new --output directory: {dest}")
    if source and info.get("bookId") != source:
        raise ExportError("Destination belongs to another book")


def _page_numbers(report):
    numbers = []
    for plan in report["plans"]:
        first, last = plan["logical_start_page"], plan["logical_end_page"]
        if first < 1 or last < first or (numbers and first != numbers[-1] + 1):
            raise ExportError("Invalid logical page range")
        numbers.extend(range(first, last + 1))
    if not numbers or len(numbers) != report["merge"]["totalMergedPages"]:
        raise ExportError("Merged page count mismatch")
    return numbers


def _quality(report, numbers):
    by_page = defaultdict(set)
    general = set()
    valid = set(numbers)
    for entry in report.get("preQuality", {}).get("issues", []):
        code = entry.get("code", "PRECHECK")
        if not entry.get("pages"):
            general.add(code)
        for n in entry.get("pages") or []:
            if n in valid:
                by_page[n].add(code)
    for row in report.get("ocrProblemPages", []):
        if row["pageNumber"] in valid:
            by_page[row["pageNumber"]].update(row.get("issues") or ["OCR_REVIEW"])
    for check in report["merge"].get("boundaryChecks", []):
        for n in check["betweenPages"]:
            if n in valid:
                by_page[n].update(check.get("warnings", []))
    comparison = report.get("routeSummary", {}).get("shadow", {})
    for mode in ("balanced", "economy"):
        for n in comparison.get(mode, {}).get("mismatches", []):
            if n in valid:
                by_page[n].add("SHADOW_MISMATCH")
    return by_page, sorted(general)


def _sections(report, numbers):
    toc = report.get("toc")
    if toc is None:
        toc = [[1, p["start_title"], p["logical_start_page"]] for p in report["plans"] if p.get("start_title")]
    entries = sorted((row for row in toc if row[2] > 0 and row[1]), key=lambda row: row[2])
    stack, cursor = [], 0
    for n in numbers:
        while cursor < len(entries) and entries[cursor][2] <= n:
            level, title, _ = entries[cursor]
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            cursor += 1
        yield [title for _, title in stack]


def _build(root, dest, report, fmt, limit):
    if fmt not in ("all", "markdown", "jsonl") or limit < 1:
        raise ExportError("Choose all, markdown or jsonl and a positive --chunk-chars")
    numbers = _page_numbers(report)
    expected = {f"page_{n:04d}.md" for n in numbers}
    if expected != {p.name for p in (root/"pages").glob("page_*.md")}:
        raise ExportError("Missing or unexpected page files")
    filename = PurePosixPath(report["sourcePdf"].replace(chr(92), "/")).name
    source = dict(fileName=filename, size=report["fileSizeBytes"], mtimeNs=report["fileMtimeNs"])
    book = _stable_hash(source)
    metadata = dict(schema=SCHEMA, bookId=book, source=source, modelIdentity=report["modelIdentity"],
                    configHash=report["configHash"], mode=report.get("mode", report.get("routing")),
                    firstPage=numbers[0], lastPage=numbers[-1], pageCount=len(numbers))
    _write(dest/"metadata.json", _line(metadata))
    issues, general = _quality(report, numbers)
    images = {}
    mapping = []
    md, rag = fmt != "jsonl", fmt != "markdown"

    def copy_image(rel):
        if rel in images:
            return images[rel]
        parts = rel.split("/")
        if any(x in ("", ".", "..") or ":" in x or chr(92) in x for x in parts):
            raise ExportError(f"Unsafe image path: {rel}")
        path = root
        for part in parts:
            path /= part
            if path.is_symlink() or path.is_junction():
                raise ExportError(f"Linked image: {rel}")
        if not path.exists() and report.get("imageMode") == "none":
            return None
        if not path.is_file() or not path.stat().st_size:
            raise ExportError(f"Missing or empty image: {rel}")
        target = "images/" + "/".join(parts[1:])
        (dest/target).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest/target)
        images[rel] = target
        return target

    def rows(document, pages):
        markup = Markdown()
        for n, sections in zip(numbers, _sections(report, numbers), strict=True):
            rel = f"pages/page_{n:04d}.md"
            if (root/rel).is_symlink():
                raise ExportError(f"Linked page: {rel}")
            text = (root/rel).read_text(encoding="utf8")
            body, local, assets = rewrite_page(text, markup, copy_image)
            if None in assets:
                issues[n].add("IMAGES_OMITTED")
                assets = [asset for asset in assets if asset]
            if n == numbers[-1] and markup.close:
                issues[n].add("UNCLOSED_STRUCTURE")
            if not body.strip():
                issues[n].add("EMPTY_OCR_PAGE")
            if md:
                _write(dest/rel, local)
                if body.strip():
                    if document.tell():
                        document.write("\n\n")
                    document.write(body.strip())
            row = dict(bookId=book, page=n, sections=sections, text=body, images=assets,
                       issues=sorted(issues[n]))
            if rag:
                pages.write(_line(row))
            mapping.append(dict(page=n, markdown=rel if md else None, jsonlLine=len(mapping)+1 if rag else None))
            yield row
        if md:
            document.write("\n")

    with ExitStack() as stack:
        def stream(name):
            path = dest/name
            path.parent.mkdir(parents=True, exist_ok=True)
            return stack.enter_context(path.open("w", encoding="utf8", newline="\n"))
        records = rows(stream("document.md") if md else None, stream("rag/pages.jsonl") if rag else None)
        count = 0
        if rag:
            out = stream("rag/chunks.jsonl")
            for count, parts in enumerate(chunks(records, limit), 1):
                out.write(_line(chunk_record(parts, count)))
        else:
            for _ in records:
                pass

    items = [dict(page=n, issues=sorted(issues[n])) for n in numbers if issues[n]]
    stats = Counter(code for row in items for code in row["issues"])
    quality = dict(bookId=book, pageCount=len(numbers), reviewPages=len(items),
                   issueCounts=dict(stats), bookIssues=general)
    _write(dest/"quality/report.json", _line(quality))
    _write(dest/"quality/issues.jsonl", "".join(map(_line, items)))
    lines = [f"# {filename} 复核清单", "", f"共 {len(numbers)} 页，建议复核 {len(items)} 页。", ""]
    if general:
        lines.append("全书问题  " + "、".join(general))
    for item in items:
        n = item["page"]
        label = f"[第 {n} 页](../pages/page_{n:04d}.md)" if md else f"第 {n} 页"
        lines.append(f"- {label}  " + "、".join(item["issues"]))
    _write(dest/"quality/summary.md", "\n".join(lines)+"\n")
    manifest = dict(schema=SCHEMA, bookId=book, sourceDigest=report["outputDigest"], format=fmt,
                    chunkChars=limit if rag else None, chunkCount=count, pages=mapping, sha256=_files(dest))
    _write(dest/"manifest.json", _line(manifest))
    return dict(bookId=book, pages=len(numbers), chunks=count, images=len(images), reviewPages=len(items))


@contextmanager
def publish_export(root, report, dest, fmt="all", limit=DEFAULT_CHARS):
    """Keep the old export available for rollback through the book's database commit."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".export-", ignore_cleanup_errors=True) as tmp:
        fresh, old = Path(tmp)/"new", Path(tmp)/"old"
        result = _build(root, fresh, report, fmt, limit)
        _check_destination(dest, result["bookId"] if dest != root/"export" else None)
        with ExitStack() as rollback:
            if dest.exists():
                dest.replace(old)
                rollback.callback(old.replace, dest)
            fresh.replace(dest)
            rollback.callback(dest.replace, fresh)
            yield result
            rollback.pop_all()


def export_book(root, dest=None, fmt="all", limit=DEFAULT_CHARS):
    root = Path(root).resolve()
    if not (root/"report.json").is_file():
        raise ExportError(f"Missing scan report: {root}")
    dest = Path(dest).absolute() if dest else root/"export"
    resolved = dest.resolve()
    if resolved == root or resolved in root.parents or (root in resolved.parents and resolved != root/"export"):
        raise ExportError("Use the default export folder or an independent directory")
    for folder in ("pages", "imgs", "overlap", "document.md", "report.json"):
        path = root/folder
        if path.is_symlink() or path.is_junction():
            raise ExportError(f"Linked scan component: {folder}")
    with writer_lock(root):
        report = json.loads((root/"report.json").read_text(encoding="utf8"))
        if report.get("outputDigest") != _output_digest(root):
            raise ExportError("Scan checksum mismatch. Repair the source output before exporting")
        with publish_export(root, report, dest, fmt, limit) as result:
            if report["outputDigest"] != _output_digest(root):
                raise ExportError("Source changed during export")
            return result


def verify_export(folder):
    if not folder.is_dir():
        raise ExportError(f"No export found at {folder}")
    _check_destination(folder)
