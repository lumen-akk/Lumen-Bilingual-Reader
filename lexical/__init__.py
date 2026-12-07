"""Find bilingual dictionary equivalents that actually occur in aligned text."""
from functools import lru_cache
from collections import defaultdict
from pathlib import Path
import re
import sqlite3
from threading import local
import unicodedata


HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
EN_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?", re.I)
EN_TERM = re.compile(r"[a-z]+(?:[' -][a-z]+){0,5}")
MAX_HAN = 16
HYPHEN_WRAP = re.compile(r"(?<=[A-Za-z])-[^\S\r\n]*\r?\n[^\S\r\n]*(?=[A-Za-z])")
CONTENT_STOP = frozenset("""a about above after all also an and any are as at be because been before
being between both but by can could did do does during each either for from had has have having he
her here him his how if in into is it its may more most no not of on one only or other our out over
shall she should so some such than that the their them these they this those to two under unto up
upon us use used using was we were what when where which while who whom whose will with within
without would you your""".split())


_connections = local()


def _db():
    # Background precomputation and GUI term selection use independent cursors
    # and statement caches. A worker's read-only connection dies with its thread.
    conn = getattr(_connections, "db", None)
    if conn is None:
        url = Path(__file__).with_name("terms.sqlite3").resolve().as_uri() + "?mode=ro&immutable=1"
        _connections.db = conn = sqlite3.connect(url, uri=True)
    return conn


def _query(field, keys):
    if not keys:
        return ()
    # Both field names are constants belonging to this module.
    other = "zh" if field == "en" else "en"
    placeholders = ",".join("?" for _ in keys)
    try:
        return _db().execute(f"SELECT {field},{other} FROM terms WHERE {field} IN ({placeholders})",
                             tuple(keys)).fetchall()
    except sqlite3.Error:
        return ()


@lru_cache(maxsize=1024)
def _glosses(field, keys):
    return frozenset(term for _, term in _query(field, keys))


@lru_cache(maxsize=2048)
def _forms(phrase):
    words = phrase.split()
    result = {phrase}
    for index in {0, len(words)-1}:
        word = words[index]
        if len(word) < 4:
            continue
        stems = set()
        if word.endswith("ies"):
            stems.add(word[:-3]+"y")
        if word.endswith("ves"):
            stems.update((word[:-3]+"f", word[:-3]+"fe"))
        if word.endswith("es"):
            stems.add(word[:-2])
        if word.endswith("s") and not word.endswith(("ss","us","is")):
            stems.add(word[:-1])
        for suffix in ("ed","ing"):
            if word.endswith(suffix) and len(word) > len(suffix)+2:
                stem = word[:-len(suffix)]
                stems.update((stem,stem+"e"))
                if stem.endswith("i"):
                    stems.add(stem[:-1]+"y")
                if len(stem) > 2 and stem[-1] == stem[-2]:
                    stems.add(stem[:-1])
        for stem in stems:
            result.add(" ".join([*words[:index], stem, *words[index+1:]]))
    return tuple(sorted(result))


def page_features(left, right):
    """Return direct bilingual content-word evidence for each aligned-page candidate.

    Only terms present on the English page are queried. A compact trie locates their
    attested equivalents in the Chinese page in a single pass, without scanning the
    dictionary. The features guide sentence alignment; they are not translated text.
    """
    empty = (tuple(frozenset() for _ in left), tuple(frozenset() for _ in right))
    totals = [sum(map(len, side)) for side in (left, right)]
    if not min(totals) or max(totals) > 48000:
        return empty
    density = [sum(len(HAN.findall(s)) for s in side)/total
               for side,total in zip((left,right),totals)]
    en_side = int(density[0] > density[1])
    if density[en_side] > .2 or density[1-en_side] < .23:
        return empty
    english, chinese = (right,left) if en_side else (left,right)
    english_hits = [set() for _ in english]
    chinese_hits = [set() for _ in chinese]
    by_key = defaultdict(set)
    for i, segment in enumerate(english):
        segment = HYPHEN_WRAP.sub("",segment.lower())
        tokens = list(EN_WORD.finditer(segment))
        for j, token in enumerate(tokens):
            word = token.group()
            if word in CONTENT_STOP or len(word) < 3:
                continue
            for key in _forms(word):
                by_key[key].add(i)
            # Two content words often have a specific joint reading in technical prose.
            if j+1 < len(tokens):
                nxt = tokens[j+1]
                gap = segment[token.end():nxt.start()]
                if (nxt.group() not in CONTENT_STOP and len(nxt.group()) >= 3
                        and (gap.isspace() or gap=="-")):
                    for key in _forms(word+" "+nxt.group()):
                        by_key[key].add(i)
    if not by_key or len(by_key) > 8500:
        return empty
    zh_by_en = defaultdict(set)
    keys=list(by_key)
    for i in range(0,len(keys),240):
        for en,zh in _query("en",keys[i:i+240]):
            if len(zh) >= 2:
                zh_by_en[en].add(zh)
    trie = {}
    for en, translations in zh_by_en.items():
        if len(translations) > 40:
            continue
        for zh in translations:
            node = trie
            for c in zh:
                node = node.setdefault(c,{})
            node.setdefault("",set()).add(en)
    for i,segment in enumerate(chinese):
        compact = "".join(segment.split())
        for first,c in enumerate(compact):
            node=trie.get(c)
            if not node:
                continue
            at=first+1
            while at < len(compact) and (node := node.get(compact[at])):
                chinese_hits[i].update(node.get("",()))
                at+=1
    attested=set().union(*chinese_hits)
    for word in attested:
        for idx in by_key[word]:
            english_hits[idx].add(word)
    def freeze(rows):
        return tuple(frozenset("lex:"+key for key in words) for words in rows)
    e,z=freeze(english_hits),freeze(chinese_hits)
    return (z,e) if en_side else (e,z)


@lru_cache(maxsize=512)
def _covering(region, character):
    candidates = {region[a:b]: (a,b) for a in range(max(0, character-MAX_HAN+1), character+1)
                  for b in range(character+1, min(len(region), a+MAX_HAN)+1)}
    known = {word for word,_ in _query("zh", candidates)}
    if known:
        best = min(known, key=lambda w: (-len(w), abs(sum(candidates[w])/2-character-.5), candidates[w]))
        return candidates[best]
    return None


def chinese_term_at(text, index):
    """Return original offsets of the longest known word under a Chinese character."""
    if not 0 <= index < len(text) or not HAN.fullmatch(text[index]):
        return None
    sides = []
    for direction in (-1,1):
        positions = []
        cursor = index + direction
        while 0 <= cursor < len(text) and len(positions) < MAX_HAN-1:
            if text[cursor] == "\n":
                cursor += direction
            if not 0 <= cursor < len(text) or not HAN.fullmatch(text[cursor]):
                break
            positions.append(cursor)
            cursor += direction
        sides.append(positions)
    positions = sides[0][::-1] + [index] + sides[1]
    span = _covering("".join(text[i] for i in positions), len(sides[0]))
    return (positions[span[0]], positions[span[1]-1]+1) if span else None


def _zh_matches(glosses, text):
    offsets = [i for i,c in enumerate(text) if not c.isspace()]
    flat = "".join(text[i] for i in offsets)
    hits = set()
    for term in glosses:
        at = flat.find(term)
        while at >= 0:
            hits.add((offsets[at], offsets[at+len(term)-1]+1, len(term)))
            at = flat.find(term, at+1)
    # Single characters are less specific, especially inside Chinese compounds.
    if any(size > 1 for _,_,size in hits):
        hits = {(a,b,s) for a,b,s in hits if s > 1}
    return {(a,b) for a,b,_ in hits}


def _en_matches_plain(glosses, text):
    tokens = list(EN_WORD.finditer(text))
    sizes = {len(g.split()) for g in glosses}
    hits = set()
    for i, token in enumerate(tokens):
        for size in sizes:
            if i+size > len(tokens):
                continue
            start, end = token.start(), tokens[i+size-1].end()
            phrase = " ".join(text[start:end].lower().replace("-", " ").split())
            if EN_TERM.fullmatch(phrase) and glosses.intersection(_forms(phrase)):
                hits.add((start, end))
    return hits


def _en_matches(glosses, text):
    hits = _en_matches_plain(glosses, text)
    breaks = list(HYPHEN_WRAP.finditer(text))
    if breaks:
        dropped = {i for br in breaks for i in range(br.start(),br.end())}
        offsets = [i for i in range(len(text)) if i not in dropped]
        unwrapped = "".join(text[i] for i in offsets)
        hits.update((offsets[a],offsets[b-1]+1) for a,b in _en_matches_plain(glosses,unwrapped))
    return hits


@lru_cache(maxsize=256)
def _phrase_entries(keys, field):
    # A single indexed query covers every potential component of this phrase.
    entries = defaultdict(set)
    for term, gloss in _query(field, keys):
        entries[term].add(gloss)
    return entries


def _composed_matches(parts, chinese_source, target):
    """Cover a short phrase by consecutive dictionary terms present in target order."""
    length = len(parts)
    if len(target) > 400:
        return set()
    segments = {}
    for start in range(length):
        for stop in range(start+1,length+1):
            if start == 0 and stop == length:
                continue  # the full expression was already queried
            part = parts[start:stop]
            keys = (part,) if chinese_source else _forms(" ".join(part))
            segments[start,stop] = keys
    keys = tuple(sorted({s for group in segments.values() for s in group}))
    entries = _phrase_entries(keys, "zh" if chinese_source else "en")
    # Every source component must have an actual equivalent. Neither meaning
    # words nor negation may be skipped; Chinese 的 can link two modifiers.
    ends = [set() for _ in range(length+1)]
    ends[0].add((-1,-1))
    for start in range(length):
        if not ends[start]:
            continue
        if chinese_source and 0 < start < length-1 and parts[start] == "的":
            ends[start+1].update(ends[start])
        for stop in range(start+1,length+1):
            glosses = set().union(*(entries[k] for k in segments.get((start,stop),()) if k in entries))
            if not glosses:
                continue
            matches = _en_matches(glosses,target) if chinese_source else _zh_matches(glosses,target)
            for lo,hi in matches:
                for begin,previous_end in ends[start]:
                    if previous_end < 0:
                        ends[stop].add((lo,hi))
                    elif lo >= previous_end:
                        gap=target[previous_end:lo]
                        joins = (bool(re.fullmatch(r"[\s-]+",gap)) if chinese_source
                                 else "".join(gap.split()) in {"","的"})
                        if joins:
                            ends[stop].add((begin,hi))
            if len(ends[stop]) > 128:
                return set()
    return {(a,b) for a,b in ends[-1] if b-a >= 3}


def lexical_span(source, lo, hi, target, begin, end):
    """Select a unique term within a known counterpart sentence, or defer to that sentence."""
    needle = unicodedata.normalize("NFKC", source[lo:hi]).strip().casefold()
    if not needle or len(needle) > 70 or end-begin > 4000:
        return None
    compact = "".join(needle.split())
    fragment = target[begin:end]
    chinese_source = len(compact) <= MAX_HAN and all(HAN.fullmatch(c) for c in compact)
    if chinese_source:
        glosses = _glosses("zh", (compact,))
        hits = _en_matches(glosses, fragment) if glosses else set()
        parts = compact if 3 <= len(compact) <= 12 else None
    else:
        if ((lo and re.fullmatch("[A-Za-z]",source[lo-1])) or
                (hi < len(source) and re.fullmatch("[A-Za-z]",source[hi]))):
            return None
        phrase = " ".join(needle.replace("-", " ").split())
        if not EN_TERM.fullmatch(phrase) or not HAN.search(fragment):
            return None
        keys = set(_forms(phrase))
        if HYPHEN_WRAP.search(needle):
            keys.update(_forms(" ".join(HYPHEN_WRAP.sub("",needle).replace("-"," ").split())))
        glosses = _glosses("en", tuple(sorted(keys)))
        hits = _zh_matches(glosses, fragment) if glosses else set()
        words = HYPHEN_WRAP.sub("",needle).replace("-"," ").split()
        parts = words if 2 <= len(words) <= 5 and all(w.isalpha() and w not in CONTENT_STOP for w in words) else None
    if not hits and parts:
        hits = _composed_matches(parts, chinese_source, fragment)
    # Collapse nested entries (蛋白 and 蛋白质); disjoint alternatives stay ambiguous.
    spans = sorted(hits, key=lambda hit: (hit[0], -hit[1]))
    if spans:
        first, last = spans[0]
        if all(a >= first and b <= last for a,b in spans):
            return begin+first, begin+last
    return None
