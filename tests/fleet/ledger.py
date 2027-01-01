"""Who changed what, having seen what: at the end it says of every edit where it is.

A slot is a thing that can be edited: ("title", layout, chart), ("bm", bookmark), ("name",).
Every edit puts a new token into one, a deletion a token that begins with DEL. An edit is
fine when the slot ends with its token, or with one whose author had seen it: directly, or
because his own predecessor had. Otherwise it is *asked* when an open question holds it, or
somebody answered that question while seeing it, and *lost* when none of this is so.
"""

from __future__ import annotations

import json

from ferrodac.core.recordmerge import is_layout

from .contents import charts, doc_of, marks, open_marks, slots


class Ledger:
    def __init__(self, start: dict):
        self.sees: dict = {}            # (slot, token) -> the tokens its author had before him
        self.ops: list = []             # (slot, token, bench, time)
        self.at: dict = {}              # (slot, deletion) -> what was known of the slot then
        self.decided: set = set()       # (slot, token): in a question that somebody had in
        #                                 front of him when he edited that very thing
        for slot, token in slots(start)[0].items():
            self.sees[(slot, token)] = set()

    def edit(self, slot, before, token, bench, t) -> None:
        self.sees[(slot, token)] = set(before)
        self.ops.append((slot, token, bench, t))

    def answer(self, files: dict, slot) -> None:
        """``slot`` is edited by somebody who has ``files`` in front of him: that answers
        the open questions about it."""
        for rel, m in marks(files):
            if not self._about(files, slot, rel, m.get("field", "")):
                continue
            text = json.dumps(m)
            for s, token, _bench, _t in self.ops:
                if not token.startswith("DEL"):
                    if json.dumps(token) in text:
                        self.decided.add((s, token))
                elif "deleted" in text and self._deletes(files, slot, s, rel, m.get("field", "")):
                    self.decided.add((s, token))

    def _about(self, files, slot, rel, where) -> bool:
        if where == "":                 # the layout as a whole
            return slot[0] in ("lay", "panel", "title") and rel == f"layouts/{slot[1]}.json"
        if is_layout(rel):
            return slot[0] in ("panel", "title") and rel == f"layouts/{slot[1]}.json" \
                and f"[{self._id(files, slot)}]" in where
        return where.split("[")[0].split("/")[0] == {
            "name": "name", "desc": "description", "bm": "favorites",
            "src": "sources"}.get(slot[0])

    def _deletes(self, files, slot, s, rel, where) -> bool:
        if s[0] == "lay":
            return where == "" and rel == f"layouts/{s[1]}.json"
        if s[0] == "panel":
            return rel == f"layouts/{s[1]}.json" and where.endswith(f"[{self._id(files, s)}]")
        return s[0] in ("bm", "src") and s == slot

    def known(self, slot, tokens) -> set:
        """The tokens, and all that their authors had seen."""
        out, todo = set(), list(tokens)
        while todo:
            t = todo.pop()
            if t not in out:
                out.add(t)
                todo.extend(self.sees.get((slot, t), ()))
        return out

    def judge(self, files: dict, more=()) -> "tuple[list, list, list]":
        """(lost, asked, doubled). ``more``: open questions of other places than these files
        (another bench, the hub), as (relpath, entry)."""
        final, twice = slots(files)
        there = [*open_marks(files), *more]
        text = json.dumps([m for _rel, m in there])
        below = set()                   # what the alternatives of open questions knew
        for slot, token, _bench, _t in self.ops:
            if token.startswith("DEL"):     # it went with something deleted knowingly
                below |= {(s, x) for (s, d), known in self.at.items() if d == token
                          for x in known}
            elif json.dumps(token) in text:
                below |= {(slot, k) for k in self.known(slot, [token])}
        lost, asked = [], []
        for op in self.ops:
            slot, token = op[:2]
            if (slot, token) in self.decided or slot in twice and self._in_twin(files, slot, token):
                continue                # (a doubled chart is counted as that, not as lost)
            known = self.known(slot, [final[slot]]) if slot in final else self._went(slot)
            if token in known or (slot, token) in below:
                continue
            if token.startswith("DEL"):     # undone: a question speaks of this item's deletion
                found = any("deleted" in (t := json.dumps(m)) and slot[-1] in t
                            or slot[0] == "src" and m.get("field") == "sources"
                            or m.get("field", "").endswith(f"[{self._id(files, slot)}]")
                            for _rel, m in there)
            else:
                found = json.dumps(token)[1:-1] in text
            (asked if found else lost).append(op)
        return lost, asked, twice

    def _went(self, slot) -> set:
        """What was known of something that is not there any more: by whoever deleted it, or
        the chart or the layout it was in."""
        parent = ("panel", *slot[1:]) if slot[0] == "title" else slot
        ends = [o[1] for o in self.ops if o[0] == parent and o[1].startswith("DEL")]
        if parent[0] == "panel":
            ends += [o[1] for o in self.ops if o[0] == ("lay", slot[1])
                     and o[1].startswith("DEL")]
        known = set()
        for e in ends:
            known |= self.known(parent, [e]) | self.known(slot, [e]) | self.at.get((slot, e), set())
            known |= self.known(("lay", slot[1] if len(slot) > 1 else ""), [e])
        return known

    def _in_twin(self, files, slot, token) -> bool:
        doc = doc_of(files, f"layouts/{slot[1]}.json")
        return doc is not None and any(
            p["state"]["ylabel"] == slot[2]
            and token in (p["title"], *self.known(slot, [p["title"]])) for p in charts(doc))

    @staticmethod
    def _id(files, slot) -> str:
        """The id a chart has in these files."""
        doc = doc_of(files, f"layouts/{slot[1]}.json") if slot[0] in ("panel", "title") else None
        return next((p["id"] for p in charts(doc) if p["state"]["ylabel"] == slot[2]), "\0") \
            if doc else "\0"

    def false_question(self, alternatives) -> bool:
        """Whether one alternative was made knowing the other: nothing to ask then."""
        return bool(self.older(alternatives))

    def older(self, alternatives) -> set:
        """Those of them that the author of another one knew."""
        tokens = [json.loads(t) for t in alternatives if t[0] == '"']
        return {o for (slot, token), before in self.sees.items() if token in tokens
                for o in tokens if o != token and o in self.known(slot, before)}
