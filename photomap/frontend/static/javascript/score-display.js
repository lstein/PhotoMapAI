// score-display.js
// This file manages the score display functionality, showing and hiding the score overlay.
import { getClusterLabelInfo, SHOW_CLUSTER_LABELS_IN_BADGES } from "./cluster-utils.js";
import { isTopSheetMode } from "./mobile-sheets.js";
import { isColorLight } from "./utils.js"; // Utility function to check if a color is light

// The favourites star used to lead this text; it now sits on the picture
// itself (addSlideStar in bookmarks.js).

export class ScoreDisplay {
  constructor() {
    this.scoreElement = document.getElementById("fixedScoreDisplay");
    this.scoreText = document.getElementById("scoreText");
    this.isVisible = false;
    this.opacity = 0.85;
    // The arguments the pill was last rendered from, when it is showing a
    // cluster, so it can be re-rendered when the labels change underneath it.
    // Null whenever the pill is showing something else.
    this.lastClusterArgs = null;
    // The cluster colour the badge is showing, or null; see applyColors.
    this.currentColor = null;

    // Which element carries the cluster colour depends on whether the badge
    // is in the top sheet; recolour if that changes under a shown badge.
    window.addEventListener("mobileSheetChanged", (event) => {
      if (event.detail?.sheet === "top" && this.isVisible) {
        this.applyColors(this.currentColor);
      }
    });
  }

  /**
   * Dispatch event to notify that score display content has changed
   * This allows other components (like seek-slider) to reposition themselves
   */
  dispatchContentChangedEvent() {
    // Use requestAnimationFrame to ensure DOM has updated before dispatching
    requestAnimationFrame(() => {
      window.dispatchEvent(new CustomEvent("scoreDisplayContentChanged"));
    });
  }

  /**
   * Re-splice the vocabulary label into a pill that is currently showing a
   * cluster. Used when the labels change with no slide change to hang a
   * re-render off (autotagging toggled, labels arriving): the caller may have
   * no slide metadata to rebuild the pill from.
   * No-op when the pill is showing an index or a search score.
   */
  rerenderClusterLabel() {
    if (!this.isVisible || !this.lastClusterArgs) {
      return;
    }
    const { cluster, color, index, total } = this.lastClusterArgs;
    this.showCluster(cluster, color, index, total);
  }

  /**
   * Display search score with format: index/total (score=X.XX)
   * @param {number} score - The search score
   * @param {number} index - Current position in search results (0-based)
   * @param {number} total - Total search results
   */
  showSearchScore(score, index = null, total = null) {
    if (score !== undefined && score !== null) {
      let text = "";
      if (index !== null && total !== null) {
        text = `${index + 1}/${total} (score=${score.toFixed(4)})`;
      } else {
        text = `score=${score.toFixed(4)}`;
      }
      this.lastClusterArgs = null;
      this.scoreText.textContent = text;
      this.scoreElement.style.display = "flex";
      this.scoreElement.classList.add("visible");
      this.scoreElement.classList.remove("hidden");
      this.applyColors(null);
      this.isVisible = true;
      this.dispatchContentChangedEvent();
    }
  }

  /**
   * Display slide index with format: index/total
   * @param {number} index - Current slide index (0-based)
   * @param {number} total - Total slides
   */
  showIndex(index, total) {
    if (index !== null && total !== null) {
      const text = `${index + 1}/${total}`;
      this.lastClusterArgs = null;
      this.scoreText.textContent = text;
      this.scoreElement.style.display = "flex";
      this.scoreElement.classList.add("visible");
      this.scoreElement.classList.remove("hidden");
      this.applyColors(null);
      this.isVisible = true;
      this.dispatchContentChangedEvent();
    }
  }

  /**
   * Display cluster info with format: index/total (cluster=XX)
   * @param {string|number} cluster - Cluster identifier
   * @param {string} color - Background color for cluster
   * @param {number} index - Current position in search results (0-based)
   * @param {number} total - Total search results
   */
  showCluster(cluster, color, index = null, total = null) {
    if (cluster !== undefined && cluster !== null) {
      this.lastClusterArgs = { cluster, color, index, total };
      let clusterText = cluster === "unclustered" ? "unclustered" : `Cluster ${cluster}`;
      // Splice in the vocabulary label when available — gated by
      // SHOW_CLUSTER_LABELS_IN_BADGES so this whole addition can be backed out
      // with a single flag flip in cluster-utils.js.
      let alternatesLine = null;
      if (SHOW_CLUSTER_LABELS_IN_BADGES) {
        const labelInfo = cluster === "unclustered" ? null : getClusterLabelInfo(cluster);
        if (labelInfo) {
          clusterText = `${clusterText} · ${labelInfo.label}`;
          if (labelInfo.alternates?.length) {
            alternatesLine = `also: ${labelInfo.alternates.join(", ")}`;
          }
        }
      }
      let text = "";
      if (index !== null && total !== null) {
        text = `${index + 1}/${total} (${clusterText})`;
      } else {
        text = clusterText === "unclustered" ? "unclustered images" : clusterText;
      }
      this.scoreText.textContent = text;
      // The pill is max-width-clipped, so always surface the full text in the
      // tooltip when a label is shown. Alternates ride along on a second line.
      const titleParts = [];
      if (SHOW_CLUSTER_LABELS_IN_BADGES) {
        titleParts.push(text);
        if (alternatesLine) {
          titleParts.push(alternatesLine);
        }
      }
      if (titleParts.length) {
        this.scoreElement.title = titleParts.join("\n");
      } else {
        this.scoreElement.removeAttribute("title");
      }
      this.scoreElement.style.display = "flex";
      this.scoreElement.classList.add("visible");
      this.scoreElement.classList.remove("hidden");
      this.isVisible = true;

      if (color) {
        this.scoreElement.style.opacity = this.opacity;
        this.applyColors(color);
      }
      this.dispatchContentChangedEvent();
    }
  }

  /**
   * Colour the badge for a cluster, or back to its default dark pill (null).
   * With the badge in the top sheet the cluster colour goes on the slide
   * count and cluster text alone (a pill of its own, mobile-sheets.css), and
   * the album pulldown beside it stays on the badge's dark background.
   * @param {string|null} clusterColor
   */
  applyColors(clusterColor) {
    this.currentColor = clusterColor || null;
    const defaultBackground = `rgba(0, 0, 0, ${this.opacity})`;
    const textColor = clusterColor && isColorLight(clusterColor) ? "#000" : "#fff";
    const inSheet = isTopSheetMode();
    const pill = inSheet ? this.scoreText : this.scoreElement;
    if (inSheet) {
      this.scoreElement.style.backgroundColor = defaultBackground;
      this.scoreElement.style.color = "#fff";
    } else if (this.scoreText) {
      this.scoreText.style.backgroundColor = "";
      this.scoreText.style.color = "";
    }
    if (!pill) {
      return;
    }
    pill.style.backgroundColor = clusterColor || (inSheet ? "" : defaultBackground);
    pill.style.color = clusterColor ? textColor : inSheet ? "" : "#fff";
    if (this.scoreText) {
      this.scoreText.classList.toggle("cluster-colored", inSheet && Boolean(clusterColor));
    }
  }

  hide() {
    this.scoreElement.classList.add("hidden");
    this.scoreElement.classList.remove("visible");
    this.isVisible = false;

    // Hide after transition
    setTimeout(() => {
      if (!this.isVisible) {
        this.scoreElement.style.display = "none";
      }
    }, 300);
  }
}

// Create global instance
export const scoreDisplay = new ScoreDisplay();
window.scoreDisplay = scoreDisplay; // Expose globally for other modules
