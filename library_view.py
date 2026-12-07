"""Browse local documents and choose a reading pane from the library."""
from concurrent.futures import Future
from pathlib import Path
from queue import Empty, Queue
import sqlite3
from threading import Event, Thread
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk


PAPER, SIDEBAR, LINE = "#ffffff", "#f5f7f8", "#dce3e5"
INK, MUTED, ACCENT = "#203239", "#5c6e76", "#176761"
FONT = "Microsoft YaHei UI"
TYPES = [("PDF 和 Word 文档", "*.pdf *.docx *.doc"), ("PDF", "*.pdf"),
         ("Word", "*.docx *.doc")]


class LibraryView(tk.Frame):
    def __init__(self, parent, store, open_path, open_versions):
        super().__init__(parent, bg=LINE)
        self.store, self.open_path, self.open_versions = store, open_path, open_versions
        self.scale = max(1, self.winfo_fpixels("1i") / 96)
        self.items, self.folders = {}, {}
        self.folder = None
        self.query = tk.StringVar(self)
        self.heading = tk.StringVar(self, "全部文献")
        self.detail_title = tk.StringVar(self)
        self.count = tk.StringVar(self)
        self.sort_field, self.descending = None, False
        self.pending = self.importing = 0
        self.import_errors = []
        self.silent_paths = set()
        self.tasks, self.results = Queue(), Queue()
        self.summary_key = self.summary_future = None
        self.timer = self.search_timer = self.watch_timer = None
        self.stopped = Event()
        self._styles()
        self.icons = self._icons()
        self.rowconfigure(0, weight=1)
        self.columnconfigure(1, weight=1)
        self._navigation()
        self._article_list()
        self._details()
        self.menu = tk.Menu(self, tearoff=False)
        self.folder_menu = tk.Menu(self.menu, tearoff=False)
        self.nav_menu = tk.Menu(self, tearoff=False)
        self.folder_tree.bind("<Button-3>",self._folder_popup)
        self.query.trace_add("write", self._search_changed)
        self.bind("<Configure>", self._resize)
        self.bind("<Map>", lambda _e: self._report_errors())
        self.refresh()
        self.worker = Thread(target=self._imports, daemon=True, name="library-import")
        self.worker.start()
        self.watch_timer = self.after(1200, self._watch)

    def px(self, value):
        return round(value * self.scale)

    def _styles(self):
        style = ttk.Style(self)
        for name, bg in (("Catalog.Treeview", PAPER), ("CatalogNav.Treeview", SIDEBAR)):
            style.configure(name, background=bg, fieldbackground=bg, foreground=INK,
                            borderwidth=0, relief="flat", font=(FONT, 10), rowheight=self.px(32))
            style.map(name, background=[("selected", "#dcece9")], foreground=[("selected", "#144b46")])
            style.layout(name, [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure("Catalog.Treeview.Heading", background="#f4f6f7", foreground=MUTED,
                        font=(FONT, 9), padding=(self.px(6), self.px(5)), relief="flat")
        style.map("Catalog.Treeview.Heading", background=[("active", "#e9eff0")])
        style.layout("Catalog.Treeview.Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
            ("Treeitem.image", {"side": "left", "sticky": "w"}), ("Treeitem.text", {"side": "left", "sticky": "w"})]})])
        style.configure("CatalogAdd.TButton", foreground=PAPER, background=ACCENT, borderwidth=0,
                        font=(FONT, 10), padding=(self.px(11), self.px(5)))
        style.map("CatalogAdd.TButton", background=[("active", "#10554f")], foreground=[("active", PAPER)])

    def _icons(self):
        # Small Tk images stay transparent on both highlighted and ordinary rows.
        def make(parts):
            image = tk.PhotoImage(master=self, width=self.px(22), height=self.px(18))
            for color, bounds in parts:
                image.put(color, to=tuple(self.px(v) for v in bounds))
            return image
        icons = {
            "all": make([("#407872", (2,3,5,16)), ("#75a59d", (6,2,9,16)),
                         ("#407872", (10,4,13,16)), ("#a5c8c1", (14,3,16,16))]),
            "folder": make([("#c9943e", (1,3,8,6)), ("#d2a454", (1,5,17,15)),
                            ("#e4bc70", (2,7,16,14))]),
            "unfiled": make([("#899da3", (2,5,16,15)), (SIDEBAR, (3,6,15,11)),
                             ("#899da3", (6,10,12,12))]),
        }
        for kind, color in (("PDF", "#b65950"), ("WORD", "#507ba4")):
            icons[kind] = make([(color, (3,2,14,16)), (PAPER, (4,3,13,15)),
                                (color, (3,8,15,12)), (color, (6,5,11,6))])
        return icons

    def _navigation(self):
        self.sidebar = tk.Frame(self, bg=SIDEBAR, width=self.px(185))
        self.sidebar.grid(row=0, column=0, sticky="nsew", padx=(0,1))
        self.sidebar.grid_propagate(False)
        self.sidebar.columnconfigure(0, weight=1)
        self.sidebar.rowconfigure(2, weight=1)
        bar = tk.Frame(self.sidebar, bg=SIDEBAR)
        bar.grid(row=0, column=0, sticky="ew", padx=self.px(12), pady=self.px(12))
        tk.Label(bar, text="分类", bg=SIDEBAR, fg=MUTED, font=(FONT,10,"bold")).pack(side="left")
        tk.Button(bar, text="新建分类", command=self.new_collection, relief="flat", bd=0,
                  bg=SIDEBAR, activebackground="#e0e9e8", fg=ACCENT, font=(FONT,9),
                  cursor="hand2").pack(side="right")
        tk.Frame(self.sidebar, bg=LINE, height=1).grid(row=1, column=0, sticky="ew")
        tree_frame = tk.Frame(self.sidebar, bg=SIDEBAR)
        tree_frame.grid(row=2, column=0, sticky="nsew", pady=(self.px(6),0))
        self.folder_tree = ttk.Treeview(tree_frame, show="tree", style="CatalogNav.Treeview",
                                       selectmode="browse", height=4)
        self.folder_tree.column("#0", width=self.px(145), minwidth=self.px(60))
        scroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.folder_tree.yview)
        self.folder_tree.configure(yscrollcommand=lambda a,b: self._scrollbar(scroll,a,b))
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        self.folder_tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.folder_tree.insert("", "end", iid="all", text="我的文库", image=self.icons["all"], open=True)
        self.folder_tree.insert("all", "end", iid="unfiled", text="未分类", image=self.icons["unfiled"])
        self.folder_tree.selection_set("all")
        self.folder_tree.bind("<<TreeviewSelect>>", self._folder_changed)

    @staticmethod
    def _scrollbar(bar, a, b):
        bar.set(a,b)
        if float(a) <= 0 and float(b) >= 1:
            bar.grid_remove()
        else:
            bar.grid()

    def _article_list(self):
        center = tk.Frame(self, bg=PAPER)
        center.grid(row=0, column=1, sticky="nsew")
        center.rowconfigure(2, weight=1)
        center.columnconfigure(0, weight=1)
        bar = tk.Frame(center, bg=PAPER)
        bar.grid(row=0, column=0, sticky="ew", padx=self.px(14), pady=self.px(11))
        bar.columnconfigure(1, weight=1)
        ttk.Button(bar, text="添加文件…", style="CatalogAdd.TButton", command=self.add_files).grid(row=0,column=0)
        box = tk.Frame(bar, bg=PAPER, highlightbackground="#c2ced0", highlightthickness=1)
        box.grid(row=0,column=1,sticky="ew",padx=(self.px(14),0))
        lens = tk.Canvas(box, bg=PAPER, width=self.px(28), height=self.px(27), highlightthickness=0)
        lens.pack(side="left")
        lens.create_oval(self.px(7),self.px(7),self.px(16),self.px(16),outline=MUTED,width=self.px(1))
        lens.create_line(self.px(15),self.px(15),self.px(20),self.px(20),fill=MUTED,width=self.px(2))
        self.search = tk.Entry(box, textvariable=self.query, width=10, font=(FONT,10),
                               bg=PAPER, fg=INK, bd=0, highlightthickness=0)
        self.search.pack(side="left",fill="x",expand=True,ipady=self.px(2))
        self.placeholder = tk.Label(self.search,text="搜索标题、作者或文件名",font=(FONT,9),bg=PAPER,fg=MUTED)
        self.placeholder.place(x=1,rely=.5,anchor="w")
        for widget in (lens,self.placeholder):
            widget.bind("<Button-1>",lambda _e: self.search.focus_set())
        self.search.bind("<FocusIn>",lambda _e: self.placeholder.place_forget())
        self.search.bind("<FocusOut>",lambda _e: self._placeholder())
        self.search.bind("<Escape>",lambda _e: self.query.set(""))
        info = tk.Frame(center,bg=PAPER)
        info.grid(row=1,column=0,sticky="ew",padx=self.px(15),pady=(self.px(3), self.px(9)))
        tk.Label(info,textvariable=self.heading,bg=PAPER,fg=INK,font=(FONT,13,"bold")).pack(side="left")
        tk.Label(info,textvariable=self.count,bg=PAPER,fg=MUTED,font=(FONT,9)).pack(side="right")
        body = tk.Frame(center,bg=PAPER)
        body.grid(row=2,column=0,sticky="nsew")
        body.rowconfigure(0,weight=1)
        body.columnconfigure(0,weight=1)
        self.table = ttk.Treeview(body,columns=("edition","author","year"),selectmode="browse",
                                  style="Catalog.Treeview",show="tree headings",height=4)
        for col,label,field,width in (("#0","标题","title",280),("edition","版本",None,78),
                                      ("author","作者","author",116),("year","年份","year",62)):
            self.table.heading(col,text=label,anchor="w")
            if field:
                self.table.heading(col,command=lambda f=field: self._sort(f))
            self.table.column(col,anchor="w",width=self.px(width),minwidth=self.px(35),stretch=col=="#0")
        self.table.grid(row=0,column=0,sticky="nsew")
        scroll = ttk.Scrollbar(body,orient="vertical",command=self.table.yview)
        scroll.grid(row=0,column=1,sticky="ns")
        self.table.configure(yscrollcommand=lambda a,b: self._scrollbar(scroll,a,b))
        self.table.bind("<<TreeviewSelect>>",lambda _e: self._update_details())
        self.table.bind("<Double-Button-1>",self._double_click)
        self.table.bind("<Return>",lambda _e: self._open_default())
        self.table.bind("<Button-3>",self._popup)
        self.empty = tk.Frame(body,bg=PAPER)
        self.empty_title = tk.Label(self.empty,bg=PAPER,fg=INK,font=(FONT,12,"bold"))
        self.empty_title.pack()
        self.empty_note = tk.Label(self.empty,bg=PAPER,fg=MUTED,font=(FONT,9))
        self.empty_note.pack(pady=(self.px(5),0))
        for widget in (self.empty,self.empty_title,self.empty_note):
            widget.bind("<Double-Button-1>",lambda _e: self._open_local(0))
            widget.bind("<Button-3>",self._popup_blank)

    def _details(self):
        self.details = tk.Frame(self,bg=SIDEBAR,width=self.px(245))
        self.details.grid(row=0,column=2,sticky="nsew",padx=(1,0))
        self.details.pack_propagate(False)
        opts = dict(anchor="w",justify="left",bg=SIDEBAR)
        tk.Label(self.details,text="条目信息",fg=MUTED,font=(FONT,10,"bold"),**opts).pack(
            fill="x",padx=self.px(15),pady=self.px(13))
        tk.Frame(self.details,bg=LINE,height=1).pack(fill="x")
        self.no_details = tk.Label(self.details,text="选择文献以查看信息",fg=MUTED,font=(FONT,9),**opts)
        self.detail_area = tk.Frame(self.details,bg=SIDEBAR)
        self.detail_area.columnconfigure(0,weight=1)
        self.detail_area.rowconfigure(0,weight=1)
        self.detail_canvas = tk.Canvas(self.detail_area,bg=SIDEBAR,highlightthickness=0,bd=0,
                                       width=1,height=1,yscrollincrement=self.px(18))
        self.detail_canvas.grid(row=0,column=0,sticky="nsew")
        scroll = ttk.Scrollbar(self.detail_area,orient="vertical",command=self.detail_canvas.yview)
        scroll.grid(row=0,column=1,sticky="ns")
        self.detail_canvas.configure(yscrollcommand=lambda a,b: self._scrollbar(scroll,a,b))
        self.detail_body = tk.Frame(self.detail_canvas,bg=SIDEBAR,padx=self.px(15),pady=self.px(16))
        self.detail_window = self.detail_canvas.create_window(0,0,anchor="nw",window=self.detail_body)
        self.detail_heading = tk.Label(self.detail_body,textvariable=self.detail_title,
                                      fg=INK,font=(FONT,12,"bold"),**opts)
        self.detail_heading.pack(anchor="w",fill="x",pady=(0,self.px(16)))
        self.fields = {}
        for key in ("内容简介","作者","年份","文件类型","分类","文件位置"):
            tk.Label(self.detail_body,text=key,fg=MUTED,font=(FONT,9),**opts).pack(fill="x")
            label = tk.Label(self.detail_body,fg=INK,font=(FONT,10),**opts)
            label.pack(fill="x",pady=(1,self.px(11)))
            self.fields[key] = label
        self.detail_canvas.bind("<Configure>",self._detail_resize)
        self.detail_body.bind("<Configure>",lambda _e: self.detail_canvas.configure(
            scrollregion=self.detail_canvas.bbox(self.detail_window)))
        for widget in (self.detail_canvas,self.detail_body,*self.detail_body.winfo_children()):
            widget.bind("<MouseWheel>",self._detail_wheel)

    def _detail_resize(self,e):
        self.detail_canvas.itemconfigure(self.detail_window,width=e.width)
        for label in (self.detail_heading,*self.fields.values()):
            label.configure(wraplength=max(1,e.width - self.px(30) - 4))

    def _detail_wheel(self,e):
        if e.delta:
            steps = max(1,round(abs(e.delta) / 120)) * (-1 if e.delta > 0 else 1)
            self.detail_canvas.yview_scroll(steps * 3,"units")
        return "break"

    def _resize(self, e):
        if e.widget is not self or e.width < self.px(150):
            return
        left = max(self.px(145), min(self.px(202), round(e.width*.17)))
        right = max(self.px(167), min(self.px(285), round(e.width*.22)))
        self.sidebar.configure(width=left)
        self.details.configure(width=right)
        columns = ("edition","author","year") if e.width-left-right >= self.px(525) else ("edition","year")
        self.table.configure(displaycolumns=columns)

    def _placeholder(self):
        if self.query.get() or self.focus_get() is self.search:
            self.placeholder.place_forget()
        else:
            self.placeholder.place(x=1,rely=.5,anchor="w")

    def _search_changed(self,*_):
        self._placeholder()
        if self.search_timer is not None:
            self.after_cancel(self.search_timer)
        self.search_timer = self.after(110,self._search_now)

    def _search_now(self):
        self.search_timer = None
        self._refresh_list()

    def _sort(self,field):
        self.descending = self.sort_field == field and not self.descending
        self.sort_field = field
        self._refresh_list()

    def active_collection(self):
        return self.folder

    def _folder_changed(self,_e):
        chosen = self.folder_tree.selection()
        if not chosen:
            return
        iid = chosen[0]
        folder = None if iid == "all" else 0 if iid == "unfiled" else int(iid[1:])
        if folder != self.folder:
            self.folder = folder
            self._refresh_list()

    def refresh(self):
        self.revision = self.store.revision()
        self.folders = dict(self.store.collections())
        tree = self.folder_tree
        for child in tree.get_children("all"):
            if child != "unfiled" and int(child[1:]) not in self.folders:
                tree.delete(child)
        for index,(folder,name) in enumerate(self.folders.items(),1):
            iid = f"c{folder}"
            if tree.exists(iid):
                tree.item(iid,text=name)
                tree.move(iid,"all",index)
            else:
                tree.insert("all",index,iid=iid,text=name,image=self.icons["folder"])
        if self.folder and self.folder not in self.folders:
            self.folder = None
            tree.selection_set("all")
        self._refresh_list()

    def _watch(self):
        try:
            if self.timer is None and not self.results.empty():
                self._receive()
            if self.winfo_viewable() and self.store.revision() != self.revision:
                self.refresh()
        except (sqlite3.OperationalError, OSError):
            pass  # A later tick will see the completed external import.
        if not self.stopped.is_set():
            self.watch_timer = self.after(1200, self._watch)

    def _refresh_list(self):
        current = self._selected()
        previous = self.table.yview()
        rows = self.store.articles(self.folder,self.query.get().strip())
        if self.sort_field:
            rows = sorted(rows,key=lambda row: str(getattr(row,self.sort_field) or "").casefold(),
                          reverse=self.descending)
        items = {str(row.id): row for row in rows}
        tree = self.table
        gone = self.items.keys() - items.keys()
        if gone:
            tree.delete(*gone)
        for key,row in items.items():
            if self.items.get(key) == row:
                continue
            edition = ("中英对照" if row.paired else "中文版" if row.chinese_path else
                       "英文版" if row.english_path else "—")
            details = dict(text=row.title,image=self.icons["PDF" if row.kind == "PDF" else "WORD"],
                           values=(edition,row.author or "—",row.year or "—"))
            if key in self.items:
                tree.item(key,**details)
            else:
                tree.insert("","end",iid=key,**details)
        self.items = items
        if tuple(items) != tree.get_children():
            tree.set_children("",*items)
        if current:
            key = str(current.id)
            if key not in items:
                key = next((k for k, row in items.items() if current.path in (row.english_path, row.chinese_path)), None)
                if key:
                    tree.selection_set(key)
                    tree.focus(key)
            if previous and key:
                tree.yview_moveto(previous[0])
        self.heading.set(self.folders.get(self.folder,"未分类" if self.folder == 0 else "全部文献"))
        self.count.set("正在添加文献…" if self.importing else f"{len(rows)} 篇文献")
        if rows:
            self.empty.place_forget()
        else:
            searching = bool(self.query.get().strip())
            self.empty_title.configure(text="没有匹配的文献" if searching else "这里还没有文献")
            self.empty_note.configure(text="尝试其他标题、作者或文件名" if searching else "将 PDF 或 Word 文件拖到这里，或点击“添加文件”")
            self.empty.place(relx=.5,rely=.45,anchor="center")
        self._update_details()

    def _selected(self):
        chosen = self.table.selection()
        return self.items.get(chosen[0]) if chosen else None

    def _update_details(self):
        item = self._selected()
        self._request_summary(item)
        if not item:
            self.detail_title.set("")
            self.detail_area.pack_forget()
            self.no_details.pack(anchor="w",padx=self.px(15),pady=self.px(15))
            return
        self.no_details.pack_forget()
        self.detail_area.pack(fill="both",expand=True)
        self.detail_title.set(item.title)
        groups = self.store.collection_ids(item.id)
        location = f"英文版　{item.english_path}\n中文版　{item.chinese_path}" if item.paired else item.path
        values = {"作者": item.author or "—", "年份": item.year or "—", "文件类型": item.kind,
                  "分类": "、".join(name for k,name in self.folders.items() if k in groups) or "未分类",
                  "文件位置": location}
        for key,value in values.items():
            self.fields[key].configure(text=value)

    def _request_summary(self,item):
        key = (item.id,self.revision) if item else None
        if key == self.summary_key:
            return
        previous = self.summary_key
        self.summary_key = key
        if self.summary_future is not None:
            self.summary_future.cancel()
            self.summary_future = None
        if not item:
            return
        if previous is None or previous[0] != item.id:
            self.detail_canvas.yview_moveto(0)
            self.fields["内容简介"].configure(text="正在读取简介…")
        future = self.summary_future = Future()

        def read():
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(self.store.summary(item.id))
                except Exception as exc:
                    future.set_exception(exc)

        self.tasks.put(read)
        if self.timer is None:
            self.timer = self.after(60,self._receive)

    def add_files(self):
        files = filedialog.askopenfilenames(parent=self.winfo_toplevel(),title="添加文献",filetypes=TYPES)
        if files:
            self.import_paths(files)

    def import_paths(self, paths):
        self._submit(paths, self.folder or None, True)

    def select_drop_folder(self, x_root, y_root):
        tree = self.folder_tree
        x, y = x_root - tree.winfo_rootx(), y_root - tree.winfo_rooty()
        if 0 <= x < tree.winfo_width() and 0 <= y < tree.winfo_height():
            row = tree.identify_row(y)
            if row:
                tree.selection_set(row)
                self._folder_changed(None)

    def remember(self,path):
        path = str(path)
        if path not in self.silent_paths:
            self.silent_paths.add(path)
            self._submit((path,),None,False)

    def _submit(self,paths,folder,visible):
        if self.stopped.is_set():
            return
        self.pending += 1
        self.importing += int(visible)
        if visible:
            self.count.set("正在添加文献…")
        self.tasks.put((paths,folder,visible))
        if self.timer is None:
            self.timer = self.after(60,self._receive)

    def _imports(self):
        try:
            self.store.reconcile_legacy(stop=self.stopped)
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            if not self.stopped.is_set():
                self.results.put(((), None, [f"更新已有文献：{exc}"]))
        while not self.stopped.is_set():
            batch = self.tasks.get()
            if batch is None:
                return
            if callable(batch):
                batch()
                continue
            paths,folder,visible = batch
            errors = []
            for path in paths:
                if self.stopped.is_set():
                    return
                try:
                    self.store.import_file(path,folder)
                except Exception as exc:
                    errors.append(f"{Path(path).name}　{exc}")
            self.results.put((paths,visible,errors))

    def _receive(self):
        self.timer = None
        messages = []
        updated = False
        while True:
            try:
                paths,visible,errors = self.results.get_nowait()
            except Empty:
                break
            if visible is None:
                messages.extend(errors)
                continue
            self.pending -= 1
            self.importing -= int(visible)
            if visible:
                messages.extend(errors)
            else:
                self.silent_paths.difference_update(paths)
            updated = True
        if updated and self.winfo_viewable():
            self.refresh()
        if self.summary_future is not None and self.summary_future.done():
            try:
                summary = self.summary_future.result() or "暂未找到可用的内容简介。"
            except Exception:
                summary = "暂时无法读取内容简介。"
            self.fields["内容简介"].configure(text=summary)
            self.summary_future = None
        if self.timer is None and (self.pending or self.summary_future is not None):
            self.timer = self.after(60,self._receive)
        if messages:
            self.import_errors = (self.import_errors + messages)[:5]
            self._report_errors()

    def _report_errors(self):
        if self.import_errors and self.winfo_viewable():
            detail, self.import_errors = "\n".join(self.import_errors), []
            messagebox.showwarning("部分文件未添加",detail,parent=self.winfo_toplevel())

    def new_collection(self):
        name = simpledialog.askstring("新建分类","分类名称",parent=self.winfo_toplevel())
        if not name or not name.strip():
            return
        try:
            folder = self.store.create_collection(name.strip())
        except (OSError,ValueError,sqlite3.Error) as exc:
            messagebox.showwarning("无法新建分类",str(exc),parent=self.winfo_toplevel())
            return
        self.refresh()
        self.folder_tree.item("all",open=True)
        self.folder_tree.selection_set(f"c{folder}")
        self.folder_tree.see(f"c{folder}")

    def _folder_popup(self,e):
        tree = self.folder_tree
        row = tree.identify_row(e.y)
        if not row.startswith("c"):
            return "break"
        folder = int(row[1:])
        tree.selection_set(row)
        self.nav_menu.delete(0,"end")
        self.nav_menu.add_command(label="重命名分类…",command=lambda: self._rename_folder(folder))
        self.nav_menu.add_command(label="移除分类…",command=lambda: self._remove_folder(folder))
        try:
            self.nav_menu.tk_popup(e.x_root,e.y_root)
        finally:
            self.nav_menu.grab_release()
        return "break"

    def _rename_folder(self,folder):
        name = simpledialog.askstring("重命名分类","分类名称",initialvalue=self.folders[folder],
                                      parent=self.winfo_toplevel())
        if name is None:
            return
        try:
            self.store.rename_collection(folder,name.strip())
        except (ValueError,sqlite3.Error) as exc:
            messagebox.showwarning("无法重命名分类",str(exc),parent=self.winfo_toplevel())
        self.refresh()

    def _remove_folder(self,folder):
        name = self.folders[folder]
        if not messagebox.askyesno("移除分类",f"移除分类“{name}”？其中的文献会保留在文库中。",
                                   parent=self.winfo_toplevel()):
            return
        try:
            self.store.delete_collection(folder)
        except (ValueError,sqlite3.Error) as exc:
            messagebox.showwarning("无法移除分类",str(exc),parent=self.winfo_toplevel())
        self.refresh()

    def _double_click(self,e):
        if self.table.identify_region(e.x,e.y) in ("heading","separator"):
            return
        row = self.table.identify_row(e.y)
        if row:
            self.table.selection_set(row)
            return self._open_default()
        return self._open_local(0)

    def _open_local(self,side):
        path = filedialog.askopenfilename(parent=self.winfo_toplevel(),
                                          title="打开本地译文" if side else "打开本地原文",filetypes=TYPES)
        if path:
            self.open_path(path,side)
        return "break"

    def _open_default(self):
        item = self._selected()
        if item and item.paired:
            return self._open_versions(item)
        return self._open(0)

    def _available(self,item,path):
        if Path(path).is_file():
            return item
        if messagebox.askyesno("找不到文件",f"找不到《{Path(path).name}》。要重新定位吗？",
                               parent=self.winfo_toplevel()):
            return self._relocate(item, path)
        return None

    def _open(self,side):
        item = self._selected()
        if item:
            item = self._available(item, item.path)
            if item:
                self.open_path(item.path,side)
        return "break"

    def _open_versions(self, item, side=None):
        for index in ((0, 1) if side is None else (side,)):
            path = item.english_path if index == 0 else item.chinese_path
            item = self._available(item, path)
            if not item:
                return "break"
        self.open_versions(item.english_path, item.chinese_path, side)
        return "break"

    def _relocate(self,item,old_path=None):
        replacement = filedialog.askopenfilename(parent=self.winfo_toplevel(),title="重新定位文件",filetypes=TYPES)
        if not replacement:
            return None
        try:
            updated = self.store.relocate(item.id,replacement,old_path=old_path)
        except (OSError,ValueError,sqlite3.Error) as exc:
            messagebox.showwarning("无法重新定位",str(exc),parent=self.winfo_toplevel())
            return None
        self.refresh()
        return updated

    def _membership(self,item,folder,add):
        try:
            (self.store.assign if add else self.store.unassign)(item.id,folder)
        except sqlite3.Error as exc:
            messagebox.showwarning("无法更新分类",str(exc),parent=self.winfo_toplevel())
        self.refresh()

    def _remove(self,item):
        if messagebox.askyesno("从文库移除",f"从文库移除《{item.title}》？原文件会保留在磁盘上。",
                               parent=self.winfo_toplevel()):
            try:
                self.store.remove(item.id)
            except sqlite3.Error as exc:
                messagebox.showwarning("无法移除文献",str(exc),parent=self.winfo_toplevel())
            self.refresh()

    def _popup_blank(self,e):
        self.menu.delete(0,"end")
        self.menu.add_command(label="打开本地原文…",command=lambda: self._open_local(0))
        self.menu.add_command(label="打开本地译文…",command=lambda: self._open_local(1))
        return self._post_menu(e)

    def _popup(self,e):
        tree = self.table
        row = tree.identify_row(e.y)
        if tree.identify_region(e.x,e.y) in ("heading","separator"):
            return "break"
        if not row:
            return self._popup_blank(e)
        tree.selection_set(row)
        tree.focus(row)
        item = self.items[row]
        self._update_details()
        menu = self.menu
        menu.delete(0,"end")
        if item.paired:
            menu.add_command(label="打开中英对照",command=lambda: self._open_versions(item))
            menu.add_command(label="打开英文版",command=lambda: self._open_versions(item,0))
            menu.add_command(label="打开中文版",command=lambda: self._open_versions(item,1))
        else:
            menu.add_command(label="在原文栏打开",command=lambda: self._open(0))
            menu.add_command(label="在译文栏打开",command=lambda: self._open(1))
        menu.add_separator()
        if self.folders:
            submenu = self.folder_menu
            submenu.delete(0,"end")
            assigned = self.store.collection_ids(item.id)
            for folder,name in self.folders.items():
                submenu.add_command(label=name,state="disabled" if folder in assigned else "normal",
                                    command=lambda f=folder: self._membership(item,f,True))
            menu.add_cascade(label="添加到分类",menu=submenu)
        if self.folder:
            menu.add_command(label="从当前分类移出",command=lambda: self._membership(item,self.folder,False))
        if item.paired:
            menu.add_command(label="重新定位英文版…", command=lambda: self._relocate(item,item.english_path))
            menu.add_command(label="重新定位中文版…", command=lambda: self._relocate(item,item.chinese_path))
        else:
            menu.add_command(label="重新定位文件…", command=lambda: self._relocate(item))
        menu.add_command(label="从文库移除…", command=lambda: self._remove(item))
        return self._post_menu(e)

    def _post_menu(self,e):
        try:
            self.menu.tk_popup(e.x_root,e.y_root)
        finally:
            self.menu.grab_release()
        return "break"

    def close(self):
        self.stopped.set()
        if self.summary_future is not None:
            self.summary_future.cancel()
        self.tasks.put(None)
        for job in (self.timer,self.search_timer,self.watch_timer):
            if job is not None:
                self.after_cancel(job)
