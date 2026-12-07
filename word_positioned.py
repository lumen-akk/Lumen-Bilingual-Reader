"""Preview Word documents composed entirely of page-relative text boxes and pictures."""
from io import BytesIO
import math
import re

from docx.oxml.ns import qn
import pymupdf as fitz


_VML = '{urn:schemas-microsoft-com:vml}'
_SIZE = re.compile(r'(-?(?:\d+(?:\.\d*)?|\.\d+))(pt|in|cm|mm)')
_UNIT = {'pt': 1, 'in': 72, 'cm': 72 / 2.54, 'mm': 72 / 25.4}


def _points(value):
    match = _SIZE.fullmatch(value or '')
    if not match:
        raise ValueError('Unsupported drawing measurement')
    return float(match[1]) * _UNIT[match[2]]


def _textbox(pict):
    if len(pict) != 1 or pict[0].tag != _VML + 'rect':
        return None
    shape = pict[0]
    style = dict(part.strip().split(':', 1) for part in shape.get('style', '').split(';') if ':' in part)
    if (style.get('position') != 'absolute' or style.get('mso-position-horizontal-relative') != 'page'
            or style.get('mso-position-vertical-relative') != 'page' or 'rotation' in style
            or shape.get('filled', 't') not in ('f', 'false') or shape.get('stroked', 't') not in ('f', 'false')):
        return None
    box = shape.find(_VML + 'textbox')
    if len(shape) != 1 or box is None or box.get('inset', '') != '0,0,0,0':
        return None
    content = box.find(qn('w:txbxContent'))
    if content is None or any(p.tag != qn('w:p') for p in content):
        return None
    if any(content.find('.//' + qn('w:' + name)) is not None
           for name in ('drawing', 'pict', 'object', 'endnoteReference', 'footnoteReference')):
        return None
    try:
        x, y, width, height = (_points(style.get(k)) for k in ('left', 'top', 'width', 'height'))
    except ValueError:
        return None
    return 'text', fitz.Rect(x, y, x + width, y + height), content


def _picture(drawing, parts):
    anchor = drawing.find(qn('wp:anchor'))
    if len(drawing) != 1 or anchor is None or anchor.get('behindDoc') not in ('1', 'true'):
        return None
    if anchor.get('simplePos', '0') not in ('0', 'false'):
        return None
    x, y = anchor.find(qn('wp:positionH')), anchor.find(qn('wp:positionV'))
    size, image = anchor.find(qn('wp:extent')), anchor.find('.//' + qn('a:blip'))
    if (x is None or y is None or x.get('relativeFrom') != 'page' or y.get('relativeFrom') != 'page'
            or size is None or image is None or len(image)):
        return None
    crop = anchor.find('.//' + qn('a:srcRect'))
    transform = anchor.find('.//' + qn('a:xfrm'))
    if (crop is not None and any(v != '0' for v in crop.attrib.values()) or
            transform is not None and any(transform.get(k, '0') not in ('0', 'false')
                                          for k in ('rot', 'flipH', 'flipV'))):
        return None
    rel = image.get(qn('r:embed'))
    if rel not in parts:
        return None
    try:
        left, top = (int(n.findtext(qn('wp:posOffset'))) / 12700 for n in (x, y))
        width, height = (int(size.get(k)) / 12700 for k in ('cx', 'cy'))
    except (TypeError, ValueError):
        return None
    return 'picture', fitz.Rect(left, top, left + width, top + height), parts[rel].blob


def _pages(doc):
    sections = list(doc.sections)
    overlays = {qn('w:headerReference'), qn('w:footerReference'), qn('w:pgBorders')}
    if not sections or any(s.page_width is None or s.page_height is None or
                           any(n.tag in overlays for n in s._sectPr) for s in sections):
        return None
    pages, items = [], []
    anchor_paragraphs = 0
    for node in doc.element.body:
        if node.tag == qn('w:p'):
            before = len(items)
            if node.find(f"{qn('w:pPr')}/{qn('w:pageBreakBefore')}") is not None:
                return None
            for run in node:
                if run.tag == qn('w:pPr'):
                    continue
                if run.tag != qn('w:r'):
                    return None
                for child in run:
                    if child.tag == qn('w:rPr') or child.tag == qn('w:t') and not (child.text or '').strip():
                        continue
                    if child.tag == qn('w:pict'):
                        item = _textbox(child)
                    elif child.tag == qn('w:drawing'):
                        item = _picture(child, doc.part.related_parts)
                    else:
                        return None  # Ordinary body text, page breaks, fields and inline images use normal flow.
                    if item is None or item[1].is_empty or not all(math.isfinite(x) for x in item[1]):
                        return None
                    items.append(item)
            if len(items) > before:
                anchor_paragraphs += 1
            section_break = node.find(f"{qn('w:pPr')}/{qn('w:sectPr')}") is not None
            if anchor_paragraphs > 1 or (not section_break and before == len(items)):
                return None
            if not section_break:
                continue
        elif node.tag != qn('w:sectPr'):
            return None
        if len(pages) >= len(sections):
            return None
        section = sections[len(pages)]
        kind = section._sectPr.find(qn('w:type'))
        if kind is not None and kind.get(qn('w:val')) != 'nextPage':
            return None
        rect = fitz.Rect(0, 0, section.page_width.pt, section.page_height.pt)
        if not any(kind == 'text' for kind, _, _ in items) or any(r not in rect for _, r, _ in items):
            return None
        pages.append((rect, items))
        items = []
        anchor_paragraphs = 0
    return pages if not items and len(pages) == len(sections) else None


def preview(doc, paragraph_html, pdf_bytes):
    """Recognize anchored page layouts or return None to use normal Word reading flow."""
    if doc.element.body.find('.//' + qn('w:pict')) is None:
        return None
    pages = _pages(doc)
    if not pages:
        return None
    try:
        return _render(pages, doc.part.related_parts, paragraph_html, pdf_bytes)
    except (fitz.FileDataError, fitz.mupdf.FzErrorFormat, fitz.mupdf.FzErrorUnsupported,
            fitz.mupdf.FzErrorSyntax, fitz.mupdf.FzErrorArgument, ValueError):
        # Unsupported picture encodings and text shapes may still be readable in the flow layout.
        return None


def _render(pages, parts, paragraph_html, pdf_bytes):
    stream = BytesIO()
    writer = fitz.DocumentWriter(stream)
    archive = fitz.Archive()
    css = []
    for font, weight, style in [('tiro', 'normal', 'normal'), ('tibo', 'bold', 'normal'),
                                ('tiit', 'normal', 'italic'), ('tibi', 'bold', 'italic')]:
        archive.add((fitz.Font(font).buffer, font + '.cff'))
        css.append(f'@font-face{{font-family:PageRoman;src:url({font}.cff);font-weight:{weight};font-style:{style}}}')
    css = ''.join(css) + 'html,body,p{margin:0;padding:0;line-height:1.1}body{font:10pt PageRoman}'
    for page, items in pages:
        device = writer.begin_page(page)
        for kind, r, payload in items:
            if kind != 'text':
                continue
            html = ''.join(paragraph_html(p, parts, archive, r.width, r.height) for p in payload)
            if not html.strip():
                continue
            story = fitz.Story(html, user_css=css, archive=archive)
            target = fitz.Rect(0, 0, r.width, r.height)
            fit = story.fit_scale(target, scale_min=1, scale_max=3,
                                  flags=fitz.mupdf.FZ_PLACE_STORY_FLAG_NO_OVERFLOW)
            if not fit.big_enough:
                writer.end_page()
                writer.close()
                return None
            story.reset()
            more, _ = story.place(fit.rect)
            if more:
                writer.end_page()
                writer.close()
                return None
            scale = 1 / fit.parameter
            story.draw(device, fitz.Matrix(scale, 0, 0, scale, r.x0, r.y0))
        writer.end_page()
    writer.close()
    with fitz.open(stream=stream.getvalue(), filetype='pdf') as out:
        for page, (_, items) in zip(out, pages):
            # Prepending each picture in reverse keeps their relative drawing order.
            for kind, r, payload in reversed(items):
                if kind == 'picture':
                    page.insert_image(r, stream=payload, keep_proportion=False, overlay=False)
        return pdf_bytes(out)
