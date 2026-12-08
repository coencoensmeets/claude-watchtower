"""The web layer: what the browser may ask for, and what it gets back.

Two rules hold across every route here. A request acts on what the panel
already discovered for the session it names, rather than on a path it was
handed — so no request can point git, a paste or a new session at a folder the
panel is not showing. And anything that acts is behind config.SAY_ENABLED,
which is false unless the panel is bound to loopback and sending is switched on.

There is exactly one exception to the first rule, and it is written down here
because an exception nobody wrote down is a hole. /api/editor takes a path: it
is how a path clicked out of a conversation is opened, which is the whole point
of the paths in a conversation being clickable. It is fenced in three ways —
loopback only, like everything that acts; the path must already exist; and it
must be inside your home folder or the session's own. See _resolve_under.
"""

from __future__ import annotations

import json
import mimetypes
import os
import secrets
import socket
import ssl
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from watchtower import config
from watchtower.agents import list_subagents, read_subagent
from watchtower.shells import background_tasks, read_output
from watchtower.catalog import read_catalog
from watchtower.config import HOME, ROOT, STATIC_DIR
from watchtower.control import (can_pick_folder, new_session, open_editor, pick_folder,
                                show_folder, start_session, terminal_report)
from watchtower.git.actions import git_action
from watchtower.git.message import suggest_message
from watchtower.git.read import read_diff, read_git
from watchtower.forges import (assigned_items, create_issue, hosts as forge_hosts,
                               item_detail, login as forge_login, project_of as project_for,
                               project_items)
from watchtower.gitlab.match import folder_for, index as repo_index, remember as remember_repos
from watchtower.gitlab.start import start_on
from watchtower.input import (
    deliver_later, end_process, is_loopback, say_to_session, session_listening,
)
from watchtower.owned import (
    OWNED_ASK, OWNED_BUSY, OWNED_COMPACT, NEW_SESSION_MODE, OWNED_MODELS, OWNED_MODES, OWNED_QUEUE, _OWNED_LOCK,
    answer_from_panel, load_owned, owned_clear, owned_hold, owned_interrupt, owned_new,
    owned_queued, owned_release, owned_resume, owned_running, owned_say, owned_send_now, owned_set_mode, owned_set_model,
    owned_unqueue, save_owned,
)
from watchtower.past import past_session, past_sessions
from watchtower.sandbox import (
    can_box, create_ssh_key, delete_secret, delete_ssh_key, ensure_image, grant_secrets, is_sandboxed,
    lan_for, load_settings, sandbox_report, secrets_for, set_lan, set_new_sessions, set_packages,
    set_sandboxed, set_secret,
)
from watchtower.paste import (DROP_MAX_BYTES, PASTE_MAX_BYTES, POST_MAX_BYTES,
                              save_dropped_file, save_pasted_image, size_words)
from watchtower.plan import read_plan
from watchtower.listen import address_candidates, chosen_address, set_address, valid_host
from watchtower.wslnet import allow_port, phone_reach
from watchtower import tailnet
from watchtower.proc import proc_gone
from watchtower.qr import svg as qr_svg
from watchtower.skills import read_skills, set_skill
from watchtower import previews
from watchtower import schedules
from watchtower import route as router
from watchtower.rows import (
    _KEPT, _KEPT_LOCK, drop_unpinned_row, forget_row, keep_row, kept_rows, pin_row, unpin_row,
)
from watchtower.store import STORE
from watchtower.tmux import answer_permission, answer_question, pane_of, skip_question
from watchtower.tmux import set_mode as set_tmux_mode
from watchtower.transcript import (
    TRANSCRIPT_LIMIT_MAX, has_conversation, read_change, read_permission_mode, read_transcript,
)
from watchtower.update import do_update, read_channel, read_update, write_channel, running_here
from watchtower.usage import read_usage
from watchtower.windows import (
    WINDOWS, activate, clean_name, identify_and_pair, load_names, load_pairs, resolve_window,
    save_names, save_pairs, select_window, shown_name, window_title,
)


# Every route the panel answers, filled in by the decorator on each handler.
# A table rather than a chain of `if path ==`: it is the same dispatch, but the
# set of routes is a value the panel can look at rather than control flow.
ROUTES: dict[tuple[str, str], str] = {}
# The POSTs whose body the handler reads for itself; see route().
RAW_ROUTES: set[tuple[str, str]] = set()


class _Counted:
    """A request body being read, which knows how much of it has been.

    What is left unread decides what happens to the connection afterwards, and
    whether the reading stopped because the other end did.
    """

    def __init__(self, stream) -> None:
        self.stream = stream
        self.taken = 0
        self.broken = False

    def read(self, count: int) -> bytes:
        try:
            chunk = self.stream.read(count)
        except OSError:
            self.broken = True
            raise
        if not chunk:
            self.broken = True
        self.taken += len(chunk)
        return chunk


def route(method: str, path: str, raw: bool = False):
    """Register the method below as the handler for one exact path.

    `raw` is for a POST whose body is not JSON to be read whole — a file, which
    the handler reads off the socket itself and takes no arguments for.
    """
    def mark(handler):
        if (method, path) in ROUTES:
            raise RuntimeError(f"{method} {path} is already handled by {ROUTES[(method, path)]}")
        ROUTES[(method, path)] = handler.__name__
        if raw:
            RAW_ROUTES.add((method, path))
        return handler
    return mark


# What every route that runs a turn from the panel says when it cannot.
OFF_HERE = ("Running turns here is off because the panel is not bound to loopback")


# The cookie the key is remembered in, so it is typed on a phone once rather
# than once per page. HttpOnly: no script has any business reading it, and the
# panel's own scripts never need to — the browser sends it with every request
# they make, including the fetches for the modules themselves.
# Longer than the file has any business being, and short enough that a browser
# is not handed a megabyte of prose to lay out.
CHANGELOG_MAX = 200_000


KEY_COOKIE = "wt-key"
KEY_PARAM = "k"
# A year. The key does not expire on its own — it is the same key until it is
# replaced with --new-key — so a shorter life would only mean typing it again
# for no gain.
KEY_MAX_AGE = 365 * 24 * 3600


# What a request without the key gets. Deliberately says nothing about the
# machine, the sessions on it, or whether the key it showed was close: only that
# there is a key and where the panel prints it.
NO_KEY_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>claude-watchtower</title>
<style>
  html { color-scheme: light dark }
  body { font: 16px/1.5 system-ui, sans-serif; margin: 0; display: grid; place-items: center;
         min-height: 100dvh; padding: 24px; text-align: center }
  code { padding: 2px 6px; border-radius: 4px; background: color-mix(in srgb, currentColor 12%, transparent) }
  p { max-width: 34em }
</style></head>
<body><div>
  <h1>This panel needs its key</h1>
  <p>Open it with the key on the end: <code>?k=&hellip;</code></p>
  <p>The panel prints the whole address, key and all, in the terminal it is
     running in. Typing it once is enough — this browser remembers it.</p>
</div></body></html>
""".encode()



# How many folders one listing hands back. A home folder with thousands of
# entries is somebody's downloads, not a place to scroll a phone through.
FOLDER_LIST_MAX = 500


def _home_folder(raw: str) -> tuple[Path | None, str]:
    """A folder named in a request, resolved and held inside your home — or None
    and why not. What the panel's folder browser lists and starts a session in.
    Resolved before it is judged, so a symlink out of home is outside it."""
    if not raw:
        return None, "No folder given"
    try:
        spot = Path(raw).expanduser().resolve()
        home = Path(HOME).resolve()
    except (OSError, RuntimeError):
        return None, "That folder cannot be read"
    if spot != home and home not in spot.parents:
        return None, "Only folders inside your home folder can be opened"
    if not spot.is_dir():
        return None, f"That is not a folder: {spot}"
    return spot, ""


def _resolve_under(raw: str, cwd: str, repo_root: str,
                   *, temp: bool = False) -> tuple[Path | None, str]:
    """A path from a message, made absolute and judged — or None and why not.

    The two refusals are worth telling apart on screen. "It is not there" is
    about the path, and usually means the message is older than the file; "it is
    outside" is about the panel, and means it will not go looking there however
    real the path is.

    Judged against three roots — your home folder, the session's working folder
    and its repository — because those are what a path written in this session's
    transcript can be about. Everything else on the machine is somebody else's
    business, and a panel that opens any path a message contains is a panel that
    opens whatever a message can be made to contain.

    `temp` adds a fourth: the system temporary folder, which is where a
    screenshot lands by habit — `/tmp/plot.png` is how a picture usually arrives
    in a conversation, and a rule that refuses it makes the pictures in messages
    not work for the commonest case there is. It is granted to /api/file, which
    reads a picture, and not to /api/editor, which starts a process.

    Resolved first, and by the filesystem: `..` cannot climb out of the roots
    afterwards, and neither can a symlink that points out of them.
    """
    if not raw or "\x00" in raw or len(raw) > 4096:
        return None, "That is not a path this panel will open"
    spot = Path(raw).expanduser()
    if not spot.is_absolute():
        if not cwd:
            return None, "That session has no folder to read that path against"
        spot = Path(cwd) / spot
    try:
        spot = spot.resolve(strict=True)
    except (OSError, RuntimeError):
        return None, f"Nothing is there now: {raw}"
    roots = [Path(HOME)] + [Path(p) for p in (cwd, repo_root) if p]
    if temp:
        roots.append(Path(tempfile.gettempdir()))
    for root in roots:
        try:
            if spot == root.resolve() or root.resolve() in spot.parents:
                return spot, ""
        except (OSError, RuntimeError):
            continue
    return None, ("That path is outside your home folder and this session's, "
                  "so the panel will not open it")



class Handler(BaseHTTPRequestHandler):
    server_version = "claude-watchtower"

    # Set on the one response that answers a request carrying the key in its
    # query, so the browser has it for every request after. An attribute on the
    # class, not the instance: a handler is made per request, and this is how
    # _send knows without every caller having to pass it along.
    _keep_key = False

    def log_message(self, *args) -> None:  # keep the console quiet
        pass

    # --- who may ask
    #
    # Nothing below this line runs for a request that cannot show the key, and
    # the key only exists when the panel is reachable from off this machine. On
    # loopback there is no key and no check: the only thing that can open the
    # socket is already sitting at the keyboard.

    def _key_shown(self) -> bool:
        want = config.ACCESS_KEY
        if not want:
            return True
        # This machine, whatever the panel is bound to. A phone is not this
        # machine; a browser on the desktop running it is, and asking it for a
        # key would be asking it to prove it is where it plainly is.
        if is_loopback(self.client_address[0]):
            return True
        query = parse_qs(urlparse(self.path).query)
        given = (query.get(KEY_PARAM) or [""])[0]
        if given and secrets.compare_digest(given, want):
            self._keep_key = True
            return True
        for crumb in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = crumb.strip().partition("=")
            if name == KEY_COOKIE and secrets.compare_digest(value, want):
                return True
        return False

    def _no_key(self) -> None:
        """Turned away. The API says so in its own language, so a poll from a
        page whose cookie has been cleared reports it rather than parsing HTML
        as if it were state."""
        if self.path.startswith("/api/"):
            self._json({"ok": False, "message": "This panel needs its key"}, 403)
        else:
            self._send(403, NO_KEY_PAGE, "text/html; charset=utf-8")

    # --- helpers

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self._keep_key and config.ACCESS_KEY:
            # Lax rather than Strict: a phone opening the panel from a QR code,
            # a chat message or a note to itself arrives as a cross-site
            # navigation, and Strict would drop the cookie on exactly that
            # first visit. HttpOnly for the reason above; no Secure, because
            # the panel is http on a local address and marking it Secure would
            # mean the browser never sent it at all.
            self.send_header("Set-Cookie", f"{KEY_COOKIE}={config.ACCESS_KEY}; Path=/; "
                                           f"Max-Age={KEY_MAX_AGE}; HttpOnly; SameSite=Lax")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, payload: dict, code: int = 200) -> None:
        self._send(code, json.dumps(payload).encode(), "application/json; charset=utf-8")

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            # A pasted picture arrives base64'd inside the JSON, which is the one
            # thing here big enough to be worth a ceiling. Over it, the body is
            # read and thrown away — read, so the connection stays usable, and
            # thrown away, so nothing decides to hold 200 MB in memory because a
            # header said to.
            if length > POST_MAX_BYTES:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 65536))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                return {"oversize": True}
            return json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError):
            return {}

    def _session_by_id(self, session_id: str) -> dict | None:
        for session in STORE.snapshot()["sessions"]:
            if session["sessionId"] == session_id:
                return session
        return None

    def _row_for(self, session_id: str) -> dict | None:
        """The kept row for this session, keeping it now if it is not kept yet.

        Every path that runs something on a session needs the same two things —
        an id and a folder — and a kept row is where they live once the process
        is gone. But a session whose terminal has closed is still on the list for
        a while without being kept, and both *Run it here* and *In a terminal*
        are offered on such a row: nothing holds its transcript, which is the
        only condition either one cares about. Refusing them with "that session
        is not being kept" reported an internal bookkeeping state as if it were
        a fact about the session.

        So the row is kept here, as part of acting on it. It is the same thing
        adopting does before it signals anything, and for the same reason: the
        row is what carries the id and the folder once the session file goes.
        """
        entry = kept_rows().get(session_id)
        if entry:
            return entry
        session = self._session_by_id(session_id)
        if not session or not session.get("cwd"):
            return None
        keep_row({
            "sessionId": session_id, "name": session["defaultName"], "cwd": session["cwd"],
            "startedAt": session["startedAt"], "lastSeen": time.time(),
            "version": session["version"], "kind": session["kind"],
        })
        return kept_rows().get(session_id)

    def _session_repo(self, session_id: str) -> str | None:
        """The working tree a git request may act in — the session's own, or none.

        The root never comes from the request. Everything git runs against what
        the panel already discovered for the session it was asked about, so no
        request can point git at a repository the panel is not showing.
        """
        session = self._session_by_id(session_id)
        return (session or {}).get("repoRoot") or None

    # --- routes
    #
    # One table, filled by the decorator above each handler. Core routes are
    # matched first and by exact path, so nothing can shadow /api/state, and an
    # unknown /api/ path is a 404 rather than a file read.

    def do_GET(self) -> None:
        # A preview's token is its own key; see watchtower/previews.py for why
        # it cannot lean on the panel's.
        if self.path.startswith("/preview/"):
            self._serve_preview()
            return
        if not self._key_shown():
            self._no_key()
            return
        path = self.path.split("?", 1)[0]
        handler = ROUTES.get(("GET", path))
        if handler:
            getattr(self, handler)()
            return
        self._serve_page(path)

    def do_POST(self) -> None:
        if not self._key_shown():
            # The body goes unread, which is the point: nothing about a request
            # from a stranger is looked at, let alone acted on.
            self._no_key()
            return
        path = self.path.split("?", 1)[0]
        handler = ROUTES.get(("POST", path))
        if not handler:
            self._send(404, b"not found", "text/plain")
            return
        if ("POST", path) in RAW_ROUTES:
            # The body is a file, and too big to be read before deciding what to
            # do with it: the handler takes it off the socket a chunk at a time.
            getattr(self, handler)()
            return
        # Read once here rather than in every handler: they all want the body,
        # and all but a couple want the session it names.
        payload = self._body()
        getattr(self, handler)(payload, str(payload.get("sessionId") or ""))

    def _serve_page(self, path: str) -> None:
        """Anything that is not an API route is the built frontend, or nothing."""
        if path in ("/", "/index.html"):
            self._serve_static("index.html", "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        # The stylesheet, the modules it imports, the fonts — whatever the build
        # put in dist/. The confinement check in _serve_static is what keeps that
        # honest: only files under the served directory.
        self._serve_static(path)


    @route("GET", "/api/state")
    def _get_state(self) -> None:
        self._json({**STORE.snapshot(), "previews": previews.read_previews(),
                    "starred": previews.read_starred(),
                    # Whether this browser is on this computer: what only this
                    # computer may change (the sandbox's shared settings) is
                    # drawn read-only anywhere else.
                    "thisComputer": is_loopback(self.client_address[0]),
                    # Light: no history and no output, which /api/schedules has.
                    "schedules": [{k: v for k, v in t.items() if k != "history"}
                                  | ({"last": {k: v for k, v in t["last"].items() if k != "output"}}
                                     if t.get("last") else {})
                                  for t in schedules.read_schedules()]})

    # --- scheduled tasks: a prompt or a command, later or on repeat

    @route("GET", "/api/schedules")
    def _get_schedules(self) -> None:
        """One task in full, runs and output included; or every task in a folder."""
        query = parse_qs(urlparse(self.path).query)
        task_id = (query.get("id") or [""])[0]
        if task_id:
            task = schedules.get(task_id)
            self._json({"ok": bool(task), "task": task}, 200 if task else 404)
            return
        where = {"sessionId": (query.get("sessionId") or [""])[0], "cwd": (query.get("cwd") or [""])[0]}
        cwd = None
        if any(where.values()):
            cwd, why = self._schedule_folder(where)
            if not cwd:
                self._json({"ok": False, "message": why}, 404)
                return
        self._json({"ok": True, "tasks": schedules.read_schedules(cwd)})

    def _schedule_folder(self, payload: dict) -> tuple[str | None, str]:
        """The folder a task is for: a session's own, or one named and held
        inside home the way the folder browser holds it."""
        if payload.get("cwd"):
            spot, why = _home_folder(str(payload["cwd"]))
            return (str(spot), "") if spot else (None, why)
        session_id = str(payload.get("sessionId") or "")
        session = self._session_by_id(session_id) if session_id else None
        cwd = (session or {}).get("cwd") or (kept_rows().get(session_id) or {}).get("cwd") or ""
        return (cwd, "") if cwd else (None, "Say which folder: a session, or a folder inside home")

    @route("POST", "/api/schedules")
    def _post_schedules(self, payload: dict, session_id: str) -> None:
        """Add a task, or change the one `id` names."""
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        fields = {k: payload.get(k) for k in ("id", "title", "kind", "text", "at", "every", "mode",
                                              "session", "timeout", "enabled", "createdBy", "starred")}
        if payload.get("targetSession"):
            fields["sessionId"] = str(payload["targetSession"])
        if not fields["id"]:
            cwd, why = self._schedule_folder(payload)
            if not cwd:
                self._json({"ok": False, "message": why}, 400)
                return
            fields["cwd"] = cwd
        task, why = schedules.save_task(fields)
        if task is None:
            self._json({"ok": False, "message": why}, 409)
            return
        self._json({"ok": True, "task": task, "message": f"Scheduled {task['title']!r}"})

    @route("POST", "/api/schedules/remove")
    def _post_schedules_remove(self, payload: dict, session_id: str) -> None:
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        gone = schedules.remove(str(payload.get("id") or ""))
        self._json({"ok": gone, "message": "Removed" if gone else "No such task"}, 200 if gone else 404)

    @route("POST", "/api/schedules/enable")
    def _post_schedules_enable(self, payload: dict, session_id: str) -> None:
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        task = schedules.set_enabled(str(payload.get("id") or ""), payload.get("enabled") is not False)
        self._json({"ok": bool(task), "task": task,
                    "message": ("Resumed" if task["enabled"] else "Paused") if task else "No such task"},
                   200 if task else 404)

    @route("POST", "/api/schedules/star")
    def _post_schedules_star(self, payload: dict, session_id: str) -> None:
        """Star a task, so it is listed under the sessions whether or not a
        session in its folder is; or take the star off."""
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        task = schedules.set_starred(str(payload.get("id") or ""), payload.get("starred") is not False)
        self._json({"ok": bool(task), "task": task,
                    "message": ("Starred" if task["starred"] else "Unstarred") if task else "No such task"},
                   200 if task else 404)

    @route("POST", "/api/schedules/run")
    def _post_schedules_run(self, payload: dict, session_id: str) -> None:
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        ok, said = schedules.start_run(str(payload.get("id") or ""))
        self._json({"ok": ok, "message": said}, 200 if ok else 409)

    # --- previews: pages a session made, for you to look at

    PREVIEW_MAX = 64 * 1024 * 1024
    # Scripts run, forms post, links open — but the page gets an origin of its
    # own, so it cannot read the panel's cookie or call the panel's API as the
    # panel. A page Claude wrote is still a page that loads things off the web.
    PREVIEW_SANDBOX = ("sandbox allow-scripts allow-forms allow-popups allow-modals "
                       "allow-downloads allow-popups-to-escape-sandbox")

    @route("POST", "/api/previews")
    def _post_previews(self, payload: dict, session_id: str) -> None:
        """A session showing you something it made. `target` is a path to a page
        or a folder with an index.html, or an http(s) address.

        A path is fenced like /api/file's: it must exist and sit inside your
        home folder, the session's own folder or the temporary folder. And the
        folder it is in must not be one of those roots itself, because that
        whole folder is what the preview's address can read."""
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        session = self._session_by_id(session_id)
        entry = kept_rows().get(session_id) or {}
        if not session and not entry:
            self._json({"ok": False, "message": "No session with that id"}, 404)
            return
        cwd = (session or {}).get("cwd") or entry.get("cwd") or ""
        target = str(payload.get("target") or "").strip()
        spot = None
        if not target.startswith(("http://", "https://")):
            spot, refused = _resolve_under(target, cwd, (session or {}).get("repoRoot") or "", temp=True)
            if spot is None:
                self._json({"ok": False, "message": refused}, 404)
                return
            folder = spot if spot.is_dir() else spot.parent
            broad = {Path(HOME).resolve(), Path(tempfile.gettempdir()).resolve(), Path("/").resolve()}
            if folder in broad:
                self._json({"ok": False, "message":
                            f"{folder} is too broad to serve; put the page in a folder of its own"}, 409)
                return
        made, refused = previews.make_entry(target, spot, str(payload.get("title") or ""))
        if made is None:
            self._json({"ok": False, "message": refused}, 409)
            return
        row = previews.add_preview(session_id, made)
        out = {"ok": True, "preview": row, "message": f"Shown in the panel as {row['title']!r}"}
        if row["kind"] == "file":
            out["path"] = previews.preview_path(row)
        self._json(out)

    @route("POST", "/api/previews/remove")
    def _post_previews_remove(self, payload: dict, session_id: str) -> None:
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        gone = previews.remove_preview(session_id, str(payload.get("id") or ""))
        self._json({"ok": gone, "message": "Removed" if gone else "No such preview"}, 200 if gone else 404)

    @route("POST", "/api/previews/star")
    def _post_previews_star(self, payload: dict, session_id: str) -> None:
        """Star one of a session's previews, so it is listed under the sessions
        and stays openable after the session has gone."""
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        want = str(payload.get("id") or "")
        row = next((r for r in previews.read_previews().get(session_id) or [] if r.get("id") == want), None)
        if row is None:
            self._json({"ok": False, "message": "No such preview"}, 404)
            return
        session = self._session_by_id(session_id)
        entry = kept_rows().get(session_id) or {}
        cwd = (session or {}).get("cwd") or entry.get("cwd") or ""
        made = previews.star(row, session_id, cwd)
        self._json({"ok": True, "star": made, "message": f"Starred {made['title']!r}"})

    @route("POST", "/api/starred/remove")
    def _post_starred_remove(self, payload: dict, session_id: str) -> None:
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        gone = previews.unstar(str(payload.get("id") or ""))
        self._json({"ok": gone, "message": "Unstarred" if gone else "No such site"}, 200 if gone else 404)

    @route("POST", "/api/starred/rename")
    def _post_starred_rename(self, payload: dict, session_id: str) -> None:
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        row = previews.rename_star(str(payload.get("id") or ""), str(payload.get("title") or ""))
        self._json({"ok": bool(row), "message": "Renamed" if row else "No such site, or no name"},
                   200 if row else 404)

    def _serve_preview(self) -> None:
        """/preview/<token>/<path>: a file from the folder a preview was made for."""
        rest = urlparse(self.path).path[len("/preview/"):]
        token, _, inner = rest.partition("/")
        row = previews.find(token)
        if row is None:
            self._send(404, b"no such preview", "text/plain; charset=utf-8")
            return
        if not inner and not self.path.split("?", 1)[0].endswith("/"):
            # /preview/<token> alone: send it to the page, so relative links in
            # the page resolve inside the folder rather than beside it.
            self.send_response(302)
            self.send_header("Location", previews.preview_path(row))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        spot = previews.resolve_file(row, unquote(inner or row.get("entry") or ""))
        if spot is None:
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        try:
            if spot.stat().st_size > self.PREVIEW_MAX:
                self._send(413, b"too big to preview", "text/plain; charset=utf-8")
                return
            body = spot.read_bytes()
        except OSError:
            self._send(404, b"could not read it", "text/plain; charset=utf-8")
            return
        kind = mimetypes.guess_type(spot.name)[0] or "application/octet-stream"
        if kind.startswith("text/") or kind in ("application/javascript", "image/svg+xml"):
            kind += "; charset=utf-8"
        if spot.suffix.lower() in (".md", ".markdown"):
            kind = "text/plain; charset=utf-8"
        if kind.startswith("text/html"):
            body = previews.with_pin_script(body)
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", self.PREVIEW_SANDBOX)
        # The sandboxed page's origin is opaque, so its module scripts and fonts
        # are cross-origin fetches as far as the browser is concerned.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Content-Type-Options", "nosniff")
        # The page is being worked on; reload has to show the latest.
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    @route("GET", "/api/changelog")
    def _get_changelog(self) -> None:
        """The changelog, as it is written down in the checkout.

        Read from disk on every ask rather than held: it changes when the panel
        updates itself, which is exactly when a held copy would be the old one.
        Sent as text for the browser to render, the way a message is — nothing
        here builds HTML out of a file.
        """
        path = ROOT / "CHANGELOG.md"
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:CHANGELOG_MAX]
            when = path.stat().st_mtime
        except OSError:
            # A tarball without it, or a checkout where it has been removed. The
            # button that asks for this is hidden on this answer rather than
            # opening an empty dialog.
            self._json({"ok": False, "message": "This copy of the panel has no changelog"}, 404)
            return
        self._json({"ok": True, "text": text, "at": when})

    @route("GET", "/api/reach")
    def _get_reach(self) -> None:
        """Where a phone should point, for the settings page to show.

        The address is looked up now rather than at startup: a laptop moves
        between networks, and a code pointing at the address it had this morning
        is worse than no code at all. Only a request that got this far sees the
        key, which is the same rule as everything else here — and on loopback
        there is no key to see.
        """
        candidates = address_candidates() if config.SERVE_LAN else []
        where, source = chosen_address(candidates) if config.SERVE_LAN else (None, "auto")
        key = config.ACCESS_KEY or ""
        url = f"http://{where}:{config.SERVE_PORT}/{f'?k={key}' if key else ''}" if where else ""
        self._json({
            "ok": True,
            "lan": config.SERVE_LAN,
            "address": where or "",
            # Every address a phone might reach, and how this one was settled
            # on: picked in Settings, set in the environment, or worked out.
            "candidates": candidates,
            "addressSource": source,
            # Changing it changes what every phone is told, so only somebody at
            # this machine may — the same rule as switching Tailscale.
            "canPick": is_loopback(self.client_address[0]) and source != "env",
            "port": config.SERVE_PORT,
            "key": key,
            "url": url,
            # Under WSL, what Windows does with a phone's connection before
            # Linux sees it — the usual reason the code scans and nothing opens.
            "wsl": phone_reach(config.SERVE_PORT) if where else None,
            # The way in from anywhere: this machine's address on its tailnet,
            # with the same key on the end. None on a --local panel, which has
            # nothing for a phone to open on any network.
            "tailnet": self._tailnet_reach() if config.SERVE_LAN else None,
        })

    def _tailnet_reach(self) -> dict:
        found = dict(tailnet.status())
        key = config.ACCESS_KEY or ""
        tail = f"/{f'?k={key}' if key else ''}"
        if found.get("address"):
            found["url"] = f"http://{found['address']}:{config.SERVE_PORT}{tail}"
            # Over https when there is a certificate for the name: the microphone,
            # notifications and the clipboard only exist on a secure page.
            tls = tailnet.tls_state()
            found["https"] = {**tls, "admin": tailnet.TLS_ADMIN_URL,
                              "url": f"https://{tls['name']}:{config.SERVE_PORT}{tail}" if tls["ok"] else ""}
        # Turning it on or off changes the machine, and from the phone turning it
        # off would cut the phone off — so only somebody at this machine may.
        found["canSwitch"] = is_loopback(self.client_address[0])
        return found

    @route("POST", "/api/reach/address")
    def _post_reach_address(self, payload: dict, session_id: str) -> None:
        """Pick the address a phone is handed, or (empty) go back to the panel
        working it out. An address or a host name; from this machine only."""
        if not is_loopback(self.client_address[0]):
            self._json({"ok": False, "message": "Only this computer can change the address"}, 403)
            return
        address = str(payload.get("address") or "").strip()
        if address and not valid_host(address):
            self._json({"ok": False, "message": "That is not an address or a host name"}, 400)
            return
        set_address(address or None)
        where, source = chosen_address()
        self._json({"ok": True, "address": where, "addressSource": source,
                    "message": f"Phones are now told {where}" if where else "Back to working it out"})

    @route("POST", "/api/reach/tailnet")
    def _post_reach_tailnet(self, payload: dict, session_id: str) -> None:
        """Join or leave the tailnet. Loopback only, whatever the key says: a
        login link handed to a phone is a way to put this laptop on somebody
        else's tailnet, and leaving from the phone strands the phone."""
        if not config.SERVE_LAN or not is_loopback(self.client_address[0]):
            self._json({"ok": False, "message": "Only this computer can switch that"}, 403)
            return
        ok, message, _ = tailnet.turn_on() if payload.get("on") else tailnet.turn_off()
        # The certificate follows the machine on or off the tailnet. In the
        # background: the first fetch can take half a minute.
        threading.Thread(target=tailnet.refresh_tls, daemon=True).start()
        self._json({"ok": ok, "message": message, "tailnet": self._tailnet_reach()},
                   200 if ok else 409)

    @route("POST", "/api/reach/tls")
    def _post_reach_tls(self, payload: dict, session_id: str) -> None:
        """Fetch the tailnet certificate again now — after switching HTTPS on in
        the admin console, say. Loopback only, like the switch it sits under."""
        if not config.SERVE_LAN or not is_loopback(self.client_address[0]):
            self._json({"ok": False, "message": "Only this computer can do that"}, 403)
            return
        state = tailnet.refresh_tls()
        self._json({"ok": state["ok"], "message": "Serving https" if state["ok"] else state["message"],
                    "tailnet": self._tailnet_reach()}, 200 if state["ok"] else 409)

    @route("POST", "/api/reach/firewall")
    def _post_reach_firewall(self, payload: dict, session_id: str) -> None:
        """Ask Windows to let the network in to this port. Raises a UAC prompt
        on the desktop, so it only ever happens with someone at the machine
        saying yes — and behind the same gate as the update button, since it
        changes the machine rather than reading it."""
        if not config.SAY_ENABLED or not config.SERVE_LAN:
            self._json({"ok": False, "message": "Not available on this panel"}, 403)
            return
        ok, message = allow_port(config.SERVE_PORT)
        self._json({"ok": ok, "message": message,
                    "wsl": phone_reach(config.SERVE_PORT)}, 200 if ok else 409)

    @route("GET", "/api/skills")
    def _get_skills(self) -> None:
        """The recommended Claude Code add-ons, and which are installed."""
        self._json(read_skills())

    @route("POST", "/api/skills")
    def _post_skills(self, payload: dict, session_id: str) -> None:
        """Install or remove one. It changes Claude Code's own configuration for
        every session on the machine, so only this computer may, whatever the
        key says, and only where the panel may act at all."""
        if not config.SAY_ENABLED or not is_loopback(self.client_address[0]):
            self._json({"ok": False, "message": "Only this computer can change that"}, 403)
            return
        ok, message = set_skill(str(payload.get("id") or ""), bool(payload.get("on")))
        self._json({"ok": ok, "message": message, **read_skills()}, 200 if ok else 409)

    @route("GET", "/api/terminal")
    def _get_terminal(self) -> None:
        """Whether *Open in terminal* can work on this machine, for the settings page.

        A GET with no session in it, because neither answer is about a session:
        the terminal the panel would open and the `claude` it would run are the
        same for every row, and a reader who has not opened a row yet is exactly
        the reader who needs telling.
        """
        self._json({"ok": True, **terminal_report()})

    @route("GET", "/api/qr")
    def _get_qr(self) -> None:
        """The same address as a code to point a camera at.

        Drawn here rather than in the browser because the panel has no packages
        and the encoder is a hundred lines of arithmetic either way — and here it
        can be checked against a reference encoder in a test.
        """
        where = chosen_address()[0] if config.SERVE_LAN else None
        # ?via=tailnet draws the tailnet address instead: the one that works
        # from anywhere, once this machine is on it.
        scheme = "http"
        if config.SERVE_LAN and parse_qs(urlparse(self.path).query).get("via") == ["tailnet"]:
            where = tailnet.status().get("address") or None
            tls = tailnet.tls_state()
            if where and tls["ok"]:
                where, scheme = tls["name"], "https"
        if not where:
            self._send(404, b"nothing to point at", "text/plain; charset=utf-8")
            return
        key = config.ACCESS_KEY or ""
        url = f"{scheme}://{where}:{config.SERVE_PORT}/{f'?k={key}' if key else ''}"
        try:
            drawn = qr_svg(url)
        except ValueError:
            # A URL longer than a version 6 code holds. The settings page shows
            # the address as text regardless, so this is a missing picture
            # rather than a missing way in.
            self._send(404, b"that address is too long to draw", "text/plain; charset=utf-8")
            return
        self._send(200, drawn.encode(), "image/svg+xml; charset=utf-8")

    @route("GET", "/api/transcript")
    def _get_transcript(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        session_id = (query.get("sessionId") or [""])[0]
        session = self._session_by_id(session_id)
        if not session:
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        try:
            limit = max(1, min(TRANSCRIPT_LIMIT_MAX, int((query.get("limit") or ["60"])[0])))
        except ValueError:
            limit = 60
        # The subagents are read here rather than in the transcript reader: that
        # module is what agents.py reads, so it cannot read agents.py back.
        self._json(read_transcript(session_id, session["cwd"], limit,
                                   agents=list_subagents(session_id, session["cwd"])))

    @route("GET", "/api/change")
    def _get_change(self) -> None:
        # The whole of one file change, for a preview in the chat that was
        # clicked. A read of the same transcript the chat came from, so it
        # needs nothing the chat did not already have.
        query = parse_qs(urlparse(self.path).query)
        session_id = (query.get("sessionId") or [""])[0]
        session = self._session_by_id(session_id)
        if not session:
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        found = read_change(session_id, session["cwd"], (query.get("id") or [""])[0])
        self._json(found, 200 if found["ok"] else 404)

    @route("GET", "/api/subagent")
    def _get_subagent(self) -> None:
        # One subagent's conversation, for a tool row in the chat that was
        # tapped. The same shape as /api/transcript, because a subagent's
        # conversation is a conversation and the panel already draws those.
        query = parse_qs(urlparse(self.path).query)
        session_id = (query.get("sessionId") or [""])[0]
        session = self._session_by_id(session_id)
        if not session:
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        try:
            limit = max(1, min(TRANSCRIPT_LIMIT_MAX, int((query.get("limit") or ["60"])[0])))
        except ValueError:
            limit = 60
        found = read_subagent(session_id, session["cwd"],
                              (query.get("agentId") or [""])[0], limit)
        self._json(found, 200 if found["ok"] else 404)

    @route("GET", "/api/shell-output")
    def _get_shell_output(self) -> None:
        # The tail of what a background command has written, for a chip in the
        # strip over the composer that was tapped. Only a task this session is
        # known to have backgrounded: the id is checked against the session's
        # own list, not just its shape, before any file is opened.
        query = parse_qs(urlparse(self.path).query)
        session_id = (query.get("sessionId") or [""])[0]
        session = self._session_by_id(session_id)
        if not session:
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        task_id = (query.get("taskId") or [""])[0]
        if task_id not in {task["taskId"] for task in background_tasks(session_id, session["cwd"])}:
            self._json({"ok": False, "message": "That command is not one this session started"}, 404)
            return
        found = read_output(session_id, task_id)
        self._json(found, 200 if found["ok"] else 404)

    # What a picture in a conversation may be, and how much of one is worth
    # sending to a browser. The suffix list is the second half of the fence
    # around this route — the first is that the path has to resolve inside your
    # home folder or the session's own, exactly as /api/editor's does.
    PICTURES = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".webp": "image/webp", ".avif": "image/avif",
        ".bmp": "image/bmp", ".svg": "image/svg+xml",
    }
    PICTURE_MAX = 32 * 1024 * 1024

    @route("GET", "/api/file")
    def _get_file(self) -> None:
        """A picture named in a message, so the message can show it.

        The second request in this panel that takes a path rather than a
        session, and behind the same fence as the first: it must exist, and it
        must resolve inside your home folder or the session's own. On top of
        that it must be a picture — the suffix list above — because a route that
        will hand over any readable file is a route for reading files, and that
        is not what this is for.

        Not behind SAY_ENABLED, unlike /api/editor. Nothing here acts on the
        machine: it reads a file the panel is already showing the path of, to
        the same browser, over the same connection. Holding it to loopback would
        mean a phone showing a message full of alt text and nothing else.

        `Content-Security-Policy: sandbox` for the SVG case. An SVG loaded
        through `<img>` cannot run script anyway — every browser disables it —
        but the header is what makes that true of the URL as well, for anyone
        who opens the picture in a tab of its own.
        """
        query = parse_qs(urlparse(self.path).query)
        session_id = (query.get("sessionId") or [""])[0]
        session = self._session_by_id(session_id)
        entry = kept_rows().get(session_id) or {}
        cwd = (session or {}).get("cwd") or entry.get("cwd") or ""
        spot, refused = _resolve_under((query.get("path") or [""])[0], cwd,
                                       (session or {}).get("repoRoot") or "", temp=True)
        if spot is None:
            self._send(404, refused.encode(), "text/plain; charset=utf-8")
            return
        kind = self.PICTURES.get(spot.suffix.lower())
        if not kind or not spot.is_file():
            self._send(415, b"that is not a picture", "text/plain; charset=utf-8")
            return
        try:
            if spot.stat().st_size > self.PICTURE_MAX:
                self._send(413, b"that picture is too big to send", "text/plain; charset=utf-8")
                return
            body = spot.read_bytes()
        except OSError:
            self._send(404, b"could not read it", "text/plain; charset=utf-8")
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
        # A picture in a transcript does not change: the same path is written
        # once and read on every poll that redraws the message.
        self.send_header("Cache-Control", "private, max-age=300")
        self.end_headers()
        self.wfile.write(body)

    @route("GET", "/api/usage")
    def _get_usage(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        session_id = (query.get("sessionId") or [""])[0]
        session = self._session_by_id(session_id)
        if not session:
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        self._json(read_usage(session_id, session["cwd"]))

    # --- Sessions: the other conversations in this folder, and going back to one

    @route("GET", "/api/past")
    def _get_past(self) -> None:
        # What `/resume` would offer in this session's folder. The folder is the
        # session's own, never one named in the request — the same rule the git
        # routes keep — so this lists nothing the panel is not already showing.
        query = parse_qs(urlparse(self.path).query)
        session_id = (query.get("sessionId") or [""])[0]
        session = self._session_by_id(session_id)
        cwd = (session or {}).get("cwd") or (kept_rows().get(session_id) or {}).get("cwd") or ""
        if not cwd:
            self._json({"ok": False, "message": "That session has no folder"}, 404)
            return
        found, more = past_sessions(cwd)
        # The ones on the list already are opened by selecting them: a second
        # process on a transcript something is holding is the one thing never to do.
        on_list = {x["sessionId"] for x in STORE.snapshot()["sessions"]}
        self._json({
            "ok": True, "cwd": cwd, "more": more, "canOpen": config.SAY_ENABLED,
            "sessions": [{**x, "current": x["sessionId"] == session_id,
                          "onList": x["sessionId"] in on_list} for x in found],
        })

    @route("POST", "/api/past/open")
    def _post_past_open(self, payload: dict, session_id: str) -> None:
        # Bringing one back as a row the panel runs. The request names the session
        # it was asked from and the conversation it wants; the folder comes off
        # the first, and the second has to be a transcript in that folder.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        session = self._session_by_id(session_id)
        cwd = (session or {}).get("cwd") or (kept_rows().get(session_id) or {}).get("cwd") or ""
        past_id = str(payload.get("pastId") or "")
        found = past_session(cwd, past_id) if cwd else None
        if not found:
            self._json({"ok": False, "message": "There is no such conversation in this folder"}, 404)
            return
        if self._session_by_id(past_id):
            self._json({"ok": True, "sessionId": past_id, "message": "Already on the list"})
            return
        if not Path(cwd).is_dir():
            self._json({"ok": False, "message": f"Its folder is gone: {cwd}"}, 409)
            return
        # Pinned, like a session started from the panel: you went back for it on
        # purpose, so it stays until you take it off. Named after its folder like
        # every other row; what it is about is the title, which the row shows too.
        pin_row(past_id, {
            "sessionId": past_id, "name": Path(cwd).name, "cwd": cwd,
            "startedAt": found.get("startedAt") or found["lastAt"], "lastSeen": found["lastAt"],
            "version": None, "kind": "interactive",
        })
        # Run here, in the mode it was left in when that is one the panel runs.
        owned = load_owned()
        mode = (owned.get(past_id) or {}).get("mode") or read_permission_mode(past_id, cwd)
        mode = mode if mode in OWNED_MODES else OWNED_MODES[0]
        owned[past_id] = {**(owned.get(past_id) or {}), "mode": mode, "here": True}
        save_owned(owned)
        up, said = owned_hold(past_id, cwd, mode)
        self._json({"ok": True, "sessionId": past_id, "running": up,
                    "message": "Picked it back up" if up
                               else f"It is on the list, but did not start: {said}"})

    @route("GET", "/api/commands")
    def _get_commands(self) -> None:
        # A session that has gone still leaves the folders it could be asked
        # about, so a missing one is answered with what is true of every
        # session — your own skills and commands — rather than a 404.
        query = parse_qs(urlparse(self.path).query)
        session = self._session_by_id((query.get("sessionId") or [""])[0])
        self._json(read_catalog((session or {}).get("cwd")))

    @route("GET", "/api/plan")
    def _get_plan(self) -> None:
        # Reading this runs a command on this machine, which is the same order
        # of risk as the panel's other errands — so it sits behind the same
        # loopback gate, however read-only the answer is.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Reading your plan is off because the panel "
                                                "is not bound to loopback"}, 403)
            return
        query = parse_qs(urlparse(self.path).query)
        self._json(read_plan((query.get("force") or [""])[0] == "1"))

    @route("GET", "/api/update")
    def _get_update(self) -> None:
        # Behind the same gate as the plan reading, and for the same reason: the
        # answer is read-only but getting it runs git and reaches the network, and
        # the button beside it restarts a process on this machine. A panel that
        # cannot act should not be telling you about updates it cannot apply.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "repo": False, "canUpdate": False,
                        "message": "Updating is off because the panel is not bound "
                                   "to loopback"}, 403)
            return
        query = parse_qs(urlparse(self.path).query)
        # The survey is held for hours; what a restart would cost is not. A turn
        # starts and ends inside that window, so the running sessions are read
        # here, fresh, and laid over the cached answer rather than kept in it.
        found = read_update((query.get("force") or [""])[0] == "1")
        self._json({**found, "running": running_here()})

    @route("POST", "/api/update")
    def _post_update(self, payload: dict, session_id: str) -> None:
        # The sharpest thing in this file after /api/say: it moves the panel's own
        # HEAD and replaces the process. Loopback only, and the version comes back
        # from the browser only to be checked against what the server just read —
        # never to be trusted as the thing to check out.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Updating is off because the panel is not bound "
                                                "to loopback"}, 403)
            return
        ok, message, restarting = do_update(str(payload.get("tag") or ""))
        self._json({"ok": ok, "message": message, "restarting": restarting}, 200 if ok else 409)

    @route("POST", "/api/update/channel")
    def _post_update_channel(self, payload: dict, session_id: str) -> None:
        # Which line this install follows. Behind the same gate as the update
        # itself, and for the same reason: it decides what that button will
        # check out, so somewhere that cannot press it has no business choosing.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Choosing an update channel is off because the "
                                                "panel is not bound to loopback"}, 403)
            return
        ok, message = write_channel(str(payload.get("channel") or ""))
        self._json({"ok": ok, "message": message, "channel": read_channel()},
                   200 if ok else 400)

    @route("GET", "/api/git")
    def _get_git(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        session_id = (query.get("sessionId") or [""])[0]
        session = self._session_by_id(session_id)
        if not session:
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        root = session.get("repoRoot")
        if not root:
            self._json({"ok": False, "isRepo": False,
                        "message": "This session's folder is not in a git repository"})
            return
        self._json({**read_git(root), "isRepo": True, "canWrite": config.SAY_ENABLED})

    @route("GET", "/api/git/diff")
    def _get_git_diff(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        root = self._session_repo((query.get("sessionId") or [""])[0])
        if not root:
            self._json({"ok": False, "message": "That session is not in a git repository"}, 404)
            return
        file_path = (query.get("path") or [""])[0]
        if not file_path:
            self._json({"ok": False, "message": "No file asked for"}, 400)
            return
        self._json(read_diff(root, file_path, (query.get("staged") or [""])[0] == "1"))

    # ------------------------------------------------------ GitHub and GitLab
    #
    # Every one of these is a request to somebody else's server, made on your
    # `gh` or `glab` credentials rather than on a token the panel keeps — see
    # watchtower.forges for which. Three of them act: filing a work item,
    # opening a session on one, and opening a terminal to log a CLI in, all
    # behind the same loopback gate as everything else that acts.

    @route("GET", "/api/forge")
    def _get_forge(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        session_id = (query.get("sessionId") or [""])[0]
        session = self._session_by_id(session_id)
        if not session:
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        root = session.get("repoRoot")
        if not root:
            self._json({"ok": False, "isRepo": False, "isProject": False,
                        "message": "This session's folder is not in a git repository"})
            return
        force = (query.get("force") or [""])[0] == "1"
        answer = project_items(root, session.get("branch") or "", force)
        self._json({**answer, "isRepo": True, "canWrite": config.SAY_ENABLED})

    @route("GET", "/api/forge/items")
    def _get_forge_items(self) -> None:
        """Every open work item assigned to you, and where each one lives here.

        The folder is worked out on this side rather than in the browser, and it
        is the matcher's answer, not a path anybody sent: the page shows what was
        found, and *Start a session* names the same work item again rather than
        handing back the folder it was shown.
        """
        query = parse_qs(urlparse(self.path).query)
        force = (query.get("force") or [""])[0] == "1"
        # The sessions on screen are the best evidence there is about which
        # checkouts you work in, and they are already in hand.
        remember_repos([s.get("repoRoot") for s in STORE.snapshot()["sessions"]
                        if s.get("repoRoot")])
        answer = assigned_items(force)
        known = repo_index()
        items = [{**item, "folder": folder_for(item["host"], item["project"], known)}
                 for item in answer.get("items", [])]
        self._json({**answer, "items": items, "canWrite": config.SAY_ENABLED,
                    "canPick": can_pick_folder()})

    @route("GET", "/api/forge/item")
    def _get_forge_item(self) -> None:
        """One work item in full, for the tab to open in place.

        Named by number against a session, never by project: the project is read
        out of that session's own checkout, which is the same rule every other
        route here keeps.
        """
        query = parse_qs(urlparse(self.path).query)
        root = self._session_repo((query.get("sessionId") or [""])[0])
        if not root:
            self._json({"ok": False, "message": "That session is not in a git repository"}, 404)
            return
        project = project_for(root)
        if not project:
            self._json({"ok": False, "message": "This repository has no GitHub or GitLab behind it"}, 404)
            return
        try:
            iid = int((query.get("iid") or ["0"])[0])
        except ValueError:
            iid = 0
        if iid <= 0:
            self._json({"ok": False, "message": "No work item asked for"}, 400)
            return
        answer = item_detail(project["host"], project["path"], iid,
                             (query.get("force") or [""])[0] == "1")
        self._json(answer, 200 if answer.get("ok") else 502)

    @route("GET", "/api/forge/hosts")
    def _get_forge_hosts(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        self._json({**forge_hosts((query.get("force") or [""])[0] == "1"),
                    "canLogin": config.SAY_ENABLED and is_loopback(self.client_address[0])})

    @route("POST", "/api/forge/login")
    def _post_forge_login(self, payload: dict, session_id: str) -> None:
        """Open a terminal running `gh auth login` or `glab auth login` for a host.

        A window on this desktop, so only this computer may ask for one. The host
        is cut down to a bare host name before it goes anywhere near a command.
        """
        if not config.SAY_ENABLED or not is_loopback(self.client_address[0]):
            self._json({"ok": False, "message": "Only this computer can do that"}, 403)
            return
        ok, message, status = forge_login(str(payload.get("forge") or ""), payload.get("host"))
        self._json({"ok": ok, "message": message}, status)

    @route("POST", "/api/forge/issue")
    def _post_forge_issue(self, payload: dict, session_id: str) -> None:
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Filing a work item is off — this panel is "
                                                "serving read-only"}, 403)
            return
        root = self._session_repo(session_id)
        if not root:
            self._json({"ok": False, "message": "That session is not in a git repository"}, 404)
            return
        project = project_for(root)
        if not project:
            self._json({"ok": False, "message": "This repository has no remote to file against"},
                       409)
            return
        ok, message, status, item = create_issue(project, payload)
        self._json({"ok": ok, "message": message, "item": item}, status)

    @route("POST", "/api/forge/start")
    def _post_forge_start(self, payload: dict, session_id: str) -> None:
        """Open a terminal on a work item, in the checkout that work item is for.

        The folder is not in the request. It is either the one the matcher found
        for this work item, or — when `pick` is set, because there was none — the
        one the desktop's own chooser came back with. That is the same rule
        /api/new keeps, and it is the reason a path typed into a request still
        cannot make this panel run anything anywhere.
        """
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Starting a session is off — this panel is "
                                                "serving read-only"}, 403)
            return
        host = str(payload.get("host") or "")
        project = str(payload.get("project") or "")
        try:
            iid = int(payload.get("iid"))
        except (TypeError, ValueError):
            iid = 0
        if not host or not project or iid <= 0:
            self._json({"ok": False, "message": "No work item asked for"}, 400)
            return
        folder = ""
        if payload.get("pick"):
            folder, why = pick_folder(str(HOME))
            if not folder:
                self._json({"ok": False, "message": why}, 409)
                return
            # A folder chosen by hand is one the panel now knows about, which is
            # what makes the next work item on that project find it by itself.
            remember_repos([folder])
        ok, message, status = start_on(host, project, iid, folder)
        self._json({"ok": ok, "message": message}, status)

    @route("POST", "/api/focus")
    def _post_focus(self, payload: dict, session_id: str) -> None:
        session = self._session_by_id(session_id)
        if not session:
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        window, why, identified = resolve_window(session_id, session)
        if not window:
            self._json({"ok": False, "message": why, "needsPairing": True}, 409)
            return
        WINDOWS.windows(force=True)
        ok, message = activate(window["id"])
        if ok and identified:
            message = "focused — and this session's window is now remembered"
        self._json({"ok": ok, "message": message, "window": window["id"],
                    "identified": identified}, 200 if ok else 500)

    @route("POST", "/api/identify")
    def _post_identify(self, payload: dict, session_id: str) -> None:
        # Pairing without the click: the session's own terminal is asked which
        # window it is showing. See probe_window.
        session = self._session_by_id(session_id)
        if not session:
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        window_id, message = identify_and_pair(session_id, session)
        if not window_id:
            self._json({"ok": False, "message": message, "needsPairing": True}, 409)
            return
        self._json({"ok": True, "message": "Found it — window identified and remembered",
                    "window": window_id, "title": window_title(window_id)})

    @route("POST", "/api/pair")
    def _post_pair(self, payload: dict, session_id: str) -> None:
        if not self._session_by_id(session_id):
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        window_id, message = select_window()
        if not window_id:
            self._json({"ok": False, "message": message}, 400)
            return
        pairs = load_pairs()
        pairs[session_id] = {"id": window_id, "how": "picked"}
        save_pairs(pairs)
        WINDOWS.windows(force=True)
        self._json({"ok": True, "message": "Window paired", "window": window_id})

    @route("POST", "/api/end")
    def _post_end(self, payload: dict, session_id: str) -> None:
        data = STORE.raw(session_id)
        if not data:
            # A session the panel holds has no session file of its own to
            # signal — the process is ours. Ending it means letting go.
            if owned_release(session_id):
                owned = load_owned()
                if session_id in owned:
                    # The claim to be running it goes; the mode it was in stays.
                    # A pinned row survives this, and typing into it starts it
                    # back up — into the mode you left it in, not into the
                    # default, which is what dropping the whole record had it
                    # doing.
                    owned[session_id] = {**owned[session_id],
                                         "mode": owned[session_id].get("mode") or OWNED_MODES[0],
                                         "here": False}
                    save_owned(owned)
                # Stopping is also removing. Only a pinned row is worth keeping
                # once nothing is running behind it.
                gone = drop_unpinned_row(session_id)
                self._json({"ok": True, "removed": gone,
                            "message": "Stopped it and took the row off the list" if gone
                                       else "Stopped running it here — pinned, so the row stays"})
                return
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        ok, message = end_process(data.get("pid"), data.get("procStart"), bool(payload.get("force")))
        gone = False
        if ok:
            # The window pairing dies with the session it pointed at.
            pairs = load_pairs()
            if pairs.pop(session_id, None) is not None:
                save_pairs(pairs)
            # And so does the row, unless it was pinned: a session the panel
            # only knows because it was running is not worth a row once it is
            # not. A kept row is let go here; an unkept one has nothing holding
            # it and drops off as the process goes.
            gone = drop_unpinned_row(session_id)
            if gone:
                message = "Ended it and took the row off the list"
        self._json({"ok": ok, "removed": gone, "message": message}, 200 if ok else 409)

    @route("POST", "/api/say")
    def _post_say(self, payload: dict, session_id: str) -> None:
        # A prompt is an instruction to an agent with tools, so this endpoint is
        # worth more than the others put together. It stays on loopback even
        # when the rest of the panel is served to the network.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Sending is off because the panel is not bound "
                                                "to loopback"}, 403)
            return
        text = str(payload.get("text") or "").strip()
        if not text:
            self._json({"ok": False, "message": "Nothing to send"}, 400)
            return
        data = STORE.raw(session_id)
        if not data and session_id not in kept_rows():
            self._json({"ok": False, "message": "There is no such session"}, 404)
            return
        # The straight road: it is up and listening, so the message goes down its
        # socket and the answer is immediate.
        # `now` is Ctrl+Enter: into the running turn rather than after it. It
        # only means something on this road; a message that has to wait for
        # the session to come up goes in when it does, which is already now.
        if session_listening(data):
            ok, message = say_to_session(data, text, now=payload.get("now") is True)
            if ok:
                self._json({"ok": True, "message": message})
                return
        # And every other case is the same case. It closed, or it never opened a
        # socket, or the socket went, or it is coming up as we speak: the message
        # is held and delivered when it can be, and the session is started back
        # up if nothing is running it. This is why the composer has no "not
        # listening" dead end left — there is nothing that state would save the
        # person from.
        ok, message = deliver_later(session_id, text)
        self._json({"ok": ok, "message": message}, 200 if ok else 409)

    @route("POST", "/api/paste-image")
    def _post_paste_image(self, payload: dict, session_id: str) -> None:
        # The same gate as sending, because this is part of sending: a picture is
        # only ever saved to be named in a message, and writing a file into
        # somebody's checkout is not something to offer the network either.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Sending is off because the panel is not bound "
                                                "to loopback"}, 403)
            return
        if payload.get("oversize"):
            self._json({"ok": False, "message": f"That picture is larger than "
                                                f"{PASTE_MAX_BYTES // (1024 * 1024)} MB"}, 413)
            return
        # The folder is the session's own, and it is never taken from the
        # request: a live session's cwd, or the folder its kept row carries once
        # the process is gone. There is nowhere else a paste can land.
        session = self._session_by_id(session_id)
        cwd = str((session or {}).get("cwd") or (kept_rows().get(session_id) or {}).get("cwd") or "")
        if not cwd:
            self._json({"ok": False, "message": "There is no folder to save that picture in"}, 404)
            return
        ok, saved, message = save_pasted_image(cwd, str(payload.get("mime") or ""),
                                               str(payload.get("data") or ""))
        if not ok:
            self._json({"ok": False, "message": message}, 400)
            return
        self._json({"ok": True, "path": saved, "message": message})

    # How long the panel waits for the next piece of a file before deciding no
    # more is coming. A slow link keeps sending; a dead one does not, and
    # without this it would hold a thread and a half-written file for ever.
    UPLOAD_QUIET_SECONDS = 60.0

    def _discard(self, length: int) -> None:
        """Read a body nobody wants and throw it away.

        A browser that is refused while it is still sending reports a broken
        connection, not the refusal — so the body is taken to the end first and
        the answer, with its reason, is what arrives.
        """
        remaining = length
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 1024 * 1024))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        if remaining:
            self.close_connection = True

    @route("POST", "/api/drop-file", raw=True)
    def _post_drop_file(self) -> None:
        # A dropped file usually needs none of this: it has a path already and
        # the message names it where it lies. This is the file that came out of
        # a browser's downloads, a mail client, the file chooser or a phone,
        # which hands over the bytes and no path at all — so the panel writes a
        # copy the session can read and names that. Same gate as a paste, and
        # for the same reason: it is a write into somebody's checkout, made only
        # to be named in a message.
        #
        # The body is the file itself, not JSON around a base64 copy of it, and
        # it goes to disk as it arrives. That is what lets it be gigabytes: the
        # session and the name ride on the query string, where they can be read
        # before any of the file is.
        query = parse_qs(urlparse(self.path).query)
        session_id = (query.get("sessionId") or [""])[0]
        name = (query.get("name") or [""])[0]
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        try:
            self.connection.settimeout(self.UPLOAD_QUIET_SECONDS)
        except OSError:
            pass
        try:
            if length > DROP_MAX_BYTES:
                # Not worth reading to the end to say no to: the page checks the
                # size before it sends, so this is not a browser being told.
                self.close_connection = True
                self._json({"ok": False, "message": f"That file is larger than "
                                                    f"{size_words(DROP_MAX_BYTES)}"}, 413)
                return
            if not config.SAY_ENABLED:
                self._discard(length)
                self._json({"ok": False, "message": "Sending is off because the panel is not bound "
                                                    "to loopback"}, 403)
                return
            # The folder is the session's own, and it is never taken from the
            # request: a live session's cwd, or the folder its kept row carries.
            session = self._session_by_id(session_id)
            cwd = str((session or {}).get("cwd") or (kept_rows().get(session_id) or {}).get("cwd") or "")
            if not cwd:
                self._discard(length)
                self._json({"ok": False, "message": "There is no folder to save that file in"}, 404)
                return
            body = _Counted(self.rfile)
            ok, saved, message = save_dropped_file(cwd, name, body, length)
            if not ok:
                # Whatever of the body was not read is in the way of the answer —
                # unless the connection is what failed, and then there is no
                # more of it to read and nobody left to answer.
                if body.broken:
                    self.close_connection = True
                elif length - body.taken > 0:
                    self._discard(length - body.taken)
                self._json({"ok": False, "message": message}, 400)
                return
            self._json({"ok": True, "path": saved, "message": message})
        finally:
            try:
                self.connection.settimeout(None)
            except OSError:
                pass

    @route("POST", "/api/owned/mode")
    def _post_owned_mode(self, payload: dict, session_id: str) -> None:
        # Nothing runs here. The mode is remembered, and the next turn the panel
        # launches is launched with it — which is the whole reason switching is
        # instant.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        mode = str(payload.get("mode") or "")
        if mode not in OWNED_MODES:
            self._json({"ok": False, "message": f"The panel does not run turns in {mode!r}"}, 400)
            return
        ok, message = owned_set_mode(session_id, mode)
        self._json({"ok": ok, "message": message, "mode": mode}, 200 if ok else 400)

    @route("POST", "/api/owned/model")
    def _post_owned_model(self, payload: dict, session_id: str) -> None:
        # Like the mode: remembered for the next start, and sent live to a
        # session the panel is holding, where it applies from the next turn.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        model = str(payload.get("model") or "")
        if model not in OWNED_MODELS:
            self._json({"ok": False, "message": f"The panel does not offer the model {model!r}"}, 400)
            return
        ok, message = owned_set_model(session_id, model)
        self._json({"ok": ok, "message": message, "model": model}, 200 if ok else 400)

    @route("POST", "/api/owned/sandbox")
    def _post_owned_sandbox(self, payload: dict, session_id: str) -> None:
        # The Sandbox tab's switch that boxes a session: from its next start it runs
        # in a container that can change its own checkout and nothing else. See
        # watchtower.sandbox for exactly what it can see.
        #
        # Only a session the panel runs can be boxed. A terminal session is a
        # process somebody else started, and the switch saying *on* over a
        # session that is in fact running loose would be the one outcome worse
        # than having no switch — so that is a refusal, not a preference saved
        # for later.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        on = bool(payload.get("on"))
        if on == is_sandboxed(session_id):
            self._json({"ok": True, "message": "Already so", "sandbox": on})
            return
        if STORE.raw(session_id):
            self._json({"ok": False, "message": "It is running in a terminal. Hand it to Watchtower "
                                                "first — only a session the panel runs can be "
                                                "put in the sandbox"}, 409)
            return
        with _OWNED_LOCK:
            busy = session_id in OWNED_BUSY
        if busy:
            self._json({"ok": False, "message": "It is in the middle of a turn. Switch when it has "
                                                "finished"}, 409)
            return
        if on:
            report = sandbox_report(fresh=True)
            if not report["available"]:
                self._json({"ok": False, "message": report["why"]}, 400)
                return
        session = self._session_by_id(session_id)
        cwd = str((session or {}).get("cwd") or (kept_rows().get(session_id) or {}).get("cwd") or "")
        if on:
            fits, why = can_box(cwd)
            if not fits:
                self._json({"ok": False, "message": why}, 400)
                return
        mode = (load_owned().get(session_id) or {}).get("mode") or OWNED_MODES[0]
        set_sandboxed(session_id, on)
        # Whatever is serving it now was started the other way, so it goes. The
        # next start reads the switch, and a turn never runs in the box it was
        # not meant to be in.
        was_running = owned_running(session_id)
        if was_running:
            owned_release(session_id)

        def restart() -> None:
            if was_running and not owned_running(session_id):
                owned_hold(session_id, cwd, mode)

        if on:
            ready, said = ensure_image(restart)
            if not ready:
                self._json({"ok": True, "sandbox": on, "message": f"{said}. It starts in the sandbox "
                            "once the image is ready" + ("" if was_running else
                                                         ", the next time it runs")})
                return
        if not was_running:
            self._json({"ok": True, "sandbox": on,
                        "message": "It runs in the sandbox from its next turn" if on
                        else "It runs outside the sandbox from its next turn"})
            return
        up, said = owned_hold(session_id, cwd, mode)
        self._json({"ok": up, "sandbox": on, "message": said if up else
                    f"Switched, but it did not start back up: {said}"}, 200 if up else 500)

    @route("POST", "/api/owned/sandbox/lan")
    def _post_owned_sandbox_lan(self, payload: dict, session_id: str) -> None:
        # The local addresses a boxed session may reach after all — a
        # controller to ssh to. Replaces the whole list. This computer stays
        # shut out whatever is on it (sandbox/entry.sh rejects it first).
        #
        # The firewall is set when a box starts, so a box that is running is
        # restarted between turns to take the new list; mid-turn the list is
        # saved and refused for now, rather than changing under a command that
        # is part way through talking to the very device being added.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        allow = payload.get("allow")
        if not isinstance(allow, list) or not all(isinstance(x, str) for x in allow):
            self._json({"ok": False, "message": "Send the addresses as a list"}, 400)
            return
        with _OWNED_LOCK:
            busy = session_id in OWNED_BUSY
        if busy:
            self._json({"ok": False, "message": "It is in the middle of a turn. Change this when it "
                                                "has finished"}, 409)
            return
        before = lan_for(session_id)
        ok, why, saved = set_lan(session_id, allow)
        if not ok:
            self._json({"ok": False, "message": why, "allow": before}, 400)
            return
        if saved == before:
            self._json({"ok": True, "message": "No change", "allow": saved})
            return
        if not (is_sandboxed(session_id) and owned_running(session_id)):
            self._json({"ok": True, "allow": saved, "message": "Saved. It applies when the box next starts"})
            return
        session = self._session_by_id(session_id)
        cwd = str((session or {}).get("cwd") or (kept_rows().get(session_id) or {}).get("cwd") or "")
        mode = (load_owned().get(session_id) or {}).get("mode") or OWNED_MODES[0]
        owned_release(session_id)
        up, said = owned_hold(session_id, cwd, mode)
        self._json({"ok": up, "allow": saved,
                    "message": "Restarted the box with the new list" if up
                    else f"Saved, but the box did not start back up: {said}"}, 200 if up else 500)

    # --- what every box shares. Changed from this computer only, whatever the
    # key says: one of them hands secrets to sessions, and all of them change
    # what every sandboxed session gets.

    def _sandbox_local(self) -> bool:
        if not config.SAY_ENABLED or not is_loopback(self.client_address[0]):
            self._json({"ok": False, "message": "Only this computer can change that"}, 403)
            return False
        return True

    @route("POST", "/api/sandbox/settings")
    def _post_sandbox_settings(self, payload: dict, session_id: str) -> None:
        if not self._sandbox_local():
            return
        if "newSessions" in payload:
            set_new_sessions(bool(payload.get("newSessions")))
        on = load_settings()["newSessions"]
        self._json({"ok": True, "newSessions": on,
                    "message": "New sessions start in the sandbox" if on
                    else "New sessions start outside the sandbox"})

    @route("POST", "/api/sandbox/packages")
    def _post_sandbox_packages(self, payload: dict, session_id: str) -> None:
        # Saved, then built onto the image in the background. Boxes already
        # running keep the image they started on; the next start gets the new one.
        if not self._sandbox_local():
            return
        ok, why, saved = set_packages(payload)
        if not ok:
            self._json({"ok": False, "message": why}, 400)
            return
        ready, said = ensure_image()
        self._json({"ok": True, "packages": saved,
                    "message": "Saved. Boxes get them from their next start" if ready
                    else f"Saved. {said}; boxes get them from their next start after that"})

    @route("POST", "/api/sandbox/sshkey")
    def _post_sandbox_sshkey(self, payload: dict, session_id: str) -> None:
        if not self._sandbox_local():
            return
        action = str(payload.get("action") or "")
        if action not in ("create", "delete"):
            self._json({"ok": False, "message": "create or delete"}, 400)
            return
        ok, message = create_ssh_key() if action == "create" else delete_ssh_key()
        self._json({"ok": ok, "message": message, "sshKey": sandbox_report()["sshKey"]},
                   200 if ok else 409)

    @route("POST", "/api/sandbox/secrets")
    def _post_sandbox_secrets(self, payload: dict, session_id: str) -> None:
        # Values come in and never go back out: the feed carries names only.
        if not self._sandbox_local():
            return
        action = str(payload.get("action") or "")
        name = str(payload.get("name") or "")
        if action == "set":
            ok, message = set_secret(name, str(payload.get("value") or ""))
        elif action == "delete":
            ok, message = delete_secret(name)
        else:
            self._json({"ok": False, "message": "set or delete"}, 400)
            return
        self._json({"ok": ok, "message": message}, 200 if ok else 400)

    @route("POST", "/api/owned/sandbox/secrets")
    def _post_owned_sandbox_secrets(self, payload: dict, session_id: str) -> None:
        # Which secrets this session's box gets. Like the local network list,
        # they are set when the box starts, so a running box is restarted
        # between turns to take them.
        if not self._sandbox_local():
            return
        names = payload.get("names")
        if not isinstance(names, list) or not all(isinstance(x, str) for x in names):
            self._json({"ok": False, "message": "Send the names as a list"}, 400)
            return
        with _OWNED_LOCK:
            busy = session_id in OWNED_BUSY
        if busy:
            self._json({"ok": False, "message": "It is in the middle of a turn. Change this when it "
                                                "has finished"}, 409)
            return
        before = secrets_for(session_id)
        ok, why, saved = grant_secrets(session_id, names)
        if not ok:
            self._json({"ok": False, "message": why}, 400)
            return
        if saved == before or not (is_sandboxed(session_id) and owned_running(session_id)):
            self._json({"ok": True, "names": saved, "message": "Saved. It applies when the box next starts"
                        if saved != before else "No change"})
            return
        session = self._session_by_id(session_id)
        cwd = str((session or {}).get("cwd") or (kept_rows().get(session_id) or {}).get("cwd") or "")
        mode = (load_owned().get(session_id) or {}).get("mode") or OWNED_MODES[0]
        owned_release(session_id)
        up, said = owned_hold(session_id, cwd, mode)
        self._json({"ok": up, "names": saved,
                    "message": "Restarted the box with them" if up
                    else f"Saved, but the box did not start back up: {said}"}, 200 if up else 500)

    @route("POST", "/api/owned/adopt")
    def _post_owned_adopt(self, payload: dict, session_id: str) -> None:
        # Taking a live session's turns over. There is exactly one way to do it
        # and it is not a gentle one: the transcript is held by a process in a
        # terminal, and nothing can run a turn on it while that is true. So the
        # row is kept first, then the process is ended, and what is left is the
        # same conversation with nobody holding it — which is the state a panel
        # turn needs.
        #
        # This was built once before and backed out, for reasons worth keeping in
        # mind: it killed the session and only cleared the way, leaving a row
        # whose most prominent button handed it straight back to a terminal. What
        # makes it safe now is that the panel can actually take the next turn,
        # that ending is asked about rather than assumed, and that every path
        # which starts a process on a transcript checks who already holds it.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        session = self._session_by_id(session_id)
        data = STORE.raw(session_id)
        if not session or not data:
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        # A session that has never taken a turn has no transcript, and `--resume`
        # on it fails with "No conversation found". That used to be a refusal —
        # send it something first — which is backwards: an empty session is the
        # one with nothing to lose, and being told to type into the terminal in
        # order to stop using the terminal makes no sense. So it is taken over
        # like any other, and started under its own id rather than resumed, which
        # is what owned_hold already does for a session with nothing to resume.
        empty = not has_conversation(session_id, session.get("cwd") or "")
        # Kept *before* the process goes. The row is the only thing that carries
        # the folder and the id once the session file is gone, and without it the
        # conversation would drop off the panel on the way.
        keep_row({
            "sessionId": session_id, "name": session["defaultName"], "cwd": session["cwd"],
            "startedAt": session["startedAt"], "lastSeen": time.time(),
            "version": session["version"], "kind": session["kind"],
        })
        force = bool(payload.get("force"))
        ok, message = end_process(data.get("pid"), data.get("procStart"), force)
        if not ok:
            # It is still running, so nothing has changed except that the row is
            # now kept — which is harmless and is what the panel would have
            # needed anyway.
            self._json({"ok": False,
                        "message": f"Kept the row, but it is still running: {message}"}, 409)
            return
        # Signalled is not stopped. Waiting for it to actually go is the
        # difference between this and the takeover that shipped once and cleared
        # the way without ever freeing the transcript — the next thing the panel
        # does is run a turn on it, and that refuses while anything still holds it.
        pid = data.get("pid")
        for _ in range(40):
            if not isinstance(pid, int) or proc_gone(pid):
                break
            time.sleep(0.25)
        else:
            self._json({"ok": False, "needsForce": not force,
                        "message": "It has not stopped. Force it to end, or let it finish "
                                   "what it is doing and try again"}, 409)
            return
        pairs = load_pairs()
        if pairs.pop(session_id, None) is not None:
            save_pairs(pairs)
        # The row is wanted back as a kept row now, not in twenty seconds.
        STORE.forget(session_id)
        # The mode its first panel turn will run in, unless one was already
        # picked for it. Manual: the one that asks, now that asking works.
        owned = load_owned()
        owned[session_id] = {
            **(owned.get(session_id) or {}),
            "mode": (owned.get(session_id) or {}).get("mode") or OWNED_MODES[0],
            "here": True,
        }
        save_owned(owned)
        mode = (owned.get(session_id) or {}).get("mode") or OWNED_MODES[0]
        up, said = owned_hold(session_id, session.get("cwd") or "", mode)
        self._json({"ok": True, "running": up,
                    "message": ("Running here now — it had said nothing, so it starts here empty"
                                if empty else "Running here now") if up
                               else f"Ended the terminal session, but it did not start here: {said}"})

    @route("GET", "/api/folders")
    def _get_folders(self) -> None:
        # The folders under one folder, for the browser a new session is started
        # from when the desktop's chooser is out of reach — on a phone, or on a
        # desktop that has none. Behind the same gate as starting a session,
        # which is the only thing the list is for, and held to your home folder.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        query = parse_qs(urlparse(self.path).query)
        raw = (query.get("path") or [""])[0]
        if not raw:
            # Open where the sessions are when they agree on one place's parent,
            # which is usually where the other projects sit, else at home.
            folders = {x["cwd"] for x in STORE.snapshot()["sessions"] if x.get("cwd")}
            raw = str(Path(folders.pop()).parent) if len(folders) == 1 else str(HOME)
        spot, why = _home_folder(raw)
        if not spot:
            spot, why = _home_folder(str(HOME))
        if not spot:
            self._json({"ok": False, "message": why}, 404)
            return
        hidden = (query.get("hidden") or [""])[0] == "1"
        found = []
        try:
            for entry in os.scandir(spot):
                if entry.name.startswith(".") and not hidden:
                    continue
                try:
                    if entry.is_dir():
                        found.append(entry.name)
                except OSError:
                    continue
        except OSError as exc:
            self._json({"ok": False, "message": f"Could not read that folder: {exc.strerror}"}, 403)
            return
        found.sort(key=str.casefold)
        home = Path(HOME).resolve()
        self._json({
            "ok": True,
            "path": str(spot),
            "home": str(home),
            "parent": str(spot.parent) if spot != home else None,
            "folders": [{"name": n, "path": str(spot / n)} for n in found[:FOLDER_LIST_MAX]],
            "more": max(0, len(found) - FOLDER_LIST_MAX),
        })

    @route("POST", "/api/owned/new")
    def _post_owned_new(self, payload: dict, session_id: str) -> None:
        # A new session the panel runs from its first word. The folder comes off
        # a session already on the list, or out of a chooser on this machine —
        # never as a path in the request, which is the same rule /api/new keeps.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        if payload.get("cwd"):
            # Picked in the panel's own folder browser — the way a phone picks
            # one, since a chooser on the desktop is a window nobody holding the
            # phone can see. Held to the same ground the browser lists: a real
            # folder inside your home.
            spot, why = _home_folder(str(payload.get("cwd")))
            if not spot:
                self._json({"ok": False, "message": why}, 400)
                return
            cwd = str(spot)
        elif payload.get("pick"):
            folders = {x["cwd"] for x in STORE.snapshot()["sessions"] if x.get("cwd")}
            cwd, why = pick_folder(folders.pop() if len(folders) == 1 else str(HOME))
            if not cwd:
                self._json({"ok": False, "cancelled": True, "message": why}, 200)
                return
        else:
            session = self._session_by_id(session_id)
            entry = kept_rows().get(session_id) or {}
            cwd = (session or {}).get("cwd") or entry.get("cwd") or ""
            if not cwd:
                self._json({"ok": False, "message": "There is no folder to start it in"}, 404)
                return
        mode = str(payload.get("mode") or NEW_SESSION_MODE)
        made, message = owned_new(cwd, mode, boxed=load_settings()["newSessions"])
        if made:
            self._pin_new(made, cwd)
        self._json({"ok": bool(made), "message": message, "sessionId": made, "cwd": cwd},
                   200 if made else 409)

    def _pin_new(self, session_id: str, cwd: str) -> None:
        """Pin a session the panel has just started. One you started on purpose
        is one you mean to come back to, so its row is written down from the
        start: it survives a panel restart and the session being stopped. The
        same record the Pin button writes, and unpinned the same way."""
        held = kept_rows().get(session_id) or {}
        pin_row(session_id, {
            "sessionId": session_id, "name": held.get("name") or Path(cwd).name, "cwd": cwd,
            "startedAt": held.get("startedAt") or time.time(), "lastSeen": time.time(),
            "version": held.get("version"), "kind": held.get("kind") or "interactive",
        })

    # --- + New → Describe it…: Claude picks the folder, you press Start

    @route("POST", "/api/route")
    def _post_route(self, payload: dict, session_id: str) -> None:
        """Where a request should run: an existing folder, or a new project.
        Decides only; nothing is made or started until /api/route/start."""
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        live = [x["cwd"] for x in STORE.snapshot()["sessions"] if x.get("cwd")]
        plan, why = router.decide(str(payload.get("text") or ""), live)
        self._json({"ok": bool(plan), "plan": plan, "message": why or plan["reason"]},
                   200 if plan else 409)

    @route("POST", "/api/route/start")
    def _post_route_start(self, payload: dict, session_id: str) -> None:
        """Start the decided session: make the folder for a new project, start a
        session the panel runs there, and send it the request as its first turn.

        The folder is checked again here rather than trusted from the decision:
        it came back through the browser, and may have been changed there."""
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        text = str(payload.get("text") or "").strip()
        if not text:
            self._json({"ok": False, "message": "Say what you want to do first"}, 400)
            return
        action = "create" if payload.get("action") == "create" else "open"
        if action == "create":
            cwd, why = router.make_folder(str(payload.get("folder") or ""))
        else:
            spot, why = _home_folder(str(payload.get("folder") or ""))
            cwd = str(spot) if spot else None
        if not cwd:
            self._json({"ok": False, "message": why}, 400)
            return
        mode = str(payload.get("mode") or NEW_SESSION_MODE)
        made, message = owned_new(cwd, mode, boxed=load_settings()["newSessions"])
        if not made:
            self._json({"ok": False, "message": message}, 409)
            return
        self._pin_new(made, cwd)
        plan = {"action": action, "setup": str(payload.get("setup") or "")[:240]}
        ok, said = owned_say(made, cwd, router.first_message(text, plan), mode)
        if ok:
            owned = load_owned()
            owned[made] = {**(owned.get(made) or {}), "mode": mode, "here": True}
            save_owned(owned)
        title = clean_name(payload.get("title"))
        if title:
            names = load_names()
            names[made] = title
            save_names(names)
        where = cwd.replace(str(HOME), "~", 1)
        self._json({"ok": ok, "sessionId": made, "cwd": cwd,
                    "message": (f"Made {where} and started it there" if action == "create"
                                else f"Started in {where}") if ok else said}, 200 if ok else 409)

    @route("POST", "/api/owned/answer")
    def _post_owned_answer(self, payload: dict, session_id: str) -> None:
        # Answering a prompt a panel turn raised. Same gate as running the turn:
        # this decides what a session holding tools is allowed to do, which is
        # the sharpest thing the panel does.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        behavior = "allow" if payload.get("behavior") == "allow" else "deny"
        answers = payload.get("answers")
        decision = {
            "behavior": behavior,
            "message": str(payload.get("message") or "")[:300],
            "answers": answers if isinstance(answers, dict) else None,
        }
        ok, message = answer_from_panel(session_id, str(payload.get("requestId") or ""), decision)
        self._json({"ok": ok, "message": message}, 200 if ok else 409)

    @route("POST", "/api/tmux/answer")
    def _post_tmux_answer(self, payload: dict, session_id: str) -> None:
        # Answering a terminal session's prompt by pressing its keys in the tmux
        # pane it runs in. Same gate as answering a panel turn's prompt, for the
        # same reason: this decides what a session holding tools may do.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        data = STORE.raw(session_id)
        pid = (data or {}).get("pid")
        pane = pane_of(pid) if isinstance(pid, int) else None
        if not pane:
            self._json({"ok": False, "message": "That session is not in a tmux pane the panel can reach"}, 409)
            return
        fingerprint = str(payload.get("requestId") or "").removeprefix("tmux:")
        allow = payload.get("behavior") == "allow"
        if payload.get("asks"):
            if not allow:
                # Escape mid-turn interrupts the turn, so it is only pressed on
                # the very question that was skipped.
                ok, message = skip_question(pane, fingerprint)
                self._json({"ok": ok, "message": message}, 200 if ok else 409)
                return
            # One question is on screen at a time, so the answer is that
            # question's picks — whatever it is keyed under.
            answers = payload.get("answers")
            chosen = next(iter(answers.values()), []) if isinstance(answers, dict) and answers else []
            chosen = [chosen] if isinstance(chosen, str) else chosen
            ok, message = answer_question(pane, fingerprint, [str(c) for c in chosen if str(c).strip()])
        else:
            ok, message = answer_permission(pane, fingerprint, allow)
        self._json({"ok": ok, "message": message}, 200 if ok else 409)

    @route("POST", "/api/tmux/mode")
    def _post_tmux_mode(self, payload: dict, session_id: str) -> None:
        # Changing a terminal session's mode by pressing Shift+Tab in its tmux
        # pane, watching the footer after each press. The modes offered are the
        # ones the panel runs its own turns in, for the same reasons.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        mode = str(payload.get("mode") or "")
        if mode not in OWNED_MODES:
            self._json({"ok": False, "message": f"The panel does not switch sessions to {mode!r}"}, 400)
            return
        data = STORE.raw(session_id)
        pid = (data or {}).get("pid")
        pane = pane_of(pid) if isinstance(pid, int) else None
        if not pane:
            self._json({"ok": False, "message": "That session is not in a tmux pane the panel can reach"}, 409)
            return
        ok, message = set_tmux_mode(pane, mode)
        self._json({"ok": ok, "message": message, "mode": mode}, 200 if ok else 409)

    @route("POST", "/api/owned/say")
    def _post_owned_say(self, payload: dict, session_id: str) -> None:
        # Same gate as /api/say, and for a sharper version of the same reason:
        # this one does not hand a message to a session someone else is running,
        # it runs the session.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        # A live process holds the transcript, and nothing here will take it off
        # one. The row's own End is how you free it, deliberately.
        if STORE.raw(session_id):
            # A message is sent to it instead, down its socket or held until it
            # listens — what /api/say does. The browser picks this route off a
            # row that can be stale about who runs the session, and refusing
            # outright left a typed message with nowhere to go.
            if str(payload.get("text") or "").strip():
                self._post_say(payload, session_id)
                return
            self._json({"ok": False, "message": "Something is already running this session — "
                                                "end it first, or send to it instead"}, 409)
            return
        entry = self._row_for(session_id)
        if not entry:
            self._json({"ok": False, "message": "There is no folder to run that session in"}, 404)
            return
        cwd = str(entry.get("cwd") or "")
        owned = load_owned()
        mode = str(payload.get("mode") or (owned.get(session_id) or {}).get("mode") or OWNED_MODES[0])
        text = str(payload.get("text") or "")
        # No message, just run it. *Start it up* on the row menu asks for exactly
        # this and was being told there was nothing to send: holding the session
        # open is the whole of starting it, and a turn is what a message adds
        # rather than what makes the session run.
        # `now` is Ctrl+Enter, or Send now on the typed-ahead strip: what is
        # waiting goes into the running turn instead of after it.
        if payload.get("now") is True:
            ok, message = owned_send_now(session_id, cwd, text, mode)
        else:
            ok, message = (owned_hold(session_id, cwd, mode) if not text.strip()
                           else owned_say(session_id, cwd, text, mode))
        if ok:
            # `here` is set by the turn, not only by adopting. It was not, and
            # the gap is what made a session go strange under you: the panel
            # would hold the process and run the turn while the record still said
            # the session was nobody's, so the moment the status left `stopped`
            # the row lost its mode chips and offered to hand to Watchtower a
            # session it was in the middle of running.
            owned[session_id] = {**(owned.get(session_id) or {}), "mode": mode, "here": True}
            save_owned(owned)
        self._json({"ok": ok, "message": message, "mode": mode}, 200 if ok else 409)

    @route("POST", "/api/owned/compact")
    def _post_owned_compact(self, payload: dict, session_id: str) -> None:
        # Summarise the conversation so far and carry on from the summary.
        #
        # `/compact` is on the panel's TERMINAL_ONLY list, and rightly: a message
        # over a session's *messaging socket* is queued with slash commands
        # switched off, so sending the text there does nothing. A held pipe is
        # the other transport and it does expand them — checked against 2.1.239,
        # which answered a `/compact` turn with `compact_boundary` and
        # 24,071 → 3,661 tokens. So this is not the composer sending text that
        # happens to start with a slash; it is its own action, on the one
        # transport where it works.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        if STORE.raw(session_id):
            self._json({"ok": False, "message": "Something else is running this session — "
                                                "hand it to Watchtower first"}, 409)
            return
        entry = self._row_for(session_id)
        if not entry:
            self._json({"ok": False, "message": "There is no folder to run that session in"}, 404)
            return
        # Not while anything is running or waiting. `owned_say` would queue it,
        # which is right for a message and wrong for this: a compaction is not
        # typed ahead, it rewrites what the session remembers, and queueing one
        # would report *Compacting…* for a compaction that had not started and
        # would fire later without being asked again.
        with _OWNED_LOCK:
            busy = session_id in OWNED_BUSY or bool(OWNED_QUEUE.get(session_id))
            already = bool((OWNED_COMPACT.get(session_id) or {}).get("running"))
        if busy:
            self._json({"ok": False, "message": "It is mid-turn — let that finish, then "
                                                "compact"}, 409)
            return
        if already:
            self._json({"ok": False, "message": "It is already compacting"}, 409)
            return
        owned = load_owned()
        mode = str((owned.get(session_id) or {}).get("mode") or OWNED_MODES[0])
        ok, message = owned_say(session_id, str(entry.get("cwd") or ""), "/compact", mode)
        if ok:
            with _OWNED_LOCK:
                # Said now rather than waited for. The first `compacting` frame
                # does not arrive instantly, and a button that goes back to
                # looking unpressed in the meantime invites a second press —
                # which would queue a second compaction behind the first.
                OWNED_COMPACT[session_id] = {"at": time.time(), "running": True}
            owned[session_id] = {**(owned.get(session_id) or {}), "mode": mode, "here": True}
            save_owned(owned)
            message = "Compacting — it summarises the conversation and carries on from that"
        self._json({"ok": ok, "message": message}, 200 if ok else 409)

    @route("POST", "/api/owned/interrupt")
    def _post_owned_interrupt(self, payload: dict, session_id: str) -> None:
        # Stopping a turn acts on a process on this machine, so it sits behind
        # the same loopback gate as starting one.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Stopping a turn is off because the panel is "
                                                "not bound to loopback"}, 403)
            return
        ok, message = owned_interrupt(session_id)
        self._json({"ok": ok, "message": message}, 200 if ok else 409)

    @route("POST", "/api/owned/unqueue")
    def _post_owned_unqueue(self, payload: dict, session_id: str) -> None:
        # Taking back something typed ahead. Behind the same gate as sending it,
        # for the plainest of reasons: nothing that cannot type at a session has
        # anything to untype.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        raw = payload.get("index")
        index = int(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None
        ok, message = owned_unqueue(session_id, index)
        self._json({"ok": ok, "message": message, "queued": owned_queued(session_id)},
                   200 if ok else 409)

    @route("POST", "/api/owned/clear")
    def _post_owned_clear(self, payload: dict, session_id: str) -> None:
        """Start this session's conversation again, empty.

        The same argument as /api/owned/compact, and the same one transport:
        `/clear` over a session's messaging socket is queued with expansion
        switched off and arrives as prose, so this is offered for a session the
        panel holds and refused for one in a terminal — where it is the
        terminal's own command and always was.

        The answer carries the id the session has *become*. Clearing does not
        empty a conversation in place: Claude Code starts a new one and reports a
        new session_id from then on, so the browser is told where to look rather
        than left watching a row that has moved.
        """
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        if STORE.raw(session_id):
            self._json({"ok": False, "message": "That session is in a terminal, and /clear is the "
                                                "terminal's own — hand it to Watchtower first"}, 409)
            return
        ok, message, moved = owned_clear(session_id)
        self._json({"ok": ok, "message": message, "sessionId": moved},
                   200 if ok else 409)

    @route("POST", "/api/owned/resume")
    def _post_owned_resume(self, payload: dict, session_id: str) -> None:
        # Letting go of a queue that a stop held back. Same gate as sending,
        # because that is what it is: the messages go down the pipe.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": OFF_HERE}, 403)
            return
        ok, message = owned_resume(session_id)
        self._json({"ok": ok, "message": message, "queued": owned_queued(session_id)},
                   200 if ok else 409)

    @route("POST", "/api/git")
    def _post_git(self, payload: dict, session_id: str) -> None:
        # Committing, pushing and discarding change a checkout on this machine,
        # which is the same order of risk as prompting the session that lives in
        # it — so they sit behind the same loopback gate.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Git actions are off — this panel is serving "
                                                "read-only"}, 403)
            return
        root = self._session_repo(session_id)
        if not root:
            self._json({"ok": False, "message": "That session is not in a git repository"}, 404)
            return
        action = str(payload.get("action") or "")
        # The one action that answers with something other than a sentence about
        # what it did: the message it wrote, for the box to hold.
        if action == "suggestMessage":
            ok, said = suggest_message(root)
            self._json({"ok": ok, "text": said if ok else "",
                        "message": "" if ok else said}, 200 if ok else 409)
            return
        ok, message, status = git_action(root, action, payload)
        self._json({"ok": ok, "message": message}, status)

    @route("POST", "/api/sticky")
    def _post_sticky(self, payload: dict, session_id: str) -> None:
        # Pinning: the row is written down, and is the only kind that comes back
        # after a restart — and now the only kind that survives its own session
        # being ended. Unpinning does not take the row away by itself: a session
        # the panel is running still has one for as long as it runs. Ending it is
        # what takes it, or /api/forget for a row with nothing left to end.
        session = self._session_by_id(session_id)
        want = bool(payload.get("pinned", payload.get("sticky", True)))
        if want:
            # Either a live session or a row the panel is already holding —
            # pinning an interactive session it started is the whole point, and
            # by then there is no session file to read it out of.
            held = kept_rows().get(session_id) or {}
            if not session and not held:
                self._json({"ok": False, "message": "There is no such session"}, 404)
                return
            pin_row(session_id, {
                "sessionId": session_id,
                "name": session["defaultName"] if session else held.get("name"),
                "cwd": (session["cwd"] if session else held.get("cwd")) or "",
                "startedAt": session["startedAt"] if session else held.get("startedAt"),
                "lastSeen": time.time(),
                "version": session["version"] if session else held.get("version"),
                "kind": (session["kind"] if session else held.get("kind")) or "interactive",
            })
            self._json({"ok": True, "message": "Pinned — it survives a restart", "pinned": True})
            return
        unpin_row(session_id)
        with _KEPT_LOCK:
            still = session_id in _KEPT
        self._json({"ok": True, "pinned": False,
                    "message": "No longer pinned — kept until the panel restarts" if still
                               else "No longer kept"})

    @route("POST", "/api/forget")
    def _post_forget(self, payload: dict, session_id: str) -> None:
        # Removing the row. Nothing about the conversation goes with it: the
        # transcript is Claude Code's, where it always was, and `claude --resume`
        # in that folder still finds it. What goes is the panel's memory of it —
        # and the process, if the panel was running one, because a held process
        # with no row is a session nobody can see.
        held = owned_running(session_id)
        if held:
            if not config.SAY_ENABLED:
                self._json({"ok": False, "message": "It is running here, and stopping it needs "
                                                    "the panel bound to loopback"}, 403)
                return
            owned_release(session_id)
        owned = load_owned()
        if owned.pop(session_id, None) is not None:
            save_owned(owned)
        gone = forget_row(session_id)
        STORE.forget(session_id)
        if not gone and not held:
            self._json({"ok": False, "message": "There is no kept row to remove"}, 404)
            return
        self._json({"ok": True, "message": "Stopped it and took the row off the list" if held
                                           else "Took the row off the list"})

    @route("POST", "/api/start")
    def _post_start(self, payload: dict, session_id: str) -> None:
        # Starting a session runs a command on this machine, which is the same
        # order of risk as sending it a prompt — so it lives behind the same
        # loopback gate.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Starting is off because the panel is not bound "
                                                "to loopback"}, 403)
            return
        entry = self._row_for(session_id)
        if not entry:
            self._json({"ok": False, "message": "There is no folder to start that session in"}, 404)
            return
        # A terminal opened on a transcript a panel turn is mid-way through is
        # the two-processes-one-conversation failure, arriving by the politest
        # possible route. Every path that starts a process on a session asks this.
        with _OWNED_LOCK:
            mid_turn = session_id in OWNED_BUSY
            # Standing on a prompt is mid-turn as well, and refused on the same
            # grounds — but that turn ends when the ask is answered and never on
            # its own, so it cannot be told to wait for it. Same word as the
            # button, which is where this is read from.
            on_ask = mid_turn and session_id in OWNED_ASK
        if mid_turn:
            self._json({"ok": False,
                        "message": "It is waiting on a permission answer — answer it, or stop "
                                   "the turn, first" if on_ask else
                                   "A turn from the panel is running on it — let it finish first"},
                       409)
            return
        # A terminal is outside the box, so handing a boxed session to one would
        # quietly undo the switch that says it can only touch its own checkout.
        if is_sandboxed(session_id):
            self._json({"ok": False, "message": "It is set to run in the sandbox, and a terminal "
                                                "would run it outside. Switch the sandbox off on its "
                                                "Sandbox tab first"}, 409)
            return
        # Handing it back is the one thing that legitimately takes the transcript
        # off the panel, so it lets go rather than refusing.
        owned_release(session_id)
        owned = load_owned()
        if owned.pop(session_id, None) is not None:
            save_owned(owned)
        if STORE.raw(session_id):
            self._json({"ok": False, "message": "That session is already running"}, 409)
            return
        ok, message = start_session(entry)
        text = str(payload.get("text") or "").strip()
        if ok and text:
            # It cannot hear us yet, and the terminal is already opening — so the
            # deliverer waits for the socket without opening a second one
            # (`started`).
            deliver_later(session_id, text, started=True)
            message = "Starting it up — your message goes in as soon as it is listening"
        self._json({"ok": ok, "message": message}, 200 if ok else 409)

    @route("POST", "/api/editor")
    def _post_editor(self, payload: dict, session_id: str) -> None:
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Opening an editor is off because the panel "
                                                "is not bound to loopback"}, 403)
            return
        session = self._session_by_id(session_id)
        entry = kept_rows().get(session_id) or {}
        cwd = (session or {}).get("cwd") or entry.get("cwd") or ""
        if not session and not entry:
            self._json({"ok": False, "message": "That session is no longer around"}, 404)
            return
        # Without a path this is the header's button, and the folder is the
        # session's own — the request names a session and nothing more.
        raw = str(payload.get("path") or "").strip()
        if not raw:
            ok, message = open_editor(cwd)
            self._json({"ok": ok, "message": message}, 200 if ok else 409)
            return
        # With one it is a path clicked out of the conversation, which is the one
        # place the panel takes a path from the browser at all. What keeps that
        # from being "open anything on this machine": it must already exist, and
        # it must be inside your home folder or inside this session's own — the
        # two places a path in this session's transcript can honestly be about.
        # Resolved before it is judged, so neither .. nor a symlink walks out.
        spot, refused = _resolve_under(raw, cwd, (session or {}).get("repoRoot") or "")
        if spot is None:
            self._json({"ok": False, "message": refused}, 403)
            return
        # A file goes to the editor, at the line the message quoted. A folder
        # goes to the desktop's own file manager: a path in a conversation is as
        # often a place things are kept as a place code is written, and an
        # editor pointed at a build directory is not what was wanted.
        line = payload.get("line")
        ok, message = (show_folder(str(spot)) if spot.is_dir()
                       else open_editor(str(spot),
                                        int(line) if isinstance(line, (int, float)) else None))
        self._json({"ok": ok, "message": message}, 200 if ok else 409)

    @route("POST", "/api/new")
    def _post_new(self, payload: dict, session_id: str) -> None:
        # Same risk as /api/start — it runs a command on this machine — so it
        # sits behind the same loopback gate.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Starting is off because the panel is not bound "
                                                "to loopback"}, 403)
            return
        session = self._session_by_id(session_id)
        entry = kept_rows().get(session_id) or {}
        cwd = (session or {}).get("cwd") or entry.get("cwd") or ""
        if not session and not entry:
            self._json({"ok": False, "message": "That session is no longer around"}, 404)
            return
        ok, message = new_session(cwd)
        self._json({"ok": ok, "message": message}, 200 if ok else 409)

    @route("POST", "/api/new-folder")
    def _post_new_folder(self, payload: dict, session_id: str) -> None:
        # /api/new can only reach a folder the panel is already showing, because
        # it reads the folder off a session rather than off the request. This
        # reaches anywhere — but still not by being told where: it opens a
        # chooser on this machine and uses what the person at the desk picked in
        # it. The request says "ask", never "here". Same loopback gate as
        # everything that starts a process.
        if not config.SAY_ENABLED:
            self._json({"ok": False, "message": "Starting is off because the panel is not bound "
                                                "to loopback"}, 403)
            return
        # Open where the sessions are, when they agree on one place, rather than
        # at home every time. A hint about where to *start* is not the folder it
        # returns, so this one may come off the list.
        folders = {s["cwd"] for s in STORE.snapshot()["sessions"] if s.get("cwd")}
        start = folders.pop() if len(folders) == 1 else str(HOME)
        picked, message = pick_folder(start)
        if not picked:
            # Cancelling is the ordinary outcome, not an error: 200, and the UI
            # says what happened without dressing it as a failure.
            self._json({"ok": False, "cancelled": True, "message": message}, 200)
            return
        ok, message = new_session(picked)
        self._json({"ok": ok, "message": message, "cwd": picked}, 200 if ok else 409)

    @route("POST", "/api/rename")
    def _post_rename(self, payload: dict, session_id: str) -> None:
        session = self._session_by_id(session_id)
        if not session:
            self._json({"ok": False, "message": "That session is no longer running"}, 404)
            return
        # An empty name — or the session's own name typed back — clears the
        # override rather than storing a second copy of the default.
        name = clean_name(payload.get("name"))
        names = load_names()
        keep = bool(name) and name != session["defaultName"]
        if keep:
            names[session_id] = name
            save_names(names)
        elif names.pop(session_id, None) is not None:
            save_names(names)
        self._json({
            "ok": True,
            "message": "Renamed" if keep else "Name reset",
            "name": name if keep else shown_name(None, session["defaultName"], session.get("cwd") or "",
                                                 session.get("title")),
        })

    @route("POST", "/api/unpair")
    def _post_unpair(self, payload: dict, session_id: str) -> None:
        pairs = load_pairs()
        if pairs.pop(session_id, None) is not None:
            save_pairs(pairs)
        self._json({"ok": True, "message": "Pairing cleared"})


    MIME = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".woff2": "font/woff2",
        ".svg": "image/svg+xml",
        ".json": "application/json",
    }

    def _serve_static(self, name: str, content_type: str | None = None) -> None:
        target = (STATIC_DIR / name.lstrip("/")).resolve()
        # Never serve outside the static directory.
        if not str(target).startswith(str(STATIC_DIR) + os.sep) or not target.is_file():
            self._send(404, b"not found", "text/plain")
            return
        kind = content_type or self.MIME.get(target.suffix, "application/octet-stream")
        self._send(200, target.read_bytes(), kind)


class PanelServer(ThreadingHTTPServer):
    """The panel's server: plain http, and https on the same port once there is
    a certificate for this machine's tailnet name (see watchtower/tailnet.py).

    One port rather than two because the port is the thing written down and
    bookmarked, and a phone given the https address and a laptop on the wifi
    given the http one should both be right. A TLS connection opens with a
    handshake record, whose first byte is 0x16; an http request opens with a
    method name, which never does. So the first byte is peeked — not read — in
    the connection's own thread, and only a handshake is wrapped.
    """

    daemon_threads = True
    # How long a connection may sit silent before its first byte. A browser
    # preconnecting holds a thread for this long at most.
    FIRST_BYTE_SECONDS = 15.0

    def finish_request(self, request, client_address) -> None:
        context = tailnet.tls_context()
        if context is None:
            super().finish_request(request, client_address)
            return
        try:
            request.settimeout(self.FIRST_BYTE_SECONDS)
            first = request.recv(1, socket.MSG_PEEK)
        except OSError:
            return
        if first != b"\x16":
            request.settimeout(None)
            super().finish_request(request, client_address)
            return
        try:
            wrapped = context.wrap_socket(request, server_side=True)
        except (OSError, ssl.SSLError):
            # A handshake that failed — a scanner, a client that would not take
            # the certificate. Nothing to answer, and nothing worth a word.
            return
        try:
            wrapped.settimeout(None)
            super().finish_request(wrapped, client_address)
        finally:
            try:
                wrapped.close()
            except OSError:
                pass
