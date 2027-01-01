"""Validate the complete delivery before publishing a local directory."""

import hashlib
import json
import re
import zipfile
import os
from pathlib import Path
from tempfile import TemporaryDirectory


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def check_manifest(info, rows, status, source_digest):
    if not isinstance(info, dict) or info.get("format") != "book":
        raise ValueError("未知成果格式")
    version = info.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"1\.[0-9]+", version):
        raise ValueError("不支持的成果版本")
    generator = info.get("generator")
    if (
        not isinstance(generator, dict)
        or not isinstance(generator.get("model"), str)
        or not generator["model"]
    ):
        raise ValueError("缺少生成模型")
    if "source" in info or source_digest is not None:
        source = info.get("source")
        sha = source.get("sha256") if isinstance(source, dict) else None
        if (
            not isinstance(sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", sha)
            or (source_digest is not None and sha != source_digest)
        ):
            raise ValueError("原书摘要不匹配")
    if (
        not isinstance(rows, list)
        or not rows
        or type(info.get("pageCount")) is not int
        or info["pageCount"] != status["pages"]
        or len(rows) != info["pageCount"]
    ):
        raise ValueError("成果页数不匹配")
    for row in rows:
        if (
            not isinstance(row, dict)
            or type(row.get("page")) is not int
            or row.get("reviewLevel") not in ("ok", "info", "check", "required")
            or not isinstance(row.get("assetDigests"), dict)
            or any(
                not isinstance(row.get(field), list)
                or not all(isinstance(x, str) for x in row[field])
                for field in ("issues", "images", "reviewImages", "reviewReasons")
            )
        ):
            raise ValueError("无效的页面记录")
        if set(row["assetDigests"]) != set(row["images"] + row["reviewImages"]):
            raise ValueError("资源摘要清单不匹配")
    reviews = sum(row["reviewLevel"] in ("required", "check") for row in rows)
    quality = info.get("quality")
    if (
        not isinstance(quality, dict)
        or type(quality.get("reviewPages")) is not int
        or quality["reviewPages"] != reviews
        or status.get("reviewPages") not in (None, reviews)
    ):
        raise ValueError("复核页数不匹配")


def unpack(path, folder, status, *, source_digest=None):
    if path.stat().st_size != status["size"] or digest(path) != status["checksum"]:
        raise ValueError("下载摘要不匹配")
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        if (
            len(set(names)) != len(names)
            or sum(i.file_size for i in z.infolist()) > 16 * 1024**3
        ):
            raise ValueError("异常成果包")
        manifest = json.loads(z.read("pages.json"))
        parts = re.split(r"<!-- page (\d+) -->", z.read("document.md").decode())
        expected = ["document.md", "pages.json", "quality.md"]
        if "manifest.json" in names:
            check_manifest(
                json.loads(z.read("manifest.json")), manifest, status, source_digest
            )
            expected.append("manifest.json")
        if parts[0].strip() or parts[1::2] != list(
            map(str, range(1, status["pages"] + 1))
        ):
            raise ValueError("页码不连续")
        (folder / "pages").mkdir()
        with (folder / "pages.jsonl").open("w", encoding="utf8") as out:
            for n, (row, body) in enumerate(zip(manifest, parts[2::2], strict=True), 1):
                text = body.strip()
                if row["page"] != n or hashlib.sha256(
                    text.encode()
                ).hexdigest() != row.get("bodyDigest"):
                    raise ValueError("正文校验失败")
                if "figureSource" in row and (
                    row["figureSource"] not in row["reviewImages"]
                    or f"({row['figureSource']})" not in text
                ):
                    raise ValueError("原页附件不匹配")
                if re.findall(r"!\[[^\]]*\]\(([^)]*)\)", text) != row[
                    "images"
                ] or re.search(r"<img\b", text, re.I):
                    raise ValueError("图片引用不匹配")
                for key, base in (("images", "images"), ("reviewImages", "review")):
                    for name in row[key]:
                        if not re.fullmatch(
                            rf"{base}/{n:06d}-\d+\.png", name
                        ) or hashlib.sha256(z.read(name)).hexdigest() != row[
                            "assetDigests"
                        ].get(name):
                            raise ValueError("图像校验失败")
                        expected.append(name)
                (folder / "pages" / f"page_{n:04d}.md").write_text(
                    text, encoding="utf8"
                )
                print(
                    json.dumps(
                        dict(
                            page=n,
                            text=text,
                            issues=row["issues"],
                            images=row["images"],
                        ),
                        ensure_ascii=False,
                    ),
                    file=out,
                )
        if sorted(names) != sorted(expected):
            raise ValueError("成果文件清单不匹配")
        for name in expected:
            target = folder / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(z.read(name))
    return manifest


def receive(client, status, dest, *, source_digest=None):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        root = Path(tmp)
        path = root / "result.zip"
        with path.open("xb") as f:
            client.call("/tasks/" + status["id"] + "/result", out=f)
            f.flush()
            os.fsync(f.fileno())
        folder = root / "book"
        folder.mkdir()
        unpack(path, folder, status, source_digest=source_digest)
        path.replace(folder / "result.zip")
        for item in folder.rglob("*"):
            if item.is_file() and item.name != "result.zip":
                with item.open("rb+") as stream:
                    os.fsync(stream.fileno())
        if dest.exists():
            raise FileExistsError("已有同名成果，未覆盖")
        folder.rename(dest)
