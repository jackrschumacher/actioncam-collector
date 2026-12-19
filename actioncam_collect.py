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
import os
import re
import shutil
import struct
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
        import string
        for letter in string.ascii_uppercase[2:]:  # skip A: and B: (floppy prompts)
            drive = Path(f"{letter}:\\")
            if os.path.exists(drive):
                points.append((drive, "SD card / drive"))
        return points

    def children(base: Path, kind: str) -> None:
        for child in _safe_iterdir(base):
            if child.is_dir():
                points.append((child, kind))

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


def _looks_like_gopro(path: Path) -> bool:
    return any((path / marker).exists() for marker in GOPRO_MARKERS)


def detect_devices() -> list[Device]:
    """Return GoPro SD cards and cameras that are currently plugged in."""
    found: dict[Path, Device] = {}
    for mount, kind in _mount_points():
        try:
            key = mount.resolve()
        except OSError:
            continue
        if key in found:
            continue
        folders = find_gopro_folders(mount)
        if folders or _looks_like_gopro(mount) or "gopro" in mount.name.lower():
            found[key] = Device(mount, folders, kind)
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
        epilog="examples:\n"
               "  actioncam-collect E:\\ D:\\Footage\\Trip\n"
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
