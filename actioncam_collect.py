#!/usr/bin/env python3
"""actioncam-collect: copy the full-quality files off a GoPro camera or SD card.

Works on Windows, Linux and macOS with only the Python standard library.

The source can be any of:
  * the root of the SD card (e.g. E:\\ or /media/me/GOPRO)
  * the camera's mounted storage (e.g. /run/user/1000/gvfs/mtp:host=.../...)
  * the DCIM folder itself, or a single 100GOPRO folder

Every DCIM/NNNGOPRO folder found is scanned.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional, Tuple

__version__ = "1.0.0"

# Formats worth copying, in the order they are offered.
FORMATS: dict[str, str] = {
    "mp4": "Full-resolution video",
    "jpg": "Full-resolution photos",
    "gpr": "RAW photos (only if RAW photo mode was on)",
    "wav": "Separate high-quality audio (only if RAW audio was on)",
}
# Preview clutter: never copied unless asked for explicitly.
EXTRA_FORMATS: dict[str, str] = {
    "lrv": "Low-resolution preview video (for the Quik app)",
    "thm": "Tiny thumbnail images",
}
ALL_FORMATS = {**FORMATS, **EXTRA_FORMATS}
DEFAULT_FORMATS = list(FORMATS)

GOPRO_FOLDER = re.compile(r"^\d{3}GOPRO$", re.IGNORECASE)
# GX010015.MP4 -> prefix GX, chapter 01, video id 0015
CHAPTERED = re.compile(r"^(G[XHL])(\d{2})(\d{4})$", re.IGNORECASE)
# Older models: GOPR0015.MP4 is chapter 1, GP010015.MP4 chapter 2, ...
OLD_FIRST = re.compile(r"^GOPR(\d{4})$", re.IGNORECASE)
OLD_NEXT = re.compile(r"^GP(\d{2})(\d{4})$", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# Small terminal helpers
# --------------------------------------------------------------------------- #

def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def ask(prompt: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        answer = ""
    return answer or (default or "")


def choose(prompt: str, options: list[str], default: int = 1) -> int:
    """Print numbered options and return the 1-based choice."""
    for n, text in enumerate(options, 1):
        print(f"  {n}. {text}")
    while True:
        answer = ask(prompt, str(default))
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return int(answer)
        print(f"  Please enter a number from 1 to {len(options)}.")


def confirm(prompt: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        answer = ask(f"{prompt} ({hint})").lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("  Please answer y or n.")


def clean_path(raw: str) -> Path:
    """Turn user input into a Path: strip quotes (drag-and-drop), expand ~ and %VARS%."""
    raw = raw.strip().strip('"').strip("'")
    if os.name == "nt" and re.fullmatch(r"[A-Za-z]:", raw):
        raw += "\\"  # "E:" alone means the current folder on E:, not the drive's root
    return Path(os.path.expandvars(os.path.expanduser(raw)))


# --------------------------------------------------------------------------- #
# Tab completion of paths in the interactive prompts
# --------------------------------------------------------------------------- #

try:  # GNU readline (Linux), libedit (macOS), or pyreadline3 if installed (Windows)
    import readline
except ImportError:  # pragma: no cover - plain Windows Python
    readline = None  # type: ignore[assignment]


def _complete_path(text: str, state: int) -> str | None:
    """readline completer: complete `text` as a file system path, folders get a separator."""
    if state == 0:
        quote = text[:1] if text[:1] in ("'", '"') else ""
        typed = text[len(quote):]
        expanded = os.path.expandvars(os.path.expanduser(typed))
        folder, partial = os.path.split(expanded)
        matches = []
        try:
            names = sorted(os.listdir(folder or "."))
        except OSError:
            names = []
        fold = os.name == "nt" or sys.platform == "darwin"  # case-insensitive file systems
        for name in names:
            if (name.lower().startswith(partial.lower()) if fold else name.startswith(partial)):
                full = os.path.join(folder, name)
                # Keep what the user typed (e.g. "~/") and append the rest of the name.
                shown = typed[: len(typed) - len(partial)] + name
                if os.path.isdir(full):
                    shown += os.sep
                matches.append(quote + shown)
        _complete_path.matches = matches  # type: ignore[attr-defined]
    matches = getattr(_complete_path, "matches", [])
    return matches[state] if state < len(matches) else None


def ask_path(prompt: str, default: str | None = None) -> str:
    """Like ask(), but Tab completes file system paths where readline is available."""
    if readline is None:
        return ask(prompt, default)
    old_completer, old_delims = readline.get_completer(), readline.get_completer_delims()
    readline.set_completer(_complete_path)
    readline.set_completer_delims("\t\n")  # the whole line is one path, spaces included
    if "libedit" in (readline.__doc__ or ""):
        readline.parse_and_bind("bind ^I rl_complete")
    else:
        readline.parse_and_bind("tab: complete")
    try:
        return ask(prompt, default)
    finally:
        readline.set_completer(old_completer)
        readline.set_completer_delims(old_delims)


# --------------------------------------------------------------------------- #
# Finding files
# --------------------------------------------------------------------------- #

def find_gopro_folders(source: Path) -> list[Path]:
    """Return every NNNGOPRO folder reachable from `source`, sorted."""
    if GOPRO_FOLDER.match(source.name):
        return [source]

    candidates: list[Path] = []
    search_roots = [source]
    # Look for DCIM at the top level and one level down (camera mounts often
    # expose a storage folder such as "GoPro MTP Client Disk Volume").
    try:
        for child in source.iterdir():
            if child.is_dir():
                search_roots.append(child)
    except OSError:
        pass

    for root in search_roots:
        dcim = root if root.name.upper() == "DCIM" else None
        if dcim is None:
            for child in _safe_iterdir(root):
                if child.is_dir() and child.name.upper() == "DCIM":
                    dcim = child
                    break
        if dcim is None:
            continue
        for child in _safe_iterdir(dcim):
            if child.is_dir() and GOPRO_FOLDER.match(child.name):
                candidates.append(child)

    # De-duplicate (source itself may be DCIM and also listed as a root).
    unique = sorted({p.resolve(): p for p in candidates}.values(), key=lambda p: p.name.upper())
    return unique


def _safe_iterdir(path: Path) -> list[Path]:
    try:
        return list(path.iterdir())
    except OSError:
        return []


# --------------------------------------------------------------------------- #
# Detecting plugged-in GoPro cards and cameras
# --------------------------------------------------------------------------- #

# Files GoPro puts on every card it formats, so an empty card is still recognised.
GOPRO_MARKERS = ("Get_started_with_GoPro.url", "MISC/version.txt", "MISC/GoPro-owner.txt")


@dataclass
class Device:
    path: Path
    folders: list  # NNNGOPRO folders found (may be empty on a freshly formatted card)
    kind: str  # "SD card / drive" or "camera (USB)"


def _mount_points() -> list[tuple[Path, str]]:
    """Places where removable drives and USB cameras show up on this OS."""
    points: list[tuple[Path, str]] = []
    if os.name == "nt":
        return _windows_drives()

    def children(base: Path, kind: str) -> None:
        listed = _probe("list", base) if kind == "camera (USB)" else \
            [str(c) for c in _safe_iterdir(base) if c.is_dir()]
        points.extend((Path(child), kind) for child in listed or [])

    if sys.platform == "darwin":
        children(Path("/Volumes"), "SD card / drive")
        return points

    # Ubuntu/Debian: /media/$USER/<card>; Fedora/Arch: /run/media/$USER/<card>;
    # older systems and manual mounts: /media/<card>, /mnt/<card>.
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    if user:
        children(Path("/media") / user, "SD card / drive")
        children(Path("/run/media") / user, "SD card / drive")
    for base in (Path("/media"), Path("/mnt")):
        for child in _safe_iterdir(base):
            if child.is_dir() and child.name != user:
                points.append((child, "SD card / drive"))
    # Cameras over USB are mounted by GVFS (GNOME, Cinnamon, ...) or KIO (KDE) as MTP.
    if hasattr(os, "getuid"):
        children(Path(f"/run/user/{os.getuid()}/gvfs"), "camera (USB)")
    return points


def _windows_drives() -> list[tuple[Path, str]]:
    """Drive letters that could be an SD card: removable or local disks, not the
    system drive, network shares or CD drives. Checked without the "There is no
    disk in the drive" dialog that an empty card reader can otherwise trigger."""
    import ctypes
    import string
    kernel32 = ctypes.windll.kernel32
    removable, fixed = 2, 3  # GetDriveTypeW results
    system = os.environ.get("SystemDrive", "C:").upper().rstrip("\\")
    old_mode = kernel32.SetErrorMode(0x0001)  # SEM_FAILCRITICALERRORS: no dialog boxes
    points: list[tuple[Path, str]] = []
    try:
        mask = kernel32.GetLogicalDrives()
        for i, letter in enumerate(string.ascii_uppercase):
            if not mask & (1 << i) or f"{letter}:" == system:
                continue
            root = f"{letter}:\\"
            if kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)) not in (removable, fixed):
                continue
            if os.path.isdir(root):  # False for a card reader with no card in it
                points.append((Path(root), "SD card / drive"))
    finally:
        kernel32.SetErrorMode(old_mode)
    return points


def _looks_like_gopro(path: Path) -> bool:
    return any((path / marker).exists() for marker in GOPRO_MARKERS)


MOUNT_TIMEOUT = 3.0  # seconds to wait for one mount point before skipping it


# The checks below run in a short-lived helper process. A stuck mount (a hung
# GVFS/FUSE daemon on Linux, an unreachable drive on Windows) can block any file
# call on it for a long time, and on Linux a process can't even exit while such a
# call is pending. In a helper, the tool can stop waiting and carry on; the helper
# finishes on its own whenever the mount answers.
_PROBE_SCRIPT = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "mod = __import__(sys.argv[2])\n"
    "print(json.dumps(mod._probe_here(sys.argv[3], sys.argv[4])))\n"
)


def _probe_here(task: str, path: str):
    """Runs inside the helper process: "list" a folder's subfolders, or "inspect"
    whether a mount point is a GoPro card or camera."""
    where = Path(path)
    if task == "list":
        return [str(c) for c in _safe_iterdir(where) if c.is_dir()]
    folders = find_gopro_folders(where)
    is_gopro = bool(folders) or _looks_like_gopro(where) or "gopro" in where.name.lower()
    return [str(where.resolve()), [str(f) for f in folders], is_gopro]


_ABANDONED: list = []  # helper processes stuck on an unresponsive mount


def _probe(task: str, path: Path, timeout: float = MOUNT_TIMEOUT):
    """Run _probe_here() in a helper process; None if it fails or takes too long."""
    here = Path(__file__).resolve()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", _PROBE_SCRIPT, str(here.parent), here.stem, task, str(path)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
            text=True)
    except OSError:
        return None
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"warning: {path} isn't responding; skipped it.", file=sys.stderr)
        try:
            proc.kill()  # takes effect once the mount answers; don't wait for it
            proc.stdout.close()
        except OSError:
            pass
        _ABANDONED.append(proc)  # keep a reference so it isn't reported as leaked
        return None
    if proc.returncode != 0:
        return None
    try:
        return json.loads(out)
    except ValueError:
        return None


def detect_devices() -> list[Device]:
    """Return GoPro SD cards and cameras that are currently plugged in."""
    found: dict[str, Device] = {}
    for mount, kind in _mount_points():
        checked = _probe("inspect", mount)
        if not checked:
            continue
        key, folders, is_gopro = checked
        if is_gopro and key not in found:
            found[key] = Device(mount, [Path(f) for f in folders], kind)
    return list(found.values())


def describe_device(dev: Device) -> str:
    if not dev.folders:
        return f"{dev.path}  ({dev.kind}, no photos or videos)"
    count = sum(1 for folder in dev.folders for f in _safe_iterdir(folder)
                if f.suffix.lower().lstrip(".") in FORMATS)
    return f"{dev.path}  ({dev.kind}, {count} files)"


@dataclass
class MediaFile:
    path: Path
    ext: str  # lower case, no dot
    size: int
    taken: datetime | None = None  # local time, naive; filled in by assign_dates()

    @property
    def is_photo(self) -> bool:
        return self.ext in PHOTO_FORMATS


def scan(folders: list[Path], formats: list[str]) -> list[MediaFile]:
    wanted = set(formats)
    files: list[MediaFile] = []
    for folder in folders:
        for entry in sorted(_safe_iterdir(folder), key=lambda p: p.name.upper()):
            ext = entry.suffix.lower().lstrip(".")
            if ext in wanted and entry.is_file():
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                files.append(MediaFile(entry, ext, size))
    return files


def assign_dates(files: list[MediaFile]) -> None:
    """Give every file the local date and time it was taken.

    Uses the time recorded inside the file (EXIF for photos, the MP4 header for
    videos), because the card's own file times are often off by the camera's UTC
    offset. Files with no such time (.WAV, some .THM) take it from the photo or
    video they belong to (same folder and ID); failing that, the file's time.
    """
    by_id: dict[tuple[Path, str], datetime] = {}
    for f in files:
        found = capture_time(f.path)
        if found is not None:
            f.taken = found.astimezone().replace(tzinfo=None)
            by_id.setdefault((f.path.parent, media_id(f.path.stem)), f.taken)
    for f in files:
        if f.taken is None:
            f.taken = by_id.get((f.path.parent, media_id(f.path.stem)))
        if f.taken is None:
            try:
                f.taken = datetime.fromtimestamp(f.path.stat().st_mtime)
            except (OSError, ValueError):
                f.taken = datetime(1970, 1, 1)


def chapter_info(stem: str) -> tuple[str, int] | None:
    """Return (video key, chapter number) for a GoPro video file name, else None."""
    m = CHAPTERED.match(stem)
    if m:
        return f"{m.group(1).upper()}{m.group(3)}", int(m.group(2))
    m = OLD_FIRST.match(stem)
    if m:
        return f"GOPR{m.group(1)}", 1
    m = OLD_NEXT.match(stem)
    if m:
        return f"GOPR{m.group(2)}", int(m.group(1)) + 1
    return None


def chapter_report(files: list[MediaFile]) -> tuple[dict[str, list[int]], list[str]]:
    """Group videos by recording and flag any recording with a missing chapter."""
    videos: dict[str, list[int]] = defaultdict(list)
    for f in files:
        if f.ext != "mp4":
            continue
        info = chapter_info(f.path.stem)
        if info:
            videos[info[0]].append(info[1])
    warnings = []
    for key, chapters in sorted(videos.items()):
        chapters.sort()
        missing = sorted(set(range(1, chapters[-1] + 1)) - set(chapters))
        if missing:
            warnings.append(f"{key}: chapter(s) {', '.join(map(str, missing))} not found on the card")
    return videos, warnings


# --------------------------------------------------------------------------- #
# Copying
# --------------------------------------------------------------------------- #

# For --by media: photos in one folder, everything belonging to a video in another,
# so an app like GoPro Quik can be pointed at just the videos.
PHOTO_FORMATS = {"jpg", "gpr"}


def media_folder(ext: str) -> str:
    return "Photos" if ext in PHOTO_FORMATS else "Videos"


def target_for(f: MediaFile, dest: Path, organize: str) -> Path:
    if organize == "media":
        return dest / media_folder(f.ext) / f.path.name
    if organize == "type":
        return dest / f.ext.upper() / f.path.name
    if organize == "folder":
        return dest / f.path.parent.name / f.path.name
    return dest / f.path.name


def unique_target(target: Path, source: MediaFile) -> Path:
    """Avoid overwriting a different file that happens to share the name."""
    stem, suffix = target.stem, target.suffix
    tag = source.path.parent.name  # e.g. 101GOPRO
    candidate = target.with_name(f"{stem}_{tag}{suffix}")
    n = 2
    while candidate.exists() and candidate.stat().st_size != source.size:
        candidate = target.with_name(f"{stem}_{tag}_{n}{suffix}")
        n += 1
    return candidate


# --------------------------------------------------------------------------- #
# Capture time
#
# The card's own file times can't be trusted: FAT stores them in local time with
# no time zone, and Linux (and some Macs) read them as UTC, which shifts every
# file by the camera's UTC offset. So each copy's modified time is set from the
# time recorded inside the file instead.
# --------------------------------------------------------------------------- #

def _mp4_boxes(fh, start: int, end: int):
    """Yield (type, body offset, end offset) for the MP4 boxes between start and end."""
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        header = fh.read(16)
        if len(header) < 8:
            return
        size, kind = struct.unpack(">I4s", header[:8])
        body = pos + 8
        if size == 1:
            if len(header) < 16:
                return
            size = struct.unpack(">Q", header[8:16])[0]
            body = pos + 16
        elif size == 0:
            size = end - pos
        if size < 8:
            return
        yield kind, body, pos + size
        pos += size


def _mp4_child(fh, start: int, end: int, path: list[bytes]) -> tuple[int, int] | None:
    """(body, end) of the box at `path` (e.g. [b"moov", b"udta"]) inside start..end."""
    for kind, body, box_end in _mp4_boxes(fh, start, end):
        if kind == path[0]:
            return (body, box_end) if len(path) == 1 else \
                _mp4_child(fh, body, box_end, path[1:])
    return None


def _mp4_creation_time(fh) -> datetime | None:
    """creation_time from the MP4 'moov/mvhd' box. By the spec it's UTC, and GoPro
    follows that (checked against photos taken just before and after)."""
    fh.seek(0, os.SEEK_END)
    file_end = fh.tell()
    for kind, body, end in _mp4_boxes(fh, 0, file_end):
        if kind != b"moov":
            continue
        for sub, sbody, _ in _mp4_boxes(fh, body, end):
            if sub != b"mvhd":
                continue
            fh.seek(sbody)
            data = fh.read(12)
            if len(data) < 12:
                return None
            seconds = struct.unpack(">Q", data[4:12])[0] if data[0] == 1 \
                else struct.unpack(">I", data[4:8])[0]
            if seconds == 0:
                return None
            return datetime(1904, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return None


def _tiff_original_time(fh, base: int) -> datetime | None:
    """DateTimeOriginal (+ OffsetTimeOriginal) from a TIFF/EXIF block starting at `base`."""
    fh.seek(base)
    order = fh.read(2)
    if order not in (b"II", b"MM"):
        return None
    e = "<" if order == b"II" else ">"

    def u16(off: int) -> int:
        fh.seek(base + off)
        return struct.unpack(e + "H", fh.read(2))[0]

    def u32(off: int) -> int:
        fh.seek(base + off)
        return struct.unpack(e + "I", fh.read(4))[0]

    def ifd(off: int) -> dict[int, tuple[int, int, int]]:
        entries = {}
        for i in range(u16(off)):
            entry = off + 2 + 12 * i
            fh.seek(base + entry)
            tag, typ, count = struct.unpack(e + "HHI", fh.read(8))
            entries[tag] = (typ, count, entry + 8)
        return entries

    def ascii(entry: tuple[int, int, int]) -> str:
        _typ, count, value_at = entry
        if count > 4:
            value_at = u32(value_at)
        fh.seek(base + value_at)
        return fh.read(count).split(b"\0")[0].decode("ascii", "replace").strip()

    try:
        ifd0 = ifd(u32(4))
        if 0x8769 not in ifd0:
            return None
        exif = ifd(u32(ifd0[0x8769][2]))
        if 0x9003 not in exif:
            return None
        taken = datetime.strptime(ascii(exif[0x9003]), "%Y:%m:%d %H:%M:%S")
        offset = ascii(exif[0x9011]) if 0x9011 in exif else ""
        m = re.match(r"^([+-])(\d{2}):(\d{2})$", offset)
        if m:
            delta = timedelta(hours=int(m.group(2)), minutes=int(m.group(3)))
            return taken.replace(tzinfo=timezone(-delta if m.group(1) == "-" else delta))
        return taken.astimezone()  # no offset recorded: assume this computer's time zone
    except (struct.error, ValueError, OSError):
        return None


def _jpeg_original_time(fh) -> datetime | None:
    fh.seek(0)
    if fh.read(2) != b"\xff\xd8":
        return None
    while True:
        marker = fh.read(4)
        if len(marker) < 4 or marker[0] != 0xFF or marker[1] in (0xD9, 0xDA):
            return None  # end of headers
        length = struct.unpack(">H", marker[2:])[0]
        start = fh.tell()
        if marker[1] == 0xE1 and fh.read(6) == b"Exif\0\0":
            return _tiff_original_time(fh, start + 6)
        fh.seek(start + length - 2)


def capture_time(path: Path) -> datetime | None:
    """When the photo or video was taken, from the file's own metadata, if found."""
    ext = path.suffix.lower()
    try:
        with open(path, "rb") as fh:
            if ext in (".mp4", ".lrv"):
                found = _mp4_creation_time(fh)
            elif ext in (".jpg", ".thm"):
                found = _jpeg_original_time(fh)
            elif ext == ".gpr":  # GoPro RAW is a TIFF/DNG file
                found = _tiff_original_time(fh, 0)
            else:
                return None
    except OSError:
        return None
    if found and found.year >= 2005:  # an unset camera clock gives a bogus early date
        return found
    return None


# Some GoPros (seen on the 2024 "HERO", firmware H24.03) write only the year into
# the CDAT ("creation date") field of the GPMF metadata in moov/udta, e.g. 2026
# instead of a Unix timestamp. Current exiftool reads CDAT as CreationDate in Unix
# seconds, so 2026 becomes 1970-01-01 00:33:46, and apps that trust CreationDate
# (Immich does) date the video 1970. GPMF entry: 'CDAT' 'J'(uint64) size 8 count 1.
_CDAT_ENTRY = b"CDATJ\x08\x00\x01"
_YEAR_2000 = 946684800  # any CDAT below this can't be a real Unix timestamp


def fix_gopro_cdat(path: Path, dry_run: bool = False) -> str | None:
    """Overwrite a bogus GoPro CDAT in `path` (in place, same size) with the
    recording time from the MP4 header. Returns a short description of the
    change, or None if there was nothing to fix. Only ever call on a copy."""
    try:
        with open(path, "rb" if dry_run else "r+b") as fh:
            fh.seek(0, os.SEEK_END)
            gpmf = _mp4_child(fh, 0, fh.tell(), [b"moov", b"udta", b"GPMF"])
            if gpmf is None:
                return None
            body, end = gpmf
            fh.seek(body)
            data = fh.read(end - body)
            at = data.find(_CDAT_ENTRY)
            if at < 0 or data.find(_CDAT_ENTRY, at + 1) >= 0:
                return None  # missing, or ambiguous: leave alone
            value_at = body + at + len(_CDAT_ENTRY)
            old = struct.unpack(">Q", data[at + len(_CDAT_ENTRY):at + len(_CDAT_ENTRY) + 8])[0]
            if old >= _YEAR_2000:
                return None  # looks like a real timestamp already
            taken = _mp4_creation_time(fh)
            if taken is None:
                return None
            if not dry_run:
                fh.seek(value_at)
                fh.write(struct.pack(">Q", int(taken.timestamp())))
            return f"CDAT {old} -> {taken.astimezone():%Y-%m-%d %H:%M:%S}"
    except (OSError, struct.error):
        return None


def apply_capture_time(src: Path, dst: Path) -> bool:
    """Set dst's modified time to src's capture time. Returns True if it was found."""
    taken = capture_time(src)
    if taken is None:
        return False
    stamp = taken.timestamp()
    os.utime(dst, (stamp, stamp))
    return True


def fix_dates(folder: Path, dry_run: bool) -> int:
    """Re-date already-copied GoPro files in `folder` (recursively) from their metadata,
    and repair the bogus CDAT creation date some GoPro videos carry."""
    fixed = unchanged = missing = cdat_fixed = 0
    for path in sorted(folder.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in (".mp4", ".jpg", ".gpr", ".lrv", ".thm"):
            continue
        if path.suffix.lower() == ".mp4":
            change = fix_gopro_cdat(path, dry_run)
            if change:
                print(f"  {path.name}: {change}")
                cdat_fixed += 1
        taken = capture_time(path)
        if taken is None:
            missing += 1
            print(f"  {path.name}: no capture time recorded, left as is")
            continue
        current = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
        if abs(current.timestamp() - taken.timestamp()) < 2:
            unchanged += 1
            continue
        when = taken.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        shift = (taken.timestamp() - current.timestamp()) / 3600
        print(f"  {path.name}: {current:%Y-%m-%d %H:%M:%S} -> {when}  ({shift:+.1f} h)")
        if not dry_run:
            os.utime(path, (taken.timestamp(), taken.timestamp()))
        fixed += 1
    verb = "Would fix" if dry_run else "Fixed"
    print(f"\n{verb} the modified time of {fixed} file(s); {unchanged} already right; "
          f"{missing} without a capture time.")
    print(f"{verb} the embedded creation date (CDAT) of {cdat_fixed} video(s).")
    return 0


# --------------------------------------------------------------------------- #
# Live progress: one line for the current file, one for the whole copy
# --------------------------------------------------------------------------- #

def _enable_ansi() -> bool:
    """Turn on escape-code support in the Windows console; True if it's usable."""
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # stdout
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))  # VT processing
    except Exception:
        return False


def _duration(seconds: float) -> str:
    seconds = int(seconds)
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class Progress:
    """Two live lines under the log: the file being copied and the copy as a whole."""

    def __init__(self, total_files: int, total_bytes: int):
        self.total_files = total_files
        self.total_bytes = total_bytes
        self.files_done = 0
        self.bytes_done = 0  # finished files, including ones skipped as already there
        self.copied = 0  # bytes actually transferred, for the speed
        self.started = time.monotonic()
        self.shown = 0  # lines currently drawn
        self.last_draw = 0.0
        self.enabled = sys.stdout.isatty() and _enable_ansi()
        try:
            "█░".encode(sys.stdout.encoding or "ascii")
            self.full, self.empty = "█", "░"
        except (UnicodeEncodeError, LookupError):
            self.full, self.empty = "#", "-"

    def _bar(self, fraction: float, width: int) -> str:
        filled = int(round(max(0.0, min(1.0, fraction)) * width))
        return self.full * filled + self.empty * (width - filled)

    def clear(self) -> None:
        if self.enabled and self.shown:
            sys.stdout.write("\x1b[2K\x1b[1A" * (self.shown - 1) + "\x1b[2K\r")
            sys.stdout.flush()
            self.shown = 0

    def log(self, line: str) -> None:
        """Print a permanent line above the progress display."""
        self.clear()
        print(line, flush=True)

    def update(self, name: str, file_done: int, file_size: int, force: bool = False) -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        if not force and now - self.last_draw < 0.1:
            return
        self.last_draw = now
        cols = max(40, shutil.get_terminal_size().columns - 1)
        bar_width = max(10, min(30, cols - 62))

        file_frac = file_done / file_size if file_size else 1.0
        if len(name) > 22:
            name = name[:21] + "…" if self.full == "█" else name[:19] + "..."
        line1 = (f"  {name:<22} {self._bar(file_frac, bar_width)} {file_frac * 100:3.0f}%  "
                 f"{human_size(file_done)} / {human_size(file_size)}")

        done = self.bytes_done + file_done
        total_frac = done / self.total_bytes if self.total_bytes else 1.0
        elapsed = now - self.started
        speed = (self.copied + file_done) / elapsed if elapsed > 0.5 else 0.0
        eta = f"ETA {_duration((self.total_bytes - done) / speed)}" if speed > 0 else "ETA --:--"
        count = f"Total {self.files_done + 1}/{self.total_files}"
        line2 = (f"  {count:<22} {self._bar(total_frac, bar_width)} {total_frac * 100:3.0f}%  "
                 f"{human_size(done)} / {human_size(self.total_bytes)}  "
                 f"{human_size(speed) + '/s' if speed else '-- MB/s'}  {eta}")

        self.clear()
        sys.stdout.write(line1[:cols] + "\n" + line2[:cols])
        sys.stdout.flush()
        self.shown = 2

    def finish_file(self, size: int, transferred: bool) -> None:
        self.files_done += 1
        self.bytes_done += size
        if transferred:
            self.copied += size


def copy_with_progress(src: Path, dst: Path, size: int, label: str,
                       progress: Progress | None = None) -> None:
    tmp = dst.with_name(dst.name + ".part")
    chunk = 8 * 1024 * 1024
    done = 0
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            while True:
                buf = fin.read(chunk)
                if not buf:
                    break
                fout.write(buf)
                done += len(buf)
                if progress:
                    progress.update(src.name, done, size)
        if src.suffix.lower() == ".mp4":
            fix_gopro_cdat(tmp)  # the copy, never the card
        shutil.copystat(src, tmp)
        apply_capture_time(src, tmp)  # the card's file times are often off by hours
        os.replace(tmp, dst)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def copy_files(files: list[MediaFile], dest: Path, organize: str, overwrite: bool,
               dry_run: bool) -> tuple[int, int, int, list[tuple[MediaFile, Path]]]:
    """Copy files; also return (file, destination) for every file now safely in dest."""
    copied = skipped = failed = 0
    safe: list[tuple[MediaFile, Path]] = []
    total = len(files)
    width = len(str(total))
    progress = Progress(total, sum(f.size for f in files)) if not dry_run else None
    log = progress.log if progress else print
    try:
        for i, f in enumerate(files, 1):
            target = target_for(f, dest, organize)
            label = f"[{i:>{width}}/{total}] {f.path.parent.name}/{f.path.name}"

            if target.exists() and not overwrite:
                skipped_as = None
                if target.stat().st_size == f.size:
                    skipped_as = ""
                else:
                    target = unique_target(target, f)
                    if target.exists():  # same-size copy under the renamed name
                        skipped_as = f" as {target.name}"
                if skipped_as is not None:
                    log(f"  {label}  already there{skipped_as}, skipped")
                    skipped += 1
                    safe.append((f, target))
                    if progress:
                        progress.finish_file(f.size, transferred=False)
                    continue

            if dry_run:
                print(f"  {label}  -> {target}  ({human_size(f.size)})")
                copied += 1
                safe.append((f, target))
                continue

            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                progress.update(f.path.name, 0, f.size, force=True)
                copy_with_progress(f.path, target, f.size, label, progress)
                progress.finish_file(f.size, transferred=True)
                log(f"  {label}  copied ({human_size(f.size)})")
                copied += 1
                safe.append((f, target))
            except KeyboardInterrupt:
                raise
            except OSError as e:
                progress.finish_file(f.size, transferred=False)
                progress.clear()
                print(f"  {label}  FAILED: {e}", file=sys.stderr)
                failed += 1
    finally:
        if progress:
            progress.clear()
            elapsed = time.monotonic() - progress.started
            if progress.copied and elapsed > 0:
                print(f"  {human_size(progress.copied)} in {_duration(elapsed)} "
                      f"({human_size(progress.copied / elapsed)}/s)")
    return copied, skipped, failed, safe


# --------------------------------------------------------------------------- #
# Clearing the card after a copy
# --------------------------------------------------------------------------- #

def media_id(stem: str) -> str:
    """The shared ID of a capture and its companions.

    GX010058.MP4, GL010058.LRV and GX010058.THM all share "010058" (the prefix
    letter differs for the preview). Older cameras give companions the very same
    stem (GOPR0015.MP4 / GOPR0015.LRV / GOPR0015.THM), as do photos.
    """
    stem = stem.upper()
    if re.match(r"^G[A-Z]\d{6}$", stem):
        return stem[2:]
    return stem


@dataclass
class ClearPlan:
    delete: list  # Paths on the card that are safe to delete
    kept: list  # full-quality files sharing an ID that were NOT copied: left alone
    unverified: list  # copied files whose copy no longer matches: left alone


def plan_clear(safe: list[tuple[MediaFile, Path]], folders: list[Path],
               formats: list[str], dry_run: bool) -> ClearPlan:
    """Work out what can be deleted from the card.

    Deleted: every file that is now in the destination (checked again here),
    plus the .LRV/.THM previews that belong to it. Never deleted: a file that
    failed to copy, or a full-quality file of a format that wasn't selected.
    """
    plan = ClearPlan([], [], [])
    verified_ids: set[tuple[Path, str]] = set()
    verified_paths: set[Path] = set()
    for f, target in safe:
        try:
            ok = dry_run or (target.is_file() and target.stat().st_size == f.size)
        except OSError:
            ok = False
        if ok:
            plan.delete.append(f.path)
            verified_paths.add(f.path)
            verified_ids.add((f.path.parent, media_id(f.path.stem)))
        else:
            plan.unverified.append(f.path)

    for folder in folders:
        for entry in sorted(_safe_iterdir(folder), key=lambda p: p.name.upper()):
            if entry in verified_paths or not entry.is_file():
                continue
            if (folder, media_id(entry.stem)) not in verified_ids:
                continue
            ext = entry.suffix.lower().lstrip(".")
            if ext in EXTRA_FORMATS and ext not in formats:
                plan.delete.append(entry)  # preview of something we copied
            elif ext in ALL_FORMATS:
                plan.kept.append(entry)  # e.g. a .GPR when only .JPG was chosen
    return plan


def clear_card(paths: list[Path]) -> tuple[int, int]:
    removed = errors = 0
    for path in paths:
        try:
            path.unlink()
            removed += 1
        except OSError as e:
            print(f"  could not delete {path}: {e}", file=sys.stderr)
            errors += 1
    return removed, errors


# --------------------------------------------------------------------------- #
# Choosing dates
#
# A date selection is a list of inclusive (start, end) ranges; None means all.
# --------------------------------------------------------------------------- #

DATE_HELP = ("Dates can be 2024-12-25, 12-25 (this year), today, yesterday, or 3d (3 days ago).")


def parse_date(text: str, today: date | None = None) -> date:
    today = today or date.today()
    t = text.strip().lower()
    if t == "today":
        return today
    if t == "yesterday":
        return today - timedelta(days=1)
    m = re.fullmatch(r"(\d+)\s*d(?:ays?)?(?:\s*ago)?", t)
    if m:
        return today - timedelta(days=int(m.group(1)))
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", t)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})", t)
    if m:
        return date(today.year, int(m.group(1)), int(m.group(2)))
    raise ValueError(f"'{text}' isn't a date I understand. {DATE_HELP}")


def parse_date_spec(spec: str, today: date | None = None) -> list[tuple[date, date]] | None:
    """'all' | '2024-12-25' | '2024-12-20..2024-12-25' | '2024-12-20..' | '..2024-12-25'
    | '2024-12' | '2024' | 'last 7', several separated by commas."""
    today = today or date.today()
    ranges: list[tuple[date, date]] = []
    for part in spec.split(","):
        p = part.strip().lower()
        if not p:
            continue
        if p in ("all", "everything", "*"):
            return None
        m = re.fullmatch(r"last\s*(\d+)(?:\s*days?)?", p)
        if m:
            ranges.append((today - timedelta(days=int(m.group(1)) - 1), today))
            continue
        if ".." in p or " to " in p:
            a, b = re.split(r"\.\.|\s+to\s+", p, maxsplit=1)
            start = parse_date(a, today) if a.strip() else date.min
            end = parse_date(b, today) if b.strip() else today
            if start > end:
                start, end = end, start
            ranges.append((start, end))
            continue
        m = re.fullmatch(r"(\d{4})[-/](\d{1,2})", p)
        if m and int(m.group(2)) <= 12:
            y, mo = int(m.group(1)), int(m.group(2))
            nxt = date(y + (mo == 12), mo % 12 + 1, 1)
            ranges.append((date(y, mo, 1), nxt - timedelta(days=1)))
            continue
        if re.fullmatch(r"\d{4}", p):
            ranges.append((date(int(p), 1, 1), date(int(p), 12, 31)))
            continue
        d = parse_date(p, today)
        ranges.append((d, d))
    if not ranges:
        raise ValueError("no dates given")
    return ranges


def in_ranges(day: date, ranges: list[tuple[date, date]] | None) -> bool:
    return ranges is None or any(a <= day <= b for a, b in ranges)


def describe_ranges(ranges: list[tuple[date, date]] | None) -> str:
    if ranges is None:
        return "all dates"
    out = []
    for a, b in ranges:
        if a == b:
            out.append(f"{a}")
        elif a == date.min:
            out.append(f"up to {b}")
        elif b == date.today():
            out.append(f"{a} up to today")
        else:
            out.append(f"{a} to {b}")
    return ", ".join(out)


def show_date_overview(files: list[MediaFile]) -> None:
    by_month = Counter(f.taken.strftime("%Y-%m") for f in files)
    by_day = Counter(f.taken.date() for f in files)
    months = sorted(by_month)
    print(f"\nFiles by month ({months[0]} to {months[-1]}):")
    shown = months[-12:]
    if len(months) > len(shown):
        older = sum(by_month[m] for m in months[:-12])
        print(f"  ... {len(months) - len(shown)} older months, {older} files")
    for m in shown:
        days = sum(1 for d in by_day if d.strftime("%Y-%m") == m)
        print(f"  {m}  {by_month[m]:>6} files on {days:>2} day(s)")
    recent = sorted(by_day)[-10:]
    print("Most recent days: " + ", ".join(f"{d} ({by_day[d]})" for d in reversed(recent)))


# --------------------------------------------------------------------------- #
# Full-screen calendar date picker (curses: built in on Linux and macOS; on
# Windows only with `pip install windows-curses`, otherwise the typed menu is used)
# --------------------------------------------------------------------------- #

try:
    import curses
except ImportError:  # pragma: no cover
    curses = None  # type: ignore[assignment]

CELL = 6  # width of one day in the calendar
TYPE_INSTEAD = object()  # the picker's result when the user wants the typed menu
KEEP_GOING = object()  # what handle() returns for a key that doesn't end the picker


def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    m += 1
    last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
    return date(y, m, min(d.day, last))


class DatePicker:
    """The state and key handling of the calendar; draw() renders it with curses."""

    HOURS_KEYS = [
        ("arrows", "move"), ("n/p", "next/prev hour with files"), ("Space", "pick hour"),
        ("v", "range"), ("t", "here to midnight"), ("a or c", "whole day"),
        ("Tab", "back to dates"), ("Enter", "done"), ("q", "type instead"),
    ]
    HELP = [
        ("arrows", "move"), ("[ ] or PgUp/PgDn", "month"), ("n/p", "next/prev day with files"),
        ("Space", "pick day"), ("v", "range"), ("m", "whole month"), ("t", "here to today"),
        ("a", "all"), ("c", "clear"), ("Enter", "done"), ("q", "type dates instead"),
    ]

    def __init__(self, files: list[MediaFile], today: date | None = None, with_hours: bool = True):
        self.today = today or date.today()
        self.info: dict[date, list[int]] = {}  # day -> [photos, videos, bytes]
        self.by_hour: dict[tuple[date, int], list[int]] = {}  # (day, hour) -> the same
        for f, start in zip(files, start_times(files)):
            day = f.taken.date()
            for entry in (self.info.setdefault(day, [0, 0, 0]),
                          self.by_hour.setdefault((day, start.hour), [0, 0, 0])):
                entry[0 if f.is_photo else 1] += 1
                entry[2] += f.size
        self.days = sorted(self.info)
        self.index = {d: i for i, d in enumerate(self.days)}
        self.cursor = self.days[-1]
        self.lowest = self.days[0].replace(day=1)
        self.highest = max(self.today, self.days[-1])
        self.selected: set[date] = set()
        self.anchor: date | None = None
        self.message = ""
        self.cells: list[tuple[int, int, date]] = []  # (y, x, day) for mouse clicks
        self.month_rows: dict[int, date] = {}  # y -> month, for clicks in the month list
        # Hours of the day, applied to every chosen day. None chosen means the whole day.
        self.with_hours = with_hours
        self.hours_shown = with_hours  # draw() clears it when the window has no room
        self.hours: set[int] = set()
        self.hour_cursor = 0
        self.hour_anchor: int | None = None
        self.hour_cols = 6
        self.hour_cells: list[tuple[int, int, int, int, int]] = []  # (y, x, height, width, hour)
        self.in_hours = False  # whether the keys act on the hours or on the calendar
        if len(self.days) == 1:  # only the hours are left to choose
            self.selected.add(self.days[0])
            if with_hours:
                self.enter_hours()

    # ---- selection ----

    def file_days(self, a: date, b: date) -> list[date]:
        a, b = min(a, b), max(a, b)
        return [d for d in self.days if a <= d <= b]

    def toggle(self, days: list[date], what: str) -> None:
        if not days:
            self.message = f"No photos or videos {what}."
        elif all(d in self.selected for d in days):
            self.selected.difference_update(days)
        else:
            self.selected.update(days)

    def month_days(self, d: date) -> list[date]:
        return [x for x in self.days if (x.year, x.month) == (d.year, d.month)]

    def totals(self, days) -> tuple[int, int]:
        """Number of files and bytes on `days`, ignoring the chosen hours."""
        days = [d for d in days if d in self.info]
        return (sum(self.info[d][0] + self.info[d][1] for d in days),
                sum(self.info[d][2] for d in days))

    def chosen_totals(self, days) -> tuple[int, int]:
        """The same, counting only the chosen hours."""
        if not self.hours:
            return self.totals(days)
        found = [self.by_hour[d, h] for d in days for h in self.hours if (d, h) in self.by_hour]
        return sum(e[0] + e[1] for e in found), sum(e[2] for e in found)

    def hour_info(self, hour: int) -> list[int]:
        """[photos, videos, bytes] in this hour on the chosen days, or the cursor's day if none."""
        found = [self.by_hour[d, hour] for d in (self.selected or {self.cursor})
                 if (d, hour) in self.by_hour]
        return [sum(e[i] for e in found) for i in range(3)]

    def hour_ranges(self) -> list[tuple[int, int]] | None:
        """The chosen hours as an hour selection; neighbouring hours merge into one range."""
        if len(self.hours) in (0, 24):
            return None
        out: list[tuple[int, int]] = []
        for h in sorted(self.hours):
            if out and out[-1][1] == h * 60:
                out[-1] = (out[-1][0], h * 60 + 60)
            else:
                out.append((h * 60, h * 60 + 60))
        return out

    def ranges(self) -> list[tuple[date, date]] | None:
        """The selection as date ranges; neighbouring file days merge into one range."""
        picked = sorted(d for d in self.selected if d in self.info)
        if len(picked) == len(self.days):
            return None
        out: list[tuple[date, date]] = []
        for d in picked:
            if out and self.index[d] == self.index[out[-1][1]] + 1:
                out[-1] = (out[-1][0], d)
            else:
                out.append((d, d))
        return out

    # ---- keys ----

    def move(self, d: date) -> None:
        self.cursor = min(max(d, self.lowest), self.highest)

    def handle(self, key) -> object:
        """Process one key. Returns KEEP_GOING, TYPE_INSTEAD, or the result: (dates, hours)."""
        self.message = ""
        k = chr(key) if isinstance(key, int) and 0 <= key < 256 else key
        c = curses
        if k == "\t" or key == c.KEY_BTAB:
            if self.in_hours:
                self.leave_hours()
            elif self.hours_shown:
                self.enter_hours()
            elif self.with_hours:
                self.message = "Make the window bigger to choose hours here."
        elif self.in_hours and k not in ("\n", "\r", "q", "Q") and key != c.KEY_ENTER:
            self.handle_hours(key, k)
        elif key in (c.KEY_LEFT,) or k == "h":
            self.move(self.cursor - timedelta(days=1))
        elif key in (c.KEY_RIGHT,) or k == "l":
            self.move(self.cursor + timedelta(days=1))
        elif key in (c.KEY_UP,) or k == "k":
            self.move(self.cursor - timedelta(days=7))
        elif key in (c.KEY_DOWN,) or k == "j":
            self.move(self.cursor + timedelta(days=7))
        elif key == c.KEY_PPAGE or k == "[":
            self.move(_add_months(self.cursor, -1))
        elif key == c.KEY_NPAGE or k == "]":
            self.move(_add_months(self.cursor, 1))
        elif key == c.KEY_HOME:
            self.move(self.days[0])
        elif key == c.KEY_END:
            self.move(self.days[-1])
        elif k in ("n", "p"):
            later = k == "n"
            options = [d for d in self.days if (d > self.cursor if later else d < self.cursor)]
            if options:
                self.move(options[0] if later else options[-1])
            else:
                self.message = f"No {'later' if later else 'earlier'} days with files."
        elif k == " ":
            if self.anchor:
                self.commit_range()
            else:
                self.toggle(self.file_days(self.cursor, self.cursor), f"on {self.cursor}")
        elif k == "v":
            if self.anchor:
                self.commit_range()
            else:
                self.anchor = self.cursor
                self.message = "Move to the other end of the range, then press v or Space."
        elif k == "\x1b":
            self.anchor = None
        elif k == "m":
            self.toggle(self.month_days(self.cursor), f"in {self.cursor:%B %Y}")
        elif k == "t":
            self.toggle(self.file_days(self.cursor, self.highest), f"from {self.cursor} on")
        elif k == "a":
            self.toggle(list(self.days), "")
        elif k == "c":
            self.selected.clear()
            self.anchor = None
        elif k in ("\n", "\r") or key == c.KEY_ENTER:
            if self.anchor:
                self.commit_range()
            if self.hour_anchor is not None:
                self.commit_hours()
            if not any(d in self.info for d in self.selected):
                self.message = "Nothing selected yet: press Space on a day, or a for all."
                return KEEP_GOING
            if not self.chosen_totals(self.selected)[0]:
                self.message = "No photos or videos in those hours on the chosen dates."
                return KEEP_GOING
            return self.ranges(), self.hour_ranges()
        elif k in ("q", "Q"):
            return TYPE_INSTEAD
        return KEEP_GOING

    def enter_hours(self) -> None:
        if self.anchor:
            self.commit_range()
        self.in_hours = True
        if not any(self.hour_info(self.hour_cursor)):
            self.hour_cursor = next((h for h in range(24) if any(self.hour_info(h))),
                                    self.hour_cursor)

    def leave_hours(self) -> None:
        self.in_hours = False
        self.hour_anchor = None

    def handle_hours(self, key, k) -> None:
        """Process a key pressed while in the hours, other than Tab, Enter and q."""
        c = curses
        steps = {c.KEY_LEFT: -1, "h": -1, c.KEY_RIGHT: 1, "l": 1,
                 c.KEY_UP: -self.hour_cols, "k": -self.hour_cols,
                 c.KEY_DOWN: self.hour_cols, "j": self.hour_cols}
        step = steps.get(key) or steps.get(k)
        if step:
            if 0 <= self.hour_cursor + step < 24:
                self.hour_cursor += step
        elif key == c.KEY_HOME:
            self.hour_cursor = 0
        elif key == c.KEY_END:
            self.hour_cursor = 23
        elif k in ("n", "p"):
            later = range(self.hour_cursor + 1, 24)
            earlier = range(self.hour_cursor - 1, -1, -1)
            found = next((h for h in (later if k == "n" else earlier) if any(self.hour_info(h))),
                         None)
            if found is None:
                self.message = f"No {'later' if k == 'n' else 'earlier'} hours with files."
            else:
                self.hour_cursor = found
        elif k in (" ", "v") and self.hour_anchor is not None:
            self.commit_hours()
        elif k == " ":
            self.toggle_hours({self.hour_cursor})
        elif k == "v":
            self.hour_anchor = self.hour_cursor
        elif k == "t":
            self.toggle_hours(set(range(self.hour_cursor, 24)))
        elif k in ("a", "c"):
            self.hours.clear()
            self.hour_anchor = None
        elif k == "\x1b":
            if self.hour_anchor is None:
                self.leave_hours()
            self.hour_anchor = None

    def toggle_hours(self, hours: set[int]) -> None:
        if hours <= self.hours:
            self.hours -= hours
            return
        self.hours |= hours
        if not self.selected and self.cursor in self.info:
            self.selected.add(self.cursor)  # the hours shown were this day's

    def commit_hours(self) -> None:
        a, b = sorted((self.hour_anchor, self.hour_cursor))
        self.hour_anchor = None
        self.toggle_hours(set(range(a, b + 1)) - self.hours)  # a range only ever adds

    def commit_range(self) -> None:
        a, b = sorted((self.anchor, self.cursor))
        self.anchor = None
        days = self.file_days(a, b)
        if days:
            self.selected.update(days)
        else:
            self.message = f"No photos or videos from {a} to {b}."

    def click(self, y: int, x: int, button_state: int) -> object:
        if button_state & getattr(curses, "BUTTON4_PRESSED", 0):
            self.move(_add_months(self.cursor, -1))
            return KEEP_GOING
        if button_state & getattr(curses, "BUTTON5_PRESSED", 0):
            self.move(_add_months(self.cursor, 1))
            return KEEP_GOING
        for cy, cx, height, width, hour in self.hour_cells:
            if cy <= y < cy + height and cx <= x < cx + width:
                if self.in_hours and hour == self.hour_cursor:
                    return self.handle(ord(" "))
                if not self.in_hours:
                    self.enter_hours()
                self.hour_cursor = hour
                return KEEP_GOING
        if y in self.month_rows and x < 28:
            self.leave_hours()
            target = self.month_rows[y]
            self.move(self.month_days(target)[-1])
            return KEEP_GOING
        for cy, cx, d in self.cells:
            if cy <= y <= cy + 1 and cx <= x < cx + CELL:
                self.leave_hours()
                if d == self.cursor:
                    return self.handle(ord(" "))
                self.move(d)
        return KEEP_GOING

    # ---- drawing ----

    def draw(self, scr, colors: dict[str, int]) -> None:
        import calendar
        scr.erase()
        h, w = scr.getmaxyx()

        def put(y: int, x: int, text: str, attr: int = 0) -> None:
            if 0 <= y < h and x < w - 1:
                try:
                    scr.addstr(y, x, text[: w - 1 - x], attr)
                except curses.error:
                    pass

        # Key help, wrapped to the window width.
        help_lines, line = [], ""
        keys = self.HOURS_KEYS if self.in_hours else self.HELP
        if self.with_hours and not self.in_hours:
            keys = keys[:-2] + [("Tab", "choose hours")] + keys[-2:]
        for key, text in keys:
            item = f"{key}: {text}   "
            if line and len(line) + len(item) > w - 2:
                help_lines.append(line)
                line = ""
            line += item
        help_lines.append(line)
        needed = 20 + len(help_lines)
        self.hour_cells = []
        if h < needed or w < 7 * CELL + 2:
            self.hours_shown = False
            self.leave_hours()
            put(0, 0, "Window too small for the calendar.")
            put(1, 0, f"Now {w}x{h}, needs {7 * CELL + 2}x{max(needed, 23)}.")
            put(2, 0, "Make it bigger, or press q to type dates.")
            return

        # The hours go right of the calendar, else under the month list, else under the calendar.
        month_list = w >= 30 + 7 * CELL + 2
        beside = self.with_hours and w >= 30 + 7 * CELL + 3 + 4 * CELL + 1
        below_months = self.with_hours and month_list and not beside
        below_calendar = self.with_hours and not month_list and h >= needed + 4
        self.hours_shown = beside or below_months or below_calendar
        if not self.hours_shown and self.in_hours:
            self.leave_hours()

        put(0, 1, f"Choose the dates {'and hours ' if self.hours_shown else ''}to copy",
            curses.A_BOLD)
        # A key drawn in the same styles as the calendar.
        wide = w >= 72
        x = 1
        for text, attr in (("Key: ", curses.A_DIM), ("17", colors["files"] | curses.A_BOLD),
                           (" date with files   " if wide else " date  ", curses.A_DIM),
                           ("(3)", colors["count"]),
                           (" photos+videos that day   " if wide else " files  ", curses.A_DIM),
                           (" 17 ", colors["selected"] | curses.A_BOLD), (" chosen", curses.A_DIM)):
            put(1, x, text, attr)
            x += len(text)

        # Month list on the left, when there's room.
        cal_x = 2
        self.month_rows = {}
        if month_list:
            cal_x = 30
            months = sorted({d.replace(day=1) for d in self.days})
            cur = self.cursor.replace(day=1)
            rows = 8 if below_months else 13
            put(2, 1, "Month      files  chosen", curses.A_UNDERLINE)
            at = next((i for i, m in enumerate(months) if m >= cur), len(months) - 1)
            start = max(0, min(at - rows // 2, len(months) - rows))
            for i, m in enumerate(months[start:start + rows]):
                y = 3 + i
                total, _ = self.totals(self.month_days(m))
                chosen, _ = self.chosen_totals(d for d in self.month_days(m) if d in self.selected)
                attr = curses.A_REVERSE if m == cur else 0
                put(y, 1, f"{m:%Y-%m}  {total:>9}  {chosen or '':>6} ", attr)
                self.month_rows[y] = m
            if start > 0:
                put(2, 25, "^", curses.A_DIM)
            if start + rows < len(months):
                put(3 + rows, 1, f"  ...{len(months) - start - rows} later months", curses.A_DIM)

        # The calendar.
        y0 = 2
        put(y0, cal_x, f"{self.cursor:%B %Y}".center(7 * CELL), curses.A_BOLD)
        put(y0 + 1, cal_x, "".join(d.center(CELL) for d in ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")),
            curses.A_UNDERLINE)
        lo, hi = sorted((self.anchor, self.cursor)) if self.anchor else (None, None)
        self.cells = []
        weeks = calendar.Calendar(0).monthdatescalendar(self.cursor.year, self.cursor.month)
        for wi, week in enumerate(weeks):
            y = y0 + 2 + wi * 2
            for di, d in enumerate(week):
                x = cal_x + di * CELL
                if d.month != self.cursor.month:
                    continue
                self.cells.append((y, x, d))
                count = sum(self.info[d][:2]) if d in self.info else 0
                # The date is bold; the count is in (parentheses) in a lighter style.
                if lo and lo <= d <= hi:
                    day_attr, count_attr = colors["range"] | curses.A_BOLD, colors["range"]
                elif count and d in self.selected:
                    day_attr, count_attr = colors["selected"] | curses.A_BOLD, colors["selected"]
                elif count:
                    day_attr, count_attr = colors["files"] | curses.A_BOLD, colors["count"]
                else:
                    day_attr = count_attr = curses.A_DIM
                number = f"[{d.day:>2}]" if d == self.cursor else f"{d.day:>2}"
                if d == self.today:
                    day_attr |= curses.A_UNDERLINE
                put(y, x, number.center(CELL), day_attr)
                shown = "" if not count else f"({count})" if count < 1000 else f"({count // 1000}k)"
                put(y + 1, x, shown.center(CELL), count_attr)

        # The hours.
        if beside:
            self.draw_hours(put, colors, y0, cal_x + 7 * CELL + 3, cols=4, width=CELL, counts=True)
        elif below_months:
            self.draw_hours(put, colors, 12, 1, cols=6, width=4)
        elif below_calendar:
            self.draw_hours(put, colors, y0 + 15, cal_x, cols=12, width=3)

        # Status lines.
        y = y0 + 2 + 12 + 1 + (4 if below_calendar else 0)
        if self.in_hours:
            p, v, size = self.hour_info(self.hour_cursor)
            n = len(self.selected)
            where = f"{next(iter(self.selected), self.cursor):%d %b}" if n < 2 else f"{n} days"
            put(y, 1, f"{self.hour_cursor:02d}:00-{self.hour_cursor:02d}:59, {where}: "
                      f"{p} photo{'s' * (p != 1)}, {v} video{'s' * (v != 1)}, {human_size(size)}")
            day_text = ""
        elif self.cursor in self.info:
            p, v, size = self.info[self.cursor]
            state = "  (selected)" if self.cursor in self.selected else ""
            day_text = f"{p} photo{'s' * (p != 1)}, {v} video{'s' * (v != 1)}, {human_size(size)}{state}"
        else:
            day_text = "no photos or videos"
        if not self.in_hours:
            put(y, 1, f"{self.cursor:%a %d %b %Y}: {day_text}")
        n_files, n_bytes = self.chosen_totals(self.selected)
        n_days = sum(1 for d in self.selected if d in self.info)
        summary = (f"Chosen: {n_files} files ({human_size(n_bytes)}) on {n_days} day(s)"
                   if n_files or n_days else "Chosen: nothing yet")
        if self.hours:
            summary += f", {describe_hours(self.hour_ranges())}"
        put(y + 1, 1, summary, curses.A_BOLD)
        if self.message:
            put(y + 2, 1, self.message, colors["message"])
        elif self.anchor:
            put(y + 2, 1, f"Range from {self.anchor}: move, then v or Space to pick it, "
                          "Esc to cancel", colors["message"])
        elif self.hour_anchor is not None:
            put(y + 2, 1, f"Hours from {self.hour_anchor:02d}:00: move, then v or Space to pick "
                          "them, Esc to cancel", colors["message"])
        for i, text in enumerate(help_lines):
            put(y + 3 + i, 1, text, curses.A_DIM)

    def draw_hours(self, put, colors: dict[str, int], y0: int, x0: int, cols: int, width: int,
                   counts: bool = False) -> None:
        """The 24 hours as a grid, with the number of files under each if `counts`."""
        self.hour_cols = cols
        height = 2 if counts else 1
        title = "Hours" if self.hours else "Hours: whole day"
        put(y0, x0, title.center(cols * width) if counts else title.ljust(cols * width),
            curses.A_BOLD | (curses.A_REVERSE if self.in_hours else curses.A_UNDERLINE))
        lo = hi = -1
        if self.hour_anchor is not None:
            lo, hi = sorted((self.hour_anchor, self.hour_cursor))
        for hour in range(24):
            y = y0 + (2 if counts else 1) + hour // cols * height
            x = x0 + hour % cols * width
            self.hour_cells.append((y, x, height, width, hour))
            count = sum(self.hour_info(hour)[:2])
            if lo <= hour <= hi:
                attr = count_attr = colors["range"]
            elif hour in self.hours:
                attr = count_attr = colors["selected"]
            elif count:
                attr, count_attr = colors["files"], colors["count"]
            else:
                attr = count_attr = curses.A_DIM
            if count:
                attr |= curses.A_BOLD
            text = f"{hour:02d}"
            if self.in_hours and hour == self.hour_cursor:
                attr |= curses.A_REVERSE if width < 4 else 0
                text = f"[{text}]" if width >= 4 else text
            put(y, x, text.center(width), attr)
            if counts:
                shown = "" if not count else f"({count})" if count < 1000 else f"({count // 1000}k)"
                put(y + 1, x, shown.center(width), count_attr)


def _run_picker(scr, picker: DatePicker) -> object:
    curses.curs_set(0)
    scr.keypad(True)
    colors = {"files": curses.A_BOLD, "count": curses.A_DIM, "selected": curses.A_REVERSE,
              "range": curses.A_STANDOUT, "message": curses.A_BOLD}
    if curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        curses.init_pair(1, curses.COLOR_GREEN, bg)
        curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_GREEN)
        curses.init_pair(3, curses.COLOR_BLACK, curses.COLOR_YELLOW)
        curses.init_pair(4, curses.COLOR_YELLOW, bg)
        curses.init_pair(5, curses.COLOR_CYAN, bg)
        colors = {"files": curses.color_pair(1), "count": curses.color_pair(5),
                  "selected": curses.color_pair(2),
                  "range": curses.color_pair(3), "message": curses.color_pair(4) | curses.A_BOLD}
    curses.mousemask(curses.ALL_MOUSE_EVENTS)
    while True:
        picker.draw(scr, colors)
        scr.refresh()
        key = scr.getch()
        if key == curses.KEY_RESIZE:
            continue
        if key == curses.KEY_MOUSE:
            try:
                _, x, y, _, state = curses.getmouse()
            except curses.error:
                continue
            result = picker.click(y, x, state)
        else:
            result = picker.handle(key)
        if result is not KEEP_GOING:
            return result


DateRanges = Optional[List[Tuple[date, date]]]
HourRanges = Optional[List[Tuple[int, int]]]


def calendar_available(use_calendar: bool = True) -> bool:
    return use_calendar and curses is not None and sys.stdout.isatty()


def pick_dates_calendar(files: list[MediaFile], with_hours: bool = True) -> object:
    """Show the calendar; returns (dates, hours) or TYPE_INSTEAD."""
    os.environ.setdefault("ESCDELAY", "25")  # make Esc respond quickly
    picker = DatePicker(files, with_hours=with_hours)
    result = curses.wrapper(_run_picker, picker)
    if result is not TYPE_INSTEAD and with_hours and not picker.hours_shown:
        # The window had no room for the hours, so ask for them in text.
        ranges = result[0]
        return ranges, ask_hours([f for f in files if in_ranges(f.taken.date(), ranges)])
    return result


def prompt_dates(files: list[MediaFile], use_calendar: bool = True,
                 with_hours: bool = True) -> tuple[DateRanges, HourRanges]:
    """Choose dates and hours together in the calendar, or one after the other in text."""
    if calendar_available(use_calendar):
        try:
            result = pick_dates_calendar(files, with_hours)
        except curses.error:
            result = TYPE_INSTEAD
        if result is not TYPE_INSTEAD:
            return result  # type: ignore[return-value]
    ranges = type_dates(files) if len({f.taken.date() for f in files}) > 1 else None
    if not with_hours:
        return ranges, None
    return ranges, ask_hours([f for f in files if in_ranges(f.taken.date(), ranges)])


def type_dates(files: list[MediaFile]) -> DateRanges:
    show_date_overview(files)
    newest = max(f.taken.date() for f in files)
    while True:
        print("\nWhich dates should be copied?")
        choice = choose("Dates", [
            f"Everything ({len(files)} files)",
            "One day",
            "From a day up to today",
            "Between two days",
            "The last N days",
            "Several days or ranges (e.g. 2024-12-25, 2025-01-01..2025-01-03, 2024-11)",
        ])
        if choice in (2, 3, 4):
            print(f"  {DATE_HELP}")
        try:
            if choice == 1:
                ranges = None
            elif choice == 2:
                d = parse_date(ask("Day", str(newest)))
                ranges = [(d, d)]
            elif choice == 3:
                d = parse_date(ask("From", str(newest)))
                ranges = [(d, date.today())]
            elif choice == 4:
                a = parse_date(ask("From", str(newest.replace(day=1))))
                b = parse_date(ask("To", str(date.today())))
                ranges = [(min(a, b), max(a, b))]
            elif choice == 5:
                n = ask("How many days (today counts as one)", "7")
                if not n.isdigit() or int(n) < 1:
                    raise ValueError("Please enter a whole number of days.")
                ranges = parse_date_spec(f"last {n}")
            else:
                print("  Separate with commas. A..B is a range, A.. means up to today, "
                      "2024-11 a whole month.")
                ranges = parse_date_spec(ask("Dates"))
        except ValueError as e:
            print(f"  {e}")
            continue
        picked = [f for f in files if in_ranges(f.taken.date(), ranges)]
        if not picked:
            print(f"  No photos or videos from {describe_ranges(ranges)}. Choose again.")
            continue
        print(f"  {len(picked)} files ({human_size(sum(f.size for f in picked))}) "
              f"from {describe_ranges(ranges)}.")
        return ranges


def ask_dates(files: list[MediaFile], use_calendar: bool = True,
              with_hours: bool = True) -> tuple[DateRanges, HourRanges]:
    """Interactive mode: copy everything (the default), or choose dates and hours."""
    days = Counter(f.taken.date() for f in files)
    in_calendar = calendar_available(use_calendar)
    if len(days) <= 1:
        if not with_hours or len(files) < 2:
            return None, None  # nothing to choose between
        if in_calendar:
            print(f"\nThe files were all taken on {min(days)}.")
            if choose("Hours", [f"The whole day ({len(files)} files)", "Choose hours"]) == 1:
                return None, None
        return prompt_dates(files, use_calendar)
    first, last = min(days), max(days)
    print(f"\nThe files were taken on {len(days)} different days, {first} to {last}.")
    what = "dates and hours" if in_calendar and with_hours else "dates"
    how = "calendar" if in_calendar else "list"
    choice = choose("Dates", [f"All dates ({len(files)} files)",
                              f"Choose {what} (opens a {how}: one day, a range, up to today, ...)"])
    return (None, None) if choice == 1 else prompt_dates(files, use_calendar, with_hours)


# --------------------------------------------------------------------------- #
# Choosing hours of the day
#
# An hour selection is a list of (start, end) minutes since midnight, where the
# end itself is not included; None means the whole day.
# --------------------------------------------------------------------------- #

HOURS_HELP = ("Hours can be 9-12 (9:00 up to 12:00), 14 (14:00 up to 15:00), 14:30.. (from then "
              "on), ..10 (before 10:00), 2pm-4:30pm, or several separated by commas.")


def _parse_time(text: str, suffix: str = "") -> int:
    """'14', '14:30', '2pm', '2:30 pm' -> minutes since midnight."""
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", text.strip().lower())
    if m:
        hour, minute, half = int(m.group(1)), int(m.group(2) or 0), m.group(3) or suffix
        if half and 1 <= hour <= 12:
            hour = hour % 12 + (12 if half == "pm" else 0)
        elif half:
            hour = 99  # e.g. 14pm
        if minute < 60 and hour * 60 + minute <= 24 * 60:
            return hour * 60 + minute
    raise ValueError(f"'{text.strip()}' isn't a time I understand. {HOURS_HELP}")


def parse_hours_spec(spec: str) -> list[tuple[int, int]] | None:
    """'all' | '9-12' | '14' | '14:30..' | '..10' | '2pm-4pm', several separated by commas."""
    ranges: list[tuple[int, int]] = []
    for part in spec.lower().split(","):
        part = part.strip()
        if not part:
            continue
        if part in ("all", "everything", "*"):
            return None
        ends = re.split(r"\s*(?:\.\.|-|\bto\b)\s*", part, maxsplit=1)
        if len(ends) == 1:
            start = _parse_time(part)
            if ":" in part or start == 24 * 60:
                raise ValueError(f"'{part}' needs an end time too. {HOURS_HELP}")
            ranges.append((start, start + 60))
            continue
        a, b = ends
        if not a and not b:
            raise ValueError(f"'{part}' has no times in it. {HOURS_HELP}")
        end = (_parse_time(b) or 24 * 60) if b else 24 * 60  # ending at 0:00 means midnight
        start = _parse_time(a) if a else 0
        half = re.search(r"(am|pm)$", b)
        if a and half and not re.search(r"(am|pm)$", a):
            # "2-4pm" means 2pm, but "11-2pm" means 11am.
            start = _parse_time(a, half.group(1))
            if start >= end:
                start = _parse_time(a, "am")
        if start >= end:
            raise ValueError(f"In '{part}', the end must be later than the start.")
        ranges.append((start, end))
    if not ranges:
        raise ValueError(f"No hours given. {HOURS_HELP}")
    return ranges


def _clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def describe_hours(hours: list[tuple[int, int]] | None) -> str:
    if hours is None:
        return "the whole day"
    return ", ".join(f"{_clock(a)} to {_clock(b)}" for a, b in hours)


def start_times(files: list[MediaFile]) -> list[datetime]:
    """When each file was taken, for choosing by hour. A recording split into chapters
    counts as taken when its first chapter started, so it's never cut in half."""
    def recording(f: MediaFile):
        info = None if f.is_photo else chapter_info(f.path.stem)
        return (f.path.parent, f.taken.date(), info[0][-4:]) if info else None

    started: dict[tuple, datetime] = {}
    for f in files:
        key = recording(f)
        if key:
            started[key] = min(f.taken, started.get(key, f.taken))
    return [started.get(recording(f), f.taken) for f in files]


def filter_hours(files: list[MediaFile], hours: list[tuple[int, int]] | None) -> list[MediaFile]:
    """The files taken in `hours`, going by start_times()."""
    if hours is None:
        return files
    return [f for f, when in zip(files, start_times(files))
            if any(a <= when.hour * 60 + when.minute < b for a, b in hours)]


def ask_hours(files: list[MediaFile]) -> list[tuple[int, int]] | None:
    """Ask for the hours in text, when all the files are from one day."""
    if len(files) < 2 or len({f.taken.date() for f in files}) != 1:
        return None
    photos = Counter(f.taken.hour for f in files if f.is_photo)
    videos = Counter(f.taken.hour for f in files if not f.is_photo)
    print(f"\nFiles on {files[0].taken.date()} by hour:")
    print("  Hour           Photos  Videos")
    for hour in sorted(set(photos) | set(videos)):
        print(f"  {hour:02d}:00-{hour:02d}:59  {photos[hour]:>7} {videos[hour]:>7}")
    print("Press Enter for the whole day, or type the hours to copy.")
    print(f"  {HOURS_HELP}")
    while True:
        try:
            hours = parse_hours_spec(ask("Hours", "all"))
        except ValueError as e:
            print(f"  {e}")
            continue
        picked = filter_hours(files, hours)
        if picked:
            return hours
        print(f"  No files from {describe_hours(hours)}. Choose again.")


# --------------------------------------------------------------------------- #
# Argument handling and interactive prompts
# --------------------------------------------------------------------------- #

def parse_formats(raw: str) -> list[str]:
    if raw.strip().lower() == "all":
        return list(DEFAULT_FORMATS)
    if raw.strip().lower() == "everything":
        return list(ALL_FORMATS)
    chosen = []
    for part in re.split(r"[,\s]+", raw.strip().lower()):
        part = part.lstrip(".")
        if not part:
            continue
        if part not in ALL_FORMATS:
            raise ValueError(f"unknown format '{part}' (choose from {', '.join(ALL_FORMATS)})")
        if part not in chosen:
            chosen.append(part)
    if not chosen:
        raise ValueError("no formats chosen")
    return chosen


def prompt_source(devices: list[Device]) -> Path:
    print("\nWhere is the GoPro?")
    default = None
    if devices:
        print("Found these GoPro cards / cameras:")
        for n, dev in enumerate(devices, 1):
            print(f"  {n}. {describe_device(dev)}")
        # Default to the first one that actually has something on it.
        with_files = [n for n, dev in enumerate(devices, 1) if dev.folders]
        default = str(with_files[0] if with_files else 1)
        print("Enter a number, or type a path (Tab completes).")
    else:
        print("No GoPro card or camera was detected. Type the path to the SD card, the")
        print("camera's storage, or the DCIM folder (Tab completes). For example:")
        if os.name == "nt":
            print("  E:\\")
        elif sys.platform == "darwin":
            print("  /Volumes/Untitled")
        else:
            print("  /media/$USER/GOPRO   or   /run/user/1000/gvfs/mtp:host=GoPro_.../")
    while True:
        raw = ask_path("Source", default)
        if not raw:
            continue
        if raw.isdigit() and devices:
            n = int(raw)
            if 1 <= n <= len(devices):
                return devices[n - 1].path
            print(f"  Choose 1-{len(devices)}, or type a path.")
            continue
        path = clean_path(raw)
        if path.is_dir():
            return path
        print(f"  '{path}' is not a folder I can open. Try again.")


def prompt_formats(available: dict[str, int]) -> list[str]:
    print("\nWhich formats should be copied?")
    keys = list(ALL_FORMATS)
    for n, key in enumerate(keys, 1):
        count = available.get(key, 0)
        default_mark = "*" if key in DEFAULT_FORMATS else " "
        print(f"  {n}. {default_mark} .{key.upper():<4} {ALL_FORMATS[key]:<55} {count} on card")
    print("  (* = included by default. Enter numbers or names, e.g. '1,2' or 'mp4 jpg')")
    while True:
        raw = ask("Formats", "all")
        # allow numbers
        parts = re.split(r"[,\s]+", raw.strip())
        if parts and all(p.isdigit() for p in parts if p):
            try:
                raw = ",".join(keys[int(p) - 1] for p in parts if p)
            except IndexError:
                print("  That number isn't in the list.")
                continue
        try:
            return parse_formats(raw)
        except ValueError as e:
            print(f"  {e}")


def prompt_dest() -> Path:
    print("\nWhere should the files go? Give an existing folder, or a new one to create.")
    default = str(Path.home() / "Videos" / "GoPro") if (Path.home() / "Videos").is_dir() \
        else str(Path.home() / "GoPro")
    return clean_path(ask_path("Destination folder (Tab completes)", default))


def prompt_layout(files: list[MediaFile]) -> str:
    photos = sum(1 for f in files if f.ext in PHOTO_FORMATS)
    videos = len(files) - photos
    print(f"\nKeep photos and videos apart? ({photos} photo files, {videos} video files)")
    print("  1. Separate folders: Photos/ and Videos/. Handy when importing only the")
    print("     videos into an app like GoPro Quik, e.g. to stabilise them.")
    print("  2. Everything in one folder.")
    while True:
        answer = ask("Layout", "1")
        if answer in ("1", "2"):
            return "media" if answer == "1" else "flat"
        print("  Please enter 1 or 2.")


def ensure_dest(dest: Path, assume_yes: bool, interactive: bool) -> bool:
    if dest.is_dir():
        return True
    if dest.exists():
        print(f"error: '{dest}' exists and is not a folder.", file=sys.stderr)
        return False
    if not (assume_yes or (interactive and confirm(f"'{dest}' doesn't exist. Create it?"))):
        if not interactive and not assume_yes:
            print(f"error: '{dest}' doesn't exist. Pass --create (or -y) to create it.",
                  file=sys.stderr)
        return False
    try:
        dest.mkdir(parents=True, exist_ok=True)
        print(f"Created {dest}")
        return True
    except OSError as e:
        print(f"error: could not create '{dest}': {e}", file=sys.stderr)
        return False


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="actioncam-collect",
        description="Copy full-quality files (MP4, JPG, GPR, WAV) from a GoPro camera or SD "
                    "card, skipping the .LRV and .THM preview clutter. Run with no arguments "
                    "for interactive mode.",
        epilog="date specs (for --dates):\n"
               "  2024-12-25            one day\n"
               "  2024-12-20..2024-12-25  a range      2024-12-20..   up to today\n"
               "  2024-12  2024         a month, a year   last 7       the last 7 days\n"
               "  several, separated by commas; today, yesterday, 3d (3 days ago) work too\n\n"
               "examples:\n"
               "  actioncam-collect E:\\ D:\\Footage\\Trip\n"
               "  actioncam-collect E:\\ D:\\Footage --dates 2026-12-17.. -y\n"
               "  actioncam-collect /media/me/GOPRO ~/Videos/gopro -f mp4,gpr --create\n"
               "  actioncam-collect /Volumes/Untitled ~/Movies/GoPro --by type --dry-run",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("source", nargs="?",
                   help="SD card root, camera storage, DCIM or NNNGOPRO folder "
                        "(default: the GoPro card or camera that is plugged in)")
    p.add_argument("dest", nargs="?", help="folder to copy into (created if you agree / --create)")
    p.add_argument("-f", "--formats", metavar="LIST",
                   help="comma-separated: mp4,jpg,gpr,wav (default: all four). "
                        "Also accepts lrv,thm, or 'everything' for all six.")
    p.add_argument("-d", "--dates", metavar="SPEC",
                   help="copy only files taken on these dates (see below). Default: all; "
                        "interactive mode asks")
    p.add_argument("--hours", metavar="SPEC",
                   help="copy only files taken at these times of day, on every chosen date: "
                        "9-12, 14, 14:30.., ..10, 2pm-4pm, or several separated by commas. "
                        "Interactive mode lets you choose them in the calendar")
    p.add_argument("--no-calendar", action="store_true",
                   help="choose dates with typed answers instead of the calendar")
    p.add_argument("--by", dest="organize", choices=("flat", "media", "type", "folder"),
                   help="layout in the destination: flat (all in one folder; the default "
                        "when not asked), media (Photos/ and Videos/), type (MP4/, JPG/ ...), "
                        "or folder (100GOPRO/, 101GOPRO/ ...). Asked in interactive mode "
                        "when there are both photos and videos")
    p.add_argument("-c", "--create", "-y", "--yes", dest="yes", action="store_true",
                   help="create the destination without asking and skip the confirmation")
    p.add_argument("--overwrite", action="store_true",
                   help="overwrite files that already exist in the destination")
    p.add_argument("-n", "--dry-run", action="store_true", help="show what would be copied")
    p.add_argument("--clear-card", action="store_true",
                   help="after copying, delete the copied files and their .LRV/.THM previews "
                        "from the card without asking (you are asked otherwise)")
    p.add_argument("--fix-dates", metavar="FOLDER",
                   help="set the modified time of files already copied into FOLDER to the "
                        "time they were taken, then exit (with -n, only show the changes)")
    p.add_argument("-l", "--list", action="store_true",
                   help="list the GoPro cards and cameras that are plugged in, then exit")
    p.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:  # e.g. Windows output redirected to a file in a legacy code page
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    args = build_parser().parse_args(argv)
    interactive = sys.stdin.isatty() and not args.yes

    if args.fix_dates:
        folder = clean_path(args.fix_dates)
        if not folder.is_dir():
            print(f"error: '{folder}' is not a folder.", file=sys.stderr)
            return 2
        return fix_dates(folder, args.dry_run)

    if args.list:
        devices = detect_devices()
        if not devices:
            print("No GoPro card or camera detected.")
        for dev in devices:
            print(describe_device(dev))
        return 0

    # ---- source ----
    if args.source:
        source = clean_path(args.source)
        if not source.is_dir():
            print(f"error: source '{source}' is not a folder.", file=sys.stderr)
            return 2
    else:
        devices = detect_devices()
        if interactive:
            source = prompt_source(devices)
        else:
            with_files = [d for d in devices if d.folders]
            if len(with_files) != 1:
                problem = "no GoPro card or camera was found" if not with_files else \
                    "more than one GoPro card or camera was found"
                print(f"error: {problem}; give the source path.", file=sys.stderr)
                for dev in devices:
                    print(f"  {describe_device(dev)}", file=sys.stderr)
                return 2
            source = with_files[0].path
            print(f"Using {describe_device(with_files[0])}")

    folders = find_gopro_folders(source)
    if not folders:
        print(f"error: no DCIM/100GOPRO-style folders found under '{source}'.", file=sys.stderr)
        print("       Point at the SD card root, the camera storage, or the DCIM folder.",
              file=sys.stderr)
        return 1
    print(f"Found: {', '.join(str(f) for f in folders)}")

    # ---- formats ----
    if args.formats:
        try:
            formats = parse_formats(args.formats)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    elif interactive and not (args.source and args.dest):
        counts: dict[str, int] = defaultdict(int)
        for f in scan(folders, list(ALL_FORMATS)):
            counts[f.ext] += 1
        formats = prompt_formats(counts)
    else:
        formats = list(DEFAULT_FORMATS)

    files = scan(folders, formats)
    if not files:
        print(f"Nothing to copy: no {', '.join('.' + x.upper() for x in formats)} files found.")
        return 0

    # ---- dates ----
    ranges = hours = None
    if args.hours:
        try:
            hours = parse_hours_spec(args.hours)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    if args.dates:
        try:
            ranges = parse_date_spec(args.dates)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    if args.dates or interactive:
        assign_dates(files)
        if not args.dates:
            if args.hours:  # so that the calendar counts only the files in those hours
                files = filter_hours(files, hours)
                if not files:
                    print(f"Nothing to copy: no files from {describe_hours(hours)}.")
                    return 0
            ranges, hours_picked = ask_dates(files, use_calendar=not args.no_calendar,
                                             with_hours=not args.hours)
            hours = hours if args.hours else hours_picked
        files = [f for f in files if in_ranges(f.taken.date(), ranges)]
        if not files:
            print(f"Nothing to copy: no files from {describe_ranges(ranges)}.")
            return 0
        if ranges is not None:
            print(f"Dates: {describe_ranges(ranges)}")

    # ---- hours ----
    if args.hours or interactive:
        if files[0].taken is None:
            assign_dates(files)
        if args.dates and not args.hours:
            hours = ask_hours(files)
        files = filter_hours(files, hours)
        if not files:
            print(f"Nothing to copy: no files from {describe_hours(hours)}.")
            return 0
        if hours is not None:
            print(f"Hours: {describe_hours(hours)}, {len(files)} files")

    # ---- summary ----
    by_ext: dict[str, list[MediaFile]] = defaultdict(list)
    for f in files:
        by_ext[f.ext].append(f)
    total_size = sum(f.size for f in files)
    print("\nTo copy:")
    for ext in formats:
        group = by_ext.get(ext, [])
        print(f"  .{ext.upper():<4} {len(group):>5} files  {human_size(sum(f.size for f in group)):>10}")
    print(f"  {'total':<5} {len(files):>5} files  {human_size(total_size):>10}")

    if "mp4" in formats:
        videos, warnings = chapter_report(files)
        multi = {k: v for k, v in videos.items() if len(v) > 1}
        if multi:
            print(f"\n{len(multi)} recording(s) are split into chapters; all chapters found are "
                  "copied:")
            for key, chapters in sorted(multi.items()):
                print(f"  {key}: {len(chapters)} chapters")
        for w in warnings:
            print(f"  warning: {w}")

    # ---- destination ----
    if args.dest:
        dest = clean_path(args.dest)
    elif interactive:
        dest = prompt_dest()
    else:
        print("error: a destination path is required.", file=sys.stderr)
        return 2

    if not args.dry_run and not ensure_dest(dest, args.yes, interactive):
        return 1

    if args.organize is None:
        kinds = {media_folder(f.ext) for f in files}
        args.organize = prompt_layout(files) if interactive and len(kinds) > 1 else "flat"

    if not args.dry_run and dest.is_dir():
        free = shutil.disk_usage(dest).free
        if free < total_size:
            print(f"warning: only {human_size(free)} free in '{dest}', "
                  f"need up to {human_size(total_size)}.")
            if not (interactive and confirm("Continue anyway?", default=False)):
                return 1

    if interactive and not args.dry_run:
        if not confirm(f"\nCopy {len(files)} files ({human_size(total_size)}) to '{dest}'?"):
            print("Cancelled.")
            return 1

    print()
    try:
        copied, skipped, failed, safe = copy_files(files, dest, args.organize,
                                                   args.overwrite, args.dry_run)
    except KeyboardInterrupt:
        print("\nInterrupted. Files copied so far are complete; re-run to resume.")
        return 130

    action = "Would copy" if args.dry_run else "Copied"
    print(f"\n{action} {copied}, skipped {skipped} already present, {failed} failed.")
    if not args.dry_run:
        print(f"Files are in: {dest.resolve()}")

    # ---- optionally clear the card ----
    if safe and (args.clear_card or (interactive and not args.dry_run)):
        plan = plan_clear(safe, folders, formats, args.dry_run)
        if plan.delete:
            size = 0
            for p in plan.delete:
                try:
                    size += p.stat().st_size
                except OSError:
                    pass
            previews = sum(1 for p in plan.delete if p.suffix.lower().lstrip(".") in EXTRA_FORMATS
                           and p.suffix.lower().lstrip(".") not in formats)
            print(f"\nThe card can be cleared of {len(plan.delete)} files ({human_size(size)}): "
                  f"the {len(plan.delete) - previews} copied files and {previews} .LRV/.THM "
                  "previews that go with them.")
            if failed or plan.unverified:
                print(f"  {failed + len(plan.unverified)} file(s) that didn't copy cleanly "
                      "will stay on the card.")
            if plan.kept:
                kinds = sorted({p.suffix.upper() for p in plan.kept})
                print(f"  {len(plan.kept)} {'/'.join(kinds)} file(s) you didn't choose to copy "
                      "will stay on the card.")
            if args.dry_run:
                print("  (dry run: nothing deleted)")
            elif args.clear_card or confirm("Delete them from the card? This can't be undone.",
                                            default=False):
                removed, errors = clear_card(plan.delete)
                print(f"Deleted {removed} files from the card"
                      + (f", {errors} could not be deleted." if errors else "."))
                if errors:
                    failed += errors
            else:
                print("Card left as it was.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
