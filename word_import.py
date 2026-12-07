"""Create a local reading PDF from a Word document, without editing the source."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import html
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import pymupdf as fitz
from docx import Document
from docx.oxml.ns import qn
from lxml import etree


def _soffice():
    names = [shutil.which("soffice.com"), shutil.which("soffice")]
    for key in ("ProgramFiles", "ProgramFiles(x86)"):
        if os.environ.get(key):
            names.append(Path(os.environ[key]) / "LibreOffice/program/soffice.com")
    return next((str(p) for p in names if p and Path(p).is_file()), None)


def _office_pdf(executable, path, workdir=None):
    from office_process import run_office
    # Separate profile: never open the user's running office session.
    with tempfile.TemporaryDirectory(prefix="office_", dir=workdir, ignore_cleanup_errors=True) as tmp:
        folder = Path(tmp)
        profile = folder / "profile"
        user = profile / "user"
        user.mkdir(parents=True)
        (user / "registrymodifications.xcu").write_text(
            '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
            '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
            '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>'
            '<prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop></item>'
            '<item oor:path="/org.openoffice.Office.Writer/Content/Update">'
            '<prop oor:name="Link" oor:op="fuse"><value>0</value></prop></item></oor:items>',
            encoding="utf-8",
        )
        local = folder / ("input" + path.suffix.lower())
        shutil.copyfile(path, local)
        run_office([executable, f"-env:UserInstallation={profile.as_uri()}", "--headless",
             "--nologo", "--norestore", "--convert-to", "pdf:writer_pdf_Export",
             "--outdir", str(folder), str(local)])
        return (folder / "input.pdf").read_bytes()


def _tag(node):
    return etree.QName(node).localname


def _paragraph(node, parts, archive, max_width, max_height, note_reference=None, label=""):
    fragments = []
    def visit(el):
        tag = _tag(el)
        if tag in ("t", "delText"):
            return html.escape(el.text or "") if tag == "t" else ""
        if tag == "br":
            return {"page":"\f", "column":"\v"}.get(el.get(qn("w:type")), "<br/>")
        if tag == "cr":
            return "<br/>"
        if tag in ("footnoteReference", "endnoteReference"):
            return note_reference(tag, el.get(qn("w:id"))) if note_reference else ""
        if tag == "tab":
            return "&#160;&#160;&#160;"
        if tag in ("noBreakHyphen", "softHyphen"):
            return "&#8209;" if tag == "noBreakHyphen" else "&#173;"
        if tag in ("drawing", "pict"):
            image = next(el.iter(qn("a:blip")), None)
            rel = image.get(qn("r:embed")) if image is not None else None
            if not rel:
                image = next((n for n in el.iter() if _tag(n) == "imagedata"), None)
                rel = image.get(qn("r:id")) if image is not None else None
            if rel and rel in parts:
                part = parts[rel]
                name = Path(str(part.partname)).name
                archive.add((part.blob, name))
                extent = next(el.iter(qn("wp:extent")), None)
                width = min(max_width, int(extent.get("cx")) / 12700) if extent is not None else max_width
                if extent is not None and int(extent.get("cy")) > 0:
                    width = min(width, max_height * int(extent.get("cx")) / int(extent.get("cy")))
                return f'<img src="{html.escape(name, quote=True)}" style="width:{max(1,width):.2f}pt"/>'
            # Text boxes may live inside VML or DrawingML nested in the paragraph.
            boxes = [visit(p) for p in el.iter(qn("w:txbxContent"))]
            return "<br/>" + "<br/>".join(boxes) + "<br/>" if boxes else ""
        if tag in ("pPr", "rPr", "del", "instrText", "object", "Fallback"):
            return ""
        if tag == "r":
            text = "".join(visit(c) for c in el if _tag(c) != "rPr")
            props = el.find(qn("w:rPr"))
            if props is not None:
                for name, mark in (("b", "b"), ("i", "i"), ("u", "u")):
                    prop = props.find(qn("w:" + name))
                    if prop is not None and prop.get(qn("w:val")) not in ("0", "false", "none", "off"):
                        text = f"<{mark}>{text}</{mark}>"
                pos = props.find(qn("w:vertAlign"))
                if pos is not None and pos.get(qn("w:val")) in ("superscript", "subscript"):
                    mark = "sup" if pos.get(qn("w:val")) == "superscript" else "sub"
                    text = f"<{mark}>{text}</{mark}>"
                style = []
                color = props.find(qn("w:color"))
                if color is not None and re.fullmatch(r"[A-Fa-f0-9]{6}", color.get(qn("w:val"), "")):
                    style.append("color:#" + color.get(qn("w:val")))
                size = props.find(qn("w:sz"))
                if size is not None and size.get(qn("w:val"), "").isdigit():
                    style.append(f"font-size:{max(1,min(256,int(size.get(qn('w:val')))/2)):g}pt")
                if style:
                    text = f'<span style="{";".join(style)}">{text}</span>'
            return text
        if tag in ("sSub", "sSup", "sSubSup"):
            return "".join(f"<{_tag(c)}>{visit(c)}</{_tag(c)}>" if _tag(c) in ("sub","sup") else visit(c) for c in el)
        if tag == "f" and el.find(qn("m:den")) is not None:
            return "(" + visit(el.find(qn("m:num"))) + ")/(" + visit(el.find(qn("m:den"))) + ")"
        if tag == "rad":
            power = el.find(qn("m:deg"))
            degree = visit(power) if power is not None else ""
            return f"<sup>{degree}</sup>√(" + visit(el.find(qn("m:e"))) + ")"
        return "".join(visit(child) for child in el)

    properties = node.find(qn("w:pPr"))
    style = ""
    mark = "p"
    before = False
    if properties is not None:
        style_node = properties.find(qn("w:pStyle"))
        name = style_node.get(qn("w:val"), "") if style_node is not None else ""
        if name.lower().startswith("heading") and name[-1:] in "123456":
            mark = "h" + name[-1]
        elif name.lower() == "title":
            mark = "h1"
        jc = properties.find(qn("w:jc"))
        if jc is not None and jc.get(qn("w:val")) in ("left", "center", "right", "both"):
            align = jc.get(qn("w:val"))
            style = f' style="text-align:{"justify" if align == "both" else align}"'
        page_break = properties.find(qn("w:pageBreakBefore"))
        before = page_break is not None and page_break.get(qn("w:val")) not in ("0", "false", "off")
    body = visit(node)
    for chunk in re.split(r'([\f\v])', body):
        if chunk in ("\f","\v"):
            fragments.append(chunk)
        elif chunk.strip() or label and not body.strip():
            fragments.append(f"<{mark}{style}>{html.escape(label)}{chunk}</{mark}>")
            label = ""
    return ("\f" if before else "") + "".join(fragments)


@dataclass
class _Layout:
    page: fitz.Rect
    columns: list
    start: str = "nextPage"


def _layout(section):
    def points(x, default):
        return x.pt if x is not None else default
    page = fitz.Rect(0, 0, points(section.page_width, 595), points(section.page_height, 842))
    box = fitz.Rect(points(section.left_margin, 56), points(section.top_margin, 56),
                    page.width - points(section.right_margin, 56), page.height - points(section.bottom_margin, 56))
    if not (box.width > 50 and box.height > 50 and box in page):
        page, box = fitz.paper_rect("a4"), fitz.Rect(48, 50, 547, 792)
    props = section._sectPr
    cols = props.find(qn('w:cols'))
    count = max(1, min(45, int(cols.get(qn('w:num'), '1')))) if cols is not None else 1
    gutter = max(0., int(cols.get(qn('w:space'),'720'))/20) if cols is not None else 0.
    widths, gaps = [], []
    if cols is not None and cols.get(qn('w:equalWidth'), '1') in ('0','false','off'):
        for child in cols.findall(qn('w:col')):
            widths.append(int(child.get(qn('w:w'), '0'))/20)
            gaps.append(max(0., int(child.get(qn('w:space'), '0'))/20))
    if not widths or any(w <= 0 for w in widths):
        if (box.width-gutter*(count-1))/count < 28:
            count=1
        widths = [(box.width-gutter*(count-1))/count]*count
        gaps = [gutter]*count
    total=sum(widths)+sum(gaps[:-1])
    x=box.x0
    columns=[]
    for width,space in zip(widths,gaps):
        w=width*box.width/total
        columns.append(fitz.Rect(x,box.y0,x+w,box.y1))
        x+=w+space*box.width/total
    kind = props.find(qn('w:type'))
    return _Layout(page, columns, kind.get(qn('w:val'),'nextPage') if kind is not None else 'nextPage')


def _docx_html(doc):
    from word_numbering import ParagraphNumbering
    archive = fitz.Archive()
    numbering = ParagraphNumbering(doc)
    notes = {}
    for rel in doc.part.rels.values():
        kind = rel.reltype.rsplit('/',1)[-1]
        if kind in ('footnotes','endnotes') and not rel.is_external:
            part=rel.target_part
            # Footnote and endnote parts can have their own image relationships.
            for item in etree.fromstring(part.blob):
                if item.get(qn('w:type'), 'normal') == 'normal':
                    notes[(kind[:-1],item.get(qn('w:id')))] = (item,part.related_parts)
    labels, referenced = {}, []
    counters={'footnote':0,'endnote':0}
    def note_reference(tag, identity):
        kind=tag.removesuffix('Reference')
        key=(kind,identity)
        if key not in notes:
            return ''
        if key not in labels:
            counters[kind]+=1
            labels[key]=counters[kind]
            referenced.append(key)
        return f'<sup>[{labels[key]}]</sup>'

    def block(node, width, height, parts, note_ref=note_reference):
        if _tag(node) == "p":
            label = numbering.label(node) if note_ref is not None else ""
            return _paragraph(node, parts, archive, width, height, note_ref, label)
        if _tag(node) == "tbl":
            grid = node.find(qn("w:tblGrid"))
            num_cols = len(grid) if grid is not None else 1
            rows = []
            for row in node.findall(qn("w:tr")):
                cells = []
                for cell in row.findall(qn("w:tc")):
                    content = "".join(block(c, width / max(1, num_cols), height, parts, note_ref) for c in cell)
                    colspan = cell.find(f"{qn('w:tcPr')}/{qn('w:gridSpan')}")
                    span = int(colspan.get(qn("w:val"))) if colspan is not None else 1
                    cells.append(f'<td colspan="{span}">{content}</td>')
                rows.append("<tr>" + "".join(cells) + "</tr>")
            return "<table>" + "".join(rows) + "</table>"
        if _tag(node) in ("sdt", "sdtContent"):
            return "".join(block(c, width, height, parts, note_ref) for c in node)
        return ""

    layouts = [_layout(s) for s in doc.sections]
    segments, content = [], []
    for node in doc.element.body:
        layout = layouts[min(len(segments), len(layouts)-1)]
        width=min(b.width for b in layout.columns)
        height=layout.columns[0].height - 18  # Fit an image and its line within the column.
        content.append(block(node,width,height,doc.part.related_parts))
        if referenced:
            # Keep each note alongside its first reference in the portable reading layout.
            for key in referenced:
                note,parts=notes[key]
                detail=''.join(block(child,width,height,parts,None) for child in note)
                content.append(f'<div class="note">[{labels[key]}] {detail}</div>')
            referenced.clear()
        if node.tag == qn('w:sectPr') or node.find(f"{qn('w:pPr')}/{qn('w:sectPr')}") is not None:
            segments.append((layout,''.join(content)))
            content=[]
    if content or not segments:
        segments.append((layouts[-1],''.join(content)))
    return segments, archive


def _legacy_text(path):
    """Read the text of Word 97–2003 files with the Windows Office IFilter."""
    if os.name != "nt":
        raise ValueError("旧版 .doc 需要 Windows 的 Office 文档筛选器或 LibreOffice。")
    from ctypes import wintypes as w
    void = ctypes.c_void_p
    hr = ctypes.c_long
    office = ctypes.WinDLL("query")
    ole = ctypes.WinDLL("ole32")
    # IFilter::GetChunk writes STAT_CHUNK. The two fields we use are identical
    # on x86 and x64; reserve more than either ABI needs for the remaining fields.
    class Chunk(ctypes.Structure):
        _fields_ = [("id", w.ULONG), ("break_type", w.ULONG), ("flags", w.ULONG), ("rest", ctypes.c_byte * 80)]
    instance = void()
    initialized = ole.CoInitialize(None)
    if initialized < 0 and initialized != -2147417850:  # RPC_E_CHANGED_MODE: already initialized.
        raise OSError("无法初始化 Windows 的 Office 文档筛选器。")
    try:
        office.LoadIFilter.argtypes = [w.LPCWSTR, void, ctypes.POINTER(void)]
        if office.LoadIFilter(str(path.resolve()), None, ctypes.byref(instance)) != 0 or not instance:
            raise ValueError("无法读取此 .doc。可用 Word 或 WPS 将文档另存为 .docx。")
        vtable = ctypes.cast(instance, ctypes.POINTER(ctypes.POINTER(void))).contents
        def method(i, *args):
            return ctypes.WINFUNCTYPE(hr, void, *args)(vtable[i])
        init = method(3, w.ULONG, w.ULONG, void, ctypes.POINTER(w.ULONG))
        chunk = method(4, ctypes.POINTER(Chunk))
        get_text = method(5, ctypes.POINTER(w.ULONG), ctypes.POINTER(ctypes.c_wchar))
        # 0x10 requests indexed content, the low four bits normalize whitespace.
        if init(instance, 0x1F, 0, None, ctypes.byref(w.ULONG())) < 0:
            raise ValueError("无法读取此 .doc，文件可能已加密或损坏。")
        out = []
        entry = Chunk()
        while chunk(instance, ctypes.byref(entry)) >= 0:
            if entry.flags & 1:
                if entry.break_type:
                    out.append("\n" if entry.break_type >= 2 else " ")
                while True:
                    buf = ctypes.create_unicode_buffer(4096)
                    count = w.ULONG(len(buf))
                    state = get_text(instance, ctypes.byref(count), buf)
                    if state < 0 or not count.value:
                        break
                    out.append(buf[:count.value])
                    if state != 0:
                        break
        result = "".join(out).replace("\x00", "").strip()
        if not result:
            raise ValueError("此 .doc 没有可读取的正文，可用 Word 或 WPS 另存为 PDF 后导入。")
        return result
    finally:
        if instance:
            ctypes.WINFUNCTYPE(w.ULONG, void)(vtable[2])(instance)
        if initialized >= 0:
            ole.CoUninitialize()


def _pdf_bytes(pdf):
    pdf.subset_fonts()
    # The bundled MuPDF can write a supplementary scalar as <1d49c> in a
    # generated ToUnicode CMap. PDF destinations require its UTF-16 pair instead.
    fonts = {font[0] for page in pdf for font in page.get_fonts()}
    cmaps = set()
    for font in fonts:
        kind,ref=pdf.xref_get_key(font,'ToUnicode')
        if kind=='xref':
            cmaps.add(int(ref.split()[0]))
    def utf16(cp):
        return b'<'+chr(cp).encode('utf-16-be').hex().encode('ascii')+b'>'
    for xref in cmaps:
        raw=pdf.xref_stream(xref)
        if not raw or not re.search(rb'<[0-9a-fA-F]{5,6}>',raw):
            continue
        def convert(match):
            prefix,first,last,value=match.groups()
            cp=int(value,16)
            count=int(last,16)-int(first,16)+1 if last else 1
            if not 0x10000<=cp<=0x10ffff or cp+count>0x110000:
                return match[0]
            if last and (cp-0x10000)%1024+count>1024:
                return prefix+b'['+b' '.join(utf16(cp+n) for n in range(count))+b']'
            return prefix+utf16(cp)
        fixed=re.sub(rb'(?m)^([ \t]*<([a-fA-F\d]{4})>[ \t]+(?:<([a-fA-F\d]{4})>[ \t]+)?)<([a-fA-F\d]{5,6})>(?=\r?$)',convert,raw)
        if fixed!=raw:
            pdf.update_stream(xref,fixed)
    return pdf.tobytes(garbage=3,deflate=True)


def _render(sections, archive):
    css = ("body{font:11pt serif;line-height:1.45;color:#202020}"
           "p{margin:0 0 5pt} h1{font-size:20pt} h2{font-size:15pt}"
           ".note{font-size:9pt;color:#444}.note p{display:inline}"
           "table{border-collapse:collapse;width:100%}td{border:0.55pt solid #999;padding:3pt}td p{margin:0}")
    output = io.BytesIO()
    writer = fitz.DocumentWriter(output)
    device, last_page = None, None
    page_num = column = 0
    top = deepest = 0.

    def new_page(layout):
        nonlocal device, last_page, page_num, column, top, deepest
        if device is not None:
            writer.end_page()
        device = writer.begin_page(layout.page)
        last_page, page_num = layout.page, page_num + 1
        column = 0
        top = deepest = layout.columns[0].y0

    def next_column(layout):
        nonlocal column, top
        if column + 1 == len(layout.columns):
            new_page(layout)
        else:
            column += 1
            top = section_top

    for layout, markup in sections:
        section_top = layout.columns[0].y0
        if (layout.start == 'continuous' and device is not None and layout.page == last_page
                and deepest + 24 < layout.columns[0].y1):
            column=0
            section_top=top=max(section_top,deepest)
        else:
            if page_num and ((layout.start == 'oddPage' and page_num % 2 == 1)
                             or (layout.start == 'evenPage' and page_num % 2 == 0)):
                new_page(layout)
            new_page(layout)
        for part in re.split(r'([\v\f])',markup):
            if part == '\f':
                section_top=layout.columns[0].y0
                new_page(layout)
                continue
            if part == '\v':
                if column + 1 == len(layout.columns):
                    section_top=layout.columns[0].y0
                next_column(layout)
                continue
            if not part.strip():
                continue
            story=fitz.Story(f'<html lang="zh-CN"><body>{part}</body></html>',user_css=css,archive=archive)
            while True:
                box=fitz.Rect(layout.columns[column])
                box.y0=top
                if box.height > 12:
                    more, filled=story.place(box)
                    filled=fitz.Rect(filled)
                    if more and filled.is_empty and top == layout.columns[column].y0:
                        raise ValueError("文档中有内容过大，无法排入阅读页面。")
                    story.draw(device)
                    top=max(top,filled.y1)
                    deepest=max(deepest,top)
                    if not more:
                        break
                if column + 1 == len(layout.columns):
                    section_top=layout.columns[0].y0
                next_column(layout)
    if device is not None:
        writer.end_page()
    writer.close()
    with fitz.open(stream=output.getvalue(), filetype="pdf") as pdf:
        return _pdf_bytes(pdf)


def load_word(path: Path, workdir=None) -> bytes:
    """Return PDF bytes. Native LibreOffice if available; otherwise a reading layout."""
    path = Path(path).resolve(strict=True)
    suffix = path.suffix.lower()
    if suffix not in (".docx", ".doc"):
        raise ValueError("请选择 .docx 或 .doc 格式的 Word 文档。")
    exe = _soffice()
    if exe:
        try:
            return _office_pdf(exe, path, workdir)
        except (OSError, subprocess.SubprocessError):
            pass
    if suffix == ".doc":
        text = _legacy_text(path)
        markup = "".join("<p>" + html.escape(line) + "</p>" for line in text.splitlines() if line.strip())
        return _render([(_Layout(fitz.paper_rect("a4"), [fitz.Rect(50, 52, 545, 790)]), markup)], None)
    try:
        from word_positioned import preview
        doc=Document(path)
        positioned=preview(doc,_paragraph,_pdf_bytes)
        if positioned is not None:
            return positioned
        return _render(*_docx_html(doc))
    except (ValueError, OSError, KeyError, etree.XMLSyntaxError):
        raise
    except Exception as exc:
        raise ValueError("无法读取此 .docx，请确认文件未加密且能够在 Word 中打开。") from exc
