from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


_ACTION_MAP: dict[str, str] = {
    "edit": "fill",
    "check box": "toggle",
    "checkbox": "toggle",
    "combo box": "select",
    "combobox": "select",
    "slider": "slide",
    "radio button": "select",
    "document": "scroll",
}


def _action_for(control_type: str) -> str:
    return _ACTION_MAP.get(control_type.lower(), "click")


def _node_meta_str(metadata: dict[str, Any]) -> str:
    parts = []
    if metadata.get("has_focused"):
        parts.append("focused")
    if metadata.get("is_password"):
        parts.append("password")
    value = metadata.get("value")
    # Compare against None rather than testing truthiness: a slider sitting at its
    # minimum reports value 0.0, which is falsy, so a plain `if value` silently hides
    # the value of every zeroed volume/brightness/zoom control.
    if value is not None and value not in ("", "(empty)"):
        parts.append(f'value:"{value}"')
    # Range bounds are meaningless for most controls but essential for a slider -- without
    # them an agent knows the current value yet has no idea how far it can be moved.
    minimum, maximum = metadata.get("min"), metadata.get("max")
    if minimum is not None and maximum is not None:
        parts.append(f"range:{minimum}-{maximum}")
    toggle = metadata.get("toggle_state")
    if toggle:
        parts.append(f"toggle:{toggle}")
    state = metadata.get("expand_collapse_state")
    if state:
        parts.append(f"state:{state}")
    shortcut = metadata.get("shortcut")
    if shortcut:
        parts.append(f"shortcut:{shortcut}")
    word_count = metadata.get("word_count")
    if word_count:
        parts.append(f"words:{word_count}")
    if not parts:
        return ""
    return "  " + "  ".join(f"[{p}]" for p in parts)


def _scroll_meta_str(metadata: dict[str, Any]) -> str:
    parts = []
    if metadata.get("has_focused"):
        parts.append("focused")
    if metadata.get("vertical_scrollable"):
        pct = metadata.get("vertical_scroll_percent", 0)
        parts.append(f"v:{pct}%")
    if metadata.get("horizontal_scrollable"):
        pct = metadata.get("horizontal_scroll_percent", 0)
        parts.append(f"h:{pct}%")
    if not parts:
        return ""
    return "  " + "  ".join(f"[{p}]" for p in parts)


def _render_tree(nodes: list, meta_fn) -> str:
    windows: dict[str, list] = {}
    for node in nodes:
        windows.setdefault(node.window_name, []).append(node)

    lines = []
    for window_name, window_nodes in windows.items():
        lines.append(f'window "{window_name}"')
        for i, node in enumerate(window_nodes):
            connector = "└──" if i == len(window_nodes) - 1 else "├──"
            coords = node.center.to_string()
            ctrl = node.control_type.lower()
            name = node.name
            action = _action_for(ctrl)
            meta = meta_fn(node.metadata)
            lines.append(f'{connector} {coords} {ctrl} "{name}"  [action: {action}]{meta}')
        lines.append("")
    return "\n".join(lines).rstrip()


def _truncation_note(element_limit: int) -> str:
    return (
        f"... [truncated: reached the {element_limit}-element capture limit — "
        "some elements were not visited. Narrow the view (filter by window, scroll to "
        "the area of interest, use_dom=True for a browser page) or raise "
        "WINDOWS_MCP_MAX_TREE_ELEMENTS for a complete tree.]"
    )


# ---------------------------------------------------------------------------
# Semantic tree — full parent-child hierarchy (Option B)
# ---------------------------------------------------------------------------

@dataclass
class SemanticNode:
    """A node in the semantic UI tree.

    element_type is one of:
      'desktop'     — synthetic root
      'window'      — top-level window
      'structural'  — named container (toolbar, group, pane, …)
      'interactive' — actionable element with (x,y) coords
      'scrollable'  — scrollable region with (x,y) coords
    """
    control_type: str
    element_type: str
    name: str = ""
    window_name: str = ""
    center: Optional["Center"] = None
    bounding_box: Optional["BoundingBox"] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    children: list["SemanticNode"] = field(default_factory=list)
    # Outline (expandable) view only — see tree/outline.py.
    node_id: Optional[str] = None
    collapsed: int = 0
    path: Optional[tuple[int, ...]] = None
    runtime_id: Optional[tuple[int, ...]] = None

    def add_child(self, child: "SemanticNode") -> None:
        self.children.append(child)


def _format_semantic_node(node: SemanticNode) -> str:
    ctrl = node.control_type.lower()
    name = node.name
    if node.element_type == "window":
        return f'window "{name}"'
    if node.element_type == "structural":
        return f'{ctrl} "{name}"'
    if node.element_type in ("interactive", "scrollable"):
        coords = node.center.to_string() if node.center else "(?)"
        action = _action_for(ctrl)
        meta = _node_meta_str(node.metadata) if node.element_type == "interactive" else _scroll_meta_str(node.metadata)
        return f'{coords} {ctrl} "{name}"  [action: {action}]{meta}'
    return f'{ctrl} "{name}"'


def _render_semantic_node(node: SemanticNode, lines: list[str], prefix: str, is_last: bool) -> None:
    if node.element_type == "desktop":
        lines.append("desktop")
    else:
        connector = "└── " if is_last else "├── "
        lines.append(f"{prefix}{connector}{_format_semantic_node(node)}")

    if not node.children:
        return

    extension = "    " if is_last else "│   "
    new_prefix = prefix + extension
    for i, child in enumerate(node.children):
        _render_semantic_node(child, lines, new_prefix, i == len(node.children) - 1)


_OUTLINE_TOP_HINT = (
    "Top level only. Expand one entry with Snapshot(node=\"<id>\") (depth=2 by default); "
    "[+N] = N children not shown yet. Snapshot(depth=-1) gives the old full tree."
)


def _outline_truncation_note(element_limit: int) -> str:
    return (
        f"... [truncated: this expansion reached the {element_limit}-element limit — expand a "
        "deeper node with Snapshot(node=\"<id>\"), lower depth, or pass region.]"
    )


def _one_line(text: str) -> str:
    return " ".join((text or "").split())


def _format_outline_node(node: SemanticNode) -> str:
    node = _single_line_view(node)
    ctrl = node.control_type.lower()
    ident = f"[{node.node_id}] " if node.node_id else ""
    more = f"  [+{node.collapsed}]" if node.collapsed else ""
    if node.element_type == "window":
        parts = [f'{ident}window "{node.name}"']
        status = node.metadata.get("status")
        if status:
            parts.append(str(status).lower())
        if node.bounding_box is not None:
            parts.append(node.bounding_box.xyxy_to_string())
        if node.metadata.get("active"):
            parts.append("[active]")
        if node.metadata.get("excluded"):
            parts.append("[excluded from traversal]")
        return "  ".join(parts) + more
    coords = f"{node.center.to_string()} " if node.center else ""
    if node.element_type == "structural":
        return f'{ident}{coords}{ctrl} "{node.name}"{more}'
    if node.element_type in ("interactive", "scrollable"):
        action = _action_for(ctrl)
        meta = (
            _node_meta_str(node.metadata)
            if node.element_type == "interactive"
            else _scroll_meta_str(node.metadata)
        )
        return f'{ident}{coords}{ctrl} "{node.name}"  [action: {action}]{meta}{more}'
    return f'{ident}{coords}{ctrl} "{node.name}"{more}'


def _single_line_view(node: SemanticNode) -> SemanticNode:
    """A shallow copy whose name and string metadata fit on one output line."""
    metadata = {
        key: _one_line(value) if isinstance(value, str) else value
        for key, value in node.metadata.items()
    }
    return SemanticNode(
        control_type=node.control_type, element_type=node.element_type, name=_one_line(node.name),
        window_name=node.window_name, center=node.center, bounding_box=node.bounding_box,
        metadata=metadata, node_id=node.node_id, collapsed=node.collapsed,
    )


def prune_empty_outline(node: SemanticNode, is_root: bool = True) -> bool:
    """Drop structural outline nodes that ended up with nothing in or under them."""
    node.children = [child for child in node.children if prune_empty_outline(child, False)]
    if is_root or node.element_type != "structural":
        return True
    return bool(node.children) or node.collapsed > 0


def _render_outline_children(node: SemanticNode, lines: list[str], prefix: str) -> None:
    for i, child in enumerate(node.children):
        is_last = i == len(node.children) - 1
        connector = "└── " if is_last else "├── "
        lines.append(f"{prefix}{connector}{_format_outline_node(child)}")
        if child.children:
            _render_outline_children(child, lines, prefix + ("    " if is_last else "│   "))


def render_outline(root: SemanticNode | None, mode: str) -> str:
    """Render the top-level or expanded outline with node ids and [+N] markers."""
    if root is None:
        return "No elements"
    lines: list[str] = []
    if mode == "top":
        lines.append(_OUTLINE_TOP_HINT)
        lines.append("desktop")
        _render_outline_children(root, lines, "")
        return "\n".join(lines)
    if not root.children:
        return "No elements"
    for top in root.children:
        lines.append(_format_outline_node(top))
        _render_outline_children(top, lines, "")
    return "\n".join(lines)


def _prune_structural(node: SemanticNode) -> bool:
    """Remove structural nodes that ended up with no children. Returns True = keep."""
    node.children = [c for c in node.children if _prune_structural(c)]
    if node.element_type == "structural" and not node.children:
        return False
    return True


def _reverse_children_order(node: SemanticNode) -> None:
    """Fix child ordering: tree_traversal visits reversed(children) so we reverse back."""
    node.children.reverse()
    for child in node.children:
        _reverse_children_order(child)


@dataclass
class TreeState:
    status: bool = True
    root_node: "TreeElementNode | None" = None
    dom_node: "ScrollElementNode | None" = None
    interactive_nodes: list["TreeElementNode"] = field(default_factory=list)
    scrollable_nodes: list["ScrollElementNode"] = field(default_factory=list)
    dom_informative_nodes: list["TextElementNode"] = field(default_factory=list)
    capture_sec: float = 0.0
    semantic_tree_root: "SemanticNode | None" = None
    truncated: bool = False
    element_limit: int = 0
    # "full" — legacy whole-desktop tree; "top" — windows only; "outline" — one expansion.
    mode: str = "full"

    def semantic_tree_to_string(self) -> str:
        if self.mode in ("top", "outline"):
            text = render_outline(self.semantic_tree_root, self.mode)
            if self.truncated:
                text += "\n\n" + _outline_truncation_note(self.element_limit)
            return text
        if not self.semantic_tree_root:
            return "No elements"
        lines: list[str] = []
        _render_semantic_node(self.semantic_tree_root, lines, "", is_last=True)
        text = "\n".join(lines)
        if self.truncated:
            text += "\n\n" + _truncation_note(self.element_limit)
        return text

    def interactive_elements_to_string(self) -> str:
        if not self.interactive_nodes:
            return "No interactive elements"
        text = _render_tree(self.interactive_nodes, _node_meta_str)
        if self.truncated:
            text += "\n\n" + _truncation_note(self.element_limit)
        return text

    def scrollable_elements_to_string(self) -> str:
        if not self.scrollable_nodes:
            return "No scrollable elements"
        text = _render_tree(self.scrollable_nodes, _scroll_meta_str)
        if self.truncated:
            text += "\n\n" + _truncation_note(self.element_limit)
        return text


@dataclass
class BoundingBox:
    left: int
    top: int
    right: int
    bottom: int
    width: int
    height: int

    @classmethod
    def from_bounding_rectangle(cls, bounding_rectangle: Any) -> "BoundingBox":
        return cls(
            left=bounding_rectangle.left,
            top=bounding_rectangle.top,
            right=bounding_rectangle.right,
            bottom=bounding_rectangle.bottom,
            width=bounding_rectangle.width(),
            height=bounding_rectangle.height(),
        )

    def get_center(self) -> "Center":
        return Center(x=self.left + self.width // 2, y=self.top + self.height // 2)

    def xywh_to_string(self):
        return f"({self.left},{self.top},{self.width},{self.height})"

    def xyxy_to_string(self):
        x1, y1, x2, y2 = self.convert_xywh_to_xyxy()
        return f"({x1},{y1},{x2},{y2})"

    def convert_xywh_to_xyxy(self) -> tuple[int, int, int, int]:
        x1, y1 = self.left, self.top
        x2, y2 = self.left + self.width, self.top + self.height
        return x1, y1, x2, y2


@dataclass
class Center:
    x: int
    y: int

    def to_string(self) -> str:
        return f"({self.x},{self.y})"


@dataclass
class TreeElementNode:
    bounding_box: BoundingBox
    center: Center
    name: str = ""
    control_type: str = ""
    window_name: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def update_from_node(self, node: "TreeElementNode"):
        self.name = node.name
        self.control_type = node.control_type
        self.window_name = node.window_name
        self.bounding_box = node.bounding_box
        self.center = node.center
        self.metadata = node.metadata


@dataclass
class ScrollElementNode:
    name: str
    control_type: str
    window_name: str
    bounding_box: BoundingBox
    center: Center
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class TextElementNode:
    text: str


ElementNode = TreeElementNode | ScrollElementNode | TextElementNode
