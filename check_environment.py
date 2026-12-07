"""Check source-install prerequisites without opening documents or the library."""
from importlib import import_module, metadata
from pathlib import Path
import sqlite3
import struct
import sys


def main():
    failures = []
    if sys.platform != "win32":
        failures.append("This release supports Windows only.")
    if sys.version_info < (3, 11):
        failures.append("Python 3.11 or newer is required.")
    if struct.calcsize("P") != 8:
        failures.append("A 64-bit Python installation is required.")
    print(f"Python {sys.version.split()[0]} ({struct.calcsize('P') * 8}-bit)")
    for module_name, package_name in (
        ("tkinter", None), ("pymupdf", "PyMuPDF"),
        ("docx", "python-docx"), ("lxml.etree", "lxml"),
    ):
        try:
            module = import_module(module_name)
            version = metadata.version(package_name) if package_name else str(module.TkVersion)
            if module_name == "tkinter":
                module.Tcl()  # Check Tcl discovery without creating a GUI window.
            if module_name == "pymupdf":
                for name in ("pdf_specifics", "pdf_lookup_page_obj", "pdf_page_obj_transform_box"):
                    if not hasattr(module.mupdf, name):
                        raise RuntimeError(f"Missing MuPDF API: {name}; install requirements.txt")
            print(f"OK: {package_name or module_name} {version}")
        except Exception as exc:
            failures.append(f"{package_name or module_name}: {exc}")
    dictionary = Path(__file__).resolve().parent / "lexical" / "terms.sqlite3"
    try:
        with sqlite3.connect(dictionary.as_uri() + "?mode=ro", uri=True) as connection:
            if connection.execute("SELECT zh, en FROM terms LIMIT 1").fetchone() is None:
                raise ValueError("dictionary is empty")
        print("OK: local bilingual dictionary")
    except (OSError, sqlite3.Error, ValueError) as exc:
        failures.append(f"Dictionary: {exc}; keep lexical/terms.sqlite3 with the source files")
    if failures:
        for message in failures:
            print(f"ERROR: {message}", file=sys.stderr)
        print("Install Python with Tcl/Tk support, then run setup.cmd.", file=sys.stderr)
        return 1
    print("Environment check passed. No user library was opened or changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
