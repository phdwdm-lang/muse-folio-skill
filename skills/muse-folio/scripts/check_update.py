#!/usr/bin/env python3
"""Check the public release on use. Only --update VERSION replaces an installed Mac skill."""
import argparse
import ctypes
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile


ROOT = Path(__file__).absolute().parent.parent
RELEASE = "https://raw.githubusercontent.com/phdwdm-lang/muse-folio-skill/main/skills/muse-folio/release.json"
ARCHIVE = "https://codeload.github.com/phdwdm-lang/muse-folio-skill/zip/refs/heads/main"
PREFIX = "muse-folio-skill-main/skills/muse-folio/"
DIRS = {"agents", "assets", "references", "scripts"}
VERSION = r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}"


def require(condition):
    if not condition:
        raise ValueError("Invalid release or installation")


def version(value):
    require(isinstance(value, str) and re.fullmatch(VERSION, value))
    return tuple(map(int, value.split(".")))


def children(folder, installed):
    """Only disregard regular Finder metadata and CPython caches for packaged modules."""
    for path in folder.iterdir():
        if installed and path.name == ".DS_Store":
            require(stat.S_ISREG(path.lstat().st_mode) and path.stat().st_nlink == 1)
        elif installed and folder.name == "scripts" and path.name == "__pycache__":
            require(not path.is_symlink() and path.is_dir())
            for cached in path.iterdir():
                info = cached.lstat()
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                if cached.name != ".DS_Store":
                    match = re.fullmatch(r"(\w+)\.cpython-[0-9]+t?(?:\.opt-[12])?\.pyc", cached.name)
                    require(match and (folder / (match[1] + ".py")).is_file())
        else:
            yield path


def manifest(root, installed=False):
    """Hash sorted sha256sum records, including names but excluding release.json itself."""
    entries = {p.name: p for p in children(root, installed) if p.name != "release.json"}
    require(set(entries) == DIRS | {"SKILL.md"})
    files = {"SKILL.md": entries["SKILL.md"]}
    for name in DIRS:
        folder = entries[name]
        require(not folder.is_symlink() and folder.is_dir())
        for path in children(folder, installed):
            require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", path.name))
            files[f"{name}/{path.name}"] = path
    require({"scripts/check_update.py", "scripts/muse.py"} <= files.keys())
    digest = hashlib.sha256()
    for name, path in sorted(files.items()):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 1024**2)
        digest.update(f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {name}\n".encode())
    header = files["SKILL.md"].read_text(encoding="utf-8").split("\n---\n")[0]
    require(header.startswith("---\nname: muse-folio\n"))
    match = re.search(r'^  version: "(' + VERSION + r')"$', header, re.M)
    require(match)
    return {"version": match[1], "sha256": digest.hexdigest()}


def validate(data):
    require(isinstance(data, dict) and set(data) == {"version", "sha256"})
    version(data["version"])
    require(isinstance(data["sha256"], str) and re.fullmatch("[0-9a-f]{64}", data["sha256"]))
    return data


def render(data):
    return (json.dumps(data, indent=2) + "\n").encode()


def verify(root):
    require(root.resolve() == root)
    path = root / "release.json"
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size < 1024)
    local = manifest(root, installed=True)
    require(path.read_bytes() == render(local))
    return local


def fetch(url, seconds, limit):
    # Ignore .curlrc, credentials and proxies. No redirects, request body or user data.
    result = subprocess.run(
        ["/usr/bin/curl", "-q", "--fail", "--silent", "--proto", "=https",
         "--max-time", str(seconds), "--max-filesize", str(limit), url],
        env={}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=seconds, check=True)
    require(0 < len(result.stdout) <= limit)
    return result.stdout


def unpack(blob, dest):
    # Only flat, regular files in the four skill folders and the two root files.
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        budget = 4 * 1024**2
        for item in archive.infolist():
            if not item.filename.startswith(PREFIX):
                continue
            name = item.filename[len(PREFIX):]
            kind = stat.S_IFMT(item.external_attr >> 16)
            require(item.orig_filename == item.filename)
            if item.is_dir():
                require(kind in (0, stat.S_IFDIR) and (not name or name[:-1] in DIRS))
                continue
            require(kind in (0, stat.S_IFREG) and item.file_size <= 1024**2)
            budget -= item.file_size
            require(budget >= 0)
            if name not in ("SKILL.md", "release.json"):
                folder, _, filename = name.partition("/")
                require(folder in DIRS and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", filename))
                (dest / folder).mkdir(exist_ok=True)
            with (dest / name).open("xb") as output:
                output.write(archive.read(item))


def install(current, target):
    blob = fetch(ARCHIVE, 30, 8 * 1024**2)
    # Stage outside skills. On macOS the swap leaves the entire previous install as a backup.
    stage = Path(tempfile.mkdtemp(dir=ROOT.parent.parent, prefix=f".muse-folio-{current['version']}-"))
    try:
        unpack(blob, stage)
        require(verify(stage) == target and verify(ROOT) == current)
        swap = ctypes.CDLL(None, use_errno=True).renamex_np
        if swap(os.fsencode(ROOT), os.fsencode(stage), 2):  # RENAME_SWAP
            raise OSError(ctypes.get_errno(), "Directory exchange failed")
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return stage


def save(file, state):
    file.seek(0)
    file.write(render(state))
    file.truncate()
    file.flush()


def check(file, current, approved):
    fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        state = json.load(file)
    except ValueError:
        state = {}
    now = int(time.time())
    if now >= state.get("after", 0):
        # Reserve the retry window even if the process is interrupted during the request.
        state.pop("latest", None)
        state["after"] = now + 3600
        save(file, state)
        state["latest"] = validate(json.loads(fetch(RELEASE, 2, 1024)))
        state["after"] = now + 600
        save(file, state)
    latest = validate(state.get("latest"))
    target = latest["version"]
    if approved:
        require(approved == target and version(target) > version(current["version"]))
        backup = install(current, latest)
        print(f"Muse Folio Skill 已更新至 {target}，旧版备份在 {backup}。请重新读取 SKILL.md。")
    elif version(target) > version(current["version"]):
        notices = {v: t for v, t in state.get("notices", {}).items() if now - t < 86400}
        if target not in notices:
            state["notices"] = {**notices, target: now}
            save(file, state)
            print(f"Muse Folio Skill {target} 已发布（当前 {current['version']}），回复「更新到 {target}」即可升级。")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--manifest", action="store_true", help="print the local release manifest")
    mode.add_argument("--update", metavar="VERSION", help="install this exact version after user approval")
    args = parser.parse_args(argv)
    if args.manifest:
        sys.stdout.buffer.write(render(manifest(ROOT)))
        return 0
    try:
        require(not os.environ.get("MUSE_FOLIO_NO_UPDATE_CHECK"))
        require(ROOT.name == "muse-folio" and ROOT.resolve() == ROOT)
        require(not any(os.path.lexists(p / ".git") for p in (ROOT, *ROOT.parents)))
        if args.update is not None:
            require(ROOT.parent.name == "skills" and not os.environ.get("MUSE_FOLIO_NO_AUTO_UPDATE"))
            version(args.update)
        current = verify(ROOT)
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "muse-folio"
        require(state.is_absolute() and state.resolve() == state and state != ROOT and ROOT not in state.parents)
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(state / "update.json", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "r+b") as file:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            check(file, current, args.update)
    except Exception:
        if args.update is not None:
            print("未更新。请核对目标版本、网络、安装目录和本地改动。", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
