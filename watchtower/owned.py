"""Turns the panel runs itself, on sessions nothing else is holding.

The one thing a terminal keeps to itself is the flags a turn starts under, so
the panel runs a turn of its own down a pipe it holds: `claude --print
--input-format stream-json` on an existing transcript, alive between turns.

Two imports are deliberately not at the top. `STORE` and `deliver_later` both
sit above this module — the store reads what is running here to draw a row, and
the deliverer sends a message through here when the panel is what holds the
session — so they are imported where they are used rather than making a cycle
out of a one-line call.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from watchtower.config import MAX_OWNED, OWNED_FILE
from watchtower.control import top_level_env
from watchtower.errands import own_errand
from watchtower.rows import forget_row, keep_row, kept_rows, load_pinned
from watchtower.sandbox import (
    can_box, is_sandboxed, lan_rekey, last_error, load_lan, load_sandboxed, log_file, reap_stale,
    sandbox_rekey, secrets_for, secrets_rekey, set_sandboxed, stop_container, token_stale, wrap,
)
from watchtower.transcript import has_conversation
from watchtower.windows import load_names, save_names


# The one thing a terminal keeps to itself is the flags a turn starts under. So
# the panel runs a turn of its own: `claude --print --resume <id>` picks up the
# conversation that is already there, appends to the same transcript, and exits.
#
# That is the whole trick, and it is why this is small. The permission mode is
# an argument, so changing it is changing what the next turn is launched with —
# no process to signal, nothing to restart, nothing to take over, and no state
# to keep in step beyond a remembered word. Switching is instant because there
# is nothing to switch: the choice is not applied until a turn is launched, and
# a turn is launched from scratch every time.
#
# What this deliberately does not do is take a session away from a terminal.
# Two processes appending to one transcript is the failure this area is littered
# with, so a turn only ever runs for a session no live process is holding, and
# only one at a time. A session in a terminal is not eligible and is not made
# eligible by force: end it first, which is a button that already exists.

# What the panel will launch a turn in, keyed the way the transcript reports it
# — `default`, translated to `manual` at the argv boundary, which is what the
# CLI actually accepts.
#
# `bypassPermissions` and `dontAsk` are still not offered: they never ask
# anybody, so a panel that can answer prompts has nothing to answer and no way
# to know what was done in its name.
#
# `auto` is offered, because it is Claude Code's own default and leaving it out
# meant the panel could not run a session the way its terminal already does. It
# is worth knowing what it is, though: a classifier decides what needs approval,
# and what it approves never reaches the panel at all — in testing it ran
# `rm -rf` with no prompt raised. The three others either ask or hold back.
#
# Asking is no longer a dead end in any of them: a turn here is launched with
# `--permission-prompt-tool stdio`, so a prompt arrives in the panel and the
# tool waits. What no mode changes is that Claude Code judges some commands safe
# enough not to ask about at all, and those still run.
OWNED_MODES = ("default", "auto", "plan", "acceptEdits")
# What a session started fresh from the panel begins in. Auto, because that is
# how its own terminal would start it and a new session asking about every
# file read was the panel being stricter than Claude Code. A session adopted or
# resumed keeps whatever it was in; this is only for one with no past.
NEW_SESSION_MODE = "auto"
CLI_MODES = {"default": "manual"}
# The models a session the panel runs can be switched to, as Claude Code's own
# aliases rather than ids: an alias follows the newest model of its family, so
# the list does not go stale every release. `default` is no `--model` at all —
# whatever the user's settings pick. Each is checked against Claude Code
# 2.1.335, which answers a `set_model` for any of them with the id it resolved.
OWNED_MODELS = ("default", "fable", "opus", "sonnet", "haiku")
# A turn is a whole conversation turn, which can be minutes. Long, not endless.
OWNED_SECONDS = 1800.0

# How long a prompt raised by a panel turn waits for somebody to answer it in the
# panel. Long, because the answer is a person noticing; not endless, because a
# turn holding a pipe open forever is a process nobody will ever reap.
OWNED_ASK_SECONDS = 600.0

_OWNED_LOCK = threading.Lock()
# sessionId -> the prompt standing in front of that turn, as the panel shows it.
# A turn holds its pipe open while this is set: the tool has not run, and will
# not, until an answer comes back down it.
OWNED_ASK: dict[str, dict] = {}
# sessionId -> the answer given, and the event the waiting turn is parked on.
_ASK_ANSWER: dict[str, dict] = {}
_ASK_EVENTS: dict[str, threading.Event] = {}
# sessionId -> when its turn started. Also the guard against a second turn, and
# against a terminal being opened on the transcript underneath a running one.
OWNED_BUSY: dict[str, float] = {}
# sessionId -> how the last one went, so the panel can say so after the fact.
# A turn is launched and let go of, so this is the only place its outcome lands.
OWNED_LAST: dict[str, dict] = {}
# sessionId -> what was typed at it while it was answering, in the order it was
# typed. One turn runs at a time down a held pipe — the transcript is being
# written by the turn in flight, and a second turn written into it is the
# two-turns-one-conversation failure the whole area is built to avoid — so the
# panel does here what the terminal's own prompt does when you type ahead of it:
# it holds the message and sends it the instant the turn ends.
#
# *It is still answering the last one* was the alternative, and it was the answer
# to a question nobody asked. Nothing about the panel's timing is the typist's
# business: the message was written, it is going in, and being told to come back
# in four minutes and press Send again is work the panel can do itself.
OWNED_QUEUE: dict[str, list[str]] = {}
# sessionId -> when the queue behind it was held back. Stopping a turn used to
# throw the queue away, on the reasoning that a train of thought you have just
# stopped should not carry on regardless. Half of that was right: what must not
# happen is the next message going in a tenth of a second after you pressed
# Stop. Throwing away what you typed was the wrong half — it is your writing,
# sometimes several minutes of it, and the panel deleting it is not the panel's
# call to make. So it is kept and held instead, and the strip that shows it asks
# what you want done with it.
OWNED_HELD: dict[str, float] = {}
# sessionId -> when it was told to stop. A turn ends in a result frame either way,
# and this is what tells one that was stopped from one that failed: an interrupted
# turn comes back `is_error` with `error_during_execution`, which read as the turn
# having gone wrong when in fact it did exactly what it was told.
OWNED_STOPPING: dict[str, float] = {}
# sessionId -> what compaction is doing, or how the last one went. A compaction
# is a turn like any other from the pipe's point of view, but its `result` frame
# carries an empty string, so on the outcome machinery alone it reads as a turn
# that finished and said nothing. What it actually did arrives in three `system`
# frames, which is what this records:
#
#   {"subtype":"status","status":"compacting"}                      it started
#   {"subtype":"status","status":null,"compact_result":"success"}   it worked
#   {"subtype":"compact_boundary","compact_metadata":{...}}         by how much
#
# `compact_metadata` carries `pre_tokens` and `post_tokens`, which is the only
# honest way to say what was gained — the panel's own context reading comes off
# the *next* assistant turn, so it does not move until the session is used again.
OWNED_COMPACT: dict[str, dict] = {}
# sessionId -> what it says it can be asked for: `available`, and `terminalOnly`,
# the ones it keeps for its own prompt. Straight off its `init` frame, because a
# held pipe and a messaging socket do not agree about slash commands and only the
# session knows which it is. Empty until it has spoken once.
OWNED_COMMANDS: dict[str, dict] = {}
# Bounded, because a queue with no end is a session answering questions you
# stopped caring about ten turns ago. Past this the message is refused, which is
# the one place a refusal says something true: you have typed more than you can
# have meant for one conversation to answer in order.
MAX_QUEUED = 10


def load_owned() -> dict[str, dict]:
    """sessionId -> {mode, here} for the sessions the panel runs turns for.

    `here` says the panel was handed this one deliberately — it ended the
    terminal session to take it — as against a mode merely picked for a session
    in passing. It is what stops an adopted row reading as a dead one: nothing
    is running, which is normal between turns, and the row should say which of
    those two it is.

    An older file holds a bare mode string per id, and is read as one.
    """
    try:
        data = json.loads(OWNED_FILE.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict] = {}
    for key, value in data.items():
        if isinstance(value, str):
            value = {"mode": value}
        if not isinstance(value, dict):
            continue
        mode = str(value.get("mode") or OWNED_MODES[0])
        out[str(key)] = {"mode": mode if mode in OWNED_MODES else OWNED_MODES[0],
                         "here": bool(value.get("here"))}
        # Only written down once one has been picked; no entry is `default`.
        model = str(value.get("model") or "")
        if model in OWNED_MODELS and model != "default":
            out[str(key)]["model"] = model
    return out


def save_owned(owned: dict[str, dict]) -> None:
    if len(owned) > MAX_OWNED:
        owned = dict(list(owned.items())[-MAX_OWNED:])
    OWNED_FILE.parent.mkdir(parents=True, exist_ok=True)
    OWNED_FILE.write_text(json.dumps(owned, indent=2))


def owned_state() -> dict[str, dict]:
    """What the panel knows about turns it runs, per session, for the feed."""
    kept = load_owned()
    with _OWNED_LOCK:
        busy = dict(OWNED_BUSY)
        last = {k: dict(v) for k, v in OWNED_LAST.items()}
        asking = {k: dict(v) for k, v in OWNED_ASK.items()}
        waiting = {k: list(v) for k, v in OWNED_QUEUE.items() if v}
        held = set(OWNED_HELD)
        stopping = set(OWNED_STOPPING)
        compacting = {k: dict(v) for k, v in OWNED_COMPACT.items()}
        commands = {k: dict(v) for k, v in OWNED_COMMANDS.items()}
        held_models = {k: v.get("modelId") for k, v in OWNED_PROCS.items() if v.get("modelId")}
    out: dict[str, dict] = {}
    boxed = load_sandboxed()
    with _OWNED_LOCK:
        in_box = {k: v.get("runtime") or "runc" for k, v in OWNED_PROCS.items() if v.get("container")}
        missed = {k: list(v.get("lanMissed") or []) for k, v in OWNED_PROCS.items() if v.get("container")}
    lan = load_lan()
    for session_id in (set(kept) | set(busy) | set(last) | set(asking) | set(waiting)
                       | set(compacting) | set(commands) | boxed):
        out[session_id] = {
            "mode": (kept.get(session_id) or {}).get("mode", OWNED_MODES[0]),
            # The alias picked, and the id it resolved to on the held process —
            # the second only once the session has answered a switch.
            "model": (kept.get(session_id) or {}).get("model", "default"),
            "modelId": held_models.get(session_id),
            # Adopted, as against merely having had a mode picked for it.
            "here": bool((kept.get(session_id) or {}).get("here")),
            "busy": session_id in busy,
            "since": busy.get(session_id),
            "last": last.get(session_id),
            "ask": asking.get(session_id),
            # What is standing behind the turn in flight. Sent in full rather
            # than counted: a queue you cannot read is a queue you cannot decide
            # to drop something from, and dropping is the whole point of seeing
            # it. The panel is loopback-only and shows the conversation itself,
            # so there is nothing here it is not already showing.
            "queued": waiting.get(session_id) or [],
            # And whether the queue is going anywhere on its own. Held is what a
            # queue is after you stop the turn in front of it: still there, still
            # yours, and waiting to be told to go rather than going.
            "queueHeld": session_id in held and bool(waiting.get(session_id)),
            # Told to stop, and not yet come back saying it has. The button it
            # was pressed on says so for that moment rather than sitting there
            # looking unpressed.
            "stopping": session_id in stopping,
            # What compaction is doing, or what the last one did. Distinct from
            # `last` because a compaction's own result frame is empty — see
            # OWNED_COMPACT.
            "compact": compacting.get(session_id),
            # What this session says it takes, for the composer's /-picker. Null
            # until it has said — the panel's own list stands in until then.
            "commands": commands.get(session_id),
            # Held open, i.e. a process is there between turns — which is what
            # makes the row a running session rather than one that wakes up.
            "running": owned_running(session_id),
            # Switched to run in the sandbox, and whether the process serving it
            # right now actually is in one — they differ for the moment between
            # flipping the switch and the next start.
            "sandbox": session_id in boxed,
            "boxed": session_id in in_box,
            # `runsc` when it has a kernel of its own (gVisor), `runc` when not.
            "boxRuntime": in_box.get(session_id),
            # Local addresses it may reach after all, as typed, and any host
            # name among them that did not resolve when the box started.
            "lan": lan.get(session_id, []),
            "lanMissed": missed.get(session_id, []),
            # Secret names this session's box is given (never the values).
            "secrets": secrets_for(session_id) if session_id in boxed else [],
        }
    return out


# A session the panel holds open. One `claude --print --input-format stream-json`
# per adopted session, alive between turns rather than spawned for each: it
# serves turn after turn down the same pipe, which is what makes the session
# *running* rather than a row that wakes up when poked.
#
# Holding it is also what makes the mode a live setting. `set_permission_mode`
# is refused on the messaging socket because its callback is not registered
# there — but this transport owns the session's stdio, where it is registered,
# and it answers `{"subtype":"success","response":{"mode":"acceptEdits"}}` and
# takes effect on the next tool. That is the thing this whole area was opened to
# find, and it only works while something holds the pipe.
OWNED_PROCS: dict[str, dict] = {}


def owned_write(session_id: str, frame: dict) -> bool:
    """One JSON line into a held session's stdin, or False if it is not there."""
    with _OWNED_LOCK:
        held = OWNED_PROCS.get(session_id)
    if not held or held["proc"].poll() is not None:
        return False
    try:
        with held["write"]:
            held["proc"].stdin.write(json.dumps(frame) + "\n")
            held["proc"].stdin.flush()
        return True
    except (OSError, ValueError):
        return False


def owned_running(session_id: str) -> bool:
    with _OWNED_LOCK:
        held = OWNED_PROCS.get(session_id)
    return bool(held) and held["proc"].poll() is None


def ask_from_panel(session_id: str, request: dict) -> dict:
    """Park a turn on the prompt it raised and hand back the answer to send.

    This is the whole of what the control channel buys. `--permission-prompt-tool
    stdio` makes Claude Code ask over the pipe the panel is holding, so the
    question arrives here as a can_use_tool control_request and the tool does not
    run until a control_response goes back. A permission prompt and a
    multiple-choice question come up this same channel; `requires_user_interaction`
    is what tells them apart, and a question's answers ride back inside the input
    it was going to use.

    Nobody answering is the case worth being careful about: a turn parked forever
    holds a pipe and a process. So the wait has a deadline, and running out is a
    refusal — the safe direction, and one the turn can explain.
    """
    event = threading.Event()
    standing = {
        "requestId": str(request.get("request_id") or ""),
        "tool": str(request.get("tool_name") or "a tool"),
        "name": str(request.get("display_name") or request.get("tool_name") or "a tool"),
        "what": str(request.get("description") or "")[:300],
        "input": request.get("input") if isinstance(request.get("input"), dict) else {},
        # A question rather than a gate: the panel draws options instead of
        # allow-and-deny, and answering it *is* allowing it.
        "asks": bool(request.get("requires_user_interaction")),
        "at": time.time(),
        "seconds": OWNED_ASK_SECONDS,
    }
    with _OWNED_LOCK:
        OWNED_ASK[session_id] = standing
        _ASK_EVENTS[session_id] = event
        _ASK_ANSWER.pop(session_id, None)
    try:
        answered = event.wait(OWNED_ASK_SECONDS)
        with _OWNED_LOCK:
            given = _ASK_ANSWER.pop(session_id, None)
    finally:
        with _OWNED_LOCK:
            OWNED_ASK.pop(session_id, None)
            _ASK_EVENTS.pop(session_id, None)
    if not answered or not given:
        return {"behavior": "deny", "message": "Nobody answered this in the panel, so it was refused"}
    if given.get("behavior") != "allow":
        return {"behavior": "deny", "message": str(given.get("message") or "Refused from the panel")}
    # Allowing runs the tool on the input it asked with. A question is allowed the
    # same way, with the answers written into that input: `answers` is keyed by
    # the question's own text, and several picks join on ", ".
    used = dict(standing["input"])
    picks = given.get("answers")
    if isinstance(picks, dict) and isinstance(used.get("questions"), list):
        answers = {}
        for question in used["questions"]:
            if not isinstance(question, dict):
                continue
            chosen = picks.get(str(question.get("question") or ""))
            if isinstance(chosen, list):
                chosen = ", ".join(str(c) for c in chosen if str(c).strip())
            chosen = str(chosen or "").strip()
            if chosen:
                answers[question["question"]] = chosen
        if answers:
            used["answers"] = answers
    return {"behavior": "allow", "updatedInput": used}


def answer_from_panel(session_id: str, request_id: str, decision: dict) -> tuple[bool, str]:
    """Hand an answer to the turn parked on a prompt."""
    with _OWNED_LOCK:
        standing = OWNED_ASK.get(session_id)
        event = _ASK_EVENTS.get(session_id)
        if not standing or not event:
            return False, "Nothing here is waiting to be answered"
        # The id has to match. A panel repainted between two prompts would
        # otherwise answer the second with what was clicked for the first.
        if request_id and request_id != standing["requestId"]:
            return False, "That answer was for a prompt that has already gone"
        _ASK_ANSWER[session_id] = decision
        event.set()
    allowed = decision.get("behavior") == "allow"
    if standing["asks"] and allowed:
        return True, "Answered"
    return True, "Allowed" if allowed else "Refused"


# sessionId -> when it was told to clear. A cleared session comes back under a
# *different* id — measured against 2.1.239, which answered a `/clear` turn with
# a fresh `init` frame carrying a new session_id and no memory of what came
# before — so this is what tells the reader that the id it is about to see is
# the same conversation carrying on rather than somebody else's frames.
OWNED_CLEARING: dict[str, float] = {}


# old id -> (new id, when). A cleared session comes back under a different id,
# and something has to say where it went: the browser is looking at the old one,
# and a row that vanishes reads as a session that ended. Held for a few minutes,
# which is far longer than the poll that needs it.
OWNED_MOVED: dict[str, tuple[str, float]] = {}
MOVED_SECONDS = 300.0


def owned_moved() -> dict[str, str]:
    """Where recently cleared sessions went, for the feed to carry."""
    now = time.time()
    with _OWNED_LOCK:
        for old in [k for k, (_, when) in OWNED_MOVED.items() if now - when > MOVED_SECONDS]:
            OWNED_MOVED.pop(old, None)
        return {old: new for old, (new, _) in OWNED_MOVED.items()}


# Everything filed under a session id, so a session that changes its id can be
# followed rather than lost. Every one of these is keyed the same way, and a
# clear that moved eight of the nine would be a bug nobody found until the ninth
# mattered — so the list is written down once and walked.
OWNED_BY_ID = ("OWNED_ASK", "_ASK_ANSWER", "_ASK_EVENTS", "OWNED_BUSY", "OWNED_LAST",
               "OWNED_QUEUE", "OWNED_HELD", "OWNED_STOPPING", "OWNED_COMPACT",
               "OWNED_COMMANDS", "OWNED_PROCS", "OWNED_CLEARING")


def owned_rekey(old: str, new: str, held: dict) -> None:
    """Follow a session that has become a different session id.

    `/clear` does not clear a conversation in place: Claude Code starts a new one
    and reports a new `session_id` from then on. The process is the same process
    and the folder is the same folder, so from the panel's side this is one
    session that has changed its name — and everything the panel files under the
    old name has to move with it, or the row goes on showing a transcript that
    has stopped growing while the session it names writes somewhere else.

    The old transcript is deliberately left alone. It is the conversation that
    was cleared; it is still on disk and still resumable, and deleting somebody's
    history is not what *clear* asked for.
    """
    if not old or not new or old == new:
        return
    here = globals()
    with _OWNED_LOCK:
        for name in OWNED_BY_ID:
            store = here[name]
            if old in store:
                store[new] = store.pop(old)
        held["id"] = new
        OWNED_PROCS[new] = held
    # The row keeps its name, its folder and its place in your order: it is the
    # same session to look at, and a cleared session sliding to the bottom of the
    # list under a folder name would read as the old one having gone.
    rows = kept_rows()
    was = dict(rows.get(old) or {})
    if was:
        keep_row({**was, "sessionId": new, "lastSeen": time.time()})
        forget_row(old)
    names = load_names()
    if names.get(old):
        names[new] = names[old]
        names.pop(old, None)
        save_names(names)
    owned = load_owned()
    if old in owned:
        owned[new] = owned.pop(old)
        save_owned(owned)
    # A boxed session is still boxed after a clear: it is the same process.
    sandbox_rekey(old, new)
    lan_rekey(old, new)
    secrets_rekey(old, new)
    # Whoever asked for the clear is waiting to be told where the session went,
    # so that the browser can go on looking at it rather than at a row that is
    # not there any more.
    with _OWNED_LOCK:
        OWNED_MOVED[old] = (new, time.time())
        # A session cleared twice leaves a trail, and the trail has to lead all
        # the way to where it is now rather than to the id it had in between.
        for older, (went, when) in list(OWNED_MOVED.items()):
            if went == old:
                OWNED_MOVED[older] = (new, when)
    # So the turn this happened in reports itself as a clear whichever way it
    # was asked for — the button sets OWNED_CLEARING, and `/clear` typed into
    # the box does not.
    held["justCleared"] = True
    moved = held.get("moved")
    if moved:
        moved.set()


# How long to wait for a cleared session to say what it is called now. It came
# back inside two seconds when this was measured; the ceiling is for a machine
# under load, and going over it is not a failure — the poll finds the row a
# moment later either way.
CLEAR_WAIT = 20.0


def owned_clear(session_id: str) -> tuple[bool, str, str]:
    """Start the session's conversation again, empty, in the same folder.

    `/clear` down the held pipe, which is the one transport that expands it — a
    message over a session's own socket is queued with expansion switched off,
    so the same six characters sent there arrive as prose. See the note on
    /api/owned/compact, which is the same argument for the same reason.

    What is different from compacting, and the reason this is not one line: the
    session comes back with a new id. The reader follows it there (see
    OWNED_CLEARING and owned_rekey) and the answer carries the new id back, so
    the browser can look at the session it is now rather than the one it was.
    """
    with _OWNED_LOCK:
        held = OWNED_PROCS.get(session_id)
        busy = session_id in OWNED_BUSY or bool(OWNED_QUEUE.get(session_id))
        already = session_id in OWNED_CLEARING
    if not held:
        return False, "The panel is not running that session", ""
    if busy:
        return False, "It is mid-turn — let that finish, then clear it", ""
    if already:
        return False, "It is already clearing", ""
    moved = threading.Event()
    held["moved"] = moved
    with _OWNED_LOCK:
        OWNED_CLEARING[session_id] = time.time()
        OWNED_BUSY[session_id] = time.time()
    if not owned_write(session_id, user_turn("/clear")):
        with _OWNED_LOCK:
            OWNED_CLEARING.pop(session_id, None)
            OWNED_BUSY.pop(session_id, None)
        held.pop("moved", None)
        return False, "It would not take the clear — the pipe has gone", ""
    # Waited for, rather than answered straight away: the new id is the useful
    # half of the answer, and a browser told only "clearing…" would go on showing
    # a session that no longer exists under that name until the next poll — and
    # then show it as gone. The wait is short and the fallback is that poll.
    if moved.wait(CLEAR_WAIT):
        held.pop("moved", None)
        return True, "Cleared — the same folder, with nothing behind it", held.get("id") or ""
    held.pop("moved", None)
    return True, "Clearing — it is starting the conversation again", ""


def owned_name_itself(held: dict, said: str) -> None:
    """Register a session the panel started, the moment it says what it is.

    A session that does not exist yet cannot be resumed and has no id to be
    keyed by: `claude --print --input-format stream-json` with no `--resume`
    writes nothing and announces nothing until it is sent something, and only
    then says which session it has become. So the process is started first and
    identified afterwards, out of its own first frames.
    """
    held["id"] = said
    with _OWNED_LOCK:
        OWNED_PROCS[said] = held
        # Its first turn is already running — it was sent something to make it
        # exist at all.
        OWNED_BUSY[said] = time.time()
    if said not in kept_rows():
        cwd = held.get("cwd") or ""
        keep_row({
            "sessionId": said, "name": held.get("name") or os.path.basename(cwd) or "new session",
            "cwd": cwd, "startedAt": time.time(), "lastSeen": time.time(),
            "version": None, "kind": "interactive",
        })
    owned = load_owned()
    owned[said] = {**(owned.get(said) or {}), "mode": held.get("mode") or OWNED_MODES[0], "here": True}
    save_owned(owned)
    held["named"].set()


def user_turn(text: str) -> dict:
    """One typed message, as the stream-json input format wants it."""
    return {"type": "user",
            "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


def ordinal(n: int) -> str:
    """2 -> "2nd". For saying where in the queue a message landed."""
    return f"{n}{'th' if n % 100 in (11, 12, 13) else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def owned_queue_add(session_id: str, text: str) -> tuple[bool, str]:
    """Hold a message behind the turn in flight, and say where it landed.

    Called once the caller has established that it cannot go now — a turn is
    running, or something is already waiting for one. It takes the lock itself
    rather than being called under it, so there is one place that knows how the
    queue is guarded.
    """
    with _OWNED_LOCK:
        queue = OWNED_QUEUE.setdefault(session_id, [])
        if len(queue) >= MAX_QUEUED:
            return False, (f"There are already {MAX_QUEUED} messages waiting behind this "
                           "turn — let it get through some of them first")
        queue.append(text)
        place = len(queue)
    return True, ("Held for it — this goes in the moment the turn ends" if place == 1
                  else f"Held for it — {ordinal(place)} in the queue behind this turn")


def owned_queued(session_id: str) -> list[str]:
    with _OWNED_LOCK:
        return list(OWNED_QUEUE.get(session_id) or [])


def owned_unqueue(session_id: str, index: int | None) -> tuple[bool, str]:
    """Take something back out of the queue before the turn reaches it.

    A message typed three turns ago can be answered by the turn that was running
    when you typed it, and then it is worse than unsent. Nothing can be taken
    back once it has gone down the pipe, so this only ever touches what is still
    waiting — and it says which of the two happened rather than reporting success
    for a message that has already been asked.
    """
    with _OWNED_LOCK:
        queue = OWNED_QUEUE.get(session_id) or []
        if not queue:
            return False, "Nothing is waiting behind this turn"
        if index is None:
            OWNED_QUEUE.pop(session_id, None)
            OWNED_HELD.pop(session_id, None)
            return True, ("Dropped the message that was waiting" if len(queue) == 1
                          else f"Dropped the {len(queue)} messages that were waiting")
        if not 0 <= index < len(queue):
            return False, "That message has already gone in"
        queue.pop(index)
        if not queue:
            OWNED_QUEUE.pop(session_id, None)
            OWNED_HELD.pop(session_id, None)
    return True, "Dropped it"


def owned_flush(session_id: str) -> None:
    """Send what was typed ahead, now that the turn it was typed behind is done.

    Called from the reader the instant a result lands, which is the instant the
    terminal's own prompt would have taken it. One at a time and in order: each
    queued message waits for the result of the one before it, exactly as it would
    have if you had waited yourself before pressing Send.

    A pipe that has gone in the meantime is not this function's problem to
    report — nobody is waiting on it — so the message goes back to the deliverer,
    which starts the session up and puts it in there. That is the same promise
    the composer made when it took it.
    """
    with _OWNED_LOCK:
        if session_id in OWNED_BUSY:
            return
        # Held by a stop. The turn that was in front of the queue has ended —
        # that is what called this — but ending it is what you asked for, and
        # sending the next message on the strength of it is exactly the thing
        # the stop was meant to prevent. It goes when you say, see owned_resume.
        if session_id in OWNED_HELD:
            return
        queue = OWNED_QUEUE.get(session_id) or []
        if not queue:
            OWNED_QUEUE.pop(session_id, None)
            return
        text = queue.pop(0)
        if not queue:
            OWNED_QUEUE.pop(session_id, None)
        OWNED_BUSY[session_id] = time.time()
    if owned_write(session_id, user_turn(text)):
        return
    from watchtower.input import deliver_later

    with _OWNED_LOCK:
        OWNED_BUSY.pop(session_id, None)
    deliver_later(session_id, text)


def owned_interrupt(session_id: str) -> tuple[bool, str]:
    """Stop the turn a held session is in the middle of.

    `{"subtype": "interrupt"}` down the same control channel the mode is set on,
    which is the whole of it. Verified against a held session: the request is
    answered `{"subtype": "success", "response": {"still_queued": []}}`, the
    transcript gains a `[Request interrupted by user]` turn where Claude Code
    stopped, the turn ends `error_during_execution`, and the process stays up and
    takes the next turn normally. Nothing is killed and nothing is restarted.

    What is typed ahead is kept, and held. Delivering it a tenth of a second
    later — into a session that is now waiting for you to say what you actually
    want — is the opposite of what stopping meant, so it does not go in on its
    own. But it is not thrown away either: it is minutes of your writing, and it
    is still there in the strip with *Send them* and *Drop them* beside it. Which
    of those you want is not something the panel can work out for you.
    """
    with _OWNED_LOCK:
        held = OWNED_PROCS.get(session_id)
        busy = session_id in OWNED_BUSY
    if not held:
        return False, "The panel is not running that session"
    if not busy:
        return False, "It is not working on anything"
    if not owned_write(session_id, {
            "type": "control_request", "request_id": f"interrupt-{uuid.uuid4()}",
            "request": {"subtype": "interrupt"}}):
        return False, "It would not take the interrupt — the pipe has gone"
    with _OWNED_LOCK:
        OWNED_STOPPING[session_id] = time.time()
        kept = len(OWNED_QUEUE.get(session_id) or [])
        if kept:
            OWNED_HELD[session_id] = time.time()
    if not kept:
        return True, "Stopping it"
    return True, ("Stopping it — the message waiting behind it is held, not sent"
                  if kept == 1 else
                  f"Stopping it — the {kept} messages waiting behind it are held, not sent")


def owned_resume(session_id: str) -> tuple[bool, str]:
    """Let a held queue go after all — the *Send them* on the strip.

    The one thing this does not do is decide anything: it takes the hold off and
    hands over to the same flush that would have run when the turn ended, so a
    queue released here goes in one at a time and in order, exactly as a queue
    that was never stopped does.
    """
    with _OWNED_LOCK:
        queue = list(OWNED_QUEUE.get(session_id) or [])
        if not queue:
            OWNED_HELD.pop(session_id, None)
            return False, "Nothing is waiting"
        if session_id not in OWNED_HELD:
            return False, "It is already on its way in"
        if not OWNED_PROCS.get(session_id):
            return False, "The panel is not running that session"
        OWNED_HELD.pop(session_id, None)
    owned_flush(session_id)
    return True, ("Sending it" if len(queue) == 1
                  else f"Sending them — {len(queue)}, in the order you typed them")


def owned_reader(session_id: str, held: dict) -> None:
    """Everything the held session says, for as long as it is held.

    `session_id` is what it was known as at the start, which for a session the
    panel has just created is nothing at all — so the key is read off the held
    record each time, and is filled in as soon as the session names itself.
    """
    proc = held["proc"]
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                frame = json.loads(line)
            except ValueError:
                continue
            kind = frame.get("type")
            # A session the panel started says which one it is in its first
            # frames, and nothing can be filed under it until it has.
            if held.get("id") is None and isinstance(frame.get("session_id"), str):
                owned_name_itself(held, frame["session_id"])
            # And a session that was cleared comes back as a different one.
            #
            # Whenever it changes, not only when the panel asked for it. Gating
            # this on OWNED_CLEARING looked careful and was a hole: `/clear`
            # typed into the box goes down the same pipe as a message — for a
            # session the panel runs it is expanded rather than rewritten, which
            # is the whole point of that transport — and so does one that was
            # typed ahead and flushed later. Both cleared the conversation and
            # left the panel filing under the old id: the row went on showing a
            # transcript that had stopped growing while the session it named
            # wrote somewhere else. Measured, not reasoned about.
            #
            # There is nothing to be careful of. These frames come off the pipe
            # of a process the panel started and holds; a new session_id on it
            # means that process is on a new conversation, however it got there,
            # and following it is the only reading that keeps the row honest.
            said = frame.get("session_id")
            if isinstance(said, str) and held.get("id") and said != held["id"]:
                owned_rekey(held["id"], said, held)
            session_id = held.get("id") or session_id
            if not session_id:
                continue
            if kind == "control_request":
                request = frame.get("request") or {}
                if request.get("subtype") != "can_use_tool":
                    continue
                # The answer waits on a person, so it cannot be waited for here:
                # this thread is the only reader, and the session goes on talking.
                def settle(request=request, request_id=frame.get("request_id")) -> None:
                    reply = ask_from_panel(session_id, {**request, "request_id": request_id})
                    owned_write(session_id, {
                        "type": "control_response",
                        "response": {"subtype": "success", "request_id": request_id,
                                     "response": reply},
                    })
                threading.Thread(target=settle, daemon=True).start()
                continue
            if kind == "assistant":
                # The model is speaking, so a turn is under way whatever the
                # panel thought. After a Send now Claude Code may run the
                # messages as a turn of their own once the cut one has ended,
                # and this is what notices it.
                with _OWNED_LOCK:
                    if session_id not in OWNED_BUSY and OWNED_PROCS.get(session_id) is held:
                        OWNED_BUSY[session_id] = time.time()
            if kind == "result":
                held["turnStarted"] = False
                cost = frame.get("total_cost_usd")
                with _OWNED_LOCK:
                    sent_now = OWNED_SENDNOW.pop(session_id, None)
                    stopped = OWNED_STOPPING.pop(session_id, None) is not None
                    cleared = (OWNED_CLEARING.pop(session_id, None) is not None
                               or held.pop("justCleared", False))
                # A stopped turn reports itself as an error, and it is not one:
                # it did what it was told. Said plainly, and not in the red that
                # the row keeps for a turn that actually went wrong.
                if cleared:
                    # A clear answers with an empty result like any other turn,
                    # and reporting "the turn finished — $0.0000" for it would be
                    # the panel narrating its own plumbing.
                    ok, message = True, "Cleared — nothing behind it now"
                elif stopped:
                    ok, message = True, "You stopped it"
                elif sent_now and sent_now.get("outcome") in (None, "stopped"):
                    # Ended to make way: what was sent now runs next, as a turn
                    # of its own. A CLI that does not know send_now treats it as
                    # a plain interrupt and answers without a word on it, which
                    # comes to the same thing.
                    ok, message = True, "Stopped to take what you sent now"
                elif frame.get("is_error"):
                    said = frame.get("errors")
                    said = "; ".join(str(e) for e in said) if isinstance(said, list) and said else ""
                    ok, message = False, (said or str(frame.get("result") or "")
                                          or str(frame.get("subtype") or "It reported an error"))[:300]
                else:
                    ok = True
                    message = (f"The turn finished — ${cost:.4f}"
                               if isinstance(cost, (int, float)) else "The turn finished")
                with _OWNED_LOCK:
                    if sent_now and sent_now.get("outcome") in (None, "stopped") and not stopped:
                        # The turn for the messages is next; the row stays busy.
                        OWNED_BUSY[session_id] = time.time()
                    else:
                        OWNED_BUSY.pop(session_id, None)
                    OWNED_LAST[session_id] = {"at": time.time(), "ok": ok,
                                              "message": message, "mode": held.get("mode")}
                # And straight into whatever was typed while it was answering.
                # Here rather than on the poll: the queue is drained by the thing
                # that knows the turn ended, so nothing waits a second for a
                # browser to notice, and a panel with no browser open drains too.
                owned_flush(session_id)
                continue
            if kind == "system":
                # What compaction is doing. See OWNED_COMPACT for the three
                # frames and why the turn's own result frame cannot say it.
                sub = frame.get("subtype")
                if sub == "init":
                    held["turnStarted"] = True
                    # What this session says it can be asked for, in its own
                    # words. The panel keeps a hand-written list of commands that
                    # live in the terminal's head (TERMINAL_ONLY) and it is right
                    # about the *messaging socket*, where slash commands are
                    # switched off entirely — but it is the wrong list for a held
                    # pipe, which expands them. The session settles it: an init
                    # frame down this transport reports 47 commands available and
                    # exactly two it keeps to itself.
                    #
                    #   "terminal_slash_commands": ["doctor", "color"]
                    #
                    # Read rather than guessed, and re-read on every init — a
                    # compaction sends a fresh one, and so does a new plugin.
                    with _OWNED_LOCK:
                        OWNED_COMMANDS[session_id] = {
                            "available": sorted(
                                str(x) for x in (frame.get("slash_commands") or [])
                                if isinstance(x, str)),
                            "terminalOnly": sorted(
                                str(x) for x in (frame.get("terminal_slash_commands") or [])
                                if isinstance(x, str)),
                        }
                if sub == "status" and frame.get("status") == "compacting":
                    with _OWNED_LOCK:
                        OWNED_COMPACT[session_id] = {"at": time.time(), "running": True}
                elif sub == "status" and (frame.get("compact_result")
                                          or frame.get("compact_error")):
                    failed = frame.get("compact_error")
                    with _OWNED_LOCK:
                        OWNED_COMPACT[session_id] = {
                            **(OWNED_COMPACT.get(session_id) or {}),
                            "at": time.time(), "running": False, "ok": not failed,
                            "message": str(failed)[:300] if failed else "",
                        }
                elif sub == "compact_boundary":
                    meta = frame.get("compact_metadata") or {}
                    with _OWNED_LOCK:
                        OWNED_COMPACT[session_id] = {
                            **(OWNED_COMPACT.get(session_id) or {}),
                            "at": time.time(), "running": False, "ok": True, "message": "",
                            "before": int(meta.get("pre_tokens") or 0),
                            "after": int(meta.get("post_tokens") or 0),
                            # `manual` is ours; `auto` is Claude Code compacting
                            # on its own, which the panel did not ask for and
                            # should still report rather than pretend to own.
                            "trigger": str(meta.get("trigger") or "manual"),
                        }
                continue
            if kind == "control_response":
                # Ours: the only control_request the panel sends unprompted is a
                # mode change, and its answer is what confirms the mode took.
                answered = (frame.get("response") or {}).get("response") or {}
                with _OWNED_LOCK:
                    pending = OWNED_SENDNOW.get(session_id)
                    if pending and (frame.get("response") or {}).get("request_id") == pending["requestId"]:
                        outcome = answered.get("send_now")
                        pending["outcome"] = outcome if isinstance(outcome, str) else "stopped"
                        # Nothing was waiting after all — the turn had already
                        # taken it in — so there is no cut turn to see through.
                        if pending["outcome"] == "nothing_waiting":
                            OWNED_SENDNOW.pop(session_id, None)
                if isinstance(answered.get("mode"), str):
                    with _OWNED_LOCK:
                        held["mode"] = answered["mode"]
                # A model switch answers with the id it landed on — and an
                # unknown model is refused with the one still in force.
                landed = answered.get("model") or (frame.get("response") or {}).get("model")
                if isinstance(landed, str) and landed:
                    with _OWNED_LOCK:
                        held["modelId"] = landed
    except (OSError, ValueError):
        pass
    finally:
        # However it ended, it is no longer held.
        session_id = held.get("id") or session_id
        held["named"].set()
        with _OWNED_LOCK:
            if session_id and OWNED_PROCS.get(session_id) is held:
                OWNED_PROCS.pop(session_id, None)
            OWNED_BUSY.pop(session_id, None)
            OWNED_STOPPING.pop(session_id, None)
            OWNED_SENDNOW.pop(session_id, None)
            OWNED_CLEARING.pop(session_id, None)
            # A compaction this process did not live to finish. The record stays
            # — how the last one went is worth keeping — but the running flag
            # cannot: nothing is coming to clear it, and the panel draws a
            # session with that flag up as *Compacting*, which it would then go
            # on saying about a session that is not running at all.
            going = OWNED_COMPACT.get(session_id) if session_id else None
            if going and going.get("running"):
                OWNED_COMPACT[session_id] = {
                    **going, "running": False, "ok": False,
                    "message": "the session stopped part way through",
                }
            OWNED_ASK.pop(session_id, None)
            _ASK_EVENTS.pop(session_id, None)
            # Whatever was still waiting outlives the process it was waiting
            # for: the promise was that it goes in, and the deliverer can start
            # the session back up to keep it. Deliberately letting go clears the
            # queue before it gets here, so this only fires for a process that
            # went on its own.
            OWNED_HELD.pop(session_id, None)
            left = OWNED_QUEUE.pop(session_id, None) or []
        own_errand(proc.pid, False)
        # `stderr` is a DEVNULL rather than a pipe, so it is `None` here — and
        # closing it threw, which took the rest of this block with it and left
        # anything still queued unhandled. The one place that showed was the
        # thread's own traceback, which nobody is reading.
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except OSError:
                pass
        if left:
            from watchtower.input import deliver_later

            for text in left:
                deliver_later(session_id, text)


def _spawn(argv: list[str], cwd: str, session_id: str | None,
           boxed: bool) -> tuple[subprocess.Popen | None, dict, str]:
    """Start a held claude, in the sandbox when asked: (process, box facts, why not).

    Boxed is the same argv inside `docker run -i` — see watchtower.sandbox. A box
    that cannot be made is a refusal, never a quiet fallback to running loose:
    somebody switched it on to be sure of what this session can reach.
    """
    facts: dict = {}
    env = top_level_env()
    stderr = subprocess.DEVNULL
    if boxed:
        argv, facts, why = wrap(argv, cwd, session_id)
        if not argv:
            return None, {}, f"Not started, because it is meant to run in the sandbox: {why}"
        # The token rides in the docker client's environment, named on its
        # command line with a bare `-e`, so it is never in `ps`.
        env = {**env, **facts.get("env", {})}
        try:
            stderr = open(log_file(session_id), "w")
        except OSError:
            stderr = subprocess.DEVNULL
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, env=env, text=True, bufsize=1,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
        )
    except OSError as exc:
        return None, {}, f"Could not start it: {exc}"
    finally:
        if stderr is not subprocess.DEVNULL:
            stderr.close()
    if boxed:
        # A box that cannot set its firewall, or whose image is wrong, exits
        # within a second or two. Caught here it is a reason; missed, it is a
        # message that went down a dead pipe with nothing to say why.
        try:
            proc.wait(timeout=2.5)
        except subprocess.TimeoutExpired:
            pass
        else:
            said = last_error(session_id) or f"it exited with {proc.returncode}"
            return None, {}, f"The sandbox would not start: {said}"
    facts.pop("env", None)
    return proc, facts, ""


def _renew_box(session_id: str) -> None:
    """Let go of a box whose token is about to run out, so the next turn gets a fresh one.

    A box is given an access token and never the refresh token (see
    watchtower.sandbox), so it cannot renew itself. Between turns, with nothing
    waiting, restarting it costs a second and nothing else — the conversation is
    on disk — and is far better than a turn failing half way for want of a login.
    """
    with _OWNED_LOCK:
        held = OWNED_PROCS.get(session_id)
        idle = session_id not in OWNED_BUSY and not OWNED_QUEUE.get(session_id)
    if held and held.get("container") and idle and token_stale(held.get("expires")):
        owned_release(session_id)


def owned_hold(session_id: str, cwd: str, mode: str) -> tuple[bool, str]:
    """Start holding this session open, or say why it cannot be held."""
    if mode not in OWNED_MODES:
        return False, f"The panel does not run turns in {mode!r}"
    if owned_running(session_id):
        return True, "Already running here"
    if not cwd or not Path(cwd).is_dir():
        return False, f"Its folder is gone: {cwd}" if cwd else "That session has no folder"
    if not shutil.which("claude"):
        return False, "Cannot find the claude command on PATH"
    # Nothing to resume means nothing to hold: --resume fails on a session that
    # has never spoken, and it fails a second after being started rather than
    # visibly. A session the panel started and has not been typed at yet is the
    # one exception — it is named but empty, so it is started rather than
    # resumed, under the name it was given.
    empty = not has_conversation(session_id, cwd)
    argv = [
        shutil.which("claude") or "claude", "--print",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
        *(["--session-id", session_id] if empty else [f"--resume={session_id}"]),
        "--permission-mode", CLI_MODES.get(mode, mode),
        # Undocumented in --help, and the mechanism the official extension uses:
        # `stdio` means ask over this channel rather than at a terminal.
        "--permission-prompt-tool", "stdio",
        *_model_args(session_id),
    ]
    boxed = is_sandboxed(session_id)
    proc, box, why = _spawn(argv, cwd, session_id, boxed)
    if not proc:
        return False, why
    held = {"proc": proc, "write": threading.Lock(), "mode": mode, "cwd": cwd,
            "since": time.time(), "id": session_id, "named": threading.Event(), **box}
    with _OWNED_LOCK:
        OWNED_PROCS[session_id] = held
    # A `claude` of ours on the session's own transcript would otherwise arrive
    # in the list as a second live session. See OWN_ERRANDS.
    own_errand(proc.pid, True)
    threading.Thread(target=owned_reader, args=(session_id, held), daemon=True).start()
    return True, "Running here in the sandbox" if boxed else "Running here"


def owned_new(cwd: str, mode: str, boxed: bool = False) -> tuple[str | None, str]:
    """Start a brand new session the panel runs, and answer with its id.

    Interactive from the first word rather than adopted later. The panel names it
    — `--session-id` takes a uuid of our choosing — which is what lets the row
    exist before anything has been said: without a name of our own the process
    announces nothing until it is sent something, and the first message would
    have had to be asked for in a dialog before there was a session to type at.
    Now the session is simply there, and the first message is the first thing you
    type into it, like any other session.

    `boxed` starts it in the sandbox from its first word (the Sandbox tab's
    *Start new sessions in the sandbox*). A folder that cannot be boxed is a
    refusal that says so, not a session quietly started outside.
    """
    if mode not in OWNED_MODES:
        return None, f"The panel does not run turns in {mode!r}"
    if not cwd or not Path(cwd).is_dir():
        return None, f"That folder is gone: {cwd}" if cwd else "There is no folder to start it in"
    if boxed:
        fits, why = can_box(cwd)
        if not fits:
            return None, (f"New sessions start in the sandbox, and this one cannot: {why}. "
                          "Or turn that off on the Sandbox tab")
    claude = shutil.which("claude")
    if not claude:
        return None, "Cannot find the claude command on PATH"
    session_id = str(uuid.uuid4())
    argv = [
        claude, "--print",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--verbose",
        "--session-id", session_id,
        "--permission-mode", CLI_MODES.get(mode, mode),
        "--permission-prompt-tool", "stdio",
        *_model_args(session_id),
    ]
    if boxed:
        set_sandboxed(session_id, True)
    proc, box, why = _spawn(argv, cwd, session_id, boxed)
    if not proc:
        if boxed:
            set_sandboxed(session_id, False)
        return None, why
    held = {"proc": proc, "write": threading.Lock(), "mode": mode, "cwd": cwd,
            "since": time.time(), "id": session_id, "named": threading.Event(), **box}
    held["named"].set()
    with _OWNED_LOCK:
        OWNED_PROCS[session_id] = held
    own_errand(proc.pid, True)
    threading.Thread(target=owned_reader, args=(session_id, held), daemon=True).start()
    # The row has to exist for a session with no transcript yet, and the kept
    # record is the only thing that can carry it. Held, not pinned: it lasts as
    # long as the panel that is running it, which is as long as it means
    # anything. Pin it yourself and it outlives that too.
    keep_row({
        "sessionId": session_id, "name": os.path.basename(cwd) or "new session",
        "cwd": cwd, "startedAt": time.time(), "lastSeen": time.time(),
        "version": None, "kind": "interactive",
    })
    owned = load_owned()
    owned[session_id] = {"mode": mode, "here": True}
    save_owned(owned)
    return session_id, "Running here in the sandbox" if boxed else "Running here"


def owned_release(session_id: str) -> bool:
    """Stop holding a session, so something else can have its transcript."""
    with _OWNED_LOCK:
        held = OWNED_PROCS.pop(session_id, None)
        OWNED_BUSY.pop(session_id, None)
        OWNED_STOPPING.pop(session_id, None)
        # Letting go is deliberate, so what was queued for this session goes with
        # it rather than being restarted into a session somebody has just handed
        # back to a terminal.
        OWNED_QUEUE.pop(session_id, None)
        OWNED_HELD.pop(session_id, None)
    if not held:
        return False
    proc = held["proc"]
    try:
        proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        # Killing `docker run` is killing the client, not the box it started.
        stop_container(held.get("container") or "")
    own_errand(proc.pid, False)
    return True


def owned_set_mode(session_id: str, mode: str) -> tuple[bool, str]:
    """Change the mode. On a held session this takes effect where it is running."""
    if mode not in OWNED_MODES:
        return False, f"The panel does not run turns in {mode!r}"
    owned = load_owned()
    owned[session_id] = {**(owned.get(session_id) or {}), "mode": mode,
                         "here": bool((owned.get(session_id) or {}).get("here"))}
    save_owned(owned)
    if not owned_running(session_id):
        return True, f"The next turn here runs in {mode}"
    sent = owned_write(session_id, {
        "type": "control_request",
        "request_id": f"mode-{uuid.uuid4()}",
        "request": {"subtype": "set_permission_mode", "mode": CLI_MODES.get(mode, mode)},
    })
    if not sent:
        return True, f"The next turn here runs in {mode}"
    with _OWNED_LOCK:
        held = OWNED_PROCS.get(session_id)
        if held:
            held["mode"] = mode
    return True, f"Now running in {mode}"


def _model_args(session_id: str) -> list[str]:
    """`--model` for the model picked for this session, or nothing for the default."""
    model = (load_owned().get(session_id) or {}).get("model")
    return ["--model", model] if model and model != "default" else []


def owned_set_model(session_id: str, model: str) -> tuple[bool, str]:
    """Change the model. On a held session this takes effect from its next turn.

    Sent as `set_model` down the held pipe — the control request the SDK's
    `setModel` uses — which Claude Code applies between turns, not mid-answer.
    Not held, it is remembered and passed as `--model` when the panel next
    starts it.
    """
    if model not in OWNED_MODELS:
        return False, f"The panel does not offer the model {model!r}"
    owned = load_owned()
    entry = {**(owned.get(session_id) or {})}
    entry.setdefault("mode", OWNED_MODES[0])
    entry.setdefault("here", False)
    if model == "default":
        entry.pop("model", None)
    else:
        entry["model"] = model
    owned[session_id] = entry
    save_owned(owned)
    if not owned_running(session_id):
        return True, f"The next turn here runs on {model}"
    sent = owned_write(session_id, {
        "type": "control_request",
        "request_id": f"model-{uuid.uuid4()}",
        # No model at all is how Claude Code is asked for its default.
        "request": {"subtype": "set_model", **({} if model == "default" else {"model": model})},
    })
    if not sent:
        return True, f"The next turn here runs on {model}"
    return True, f"Switched to {model}"


def owned_say(session_id: str, cwd: str, text: str, mode: str) -> tuple[bool, str]:
    """Send a turn to the held session, holding it first if it is not held yet."""
    if not text.strip():
        return False, "There is nothing to send"
    _renew_box(session_id)
    if not owned_running(session_id):
        ok, message = owned_hold(session_id, cwd, mode)
        if not ok:
            return False, message
    with _OWNED_LOCK:
        # Behind the turn in flight, or behind anything already waiting for it.
        # The second half matters: between a turn's result landing and the queue
        # draining there is an instant where nothing is running, and a message
        # sent into it would go down the pipe ahead of one typed before it. The
        # back of the queue is the only place either can go.
        wait = session_id in OWNED_BUSY or bool(OWNED_QUEUE.get(session_id))
        if not wait:
            OWNED_BUSY[session_id] = time.time()
    # Mid-turn is not a refusal. It is the ordinary case for anybody reading an
    # answer and thinking of the next thing to ask, and holding the message is
    # what the terminal's own prompt would have done with it.
    if wait:
        ok, said = owned_queue_add(session_id, text)
        # Sending is how you say carry on. A queue held back by a stop is let go
        # here rather than sitting behind a Send that visibly did nothing — and
        # in the order it was written, this message last, because that is the
        # promise the strip makes. Wanting to say something *instead* of what is
        # waiting is what *Drop them* is for, and it is on the same strip.
        with _OWNED_LOCK:
            OWNED_HELD.pop(session_id, None)
        # And the turn may have ended while that was being written down, in which
        # case nothing else is coming along to send it.
        if ok:
            owned_flush(session_id)
        return ok, said
    turn = user_turn(text)
    if owned_write(session_id, turn):
        return True, "Sent"
    # The pipe went between holding it and writing down it — a process that had
    # exited by the time we got here. Asking for the message to be sent again is
    # asking somebody to do what we can do ourselves: let go of the dead one,
    # start it back up, and write the same turn to that.
    with _OWNED_LOCK:
        OWNED_BUSY.pop(session_id, None)
    owned_release(session_id)
    ok, message = owned_hold(session_id, cwd, mode)
    if not ok:
        return False, message
    with _OWNED_LOCK:
        OWNED_BUSY[session_id] = time.time()
    if not owned_write(session_id, turn):
        with _OWNED_LOCK:
            OWNED_BUSY.pop(session_id, None)
        return False, "It would not take the message, even started back up"
    return True, "Started it back up and sent it"


# sessionId -> a Send now that has gone down the pipe and whose turn has not
# ended yet: the control request's id, and what Claude Code said it did with it
# once it answers — `stopped`, `delivering` or `nothing_waiting`.
OWNED_SENDNOW: dict[str, dict] = {}


def owned_send_now(session_id: str, cwd: str, text: str, mode: str) -> tuple[bool, str]:
    """Put what is waiting into the running turn now — the terminal's Ctrl+Enter.

    The panel holds typed-ahead messages itself, so unlike a terminal it has
    nothing waiting at the CLI to point a Send now at. It hands them over first,
    in the order they were typed and this one last, and then asks with Claude
    Code's own `interrupt` request carrying `send_now`. That is not a Stop:
    Claude Code moves what the turn is waiting on to the background so the turn
    takes the messages in, or ends the turn and runs them next. Which one it did
    comes back in the answer, and the reader keeps the row busy through the
    turn that follows a stop — see owned_reader.

    With no turn running there is nothing to cut into, and this is an ordinary
    send.
    """
    with _OWNED_LOCK:
        held = OWNED_PROCS.get(session_id)
        busy = session_id in OWNED_BUSY and held is not None
        # Under way at the CLI, not only at the panel: a Send now that lands
        # before Claude Code has started the turn is answered `stopped` and the
        # message never runs (seen against 2.1.325, on a session still starting
        # up). Until the turn's init frame, the ordinary queue is the safe road.
        started = bool(held and held.get("turnStarted"))
    if busy and not started:
        return owned_say(session_id, cwd, text, mode) if text.strip() else (
            False, "It has not started on the last message yet — try again in a moment")
    if not busy:
        if text.strip():
            return owned_say(session_id, cwd, text, mode)
        return owned_resume(session_id)
    with _OWNED_LOCK:
        waiting = list(OWNED_QUEUE.pop(session_id, None) or [])
        OWNED_HELD.pop(session_id, None)
    if text.strip():
        waiting.append(text)
    if not waiting:
        return False, "There is nothing waiting to send"
    last = ""
    for i, message in enumerate(waiting):
        frame = user_turn(message)
        last = str(uuid.uuid4())
        frame["uuid"] = last
        if not owned_write(session_id, frame):
            # The pipe went. What did not go down it goes back where it was,
            # and the ordinary path takes it from there.
            with _OWNED_LOCK:
                OWNED_QUEUE[session_id] = waiting[i:] + (OWNED_QUEUE.get(session_id) or [])
            return False, "It would not take the message — the pipe has gone"
    request_id = f"sendnow-{uuid.uuid4()}"
    with _OWNED_LOCK:
        OWNED_SENDNOW[session_id] = {"requestId": request_id, "outcome": None, "at": time.time()}
    owned_write(session_id, {
        "type": "control_request", "request_id": request_id,
        "request": {"subtype": "interrupt", "send_now": True, "message_uuid": last}})
    return True, "Sending it now" if len(waiting) == 1 else f"Sending all {len(waiting)} now"


def owned_resume_held() -> None:
    """Pick up every session that was interactive when the panel last ran.

    A held session is a process of ours, so it goes when the panel goes. A pinned
    one comes back: the row was written down, so it is still on the list after a
    restart, and a row saying *Runs from here* with nothing behind it reads as
    the interactive session having vanished when it was the panel that did.

    An unpinned one does not come back, and its claim to be running here goes
    with it — the row was only ever held for as long as the panel ran, and an
    `owned` entry saying *here* for a session with no row is a session nobody can
    see being run.

    Its **mode** stays. That is the part worth keeping across a restart whatever
    becomes of the row: it is a choice you made about this conversation, not a
    fact about the process that was serving it, and the session comes back into
    the mode it was left in rather than into the default. The whole record used
    to be dropped, which was harmless while `here` meant *adopted* and little
    else — but a turn run from the panel now sets it too, so dropping the record
    was quietly throwing away the mode of every session anyone had typed at.

    Anything that cannot be picked up is left alone rather than reported: a
    folder that has moved, a transcript that was cleared, a session somebody has
    since opened in a terminal. The row is still there to type at, and typing
    starts it back up.
    """
    from watchtower.store import STORE

    # Boxes the last panel left behind hold nobody's pipe and cannot be used.
    reap_stale()
    pinned = load_pinned()
    owned = load_owned()
    stale = [key for key, entry in owned.items() if entry.get("here") and key not in pinned]
    if stale:
        for key in stale:
            owned[key] = {**owned[key], "mode": owned[key].get("mode") or OWNED_MODES[0], "here": False}
        save_owned(owned)
    for session_id, entry in owned.items():
        if not entry.get("here"):
            continue
        # Something else running it takes precedence — it holds the transcript,
        # and two processes on one conversation is the failure to avoid.
        if STORE.raw(session_id):
            continue
        cwd = str((pinned.get(session_id) or {}).get("cwd") or "")
        ok, said = owned_hold(session_id, cwd, entry.get("mode") or OWNED_MODES[0])
        # Flushed: this happens after the banner, on a stdout that is block
        # buffered the moment the panel is piped to a log or a service unit.
        print(f"note: {'running' if ok else 'could not run'} {session_id[:8]} here"
              + ("" if ok else f" — {said}"), flush=True)


def owned_release_all() -> None:
    """Let go of every held session, on the way out."""
    with _OWNED_LOCK:
        ids = list(OWNED_PROCS)
    for session_id in ids:
        owned_release(session_id)


