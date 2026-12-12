/**
 * Sharing a single album item through the system share sheet.
 *
 * Why this exists rather than leaving it to the browser's own long-press menu:
 * on iPad, Safari anchors the share popover to the pressed element, and a
 * slide's <img> fills the whole screen (object-fit: contain sizes the picture,
 * not the box). With no room left beside the anchor, the popover collapses to
 * its header — the filename — and none of the actions are reachable. A button
 * is a small anchor, so the popover always fits.
 *
 * The file itself is shared, not its URL: a URL on a LAN server is useless to
 * the people and apps it would be sent to, and only a file gets the image
 * actions (Save Image, AirDrop, Messages with the picture attached).
 */

import { state } from "./state.js";
import { fetchJson } from "./utils.js";

/**
 * Files are buffered whole before they can be shared — the Web Share API
 * takes File objects, not streams — so past this size the tab risks being
 * killed for memory on a tablet. Larger files are saved instead.
 */
export const MAX_SHARE_BYTES = 300 * 1024 * 1024;

/** Thrown when an item is too large to buffer for sharing. */
export class ShareTooLargeError extends Error {}

/** Thrown when the browser will not share this item's file type. */
export class ShareUnsupportedError extends Error {}

/**
 * Thrown when the file is ready but the browser refused to open the share
 * sheet because the tap that asked for it has expired. Browsers only allow
 * navigator.share() shortly after a user gesture, and fetching a large file
 * can outlast that window. The prepared file is kept, so the next tap shares
 * it at once.
 */
export class ShareNeedsTapError extends Error {}

/**
 * Can this browser share files at all? Probed with a real File, because
 * `navigator.share` exists on browsers (desktop Firefox behind a flag, older
 * Chrome) that can share a URL but not a file — which is no use here.
 */
export function canShareFiles() {
  if (typeof navigator === "undefined" || typeof navigator.share !== "function") {
    return false;
  }
  if (typeof navigator.canShare !== "function" || typeof File === "undefined") {
    return false;
  }
  try {
    return navigator.canShare({ files: [new File([""], "probe.jpg", { type: "image/jpeg" })] });
  } catch {
    return false;
  }
}

/**
 * Should the control panel offer Share in place of Download?
 *
 * Only where both hold: the browser can share files, and the primary pointer
 * is a finger. On a phone or tablet the share sheet already carries Save Image
 * and Save to Files, so it is a superset of Download. On a desktop it is not —
 * desktop Chrome can share files, but a mouse user clicking a download icon
 * wants a file in Downloads, not a share dialog. The panel has no room for
 * both buttons.
 */
export function shareReplacesDownload() {
  const coarse = typeof window.matchMedia === "function" && window.matchMedia("(pointer: coarse)").matches;
  return coarse && canShareFiles();
}

/**
 * Is this Safari itself on an iPhone or iPad — not another iOS browser?
 *
 * Every iOS browser runs on WebKit, so CSS cannot tell them apart, but only
 * Safari's long-press image menu has the collapsing Share popover. Chrome
 * draws its own menu (with Open Image in New Tab, which people use), so it
 * must keep it.
 *
 * Two signals, because neither is enough alone. Other browsers add a token to
 * the user agent (CriOS, FxiOS, EdgiOS…), but Chrome on iPad requests desktop
 * sites by default and its desktop user agent may drop the token; Chrome and
 * Firefox also inject a global into every page, which survives that. An iPad
 * in desktop mode reports itself as a Mac, so "a Mac with a touch screen" is
 * how an iPad is recognised there.
 */
export function isIosSafari() {
  const ua = navigator.userAgent || "";
  const ios = /iPhone|iPad|iPod/.test(ua) || (/Macintosh/.test(ua) && navigator.maxTouchPoints > 1);
  if (!ios) {
    return false;
  }
  if (/CriOS|FxiOS|EdgiOS|OPiOS|OPT\/|GSA\/|DuckDuckGo|YaBrowser|Mercury/.test(ua)) {
    return false;
  }
  return !("__gCrWeb" in window) && !("__firefox__" in window);
}

const EXTENSION_TYPES = {
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  jfif: "image/jpeg",
  png: "image/png",
  gif: "image/gif",
  webp: "image/webp",
  heic: "image/heic",
  heif: "image/heif",
  avif: "image/avif",
  tif: "image/tiff",
  tiff: "image/tiff",
  bmp: "image/bmp",
  mp4: "video/mp4",
  m4v: "video/x-m4v",
  mov: "video/quicktime",
  webm: "video/webm",
  avi: "video/x-msvideo",
  mkv: "video/x-matroska",
};

/**
 * The MIME type to give the shared File. The share sheet picks its actions
 * from this: a File typed anything but image/* or video/* is offered as a
 * generic document, with no Save Image. The server's type is trusted only when
 * it is one of those — Starlette sends text/plain for a suffix the host's
 * mimetypes table lacks (.jfif on a slim image, .heic on older Pythons) — and
 * the extension decides otherwise.
 */
function mimeTypeFor(filename, responseType) {
  const served = responseType?.split(";")[0].trim().toLowerCase() ?? "";
  if (served.startsWith("image/") || served.startsWith("video/")) {
    return served;
  }
  return typeFromExtension(filename);
}

function typeFromExtension(filename) {
  const extension = filename.split(".").pop()?.toLowerCase() ?? "";
  return EXTENSION_TYPES[extension] ?? "application/octet-stream";
}

// The last file prepared, kept only for the retry tap after
// ShareNeedsTapError and dropped on every other outcome — it may be a video
// of a few hundred MB. Keyed on album and index, and dropped whenever the
// album's contents change: a delete or reindex renumbers the indices, and the
// retry tap must never share the deleted file under its successor's slot.
let prepared = null;

if (typeof window !== "undefined") {
  window.addEventListener("albumChanged", () => {
    prepared = null;
  });
}

/** Forget any prepared file. Exposed for tests. */
export function clearPreparedShare() {
  prepared = null;
}

/**
 * Fetch the item at `globalIndex` as a File ready for navigator.share.
 * `cached` says whether it came from a previous tap's download.
 */
async function prepareFile(globalIndex) {
  const album = state.album;
  if (prepared && prepared.album === album && prepared.globalIndex === globalIndex) {
    return { file: prepared.file, cached: true };
  }
  prepared = null;

  const data = await fetchJson(`retrieve_image/${encodeURIComponent(album)}/${globalIndex}`);
  const isVideo = data.media_type === "video";
  const fallbackExtension = data.filepath?.split(".").pop() || (isVideo ? "mp4" : "jpg");
  const filename = data.filename || `image_${globalIndex}.${fallbackExtension}`;

  // Asked before anything is downloaded. Browsers share only some file types
  // — Chrome on Android refuses HEIC, MOV, MKV and AVI — and the caller saves
  // the file instead, since on those devices Share has taken Download's place.
  const probe = new File([""], filename, { type: typeFromExtension(filename) });
  if (!navigator.canShare({ files: [probe] })) {
    throw new ShareUnsupportedError(`This browser cannot share ${filename}`);
  }

  // The original file, as Download saves it: the image route converts TIFF
  // and HEIC for display, and a video's image_url is only its still frame.
  const url = isVideo && data.video_url ? data.video_url : `${data.image_url}?original=1`;

  const response = await fetch(url);
  if (!response.ok) {
    throw new Error(`Failed to fetch ${filename}`);
  }
  // Checked before the body is read, so an oversized file is never buffered.
  // A response without a length (only possible behind a chunking proxy) is
  // let through: refusing it would refuse every file there.
  const length = Number(response.headers?.get?.("content-length"));
  if (Number.isFinite(length) && length > MAX_SHARE_BYTES) {
    response.body?.cancel?.();
    throw new ShareTooLargeError(`${filename} is too large to share from the browser`);
  }
  const blob = await response.blob();
  const file = new File([blob], filename, { type: mimeTypeFor(filename, blob.type) });
  prepared = { album, globalIndex, file };
  return { file, cached: false };
}

/**
 * Open the share sheet for the album item at `globalIndex` — the item that
 * was on screen when Share was tapped, even if a running slideshow has moved
 * on while it downloaded.
 *
 * `onReady` is called once the file is in hand, just before the share sheet
 * is requested — the caller's cue to take down any progress indicator, since
 * this promise does not settle until the sheet is closed.
 *
 * Resolves `true` once shared, `false` if the user dismissed the sheet.
 * Rejects with ShareNeedsTapError when the tap expired during the download
 * (call again from a new tap), ShareTooLargeError or ShareUnsupportedError
 * when the item should be saved instead, or any other error from the fetch
 * or the share.
 */
export async function shareItem(globalIndex, { onReady } = {}) {
  const { file, cached: retry } = await prepareFile(globalIndex);
  onReady?.();
  try {
    if (!navigator.canShare({ files: [file] })) {
      throw new ShareUnsupportedError(`This browser cannot share ${file.name}`);
    }
    await navigator.share({ files: [file] });
  } catch (error) {
    // A refusal on a fresh download is the expired tap: keep the file for the
    // next one. A refusal on that retry, which had no download to wait for,
    // is something else (an iframe without web-share permission, say), and
    // asking for yet another tap would loop forever.
    const keep = error?.name === "NotAllowedError" && !retry;
    if (!keep) {
      prepared = null;
    }
    if (error?.name === "AbortError") {
      return false; // dismissed by the user; not an error
    }
    if (keep) {
      throw new ShareNeedsTapError("Ready to share: tap Share again");
    }
    throw error;
  }
  prepared = null;
  return true;
}
