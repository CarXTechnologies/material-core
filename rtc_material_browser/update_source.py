"""Download an update from a single Git commit using the user's Git credentials."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tomllib
import zipfile


MANIFEST_NAME = "blender_manifest.toml"
EXTENSION_ID = "rtc_material_browser"
HTTPS = "https://github.com/CarXTechnologies/material-core.git"
SSH = "git@github.com:CarXTechnologies/material-core.git"
GIT_ERROR = "Cannot access Material Core on GitHub. Check your network and Git credentials."
PACKAGE_ERROR = "The newer version on GitHub has no valid installation ZIP."
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}", value):
        raise ValueError(PACKAGE_ERROR)
    return tuple(map(int, value.split(".")))


def git_output(command, *args, output=subprocess.PIPE):
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "Never",
                   "GIT_LFS_SKIP_SMUDGE": "1"}
    return subprocess.run([*command, *args], check=True, stdout=output, stderr=subprocess.PIPE,
                          stdin=subprocess.DEVNULL, env=environment, timeout=35,
                          creationflags=NO_WINDOW).stdout


def clone_source(git, directory, key):
    base = [git]
    if key:
        # Git evaluates core.sshCommand in its shell, including on Windows.
        ssh = f"ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -i {shlex.quote(Path(key).as_posix())}"
        sources = [(SSH, [*base, "-c", f"core.sshCommand={ssh}"])]
    else:
        sources = [(HTTPS, base), (SSH, base)]
    for index, (url, command) in enumerate(sources):
        checkout = directory / f"source-{index}"
        try:
            git_output(command, "clone", "--depth=1", "--filter=blob:none", "--no-checkout",
                       "--branch", "main", "--single-branch", "--", url, str(checkout))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            continue
        return [*command, "-C", str(checkout)]
    raise ValueError(GIT_ERROR)


def fetch_update(git, directory, installed, key):
    command = clone_source(git, directory, key)
    try:
        commit = git_output(command, "rev-parse", "HEAD").strip().decode("ascii")
        manifest = tomllib.loads(git_output(command, "show", f"{commit}:{EXTENSION_ID}/{MANIFEST_NAME}").decode("utf-8"))
        available = manifest["version"]
        if manifest.get("id") != EXTENSION_ID or manifest.get("type") != "add-on":
            raise ValueError(PACKAGE_ERROR)
        if version_tuple(available) <= version_tuple(installed):
            return {"state": "current", "version": installed}

        archive = directory / f"Material Core {available}.zip"
        with archive.open("wb") as stream:
            git_output(command, "cat-file", "blob", f"{commit}:{archive.name}", output=stream)
        with zipfile.ZipFile(archive) as package:
            embedded = tomllib.loads(package.read(MANIFEST_NAME).decode("utf-8"))
            wheels = embedded.get("wheels", [])
            if not isinstance(wheels, list) or not all(isinstance(wheel, str) for wheel in wheels):
                raise ValueError(PACKAGE_ERROR)
            required = {"__init__.py", *(wheel.removeprefix("./") for wheel in wheels)}
            if embedded != manifest or not required.issubset(package.namelist()) or package.testzip() is not None:
                raise ValueError(PACKAGE_ERROR)
        return {"state": "ready", "version": available, "archive": archive.name}
    except (KeyError, ValueError, OSError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        raise ValueError(PACKAGE_ERROR) from error


def main():
    git, output, installed, key = sys.argv[1:]
    directory = Path(output)
    try:
        result = fetch_update(git, directory, installed, key)
    except ValueError as error:
        result = {"state": "error", "error": str(error)}
    except OSError:
        result = {"state": "error", "error": "Could not run Git or write the update files."}
    (directory / "result.json").write_text(json.dumps(result), encoding="utf-8")


if __name__ == "__main__":
    main()
