# actioncam-collector

A command-line tool for Windows, Linux and macOS that copies the full-quality files off a GoPro SD card or camera into a folder you choose. It skips the `.LRV` and `.THM` preview files. It needs only Python 3.8 or newer, with no other dependencies.

| Format | What it is | Copied by default |
| :-- | :-- | :-- |
| `.MP4` | Full-resolution video (`GX…`, `GH…`, `GOPR…`) | yes |
| `.JPG` | Full-resolution photos | yes |
| `.GPR` | RAW photos | yes |
| `.WAV` | Separate high-quality audio | yes |
| `.LRV` | Low-res preview video for the Quik app | only if asked for |
| `.THM` | Thumbnails | only if asked for |

## Install

```sh
pip install .            # installs the `actioncam-collect` command
# or run it without installing:
python actioncam_collect.py      # Linux and macOS
py actioncam_collect.py          # Windows
```

Optional extras on Windows: `pip install windows-curses` for the calendar date picker (without it you type the dates), and `pip install pyreadline3` for Tab completion of paths.

## Use

Run it with no arguments and it asks for each setting: where the card is (it detects plugged-in GoPro cards and cameras and offers them by number), which formats to copy (shows how many of each are on the card), and where to save. If the destination folder doesn't exist, it asks before creating it. If the card has both photos and videos, it asks whether to put them in separate `Photos/` and `Videos/` folders, which is handy when importing only the videos into an app like GoPro Quik for stabilisation.

```sh
actioncam-collect
```

If the photos and videos were taken on more than one day, it asks whether to copy every date or choose. Choosing opens a calendar in the terminal. Days with files show their date in bold green with the number of files under it, like `(3)`. A list of months on the left shows how many files each month has and how many you've chosen.

The hours of the day are on the same screen: press Tab to move to them, and Tab again to go back. Hours with files on the chosen days (or on the day under the cursor, if none is chosen yet) are in green. The hours you choose apply to every chosen day; choose none for the whole day. If all the files are from one day, it asks whether to copy the whole day or choose hours, on the same screen.

| Key | Does |
| :-- | :-- |
| arrows (or `h j k l`) | move by day or week |
| `[` `]` or PgUp/PgDn | previous or next month (the mouse wheel works too) |
| `n` / `p` | jump to the next or previous day that has files |
| Space | choose the day, or unchoose it (clicking a day twice works too) |
| `v` … `v` | choose a range: press `v` at one end, move, press `v` again (Esc cancels) |
| `m` | choose the whole month, or unchoose it |
| `t` | choose everything from this day up to today |
| `a` / `c` | choose everything / clear |
| Tab | move between the dates and the hours; Space, `v`, `n`/`p` work there too, `t` chooses from that hour to midnight, `a` or `c` goes back to the whole day |
| Enter | done |
| `q` | type the dates and hours instead |

If you press `q`, if the terminal is too small, or if you pass `--no-calendar`, it asks in plain text instead: everything, one day, from a day up to today, between two days, the last N days, or several days and ranges such as `2026-12-15, 2026-12-17..2026-12-19, 2026-11`. Dates can be `2026-12-25`, `12-25` (this year), `today`, `yesterday` or `3d` (3 days ago).

In plain text, or if the window has no room for the hours, and the files left are all from one day, it then lists how many photos and videos were taken in each hour and asks which hours to copy. Press Enter for the whole day, or type `9-12` (9:00 up to, not including, 12:00), `14` (that hour), `14:30..` (from then on), `..10` (before 10:00), `2pm-4:30pm`, or several separated by commas. A long recording split into chapters goes by when it started, so it's never cut in half. This is true on the calendar screen too.

Each file's date is when it was taken, read from inside the file (EXIF for photos, the MP4 header for videos), not the card's file time, which is often hours off. A `.WAV` takes its date from the video it belongs to.

In the source and destination prompts, **Tab completes paths** on Linux and macOS. On Windows, run `pip install pyreadline3` to get it there too.

Or pass everything on the command line:

```sh
actioncam-collect E:\ D:\Footage\Trip                       # Windows SD card, all four formats
actioncam-collect /media/$USER/GOPRO ~/Videos/gopro -f mp4  # Linux, video only
actioncam-collect /Volumes/Untitled ~/Movies/GoPro --by type --create   # macOS
actioncam-collect E:\ D:\Footage --dates 2026-12-17.. -y   # only files from Dec 17 up to today
actioncam-collect E:\ D:\Footage --dates "2026-12-15, 2026-12-17" --clear-card -y
```

| Option | Meaning |
| :-- | :-- |
| `source` | SD card root, camera storage, the `DCIM` folder, or one `100GOPRO` folder. If you leave it out, the tool uses the GoPro card or camera that is plugged in |
| `dest` | Folder to copy into |
| `-f, --formats` | e.g. `mp4,jpg`. Default: `mp4,jpg,gpr,wav`. Also takes `lrv`, `thm`, or `everything` |
| `--by` | Destination layout: `flat` (all in one folder), `media` (`Photos/` and `Videos/`), `type` (`MP4/`, `JPG/`…) or `folder` (`100GOPRO/`…). In interactive mode you're asked whether to separate photos and videos; otherwise the default is `flat` |
| `-c, --create, -y` | Create the destination without asking and skip the confirmation |
| `--fix-dates FOLDER` | Set already-copied files' modified times to when they were taken, then exit |
| `-d, --dates SPEC` | Copy only files taken on these dates: `2026-12-25`, `A..B`, `A..` (up to today), `..B`, `2026-12`, `2026`, `last 7`, or several separated by commas. Default: all dates; interactive mode asks |
| `--hours SPEC` | Copy only files taken at these times of day, on every chosen date: `9-12`, `14`, `14:30..`, `..10`, `2pm-4pm`, or several separated by commas |
| `--no-calendar` | Choose dates by typing them instead of with the calendar |
| `-l, --list` | List the GoPro cards and cameras that are plugged in |
| `-n, --dry-run` | Show what would be copied, without copying anything |
| `--clear-card` | After copying, delete the copied files and their previews from the card without asking |
| `--overwrite` | Replace files that already exist in the destination |

What it does:

- **Finds the card for you.** It looks where each OS mounts removable drives: drive letters on Windows (removable and local drives other than the system drive; network and CD drives are skipped, and an empty card reader doesn't trigger a "no disk" error), `/Volumes` on macOS, and `/media`, `/run/media`, `/mnt` on Linux. On Linux it also checks GVFS camera mounts. A card counts as a GoPro if it has `DCIM/1xxGOPRO` folders or the files GoPro writes when it formats a card, so a freshly formatted, empty card is still listed. A location that doesn't answer within 3 seconds, such as a stuck phone or camera connection or an unreachable drive, is skipped with a warning instead of freezing the tool.
- **Sets the right timestamps.** The card stores file times in local time with no time zone, and Linux and some Macs read them as UTC, so the times come out several hours off. Each copy's modified time is set from the time recorded inside the file instead: EXIF for photos, the MP4 header for videos. - **Fixes a bad creation date in some GoPro videos.** Some cameras (seen on the 2024 HERO) write only the year into the video's GoPro `CDAT` creation-date field, which should hold a full timestamp. Current exiftool, and apps built on it such as Immich, read that as a 1970 date. On the copy only, the tool overwrites that 8-byte value with the real recording time; nothing else in the file changes, and the card is never modified.

To repair copies made some other way, or before these fixes, run `actioncam-collect --fix-dates FOLDER` (add `-n` to preview).
- **Shows progress.** While copying, two live lines show the current file and the whole copy, each with a bar, percentage and size, plus overall speed and time remaining. When output goes to a file or pipe, only the per-file log is printed.
- **Scans every folder.** It copies from `100GOPRO`, `101GOPRO`, `102GOPRO` and so on.
- **Handles chaptered videos.** Long recordings are split into chapters (`GX010015`, `GX020015`…). The tool lists them and warns if a chapter is missing from the card.
- **Is safe to re-run.** It skips files already in the destination with the same size. Each copy is written to a `.part` file and renamed when complete, so an interrupted copy never leaves a half-written file behind. Run it again to resume.
- **Avoids name clashes.** If two folders hold different files with the same name, the second one is saved as `NAME_101GOPRO.JPG` instead of overwriting the first.
- **Can clear the card afterwards.** When the copy finishes, it offers to delete what it copied from the card. That includes the `.LRV` and `.THM` previews that share each file's ID (`GX010058.MP4` → `GL010058.LRV`, `GX010058.THM`). Before deleting anything, it checks again that each copy in the destination is the right size. The default answer is No, and nothing is deleted unless you say yes or pass `--clear-card`. It never deletes:
  - a file that failed to copy, or its previews
  - a full-quality file you didn't choose to copy (such as a `.GPR` when you copied only `.JPG`)
  - previews with no matching video
  - anything outside the `1xxGOPRO` folders

## Connecting the camera directly

An SD card in a card reader works the same on every OS. With the camera plugged in over USB, results vary by OS:

- **Linux:** the camera mounts over MTP. In your file manager, open the camera and copy the path, usually something like `/run/user/1000/gvfs/mtp:host=GoPro_…/`. The tool usually detects it on its own. Newer cameras must be set to MTP in their USB connection settings, not GoPro Connect.
- **Windows:** the camera appears under *This PC* as a portable device with no drive letter. Windows doesn't expose a normal file path for it, so this tool (like any command-line program) can't read it. Use an SD card reader instead.
- **macOS:** the camera appears in Image Capture or Photos, not as a disk. Use an SD card reader.
