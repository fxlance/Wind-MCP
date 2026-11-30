from __future__ import annotations
from windows_mcp.uia import Control, ComboBoxControl, DocumentControl, CheckBoxControl, EditControl, ButtonControl, SliderControl, ScrollPattern, WindowControl, ImageControl, Rect, ExpandCollapseState, ToggleState, PatternId, PropertyId, AccessibleRoleNames, TreeScope, ControlFromHandle, UIADeadElementError, from_com_error, TextPatternRangeEndpoint
from windows_mcp.tree.config import INTERACTIVE_CONTROL_TYPE_NAMES, DOCUMENT_CONTROL_TYPE_NAMES, INFORMATIVE_CONTROL_TYPE_NAMES, DEFAULT_ACTIONS, INTERACTIVE_ROLES, THREAD_MAX_RETRIES, STRUCTURAL_CONTROL_TYPE_NAMES
from windows_mcp.tree.views import TreeElementNode, ScrollElementNode, TextElementNode, Center, BoundingBox, TreeState, SemanticNode, _prune_structural, _reverse_children_order, prune_empty_outline
from windows_mcp.tree.cache_utils import (
    CacheRequestFactory,
    CachedControlHelper,
    is_uia_dead_element_error,
)
from windows_mcp.tree.budget import TreeElementBudget, resolve_max_tree_elements
from windows_mcp.tree.outline import (
    OUTLINE_CONTAINER_TYPE_NAMES,
    NodeLookupError,
    NodeRef,
    NodeRegistry,
    OutlineContext,
    WORD_COUNT_TEXT_LIMIT,
    clip_text,
    is_trivial_child,
    parse_node_id,
    visible_text,
)
from windows_mcp.tree.utils import random_point_within_bounding_box
from windows_mcp.tree import ia2 as ia2_traversal
from typing import TYPE_CHECKING,Optional,Any
from time import sleep,perf_counter
from _ctypes import COMError
from psutil import Process
import logging
import weakref
import win32process
import win32gui
import os

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

_COMTYPES_ORD_TYPEERROR_FRAGMENT = "ord() expected a character"
_COMTYPES_AUTOMATION_PATH_FRAGMENT = "comtypes/automation.py"


def _snapshot_profile_enabled() -> bool:
    value = os.getenv("WINDOWS_MCP_PROFILE_SNAPSHOT", "")
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _excluded_process_names(env: "os._Environ[str] | dict[str, str] | None" = None) -> set[str]:
    """Read the UI Automation traversal exclusion list from the environment.

    Args:
        env: Mapping to read from. Defaults to ``os.environ``.

    Returns:
        Case-folded process basenames listed in
        ``WINDOWS_MCP_EXCLUDE_PROCESSES``, or an empty set when the variable is
        unset or holds no non-blank entry.
    """
    source = os.environ if env is None else env
    raw = source.get("WINDOWS_MCP_EXCLUDE_PROCESSES", "")
    return {part.strip().casefold() for part in raw.split(",") if part.strip()}


def _window_process_name(handle: int) -> Optional[str]:
    """Return the executable basename that owns `handle`.

    Resolves HWND -> PID -> process name using Win32 and psutil only, never UI
    Automation: an excluded window's accessibility provider must not be entered
    just to decide whether to skip it.

    Returns:
        The process name, or None when no owning process can be resolved. A None
        result is treated as "not excluded" so traversal falls back to its
        previous behaviour.
    """
    try:
        _, pid = win32process.GetWindowThreadProcessId(handle)
        if not pid:
            return None
        return Process(pid).name()
    except Exception:
        return None


def _is_comtypes_variant_ord_typeerror(error: TypeError) -> bool:
    message = str(error)
    if _COMTYPES_ORD_TYPEERROR_FRAGMENT not in message:
        return False

    traceback_ref = error.__traceback__
    while traceback_ref is not None:
        filename = traceback_ref.tb_frame.f_code.co_filename.replace("\\", "/").lower()
        if filename.endswith(_COMTYPES_AUTOMATION_PATH_FRAGMENT):
            return True
        traceback_ref = traceback_ref.tb_next

    return False


def _runtime_identity(node: Any) -> Optional[tuple[int, ...]]:
    """Return a hashable UIA RuntimeId for `node`, or None when none can be read.

    RuntimeId is already part of the tree-traversal cache request, so this reads a
    value cached in-process instead of issuing another cross-process UIA round-trip.
    """
    try:
        parts = tuple(int(part) for part in node.GetCachedPropertyValue(PropertyId.RuntimeIdProperty))
    except (TypeError, ValueError, COMError):
        return None
    return parts or None

if TYPE_CHECKING:
    from windows_mcp.desktop.service import Desktop

class Tree:
    def __init__(self,desktop:'Desktop'):
        self.desktop=weakref.proxy(desktop)
        self.screen_size=desktop.get_screen_size()
        self.dom:Optional[Control]=None
        self.dom_bounding_box:BoundingBox=None
        self.dom_is_ia2:bool=False
        self.screen_box=desktop.get_screen_box()
        self.tree_state=None
        self.element_budget=TreeElementBudget(resolve_max_tree_elements())
        self.node_registry=NodeRegistry()


    def get_state(self,active_window_handle:int|None,other_windows_handles:list[int],use_dom:bool=False)->TreeState:
        # Reset DOM state to prevent leaks and stale data
        self.dom = None
        self.dom_bounding_box = None
        self.dom_is_ia2 = False
        # Fresh budget per capture — huge lists/grids (e.g. thousands of rows) must not
        # stall UI Automation or blow up the serialized response.
        self.element_budget = TreeElementBudget(resolve_max_tree_elements())
        start_time = perf_counter()
        profile_enabled = _snapshot_profile_enabled()

        active_window_flag=False
        if active_window_handle:
            active_window_flag=True
            windows_handles=[active_window_handle]+other_windows_handles
        else:
            windows_handles=other_windows_handles

        interactive_nodes,scrollable_nodes,dom_informative_nodes,failed_handles,window_sem_nodes=self.get_window_wise_nodes(windows_handles=windows_handles,active_window_flag=active_window_flag,use_dom=use_dom)
        root_node=TreeElementNode(
            name="Desktop",
            control_type="PaneControl",
            bounding_box=self.screen_box,
            center=self.screen_box.get_center(),
            window_name="Desktop",
            metadata={}
        )
        if self.dom:
            try:
                scroll_pattern:ScrollPattern=self.dom.GetCachedPattern(PatternId.ScrollPattern, True)
                metadata={
                    'has_focused': self.dom.CachedHasKeyboardFocus if self.dom else False,
                    'horizontal_scrollable':scroll_pattern.HorizontallyScrollable if scroll_pattern else False,
                    'horizontal_scroll_percent':round(scroll_pattern.HorizontalScrollPercent,2) if scroll_pattern and scroll_pattern.HorizontallyScrollable else 0,
                    'vertical_scrollable':scroll_pattern.VerticallyScrollable if scroll_pattern else False,
                    'vertical_scroll_percent':round(scroll_pattern.VerticalScrollPercent,2) if scroll_pattern and scroll_pattern.VerticallyScrollable else 0,
                }
                dom_node=ScrollElementNode(**{
                    'name':'DOM',
                    'control_type':'DocumentControl',
                    'bounding_box':self.dom_bounding_box,
                    'center':self.dom_bounding_box.get_center(),
                    'window_name':'DOM',
                    'metadata':metadata
                })
            except Exception as e:
                logger.debug(f"Failed to get DOM scroll pattern: {e}")
                dom_node=None
        elif self.dom_is_ia2 and self.dom_bounding_box is not None:
            # Firefox / IA2 path — no UIA scroll pattern, so emit a stub ScrollElementNode
            # with scrolling disabled. Downstream consumers (Scrape) only need a truthy
            # dom_node and the bounding box.
            dom_node=ScrollElementNode(**{
                'name':'DOM',
                'control_type':'DocumentControl',
                'bounding_box':self.dom_bounding_box,
                'center':self.dom_bounding_box.get_center(),
                'window_name':'DOM',
                'metadata':{
                    'has_focused': False,
                    'horizontal_scrollable': False,
                    'horizontal_scroll_percent': 0,
                    'vertical_scrollable': False,
                    'vertical_scroll_percent': 0,
                }
            })
        else:
            dom_node=None
        # Build semantic tree: desktop → windows → structural/interactive/scrollable
        desktop_root = SemanticNode(control_type='Desktop', element_type='desktop', name='Desktop', window_name='Desktop')
        for win_node in window_sem_nodes:
            desktop_root.add_child(win_node)
        _prune_structural(desktop_root)

        # Detect if tree capture failed for any windows
        status = len(failed_handles) == 0
        if not status:
            logger.warning(f"[Tree] {len(failed_handles)} window(s) failed to capture — UI services may be loading")
        end_time = perf_counter()
        if self.element_budget.truncated:
            logger.warning(
                "[Tree] Capture truncated at %d elements (limit=%d) — some UI elements were "
                "not visited. Set WINDOWS_MCP_MAX_TREE_ELEMENTS to raise the limit.",
                self.element_budget.count,
                self.element_budget.limit,
            )
        if profile_enabled:
            logger.info(
                "Snapshot tree profile: windows=%d active_window=%s interactive_nodes=%d scrollable_nodes=%d dom_nodes=%d failed_windows=%d total_ms=%.1f use_dom=%s truncated=%s",
                len(windows_handles),
                active_window_handle is not None,
                len(interactive_nodes),
                len(scrollable_nodes),
                len(dom_informative_nodes),
                len(failed_handles),
                (end_time - start_time) * 1000,
                use_dom,
                self.element_budget.truncated,
            )
        logger.info(f"[Tree] Tree State capture took {end_time - start_time:.2f} seconds")
        return TreeState(
            status=status,
            root_node=root_node,
            dom_node=dom_node,
            interactive_nodes=interactive_nodes,
            scrollable_nodes=scrollable_nodes,
            dom_informative_nodes=dom_informative_nodes,
            capture_sec=end_time - start_time,
            semantic_tree_root=desktop_root,
            truncated=self.element_budget.truncated,
            element_limit=self.element_budget.limit,
        )

    def get_window_wise_nodes(self,windows_handles:list[int],active_window_flag:bool,use_dom:bool=False) -> tuple[list[TreeElementNode],list[ScrollElementNode],list[TextElementNode],list[int],list[SemanticNode]]:
        """Process windows sequentially to avoid COM apartment threading deadlock.

        UI Automation requires STA (Single-Threaded Apartment). Using ThreadPoolExecutor
        with worker threads that each call CoInitialize() creates multiple STA threads,
        causing cross-apartment marshaling deadlocks when the main thread also does
        COM operations (ControlFromHandle, is_window_browser). Sequential processing
        keeps all UIA COM calls in the main thread's STA.

        Windows whose owning process is listed in ``WINDOWS_MCP_EXCLUDE_PROCESSES``
        are skipped before any UIA call, so their accessibility providers are never
        entered. Skipped windows are neither traversed nor reported as failures.
        """
        interactive_nodes, scrollable_nodes, dom_informative_nodes = [], [], []
        failed_handles = []
        window_sem_nodes: list[SemanticNode] = []

        excluded_processes = _excluded_process_names()
        task_inputs = []
        for handle in windows_handles:
            if excluded_processes:
                # Resolve the owning process before any UIA call: entering an
                # excluded provider is the very thing this skip exists to avoid.
                process_name = _window_process_name(handle)
                if process_name and process_name.casefold() in excluded_processes:
                    logger.debug(
                        "[Tree] Skipping UIA traversal for excluded process %s",
                        process_name,
                    )
                    continue
            is_browser = False
            try:
                temp_node = ControlFromHandle(handle)
                if active_window_flag and temp_node.ClassName == "Progman":
                    continue
                is_browser = self.desktop.is_window_browser(temp_node)
            except Exception:
                pass
            task_inputs.append((handle, is_browser))

        retry_counts = {handle: 0 for handle in windows_handles}
        for handle, is_browser in task_inputs:
            if self.element_budget.exhausted:
                logger.debug(
                    "[Tree] Element budget exhausted (%d/%d) — skipping remaining windows",
                    self.element_budget.count,
                    self.element_budget.limit,
                )
                break
            for attempt in range(THREAD_MAX_RETRIES + 1):
                try:
                    result = self.get_nodes(handle, is_browser, wait_time=0.5 * (2 ** (attempt - 1)) if attempt > 0 else 0, use_dom=use_dom)
                    if result:
                        element_nodes, scroll_nodes, info_nodes, win_sem_node = result
                        interactive_nodes.extend(element_nodes)
                        scrollable_nodes.extend(scroll_nodes)
                        dom_informative_nodes.extend(info_nodes)
                        if win_sem_node is not None:
                            window_sem_nodes.append(win_sem_node)
                    break
                except Exception as e:
                    retry_counts[handle] = attempt + 1
                    try:
                        window_name = ControlFromHandle(handle).Name
                    except Exception:
                        window_name = "Unknown"
                    logger.warning(
                        f"Error in processing window '{window_name}' (handle {handle}), "
                        f"retry attempt {retry_counts[handle]}/{THREAD_MAX_RETRIES}\nError: {e}"
                    )
                    if attempt < THREAD_MAX_RETRIES:
                        wait_time = 0.5 * (2 ** attempt)
                        logger.debug(f"Retrying window {handle} in {wait_time}s...")
                        sleep(wait_time)
                    else:
                        logger.error(f"Task failed completely for handle {handle} after {THREAD_MAX_RETRIES} retries")
                        failed_handles.append(handle)
                        break

        return interactive_nodes, scrollable_nodes, dom_informative_nodes, failed_handles, window_sem_nodes

    def iou_bounding_box(self, window_box: Rect, element_box: Rect) -> BoundingBox:
        clipped = element_box.intersect(window_box).intersect(self.screen_box)
        if clipped.right > clipped.left and clipped.bottom > clipped.top:
            return BoundingBox(
                left=clipped.left,
                top=clipped.top,
                right=clipped.right,
                bottom=clipped.bottom,
                width=clipped.width(),
                height=clipped.height()
            )
        return BoundingBox(left=0, top=0, right=0, bottom=0, width=0, height=0)

    def _append_word_nodes(self, word_elements:list[tuple[str,Rect]], reference_box:Rect, window_name:str,
                            target_nodes:list[TreeElementNode], current_semantic_node:'Optional[SemanticNode]'=None):
        """Append one interactive `TreeElementNode` (control_type='Word') per (word, rect) pair."""
        for word, rect in word_elements:
            if not self.element_budget.try_consume():
                break
            bounding_box = self.iou_bounding_box(reference_box, rect)
            if bounding_box.width <= 0 or bounding_box.height <= 0:
                continue
            center = bounding_box.get_center()
            word_node = TreeElementNode(**{
                'name':word,
                'control_type':'Word',
                'bounding_box':bounding_box,
                'center':center,
                'window_name':window_name,
                'metadata':{}
            })
            target_nodes.append(word_node)
            if current_semantic_node is not None:
                current_semantic_node.add_child(SemanticNode(
                    control_type='Word',
                    element_type='interactive',
                    name=word,
                    window_name=window_name,
                    center=center,
                    bounding_box=bounding_box,
                    metadata={},
                ))



    def element_has_child_element(self, node:Control,control_type:str,child_control_type:str):
        # node is cached — use cached property
        if node.CachedLocalizedControlType==control_type:
            first_child=node.GetFirstChildControl()
            if first_child is None:
                return False
            # first_child from GetFirstChildControl() is NOT cached — use live access
            return first_child.LocalizedControlType==child_control_type

    def _dom_correction(self, node:Control, dom_interactive_nodes:list[TreeElementNode], window_name:str):
        if self.element_has_child_element(node,'list item','link') or self.element_has_child_element(node,'item','link') or self.element_has_child_element(node,"option","button"):
            dom_interactive_nodes.pop()
            return None
        elif node.CachedControlTypeName=='GroupControl':
            dom_interactive_nodes.pop()
            # Inlined is_keyboard_focusable logic for correction
            control_type_name_check = node.CachedControlTypeName
            is_kb_focusable = False
            if control_type_name_check in set(['EditControl','ButtonControl','CheckBoxControl','RadioButtonControl','TabItemControl']):
                 is_kb_focusable = True
            else:
                 is_kb_focusable = node.CachedIsKeyboardFocusable

            if is_kb_focusable:
                child=node
                try:
                    while child.GetFirstChildControl() is not None:
                        # Children from GetFirstChildControl() are NOT cached — use live access
                        if child.ControlTypeName in INTERACTIVE_CONTROL_TYPE_NAMES:
                            return None
                        child=child.GetFirstChildControl()
                except Exception:
                    return None
                if child.ControlTypeName!='TextControl':
                    return None
                metadata:dict[str,Any]={}
                # node is cached — use cached properties
                element_bounding_box = node.CachedBoundingRectangle
                bounding_box=self.iou_bounding_box(self.dom_bounding_box,element_bounding_box)
                center = bounding_box.get_center()
                has_focused=node.CachedHasKeyboardFocus
                accelerator_key=node.CachedAcceleratorKey
                metadata['has_focused']=has_focused
                if accelerator_key:
                    metadata['shortcut']=accelerator_key

                if isinstance(node,EditControl):
                    try:
                        value = node.GetCachedPropertyValue(PropertyId.LegacyIAccessibleValueProperty)
                        metadata['value']=value.strip() if value else '(empty)'
                    except Exception:
                        pass

                    try:
                        help_text = node.CachedHelpText
                        if help_text:
                            metadata['help_text']=help_text.encode('ascii', 'ignore').decode('ascii')
                    except Exception:
                        pass
                if child.Name.strip():
                    dom_interactive_nodes.append(TreeElementNode(**{
                        'name':child.Name.strip(),
                        'control_type':node.CachedLocalizedControlType,
                        'bounding_box':bounding_box,
                        'center':center,
                        'window_name':window_name,
                        'metadata':metadata
                    }))
        elif self.element_has_child_element(node,'link','heading'):
            dom_interactive_nodes.pop()
            # child from GetFirstChildControl() is NOT cached — use live access
            node=node.GetFirstChildControl()
            control_type='link'
            value = node.GetPropertyValue(PropertyId.LegacyIAccessibleValueProperty) or ''
            element_bounding_box = node.BoundingRectangle
            bounding_box=self.iou_bounding_box(self.dom_bounding_box,element_bounding_box)
            center = bounding_box.get_center()
            is_focused=node.HasKeyboardFocus
            metadata:dict[str,Any]={}
            metadata['has_focused']=is_focused
            if node.Name.strip():
                dom_interactive_nodes.append(TreeElementNode(**{
                    'name':node.Name.strip(),
                    'control_type':control_type,
                    'bounding_box':bounding_box,
                    'center':center,
                    'window_name':window_name,
                    'metadata':metadata
                }))
        else:
            if not node.Name.strip():
                dom_interactive_nodes.pop()


    def tree_traversal(self, node: Control, window_bounding_box:Rect, window_name:str, is_browser:bool,
                    interactive_nodes:Optional[list[TreeElementNode]]=None, scrollable_nodes:Optional[list[ScrollElementNode]]=None,
                    dom_interactive_nodes:Optional[list[TreeElementNode]]=None, dom_informative_nodes:Optional[list[TextElementNode]]=None,
                    is_dom:bool=False, is_dialog:bool=False,
                    element_cache_req:Optional[Any]=None, children_cache_req:Optional[Any]=None,
                    current_semantic_node:'Optional[SemanticNode]'=None,
                    ancestor_runtime_ids:Optional[frozenset[tuple[int, ...]]]=None,
                    outline:Optional[OutlineContext]=None, path:tuple[int, ...]=(), sem_depth:int=0):
        try:
            # Build cached control if caching is enabled
            if not hasattr(node, '_is_cached') and element_cache_req:
                node = CachedControlHelper.build_cached_control(node, element_cache_req)

            # Checks to skip the nodes that are not interactive
            is_offscreen = node.CachedIsOffscreen
            control_type_name = node.CachedControlTypeName
            # class_name = node.CachedClassName
            semantic_added = False

            # A provider can hand back a child whose RuntimeId equals one of its own
            # ancestors (seen with an expanded Edge <select>), which sends this recursion
            # around in circles. The element budget cannot catch that: a cyclic pane
            # appends no output nodes, so it never consumes budget and never trips the
            # limit — the walk just runs until RecursionError, and Snapshot never returns.
            # This sits after the property reads above so stale elements keep taking the
            # established dead-element path instead of failing on a missing accessor.
            runtime_id = _runtime_identity(node)
            if runtime_id is not None:
                if ancestor_runtime_ids is not None and runtime_id in ancestor_runtime_ids:
                    logger.warning(
                        "[Tree] Cutting cyclic UIA branch in '%s': element %s repeats an "
                        "ancestor's RuntimeId",
                        window_name,
                        runtime_id,
                    )
                    return
                ancestor_runtime_ids = (ancestor_runtime_ids or frozenset()) | {runtime_id}

            # Outline (expandable) view: `created` is the one outline node this element
            # becomes; it then parents the element's own subtree. The first element of an
            # expansion always becomes a node so the expansion has a root to hang under.
            created: Optional[SemanticNode] = None
            is_outline_root = outline is not None and outline.pending_root
            if is_outline_root:
                outline.pending_root = False

            # Scrollable check
            if scrollable_nodes is not None:
                if (control_type_name not in (INTERACTIVE_CONTROL_TYPE_NAMES|INFORMATIVE_CONTROL_TYPE_NAMES)) and not is_offscreen:
                    try:
                        scroll_pattern:ScrollPattern=node.GetCachedPattern(PatternId.ScrollPattern, True)
                        if scroll_pattern and scroll_pattern.VerticallyScrollable:
                            box = node.CachedBoundingRectangle
                            if outline is not None:
                                # Outline ids are re-resolved to the geometric center; keep the
                                # printed point stable across expansions as well.
                                center = self.iou_bounding_box(window_bounding_box, box).get_center()
                            else:
                                x,y=random_point_within_bounding_box(node=node,scale_factor=0.8)
                                center = Center(x=x,y=y)
                            name = node.CachedName
                            automation_id = node.CachedAutomationId
                            localized_control_type = node.CachedLocalizedControlType
                            metadata:dict[str,Any]={}
                            metadata['has_focused']=node.CachedHasKeyboardFocus
                            metadata['horizontal_scrollable']=scroll_pattern.HorizontallyScrollable
                            metadata['horizontal_scroll_percent']=round(scroll_pattern.HorizontalScrollPercent,2) if scroll_pattern.HorizontallyScrollable else 0
                            metadata['vertical_scrollable']=scroll_pattern.VerticallyScrollable
                            metadata['vertical_scroll_percent']=round(scroll_pattern.VerticalScrollPercent,2) if scroll_pattern.VerticallyScrollable else 0

                            sem_scroll_name = name.strip() or automation_id or localized_control_type.capitalize() or "''"
                            self.element_budget.try_consume()
                            scrollable_nodes.append(ScrollElementNode(**{
                                'name':sem_scroll_name,
                                'control_type':localized_control_type.title(),
                                'bounding_box':BoundingBox(**{
                                    'left':box.left,
                                    'top':box.top,
                                    'right':box.right,
                                    'bottom':box.bottom,
                                    'width':box.width(),
                                    'height':box.height()
                                }),
                                'center':center,
                                'window_name':window_name,
                                'metadata':metadata
                            }))
                            if current_semantic_node is not None and (not is_dom or outline is not None):
                                scroll_semantic = SemanticNode(
                                    control_type=localized_control_type.title(),
                                    element_type='scrollable',
                                    name=sem_scroll_name,
                                    window_name=window_name,
                                    center=center,
                                    bounding_box=BoundingBox(
                                        left=box.left, top=box.top, right=box.right, bottom=box.bottom,
                                        width=box.width(), height=box.height()
                                    ),
                                    metadata=dict(metadata),
                                )
                                current_semantic_node.add_child(scroll_semantic)
                                semantic_added = True
                                if outline is not None:
                                    created = scroll_semantic
                    except Exception:
                        pass

            # Interactive and Informative checks
            # Pre-calculate common properties
            is_control_element = node.CachedIsControlElement
            element_bounding_box = node.CachedBoundingRectangle
            width = element_bounding_box.width()
            height = element_bounding_box.height()
            area = width * height

            # Is Visible Check
            is_visible = (area > 0) and (not is_offscreen or control_type_name=="EditControl" or (control_type_name=="ListItemControl" and is_browser)) and is_control_element

            if is_visible:
                is_enabled = node.CachedIsEnabled
                if is_enabled:
                    # Determine is_keyboard_focusable
                    if control_type_name in set(['EditControl','ButtonControl','CheckBoxControl','RadioButtonControl','TabItemControl','ListItemControl']):
                        is_keyboard_focusable = True
                    else:
                        #Experimentally, ListItemControl is keyboard focusable
                        is_keyboard_focusable = node.CachedIsKeyboardFocusable

                    # Interactive Check
                    if interactive_nodes is not None:
                        is_interactive = False
                        if is_browser and control_type_name in set(['DataItemControl']) and not is_keyboard_focusable:
                            is_interactive = False
                        elif not is_browser and control_type_name == "ImageControl" and is_keyboard_focusable:
                            is_interactive = True
                        elif control_type_name in (INTERACTIVE_CONTROL_TYPE_NAMES|DOCUMENT_CONTROL_TYPE_NAMES):
                             # Role check
                             try:
                                role = node.GetCachedPropertyValue(PropertyId.LegacyIAccessibleRoleProperty)
                                is_role_interactive = AccessibleRoleNames.get(role, "Default") in INTERACTIVE_ROLES
                             except Exception:
                                is_role_interactive = False

                             # Image check
                             is_image = False
                             if control_type_name == 'ImageControl': # approximated
                                 localized = node.CachedLocalizedControlType
                                 if localized == 'graphic' or not is_keyboard_focusable:
                                     is_image = True

                             if is_role_interactive and (not is_image or is_keyboard_focusable):
                                 is_interactive = True

                        elif control_type_name == 'GroupControl':
                             if is_browser:
                                try:
                                    has_expand_collapse = node.GetCachedPropertyValue(PropertyId.ExpandCollapseExpandCollapseStateProperty)
                                    if has_expand_collapse in ExpandCollapseState:
                                        is_interactive = True
                                except Exception:
                                    pass

                                try:
                                    role = node.GetCachedPropertyValue(PropertyId.LegacyIAccessibleRoleProperty)
                                    is_role_interactive = AccessibleRoleNames.get(role, "Default") in INTERACTIVE_ROLES
                                except Exception:
                                    is_role_interactive = False

                                is_default_action = False
                                try:
                                    default_action = node.GetCachedPropertyValue(PropertyId.LegacyIAccessibleDefaultActionProperty)
                                    if default_action and default_action.title() in DEFAULT_ACTIONS:
                                        is_default_action = True
                                except Exception:
                                    pass

                                if is_role_interactive and (is_default_action or is_keyboard_focusable):
                                    is_interactive = True
                                
                        if isinstance(node,DocumentControl):
                            is_interactive=True

                        if is_interactive:
                            is_focused = node.CachedHasKeyboardFocus
                            name = node.CachedName.strip()
                            localized_control_type = node.CachedLocalizedControlType
                            accelerator_key = node.CachedAcceleratorKey

                            metadata:dict[str,Any]={}
                            metadata['has_focused']=is_focused
                            if accelerator_key:
                                metadata['shortcut']=accelerator_key

                            word_elements: list[tuple[str, Rect]] = []

                            try:
                                help_text = node.CachedHelpText
                                if help_text:
                                    metadata['help_text']=help_text.encode('ascii', 'ignore').decode('ascii')
                            except Exception:
                                pass

                            if isinstance(node,(ButtonControl,CheckBoxControl)):
                                try:
                                    toggle_state = node.GetCachedPropertyValue(PropertyId.ToggleToggleStateProperty)
                                    if toggle_state is not None:
                                        match toggle_state:
                                            case ToggleState.On:
                                                metadata['toggle_state'] = 'on'
                                            case ToggleState.Off:
                                                metadata['toggle_state'] = 'off'
                                            case _:
                                                pass
                                except Exception:
                                    pass

                            if isinstance(node,(EditControl,DocumentControl,ImageControl)):
                                is_password = False
                                try:
                                    is_password = bool(node.CachedIsPassword)
                                    if is_password:
                                        metadata['is_password']=True
                                except Exception:
                                    pass

                                try:
                                    value = node.GetCachedPropertyValue(PropertyId.LegacyIAccessibleValueProperty)
                                    metadata['value']=value.strip() if value else '(empty)'
                                    # Word boxes split a whole transcript into hundreds of nodes, so the
                                    # outline view only collects them for the element being expanded.
                                    if not is_password and not is_dom and (outline is None or (is_outline_root and outline.root_words)):
                                        words=node.GetAllWordBoundingBoxes()
                                        for word,boxes in words:
                                            for box in boxes:
                                                word_elements.append((word,box))
                                except Exception:
                                    pass

                                # Selection state, reported only when there is a real (non-empty)
                                # selection — a bare caret is the resting state of every focused
                                # field and would be noise on every node.
                                if not is_password:
                                    try:
                                        text_pattern = node.GetPattern(PatternId.TextPattern)
                                        if text_pattern is not None and outline is not None and isinstance(node, DocumentControl):
                                            # A document stays one line in the outline; say how much text
                                            # it holds instead of splitting it into word nodes.
                                            try:
                                                sample = text_pattern.DocumentRange.GetText(WORD_COUNT_TEXT_LIMIT) or ''
                                                count = len(sample.split())
                                                if count:
                                                    metadata['word_count'] = f"{count}+" if len(sample) >= WORD_COUNT_TEXT_LIMIT else count
                                            except Exception:
                                                pass
                                        if text_pattern is not None:
                                            selection = text_pattern.GetSelection()
                                            if selection:
                                                selected_range = selection[0]
                                                selected_text = selected_range.GetText()
                                                if selected_text:
                                                    metadata['selected_text'] = selected_text
                                                    document_range = text_pattern.DocumentRange
                                                    starts_at_doc_start = selected_range.CompareEndpoints(
                                                        TextPatternRangeEndpoint.Start, document_range, TextPatternRangeEndpoint.Start
                                                    ) == 0
                                                    ends_at_doc_end = selected_range.CompareEndpoints(
                                                        TextPatternRangeEndpoint.End, document_range, TextPatternRangeEndpoint.End
                                                    ) == 0
                                                    if starts_at_doc_start and ends_at_doc_end:
                                                        metadata['all_selected'] = True
                                    except Exception:
                                        pass

                            if isinstance(node,ComboBoxControl):
                                try:
                                    value = node.GetCachedPropertyValue(PropertyId.LegacyIAccessibleValueProperty)
                                    metadata['value']=value.strip() if value else '(empty)'
                                except Exception:
                                    pass
                                
                                try:
                                    control_state=node.GetCachedPropertyValue(PropertyId.ExpandCollapseExpandCollapseStateProperty)
                                    match control_state:
                                        case ExpandCollapseState.Expanded:
                                            metadata['expand_collapse_state']='expanded'
                                        case ExpandCollapseState.Collapsed:
                                            metadata['expand_collapse_state']='collapsed'
                                        case ExpandCollapseState.PartiallyExpanded:
                                            metadata['expand_collapse_state']='partially expanded'
                                        case _:
                                            pass
                                except Exception:
                                    pass

                                try:
                                    can_select_multiple=node.GetCachedPropertyValue(PropertyId.SelectionCanSelectMultipleProperty)
                                    metadata['is_selection_required']=can_select_multiple
                                except Exception:
                                    pass

                                try:
                                    is_selection_required=node.GetCachedPropertyValue(PropertyId.SelectionIsSelectionRequiredProperty)
                                    metadata['is_selection_required']=is_selection_required
                                except Exception:
                                    pass

                                try:
                                    is_selected=node.GetCachedPropertyValue(PropertyId.SelectionItemIsSelectedProperty)
                                    metadata['is_selected']=is_selected
                                except Exception:
                                    pass

                                try:
                                    selection_raw = node.GetCachedPropertyValue(PropertyId.SelectionSelectionProperty)
                                    selected_items = Control.CreateControlsFromRawElementArray(selection_raw)
                                    selected_names = [item.Name for item in selected_items if item.Name]
                                    if selected_names:
                                        metadata['selection'] = selected_names
                                except Exception:
                                    pass

                            if isinstance(node, SliderControl):
                                try:
                                    value = node.GetCachedPropertyValue(PropertyId.RangeValueValueProperty)
                                    minimum = node.GetCachedPropertyValue(PropertyId.RangeValueMinimumProperty)
                                    maximum = node.GetCachedPropertyValue(PropertyId.RangeValueMaximumProperty)
                                    if value is not None:
                                        metadata['value'] = round(value, 2)
                                    if minimum is not None:
                                        metadata['min'] = round(minimum, 2)
                                    if maximum is not None:
                                        metadata['max'] = round(maximum, 2)
                                except Exception:
                                    pass

                            if is_browser and is_dom:
                                bounding_box=self.iou_bounding_box(self.dom_bounding_box,element_bounding_box)
                                center = bounding_box.get_center()
                                tree_node=TreeElementNode(**{
                                    'name':name,
                                    'control_type':localized_control_type.title(),
                                    'bounding_box':bounding_box,
                                    'center':center,
                                    'window_name':window_name,
                                    'metadata':metadata
                                })
                                self.element_budget.try_consume()
                                dom_count_before = len(dom_interactive_nodes)
                                dom_interactive_nodes.append(tree_node)
                                self._dom_correction(node, dom_interactive_nodes, window_name)
                                if (outline is not None and current_semantic_node is not None and created is None
                                        and len(dom_interactive_nodes) == dom_count_before + 1):
                                    kept = dom_interactive_nodes[-1]
                                    created = SemanticNode(
                                        control_type=kept.control_type,
                                        element_type='interactive',
                                        name=kept.name,
                                        window_name=kept.window_name,
                                        center=kept.center,
                                        bounding_box=kept.bounding_box,
                                        metadata=dict(kept.metadata),
                                    )
                                    current_semantic_node.add_child(created)
                                self._append_word_nodes(word_elements, self.dom_bounding_box, window_name, dom_interactive_nodes)
                            else:
                                bounding_box=self.iou_bounding_box(window_bounding_box,element_bounding_box)
                                center = bounding_box.get_center()
                                if name:
                                    tree_node=TreeElementNode(**{
                                        'name':name,
                                        'control_type':localized_control_type.title(),
                                        'bounding_box':bounding_box,
                                        'center':center,
                                        'window_name':window_name,
                                        'metadata':metadata
                                    })
                                    self.element_budget.try_consume()
                                    interactive_nodes.append(tree_node)
                                    if current_semantic_node is not None and (outline is None or created is None):
                                        interactive_semantic = SemanticNode(
                                            control_type=tree_node.control_type,
                                            element_type='interactive',
                                            name=tree_node.name,
                                            window_name=tree_node.window_name,
                                            center=tree_node.center,
                                            bounding_box=tree_node.bounding_box,
                                            metadata=dict(tree_node.metadata),
                                        )
                                        current_semantic_node.add_child(interactive_semantic)
                                        semantic_added = True
                                        if outline is not None:
                                            created = interactive_semantic
                                self._append_word_nodes(word_elements, window_bounding_box, window_name, interactive_nodes,
                                                        (created or current_semantic_node) if outline is not None else current_semantic_node)

                    # Informative Check
                    if dom_informative_nodes is not None:
                         # is_element_text check
                         is_text = False
                         if control_type_name in INFORMATIVE_CONTROL_TYPE_NAMES:
                              # is_element_image check
                              is_image_check = False
                              if control_type_name == 'ImageControl':
                                   localized = node.CachedLocalizedControlType

                                   if not is_keyboard_focusable:
                                        if localized == 'graphic':
                                             is_image_check = True
                                        else:
                                             is_image_check = True
                                   elif localized == 'graphic':
                                        is_image_check = True

                              if not is_image_check:
                                  is_text = True

                         if is_text:
                             if is_browser and is_dom:
                                 name = node.CachedName
                                 self.element_budget.try_consume()
                                 dom_informative_nodes.append(TextElementNode(
                                     text=name.strip(),
                                 ))
                             if outline is not None and current_semantic_node is not None and created is None:
                                 text_name = node.CachedName or ''
                                 # Unnamed status regions (aria role=status) are containers, not text.
                                 if visible_text(text_name) and not is_trivial_child(control_type_name, text_name, current_semantic_node.name):
                                     if not (is_browser and is_dom):
                                         self.element_budget.try_consume()
                                     text_box = self.iou_bounding_box(window_bounding_box, element_bounding_box)
                                     created = SemanticNode(
                                         control_type='Text',
                                         element_type='informative',
                                         name=clip_text(text_name),
                                         window_name=window_name,
                                         center=text_box.get_center() if text_box.width > 0 else None,
                                         bounding_box=text_box if text_box.width > 0 else None,
                                     )
                                     current_semantic_node.add_child(created)

            # Semantic tree: promote named structural containers to tree nodes
            semantic_parent = current_semantic_node
            if outline is not None:
                if created is None and current_semantic_node is not None:
                    created = self._outline_container_node(
                        node, control_type_name, element_bounding_box, window_bounding_box,
                        window_name, is_offscreen, is_outline_root, path,
                    )
                    if created is not None:
                        self.element_budget.try_consume()
                        current_semantic_node.add_child(created)
                if created is not None:
                    created.path = path
                    created.runtime_id = runtime_id
                    semantic_parent = created
            elif (current_semantic_node is not None and not is_dom and not is_offscreen
                    and not semantic_added and control_type_name in STRUCTURAL_CONTROL_TYPE_NAMES):
                try:
                    struct_name = node.CachedName.strip()
                    if struct_name:
                        struct_node = SemanticNode(
                            control_type=node.CachedLocalizedControlType.title(),
                            element_type='structural',
                            name=struct_name,
                            window_name=window_name,
                        )
                        current_semantic_node.add_child(struct_node)
                        semantic_parent = struct_node
                except Exception:
                    pass

            # Phase 3: Cached Children Retrieval
            children = CachedControlHelper.get_cached_children(node, children_cache_req)

            child_depth = sem_depth
            if outline is not None:
                if created is not None:
                    child_depth = sem_depth + 1
                    if outline.max_depth >= 0 and child_depth >= outline.max_depth:
                        # Depth boundary: report how much is hidden instead of walking it.
                        created.collapsed = self._count_outline_children(children, created.name)
                        return
                order = range(len(children))
            else:
                # Recursively traverse the tree the right to left for normal apps and for DOM traverse from left to right
                order = range(len(children)) if is_dom else reversed(range(len(children)))
            for child_index in order:
                child = children[child_index]
                child_path = path + (child_index,)
                if self.element_budget.exhausted:
                    # Stop descending once the element budget is spent — this is what
                    # bounds traversal time on huge flat lists/grids (thousands of rows),
                    # not just the size of the appended node lists.
                    break
                try:
                    # Check if the child is a DOM element
                    if is_browser and child.CachedAutomationId=="RootWebArea":
                        bounding_box=child.CachedBoundingRectangle
                        self.dom_bounding_box=BoundingBox(left=bounding_box.left,top=bounding_box.top,
                        right=bounding_box.right,bottom=bounding_box.bottom,width=bounding_box.width(),
                        height=bounding_box.height())
                        self.dom=child
                        # enter DOM subtree
                        self.tree_traversal(child, window_bounding_box, window_name, is_browser, interactive_nodes, scrollable_nodes, dom_interactive_nodes, dom_informative_nodes, is_dom=True, is_dialog=is_dialog, element_cache_req=element_cache_req, children_cache_req=children_cache_req, current_semantic_node=semantic_parent if outline is not None else None, ancestor_runtime_ids=ancestor_runtime_ids, outline=outline, path=child_path, sem_depth=child_depth)
                    # Check if the child is a dialog
                    elif isinstance(child,WindowControl):
                        if not child.CachedIsOffscreen and outline is None:
                            if is_dom:
                                bounding_box=child.CachedBoundingRectangle
                                if bounding_box.width() > 0.8*self.dom_bounding_box.width:
                                    # Because this window element covers the majority of the screen
                                    dom_interactive_nodes.clear()
                            else:
                                # Inline is_window_modal
                                is_modal = False
                                try:
                                    is_modal = child.GetCachedPropertyValue(PropertyId.WindowIsModalProperty)
                                except Exception:
                                    is_modal = False

                                if is_modal:
                                    interactive_nodes.clear()
                        # enter dialog subtree
                        self.tree_traversal(child, window_bounding_box, window_name, is_browser, interactive_nodes, scrollable_nodes, dom_interactive_nodes, dom_informative_nodes, is_dom=is_dom, is_dialog=True, element_cache_req=element_cache_req, children_cache_req=children_cache_req, current_semantic_node=semantic_parent, ancestor_runtime_ids=ancestor_runtime_ids, outline=outline, path=child_path, sem_depth=child_depth)
                    else:
                        # normal non-dialog children
                        self.tree_traversal(child, window_bounding_box, window_name, is_browser, interactive_nodes, scrollable_nodes, dom_interactive_nodes, dom_informative_nodes, is_dom=is_dom, is_dialog=is_dialog, element_cache_req=element_cache_req, children_cache_req=children_cache_req, current_semantic_node=semantic_parent, ancestor_runtime_ids=ancestor_runtime_ids, outline=outline, path=child_path, sem_depth=child_depth)
                except TypeError as e:
                    if not _is_comtypes_variant_ord_typeerror(e):
                        raise

                    logger.warning(
                        "Skipping UI element in '%s' due to comtypes VARIANT marshaling TypeError: %s",
                        window_name,
                        e,
                    )
                    continue
        except TypeError as e:
            if not _is_comtypes_variant_ord_typeerror(e):
                logger.error(f"Error in tree_traversal: {e}", exc_info=True)
                raise

            logger.warning(
                "Skipping subtree in '%s' due to comtypes VARIANT marshaling TypeError: %s",
                window_name,
                e,
            )
        except Exception as e:
            if is_uia_dead_element_error(e):
                logger.debug("Skipping dead UIA subtree in '%s': %s", window_name, e)
                return
            logger.error(f"Error in tree_traversal: {e}", exc_info=True)
            raise

    # ------------------------------------------------------------------
    # Outline (expandable) view — see tree/outline.py
    # ------------------------------------------------------------------

    def _outline_container_node(self, node: Control, control_type_name: str, element_bounding_box: Rect,
                                window_bounding_box: Rect, window_name: str, is_offscreen: bool,
                                is_outline_root: bool, path: tuple[int, ...]) -> Optional[SemanticNode]:
        """Return the outline level an otherwise unclassified element becomes, or None.

        Named containers (and dialogs) become levels; unnamed wrappers stay transparent. The
        root of an expansion always becomes a level, whatever it is.
        """
        try:
            name = (node.CachedName or '').strip()
        except Exception:
            name = ''
        is_dialog = control_type_name == 'WindowControl'
        if not is_outline_root:
            if is_offscreen:
                return None
            if not (is_dialog or (control_type_name in OUTLINE_CONTAINER_TYPE_NAMES and name)):
                return None
        try:
            localized = (node.CachedLocalizedControlType or '').strip()
        except Exception:
            localized = ''
        box = self.iou_bounding_box(window_bounding_box, element_bounding_box)
        if is_outline_root and is_dialog and not path:
            return SemanticNode(
                control_type='Window', element_type='window', name=window_name, window_name=window_name,
                bounding_box=BoundingBox.from_bounding_rectangle(window_bounding_box),
            )
        return SemanticNode(
            control_type=(localized or control_type_name.removesuffix('Control')).title(),
            element_type='structural',
            name=name or localized or control_type_name.removesuffix('Control').lower(),
            window_name=window_name,
            bounding_box=box if box.width > 0 else None,
        )

    @staticmethod
    def _count_outline_children(children: list[Control], parent_name: str) -> int:
        count = 0
        for child in children:
            try:
                if is_trivial_child(child.CachedControlTypeName, child.CachedName or '', parent_name):
                    continue
            except Exception:
                pass
            count += 1
        return count

    def _outline_caches(self) -> tuple[Any, Any]:
        element_cache_req = CacheRequestFactory.create_tree_traversal_cache()
        element_cache_req.TreeScope = TreeScope.TreeScope_Element
        children_cache_req = CacheRequestFactory.create_tree_traversal_cache()
        children_cache_req.TreeScope = TreeScope.TreeScope_Element | TreeScope.TreeScope_Children
        return element_cache_req, children_cache_req

    def _live_window(self, hwnd: int) -> Control:
        try:
            alive = bool(win32gui.IsWindow(hwnd))
        except Exception:
            alive = False
        if not alive:
            raise NodeLookupError('NODE_GONE', f'window {hwnd} no longer exists. Call Snapshot() for the current windows.')
        try:
            control = ControlFromHandle(hwnd)
        except Exception as e:
            raise NodeLookupError('NODE_GONE', f'window {hwnd} is not accessible through UI Automation: {e}') from e
        if not control:
            raise NodeLookupError('NODE_GONE', f'window {hwnd} is not accessible through UI Automation')
        return control

    def _locate_node(self, window: Control, node_id: str, ref: NodeRef, is_browser: bool,
                     element_cache_req: Any, children_cache_req: Any) -> tuple[Control, tuple[int, ...], bool]:
        """Walk the stored child path from the window and verify the element by RuntimeId.

        Returns ``(element, path, in_dom)``. A sibling that moved (content inserted before it)
        is still found by RuntimeId among its siblings; anything else is ``NODE_GONE``.
        """
        def gone(reason: str) -> NodeLookupError:
            return NodeLookupError(
                'NODE_GONE',
                f'node {node_id} ({ref.control_type.lower()} "{ref.name}") {reason}. The window content '
                f'changed; expand its parent again (Snapshot(node="{ref.hwnd}") for the window).',
            )

        try:
            current = CachedControlHelper.build_cached_control(window, element_cache_req)
            in_dom = False
            dom_element = None
            new_path: list[int] = []
            last = len(ref.path) - 1
            for step, index in enumerate(ref.path):
                children = CachedControlHelper.get_cached_children(current, children_cache_req)
                if step == last and ref.runtime_id is not None:
                    match_index = next(
                        (i for i, child in enumerate(children) if _runtime_identity(child) == ref.runtime_id),
                        None,
                    )
                    if match_index is None:
                        raise gone('is no longer there')
                    index = match_index
                elif index >= len(children):
                    raise gone('is no longer there')
                current = children[index]
                new_path.append(index)
                if is_browser and current.CachedAutomationId == 'RootWebArea':
                    in_dom = True
                    dom_element = current
            if ref.runtime_id is not None:
                if _runtime_identity(current) != ref.runtime_id:
                    raise gone('was replaced by another element')
            else:
                name = (current.CachedName or '').strip()
                if name != ref.name and clip_text(name) != ref.name:
                    raise gone('was replaced by another element')
        except NodeLookupError:
            raise
        except Exception as e:
            if is_uia_dead_element_error(e) or isinstance(e, COMError):
                raise gone('is no longer accessible') from e
            raise
        if dom_element is not None:
            self.dom = dom_element
            self.dom_bounding_box = BoundingBox.from_bounding_rectangle(dom_element.CachedBoundingRectangle)
        located = tuple(new_path)
        if located != ref.path:
            self.node_registry.update_path(node_id, located)
        return current, located, in_dom

    def _check_not_excluded(self, hwnd: int) -> None:
        excluded = _excluded_process_names()
        if not excluded:
            return
        process_name = _window_process_name(hwnd)
        if process_name and process_name.casefold() in excluded:
            raise NodeLookupError(
                'NODE_EXCLUDED',
                f'window {hwnd} belongs to {process_name}, which WINDOWS_MCP_EXCLUDE_PROCESSES keeps out of UI Automation.',
            )

    def _assign_outline_ids(self, holder: SemanticNode, hwnd: int) -> list[SemanticNode]:
        """Give every outline node an id (display order) and return them in that order."""
        ordered: list[SemanticNode] = []

        def visit(parent: SemanticNode) -> None:
            for child in parent.children:
                if child.path == ():
                    child.node_id = str(hwnd)
                elif child.path is not None:
                    child.node_id = self.node_registry.register(NodeRef(
                        hwnd=hwnd, path=child.path, runtime_id=child.runtime_id,
                        control_type=child.control_type, name=child.name,
                    ))
                else:
                    point = (child.center.x, child.center.y) if child.center else None
                    child.node_id = self.node_registry.register(NodeRef(
                        hwnd=hwnd, path=(), runtime_id=None, control_type=child.control_type,
                        name=child.name, static_point=point,
                    ))
                ordered.append(child)
                visit(child)

        visit(holder)
        return ordered

    def get_outline_state(self, target: Any, depth: int, words: bool = False) -> TreeState:
        """Expand one window or element to `depth` outline levels (-1 = no depth limit).

        `words=True` also lists the visible words of the expanded element itself (a document
        or edit) as clickable nodes; nothing else is ever split into words.
        """
        self.dom = None
        self.dom_bounding_box = None
        self.dom_is_ia2 = False
        self.element_budget = TreeElementBudget(resolve_max_tree_elements())
        start_time = perf_counter()
        hwnd, node_id = parse_node_id(target)
        ref = self.node_registry.get(node_id) if node_id else None
        if ref is not None and ref.static_point is not None:
            raise NodeLookupError('BAD_NODE_ID', f'node {node_id} is a word box and has nothing to expand; use it as a Click label.')
        window = self._live_window(hwnd)
        self._check_not_excluded(hwnd)
        try:
            is_browser = self.desktop.is_window_browser(window)
        except Exception:
            is_browser = False
        element_cache_req, children_cache_req = self._outline_caches()
        window_bounding_box = window.BoundingRectangle
        window_name = self.app_name_correction(window.Name.strip())
        if ref is not None:
            element, path, in_dom = self._locate_node(window, node_id, ref, is_browser, element_cache_req, children_cache_req)
        else:
            element, path, in_dom = window, (), False
        holder = SemanticNode(control_type='Desktop', element_type='desktop', name='Desktop', window_name='Desktop')
        outline = OutlineContext(hwnd=hwnd, max_depth=depth, root_words=bool(words))
        interactive_nodes, scrollable_nodes, dom_interactive_nodes, dom_informative_nodes = [], [], [], []
        try:
            self.tree_traversal(element, window_bounding_box, window_name, is_browser, interactive_nodes,
                                scrollable_nodes, dom_interactive_nodes, dom_informative_nodes, is_dom=in_dom,
                                is_dialog=False, element_cache_req=element_cache_req,
                                children_cache_req=children_cache_req, current_semantic_node=holder,
                                outline=outline, path=path, sem_depth=-1)
        except Exception as e:
            if is_uia_dead_element_error(e):
                raise NodeLookupError('NODE_GONE', f'{target} disappeared while it was being read.') from e
            raise
        for top in holder.children:
            prune_empty_outline(top)
        ordered = self._assign_outline_ids(holder, hwnd)
        labeled = [
            TreeElementNode(name=n.node_id or '', control_type=n.control_type, bounding_box=n.bounding_box,
                            center=n.center, window_name=n.window_name, metadata={'node_id': n.node_id})
            for n in ordered if n.center is not None and n.bounding_box is not None
        ]
        end_time = perf_counter()
        logger.info("[Tree] Outline of %s (depth %s): %d nodes in %.2fs", target, depth, len(ordered), end_time - start_time)
        return TreeState(
            status=True,
            root_node=TreeElementNode(name="Desktop", control_type="PaneControl", bounding_box=self.screen_box,
                                      center=self.screen_box.get_center(), window_name="Desktop", metadata={}),
            dom_node=None,
            interactive_nodes=labeled,
            scrollable_nodes=[],
            dom_informative_nodes=[],
            capture_sec=end_time - start_time,
            semantic_tree_root=holder,
            truncated=self.element_budget.truncated,
            element_limit=self.element_budget.limit,
            mode='outline',
        )

    def _top_window_node(self, hwnd: int, name: str, status: str, bounding_box: Optional[BoundingBox],
                         is_active: bool, excluded: set[str], element_cache_req: Any) -> SemanticNode:
        metadata: dict[str, Any] = {}
        if status:
            metadata['status'] = status
        if is_active:
            metadata['active'] = True
        collapsed = 0
        process_name = _window_process_name(hwnd) if excluded else None
        if process_name and process_name.casefold() in excluded:
            metadata['excluded'] = True
        else:
            try:
                control = ControlFromHandle(hwnd)
                collapsed = len(CachedControlHelper.get_cached_children(control, element_cache_req))
            except Exception as e:
                logger.debug("[Tree] Could not count children of window %s: %s", hwnd, e)
        return SemanticNode(control_type='Window', element_type='window', name=name, window_name=name,
                            bounding_box=bounding_box, metadata=metadata, node_id=str(hwnd),
                            collapsed=collapsed, path=())

    def get_top_level_state(self, app_windows: list[tuple[Any, bool]], other_handles: list[int]) -> TreeState:
        """One line per top-level window: id (HWND), name, state, rectangle, hidden children."""
        self.dom = None
        self.dom_bounding_box = None
        self.dom_is_ia2 = False
        self.element_budget = TreeElementBudget(resolve_max_tree_elements())
        start_time = perf_counter()
        excluded = _excluded_process_names()
        element_cache_req, _ = self._outline_caches()
        holder = SemanticNode(control_type='Desktop', element_type='desktop', name='Desktop', window_name='Desktop')
        seen: set[int] = set()
        for window, is_active in app_windows:
            if window is None or window.handle in seen:
                continue
            seen.add(window.handle)
            status = getattr(window.status, 'value', window.status) or ''
            holder.add_child(self._top_window_node(window.handle, window.name, str(status), window.bounding_box,
                                                   is_active, excluded, element_cache_req))
        own_pid = os.getpid()
        screen = self.screen_box
        for handle in other_handles:
            if handle in seen:
                continue
            seen.add(handle)
            try:
                # Wind's own overlays (capture frame, flash) are not part of the user's desktop.
                if win32process.GetWindowThreadProcessId(handle)[1] == own_pid:
                    continue
                control = ControlFromHandle(handle)
                rect = control.BoundingRectangle
                # Shell helper windows (1x1 thumbnails, 4-px edge strips, parked off-screen
                # helpers) are not targets.
                if rect.width() < 8 or rect.height() < 8:
                    continue
                if (rect.right <= screen.left or rect.left >= screen.right
                        or rect.bottom <= screen.top or rect.top >= screen.bottom):
                    continue
                class_name = control.ClassName or ''
                name = self.app_name_correction(class_name)
                if name == class_name:
                    name = (control.Name or '').strip() or class_name
            except Exception:
                continue
            holder.add_child(self._top_window_node(handle, name, '', BoundingBox.from_bounding_rectangle(rect),
                                                   False, excluded, element_cache_req))
        end_time = perf_counter()
        return TreeState(
            status=True,
            root_node=TreeElementNode(name="Desktop", control_type="PaneControl", bounding_box=self.screen_box,
                                      center=self.screen_box.get_center(), window_name="Desktop", metadata={}),
            capture_sec=end_time - start_time,
            semantic_tree_root=holder,
            element_limit=self.element_budget.limit,
            mode='top',
        )

    def resolve_node_center(self, target: Any) -> tuple[int, int]:
        """Current on-screen center of an outline node, re-read from the live UI."""
        hwnd, node_id = parse_node_id(target)
        ref = self.node_registry.get(node_id) if node_id else None
        if ref is not None and ref.static_point is not None:
            return ref.static_point
        window = self._live_window(hwnd)
        window_box = window.BoundingRectangle
        if ref is None:
            box = self.iou_bounding_box(window_box, window_box)
        else:
            try:
                is_browser = self.desktop.is_window_browser(window)
            except Exception:
                is_browser = False
            element_cache_req, children_cache_req = self._outline_caches()
            element, _, _ = self._locate_node(window, node_id, ref, is_browser, element_cache_req, children_cache_req)
            box = self.iou_bounding_box(window_box, element.CachedBoundingRectangle)
        if box.width <= 0 or box.height <= 0:
            raise NodeLookupError(
                'NODE_HIDDEN',
                f'{target} has no visible area right now (minimized, scrolled away or off-screen). '
                'Bring it into view and expand again.',
            )
        center = box.get_center()
        self._check_point_reaches(target, hwnd, center.x, center.y)
        return center.x, center.y

    @staticmethod
    def _check_point_reaches(target: Any, hwnd: int, x: int, y: int) -> None:
        """Refuse a label whose point is covered by another window.

        Outline ids address background windows too, so a click on an element of a window that
        sits behind another one would land in the window in front. Wind's own overlays and
        popups owned by the target window (menus, dropdowns) do not count as covering.
        """
        try:
            hit = win32gui.WindowFromPoint((x, y))
            root = win32gui.GetAncestor(hit, 2) if hit else 0  # GA_ROOT
        except Exception:
            return
        if not root or root == hwnd:
            return
        try:
            if win32process.GetWindowThreadProcessId(root)[1] == os.getpid():
                return
        except Exception:
            pass
        owner = root
        for _ in range(8):
            try:
                owner = win32gui.GetWindow(owner, 4)  # GW_OWNER
            except Exception:
                break
            if not owner:
                break
            if owner == hwnd:
                return
        try:
            title = win32gui.GetWindowText(root)
        except Exception:
            title = ''
        raise NodeLookupError(
            'NODE_COVERED',
            f'{target} at ({x},{y}) is covered by window {root} "{title}". Bring window {hwnd} to the '
            'front first (App mode="switch"), then use the label again.',
        )

    def app_name_correction(self,window_name:str)->str:
        match window_name:
            case "Progman":
                return "Desktop"
            case 'Shell_TrayWnd'|'Shell_SecondaryTrayWnd':
                return "Taskbar"
            case 'Microsoft.UI.Content.PopupWindowSiteBridge':
                return "Context Menu"
            case _:
                return window_name

    def get_nodes(self, handle: int, is_browser:bool=False, wait_time:float=0, use_dom:bool=False) -> tuple[list[TreeElementNode],list[ScrollElementNode],list[TextElementNode],Optional[SemanticNode]]:
        if wait_time > 0:
            sleep(wait_time)
        try:
            node = ControlFromHandle(handle)
            if not node:
                 raise RuntimeError(f"Failed to create Control from window handle {handle:#x}")

            # Create fresh cache requests for this traversal session
            element_cache_req = CacheRequestFactory.create_tree_traversal_cache()
            element_cache_req.TreeScope = TreeScope.TreeScope_Element

            children_cache_req = CacheRequestFactory.create_tree_traversal_cache()
            children_cache_req.TreeScope = TreeScope.TreeScope_Element | TreeScope.TreeScope_Children

            window_bounding_box=node.BoundingRectangle

            interactive_nodes, dom_interactive_nodes, dom_informative_nodes, scrollable_nodes = [], [], [], []
            window_name=node.Name.strip()
            window_name=self.app_name_correction(window_name)

            window_sem_node: Optional[SemanticNode] = None
            if not is_browser:
                window_sem_node = SemanticNode(
                    control_type='Window',
                    element_type='window',
                    name=window_name,
                    window_name=window_name,
                )

            self.tree_traversal(node, window_bounding_box, window_name, is_browser, interactive_nodes, scrollable_nodes, dom_interactive_nodes, dom_informative_nodes, is_dom=False, is_dialog=False, element_cache_req=element_cache_req, children_cache_req=children_cache_req, current_semantic_node=window_sem_node)

            # IA2 fallback: Firefox doesn't expose RootWebArea via UIA, so the traversal
            # above finds no DOM content. If this is a browser window and UIA gave us no
            # DOM, walk the IAccessible tree (MSAA / IA2) instead.
            if is_browser and use_dom and self.dom is None:
                try:
                    window_box = BoundingBox(
                        left=window_bounding_box.left,
                        top=window_bounding_box.top,
                        right=window_bounding_box.right,
                        bottom=window_bounding_box.bottom,
                        width=window_bounding_box.width(),
                        height=window_bounding_box.height(),
                    )
                    ia2_t0 = perf_counter()
                    ia2_result = ia2_traversal.traverse_window(
                        hwnd=handle,
                        window_name=window_name,
                        window_bounding_box=window_box,
                    )
                    ia2_ms = (perf_counter() - ia2_t0) * 1000
                    if ia2_result:
                        # traverse_window() already walked the whole IAccessible tree before
                        # returning, so this can't bound traversal time — but it still caps
                        # how much of the result gets appended/serialized.
                        remaining = self.element_budget.remaining
                        capped_interactive = ia2_result.interactive_nodes[:remaining]
                        remaining_after_interactive = max(0, remaining - len(capped_interactive))
                        capped_informative = ia2_result.informative_nodes[:remaining_after_interactive]
                        if (
                            len(capped_interactive) < len(ia2_result.interactive_nodes)
                            or len(capped_informative) < len(ia2_result.informative_nodes)
                        ):
                            self.element_budget.truncated = True
                        self.element_budget.try_consume(len(capped_interactive) + len(capped_informative))
                        dom_interactive_nodes.extend(capped_interactive)
                        dom_informative_nodes.extend(capped_informative)
                        # Pin the bbox to the FIRST Firefox window walked (the active
                        # one — it's first in windows_handles). Subsequent windows
                        # contribute nodes but mustn't clobber the active window's bbox.
                        if not self.dom_is_ia2:
                            self.dom_bounding_box = ia2_result.dom_bounding_box or window_box
                            self.dom_is_ia2 = True
                        logger.info(
                            "IA2 fallback for '%s' produced %d interactive / %d informative nodes in %.1fms",
                            window_name,
                            len(ia2_result.interactive_nodes),
                            len(ia2_result.informative_nodes),
                            ia2_ms,
                        )
                except Exception as e:
                    logger.warning("IA2 fallback failed for '%s' (handle %#x): %s", window_name, handle, e)

            logger.debug(f'Window name:{window_name}')
            logger.debug(f'Interactive nodes:{len(interactive_nodes)}')
            if is_browser:
                logger.debug(f'DOM interactive nodes:{len(dom_interactive_nodes)}')
                logger.debug(f'DOM informative nodes:{len(dom_informative_nodes)}')
            logger.debug(f'Scrollable nodes:{len(scrollable_nodes)}')

            if not is_browser and window_sem_node is not None:
                # tree_traversal visits reversed(children) for native apps — fix ordering now
                _reverse_children_order(window_sem_node)
            elif is_browser:
                # Build browser window semantic tree post-hoc from flat DOM lists
                window_sem_node = SemanticNode(
                    control_type='Window',
                    element_type='window',
                    name=window_name,
                    window_name=window_name,
                )
                for n in dom_interactive_nodes:
                    window_sem_node.add_child(SemanticNode(
                        control_type=n.control_type,
                        element_type='interactive',
                        name=n.name,
                        window_name=n.window_name,
                        center=n.center,
                        bounding_box=n.bounding_box,
                        metadata=dict(n.metadata),
                    ))
                for text_node in dom_informative_nodes:
                    if text_node.text:
                        window_sem_node.add_child(SemanticNode(
                            control_type='Text',
                            element_type='informative',
                            name=text_node.text,
                            window_name=window_name,
                        ))

            if use_dom:
                if is_browser:
                    return (dom_interactive_nodes, scrollable_nodes, dom_informative_nodes, window_sem_node)
                else:
                    return ([], [], [], None)
            else:
                interactive_nodes.extend(dom_interactive_nodes)
                return (interactive_nodes, scrollable_nodes, dom_informative_nodes, window_sem_node)
        except COMError as e:
            uia_exc = from_com_error(e)
            if isinstance(uia_exc, UIADeadElementError):
                logger.debug(f"Window {handle:#x} is no longer accessible (dead element)")
            else:
                logger.error(f"UIA error for handle {handle:#x}: {uia_exc}")
            raise uia_exc from e
        except Exception as e:
            logger.error(f"Error getting nodes for handle {handle}: {e}")
            raise

    def on_focus_change(self, sender: Any):
        """Handle focus change events."""
        # Debounce duplicate events
        current_time = perf_counter()
        element = Control.CreateControlFromElement(sender)
        runtime_id=element.GetRuntimeId()
        event_key = tuple(runtime_id)
        if hasattr(self, '_last_focus_event') and self._last_focus_event:
            last_key, last_time = self._last_focus_event
            if last_key == event_key and (current_time - last_time) < 1.0:
                return None
        self._last_focus_event = (event_key, current_time)

        try:
            logger.debug(f"[WatchDog] Focus changed to: '{element.Name}' ({element.ControlTypeName})")
        except Exception:
            pass
