"""鼠标在纸面上的位置、原文选区和同页对照选区。"""
from bisect import bisect_right
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import tkinter as tk
from time import perf_counter
from unicodedata import category

from parallel_match import chinese_term_at, match_selection_ranges, prepare_alignment
from recorded_alignment import load_pair
from text_layer import hit_test, selection_rects


def word_at(text, index):
    """单击选词；拖动可以逐字选取。"""
    def han(ch):
        return "\u3400" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff" or "\U00020000" <= ch <= "\U000323af"

    def letter(ch):
        return not han(ch) and (ch.isalnum() or ch == "_" or category(ch).startswith("M"))

    def inside(i):
        return letter(text[i]) or (text[i] in "'’\u00ad-‐‑" and 0 < i < len(text) - 1
                                   and letter(text[i-1]) and letter(text[i+1]))

    if han(text[index]):
        return chinese_term_at(text, index) or (index, index + 1)
    lo = hi = index
    if inside(index):
        while lo and inside(lo - 1):
            lo -= 1
        while hi + 1 < len(text) and inside(hi + 1):
            hi += 1
    return lo, hi + 1


class Selection:
    def __init__(self, app):
        self.app = app
        self.source = self.start = self.end = None
        self.held = self.dragged = False
        self.pointer = self.origin = self.revealed = None
        self.job = self.edge_job = None
        self.copy_when_ready = None
        self.follow_match = True
        self.matches = {}
        self.matcher = ThreadPoolExecutor(max_workers=1, thread_name_prefix="page-match")
        self.alignments = OrderedDict()
        self.lookup = self.lookup_id = self.warm_id = None
        self.recorded = self.map_future = self.map_timer = None
        self.target_pages = ()
        self.menus = {}
        for p in app.panes:
            c = p.canvas
            c.configure(cursor="xterm")
            c.bind("<ButtonPress-1>", lambda e, pane=p: self.press(pane, e))
            c.bind("<B1-Motion>", lambda e, pane=p: self.motion(pane, e))
            c.bind("<ButtonRelease-1>", lambda e, pane=p: self.release(pane, e))
            c.bind("<<Copy>>", lambda e, pane=p: self.copy(pane))
            c.bind("<Control-c>", lambda e, pane=p: self.copy(pane))
            c.bind("<Escape>", lambda e: self.clear())
            c.bind("<Button-3>", lambda e, pane=p: self.menu(pane, e))
            menu = tk.Menu(c, tearoff=False)
            menu.add_command(label="复制选中文字", command=lambda pane=p: self.copy(pane))
            self.menus[p] = menu

    def clear(self):
        self.cancel_gesture()
        self.source = self.start = self.end = self.revealed = None
        self.copy_when_ready = None
        self.matches.clear()
        self.target_pages = ()
        self.held = self.dragged = False
        for p in self.app.panes:
            p.marks = {}
            p.overlay_key = None
            p.tiles.clear_highlights()
            p.show_note(selection="")
            p.trim_layers()
        return "break"

    def cancel_gesture(self):
        for job in (self.job, self.edge_job):
            if job is not None:
                self.app.root.after_cancel(job)
        self.job = self.edge_job = None

    def close(self):
        self.cancel_gesture()
        for job in (self.lookup_id, self.warm_id, self.map_timer):
            if job is not None:
                self.app.root.after_cancel(job)
        self.matcher.shutdown(wait=False, cancel_futures=True)

    def prepare(self, p, q, i):
        if self.lookup is None:
            future = self.matcher.submit(prepare_alignment, p.layers[i]["text"], q.layers[i]["text"])
            self.lookup = future, p, (p.session, q.session, i)
            self.lookup_id = self.app.root.after(5, self.collect_match)

    def collect_match(self):
        future, p, key = self.lookup
        if not future.done():
            self.lookup_id = self.app.root.after(5, self.collect_match)
            return
        self.lookup = self.lookup_id = None
        if key[:2] == (p.session, self.app.other(p).session):
            self.alignments[key] = future.result()
            if len(self.alignments) > 12:
                self.alignments.popitem(last=False)
        if self.source:
            self.refresh_soon()
        self.warm_soon()

    def warm_soon(self):
        if (self.warm_id is None and self.lookup is None and self.app.sync.get()
                and self.map_future is None and self.recorded is None):
            self.warm_id = self.app.root.after(75, self.warm_visible)

    def warm_visible(self):
        self.warm_id = None
        if self.lookup or self.recorded or self.map_future or not self.app.sync.get():
            return
        if perf_counter() - self.app.last_scroll < .12:
            self.warm_soon()
            return
        p, q = self.app.driver, self.app.other(self.app.driver)
        visible = {k[0] for k in p.visible} & {k[0] for k in q.visible}
        for i in sorted(visible)[:2]:
            if i not in p.layers or i not in q.layers:
                continue
            a, b = p.layers[i]["text"], q.layers[i]["text"]
            if a and b and a != b:
                for src, dst in ((p, q), (q, p)):
                    if (src.session, dst.session, i) not in self.alignments:
                        self.prepare(src, dst, i)
                        return

    @staticmethod
    def point(p, x, y, extend=False, *, after_scroll=False):
        # Use the canvas the user can see, even with another paint waiting in Tk.
        view = p.tiles
        if not view.tops:
            return None
        px = p.canvas.canvasx(x) - view.x
        top = p.top if after_scroll else p.canvas.canvasy(0)
        py = top + max(0, min(y, p.height - 1))
        i = max(0, bisect_right(view.tops, py) - 1)
        fy = (py - view.tops[i]) / view.heights[i]
        fx = px / view.paper_width
        if not extend and not (0 <= fx <= 1 and 0 <= fy <= 1):
            return None
        return i, min(1, max(0, fx)), min(1, max(0, fy))

    def press(self, p, e):
        self.app.stop_motion()
        self.clear()
        self.app.activity += 1
        self.app.driver = p
        self.follow_match = True
        p.canvas.focus_set()
        if not p.session:
            return "break"
        if p.tiles.view is not None and p.tiles.tops is p.tops:
            shown = round(p.canvas.canvasy(0))
            if shown != p.top:
                p.place(shown)
        self.app.align()
        self.start = self.point(p, e.x, e.y)
        if self.start is not None:
            self.source = p
            self.end = self.start
            self.origin = self.pointer = (e.x, e.y)
            self.held = True
            self.refresh_soon()
        return "break"

    def motion(self, p, e):
        if p is self.source and self.held:
            self.pointer = e.x, e.y
            self.follow_match = True
            if max(abs(e.x - self.origin[0]), abs(e.y - self.origin[1])) >= 3:
                self.dragged = True
            self.end = self.point(p, e.x, e.y, extend=True)
            self.refresh_soon()
            if self.edge_job is None and not 0 <= e.y < p.height:
                self.edge_job = self.app.root.after(32, self.edge_scroll)
        return "break"

    def edge_scroll(self):
        self.edge_job = None
        p = self.source
        if not self.held or not p:
            return
        x, y = self.pointer
        outside = min(y, 0) + max(0, y - p.height + 1)
        if outside:
            old_top = p.top
            self.app.move_by(p, min(52, max(-52, outside)))
            if old_top != p.top:
                self.follow_match = True
                self.end = self.point(p, x, y, extend=True, after_scroll=True)
                self.refresh_soon()
                self.edge_job = self.app.root.after(32, self.edge_scroll)

    def release(self, p, e):
        self.motion(p, e)
        self.held = False
        if self.edge_job is not None:
            self.app.root.after_cancel(self.edge_job)
            self.edge_job = None
        return "break"

    def refresh_soon(self):
        if self.job is None:
            self.job = self.app.root.after_idle(self.refresh)

    def pages_for(self, p):
        if not self.source or not self.start or not self.end:
            return ()
        if p is not self.source and not self.app.sync.get():
            return ()
        if p is not self.source and (self.recorded or self.map_future):
            return self.target_pages
        lo, hi = sorted((self.start[0], self.end[0]))
        return range(lo, min(hi + 1, len(p.sizes)))

    def text_ready(self, p, index):
        if index in self.pages_for(p):
            self.refresh_soon()
        self.warm_soon()

    def sync_changed(self):
        self.revealed = None
        self.follow_match = False
        self.copy_when_ready = None
        if self.source:
            self.refresh_soon()
        self.warm_soon()

    def document_changed(self, pane):
        self.alignments.clear()
        self.find_recorded_map()
        if self.source is pane or self.source is None:
            self.clear()
            return
        # Replacing the other file invalidates its matches, not the text the
        # reader selected while waiting for the new document to load.
        self.matches.clear()
        self.revealed = None
        if self.copy_when_ready is pane:
            self.copy_when_ready = None
        self.set_marks(pane, {}, "")
        pane.tiles.clear_highlights()
        self.refresh_soon()

    def find_recorded_map(self):
        if self.map_timer is not None:
            self.app.root.after_cancel(self.map_timer)
        if self.map_future is not None:
            self.map_future.cancel()
        self.map_timer = self.map_future = self.recorded = None
        self.target_pages = ()
        self.app.update_hint()
        if all(p.session for p in self.app.panes):
            paths = tuple(p.session.path for p in self.app.panes)
            counts = tuple(len(p.sizes) for p in self.app.panes)
            self.map_future = self.matcher.submit(load_pair, paths, counts)
            self.map_timer = self.app.root.after(10, self.collect_recorded_map)

    def collect_recorded_map(self):
        if not self.map_future.done():
            self.map_timer = self.app.root.after(16, self.collect_recorded_map)
            return
        self.recorded = self.map_future.result()
        self.map_future = self.map_timer = None
        self.matches.clear()
        self.app.update_hint()
        if self.source:
            self.refresh_soon()
        self.warm_soon()

    def navigated(self):
        # Text may arrive after a jump. It can complete a highlight, but must
        # not take the reader back to a page they have already left.
        self.follow_match = False

    def refresh(self):
        self.job = None
        p = self.source
        if not p or self.start is None or self.end is None:
            return
        q = self.app.other(p)
        first, x, y = self.start
        last, ex, ey = self.end
        if first not in p.layers or last not in p.layers:
            p.schedule()
            return
        begin = hit_test(p.layers[first], x, y)
        if begin is None:
            no_text = not p.layers[first]["text"]
            self.clear()
            if no_text:
                p.show_note(selection="此页没有可选择的文字", index=first)
            return
        finish = hit_test(p.layers[last], ex, ey, nearest=True)
        if not self.dragged:
            a, b = word_at(p.layers[first]["text"], begin)
            start, stop = (first, a), (first, b)
        else:
            # Dragging over an image-only page still selects the intervening text pages.
            end_point = (last, 0 if finish is None else finish)
            start, stop = sorted(((first, begin), end_point))
            stop = (stop[0], stop[1] + 1)
        local, other = {}, {}
        target_notes = {}
        linked = self.app.sync.get() and bool(q.sizes)
        for i in range(start[0], stop[0] + 1):
            if i not in p.layers:
                continue
            src = p.layers[i]
            a = start[1] if i == start[0] else 0
            b = min(stop[1], len(src["text"])) if i == stop[0] else len(src["text"])
            if b <= a or not src["text"][a:b].strip():
                continue
            local[i] = ((a, b),)
            if not linked or self.recorded or self.map_future:
                continue
            if i >= len(q.sizes):
                target_notes[i] = "此文档没有对应页"
            elif i in q.layers:
                dst = q.layers[i]
                cached = self.matches.get(i)
                if not dst["text"]:
                    matches = ()
                elif cached is not None and cached[:2] == (a, b):
                    matches = cached[2]
                else:
                    pair = p.session, q.session, i
                    alignment = self.alignments.get(pair)
                    if alignment is None and src["text"] != dst["text"]:
                        self.prepare(p, q, i)
                        target_notes[i] = "正在定位对应文字…"
                        continue
                    if alignment is not None:
                        self.alignments.move_to_end(pair)
                    matches = match_selection_ranges(src, dst, a, b, alignment=alignment)
                    self.matches[i] = a, b, matches
                if matches:
                    other[i] = tuple((lo, hi) for lo, hi, _ in matches)
                    kinds = {kind for _, _, kind in matches}
                    if "approximate" in kinds:
                        target_notes[i] = "近似对应句段"
                    elif len(matches) > 1:
                        target_notes[i] = f"{len(matches)} 处对应文字"
                    else:
                        target_notes[i] = {"exact": "对应文字", "lexical": "对应词语"}.get(matches[0][2], "对应句段")
                else:
                    target_notes[i] = "未找到对应内容" if dst["text"] else "此页没有可选择的文字"
            else:
                target_notes[i] = "正在定位对应文字…"
        focus_page = last
        focus_span = None
        forward = self.dragged and (last, finish or 0) > (first, begin)
        note = target_notes.get(last, "")
        if linked and self.recorded:
            side = int(self.app.panes[self.recorded.source_pane] is not p)
            chosen, partial = self.recorded.select(side, local, p.layers)
            self.target_pages, other, missed = self.recorded.targets(1 - side, chosen, q.layers)
            if other:
                focus = self.recorded.focus(side, chosen, last, finish or 0, forward, other)
                if focus:
                    focus_page, focus_span = focus
                elif focus_page not in other:
                    focus_page = max(other) if forward else min(other)
            if any(i not in q.layers for i in self.target_pages):
                note = "正在定位翻译标记…"
            elif missed:
                note = "部分翻译标记未能定位" if other else "翻译标记未能定位"
            elif other:
                if partial:
                    note = "部分选区有翻译标记"
                else:
                    note = ("翻译标记 · 词语" if all(self.recorded.records[i][0] == "phrase" for i in chosen)
                            else "翻译标记 · 句段")
            else:
                note = "此选区没有翻译标记"
        self.set_marks(p, local, "")
        self.set_marks(q, other, note, focus_page if other or not self.recorded else None)
        p.schedule()
        if linked:
            q.schedule()
        if self.follow_match and focus_page in other:
            span = focus_span or other[focus_page][-1 if forward else 0]
            signature = (q, focus_page, span)
            if signature != self.revealed and self.reveal(q, focus_page, span, forward):
                self.revealed = signature
        self.finish_copy()

    @staticmethod
    def set_marks(p, marks, note, index=None):
        if p.marks != marks:
            p.marks = marks
            p.overlay_key = None
            p.schedule()
        p.show_note(selection=note, index=index)

    def reveal(self, p, i, span, forward):
        rects = selection_rects(p.layers[i], *span)
        if not rects:
            return True
        r = rects[-1 if forward else 0]
        y0, y1 = (p.tops[i] + r[k] * p.heights[i] for k in (1, 3))
        if self.recorded and i != self.end[0]:
            # A recorded translation can live several physical pages away.
            # Leave the source under the mouse and reveal only its counterpart.
            p.show_note(page="")
            if y0 < p.top or y1 > p.top + p.height:
                p.place(max(p.page_y(i), min(y0 - 8, y1 + 8 - p.height)))
        elif y0 < p.top or y1 > p.top + p.height:
            # A drag must keep the glyph under the pointer stationary. On release
            # move the shared viewport just enough to show the corresponding line.
            if self.held:
                return False
            source = self.source
            start = max(p.page_y(i), y1 + 8 - p.height)
            stop = max(start, y0 - 8)
            source_y = source.tops[i] + self.end[2] * source.heights[i]
            both_start = max(start, source_y + 8 - source.height)
            both_stop = min(stop, source_y - 8)
            if both_start <= both_stop:
                start, stop = both_start, both_stop
            source.place(min(stop, max(start, source.top)))
            self.app.driver = source
            self.app.align()
        x = max(16, (p.width - p.paper_width) // 2) + r[0] * p.paper_width
        if x < p.left or x > p.left + p.width - 12:
            p.left = min(p.max_x, max(0, round(x - 16)))
            p.schedule()
        return True

    def draw(self, p):
        view = p.tiles
        if not p.marks:
            view.clear_highlights()
            return
        ready = tuple(k for k in view.visible if k[0] in p.marks and k in view.images)
        spans = tuple((i, p.marks[i]) for i in sorted({k[0] for k in ready}) if i in p.layers)
        rgb = (190, 222, 252) if p is self.source else (184, 235, 216)
        key = (spans, ready, view.x, view.paper_width, id(view.tops), rgb)
        if key == p.overlay_key:
            return
        p.overlay_key = key
        boxes = {}
        for i, ranges in spans:
            w, h = view.paper_width, view.heights[i]
            boxes[i] = [(round(x0*w), round(y0*h), round(x1*w), round(y1*h))
                        for lo, hi in ranges for x0, y0, x1, y1 in selection_rects(p.layers[i], lo, hi)]
        view.highlight(boxes, (k for k in ready if k[0] in boxes), rgb)

    def copy(self, p):
        if self.source and (p is self.source or self.app.sync.get()):
            self.copy_when_ready = p
            if self.job is not None:
                self.app.root.after_cancel(self.job)
            self.refresh()
        return "break"

    def finish_copy(self):
        p = self.copy_when_ready
        if p is None:
            return
        for pane in {self.source, p}:
            if any(i not in pane.layers for i in self.pages_for(pane)):
                pane.schedule()
                return
        if p is not self.source and self.map_future:
            return
        if p is not self.source and not self.recorded:
            for i, (span,) in self.source.marks.items():
                if i in p.layers and p.layers[i]["text"] and self.matches.get(i, ())[:2] != span:
                    return
        self.copy_when_ready = None
        text = p.selected_text()
        if text:
            p.canvas.clipboard_clear()
            p.canvas.clipboard_append(text)

    def menu(self, p, e):
        if p.marks:
            menu = self.menus[p]
            try:
                menu.tk_popup(e.x_root, e.y_root)
            finally:
                menu.grab_release()
        return "break"
