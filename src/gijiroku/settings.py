"""Shared application settings and terminology."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
from .paths import BASE_DIR, SETTINGS_PATH, GLOSSARY_PATH


_app_settings_override = ContextVar("app_settings_override", default=None)


@contextmanager
def override_app_settings(values):
    """Give the shared postprocessor a settings snapshot for this invocation."""
    token = _app_settings_override.set(dict(values))
    try:
        yield
    finally:
        _app_settings_override.reset(token)


def load_app_settings():
    """Read settings.json into a dict ({} if absent/invalid). Shared by GUI & CLI."""
    override = _app_settings_override.get()
    if override is not None:
        return dict(override)
    if not os.path.exists(SETTINGS_PATH):
        return {}
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except Exception as e:
        print(f"[設定読み込み警告] {e}")
        return {}


def default_output_dir():
    """Folder that receives new recordings (the project folder unless configured)."""
    return str(load_app_settings().get("output_dir") or "").strip() or BASE_DIR


def load_glossary():
    """Load the term glossary CSV. Each row: form, reading, alias1, alias2, ...
    Returns list of {form, reading, aliases}. Empty list if the file is absent.
    Blank lines and '#'-prefixed lines are skipped.
    """
    if not os.path.exists(GLOSSARY_PATH):
        return []
    import csv
    terms = []
    try:
        with open(GLOSSARY_PATH, "r", encoding="utf-8-sig", newline="") as f:
            for row in csv.reader(f):
                row = [c.strip() for c in row]
                if not row or not row[0] or row[0].startswith("#"):
                    continue
                if row[0].lower() in ("正規形", "form", "用語", "term", "word", "name"):
                    continue  # header row
                form = row[0]
                reading = row[1] if len(row) > 1 else ""
                aliases = [a for a in row[2:] if a]
                terms.append({"form": form, "reading": reading, "aliases": aliases})
    except Exception as e:
        print(f"[用語辞書読み込み警告] {e}")
    return terms


def save_glossary(terms, path=None):
    """Persist glossary entries to glossary.csv (UTF-8 with BOM for Excel)."""
    import csv
    target = path or GLOSSARY_PATH
    cleaned = []
    seen = set()
    for term in terms or ():
        form = str(term.get("form", "")).strip()
        if not form or form in seen:
            continue
        seen.add(form)
        reading = str(term.get("reading", "")).strip()
        aliases = []
        for a in term.get("aliases", ()) or ():
            s = str(a).strip()
            if s and s != form and s not in aliases:
                aliases.append(s)
        cleaned.append({"form": form, "reading": reading, "aliases": aliases})

    parent = os.path.dirname(os.path.abspath(target))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{target}.tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["正規形", "読み", "別表記1", "別表記2"])
        for item in cleaned:
            writer.writerow([item["form"], item["reading"], *item["aliases"]])
    os.replace(tmp, target)
    return cleaned
