// The control panel's Share button and the shared single-item share.
//
// Exists because Safari's own long-press "Share…" on a slide collapses to a
// filename-only popover on iPad: the full-screen <img> leaves the popover no
// room. The button shares the FILE (not a LAN URL), recovers when the browser
// refuses because the tap expired during the fetch, and only replaces
// Download where the share sheet is a superset of it.
import { afterEach, beforeEach, describe, expect, it, jest } from "@jest/globals";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const mockFetchJson = jest.fn();
const mockGetCurrentSlideIndex = jest.fn();
const mockShowToast = jest.fn();
const mockHideSpinner = jest.fn();
const mockShowSpinner = jest.fn();

jest.unstable_mockModule("../../photomap/frontend/static/javascript/utils.js", () => ({
  errorDetail: (e) => e?.message ?? String(e),
  fetchJson: mockFetchJson,
  hideSpinner: mockHideSpinner,
  setCheckmarkOnIcon: jest.fn(),
  showSpinner: mockShowSpinner,
  showToast: mockShowToast,
}));
const mockState = { album: "my album", swiper: null, single_swiper: null };
jest.unstable_mockModule("../../photomap/frontend/static/javascript/state.js", () => ({
  state: mockState,
  persistSettings: jest.fn(),
  persistSlidePosition: jest.fn(),
}));
jest.unstable_mockModule("../../photomap/frontend/static/javascript/index.js", () => ({
  deleteImage: jest.fn(),
  getIndexMetadata: jest.fn(),
}));
jest.unstable_mockModule("../../photomap/frontend/static/javascript/slide-state.js", () => ({
  getCurrentFilepath: jest.fn(),
  getCurrentSlideIndex: mockGetCurrentSlideIndex,
  slideState: { getCurrentSlide: () => ({ globalIndex: 0 }) },
}));

const share = await import("../../photomap/frontend/static/javascript/share.js");
const { initializeControlPanel } = await import("../../photomap/frontend/static/javascript/control-panel.js");

const PHOTO = {
  media_type: "image",
  filename: "beach.jpg",
  filepath: "/photos/beach.jpg",
  image_url: "images/my%20album/beach.jpg",
};
const VIDEO = {
  media_type: "video",
  filename: "holiday.mov",
  filepath: "/photos/holiday.mov",
  video_url: "videos/my%20album/holiday.mov",
  image_url: "video_frame/my%20album/7",
};

function okResponse(type = "image/jpeg", length = null) {
  return {
    ok: true,
    headers: { get: (h) => (h.toLowerCase() === "content-length" && length !== null ? String(length) : null) },
    body: { cancel: jest.fn() },
    blob: () => Promise.resolve(new Blob(["pixels"], { type })),
  };
}

function domError(name) {
  const e = new Error(name);
  e.name = name;
  return e;
}

function setPointer(coarse) {
  window.matchMedia = jest.fn((q) => ({ matches: q === "(pointer: coarse)" ? coarse : false }));
}

beforeEach(() => {
  jest.restoreAllMocks();
  jest.clearAllMocks();
  share.clearPreparedShare();
  mockState.album = "my album";
  global.fetch = jest.fn(() => Promise.resolve(okResponse()));
  navigator.share = jest.fn(() => Promise.resolve());
  navigator.canShare = jest.fn(() => true);
  setPointer(true);
});

describe("shareItem", () => {
  it("shares the original file with a type the share sheet recognises", async () => {
    mockFetchJson.mockResolvedValue(PHOTO);

    await expect(share.shareItem(3)).resolves.toBe(true);

    expect(global.fetch).toHaveBeenCalledWith("images/my%20album/beach.jpg?original=1");
    const [{ files }] = navigator.share.mock.calls[0];
    expect(files).toHaveLength(1);
    expect(files[0].name).toBe("beach.jpg");
    expect(files[0].type).toBe("image/jpeg");
  });

  it("shares a video's own file, not its still frame", async () => {
    mockFetchJson.mockResolvedValue(VIDEO);
    global.fetch = jest.fn(() => Promise.resolve(okResponse("video/quicktime")));

    await share.shareItem(7);

    expect(global.fetch).toHaveBeenCalledWith("videos/my%20album/holiday.mov");
    expect(navigator.share.mock.calls[0][0].files[0].type).toBe("video/quicktime");
  });

  it("types the file from its extension when the server sends none", async () => {
    // An untyped File is offered as a generic document: no Save Image.
    mockFetchJson.mockResolvedValue({ ...PHOTO, filename: "scan.TIFF" });
    global.fetch = jest.fn(() => Promise.resolve(okResponse("")));

    await share.shareItem(3);

    expect(navigator.share.mock.calls[0][0].files[0].type).toBe("image/tiff");
  });

  it("calls onReady before the sheet opens", async () => {
    mockFetchJson.mockResolvedValue(PHOTO);
    const order = [];
    navigator.share = jest.fn(() => {
      order.push("share");
      return Promise.resolve();
    });

    await share.shareItem(3, { onReady: () => order.push("ready") });

    expect(order).toEqual(["ready", "share"]);
  });

  it("treats a dismissed sheet as no error", async () => {
    mockFetchJson.mockResolvedValue(PHOTO);
    navigator.share = jest.fn(() => Promise.reject(domError("AbortError")));

    await expect(share.shareItem(3)).resolves.toBe(false);
  });

  it("keeps the file when the tap expired, so the next tap shares without refetching", async () => {
    mockFetchJson.mockResolvedValue(PHOTO);
    navigator.share = jest.fn().mockRejectedValueOnce(domError("NotAllowedError")).mockResolvedValueOnce();

    await expect(share.shareItem(3)).rejects.toBeInstanceOf(share.ShareNeedsTapError);
    await expect(share.shareItem(3)).resolves.toBe(true);

    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(navigator.share).toHaveBeenCalledTimes(2);
  });

  it("never shares a kept file under a different slide or album", async () => {
    mockFetchJson.mockResolvedValue(PHOTO);
    navigator.share = jest.fn().mockRejectedValueOnce(domError("NotAllowedError")).mockResolvedValue();
    await expect(share.shareItem(3)).rejects.toBeInstanceOf(share.ShareNeedsTapError);

    await share.shareItem(4);
    mockState.album = "other";
    await share.shareItem(4);

    expect(global.fetch).toHaveBeenCalledTimes(3);
  });

  it("drops a kept file when the album changes, so a delete cannot share the old file", async () => {
    // A delete renumbers the indices: the retry tap's slot now holds another item.
    mockFetchJson.mockResolvedValue(PHOTO);
    navigator.share = jest.fn().mockRejectedValueOnce(domError("NotAllowedError")).mockResolvedValue();
    await expect(share.shareItem(3)).rejects.toBeInstanceOf(share.ShareNeedsTapError);

    window.dispatchEvent(new CustomEvent("albumChanged", { detail: { changeType: "deletion" } }));
    await share.shareItem(3);

    expect(global.fetch).toHaveBeenCalledTimes(2);
  });

  it("stops asking for taps when a retry with no download is refused too", async () => {
    // Not an expired gesture (nothing was downloaded): asking again would loop.
    mockFetchJson.mockResolvedValue(PHOTO);
    navigator.share = jest.fn(() => Promise.reject(domError("NotAllowedError")));

    await expect(share.shareItem(3)).rejects.toBeInstanceOf(share.ShareNeedsTapError);
    const second = share.shareItem(3);
    await expect(second).rejects.not.toBeInstanceOf(share.ShareNeedsTapError);
    await expect(second).rejects.toHaveProperty("name", "NotAllowedError");

    await expect(share.shareItem(3)).rejects.toBeInstanceOf(share.ShareNeedsTapError);
    expect(global.fetch).toHaveBeenCalledTimes(2);
  });

  it("drops the file on any other share error", async () => {
    mockFetchJson.mockResolvedValue(PHOTO);
    navigator.share = jest.fn().mockRejectedValueOnce(domError("DataError")).mockResolvedValue();

    await expect(share.shareItem(3)).rejects.toHaveProperty("name", "DataError");
    await share.shareItem(3);

    expect(global.fetch).toHaveBeenCalledTimes(2);
  });

  it("refuses a type the browser will not share before downloading it", async () => {
    // Chrome on Android, for one, will not share .mov or .heic.
    mockFetchJson.mockResolvedValue(VIDEO);
    navigator.canShare = jest.fn(({ files }) => files[0].type !== "video/quicktime");

    await expect(share.shareItem(7)).rejects.toBeInstanceOf(share.ShareUnsupportedError);

    expect(global.fetch).not.toHaveBeenCalled();
  });

  it("ignores a server type that is not an image or video", async () => {
    // Starlette sends text/plain for a suffix the host's mimetypes lacks.
    mockFetchJson.mockResolvedValue({ ...PHOTO, filename: "old.jfif" });
    global.fetch = jest.fn(() => Promise.resolve(okResponse("text/plain")));

    await share.shareItem(3);

    expect(navigator.share.mock.calls[0][0].files[0].type).toBe("image/jpeg");
  });

  it("refuses an oversized video before reading its body", async () => {
    mockFetchJson.mockResolvedValue(VIDEO);
    const response = okResponse("video/quicktime", share.MAX_SHARE_BYTES + 1);
    response.blob = jest.fn();
    global.fetch = jest.fn(() => Promise.resolve(response));

    await expect(share.shareItem(7)).rejects.toBeInstanceOf(share.ShareTooLargeError);

    expect(response.blob).not.toHaveBeenCalled();
    expect(navigator.share).not.toHaveBeenCalled();
  });

  it("reports a failed fetch", async () => {
    mockFetchJson.mockResolvedValue(PHOTO);
    global.fetch = jest.fn(() => Promise.resolve({ ok: false }));

    await expect(share.shareItem(3)).rejects.toThrow("beach.jpg");
    expect(navigator.share).not.toHaveBeenCalled();
  });
});

describe("shareReplacesDownload", () => {
  it("is true on a touch device that can share files", () => {
    expect(share.shareReplacesDownload()).toBe(true);
  });

  it("is false with a mouse, even where files can be shared", () => {
    // Desktop Chrome can share files, but a download icon should download.
    setPointer(false);
    expect(share.shareReplacesDownload()).toBe(false);
  });

  it("is false where files cannot be shared", () => {
    navigator.canShare = jest.fn(() => false);
    expect(share.shareReplacesDownload()).toBe(false);
    delete navigator.canShare;
    expect(share.shareReplacesDownload()).toBe(false);
  });
});

describe("isIosSafari", () => {
  const SAFARI_IPHONE =
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1";
  const SAFARI_IPAD_DESKTOP =
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15";
  const CHROME_IPAD =
    "Mozilla/5.0 (iPad; CPU OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/131.0 Mobile/15E148 Safari/604.1";

  function setDevice(ua, maxTouchPoints) {
    Object.defineProperty(navigator, "userAgent", { value: ua, configurable: true });
    Object.defineProperty(navigator, "maxTouchPoints", { value: maxTouchPoints, configurable: true });
  }

  afterEach(() => {
    delete window.__gCrWeb;
    delete window.__firefox__;
  });

  it("recognises Safari on an iPhone, and on an iPad posing as a Mac", () => {
    setDevice(SAFARI_IPHONE, 5);
    expect(share.isIosSafari()).toBe(true);
    setDevice(SAFARI_IPAD_DESKTOP, 5);
    expect(share.isIosSafari()).toBe(true);
  });

  it("is false on a real Mac", () => {
    setDevice(SAFARI_IPAD_DESKTOP, 0);
    expect(share.isIosSafari()).toBe(false);
  });

  it("is false for Chrome on iOS, by its user agent token", () => {
    setDevice(CHROME_IPAD, 5);
    expect(share.isIosSafari()).toBe(false);
  });

  it("is false for Chrome or Firefox in desktop mode, by their injected globals", () => {
    // Desktop mode can strip the CriOS token; the global survives.
    setDevice(SAFARI_IPAD_DESKTOP, 5);
    window.__gCrWeb = {};
    expect(share.isIosSafari()).toBe(false);
    delete window.__gCrWeb;
    window.__firefox__ = {};
    expect(share.isIosSafari()).toBe(false);
  });
});

describe("control panel Share button", () => {
  const templatePath = fileURLToPath(
    new URL("../../photomap/frontend/templates/modules/control-panel.html", import.meta.url)
  );

  function renderPanel() {
    // The Jinja conditional around Delete is irrelevant here; strip the tags.
    document.body.innerHTML = readFileSync(templatePath, "utf8").replace(/{%[^%]*%}/g, "");
    initializeControlPanel();
    return {
      share: document.getElementById("shareCurrentFileContainer"),
      download: document.getElementById("downloadCurrentFileBtn").closest(".control-icon-container"),
    };
  }

  it("takes Download's place on a touch device that can share files", () => {
    const { share: shareBox, download } = renderPanel();
    expect(shareBox.style.display).toBe("");
    expect(download.style.display).toBe("none");
  });

  it("turns off Safari's long-press menu only on iOS Safari", () => {
    Object.defineProperty(navigator, "userAgent", {
      value: "Mozilla/5.0 (iPad; CPU OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Safari/604.1",
      configurable: true,
    });
    renderPanel();
    expect(document.documentElement.classList.contains("ios-safari")).toBe(true);

    window.__gCrWeb = {};
    renderPanel();
    expect(document.documentElement.classList.contains("ios-safari")).toBe(false);
    delete window.__gCrWeb;
  });

  it("stays hidden, leaving Download, elsewhere", () => {
    setPointer(false);
    const { share: shareBox, download } = renderPanel();
    expect(shareBox.style.display).toBe("none");
    expect(download.style.display).toBe("");
  });

  it("asks for another tap when the browser refuses an expired one", async () => {
    renderPanel();
    mockGetCurrentSlideIndex.mockReturnValue([3]);
    mockFetchJson.mockResolvedValue(PHOTO);
    navigator.share = jest.fn(() => Promise.reject(domError("NotAllowedError")));

    document.getElementById("shareCurrentFileBtn").click();
    await new Promise((r) => setTimeout(r, 0));

    expect(mockShowToast).toHaveBeenCalledWith(expect.stringContaining("Tap Share again"), expect.anything());
    expect(mockHideSpinner).toHaveBeenCalled();
  });

  it("saves the file instead when the browser will not share its type", async () => {
    renderPanel();
    mockGetCurrentSlideIndex.mockReturnValue([7]);
    mockFetchJson.mockResolvedValue(VIDEO);
    navigator.canShare = jest.fn(({ files }) => files[0].type !== "video/quicktime");
    const clicks = [];
    const realCreate = document.createElement.bind(document);
    jest.spyOn(document, "createElement").mockImplementation((tag) => {
      const el = realCreate(tag);
      if (tag === "a") {
        el.click = () => clicks.push(el.getAttribute("href"));
      }
      return el;
    });

    document.getElementById("shareCurrentFileBtn").click();
    await new Promise((r) => setTimeout(r, 0));

    expect(navigator.share).not.toHaveBeenCalled();
    expect(clicks).toEqual(["videos/my%20album/holiday.mov"]);
    expect(mockShowToast).toHaveBeenCalledWith(expect.stringContaining("being saved instead"), expect.anything());
  });

  it("hides the spinner exactly as often as it shows it", async () => {
    // Reference-counted: an extra hide would take down someone else's spinner.
    renderPanel();
    mockGetCurrentSlideIndex.mockReturnValue([3]);
    mockFetchJson.mockResolvedValue(PHOTO);

    document.getElementById("shareCurrentFileBtn").click();
    await new Promise((r) => setTimeout(r, 0));

    expect(navigator.share).toHaveBeenCalled();
    expect(mockShowSpinner).toHaveBeenCalledTimes(1);
    expect(mockHideSpinner).toHaveBeenCalledTimes(1);
  });

  it("ignores a second tap while the first is still fetching", async () => {
    renderPanel();
    mockGetCurrentSlideIndex.mockReturnValue([3]);
    mockFetchJson.mockResolvedValue(PHOTO);

    const btn = document.getElementById("shareCurrentFileBtn");
    btn.click();
    btn.click();
    await new Promise((r) => setTimeout(r, 0));

    expect(mockFetchJson).toHaveBeenCalledTimes(1);
  });
});
