"""Match selectable ranges between two supplied versions of the same page, offline."""
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from functools import lru_cache
from math import log, sqrt
from operator import attrgetter
import re
import unicodedata

from lexical import HAN, chinese_term_at, lexical_span, page_features


NUMBERED = re.compile(r"^\s*(\d{1,2}(?:\.\d{1,2})*)(?:[.．、)]\s*|\s+)(?=[^\W\d_])")
NAMED_SECTION = re.compile(r"^(?:chapter|section|part)\s+(\d{1,3}(?:\.\d{1,2})*)[.:\s-]+(?=\w)", re.I)
ROMAN_SECTION = re.compile(r"^((?=[IVX])X{0,3}(?:IX|IV|V?I{0,3}))[.)]\s+(?=[A-Z])")
ZH_DIGITS = {c:i for i,c in enumerate("零一二三四五六七八九")} | {"〇":0,"两":2}
ZH_SECTION = re.compile(r"^(?:第([零〇一二三四五六七八九十百两\d]+)[章节篇部]\s*[:.、-]?\s*|"
                        r"([零〇一二三四五六七八九十百两]+)(?:[.、]\s*|\s+))")
PAGE_NUMBER = re.compile(r"^(?:(?:page|第)\s*)?\d+\s*(?:[/／]\s*\d+|页)?$", re.I)
CAPTION = re.compile(r"^(fig(?:ure)?\.?|table|图|表)\s*([sS]?\d+[a-zA-Z]?)", re.I)
TABLE_GAP = re.compile(r"\t+| {2,}")
NOTE = re.compile(r"^\s*[(（\[]?\s*(?:译(?:者)?[注按]|编(?:者)?[注按]|translator[’']?s?\s+(?:note|comment)|editor[’']?s?\s+note)\s*[:：)）\]]", re.I)
SYMBOL = re.compile(r"^(?:[A-Z][a-z]?|[A-Z]{2,4}|\d+(?:[.,:/-]\d+)*)$")
IDENTIFIER = re.compile(r"([a-z]+)[_-]?(\d+)[a-z]?$")
NUMERIC_VALUE = re.compile(r"(?<![A-Za-z0-9])[-+−]?\d+(?:[.:]\d+)*(?![A-Za-z0-9])")
UNIT_START = attrgetter("start")
UNIT_END = attrgetter("end")
END = re.compile(r"[。！？!?]+[”’」』）)]*|\.+[”’)]*(?=\s|$)")
TOKEN = re.compile(r"\d+(?:[.:]\d+)*|[a-zA-ZΑ-Ωα-ω][a-zA-ZΑ-Ωα-ω0-9_-]+")
STOP = set("of in on at to as an is it by for and or with the we are that this were was from be".split())
HEADINGS = {name: row[0] for row in [
    ("abstract", "摘要"), ("introduction", "引言", "绪论", "前言"), ("methods", "method",
     "materials and methods", "材料与方法", "方法", "研究方法"), ("results", "结果", "研究结果"),
    ("discussion", "讨论"), ("conclusions", "conclusion", "结论"), ("references", "参考文献"),
    ("acknowledgments", "acknowledgements", "致谢"), ("background", "背景", "研究背景"),
] for name in row}


def _section_number(value):
    if all(part.isdecimal() for part in value.split(".")):
        return ".".join(str(int(part)) for part in value.split("."))
    if value[0] in "IVX":
        numbers=[{"I":1,"V":5,"X":10}[c] for c in value]
        return str(sum(-v if i+1<len(numbers) and v<numbers[i+1] else v for i,v in enumerate(numbers)))
    if all(c in ZH_DIGITS for c in value):
        return str(int("".join(str(ZH_DIGITS[c]) for c in value)))
    result,digit=0,0
    for c in value:
        if c in ZH_DIGITS or c.isdigit():
            digit=10*digit+(ZH_DIGITS[c] if c in ZH_DIGITS else int(c))
        else:
            result+=(digit or 1)*{"十":10,"百":100}[c]
            digit=0
    return str(result+digit)


def _header(line):
    if len(line)>140:
        return "",""
    folded = unicodedata.normalize("NFKC", line).strip()
    number = NUMBERED.match(folded) or NAMED_SECTION.match(folded) or ROMAN_SECTION.match(folded) or ZH_SECTION.match(folded)
    title = folded[number.end():] if number else folded
    named = HEADINGS.get(title.rstrip(":：.").lower())
    name_key = "heading:" + named if named else ""
    if number and title and len(folded) < 100 and not re.search(r"[?。？！!]|[.]$", title):
        return "section:" + _section_number(number[1] or number[2]), name_key
    return name_key,name_key


def _heading(line):
    return _header(line)[0]


def _caption(value):
    value = unicodedata.normalize("NFKC", value)
    found = CAPTION.match(value)
    if not found:
        return ""
    rest = value[found.end():]
    # A sentence starting with "Fig. 3 shows …" or "图3显示…" cites a
    # figure. It does not start its caption or scope all later sentences.
    if rest and (re.match(r"[\u3400-\u9fff]", rest) or
                 re.match(r"\s+(?:shows?|illustrates?|depicts?|reports?|displays?|presents?|lists?|summarizes?|is|was|gives?)\b",
                          rest, re.I)):
        return ""
    kind = "fig" if found[1].lower().startswith("fig") or found[1] == "图" else "table"
    return kind + ":" + found[2].lower()


def _marks(text):
    folded = unicodedata.normalize("NFKC", text).lower()
    marks = {t for t in TOKEN.findall(folded) if t not in STOP}
    caption = _caption(folded)
    if caption:
        marks.add(caption)
    return frozenset(marks)


@dataclass(frozen=True, slots=True)
class Unit:
    start: int
    end: int
    role: str
    section: str
    size: int
    marks: frozenset
    caption: str = ""
    paragraph: int = 0


def _sentences(text, start, end):
    cursor = start
    for stop in END.finditer(text, start, end):
        if stop.group().startswith("."):
            previous = text[max(cursor, stop.start()-15):stop.start()]
            abbreviation = re.search(r"\b(?:fig|eq|dr|mr|ms|vs|al|e\.g|i\.e)$", previous, re.I)
            # In technical prose "6 h." and "3 V." end a sentence; an actual
            # uppercase initial in a personal name (e.g. A. Brown) does not.
            initial = re.search(r"\b[A-Z]$",previous) and not re.search(r"\d\s*[A-Z]$",previous)
            if abbreviation or initial:
                continue
        yield cursor, stop.end()
        cursor = stop.end()
    if cursor < end:
        yield cursor, end


@lru_cache(maxsize=24)
def _units(text):
    # PDF writers sometimes make each printed line a separate block. Join those
    # lines before detecting sentence boundaries and retain the original offsets.
    groups = []
    previous = ""
    lines = [match for match in re.finditer(r"[^\n]+", text) if match.group().strip()]
    # Consecutive short lines tabulated in columns are independent rows. Marking
    # a single wide gap would also split ordinary justified typesetting.
    table_candidates = [len(line.group()) <= 125 and bool(TABLE_GAP.search(line.group().strip())) for line in lines]
    rows = {idx for idx,flag in enumerate(table_candidates)
            if flag and ((idx > 0 and table_candidates[idx-1]) or
                         (idx+1 < len(lines) and table_candidates[idx+1]))}
    row_starts = {lines[idx].start() for idx in rows}
    for idx,line in enumerate(lines):
        value = line.group().strip()
        if not value:
            continue
        separate = not groups or bool(_heading(value) or _heading(previous) or PAGE_NUMBER.fullmatch(value)
                                      or _caption(value) or idx in rows or idx-1 in rows)
        if not separate and "\n\n" in text[groups[-1][1]:line.start()]:
            separate = bool(re.search(r"[.!?。！？:：][”’)]?$", previous) or
                            (len(previous) < 30 and not value[0].islower()))
        if separate:
            groups.append([line.start(), line.end()])
        else:
            groups[-1][1] = line.end()
        previous = value
    units = []
    section = ""
    for index, (start, end) in enumerate(groups):
        chunk = text[start:end].strip()
        heading = _heading(chunk)
        if heading and start not in row_starts:
            section = heading
        caption = _caption(chunk)
        role = ("row" if start in row_starts else "head" if heading else
                "page" if PAGE_NUMBER.fullmatch(chunk) else "body")
        if role == "body" and len(chunk) < 42 and not re.search(r"[.!?。！？,，]", chunk):
            role = "label"
        if index == 0 and role == "label" and len(groups) > 1:
            next_line = text[slice(*groups[1])].strip()
            if (chunk.isupper() or len(chunk) <= 6) and len(next_line) < 70 and not _heading(next_line):
                role = "kicker"
        spans = ((start, end),) if role != "body" else _sentences(text, start, end)
        for lo, hi in spans:
            while lo < hi and text[lo].isspace():
                lo += 1
            while hi > lo and text[hi-1].isspace():
                hi -= 1
            if lo < hi:
                body = text[lo:hi]
                local_role = "note" if NOTE.match(body) else role
                units.append(Unit(lo, hi, local_role, section if role != "page" else "",
                                  max(1, len(re.sub(r"\s", "", body))), _marks(body), caption, index))
    return tuple(units)


@lru_cache(maxsize=24)
def _fold(text):
    """Map normalized characters back to offsets, ignoring PDF line-wrap spaces."""
    letters, offsets = [], array("I")
    for pos, c in enumerate(text):
        if c.isspace() or c == "\u00ad" or (c == "-" and text[pos+1:pos+2] == "\n"):
            continue
        for char in unicodedata.normalize("NFKD", c).casefold():
            letters.append(char)
            offsets.append(pos)
    return "".join(letters), offsets


def _literal(needle, text, expected, allow_left, allow_right, begin, end):
    value = re.sub(r"\s+", "", unicodedata.normalize("NFKD",
                   needle.replace("-\n", "").replace("\u00ad", "")).casefold())
    if not value or not any(c.isalnum() for c in value):
        return None
    folded, offsets = _fold(text)
    best, best_rank = None, (2, float("inf"))
    raw = re.sub(r"\s+", "", unicodedata.normalize("NFKC", needle.replace("-\n","").replace("\u00ad","")))
    first, limit = bisect_left(offsets, begin), bisect_left(offsets, end)
    at = folded.find(value, first, limit)
    while at >= 0:
        lo, hi = offsets[at], offsets[at+len(value)-1] + 1
        # Restrict shared Latin words/numbers to whole tokens, even for mixed Chinese text.
        word = lambda c: c.isascii() and c.isalnum()
        left_ok = allow_left or lo == 0 or not (word(text[lo-1]) and word(text[lo]))
        right_ok = allow_right or hi == len(text) or not (word(text[hi-1]) and word(text[hi]))
        distance = abs((lo+hi)/2 - expected)
        actual = re.sub(r"\s+", "", unicodedata.normalize("NFKC",
                        text[lo:hi].replace("-\n","").replace("\u00ad","")))
        rank = (actual != raw, distance)
        # The normalized search can end partway through an accented glyph or
        # printed ligature. Confirm the full original range before accepting it.
        complete = actual == raw or (actual.casefold() == raw.casefold() and not SYMBOL.fullmatch(raw))
        next_at = at + len(value)
        if next_at < limit and unicodedata.combining(folded[next_at]):
            complete = False
        if left_ok and right_ok and rank < best_rank and complete:
            best, best_rank = (lo, hi), rank
        at = folded.find(value, at+1, limit)
    return best


def _long_page(aa, bb):
    """Keep rare shared identifiers as landmarks on long reference/table pages."""
    target = {}
    for j, unit in enumerate(bb):
        for token in unit.marks:
            target[token] = j if token not in target else None
    counts = Counter(token for unit in aa for token in unit.marks)
    candidates, ends, tails, predecessors = [], [], [], []
    for i, unit in enumerate(aa):
        votes = Counter(target[t] for t in unit.marks if counts[t] == 1 and target.get(t) is not None)
        if not votes:
            continue
        j = max(votes, key=lambda v: (votes[v], -abs(i/len(aa)-v/len(bb)), -v))
        # Longest increasing chain removes out-of-order names and footnotes.
        at = bisect_left(ends, j)
        predecessors.append(tails[at-1] if at else -1)
        candidates.append((i, j))
        ends[at:at+1] = [j]
        tails[at:at+1] = [len(candidates)-1]
    anchors = [(len(aa), len(bb))]
    idx = tails[-1] if tails else -1
    while idx >= 0:
        anchors.append(candidates[idx])
        idx = predecessors[idx]
    anchors.append((-1, -1))
    anchors.reverse()
    mapped = {}
    for (i, j), (k, l) in zip(anchors, anchors[1:]):
        if i >= 0:
            mapped[i] = j, j+1
        for src in range(i+1, k):
            if l <= j+1:
                continue
            start = j + 1 + int((src-i-1)*(l-j-1)/(k-i-1))
            end = j + 1 + round((src-i)*(l-j-1)/(k-i-1))
            mapped[src] = start, max(start+1, end)
    return mapped


def _supported_pairs(aa, bb, common):
    """High-margin mutual nearest neighbors using only evidence shared by both languages.

    Each side must independently prefer the other and most of the evidence on
    both sides must agree. Translators may move a caption or expand a sentence;
    weak or one-sided neighbors are left to the monotone alignment.
    """
    if not common:
        return {}
    freq_a = Counter(t for a in aa for t in a.marks & common)
    freq_b = Counter(t for b in bb for t in b.marks & common)
    weights = {t: log(1+1/max(freq_a[t]/len(aa),freq_b[t]/len(bb))) for t in common}
    groups_a = [u.marks & common for u in aa]
    groups_b = [u.marks & common for u in bb]
    norms_a = [sum(weights[t] for t in group) for group in groups_a]
    norms_b = [sum(weights[t] for t in group) for group in groups_b]
    scores = [[0.0]*len(bb) for _ in aa]
    for i,a in enumerate(groups_a):
        for j,b in enumerate(groups_b):
            support = a & b
            if not support:
                continue
            total = sum(weights[t] for t in support)
            if total:
                scores[i][j] = total / sqrt(norms_a[i]*norms_b[j])
    def winner(row):
        order = sorted(range(len(row)),key=row.__getitem__,reverse=True)
        score = row[order[0]]
        margin = score-(row[order[1]] if len(row)>1 else 0)
        return order[0] if score >= .60 and margin >= .16 else -1
    forward=[winner(row) for row in scores]
    backward=[winner(col) for col in zip(*scores)]
    confirmed={}
    for i,j in enumerate(forward):
        if j<0 or backward[j]!=i or aa[i].role != bb[j].role:
            continue
        common_tags=groups_a[i]&groups_b[j]
        content = {t.split(":",1)[-1] for t in common_tags}
        # Inflection variants and overlapping phrases should not count as numerous independent clues.
        unique_words = {w.rstrip("s") for tag in content for w in tag.split()}
        identifier = any(IDENTIFIER.fullmatch(t) for t in common_tags)
        # The length of a genuinely split translation tends to differ; reserve
        # a standalone unit only when it carries at least two independent clues.
        support_weight=sum(weights[t] for t in common_tags)
        if (len(unique_words) >= 2 or identifier) and support_weight >= .62*max(norms_a[i],norms_b[j]):
            confirmed[i]=j
    return confirmed


def _align(aa, bb, *, paragraphs=True):
    """Monotone sentence alignment. A translated sentence may split or merge."""
    n, m = len(aa), len(bb)
    if not n or not m:
        return {}
    if n*m > 9000:  # Long indexes and reference pages: avoid quadratic work on the UI thread.
        return _long_page(aa, bb)
    common = set().union(*(p.marks for p in aa)) & set().union(*(p.marks for p in bb))
    if n == m and n >= 12:
        # Directly align fully enumerated experimental series and table rows only
        # when every position has its own unique, matching ID in both versions.
        identifiers = {t for t in common if IDENTIFIER.fullmatch(t)}
        if len(identifiers) >= n:
            left = Counter(t for u in aa for t in u.marks & identifiers)
            right = Counter(t for u in bb for t in u.marks & identifiers)
            unique = {t for t in identifiers if left[t] == right[t] == 1}
            if all(a.marks & b.marks & unique for a, b in zip(aa, bb)):
                return {i: (i, i + 1) for i in range(n)}
    scale = sum(p.size for p in aa) / sum(p.size for p in bb)
    def groups(units):
        result = {}
        for i, unit in enumerate(units):
            result[i,1] = unit.size, common & unit.marks
            if i+1 < len(units):
                nxt = units[i+1]
                result[i,2] = unit.size+nxt.size, common & (unit.marks | nxt.marks)
        return result
    a, b = groups(aa), groups(bb)
    costs = [[float("inf")] * (m+1) for _ in range(n+1)]
    back = {}
    costs[0][0] = 0
    for i in range(n+1):
        for j in range(m+1):
            for k, l in ((1,1), (1,2), (2,1), (1,0), (0,1)):
                if i+k > n or j+l > m:
                    continue
                if not k or not l:
                    penalty = 1.65
                else:
                    al, am = a[i,k]
                    bl, bm = b[j,l]
                    different_role = aa[i].role != bb[j].role
                    mixed = (k == 2 and aa[i].role != aa[i+1].role) or (l == 2 and bb[j].role != bb[j+1].role)
                    crosses_paragraph = ((k == 2 and aa[i].paragraph != aa[i+1].paragraph) or
                                         (l == 2 and bb[j].paragraph != bb[j+1].paragraph))
                    penalty = (abs(log((al+3)/(bl*scale+3))) * .85 + (k+l-2)*.7
                               + .75 * different_role + 1.6 * mixed + .95 * crosses_paragraph
                               + .5 * min(4, len(am ^ bm)) - 1.7 * min(4, len(am & bm)))
                new = costs[i][j] + penalty
                if new < costs[i+k][j+l]:
                    costs[i+k][j+l] = new
                    back[i+k,j+l] = k,l
    mapped = {}
    i, j = n,m
    while i or j:
        k,l = back[i,j]
        if l:
            for src in range(i-k,i):
                mapped[src] = j-l,j
        i,j = i-k,j-l
    reliable = _supported_pairs(aa,bb,common)
    if reliable:
        reserved = set(reliable.values())
        reverse = {j:i for i,j in reliable.items()}
        freq_a = Counter(t for u in aa for t in u.marks & common)
        freq_b = Counter(t for u in bb for t in u.marks & common)
        def specific(part, whole, accounted, freq):
            # An adjacent translated clause may contribute an additional,
            # independently identifiable concept to the same sentence.
            return any(freq[t] == 1 and len(t)>2 for t in part.marks & whole.marks - accounted.marks)
        initial = mapped.copy()
        for i,(j,stop) in list(mapped.items()):
            if i in reliable:
                continue
            unclaimed=[q for q in range(j,stop) if q not in reserved]
            if unclaimed:
                mapped[i]=min(unclaimed),max(unclaimed)+1
            elif (stop==j+1 and abs(i-reverse[j])==1 and aa[i].paragraph==aa[reverse[j]].paragraph
                  and specific(aa[i],bb[j],aa[reverse[j]],freq_b)):
                mapped[i]=j,j+1
            else:
                del mapped[i]
        for i,j in reliable.items():
            start,end = initial.get(i,(j,j+1))
            extra = [k for k in range(start,end) if abs(k-j)==1 and k not in reserved
                     and bb[k].paragraph==bb[j].paragraph and specific(bb[k],aa[i],bb[j],freq_a)]
            mapped[i] = min([j,*extra]), max([j,*extra])+1
    if paragraphs and n > 2 and m > 2:
        _refine_paragraphs(aa,bb,common,mapped,reliable)
    return mapped


def _refine_paragraphs(aa,bb,common,mapped,unit_anchors):
    """Use strong paragraph matches to constrain ambiguous sentence boundaries.

    Adjacent paragraphs are often inserted or omitted when versions were edited
    separately. Sentence matches inside a translated paragraph may still be 1:2
    or 2:1. High-confidence sentence anchors remain usable when paragraphs split.
    """
    def group(units):
        spans=[]
        for idx,u in enumerate(units):
            if idx == 0 or u.paragraph != units[idx-1].paragraph:
                spans.append([idx,idx+1])
            else:
                spans[-1][1]=idx+1
        combined = [replace(units[a],size=sum(u.size for u in units[a:b]),
                            marks=frozenset().union(*(u.marks for u in units[a:b])))
                    for a,b in spans]
        return spans,combined
    src, a = group(aa)
    dst, b = group(bb)
    if min(len(a),len(b)) < 2 or (len(a)==len(aa) and len(b)==len(bb)):
        return
    coarse = _supported_pairs(a,b,common)
    reserved = set()
    assigned = set()
    for i,j in coarse.items():
        sa,se = src[i]
        ta,te = dst[j]
        assigned.update(range(sa,se))
        reserved.update(range(ta,te))
        if all(q in mapped and ta <= mapped[q][0] < mapped[q][1] <= te for q in range(sa,se)):
            continue
        local = _align(aa[sa:se],bb[ta:te],paragraphs=False)
        for q in range(sa,se):
            if q in unit_anchors and not ta <= unit_anchors[q] < te:
                # A paragraph split: this sentence independently supports another location.
                continue
            position=local.get(q-sa)
            if position is not None:
                mapped[q]=(ta+position[0],ta+position[1])
            else:
                mapped.pop(q,None)
    for q,(first,end) in list(mapped.items()):
        if q not in assigned and q not in unit_anchors and all(k in reserved for k in range(first,end)):
            del mapped[q]


class _Alignment(dict):
    """Map source units to inclusive target unit ranges, with a page confidence flag."""
    def __init__(self):
        super().__init__()
        self.explicit_only = False
        self.supported = frozenset()
        self.fragments = {}


def _unit_ranges(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _assess_page(left, right, aa, bb, alignment):
    # A view can contain two unrelated files. Comparable sentence lengths alone
    # say little on such a page. Short passages can be genuinely idiomatic, and
    # very large pages deliberately skip the dictionary scan.
    if min(len(aa), len(bb)) < 4 or max(len(left), len(right)) > 48000:
        return
    fractions = [len(HAN.findall(text)) / max(1, len(text)) for text in (left, right)]
    if min(fractions) > .20 or max(fractions) < .23:
        return
    ignored = {"head", "page", "note"}
    total = min(sum(u.role not in ignored for u in aa), sum(u.role not in ignored for u in bb))
    if total < 3:
        return
    # Signals at unrelated locations on the two pages cannot validate positional
    # matches. Count evidence that lies in the *mapped* sentence pairs and spans
    # different topics, allowing both 1:2 and 2:1 translations.
    support, landmarks, target_ids, topics = {}, set(), set(), set()
    used = Counter(j for first,last in alignment.values() for j in range(first,last+1))
    for i,(first,last) in alignment.items():
        if aa[i].role in ignored:
            continue
        local, local_targets = set(), set()
        for j in range(first,last+1):
            if bb[j].role in ignored:
                continue
            shared = aa[i].marks & bb[j].marks
            tags = {t for t in shared if t.startswith("lex:") or IDENTIFIER.fullmatch(t)}
            if tags:
                local.update(tags)
                local_targets.add(j)
        if local:
            concepts = {word.rstrip("s") for tag in local for word in tag.removeprefix("lex:").split()}
            support[i] = concepts
            # One common word inside a hypothesized merged sentence is a weak
            # local clue. It cannot certify unrelated passages elsewhere.
            if len(concepts)>1 or (first == last and used[first] == 1):
                landmarks.add(i)
                target_ids.update(local_targets)
                topics.update(concepts)
    needed = max(2, (2*total+4)//5)
    if min(len(landmarks),len(target_ids)) >= needed and len(topics) >= min(3,needed):
        return
    alignment.explicit_only = True
    strong = {i for i,words in support.items() if len(words) >= 2 or any(IDENTIFIER.fullmatch(t) for t in words)}
    trusted = strong.copy()
    for i in support.keys() - strong:
        # A single local term can be corroborated by a close, stronger anchor
        # moving in the same order on the other page. Two coincidental words at
        # arbitrary positions in unrelated files are insufficient.
        j = alignment[i][0]
        if any(0 < abs(k-i) <= 2 and alignment[k][0]-j == k-i for k in strong):
            trusted.add(i)
    alignment.supported = frozenset(trusted)


@lru_cache(maxsize=12)
def prepare_alignment(left, right):
    """Prepare one direction off the UI thread. Treat the returned mapping as read-only."""
    aa, bb = _units(left), _units(right)
    extra_a,extra_b=page_features([left[u.start:u.end] for u in aa],[right[u.start:u.end] for u in bb])
    aa=tuple(replace(u,marks=u.marks|extra) if extra else u for u,extra in zip(aa,extra_a))
    bb=tuple(replace(u,marks=u.marks|extra) if extra else u for u,extra in zip(bb,extra_b))
    left_sections, right_sections = {u.section for u in aa}, {u.section for u in bb}
    use_sections = bool((left_sections-{""}) and (right_sections-{""}))
    use_rows = any(u.role=="row" for u in aa) and any(u.role=="row" for u in bb)
    def standard_titles(units, text):
        names = defaultdict(set)
        for u in units:
            if u.role == "head":
                _,name = _header(text[u.start:u.end])
                if name:
                    names[name].add(u.section)
        return names
    left_names,right_names=standard_titles(aa,left),standard_titles(bb,right)
    aliases_a,aliases_b={},{}
    for title in left_names.keys() & right_names.keys():
        if len(left_names[title]) != 1 or len(right_names[title]) != 1:
            continue
        a, b = next(iter(left_names[title])), next(iter(right_names[title]))
        # Recover a recognized heading when just one translation numbered it;
        # explicit contradictory numbers retain their own document scopes.
        if a not in right_sections and b not in left_sections and (a == title or b == title):
            aliases_a[a] = aliases_b[b] = title
    def buckets(units, other, aliases):
        result = defaultdict(list)
        numbered = any(s.startswith("section:") for s in other)
        for i, u in enumerate(units):
            # If both documents explicitly label different numbered sections, do
            # not claim they match just because they occupy the same page position.
            scope = ""
            if u.section in aliases:
                scope = aliases[u.section]
            elif use_sections:
                scope = u.section if u.section in other or (numbered and u.section.startswith("section:")) else "*"
            part = u.caption or (u.role if u.role in {"page","note"} or (use_rows and u.role=="row") else "text")
            result[(scope,part)].append(i)
        return result
    left_b, right_b = buckets(aa, right_sections, aliases_a), buckets(bb, left_sections, aliases_b)
    result = _Alignment()
    for scope, ids in left_b.items():
        targets = right_b.get(scope, [])
        for i, (j, stop) in _align([aa[q] for q in ids], [bb[q] for q in targets]).items():
            unit = aa[ids[i]]
            translated = set().union(*(bb[q].marks for q in targets[j:stop]))
            if not _conflicting_ids(unit.marks, translated):
                result[ids[i]] = targets[j], targets[stop-1]
                if targets[stop-1] - targets[j] + 1 > stop - j:
                    result.fragments[ids[i]] = _unit_ranges((q,q) for q in targets[j:stop])
    _assess_page(left,right,aa,bb,result)
    return result


def _conflicting_ids(source, target):
    """Explicitly different members of the same numbered series, such as A17 and A18."""
    def families(values):
        found = defaultdict(set)
        for word in values:
            match = IDENTIFIER.fullmatch(word)
            if match:
                found[match[1]].add(match[2])
        return found
    a, b = families(source), families(target)
    return any(a[key].isdisjoint(b[key]) for key in a.keys() & b.keys())


def _within(left, right, lo, hi, group_left, group_right, begin, finish, explicit_only, labeled):
    fraction = (lo/2+hi/2-group_left)/max(1,group_right-group_left)
    expected = begin + max(0,min(1,fraction))*(finish-begin)
    starts_inside = lo > 0 and left[lo-1].isascii() and left[lo-1].isalnum()
    ends_inside = hi < len(left) and left[hi].isascii() and left[hi].isalnum()
    literal = _literal(left[lo:hi], right, expected, starts_inside, ends_inside, begin, finish)
    if literal and (not explicit_only or any(c.isalpha() for c in left[lo:hi])):
        return *literal, "exact"
    term = lexical_span(left, lo, hi, right, begin, finish)
    if term:
        return *term, "lexical"
    if SYMBOL.fullmatch(left[lo:hi]) and any(c.isdigit() for c in left[lo:hi]):
        return None
    evidence = _marks(left[lo:hi]) & _marks(right[begin:finish])
    if explicit_only and not labeled and not any(IDENTIFIER.fullmatch(t) for t in evidence):
        return None
    return begin, finish, "anchor" if evidence or labeled else "approximate"


def _numbers(text):
    for token in NUMERIC_VALUE.findall(text):
        value = token.replace("−","-").lstrip("+")
        if sum(c.isdigit() for c in value) >= 2:
            yield value


@lru_cache(maxsize=24)
def _unique_numbers(text):
    return frozenset(value for value,count in Counter(_numbers(text)).items() if count == 1)


@lru_cache(maxsize=256)
def _supports_detached(source, target, unique_number):
    """Require textual evidence for a highlight detached from its neighbor."""
    native = _marks(source) & _marks(target)
    if any(IDENTIFIER.fullmatch(t) for t in native):
        return True
    a,b = page_features((source,), (target,))
    matches = native | (a[0] & b[0])
    concepts = {word.rstrip("s") for tag in matches for word in tag.removeprefix("lex:").split()
                if len(word) >= 3 and word.isalpha()}
    return len(concepts) >= 2 or (bool(concepts) and unique_number)


def _merge_highlights(hits, text):
    merged = []
    confidence = {"approximate":0, "anchor":1, "lexical":2, "exact":3}
    for lo, hi, kind in sorted(hits):
        if merged:
            start, stop, previous = merged[-1]
            if lo <= stop or text[stop:lo].isspace():
                merged[-1] = start, max(stop,hi), min((previous,kind),key=confidence.get)
                continue
        merged.append((lo,hi,kind))
    return tuple(merged)


def match_selection_ranges(source, target, start, end, *, alignment=None):
    """Return the supported target ranges in reading order, omitting intervening content."""
    left, right = source["text"], target["text"]
    lo, hi = sorted((max(0, min(len(left), start)), max(0, min(len(left), end))))
    while lo < hi and left[lo].isspace():
        lo += 1
    while hi > lo and left[hi-1].isspace():
        hi -= 1
    if lo == hi or not right:
        return ()
    if left == right:
        return ((lo,hi,"exact"),)
    aa, bb = _units(left), _units(right)
    mapping = prepare_alignment(left, right) if alignment is None else alignment
    selected = range(bisect_right(aa, lo, key=UNIT_END), bisect_left(aa, hi, key=UNIT_START))
    fragments = getattr(mapping, "fragments", {})
    explicit_only = getattr(mapping, "explicit_only", False)
    parts = [(i, first, last) for i in selected if i in mapping
             for first, last in fragments.get(i, (mapping[i],))]
    if not parts:
        return ()
    groups = _unit_ranges((first,last) for _,first,last in parts)
    def locate(start,end,source_units,first,last):
        a,b=aa[source_units[0]],aa[source_units[-1]]
        other=bb[first]
        def same_heading(u):
            if u.role != "head" or other.role != "head":
                return False
            if u.section == other.section:
                return True
            name=_header(left[u.start:u.end])[1]
            return bool(name) and name == _header(right[other.start:other.end])[1]
        heading = any(same_heading(aa[i]) for i in source_units)
        caption = a.caption and a.caption == b.caption == bb[first].caption == bb[last].caption
        strict = explicit_only and any(i not in mapping.supported for i in source_units)
        return _within(left,right,start,end,a.start,b.end,bb[first].start,bb[last].end,strict,heading or caption)
    if len(groups) == 1:
        match = locate(lo,hi,selected,*groups[0])
        return (match,) if match else ()
    candidates = defaultdict(list)
    distinctive = _unique_numbers(left) & _unique_numbers(right)
    for i,first,last in parts:
        unit=aa[i]
        start,end=max(lo,unit.start),min(hi,unit.end)
        match=locate(start,end,(i,),first,last)
        # In a single sentence split around a translator's note, one selected
        # term can belong to only one clause. Test the actual selected phrase.
        excerpt = left[start:end] if i in fragments else left[unit.start:unit.end]
        counterpart = right[bb[first].start:bb[last].end]
        number_support = bool(distinctive.intersection(_numbers(excerpt)).intersection(_numbers(counterpart)))
        if match and (match[2] in {"exact","lexical"} or
                      _supports_detached(excerpt,counterpart,number_support)):
            candidates[i].append(match)
    hits = []
    for idx, choices in candidates.items():
        direct = [hit for hit in choices if hit[2] in {"exact","lexical"}]
        if idx in fragments and direct:
            if len(direct) == 1:
                hits.extend(direct)
        else:
            hits.extend(choices)
    return _merge_highlights(hits, right)


def match_selection(source, target, start, end, *, alignment=None):
    """Return one contiguous counterpart, or None for a missing or disjoint selection."""
    hits = match_selection_ranges(source, target, start, end, alignment=alignment)
    return hits[0] if len(hits) == 1 else None
