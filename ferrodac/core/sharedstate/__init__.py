"""The merge of a project's shared files, when two benches changed the same one.

Pure functions: no git, no disk, no clock, no Qt. The same input gives the same bytes on
every bench, which is what lets every bench merge for itself without asking the others.

    classify(relpath)                              which kind of file it is
    merge_file(relpath, base, ours, theirs, sides) three versions of its bytes -> one
    merge3(schema, base, ours, theirs, sides)      the same on parsed documents
    Side(at, ref, by, bench, version, changes=)    who changed the file on each side
    open_conflicts(schema, document)               what is still to be decided in it
    answer.py                                      a person decides one of these
    follow_ids(files, renamed)                     what names an item with a new id
    check(tree, rules)                             rules that span several files
    to_switch_off(before, after)                   procedures a sync must not start

Where to read on: types.py (what a schema says), table.py (which file has which),
schema_layout.py, schema_project.py and schema_procedures.py (the files themselves),
conflicts.py (what a mark looks like), ids.py (the same id made on two benches),
tree.py (what spans files), merge3.py (the merge itself). DESIGN §8.6.
"""

from .conflicts import KEY as CONFLICTS
from .files import (
    BYTES,
    CODE,
    DOCUMENT,
    MANAGED,
    REGENERABLE,
    TYPED,
    Aside,
    FileMerge,
    Kind,
    classify,
    dump,
    merge_file,
)
from .merge3 import Change, Merged, Side, merge3, open_conflicts
from .schema_procedures import to_switch_off
from .tree import Place, Rule, check, follow_ids

__all__ = [
    "BYTES", "CODE", "CONFLICTS", "DOCUMENT", "MANAGED", "REGENERABLE", "TYPED",
    "Aside", "Change", "FileMerge", "Kind", "Merged", "Place", "Rule", "Side",
    "check", "classify", "dump", "follow_ids", "merge3", "merge_file", "open_conflicts",
    "to_switch_off",
]
