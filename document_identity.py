"""Identify a document's language and Chinese title from its opening pages."""
from dataclasses import dataclass
from pathlib import Path
import re


HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
LATIN = re.compile(r"[A-Za-z]")
NOT_TITLE = re.compile(r"^(?:摘要|關鍵詞|关键词|目录|目錄|前言|引言|绪论|技术手册|技術手冊|"
                       r"产品使用说明|使用说明|译者|翻译|作者|单位|通讯作者|基金项目|参考文献)"
                       r"(?:$|[\s:：])")
DOI = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.I)
GENERIC = {"中文", "中文翻译", "中文版", "中文译本", "译文", "文档", "未命名", "全文"}


@dataclass(frozen=True)
class Identity:
    language: str = ""
    chinese_title: str = ""
    doi: str = ""


def _language(text):
    han = len(HAN.findall(text))
    latin = len(LATIN.findall(text))
    if re.search(r"[ぁ-ヿ가-힣]", text) and han < len(text) // 3:
        return ""
    if han >= 3 and han * 6 >= latin:
        return "zh"
    if latin >= 12 and latin > han * 8:
        return "en"
    return ""


def _plausible(text):
    return (2 <= len(text) <= 220 and text not in GENERIC and not NOT_TITLE.match(text)
            and not re.search(r"(?:https?://|www\.|@|[。；;]$)", text, re.I))


def _join_rows(rows):
    title = ""
    for row in rows:
        part = row.strip()
        if title and part and title[-1].isascii() and title[-1].isalnum() and part[0].isascii() and part[0].isalnum():
            title += " "
        title += part
    return title


def _pdf_heading(lines, height):
    # Among the opening page's headings, prefer a prominent title above the
    # abstract. Consecutive title lines can come from separate PDF text blocks.
    lines = sorted(lines, key=lambda line: (round(line[1][1], 1), line[1][0]))
    groups = []
    group = []
    for text, box, size in lines:
        if box[1] > height * .78:
            break
        if re.match(r"^(摘要|Abstract)\s*[:：]?", text, re.I):
            break
        if not _plausible(text):
            group = []
            continue
        if group:
            _, prev, old_size = group[-1]
            leading = box[1] - prev[1]
            aligned = (abs(prev[0] - box[0]) <= size * 2 or
                       abs(prev[0] + prev[2] - box[0] - box[2]) <= size * 3)
            if not (.88 <= size / old_size <= 1.13 and .48 * size <= leading <= 1.75 * size
                    and aligned and len(group) < 4):
                group = []
        if not group:
            groups.append(group)
        group.append((text, box, size))
    candidates = []
    for group in groups:
        text = _join_rows(row[0] for row in group)
        if not _plausible(text) or len(HAN.findall(text)) < 2:
            continue
        _, rect, size = group[0]
        if len(text) > 120 or size < 7 or text.count("，") > 2:
            continue
        score = size * (1 - .23 * rect[1] / height)
        candidates.append((score, text))
    return max(candidates, key=lambda entry: entry[0])[1] if candidates else ""


def _pdf(path):
    import pymupdf
    with pymupdf.open(path) as doc:
        headings, pages, identifiers = [], [], []
        for i in range(min(2, len(doc))):
            page = doc[i]
            lines = []
            for block in page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)["blocks"]:
                for line in block.get("lines", ()):
                    spans = [s for s in line["spans"] if s["text"].strip() and s["size"] > 0]
                    if not spans:
                        continue
                    text = "".join(s["text"] for s in line["spans"]).strip()
                    main = max(spans, key=lambda s: len(s["text"].strip()))
                    lines.append((text, line["bbox"], main["size"]))
            pages.append("\n".join(row[0] for row in lines))
            headings.append(_pdf_heading(lines, page.cropbox.height))
            if i == 0:
                # Exclude references in the body. An ambiguous front page supplies no DOI.
                front = re.split(r"(?:\babstract\b|摘要|references|参考文献)", pages[0], 1, flags=re.I)[0]
                identifiers = {m[0].rstrip(".,;").casefold() for m in DOI.finditer(front)}
        return "\n".join(pages), next((h for h in headings if h), ""), next(iter(identifiers)) if len(identifiers) == 1 else ""


def _word(path):
    from docx import Document
    doc = Document(path)
    paragraphs = [p for p in doc.paragraphs[:24] if p.text.strip()]
    candidates = [p for p in paragraphs[:6] if HAN.search(p.text) and _plausible(p.text.strip())]
    heading = next((p.text.strip() for p in candidates if p.style and
                    p.style.style_id in ("Title", "Heading1")), "")
    if not heading and candidates and candidates[0] is paragraphs[0]:
        heading = candidates[0].text.strip()
    return "\n".join(p.text for p in paragraphs), heading, ""


def inspect_document(path, metadata_title=""):
    from zipfile import BadZipFile
    path = Path(path)
    text = heading = doi = ""
    try:
        if path.suffix.lower() == ".pdf":
            text, heading, doi = _pdf(path)
        elif path.suffix.lower() == ".docx":
            from docx.opc.exceptions import PackageNotFoundError
            try:
                text, heading, doi = _word(path)
            except (PackageNotFoundError, KeyError):
                pass
    except (OSError, RuntimeError, ValueError, SyntaxError, BadZipFile):
        pass
    language = _language(text) or _language(metadata_title)
    meta = " ".join(metadata_title.split())
    if meta == path.stem or not HAN.search(meta) or not _plausible(meta):
        meta = ""
    title = (meta or heading) if language == "zh" else ""
    return Identity(language, title, doi)
