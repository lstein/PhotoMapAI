// Single-view slides carry the favourites star on the picture itself, in its
// top-left corner (it used to sit in the album badge, now in the top sheet).
import { beforeEach, describe, expect, it, jest } from "@jest/globals";

const mockFetchJson = jest.fn();

jest.unstable_mockModule("../../photomap/frontend/static/javascript/utils.js", () => ({
  errorDetail: jest.fn(),
  fetchJson: mockFetchJson,
  hideSpinner: jest.fn(),
  setCheckmarkOnIcon: jest.fn(),
  showSpinner: jest.fn(),
}));
jest.unstable_mockModule("../../photomap/frontend/static/javascript/control-panel.js", () => ({
  showDeleteConfirmModal: jest.fn(),
}));
jest.unstable_mockModule("../../photomap/frontend/static/javascript/filetree.js", () => ({
  createSimpleDirectoryPicker: jest.fn(),
}));
jest.unstable_mockModule("../../photomap/frontend/static/javascript/index.js", () => ({
  deleteImages: jest.fn(),
}));
jest.unstable_mockModule("../../photomap/frontend/static/javascript/modal-utils.js", () => ({
  showConfirmModal: jest.fn(),
}));
jest.unstable_mockModule("../../photomap/frontend/static/javascript/search.js", () => ({
  setSearchResults: jest.fn(),
}));
jest.unstable_mockModule("../../photomap/frontend/static/javascript/slide-state.js", () => ({
  slideState: { getCurrentSlide: () => ({ globalIndex: 0 }) },
}));
jest.unstable_mockModule("../../photomap/frontend/static/javascript/state.js", () => ({
  state: { album: "album", swiper: null, single_swiper: null },
  persistSettings: jest.fn(),
  persistSlidePosition: jest.fn(),
}));

const { bookmarkManager } = await import("../../photomap/frontend/static/javascript/bookmarks.js");

/** A single-view slide as swiper.js builds it, with a loaded picture. */
function makeSlide(globalIndex, { width = 400, height = 300, loaded = true } = {}) {
  document.body.innerHTML = `
    <div id="singleSwiperContainer"><div class="swiper-wrapper">
      <div class="swiper-slide" data-global-index="${globalIndex}"><img /></div>
    </div></div>`;
  const slide = document.querySelector(".swiper-slide");
  const img = slide.querySelector("img");
  Object.defineProperty(img, "naturalWidth", { configurable: true, get: () => (loaded ? width : 0) });
  Object.defineProperty(img, "naturalHeight", { configurable: true, get: () => (loaded ? height : 0) });
  Object.defineProperty(img, "complete", { configurable: true, get: () => loaded });
  return { slide, img };
}

const starOf = (slide) => slide.querySelector(":scope > .slide-star");

beforeEach(() => {
  bookmarkManager.bookmarks = new Set();
});

describe("the favourites star on a single-view slide", () => {
  it("adds one star, outside the zoom container, reflecting the bookmark", () => {
    bookmarkManager.bookmarks = new Set([7]);
    const { slide } = makeSlide(7);
    bookmarkManager.addSlideStar(slide);
    bookmarkManager.addSlideStar(slide);

    expect(slide.querySelectorAll(".slide-star")).toHaveLength(1);
    expect(starOf(slide).classList.contains("bookmarked")).toBe(true);
    expect(starOf(slide).getAttribute("aria-pressed")).toBe("true");
  });

  it("gets the picture's aspect ratio so CSS can find its corner", () => {
    const { slide } = makeSlide(1, { width: 400, height: 200 });
    bookmarkManager.addSlideStar(slide);

    expect(slide.style.getPropertyValue("--media-aspect")).toBe("2");
    expect(starOf(slide).classList.contains("placed")).toBe(true);
  });

  it("stays unplaced until the picture loads", () => {
    let loaded = false;
    const { slide, img } = makeSlide(1, { width: 300, height: 600, loaded: false });
    Object.defineProperty(img, "naturalWidth", { configurable: true, get: () => (loaded ? 300 : 0) });
    Object.defineProperty(img, "naturalHeight", { configurable: true, get: () => (loaded ? 600 : 0) });
    bookmarkManager.addSlideStar(slide);
    expect(starOf(slide).classList.contains("placed")).toBe(false);

    loaded = true;
    img.dispatchEvent(new Event("load"));
    expect(slide.style.getPropertyValue("--media-aspect")).toBe("0.5");
    expect(starOf(slide).classList.contains("placed")).toBe(true);
  });

  it("toggles the bookmark of the index the slide carries when clicked", () => {
    const { slide } = makeSlide(3);
    bookmarkManager.addSlideStar(slide);
    // The slide is renumbered after the star was made: the click follows it.
    slide.dataset.globalIndex = "4";

    starOf(slide).click();
    expect(bookmarkManager.isBookmarked(4)).toBe(true);
    expect(bookmarkManager.isBookmarked(3)).toBe(false);
    expect(starOf(slide).classList.contains("bookmarked")).toBe(true);

    starOf(slide).click();
    expect(bookmarkManager.isBookmarked(4)).toBe(false);
    expect(starOf(slide).classList.contains("bookmarked")).toBe(false);
  });

  it("does not let a double-click reach the slide (which would open the grid)", () => {
    const { slide } = makeSlide(3);
    bookmarkManager.addSlideStar(slide);
    const onSlide = jest.fn();
    slide.addEventListener("dblclick", onSlide);
    slide.addEventListener("touchend", onSlide);

    starOf(slide).dispatchEvent(new MouseEvent("dblclick", { bubbles: true }));
    starOf(slide).dispatchEvent(new Event("touchend", { bubbles: true }));
    expect(onSlide).not.toHaveBeenCalled();
  });

  it("follows a bookmark toggled elsewhere (keyboard shortcut, menus)", () => {
    const { slide } = makeSlide(0);
    bookmarkManager.addSlideStar(slide);

    bookmarkManager.toggleCurrentBookmark(); // slideState mock: current slide is 0
    expect(starOf(slide).classList.contains("bookmarked")).toBe(true);

    bookmarkManager.clearBookmarks();
    expect(starOf(slide).classList.contains("bookmarked")).toBe(false);
  });
});
