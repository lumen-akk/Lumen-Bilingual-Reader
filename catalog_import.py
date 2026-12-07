"""Publish a translated PDF pair to the local reader library, without opening a window."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent))
from library_store import LibraryStore, alignment_scope, corresponding_page_count


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def register_pair(english, chinese, title_en="", title_zh="", db_path=None):
    english, chinese = Path(english).resolve(strict=True), Path(chinese).resolve(strict=True)
    if english.suffix.lower() != ".pdf" or chinese.suffix.lower() != ".pdf" or english == chinese:
        raise ValueError("请选择原文 PDF 和单独的中文译文 PDF。")
    store = LibraryStore(db_path)
    try:
        area = store.db_path.parent / "papers"
        area.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=area, prefix=".import-") as tmp:
            stage = Path(tmp) / "pair"
            stage.mkdir()
            original, translated = stage / "original.pdf", stage / "translation-mono.pdf"
            shutil.copyfile(english, original)
            shutil.copyfile(chinese, translated)
            sidecar = chinese.with_suffix(".alignment.json")
            mapping = translated.with_suffix(".alignment.json")
            if sidecar.is_file():
                shutil.copyfile(sidecar, mapping)
            files = {file.name: _digest(file) for file in sorted(stage.iterdir())}
            if files[original.name] == files[translated.name]:
                raise ValueError("原文与译文为同一份文件。")
            count = corresponding_page_count(original, translated)
            if mapping.is_file():
                info = json.loads(mapping.read_text(encoding="utf-8-sig"))
                if not alignment_scope(info, files[translated.name], default_layout="mono",
                                       source_digest=files[original.name], page_count=count):
                    raise ValueError("映射的文件指纹、语言、版式或原页序列与这两份 PDF 不匹配。")
                title_en = title_en or info.get("title_en", "")
                title_zh = title_zh or info.get("title_zh", "")
            if not isinstance(title_en, str) or not isinstance(title_zh, str):
                raise ValueError("文章题名必须为文本。")
            # Include the alignment map in the edition identity: authors can refine
            # selections without changing any visible PDF bytes.
            edition = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
            dest = area / edition
            if not dest.exists():
                try:
                    stage.rename(dest)
                except OSError:
                    if not dest.is_dir():
                        raise
            if stage.exists() and any(_digest(dest / name) != digest for name, digest in files.items()):
                raise ValueError(f"文献库中的文件已变更：{dest}")
            article = store.import_pair(dest / original.name, dest / translated.name,
                                        english_title=title_en, chinese_title=title_zh)
            saved = store.get(article.id)
            if not saved or not saved.paired or not all(Path(p).is_file() for p in
                                                        (saved.english_path, saved.chinese_path)):
                raise RuntimeError("文献库未能确认中英文版本均已保存。")
            return saved
    finally:
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--english", type=Path, required=True)
    parser.add_argument("--chinese", type=Path, required=True)
    parser.add_argument("--title-en", default="")
    parser.add_argument("--title-zh", default="")
    args = parser.parse_args()
    article = register_pair(args.english, args.chinese, args.title_en, args.title_zh)
    print(json.dumps({"id": article.id, "title": article.title}, ensure_ascii=False))
