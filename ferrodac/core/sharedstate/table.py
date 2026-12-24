"""Which file of a project is what: the first row whose pattern matches counts.

To make the app merge a new file type, write its schema (types.py has an example) and
add a row here. Nothing else in the package knows any file.
"""

from __future__ import annotations

from .files import Kind

TABLE: list[tuple[str, Kind]] = []
