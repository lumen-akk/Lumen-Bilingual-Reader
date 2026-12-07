"""Local document references and collection membership for the reader."""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import Lock
from unicodedata import normalize
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile


@dataclass(frozen=True)
class Article:
    id: int
    title: str
    author: str
    year: str
    kind: str
    path: str
    english_path: str = ""
    chinese_path: str = ""

    @property
    def paired(self):
        return bool(self.english_path and self.chinese_path)


FIELDS = "id, title, author, year, kind, path"
for _lang in ("en", "zh"):
    FIELDS += (", coalesce((SELECT path FROM editions WHERE article_id=articles.id "
               f"AND lang='{_lang}' ORDER BY preferred DESC, id DESC LIMIT 1), '')")
DC = "{http://purl.org/dc/elements/1.1/}"
RDF_ITEM = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}li"
PDF_LOCK = Lock()
DOCUMENT_SUFFIXES = {".pdf", ".docx", ".doc"}


def _xml_metadata(data):
    """Read Dublin Core and explicitly identified publication dates."""
    if not data:
        return "", "", ""
    try:
        root = ElementTree.fromstring(data)
    except (ElementTree.ParseError, ValueError):
        return "", "", ""
    title = author = year = ""
    for node in root.iter():
        if node.tag in (DC + "title", DC + "creator"):
            terms = [item.text.strip() for item in node.iter(RDF_ITEM) if item.text and item.text.strip()]
            if not terms and node.text and node.text.strip():
                terms = [node.text.strip()]
            if node.tag == DC + "title" and terms and not title:
                title = terms[0]
            if node.tag == DC + "creator" and terms and not author:
                author = "、".join(terms)
        for key, value in ((node.tag, node.text), *node.attrib.items()):
            is_issued = key == "{http://purl.org/dc/terms/}issued"
            is_prism = key.startswith("{http://prismstandard.org/namespaces/basic/") and key.endswith(
                ("}publicationDate", "}coverDate"))
            if not year and (is_issued or is_prism) and value:
                match = re.match(r"\s*(\d{4})(?:\b|年)", value)
                if match:
                    year = match[1]
    return title, author, year


def _metadata(path):
    kind = path.suffix[1:].upper()
    title = author = year = ""
    try:
        if kind == "PDF":
            import pymupdf
            # The reader renders in child processes. Serialize PDF inspections
            # here when two imports run on different threads of the library.
            with PDF_LOCK, pymupdf.open(path) as doc:
                info = doc.metadata or {}
                title, author = info.get("title") or "", info.get("author") or ""
                xml_title, xml_author, year = _xml_metadata(doc.get_xml_metadata())
                title, author = xml_title or title, xml_author or author
        elif kind == "DOCX":
            with ZipFile(path) as doc:
                title, author, year = _xml_metadata(doc.read("docProps/core.xml"))
    except (OSError, ValueError, RuntimeError, BadZipFile, KeyError):
        pass  # A reference remains usable even if its metadata is absent or unreadable.
    return title.strip() or path.stem, author.strip(), year, kind


def _document_path(path):
    path = Path(path).expanduser().resolve(strict=True)
    if not path.is_file() or path.suffix.lower() not in DOCUMENT_SUFFIXES:
        raise ValueError("请选择 PDF、DOCX 或 DOC 文件。")
    return path, os.path.normcase(str(path))


def _key(text):
    return "".join(c for c in normalize("NFKC", text).casefold() if c.isalnum())


def _stamp(path):
    stat = path.stat()
    stamp = f"{stat.st_size}:{stat.st_mtime_ns}"
    if path.suffix.lower() == ".pdf":
        try:
            side = path.with_suffix(".alignment.json").stat()
            stamp += f":{side.st_size}:{side.st_mtime_ns}"
        except FileNotFoundError:
            pass
    return stamp


def corresponding_page_count(original, translated):
    import pymupdf
    with PDF_LOCK, pymupdf.open(original) as src, pymupdf.open(translated) as dst:
        if not src.is_pdf or not dst.is_pdf or not len(src) or len(src) != len(dst):
            raise ValueError("两份 PDF 的页数不一致，无法按原页配对。")
        for left, right in zip(src, dst):
            a, b = left.rect, right.rect
            if abs(a.width - b.width) > 1 or abs(a.height - b.height) > 1:
                raise ValueError("两份 PDF 的对应页面尺寸不一致。")
        return len(src)


def alignment_scope(data, target_digest, *, default_layout="", source_digest=None, page_count=None):
    if not isinstance(data, dict):
        return ""
    source = data.get("source_sha256")
    if (data.get("schema") != "pdf2zh-alignment-v1" or data.get("target_sha256") != target_digest
            or not isinstance(source, str) or not re.fullmatch("[0-9a-f]{64}", source)
            or (source_digest is not None and source_digest != source)
            or data.get("layout", default_layout) != "mono"
            or str(data.get("lang_in", "en")).lower().split("-")[0] != "en"
            or str(data.get("lang_out", "zh")).lower().split("-")[0] != "zh"):
        return ""
    if page_count is not None:
        pages = data.get("source_pages")
        if (not isinstance(pages, list) or len(pages) != page_count or
                any(type(page) is not int or page != i for i, page in enumerate(pages)) or
                data.get("source_page_count", page_count) != page_count):
            return ""
    full = data.get("full_document", data.get("snapshot_sha256") == source)
    if full is True:
        return "full"
    # A section-only translation may still retain every original physical page.
    if data.get("full_document") is False and source_digest is not None and page_count is not None:
        return "abridged"
    return ""


def _inspect(path, key, stamp, *, original=None):
    from document_identity import inspect_document
    title, author, year, kind = _metadata(path)
    with PDF_LOCK:
        identity = inspect_document(path, title)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    lang, zh = identity.language, identity.chinese_title
    source_digest, eligible, scope = "", True, ""
    side = path.with_suffix(".alignment.json")
    if kind == "PDF" and side.is_file():
        eligible = False
        try:
            data = json.loads(side.read_text(encoding="utf-8-sig"))
            pages = None
            if original is not None and data.get("full_document") is False:
                pages = corresponding_page_count(original["path"], path)
            scope = alignment_scope(data, digest,
                                    default_layout="mono" if path.stem.casefold() == "translation-mono" else "",
                                    source_digest=original["digest"] if original else None, page_count=pages)
            if scope:
                source_digest = data["source_sha256"]
                lang, eligible = "zh", True
                if isinstance(data.get("title_zh"), str) and re.search(r"[\u3400-\u9fff]", data["title_zh"]):
                    zh = data["title_zh"].strip()
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
            pass
    if _stamp(path) != stamp:
        raise ValueError("文件正在更新，请写入完成后重新导入。")
    title_key = _key(title) if title != path.stem else ""
    return dict(path=str(path), key=key, stamp=stamp, lang=lang, zh=zh, title=title, kind=kind,
                author=author, year=year, digest=digest, source=source_digest, doi=identity.doi,
                title_key=title_key if len(title_key) >= 12 else "", author_key=_key(author),
                eligible=int(eligible), scope=scope)


class LibraryStore:
    def __init__(self, db_path=None):
        if db_path is None:
            local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
            folder = Path(os.environ.get("PARALLEL_READER_LIBRARY_DIR") or local / "ParallelPaperReader")
            db_path = folder / "library.sqlite3"
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._closed = False
        with self._connection() as db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS articles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, author TEXT NOT NULL,
                    year TEXT NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL, path_key TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS collections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE
                );
                CREATE TABLE IF NOT EXISTS members (
                    article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
                    collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
                    PRIMARY KEY(article_id, collection_id)
                );
                CREATE INDEX IF NOT EXISTS collection_members ON members(collection_id, article_id);
                CREATE TABLE IF NOT EXISTS editions (
                    id INTEGER PRIMARY KEY, article_id INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
                    path TEXT NOT NULL, path_key TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
                    author TEXT NOT NULL, year TEXT NOT NULL, kind TEXT NOT NULL,
                    lang TEXT NOT NULL DEFAULT '', zh TEXT NOT NULL DEFAULT '', digest TEXT NOT NULL DEFAULT '',
                    source_digest TEXT NOT NULL DEFAULT '', doi TEXT NOT NULL DEFAULT '',
                    title_key TEXT NOT NULL DEFAULT '', author_key TEXT NOT NULL DEFAULT '',
                    stamp TEXT NOT NULL DEFAULT '', eligible INTEGER NOT NULL DEFAULT 1,
                    preferred INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS edition_roles ON editions(article_id, lang, preferred DESC, id DESC);
                CREATE INDEX IF NOT EXISTS edition_digest ON editions(digest);
                CREATE INDEX IF NOT EXISTS translation_source ON editions(source_digest);
                CREATE INDEX IF NOT EXISTS edition_title ON editions(title_key, author_key);
                CREATE INDEX IF NOT EXISTS edition_doi ON editions(doi);
                CREATE TABLE IF NOT EXISTS edition_summaries (
                    edition_id INTEGER PRIMARY KEY REFERENCES editions(id) ON DELETE CASCADE,
                    file_stamp TEXT NOT NULL, summary TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS library_changes (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL);
                INSERT OR IGNORE INTO library_changes VALUES (1,0);
                INSERT OR IGNORE INTO editions(article_id,path,path_key,title,author,year,kind)
                    SELECT id,path,path_key,title,author,year,kind FROM articles;
                COMMIT;
            """)

    @contextmanager
    def _connection(self, *, notify=True):
        if self._closed:
            raise RuntimeError("文献库已关闭。")
        db = sqlite3.connect(self.db_path, timeout=5)
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.create_function("fold", 1, str.casefold, deterministic=True)
            with db:
                yield db
                if notify and db.total_changes:
                    db.execute("UPDATE library_changes SET revision=revision+1 WHERE id=1")
        finally:
            db.close()

    def close(self):
        self._closed = True

    def revision(self):
        with self._connection() as db:
            return db.execute("SELECT revision FROM library_changes WHERE id=1").fetchone()[0]

    def collections(self):
        with self._connection() as db:
            return db.execute("SELECT id, name FROM collections ORDER BY name_key").fetchall()

    def create_collection(self, name):
        name = name.strip()
        if not name:
            raise ValueError("请输入分类名称。")
        key = name.casefold()
        with self._connection() as db:
            db.execute("INSERT INTO collections(name, name_key) VALUES (?, ?) ON CONFLICT(name_key) DO NOTHING",
                       (name, key))
            return db.execute("SELECT id FROM collections WHERE name_key=?", (key,)).fetchone()[0]

    def rename_collection(self, collection_id, name):
        name = name.strip()
        if not name:
            raise ValueError("请输入分类名称。")
        with self._connection() as db:
            try:
                changed = db.execute("UPDATE collections SET name=?, name_key=? WHERE id=?",
                                     (name, name.casefold(), collection_id)).rowcount
            except sqlite3.IntegrityError as exc:
                raise ValueError("已有同名分类，请换一个名称。") from exc
            if not changed:
                raise ValueError("此分类已被移除。")

    def delete_collection(self, collection_id):
        with self._connection() as db:
            db.execute("DELETE FROM collections WHERE id=?", (collection_id,))

    def articles(self, collection_id=None, query=""):
        filters, params = [], []
        if collection_id == 0:
            filters.append("NOT EXISTS (SELECT 1 FROM members WHERE article_id=articles.id)")
        elif collection_id is not None:
            filters.append("id IN (SELECT article_id FROM members WHERE collection_id=?)")
            params.append(collection_id)
        if query.strip():
            filters.append("""(instr(fold(articles.title), ?) OR EXISTS (
                SELECT 1 FROM editions WHERE article_id=articles.id AND
                instr(fold(title || char(10) || author || char(10) || year || char(10) || path), ?)))""")
            params.extend([query.strip().casefold()] * 2)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with self._connection() as db:
            return [Article(*row) for row in db.execute(
                f"SELECT {FIELDS} FROM articles{where} ORDER BY title COLLATE NOCASE, id", params)]

    def get(self, article_id):
        with self._connection() as db:
            row = db.execute(f"SELECT {FIELDS} FROM articles WHERE id=?", (article_id,)).fetchone()
            return Article(*row) if row else None

    def summary(self, article_id):
        from document_summary import extract_summary
        with self._connection() as db:
            versions = db.execute("""
                SELECT e.id, e.path, e.kind, e.stamp, s.file_stamp, s.summary
                FROM editions e LEFT JOIN edition_summaries s ON s.edition_id=e.id
                WHERE e.article_id=?
                ORDER BY (e.lang='zh') DESC, e.preferred DESC, e.id DESC
            """, (article_id,)).fetchall()
        for edition_id, filename, kind, indexed_stamp, cached_stamp, cached in versions:
            path = Path(filename)
            try:
                stat = path.stat()
            except OSError:
                if cached and ":".join(indexed_stamp.split(":")[:2]) == cached_stamp:
                    return cached
                continue
            stamp = f"{stat.st_size}:{stat.st_mtime_ns}"
            if stamp == cached_stamp:
                if cached:
                    return cached
                continue
            if kind == "PDF":
                with PDF_LOCK:
                    summary = extract_summary(path)
            else:
                summary = extract_summary(path)
            try:
                after = path.stat()
            except OSError:
                continue
            if (stat.st_size, stat.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                continue
            # Selection runs off the Tk thread. A merge, removal or relink during extraction
            # must not attach the result to a different edition or revive a removed row.
            with self._connection(notify=False) as db:
                saved = db.execute("""
                    INSERT INTO edition_summaries(edition_id, file_stamp, summary)
                    SELECT id, ?, ? FROM editions WHERE id=? AND article_id=? AND path=? AND stamp=?
                    ON CONFLICT(edition_id) DO UPDATE SET file_stamp=excluded.file_stamp, summary=excluded.summary
                """, (stamp, summary, edition_id, article_id, filename, indexed_stamp)).rowcount
            if saved and summary:
                return summary
        return ""

    @staticmethod
    def _article(db, article_id, collection_id=None):
        if collection_id:
            db.execute("INSERT OR IGNORE INTO members VALUES (?,?)", (article_id, collection_id))
        return Article(*db.execute(f"SELECT {FIELDS} FROM articles WHERE id=?", (article_id,)).fetchone())

    @staticmethod
    def _refresh(db, article_id):
        rows = db.execute("""SELECT lang,title,zh,author,year,kind,path,path_key FROM editions
                             WHERE article_id=? ORDER BY preferred DESC,id DESC""", (article_id,)).fetchall()
        primary = next((r for r in rows if r[0] == "en"), rows[0])
        title = next((r[2] for r in rows if r[2] and r[0] == "zh"), primary[1])
        author = primary[3] or next((r[3] for r in rows if r[3]), "")
        year = primary[4] or next((r[4] for r in rows if r[4]), "")
        db.execute("UPDATE articles SET title=?,author=?,year=?,kind=?,path=?,path_key=? WHERE id=?",
                   (title, author, year, *primary[5:], article_id))

    @staticmethod
    def _join(db, groups):
        winner = min(groups)
        for other in groups - {winner}:
            db.execute("""INSERT OR IGNORE INTO members(article_id,collection_id)
                          SELECT ?,collection_id FROM members WHERE article_id=?""", (winner, other))
            db.execute("UPDATE editions SET article_id=? WHERE article_id=?", (winner, other))
            db.execute("DELETE FROM articles WHERE id=?", (other,))
        return winner

    def _save(self, db, f, *, guess=True):
        old = db.execute("SELECT article_id,digest FROM editions WHERE path_key=:key", f).fetchone()
        groups = set()
        if old:
            owner, previous_digest = old
            if previous_digest and previous_digest != f["digest"] and db.execute(
                    "SELECT 1 FROM editions WHERE article_id=? AND path_key<>?", (owner, f["key"])).fetchone():
                # A different file now occupies this path. Its former companion still belongs to its own article.
                db.execute("DELETE FROM editions WHERE path_key=:key", f)
                self._refresh(db, owner)
            else:
                groups.add(owner)
        if f["source"]:
            same = db.execute("""SELECT article_id FROM editions WHERE digest IN (:digest,:source)
                                 OR source_digest=:source""", f)
        else:
            same = db.execute("""SELECT article_id FROM editions WHERE source_digest=:digest OR
                   (digest=:digest AND EXISTS (SELECT 1 FROM editions other WHERE
                    other.article_id=editions.article_id AND other.source_digest<>''))""", f)
        groups.update(r[0] for r in same)
        if guess and f["eligible"] and not f["source"] and f["lang"] in ("en","zh") and (not groups or old and
                groups == {old[0]} and db.execute("SELECT count(*) FROM editions WHERE article_id=?",
                                                  old[:1]).fetchone()[0] == 1):
            # A declared source hash takes precedence over any bibliographic similarity.
            candidates = db.execute("""SELECT DISTINCT e.article_id, EXISTS(
                    SELECT 1 FROM editions v WHERE v.article_id=e.article_id AND v.lang=:lang)
                FROM editions e
                WHERE e.lang<>:lang AND e.lang IN ('en','zh') AND e.eligible=1 AND e.source_digest=''
                    AND ((:doi<>'' AND e.doi=:doi) OR
                         (:title_key<>'' AND e.title_key=:title_key AND :author_key<>'' AND e.author_key=:author_key))
                    AND (:year='' OR e.year='' OR e.year=:year)
                    AND (:doi='' OR e.doi='' OR e.doi=:doi)""", f).fetchall()
            if len(candidates) == 1 and not candidates[0][1]:
                groups.add(candidates[0][0])
        if groups:
            article_id = self._join(db, groups)
        else:
            article_id = db.execute("""INSERT INTO articles(title,author,year,kind,path,path_key)
                VALUES (:title,:author,:year,:kind,:path,:key)""", f).lastrowid
        f = dict(f, owner=article_id)
        db.execute("""INSERT INTO editions(article_id,path,path_key,title,author,year,kind,lang,zh,digest,
                                           source_digest,doi,title_key,author_key,stamp,eligible)
            VALUES (:owner,:path,:key,:title,:author,:year,:kind,:lang,:zh,:digest,
                    :source,:doi,:title_key,:author_key,:stamp,:eligible)
            ON CONFLICT(path_key) DO UPDATE SET article_id=:owner,path=:path,title=:title,author=:author,
                year=:year,kind=:kind,lang=:lang,zh=:zh,digest=:digest,source_digest=:source,doi=:doi,
                title_key=:title_key,author_key=:author_key,stamp=:stamp,eligible=:eligible""", f)
        # Verified English/Chinese roles also apply to aliases of the exact same file.
        db.execute("""UPDATE editions SET lang='en' WHERE article_id=? AND digest<>'' AND digest IN
                      (SELECT source_digest FROM editions WHERE article_id=? AND source_digest<>'')""",
                   (article_id, article_id))
        self._refresh(db, article_id)
        return article_id

    def import_file(self, path, collection_id=None):
        path, key = _document_path(path)
        stamp = _stamp(path)
        with self._connection() as db:
            if collection_id:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT article_id FROM editions WHERE path_key=? AND stamp=?", (key, stamp)).fetchone()
            if row:
                return self._article(db, row[0], collection_id)
        info = _inspect(path, key, stamp)
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT article_id FROM editions WHERE path_key=? AND stamp=?", (key, stamp)).fetchone()
            if row:
                return self._article(db, row[0], collection_id)
            return self._article(db, self._save(db, info), collection_id)

    def import_pair(self, original, translation, *, chinese_title="", english_title="", collection_id=None):
        path, key = _document_path(original)
        source = _inspect(path, key, _stamp(path))
        path, key = _document_path(translation)
        target = _inspect(path, key, _stamp(path), original=source)
        if source["digest"] == target["digest"] or (target["source"] and target["source"] != source["digest"]):
            raise ValueError("原文和译文的文件指纹不匹配。")
        if not target["eligible"]:
            raise ValueError("请选择与英文原文逐页对应的中文译本。")
        source["lang"], target["lang"], target["source"] = "en", "zh", source["digest"]
        if chinese_title.strip():
            target["zh"] = chinese_title.strip()
        if target["scope"] == "abridged":
            title = target["zh"] or target["title"]
            if not re.search(r"节译[版本]?[）)]?$", title):
                title += "（中文节译版）"
            target["zh"] = title
        if english_title.strip():
            source["title"] = english_title.strip()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._save(db, source, guess=False)
            article_id = self._save(db, target, guess=False)
            db.execute("UPDATE editions SET preferred=(path_key IN (?,?)) WHERE article_id=?",
                       (source["key"], target["key"], article_id))
            self._refresh(db, article_id)
            return self._article(db, article_id, collection_id)

    def reconcile_legacy(self, stop=None):
        with self._connection() as db:
            paths = [r[0] for r in db.execute("SELECT path FROM editions WHERE stamp='' ORDER BY id")]
        for path in paths:
            if stop is not None and stop.is_set():
                break
            try:
                path, key = _document_path(path)
                info = _inspect(path, key, _stamp(path))
                if stop is not None and stop.is_set():
                    break
                with self._connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("SELECT 1 FROM editions WHERE path_key=? AND stamp=''", (key,)).fetchone():
                        self._save(db, info)
            except (OSError, ValueError):
                continue  # Missing originals remain in the library for later relinking.

    def collection_ids(self, article_id):
        with self._connection() as db:
            return {r[0] for r in db.execute("SELECT collection_id FROM members WHERE article_id=?", (article_id,))}

    def assign(self, article_id, collection_id):
        with self._connection() as db:
            db.execute("INSERT OR IGNORE INTO members VALUES (?, ?)", (article_id, collection_id))

    def unassign(self, article_id, collection_id):
        with self._connection() as db:
            db.execute("DELETE FROM members WHERE article_id=? AND collection_id=?", (article_id, collection_id))

    def remove(self, article_id):
        with self._connection() as db:
            db.execute("DELETE FROM articles WHERE id=?", (article_id,))

    def relocate(self, article_id, path, *, old_path=None):
        path, key = _document_path(path)
        info = _inspect(path, key, _stamp(path))
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            primary = db.execute("SELECT path_key FROM articles WHERE id=?", (article_id,)).fetchone()
            if not primary:
                raise ValueError("文献已从目录移除。")
            old_key = os.path.normcase(str(Path(old_path).resolve())) if old_path else primary[0]
            old = db.execute("""SELECT digest,lang,zh,source_digest,preferred FROM editions
                                WHERE article_id=? AND path_key=?""", (article_id, old_key)).fetchone()
            if not old:
                raise ValueError("该版本已被更换，请刷新文献库。")
            registered = db.execute("SELECT article_id FROM editions WHERE path_key=?", (key,)).fetchone()
            if registered and registered[0] != article_id:
                raise ValueError("此文件已属于另一条文献记录。")
            if old[0] and info["digest"] != old[0] and db.execute(
                    "SELECT 1 FROM editions WHERE article_id=? AND path_key<>?", (article_id, old_key)).fetchone():
                related = db.execute("""SELECT 1 FROM editions WHERE article_id=? AND path_key<>?
                                        AND (source_digest=? OR (digest<>'' AND digest=?))""",
                                     (article_id, old_key, info["digest"], info["source"])).fetchone()
                if not related:
                    raise ValueError("新文件与该版本的指纹不同，无法确认它是同一篇文献。")
            if old[0] == info["digest"]:
                info["lang"] = old[1] or info["lang"]
                info["zh"] = old[2] or info["zh"]
                info["source"] = old[3] or info["source"]
            if registered and key != old_key:
                db.execute("DELETE FROM editions WHERE path_key=?", (old_key,))
                if old[4]:
                    db.execute("UPDATE editions SET preferred=1 WHERE path_key=?", (key,))
            else:
                db.execute("UPDATE editions SET path=?,path_key=?,digest='' WHERE path_key=?",
                           (str(path), key, old_key))
            return self._article(db, self._save(db, info))
