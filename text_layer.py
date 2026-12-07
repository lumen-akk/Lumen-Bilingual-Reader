"""Page-local selectable Unicode text and glyph bounds in displayed page coordinates."""
from math import isfinite
from struct import Struct


class GlyphBoxes:
    """Indexed, immutable glyph rectangles with a compact representation on the renderer pipe."""
    __slots__ = ('data',)
    _rect = Struct('<4f')
    _empty = _rect.pack(-1, 0, 0, 0)

    def __init__(self, boxes):
        self.data = b''.join(self._rect.pack(*box) if box is not None else self._empty for box in boxes)

    def __len__(self):
        return len(self.data) // self._rect.size

    def __iter__(self):
        return (r if r[0] >= 0 else None for r in self._rect.iter_unpack(self.data))

    def __getitem__(self, key):
        n = len(self)
        if isinstance(key, slice):
            a, b, step = key.indices(n)
            if step != 1:
                return [self[i] for i in range(a, b, step)]
            cells = memoryview(self.data)[self._rect.size*a:self._rect.size*b]
            return [r if r[0] >= 0 else None for r in self._rect.iter_unpack(cells)]
        if key < 0:
            key += n
        if not 0 <= key < n:
            raise IndexError(key)
        r = self._rect.unpack_from(self.data, self._rect.size*key)
        return r if r[0] >= 0 else None


def _reading_order(blocks, page_width, depth=0):
    """Read separate columns from left to right, retaining full-width heading bands."""
    if len(blocks) < 2:
        return blocks
    top_down = sorted(blocks, key=lambda b: (b['bbox'][1], b['bbox'][0]))
    if depth >= 12:
        return top_down
    ordered = sorted(blocks, key=lambda b: b['bbox'][0])
    edge = ordered[0]['bbox'][2]
    for i in range(1, len(ordered)):
        r = ordered[i]['bbox']
        if r[0] - edge > max(6, page_width * .014):
            left, right = ordered[:i], ordered[i:]
            # A right-aligned footer or title by itself is not a second column.
            overlap = min(max(b['bbox'][3] for b in left), max(b['bbox'][3] for b in right)) - max(
                min(b['bbox'][1] for b in left), min(b['bbox'][1] for b in right))
            if overlap > 16:
                return _reading_order(left, page_width, depth + 1) + _reading_order(right, page_width, depth + 1)
        edge = max(edge, r[2])
    # A spanning title can hide the gutter below it. Split at the largest horizontal gap.
    edge = top_down[0]['bbox'][3]
    best, cut = 3, 0
    for i, b in enumerate(top_down[1:], 1):
        gap = b['bbox'][1] - edge
        if gap > best:
            best, cut = gap, i
        edge = max(edge, b['bbox'][3])
    if cut:
        return _reading_order(top_down[:cut], page_width, depth + 1) + _reading_order(top_down[cut:], page_width, depth + 1)
    return top_down


def _union(boxes):
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def _continues(previous, current):
    # Some PDF writers emit each wrapped line as a separate block.
    if previous['count'] != 1 or current['count'] != 1:
        return False
    a, b = previous['bbox'], current['bbox']
    h = a[3] - a[1]
    return (h > 0 and abs(h - (b[3] - b[1])) < .2 * h and
            -.12 * h < b[1] - a[3] < .7 * h and abs(a[0] - b[0]) < h * 1.6 and
            previous['font'] == current['font'] and
            previous['tail'] not in '.?!。？！：:;；')


def _separate_columns(page, blocks, width):
    # The PDF may paint two or three columns one baseline at a time. MuPDF
    # then merges the different columns into a single block for each row.
    fused = {}
    for i, block in enumerate(blocks):
        long_lines = [line['bbox'] for line in block['lines']
                      if line['bbox'][2] - line['bbox'][0] >= .16 * width
                      and abs(line['dir'][0]) > .95
                      and sum(c['c'].isalpha() for s in line['spans'] for c in s['chars']) >= 12]
        long_lines.sort()
        for left, right in zip(long_lines, long_lines[1:]):
            row_h = max(left[3] - left[1], right[3] - right[1])
            if right[0] - left[2] > max(7., .018 * width) and abs(left[1] - right[1]) < .42 * row_h:
                fused[i] = (left[0], right[0], left[1], row_h)
                break
    if not fused:
        return blocks
    # Ruled tables also have aligned cells; preserve their row-major reading order.
    rules = [r for kind, r in page.get_bboxlog() if kind in ('stroke-path', 'fill-path')
             and r[3]-r[1] <= 3 and r[2]-r[0] >= .3 * width]
    output = []
    for i, block in enumerate(blocks):
        split = False
        if i in fused:
            a, b, y, h = fused[i]
            # Neighbouring short or numeric table cells rarely form a prose column.
            prose = any(j != i and abs(z-y) <= 2.4*h and abs(x-a) < h and abs(v-b) < h
                        for j, (x,v,z,_) in fused.items())
            above = any(r[0] < a+2 and r[2] > b+2 and 0 <= y-r[3] < 48 for r in rules)
            below = any(r[0] < a+2 and r[2] > b+2 and 0 <= r[1]-y < 65 for r in rules)
            split = prose and not (above and below)
        if split:
            output.extend(dict(bbox=line['bbox'], lines=[line]) for line in block['lines'])
        else:
            output.append(block)
    return output


def _vertical_text(blocks):
    """Collect upright CJK glyphs into vertical lines, ordering neighbouring columns right to left."""
    import unicodedata
    horizontal, columns = [], []
    for block in blocks:
        x0, y0, x1, y1 = block['bbox']
        lines = block['lines']
        explicit = all(line.get('wmode') == 1 and line['dir'][1] > .9 for line in lines)
        if not explicit and (len(lines) < 3 or y1-y0 < 2.6*(x1-x0)):
            horizontal.append(block)
            continue
        rows = [''.join(c['c'] for s in l['spans'] for c in s['chars']).strip() for l in lines]
        chars = ''.join(rows)
        # A vertically rotated plot label such as "Intensity" retains its own reading direction.
        if (not chars or sum(unicodedata.east_asian_width(c) in ('W','F') for c in chars) < len(chars)*.65
                or (not explicit and any(len(s) > 2 for s in rows))):
            horizontal.append(block)
            continue
        by_x = []
        for line in sorted(lines,key=lambda l: l['bbox'][0], reverse=True):
            box=line['bbox']
            if by_x and abs(box[0]-by_x[-1][0]['bbox'][0]) < max(2,(box[2]-box[0])*.6):
                by_x[-1].append(line)
            else:
                by_x.append([line])
        for col in by_x:
            col.sort(key=lambda l:l['bbox'][1])
            bounds=_union([l['bbox'] for l in col])
            columns.append(dict(bbox=bounds, dir=(0,1), wmode=1,
                                spans=[s for l in col for s in l['spans']]))
    if not columns:
        return horizontal
    groups=[]
    for col in sorted(columns,key=lambda l:-l['bbox'][0]):
        x0,y0,x1,y1=col['bbox']
        for group in groups:
            a,b,c,d=group[-1]['bbox']
            if (a-x1 < max(24,3*(c-a)) and
                    min(y1,d)-max(y0,b) > .4*min(y1-y0,d-b)):
                group.append(col)
                break
        else:
            groups.append([col])
    horizontal.extend(dict(bbox=_union([l['bbox'] for l in cols]),lines=cols) for cols in groups)
    return horizontal


def _dedupe_overprint(blocks):
    """Keep a single selectable line when PDF text has been painted twice in place."""
    def content(row):
        return ''.join(c['c'] for s in row['spans'] for c in s['chars'])

    previous = {}
    output = []
    for block in blocks:
        lines = []
        for line in block['lines']:
            rect = line['bbox']
            if not all(isfinite(value) for value in rect):
                continue
            x, y = round(rect[0] / 2), round(rect[1] / 2)
            # Nearby baselines and repeated words elsewhere must remain independently selectable.
            tolerance = min(.75, .1 * min(rect[2]-rect[0], rect[3]-rect[1]))
            near = (other for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                    for other in previous.get((x + dx, y + dy), ())
                    if other['dir'] == line['dir'] and
                    all(abs(a-b) <= tolerance for a, b in zip(other['bbox'], rect)))
            if any(content(other) == content(line) for other in near):
                continue
            previous.setdefault((x, y), []).append(line)
            lines.append(line)
        if len(lines) == len(block['lines']):
            output.append(block)
        elif lines:
            output.append(dict(bbox=_union([l['bbox'] for l in lines]), lines=lines))
    return output


def extract_page(page):
    """Return text, per-codepoint boxes, line/paragraph ranges and displayed page size.

    Ranges are half-open; synthetic line and paragraph separators have no glyph box.
    Boxes (x0,y0,x1,y1) are normalized to the *rotated*, cropped, displayed page.
    """
    import pymupdf as fitz
    flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES
    blocks = [b for b in page.get_text('rawdict', flags=flags)['blocks'] if b.get('lines')]
    w, h = page.rect.width, page.rect.height
    native_width, native_height = (h, w) if page.rotation % 180 else (w, h)
    blocks = _separate_columns(page, _vertical_text(_dedupe_overprint(blocks)), native_width)
    rotation = page.rotation
    text, boxes, lines, line_boxes, paragraphs = [], [], [], [], []
    previous = None
    # Keep isolated page numbers and running footers at the end of multi-column text.
    foot = [b for b in blocks if b['bbox'][1] > .9 * native_height
            and b['bbox'][3] - b['bbox'][1] < .035 * native_height
            and b['bbox'][2] - b['bbox'][0] < .35 * native_width]
    foot_ids = {id(b) for b in foot}
    ordered = _reading_order([b for b in blocks if id(b) not in foot_ids], native_width)
    for block in ordered + sorted(foot, key=lambda b: (b['bbox'][1], b['bbox'][0])):
        rows = []
        for line in block['lines']:
            chars, rects, font = [], [], ''
            for span in line['spans']:
                font = font or span['font']
                for item in span['chars']:
                    value = ''.join(c if ord(c) >= 32 else ' ' for c in item['c'])
                    x0, y0, x1, y1 = item['bbox']
                    x0, x1 = x0/native_width, x1/native_width
                    y0, y1 = y0/native_height, y1/native_height
                    # Raw glyphs include PDF UserUnit; PyMuPDF's rotation_matrix
                    # translations use unscaled crop-box units. Rotate the unit square instead.
                    if rotation == 90:
                        x0,y0,x1,y1 = 1-y1,x0,1-y0,x1
                    elif rotation == 180:
                        x0,y0,x1,y1 = 1-x1,1-y1,1-x0,1-y0
                    elif rotation == 270:
                        x0,y0,x1,y1 = y0,1-x1,y1,1-x0
                    rect = (max(0., x0), max(0., y0), min(1., x1), min(1., y1))
                    if not all(isfinite(x) for x in rect) or rect[2] <= rect[0] or rect[3] <= rect[1]:
                        rect = None
                    chars.extend(value)
                    rects.extend([rect] * len(value))
            valid = [r for r in rects if r]
            if valid and ''.join(chars).strip():
                rows.append((chars, rects, _union(valid), font))
        if not rows:
            continue
        meta = dict(bbox=block['bbox'], count=len(rows), font=rows[0][3],
                    tail=''.join(rows[-1][0]).rstrip()[-1])
        join = previous is not None and _continues(previous, meta)
        previous = meta
        if text:
            separator = '\n' if join else '\n\n'
            text.extend(separator)
            boxes.extend([None] * len(separator))
        block_start = paragraphs.pop()[0] if join else len(text)
        for idx, (chars, rects, bounds, _) in enumerate(rows):
            if idx:
                text.append('\n')
                boxes.append(None)
            start = len(text)
            text.extend(chars)
            boxes.extend(rects)
            lines.append((start, len(text)))
            line_boxes.append(bounds)
        paragraphs.append((block_start, len(text)))
    return dict(text=''.join(text), boxes=GlyphBoxes(boxes), lines=lines, line_boxes=line_boxes,
                blocks=paragraphs, size=(w, h))


def hit_test(data, x, y, nearest=False):
    """Return a glyph index, or None for blank space unless extending an active drag."""
    if not data['lines']:
        return None
    w, h = data['size']

    def distance(rect):
        x0, y0, x1, y1 = rect
        dx, dy = max(x0-x, 0, x-x1)*w, max(y0-y, 0, y-y1)*h
        # Prefer the nearer glyph center when font bounding boxes overlap.
        return (dx*dx + dy*dy, ((x0+x1-2*x)*w)**2 + ((y0+y1-2*y)*h)**2)

    candidates = [i for i, r in enumerate(data['line_boxes']) if r[0] <= x <= r[2] and r[1] <= y <= r[3]]
    if not candidates:
        if not nearest:
            return None
        candidates = [min(range(len(data['lines'])), key=lambda i: distance(data['line_boxes'][i]))]
    best, best_i = None, None
    for i in candidates:
        a, b = data['lines'][i]
        for j, rect in enumerate(data['boxes'][a:b], a):
            if rect:
                d = distance(rect)
                if (nearest or d[0] < 1.) and (best is None or d < best):
                    best, best_i = d, j
    return best_i


def selection_rects(data, start, end):
    """Group adjacent glyphs; keep tilted labels from highlighting a large empty triangle."""
    found = []
    w,h=data['size']
    def tilted(first, last):
        dx = abs(first[0] + first[2] - last[0] - last[2]) * w
        dy = abs(first[1] + first[3] - last[1] - last[3]) * h
        return min(dx, dy) > .12 * max(dx, dy)

    for i, (a, b) in enumerate(data['lines']):
        if b <= start:
            continue
        if a >= end:
            break
        if start <= a and b <= end and b-a > 2:
            first, last = data['boxes'][a], data['boxes'][b-1]
            if first and last and not tilted(first, last):
                found.append(data['line_boxes'][i])
                continue
        boxes = [r for r in data['boxes'][max(a,start):min(b,end)] if r]
        if not boxes:
            continue
        if len(boxes)>2 and tilted(boxes[0],boxes[-1]):
            found.extend(boxes)
        else:
            found.append(_union(boxes))
    return found
