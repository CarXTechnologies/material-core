"""Folder recipe drafts. Editing does not write shared data until Save."""
import os
from pathlib import Path
from uuid import uuid4

import bpy
from bpy.props import IntProperty, StringProperty
from bpy_extras.io_utils import ImportHelper

from . import catalog, layers, recipes
from .appearance import tr
from .metadata_editor import TextField


class Variation:
    def __init__(self, entry, metadata, saved=None):
        if entry["kind"] in layers.LAYERED_KINDS:
            try:
                order = layers.layer_keys(entry, metadata)
            except ValueError:
                order = layers.layer_keys(entry, {})
        else:
            order = list(entry["groups"])
        self.recipe = recipes.from_record(entry, order)
        if saved:
            self.recipe.update(notes=saved.get("notes", []))
            if saved.get("kind") in recipes.VARIANT_CHANNELS:
                self.recipe["kind"] = saved["kind"]
        self.saved = saved
        assigned = saved["layers"] if saved else self.recipe["layers"]
        self.slots = [{channel: item["maps"].get(channel, "") for channel in recipes.CHANNELS}
                      for item in assigned]
        self.slot = 0
        self.kind = self.recipe["kind"]

    @property
    def kind(self):
        return self.recipe["kind"]

    @kind.setter
    def kind(self, value):
        self.recipe["kind"] = value
        self.slot = 0
        if value in layers.LAYERED_KINDS:
            while len(self.slots) < layers.LIMIT:
                self.slots.append({channel: "" for channel in recipes.CHANNELS})

    @property
    def channels(self):
        return recipes.VARIANT_CHANNELS[self.kind]

    @property
    def fields(self):
        return self.slots[self.slot]

    def payload(self):
        slots = self.slots if self.kind in layers.LAYERED_KINDS else self.slots[:1]
        assigned = [{channel: fields[channel].strip() for channel in self.channels
                     if fields[channel].strip()} for fields in slots]
        while len(assigned) > 1 and not assigned[-1]:
            assigned.pop()
        previous = self.saved["layers"] if self.saved else self.recipe["layers"]
        result = {**self.recipe, "layers": [
            {"name": previous[index].get("name", str(index + 1)) if index < len(previous) else str(index + 1),
             "maps": maps} for index, maps in enumerate(assigned)
        ]}
        if self.saved and self.saved.get("unresolved") and assigned == [slot["maps"] for slot in previous]:
            result["unresolved"] = self.saved["unresolved"]
        return result


class FolderRecipeEditor:
    def __init__(self, config, entry):
        self.folder = entry["folder"]
        self.expected = config.exchange.read_folder_recipe(self.folder)
        self.original, _ = config.exchange.read_recipes()
        self.material_recipe = self.original.get(entry["id"])
        self.confirm_delete = False
        self.excluded = set(self.expected.get("excluded", ())) if self.expected else set()
        entries = config.folder_recipe_entries(entry)
        if self.expected:
            available = {item["id"]: item for item in entries}
            entries = []
            for saved in self.expected["variants"]:
                item = available.pop(saved["id"], None)
                entries.append(item if item else catalog.recipe_record(config.root, saved, None))
            entries.extend(item for key, item in available.items() if key not in self.excluded)
        self.variations = []
        self.token = uuid4().hex
        for item in entries:
            saved = self.original.get(item["id"])
            variant = Variation(item, config.metadata.get(item["id"], {}), saved)
            self.variations.append(variant)
        self.active = next((index for index, card in enumerate(self.variations) if card.recipe["id"] == entry["id"]), 0)
        self.initial_scroll = True
        self.scroll = self.scroll_limit = 0
        self.menu = None
        self.error = ""
        self.preview_paths = {}
        self.path_fields = {}
        self.path_focus = None
        self.preview_exr = set()

    @property
    def can_delete(self):
        return self.expected is not None or self.material_recipe is not None

    def add(self):
        source = self.variations[self.active]
        card = object.__new__(Variation)
        card.recipe = {**source.recipe, "id": f"variant::{uuid4().hex}",
                       "name": f"{Path(self.folder).name or source.recipe['name']} · {len(self.variations) + 1}",
                       "aliases": [], "notes": []}
        card.slots = [slot.copy() for slot in source.slots]
        card.slot = 0
        card.saved = None
        self.variations.append(card)
        self.active = len(self.variations) - 1
        self.scroll = float("inf")

    def remove(self, index):
        if len(self.variations) <= 1:
            return
        card = self.variations.pop(index)
        if not card.recipe["id"].startswith("variant::"):
            self.excluded.add(card.recipe["id"])
        self.active = min(self.active - (index < self.active), len(self.variations) - 1)
        self.token = uuid4().hex
        self.path_fields.clear()
        self.path_focus = None
        self.error = ""

    def path_field(self, key):
        index, slot, channel = key
        value = self.variations[index].slots[slot][channel]
        field = self.path_fields.get(key)
        if field is None or field.text != value:
            field = self.path_fields[key] = TextField(value)
        return field

    def browse(self, browser, index, channel):
        card = self.variations[index]
        self.active = index
        root = browser.config.root
        current = self.preview_path(root, card.fields[channel])
        if current:
            start = str(root / current)
        else:
            folder = catalog.source_path(root, self.folder)
            start = str(folder if folder.is_dir() else root) + os.sep
        bpy.ops.rtc.choose_recipe_texture("INVOKE_DEFAULT", filepath=start,
                                           browser_id=str(browser.area_id), draft_token=self.token,
                                           variant=index, slot=card.slot, channel=channel)

    def preview_path(self, root, value):
        value = value.strip()
        if value not in self.preview_paths:
            resolved = None
            if value and Path(value).suffix.casefold() in catalog.IMAGE_TYPES:
                try:
                    path = Path(value)
                    path = path.resolve() if path.is_absolute() else catalog.source_path(root, recipes.relative_path(value))
                    if path.is_file():
                        resolved = path.relative_to(root).as_posix()
                except (OSError, ValueError):
                    pass
            self.preview_paths[value] = resolved
        return self.preview_paths[value]

    def payload(self):
        result = []
        for index, card in enumerate(self.variations, 1):
            recipe = card.payload()
            former = self.original.get(recipe["id"], {}).get("layers", ())
            for slot, layer in enumerate(recipe["layers"]):
                maps = layer["maps"]
                if not maps.get("Diffuse") and not (slot < len(former) and maps == former[slot]["maps"]):
                    raise ValueError(tr("Variant {number} needs a Diffuse map in each used layer.", number=index))
            result.append(recipe)
        result = {"schema": 1, "folder": self.folder, "variants": result}
        if self.excluded:
            result["excluded"] = sorted(self.excluded)
        return result


class RTC_OT_choose_recipe_texture(bpy.types.Operator, ImportHelper):
    bl_idname = "rtc.choose_recipe_texture"
    bl_label = "Choose Texture"
    filter_glob: StringProperty(default=";".join(f"*{suffix}" for suffix in sorted(catalog.IMAGE_TYPES)),
                                options={"HIDDEN", "SKIP_SAVE"})
    browser_id: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    draft_token: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    variant: IntProperty(min=0, options={"HIDDEN", "SKIP_SAVE"})
    slot: IntProperty(min=0, options={"HIDDEN", "SKIP_SAVE"})
    channel: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    def execute(self, _context):
        from .canvas import BROWSERS

        browser = BROWSERS.get(int(self.browser_id)) if self.browser_id.isdecimal() else None
        draft = browser.recipe_editor if browser else None
        if draft is None or draft.token != self.draft_token or self.variant >= len(draft.variations):
            return {"CANCELLED"}
        card = draft.variations[self.variant]
        if self.channel not in card.channels or self.slot >= len(card.slots):
            return {"CANCELLED"}
        try:
            chosen = Path(self.filepath).resolve()
            if not chosen.is_relative_to(browser.config.root):
                raise ValueError("Choose a texture inside the SVN texture library.")
            relative = browser.config.validate_recipe_map(self.channel, str(chosen))
        except (OSError, ValueError) as error:
            draft.error = tr(str(error))
            self.report({"WARNING"}, draft.error)
            result = {"CANCELLED"}
        else:
            card.slots[self.slot][self.channel] = relative
            draft.preview_paths.pop(relative, None)
            draft.error = ""
            result = {"FINISHED"}
        if area := browser.area():
            area.tag_redraw()
        return result
