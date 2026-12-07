"""Read explicit translation links from a sidecar belonging to the two open PDFs."""
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
from math import isfinite
from pathlib import Path
import unicodedata


@dataclass(frozen=True)
class Piece:
    page: int
    text: str
    box: tuple


def _piece(raw, count, page_map=None):
    page, quote, box = raw["page"], raw["text"], raw["box"]
    if type(page) is not int or (page_map is not None and page not in page_map):
        raise ValueError("invalid alignment page")
    page = page_map[page] if page_map is not None else page
    if not (0 <= page < count and isinstance(quote, str) and quote.strip()):
        raise ValueError("invalid alignment text")
    if not isinstance(box, list) or len(box) != 4 or not all(
            type(n) in (int, float) and isfinite(n) for n in box):
        raise ValueError("invalid alignment geometry")
    x0, y0, x1, y1 = box
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        raise ValueError("alignment geometry outside page")
    return Piece(page, quote, tuple(box))


def _letters(value):
    return ''.join(c for c in unicodedata.normalize('NFKC', value) if not c.isspace())


def _resolve(layer, pieces):
    """Verify each quote against glyphs in its recorded line and rectangle."""
    text, boxes = layer["text"], layer["boxes"]
    lines = []
    for (start, stop), bounds in zip(layer["lines"], layer["line_boxes"]):
        flat, offsets = [], []
        for i in range(start, stop):
            normalized = _letters(text[i])
            flat.append(normalized)
            offsets.extend([i] * len(normalized))
        lines.append((bounds, ''.join(flat), offsets))
    result = {}
    for piece in pieces:
        x0, y0, x1, y1 = piece.box
        needle = _letters(piece.text)
        hits = set()
        if not needle:
            continue
        for (u, v, w, z), line, offsets in lines:
            if min(w, x1) <= max(u, x0) or min(z, y1) <= max(v, y0):
                continue
            at = line.find(needle)
            while at >= 0:
                a, b = offsets[at], offsets[at + len(needle) - 1] + 1
                if _letters(text[a:b]) == needle:
                    glyphs = [r for r in boxes[a:b] if r]
                    if glyphs:
                        l, t = min(r[0] for r in glyphs), min(r[1] for r in glyphs)
                        r, d = max(r[2] for r in glyphs), max(r[3] for r in glyphs)
                        width = max(0, min(r, x1) - max(l, x0))
                        height = max(0, min(d, y1) - max(t, y0))
                        if width * height >= .55 * max((r-l)*(d-t), (x1-x0)*(y1-y0)):
                            hits.add((a, b))
                at = line.find(needle, at + 1)
        if len(hits) == 1:
            result[piece] = hits.pop()
    return result


def _merge(spans, text):
    merged = []
    for a, b in sorted(set(spans)):
        if merged and (a <= merged[-1][1] or text[merged[-1][1]:a].isspace()):
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return tuple(merged)


class RecordedAlignment:
    def __init__(self, records, source_pane):
        self.records = records
        self.source_pane = source_pane
        self.by_page = (defaultdict(dict), defaultdict(dict))
        self.offsets = ({}, {})
        for index, (level, sides) in enumerate(records):
            for side, pieces in enumerate(sides):
                for piece in pieces:
                    self.by_page[side][piece.page].setdefault(piece, []).append(index)

    def _offsets(self, side, page, layer):
        if page not in self.offsets[side]:
            self.offsets[side][page] = _resolve(layer, self.by_page[side].get(page, {}))
        return self.offsets[side][page]

    def select(self, side, marks, layers):
        """Use complete recorded sentences, then the most specific phrases under the drag."""
        candidates = defaultdict(list)
        remaining = {i: list(spans) for i, spans in marks.items()}
        for page, spans in marks.items():
            if page not in self.by_page[side]:
                continue
            for piece, (a, b) in self._offsets(side, page, layers[page]).items():
                for lo, hi in spans:
                    left, right = max(a, lo), min(b, hi)
                    if left < right:
                        for index in self.by_page[side][page][piece]:
                            candidates[index].append((page, left, right))
        def contains(piece):
            span = self.offsets[side].get(piece.page, {}).get(piece)
            return span and any(lo <= span[0] and span[1] <= hi for lo, hi in marks.get(piece.page, ()))

        def priority(index):
            level, sides = self.records[index]
            if level == "sentence" and all(contains(piece) for piece in sides[side]):
                rank = 0
            else:
                rank = 1 if level == "phrase" else 2
            return (rank, sum(len(s.text) for s in sides[side]), index)

        def substantial(part):
            return any(not (c.isspace() or unicodedata.category(c).startswith('P')) for c in part)

        only_punctuation = not any(substantial(layers[i]["text"][a:b])
                                   for i, spans in marks.items() for a, b in spans)
        chosen = []
        for index in sorted(candidates, key=priority):
            used = False
            for page, a, b in candidates[index]:
                rest = []
                for lo, hi in remaining[page]:
                    left, right = max(a, lo), min(b, hi)
                    if left >= right:
                        rest.append((lo, hi))
                        continue
                    part = layers[page]["text"][left:right]
                    if substantial(part) or (only_punctuation and part.strip()):
                        used = True
                    if lo < left:
                        rest.append((lo, left))
                    if right < hi:
                        rest.append((right, hi))
                remaining[page] = rest
            if used:
                chosen.append(index)
        partial = any(substantial(layers[i]["text"][a:b])
                      for i, spans in remaining.items() for a, b in spans)
        return chosen, partial

    def targets(self, side, chosen, layers):
        """Resolve all pieces of each link, waiting for offscreen pages if necessary."""
        needed, spans = set(), defaultdict(list)
        missed = False
        for index in chosen:
            pieces = self.records[index][1][side]
            needed.update(p.page for p in pieces)
            if any(p.page not in layers for p in pieces):
                continue
            found = [self._offsets(side, p.page, layers[p.page]).get(p) for p in pieces]
            if None in found:
                missed = True
                continue
            for piece, span in zip(pieces, found):
                spans[piece.page].append(span)
        marks = {i: _merge(parts, layers[i]["text"]) for i, parts in spans.items()}
        return tuple(sorted(needed)), marks, missed

    def focus(self, side, chosen, page, offset, forward, marks):
        """Reveal the link at the moving end, even when the translator reordered pages."""
        winner = position = None
        for index in chosen:
            level, sides = self.records[index]
            target = sides[1-side][-1 if forward else 0]
            span = self.offsets[1-side].get(target.page, {}).get(target)
            if not span or not any(a <= span[0] and span[1] <= b for a, b in marks.get(target.page, ())):
                continue
            for piece in sides[side]:
                source = self.offsets[side].get(piece.page, {}).get(piece)
                if source is None:
                    continue
                a, b = source
                distance = (abs(piece.page - page), max(a - offset, offset - b + 1, 0), level != "phrase")
                if winner is None or distance < winner:
                    winner, position = distance, (target.page, span)
        return position


def load_pair(paths, counts):
    """Bind a manifest to file contents, in either pane order, using only adjacent sidecars."""
    paths = tuple(Path(p) for p in paths)
    if any(p.suffix.lower() != ".pdf" for p in paths):
        return None
    fingerprints = {}
    def digest(path):
        if path not in fingerprints:
            with path.open("rb") as stream:
                fingerprints[path] = hashlib.file_digest(stream, "sha256").hexdigest()
        return fingerprints[path]

    for target, pdf in enumerate(paths):
        try:
            file = pdf.with_suffix(".alignment.json")
            if not file.is_file():
                continue
            data = json.loads(file.read_text(encoding="utf-8-sig"))
            if data["schema"] != "pdf2zh-alignment-v1" or data["target_sha256"] != digest(pdf):
                continue
            source = 1 - target
            original = digest(paths[source])
            page_map = None
            if original != data["source_sha256"]:
                if original != data.get("snapshot_sha256"):
                    continue
                pages = data["source_pages"]
                if (not isinstance(pages, list) or len(pages) != counts[source]
                        or any(type(p) is not int or p < 0 for p in pages) or len(set(pages)) != len(pages)):
                    continue
                page_map = {p: i for i, p in enumerate(pages)}
            records, ids = [], set()
            links = data["links"]
            if not isinstance(links, list):
                continue
            for link in links:
                identifier, level = link["id"], link["level"]
                if not isinstance(identifier, str) or not identifier or identifier in ids or level not in ("sentence", "phrase"):
                    raise ValueError("invalid translation link")
                ids.add(identifier)
                src = tuple(_piece(p, counts[source], page_map) for p in link["source"])
                dst = tuple(_piece(p, counts[target]) for p in link["target"])
                if not src or not dst:
                    raise ValueError("empty translation link")
                records.append((level, (src, dst)))
            return RecordedAlignment(records, source)
        except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
            continue
    return None
