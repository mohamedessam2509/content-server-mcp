"""Optional, advisory labels for the integer ``event_type`` on an audit row.

The Content Server 26.4 REST specification types ``event_type`` as an integer and
publishes no enum for it, so the integer stays the stored value and the only
value the connector relies on. OpenText's *System Administration Guide* for CE
26.1, section 18.1 ("Auditable Events", Table 18-1, pp. 346-366) does publish an
Event -> Audit ID mapping, and says it applies to later releases unless
superseded. A complete, release-specific 26.4 mapping could not be verified, and
the guide notes that optional modules add events of their own, so this map is:

* **optional** - a caller asks for labels (``include_labels``); the default
  answer carries integers only;
* **incomplete by design** - a code that is not listed gets no label instead of a
  guess, and nothing here filters or compares on a label;
* **never authoritative** - the integer is what an agent should branch on, and
  what the audit ``where_type`` filter takes.
"""

from __future__ import annotations

# IDs as listed in System Administration Guide CE 26.1, Table 18-1. Not a closed
# 26.4 enum: treat an absent code as "unlabelled", never as "unknown event".
AUDIT_EVENT_LABELS: dict[int, str] = {
    0: "unregistered",
    1: "create",
    2: "delete",
    4: "copy",
    5: "rename",
    9: "permissions_changed",
    11: "version_added",
    12: "version_deleted",
    16: "rendition_created",
    17: "rendition_deleted",
}


def label_for(event_type: int | None) -> str | None:
    """The advisory label for one audit ``event_type``, or ``None``.

    ``None`` means "this connector has no verified label for that code", which is
    the honest answer for anything outside the table above - not an error, and
    not a reason to hide the integer.
    """
    if event_type is None:
        return None
    return AUDIT_EVENT_LABELS.get(event_type)
