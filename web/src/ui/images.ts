/* What the box sends by path: pictures pasted, and files dropped without one.

   A message is text on every transport the panel has, so a picture travels as
   a path: it is written into the session's own folder and the message names it.
   What is here is the browser half — reading the clipboard, holding what is
   attached to the session it was attached for, and putting the paths into the
   text on the way out. */

import { growField, sentAs, setSayDraft, slashOf, syncCmdBar, terminalOnly } from "../main.js";
import { refreshDetail, reloadState } from "../refresh.js";
import { app } from "../state.js";
import { detailPane } from "./dom.js";
import { showSnackbar } from "./snackbar.js";
import { ownedFor } from "../views/owned.js";

/* ==========================================================================
   Pictures, pasted into the box.

   A message is text on every transport the panel has: the messaging socket takes
   a string and so does a held pipe, and neither has anywhere to put a PNG. So a
   picture does not travel in the message — it travels as a file, and the message
   says where the file is. Ctrl-V a screenshot here and it is written into the
   session's own folder, under .claude, and its path goes out on the end of what
   you typed; the session opens it with the tool it opens any file with.

   Which is worth being plain about, because it is not the same trick as the
   terminal's: pasting into Claude Code's own prompt carries the image itself.
   Here the picture is on disk, the session reads it from there, and it stays
   readable for as long as the conversation that mentions it is worth re-reading
   — a fortnight, after which the next paste sweeps it up.

   The upload does not wait for Send. It starts on the paste, so the round trip
   happens while you are still writing the sentence about it, and what is drawn
   above the box is the file as it stands: how much of it has gone up, saved, or
   why not.
   ========================================================================== */

/* What a browser puts on the clipboard for a screenshot. The server keeps its
   own copy of this list and is the one that decides; this is only so the box can
   ignore a paste it knows is not a picture without a round trip. */
const PASTE_TYPES = new Set(["image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"]);
/* Matches PASTE_MAX_BYTES on the server. Checked here too, so an oversize paste
   is refused before it is read into a string a third larger than it. */
const PASTE_MAX_BYTES = 12 * 1024 * 1024;
/* Matches DROP_MAX_BYTES on the server. A file is sent as its own bytes and
   written to disk as it arrives, never held whole in memory at either end, so
   it can be a screen recording as easily as a PDF. */
const DROP_MAX_BYTES = 2 * 1024 * 1024 * 1024;

/* Per session, like the draft it is going to be sent with, and for the same
   reason: switching away puts the pictures aside with the sentence they belong
   to and coming back brings both out again. */
const sayImages = new Map();
let pasteSeq = 0;

export const imagesFor = (sessionId) => sayImages.get(sessionId) || [];

/* Part of the pane's signature, so the strip repaints when a paste lands or a
   save comes back. Without it the poll's own render would see nothing changed
   and the picture you just pasted would not appear until something else moved. */
export const imagesStamp = (sessionId) => imagesFor(sessionId)
  .map((shot) => `${shot.id}${shot.path ? "+" : shot.failed ? "!" : "…"}`).join(",");

/* One row of the strip, before anything has been saved. `kind` is what it will
   read as in the message and what the strip draws for it: a picture has a
   thumbnail and a name it does not have yet, a file has its name from the start
   and no picture to show. */
const attachment = (kind, file, url, via = "drop") => ({
  id: `shot${++pasteSeq}`, kind, url, type: file.type, bytes: file.size,
  path: "", name: kind === "file" ? file.name : "", failed: false, why: "", via,
  // How far the upload has got, as a fraction of the request body, and whether
  // all of it has left: past that point the wait is for the panel to write it.
  sent: 0, arrived: false, cancel: null,
});

/* How far a row has got, in the words the strip says it in.

   A screenshot is saved before anyone could read a figure, but a 30 MB file
   over a phone's uplink is a minute of nothing happening — and a row that only
   ever says "saving" cannot be told from one that has hung. So the row counts:
   a percentage while the bytes are leaving, then "Saving…" for the moment the
   panel takes to write them. Empty once it has a path or a reason it failed. */
export function progressOf(shot) {
  if (shot.path || shot.failed) return { busy: false, percent: 0, label: "" };
  if (shot.arrived) return { busy: true, percent: 100, label: "Saving…" };
  const percent = Math.max(0, Math.min(99, Math.floor((shot.sent || 0) * 100)));
  const size = sizeOf(shot.bytes);
  return { busy: true, percent,
           label: `Uploading ${percent}%${size ? ` of ${size}` : ""}` };
}

const sizeOf = (bytes) => !bytes ? ""
  : bytes >= 1024 * 1024 * 1024 ? `${(bytes / (1024 * 1024 * 1024)).toFixed(1)} GB`
  : bytes >= 1024 * 1024 ? `${(bytes / (1024 * 1024)).toFixed(bytes >= 10 * 1024 * 1024 ? 0 : 1)} MB`
  : `${Math.max(1, Math.round(bytes / 1024))} kB`;

/* The row as it is on screen, moved on without redrawing the pane: progress
   arrives many times a second, and a redraw of the conversation for each one
   would be a lot of work to move a bar. The markup the pane draws says the same
   thing, so whichever of the two ran last, the row is right. */
function paintProgress(shot) {
  const row = detailPane.querySelector<HTMLElement>(`[data-shot="${shot.id}"]`);
  if (!row) return;
  const { percent, label } = progressOf(shot);
  const state = row.querySelector<HTMLElement>(".attached__state");
  if (state) state.textContent = label;
  const bar = row.querySelector<HTMLElement>(".attached__bar");
  if (bar) bar.style.width = `${percent}%`;
}

/* An upload that has stopped moving is told from a slow one by exactly that:
   no byte acknowledged in this long. A ceiling on the whole upload would be
   wrong for a slow link, where a file that is still arriving is fine. */
const STALL_MS = 30000;
/* Once every byte has left, the panel has only to decode and write it. */
const ANSWER_MS = 60000;

/* One upload, with its progress written onto the row as it goes.

   XMLHttpRequest rather than fetch, which has no way to say how much of a body
   has been sent. Resolves with what the row should say went wrong — "" for
   nothing — and never rejects; a row that was removed while it was going up
   resolves with nothing too, because there is nobody left to tell. */
function upload(url, body, type, shot) {
  return new Promise<string>((resolve) => {
    const xhr = new XMLHttpRequest();
    let watchdog = 0;
    let removed = false;
    const finish = (why) => { clearTimeout(watchdog); shot.cancel = null; resolve(removed ? "" : why); };
    const watch = (ms, why) => {
      clearTimeout(watchdog);
      watchdog = window.setTimeout(() => { xhr.onabort = null; xhr.abort(); finish(why); }, ms);
    };
    const stalled = "The upload stopped moving — check the connection and try again";
    shot.cancel = () => { removed = true; xhr.abort(); };
    xhr.upload.onprogress = (event) => {
      if (event.lengthComputable && event.total) shot.sent = event.loaded / event.total;
      watch(STALL_MS, stalled);
      paintProgress(shot);
    };
    xhr.upload.onload = () => {
      shot.sent = 1;
      shot.arrived = true;
      watch(ANSWER_MS, "The file went up, but the panel never said it was saved");
      paintProgress(shot);
    };
    xhr.onload = () => {
      let data: { ok?: boolean; path?: string; message?: string } = {};
      try { data = JSON.parse(xhr.responseText) || {}; } catch { /* not ours to read */ }
      if (xhr.status >= 200 && xhr.status < 300 && data.ok && data.path) {
        shot.path = data.path;
        // The name the panel gave it, which is not always the name it came
        // under: a second drop of the same name is a second file.
        shot.name = data.path.split("/").pop();
        finish("");
      } else {
        finish(data.message || (xhr.status === 413 ? "That is larger than the panel takes"
          : `The panel could not save it (it answered ${xhr.status})`));
      }
    };
    xhr.onerror = () => finish("Could not reach the panel — the upload did not get through");
    xhr.onabort = () => finish("");
    xhr.open("POST", url);
    xhr.setRequestHeader("Content-Type", type);
    watch(STALL_MS, stalled);
    xhr.send(body);
  });
}

/* From a row drawn to a row saved or failed — the half a paste and a drop have
   in common. A failure is said twice, on the row and in a snackbar: the row is
   where it stays, and the snackbar is what is seen by somebody looking at the
   sentence they are writing rather than at the strip above it. */
async function save(sessionId, shot, url, file, fields) {
  let why = "";
  try {
    if (shot.kind === "file") {
      // A file goes as itself: the browser reads it off the disk as it sends,
      // so nothing the size of the file is ever built in memory here. What the
      // panel needs to know before the first byte rides on the address.
      const query = new URLSearchParams({ sessionId, ...fields });
      why = await upload(`${url}?${query}`, file, "application/octet-stream", shot);
    } else {
      const data = await readAsBase64(file);
      // Removed while it was being read: nothing to send, and nobody to tell.
      if (!imagesFor(sessionId).includes(shot)) return;
      why = await upload(url, JSON.stringify({ sessionId, ...fields, data }), "application/json", shot);
    }
  } catch (error) {
    why = "The browser could not read that file";
  }
  if (!imagesFor(sessionId).includes(shot)) return;
  if (why) {
    shot.failed = true;
    shot.why = why;
    showSnackbar(`${shot.name || (shot.kind === "file" ? "The file" : "The picture")} was not attached — ${why}`, 7000);
  }
  // The pane may be showing another session by now, and this session's strip
  // will be right whenever it comes back — the row was mutated in place.
  refreshDetail();
}

function setSayImages(sessionId, list) {
  if (list.length) sayImages.set(sessionId, list);
  else sayImages.delete(sessionId);
}

export function dropImage(sessionId, id) {
  const gone = imagesFor(sessionId).find((shot) => shot.id === id);
  if (gone) URL.revokeObjectURL(gone.url);
  setSayImages(sessionId, imagesFor(sessionId).filter((shot) => shot.id !== id));
  // One still going up is stopped rather than left to finish into nothing.
  gone?.cancel?.();
  refreshDetail();
}

/* The thumbnails are the browser's own copy of what you pasted, not the file on
   disk read back: the picture is already here, and asking the server to serve it
   again would be a second road into somebody's checkout for no gain. */
function clearImages(sessionId) {
  for (const shot of imagesFor(sessionId)) URL.revokeObjectURL(shot.url);
  setSayImages(sessionId, []);
}

const readAsBase64 = (file) => new Promise((resolve, reject) => {
  const reader = new FileReader();
  reader.onerror = () => reject(new Error("unreadable"));
  // A data URL is base64 already, which is the form the JSON body wants — so the
  // comma is the whole of the conversion.
  reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
  reader.readAsDataURL(file);
});

/* One pasted picture, from the clipboard to a path. The row is drawn before the
   upload starts, because a screenshot that vanished for a second on its way to
   the server is indistinguishable from a paste that did not take. */
export async function attachPicture(session, file) {
  const sessionId = session.sessionId;
  if (!PASTE_TYPES.has(file.type)) {
    showSnackbar("That is not a kind of picture the panel can save");
    return;
  }
  if (file.size > PASTE_MAX_BYTES) {
    showSnackbar(`That picture is larger than ${Math.round(PASTE_MAX_BYTES / (1024 * 1024))} MB`);
    return;
  }
  const shot = attachment("image", file, URL.createObjectURL(file));
  setSayImages(sessionId, [...imagesFor(sessionId), shot]);
  refreshDetail();
  await save(sessionId, shot, "/api/paste-image", file, { mime: file.type });
}

/* Files from the platform's own chooser, and pictures from its camera.

   The chooser takes any kind of file — a PDF, a log, a spreadsheet off a phone —
   and each one goes the way its kind decides: a picture the paste route, with a
   thumbnail, and anything else the drop route, as a named copy. The camera is
   pictures only, being a camera.

   The inputs live on <body>, not in the composer: the pane is redrawn on every
   poll, and a phone's camera stays open for as long as it takes to frame the
   shot — an input drawn into the pane would be thrown away under it and its
   change event would go nowhere. One input each, made once, told on the click
   which session the picture is for. */
const pictureInputs = {};

function pictureInput(camera) {
  const key = camera ? "camera" : "files";
  if (pictureInputs[key]) return pictureInputs[key];
  const input = document.createElement("input");
  input.type = "file";
  if (camera) {
    input.accept = "image/*";
    input.setAttribute("capture", "environment");
  } else {
    input.multiple = true;
  }
  // Off screen rather than display:none, which some mobile browsers will not
  // open a chooser for.
  input.style.cssText = "position:fixed;left:-1000px;top:0;width:1px;height:1px;opacity:0";
  input.tabIndex = -1;
  input.setAttribute("aria-hidden", "true");
  input.addEventListener("change", async () => {
    const files = [...(input.files || [])];
    const sessionId = input.dataset.session;
    // Cleared, so choosing the same file twice in a row is still a change.
    input.value = "";
    if (!sessionId) return;
    for (const file of files) attachAny({ sessionId }, file);
  });
  document.body.appendChild(input);
  return (pictureInputs[key] = input);
}

export function choosePictures(session, camera) {
  const input = pictureInput(camera);
  input.dataset.session = session.sessionId;
  input.click();
}

/* One file from the chooser or the clipboard, sent the way its kind decides.

   A picture the paste route takes goes there as it is. A phone's HEIC, or a
   photo too big for that route, is redrawn as a JPEG first. Everything else —
   SVG included, which redrawing would flatten — is saved as a copy under its
   own name, the way a dropped file is. */
const NEEDS_FITTING = /^image\/(heic|heif)$/i;

export async function attachAny(session, file) {
  const photo = NEEDS_FITTING.test(file.type) || /\.(heic|heif)$/i.test(file.name || "")
    || (isPicture(file) && file.size > PASTE_MAX_BYTES);
  const ready = photo ? await fitPicture(file) : file;
  if (isPicture(ready) && ready.size <= PASTE_MAX_BYTES) attachPicture(session, ready);
  else attachFile(session, ready, "attach");
}

/* A phone's photo is not a screenshot: it can be HEIC, and a 48-megapixel
   sensor makes files past the size the server takes. Either is redrawn as a
   JPEG no longer than PICK_MAX_EDGE on its long side — as much as the session
   can make use of anyway. A picture that is already fine is left untouched,
   and one the browser cannot decode goes on as it is, to be refused by name. */
const PICK_MAX_EDGE = 2560;

async function fitPicture(file) {
  if (PASTE_TYPES.has(file.type) && file.size <= PASTE_MAX_BYTES) return file;
  try {
    const bitmap = await createImageBitmap(file, { imageOrientation: "from-image" });
    const scale = Math.min(1, PICK_MAX_EDGE / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));
    canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close?.();
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.88));
    if (!blob) return file;
    return new File([blob], (file.name || "photo").replace(/\.[^.]*$/, "") + ".jpg",
                    { type: "image/jpeg" });
  } catch {
    return file;
  }
}

/* One dropped file, from the drag to a path — for a drop that carried no path of
   its own. Dragged out of Chrome's downloads, out of a mail client, out of
   anything holding bytes rather than a file: there is nothing to name, so the
   panel writes a copy into the session's folder and names that.

   The same shape as a paste and deliberately so — the row appears before the
   upload starts, the strip says where it got to, and Send waits for it. What
   differs is only that the name is known from the beginning, because this one
   came with one. */
export async function attachFile(session, file, via = "drop") {
  const sessionId = session.sessionId;
  if (file.size > DROP_MAX_BYTES) {
    showSnackbar(`That file is larger than ${sizeOf(DROP_MAX_BYTES).replace(".0", "")}`);
    return;
  }
  const shot = attachment("file", file, "", via);
  setSayImages(sessionId, [...imagesFor(sessionId), shot]);
  refreshDetail();
  await save(sessionId, shot, "/api/drop-file", file, { name: file.name });
}

/* The clipboard, filtered down to what is worth uploading. A copied region of a
   web page arrives as HTML *and* a bitmap; a copied file arrives as a file. Both
   are pictures here. Text is left alone entirely — the browser's own paste is
   what should happen to it, so this returns nothing and does not intervene. */
/* Whether a file is one the paste route can save. Asked of a dropped file by
   kind rather than by identity: `getAsFile()` hands back a fresh object every
   call, so a picture off a drag is never the same object twice and comparing
   them would send every dropped screenshot down the wrong route. */
export const isPicture = (file) => PASTE_TYPES.has(file?.type);

export function picturesOn(clipboard) {
  return filesOn(clipboard).filter(isPicture);
}

/* Every file on the clipboard, pictures or not — a file copied in a file
   manager arrives as one, and is as worth sending as a screenshot is. */
export function filesOn(clipboard) {
  const items = [...(clipboard?.items || [])];
  return items
    .filter((item) => item.kind === "file")
    .map((item) => item.getAsFile())
    .filter(Boolean);
}

/* What the paths look like on the end of the message.

   A line each, named rather than bare, because the session is being told that
   these came from you just now and are not files it went looking for. And after
   the sentence, not before: what you asked for reads first. */
function withImages(body, shots) {
  if (!shots.length) return body;
  // Named for how it got here, because that is the difference the session might
  // care about: a pasted picture exists nowhere else, where a saved copy of a
  // dropped file came from somewhere you had a moment ago.
  const lines = shots.map((shot) => shot.kind !== "file" ? `[Pasted image: ${shot.path}]`
    : shot.via === "attach" ? `[Attached file: ${shot.path}]` : `[Dropped file: ${shot.path}]`).join("\n");
  return body ? `${body}\n\n${lines}` : lines;
}

/* `now` is Ctrl+Enter, as at the terminal: into the turn that is running rather
   than after it. On an idle session it is an ordinary send. */
export async function sendMessage(session, button, own = false, now = false) {
  const field = detailPane.querySelector<HTMLTextAreaElement>("#sayField");
  if (!field || !button) return;
  const text = field.value.trim();
  const shots = imagesFor(session.sessionId);
  // A picture on its own is a message: "what do you make of this" is often the
  // whole of it, and there is nothing to type.
  if (!text && !shots.length) return;
  // A path that has not been written yet would go out pointing at nothing, so
  // the send waits for the upload rather than racing it. It takes a moment.
  const going = shots.find((shot) => !shot.path && !shot.failed);
  if (going) {
    // Said with how far it has got, so "a moment" is a figure and a wait that
    // is going nowhere reads as one.
    const what = going.name || (going.kind === "file" ? "The file" : "The picture");
    const { label } = progressOf(going);
    showSnackbar(`${what} is still going up (${label.replace(/…$/, "").replace(/^./, (c) => c.toLowerCase())}) — send once it is saved`);
    return;
  }
  const saved = shots.filter((shot) => shot.path);
  // Nothing typed and nothing that saved: the failed rows say why already.
  if (!text && !saved.length) return;
  const asked = slashOf(text);
  // A terminal-only command would go out as a sentence nobody acts on, so it is
  // stopped here rather than sent into the dark.
  if (asked && terminalOnly(asked.name, session)) {
    showSnackbar(`/${asked.name} only works at this session's own prompt`);
    return;
  }
  // What actually goes over the wire: a request for a skill by name, if that is
  // what was typed, since an injected turn is never expanded the way the
  // terminal expands one. The box keeps what you wrote, and so does the draft.
  const sent = withImages(sentAs(text, session), saved);
  // Clear optimistically so typing the next one is not blocked on the round trip,
  // and put it back if the send fails — a lost message is worse than a stale box.
  field.value = "";
  setSayDraft(session.sessionId, "");
  // The strip goes with the box. The files stay on disk — the message that names
  // them is on its way — and the thumbnails are let go of here.
  clearImages(session.sessionId);
  growField(field);
  syncCmdBar(session);
  const restore = () => {
    setSayDraft(session.sessionId, text);
    // The pane may have moved to another session while the send was in flight —
    // the text goes back into the map either way, but only into a box that is
    // still this session's.
    if (detailPane.dataset.sessionId !== session.sessionId) return;
    const live = detailPane.querySelector<HTMLTextAreaElement>("#sayField");
    if (live && !live.value) { live.value = text; growField(live); }
  };
  if (app.inFlight) { restore(); return; }
  // Two destinations, and the difference is who runs the turn: a session of ours
  // takes it here, a session in a terminal is sent to. There used to be a third —
  // start it in a terminal and let the message follow once it was listening — and
  // it was a choice nobody wanted to make. Send does not need a qualifier: if the
  // session is not up, running it is part of sending, not a separate decision.
  const url = own ? "/api/owned/say" : "/api/say";
  app.inFlight = url;
  button.disabled = true;
  try {
    const response = await fetch(url, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sessionId: session.sessionId, text: sent,
                             ...(now ? { now: true } : {}),
                             ...(own ? { mode: ownedFor(session).mode || "default" } : {}) }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.ok) restore();
    showSnackbar(data.message || (response.ok ? "Sent" : "That did not send"));
  } catch (error) {
    restore();
    showSnackbar("Could not reach the server");
  } finally {
    app.inFlight = null;
    button.disabled = false;
    reloadState();
  }
}
