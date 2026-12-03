"""Material gallery drawn inside a dedicated split Blender area."""
from dataclasses import dataclass
import math
from pathlib import Path
from time import monotonic

import bpy
from bpy.props import StringProperty
import gpu
from bpy_extras import view3d_utils

from . import appearance, catalog, layers, materials, state
from .appearance import BG, BUTTON, CARD, HOVER, LINE, MATTE, MUTED, PANEL, TEXT, mix_color, tr
from .paths import library_path
from .display_scale import interface_scale
from .drag_overlay import DragOverlay, get_api
from .drawing import Painter
from .live_preview import CHANNELS, LivePreview
from .metadata_editor import MetadataEditor, NameEditor, TextField
from .recipe_editor import FolderRecipeEditor
from .recipes import VARIANT_CHANNELS

HOVER_PREVIEW_DELAY = 0.65
HOVER_TIME = 0.14
POPUP_TIME = 0.16
GRAB_TIME = 0.13
DROP_TRANSITION = 0.16
DROP_PROBE_INTERVAL = 1 / 30
DROP_SCALE = 0.68
BUILDER_HEIGHT = 137
EDITOR_MARKER = "rtc_material_core_layout"
DEFAULT_CATEGORY = "Building"
VIEW_FLAGS = ("show_region_toolbar", "show_region_ui", "show_region_header", "show_region_tool_header")
HEADER_LOGO = Path(__file__).with_name("assets") / "material-core-logo.png"


def ease_out(elapsed, duration):
    return 1 - (1 - min(1.0, max(0.0, elapsed / duration))) ** 3


def region_for(area):
    return next((region for region in area.regions if region.type == "WINDOW"), None)


def layout_marker(area):
    if area.type == "IMAGE_EDITOR":
        image = area.spaces.active.image
        if image and image.get(EDITOR_MARKER):
            return image
    return None


def restore_saved_editors():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.as_pointer() not in BROWSERS and layout_marker(area) is not None:
                region = region_for(area)
                if region:
                    with bpy.context.temp_override(window=window, area=area, region=region):
                        bpy.ops.rtc.material_canvas("INVOKE_DEFAULT")
    return 0.4


def open_svn_folder(root, record):
    path = catalog.source_path(root, record["folder"])
    if not path.is_dir():
        raise ValueError("This folder is missing from the SVN working copy.")
    bpy.ops.wm.path_open(filepath=str(path))


def drop_mesh(context, x, y, browser):
    for area in context.window.screen.areas:
        if area.type != "VIEW_3D" or area.as_pointer() == browser:
            continue
        region = region_for(area)
        if region is None or not (region.x <= x < region.x + region.width and region.y <= y < region.y + region.height):
            continue
        coordinate = x - region.x, y - region.y
        space = area.spaces.active.region_3d
        if space is None:
            continue
        direction = view3d_utils.region_2d_to_vector_3d(region, space, coordinate)
        origin = view3d_utils.region_2d_to_origin_3d(region, space, coordinate, clamp=10000.0)
        hit, _, _, _, obj, _ = context.scene.ray_cast(context.evaluated_depsgraph_get(), origin, direction)
        if hit:
            original = obj.original
            if materials.can_assign_to(original) and original.visible_get(view_layer=context.view_layer,
                                                                          viewport=area.spaces.active):
                return original
    return None


BROWSERS = {}


@bpy.app.handlers.persistent
def close_browsers(*_args):
    for browser in list(BROWSERS.values()):
        browser.release(restore_editor=False)


@bpy.app.handlers.persistent
def prepare_layout_undo(*_args):
    for browser in BROWSERS.values():
        browser.undo_pending = True


@dataclass(frozen=True)
class Grab:
    key: str
    x: int
    y: int
    offset_x: int
    offset_y: int
    width: int
    height: int


class Browser:
    def __init__(self, context, owner_id=None):
        self.area_id = context.area.as_pointer()
        self.window = context.window
        self.owner_id = owner_id
        self.screen = context.screen
        self.manager = context.window_manager
        # Settings may already be preparing this library in the background.
        from .settings import maintenance
        config = state.preferences(context)
        indexing = maintenance and maintenance.root == library_path(config) and maintenance.indexing
        self.config = state.State(config, index_on_open=not indexing)
        self.painter = Painter()
        self.hits = []
        self.mouse = (-1, -1)
        self.hover_deadline = None
        self.hover_preview = None
        self.popup_started = 0.0
        self.card_focus = None
        self.card_fade = (None, 0.0)
        self.card_motion_started = 0.0
        self.motion_end = 0.0
        self.motion_timer = self.animation_frame
        self.search_field = TextField()
        self.text_drag = None
        self.tag = ""
        self.variant_family = None
        self.variant_scroll = 0
        self.category = self.initial_category()
        self.collection = ""
        self.collection_picker = None
        self.metadata_editor = None
        self.name_editor = None
        self.recipe_editor = None
        self.collection_scroll = 0
        self.typing = False
        self.detail = self.map = None
        self.detail_opened_at = 0.0
        self.live = LivePreview()
        self.live_angles = (0.0, 0.0)
        self.live_zoom = 1.0
        self.reset_map_view()
        self.live_plane = False
        self.live_layer = 0
        self.live_drag = None
        self.live_error = ""
        self.menu = None
        self.card_menu = None
        self.builder_open = False
        self.builder_height = BUILDER_HEIGHT
        self.layer_refs = []
        self.layer_kind = "4L-mat"
        self.layer_name = ""
        self.layer_press = None
        self.layer_drag = None
        self.scroll = self.limit = self.detail_scroll = self.detail_limit = self.menu_scroll = 0
        self.row_height = 160
        self.gallery_columns = 1
        self.zoom_anchor = None
        self.results_key = None
        self.results = []
        self.pressed = self.drag = None
        self.native_drag = self.native_location = None
        self.pointer = (0, 0)
        self.drag_regions = set()
        self.drag_frame = 0.0
        self.grab_started = 0.0
        self.drag_pending = False
        self.drop_hover = False
        self.drop_from = self.drop_changed_at = self.drop_probe_at = 0.0
        self.drop_probe_pending = False
        self.drag_overlay = None
        self.input = None
        self.cursor_owned = False
        self.undo_pending = False
        area = context.area
        self.original_editor = area.type
        area.type = "IMAGE_EDITOR"
        editor = area.spaces.active
        self.marker = layout_marker(area)
        self.original_flags = [int(getattr(editor, name)) for name in VIEW_FLAGS]
        previous_image = editor.image
        self.zoom = 1.0
        self.detached = owner_id is not None
        if self.marker is not None:
            self.original_editor = self.marker.get("return_editor", self.original_editor)
            self.original_flags = list(self.marker.get("visible_regions", self.original_flags))
            previous_image = self.marker.get("previous_image")
            self.zoom = float(self.marker.get("zoom", 1.0))
            self.detached = self.detached or bool(self.marker.get("detached"))
        if self.detached and self.owner_id is None and self.window.parent is not None:
            self.owner_id = self.window.parent.as_pointer()
        self.previous_image_name = previous_image.name if previous_image else ""
        self.bind_layout(area)
        self.last_tick = 0
        self.handler = bpy.types.SpaceImageEditor.draw_handler_add(self.paint, (), "WINDOW", "POST_PIXEL")
        self.overlay = bpy.types.SpaceView3D.draw_handler_add(self.paint_viewport_drag, (), "WINDOW", "POST_PIXEL")
        BROWSERS[self.area_id] = self
        self.ticker = self.tick
        bpy.app.timers.register(self.ticker, first_interval=0.1)
        area.tag_redraw()

    def bind_layout(self, area):
        area.type = "IMAGE_EDITOR"
        editor = area.spaces.active
        marker = layout_marker(area)
        if marker is None:
            marker = bpy.data.images.new(".Material Core Layout", 1, 1, alpha=True)
            marker[EDITOR_MARKER] = True
            marker.use_fake_user = True
            editor.image = marker
        marker["return_editor"] = self.original_editor
        marker["visible_regions"] = self.original_flags
        marker["zoom"] = self.zoom
        marker["detached"] = self.detached
        previous = bpy.data.images.get(self.previous_image_name)
        if previous is not None:
            marker["previous_image"] = previous
        for name in VIEW_FLAGS:
            setattr(editor, name, False)
        self.tool_header_reset = False
        self.marker = marker

    def area(self):
        try:
            return next((area for area in self.screen.areas if area.as_pointer() == self.area_id), None)
        except ReferenceError:
            return None

    def visible(self):
        try:
            return self.window in self.manager.windows[:] and self.window.screen == self.screen
        except ReferenceError:
            return False

    def tick(self):
        area = self.area()
        if self.undo_pending:
            self.undo_pending = False
            self.clear_drag()
            self.clear_hover()
            self.input = None
            if area is not None and self.window in self.manager.windows[:]:
                self.bind_layout(area)
                area.tag_redraw()
        if area is None or layout_marker(area) != self.marker or self.window not in self.manager.windows[:]:
            self.release(stop_timer=False)
            return None
        if not self.visible():
            self.clear_drag()
            self.text_drag = None
            self.set_cursor(False)
            self.clear_hover()
            self.card_menu = None
            self.collection_picker = None
            self.live_drag = None
            self.card_focus = None
            self.card_fade = (None, 0.0)
            self.mouse = (-1, -1)
            return 0.1
        region = region_for(area)
        if not self.tool_header_reset and any(r.type == "TOOL_HEADER" and r.height > 1 for r in area.regions):
            # Blender can retain the duplicated tool header despite the hidden RNA flag.
            editor = area.spaces.active
            editor.show_region_tool_header = True
            editor.show_region_tool_header = False
            self.tool_header_reset = True
            area.tag_redraw()
        if self.painter.scale != interface_scale(self.window, bpy.context.preferences):
            area.tag_redraw()
        if self.input is None and region is not None:
            with bpy.context.temp_override(window=self.window, area=area, region=region):
                bpy.ops.rtc.material_canvas("INVOKE_DEFAULT")
            area.tag_redraw()
        if self.painter.pending:
            area.tag_redraw()
        now = monotonic()
        if self.hover_deadline is not None and now >= self.hover_deadline:
            self.hover_deadline = None
            self.hover_preview = self.hovered_card()
            if self.hover_preview:
                self.popup_started = now
                self.animate(POPUP_TIME, now)
                area.tag_redraw()
        if self.drag_pending:
            self.redraw_drag(now)
        interval = 0.15 if self.config.busy else 1.0
        if now - self.last_tick >= interval:
            self.last_tick = now
            try:
                if self.config.advance():
                    entries = self.config.entries
                    if self.detail and self.detail not in entries:
                        self.detail = self.map = None
                        self.reset_map_view()
                    if self.pressed and self.pressed.key not in entries:
                        self.clear_drag()
                    area.tag_redraw()
            except (OSError, ValueError) as error:
                self.config.status = str(error)
                area.tag_redraw()
        return 0.05 if self.drag else 0.1

    def animate(self, duration, now):
        self.motion_end = max(self.motion_end, now + duration)
        if not bpy.app.timers.is_registered(self.motion_timer):
            bpy.app.timers.register(self.motion_timer, first_interval=0.0)

    def animation_frame(self):
        area = self.area()
        if area is None or not self.visible():
            return None
        now = monotonic()
        if self.drag and self.native_drag:
            self.track_native_drag(area, now)
        if self.drag:
            self.probe_drop_hover(now)
            if self.drag_overlay:
                self.move_drag_overlay(self.drag_bounds(now))
            else:
                self.redraw_drag(now)
        else:
            area.tag_redraw()
        if (self.drag and self.native_drag) or self.drop_probe_pending or now < self.motion_end:
            return 1 / (60 if self.drag else 45)
        return None

    def set_cursor(self, inside):
        if inside != self.cursor_owned:
            try:
                if inside:
                    self.window.cursor_modal_set("DEFAULT")
                else:
                    self.window.cursor_modal_restore()
                self.cursor_owned = inside
            except ReferenceError:
                self.cursor_owned = False

    def release(self, stop_timer=True, restore_editor=True):
        BROWSERS.pop(self.area_id, None)
        self.clear_drag()
        self.set_cursor(False)
        if stop_timer and bpy.app.timers.is_registered(self.ticker):
            bpy.app.timers.unregister(self.ticker)
        if bpy.app.timers.is_registered(self.motion_timer):
            bpy.app.timers.unregister(self.motion_timer)
        self.config.close()
        self.painter.close()
        bpy.types.SpaceImageEditor.draw_handler_remove(self.handler, "WINDOW")
        bpy.types.SpaceView3D.draw_handler_remove(self.overlay, "WINDOW")
        area = self.area()
        if restore_editor and area is not None and layout_marker(area) == self.marker:
            editor = area.spaces.active
            for name, visible in zip(VIEW_FLAGS, self.marker.get("visible_regions", (1, 0, 1, 0))):
                setattr(editor, name, bool(visible))
            editor.image = self.marker.get("previous_image")
            area.type = self.marker.get("return_editor", "IMAGE_EDITOR")
            if self.marker.users == 1:
                self.marker.use_fake_user = False
            area.tag_redraw()

    def dismiss(self):
        window_id = self.window.as_pointer() if self.detached else None
        self.release()
        if window_id is None:
            return

        def close_window():
            window = next((item for item in self.manager.windows if item.as_pointer() == window_id), None)
            if window:
                with bpy.context.temp_override(window=window):
                    bpy.ops.wm.window_close()
            return None

        bpy.app.timers.register(close_window, first_interval=0.0)

    def hit(self, x, y, width, height, action):
        self.hits.append((x, y, width, height, action))
        return x <= self.mouse[0] < x + width and y <= self.mouse[1] < y + height

    def action_at(self, point):
        x, y = point
        return next((action for ix, iy, w, h, action in reversed(self.hits)
                     if ix <= x < ix + w and iy <= y < iy + h), None)

    def catalog_card_under_pointer(self, *, include_buttons=False):
        if (self.name_editor or self.metadata_editor or self.recipe_editor or self.menu or self.card_menu or self.collection_picker
                or self.detail or self.typing or self.pressed or self.layer_press):
            return None
        action = self.action_at(self.mouse)
        card_actions = {"card", "favorite", "folder"} if include_buttons else {"card"}
        if action and action[0] in card_actions and action[1] in self.config.entries:
            return action[1]
        return None

    def hovered_card(self):
        key = self.catalog_card_under_pointer()
        return key if key is not None and self.config.cover(self.config.entries[key]) else None

    def clear_hover(self):
        was_visible = self.hover_preview is not None
        self.hover_deadline = self.hover_preview = None
        return was_visible

    def card_level(self, key, now):
        if key == self.card_focus and key is not None:
            return ease_out(now - self.card_motion_started, HOVER_TIME)
        previous, strength = self.card_fade
        if key == previous and key is not None:
            return strength * (1 - ease_out(now - self.card_motion_started, HOVER_TIME))
        return 0.0

    def focus_card(self, key, now):
        if key != self.card_focus:
            self.card_fade = (self.card_focus, self.card_level(self.card_focus, now))
            self.card_focus = key
            self.card_motion_started = now
            self.animate(HOVER_TIME, now)

    def button(self, x, y, width, label, action, active=False, height=32, *, icon=None, primary=False):
        p = self.painter
        hover = self.hit(x, y, width, height, action)
        color = appearance.theme.hover if primary and hover else appearance.theme.accent if primary else (
            HOVER if hover else appearance.theme.dark if active else BUTTON)
        foreground = appearance.theme.ink if primary else appearance.theme.label if active else TEXT
        border = appearance.theme.accent if primary else appearance.theme.border if active or hover else LINE
        p.surface(x, y, width, height, 7, color, border)
        if icon in {"search", "back"}:
            p.icon(icon, x + 14, y + height / 2, foreground if active else MUTED, color)
        elif icon == "chevron":
            p.icon(icon, x + width - 13, y + height / 2, MUTED, color)
        elif icon:
            p.icon(icon, x + width / 2, y + height / 2, foreground, color)
        pad = 27 if icon in {"search", "back"} else 10
        reserve = 24 if icon == "chevron" else 9
        if label and width > pad + reserve:
            p.text(x + pad, y + (height - 11) / 2, label,
                   MUTED if action == ("search", None) and not active and not self.search else foreground,
                   width=width - pad - reserve)

    def folder_button(self, x, y, height, key):
        self.button(x, y, 32, "", ("folder", key), height=height, icon="folder")

    def drop_strength(self, now):
        amount = ease_out(now - self.drop_changed_at, DROP_TRANSITION)
        return self.drop_from + (float(self.drop_hover) - self.drop_from) * amount

    def set_drop_hover(self, valid, now):
        if valid != self.drop_hover:
            self.drop_from = self.drop_strength(now)
            self.drop_changed_at = now
            self.drop_hover = valid
            self.animate(DROP_TRANSITION, now)

    def probe_drop_hover(self, now):
        if self.drop_probe_pending and now >= self.drop_probe_at:
            self.drop_probe_pending = False
            self.drop_probe_at = now + DROP_PROBE_INTERVAL
            try:
                location = self.native_location if self.native_drag else self.owner_drop_location(self.pointer)
                hit = self.mesh_at_drop(bpy.context, location)
            except (ReferenceError, RuntimeError, ValueError):
                hit = None
            self.set_drop_hover(hit is not None, now)

    def drag_bounds(self, now=None):
        now = monotonic() if now is None else now
        level = ease_out(now - self.grab_started, GRAB_TIME)
        scale = (1.0 + 0.045 * level) * (1.0 - (1.0 - DROP_SCALE) * self.drop_strength(now))
        return (round(self.pointer[0] - self.drag.offset_x * scale),
                round(self.pointer[1] - self.drag.offset_y * scale + 4 * level * self.painter.scale),
                round(self.drag.width * scale), round(self.drag.height * scale))

    def redraw_drag(self, now):
        self.drag_frame = now
        self.drag_pending = False
        targets = set()
        if self.drag and self.visible() and not self.drag_overlay:
            x, y, width, height = self.drag_bounds()
            for area in self.screen.areas:
                if area.type != "VIEW_3D" and area.as_pointer() != self.area_id:
                    continue
                region = region_for(area)
                if region and x < region.x + region.width and x + width > region.x \
                        and y < region.y + region.height and y + height > region.y:
                    targets.add(region)
        for region in self.drag_regions | targets:
            try:
                region.tag_redraw()
            except ReferenceError:
                pass
        self.drag_regions = targets

    def clear_drag(self):
        if self.drag_overlay:
            self.drag_overlay.close()
            self.drag_overlay = None
        self.pressed = self.drag = None
        self.native_drag = self.native_location = None
        self.layer_press = self.layer_drag = None
        self.map_drag = None
        self.drop_hover = self.drop_probe_pending = False
        self.drop_from = self.drop_changed_at = self.drop_probe_at = 0.0
        self.redraw_drag(monotonic())

    def paint_viewport_drag(self):
        if self.drag and not self.drag_overlay and bpy.context.window == self.window and bpy.context.screen == self.screen:
            with gpu.matrix.push_pop():
                gpu.matrix.scale_uniform(self.painter.scale)
                self.paint_drag(bpy.context.region)

    def start_drag_overlay(self, bounds, title, preview):
        self.drag_overlay = DragOverlay.create(self.window, bounds, title, preview, appearance.theme.accent, self.painter.scale)
        if self.drag_overlay:
            self.move_drag_overlay(bounds)

    def move_drag_overlay(self, bounds):
        try:
            self.drag_overlay.move(self.window, bounds, self.pointer, allow_outside=bool(self.drag and (self.detached or self.native_drag)))
        except OSError:
            self.drag_overlay.close()
            self.drag_overlay = None

    def paint_drag(self, region):
        grab = self.drag
        x, y, width, height = self.drag_bounds()
        x, y = x - region.x, y - region.y
        if x >= region.width or y >= region.height or x + width <= 0 or y + height <= 0:
            return
        entry = self.config.entries.get(grab.key)
        if entry:
            scale = self.painter.scale
            x, y, width, height = (value / scale for value in (x, y, width, height))
            self.painter.round_rect(x + 3, y - 5, width + 2, height + 2, 12, MATTE)
            self.paint_card(entry, x, y, width, height, 1.0, drag=True)

    def paint_card(self, entry, x, y, width, height, level=0.0, *, drag=False):
        p = self.painter
        border = appearance.theme.accent if drag else mix_color(LINE, appearance.theme.accent, level * 0.67)
        p.surface(x, y, width, height, 10, mix_color(CARD, HOVER, level * 0.60),
                  border)
        lifted = round(level * 2)
        p.round_rect(x + 5, y + 33, width - 10, height - 38, 6, MATTE)
        if cover := self.config.cover(entry):
            p.image(cover, x + 7, y + 34 + lifted, width - 14, height - 43)
        badges = ["4L"] if entry["kind"] in layers.LAYERED_KINDS else []
        if entry["kind"] in {"Decal", layers.LAYER_DECAL} or (entry["kind"] in layers.LAYERED_KINDS and any(
                group["maps"].get("Diffuse") and catalog.has_alpha(group) for group in entry["groups"].values())):
            badges.append("DL")
        family = self.config.variants.get(entry.get("family"), ())
        if sum(item["id"] not in self.config.ignored or item is entry for item in family) > 1:
            badges.append("Var")
        if entry.get("issues"):
            badges.append("!")
        for index, badge in enumerate(badges):
            color, label = {
                "4L": (appearance.theme.dark, appearance.theme.label),
                "Var": ((0.12, 0.29, 0.19, 1), (0.66, 0.95, 0.73, 1)),
            }.get(badge, ((0.24, 0.18, 0.29, 1), (0.89, 0.77, 0.95, 1)))
            p.round_rect(x + 9, y + height - 27 - index * 20, 30 if badge == "Var" else 25, 18, 4, color)
            p.text(x + 15, y + height - 22 - index * 20, badge, label, size=10)
        name = self.config.metadata.get(entry["id"], {}).get("name") or entry["name"]
        p.text(x + 10, y + 12, name, mix_color((0.80, 0.85, 0.86, 1), TEXT, level), width=width - 20)

    def paint(self):
        context = bpy.context
        area = context.area
        if area is None or area.as_pointer() != self.area_id:
            return
        scale = interface_scale(context.window, context.preferences)
        if self.painter.scale != scale:
            self.clear_hover()
            if self.mouse != (-1, -1):
                region = context.region
                self.mouse = ((self.pointer[0] - region.x) / scale, (self.pointer[1] - region.y) / scale)
            self.painter.scale = scale
        # Shapes and hit boxes use the same logical coordinates.
        with gpu.matrix.push_pop():
            gpu.matrix.scale_uniform(scale)
            self.paint_scaled(context)

    def paint_scaled(self, context):
        width, height = self.logical_size(context.region)
        self.builder_height = BUILDER_HEIGHT + (36 if width < 420 else 0)
        self.hits = []
        self.painter.begin_frame()
        p = self.painter
        p.rect(0, 0, width, height, BG)
        p.rect(0, height - 59, width, 59, PANEL)
        p.rect(0, height - 59, width, 1, LINE)
        palette_width = 94 if width >= 420 else 51
        logo_width = min(188, width - 89 - palette_width)
        if logo_width > 0:
            p.image(HEADER_LOGO, 17, height - 48, logo_width, 37)
        self.button(width - 54 - palette_width, height - 46, palette_width,
                    tr("4L palette") if width >= 420 else "4L", ("palette_toggle", None), self.builder_open)
        self.button(width - 47, height - 46, 30, "", ("close", None), icon="close")
        if self.detail in self.config.entries:
            self.draw_detail(width, height, self.config.entries[self.detail])
        else:
            self.draw_gallery(width, height)
        if self.builder_open:
            self.draw_builder(width)
        if self.card_menu:
            self.draw_card_menu(width, height)
        if self.collection_picker:
            self.draw_collection_picker(width, height)
        p.rect(0, 0, width, 32, PANEL)
        p.rect(0, 31, width, 1, LINE)
        if self.layer_drag is not None:
            status = tr("Drop on a slot to reorder · Drop in the catalog to remove")
        elif self.drag:
            status = tr("Drop on a palette slot or a mesh") if self.builder_open else tr("Drop on a mesh in another 3D View")
        else:
            status = self.config.status
        action = self.action_at(self.mouse)
        if action and action[0] == "folder" and not self.drag:
            status = tr("Open SVN folder")
        elif action and action[0] == "favorite":
            status = tr("Remove from Favorites") if action[1] in self.config.favorites else tr("Add to Favorites")
        if self.config.busy:
            p.round_rect(17, 13, 6, 6, 3, appearance.theme.accent)
        p.text(31 if self.config.busy else 17, 11, tr(status), MUTED, size=11, width=width - 45)
        if self.drag and not self.drag_overlay:
            self.paint_drag(context.region)
        elif self.layer_drag is not None and not self.drag_overlay:
            self.paint_layer_drag()
        elif self.hover_preview and self.hovered_card() == self.hover_preview:
            self.paint_hover_preview(width, height)
        if self.metadata_editor or self.name_editor or self.recipe_editor:
            self.hits.clear()
            gpu.state.blend_set("ALPHA")
            try:
                p.rect(0, 0, width, height, (0.0, 0.0, 0.0, 0.62))
            finally:
                gpu.state.blend_set("NONE")
            if self.name_editor:
                self.draw_name_editor(width, height)
            elif self.recipe_editor:
                self.draw_recipe_editor(width, height)
            else:
                self.draw_metadata_editor(width, height)

    def logical_size(self, region):
        scale = self.painter.scale
        return int(region.width / scale), int(region.height / scale)

    @property
    def search(self):
        return self.search_field.text

    @search.setter
    def search(self, value):
        self.search_field = TextField(value)

    def text_field(self, field, x, y, width, action, active, placeholder="", *, height=32, icon=None):
        if width < 20:
            return
        p = self.painter
        self.hit(x, y, width, height, action)
        p.surface(x, y, width, height, 6, BG, appearance.theme.accent if active else LINE)
        padding = 30 if icon else 10
        if icon:
            p.icon(icon, x + 15, y + height / 2, MUTED)
        limit = max(1, width - padding - 9)
        measure = lambda value: p.text_width(value, 13)
        start = min(field.view[1], field.cursor) if active else 0
        while active and start < field.cursor and measure(field.text[start:field.cursor]) > limit:
            start += 1
        end = start
        while end < len(field.text) and measure(field.text[start:end + 1]) <= limit:
            end += 1
        visible = field.text[start:end]
        field.view = (x + padding, start, visible)
        if active:
            a, b = field.selection
            left = measure(field.text[start:max(start, min(a, end))])
            right = measure(field.text[start:max(start, min(b, end))])
            if left < right:
                p.rect(x + padding + left, y + (height - 18) / 2, right - left, 18, appearance.theme.dark)
            caret = x + padding + measure(field.text[start:field.cursor])
            p.rect(caret, y + (height - 18) / 2, 1, 18, appearance.theme.accent)
        p.text(x + padding, y + (height - 12) / 2, visible or (placeholder if not field.text else ""),
               TEXT if visible else MUTED, width=limit + 1)

    def metadata_field(self, draft, key, x, y, width, placeholder=""):
        self.text_field(draft.fields[key], x, y, width, ("meta_field", key), draft.focus == key, placeholder)

    def place_caret(self, field, extend=False):
        x, start, visible = field.view
        target = self.mouse[0] - x
        position = min(range(len(visible) + 1),
                       key=lambda index: abs(self.painter.text_width(visible[:index], 13) - target))
        if extend and target < 0 and field.cursor == start:
            position = -1
        elif extend and target > self.painter.text_width(visible, 13) and field.cursor == start + len(visible):
            position += 1
        field.select(start + position, extend)

    def select_text(self, field, extend=False, word=False):
        self.place_caret(field, extend)
        if word:
            field.select_word()
        self.text_drag = field

    def draw_metadata_editor(self, width, height):
        draft = self.metadata_editor
        p = self.painter
        panel_w = min(584, width - 24)
        panel_h = min(height - 24, 410 if draft.has_layers else 340)
        if panel_w < 175 or panel_h < 130:
            return
        x, y = round((width - panel_w) / 2), round((height - panel_h) / 2)
        top, left, inner = y + panel_h, x + 18, panel_w - 36
        p.surface(x, y, panel_w, panel_h, 12, PANEL, mix_color(LINE, appearance.theme.accent, 0.35))
        p.rect(x + 1, top - 53, panel_w - 2, 1, LINE)
        title = tr("Add tag") if draft.tags_only else tr("Edit tags")
        p.text(left, top - 24, title, size=17, width=inner - 36)
        p.text(left, top - 43, draft.initial.get("name") or draft.entry["name"], MUTED, size=11, width=inner - 36)
        self.button(left + inner - 29, top - 38, 29, "", ("meta_cancel", None), height=25, icon="close")
        minimum = 313 if draft.has_layers else 245
        if panel_h < minimum or panel_w < 234:
            p.text(left, y + 43, tr("Enlarge this area to edit tags"), MUTED, width=inner)
            return
        line = top - 72
        p.text(left, line, tr("Tags"), MUTED, size=11)
        self.metadata_field(draft, "tag", left, line - 38, inner - 66, tr("Type a tag or paste a comma-separated list"))
        self.button(left + inner - 60, line - 38, 60, tr("Add"), ("meta_add", None))
        suggestions = draft.suggestions()
        if suggestions:
            tile = (inner + 5) / len(suggestions)
            for index, tag in enumerate(suggestions):
                self.button(left + tile * index, line - 66, tile - 5, tag, ("meta_suggest", tag), height=22)
        else:
            p.text(left, line - 58, tr("Enter to add"), MUTED, size=11, width=inner)

        tags_bottom = y + (136 if draft.has_layers else 68)
        tags_top = line - 72
        self.draw_tag_chips(draft, left, tags_bottom, inner, max(26, tags_top - tags_bottom))
        if draft.has_layers:
            layers_y = y + 86
            p.text(left, layers_y + 37, tr("Layer order"), MUTED, size=11)
            self.metadata_field(draft, "layers", left, layers_y, inner, tr("Automatic"))
            keys = ", ".join(draft.entry["groups"])
            p.text(left, layers_y - 14, tr("1–4 keys, comma-separated · {keys}", keys=keys), MUTED, size=10, width=inner)

        p.rect(x + 1, y + 56, panel_w - 2, 1, LINE)
        storage = tr("Local 4L preset") if draft.preset else tr("Shared Catalog")
        p.text(left, y + 23, storage, MUTED, size=10, width=max(0, inner - 162))
        if draft.error:
            p.text(left, y + 44, tr(draft.error), (1.0, 0.52, 0.47, 1), size=10, width=inner)
        self.button(left + inner - 155, y + 12, 68, tr("Cancel"), ("meta_cancel", None))
        self.button(left + inner - 79, y + 12, 79, tr("Save"), ("meta_save", None), primary=True)

    def draw_recipe_editor(self, width, height):
        draft = self.recipe_editor
        panel_w, panel_h = min(1060, width - 24), height - 28
        if panel_w < 240 or panel_h < 180:
            return
        x, y = (width - panel_w) // 2, 14
        left, right, top = x + 17, x + panel_w - 17, y + panel_h
        p = self.painter
        p.surface(x, y, panel_w, panel_h, 12, PANEL, appearance.theme.border)
        if draft.confirm_delete:
            self.draw_recipe_delete(draft, left, right, top, y)
            return
        delete_width = (112 if panel_w >= 400 else 80) if draft.can_delete else 0
        p.text(left, top - 30, tr("Edit recipe"), size=18, width=right - left - delete_width)
        p.text(left, top - 50, draft.folder, MUTED, size=11, width=right - left)
        if delete_width:
            label = tr("Delete recipe") if panel_w >= 400 else tr("Delete")
            self.button(right - delete_width, top - 41, delete_width, label,
                        ("recipe_delete", None), height=28)
        lower, upper = y + 72, top - 63
        compact = panel_w < 540
        heights = [max(154, 58 + 37 * len(card.channels) + (30 if card.kind in layers.LAYERED_KINDS else 0)) +
                   (80 if compact else 0) for card in draft.variations]
        draft.scroll_limit = max(0, sum(heights) + 10 * (len(heights) - 1) - (upper - lower))
        if draft.initial_scroll:
            draft.scroll = sum(heights[:draft.active]) + 10 * draft.active
            draft.initial_scroll = False
        draft.scroll = min(draft.scroll, draft.scroll_limit)
        card_top = upper + draft.scroll
        menu = None
        for index, (card, card_height) in enumerate(zip(draft.variations, heights)):
            bottom = card_top - card_height
            if bottom < upper and card_top > lower:
                menu = self.draw_recipe_variation(draft, card, index, left, right, card_top, bottom,
                                                   lower, upper, compact) or menu
            card_top = bottom - 10
        if menu:
            self.draw_recipe_kinds(*menu, lower, upper)
        error = draft.error
        if error:
            p.text(left, y + 54, error, (1, 0.55, 0.49, 1), size=11, width=right - left)
        narrow = panel_w < 390
        add_y = max(y + 15, card_top - 25)
        self.button(left, add_y, 42 if narrow else 155, "+" if narrow else tr("+ Add variation"), ("recipe_add", None))
        self.button(right - 158, y + 15, 77, tr("Cancel"), ("recipe_cancel", None))
        self.button(right - 75, y + 15, 75, tr("Save"), ("recipe_save", None), primary=True)

    def draw_recipe_delete(self, draft, left, right, top, bottom):
        p = self.painter
        p.text(left, top - 35, tr("Delete recipe"), size=18, width=right - left)
        name = draft.folder if draft.expected is not None else draft.material_recipe["name"]
        p.text(left, top - 58, name, MUTED, size=12, width=right - left)
        prompt = ("Delete all saved variants for this folder?" if draft.expected is not None
                  else "Delete this saved material recipe?")
        p.text(left, top - 86, tr(prompt), size=13, width=right - left)
        if draft.error:
            p.text(left, bottom + 56, draft.error, (1, 0.55, 0.49, 1), size=11, width=right - left)
        self.button(right - 172, bottom + 15, 78, tr("Cancel"), ("recipe_keep", None))
        self.button(right - 85, bottom + 15, 85, tr("Delete"), ("recipe_confirm_delete", None), primary=True)

    def draw_recipe_variation(self, draft, card, index, left, right, top, bottom, lower, upper, compact):
        p = self.painter
        visible_bottom, visible_top = max(lower, bottom), min(upper, top)
        p.surface(left, visible_bottom, right - left, visible_top - visible_bottom, 8, CARD, LINE)
        control_x = left + 12
        control_right = right - (12 if compact else 164)
        menu = None
        if lower <= top - 42 and top <= upper:
            p.text(control_x, top - 25, tr("Variant {number}", number=index + 1), size=15, width=120)
            menu_right = control_right
            if len(draft.variations) > 1:
                label = tr("Remove variation") if control_right - control_x >= 435 else ""
                button_width = 132 if label else 25
                menu_right -= button_width + 5
                self.button(control_right - button_width, top - 38, button_width, label,
                            ("recipe_remove", index), height=28, icon="close" if not label else None)
            menu_x = max(control_x + 76, menu_right - 165)
            self.button(menu_x, top - 38, menu_right - menu_x, tr("Standard" if card.kind == "Standart" else card.kind), ("recipe_kind", index),
                        height=28, icon="chevron")
            if draft.menu == index:
                menu = (index, menu_x, menu_right, top - 38)
        preview_space = 75 if compact else 128
        preview_y = top - (129 if compact else 145)
        if preview_y >= lower and preview_y + preview_space <= upper:
            self.draw_recipe_sphere(draft, card, (right - preview_space - 15, preview_y, preview_space))
        row_top = top - 50 - (80 if compact else 0)
        if card.kind in layers.LAYERED_KINDS:
            if lower <= row_top - 24 and row_top <= upper:
                p.text(control_x, row_top - 15, tr("Layer"), MUTED, size=11, width=52)
                for slot in range(layers.LIMIT):
                    self.button(control_x + 55 + 33 * slot, row_top - 24, 29, str(slot + 1),
                                ("recipe_slot", (index, slot)), active=card.slot == slot, height=24)
            row_top -= 30
        label_w = min(120, max(62, (control_right - control_x) // 5))
        for offset, channel in enumerate(card.channels):
            line = row_top - 32 - offset * 37
            if line < lower or line + 32 > upper:
                continue
            p.text(control_x, line + 10, tr(channel), size=11, width=label_w - 4)
            field_x = control_x + label_w
            value = card.fields[channel]
            path_key = (index, card.slot, channel)
            right_buttons = 62 if value else 31
            self.text_field(draft.path_field(path_key), field_x, line, control_right - field_x - right_buttons,
                            ("recipe_path", path_key), draft.path_focus == path_key, tr("Choose texture…"))
            self.button(control_right - right_buttons + 2, line, 27, "", ("recipe_browse", (index, channel)),
                        icon="folder")
            if value:
                self.button(control_right - 29, line, 29, "", ("recipe_clear", (index, channel)), icon="close")
        return menu

    def draw_recipe_kinds(self, index, left, right, anchor, lower, upper):
        menu_height = 7 + len(VARIANT_CHANNELS) * 28
        y = min(upper - menu_height, max(lower, anchor - menu_height))
        self.painter.surface(left, y, right - left, menu_height, 7, PANEL, appearance.theme.border)
        for row, kind in enumerate(VARIANT_CHANNELS):
            self.button(left + 3, y + menu_height - 29 - row * 28, right - left - 6, tr("Standard" if kind == "Standart" else kind),
                        ("recipe_choose_kind", (index, kind)), height=25)

    def draw_recipe_sphere(self, draft, card, bounds):
        x, y, edge = bounds
        self.painter.surface(x, y, edge, edge, 7, MATTE)
        paths = {}
        for channel in card.channels:
            if path := draft.preview_path(self.config.root, card.fields[channel]):
                paths[channel] = path
        exr = {path for path in paths.values() if Path(path).suffix.casefold() == ".exr"}
        for path in exr - draft.preview_exr:
            self.config.preview(path)
        draft.preview_exr.update(exr)
        self.config.preview_strip([path for path in paths.values() if path not in exr])
        textures = {}
        for channel, path in paths.items():
            cached = self.config.map_previews.get(path) or self.config.map_thumbnails.get(path, {})
            if texture := self.painter.image_texture(cached.get("path")):
                textures[channel] = texture
        if not self.live_error:
            try:
                self.live.draw((x + edge / 2, y + edge / 2), (edge * 0.46, edge * 0.46), textures, (0.0, 0.0),
                               1.0, False, card.kind in {"Decal", layers.LAYER_DECAL})
            except (RuntimeError, ValueError) as error:
                self.live_error = str(error)

    def recipe_event(self, context, event):
        draft = self.recipe_editor
        kind = event.type
        if draft.confirm_delete:
            action, _ = self.action_at(self.mouse) or (None, None)
            if kind == "ESC" or (kind == "LEFTMOUSE" and action == "recipe_keep"):
                draft.confirm_delete = False
                draft.error = ""
            elif kind == "LEFTMOUSE" and action == "recipe_confirm_delete":
                self.delete_recipe_draft()
            return
        if kind == "ESC":
            if draft.path_focus is not None:
                draft.path_focus = None
            elif draft.menu is not None:
                draft.menu = None
            else:
                self.recipe_editor = None
        elif kind in {"WHEELUPMOUSE", "WHEELDOWNMOUSE"}:
            direction = 1 if kind == "WHEELDOWNMOUSE" else -1
            draft.scroll = min(draft.scroll_limit, max(0, draft.scroll + direction * 87))
            draft.menu = None
        elif kind == "LEFTMOUSE":
            action, value = self.action_at(self.mouse) or (None, None)
            if action == "recipe_path":
                extend = event.shift and draft.path_focus == value
                draft.path_focus, draft.active, draft.menu = value, value[0], None
                self.select_text(draft.path_field(value), extend, getattr(event, "value", "PRESS") == "DOUBLE_CLICK")
                return
            draft.path_focus = None
            if action == "recipe_kind":
                draft.active = value
                draft.menu = None if draft.menu == value else value
                return
            draft.menu = None
            if action == "recipe_cancel":
                self.recipe_editor = None
            elif action == "recipe_add":
                draft.add()
            elif action == "recipe_remove":
                draft.remove(value)
            elif action == "recipe_delete" and draft.can_delete:
                draft.confirm_delete = True
                draft.error = ""
            elif action == "recipe_slot":
                index, slot = value
                draft.active = index
                draft.variations[index].slot = slot
            elif action == "recipe_choose_kind":
                index, shader = value
                draft.active = index
                draft.variations[index].kind = shader
            elif action == "recipe_browse":
                draft.browse(self, *value)
            elif action == "recipe_clear":
                index, channel = value
                draft.active = index
                draft.variations[index].fields[channel] = ""
                draft.error = ""
            elif action == "recipe_save":
                self.save_recipe_draft()
        elif kind in {"RET", "NUMPAD_ENTER"} and event.ctrl:
            self.save_recipe_draft()
        elif draft.path_focus is not None:
            if kind in {"RET", "NUMPAD_ENTER", "TAB"}:
                draft.path_focus = None
            else:
                key = draft.path_focus
                field = draft.path_field(key)
                field.key(event, context.window_manager)
                index, slot, channel = key
                draft.variations[index].slots[slot][channel] = field.text
                draft.error = ""

    def delete_recipe_draft(self):
        draft = self.recipe_editor
        try:
            self.config.delete_saved_recipe(draft.folder, draft.expected, draft.material_recipe)
        except (OSError, TypeError, ValueError) as error:
            draft.error = tr(str(error))
            return
        removed = draft.expected["variants"] if draft.expected is not None else (draft.material_recipe,)
        for variant in removed:
            self.config.gallery_covers.pop(variant["id"], None)
            self.config.variant_spheres.pop(variant["id"], None)
        self.detail = self.map = None
        self.config.status = tr("Recipe deleted. Updating the catalog…")
        self.recipe_editor = None

    def save_recipe_draft(self):
        draft = self.recipe_editor
        try:
            payload = draft.payload()
            self.config.save_folder_recipe(payload, draft.expected, draft.original)
        except (OSError, TypeError, ValueError) as error:
            draft.error = tr(str(error))
            return
        for variant in payload["variants"]:
            self.config.gallery_covers.pop(variant["id"], None)
            self.config.variant_spheres.pop(variant["id"], None)
        if self.detail in payload.get("excluded", ()):
            self.detail = payload["variants"][0]["id"]
        self.map = None
        self.config.status = tr("Shared recipe saved. Updating the catalog…")
        self.recipe_editor = None

    def draw_name_editor(self, width, height):
        draft = self.name_editor
        panel_w, panel_h = min(430, width - 24), 160
        if panel_w < 195 or height < panel_h + 16:
            return
        p = self.painter
        x, y = round((width - panel_w) / 2), round((height - panel_h) / 2)
        left, inner = x + 16, panel_w - 32
        p.surface(x, y, panel_w, panel_h, 12, PANEL, mix_color(LINE, appearance.theme.accent, 0.35))
        p.text(left, y + 133, draft.title, size=16, width=inner)
        self.metadata_field(draft, "name", left, y + 83, inner, tr("Enter a name"))
        if draft.error:
            p.text(left, y + 63, tr(draft.error), (1.0, 0.52, 0.47, 1), size=11, width=inner)
        self.button(left + inner - 163, y + 15, 72, tr("Cancel"), ("name_cancel", None))
        self.button(left + inner - 83, y + 15, 83, draft.action, ("name_save", None), primary=True)

    def focus_field(self, draft, key, event):
        extend = event.shift and draft.focus == key
        draft.focus = key
        self.select_text(draft.fields[key], extend, event.value == "DOUBLE_CLICK")

    def save_name_draft(self):
        draft = self.name_editor
        name = draft.fields["name"].text.strip()
        try:
            if draft.rename_palette:
                if not name:
                    raise ValueError(tr("Enter a name for the 4L material."))
                self.layer_name = name
            elif draft.collection is None:
                self.config.create_collection(name)
                self.config.status = tr("Created collection: {name}", name=name)
            else:
                self.config.save_preset(name, draft.refs, draft.collection, kind=draft.kind)
                self.layer_name = name
                title = dict(self.collection_labels(include_ignore=False)).get(draft.collection, tr("Shared recipes"))
                self.collection_picker = None
                self.scroll = 0
                self.config.status = tr("Added to {title}: {name}", title=title, name=name)
        except (TypeError, KeyError, OSError, ValueError) as error:
            draft.error = str(error)
            return
        self.name_editor = None

    def name_event(self, context, event):
        if event.type == "ESC":
            self.name_editor = None
        elif event.type in {"RET", "NUMPAD_ENTER"}:
            self.save_name_draft()
        elif event.type == "LEFTMOUSE":
            action, key = self.action_at(self.mouse) or (None, None)
            if action == "name_cancel":
                self.name_editor = None
            elif action == "name_save":
                self.save_name_draft()
            elif action == "meta_field":
                self.focus_field(self.name_editor, key, event)
        else:
            self.name_editor.fields["name"].key(event, context.window_manager)

    def draw_tag_chips(self, draft, x, y, width, height):
        p = self.painter
        p.surface(x, y, width, height, 6, BG)
        if not draft.tags:
            p.text(x + 8, y + height - 18, tr("No tags yet"), MUTED, size=11)
            return
        rows = [[]]
        offset = 0
        for tag in draft.tags:
            chip_w = min(width - 24, p.text_width(tag, 11) + (20 if tag in draft.locked else 35))
            if rows[-1] and offset + chip_w > width - 20:
                rows.append([])
                offset = 0
            rows[-1].append((offset, chip_w, tag))
            offset += chip_w + 5
        visible = max(1, (height - 8) // 26)
        draft.scroll_limit = max(0, len(rows) - visible)
        draft.scroll = min(draft.scroll, draft.scroll_limit)
        for index, row in enumerate(rows[draft.scroll:draft.scroll + visible]):
            chip_y = y + height - 24 - index * 26
            for offset, chip_w, tag in row:
                chip_x = x + 6 + offset
                removable = tag not in draft.locked
                hovered = removable and self.hit(chip_x, chip_y, chip_w, 20, ("meta_remove", tag))
                p.surface(chip_x, chip_y, chip_w, 20, 6, HOVER if hovered else appearance.theme.dark)
                p.text(chip_x + 7, chip_y + 5, tag, appearance.theme.label, size=11, width=chip_w - (25 if removable else 14))
                if removable:
                    p.icon("close", chip_x + chip_w - 10, chip_y + 10, MUTED)
        if draft.scroll_limit:
            track = max(1, height - 12)
            knob = max(7, track * visible / len(rows))
            pos = (track - knob) * (1 - draft.scroll / draft.scroll_limit)
            p.round_rect(x + width - 7, y + 6 + pos, 3, knob, 2, MUTED)

    def save_metadata_draft(self):
        draft = self.metadata_editor
        try:
            self.config.save_metadata(draft.key, draft.initial, draft.fields_to_save())
        except (TypeError, KeyError, OSError, ValueError) as error:
            draft.error = str(error)
            return
        self.config.status = tr("Tags saved") if draft.tags_only else tr("Material metadata saved")
        self.metadata_editor = None

    def metadata_event(self, context, event, inside, previous_mouse):
        draft = self.metadata_editor
        if event.type == "WINDOW_DEACTIVATE":
            self.set_cursor(False)
            return False
        if event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}:
            self.set_cursor(inside)
            return self.action_at(previous_mouse) != self.action_at(self.mouse)
        if event.value != "PRESS" and not (event.value == "DOUBLE_CLICK" and
                                            (self.action_at(self.mouse) or (None,))[0] in {"meta_field", "recipe_path"}):
            return False
        if self.name_editor:
            if inside or event.type == "ESC":
                self.name_event(context, event)
                return True
            return False
        if self.recipe_editor:
            if inside or event.type == "ESC":
                self.recipe_event(context, event)
                return True
            return False
        if event.type == "ESC":
            self.metadata_editor = None
            return True
        if not inside:
            return False
        kind = event.type
        if kind == "LEFTMOUSE":
            action, value = self.action_at(self.mouse) or (None, None)
            if action == "meta_cancel":
                self.metadata_editor = None
            elif action == "meta_save":
                self.save_metadata_draft()
            elif action == "meta_field":
                self.focus_field(draft, value, event)
            elif action in {"meta_suggest", "meta_add"}:
                draft.add_tags(value)
            elif action == "meta_remove":
                draft.tags.remove(value)
        elif kind in {"WHEELUPMOUSE", "WHEELDOWNMOUSE"}:
            direction = 1 if kind == "WHEELDOWNMOUSE" else -1
            draft.scroll = max(0, min(draft.scroll_limit, draft.scroll + direction))
        elif kind in {"RET", "NUMPAD_ENTER"} and event.ctrl:
            self.save_metadata_draft()
        elif kind in {"RET", "NUMPAD_ENTER"} and draft.focus == "tag":
            draft.add_tags()
        elif kind in {"TAB", "RET", "NUMPAD_ENTER"}:
            order = ["tag"]
            if draft.has_layers:
                order.append("layers")
            offset = -1 if event.shift else 1
            draft.focus = order[(order.index(draft.focus) + offset) % len(order)]
        else:
            draft.fields[draft.focus].key(event, context.window_manager)
        return True

    @property
    def content_bottom(self):
        return 32 + self.builder_height if self.builder_open else 32

    def draft_name(self):
        if self.layer_name:
            return self.layer_name
        names = [self.config.entries[source]["groups"][group]["name"]
                 for source, group in self.layer_refs if source in self.config.entries
                 and group in self.config.entries[source]["groups"]]
        return ("4L — " + " + ".join(names))[:95]

    def draft_record(self):
        return layers.compose(self.config.entries, self.layer_refs, layers.DRAFT_ID, self.draft_name(), kind=self.layer_kind)

    def remove_layer(self, index):
        self.layer_refs.pop(index)
        if not self.layer_refs:
            self.layer_kind = "4L-mat"
            self.layer_name = ""

    def builder_entry(self, index):
        source, group = self.layer_refs[index]
        entry = self.config.entries.get(source)
        if not entry or group not in entry["groups"]:
            return tr("Missing layer"), None
        diffuse = entry["groups"][group]["maps"].get("Diffuse", ())
        if not diffuse:
            return tr("Missing layer"), None
        texture = diffuse[0]
        preview = self.config.map_previews.get(texture, {}).get("path")
        label = entry["groups"][group]["name"] if entry["kind"] in layers.LAYERED_KINDS else (
            self.config.metadata.get(source, {}).get("name") or entry["name"])
        return label, preview if entry["kind"] in layers.LAYERED_KINDS and preview else self.config.cover(entry)

    def add_to_builder(self, key, slot=None, *, replace=False):
        entry = self.config.entries[key]
        refs = layers.references(entry, self.config.metadata.get(key, {}))
        if not refs or entry.get("recipe") and entry.get("blocking") or entry.get("review_only"):
            raise ValueError(tr("Resolve the unconfirmed texture maps in Edit recipe before applying."))
        if replace and slot is not None and slot < len(self.layer_refs) and len(refs) == 1:
            self.layer_refs[slot] = refs[0]
        elif entry["kind"] in layers.LAYERED_KINDS:
            if slot is not None and self.layer_refs:
                raise ValueError(tr("Use Load layers into 4L palette to replace the current mix."))
            self.layer_refs = refs
            self.layer_kind = entry["kind"]
            self.layer_name = self.config.metadata.get(key, {}).get("name") or entry["name"]
            for source, group in refs:
                component = self.config.entries.get(source)
                if component and component["kind"] in layers.LAYERED_KINDS and group in component["groups"]:
                    if diffuse := component["groups"][group]["maps"].get("Diffuse"):
                        self.config.preview(diffuse[0])
        elif len(self.layer_refs) < layers.LIMIT:
            self.layer_refs.insert(len(self.layer_refs) if slot is None else slot, refs[0])
        else:
            raise ValueError(tr("All four slots are filled. Remove a layer first."))
        self.builder_open = True
        self.config.status = tr("Loaded {name}", name=entry["name"]) if entry["kind"] in layers.LAYERED_KINDS else tr("Added {name}", name=entry["name"])

    def draw_card_menu(self, width, height):
        key, (pointer_x, pointer_y) = self.card_menu
        entry = self.config.entries.get(key)
        if not entry:
            return
        menu_w, menu_h = min(257, width - 24), 257
        x = min(max(12, pointer_x - 10), width - menu_w - 12)
        y = min(max(37, pointer_y - menu_h + 9), height - menu_h - 16)
        p = self.painter
        p.round_rect(x + 3, y - 4, menu_w + 1, menu_h + 1, 12, MATTE)
        p.surface(x, y, menu_w, menu_h, 10, PANEL, mix_color(LINE, appearance.theme.accent, 0.22))
        header = y + menu_h - 38
        title = self.config.metadata.get(key, {}).get("name") or entry["name"]
        self.button(x + 8, header, menu_w - 16, title, ("popup_details", key), height=29, icon="chevron")
        p.rect(x + 9, header - 5, menu_w - 18, 1, LINE)
        rows = [
            (tr("Apply to selected"), "apply"),
            (tr("Add to collection"), "collections"),
            (tr("Open first layer on SVN") if entry.get("layer_refs") else tr("Open on SVN"), "folder"),
            (tr("Add tag"), "add_tag"),
            (tr("Load layers into 4L palette") if entry["kind"] in layers.LAYERED_KINDS else tr("Add to 4L palette"), "builder_add"),
            (tr("Remove from Ignore List") if key in self.config.ignored else tr("To Ignore List"), "ignore"),
        ]
        for index, (label, action) in enumerate(rows, 1):
            self.button(x + 8, header - 7 - 33 * index, menu_w - 16, label, ("popup_" + action, key),
                        height=29, primary=action == "apply")

    def collection_labels(self, include_ignore=True):
        return [(key, tr(name) if key in {state.FAVORITES, state.IGNORE_LIST, state.REVIEW_LIST} else name)
                for key, name in self.config.collection_options(include_ignore)]

    def draw_collection_picker(self, width, height):
        key, (pointer_x, pointer_y) = self.collection_picker
        palette = key == layers.DRAFT_ID
        entry = self.config.entries.get(key)
        if (not palette and not entry) or height < 120:
            return
        choices = self.collection_labels(include_ignore=False)
        if palette:
            choices = [(state.SHARED_RECIPE, tr("Save shared recipe")), *choices]
        visible = min(len(choices), max(1, (height - 128) // 33), 10)
        self.collection_scroll = min(self.collection_scroll, len(choices) - visible)
        menu_w, menu_h = min(296, width - 24), 79 + 33 * visible
        x = min(max(12, pointer_x - 10), width - menu_w - 12)
        y = min(max(37, pointer_y - menu_h + 9), height - menu_h - 16)
        p = self.painter
        p.surface(x, y, menu_w, menu_h, 10, PANEL, mix_color(LINE, appearance.theme.accent, 0.25))
        title = self.draft_name() if palette else self.config.metadata.get(key, {}).get("name") or entry["name"]
        p.text(x + 12, y + menu_h - 23, tr("Add to collection"), TEXT, size=15, width=menu_w - 24)
        p.text(x + 12, y + menu_h - 42, title, MUTED, size=11, width=menu_w - 24)
        for index, (collection, label) in enumerate(choices[self.collection_scroll:self.collection_scroll + visible]):
            selected = key in self.config.collection_members(collection)
            label = tr("Remove from {title}", title=label) if selected else label
            self.button(x + 8, y + menu_h - 80 - 33 * index, menu_w - 16, label,
                        ("collection_member", collection), active=selected, height=28)
        self.button(x + 8, y + 6, menu_w - 16, tr("+ Collection"), ("collection_create", None), height=26)

    def draw_builder(self, width):
        p = self.painter
        x, y = 12, 37
        wide = width >= 420
        extra = self.builder_height - BUILDER_HEIGHT
        p.surface(x, y, width - 24, self.builder_height - 9, 10, PANEL, mix_color(LINE, appearance.theme.accent, 0.25))
        p.text(x + 12, y + 105 + extra, tr("4L palette"), size=15, width=110)
        p.text(x + 113, y + 106 + extra, f"{len(self.layer_refs)}/4" + (" · DL" if self.layer_kind == layers.LAYER_DECAL else ""), appearance.theme.label, size=11)
        name_x = x + 142
        if self.layer_refs and width - name_x - 54 >= 53:
            self.button(name_x, y + 94 + extra, width - name_x - 54, self.layer_name or tr("Name 4L"),
                        ("builder_name", None), height=26)
        self.button(width - 48, y + 94 + extra, 27, "", ("builder_close", None), height=26, icon="close")
        action_width = 143 if wide else max(60, (width - 50) // 2)
        start = x + 9
        slots_space = width - 2 * start - (action_width + 31 if wide else 18)
        slot_width = max(27, slots_space // 4)
        slot_y, slot_height = y + 10 + extra, 77
        for index in range(layers.LIMIT):
            slot_x = start + index * (slot_width + 6)
            hover = self.hit(slot_x, slot_y, slot_width, slot_height, ("layer_slot", index))
            active = index < len(self.layer_refs)
            fill = CARD if active else BG
            border = appearance.theme.accent if hover and (self.drag or self.layer_drag is not None) else LINE
            p.surface(slot_x, slot_y, slot_width, slot_height, 7, fill, border)
            if active and index != self.layer_drag:
                name, preview = self.builder_entry(index)
                p.image(preview, slot_x + 6, slot_y + 19, slot_width - 12, slot_height - 25)
                p.text(slot_x + 6, slot_y + 7, name, size=10, width=slot_width - 12)
            p.round_rect(slot_x + 4, slot_y + slot_height - 21, 15, 16, 4, appearance.theme.dark)
            p.text(slot_x + 8, slot_y + slot_height - 17, str(index + 1), appearance.theme.label, size=10)
            if active:
                self.button(slot_x + slot_width - 24, slot_y + slot_height - 23, 20, "",
                            ("layer_remove", index), height=19, icon="close")
        right = width - x - 9 - action_width
        self.button(right if wide else start, y + 52 if wide else y + 8, action_width,
                    tr("Apply to selected") if wide or width >= 330 else tr("Apply"),
                    ("builder_apply", None), height=34, primary=bool(self.layer_refs))
        self.button(right, y + 11 if wide else y + 8, action_width,
                    tr("Add to collection") if wide or width >= 330 else tr("Collection"),
                    ("builder_save", None), height=34)

    def paint_layer_drag(self):
        name, preview = self.builder_entry(self.layer_drag)
        x, y = self.mouse
        p = self.painter
        p.surface(x - 38, y - 42, 76, 79, 8, CARD, appearance.theme.accent)
        p.image(preview, x - 29, y - 25, 58, 56)
        p.text(x - 31, y - 35, name, size=10, width=62)

    def layer_slot_at(self, x, y):
        return next((action[1] for lx, ly, lw, lh, action in self.hits
                     if action[0] == "layer_slot" and lx <= x < lx + lw and ly <= y < ly + lh), None)

    def layer_drag_bounds(self):
        scale = self.painter.scale
        return self.pointer[0] - 38 * scale, self.pointer[1] - 42 * scale, 76 * scale, 79 * scale

    def paint_hover_preview(self, width, height):
        margin, padding, gap = 12, 8, 18
        edge = min(320, width - 2 * (margin + padding), height - 2 * margin - 40)
        if edge < 64:
            return
        box_width, box_height = edge + 2 * padding, edge + 40
        mx, my = self.mouse
        action = ("card", self.hover_preview)
        cx, cy, card_width, card_height, _ = next(hit for hit in self.hits if hit[-1] == action)
        x, y = cx + card_width + gap, my - box_height // 2
        if x + box_width > width - margin:
            x = cx - gap - box_width
        if x < margin:
            x = mx - box_width // 2
            above = cy + card_height + gap
            y = above if above + box_height <= height - margin else cy - gap - box_height
        x = min(width - margin - box_width, max(margin, x))
        y = min(height - margin - box_height, max(margin, y))
        entry = self.config.entries[self.hover_preview]
        name = self.config.metadata.get(self.hover_preview, {}).get("name") or entry["name"]
        p = self.painter
        level = ease_out(monotonic() - self.popup_started, POPUP_TIME)
        inset = round((1 - level) * 8)
        lift = round((1 - level) * 7)
        x, y = x + inset, max(margin, y + inset - lift)
        box_width, box_height = box_width - 2 * inset, box_height - 2 * inset
        edge -= 2 * inset
        p.round_rect(x + 3, y - 5, box_width + 3, box_height + 3, 14, MATTE)
        p.surface(x, y, box_width, box_height, 12, CARD, mix_color(LINE, appearance.theme.accent, 0.30))
        p.round_rect(x + padding, y + 32, edge, edge, 6, MATTE)
        p.image(self.config.cover(entry), x + padding + 2, y + 34, edge - 4, edge - 4)
        p.text(x + padding + 2, y + 12, name, size=14, width=edge - 4)

    def draw_gallery(self, width, height):
        p = self.painter
        y = height - 109
        self.text_field(self.search_field, 16, y, max(60, width - 32), ("search", None), self.typing,
                        tr("Search names or tags"), height=36, icon="search")
        y -= 42
        collection_width = min(148, max(98, width // 3))
        filter_width = max(38, (width - collection_width - 46) // 2)
        category_name = tr("Buildings") if self.category == DEFAULT_CATEGORY else self.category
        self.button(16, y, filter_width, category_name or tr("All folders"), ("menu", "category"),
                    bool(self.category), icon="chevron")
        self.button(23 + filter_width, y, filter_width, self.tag or tr("All tags"), ("menu", "tag"),
                    bool(self.tag), icon="chevron")
        collections = dict(self.collection_labels())
        if self.collection and self.collection not in collections:
            self.collection = ""
        collection_name = collections.get(self.collection, tr("All collections"))
        self.button(30 + filter_width * 2, y, collection_width, collection_name,
                    ("menu", "collection"), bool(self.collection), icon="chevron")
        result_key = (self.search, self.category, self.tag, self.collection, self.config.stamps)
        if result_key != self.results_key:
            self.results_key = result_key
            self.results = list(self.config.matches(self.search, self.category, self.tag, self.collection))
        results = self.results
        columns = max(1, (width - 22) // round(142 * self.zoom))
        step_x = (width - 32) // columns
        edge = max(30, min(step_x - 8, round(236 * self.zoom)))
        grid_top = y - 11
        row_height = self.row_height = edge + 33
        self.gallery_columns = columns
        if self.zoom_anchor is not None:
            self.scroll = (self.zoom_anchor // columns) * row_height
            self.zoom_anchor = None
        viewport_height = max(0, grid_top - self.content_bottom)
        rows = math.ceil(len(results) / columns)
        visible_rows = viewport_height // row_height
        self.limit = max(0, rows - max(1, visible_rows)) * row_height
        self.scroll = min(self.scroll, self.limit)
        now = monotonic()
        start_row = self.scroll // row_height
        end_row = start_row + visible_rows
        for index in range(start_row * columns, min(len(results), end_row * columns)):
            row, column = divmod(index, columns)
            entry = results[index]
            key = entry["id"]
            x = 16 + column * step_x
            card_y = grid_top - (row + 1) * row_height + self.scroll + 5
            top = card_y + row_height - 7
            if top > grid_top or card_y < self.content_bottom:
                continue
            card_height = row_height - 7
            hovered = self.hit(x, card_y, edge, card_height, ("card", key))
            if self.drag and self.drag.key == key:
                p.surface(x, card_y, edge, card_height, 10, PANEL, mix_color(LINE, appearance.theme.accent, 0.25))
            else:
                self.paint_card(entry, x, card_y, edge, card_height, self.card_level(key, now))
            if hovered and not self.drag:
                favorite = key in self.config.favorites
                self.button(x + edge - 73, top - 28, 32, "", ("favorite", key), active=favorite,
                            height=24, icon="heart_filled" if favorite else "heart")
                self.folder_button(x + edge - 36, top - 28, 24, key)
        if not results and self.config.entries:
            p.text(16, grid_top - 23, tr("No matching materials"), MUTED)
        elif viewport_height < row_height and results:
            p.text(16, grid_top - 23, tr("Enlarge this area to display cards"), MUTED)
        if self.limit and viewport_height > 0:
            height_fraction = viewport_height / (viewport_height + self.limit)
            track = max(0, viewport_height - 8)
            thumb = min(track, max(23, round(track * height_fraction)))
            p.round_rect(width - 8, self.content_bottom + 1, 3, track, 2, PANEL)
            p.round_rect(width - 8, self.content_bottom + 1 + round((track - thumb) * (1 - self.scroll / self.limit)),
                         3, thumb, 2, mix_color(LINE, appearance.theme.accent, 0.35))
        if self.menu:
            if self.menu == "collection":
                choices = [("", tr("All collections")), ("@create", tr("+ Collection")), *self.collection_labels()]
            else:
                values = (sorted({entry["category"] for entry in self.config.entries.values()})
                          if self.menu == "category" else self.config.tag_vocabulary)
                choices = [("", tr("All folders") if self.menu == "category" else tr("All tags"))] + [(value, tr("Buildings") if self.menu == "category" and value == DEFAULT_CATEGORY else value)
                                           for value in values]
            available = min(len(choices), max(1, (grid_top - self.content_bottom - 3) // 29))
            self.menu_scroll = min(self.menu_scroll, len(choices) - available)
            menu_width = min(width - 32, 230)
            anchor = {"category": 16, "tag": 23 + filter_width, "collection": 30 + filter_width * 2}
            menu_x = min(anchor[self.menu], width - menu_width - 16)
            p.surface(menu_x, grid_top - available * 29 - 4, menu_width, available * 29 + 4, 8, CARD)
            for index, (choice, label) in enumerate(choices[self.menu_scroll:self.menu_scroll + available]):
                self.button(menu_x + 3, grid_top - 29 * (index + 1), menu_width - 6, label, ("choice", choice), height=26)

    def draw_detail(self, width, height, entry):
        p = self.painter
        key = entry["id"]
        data = self.config.metadata.get(key, {})
        right = width - 16
        toolbar = height - 101
        self.button(16, toolbar, 86 if appearance.language == "RU" else 72, tr("Back"), ("back", None), icon="back")
        apply_width = 94 if appearance.language == "RU" else 68
        self.button(right - apply_width, toolbar, apply_width, tr("Apply"), ("apply", key), primary=True)
        self.button(right - apply_width - 80, toolbar, 73, tr("Edit tags"), ("edit", key))
        self.folder_button(right - apply_width - 120, toolbar, 32, key)
        self.button(right - 126, toolbar - 106, 126, tr("Edit recipe"), ("edit_recipe", key), height=27)
        variants = self.config.variants.get(entry.get("family"), ())
        variants = [item for item in variants if item["id"] not in self.config.ignored or item is entry]
        title = data.get("name") or entry["name"]
        p.text(17, toolbar - 32, title, size=25, width=width - 34)
        p.text(18, toolbar - 54, f'{tr(entry["kind"])}   ·   {tr("Buildings") if entry["category"] == DEFAULT_CATEGORY else entry["category"]}   ·   {entry.get("size") or "—"}',
               appearance.theme.label, size=12, width=width - 36)
        p.text(18, toolbar - 74, tr("Tags") + "  " + (", ".join(data.get("tags", [])) or "—"),
               MUTED, size=11, width=width - 36)
        if entry.get("issues"):
            p.text(18, toolbar - 95, tr(entry["issues"][0]), appearance.theme.label, size=11, width=right - 153)
        else:
            self.draw_author(entry, right - 135, toolbar - 101)

        floor = self.content_bottom + 9
        top = toolbar - 111
        if len(variants) > 1:
            top = self.draw_variant_cards(variants, entry, width, top)
        available = top - floor
        if available < 80:
            return
        tile_h = min(92, max(42, available // 4))
        frame_y = floor + tile_h + 33
        frame_h = top - frame_y
        p.surface(16, frame_y, width - 32, frame_h, 11, MATTE)
        selection = self.map
        cover = self.config.cover(entry)
        preview = self.config.map_previews.get(selection, {})
        thumbnail = self.config.live_maps.get(selection) or self.config.map_thumbnails.get(selection, {})
        bounds = (21, frame_y + 5, width - 42, frame_h - 10)
        if selection == "@live":
            self.draw_live(entry, bounds)
        elif selection is None:
            path = self.config.gallery_covers.get(key) or cover
            if not p.image(path, *bounds):
                p.text(27, frame_y + frame_h / 2, tr("No cover available"), MUTED, width=width - 54)
        else:
            path = preview.get("path") or thumbnail.get("path")
            if (texture := p.image_texture(path)) is not None and frame_h > 15:
                p.image(path, *bounds, zoom=self.map_zoom, offset=self.map_offset)
                self.hit(*bounds, ("texture_zoom", (bounds, texture[1])))
                if self.map_zoom > 1:
                    self.button(27, frame_y + frame_h - 34, 90, tr("Fit"), ("map_fit", None), height=24)
            elif frame_h > 28:
                p.text(27, frame_y + frame_h / 2, preview.get("error") or tr("Loading texture…"),
                       MUTED, width=width - 54)

        groups = entry["groups"].values()
        maps = [(f'{group["name"]} · {tr(channel)}' if entry["kind"] in layers.LAYERED_KINDS else tr(channel), relative)
                for group in groups for channel, paths in group["maps"].items()
                if channel != "Preview" for relative in paths]
        label = {None: tr("Cover"), "@live": tr("Interactive 3D")}.get(selection)
        if label is None:
            channel = next((name for name, path in maps if path == selection), tr("Texture"))
            label = f'{channel}  ·  {Path(selection).name}  ·  {preview.get("size") or thumbnail.get("size") or "—"}'
        p.text(18, frame_y - 19, label, MUTED, size=11, width=width - 36)
        tiles = [("3D", "@live", ("live", key), None), (tr("Cover"), None, ("cover", None), cover)]
        for name, relative in maps:
            thumb = self.config.map_thumbnails.get(relative, {})
            full = self.config.map_previews.get(relative, {})
            tiles.append((name, relative, ("map", relative), thumb.get("path") or full.get("path")))

        strip_width = width - 90
        count = max(1, strip_width // 79)
        self.detail_limit = max(0, len(tiles) - count)
        self.detail_scroll = min(self.detail_scroll, self.detail_limit)
        visible = tiles[self.detail_scroll:self.detail_scroll + count]
        self.config.preview_strip([value for _, value, (action, _), _ in visible if action == "map"])
        if self.detail_scroll:
            self.button(16, floor, 23, "", ("strip_scroll", -1), height=tile_h, icon="previous")
        if self.detail_scroll < self.detail_limit:
            self.button(right - 23, floor, 23, "", ("strip_scroll", 1), height=tile_h, icon="next")
        tile_w = min(128, strip_width / count)
        for index, (name, value, action, thumb) in enumerate(visible):
            tile_x = 45 + tile_w * index
            w = tile_w - 6
            hover = self.hit(tile_x, floor, w, tile_h, action)
            p.surface(tile_x, floor, w, tile_h, 7, HOVER if hover else PANEL,
                      appearance.theme.accent if value == selection else LINE)
            if thumb:
                p.image(thumb, tile_x + 4, floor + 20, w - 8, tile_h - 24)
            elif value == "@live":
                p.text(tile_x + w / 2 - 9, floor + tile_h / 2 + 2, "↻", appearance.theme.accent, size=21)
            p.text(tile_x + 6, floor + 6, name, appearance.theme.label if value == selection else TEXT, size=11, width=w - 12)

    def draw_variant_cards(self, variants, entry, width, top):
        tile_height = 70
        tile_width = 90
        visible = max(1, (width - 96) // tile_width)
        limit = max(0, len(variants) - visible)
        if entry["family"] != self.variant_family:
            selected = next(index for index, item in enumerate(variants) if item["id"] == entry["id"])
            self.variant_family = entry["family"]
            self.variant_scroll = selected
        self.variant_scroll = min(self.variant_scroll, limit)
        y = top - tile_height - 21
        self.painter.text(17, top - 12, tr("Variants"), MUTED, size=11)
        if self.variant_scroll:
            self.button(16, y, 23, "", ("variant_scroll", -1), height=tile_height, icon="previous")
        if self.variant_scroll < limit:
            self.button(width - 39, y, 23, "", ("variant_scroll", 1), height=tile_height, icon="next")
        for index, item in enumerate(variants[self.variant_scroll:self.variant_scroll + visible], self.variant_scroll):
            x = 45 + tile_width * (index - self.variant_scroll)
            key = item["id"]
            selected = key == entry["id"]
            hover = self.hit(x, y, tile_width - 6, tile_height, ("details", key))
            self.painter.surface(x, y, tile_width - 6, tile_height, 7, HOVER if hover else CARD,
                                 appearance.theme.accent if selected else LINE)
            if item["kind"] == "Decal":
                self.config.gallery_cover(item, sphere=True)
                preview = self.config.variant_spheres.get(key)
            else:
                preview = self.config.cover(item)
            self.painter.image(preview, x + 5, y + 18, tile_width - 16, tile_height - 21)
            self.painter.text(x + 6, y + 5, tr("Variant {number}", number=index + 1),
                              appearance.theme.label if selected else TEXT, size=10, width=tile_width - 18)
        return y - 8

    def draw_author(self, entry, right, y):
        key = entry["id"]
        author = self.config.authors.get(key)
        if entry.get("layer_refs"):
            label = tr("Shared 4L preset") if key in self.config.shared_presets else tr("Local 4L preset")
        elif author:
            label = f'{tr("First SVN upload")}  {author["author"] or tr("Unknown")} · r{author["revision"]}'
        elif self.config.author_errors.get(key):
            label = tr("First SVN upload · author unavailable")
        else:
            label = tr("First SVN upload · use Read in settings")
        self.painter.text(18, y + 6, label, MUTED, size=11, width=right - 18)

    def live_group(self, entry):
        keys = list(entry["groups"])
        if entry["kind"] in layers.LAYERED_KINDS:
            try:
                keys = layers.layer_keys(entry, self.config.metadata.get(entry["id"], {}))
            except ValueError:
                keys = layers.layer_keys(entry, {})
        return entry["groups"][keys[self.live_layer % len(keys)]], len(keys)

    def load_live(self, entry):
        group, _ = self.live_group(entry)
        selected = [group["maps"][channel][0] for channel in CHANNELS if group["maps"].get(channel)
                    and (channel != "Alpha" or catalog.uses_opacity_map(group))]
        images = []
        for path in selected:
            if Path(path).suffix.casefold() == ".exr":
                self.config.preview(path)
            else:
                images.append(path)
        self.config.preview_strip(images, live=True)

    def reset_map_view(self):
        self.map_zoom = 1.0
        self.map_offset = (0.0, 0.0)
        self.map_drag = None

    def set_map_offset(self, bounds, size, offset):
        frame = bounds[2:]
        fit = min(length / pixels for length, pixels in zip(frame, size))
        limits = (max(0.0, (pixels * fit * self.map_zoom - length) / 2)
                  for pixels, length in zip(size, frame))
        self.map_offset = tuple(max(-limit, min(limit, value)) for value, limit in zip(offset, limits))

    def zoom_map(self, bounds, size, direction):
        x, y, width, height = bounds
        old = self.map_zoom
        factor = 1.18
        self.map_zoom = max(1.0, min(12.0, old * (factor if direction < 0 else 1 / factor)))
        scale = self.map_zoom / old
        if self.map_zoom == 1:
            self.reset_map_view()
            return
        pointer = (self.mouse[0] - x - width / 2, self.mouse[1] - y - height / 2)
        self.set_map_offset(bounds, size, ((offset - anchor) * scale + anchor
                                          for offset, anchor in zip(self.map_offset, pointer)))

    def reset_live(self):
        self.live_angles = (0.0, 0.0)
        self.live_zoom = 1.0
        self.live_drag = None

    def draw_live(self, entry, bounds):
        x, y, width, height = bounds
        if min(width, height) < 20:
            return
        group, count = self.live_group(entry)
        textures = {}
        failed = ""
        for channel in CHANNELS:
            if channel == "Alpha" and not catalog.uses_opacity_map(group):
                continue
            if paths := group["maps"].get(channel):
                relative = paths[0]
                preview = self.config.map_previews.get(relative, {})
                small = self.config.live_maps.get(relative) or self.config.map_thumbnails.get(relative, {})
                if texture := self.painter.image_texture(preview.get("path") or small.get("path")):
                    textures[channel] = texture
                if channel == "Diffuse":
                    failed = preview.get("error", "")
        if not self.live_error:
            try:
                self.live.draw((x + width / 2, y + height / 2), (width / 2, height / 2), textures,
                               self.live_angles, self.live_zoom, self.live_plane,
                               entry["kind"] in {"Decal", layers.LAYER_DECAL} or catalog.has_alpha(group))
            except (RuntimeError, ValueError) as error:
                self.live_error = str(error)
        self.hit(x, y, width, height, ("orbit", None))
        if height > 44:
            self.button(x + 5, y + height - 30, 65, tr("Plane") if self.live_plane else tr("Sphere"),
                        ("live_shape", None), height=25)
            self.button(x + 76, y + height - 30, 55, tr("Reset"), ("live_reset", None), height=25)
            if count > 1:
                self.button(x + 137, y + height - 30, 91, tr("Layer {index}/{count}", index=self.live_layer + 1, count=count),
                            ("live_layer", None), height=25)
            message = self.live_error or failed or (tr("Loading texture maps…") if not textures else
                                                    tr("Drag to orbit  ·  Scroll to zoom"))
            self.painter.text(x + 6, y + 7, message, MUTED, size=11, width=width - 12)

    def apply(self, context, key, obj):
        if obj is None:
            self.config.status = tr("Choose a mesh in Object Mode.")
            return
        result = bpy.ops.rtc.apply_catalog_material("EXEC_DEFAULT", True, key=key,
                                                    target=obj.name, browser_id=str(self.area_id))
        if "FINISHED" in result:
            self.config.status = tr("Applied to {name}", name=obj.name)

    def target_window(self):
        return next((window for window in self.manager.windows if window.as_pointer() == self.owner_id), self.window)

    def request_undo(self, redo):
        def run():
            if BROWSERS.get(self.area_id) is not self:
                return None
            window = self.target_window()
            area = next((area for area in window.screen.areas if area.type == "VIEW_3D"), None)
            if area is None and window == self.window:
                area = self.area()
            with bpy.context.temp_override(window=window, area=area, region=region_for(area) if area else None):
                operation = bpy.ops.ed.redo if redo else bpy.ops.ed.undo
                if operation.poll():
                    operation()
            return None

        # Undo changes Blender data and may cancel modal handlers. Run it after this event returns.
        bpy.app.timers.register(run, first_interval=0.0)

    def apply_selected(self, context, key):
        target = self.target_window()
        with context.temp_override(window=target):
            layer = context.view_layer
            obj = layer.objects.active
            self.apply(context, key, obj if obj and obj.select_get(view_layer=layer) else None)

    def owner_drop_location(self, pointer):
        target = self.target_window()
        return target, pointer[0] + self.window.x - target.x, pointer[1] + self.window.y - target.y

    def mesh_at_drop(self, context, location):
        if location is None:
            return None
        window, x, y = location
        with context.temp_override(window=window):
            return drop_mesh(context, x, y, self.area_id)

    def apply_drop(self, context, key, x, y):
        self.apply_at_drop(context, key, self.owner_drop_location((x, y)))

    def apply_at_drop(self, context, key, location):
        obj = self.mesh_at_drop(context, location)
        window = location[0] if location else self.window
        with context.temp_override(window=window):
            self.apply(context, key, obj)

    def finish_card_drag(self, context, area, inside, location):
        key = self.drag.key
        try:
            if key in self.config.entries:
                if not inside:
                    self.apply_at_drop(context, key, location)
                elif self.builder_open and (slot := self.layer_slot_at(*self.mouse)) is not None:
                    self.add_to_builder(key, slot, replace=True)
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            self.config.status = str(error)
        finally:
            self.clear_drag()
            area.tag_redraw()

    def track_native_drag(self, area, now):
        # Blender can stop delivering mouse events when the cursor enters another window.
        api = get_api()
        sample = api.drag_sample(self.window, self.native_drag)
        region = region_for(area)
        if sample is None or region is None or api.key_state(0x1B) & 0x8000:  # VK_ESCAPE
            self.clear_drag()
            area.tag_redraw()
            return
        desktop, pointer, held = sample
        moved = pointer != self.pointer
        self.pointer = pointer
        px, py = pointer[0] - region.x, pointer[1] - region.y
        self.mouse = px / self.painter.scale, py / self.painter.scale
        previous_location = self.native_location
        self.native_location = api.drop_location(self.manager.windows, desktop)
        inside = (self.native_location is not None and self.native_location[0] == self.window
                  and 0 <= px < region.width and 0 <= py < region.height)
        if not held:
            self.finish_card_drag(bpy.context, area, inside, self.native_location)
        elif inside:
            self.drop_probe_pending = False
            self.set_drop_hover(False, now)
            if moved and self.builder_open:
                area.tag_redraw()
        elif moved or self.native_location != previous_location or self.drop_probe_at == 0.0:
            self.drop_probe_pending = True

    def initial_category(self):
        return DEFAULT_CATEGORY if (not self.config.entries or any(
            entry["category"] == DEFAULT_CATEGORY for entry in self.config.entries.values())) else ""

    def click(self, context, action):
        name, value = action
        if self.collection_picker:
            if name == "collection_create":
                self.name_editor = NameEditor(tr("New collection"), tr("Create"))
                return
            key, _ = self.collection_picker
            if name == "collection_member" and key == layers.DRAFT_ID:
                title = dict(self.collection_labels(include_ignore=False)).get(value, tr("Shared recipes"))
                self.name_editor = NameEditor(tr("Add 4L preset to {title}", title=title), tr("Add"), name=self.draft_name(),
                                              collection=value, refs=tuple(self.layer_refs), kind=self.layer_kind)
                self.name_editor.fields["name"].anchor = 0
                return
            self.collection_picker = None
            if name == "collection_member":
                label = dict(self.collection_labels())[value]
                was_member = key in self.config.collection_members(value)
                self.config.toggle_collection_material(value, key)
                self.config.status = tr("Removed from {title}", title=label) if was_member else tr("Added to {title}", title=label)
            return
        if self.card_menu:
            self.card_menu = None
            if not name.startswith("popup_"):
                return
            name = name.removeprefix("popup_")
        self.typing = name == "search"
        if self.menu and name not in ("menu", "choice"):
            self.menu = None
            return
        if name == "menu":
            self.menu = None if self.menu == value else value
            self.menu_scroll = 0
        elif name == "choice":
            menu = self.menu
            self.menu = None
            if menu == "collection" and value == "@create":
                self.name_editor = NameEditor(tr("New collection"), tr("Create"))
                return
            setattr(self, menu, value)
            if menu == "collection" and value:
                self.category = ""
            self.scroll = 0
        elif name == "collections":
            self.collection_picker = (value, self.mouse)
            self.collection_scroll = 0
        elif name == "favorite":
            self.config.toggle_favorite(value)
        elif name == "ignore":
            hidden = value not in self.config.ignored
            self.config.set_ignored(value, hidden)
            self.config.status = tr("Moved to Ignore List") if hidden else tr("Removed from Ignore List")
        elif name == "folder":
            open_svn_folder(self.config.root, self.config.entries[value])
        elif name in {"card", "details"}:
            self.detail, self.map, self.detail_scroll = value, None, 0
            self.reset_map_view()
            self.detail_opened_at = monotonic()
        elif name == "back":
            self.detail, self.map = None, None
        elif name == "cover":
            self.map = None
            self.config.gallery_cover(self.config.entries[self.detail])
        elif name == "map":
            if self.map != value:
                self.reset_map_view()
            self.map = value
            self.config.preview(value)
        elif name == "map_fit":
            self.reset_map_view()
        elif name == "variant_scroll":
            self.variant_scroll = max(0, self.variant_scroll + value)
        elif name == "strip_scroll":
            self.detail_scroll = min(self.detail_limit, max(0, self.detail_scroll + value))
        elif name == "live":
            self.map = "@live"
            self.live_plane = self.config.entries[value]["kind"] == "Decal"
            self.live_layer = 0
            self.reset_live()
            self.load_live(self.config.entries[value])
        elif name == "live_shape":
            self.live_plane = not self.live_plane
            self.reset_live()
        elif name == "live_reset":
            self.reset_live()
        elif name == "live_layer":
            entry = self.config.entries[self.detail]
            self.live_layer = (self.live_layer + 1) % self.live_group(entry)[1]
            self.load_live(entry)
        elif name == "apply":
            self.apply_selected(context, value)
        elif name == "edit_recipe":
            self.recipe_editor = FolderRecipeEditor(self.config, self.config.entries[value])
            self.live_error = ""
            self.clear_hover()
        elif name in {"edit", "add_tag"}:
            self.metadata_editor = MetadataEditor(self.config, value, tags_only=name == "add_tag")
            self.clear_hover()
        elif name == "builder_add":
            self.add_to_builder(value)
        elif name == "builder_close":
            self.builder_open = False
        elif name == "palette_toggle":
            self.builder_open = not self.builder_open
        elif name == "layer_remove":
            self.remove_layer(value)
        elif name == "builder_name":
            self.draft_record()
            self.name_editor = NameEditor(tr("Name 4L material"), tr("Save"), name=self.draft_name(),
                                          rename_palette=True)
            self.name_editor.fields["name"].anchor = 0
        elif name == "builder_apply":
            self.draft_record()
            self.apply_selected(context, layers.DRAFT_ID)
        elif name == "builder_save":
            self.draft_record()
            self.collection_picker = (layers.DRAFT_ID, self.mouse)
            self.collection_scroll = 0

    def modal(self, context, event):
        if self.area_id not in BROWSERS:
            return {"CANCELLED"}
        area = self.area()
        if area is None or area.type != "IMAGE_EDITOR" or not self.visible():
            return {"CANCELLED"}
        if event.type == "TIMER":
            return {"PASS_THROUGH"}
        region = region_for(area)
        if region is None:
            return {"PASS_THROUGH"}
        previous_pointer, previous_mouse = self.pointer, self.mouse
        self.pointer = event.mouse_x, event.mouse_y
        scale = self.painter.scale
        self.mouse = (self.pointer[0] - region.x) / scale, (self.pointer[1] - region.y) / scale
        x, y = self.mouse
        width, height = self.logical_size(region)
        inside = 0 <= x < width and 0 <= y < height
        if self.text_drag is not None:
            if event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}:
                self.place_caret(self.text_drag, extend=True)
                area.tag_redraw()
                return {"RUNNING_MODAL"}
            if event.type == "LEFTMOUSE" and event.value == "RELEASE":
                self.text_drag = None
                return {"RUNNING_MODAL"}
            if event.type == "WINDOW_DEACTIVATE":
                self.text_drag = None
        if self.metadata_editor or self.name_editor or self.recipe_editor:
            if self.metadata_event(context, event, inside, previous_mouse):
                area.tag_redraw()
            return {"RUNNING_MODAL"} if inside else {"PASS_THROUGH"}
        if inside and event.type == "Z" and (event.ctrl or event.oskey) and not self.typing:
            if event.value == "PRESS":
                self.request_undo(event.shift)
            return {"RUNNING_MODAL"}
        if self.map_drag is not None:
            if event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}:
                dx, dy = x - previous_mouse[0], y - previous_mouse[1]
                self.set_map_offset(*self.map_drag, (self.map_offset[0] + dx, self.map_offset[1] + dy))
                area.tag_redraw()
                return {"RUNNING_MODAL"}
            if event.type == "WINDOW_DEACTIVATE":
                self.map_drag = None
            elif event.type == "ESC" or (event.type == "LEFTMOUSE" and event.value == "RELEASE"):
                self.map_drag = None
                return {"RUNNING_MODAL"}
        if self.live_drag:
            if event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}:
                yaw, pitch = self.live_angles
                self.live_angles = ((yaw - (x - previous_mouse[0]) * 0.009) % math.tau,
                                    max(-1.48, min(1.48, pitch + (y - previous_mouse[1]) * 0.009)))
                area.tag_redraw()
                return {"RUNNING_MODAL"}
            if event.type in {"ESC", "WINDOW_DEACTIVATE"} or (event.type == self.live_drag and event.value == "RELEASE"):
                self.live_drag = None
                return {"PASS_THROUGH"} if event.type == "WINDOW_DEACTIVATE" else {"RUNNING_MODAL"}
        if (inside and self.map == "@live" and event.type in {"LEFTMOUSE", "MIDDLEMOUSE"}
                and event.value == "PRESS" and self.action_at(self.mouse) == ("orbit", None)):
            self.live_drag = event.type
            return {"RUNNING_MODAL"}
        if self.drag and self.native_drag and (
                event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE"} or
                (event.type == "LEFTMOUSE" and event.value == "RELEASE")):
            self.pointer, self.mouse = previous_pointer, previous_mouse
            return {"RUNNING_MODAL"}
        if event.type in {"MOUSEMOVE", "INBETWEEN_MOUSEMOVE"}:
            self.set_cursor(3 <= x < width - 3 and 3 <= y < height - 3)
            if self.layer_press:
                index, start = self.layer_press
                if self.layer_drag is None and math.dist(start, self.mouse) > 5:
                    self.layer_drag = index
                    name, preview = self.builder_entry(index)
                    self.start_drag_overlay(self.layer_drag_bounds(), name, preview)
                if self.layer_drag is not None:
                    if self.drag_overlay:
                        self.move_drag_overlay(self.layer_drag_bounds())
                    if not self.drag_overlay or self.action_at(previous_mouse) != self.action_at(self.mouse):
                        area.tag_redraw()
                return {"RUNNING_MODAL"}
            hover_hidden = False
            if self.mouse != previous_mouse:
                hover_hidden = self.clear_hover()
                if inside and self.hovered_card():
                    self.hover_deadline = monotonic() + HOVER_PREVIEW_DELAY
            if self.pressed and not self.drag and math.dist((self.pressed.x, self.pressed.y), self.pointer) > 9 * scale:
                self.drag = self.pressed
                self.drag_frame = 0.0
                self.grab_started = monotonic()
                self.focus_card(None, self.grab_started)
                self.animate(GRAB_TIME, self.grab_started)
                entry = self.config.entries.get(self.drag.key)
                if entry is None:
                    self.clear_drag()
                    area.tag_redraw()
                    return {"RUNNING_MODAL"}
                title = self.config.metadata.get(self.drag.key, {}).get("name") or entry["name"]
                self.start_drag_overlay(self.drag_bounds(), title, self.config.cover(entry))
                area.tag_redraw()
            if self.drag:
                now = monotonic()
                if inside:
                    self.drop_probe_pending = False
                    self.set_drop_hover(False, now)
                elif self.mouse != previous_mouse:
                    self.drop_probe_pending = True
                    self.probe_drop_hover(now)
                    if self.drop_probe_pending:
                        self.animate(self.drop_probe_at - now, now)
                if self.drag_overlay:
                    if now >= self.motion_end:
                        self.move_drag_overlay(self.drag_bounds(now))
                    if self.builder_open and self.action_at(previous_mouse) != self.action_at(self.mouse):
                        area.tag_redraw()
                elif now - self.drag_frame >= 1 / 60:
                    self.redraw_drag(now)
                else:
                    self.drag_pending = True
            else:
                unobstructed = not (self.detail or self.menu or self.card_menu or self.collection_picker)
                target = self.action_at(self.mouse) if inside and unobstructed else None
                self.focus_card(target[1] if target and target[0] in {"card", "favorite", "folder"} else None,
                                monotonic())
                if hover_hidden or self.action_at(previous_mouse) != self.action_at(self.mouse):
                    area.tag_redraw()
            return {"RUNNING_MODAL"} if inside or self.drag else {"PASS_THROUGH"}
        if event.type == "WINDOW_DEACTIVATE":
            self.set_cursor(False)
            self.focus_card(None, monotonic())
            if not (self.drag and self.native_drag) and (self.pressed or self.layer_press):
                self.clear_drag()
                area.tag_redraw()
            if self.clear_hover():
                area.tag_redraw()
            return {"PASS_THROUGH"}
        if event.value == "PRESS":
            if event.type not in {"LEFTMOUSE", "ESC"}:
                self.focus_card(None, monotonic())
            if self.clear_hover():
                area.tag_redraw()
                if event.type == "ESC":
                    return {"RUNNING_MODAL"}
        if event.type == "ESC" and event.value == "PRESS" and (self.pressed or self.layer_press):
            self.clear_drag()
            area.tag_redraw()
            return {"RUNNING_MODAL"}
        if event.type == "LEFTMOUSE" and event.value == "RELEASE" and self.layer_press:
            if self.layer_drag is not None and inside:
                slot = self.layer_slot_at(x, y)
                if slot is not None:
                    self.layer_refs.insert(slot, self.layer_refs.pop(self.layer_drag))
                elif self.content_bottom <= y < height - 154:
                    self.remove_layer(self.layer_drag)
                    self.config.status = tr("Layer removed")
            self.clear_drag()
            area.tag_redraw()
            return {"RUNNING_MODAL"}
        if event.type == "LEFTMOUSE" and event.value == "RELEASE" and self.pressed:
            if self.drag:
                self.finish_card_drag(context, area, inside, self.owner_drop_location(self.pointer))
            else:
                key = self.pressed.key
                if inside and key in self.config.entries:
                    self.click(context, ("card", key))
                self.clear_drag()
                area.tag_redraw()
            return {"RUNNING_MODAL"}
        if not inside:
            return {"PASS_THROUGH"}
        if event.type == "LEFTMOUSE" and event.value == "DOUBLE_CLICK" and self.action_at(self.mouse) == ("search", None):
            self.typing = True
            self.select_text(self.search_field, word=True)
            area.tag_redraw()
            return {"RUNNING_MODAL"}
        if event.value == "PRESS":
            if event.type == "ESC":
                if self.typing:
                    self.typing = False
                elif self.collection_picker:
                    self.collection_picker = None
                elif self.card_menu:
                    self.card_menu = None
                elif self.menu:
                    self.menu = None
                elif self.detail:
                    self.detail = self.map = None
                else:
                    self.dismiss()
                    return {"CANCELLED"}
            elif event.type in {"WHEELUPMOUSE", "WHEELDOWNMOUSE"}:
                self.card_menu = None
                direction = -1 if event.type == "WHEELUPMOUSE" else 1
                if self.collection_picker:
                    self.collection_scroll = max(0, self.collection_scroll + direction * 3)
                elif event.ctrl and not self.detail and not self.menu:
                    self.zoom_anchor = (self.scroll // self.row_height) * self.gallery_columns
                    self.zoom = min(1.9, max(0.6, round(self.zoom * (1.12 if direction < 0 else 1 / 1.12), 3)))
                    self.marker["zoom"] = self.zoom
                elif self.menu:
                    self.menu_scroll = max(0, self.menu_scroll + direction * 3)
                elif self.detail:
                    action, target = self.action_at(self.mouse) or (None, None)
                    if self.map == "@live" and action == "orbit":
                        self.live_zoom = max(0.55, min(2.7, self.live_zoom * (1.12 if direction < 0 else 1 / 1.12)))
                    elif action == "texture_zoom":
                        self.zoom_map(*target, direction)
                    else:
                        self.detail_scroll = max(0, min(self.detail_limit, self.detail_scroll + direction))
                else:
                    self.scroll = max(0, min(self.limit, self.scroll + direction * self.row_height))
            elif event.type == "RIGHTMOUSE" and not (self.pressed or self.layer_press):
                if self.collection_picker:
                    self.collection_picker = None
                elif self.card_menu:
                    self.card_menu = None
                elif not self.detail and not self.menu:
                    action = self.action_at(self.mouse)
                    if action and action[0] in {"card", "favorite", "folder"}:
                        self.typing = False
                        self.card_menu = (action[1], self.mouse)
            elif event.type == "LEFTMOUSE":
                action = self.action_at(self.mouse)
                if action == ("close", None):
                    self.dismiss()
                    return {"FINISHED"}
                try:
                    if action == ("search", None) and not (self.menu or self.card_menu or self.collection_picker):
                        self.select_text(self.search_field, extend=event.shift and self.typing)
                        self.typing = True
                    elif action and action[0] == "card" and not (self.menu or self.card_menu or self.collection_picker):
                        cx, cy, width, height, _ = next(hit for hit in self.hits if hit[-1] == action)
                        self.pressed = Grab(action[1], *self.pointer, (x - cx) * scale, (y - cy) * scale,
                                            width * scale, height * scale)
                        api = get_api()
                        source = api.foreground()
                        if api.belongs_to_blender(source) and api.primary_down():
                            self.native_drag = source
                        self.typing = False
                    elif action and action[0] == "layer_slot" and not (self.card_menu or self.collection_picker):
                        if action[1] < len(self.layer_refs):
                            self.layer_press = (action[1], self.mouse)
                    elif (action and action[0] == "texture_zoom" and self.map_zoom > 1
                          and not (self.menu or self.card_menu or self.collection_picker)):
                        self.map_drag = action[1]
                    elif action:
                        self.click(context, action)
                    else:
                        self.typing = False
                        self.menu = None
                        self.card_menu = None
                        self.collection_picker = None
                except (OSError, ValueError, RuntimeError, KeyError) as error:
                    self.config.status = str(error)
            elif self.typing:
                if event.type in {"RET", "NUMPAD_ENTER"}:
                    self.typing = False
                else:
                    before = self.search
                    self.search_field.key(event, context.window_manager)
                    if self.search != before:
                        self.scroll = 0
            elif event.type == "F" and not (event.ctrl or event.alt or event.shift or event.oskey or event.is_repeat):
                key = self.catalog_card_under_pointer(include_buttons=True)
                if key is not None:
                    try:
                        self.add_to_builder(key, slot=len(self.layer_refs))
                    except (OSError, ValueError, RuntimeError, KeyError) as error:
                        self.config.status = str(error)
                    self.clear_hover()
        area.tag_redraw()
        return {"RUNNING_MODAL"}


class RTC_OT_material_canvas(bpy.types.Operator):
    bl_idname = "rtc.material_canvas"
    bl_label = "Material Core"
    owner_id: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def invoke(self, context, _event):
        area = context.area
        if area is None:
            return {"CANCELLED"}
        browser = BROWSERS.get(area.as_pointer())
        if browser is None:
            if area.type not in {"VIEW_3D", "IMAGE_EDITOR"}:
                return {"CANCELLED"}
            root = library_path(state.preferences(context))
            if root is None or not root.is_dir():
                self.report({"WARNING"}, tr("Choose the texture library folder in Material Core preferences."))
                return {"CANCELLED"}
            browser = Browser(context, int(self.owner_id) if self.owner_id.isdigit() else None)
        if browser.input is not None:
            return {"CANCELLED"}
        self.browser = browser
        browser.input = self
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if self.browser.input is not self:
            return {"CANCELLED"}
        result = self.browser.modal(context, event)
        if "FINISHED" in result or "CANCELLED" in result:
            self.cancel(context)
        return result

    def cancel(self, _context):
        if self.browser.input is self:
            self.browser.input = None
            self.browser.clear_drag()
            self.browser.clear_hover()
