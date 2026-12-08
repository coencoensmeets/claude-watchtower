"""What the composer sends by path: pictures pasted, and files dropped.

A message over the wire is text, and it always will be — so the picture lands
in a file the session can read and the message says where. Everything that
decides *what* is written and *where* is here rather than in the request.

A dropped file is usually not written at all: it has a path already and the
message names it where it lies (see web/src/ui/dropped.ts). This module is for
the drop that has no path to name — dragged out of a browser's downloads, out
of a mail client, out of anything holding the bytes and not a file on disk.
There the choice is to write a copy or to refuse the drop, and a copy in the
session's own folder is the useful half of that.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from watchtower import config



# A message over the wire is text, and it always will be: the messaging socket
# takes a string, and so does a held pipe. So a picture cannot travel *in* the
# message — but a path can, and a session with the Read tool can open the file
# the path names. That is the whole of this feature: the picture lands in a file
# on the same machine the session is running on, and the message says where.
#
# Where it lands matters. Not /tmp, which is swept from under a session that
# comes back to the conversation tomorrow, and not the panel's own config dir,
# which a session may not be allowed to read: it goes in the session's own
# folder, under .claude, because that is a place the session already reads from
# and already has permission for. Measured, not assumed: a headless session
# asked to Read a file under ~/.cache answers that it was denied, and a session
# the panel runs has nobody to approve the prompt.
#
# Being in the project is why git must never see it: each folder is given a
# .gitignore of its own saying `*`, so it stays out of `git status` in every
# repository without anybody adding a line to theirs.
PASTE_DIR_NAME = ".claude/watchtower-images"
# What a browser hands over when a screenshot is pasted, and nothing else. The
# extension is taken from this list rather than from anything the request says,
# so no name in the payload can decide what kind of file gets written.
PASTE_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}
# Big enough for a full-screen screenshot at 4K, small enough that a stuck
# clipboard cannot fill the disk one paste at a time.
PASTE_MAX_BYTES = 12 * 1024 * 1024
# A pasted picture is worth keeping as long as the conversation that mentions
# it is being read, and no longer. Five days covers coming back to a session
# after a weekend; pictures off a phone camera are several MB each, and a
# fortnight of them was a folder worth noticing. Swept on every paste, and by
# sweep_everywhere at startup and every few hours across every folder written to.
PASTE_KEEP_SECONDS = 5 * 24 * 3600
SWEEP_EVERY_SECONDS = 6 * 3600
# What keeps a scratch folder out of git: ignore everything, this file included.
SCRATCH_GITIGNORE = "# Written by claude-watchtower: scratch for one message, swept after five days.\n*\n"

# A dropped file that had no path, kept apart from the pictures: what is in the
# images folder is all thumbnailable and all disposable, and a 300 MB recording
# dragged out of a download is neither. Same parent, same five days, same reason
# for being under .claude — the session already reads there.
DROP_DIR_NAME = ".claude/watchtower-files"
# Far larger than a screenshot's ceiling, because this is whatever was handed
# over: a PDF, a log, a tarball, a screen recording. It can be, because a file
# is not held in memory the way a picture is — the request body is the file's
# own bytes, and they are written to disk a chunk at a time as they arrive. So
# what bounds it is the disk, not the process: a ceiling here, and a look at how
# much room is left before the first byte is written.
DROP_MAX_BYTES = 2 * 1024 * 1024 * 1024
DROP_CHUNK_BYTES = 1024 * 1024
# What must still be free once the file is written. A session with a full disk
# cannot write a transcript, which is a worse thing to have caused than a
# refused upload.
DROP_DISK_MARGIN = 256 * 1024 * 1024
# What a name off the request is allowed to keep. Anything else becomes a dash,
# so a name can only ever be a name: no separator survives it, and the file it
# lands as is always inside the folder the panel chose.
DROP_NAME_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
DROP_NAME_MAX = 80
# base64 costs a third on top, and the JSON around it a little more. This is the
# one ceiling for every POST that is read into memory as JSON, and a pasted
# picture is the biggest of those; a file is streamed and has a ceiling of its
# own, so it does not raise this one.
POST_MAX_BYTES = PASTE_MAX_BYTES * 4 // 3 + 65536


def size_words(count: int) -> str:
    """A ceiling, said the way a person would say it."""
    if count >= 1024 ** 3:
        return f"{count / 1024 ** 3:g} GB"
    return f"{count // (1024 * 1024)} MB"


def paste_dir(cwd: str) -> Path:
    return Path(cwd) / PASTE_DIR_NAME


def sweep_pastes(folder: Path) -> None:
    """Drop files older than PASTE_KEEP_SECONDS. Failure is not worth a word.

    Dotfiles are left: the .gitignore is as old as the folder, and sweeping it
    would put the next paste in `git status`.
    """
    cutoff = time.time() - PASTE_KEEP_SECONDS
    try:
        entries = list(folder.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            if not entry.name.startswith(".") and entry.is_file() and entry.stat().st_mtime < cutoff:
                entry.unlink()
        except OSError:
            pass


_scratch_lock = threading.Lock()


def _scratch_folders() -> list[str]:
    try:
        found = json.loads(config.SCRATCH_FILE.read_text())
    except (OSError, ValueError):
        return []
    return [f for f in found if isinstance(f, str)] if isinstance(found, list) else []


def _keep_scratch_folders(folders: list[str]) -> None:
    try:
        config.SCRATCH_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.SCRATCH_FILE.write_text(json.dumps(sorted(set(folders)), indent=2) + "\n")
    except OSError:
        pass


def prepare_scratch(folder: Path) -> None:
    """Make the folder, keep it out of git, and remember it for the sweep.

    Raises OSError only when the folder itself cannot be made; the .gitignore
    and the note are worth trying, not worth failing a paste over.
    """
    folder.mkdir(parents=True, exist_ok=True)
    ignore = folder / ".gitignore"
    if not ignore.exists():
        try:
            ignore.write_text(SCRATCH_GITIGNORE)
        except OSError:
            pass
    with _scratch_lock:
        known = _scratch_folders()
        if str(folder) not in known:
            _keep_scratch_folders([*known, str(folder)])


def sweep_everywhere() -> None:
    """Sweep every folder the panel has written into, and forget — and remove —
    the ones left with nothing in them but their .gitignore."""
    with _scratch_lock:
        kept = []
        for name in _scratch_folders():
            folder = Path(name)
            if not folder.is_dir():
                continue
            sweep_pastes(folder)
            try:
                left = [e for e in folder.iterdir() if e.name != ".gitignore"]
            except OSError:
                kept.append(name)
                continue
            if left:
                kept.append(name)
                continue
            try:
                (folder / ".gitignore").unlink(missing_ok=True)
                folder.rmdir()
            except OSError:
                kept.append(name)
        _keep_scratch_folders(kept)


def start_sweeping() -> None:
    """At startup and every SWEEP_EVERY_SECONDS after, in the background."""
    def loop() -> None:
        while True:
            sweep_everywhere()
            time.sleep(SWEEP_EVERY_SECONDS)
    threading.Thread(target=loop, daemon=True, name="scratch-sweep").start()


def save_pasted_image(cwd: str, mime: str, data: str) -> tuple[bool, str, str]:
    """Write one pasted picture into the session's folder.

    Returns (ok, path-or-empty, message). The name is ours — a timestamp and a
    short random tail — because a name from the request is a name a request
    could aim somewhere else.
    """
    suffix = PASTE_TYPES.get(mime.split(";", 1)[0].strip().lower())
    if not suffix:
        return False, "", "That is not a kind of picture the panel can save"
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, TypeError):
        return False, "", "That picture did not arrive in one piece"
    if not raw:
        return False, "", "That picture is empty"
    if len(raw) > PASTE_MAX_BYTES:
        return False, "", f"That picture is larger than {PASTE_MAX_BYTES // (1024 * 1024)} MB"
    folder = paste_dir(cwd)
    try:
        prepare_scratch(folder)
    except OSError as error:
        return False, "", f"Could not write into that session's folder — {error}"
    sweep_pastes(folder)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    path = folder / f"paste-{stamp}-{uuid.uuid4().hex[:6]}{suffix}"
    try:
        path.write_bytes(raw)
    except OSError as error:
        return False, "", f"Could not write the picture — {error}"
    return True, str(path), "Picture saved"



def drop_dir(cwd: str) -> Path:
    return Path(cwd) / DROP_DIR_NAME


def safe_drop_name(name: str) -> str:
    """The dropped file's own name, reduced to something that can only be a name.

    The name is kept — a session told to read `quarterly.pdf` is being told
    something, where `drop-a1b2c3.bin` is being told to open an unmarked box —
    but it is kept the way a name is kept and not the way a path is: the
    directory part goes, every character outside a small set becomes a dash, and
    a leading dot cannot make the copy invisible in its own folder.
    """
    base = str(name or "").replace("\\", "/").split("/")[-1]
    cleaned = DROP_NAME_SAFE.sub("-", base).strip("-.")
    # Length is bounded here rather than at the filesystem, which answers a long
    # name with an error rather than a shorter name. The tail is kept, because
    # that is where the extension is.
    if len(cleaned) > DROP_NAME_MAX:
        cleaned = cleaned[-DROP_NAME_MAX:].strip("-.")
    return cleaned or "dropped-file"


_drop_name_lock = threading.Lock()


def save_dropped_file(cwd: str, name: str, stream, length: int) -> tuple[bool, str, str]:
    """Write one dropped file into the session's folder, as it arrives.

    `stream` is whatever the bytes are read from — the request's own socket, in
    the panel — and `length` is how many of them were promised. They are copied
    to disk a chunk at a time, so a gigabyte costs a megabyte of memory, and
    into a `.part` file that only takes the real name once every byte is there:
    a session never finds half a video under the name it was told to read.

    Returns (ok, path-or-empty, message). Unlike a paste, the kind is not
    checked: what was dropped is what the session is being asked to read, and
    the panel is not the judge of which of somebody's own files are worth
    reading. What it does insist on is the folder and the shape of the name.

    When this returns False before reading, the stream has not been touched;
    the caller decides what to do with a body nobody wanted.
    """
    if length <= 0:
        return False, "", "That file is empty"
    if length > DROP_MAX_BYTES:
        return False, "", f"That file is larger than {size_words(DROP_MAX_BYTES)}"
    folder = drop_dir(cwd)
    try:
        prepare_scratch(folder)
    except OSError as error:
        return False, "", f"Could not write into that session's folder — {error}"
    sweep_pastes(folder)
    try:
        free = shutil.disk_usage(folder).free
    except OSError:
        free = None
    if free is not None and free < length + DROP_DISK_MARGIN:
        return False, "", "There is not enough room on the disk for that file"
    # Not a dotfile, deliberately: the sweep leaves dotfiles alone, and a part
    # left behind by a panel that was killed mid-upload should be swept.
    part = folder / f"upload-{uuid.uuid4().hex[:10]}.part"
    remaining = length
    try:
        with part.open("wb") as out:
            while remaining > 0:
                try:
                    chunk = stream.read(min(remaining, DROP_CHUNK_BYTES))
                except OSError:
                    # The connection went, or went quiet for longer than the
                    # panel waits. Either way there is no more file coming.
                    chunk = b""
                if not chunk:
                    break
                out.write(chunk)
                remaining -= len(chunk)
    except OSError as error:
        part.unlink(missing_ok=True)
        return False, "", f"Could not write the file — {error}"
    if remaining:
        # Stopped part-way: removed in the browser, or the connection dropped.
        part.unlink(missing_ok=True)
        return False, "", "That file did not arrive in one piece"
    safe = safe_drop_name(name)
    # The name it was dropped under, while that name is free — it is the one the
    # message will read best. A second drop of the same name is a second file,
    # never an overwrite: something already in the conversation may be pointing
    # at the first one. Chosen and taken under a lock, so two uploads of one
    # name finishing together cannot both find it free.
    with _drop_name_lock:
        path = folder / safe
        if path.exists():
            stem, dot, suffix = safe.partition(".")
            tail = uuid.uuid4().hex[:6]
            path = folder / (f"{stem}-{tail}{dot}{suffix}" if dot else f"{safe}-{tail}")
        try:
            part.rename(path)
        except OSError as error:
            part.unlink(missing_ok=True)
            return False, "", f"Could not write the file — {error}"
    return True, str(path), "File saved"
