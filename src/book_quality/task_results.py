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


def unpack(path, folder, status):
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
        if parts[0].strip() or parts[1::2] != list(
            map(str, range(1, status["pages"] + 1))
        ):
            raise ValueError("页码不连续")
        (folder / "pages").mkdir()
        with (folder / "pages.jsonl").open("w", encoding="utf8") as out:
            for n, (row, body) in enumerate(zip(manifest, parts[2::2], strict=True), 1):
                text = body.strip()
                if (
                    row["page"] != n
                    or hashlib.sha256(text.encode()).hexdigest() != row["bodyDigest"]
                ):
                    raise ValueError("正文校验失败")
                if re.findall(r"!\[[^\]]*\]\(([^)]*)\)", text) != row[
                    "images"
                ] or re.search(r"<img\b", text, re.I):
                    raise ValueError("图片引用不匹配")
                for key, base in (("images", "images"), ("reviewImages", "review")):
                    for name in row[key]:
                        if (
                            not re.fullmatch(rf"{base}/{n:06d}-\d+\.png", name)
                            or hashlib.sha256(z.read(name)).hexdigest()
                            != row["assetDigests"][name]
                        ):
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


def receive(client, status, dest):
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
        unpack(path, folder, status)
        path.replace(folder / "result.zip")
        for item in folder.rglob("*"):
            if item.is_file() and item.name != "result.zip":
                with item.open("rb+") as stream:
                    os.fsync(stream.fileno())
        if dest.exists():
            raise FileExistsError("已有同名成果，未覆盖")
        folder.rename(dest)
