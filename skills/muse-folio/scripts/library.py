"""Read the Mac app's public library files, never its inbox or capture history."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from uuid import UUID

PROFILES = {
    "unified": "MuseFolio Unified Trial/Trial.musefolio",
    "release": "MuseFolioLocal/Library.musefolio",
    "dev": "MuseFolioLocal/CollectionCandidate.musefolio",
    "first": "MuseFolio First Collection Trial/Trial.musefolio",
    "recording": "MuseFolio Recording Trial/Trial.musefolio",
}
BUNDLES = {
    "unified": "local.musefolio.review.unified",
    "release": "local.musefolio.native",
    "dev": "local.musefolio.native.dev",
    "first": "local.musefolio.review.fei86.first-collection",
    "recording": "local.musefolio.review.recording",
}
DB = "library.sqlite"
HASH = re.compile(r"[0-9a-fA-F]{64}")


class LibraryError(Exception):
    pass


def profile_path(profile):
    if profile in ("release", "dev") and sys.platform == "darwin":
        domain, key = (("local.musefolio.native", "libraryPath") if profile == "release"
                       else ("local.musefolio.collection-candidate", "candidateLibraryPath"))
        pref = subprocess.run(["/usr/bin/defaults", "read", domain, key],
                              capture_output=True, text=True, timeout=3)
        if pref.returncode == 0 and pref.stdout.startswith("/"):
            return Path(pref.stdout.rstrip("\n"))
    return Path.home() / "Library/Application Support" / PROFILES[profile]


def running_profiles():
    if sys.platform != "darwin":
        return []
    # Query only known app IDs. Launch Services is not available in every sandbox.
    try:
        return [key for key, bundle in BUNDLES.items() if "ASN:" in subprocess.run(
            ["/usr/bin/lsappinfo", "find", "bundleID=" + bundle],
            text=True, capture_output=True, timeout=1).stdout]
    except (OSError, subprocess.SubprocessError):
        return []


def locate(args):
    override = args.library or (not args.profile and os.getenv("MUSE_FOLIO_LIBRARY"))
    if override:
        path, profile = Path(override).expanduser(), "explicit"
    elif args.profile:
        profile, path = args.profile, profile_path(args.profile)
    elif running := running_profiles():
        if len(running) > 1:
            raise LibraryError("多个版本正在运行，请用 --profile 指定一个 " + ", ".join(running))
        profile, path = running[0], profile_path(running[0])
    elif (profile_path("unified") / DB).is_file():
        profile, path = "unified", profile_path("unified")
    else:
        available = {k: p for k in PROFILES if k != "unified"
                     for p in [profile_path(k)] if (p / DB).is_file()}
        if len(available) > 1:
            raise LibraryError("存在多个原生库，请用 --profile 指定一个 " + ", ".join(available))
        profile, path = next(iter(available.items()), ("unified", profile_path("unified")))
    if path.is_symlink() or not (path / DB).is_file():
        raise LibraryError("找不到可用库。请用 --library 指定含 library.sqlite 的真实库目录。")
    return profile, path.resolve(strict=True)


def regular(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise LibraryError("拒绝读取软链接或非普通文件。")
    return info


@contextmanager
def reader(path):
    # Only fixed subdirectories and hash/UUID filenames are allowed below the library.
    if path.parent.is_symlink():
        raise LibraryError("拒绝读取软链接目录。")
    regular(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LibraryError("文件类型已改变。")
        yield f


def fingerprint(root):
    if os.path.lexists(root / (DB + "-journal")):
        raise LibraryError("库正在写入或有待恢复的事务，请稍后重试。")
    result = {}
    for name in (DB, DB + "-wal"):
        try:
            s = regular(root / name)
            result[name] = (s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        except FileNotFoundError:
            if name == DB:
                raise
    return result


@contextmanager
def snapshot(root):
    # immutable=1 would ignore committed WAL frames. SQLite may touch -shm even
    # with mode=ro, so only open a stable private copy, never the live database.
    parent = Path("/private/tmp" if sys.platform == "darwin" else "/tmp").resolve()
    if parent == root or root in parent.parents:
        raise LibraryError("请选择具体的素材库目录。")
    with tempfile.TemporaryDirectory(prefix="muse-read-", dir=parent) as scratch:
        before = fingerprint(root)
        for name in before:
            with reader(root / name) as src, (Path(scratch) / name).open("xb") as dest:
                shutil.copyfileobj(src, dest)
        if fingerprint(root) != before:
            raise LibraryError("复制期间库有更新，请稍后重试。")
        uri = (Path(scratch) / DB).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 4:
                raise LibraryError("此库的格式比当前 Skill 更新，已停止读取。")
            yield db, version


def uid(value):
    return str(UUID(str(value))).upper()


def rows(db, selected=None):
    columns = {c[1] for c in db.execute("PRAGMA table_info(materials)")}
    sql = "SELECT m.id,m.operation_id,m.payload,"
    if "folder_id" in columns:
        sql += "coalesce(f.name,'') FROM materials m LEFT JOIN folders f ON f.id=m.folder_id"
    else:
        sql += "NULL FROM materials m"
    if selected:
        sql += " WHERE m.id=? COLLATE NOCASE"
    for key, operation, payload, folder in db.execute(sql, (selected,) if selected else ()):
        try:
            item = json.loads(payload)
            if not isinstance(item, dict) or item.get("isTrashed") is not False:
                continue
            if item.get("kind") not in ("screenshot", "recording"):
                continue
            if uid(item["id"]) != uid(key) or uid(item["operationID"]) != uid(operation):
                continue
            item["id"], item["operationID"] = uid(key), uid(operation)
            if folder is not None:
                item["collection"] = folder
            yield item
        except (TypeError, KeyError, ValueError, RecursionError):
            continue


def asset(root, digest, suffix):
    if not isinstance(digest, str) or not HASH.fullmatch(digest):
        raise LibraryError("无效的素材摘要。")
    return root / "assets" / (digest + "." + suffix)


def media(root, item):
    result = {}
    for suffix in (["png", "mov"] if item["kind"] == "recording" else ["png"]):
        try:
            if suffix == "png":
                digest = item.get("assetHash")
                if item.get("assetPath") != f"assets/{digest}.png":
                    raise LibraryError("图片位置不匹配。")
            else:
                digest = item["recording"]["movieHash"]
            path = asset(root, digest, suffix)
            with reader(path) as stream:
                header = stream.read(12)
                if (suffix == "png" and not header.startswith(b"\x89PNG\r\n\x1a\n")
                        or suffix == "mov" and header[4:8] != b"ftyp"):
                    raise LibraryError("无法识别媒体。")
                sha = hashlib.sha256(header)
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    sha.update(chunk)
                if sha.hexdigest() != digest.lower():
                    raise LibraryError("文件已改变。")
            result[suffix] = str(path)
        except (OSError, LibraryError, TypeError, KeyError):
            result[suffix + "Warning"] = "媒体缺失、不可读或校验失败，仅可引用现有文字证据。"
    return result
