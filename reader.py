"""离线双语文献阅读器。运行 start.cmd，分别选择原文和已有译文。"""
from bisect import bisect_right
from collections import OrderedDict
import math
import multiprocessing as mp
from pathlib import Path
import sys
import tempfile
from time import perf_counter
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from render_worker import serve
from tile_view import TileView
from selection import Selection
from document_tabs import DocumentTabs


PAPER, DESK, INK, MUTED = "#ffffff", "#e9edf0", "#18323b", "#4e656b"
TEAL, LINE = "#126660", "#ccd6d6"
FONT = "Microsoft YaHei UI"
GAP, BAND = 16, 448
ZOOMS = {"适合栏宽": 1.0, "75%": .75, "100%": 1.0, "125%": 1.25, "150%": 1.5, "200%": 2.0}
MIN_ZOOM, MAX_ZOOM = .25, 4.0


class ChildPipe:
    """Transfer a Windows pipe directly into the renderer during spawn."""
    def __init__(self, pipe):
        self.pipe = pipe

    def __reduce__(self):
        from multiprocessing.context import get_spawning_popen
        # The usual Pipe reducer leaves a duplicate in the parent until the
        # child unpickles it. A cancelled startup would never collect that handle.
        handle = get_spawning_popen().duplicate_for_child(self.pipe.fileno())
        return type(self.pipe), (handle,)


class Session:
    def __init__(self, path):
        self.path = Path(path)
        self.pipe, child = mp.Pipe()
        self.workdir = None
        try:
            args = (ChildPipe(child) if sys.platform == "win32" else child, str(path))
            if self.path.suffix.lower() in {".docx", ".doc"}:
                self.workdir = tempfile.TemporaryDirectory(prefix="paper_reader_", ignore_cleanup_errors=True)
                args += (self.workdir.name,)
            self.process = mp.Process(target=serve, args=args, daemon=True)
            self.process.start()
        except Exception:
            self.pipe.close()
            if self.workdir:
                self.workdir.cleanup()
            raise
        finally:
            child.close()

    def close(self):
        self.pipe.close()
        if self.process.is_alive():
            self.process.terminate()
        self.process.join(.35)
        if not self.process.is_alive():
            self.process.close()
        if self.workdir:
            self.workdir.cleanup()


class Pane:
    def __init__(self, app, parent, role):
        self.app, self.role = app, role
        self.session = self.pending = self.request = self.paint_id = None
        self.sizes, self.tops, self.heights = [], [], []
        self.layout_sizes = self.layout_anchor = None
        self.sheet_heights = []
        self.layout_heights = self.partner_heights = None
        self.layers = OrderedDict()
        self.marks = {}
        self.overlay_key = None
        self.empty_shown = False
        self.left = self.top = self.max_y = self.max_x = 0
        self.width = self.height = self.paper_width = 1
        self.zoom = 1.0
        self.frame = tk.Frame(parent, bg=PAPER, bd=0)
        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(1, weight=1)
        head = tk.Frame(self.frame, bg=PAPER, padx=14, pady=10)
        head.grid(row=0, column=0, columnspan=2, sticky="ew")
        head.columnconfigure(1, weight=1)
        tk.Label(head, text=role, bg=PAPER, fg=TEAL, font=(FONT, 11, "bold")).grid(row=0, column=0)
        self.name = tk.StringVar(value="")
        tk.Label(head, textvariable=self.name, anchor="w", width=1, bg=PAPER, fg=INK,
                 font=(FONT, 10)).grid(row=0, column=1, sticky="ew", padx=10)
        ttk.Button(head, text="打开文件…", command=self.choose).grid(row=0, column=2)

        self.canvas = tk.Canvas(self.frame, bg=DESK, bd=0, highlightthickness=0, takefocus=True)
        self.canvas.grid(row=1, column=0, sticky="nsew")
        self.tiles = TileView(self.canvas, band=BAND)
        self.visible, self.cache = self.tiles.visible, self.tiles.cache
        self.vbar = ttk.Scrollbar(self.frame, orient="vertical", command=self.scroll)
        self.vbar.grid(row=1, column=1, sticky="ns")
        self.hbar = ttk.Scrollbar(self.frame, orient="horizontal", command=self.hscroll)
        self.hbar.grid(row=2, column=0, sticky="ew")
        self.hbar.state(["disabled"])
        # Handle the event before TScrollbar adds its own four-line wheel step.
        for bar in (self.vbar, self.hbar):
            bar.bind("<MouseWheel>", self.app.wheel)
        self.footer = tk.Frame(self.frame, bg=PAPER, padx=14, pady=5)
        self.footer.grid(row=3, column=0, columnspan=2, sticky="ew")
        tk.Label(self.footer, text="页码", bg=PAPER, fg=MUTED).pack(side="left")
        self.page_var = tk.StringVar(value="—")
        self.entry = ttk.Entry(self.footer, width=5, justify="center", textvariable=self.page_var)
        self.entry.pack(side="left", padx=(8, 4))
        self.total = tk.Label(self.footer, text="/  —", fg=MUTED, bg=PAPER)
        self.total.pack(side="left")
        self.note = tk.StringVar()
        self.selection_note = self.page_note = ""
        self.note_index = None
        tk.Label(self.footer, textvariable=self.note, fg=MUTED, bg=PAPER,
                 font=(FONT, 9)).pack(side="right")
        self.entry.bind("<Return>", self.jump)
        self.entry.bind("<FocusOut>", lambda _: self.redraw())
        self.canvas.bind("<Configure>", self.resize)
        self.canvas.bind("<FocusIn>", lambda _: self.app.focus_zoom(self))
        self.canvas.bind("<Button-4>", lambda _: self.move(-60))
        self.canvas.bind("<Button-5>", lambda _: self.move(60))
        for key, ratio in (("Prior", -.9), ("Next", .9), ("space", .9)):
            self.canvas.bind("<" + key + ">", lambda _, n=ratio: self.move(n * self.height))
        for key, delta in (("Up", -44), ("Down", 44)):
            self.canvas.bind("<" + key + ">", lambda _, d=delta: self.move(d))
        self.canvas.bind("<Home>", lambda _: self.go(0))
        self.canvas.bind("<End>", lambda _: self.go(self.max_y))
        self.entry.state(["disabled"])

    def choose(self):
        path = filedialog.askopenfilename(parent=self.app.root, title="打开" + self.role,
                    filetypes=[("PDF 和 Word 文档", "*.pdf *.docx *.doc"), ("PDF", "*.pdf"),
                               ("Word", "*.docx *.doc")])
        if path:
            self.open(path)

    def open(self, path, *, keep_layout=False, replace=False):
        active = self.pending or self.session
        if not replace and active:
            if active.path == Path(path):
                self.app.show_reading()
                return
            return self.app.owner.open_path(path, self.app.panes.index(self))
        if not keep_layout:
            self.app.set_single_version(None)
        self.app.show_reading()
        self.app.stop_motion()
        self.app.activity += 1
        self.open_activity = self.app.activity
        if self.pending:
            self.pending.close()
            self.pending = None
        try:
            self.pending = Session(path)
        except (OSError, RuntimeError) as exc:
            self.error(str(exc))
            return
        self.name.set("正在打开 " + Path(path).name)
        self.app.owner.update_tab(self.app)
        self.app.wake()
        self.redraw()

    def error(self, detail):
        self.name.set(self.session.path.name if self.session else "")
        self.redraw()
        messagebox.showerror("无法显示" + self.role, detail, parent=self.app.root)

    def check(self):
        for pending in (True, False):
            session = self.pending if pending else self.session
            if not session:
                continue
            try:
                if not session.pipe.poll():
                    if session.process.is_alive():
                        continue
                    raise EOFError
                msg = session.pipe.recv()
            except (EOFError, OSError):
                msg = ("error", "文档读取进程已结束。请重新打开文件。")
            if msg[0] == "ready" and pending:
                if self.session:
                    self.session.close()
                self.session, self.pending = session, None
                self.sizes = msg[1]
                self.tiles.reset()
                self.layers.clear()
                self.request = None
                self.name.set(session.path.name)
                self.entry.state(["!disabled"])
                self.total.config(text=f"/  {len(self.sizes)}")
                self.top = self.left = 0
                self.app.relayout(reset=self)
                self.app.opened(self)
                self.app.selection.document_changed(self)
                if self.open_activity == self.app.activity and self.app.view == "reading" and self.frame.winfo_ismapped():
                    self.canvas.focus_set()
            elif msg[0] == "tile" and not pending:
                _, key, offset, data = msg
                if key == self.request:
                    self.request = None
                else:
                    self.app.more_tiles = True
                self.tiles.put(key, offset, data)
                self.schedule()
            elif msg[0] == "text" and not pending:
                _, index, data = msg
                self.request = None
                self.layers[index] = data
                self.trim_layers()
                self.app.selection.text_ready(self, index)
                self.schedule()
            elif msg[0] == "error":
                if pending:
                    self.pending = None
                else:
                    self.session = self.request = None
                    self.sizes = []
                    self.layers.clear()
                    self.tiles.reset()
                    self.entry.state(["disabled"])
                    self.page_var.set("—")
                    self.total.config(text="/  —")
                    self.app.relayout(reset=self)
                    self.app.selection.document_changed(self)
                    self.app.update_hint()
                    self.app.align()
                session.close()
                if not self.pending:
                    self.error(msg[1])

    @property
    def progress(self):
        return self.top / self.max_y if self.max_y else 0

    def resize(self, event):
        self.width, self.height = max(1, event.width), max(1, event.height)
        self.app.relayout()
        self.app.align()

    def location(self):
        """Page number (zero based) and progress within its available scroll range."""
        if not self.tops:
            return 0, 0.0
        index = max(0, bisect_right(self.tops, self.top + GAP) - 1)
        start = self.tops[index] - GAP
        stop = self.tops[index + 1] - GAP if index + 1 < len(self.tops) else self.max_y
        return index, (self.top - start) / (stop - start) if stop > start else 0.0

    def page_y(self, index, fraction=0.0):
        if index >= len(self.tops):
            return self.max_y
        start = self.tops[index] - GAP
        stop = self.tops[index + 1] - GAP if index + 1 < len(self.tops) else self.max_y
        # A position just above a page break must remain on this page after rounding.
        y = start + round((stop - start) * fraction)
        return min(y, stop - 1) if index + 1 < len(self.tops) else min(y, stop)

    def reading_anchor(self):
        if self.layout_anchor is not None:
            return self.layout_anchor
        index, _ = self.location()
        if not self.tops:
            return 0, 0.0
        # Tie the reading position to the PDF itself. Opening the other file
        # or turning off its padding should leave this line where it was.
        offset = self.top - (self.tops[index] - GAP)
        return index, offset / (self.heights[index] + GAP)

    def selected_text(self):
        return "\n\n".join(self.layers[i]["text"][a:b] for i, spans in sorted(self.marks.items())
                            if i in self.layers for a,b in spans)

    def show_note(self, *, selection=None, page=None, index=None):
        if selection is not None:
            self.selection_note = selection
            self.note_index = index
        if page is not None:
            self.page_note = page
        visible = (self.note_index is None or
                   (self.note_index < len(self.tops) and self.tops[self.note_index] < self.top + self.height
                    and self.tops[self.note_index] + self.heights[self.note_index] > self.top))
        text = self.page_note or (self.selection_note if visible else "")
        if text != self.note.get():
            self.note.set(text)

    def trim_layers(self):
        if len(self.layers) > 12:
            keep = set(self.app.selection.pages_for(self)) | {k[0] for k in self.visible}
            excess = len(self.layers) - max(12, len(keep) + 2)
            if excess > 0:
                for i in [i for i in self.layers if i not in keep][:excess]:
                    del self.layers[i]

    def measure(self):
        width = max(32, round((self.width - GAP * 2) * self.zoom))
        if width != self.paper_width or self.layout_sizes is not self.sizes:
            self.paper_width, self.layout_sizes = width, self.sizes
            self.heights = [max(1, round(width * h / w)) for w, h in self.sizes]

    @property
    def readable_end(self):
        return max(self.tops[-1] - GAP, self.tops[-1] + self.heights[-1] + GAP - self.height)

    def layout(self, position, peer):
        partner = peer.heights if peer is not None else None
        if self.layout_heights is not self.heights or self.partner_heights is not partner:
            self.layout_heights, self.partner_heights = self.heights, partner
            self.sheet_heights = self.heights if partner is None else [
                max(h, partner[i]) if i < len(partner) else h for i, h in enumerate(self.heights)]
            y = GAP
            self.tops = []
            for h in self.sheet_heights:
                self.tops.append(y)
                y += h + GAP
        self.max_y = 0
        if self.tops:
            bottom = self.tops[-1] + self.sheet_heights[-1]
            viewport = min(self.height, peer.height) if peer is not None else self.height
            self.max_y = max(self.tops[-1] - GAP, bottom + GAP - viewport)
            if partner is not None and len(partner) > len(self.tops):
                # Keep the last shared page aligned even while the longer file
                # starts showing the next page at the foot of the viewport.
                self.max_y = bottom - 1
        self.max_x = max(0, self.paper_width + 2 * GAP - self.width) if self.sizes else 0
        self.hbar.state(["!disabled"] if self.max_x else ["disabled"])
        self.left = min(self.left, self.max_x)
        # Round from the original page fraction throughout a resize gesture.
        # Rounding the previous pixel again at every Configure event causes drift.
        self.layout_anchor = position
        if self.tops:
            i, fraction = position
            y = self.tops[i] - GAP + round(fraction * (self.heights[i] + GAP))
            self.top = min(y, self.page_y(i, 1))
        else:
            self.top = 0
        self.schedule()

    def place(self, y):
        new_top = min(self.max_y, max(0, round(y)))
        if self.top != new_top:
            self.top = new_top
            self.layout_anchor = None
            if self.selection_note and self.app.selection.source is None:
                self.show_note(selection="")
            elif self.selection_note:
                self.show_note()
            self.schedule()

    def go(self, y):
        self.app.stop_motion()
        target = min(self.max_y, max(0, round(y)))
        self.app.move_by(self, target - self.top)
        return "break"

    def move(self, delta):
        self.app.stop_motion()
        self.app.move_by(self, round(delta))
        return "break"

    def wheel(self, event):
        if event.state & 4:
            self.app.wheel_zoom(self, event)
            return "break"
        if self.app.root.focus_get() != self.canvas:
            self.canvas.focus_set()
        if event.state & 1:
            self.app.stop_motion()
            self.left = min(self.max_x, max(0, self.left - round(event.delta * .6)))
            self.schedule()
            return "break"
        self.app.roll(self, -event.delta * .6)
        return "break"

    def scroll(self, action, amount, unit=None):
        if action == "moveto":
            self.go(float(amount) * (self.max_y + self.height))
        else:
            self.move(int(amount) * (self.height * .9 if unit == "pages" else 40))

    def hscroll(self, action, amount, unit=None):
        new = (float(amount) * (self.max_x + self.width) if action == "moveto" else
               self.left + int(amount) * (self.width * .9 if unit == "pages" else 40))
        self.left = min(self.max_x, max(0, round(new)))
        self.schedule()

    def jump(self, _=None):
        if self.sizes:
            try:
                page = min(len(self.sizes), max(1, int(self.page_var.get())))
                self.go(self.tops[page - 1] - GAP)
            except ValueError:
                self.canvas.bell()
            self.canvas.focus_set()
            self.schedule()
        return "break"

    def schedule(self):
        if self.paint_id is None:
            self.paint_id = self.canvas.after_idle(self.paint)

    def paint(self):
        self.paint_id = None
        self.redraw()

    def redraw(self):
        if self.app.view != "reading":
            return
        c = self.canvas
        self.vbar.set(self.top / (self.max_y + self.height),
                      (self.top + self.height) / (self.max_y + self.height))
        self.hbar.set(self.left / (self.max_x + self.width),
                      (self.left + self.width) / (self.max_x + self.width))
        if not self.sizes:
            c.delete("empty")
            self.empty_shown = True
            text = "正在打开…" if self.pending else "在此阅读" + ("已有译文" if self.role == "译文" else "原文")
            c.create_text(self.width / 2, self.height / 2 - 13, text=text,
                          font=(FONT, 15), fill=MUTED, tags="empty")
            if not self.pending:
                c.create_text(self.width / 2, self.height / 2 + 23, text="将 PDF 或 Word 文件拖到此栏",
                              font=(FONT, 10), fill=MUTED, tags="empty")
            return
        if self.empty_shown:
            c.delete("empty")
            self.empty_shown = False
        page = str(self.location()[0] + 1)
        if self.page_var.get() != page and self.app.root.focus_get() != self.entry:
            self.page_var.set(page)
            self.app.selection.warm_soon()
        key = self.tiles.show(self.tops, self.heights, self.paper_width,
                              self.width, self.height, self.left, self.top, GAP,
                              sheet_heights=self.sheet_heights, max_y=self.max_y)
        self.app.selection.draw(self)
        if self.session and self.request is None:
            needed = self.app.selection.pages_for(self)
            text_page = next((i for i in needed if i not in self.layers), None)
            if text_page is None and key not in self.visible:
                text_page = next((k[0] for k in self.visible if k[0] not in self.layers), None)
            if text_page is not None:
                key = ("text", text_page)
        if key is not None and self.session and self.request is None:
            try:
                for item in self.tiles.requests(key):
                    self.session.pipe.send(item)
                    self.request = item
                self.app.wake()
            except (BrokenPipeError, OSError):
                pass  # check() 会处理进程退出。

    def close(self):
        if self.paint_id is not None:
            self.canvas.after_cancel(self.paint_id)
            self.paint_id = None
        for session in (self.pending, self.session):
            if session:
                session.close()
        self.pending = self.session = None


class ReadingTab:
    """A document pair owns its widgets, workers and selection independently."""
    def __init__(self, owner):
        self.owner, self.root = owner, owner.root
        root = self.root
        self.frame = tk.Frame(owner.content, bg=LINE)
        self.paths = [None, None]
        self.closed = False
        self.single_side = None
        self.version_paths = None
        self.paired_sync = True
        self.sash_fraction = .5
        self.zoom = 1.0
        self.activity = 0
        self.last_scroll = 0.0
        self.motion = self.motion_id = self.timer = None
        self.carry_pane, self.carry = None, 0.0
        self.poll_due = 0.0
        self.timer_api = None
        self.fine_timer = False
        self.fast_until = 0.0
        if sys.platform == "win32":
            import ctypes
            self.timer_api = ctypes.windll.winmm
        density = max(1, root.winfo_fpixels("1i") / 96)
        w = root.winfo_width()
        nav_bg = "#e6ebee"
        header = tk.Frame(self.frame, bg=nav_bg, padx=10, pady=5)
        header.pack(fill="x", pady=(0, 1))
        self.reading_tools = tk.Frame(header, bg=nav_bg)
        self.reading_tools.pack(side="right")
        self.zoom_var = tk.StringVar(value="适合栏宽")
        self.zoom_box = ttk.Combobox(self.reading_tools, values=list(ZOOMS), textvariable=self.zoom_var,
                                    width=9)
        self.zoom_box.grid(row=0,column=3)
        self.zoom_box.bind("<<ComboboxSelected>>", self.set_zoom)
        self.zoom_box.bind("<Return>", self.set_zoom)
        self.zoom_box.bind("<Escape>", lambda _: self.refresh_zoom())
        self.zoom_box.bind("<FocusIn>", lambda _: self.refresh_zoom())
        self.zoom_box.bind("<FocusOut>", lambda _: self.refresh_zoom())
        self.sync = tk.BooleanVar(value=True)
        self.independent_zoom = tk.BooleanVar(value=False)
        self.sync_button = ttk.Checkbutton(self.reading_tools, text="同步滚动", style="Nav.TCheckbutton",
                                          variable=self.sync, command=self.toggle)
        self.sync_button.grid(row=0,column=1,padx=16)
        self.independent_button = ttk.Checkbutton(self.reading_tools, text="左右单独调节",
                                                  style="Nav.TCheckbutton", variable=self.independent_zoom,
                                                  command=self.toggle_independent_zoom)
        self.independent_button.grid(row=0,column=2,padx=(0,12))
        self.hint = tk.Label(self.reading_tools, text="", bg=nav_bg, fg=MUTED, font=(FONT, 9))
        self.hint.grid(row=0,column=0)
        self.compare_button = ttk.Button(self.reading_tools, text="中英对照",
                                         command=lambda: self.open_versions(*self.version_paths))
        self.reading_panel = columns = tk.PanedWindow(
            self.frame, orient="horizontal", bg=LINE, borderwidth=0, opaqueresize=True,
            sashwidth=round(8 * density), sashrelief="flat", sashcursor="sb_h_double_arrow")
        columns.pack(fill="both", expand=True)
        self.panes = [Pane(self, columns, role) for role in ("原文", "译文")]
        self.driver = self.panes[0]
        self.selection = Selection(self)
        header.bind("<Configure>", lambda _: self.fit_reading_tools())
        for pane in self.panes:
            columns.add(pane.frame, width=w // 2, minsize=round(168 * density), stretch="always")
        self.wake()

    @property
    def view(self):
        return self.owner.view if self.owner.active_tab is self else "hidden"

    @property
    def library(self):
        return self.owner.library

    def show_reading(self):
        self.owner.select_tab(self)

    def set_single_version(self, side):
        """Preserve the user's split and synchronization choice around single-version reading."""
        if self.single_side == side:
            return
        if self.single_side is None:
            self.paired_sync = self.sync.get()
            panel = self.reading_panel
            if panel.winfo_width() > 1:
                self.sash_fraction = panel.sash_coord(0)[0] / panel.winfo_width()
        self.single_side = side
        for index, pane in enumerate(self.panes):
            self.reading_panel.paneconfigure(pane.frame, hide=side is not None and index != side)
        if side is None:
            self.version_paths = None
            self.compare_button.grid_remove()
            self.sync_button.grid()
            self.hint.grid()
            self.sync.set(self.paired_sync)
            self.reading_panel.sash_place(0, round(self.reading_panel.winfo_width() * self.sash_fraction), 0)
        else:
            self.driver = self.panes[side]
            self.sync_button.grid_remove()
            self.hint.grid_remove()
            self.compare_button.grid(row=0,column=1,padx=12)
            self.sync.set(False)
        self.toggle()

    def open_versions(self, english, chinese, side=None):
        self.paths = [Path(english), Path(chinese)]
        self.show_reading()
        self.set_single_version(side)
        if side is not None:
            self.version_paths = (english, chinese)
        for index, path in enumerate((english, chinese)):
            if side is not None and side != index:
                continue
            pane = self.panes[index]
            active = pane.pending or pane.session
            if active is None or active.path != Path(path):
                pane.open(path, keep_layout=True, replace=True)
        self.owner.update_tab(self)
        self.driver.canvas.focus_set()

    def wheel(self, event):
        target = self.root.winfo_containing(event.x_root, event.y_root)
        for widget in (target, event.widget):
            for pane in self.panes:
                if widget in (pane.canvas, pane.vbar, pane.hbar):
                    return pane.wheel(event)

    def opened(self, pane):
        self.paths[self.panes.index(pane)] = pane.session.path
        if self.library:
            self.library.remember(pane.session.path)
        self.owner.update_tab(self)
        if pane.open_activity == self.activity:
            self.stop_motion()
        other = self.other(pane)
        if self.single_side is not None:
            self.driver = self.panes[self.single_side]
        elif self.sync.get() and other.sizes:
            self.driver = other
            self.align()
        else:
            self.driver = pane
        self.update_hint()

    def other(self, pane):
        return self.panes[1] if pane is self.panes[0] else self.panes[0]

    def update_hint(self):
        paired = all(p.sizes for p in self.panes)
        linked = "翻译标记对照" if self.selection.recorded else "同页对照 · 拖选文字可联动"
        text = (linked if self.sync.get() else "两栏独立阅读") if paired else ""
        if self.independent_zoom.get():
            text = "左栏" if self.driver is self.panes[0] else "右栏"
        self.hint.config(text=text)
        self.fit_reading_tools()

    def fit_reading_tools(self):
        available = self.reading_tools.master.winfo_width() - 20
        button = self.compare_button if self.single_side is not None else self.sync_button
        needed = (self.zoom_box.winfo_reqwidth() + self.independent_button.winfo_reqwidth()
                  + button.winfo_reqwidth() + 44 + self.hint.winfo_reqwidth())
        if self.single_side is None and needed <= available:
            self.hint.grid()
        else:
            self.hint.grid_remove()

    def align(self):
        if self.sync.get() and all(p.sizes for p in self.panes):
            other = self.other(self.driver)
            index, _ = self.driver.location()
            other.place(self.driver.top if index < len(other.sizes) else other.readable_end)
            other.show_note(page=f"此文档没有第 {index+1} 页" if index >= len(other.sizes) else "")
            self.driver.show_note(page="")
        else:
            for p in self.panes:
                p.show_note(page="")

    def relayout(self, reset=None):
        positions = [(0, 0.0) if p is reset else p.reading_anchor() for p in self.panes]
        for p in self.panes:
            p.measure()
        paired = self.sync.get() and all(p.sizes for p in self.panes)
        for p, position in zip(self.panes, positions):
            p.layout(position, self.other(p) if paired else None)

    def move_by(self, pane, pixels):
        if not pane.sizes:
            return
        self.activity += 1
        if pixels:
            self.last_scroll = perf_counter()
        self.selection.navigated()
        changed = self.driver is not pane
        self.driver = pane
        if changed:
            self.refresh_zoom()
        pane.place(pane.top + pixels)
        self.align()

    def stop_motion(self):
        if self.motion_id is not None:
            self.root.after_cancel(self.motion_id)
        self.motion = self.motion_id = None
        self.carry_pane, self.carry = None, 0.0

    def roll(self, pane, delta):
        if not delta or not pane.sizes:
            return
        if self.carry_pane is not pane:
            self.stop_motion()
            self.carry_pane = pane
        distance = round(self.carry + delta)
        self.carry += delta - distance
        if not distance:
            return
        self.faster_timers()
        if self.motion:
            _, _, total, applied = self.motion
            rest = total - applied
            if rest * distance > 0:
                distance += rest
        if self.motion_id is not None:
            self.root.after_cancel(self.motion_id)
        # 短行程在多个画面中完成。反向滚动立即接管，触控板的零碎位移累计到整像素。
        self.motion = (pane, perf_counter() - .007, distance, 0)
        self.animate()

    def animate(self):
        self.motion_id = None
        pane, start, distance, applied = self.motion
        t = min(1.0, (perf_counter() - start) / .085)
        position = round(distance * (1 - (1 - t) ** 2))
        self.move_by(pane, position - applied)
        if position == distance:
            self.motion = None
        else:
            self.motion = (pane, start, distance, position)
            self.motion_id = self.root.after(12, self.animate)

    def toggle(self):
        self.stop_motion()
        self.relayout()
        self.align()
        self.update_hint()
        self.selection.sync_changed()

    def refresh_zoom(self):
        self.zoom = self.driver.zoom
        label = "适合栏宽" if self.zoom == 1 else f"{self.zoom * 100:g}%"
        self.zoom_var.set(label)
        self.zoom_box.state(["!invalid"])
        self.update_hint()
        return "break"

    def focus_zoom(self, pane):
        self.driver = pane
        self.refresh_zoom()

    def set_zoom(self, _=None):
        value = self.zoom_var.get().strip().replace("％", "%")
        try:
            factor = 1.0 if value == "适合栏宽" else float(value.removesuffix("%").strip()) / 100
            if not math.isfinite(factor) or not MIN_ZOOM <= factor <= MAX_ZOOM:
                raise ValueError
        except ValueError:
            self.zoom_box.state(["invalid"])
            self.hint.configure(text="请输入 25%–400%")
            self.hint.grid()
            self.root.bell()
            return "break"
        self.apply_zoom(self.driver, factor)
        return "break"

    def toggle_independent_zoom(self):
        if self.independent_zoom.get():
            self.refresh_zoom()
        else:
            self.apply_zoom(self.driver, self.driver.zoom)

    def wheel_zoom(self, pane, event):
        if not event.delta:
            return
        factor = min(MAX_ZOOM, max(MIN_ZOOM, round(pane.zoom + event.delta / 1200, 4)))
        x = min(pane.width, max(0, event.x_root - pane.canvas.winfo_rootx()))
        y = min(pane.height, max(0, event.y_root - pane.canvas.winfo_rooty()))
        self.apply_zoom(pane, factor, pointer=(x, y))
        pane.canvas.focus_set()

    def apply_zoom(self, pane, factor, pointer=None):
        self.stop_motion()
        self.selection.navigated()
        anchor = None
        if pointer is not None and pane.sizes:
            x, y = pointer
            index = min(len(pane.sizes) - 1, max(0, bisect_right(pane.tops, pane.top + y) - 1))
            paper_left = max(GAP, (pane.width - pane.paper_width) // 2)
            anchor = (index, (pane.top + y - pane.tops[index]) / pane.heights[index],
                      (pane.left + x - paper_left) / pane.paper_width)
        self.driver = pane
        for target in self.panes:
            if target is pane or not self.independent_zoom.get():
                target.zoom = factor
        self.relayout()
        if anchor is not None:
            index, fy, fx = anchor
            paper_left = max(GAP, (pane.width - pane.paper_width) // 2)
            pane.left = min(pane.max_x, max(0, round(paper_left + fx * pane.paper_width - x)))
            pane.place(pane.tops[index] + fy * pane.heights[index] - y)
        self.align()
        self.refresh_zoom()

    def wake(self):
        if self.closed:
            return
        self.faster_timers()
        if self.timer is not None:
            if self.poll_due <= perf_counter() + .007:
                return
            self.root.after_cancel(self.timer)
        self.poll_due = perf_counter() + .005
        self.timer = self.root.after(5, self.poll)

    def faster_timers(self):
        # Windows can round a 5–12 ms Tk timer to the next 15.6 ms tick.
        # Hold the finer clock only while animating or receiving page data.
        self.fast_until = perf_counter() + .14
        if self.timer_api and not self.fine_timer:
            self.fine_timer = self.timer_api.timeBeginPeriod(1) == 0

    def idle_timers(self):
        if self.fine_timer:
            self.timer_api.timeEndPeriod(1)
            self.fine_timer = False

    def poll(self):
        self.timer = None
        self.more_tiles = False
        for pane in self.panes:
            pane.check()
        if self.timer is None:
            rendering = any(p.request for p in self.panes)
            delay = 6 if rendering else 25 if any(p.pending for p in self.panes) else 180
            if self.more_tiles:
                delay = 1
            if not rendering and not self.motion and perf_counter() >= self.fast_until:
                self.idle_timers()
            self.poll_due = perf_counter() + delay / 1000
            self.timer = self.root.after(delay, self.poll)

    def close(self):
        self.closed = True
        self.stop_motion()
        self.idle_timers()
        self.selection.close()
        if self.timer is not None:
            self.root.after_cancel(self.timer)
        for pane in self.panes:
            pane.close()
        self.frame.destroy()


class Reader(DocumentTabs):
    tab_type = ReadingTab


if __name__ == "__main__":
    mp.freeze_support()
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    app = Reader(root, start_reading=any(sys.argv[1:3]))
    for pane, path in zip(app.panes, sys.argv[1:3]):
        if path:
            root.after_idle(pane.open, path)
    root.mainloop()
