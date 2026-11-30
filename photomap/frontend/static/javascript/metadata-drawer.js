// overlay.js
// This file manages the overlay functionality, including showing and hiding overlays during slide transitions.
import { bookmarkManager } from "./bookmarks.js";
import { scoreDisplay } from "./score-display.js";
import { slideState } from "./slide-state.js";
import { state, setShowMetadataFields } from "./state.js";
import { setSearchResults } from "./search.js";
import { isColorLight, makeDraggable } from "./utils.js";
import {
  getClusterColorFromPoints,
  getClusterInfoForImage,
  getClusterLabelInfo,
  getImageLabelInfo,
  SHOW_CLUSTER_LABELS_IN_BADGES,
} from "./cluster-utils.js";
import { applyRefTarget } from "./invoke-ref-target.js";
import {
  closeSheetDetails,
  isMobileSheetsMode,
  isTopSheetMode,
  setSheetState,
  SHEET_DETAILS,
  sheetState,
  sheetVisibleHeight,
} from "./mobile-sheets.js";
import { enhanceReferenceImageThumbnails, registerReferenceThumbnailClickHandler } from "./reference-thumbnails.js";

export { enhanceReferenceImageThumbnails };

// Set up the bookmark toggle callback for the star icon
scoreDisplay.setToggleBookmarkCallback((globalIndex) => {
  bookmarkManager.toggleBookmark(globalIndex);
  // Update the star display after toggling
  const isBookmarked = bookmarkManager.isBookmarked(globalIndex);
  scoreDisplay.setBookmarkStatus(globalIndex, isBookmarked);
  scoreDisplay.refreshDisplay();
});

// In the phone layout the drawer's contents are the bottom sheet's details
// stop (mobile-sheets.js), so opening and closing the drawer means moving the
// sheet to that stop or back down to the panels.

// Show the banner by sliding the drawer out
export function showMetadataOverlay() {
  if (isMobileSheetsMode()) {
    setSheetState("bottom", SHEET_DETAILS);
    return;
  }
  const container = document.getElementById("bannerDrawerContainer");
  container.classList.add("visible");
}

// Hide the banner by sliding the drawer back in
export function hideMetadataOverlay() {
  if (isMobileSheetsMode()) {
    closeSheetDetails();
    return;
  }
  const container = document.getElementById("bannerDrawerContainer");
  container.classList.remove("visible");
}

// Toggle the banner container
export function toggleMetadataOverlay() {
  const container = document.getElementById("bannerDrawerContainer");
  const isVisible = isMobileSheetsMode()
    ? sheetState("bottom") === SHEET_DETAILS
    : container.classList.contains("visible");

  if (isVisible) {
    hideMetadataOverlay();
  } else {
    showMetadataOverlay();
  }
}

// Update banner with current slide's metadata
export function updateMetadataOverlay(slide) {
  // In grid view the drawer belongs to GridViewManager.updateMetadataOverlay.
  // The single swiper stays alive (hidden) underneath and still rebuilds on
  // album changes, so without this its slideChange handlers would overwrite
  // the drawer with whatever its own buffer is showing (issue #438).
  if (state.gridViewActive) {
    return;
  }
  if (!slide) {
    // Nothing on screen (an empty album, or no slides yet): blank the drawer
    // rather than leave it describing the previous album's image.
    clearMetadataOverlay();
    return;
  }

  const rawDescription = slide.dataset.description || "";
  const referenceImages = slide.dataset.reference_images || [];

  const descriptionText = document.getElementById("descriptionText");
  descriptionText.innerHTML = rawDescription;
  enhanceReferenceImageThumbnails(descriptionText, referenceImages, state.album);

  // Move recall/remix buttons out of the scrollable description area
  const recallContainer = document.getElementById("recallButtonsContainer");
  if (recallContainer) {
    recallContainer.innerHTML = "";
    const recallControls = document.querySelector("#descriptionText .invoke-recall-controls");
    if (recallControls) {
      recallContainer.appendChild(recallControls);
      applyRefTarget(recallControls);
    }
  }

  setDrawerFileInfo(slide.dataset);

  // Update cluster information display
  updateClusterInfo(slide.dataset);
  updateImageLabel(slide.dataset);
  updateCurrentImageScore(slide.dataset);
}

// Fill the drawer's titlebar: the file name, its full path on the line below
// (issue #432), and the target of the "{ }" metadata button. Shared by the
// swiper and grid views, which keep their metadata in different places but
// with the same field names. textContent, not innerHTML: a path is
// filesystem-controlled and may contain markup characters.
export function setDrawerFileInfo(data) {
  const filepath = data?.filepath || "";
  const filenameText = document.getElementById("filenameText");
  if (filenameText) {
    filenameText.textContent = data?.filename || "";
  }
  const filepathText = document.getElementById("filepathText");
  if (filepathText) {
    filepathText.textContent = filepath;
    filepathText.title = filepath;
  }
  const metadataLink = document.getElementById("metadataLink");
  if (metadataLink) {
    metadataLink.href = data?.metadata_url || "#";
  }
}

// Empty the drawer instead of leaving the previous item's name, path, details
// and "{ }" link in place (issue #438). `loading` puts a placeholder in the
// titlebar for an item whose metadata is still on its way; the label rows need
// only the index, so they are filled for `globalIndex` when one is given and
// hidden otherwise. Callers repaint with the real metadata when it lands.
export function clearMetadataOverlay({ loading = false, globalIndex = null } = {}) {
  const descriptionText = document.getElementById("descriptionText");
  if (descriptionText) {
    descriptionText.innerHTML = "";
  }
  const recallContainer = document.getElementById("recallButtonsContainer");
  if (recallContainer) {
    recallContainer.innerHTML = "";
  }

  setDrawerFileInfo(null);
  if (loading) {
    const filenameText = document.getElementById("filenameText");
    if (filenameText) {
      filenameText.textContent = "Loading\u2026";
    }
  }

  if (Number.isFinite(parseInt(globalIndex, 10))) {
    updateClusterInfo({ globalIndex });
    updateImageLabel({ globalIndex });
  } else {
    hideLabelRows();
  }
}

// The metadata backing whatever the drawer is currently showing, or null when
// nothing is showing yet (early boot) or the tile's metadata hasn't arrived.
// The two views keep it in different places: the swiper reads it off the slide
// element's dataset, grid view holds it in the manager. Both are reached
// through `state` rather than by importing the view modules, which import this
// one.
function currentSlideMetadata() {
  if (state.gridViewActive) {
    return state.grid_swiper?.currentSlideMetadata?.() || null;
  }
  return state.single_swiper?.currentSlide()?.dataset || null;
}

// Re-render every surface that displays a label, in place.
//
// All of them are driven by state that changes without a slide change to hang
// a re-render off: the autotagging setting (which decides whether they are
// shown at all) and the cluster labels, which arrive asynchronously after the
// map fetch. Without this, flipping the setting left the open drawer — and the
// score pill, which splices the same cluster label in — showing what was true
// a moment ago until the user navigated to another image.
function refreshLabelRows() {
  const metadata = currentSlideMetadata();
  if (metadata) {
    updateClusterInfo(metadata);
    updateImageLabel(metadata);
    // The pill carries the cluster label too (score-display.js), from the same
    // cache, and re-derives it from scratch on each call.
    updateCurrentImageScore(metadata);
    return;
  }

  // No metadata for what is on screen: early boot, a view mid-rebuild, or grid
  // view having trimmed the selected tile's metadata away (it deletes
  // slideData for trimmed tiles without regard for which one is selected, and
  // fills it in fire-and-forget after a reset). Both rows need nothing from it
  // but the index, though, and slide-state always knows that -- so synthesize
  // the one field they read, the way the umapDataLoaded listener below has
  // always done. Hiding the rows here instead would have stranded them hidden
  // until the next slide change, which is precisely the reload-to-see-it bug
  // this module is fixing.
  const globalIndex = slideState.getCurrentSlide()?.globalIndex;
  if (!Number.isFinite(parseInt(globalIndex, 10))) {
    // Genuinely nothing on screen to describe. Clear the rows rather than
    // leave them naming an image we cannot identify; the next
    // updateMetadataOverlay puts them back.
    hideLabelRows();
    return;
  }
  updateClusterInfo({ globalIndex });
  updateImageLabel({ globalIndex });
  // The pill cannot be rebuilt from an index alone -- updateCurrentImageScore
  // also needs the total, the search index and any score, and a synthesized
  // object missing `score` would silently turn a search score into a cluster.
  // Re-splice the label into whatever it is already showing instead; a no-op
  // unless that is a cluster.
  scoreDisplay.rerenderClusterLabel();
}

function hideLabelRows() {
  // Drop any image-label fetch still in flight, or it would re-show the row
  // for an image that is no longer on screen.
  _imageLabelFetchToken += 1;
  const clusterInfoContainer = document.getElementById("clusterInfoContainer");
  const imageLabelContainer = document.getElementById("imageLabelContainer");
  if (clusterInfoContainer) {
    clusterInfoContainer.style.display = "none";
  }
  if (imageLabelContainer) {
    imageLabelContainer.style.display = "none";
  }
}

window.addEventListener("autotaggingChanged", refreshLabelRows);
window.addEventListener("clusterLabelsUpdated", refreshLabelRows);

// Update cluster information in the metadata window
export function updateClusterInfo(metadata) {
  const clusterInfoContainer = document.getElementById("clusterInfoContainer");
  const clusterInfoBadge = document.getElementById("clusterInfoBadge");

  if (!clusterInfoContainer || !clusterInfoBadge) {
    return;
  }

  // Get cluster info using shared utility
  const clusterInfo = getClusterInfoForImage(parseInt(metadata.globalIndex, 10), window.umapPoints);

  // Check if we have cluster information
  if (clusterInfo && clusterInfo.cluster !== null && clusterInfo.cluster !== undefined) {
    const { cluster, color, size } = clusterInfo;

    // Build badge contents. When the vocabulary endpoint has supplied a phrase
    // for this cluster, splice it in as an italicized tag value. Gated by
    // SHOW_CLUSTER_LABELS_IN_BADGES so the whole addition can be backed out
    // with one flag flip.
    let titleAttr = null;
    let labelInfo = null;
    if (SHOW_CLUSTER_LABELS_IN_BADGES && cluster !== -1) {
      labelInfo = getClusterLabelInfo(cluster);
      if (labelInfo?.alternates?.length) {
        titleAttr = `also: ${labelInfo.alternates.join(", ")}`;
      }
    }

    clusterInfoBadge.replaceChildren();
    if (cluster === -1) {
      clusterInfoBadge.appendChild(document.createTextNode(`Unclustered (size=${size})`));
    } else if (labelInfo) {
      clusterInfoBadge.appendChild(document.createTextNode(`Cluster ${cluster} · `));
      const valSpan = document.createElement("span");
      valSpan.className = "tag-value";
      valSpan.textContent = labelInfo.label;
      clusterInfoBadge.appendChild(valSpan);
      clusterInfoBadge.appendChild(document.createTextNode(` (size=${size})`));
    } else {
      clusterInfoBadge.appendChild(document.createTextNode(`Cluster ${cluster} (size=${size})`));
    }

    // Set badge colors
    clusterInfoBadge.style.backgroundColor = color;
    clusterInfoBadge.style.color = isColorLight(color) ? "#222" : "#fff";
    if (titleAttr) {
      clusterInfoBadge.title = titleAttr;
    } else {
      clusterInfoBadge.removeAttribute("title");
    }

    // Store current cluster value in data attribute for the click handler
    clusterInfoBadge.dataset.currentCluster = cluster;

    // Show container
    clusterInfoContainer.style.display = "block";

    // Set up click handler to select cluster (if not already set)
    if (!clusterInfoBadge.hasAttribute("data-click-handler")) {
      clusterInfoBadge.setAttribute("data-click-handler", "true");
      clusterInfoBadge.addEventListener("click", () => {
        // Get the current cluster from the data attribute
        const currentCluster = parseInt(clusterInfoBadge.dataset.currentCluster, 10);

        // Find all points in this cluster from UMAP data
        if (window.umapPoints) {
          const clusterPoints = window.umapPoints.filter((p) => p.cluster === currentCluster);

          if (clusterPoints.length > 0) {
            // Get the cluster color using shared utility
            const clusterColor = getClusterColorFromPoints(currentCluster, window.umapPoints);

            // Create search results
            const clusterMembers = clusterPoints.map((point) => ({
              index: point.index,
              cluster: currentCluster,
              color: clusterColor,
            }));

            // Set search results
            setSearchResults(clusterMembers, "cluster");
          }
        }
      });
    }
  } else {
    // Hide cluster info if no cluster
    clusterInfoContainer.style.display = "none";
  }
}

// Lazily fetch and display the per-image vocabulary label. Independent of the
// cluster label so a heterogeneous cluster's aggregate label doesn't have to
// match the individual image. Gated by the same SHOW_CLUSTER_LABELS_IN_BADGES
// flag as the cluster badge for one-flag rollback consistency.
let _imageLabelFetchToken = 0;
export async function updateImageLabel(metadata) {
  const container = document.getElementById("imageLabelContainer");
  const textSpan = document.getElementById("imageLabelText");
  if (!container || !textSpan) {
    return;
  }
  if (!SHOW_CLUSTER_LABELS_IN_BADGES || !state.album) {
    container.style.display = "none";
    return;
  }
  const index = parseInt(metadata.globalIndex, 10);
  if (!Number.isFinite(index)) {
    container.style.display = "none";
    return;
  }

  // Token guards against stale responses: if the user navigates to a new
  // image before this fetch resolves, the response from the older request
  // gets ignored rather than overwriting the new image's label.
  _imageLabelFetchToken += 1;
  const myToken = _imageLabelFetchToken;
  const info = await getImageLabelInfo(state.album, index);
  if (myToken !== _imageLabelFetchToken) {
    return;
  }

  if (!info) {
    container.style.display = "none";
    return;
  }
  textSpan.replaceChildren();
  const tags = [info.label, ...(info.alternates || [])].slice(0, 3);
  tags.forEach((tag, idx) => {
    if (idx > 0) {
      textSpan.appendChild(document.createTextNode(", "));
    }
    const span = document.createElement("span");
    span.className = "tag-value";
    span.textContent = tag;
    textSpan.appendChild(span);
  });
  container.style.display = "block";
}

export async function updateCurrentImageScore(metadata) {
  if (!metadata) {
    return;
  }
  const globalIndex = parseInt(metadata.globalIndex, 10);
  const globalTotal = parseInt(metadata.total, 10);
  const searchIndex = parseInt(metadata.searchIndex, 10);

  // Update bookmark status for the star display
  const isBookmarked = bookmarkManager.isBookmarked(globalIndex);
  scoreDisplay.setBookmarkStatus(globalIndex, isBookmarked);

  if (slideState.searchResults.length === 0) {
    scoreDisplay.showIndex(globalIndex, globalTotal);
    return;
  }

  // Under an images/videos filter, "clear" browses the filtered album (see
  // search.js): a position within it, not a score or a cluster.
  if (state.searchType === "clear") {
    scoreDisplay.showIndex(searchIndex, state.searchResults.length);
    return;
  }

  // For bookmarks, show index within bookmark results (no score)
  if (state.searchType === "bookmarks") {
    scoreDisplay.showIndex(searchIndex, state.searchResults.length);
    return;
  }

  if (metadata.score) {
    const score = parseFloat(metadata.score);
    scoreDisplay.showSearchScore(score, searchIndex, state.searchResults.length);
    return;
  }

  // Get current cluster info from UMAP points, not from stale metadata
  const clusterInfo = getClusterInfoForImage(globalIndex, window.umapPoints);
  if (clusterInfo && clusterInfo.cluster !== null && clusterInfo.cluster !== undefined) {
    // Show "unclustered" text for cluster -1
    const clusterDisplay = clusterInfo.cluster === -1 ? "unclustered" : clusterInfo.cluster;
    scoreDisplay.showCluster(clusterDisplay, clusterInfo.color, searchIndex, state.searchResults.length);
    return;
  }
}

// Metadata modal logic
const metadataModal = document.getElementById("metadataModal");
const metadataTextArea = document.getElementById("metadataTextArea");
const closeMetadataModalBtn = document.getElementById("closeMetadataModalBtn");

// Delegated click on any .metadata-link (the "{ }" button in the drawer's
// titlebar) — delegation keeps working however the drawer's DOM is rebuilt.
document.addEventListener("click", async (e) => {
  const link = e.target.closest(".metadata-link");
  if (!link) {
    return;
  }
  e.preventDefault();
  if (!metadataModal || !metadataTextArea) {
    return;
  }
  metadataModal.classList.add("visible");

  try {
    const resp = await fetch(link.href);
    if (resp.ok) {
      const text = await resp.text();
      metadataTextArea.value = text;
    } else {
      metadataTextArea.value = "Failed to load metadata.";
    }
  } catch {
    metadataTextArea.value = "Error loading metadata.";
  }
});

// Hide modal on close button
closeMetadataModalBtn.addEventListener("click", () => {
  metadataModal.classList.remove("visible");
});

// Hide modal when clicking outside the modal content
metadataModal.addEventListener("click", (e) => {
  if (e.target === metadataModal) {
    metadataModal.classList.remove("visible");
  }
});

// Briefly swap a copy button's icon for a checkmark to confirm the copy.
// A second copy within the second restarts the timer; it must not capture the
// checkmark as the icon to restore.
const COPIED_CHECK_SVG = `
  <svg width="18" height="18" viewBox="0 0 18 18">
    <rect x="2" y="2" width="14" height="14" rx="3" fill="#faea0e" stroke="#222" stroke-width="2"/>
    <polyline points="5,10 8,13 13,6" fill="none" stroke="#222" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
  </svg>
`;
const pendingIconRestores = new WeakMap();

function flashCopiedCheckmark(icon) {
  let pending = pendingIconRestores.get(icon);
  if (pending) {
    clearTimeout(pending.timer);
  } else {
    pending = { html: icon.innerHTML };
    pendingIconRestores.set(icon, pending);
    icon.innerHTML = COPIED_CHECK_SVG;
  }
  pending.timer = setTimeout(() => {
    icon.innerHTML = pending.html;
    pendingIconRestores.delete(icon);
  }, 1000);
}

// The titlebar's copy button copies the path the drawer is displaying
// (issue #439), not one looked up from a slide element: in grid view that
// lookup could hit a placeholder tile or a hidden swiper slide, and copy a
// different path, or an empty one, under the success checkmark.
function copyDrawerPath(button) {
  const filepath = document.getElementById("filepathText")?.textContent || "";
  if (!filepath) {
    return;
  }
  if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
    alert("Clipboard API not available. Please copy manually.");
    return;
  }
  navigator.clipboard
    .writeText(filepath)
    .then(() => flashCopiedCheckmark(button))
    .catch((err) => {
      alert("Failed to copy text: " + err);
    });
}

// Delegated from the document, like the details table's copy icons below,
// so the handler survives the drawer markup being replaced.
document.addEventListener("click", (e) => {
  const button = e.target.closest?.("#copyTextBtn");
  if (button) {
    copyDrawerPath(button);
  }
});

document.addEventListener("click", (e) => {
  // Check if the click is on the copy icon or its SVG child
  const icon = e.target.closest(".copy-icon");
  if (icon) {
    // Find the parent td.copyme
    const td = icon.closest("td.copyme");
    if (td) {
      // Clone the td, remove the icon, and get the text
      const clone = td.cloneNode(true);
      const iconClone = clone.querySelector(".copy-icon");
      if (iconClone) {
        iconClone.remove();
      }
      const text = clone.textContent.trim();
      if (text) {
        navigator.clipboard
          .writeText(text)
          .then(() => flashCopiedCheckmark(icon))
          .catch((e) => {
            console.error("Failed to copy text:", e);
          });
      }
    }
  }
});

const copyMetadataBtn = document.getElementById("copyMetadataBtn");

if (copyMetadataBtn && metadataTextArea) {
  copyMetadataBtn.addEventListener("click", () => {
    const text = metadataTextArea.value;
    if (text) {
      navigator.clipboard
        .writeText(text)
        .then(() => {
          copyMetadataBtn.title = "Copied!";
          setTimeout(() => {
            copyMetadataBtn.title = "Copy metadata";
          }, 1000);
        })
        .catch(() => {
          copyMetadataBtn.title = "Copy failed";
        });
    }
  });
}

// Helper to set/reset drawer position. ``setDrawerPosition`` is passed to
// ``makeDraggable`` below as a custom writer so it can also clear the CSS
// ``transform`` that originally centered the drawer.
//
// True once the user has dragged the drawer, so the automatic repositioning in
// ``positionMetadataDrawer`` leaves their placement alone. Clicking the tab
// (``resetDrawerPosition``) hands control back.
let drawerManuallyPositioned = false;

function setDrawerPosition(left, top) {
  const container = document.getElementById("bannerDrawerContainer");
  container.style.left = `${left}px`;
  container.style.top = `${top}px`;
  container.style.transform = "none";
  drawerManuallyPositioned = true;
}

function resetDrawerPosition() {
  const container = document.getElementById("bannerDrawerContainer");
  container.style.left = "";
  container.style.transform = ""; // Restore original transform
  drawerManuallyPositioned = false;
  // Re-apply the computed resting top rather than clearing it: the stylesheet's
  // `top` is only a pre-initialization default, so clearing it here used to
  // drop the drawer to a different height than it loaded at.
  positionMetadataDrawer();
}

// Wire up the drawer's titlebar to the shared `makeDraggable` helper.
const drawer = document.getElementById("bannerDrawerContainer");
if (drawer) {
  makeDraggable(drawer, drawer, {
    // The drawer is its own handle — restrict to the titlebar region and
    // exclude the copy button so its click still works. The path line
    // (#filepathText) is deliberately not a handle, so it can be selected.
    shouldDrag: (e) => {
      const isTitlebar =
        e.target.id === "filenameTitlebar" ||
        e.target.classList.contains("filename-titlebar") ||
        e.target.classList.contains("filename-titles") ||
        e.target.id === "filenameText";
      const isCopyButton = e.target.id === "copyTextBtn" || e.target.closest("#copyTextBtn");
      return isTitlebar && !isCopyButton;
    },
    setPosition: setDrawerPosition,
    onDragStart: () => {
      drawer.classList.add("dragging");
      document.body.style.userSelect = "none";
    },
    onDragEnd: () => {
      drawer.classList.remove("dragging");
      document.body.style.userSelect = "";
    },
  });
}

// 2. Snap back when handle is clicked
const handle = document.querySelector(".drawer-handle");
if (handle) {
  handle.addEventListener("click", () => {
    resetDrawerPosition();
    // Optionally, also close the drawer:
    // hideMetadataOverlay();
  });
}

// Setup overlay control buttons
function setupOverlayButtons() {
  const closeOverlayBtn = document.getElementById("closeOverlayBtn");
  const overlayDrawer = document.getElementById("overlayDrawer");

  // Close overlay button
  if (closeOverlayBtn) {
    closeOverlayBtn.onclick = hideMetadataOverlay;
  }

  // Overlay drawer button
  if (overlayDrawer) {
    overlayDrawer.addEventListener("click", (e) => {
      e.stopPropagation();
      toggleMetadataOverlay();
    });
  }
}

// Initialize metadata drawer - sets up all event listeners
export function initializeMetadataDrawer() {
  setupOverlayButtons();
  registerReferenceThumbnailClickHandler();

  // The album badge changes height as its contents change (album name, cluster
  // label, score row), so re-measure when it does; otherwise the drawer's tab
  // ends up overlapping a badge that grew after the drawer was placed.
  window.addEventListener("scoreDisplayContentChanged", positionMetadataDrawer);
  // The phone layout's top sheet opening or closing moves the edge to clear.
  window.addEventListener("mobileSheetChanged", positionMetadataDrawer);

  // Metadata-fields accordion: mirrors the open/closed pattern used by the
  // Settings dialog accordions, with the open state persisted in
  // state.showMetadataFields (and therefore in localStorage).
  const header = document.getElementById("metadataFieldsHeader");
  const body = document.getElementById("metadataFieldsBody");
  if (header && body) {
    const setOpen = (open) => {
      header.setAttribute("aria-expanded", String(open));
      body.classList.toggle("open", open);
    };
    setOpen(state.showMetadataFields);
    header.addEventListener("click", () => {
      const open = header.getAttribute("aria-expanded") !== "true";
      setOpen(open);
      setShowMetadataFields(open);
    });
  }

  // Listen for UMAP data loaded event to refresh cluster info for the current slide
  window.addEventListener("umapDataLoaded", () => {
    const currentSlide = slideState.getCurrentSlide();
    if (currentSlide && currentSlide.globalIndex !== undefined) {
      // Get the slide data/metadata for the current slide
      // In swiper view, we need to get the actual slide element
      const swiperSlide = document.querySelector(`[data-global-index="${currentSlide.globalIndex}"]`);
      if (swiperSlide && swiperSlide.dataset) {
        updateClusterInfo(swiperSlide.dataset);
        updateImageLabel(swiperSlide.dataset);
        updateCurrentImageScore(swiperSlide.dataset);
      } else {
        // In grid view or if slide element not found, construct minimal metadata
        const metadata = { globalIndex: currentSlide.globalIndex };
        updateClusterInfo(metadata);
        updateImageLabel(metadata);
      }
    }
  });
}

/* Resting top edge of the drawer: clear of the album badge, which shares the
   top-left corner with the drawer's pull-out tab. The badge's height is not a
   constant -- it grew a second row (album pulldown above the slide position /
   score text) and the cluster label wraps -- so measure it instead of assuming
   a height. `DRAWER_TOP_FALLBACK` covers the cases where the badge is hidden
   (fullscreen) and so has no box to measure. The seek slider shares the badge's
   row and is never taller, so clearing the badge clears the slider too. */
const DRAWER_TOP_FALLBACK = 78;
const DRAWER_TOP_GAP = 12;

function drawerRestingTop() {
  // In the phone layout the badge rides in the top sheet, and measuring it
  // mid-slide would catch the sheet part-way. Clear the sheet in the state it
  // is settling to instead; it reports a change whenever that moves.
  if (isTopSheetMode()) {
    return Math.round(sheetVisibleHeight("top") + DRAWER_TOP_GAP);
  }
  const badge = document.getElementById("fixedScoreDisplay");
  const rect = badge ? badge.getBoundingClientRect() : null;
  if (!rect || rect.height === 0) {
    return DRAWER_TOP_FALLBACK;
  }
  return Math.round(rect.bottom + DRAWER_TOP_GAP);
}

// Position metadata drawer (called from events.js during initialization and on
// window resize, and whenever the album badge's contents change). A drawer the
// user has dragged somewhere keeps that position until they click the tab to
// snap it back.
export function positionMetadataDrawer() {
  const drawer = document.getElementById("bannerDrawerContainer");
  if (drawer && !drawerManuallyPositioned) {
    drawer.style.top = `${drawerRestingTop()}px`;
  }
}
