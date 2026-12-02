"""Template discovery, copying into a project, and library comparison (DESIGN §18.4
"Where templates live").

Three places hold procedure files, by precedence:

1. the project's ``procedures/`` (travels with git and the export),
2. the user library ``default_config_dir()/procedures/`` (lab-wide, like guidance
   playbooks),
3. the built-ins under ``ferrodac/procedures/library/`` (data files).

A file shadows every lower one with the same ID. Adding a procedure to a project
COPIES the ``.py`` and its template(s) into the project's ``procedures/``, so a
report stays reproducible when the library or the app changes; ``library_differs``
drives the card's *Update from library*. Only metadata is read here (``ast``), so
listing never runs code.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass

from ..core.connectors import default_config_dir
from ._files import atomic_write, sha256_file
from .contract import LIBRARY_DIR, ProcedureMeta, load_metadata

PROJECT_SUBDIR = "procedures"
SOURCES = ("project", "library", "builtin")


def user_library_dir() -> str:
    return os.path.join(default_config_dir(), "procedures")


def project_procedures_dir(project_dir: str) -> str:
    return os.path.join(project_dir, PROJECT_SUBDIR)


def search_dirs(project_dir: "str | None" = None) -> list:
    """``[(dir, source)]`` from the highest precedence to the lowest."""
    dirs = []
    if project_dir:
        dirs.append((project_procedures_dir(project_dir), "project"))
    dirs.append((user_library_dir(), "library"))
    dirs.append((LIBRARY_DIR, "builtin"))
    return dirs


@dataclass
class TemplateInfo:
    id: str
    title: str
    doc: str                      # the docstring
    path: str
    source: str                   # project | library | builtin
    sha: str
    error: str = ""
    meta: "ProcedureMeta | None" = None


def _candidates(folder: str) -> list:
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    return [os.path.join(folder, n) for n in names
            if n.endswith(".py") and not n.startswith(("_", "."))
            and os.path.isfile(os.path.join(folder, n))]


def _info(path: str, source: str) -> TemplateInfo:
    meta = load_metadata(path)
    try:
        sha = sha256_file(path)
    except OSError:
        sha = ""
    return TemplateInfo(id=meta.id, title=meta.title, doc=meta.docstring, path=path,
                        source=source, sha=sha, error=meta.error, meta=meta)


def discover_templates(project_dir: "str | None" = None) -> list:
    """Every procedure template visible from ``project_dir`` (or only the library and
    built-ins), one per ID, the highest-precedence copy winning; sorted by title."""
    found: dict = {}
    for folder, source in search_dirs(project_dir):
        for path in _candidates(folder):
            info = _info(path, source)
            found.setdefault(info.id, info)
    return sorted(found.values(), key=lambda i: (i.title.casefold(), i.id))


def find_template(template_id: str, project_dir: "str | None" = None,
                  sources=SOURCES) -> "TemplateInfo | None":
    """The highest-precedence template with ``template_id`` among ``sources``."""
    for folder, source in search_dirs(project_dir):
        if source not in sources:
            continue
        for path in _candidates(folder):
            info = _info(path, source)
            if info.id == template_id:
                return info
    return None


def companion_files(py_path: str) -> list:
    """The files that travel with a procedure: its sibling ``<stem>.md`` and every
    ``templates/<stem>.*`` — as ``(src, path relative to the procedures folder)``."""
    folder = os.path.dirname(py_path)
    stem = os.path.splitext(os.path.basename(py_path))[0]
    out = []
    md = os.path.join(folder, stem + ".md")
    if os.path.isfile(md):
        out.append((md, stem + ".md"))
    tdir = os.path.join(folder, "templates")
    try:
        names = sorted(os.listdir(tdir))
    except OSError:
        names = []
    for n in names:
        if os.path.splitext(n)[0] == stem and os.path.isfile(os.path.join(tdir, n)):
            out.append((os.path.join(tdir, n), "templates/" + n))
    return out


def copy_into_project(info: TemplateInfo, project_dir: str) -> str:
    """Copy the template's ``.py`` and its companions into ``<project>/procedures/``
    (overwriting older copies: this is also *Update from library*) and return the
    project path of the ``.py``. A project template is returned as is."""
    dest_dir = project_procedures_dir(project_dir)
    if info.source == "project" and os.path.dirname(os.path.realpath(info.path)) == \
            os.path.realpath(dest_dir):
        return info.path
    files = [(info.path, os.path.basename(info.path)), *companion_files(info.path)]
    for src, rel in files:
        with open(src, "rb") as fh:
            data = fh.read()
        atomic_write(os.path.join(dest_dir, *rel.split("/")), data)
    return os.path.join(dest_dir, os.path.basename(info.path))


def library_counterpart(instance_path: str) -> "TemplateInfo | None":
    """The library or built-in template with the same ID as the project file at
    ``instance_path`` (the user library first), or None."""
    meta = load_metadata(instance_path)
    return find_template(meta.id, None, sources=("library", "builtin"))


def _bundle_shas(py_path: str) -> dict:
    out = {}
    for src, rel in [(py_path, "@py"), *companion_files(py_path)]:
        try:
            out[rel] = sha256_file(src)
        except OSError:
            out[rel] = ""
    return out


def library_differs(instance_path: str) -> bool:
    """True when the library copy of this project procedure (its ``.py`` or a
    companion template) differs from the project's: the card then offers *Update
    from library*. False when there is no library counterpart."""
    lib = library_counterpart(instance_path)
    if lib is None:
        return False
    return _bundle_shas(lib.path) != _bundle_shas(instance_path)


def remove_copy(path: str) -> None:
    """Delete a project copy and its companions (used when the last instance of a
    template is removed and the user asks to drop the file too)."""
    for src, _rel in [(path, ""), *companion_files(path)]:
        try:
            os.remove(src)
        except FileNotFoundError:
            pass
    tdir = os.path.join(os.path.dirname(path), "templates")
    if os.path.isdir(tdir) and not os.listdir(tdir):
        shutil.rmtree(tdir, ignore_errors=True)
