"""Names a NEWER ferroDAC owns: the forward-compat guards (DESIGN §23.8, release
1.4.1).

Later versions put two things on today's shared channels that this version must
neither show as its own nor change:

* **The Lab** — the reserved hub project id ``ferrodac-lab`` (DESIGN §23.2.2,
  A-12): one repository per hub for instruments, campaigns and systems,
  provisioned through the ordinary project record. Here it is listed as
  ``LAB_LABEL`` and can never be opened, switched to, renamed, curated,
  published or synced. Its record and its cache folder are still stored exactly
  as the hub sends them (``ProjectManager`` keeps the copy; it only never lists
  or activates it), so nothing is lost and a later upgrade finds it as it was.
* **Campaign events** — tags of kind ``campaign-event`` written as SYSTEM tags
  (create-once; the payload is the canonical event JSON; the id is the event's
  hash). Here they are read-only: never edited, dragged, relabelled, re-filed or
  deleted, and never shown (Events, chart tag lines, the Timeline, tag search
  and filters, ``tag.list``, ``tags.csv``). They stay in the tag catalog exactly
  as received (``tags.json``, the connect-time re-push of the unchanged live
  copy). The kind alone is reserved for new writes (no new tag of it, no tag
  changed to it); a tag a user gave that free-text kind before 1.4.1 (any origin
  but SYSTEM) stays an ordinary tag: shown and editable as before.

Stdlib only and Qt-free: the project manager, the tag model, the local API and
the procedures all ask the same predicates. A NEW module on purpose: the deployed
hub imports ``core.wirecheck`` and ``core.projects``, so no existing function's
behaviour changes (``is_safe_id`` stays exactly as it is).
"""

from __future__ import annotations

# -- the Lab ---------------------------------------------------------------------
LAB_PROJECT_ID = "ferrodac-lab"
LAB_LABEL = "Lab (needs a newer ferroDAC)"
LAB_TIP = ("The Lab: instruments, campaigns and systems shared by every bench on "
           "this hub. It needs a newer ferroDAC; this version keeps it as it is "
           "and does not open, change or sync it.")


def lab_tip(path: str = "") -> str:
    """The Lab row's tooltip: ``LAB_TIP`` and, when a copy is held here, where its
    folder is (work a 1.4.0 bench saved in it stays there, untouched)."""
    return f"{LAB_TIP}\nIts folder is kept at {path}" if path else LAB_TIP


def is_reserved_project_id(pid) -> bool:
    """True for a project id a newer ferroDAC owns (the Lab). Case-insensitive:
    on Windows and macOS ``Ferrodac-Lab`` names the same cache folder."""
    return isinstance(pid, str) and pid.strip().casefold() == LAB_PROJECT_ID


def lab_refusal(action: str = "opened") -> str:
    """The one sentence every refused Lab action shows: ``action`` is a past
    participle ("opened", "renamed", "synced", …)."""
    return (f"The Lab ({LAB_PROJECT_ID}) needs a newer ferroDAC: it cannot be "
            f"{action} on this version.")


class ReservedProjectError(ValueError):
    """A local action on the Lab project, refused (``lab_refusal``)."""


# -- campaign events -------------------------------------------------------------
CAMPAIGN_EVENT_KIND = "campaign-event"
RESERVED_TAG_KINDS = frozenset({CAMPAIGN_EVENT_KIND})
# the origin a newer ferroDAC writes them with (``core.tag.ORIGIN_SYSTEM``, spelled
# out here to keep this module stdlib-only; a test holds the two equal). No
# version of ferroDAC up to 1.4.1 writes a SYSTEM tag itself.
RESERVED_TAG_ORIGIN = "system"

READ_ONLY_TAG = ("This tag is a campaign event written by a newer ferroDAC: it is "
                 "read-only on this version.")
RESERVED_KIND = (f"The tag type “{CAMPAIGN_EVENT_KIND}” is reserved for campaign "
                 "events written by a newer ferroDAC: pick another type.")


def is_reserved_tag_kind(kind) -> bool:
    """True for a tag kind a newer ferroDAC owns (exactly as it writes it)."""
    return isinstance(kind, str) and kind in RESERVED_TAG_KINDS


def is_reserved_tag(tag) -> bool:
    """True for a campaign event (a Marker, or a marker dict): a tag of a reserved
    kind written as a SYSTEM tag, as only a newer ferroDAC does. Read-only and
    never shown on this version, kept in the catalog as received.

    Not for a tag that merely carries the kind: a user, device or procedure tag a
    pre-1.4.1 bench gave the free-text type ``campaign-event`` stays an ordinary
    tag (shown, editable) — hiding it would hide the user's own data. New writes
    of the kind are refused by ``is_reserved_tag_kind`` instead."""
    if isinstance(tag, dict):
        kind, origin = tag.get("kind"), tag.get("origin_kind")
    else:
        kind, origin = getattr(tag, "kind", None), getattr(tag, "origin_kind", None)
    return is_reserved_tag_kind(kind) and origin == RESERVED_TAG_ORIGIN


class ReadOnlyTagError(ValueError):
    """A local change to a campaign event (or a new tag of its kind), refused."""
