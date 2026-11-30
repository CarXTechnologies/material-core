"""Identify texture roles and variants independently of the directory layout."""
from collections import defaultdict
from pathlib import Path
import re


TOKENS = {
    "Diffuse": "diffuse diifuse difuse base_color basecolor base_colour albedo",
    "Normal": "normal_opengl normal_ogl normalgl normal_dx normal_directx normal nrm",
    "Roughness": "roughness rougness rough",
    "Alpha": "opacity_blend opacity_test opacity_b opacity alpha",
    "aoMap": "ambient_occlusion aomap ao",
    "Metalic": "metalness metallic metal",
    "Emission": "emissive emisssive emission emmission",
    "Preview": "preview",
    "Auxiliary": "height heightmap displacement occlusion glossiness glossy gloss bump specular",
}
CHANNELS = {token: role for role, aliases in TOKENS.items() for token in aliases.split()}
ROLE = re.compile(r"(?:^|_)(%s)(?=$|_|\(|\d)" % "|".join(sorted(CHANNELS, key=len, reverse=True)))
PARENS = re.compile(r"\(([^()]*)\)$")
ALTERNATE = re.compile(r"^(?:correct(?:ion|ed)?|dx(?:11)?|directx|ogl|opengl|dirt|copy(?:_\d+)?)$")
COPY = re.compile(r"_copy(?:_\d+)?$")
LAYER = re.compile(r"(?:0*\d+|base|black|red|green|blue)$")


def normalize(value):
    return re.sub(r"[\s._-]+", "_", value.casefold()).strip("_")


def texture_token(filename):
    stem = normalize(Path(filename).stem)
    copy = COPY.search(stem)
    if copy:
        stem = stem[:copy.start()]
    # Select the last usable role. A token in the middle of a descriptive name
    # does not turn that name into a map unless its tail is a variant qualifier.
    for match in reversed(tuple(ROLE.finditer(stem))):
        token = match[1]
        role = CHANNELS[token]
        base = stem[:match.start()].rstrip("_")
        if not base:
            continue
        tail = stem[match.end():].strip("_")
        suffix = tail.strip("()")
        qualifier = ""
        if suffix:
            if tail.startswith("("):
                parts = re.findall(r"\(([^()]*)\)", tail)
                if parts and re.fullmatch(r"\([^()]*\)(?:_?\([^()]*\))*", tail):
                    suffix = "_".join(parts)
                    if len(parts) > 1:
                        suffix = parts[0]
            if len(suffix) > 24 or ("_" in suffix and not re.fullmatch(r"(?:v(?:ar|er)?_?)?\d+(?:_\d+)?|direct_x", suffix)):
                continue
            qualifier = suffix
        prefix = PARENS.search(base)
        if prefix:
            base = base[:prefix.start()].rstrip("_")
        # Corrections and DirectX normals compete with the same map, whereas a
        # color or numbered variant can be paired across channels.
        variant = prefix[1] if prefix else qualifier
        alternate = bool(ALTERNATE.fullmatch(qualifier))
        if role == "Normal" and re.fullmatch(r"v(?:ar|er)?_?\d+", qualifier):
            alternate = True
        if not prefix and alternate:
            variant = ""
        if variant.isdigit():
            variant = str(int(variant))
        dx = role == "Normal" and ("_dx" in token or "directx" in token or qualifier in {"dx", "dx11", "directx", "direct_x"})
        rank = (dx, bool(copy), alternate, token not in {"diffuse", "normal", "normal_opengl", "roughness", "opacity"})
        return base, role, variant, rank
    return stem, None, "", (False, bool(copy), False, True)


def texture_groups(folder, files, *, merge_folder_variants=True):
    rows = [(texture_token(filename), filename) for filename in sorted(files, key=str.casefold)]
    explicit = defaultdict(set)
    for (base, role, _, _), _ in rows:
        if role:
            explicit[base].add(role)
    folder_name = normalize(Path(folder).name)
    candidates = defaultdict(lambda: defaultdict(list))
    for (base, role, variant, rank), filename in rows:
        if role == "Auxiliary":
            continue
        if role is None:
            if base == folder_name or LAYER.fullmatch(base) or explicit[base] & {"Normal", "Roughness", "Alpha"}:
                role = "Diffuse"
            else:
                role = "Unknown"
        relative = (Path(folder) / filename).as_posix()
        candidates[(base, variant)][role].append((rank, relative))

    for (base, variant), channels in candidates.items():
        family = candidates.get((base, ""), {})
        if variant and not (channels.get("Diffuse") or channels.get("Unknown")) and family.get("Diffuse"):
            for channel, options in channels.items():
                if channel != "Preview":
                    family.setdefault(channel, []).extend(((*rank[:2], True, rank[3]), path) for rank, path in options)
    groups = {}
    diffuse_variants = {base for (base, variant), maps in candidates.items() if variant and maps.get("Diffuse")}
    for (base, variant), channels in candidates.items():
        family_maps = candidates.get((base, ""), {})
        maps = dict(channels)
        if variant and maps.get("Diffuse"):
            for channel, options in family_maps.items():
                if channel not in {"Diffuse", "Preview", "Unknown"}:
                    maps.setdefault(channel, options)
        if not maps.get("Diffuse") and variant and not maps.get("Unknown") and family_maps.get("Diffuse"):
            continue
        if not variant and not maps.get("Diffuse") and base in diffuse_variants and not maps.get("Unknown"):
            continue
        if not (set(maps) - {"Preview"}):
            continue
        key = f"{base}_{variant}" if variant else base
        # Keep nominal names such as f(2)_Diffuse searchable under the historic ID.
        if key in groups:
            key = f"{base}({variant})"
        groups[key] = {"name": key, "maps": maps,
                       **({"family": base, "variant": variant} if base in diffuse_variants else {})}
    for group in groups.values():
        maps = group["maps"]
        options = {channel: sorted(items, key=lambda pair: (pair[0], pair[1].casefold()))
                   for channel, items in maps.items()}
        issues = []
        if not options.get("Diffuse"):
            issues.append("No confirmed Diffuse map.")
        for channel, choices in options.items():
            if channel in {"Unknown", "Preview"}:
                continue
            if len(choices) > 1:
                issues.append(f"Multiple {channel} maps.")
            if channel == "Normal" and choices[0][0][0]:
                issues.append("Only DirectX normal maps were found.")
        group["maps"] = {channel: [path for _, path in choices] for channel, choices in options.items()}
        if issues:
            group["issues"] = issues
        if options.get("Diffuse") and len(options["Diffuse"]) > 1 and options["Diffuse"][0][0] == options["Diffuse"][1][0]:
            group["blocking"] = True
        # RenderCore expects OpenGL normals. Leave incompatible maps as selectable
        # candidates, outside the auto-selected map set.
        if options.get("Normal") and options["Normal"][0][0][0]:
            group["alternates"] = {"Normal": group["maps"].pop("Normal")}
    if merge_folder_variants:
        link_folder_variants(groups, folder_name)
    return groups


def link_folder_variants(groups, folder_name):
    base = groups.get(folder_name)
    if not base or not base["maps"].get("Diffuse"):
        return
    # A base named exactly like its folder can have extra color variants such
    # as name_02_Diffuse or name_03_Diffuse (2). Keep their established IDs.
    numbered = re.compile(rf"{re.escape(folder_name)}_(\d{{2}}(?:_\d+)?)$")
    for key, group in groups.items():
        match = numbered.fullmatch(key)
        if not match or not group["maps"].get("Diffuse"):
            continue
        base.update(family=folder_name, variant="")
        group.update(family=folder_name, variant=match[1])
        for channel in ("Normal", "Roughness"):
            choices = base["maps"].get(channel, ())
            if len(choices) == 1 and channel not in group.get("alternates", {}):
                group["maps"].setdefault(channel, choices[:])
