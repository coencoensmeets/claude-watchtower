#!/usr/bin/env python3
"""Checks for a picture pasted into the box — no browser, no Claude.

A message is text on every transport the panel has, so a pasted picture goes to
disk and the message names the file. That makes the write the whole feature, and
a write into somebody's checkout is worth checking by itself: where the file
lands, what kinds are allowed, what happens to a name that came off a request,
and what a body far too big for a screenshot does to the server.

The helper is driven directly, and the endpoint over a real socket with a fake
session standing in for a running one.

    python3 tests/paste-check.py

A failure prints the case and exits 1.
"""

import base64
import io
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
import threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from watchtower import config, http  # noqa: E402
from watchtower import paste as S  # noqa: E402

FAILED = 0

# The smallest real PNG there is: one transparent pixel.
PIXEL = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8AAAwAB/AF/8LzJAAAAAElFTkSuQmCC"
)


def check(what: str, ok: bool, note: str = "") -> None:
    global FAILED
    print(f"{'  ok  ' if ok else 'FAIL  '}{what}{f'  — {note}' if note else ''}")
    if not ok:
        FAILED += 1


# --------------------------------------------------------------- the write

def body(data: bytes):
    """A file as the helper is handed one: something to read, and how much."""
    return io.BytesIO(data), len(data)


work = tempfile.mkdtemp(prefix="watchtower-paste-")
# The list of folders to sweep is the user's own; this run keeps its own.
config.SCRATCH_FILE = Path(work) / "scratch.json"

ok, path, message = S.save_pasted_image(work, "image/png", base64.b64encode(PIXEL).decode())
check("a pasted picture is written", ok, message)
check("into the session's own folder, under .claude",
      path.startswith(str(Path(work) / ".claude" / "watchtower-images")), path)
check("with the bytes that came off the clipboard",
      ok and Path(path).read_bytes() == PIXEL)
check("and the extension its kind implies", path.endswith(".png"), path)

# A data URL header, which is how the browser hands the type over.
ok2, path2, _ = S.save_pasted_image(work, "image/jpeg; charset=binary",
                                    base64.b64encode(PIXEL).decode())
check("a type with parameters on it is still read", ok2 and path2.endswith(".jpg"), path2)
check("and two pastes in the same second do not collide", path2 != path)

bad, _, why = S.save_pasted_image(work, "text/html", base64.b64encode(b"<b>no</b>").decode())
check("what is not a picture is refused", not bad, why)
bad, _, why = S.save_pasted_image(work, "application/x-sh", base64.b64encode(b"rm -rf /").decode())
check("and so is anything that would land as a script", not bad, why)
bad, _, why = S.save_pasted_image(work, "image/png", "not base64 at all!!")
check("a picture that did not arrive in one piece is refused", not bad, why)
bad, _, why = S.save_pasted_image(work, "image/png", "")
check("an empty one too", not bad, why)
big = base64.b64encode(b"\0" * (S.PASTE_MAX_BYTES + 1)).decode()
bad, _, why = S.save_pasted_image(work, "image/png", big)
check("one larger than the ceiling is refused rather than written", not bad, why)

# What the sweep is for: the folder must not grow for the life of the machine.
stale = Path(work) / ".claude" / "watchtower-images" / "paste-old.png"
stale.write_bytes(PIXEL)
os.utime(stale, (time.time() - S.PASTE_KEEP_SECONDS - 60,) * 2)
S.save_pasted_image(work, "image/png", base64.b64encode(PIXEL).decode())
check("a picture older than the keep window is swept by the next paste", not stale.exists())
check("and the fresh ones are left alone", Path(path).exists())

# Scratch in somebody's repository must never reach a commit: the folder carries
# a .gitignore of its own, which the sweep leaves however old it is.
ignore = Path(work) / ".claude" / "watchtower-images" / ".gitignore"
check("the picture folder ignores itself in git", ignore.exists() and ignore.read_text().strip().endswith("*"))
os.utime(ignore, (time.time() - S.PASTE_KEEP_SECONDS - 60,) * 2)
S.sweep_pastes(ignore.parent)
check("and the sweep leaves that .gitignore alone", ignore.exists())
check("the keep window is five days", S.PASTE_KEEP_SECONDS == 5 * 24 * 3600)
import subprocess  # noqa: E402
if subprocess.run(["git", "--version"], capture_output=True).returncode == 0:
    subprocess.run(["git", "init", "-q", work], check=True)
    said = subprocess.run(["git", "-C", work, "status", "--porcelain", "--untracked-files=all"],
                          capture_output=True, text=True).stdout
    check("git status in that repository shows no picture", "watchtower-images" not in said, said.strip())

# The sweep at startup reaches a folder nobody has pasted into since.
elsewhere = tempfile.mkdtemp(prefix="watchtower-paste-other-")
ok, old_path, _ = S.save_pasted_image(elsewhere, "image/png", base64.b64encode(PIXEL).decode())
check("a paste remembers its folder for the sweep",
      str(Path(elsewhere) / ".claude" / "watchtower-images") in json.loads(config.SCRATCH_FILE.read_text()))
os.utime(old_path, (time.time() - S.PASTE_KEEP_SECONDS - 60,) * 2)
S.sweep_everywhere()
check("sweeping everywhere removes the old picture there", not Path(old_path).exists())
check("and the folder it emptied, .gitignore and all",
      not (Path(elsewhere) / ".claude" / "watchtower-images").exists())
check("and forgets it", str(Path(elsewhere) / ".claude" / "watchtower-images")
      not in json.loads(config.SCRATCH_FILE.read_text()))
check("while a folder with a fresh picture in it is kept",
      str(Path(work) / ".claude" / "watchtower-images") in json.loads(config.SCRATCH_FILE.read_text()))


# ------------------------------------------------- a drop with no path in it

# A file dragged out of a file manager is never written: it has a path already
# and the message names it where it lies. A file dragged out of Chrome's
# downloads has no path on the drag at all, so the panel writes a copy the
# session can read — and everything worth checking about that write is the name,
# which is the one part of it that came off a request.
ok, dropped, message = S.save_dropped_file(work, "notes.txt", *body(b"hello"))
check("a dropped file with no path is written", ok, message)
check("into the session's folder, apart from the pictures",
      dropped.startswith(str(Path(work) / ".claude" / "watchtower-files")), dropped)
check("with the bytes that came off the drag", ok and Path(dropped).read_bytes() == b"hello")
check("under the name it was dropped as, which is what the message will read",
      Path(dropped).name == "notes.txt", dropped)

ok2, again, _ = S.save_dropped_file(work, "notes.txt", *body(b"second"))
check("a second drop of the same name is a second file, not an overwrite",
      ok2 and again != dropped and Path(dropped).read_bytes() == b"hello", again)
check("and it keeps the extension while it is at it", again.endswith(".txt"), again)

_, escaped, _ = S.save_dropped_file(work, "../../etc/pass wd.txt", *body(b"x"))
check("a name that tried to be a path is only ever a name",
      Path(escaped).parent == Path(work) / ".claude" / "watchtower-files", escaped)
check("and what is left of it cannot be a separator", "/" not in Path(escaped).name, escaped)
_, hidden, _ = S.save_dropped_file(work, ".bashrc", *body(b"x"))
check("a name cannot make the copy invisible in its own folder",
      not Path(hidden).name.startswith("."), hidden)
_, unnamed, _ = S.save_dropped_file(work, "???", *body(b"x"))
check("a name with nothing usable left in it still lands as something",
      Path(unnamed).name == "dropped-file", unnamed)
_, longname, _ = S.save_dropped_file(work, "a" * 400 + ".log", *body(b"x"))
check("a very long name is shortened here rather than erroring at the disk",
      len(Path(longname).name) <= S.DROP_NAME_MAX and longname.endswith(".log"),
      Path(longname).name)

untouched = io.BytesIO(b"x" * 16)
bad, _, why = S.save_dropped_file(work, "big.bin", untouched, S.DROP_MAX_BYTES + 1)
check("one larger than the drop ceiling is refused rather than written",
      not bad and untouched.tell() == 0, why)
bad, _, why = S.save_dropped_file(work, "empty.bin", io.BytesIO(b""), 0)
check("an empty drop is refused", not bad, why)

# The file is copied as it arrives, so the size of it is never the size of
# anything held in memory — which is the whole reason the ceiling can be high.
class Trickle:
    """A body that hands over far less than asked for, as a socket does."""
    def __init__(self, data: bytes) -> None:
        self.data, self.at, self.biggest = data, 0, 0
    def read(self, count: int) -> bytes:
        chunk = self.data[self.at:self.at + min(count, 70_000)]
        self.at += len(chunk)
        self.biggest = max(self.biggest, count)
        return chunk

big = os.urandom(3 * 1024 * 1024 + 17)
trickle = Trickle(big)
ok4, streamed, _ = S.save_dropped_file(work, "clip.mp4", trickle, len(big))
check("a file arriving in pieces is put together whole",
      ok4 and Path(streamed).read_bytes() == big, streamed)
check("and is never asked for in one piece", trickle.biggest <= S.DROP_CHUNK_BYTES, str(trickle.biggest))
check("with no part file left beside it",
      not list(Path(streamed).parent.glob("*.part")))

# Stopped half way — removed in the browser, or the connection went. What had
# arrived is not left under the name the session would have been told to read.
bad, _, why = S.save_dropped_file(work, "cut-short.mp4", io.BytesIO(b"only this much"), 5000)
check("one that stops part-way is refused and says so", not bad and "one piece" in why, why)
check("and leaves nothing behind, under its own name or a part file's",
      not (S.drop_dir(work) / "cut-short.mp4").exists()
      and not list(S.drop_dir(work).glob("*.part")))

# A disk with no room is found out before the first byte, not at the last.
real_usage = S.shutil.disk_usage
S.shutil.disk_usage = lambda where: type("U", (), {"free": 1024})()
unread = io.BytesIO(b"x" * 4096)
bad, _, why = S.save_dropped_file(work, "nowhere.bin", unread, 4096)
S.shutil.disk_usage = real_usage
check("a file the disk has no room for is refused before it is read",
      not bad and unread.tell() == 0 and "room" in why, why)
# A pasted picture is held to a list of kinds because a screenshot is the only
# thing a clipboard should be offering. A dropped file is not: what was dropped
# is what the session is being asked to read.
ok3, script, _ = S.save_dropped_file(work, "install.sh", *body(b"#!/bin/sh\n"))
check("a dropped file is not judged by its kind, unlike a paste",
      ok3 and script.endswith(".sh"), script)

# ------------------------------------------------------------ the endpoint

# One fake session, in the folder made above. Nothing is running; the endpoint
# only ever wants the folder, and it must come from the panel rather than the
# request — which is what standing in here checks.
config.SAY_ENABLED = True
http.Handler._session_by_id = lambda self, session_id: (  # type: ignore[assignment]
    {"sessionId": "s1", "cwd": work} if session_id == "s1" else None)

httpd = ThreadingHTTPServer(("127.0.0.1", 0), http.Handler)
threading.Thread(target=httpd.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{httpd.server_address[1]}"


def post(body: dict, where: str = "/api/paste-image") -> tuple[int, dict]:
    request = urllib.request.Request(f"{base}{where}", method="POST",
                                     data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


code, data = post({"sessionId": "s1", "mime": "image/png",
                   "data": base64.b64encode(PIXEL).decode()})
check("the endpoint saves and answers with the path", code == 200 and bool(data.get("path")), str(data))
check("and the path it answers with is a file that is there",
      bool(data.get("path")) and Path(data["path"]).exists())

code, data = post({"sessionId": "nobody", "mime": "image/png",
                   "data": base64.b64encode(PIXEL).decode()})
check("a session the panel does not know has nowhere to save to", code == 404, str(data))

code, data = post({"sessionId": "s1", "mime": "text/html", "data": "aGk="})
check("the endpoint refuses what is not a picture", code == 400, str(data))

# A body past the ceiling is read and thrown away rather than held in memory,
# and the answer says which limit it met.
code, data = post({"sessionId": "s1", "mime": "image/png", "data": "A" * (S.POST_MAX_BYTES + 1024)})
check("a body too big for any screenshot is turned away", code == 413, str(data))

# The other endpoint: the drop that had no path. Its body is the file itself,
# and the session and the name are on the address.
def drop(session: str, name: str, data: bytes, claim: int | None = None) -> tuple[int, dict]:
    query = urllib.parse.urlencode({"sessionId": session, "name": name})
    request = urllib.request.Request(f"{base}/api/drop-file?{query}", method="POST", data=data,
                                     headers={"Content-Type": "application/octet-stream"})
    if claim is not None:
        request.add_header("Content-Length", str(claim))
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


code, data = drop("s1", "report.pdf", b"%PDF-1.4")
check("the drop endpoint saves and answers with the path",
      code == 200 and bool(data.get("path")), str(data))
check("and what it answers with is a file that is there, named as dropped",
      bool(data.get("path")) and Path(data["path"]).exists()
      and Path(data["path"]).name == "report.pdf"
      and Path(data["path"]).read_bytes() == b"%PDF-1.4", str(data.get("path")))
# Past the ceiling that JSON bodies have, because this one is not read whole.
roomy = os.urandom(S.POST_MAX_BYTES + 4096)
code, data = drop("s1", "roomy.bin", roomy)
check("a file bigger than any JSON body the panel takes goes through",
      code == 200 and Path(data.get("path") or "/nonexistent").stat().st_size == len(roomy), str(data)[:200])
code, data = drop("nobody", "report.pdf", b"x" * 300_000)
check("a session the panel does not know has nowhere to put a drop either",
      code == 404 and "folder" in str(data.get("message")), str(data))
code, data = drop("s1", "nothing.bin", b"")
check("an empty body is refused by name", code == 400 and "empty" in str(data.get("message")), str(data))

# A length past the ceiling is refused on the header alone. Asked over a bare
# socket, because the point is that the body is never sent or waited for.
import socket  # noqa: E402
with socket.create_connection(httpd.server_address, timeout=10) as raw:
    raw.sendall(f"POST /api/drop-file?sessionId=s1&name=huge.bin HTTP/1.1\r\nHost: x\r\n"
                f"Content-Length: {S.DROP_MAX_BYTES + 1}\r\n\r\n".encode())
    answer = raw.recv(4096).decode(errors="replace")
check("a file past the ceiling is turned away before any of it is read",
      " 413 " in answer.split("\r\n")[0], answer.split("\r\n")[0])
check("and nothing of it was started on disk", not list(S.drop_dir(work).glob("*.part")))

# The gate is the same as sending's, because saving a picture is part of sending.
config.SAY_ENABLED = False
code, data = post({"sessionId": "s1", "mime": "image/png",
                   "data": base64.b64encode(PIXEL).decode()})
check("with sending off, nothing is written either", code == 403, str(data))
code, data = drop("s1", "notes.txt", b"x")
check("and a drop is refused on the same terms", code == 403, str(data))

httpd.shutdown()
print("\nall ok" if not FAILED else f"\n{FAILED} failed")
sys.exit(1 if FAILED else 0)
