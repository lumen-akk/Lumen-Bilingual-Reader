"""Resolve Word's paragraph list markers, including numbered section headings."""
import re
from unicodedata import category

from docx.oxml.ns import qn


def _value(parent, name, default=None):
    child = parent.find(qn('w:' + name)) if parent is not None else None
    return default if child is None else child.get(qn('w:val'), default)


def _integer(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _formatted(n, fmt):
    if fmt in ('decimal', 'decimalZero'):
        return str(n).zfill(2 if fmt == 'decimalZero' else 1)
    if fmt in ('upperLetter', 'lowerLetter') and 1 <= n <= 780:
        # Word's alphabetic sequence is A … Z, AA, BB … ZZ, AAA …
        text = chr(ord('A') + (n-1) % 26) * (1 + (n-1) // 26)
        return text.lower() if fmt == 'lowerLetter' else text
    if fmt in ('upperRoman', 'lowerRoman') and 1 <= n <= 3999:
        result = []
        for value, mark in ((1000, 'M'), (900, 'CM'), (500, 'D'), (400, 'CD'), (100, 'C'),
                            (90, 'XC'), (50, 'L'), (40, 'XL'), (10, 'X'), (9, 'IX'),
                            (5, 'V'), (4, 'IV'), (1, 'I')):
            repeat, n = divmod(n, value)
            result.append(mark * repeat)
        text = ''.join(result)
        return text.lower() if fmt == 'lowerRoman' else text
    return None


class ParagraphNumbering:
    def __init__(self, document):
        self.levels = {}
        self.counters = {}
        self.styles = {s.style_id: s.element for s in document.styles if s.style_id}
        part = next((rel.target_part for rel in document.part.rels.values()
                     if not rel.is_external and rel.reltype.endswith('/numbering')), None)
        if part is None or not hasattr(part, 'element'):
            return
        definitions = {n.get(qn('w:abstractNumId')): n for n in part.element.findall(qn('w:abstractNum'))}
        for num in part.element.findall(qn('w:num')):
            base = definitions.get(_value(num, 'abstractNumId'))
            if base is None:
                continue
            levels = {}
            for lvl in base.findall(qn('w:lvl')):
                i = _integer(lvl.get(qn('w:ilvl')), -1)
                if 0 <= i <= 8:
                    levels[i] = (lvl, None)
            for override in num.findall(qn('w:lvlOverride')):
                i = _integer(override.get(qn('w:ilvl')), -1)
                level = override.find(qn('w:lvl'))
                if 0 <= i <= 8 and (level is not None or i in levels):
                    levels[i] = (level if level is not None else levels[i][0], _value(override, 'startOverride'))
            self.levels[num.get(qn('w:numId'))] = levels

    def label(self, paragraph):
        props = paragraph.find(qn('w:pPr'))
        style = _value(props, 'pStyle')
        visited = set()
        num_id = ilvl = None
        while props is not None or style and style not in visited:
            num = props.find(qn('w:numPr')) if props is not None else None
            num_id = _value(num, 'numId') if num_id is None else num_id
            ilvl = _value(num, 'ilvl') if ilvl is None else ilvl
            if not style or style in visited:
                break
            visited.add(style)
            parent = self.styles.get(style)
            if parent is None:
                break
            style, props = _value(parent, 'basedOn'), parent.find(qn('w:pPr'))
        levels = self.levels.get(num_id)
        if not levels or num_id == '0':
            return ''
        i = _integer(ilvl, -1) if ilvl is not None else next(
            (j for j, (level, _) in levels.items() if _value(level, 'pStyle') in visited), 0)
        if i not in levels:
            return ''
        level, override = levels[i]
        counters = self.counters.setdefault(num_id, {})
        for j in list(counters):
            restart = _integer(_value(levels[j][0], 'lvlRestart'), j)
            if j > i and i < restart:
                del counters[j]
        counters[i] = counters.get(i, _integer(override or _value(level, 'start'), 0) - 1) + 1
        fmt, template = _value(level, 'numFmt', 'decimal'), _value(level, 'lvlText', '')
        if fmt == 'none' or not template:
            return ''
        if fmt == 'bullet':
            marker = '•' if any(category(c) == 'Co' for c in template) else template
        else:
            values = {}
            legal = level.find(qn('w:isLgl'))
            use_legal = legal is not None and legal.get(qn('w:val'), '1') not in ('0', 'false', 'off')
            for digit in re.findall(r'%([1-9])', template):
                j = int(digit)-1
                if j not in levels:
                    return ''
                parent, override = levels[j]
                number = counters.get(j, _integer(override or _value(parent, 'start'), 0))
                values[digit] = _formatted(number, 'decimal' if use_legal else _value(parent, 'numFmt', 'decimal'))
                if values[digit] is None:
                    return ''
            marker = re.sub(r'%([1-9])', lambda match: values[match[1]], template)
        return marker + ('' if _value(level, 'suff') == 'nothing' else ' ')
