"""Lossless page-aware Markdown segmentation for retrieval."""
from __future__ import annotations

import re

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_ENV = re.compile(r"\\begin\{([A-Za-z*]+)\}")
_TABLE = re.compile(r"<table(?:\s|>)", re.I)
_IMAGE = re.compile(r"""(!\[[^\]\n]*\]\(|<img\b[^>]*?\bsrc=["'])(?:\./)?(imgs/[^\s"')]+)(["')])""", re.I)


class Markdown:
    """Carry open block delimiters across physical page boundaries."""

    def __init__(self):
        self.close = None
        self.code = False

    def line(self, line):
        """Return whether the line is protected and whether it is literal code."""
        if self.close:
            code = self.code
            if self.close.search(line):
                self.close = None
                self.code = False
            return True, code
        fence = _FENCE.match(line)
        if fence:
            mark = fence[1]
            self.close = re.compile(r"^ {0,3}" + mark[0] + "{%d,}" % len(mark) + r"\s*$")
            self.code = True
            return True, True
        if line.startswith(("    ", "\t")):
            return True, True
        if match := _TABLE.search(line):
            end = re.compile("</table\\s*>", re.I)
        elif match := _ENV.search(line):
            end = re.compile(re.escape(r"\end{" + match[1] + "}"))
        elif match := re.search(r"\$\$|\\\[", line):
            end = re.compile(re.escape("$$" if match[0] == "$$" else r"\]"))
        else:
            return False, False
        if not end.search(line, match.end()):
            self.close = end
        return True, False


def rewrite_page(text, state, copy_image):
    """Use root-relative package paths in JSONL and document-relative ones in pages/."""
    root, local, assets = [], [], {}
    for line in text.splitlines(keepends=True):
        _, literal = state.line(line)
        if literal:
            root.append(line)
            local.append(line)
            continue

        def replace(match, prefix):
            old = match[2]
            if old not in assets:
                assets[old] = copy_image(old)
            if assets[old] is None:
                return "[image omitted]"
            return match[1] + prefix + assets[old] + match[3]

        for index, segment in enumerate(re.split(r"(`+[^`]+`+)", line)):
            if index % 2:
                root.append(segment)
                local.append(segment)
            else:
                root.append(_IMAGE.sub(lambda m: replace(m, ""), segment))
                local.append(_IMAGE.sub(lambda m: replace(m, "../"), segment))
    return "".join(root), "".join(local), list(assets.values())


def blocks(pages):
    """Yield lists of (page, start, end). Each nonempty source character appears once."""
    state = Markdown()
    current = []
    for page in pages:
        pos = 0
        for line in page["text"].splitlines(keepends=True):
            protected, _ = state.line(line)
            end = pos + len(line)
            if current and current[-1][0] is page:
                current[-1] = (page, current[-1][1], end)
            else:
                current.append((page, pos, end))
            pos = end
            if not protected and not line.strip():
                yield current
                current = []
        if current and not state.close:
            yield current
            current = []
    if current:
        yield current


def _units(pages, target):
    for block in blocks(pages):
        # A giant, unformatted prose paragraph may still have safe sentence boundaries.
        if len(block) == 1:
            page, start, end = block[0]
            text = page["text"][start:end]
            if (len(text) > target and not re.search(r"[^\w\s.,!?，。！？、：；“”’']", text)
                    and not any(line.startswith(("    ", "\t")) for line in text.splitlines())):
                tail = start
                for m in re.finditer(r"[。！？]|[.!?](?=\s|$)", text):
                    cut = start + m.end()
                    if text[m.end():m.end()+1].isspace():
                        cut += 1
                    yield [(page, tail, cut)]
                    tail = cut
                if tail < end:
                    yield [(page, tail, end)]
                continue
        yield block


def chunks(pages, target):
    """Soft character target. Keep multi-page structures and their source offsets intact."""
    pending = []
    length = 0
    for block in _units(pages, target):
        size = sum(end - start for _, start, end in block)
        if pending and (length + size > target or pending[-1][0] is not block[0][0]):
            yield pending
            pending = []
            length = 0
        pending.extend(block)
        length += size
    if pending:
        yield pending


def chunk_record(parts, number):
    first, last = parts[0][0], parts[-1][0]
    texts, refs, flags, images = [], [], set(), {}
    for page, start, end in parts:
        if refs and refs[-1]["page"] != page["page"]:
            texts.append("\n\n")
        text = page["text"][start:end]
        texts.append(text)
        flags.update(page["issues"])
        for image in page["images"]:
            if image in text:
                images[image] = None
        refs.append(dict(page=page["page"], start=start, end=end))
    return dict(bookId=first["bookId"], chunkId=f'{first["bookId"]}-{number:06d}',
                pageStart=first["page"], pageEnd=last["page"], sections=first["sections"],
                sources=refs, text="".join(texts), issues=sorted(flags), images=list(images))
