"""Check GitHub in a subprocess and install updates through Blender."""
import json
from pathlib import Path
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib

import bpy

from .appearance import tr
from .update_source import EXTENSION_ID, MANIFEST_NAME, NO_WINDOW, PACKAGE_ERROR


MANIFEST = Path(__file__).with_name(MANIFEST_NAME)
VERSION = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))["version"]
job = None
status = ""


def extension_repo(context):
    parts = __package__.split(".")
    if len(parts) != 3 or parts[0] != "bl_ext":
        return None
    return next((repo for repo in context.preferences.extensions.repos
                 if repo.module == parts[1] and repo.enabled and not repo.use_remote_url), None)


def start(context, identity):
    global job, status
    if job:
        return
    if not bpy.app.online_access:
        raise ValueError("Enable Online Access in Blender preferences to update Material Core.")
    repo = extension_repo(context)
    if repo is None:
        raise ValueError("Install Material Core as an extension from a ZIP to use Update.")

    program_files = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
    git = shutil.which("git") or program_files / "Git/cmd/git.exe"
    if not Path(git).is_file():
        raise ValueError("Install Git for Windows to use Update.")
    key = Path(bpy.path.abspath(identity)).expanduser().resolve() if identity.strip() else None
    if key is not None and not key.is_file():
        raise ValueError("The Git SSH key file does not exist.")

    directory = TemporaryDirectory(prefix="material-core-update-", ignore_cleanup_errors=True)
    # The embedded interpreter used for background tasks next to Blender.
    python = Path(bpy.app.binary_path).parent / f"{bpy.app.version[0]}.{bpy.app.version[1]}" / "python/bin/python.exe"
    try:
        process = subprocess.Popen(
            [str(python), "-I", str(Path(__file__).with_name("update_source.py")),
             str(git), directory.name, VERSION, str(key) if key else ""],
            creationflags=NO_WINDOW, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError:
        directory.cleanup()
        raise
    job = (process, directory, repo.module)
    status = tr("Checking GitHub for updates…")
    bpy.app.timers.register(poll, first_interval=0.2, persistent=True)


def set_status(message):
    # A successful installation reloads our package while the timer is running.
    module = sys.modules.get(__name__)
    if module is not None:
        module.status = message
    from .settings import redraw
    redraw()


def check_archive(archive, version):
    from bl_pkg.bl_extension_ops import pkg_manifest_params_compatible_or_error_for_this_system
    from bl_pkg.bl_extension_utils import pkg_manifest_dict_from_archive_or_error, python_versions_from_wheels

    manifest = pkg_manifest_dict_from_archive_or_error(str(archive))
    if isinstance(manifest, str) or manifest["id"] != EXTENSION_ID or manifest["version"] != version:
        raise ValueError(tr(PACKAGE_ERROR))
    python_versions = python_versions_from_wheels(manifest.get("wheels") or ())
    if isinstance(python_versions, str):
        raise ValueError(tr(PACKAGE_ERROR))
    error = pkg_manifest_params_compatible_or_error_for_this_system(
        blender_version_min=manifest.get("blender_version_min") or "",
        blender_version_max=manifest.get("blender_version_max") or "",
        platforms=manifest.get("platforms") or [],
        python_versions=[".".join(map(str, value)) for value in python_versions],
    )
    if error:
        raise ValueError(tr("The update is incompatible with this Blender: {reason}", reason=error))


def poll():
    global job
    if job is None:
        return None
    process, directory, repo = job
    code = process.poll()
    if code is None:
        return 0.2
    # Blender unregisters the old add-on synchronously during installation.
    job = None
    message = tr("Could not run Git or write the update files.")
    try:
        if code == 0:
            result = json.loads((Path(directory.name) / "result.json").read_text(encoding="utf-8"))
            if result["state"] == "ready":
                version = result["version"]
                archive = Path(directory.name) / result["archive"]
                check_archive(archive, version)
                outcome = bpy.ops.extensions.package_install_files(filepath=str(archive), repo=repo,
                                                                   enable_on_install=True)
                installed = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))["version"]
                if "FINISHED" not in outcome or installed != version or __package__ not in bpy.context.preferences.addons:
                    raise RuntimeError(tr("Blender could not install the update."))
                message = tr("Updated Material Core to {version}.", version=version)
            elif result["state"] == "current":
                message = tr("Material Core {version} is up to date.", version=result["version"])
            else:
                message = tr(result.get("error", PACKAGE_ERROR))
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        message = tr("Update failed: {error}", error=str(error))
    finally:
        directory.cleanup()
    set_status(message)
    return None


def stop():
    global job
    if job is None:
        return
    if bpy.app.timers.is_registered(poll):
        bpy.app.timers.unregister(poll)
    process, directory, _ = job
    job = None
    process.terminate()
    directory.cleanup()
