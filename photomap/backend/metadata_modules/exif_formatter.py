"""
backend.metadata.exif

Format EXIF metadata for images, including human-readable tags.
Returns an HTML representation of the EXIF data.
"""

import html
import math
import threading
from collections import OrderedDict
from logging import getLogger

import requests

from .slide_summary import SlideSummary

logger = getLogger(__name__)


# ---------------------------------------------------------------------------
# Reverse-geocode cache for LocationIQ
# ---------------------------------------------------------------------------
#
# ``format_exif_metadata`` runs on every image render — typically dozens of
# times per second while the user scrolls through a folder. Each call here
# previously fired a network round-trip to LocationIQ, blocking the
# rendering thread for up to ~500 ms on success and the full 5-second
# request timeout on transient failures. Adjacent photos at the same place
# issued duplicate requests because nothing remembered the prior answer.
#
# The cache funnels lookups through ``get_locationiq_place_name`` and is
# keyed by ``(rounded_lat, rounded_lon, api_key)``:
#
#   * **Coordinate rounding**: four decimal places is roughly ~11 m of
#     precision — finer than any neighborhood / city / display_name string
#     LocationIQ returns at the zoom levels we use. A folder of photos taken
#     at one place therefore resolves to a single lookup.
#
#   * **API key in the key tuple**: changing the key through the settings
#     UI is self-invalidating. Old entries become unreachable and evict
#     naturally from the LRU.
#
#   * **LRU eviction at 4096 entries**: keeps memory bounded on long-running
#     servers — well above the unique-place count even for a heavily
#     travelled photo library.
#
# Successes *and* failures are cached. Caching failures avoids hammering
# the API when an entire folder is rendered with a bad key (401) or while
# rate-limited (429). Operators who fix the key go through
# ``set_locationiq_api_key`` (which already calls ``reload_config``) and
# the new key tuple naturally bypasses the stale entries.

_LOCATIONIQ_COORD_DECIMALS = 4
_LOCATIONIQ_CACHE_MAX = 4096
_locationiq_cache: OrderedDict[tuple, tuple] = OrderedDict()
_locationiq_cache_lock = threading.Lock()


def _locationiq_cache_key(lat: float, lon: float, api_key: str) -> tuple:
    """Build the cache key — rounded coords plus the API-key string."""
    return (
        round(lat, _LOCATIONIQ_COORD_DECIMALS),
        round(lon, _LOCATIONIQ_COORD_DECIMALS),
        api_key,
    )


def _locationiq_cache_get(key: tuple) -> tuple | None:
    with _locationiq_cache_lock:
        val = _locationiq_cache.get(key)
        if val is not None:
            _locationiq_cache.move_to_end(key)
        return val


def _locationiq_cache_put(key: tuple, value: tuple) -> None:
    with _locationiq_cache_lock:
        _locationiq_cache[key] = value
        _locationiq_cache.move_to_end(key)
        while len(_locationiq_cache) > _LOCATIONIQ_CACHE_MAX:
            _locationiq_cache.popitem(last=False)


def _esc(value: object) -> str:
    """Escape ``value`` for safe interpolation into HTML.

    EXIF and LocationIQ payloads are not trusted — every value crossing into
    the rendered drawer table must pass through here.
    """
    if value is None:
        return ""
    return html.escape(str(value), quote=True)


def format_exif_metadata(
    slide_data: SlideSummary, metadata: dict, locationiq_api_key: str | None = None
) -> SlideSummary:
    """
    Format EXIF metadata dictionary into an HTML string.

    Args:
        slide_data (SlideSummary): Slide data to update
        metadata (dict): Metadata dictionary containing EXIF attributes.
        locationiq_api_key (Optional[str]): LocationIQ API key for map services

    Returns:
        SlideSummary: structured metadata appropriate for an image with EXIF data.
    """
    if not metadata:
        slide_data.description = "<i>No EXIF metadata available.</i>"
        return slide_data

    # Extract GPS coordinates if available
    gps_lat = metadata.get("GPSLatitudeDecimal")
    gps_lon = metadata.get("GPSLongitudeDecimal")

    # Build HTML table
    html_doc = """
    <div class='exif-metadata' style="display: flex; align-items: flex-start; gap: 18px; margin: 0; padding: 0;">
    """

    # Left column: GPS/location info (if available)
    error_msg = ""
    if gps_lat is not None and gps_lon is not None:
        google_maps_link = f"https://www.google.com/maps?q={gps_lat},{gps_lon}"

        coord_str = ""
        api_key_valid = False

        if locationiq_api_key:  # Only try if API key is provided
            (coord_str, error_msg) = get_locationiq_place_name(
                gps_lat, gps_lon, locationiq_api_key
            )
            # Check if the API key worked
            api_key_valid = coord_str is not None

        coord_str = coord_str if coord_str else f"{gps_lat:.6f}, {gps_lon:.6f}"

        # Only show static map if API key is available AND valid
        if locationiq_api_key and api_key_valid:
            static_map_url = _get_static_map_url(gps_lat, gps_lon, locationiq_api_key)
            map_html = f"""
            <div style="font-size:0.98em; margin:0; padding:0; text-align:left;">
                <a href="{google_maps_link}" target="_blank" style="display:block; margin:0; padding:0; color: white; text-decoration: none;">
                    <img src="{static_map_url}" alt="Static Map"
                         style="width:160px; height:120px; border:1.5px solid #bbb; border-radius:6px; margin:0; box-shadow:1px 1px 4px #ccc; display:block;">
                </a>
            </div>
            """
        elif locationiq_api_key and not api_key_valid:
            map_html = f'<div style="font-size:0.9em; color:#888; font-style:italic;">Map unavailable ({_esc(error_msg)})</div>'
        else:
            map_html = '<div style="font-size:0.9em; color:#888; font-style:italic;">Map unavailable (no API key)</div>'

        html_doc += f"""
        <div class='gps-info' style="min-width:180px; max-width:220px; margin:0; padding:0; text-align:left; vertical-align:top;">
            <div style="font-weight: bold; margin-bottom: 4px;">📍 Location</div>
            <div style="display: flex; flex-direction: column; align-items: flex-end; font-size: 0.98em; margin-bottom: 6px;">
                    <a href="{google_maps_link}" target="_blank" style="color: white; text-decoration: none"
                       onmouseover="this.style.textDecoration='underline'" onmouseout="this.style.textDecoration='none'" style="text-align: left;">{_esc(coord_str)}</a>
            </div>
            {map_html}
        </div>
        """

    # Right column: EXIF table. With no GPS there is no left column at all —
    # an empty one would still take the flex gap and indent the table.
    html_doc += "<div style='flex:1;'><table class='exif-table'>"

    # Labels are hardcoded and trusted; values come from the image's EXIF and
    # must be escaped.
    for label, value in _exif_rows(metadata):
        html_doc += f"<tr><th>{label}</th><td>{_esc(value)}</td></tr>"

    html_doc += "</table></div></div>"  # Close right column and flex container

    slide_data.description = html_doc
    return slide_data


def _first_present(metadata: dict, *fields: str) -> tuple[str, object] | None:
    """The first of ``fields`` present in ``metadata``, as ``(field, value)``."""
    for field in fields:
        if metadata.get(field) is not None:
            return field, metadata[field]
    return None


def _exif_rows(metadata: dict) -> list[tuple[str, str]]:
    """The EXIF table's rows, as ``(label, formatted value)`` pairs.

    Related fields share a row so the drawer stays short: camera make and
    model, the four exposure settings, width and height, and the GPS
    coordinates each collapse into one line. ``DateTime`` (when the file was
    last written) is shown only when it says something ``DateTimeOriginal``
    does not.
    """
    rows: list[tuple[str, str]] = []

    def fmt(field: str) -> str:
        return _format_field_value(field, metadata[field])

    taken = metadata.get("DateTimeOriginal")
    if taken is not None:
        rows.append(("Date Taken", fmt("DateTimeOriginal")))
    if metadata.get("DateTime") is not None and str(metadata["DateTime"]) != str(taken):
        rows.append(("Date/Time", fmt("DateTime")))

    make = str(metadata.get("Make") or "").strip()
    model = str(metadata.get("Model") or "").strip()
    # Many makers repeat themselves in the model ("Canon" / "Canon EOS R5",
    # "NIKON CORPORATION" / "NIKON D90", "Eastman Kodak Company" / "KODAK
    # EASYSHARE"); the model alone says it all then. Whole words only, so
    # "LG Electronics" / "LGE-Nexus" keeps its maker.
    model_brand = model.split()[0].lower() if model else ""
    if model_brand and model_brand in make.lower().split():
        camera = model
    else:
        camera = " ".join(filter(None, (make, model)))
    if camera:
        rows.append(("Camera", camera))

    if metadata.get("Software") is not None:
        rows.append(("Software", fmt("Software")))

    exposure_fields = ("FNumber", "ExposureTime", "ISOSpeedRatings", "FocalLength")
    exposure = [
        f"ISO {metadata[field]}" if field == "ISOSpeedRatings" else fmt(field)
        for field in exposure_fields
        if metadata.get(field) is not None
    ]
    if exposure:
        rows.append(("Exposure", " · ".join(exposure)))

    for field, label in (("Flash", "Flash"), ("WhiteBalance", "White Balance"), ("Orientation", "Orientation")):
        if metadata.get(field) is not None:
            rows.append((label, fmt(field)))

    width = _first_present(metadata, "ImageWidth", "ExifImageWidth")
    height = _first_present(metadata, "ImageLength", "ExifImageHeight")
    if width and height:
        rows.append(("Size", f"{width[1]} × {height[1]} pixels"))
    elif width:
        rows.append(("Width", _format_field_value(*width)))
    elif height:
        rows.append(("Height", _format_field_value(*height)))

    # One "GPS" row for a full position; a lone coordinate keeps the label
    # that says which one it is.
    lat, lon = metadata.get("GPSLatitudeDecimal"), metadata.get("GPSLongitudeDecimal")
    altitude = metadata.get("GPSAltitude")
    if lat is not None and lon is not None:
        position = [fmt("GPSLatitudeDecimal"), fmt("GPSLongitudeDecimal")]
        if altitude is not None:
            position.append(fmt("GPSAltitude"))
        rows.append(("GPS", ", ".join(position)))
    else:
        for field, label in (
            ("GPSLatitudeDecimal", "GPS Latitude"),
            ("GPSLongitudeDecimal", "GPS Longitude"),
            ("GPSAltitude", "GPS Altitude"),
        ):
            if metadata.get(field) is not None:
                rows.append((label, fmt(field)))
    if metadata.get("GPSTimeStamp") is not None:
        rows.append(("GPS Time", fmt("GPSTimeStamp")))

    return rows


def _format_exposure_time(value) -> str:
    """Shutter speed the way cameras show it: ``1/250s`` for fast speeds, ``0.8s`` otherwise.

    The ``1/N`` form is only used when ``1/value`` is (close to) a whole number
    or the speed is fast enough that rounding is invisible; rounding 0.8 s to
    ``1/1s`` or 0.6 s to ``1/2s`` would misreport the exposure.
    """
    if not isinstance(value, int | float) or isinstance(value, bool):
        return f"{value}s"
    if 0 < value < 1:
        reciprocal = 1 / value
        if math.isfinite(reciprocal):
            nearest = round(reciprocal)
            if reciprocal >= 4 or abs(reciprocal - nearest) <= 0.05 * reciprocal:
                return f"1/{nearest}s"
        return f"{value:.2g}s"
    if isinstance(value, float):
        return f"{round(value, 1):g}s"
    return f"{value}s"


def _format_field_value(field_name: str, value) -> str:
    """Format specific EXIF field values for better readability."""

    if value is None:
        return "N/A"

    # Handle specific field formatting
    if field_name == "ExposureTime":
        return _format_exposure_time(value)

    elif field_name == "FNumber":
        return f"f/{round(value, 1):g}" if isinstance(value, float) else f"f/{value}"

    elif field_name == "FocalLength":
        return f"{round(value, 1):g}mm" if isinstance(value, float) else f"{value}mm"

    elif field_name in ["GPSLatitudeDecimal", "GPSLongitudeDecimal"]:
        return f"{value:.6f}°"

    elif field_name == "GPSAltitude":
        return f"{value:.1f}m" if isinstance(value, float) else f"{value}m"

    elif field_name == "Flash":
        # Flash values are bit flags, provide readable interpretation
        flash_modes = {
            0: "No Flash",
            1: "Flash Fired",
            5: "Flash Fired, Return not detected",
            7: "Flash Fired, Return detected",
            9: "Flash Fired, Compulsory Flash Mode",
            13: "Flash Fired, Compulsory Flash Mode, Return not detected",
            15: "Flash Fired, Compulsory Flash Mode, Return detected",
            16: "No Flash, Compulsory Flash Suppression",
            24: "No Flash, Auto",
            25: "Flash Fired, Auto",
            29: "Flash Fired, Auto, Return not detected",
            31: "Flash Fired, Auto, Return detected",
            32: "No Flash Available",
        }
        return flash_modes.get(value, f"Flash Mode {value}")

    elif field_name == "WhiteBalance":
        wb_modes = {0: "Auto", 1: "Manual"}
        return wb_modes.get(value, f"Mode {value}")

    elif field_name == "Orientation":
        orientations = {
            1: "Normal",
            2: "Mirrored horizontally",
            3: "Rotated 180°",
            4: "Mirrored vertically",
            5: "Mirrored horizontally, rotated 270° CW",
            6: "Rotated 90° CW",
            7: "Mirrored horizontally, rotated 90° CW",
            8: "Rotated 270° CW",
        }
        return orientations.get(value, f"Orientation {value}")

    elif field_name in ["ImageWidth", "ImageLength", "ExifImageWidth", "ExifImageHeight"]:
        return f"{value} pixels"

    # Default formatting for other fields
    if isinstance(value, float):
        return f"{value:.2f}"

    return str(value)


def _get_static_map_url(latitude, longitude, api_key, width=200, height=150, zoom=8):
    # Coords are rounded to the same precision as the reverse-geocode cache
    # key so adjacent photos at the same place produce a byte-identical URL.
    # That lets the browser's HTTP cache hit instead of refetching a visually
    # identical tile, which also eliminates the brief blink as the drawer
    # re-renders between slides.
    lat = round(latitude, _LOCATIONIQ_COORD_DECIMALS)
    lon = round(longitude, _LOCATIONIQ_COORD_DECIMALS)
    return (
        f"https://maps.locationiq.com/v3/staticmap"
        f"?key={api_key}"
        f"&center={lat},{lon}"
        f"&zoom={zoom}"
        f"&size={width}x{height}"
        f"&markers=icon:small-red-cutout|{lat},{lon}"
    )


def get_locationiq_place_name(latitude, longitude, api_key):
    """Reverse-geocode a coordinate to a place name via LocationIQ.

    Cached at ~11 m resolution (four decimal places of latitude /
    longitude), keyed by the supplied API key. Adjacent photos taken at
    the same place therefore share a single network round-trip; changing
    the API key bypasses old entries automatically.

    Returns:
        tuple[str | None, str]: ``(place_name, status_message)``.
        ``place_name`` is ``None`` on every non-200 response or transport
        failure; ``status_message`` is ``"ok"`` on success and a short
        diagnostic string otherwise.
    """
    key = _locationiq_cache_key(latitude, longitude, api_key)
    cached = _locationiq_cache_get(key)
    if cached is not None:
        return cached

    result = _fetch_locationiq_place_name(latitude, longitude, api_key)
    _locationiq_cache_put(key, result)
    return result


def _fetch_locationiq_place_name(latitude, longitude, api_key):
    """Issue the actual reverse-geocode request. Used by
    :func:`get_locationiq_place_name`; not intended to be called directly
    by anything else — bypasses the LRU cache."""
    url = "https://us1.locationiq.com/v1/reverse"
    params = {"key": api_key, "lat": latitude, "lon": longitude, "format": "json"}
    headers = {"User-Agent": "ClipSlide/1.0 (Image Slideshow Application)"}

    try:
        response = requests.get(url, params=params, headers=headers, timeout=5)

        if response.status_code == 200:
            data = response.json()
            return (data.get("display_name"), "ok")
        elif response.status_code == 401:
            # Unauthorized - invalid API key
            logger.warning("LocationIQ API key is invalid (401 Unauthorized)")
            return (None, "unauthorized")
        elif response.status_code == 403:
            # Forbidden - API key might be expired or quota exceeded
            logger.warning(
                "LocationIQ API access forbidden (403) - check API key and quota"
            )
            return (None, "access forbidden")
        elif response.status_code == 429:
            # Too Many Requests - rate limit exceeded
            logger.warning(
                "LocationIQ API rate limit exceeded (429 Too Many Requests)"
            )
            return (None, "rate limit exceeded")
        else:
            logger.warning(
                f"LocationIQ reverse geocoding failed with status {response.status_code}"
            )
            return (None, f"Error {response.status_code}")

    except requests.exceptions.Timeout:
        logger.warning("LocationIQ reverse geocoding timed out")
        return (None, "timeout while fetching")
    except requests.exceptions.RequestException as e:
        logger.warning(f"LocationIQ reverse geocoding failed: {e}")
        return (None, f"fetch error {e}")
    except Exception as e:
        logger.warning(f"LocationIQ reverse geocoding failed: {e}")
        return (None, f"misc error {e}")
