"""Expandable (outline) UI tree: top level first, then one subtree per Snapshot call.

See tree/outline.py. A full Snapshot shares one 500-element budget across every window, so
one huge window (a chat transcript split into word nodes) used to starve the rest.
"""

from unittest.mock import MagicMock

import pytest
from windows_mcp.desktop.views import Size
from windows_mcp.tools._snapshot_helpers import resolve_tree_mode
from windows_mcp.tree.budget import TreeElementBudget
from windows_mcp.tree.outline import (
    NodeLookupError,
    NodeRef,
    NodeRegistry,
    OutlineContext,
    clip_text,
    is_trivial_child,
    parse_node_id,
    visible_text,
)
from windows_mcp.tree.service import Tree
from windows_mcp.tree.views import BoundingBox, Center, SemanticNode, TreeState
from windows_mcp.uia import PropertyId, Rect


def make_box(left, top, right, bottom):
    return BoundingBox(left=left, top=top, right=right, bottom=bottom,
                       width=right - left, height=bottom - top)


@pytest.fixture
def tree_instance():
    desktop = MagicMock()
    desktop.get_screen_size.return_value = Size(width=1920, height=1080)
    desktop.get_screen_box.return_value = make_box(0, 0, 1920, 1080)
    return Tree(desktop)


def _control(type_name, name="", rect=(0, 0, 100, 40), runtime_id=None, localized=None):
    control = MagicMock()
    control.CachedIsOffscreen = False
    control.CachedControlTypeName = type_name
    control.CachedIsControlElement = True
    control.CachedBoundingRectangle = Rect(*rect)
    control.CachedIsEnabled = True
    control.CachedIsKeyboardFocusable = False
    control.CachedHasKeyboardFocus = False
    control.CachedName = name
    control.CachedLocalizedControlType = localized or type_name.removesuffix("Control").lower()
    control.CachedAcceleratorKey = ""
    control.CachedHelpText = ""
    control.CachedIsPassword = False
    control.CachedAutomationId = ""
    control.GetCachedPattern.return_value = None

    def cached_property(property_id):
        if property_id == PropertyId.RuntimeIdProperty:
            return list(runtime_id) if runtime_id else []
        if property_id == PropertyId.LegacyIAccessibleValueProperty:
            return name
        return 43  # LegacyIAccessible role: PushButton (see AccessibleRoleNames patch)

    control.GetCachedPropertyValue.side_effect = cached_property
    return control


@pytest.fixture
def ui(monkeypatch):
    """A small fake window: two named panes, an unnamed wrapper, buttons and a list."""
    buttons = [_control("ButtonControl", f"btn{i}", (10 * i, 0, 10 * i + 8, 8), (42, 900 + i))
               for i in range(3)]
    label = _control("TextControl", "btn0", (0, 0, 8, 8))
    buttons[0]._children = [label]
    items = [_control("ButtonControl", f"item{i}", (0, 20 * i, 50, 20 * i + 10), (42, 800 + i))
             for i in range(4)]
    list_pane = _control("PaneControl", "Items", (0, 0, 200, 200), (42, 30))
    list_pane._children = items
    wrapper = _control("PaneControl", "", (0, 0, 300, 300), (42, 20))
    wrapper._children = [list_pane]
    toolbar = _control("ToolBarControl", "Tools", (0, 0, 300, 20), (42, 10))
    toolbar._children = buttons
    window = _control("WindowControl", "App", (0, 0, 400, 400), (42, 1))
    window._children = [toolbar, wrapper]

    def children_of(node, cache_request=None):
        return list(getattr(node, "_children", []))

    monkeypatch.setattr("windows_mcp.tree.service.CachedControlHelper.get_cached_children", children_of)
    monkeypatch.setattr("windows_mcp.tree.service.CachedControlHelper.build_cached_control",
                        lambda node, req=None: node)
    monkeypatch.setattr("windows_mcp.tree.service.AccessibleRoleNames", {43: "PushButton"})
    monkeypatch.setattr("windows_mcp.tree.service.win32gui.IsWindow", lambda hwnd: hwnd == 7000)
    monkeypatch.setattr("windows_mcp.tree.service.ControlFromHandle", lambda hwnd: window)
    monkeypatch.setattr("windows_mcp.tree.service._excluded_process_names", lambda env=None: set())
    monkeypatch.setattr("windows_mcp.tree.service.win32gui.WindowFromPoint", lambda point: 7000)
    monkeypatch.setattr("windows_mcp.tree.service.win32gui.GetAncestor", lambda hwnd, flag: hwnd)
    window.BoundingRectangle = Rect(0, 0, 400, 400)
    window.Name = "App"
    return {"window": window, "toolbar": toolbar, "wrapper": wrapper, "list": list_pane,
            "items": items, "buttons": buttons}


def _lines(state: TreeState) -> list[str]:
    return state.semantic_tree_to_string().splitlines()


def _id_of(state: TreeState, needle: str) -> str:
    line = next(line for line in _lines(state) if needle in line)
    return line.split("]")[0].strip(" [├└─│")


class TestParseNodeId:
    def test_window_and_element_ids(self):
        assert parse_node_id("658220") == (658220, None)
        assert parse_node_id(658220) == (658220, None)
        assert parse_node_id(" 658220:12 ") == (658220, "658220:12")
        assert parse_node_id("658220:012") == (658220, "658220:12")

    @pytest.mark.parametrize("value", ["", "abc", "1:2:3", "658220.12", "-5", "0", True, 0, None, 1.5])
    def test_rejects_garbage(self, value):
        with pytest.raises(NodeLookupError) as info:
            parse_node_id(value)
        assert info.value.code == "BAD_NODE_ID"
        assert str(info.value).startswith("BAD_NODE_ID: ")


class TestNodeRegistry:
    def test_same_element_keeps_its_id_and_ids_are_per_window(self):
        registry = NodeRegistry()
        first = registry.register(NodeRef(7, (0,), (42, 1), "Button", "a"))
        again = registry.register(NodeRef(7, (1,), (42, 1), "Button", "a"))
        other = registry.register(NodeRef(7, (2,), (42, 2), "Button", "b"))
        foreign = registry.register(NodeRef(8, (0,), (42, 1), "Button", "a"))
        assert first == again == "7:1"
        assert other == "7:2"
        assert foreign == "8:1"
        assert registry.get("7:1").path == (1,)

    def test_without_runtime_id_every_registration_is_new(self):
        registry = NodeRegistry()
        assert registry.register(NodeRef(7, (0,), None, "Text", "a")) == "7:1"
        assert registry.register(NodeRef(7, (0,), None, "Text", "a")) == "7:2"

    def test_unknown_and_evicted_ids_fail_with_unknown_node(self):
        registry = NodeRegistry(max_entries=2)
        ids = [registry.register(NodeRef(7, (i,), (42, i), "Button", str(i))) for i in range(3)]
        with pytest.raises(NodeLookupError) as info:
            registry.get(ids[0])
        assert info.value.code == "UNKNOWN_NODE"
        assert registry.get(ids[2]).name == "2"
        # An evicted element gets a fresh id, never the old one back.
        assert registry.register(NodeRef(7, (0,), (42, 0), "Button", "0")) == "7:4"


class TestTextHelpers:
    def test_trivial_children(self):
        assert is_trivial_child("TextControl", "Send", "Send message")
        assert is_trivial_child("TextControl", "  \n ", "x")
        assert is_trivial_child("ImageControl", "", "x")  # icon glyph only
        assert not is_trivial_child("TextControl", "Other", "Send")
        assert not is_trivial_child("ButtonControl", "", "Send")

    def test_visible_and_clipped_text(self):
        assert visible_text("a\n b​") == "a b"
        assert clip_text("x" * 400).endswith("…")
        assert len(clip_text("x" * 400)) == 300


class TestResolveTreeMode:
    def test_modes(self):
        assert resolve_tree_mode(None, None, False) == ("top", None)
        assert resolve_tree_mode(None, 3, False) == ("top", None)
        assert resolve_tree_mode(None, -1, False) == ("full", None)
        assert resolve_tree_mode(None, None, True) == ("full", None)
        assert resolve_tree_mode("7:2", None, False) == ("outline", None)
        assert resolve_tree_mode(7, "-1", False) == ("outline", -1)
        assert resolve_tree_mode("  ", None, False) == ("top", None)

    def test_rejects_negative_depth(self):
        with pytest.raises(ValueError):
            resolve_tree_mode("7", -2, False)


class TestOutlineExpansion:
    def test_window_expansion_respects_depth_and_marks_hidden_children(self, tree_instance, ui):
        state = tree_instance.get_outline_state("7000", 2)
        lines = _lines(state)
        assert lines[0] == '[7000] window "App"  (0,0,400,400)'
        text = "\n".join(lines)
        # Named containers are levels; the unnamed wrapper is transparent.
        assert '[7000:1] toolbar "Tools"' in text
        assert 'pane "Items"\n' in text and "item3" in text
        # Leaves at depth 2 are shown; btn0's only child repeats its label: no "[+1]".
        assert 'button "btn0"  [action: click]' in text and "btn0\"  [action: click]  [+" not in text
        assert state.mode == "outline" and not state.truncated
        shallow = "\n".join(_lines(tree_instance.get_outline_state("7000", 1)))
        assert 'toolbar "Tools"  [+3]' in shallow and 'pane "Items"  [+4]' in shallow
        assert "item0" not in shallow and "btn0" not in shallow

    def test_expanding_a_container_by_id_and_unlimited_depth(self, tree_instance, ui):
        state = tree_instance.get_outline_state("7000", 1)
        items_id = _id_of(state, '"Items"')
        expanded = tree_instance.get_outline_state(items_id, -1)
        lines = _lines(expanded)
        assert lines[0].startswith(f"[{items_id}] ")
        assert sum("item" in line for line in lines[1:]) == 4
        # The container kept its id; its children got fresh ones under the same window.
        assert all(line.split("[", 1)[1].startswith("7000:") for line in lines[1:])

    def test_budget_applies_per_expansion(self, tree_instance, ui, monkeypatch):
        monkeypatch.setattr("windows_mcp.tree.service.resolve_max_tree_elements", lambda env=None: 4)
        first = tree_instance.get_outline_state("7000", -1)
        assert first.truncated
        second = tree_instance.get_outline_state("7000", 1)
        assert not second.truncated  # a fresh budget, not what the first one left

    def test_vanished_or_replaced_element_is_node_gone(self, tree_instance, ui):
        state = tree_instance.get_outline_state("7000", 1)
        items_id = _id_of(state, '"Items"')
        ui["wrapper"]._children = [_control("PaneControl", "Items", runtime_id=(42, 31))]
        with pytest.raises(NodeLookupError) as info:
            tree_instance.get_outline_state(items_id, 1)
        assert info.value.code == "NODE_GONE"
        with pytest.raises(NodeLookupError) as info:
            tree_instance.resolve_node_center(items_id)
        assert info.value.code == "NODE_GONE"

    def test_sibling_inserted_before_is_still_found(self, tree_instance, ui):
        state = tree_instance.get_outline_state("7000", 1)
        items_id = _id_of(state, '"Items"')
        ui["wrapper"]._children = [_control("PaneControl", "New", runtime_id=(42, 99)), ui["list"]]
        assert tree_instance.resolve_node_center(items_id) == (100, 100)
        assert tree_instance.node_registry.get(items_id).path == (1, 1)

    def test_label_center_is_read_live(self, tree_instance, ui):
        state = tree_instance.get_outline_state("7000", 2)
        btn = next(n for n in state.interactive_nodes if n.control_type.lower() == "button")
        node_id = btn.metadata["node_id"]
        ui["buttons"][0].CachedBoundingRectangle = Rect(100, 100, 120, 110)
        assert tree_instance.resolve_node_center(node_id) == (110, 105)
        assert tree_instance.resolve_node_center("7000") == (200, 200)

    def test_covered_point_is_refused_but_own_overlays_and_owned_popups_are_not(
        self, tree_instance, ui, monkeypatch
    ):
        import os

        monkeypatch.setattr("windows_mcp.tree.service.win32gui.WindowFromPoint", lambda point: 5555)
        monkeypatch.setattr("windows_mcp.tree.service.win32gui.GetWindowText", lambda hwnd: "Claude")
        owners = {5555: 0}
        monkeypatch.setattr("windows_mcp.tree.service.win32gui.GetWindow", lambda hwnd, cmd: owners.get(hwnd, 0))
        pids = {5555: 1234}
        monkeypatch.setattr("windows_mcp.tree.service.win32process.GetWindowThreadProcessId",
                            lambda hwnd: (0, pids[hwnd]))
        with pytest.raises(NodeLookupError) as info:
            tree_instance.resolve_node_center("7000")
        assert info.value.code == "NODE_COVERED" and "App" in str(info.value)
        owners[5555] = 7000  # a menu owned by the target window
        assert tree_instance.resolve_node_center("7000") == (200, 200)
        owners[5555] = 0
        pids[5555] = os.getpid()  # Wind's own frame
        assert tree_instance.resolve_node_center("7000") == (200, 200)

    def test_gone_window_and_unknown_ids(self, tree_instance, ui):
        with pytest.raises(NodeLookupError) as info:
            tree_instance.get_outline_state("7001", 2)
        assert info.value.code == "NODE_GONE"
        with pytest.raises(NodeLookupError) as info:
            tree_instance.resolve_node_center("7000:999")
        assert info.value.code == "UNKNOWN_NODE"

    def test_words_only_on_request_for_the_expanded_element(self, tree_instance, ui, monkeypatch):
        from windows_mcp.uia import EditControl

        edit = _control("EditControl", "Message", (0, 0, 100, 20), (42, 50))
        edit.__class__ = EditControl  # MagicMock lets isinstance() see the UIA wrapper class
        calls = []

        def words():
            calls.append(1)
            return [("hello", [Rect(0, 0, 20, 10)])]

        edit.GetAllWordBoundingBoxes = words
        ui["toolbar"]._children = [edit]
        state = tree_instance.get_outline_state("7000", -1)
        assert calls == []
        edit_id = next(n.metadata["node_id"] for n in state.interactive_nodes
                       if n.control_type.lower() == "edit")
        plain = "\n".join(_lines(tree_instance.get_outline_state(edit_id, 1)))
        assert calls == [] and "hello" not in plain  # expanding the edit itself is not enough
        expanded = "\n".join(_lines(tree_instance.get_outline_state(edit_id, 1, words=True)))
        assert calls == [1]
        assert 'word "hello"' in expanded


class TestDocumentWordCount:
    def test_document_is_one_line_with_its_word_count(self, tree_instance, ui):
        from windows_mcp.uia import DocumentControl

        doc = _control("DocumentControl", "Chat", (0, 0, 300, 300), (42, 60))
        doc.__class__ = DocumentControl
        words_called = []
        doc.GetAllWordBoundingBoxes = lambda: words_called.append(1) or []
        doc.GetPattern.return_value.DocumentRange.GetText.return_value = "one two three " * 10
        doc.GetPattern.return_value.GetSelection.return_value = []
        doc._children = [_control("ButtonControl", "Copy", (0, 0, 9, 9), (42, 61))]
        ui["toolbar"]._children = [doc]
        text = "\n".join(_lines(tree_instance.get_outline_state("7000", 2)))
        line = next(line for line in text.splitlines() if 'document "Chat"' in line)
        assert line.endswith("[words:30]  [+1]")
        assert words_called == []


class TestOutlineInTraversal:
    def test_full_mode_is_unchanged_without_outline(self, tree_instance, ui):
        interactive = []
        root = SemanticNode(control_type="Window", element_type="window", name="App")
        tree_instance.tree_traversal(ui["window"], Rect(0, 0, 400, 400), "App", False, interactive,
                                     [], [], [], current_semantic_node=root)
        assert len(interactive) == 7
        assert all(child.node_id is None for child in root.children)

    def test_outline_context_records_paths(self, tree_instance, ui):
        tree_instance.element_budget = TreeElementBudget(limit=100)
        holder = SemanticNode(control_type="Desktop", element_type="desktop", name="Desktop")
        tree_instance.tree_traversal(ui["window"], Rect(0, 0, 400, 400), "App", False, [], [], [], [],
                                     current_semantic_node=holder,
                                     outline=OutlineContext(hwnd=7000, max_depth=-1), sem_depth=-1)
        root = holder.children[0]
        assert root.path == () and root.element_type == "window"
        names = {child.name: child.path for child in root.children}
        assert names == {"Tools": (0,), "Items": (1, 0)}


class TestRendering:
    def test_top_level_lines(self):
        holder = SemanticNode(control_type="Desktop", element_type="desktop", name="Desktop")
        holder.add_child(SemanticNode(control_type="Window", element_type="window", name="Claude",
                                      bounding_box=make_box(0, 0, 1920, 1040),
                                      metadata={"status": "Maximized", "active": True},
                                      node_id="197640", collapsed=2))
        holder.add_child(SemanticNode(control_type="Window", element_type="window", name="Secret",
                                      metadata={"excluded": True}, node_id="5"))
        text = TreeState(semantic_tree_root=holder, mode="top").semantic_tree_to_string()
        assert '├── [197640] window "Claude"  maximized  (0,0,1920,1040)  [active]  [+2]' in text
        assert '└── [5] window "Secret"  [excluded from traversal]' in text
        assert text.splitlines()[0].startswith("Top level only.")

    def test_names_are_kept_on_one_line_and_truncation_is_noted(self):
        holder = SemanticNode(control_type="Desktop", element_type="desktop", name="Desktop")
        root = SemanticNode(control_type="Window", element_type="window", name="W", node_id="9")
        root.add_child(SemanticNode(control_type="Button", element_type="interactive",
                                    name="two\nlines", center=Center(1, 2), node_id="9.1",
                                    metadata={"value": "a\nb"}))
        holder.add_child(root)
        text = TreeState(semantic_tree_root=holder, mode="outline", truncated=True,
                         element_limit=500).semantic_tree_to_string()
        assert '[9.1] (1,2) button "two lines"  [action: click]  [value:"a b"]' in text
        assert "this expansion reached the 500-element limit" in text


class TestDesktopLabels:
    def _desktop(self):
        from windows_mcp.desktop.service import Desktop

        desktop = Desktop.__new__(Desktop)
        desktop.tree = MagicMock()
        desktop.tree.resolve_node_center.return_value = (11, 22)
        desktop.desktop_state = None
        return desktop

    def test_string_ids_resolve_through_the_outline(self):
        desktop = self._desktop()
        assert desktop.get_coordinates_from_label("658220:4") == (11, 22)
        assert desktop.get_coordinates_from_label("658220") == (11, 22)
        assert desktop.get_coordinates_from_labels(["658220:4", "658220:5"]) == [(11, 22), (11, 22)]

    def test_integers_and_short_digit_strings_stay_list_indexes(self):
        desktop = self._desktop()
        with pytest.raises(ValueError, match="Snapshot first"):
            desktop.get_coordinates_from_label(3)
        with pytest.raises(ValueError, match="Snapshot first"):
            desktop.get_coordinates_from_label("3")
        desktop.tree.resolve_node_center.assert_not_called()

    def test_large_integers_name_windows_and_floats_are_refused(self):
        desktop = self._desktop()
        assert desktop.get_coordinates_from_label(658220) == (11, 22)
        desktop.tree.resolve_node_center.assert_called_with(658220)
        with pytest.raises(ValueError, match="as strings"):
            desktop.get_coordinates_from_label(658220.12)


class TestTopLevel:
    def test_skips_own_overlays_offscreen_helpers_and_slivers(self, tree_instance, monkeypatch):
        import os

        rects = {1: Rect(0, 0, 800, 600), 2: Rect(0, 0, 1920, 28), 3: Rect(-32000, -32000, -31984, -31984),
                 4: Rect(15, 0, 1920, 4)}
        names = {1: "Taskbar", 2: "windows-mcp-flash", 3: "NarratorHelperWindow", 4: "Edge"}

        def control_from_handle(handle):
            control = MagicMock()
            control.BoundingRectangle = rects[handle]
            control.Name = names[handle]
            control.ClassName = "Shell_TrayWnd" if handle == 1 else "Other"
            return control

        monkeypatch.setattr("windows_mcp.tree.service.ControlFromHandle", control_from_handle)
        monkeypatch.setattr("windows_mcp.tree.service.win32process.GetWindowThreadProcessId",
                            lambda handle: (0, os.getpid() if handle == 2 else 4242))
        monkeypatch.setattr("windows_mcp.tree.service.CachedControlHelper.get_cached_children",
                            lambda node, req=None: [MagicMock(), MagicMock()])
        monkeypatch.setattr("windows_mcp.tree.service._excluded_process_names", lambda env=None: set())
        state = tree_instance.get_top_level_state([], [1, 2, 3, 4])
        text = state.semantic_tree_to_string()
        assert '[1] window "Taskbar"  (0,0,800,600)  [+2]' in text
        assert "windows-mcp-flash" not in text and "Narrator" not in text and "Edge" not in text
