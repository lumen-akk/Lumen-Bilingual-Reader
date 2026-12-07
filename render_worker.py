"""每栏在独立进程中打开文献，按需栅格化当前可见的页面。"""
from math import ceil, isfinite
from pathlib import Path

from text_layer import extract_page


def page_sizes(document):
    """Read display bounds from the PDF page tree, without constructing annotated pages."""
    from pymupdf import mupdf
    pdf = mupdf.pdf_specifics(document.this)
    box, matrix = mupdf.FzRect(), mupdf.FzMatrix()
    sizes = []
    for i in range(len(document)):
        page_obj = mupdf.pdf_lookup_page_obj(pdf, i)
        mupdf.pdf_page_obj_transform_box(page_obj, box, matrix, mupdf.FZ_CROP_BOX)
        r = mupdf.fz_transform_rect(box, matrix)
        width, height = r.x1 - r.x0, r.y1 - r.y0
        if not (0 < width < 2**30 and 0 < height < 2**30 and isfinite(width + height)):
            rect = document[i].rect
            width, height = rect.width, rect.height
        sizes.append((width, height))
    return sizes


def serve(connection, filename, workdir=None):
    try:
        import pymupdf as fitz
        source = Path(filename)
        if source.suffix.lower() == ".pdf":
            document = fitz.open(source)
        elif source.suffix.lower() in {".doc", ".docx"}:
            from word_import import load_word
            document = fitz.open(stream=load_word(source, workdir), filetype="pdf")
        else:
            raise ValueError("请选择 PDF、DOCX 或 DOC 文件。")
        with document:
            if document.needs_pass:
                raise ValueError("此 PDF 有打开密码，请先另存为无密码的副本。")
            sizes = page_sizes(document)
            if not sizes or any(w <= 0 or h <= 0 for w, h in sizes):
                raise ValueError("文件中没有可显示的页面。")
            connection.send(("ready", sizes))
            current_page, display = None, None
            while True:
                key = connection.recv()
                if key[0] == "text":
                    index = key[1]
                    try:
                        layer = extract_page(document[index])
                    except (RuntimeError, ValueError):
                        # A malformed text layer can still leave a perfectly readable page image.
                        layer = dict(text="", boxes=[], lines=[], line_boxes=[], blocks=[], size=sizes[index])
                    connection.send(("text", index, layer))
                    continue
                index, width, top, band = key[:4]
                left, span = key[4:] or (0, width)
                if index != current_page:
                    display = document[index].get_displaylist(annots=True)
                    current_page = index
                rect = display.rect
                scale = width / rect.width
                # 对齐到设备像素，重叠一个像素避免非整数缩放留下白缝。
                clip = rect & fitz.Rect(left / scale, top / scale, (left + span + 1) / scale,
                                        min(top + band + 1, ceil(rect.height * scale)) / scale)
                pix = display.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip,
                                         colorspace=fitz.csRGB, alpha=False)
                offset = (pix.x, pix.y) if len(key) > 4 else pix.y
                connection.send(("tile", key, offset, pix.tobytes("ppm")))
    except (EOFError, BrokenPipeError):
        pass
    except Exception as exc:
        try:
            connection.send(("error", str(exc) or type(exc).__name__))
        except (EOFError, OSError):
            pass
    finally:
        connection.close()
