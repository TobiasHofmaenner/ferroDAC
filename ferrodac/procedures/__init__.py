"""Procedures — trigger-based analysis scripts that write the report (DESIGN §18.4).

The Qt-free core: a procedure is a Python file that declares its sinks and params
and reacts to triggers (a tag, a threshold crossing, a closed recording, a
predicate, a window run); its handler gets a ``ctx`` that reads data in data time,
files result tags, renders charts and upserts a templated block under a heading of
the project doc. The app adapts this package through an injected ``Services``
object (services.py); nothing here imports Qt.

Procedure files import their decorators from here::

    from ferrodac.procedures import on_tag, on_threshold
"""

from .context import AssetPath, Context, InstanceRef, ProjectRef, SinkHandle
from .contract import (Cancelled, ProcedureError, ProcedureLoadError, ProcedureMeta,
                       Timeout, is_trusted, load_metadata, load_module, on_event,
                       on_recording, on_span, on_tag, on_threshold, trust)
from .events import PredicateEvent, ReadingEvent, SpanEvent, TagEvent, ThresholdEvent
from .loader import (TemplateInfo, copy_into_project, discover_templates,
                     library_differs)
from .runner import (InstanceSpec, InstanceState, ProcedureRunner, RunLog, RunOutcome,
                     Status)
from .services import NOT_PLACED, PlotJob, Services

__all__ = [
    "on_tag", "on_threshold", "on_recording", "on_event", "on_span",
    "Timeout", "Cancelled", "ProcedureError", "ProcedureLoadError",
    "ProcedureRunner", "InstanceSpec", "InstanceState", "RunOutcome", "RunLog", "Status",
    "Context", "InstanceRef", "ProjectRef", "SinkHandle", "AssetPath",
    "Services", "PlotJob", "NOT_PLACED",
    "TagEvent", "ThresholdEvent", "ReadingEvent", "SpanEvent", "PredicateEvent",
    "ProcedureMeta", "load_metadata", "load_module", "is_trusted", "trust",
    "TemplateInfo", "discover_templates", "copy_into_project", "library_differs",
]
