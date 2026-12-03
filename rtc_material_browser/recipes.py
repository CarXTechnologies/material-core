"""Portable Material Core recipes and import of ordered RenderCore texture slots."""
import hashlib
from pathlib import Path, PurePosixPath
import re


if __package__:
    from .layers import LAYER_DECAL, LAYERED_KINDS, LIMIT
else:
    from layers import LAYER_DECAL, LAYERED_KINDS, LIMIT

CHANNELS = ("Diffuse", "Normal", "Roughness", "Alpha", "Metalic", "Emission", "aoMap")
KINDS = {"Auto", "Standart", "Decal"} | LAYERED_KINDS
EXPORT_SLOTS = {
    "u_sTexture": "Diffuse",
    "u_sNormalMap": "Normal",
    "u_sRoughnessMap": "Roughness",
    "u_sOpacityMap": "Alpha",
    "u_sAlphaMap": "Alpha",
}
HASHED_EXPORT = re.compile(r"0x[0-9a-f]+_", re.I)


def relative_path(value):
    if not isinstance(value, str):
        raise ValueError("Expected a texture path relative to the library.")
    path = PurePosixPath(value.replace("\\", "/"))
    if not value or path.is_absolute() or ".." in path.parts or any(":" in part for part in path.parts) or not path.name:
        raise ValueError("Expected a texture path relative to the library.")
    return path.as_posix()


def validate(recipe):
    identifier, name, kind, layers = (recipe.get(field) for field in ("id", "name", "kind", "layers"))
    if not all(isinstance(value, str) and value.strip() for value in (identifier, name)) or kind not in KINDS:
        raise ValueError("Invalid material recipe.")
    if not isinstance(layers, list) or not 1 <= len(layers) <= (LIMIT if kind in LAYERED_KINDS else 1):
        raise ValueError("A recipe needs one to four layer slots.")
    for layer in layers:
        if not isinstance(layer, dict) or not isinstance(layer.get("maps"), dict):
            raise ValueError("Invalid texture maps in recipe.")
        for channel, path in layer["maps"].items():
            if channel not in CHANNELS:
                raise ValueError("Unsupported texture channel in recipe.")
            relative_path(path)
    aliases = recipe.get("aliases", [])
    notes = recipe.get("notes", [])
    unresolved = recipe.get("unresolved", [])
    for values in (aliases, notes, unresolved):
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            raise ValueError("Invalid recipe list.")
    return recipe


def filename(identifier):
    return hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:24] + ".json"


VARIANT_CHANNELS = {
    "Standart": ("Diffuse", "Normal", "Roughness"),
    "Decal": ("Diffuse", "Normal", "Roughness", "Alpha"),
    "4L-mat": ("Diffuse", "Normal", "Roughness", "Alpha", "aoMap"),
    LAYER_DECAL: ("Diffuse", "Normal", "Roughness", "Alpha", "aoMap"),
}


def validate_folder(document):
    folder = document["folder"]
    if folder != ".":
        relative_path(folder)
    variants = document["variants"]
    if not isinstance(variants, list) or not variants:
        raise ValueError("A folder recipe needs at least one variation.")
    excluded = document.get("excluded", [])
    if not isinstance(excluded, list) or any(not isinstance(key, str) or not key for key in excluded):
        raise ValueError("Invalid excluded variations.")
    identifiers = set()
    for item in variants:
        if not isinstance(item, dict):
            raise ValueError("Invalid material recipe.")
        validate(item)
        if item.get("folder") != folder or item["id"] in identifiers:
            raise ValueError("Invalid or duplicate folder variation.")
        identifiers.add(item["id"])
    if identifiers.intersection(excluded):
        raise ValueError("A variation cannot be both saved and excluded.")
    return document


def from_record(record, order, *, kind=None):
    return {
        "schema": 1, "id": record["id"], "name": record["name"],
        "kind": kind or record["kind"], "folder": record["folder"],
        "category": record["category"], "aliases": record.get("aliases", []),
        "layers": [{"name": record["groups"][key]["name"],
                    "maps": {channel: paths[0] for channel, paths in record["groups"][key]["maps"].items()
                             if channel in CHANNELS and paths}}
                   for key in order],
    }


def import_export(descriptor, data, locate):
    if not isinstance(data, dict) or not isinstance(data.get("materials"), list):
        raise ValueError("Invalid RenderCore .prefabData file.")
    result = []
    skipped = 0
    for number, material in enumerate(data["materials"], 1):
        if not isinstance(material, dict):
            skipped += 1
            continue
        engine_type = str(material.get("type", "")).casefold()
        if "layers4" in engine_type:
            kind = LAYER_DECAL if "decal" in engine_type else "4L-mat"
        else:
            kind = "Decal" if "decal" in engine_type or "alpha" in engine_type else "Auto"
        slots = [{"name": f"{index + 1:02}", "maps": {}} for index in range(LIMIT if kind in LAYERED_KINDS else 1)]
        missing, notes = [], []
        folder = ""
        for item in material.get("textures", ()):
            match = re.fullmatch(r"(u_s\w+?)([1-3])?", item.get("name", ""))
            source = re.search(r"(?:^|/)textures_library/(.+)$", (item.get("value") or "").replace("\\", "/"), re.I)
            if not match or not source:
                continue
            role = EXPORT_SLOTS.get(match[1])
            index = int(match[2] or 0)
            raw = relative_path(source[1])
            if match[1] == "u_sPackedMap":
                notes.append(f"{match[0]}: {raw}")
            if not role or index >= len(slots):
                continue
            folder = folder or PurePosixPath(raw).parent.as_posix()
            candidates = locate(raw)
            if len(candidates) == 1 and not HASHED_EXPORT.match(PurePosixPath(raw).name):
                slots[index]["maps"][role] = candidates[0]
            else:
                missing.append(f"{match[0]}: {raw}")
        if not folder:
            skipped += 1
            continue
        title = (data.get("meshName") or descriptor.stem) + (f" #{number}" if len(data["materials"]) > 1 else "")
        source_name = descriptor.as_posix().casefold().partition("/content/")[2] or descriptor.name.casefold()
        identity = f"{source_name}::{number}"
        identifier = f"recipe::{filename(identity).removesuffix('.json')}"
        result.append({"schema": 1, "id": identifier, "name": title, "kind": kind,
                       "folder": folder, "category": "Imported recipes", "layers": slots,
                       "unresolved": [*missing, *notes], "notes": notes})
    return result, skipped
