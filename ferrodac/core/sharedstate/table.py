"""Which file of a project is what: the first row whose pattern matches counts.

To make the app merge a new file type, write its schema (types.py has an example) and
add a row here. Nothing else in the package knows any file.

There is no row for "everything else" on purpose. ``classify`` calls a file without one
BYTES, and that is right for what a person puts into the folder. But for a file that the
app writes it has to be a decision, so tests/test_sharedstate_table.py fails when one has
no row.
"""

from __future__ import annotations

from . import schema_layout, schema_procedures, schema_project
from .files import BYTES, CODE, DOCUMENT, MANAGED, REGENERABLE, Kind

_BYTES = Kind(BYTES)

#: where a merge puts the version of a file that it could not merge
CONFLICTS_DIR = "conflicts"

TABLE: list[tuple[str, Kind]] = [
    # Whatever a copy in there is called: it is what somebody had, and only a person changes
    # or deletes it.
    (f"{CONFLICTS_DIR}/**", _BYTES),
    ("project.json", schema_project.PROJECT_KIND),
    ("sources.json", schema_project.SOURCES_KIND),
    ("source_names.json", schema_project.NAMES_KIND),
    ("source_colors.json", schema_project.COLORS_KIND),
    ("procedures/instances.json", schema_procedures.KIND),
    ("layouts/*.json", schema_layout.KIND),
    # What the app put aside because it could not read or restore it, and the copies of a
    # first sync, "sources (copy from <bench> <date>).json". They change no more, and one
    # is only what its name says as long as it stands where that is looked for.
    ("**/*.restore-failed-*", _BYTES),
    ("procedures/instances.json.bad-*", _BYTES),
    ("* (copy from *).json", _BYTES),
    ("procedures/**/*.bak", _BYTES),
    # A procedure's script, its text (<name>.md) and its templates: a bench trusts the
    # three as they are, together. So not even the text is a document.
    ("procedures/**", Kind(CODE)),
    # Written again by every run of the procedure; the other files of the folder are of
    # recordings and exports, each in a folder of its own.
    ("reports/procedures/**", Kind(REGENERABLE)),
    ("reports/**", _BYTES),
    ("media/**", _BYTES),
    ("papers/**", _BYTES),
    ("**/*.md", Kind(DOCUMENT)),
    ("**/*.txt", Kind(DOCUMENT)),
    ("docs/**", _BYTES),
    (".gitignore", Kind(MANAGED)),
]
