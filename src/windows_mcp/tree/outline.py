"""Expandable (outline) view of the UI tree.

A full Snapshot walks every window against one shared element budget, so a single huge
window (a chat transcript split into hundreds of word nodes) starves the rest. The outline
view instead hands the model the top level first — one line per window with the number of
children it hides — and lets it expand only the subtree it needs, with the element budget
applying to each expansion separately.

Node ids:
  * a window is its HWND in decimal (the ``Handle`` column of the window list);
  * an element is ``"<hwnd>:<n>"``, issued by a per-process :class:`NodeRegistry` that remembers
    how to find the element again (child-index path from the window plus UIA RuntimeId).

An id is re-resolved against the live UI on every use and verified by RuntimeId, so a stale id
fails with ``NODE_GONE`` instead of silently addressing a different element. Ids issued by an
earlier backend process (the backend restarts after a lease is released) fail with
``UNKNOWN_NODE``.
"""

from __future__ import annotations

import re
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Optional

DEFAULT_EXPAND_DEPTH = 2
FULL_TREE_DEPTH = -1
MAX_REGISTRY_ENTRIES = 20000
MAX_TEXT_CHARS = 300
# Text read to count a document's words; longer documents are reported as "<count>+".
WORD_COUNT_TEXT_LIMIT = 100_000

# Control types that become an outline level when they carry a name. Unnamed ones stay
# transparent: their children are lifted into the nearest named ancestor.
OUTLINE_CONTAINER_TYPE_NAMES = frozenset(
    [
        "PaneControl",
        "GroupControl",
        "CustomControl",
        "ToolBarControl",
        "TabControl",
        "MenuBarControl",
        "MenuControl",
        "ListControl",
        "TreeControl",
        "DataGridControl",
        "TableControl",
        "TitleBarControl",
        "StatusBarControl",
        "HeaderControl",
        "DocumentControl",
    ]
)

# Children that only repeat their parent's label (the text inside a button or a link) are not
# counted as hidden children — otherwise every button would advertise a useless "[+1]".
_TRIVIAL_CHILD_TYPE_NAMES = frozenset(["TextControl", "ImageControl"])

_NODE_ID_RE = re.compile(r"^\s*(\d+)(?::(\d+))?\s*$")


class NodeLookupError(ValueError):
    """An outline node id could not be resolved to a live UI element.

    ``code`` is one of ``BAD_NODE_ID``, ``UNKNOWN_NODE``, ``NODE_GONE``, ``NODE_HIDDEN``,
    ``NODE_EXCLUDED``; the message starts with the code so it survives any error wrapping.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass
class NodeRef:
    """Everything needed to find an outline element again."""

    hwnd: int
    path: tuple[int, ...]
    runtime_id: Optional[tuple[int, ...]]
    control_type: str
    name: str
    # Word boxes have no UIA element of their own: they resolve to the stored point.
    static_point: Optional[tuple[int, int]] = None


@dataclass
class OutlineContext:
    """Per-expansion settings threaded through ``Tree.tree_traversal``."""

    hwnd: int
    max_depth: int
    pending_root: bool = True
    # Word boxes (one node per visible word) only on explicit request for the expanded element.
    root_words: bool = False


def parse_node_id(value: Any) -> tuple[int, Optional[str]]:
    """Split a node id into ``(hwnd, element_id)``; ``element_id`` is None for a window."""
    if isinstance(value, bool):
        raise NodeLookupError("BAD_NODE_ID", f"{value!r} is not a node id")
    if isinstance(value, float):
        # "658220:12" must never round-trip through a number: as 658220.10 vs 658220.1 a
        # decimal id would silently address another element.
        raise NodeLookupError(
            "BAD_NODE_ID",
            f"{value!r} is a number; pass node ids as strings exactly as Snapshot prints them",
        )
    if isinstance(value, int):
        if value <= 0:
            raise NodeLookupError("BAD_NODE_ID", f"{value!r} is not a node id")
        return value, None
    if not isinstance(value, str):
        raise NodeLookupError("BAD_NODE_ID", f"{value!r} is not a node id")
    match = _NODE_ID_RE.match(value)
    if not match:
        raise NodeLookupError(
            "BAD_NODE_ID",
            f"{value!r} is not a node id; use a window id like \"658220\" or an element id "
            "like \"658220:12\" from a Snapshot",
        )
    hwnd = int(match.group(1))
    if hwnd <= 0:
        raise NodeLookupError("BAD_NODE_ID", f"{value!r} is not a node id")
    if match.group(2) is None:
        return hwnd, None
    return hwnd, f"{hwnd}:{int(match.group(2))}"


def visible_text(text: str) -> str:
    """Collapse whitespace and drop private-use/format characters (icon glyphs, ZWSP)."""
    kept = "".join(
        ch for ch in (text or "") if unicodedata.category(ch) not in ("Co", "Cf", "Cs")
    )
    return " ".join(kept.split())


def is_trivial_child(control_type_name: str, child_name: str, parent_name: str) -> bool:
    """True for a text/image child that adds nothing beyond its parent's own label."""
    if control_type_name not in _TRIVIAL_CHILD_TYPE_NAMES:
        return False
    text = visible_text(child_name).casefold()
    return not text or text in visible_text(parent_name).casefold()


def clip_text(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    text = visible_text(text)
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


class NodeRegistry:
    """Issues element ids and remembers how to find the elements again.

    Ids are never reused within a process. The same live element (same window and RuntimeId)
    keeps its id across expansions. The registry is bounded; the oldest ids are forgotten
    first and then resolve to ``UNKNOWN_NODE``.
    """

    def __init__(self, max_entries: int = MAX_REGISTRY_ENTRIES) -> None:
        self.max_entries = max(1, max_entries)
        self._refs: "OrderedDict[str, NodeRef]" = OrderedDict()
        self._by_identity: dict[tuple[int, tuple[int, ...]], str] = {}
        self._next_seq: dict[int, int] = {}

    def __len__(self) -> int:
        return len(self._refs)

    def register(self, ref: NodeRef) -> str:
        identity = (ref.hwnd, ref.runtime_id) if ref.runtime_id else None
        if identity is not None:
            existing = self._by_identity.get(identity)
            if existing is not None and existing in self._refs:
                self._refs[existing] = ref
                self._refs.move_to_end(existing)
                return existing
        seq = self._next_seq.get(ref.hwnd, 0) + 1
        self._next_seq[ref.hwnd] = seq
        node_id = f"{ref.hwnd}:{seq}"
        self._refs[node_id] = ref
        if identity is not None:
            self._by_identity[identity] = node_id
        while len(self._refs) > self.max_entries:
            old_id, old_ref = self._refs.popitem(last=False)
            if old_ref.runtime_id:
                key = (old_ref.hwnd, old_ref.runtime_id)
                if self._by_identity.get(key) == old_id:
                    del self._by_identity[key]
        return node_id

    def get(self, node_id: str) -> NodeRef:
        ref = self._refs.get(node_id)
        if ref is None:
            raise NodeLookupError(
                "UNKNOWN_NODE",
                f"node {node_id} was not issued by this Wind-MCP backend (ids do not survive a "
                "backend restart after Release or idle unload). Call Snapshot() and expand again.",
            )
        return ref

    def update_path(self, node_id: str, path: tuple[int, ...]) -> None:
        ref = self._refs.get(node_id)
        if ref is not None:
            ref.path = path

