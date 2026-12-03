"""Layer order shared by the material builder and preview worker."""
import re

LIMIT = 4
LAYER_DECAL = "4 Layer Decal"
LAYERED_KINDS = {"4L-mat", LAYER_DECAL}
DRAFT_ID = "@draft-4l"
LAYER_CHANNELS = {"Diffuse", "Normal", "Roughness", "Alpha", "aoMap"}


def layer_keys(record, metadata):
    groups = record["groups"]
    if record.get("recipe"):
        return list(groups)
    supplied = metadata.get("layers")
    if supplied:
        if not (isinstance(supplied, list) and 1 <= len(supplied) <= LIMIT
                and all(isinstance(key, str) and key in groups for key in supplied)
                and len(set(supplied)) == len(supplied)):
            raise ValueError("Choose one to four distinct layers from this material.")
        return supplied
    keys = list(groups)
    priorities = {"base": -4, "black": -4, "red": -3, "green": -2, "blue": -1}
    return sorted(keys, key=lambda key: (
        priorities.get(key, 0), [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", key)]
    ))[:LIMIT]


def references(record, metadata):
    if record.get("layer_refs"):
        return [tuple(pair) for pair in record["layer_refs"]]
    keys = layer_keys(record, metadata) if record["kind"] in LAYERED_KINDS else list(record["groups"])
    return [(record["id"], key) for key in keys[:LIMIT]]


def matching_group(groups, paths):
    if not paths:
        return None
    matches = [key for key, item in groups.items()
               if paths.intersection(path.casefold() for path in item["maps"].get("Diffuse", ()))]
    return matches[0] if len(matches) == 1 else None


def remap_groups(groups, previous):
    return {key: match for key, item in previous.items()
            if (match := matching_group(groups, {path.casefold() for path in item["maps"].get("Diffuse", ())})) is not None}


def resolve_references(entries, aliases, preset):
    hints = preset.get("diffuse", ())
    refs = []
    for index, (source, key) in enumerate(preset["refs"]):
        entry = entries.get(source) or aliases.get(source)
        if entry is None:
            raise ValueError("The source material is missing or ambiguous.")
        groups = entry["groups"]
        hint = hints[index] if index < len(hints) else None
        mapped = entry.get("group_aliases", {}).get(key)
        if isinstance(hint, str):
            match = matching_group(groups, {hint.casefold()})
            if match is not None:
                key = match
            elif len(groups) != 1 and hint.casefold() not in {
                path.casefold() for path in groups.get(key, {}).get("maps", {}).get("Diffuse", ())
            } and (key not in groups or key.isdecimal()):
                raise ValueError("The source layer is missing or ambiguous.")
        if key not in groups:
            if mapped in groups:
                key = mapped
            elif len(groups) == 1:
                key = next(iter(groups))
        refs.append((entry["id"], key))
    return refs


def compose(entries, refs, identifier, name, *, kind="4L-mat"):
    if kind not in LAYERED_KINDS:
        raise ValueError("Unsupported 4L shader type.")
    if not 1 <= len(refs) <= LIMIT:
        raise ValueError("Add one to four materials to the 4L builder.")
    groups = {}
    first = None
    issues = []
    for slot, (source, group) in enumerate(refs, 1):
        entry = entries.get(source)
        if entry is None or group not in entry["groups"]:
            raise ValueError(f"Layer {slot} is missing from the SVN catalog.")
        if first is None:
            first = entry
        component = entry["groups"][group]
        groups[f"{slot:02}"] = component
        if component.get("blocking") or not component["maps"].get("Diffuse") or entry.get("recipe") and entry.get("blocking"):
            issues.append(f"Layer {slot}: {component['name']}")
    return {"id": identifier, "name": name, "category": "Custom 4L", "kind": kind,
            "folder": first["folder"], "anchor": "", "size": first.get("size", ""),
            "layer_refs": [list(pair) for pair in refs], "groups": groups,
            "issues": issues, "blocking": bool(issues)}
