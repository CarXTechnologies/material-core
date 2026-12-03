"""Filesystem index and preview worker. This module never imports bpy."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
from subprocess import TimeoutExpired
import sys
from xml.etree.ElementTree import ParseError

from PIL import Image

if __package__:
    from . import layers, recipes, texture_roles
else:
    import layers
    import recipes
    import texture_roles

IMAGE_TYPES = {".png", ".jpg", ".jpeg", ".tga", ".tif", ".tiff", ".webp", ".bmp", ".exr"}
IGNORED_DIRS = {"proxy", "proxies", ".svn", ".rtc_material_browser"}
FOUR_LAYER = re.compile(r"(?:^|[_ /-])(?:4l|4[_ -]?layers?|layered|four[_ -]?layers?)(?:$|[_ /-])", re.I)
COVER_INDEX = "index-material-core-library.json"
LEGACY_INDEXES = ("index-material-core-alpha.json", "index-material-core.json", "index-covers-v2.json", "index-covers.json", "index.json")
CATALOG_SCHEMA = 9
EMBEDDED_ALPHA_POLICY = 1
FAINT_ALPHA_MINIMUM = 224
FAINT_ALPHA_AREA = 0.01


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_index(cache):
    for name in (COVER_INDEX, *LEGACY_INDEXES):
        value = read_json(cache / name, None)
        if value is not None:
            return value
    return {}


def source_path(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"Path is outside the textures library: {relative}")
    return path


def thumbnail_target(root, cache, relative, edge):
    path = source_path(root, relative)
    stat = path.stat()
    token = f"{path}|{stat.st_size}|{stat.st_mtime_ns}|thumb-{edge}-v1"
    return path, cache / "thumbs" / (hashlib.sha256(token.encode()).hexdigest() + ".png")


def thumbnail(root, cache, relative, edge=1024):
    if __package__:
        from .previews import source_image
    else:
        from previews import source_image
    path, target = thumbnail_target(root, cache, relative, edge)
    if target.is_file():
        with Image.open(target) as cached:
            return target, cached.info.get("source_size", "")
    from PIL.PngImagePlugin import PngInfo
    if path.suffix.casefold() == ".exr":
        raise ValueError(f"{path.name}: OpenEXR needs Blender to decode it.")
    image, size = source_image(path, edge=edge)
    info = PngInfo()
    info.add_text("source_size", size)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(f".{os.getpid()}.tmp")
    try:
        image.save(temporary, format="PNG", pnginfo=info)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target, size


def texture_groups(folder, files):
    images = [name for name in files if Path(name).suffix.casefold() in IMAGE_TYPES
              and not Path(name).stem.casefold().endswith(".proxy")]
    return texture_roles.texture_groups(folder, images, merge_folder_variants=not FOUR_LAYER.search(folder))


def ordered_pack(groups):
    numeric = {key: value for key, value in groups.items() if key.isdigit() or key == "base"}
    if numeric and len(numeric) == len(groups):
        return numeric
    colors = {key: groups[key] for key in ("black", "red", "green", "blue") if key in groups}
    if len(colors) == len(groups):
        return colors
    prefixes = {}
    for key, group in groups.items():
        match = re.fullmatch(r"(.+?)[_ -]+(?:layer[_ -]*)?(base|\d+)", key)
        if match:
            prefixes.setdefault(match[1], {})[key] = group
    pack = next(iter(prefixes.values()), {})
    return pack if len(prefixes) == 1 and len(pack) == len(groups) else {}


def discovered_entries(folder, category, groups, metadata):
    result = []
    usable = {key: group for key, group in groups.items() if group["maps"].get("Diffuse")}
    # Color variants remain addressable by their own IDs and can share a family card.
    primary = {key: group for key, group in usable.items() if not group.get("variant")}
    basis = primary or usable
    if FOUR_LAYER.search(folder) and basis:
        ordered = ordered_pack(basis)
        pack = ordered or basis
        override = metadata.get(folder, {})
        kind = override.get("shader_type") or "4L-mat"
        if kind in {"Standart", "Decal"}:
            selected = next((key for key in (texture_roles.normalize(Path(folder).name), "base", "1") if key in basis),
                            next(iter(basis)))
            result.append(material_record(folder, category, Path(folder).name, {selected: basis[selected]}, folder, kind))
            groups = {key: group for key, group in groups.items() if key != selected}
        else:
            entry = material_record(folder, category, Path(folder).name, pack, folder, "4L-mat")
            if (not ordered or len(pack) > 4) and not override.get("layers"):
                entry["issues"] = ["Confirm the 4L layer order."]
                entry["blocking"] = True
            result.append(entry)
            groups = {key: group for key, group in groups.items() if key not in pack}
    else:
        candidates = {}
        for key, group in basis.items():
            match = re.fullmatch(r"(.+?)[_ -]+(?:layer[_ -]*)?(base|\d+)", key)
            if match and FOUR_LAYER.search(match[1]):
                candidates.setdefault(match[1], {})[key] = group
        for name, pack in candidates.items():
            if 2 <= len(pack) <= 4:
                result.append(material_record(folder, category, name, pack, f"{folder}::4l::{name}", "4L-mat"))
                groups = {key: group for key, group in groups.items() if key not in pack}
        numbers = {key.lstrip("0") for key in basis if key.isdigit()}
        colors = {"black", "red", "green", "blue"}
        if ({"1", "2", "3", "4"} <= numbers or ("base" in basis and len(numbers & {"1", "2", "3"}) >= 2)
                or colors <= set(basis)):
            pack = {key: group for key, group in basis.items() if key.isdigit() or key == "base" or key in colors}
            entry = material_record(folder, category, Path(folder).name, pack, folder, "4L-mat")
            if len(pack) > 4:
                entry["issues"] = ["Confirm the 4L layer order."]
                entry["blocking"] = True
            result.append(entry)
            groups = {key: group for key, group in groups.items() if key not in pack}
    for key, group in groups.items():
        identifier = f"{folder}::{key}"
        paths = group["maps"].get("Diffuse") or group["maps"].get("Unknown", ())
        aliases = {f"{folder}::{Path(path).stem.casefold()}" for path in paths}
        for path in paths:
            if match := re.fullmatch(r"(.+?) *\((\d+)\)", Path(path).stem.casefold()):
                aliases.add(f"{folder}::{match[1]}_{int(match[2])}")
        if group.get("variant"):
            aliases.add(f'{folder}::{group["family"]}({group["variant"]})')
        override = metadata.get(identifier, {})
        custom_pack = override.get("shader_type") == "4L-mat" and bool(basis)
        entry = material_record(folder, category, group["name"], basis if custom_pack else {key: group},
                                identifier, "4L-mat" if custom_pack else "Standart")
        if custom_pack and not override.get("layers"):
            entry.update(blocking=True, issues=["Confirm the 4L layer order."])
        entry["aliases"] = sorted(aliases - {identifier})
        if group.get("family"):
            entry["family"] = f'{folder}::{group["family"]}'
            entry["variant"] = group["variant"]
        if not group["maps"].get("Diffuse"):
            entry["review_only"] = True
        result.append(entry)
    return result


def recipe_record(root, recipe, previous):
    groups, issues = {}, list(recipe.get("unresolved", ()))
    alternatives = list(previous["groups"].values()) if previous else []
    for number, layer in enumerate(recipe["layers"], 1):
        key = f"{number:02}"
        maps = {}
        for channel, path in layer["maps"].items():
            path = recipes.relative_path(path)
            if source_path(root, path).is_file():
                maps[channel] = [path]
            else:
                issues.append(f"{key} · {channel} · {path}")
        if not maps.get("Diffuse") and not any(message.startswith(f"{key} · Diffuse") for message in issues):
            issues.append(f"{key} · No confirmed Diffuse map.")
        group = {"name": layer.get("name") or key, "maps": maps}
        if number <= len(alternatives):
            group["alternates"] = {role: choices for role, choices in
                                   {**alternatives[number - 1]["maps"], **alternatives[number - 1].get("alternates", {})}.items()
                                   if role != "Preview"}
        groups[key] = group
    folder = recipe.get("folder") or next(
        (str(Path(path).parent) for g in groups.values() for paths in g["maps"].values() for path in paths), ".")
    if folder != ".":
        folder = recipes.relative_path(folder)
    kind = recipe["kind"] if recipe["kind"] != "Auto" else "Standart"
    entry = material_record(folder, recipe.get("category") or folder.split("/")[0], recipe["name"], groups, recipe["id"], kind)
    entry.update(recipe_kind=recipe["kind"], recipe=True, aliases=recipe.get("aliases", []),
                 issues=list(dict.fromkeys(issues)), blocking=bool(issues), notes=recipe.get("notes", []))
    if previous:
        entry["group_aliases"] = layers.remap_groups(groups, previous["groups"])
        for field in ("review_only", "family", "variant"):
            if field in previous and (field != "review_only" or not any(g["maps"].get("Diffuse") for g in groups.values())):
                entry[field] = previous[field]
        entry["aliases"] = sorted(set(entry["aliases"]) | set(previous.get("aliases", ())))
    if number := recipe.get("folder_variant"):
        entry.update(folder_variant=number, family=f"folder::{folder.casefold()}",
                     variant="" if number == 1 else str(number))
    return entry


def merge_old_aliases(entries, previous):
    current = {entry["id"]: entry for entry in entries}
    owners = {}
    for entry in entries:
        for group in entry["groups"].values():
            for paths in group["maps"].values():
                for path in paths:
                    owners.setdefault(path.casefold(), {})[entry["id"]] = entry
    for old in previous.values():
        if old["id"] in current or old.get("recipe") or old["kind"] in layers.LAYERED_KINDS:
            continue
        paths = [path for group in old["groups"].values() for path in group["maps"].get("Diffuse", ())]
        if not paths:
            continue
        matches = list(owners.get(paths[0].casefold(), {}).values())
        primary = [entry for entry in matches if not entry.get("variant")]
        target = matches[0] if len(matches) == 1 else primary[0] if len(primary) == 1 else None
        if target is not None:
            target["aliases"] = sorted(set(target.get("aliases", ())) | {old["id"], *old.get("aliases", ())})
    for key, entry in current.items():
        if key in previous and not entry.get("recipe") and not previous[key].get("recipe"):
            entry["name"] = previous[key]["name"]
        if key in previous:
            former = previous[key]
            if not entry.get("recipe"):
                aliases = (layers.remap_groups(entry["groups"], former["groups"]) if former.get("recipe")
                           else former.get("group_aliases", {}))
                entry["group_aliases"] = {alias: group for alias, group in aliases.items() if group in entry["groups"]}
            inherited = {alias for alias in former.get("aliases", ()) if alias not in current}
            entry["aliases"] = sorted(set(entry.get("aliases", ())) | inherited)


def material_record(folder, category, name, groups, material_id, kind):
    anchor = folder if material_id == folder or name.casefold() == Path(folder).name.casefold() else ""
    return {"id": material_id, "folder": folder, "category": category, "name": name,
            "kind": kind, "groups": groups, "anchor": anchor}


def has_embedded_transparency(alpha):
    minimum, _ = alpha.getextrema()
    if minimum == 255:
        return False
    if minimum < FAINT_ALPHA_MINIMUM:
        return True
    # Ignore weak alpha traces on a small part of an otherwise opaque diffuse.
    # A designated opacity map is evaluated separately and keeps its full range.
    pixels = alpha.width * alpha.height
    affected = pixels - alpha.histogram()[255]
    return affected >= pixels * FAINT_ALPHA_AREA


def alpha_info(root, relative, previous):
    path = root / relative
    try:
        stat = path.stat()
        signature = [relative, stat.st_size, stat.st_mtime_ns]
        old = previous.get(relative)
        if old is not None and old["signature"] == signature:
            if old.get("policy") == EMBEDDED_ALPHA_POLICY or not old["transparent"]:
                return {**old, "policy": EMBEDDED_ALPHA_POLICY}
        transparent = False
        with Image.open(path) as image:
            if "A" in image.getbands():
                transparent = has_embedded_transparency(image.getchannel("A"))
            elif "transparency" in image.info:
                transparent = has_embedded_transparency(image.convert("RGBA").getchannel("A"))
        return {"signature": signature, "transparent": transparent, "policy": EMBEDDED_ALPHA_POLICY}
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def annotate_alpha(entries, previous, root):
    old = {info["signature"][0]: info for entry in previous.values() for group in entry["groups"].values()
           if (info := group.get("diffuse_alpha"))}
    groups = {id(group): group for entry in entries for group in entry["groups"].values()}
    sources = {group["maps"]["Diffuse"][0] for group in groups.values() if group["maps"].get("Diffuse") and not uses_opacity_map(group)}
    sources = sorted(path for path in sources if Path(path).suffix.lower() not in {".jpg", ".jpeg"})
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = dict(zip(sources, workers.map(lambda path: alpha_info(root, path, old), sources)))
    for group in groups.values():
        group.pop("diffuse_alpha", None)
        if group["maps"].get("Diffuse") and not uses_opacity_map(group) and (info := results.get(group["maps"]["Diffuse"][0])):
            group["diffuse_alpha"] = info


def annotate_unknown_maps(entries, previous, root):
    old = {hint["signature"][0]: hint for entry in previous.values() for group in entry["groups"].values()
           if (hint := group.get("role_hint"))}
    for entry in entries:
        for group in entry["groups"].values():
            if not group["maps"].get("Unknown"):
                continue
            relative = group["maps"]["Unknown"][0]
            path = source_path(root, relative)
            group.pop("role_hint", None)
            try:
                stat = path.stat()
                signature = [relative, stat.st_size, stat.st_mtime_ns]
                hint = old.get(relative, {})
                if hint.get("signature") != signature:
                    with Image.open(path) as source:
                        sample = source.convert("RGB").resize((24, 24), Image.Resampling.BOX)
                    pixels = list(sample.getdata())
                    similar = sum(45 < red < 210 and 45 < green < 210 and blue > 215 for red, green, blue in pixels)
                    hint = {"signature": signature, "normal": similar >= 0.92 * len(pixels)}
                group["role_hint"] = hint
            except (OSError, ValueError, Image.DecompressionBombError):
                continue


def uses_opacity_map(group):
    return bool(group["maps"].get("Alpha") and group.get("opacity_alpha", {}).get("transparent", True))


def has_alpha(group):
    return uses_opacity_map(group) or bool(group.get("diffuse_alpha", {}).get("transparent"))


def material_kind(entry, metadata):
    if entry["kind"] in layers.LAYERED_KINDS:
        return entry["kind"]
    if entry.get("folder_variant") and entry.get("recipe_kind") == "Standart":
        return "Standart"
    if (entry.get("recipe_kind") == "Decal" or (not entry.get("recipe") and metadata.get("shader_type") == "Decal")
            or any(group["maps"].get("Diffuse") and has_alpha(group) for group in entry["groups"].values())):
        return "Decal"
    return "Standart"


def annotate_opacity_maps(entries, previous, root):
    old = {value["signature"][0]: value for entry in previous.values() for group in entry["groups"].values()
           if (value := group.get("opacity_alpha"))}

    def inspect(relative):
        try:
            path = root / relative
            stat = path.stat()
            signature = [relative, stat.st_size, stat.st_mtime_ns]
            if relative in old and old[relative]["signature"] == signature:
                return old[relative]
            with Image.open(path) as image:
                if image.mode.startswith("I;16"):
                    transparent = image.getextrema()[0] < 65535
                else:
                    transparent = image.convert("L").getextrema()[0] < 255
            return {"signature": signature, "transparent": transparent}
        except (OSError, ValueError, Image.DecompressionBombError):
            return None

    groups = {id(group): group for entry in entries
              for group in entry["groups"].values() if group["maps"].get("Alpha")}
    paths = sorted({group["maps"]["Alpha"][0] for group in groups.values()})
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = dict(zip(paths, workers.map(inspect, paths)))
    for group in groups.values():
        group.pop("opacity_alpha", None)
        if value := results[group["maps"]["Alpha"][0]]:
            group["opacity_alpha"] = value


def recipe_stamp(repository):
    paths = repository.recipe_paths()
    return [[path.name, stat.st_size, stat.st_mtime_ns] for path in paths if (stat := file_stat(path))]


def file_stat(path):
    try:
        return path.stat()
    except FileNotFoundError:
        return None


def svn_watch_paths(root):
    database = next((directory / ".svn/wc.db" for directory in (root, *root.parents)
                     if (directory / ".svn/wc.db").is_file()), None)
    return (database, database.with_name("wc.db-wal"), database.with_name("wc.db-journal")) if database else ()


def source_stamp(paths):
    return [[path.as_posix(), stat.st_size, stat.st_mtime_ns] for path in paths if (stat := file_stat(path))]


def scan(root, cache, shared, progress=None, exchange=None):
    if __package__:
        from . import previews
        from .shared_data import FOLDER_NAME, SharedCatalog, legacy_metadata_directory
    else:
        import previews
        from shared_data import FOLDER_NAME, SharedCatalog, legacy_metadata_directory
    if not root.is_dir():
        raise ValueError(f"Library directory does not exist: {root}")
    index = cache / COVER_INDEX
    data = read_index(cache)
    root_key = os.path.normcase(str(root))
    previous = {entry["id"]: entry for entry in data.get("entries", [])} if data.get("root") == root_key else {}
    exchange = exchange or root / FOLDER_NAME
    repository = SharedCatalog(exchange, legacy_metadata_directory(root, shared))
    metadata = repository.read_tags()["materials"]
    shared_stamp = recipe_stamp(repository)
    svn_stamp = source_stamp(svn_watch_paths(root))
    exclusions = set()
    recipes_by_id, recipe_errors = repository.read_recipes(exclusions=exclusions)
    cache_key = data.get("catalog_schema") == CATALOG_SCHEMA and data.get("root") == root_key
    old_folders = data.get("folders", {}) if cache_key else {}
    folders, entries = {}, []
    for directory, directories, files in os.walk(root):
        parent = Path(directory)
        directories[:] = sorted(d for d in directories if d.casefold() not in IGNORED_DIRS
                               and parent / d not in {shared, cache, exchange} and d.casefold() != FOLDER_NAME.casefold())
        folder = parent.relative_to(root).as_posix()
        category = folder.split("/", 1)[0] if folder != "." else "Root"
        images = sorted((name for name in files if Path(name).suffix.casefold() in IMAGE_TYPES
                         and not Path(name).stem.casefold().endswith(".proxy")), key=str.casefold)
        if not images:
            continue
        old = old_folders.get(folder, {})
        groups = old["groups"] if old.get("files") == images else texture_groups(folder, images)
        folders[folder] = {"files": images, "groups": groups}
        entries.extend(discovered_entries(folder, category, groups, metadata))

    indexed = {entry["id"]: entry for entry in entries if (entry["folder"], entry["id"]) not in exclusions}
    for key, recipe in recipes_by_id.items():
        if (recipe.get("folder"), key) in exclusions:
            continue
        try:
            indexed[key] = recipe_record(root, recipe, indexed.get(key))
        except (OSError, TypeError, ValueError, KeyError) as error:
            recipe_errors.append(f'{recipe["name"]}: {error}')
    entries = list(indexed.values())
    merge_old_aliases(entries, previous)
    entries.sort(key=lambda entry: (entry["category"].casefold(), entry["name"].casefold(), entry["id"]))
    annotate_opacity_maps(entries, previous, root)
    annotate_alpha(entries, previous, root)
    annotate_unknown_maps(entries, previous, root)
    for entry in entries:
        override = next((metadata[key] for key in (entry["id"], *entry.get("aliases", ()))
                         if isinstance(metadata.get(key), dict)), {})
        entry["kind"] = material_kind(entry, override)
        issues = list(entry.get("issues", ()))
        for group in entry["groups"].values():
            issues.extend(group.get("issues", ()))
            if group.get("role_hint", {}).get("normal"):
                issues.append("This file looks like a normal map. Check its role.")
            if group.get("blocking") or not group["maps"].get("Diffuse"):
                entry["blocking"] = True
        if issues:
            entry["issues"] = list(dict.fromkeys(issues))
    result = previews.populate(entries, previous, metadata, root, shared, progress)
    result.update(review=sum(bool(entry.get("issues")) for entry in entries), recipe_errors=recipe_errors)
    write_json(index, {"schema": 1, "catalog_schema": CATALOG_SCHEMA, "root": root_key, "cover_schema": previews.SCHEMA,
                       "cover_root": os.path.normcase(str(shared)), "entries": entries, "folders": folders,
                       "recipe_errors": recipe_errors, "recipe_stamp": shared_stamp, "svn_stamp": svn_stamp})
    return result


if __name__ == "__main__":
    operation, *args = sys.argv[1:]
    if operation == "scan":
        root, cache, shared, *exchange = (Path(arg).resolve() for arg in args)
        result = scan(root, cache, shared, lambda done, total, made: print(f"PROGRESS {done}/{total} · {made} new", flush=True),
                      exchange=next(iter(exchange), None))
        print(json.dumps(result), flush=True)
    elif operation == "preview":
        root, cache, relative, edge = args
        path, size = thumbnail(Path(root), Path(cache), relative, int(edge))
        print(json.dumps({"path": str(path), "size": size}, ensure_ascii=True))
    elif operation in {"strip", "live_maps"}:
        root, cache, payload = args
        edge = 1024 if operation == "live_maps" else 160
        result = {}
        for relative in json.loads(payload):
            try:
                path, size = thumbnail(Path(root), Path(cache), relative, edge)
                result[relative] = {"path": str(path), "size": size}
            except (OSError, ValueError, Image.DecompressionBombError):
                result[relative] = {}
        print(json.dumps(result, ensure_ascii=True))
    elif operation in {"author", "authors"}:
        import svn_authors
        executable, location, *options = args
        cache = options[0] if options else None
        allow_download = len(options) > 1 and options[1] == "1"
        try:
            if not executable:
                from svn_runtime import ensure_svn
                executable = ensure_svn(executable, cache, allow_download)
            result = (svn_authors.first_add(executable, location) if operation == "author"
                      else svn_authors.populate(executable, location, cache))
        except (OSError, ValueError, TimeoutExpired, ParseError) as error:
            result = {"error": str(error)}
        print(json.dumps(result, ensure_ascii=True))
    elif operation == "layer_cover":
        import previews
        root, cache, recipe = map(Path, args)
        record = read_json(recipe, {})
        data, _ = previews.generate(record, {}, {}, root.resolve(), cache.resolve())
        print(json.dumps(data, ensure_ascii=True))
    elif operation in {"gallery_cover", "variant_sphere"}:
        import previews
        root, cache, payload = args
        recipe = json.loads(payload)
        sphere_card = operation == "variant_sphere"
        data, _ = previews.generate(recipe["record"], recipe["metadata"], {}, Path(root), Path(cache),
                                    edge=previews.SIZE if sphere_card else 768, force_sphere=sphere_card)
        print(json.dumps(data, ensure_ascii=True))
    else:
        raise SystemExit(f"Unknown operation: {operation}")
