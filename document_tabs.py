"""The shared library and file bar; each reading tab owns an independent view."""
from pathlib import Path
import sqlite3
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from file_drop import FileDrop
from library_store import DOCUMENT_SUFFIXES, LibraryStore
from library_view import LibraryView

PAPER, INK, MUTED, TEAL, LINE = "#ffffff", "#18323b", "#4e656b", "#126660", "#ccd6d6"
NAV = "#e6ebee"
FONT = "Microsoft YaHei UI"
FILETYPES = [("PDF 和 Word 文档", "*.pdf *.docx *.doc"), ("所有文件", "*.*")]


class DocumentTabs:
    def __init__(self, root, library_path=None, *, start_reading=False):
        self.root, self.library_path = root, library_path
        self.store = self.library = None
        self.tabs, self.active_tab = [], None
        self.view = None
        self.closed = False
        self.bar_job = None
        root.title("双语文献阅读器")
        density = max(1, root.winfo_fpixels("1i") / 96)
        w = min(round(1280 * density), root.winfo_screenwidth() - round(60 * density))
        h = min(round(840 * density), root.winfo_screenheight() - round(100 * density))
        root.geometry(f"{w}x{h}")
        root.minsize(min(w, round(760 * density)), min(h, round(480 * density)))
        root.configure(bg=LINE)
        root.option_add("*Font", (FONT, 10))
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TButton", font=(FONT, 10), background=PAPER, foreground=TEAL, padding=(10, 4))
        style.map("TButton", background=[("active", "#e2eeeb")])
        style.configure("TCheckbutton", background=PAPER, foreground=INK, font=(FONT, 10))
        style.map("TCheckbutton", background=[("active", PAPER)])
        style.configure("Nav.TCheckbutton", background=NAV, foreground=INK, font=(FONT, 10))
        style.map("Nav.TCheckbutton", background=[("active", NAV)])
        header = tk.Frame(root, bg=NAV, padx=10)
        header.pack(fill="x")
        self.library_button = self._button(header, "文献库", self.show_library)
        self.reading_button = self._button(header, "对照阅读", self.show_reading)
        self.library_button.pack(side="left", pady=(5, 0))
        self.reading_button.pack(side="left", pady=(5, 0))
        self._button(header, "打开文件…", self.choose_files).pack(side="right")

        self.file_bar = tk.Frame(root, bg=NAV, padx=8, pady=4)
        self.file_bar.pack(fill="x", pady=(0, 1))
        controls = tk.Frame(self.file_bar, bg=NAV)
        controls.pack(side="right")
        self.tab_canvas = tk.Canvas(self.file_bar, bg=NAV, bd=0, highlightthickness=0, height=36)
        self.tab_canvas.pack(side="left", fill="x", expand=True)
        self.tab_strip = tk.Frame(self.tab_canvas, bg=NAV)
        self.tab_canvas.create_window(0, 0, window=self.tab_strip, anchor="nw")
        self.tab_strip.bind("<Configure>", self._size_bar)
        self.tab_canvas.bind("<Configure>", self._size_bar)
        self.tab_canvas.bind("<MouseWheel>", self._wheel_tabs)
        for label, command in (("‹", lambda: self.tab_canvas.xview_scroll(-2, "units")),
                               ("›", lambda: self.tab_canvas.xview_scroll(2, "units")),
                               ("＋", self.choose_files), ("▾", self.list_tabs)):
            self._button(controls, label, command, padx=8).pack(side="left")
        self.tab_menu = tk.Menu(root, tearoff=False)
        self.content = tk.Frame(root, bg=LINE)
        self.content.pack(fill="both", expand=True)
        self.library_panel = tk.Frame(self.content, bg=PAPER)
        self.new_tab()
        self.load_library()
        self.show_reading() if start_reading else self.show_library()
        self.file_drop = FileDrop(root, self.files_dropped)
        self.drop_timer = root.after(100, self._poll_drop)
        root.bind("<Control-o>", lambda _: self.panes[0].choose())
        root.bind("<Control-O>", lambda _: self.panes[1].choose())
        root.bind("<Control-Key-1>", lambda _: self.show_library())
        root.bind("<Control-Key-2>", lambda _: self.show_reading())
        root.bind("<Control-w>", lambda _: self.close_tab())
        root.bind("<Control-Tab>", lambda _: self.cycle_tab(1))
        root.bind("<Control-Shift-Tab>", lambda _: self.cycle_tab(-1))
        root.bind("<MouseWheel>", lambda e: self.active_tab.wheel(e) if self.view == "reading" else None)
        root.protocol("WM_DELETE_WINDOW", self.close)

    def __getattr__(self, name):
        # Keep the public reader interface while all asynchronous work stays tab-local.
        active = self.__dict__.get("active_tab")
        if active is not None:
            return getattr(active, name)
        raise AttributeError(name)

    @staticmethod
    def _button(parent, text, command, padx=14):
        return tk.Button(parent, text=text, command=command, bg=NAV, fg=MUTED,
                         activebackground=PAPER, activeforeground=TEAL, relief="flat", bd=0,
                         highlightthickness=0, padx=padx, pady=6, font=(FONT, 10))

    def _size_bar(self, _=None):
        self.tab_canvas.configure(scrollregion=self.tab_canvas.bbox("all"),
                                  height=self.tab_strip.winfo_reqheight())
        self._reveal_tab_soon()

    def _reveal_tab_soon(self):
        # Pack computes the final offsets after a batch of new labels is laid out.
        if self.bar_job is not None:
            self.root.after_cancel(self.bar_job)
        self.bar_job = self.root.after_idle(self._reveal_active_tab)

    def _reveal_active_tab(self):
        self.bar_job = None
        if self.active_tab:
            self._see_tab(self.active_tab)

    def _wheel_tabs(self, event):
        self.tab_canvas.xview_scroll(-1 if event.delta > 0 else 1, "units")
        return "break"

    def _see_tab(self, tab):
        if tab.closed or self.closed:
            return
        width = self.tab_canvas.winfo_width()
        total = max(width, self.tab_strip.winfo_reqwidth())
        left = self.tab_canvas.canvasx(0)
        x, end = tab.tab_frame.winfo_x(), tab.tab_frame.winfo_x() + tab.tab_frame.winfo_width()
        if x < left:
            self.tab_canvas.xview_moveto(x / total)
        elif end > left + width:
            self.tab_canvas.xview_moveto(max(0, end - width) / total)

    def new_tab(self):
        tab = self.tab_type(self)
        tab.tab_frame = tk.Frame(self.tab_strip, bg=NAV)
        tab.tab_frame.pack(side="left", padx=(0, 4))
        tab.button = self._button(tab.tab_frame, "新文档", lambda: self.select_tab(tab))
        tab.button.pack(side="left", fill="y")
        tab.close_button = self._button(tab.tab_frame, "×", lambda: self.close_tab(tab), padx=7)
        tab.close_button.pack(side="left", fill="y")
        for widget in (tab.button, tab.close_button):
            widget.bind("<Button-2>", lambda _, t=tab: self.close_tab(t))
            widget.bind("<MouseWheel>", self._wheel_tabs)
        tab.title = "新文档"
        self.tabs.append(tab)
        self.select_tab(tab)
        return tab

    def select_tab(self, tab):
        if tab not in self.tabs or tab.closed:
            return
        if self.active_tab is tab and self.view == "reading":
            return
        old = self.active_tab
        if old:
            old.stop_motion()
            old.selection.cancel_gesture()
            old.selection.held = False
            old.selection.navigated()
            old.frame.pack_forget()
        self.active_tab, self.view = tab, "reading"
        self.library_panel.pack_forget()
        tab.frame.pack(fill="both", expand=True)
        self.library_button.configure(bg=NAV, fg=MUTED)
        self.reading_button.configure(bg=PAPER, fg=TEAL)
        for item in self.tabs:
            color = PAPER if item is tab else NAV
            for widget in (item.tab_frame, item.button, item.close_button):
                widget.configure(bg=color)
            item.button.configure(fg=TEAL if item is tab else MUTED)
        root_title = "双语文献阅读器" if tab.title == "新文档" else tab.title + " · 双语文献阅读器"
        self.root.title(root_title)
        tab.refresh_zoom()
        for pane in tab.panes:
            pane.schedule()
        tab.driver.canvas.focus_set()
        tab.wake()
        self._reveal_tab_soon()

    def close_tab(self, tab=None):
        tab = tab or self.active_tab
        if tab not in self.tabs:
            return "break"
        index = self.tabs.index(tab)
        was_active = tab is self.active_tab
        self.tabs.remove(tab)
        tab.close()
        tab.tab_frame.destroy()
        if was_active:
            self.active_tab = None
            if self.tabs:
                self.select_tab(self.tabs[min(index, len(self.tabs) - 1)])
            else:
                self.new_tab()
        return "break"

    def cycle_tab(self, direction):
        index = (self.tabs.index(self.active_tab) + direction) % len(self.tabs)
        self.select_tab(self.tabs[index])
        return "break"

    def list_tabs(self):
        self.tab_menu.delete(0, "end")
        for tab in self.tabs:
            prefix = "● " if tab is self.active_tab else "   "
            self.tab_menu.add_command(label=prefix + tab.title, command=lambda t=tab: self.select_tab(t))
        try:
            self.tab_menu.tk_popup(self.file_bar.winfo_rootx() + self.file_bar.winfo_width() - 240,
                                   self.file_bar.winfo_rooty() + self.file_bar.winfo_height())
        finally:
            self.tab_menu.grab_release()

    @staticmethod
    def _paths(tab):
        return tuple((p.pending or p.session).path if p.pending or p.session else tab.paths[i]
                     for i, p in enumerate(tab.panes))

    def update_tab(self, tab):
        paths = self._paths(tab)
        title = " / ".join(p.stem for p in paths if p) or "新文档"
        if self.store:
            try:
                for article in self.store.articles():
                    known = {Path(p) for p in (article.path, article.english_path, article.chinese_path) if p}
                    if set(p for p in paths if p) and all(p in known for p in paths if p):
                        title = article.title
                        break
            except (sqlite3.Error, OSError):
                pass
        tab.title = title
        tab.button.configure(text=title if len(title) <= 24 else title[:23] + "…")
        self._reveal_tab_soon()
        if tab is self.active_tab and self.view == "reading":
            self.root.title(title + " · 双语文献阅读器")

    def _empty_or_new(self):
        if not any(self._paths(self.active_tab)):
            self.show_reading()
            return self.active_tab
        return self.new_tab()

    def open_path(self, path, side=0, *, new_tab=True):
        path = Path(path)
        for tab in self.tabs:
            if self._paths(tab)[side] == path:
                self.select_tab(tab)
                if tab.single_side is not None:
                    tab.open_versions(*self._paths(tab), side=side)
                elif not (tab.panes[side].pending or tab.panes[side].session):
                    tab.panes[side].open(path, keep_layout=True, replace=True)
                return tab
        tab = self._empty_or_new() if new_tab else self.active_tab
        if not new_tab and self._paths(tab)[side]:
            tab = self._empty_or_new()
        self.select_tab(tab)
        tab.paths[side] = path
        tab.panes[side].open(path, replace=True)
        return tab

    def open_versions(self, english, chinese, side=None):
        paths = Path(english), Path(chinese)
        tab = next((t for t in self.tabs if self._paths(t) == paths), None) or self._empty_or_new()
        self.select_tab(tab)
        tab.open_versions(*paths, side=side)
        return tab

    def choose_files(self):
        paths = filedialog.askopenfilenames(parent=self.root, title="打开 PDF 或 Word", filetypes=FILETYPES)
        for path in paths:
            self.open_path(path)

    def load_library(self):
        for child in self.library_panel.winfo_children():
            child.destroy()
        try:
            self.store = LibraryStore(self.library_path)
            self.library = LibraryView(self.library_panel, self.store, self.open_path, self.open_versions)
            self.library.pack(fill="both", expand=True)
        except (sqlite3.Error, OSError) as exc:
            if self.store:
                self.store.close()
            self.store = self.library = None
            tk.Label(self.library_panel, text="暂时无法打开文献库", bg=PAPER, fg=INK,
                     font=(FONT, 13, "bold")).pack(pady=(48, 8))
            tk.Label(self.library_panel, text=str(exc), bg=PAPER, fg=MUTED).pack()
            ttk.Button(self.library_panel, text="重试", command=self.load_library).pack(pady=12)

    def show_library(self):
        if self.view == "library":
            return
        self.view = "library"
        self.active_tab.stop_motion()
        self.active_tab.selection.cancel_gesture()
        self.active_tab.selection.held = False
        self.active_tab.selection.navigated()
        self.active_tab.frame.pack_forget()
        self.library_panel.pack(fill="both", expand=True)
        self.library_button.configure(bg=PAPER, fg=TEAL)
        self.reading_button.configure(bg=NAV, fg=MUTED)
        self.root.title("文献库 · 双语文献阅读器")
        if self.library:
            self.library.refresh()
            self.library.table.focus_set()

    def show_reading(self):
        self.select_tab(self.active_tab)

    def files_dropped(self, paths, x_root, y_root):
        files = tuple(dict.fromkeys(Path(path) for path in paths))
        docs = [p for p in files if p.suffix.lower() in DOCUMENT_SUFFIXES]
        sidecars = {p.with_suffix(".alignment.json") for p in docs if p.suffix.lower() == ".pdf"}
        if not docs:
            messagebox.showwarning("无法添加文件", "请从文件资源管理器拖入 PDF、DOCX 或 DOC 文件。", parent=self.root)
            return
        hit = self.root.winfo_containing(x_root, y_root)
        in_library = hit is self.library_button or (self.view == "library" and hit is not self.reading_button)
        if in_library:
            if not self.library:
                messagebox.showwarning("文献库暂时不可用", "请在文献库中点击“重试”后再添加文件。", parent=self.root)
                return
            if self.view == "library":
                self.library.select_drop_folder(x_root, y_root)
            else:
                self.show_library()
            self.library.import_paths([p for p in files if p not in sidecars])
            return
        opening = [p for p in docs if p.is_file()]
        skipped = [p for p in files if p not in sidecars and p not in opening]
        if len(opening) == 2:
            self.open_versions(*opening)
        elif len(opening) == 1:
            right = self.panes[1].frame
            side = (self.single_side if self.view == "reading" and self.single_side is not None
                    else int(self.view == "reading" and x_root >= right.winfo_rootx()))
            self.open_path(opening[0], side, new_tab=False)
        else:
            for path in opening:
                self.open_path(path)
        if skipped:
            names = "、".join(p.name for p in skipped[:3])
            messagebox.showwarning("部分文件未打开", f"已跳过 {len(skipped)} 项（{names}）。请选择可读取的 PDF 或 Word 文件。",
                                   parent=self.root)

    def _poll_drop(self):
        self.file_drop.drain()
        if not self.closed:
            self.drop_timer = self.root.after(100, self._poll_drop)

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.bar_job is not None:
            self.root.after_cancel(self.bar_job)
        self.file_drop.close()
        self.root.after_cancel(self.drop_timer)
        for tab in self.tabs:
            tab.close()
        if self.library:
            self.library.close()
        if self.store:
            self.store.close()
        self.root.destroy()
