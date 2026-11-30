"""
metadata_extraction.py

Handles extraction of metadata from various media sources including:
- InvokeAI metadata (PNG text chunks, and MP4 keyed metadata for videos)
- Stable Diffusion metadata
- EXIF data (including GPS coordinates)
"""

import json
import logging
import math
from pathlib import Path
from typing import Any

from PIL import ExifTags, Image
from PIL.TiffImagePlugin import IFDRational

from .invokeai_sidecar import read_sidecar_metadata
from .mp4_metadata import INVOKEAI_METADATA_KEY, read_mp4_tags

logger = logging.getLogger(__name__)


def _normalize_text_chunk(value: Any) -> str:
    """Coerce a PIL ``img.info[...]`` value to a JSON-parseable string.

    Pillow returns different shapes for the three PNG text-chunk types:

    * ``tEXt`` — ``str``
    * ``zTXt`` — ``str`` (decompressed) in recent Pillow, ``bytes`` historically
    * ``iTXt`` — a ``(text, lang, translated_keyword)`` tuple in some versions,
      ``str`` in others

    Without normalization, an ``iTXt`` chunk hands ``json.loads`` a tuple
    (TypeError on the next line) and a ``zTXt`` bytes payload works but
    masks the underlying type drift. Funnel everything through this helper
    so the JSON parse sees a clean ``str``.
    """
    if isinstance(value, tuple):
        # iTXt: the actual text is the first element; subsequent entries
        # are lang and translated_keyword which we don't need.
        value = value[0] if value else ""
    if isinstance(value, bytes | bytearray):
        value = bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _rational_to_float(value: Any) -> float | None:
    """A finite ``float`` for a Pillow ``IFDRational`` (or any rational), else ``None``.

    A zero denominator makes Pillow's ``IFDRational`` NaN. That must never be
    stored: ``json.dumps`` writes it as ``NaN``, which browsers refuse to
    parse, and the formatter divides by ``ExposureTime``.
    """
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value) if math.isfinite(value) else None
    try:
        if value.denominator == 0:
            return None
        result = float(value.numerator) / float(value.denominator)
    except (AttributeError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        return None
    return result if math.isfinite(result) else None


def _exif_scalar(value: Any) -> str | int | float | bool | None:
    """``value`` as something JSON-safe that the metadata record can keep, or ``None`` to drop it.

    Pillow hands EXIF values back as ``str``, ``int``, ``bytes``, ``IFDRational``
    (``FNumber``, ``ExposureTime``, ``FocalLength``, ``GPSAltitude``…) and
    tuples. Rationals become floats; bytes are decoded; tuples and anything
    else are dropped (the few tuples worth keeping get bespoke handling).
    """
    if isinstance(value, IFDRational):
        return _rational_to_float(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="ignore")
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if type(value) in (str, int, bool):
        return value
    return None


def _gps_time_string(value: Any) -> str | None:
    """EXIF ``GPSTimeStamp`` — an ``(hours, minutes, seconds)`` tuple of rationals — as ``HH:MM:SS`` (UTC)."""
    if not isinstance(value, tuple | list) or len(value) != 3:
        return None
    parts = [_rational_to_float(part) for part in value]
    if any(part is None or part < 0 for part in parts):
        return None
    hours, minutes, seconds = (int(part) for part in parts)
    if hours > 23 or minutes > 59 or seconds > 60:
        return None
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


class MetadataExtractor:
    """Handles extraction of metadata from images."""

    @staticmethod
    def extract_image_metadata(pil_image: Image.Image) -> dict[str, Any]:
        """
        Extract metadata from an image in order of preference.

        Args:
            pil_image: PIL Image object

        Returns:
            dict: Extracted metadata or empty dict if none found
        """

        def _json_from_chunk(key: str):
            return lambda img: json.loads(_normalize_text_chunk(img.info[key]))

        # Define metadata extraction strategies in order of preference
        metadata_extractors = [
            ("invokeai_metadata", _json_from_chunk("invokeai_metadata")),
            ("Sd-metadata", _json_from_chunk("Sd-metadata")),
            ("sd-metadata", _json_from_chunk("sd-metadata")),
            ("exif", ExifExtractor.extract_exif_metadata),
        ]

        for key, extractor in metadata_extractors:
            if key in pil_image.info:
                try:
                    return extractor(pil_image)
                except Exception as e:
                    logger.warning("Failed to parse %s metadata: %s", key, e)
                    continue

        return {}  # No metadata available

    @staticmethod
    def extract_video_metadata(video_path: Path) -> dict[str, Any]:
        """The InvokeAI generation record for a video, or ``{}``.

        The video counterpart of :meth:`extract_image_metadata`: InvokeAI 7
        writes the same ``invokeai_metadata`` JSON a generated PNG carries as
        a text chunk into a generated MP4 as keyed metadata, so both return
        the same flat record and everything downstream is media-agnostic.

        Two sources, in InvokeAI's own reading order: the MP4's keyed
        metadata first, then the JSON sidecar. The sidecar covers videos
        generated before InvokeAI 7 embedded anything, and also the modern
        case where the embedding remux failed and InvokeAI fell back to
        writing one. Looking in the file first means an InvokeAI 7 video
        costs no sidecar lookup at all.

        Precedence is on the *record*, not on the source: a file carrying an
        empty record falls through to the sidecar, because "the MP4 says
        nothing" and "the MP4 has no tag" are worth the same and the sidecar
        may still have something to show.

        Only the record is read, not the workflow or graph: PhotoMapAI
        renders neither, and skipping them keeps the MP4 read to the few KiB
        of the record rather than the few hundred KiB of a graph.

        Returns ``{}`` for every failure — no tags and no sidecar, a
        non-InvokeAI video, an unreadable file, a payload that is not JSON,
        or JSON that is not an object. The caller indexes the video either
        way; metadata is never worth failing an index over.
        """
        return MetadataExtractor._embedded_video_metadata(
            video_path
        ) or read_sidecar_metadata(video_path)

    @staticmethod
    def _embedded_video_metadata(video_path: Path) -> dict[str, Any]:
        """The record in the MP4's own keyed metadata, or ``{}``."""
        try:
            tags = read_mp4_tags(video_path, keys=(INVOKEAI_METADATA_KEY,))
        except OSError as e:
            logger.debug("Could not read embedded metadata from %s: %s", video_path, e)
            return {}
        raw = tags.get(INVOKEAI_METADATA_KEY)
        if not raw:
            return {}
        try:
            record = json.loads(raw)
        except ValueError as e:
            logger.warning("Embedded metadata in %s is not valid JSON: %s", video_path, e)
            return {}
        if not isinstance(record, dict):
            logger.warning(
                "Embedded metadata in %s is a %s, not an object",
                video_path,
                type(record).__name__,
            )
            return {}
        return record


class ExifExtractor:
    """Handles EXIF data extraction and processing."""

    @staticmethod
    def extract_exif_metadata(pil_image: Image.Image) -> dict[str, Any]:
        """Extract and format EXIF metadata from an image."""
        exif_data = pil_image.getexif()
        exif_dict = {}

        # First get the base exif tags
        for k, v in exif_data.items():
            tag_name = ExifTags.TAGS.get(k, f"UnknownTag_{k}")
            v = _exif_scalar(v)
            if v is not None:
                exif_dict[tag_name] = v

        # Now get the tags in ExifTags.IFD with special GPS handling
        for ifd_id in ExifTags.IFD:
            # IFD1 describes the embedded thumbnail, not the photo. It reuses
            # the main image's tag numbers (Orientation, ImageWidth,
            # XResolution…), so flattening it into this dict would let the
            # thumbnail's values overwrite the photo's.
            if ifd_id == ExifTags.IFD.IFD1:
                continue
            try:
                ifd = exif_data.get_ifd(ifd_id)
                if not ifd:
                    continue

                if ifd_id == ExifTags.IFD.GPSInfo:
                    # Special handling for GPS data
                    gps_data = GPSExtractor.extract_gps_data(ifd)
                    exif_dict.update(gps_data)
                else:
                    # Handle other IFDs normally
                    for k, v in ifd.items():
                        tag_name = ExifTags.TAGS.get(k, f"Unknown_{ifd_id.name}_{k}")
                        v = _exif_scalar(v)
                        if v is not None:
                            exif_dict[tag_name] = v

            except (KeyError, OSError, AttributeError):
                continue
            except Exception as e:
                logger.warning("Unexpected error reading IFD %s: %s", ifd_id.name, e)
                continue

        return exif_dict


class GPSExtractor:
    """Handles GPS coordinate extraction and conversion."""

    @staticmethod
    def extract_gps_data(gps_ifd) -> dict[str, Any]:
        """Extract and convert GPS data to decimal degrees."""
        gps_dict = {}

        try:
            # Get GPS tags with proper names
            for k, v in gps_ifd.items():
                tag_name = ExifTags.GPSTAGS.get(k, f"GPSTag_{k}")
                gps_dict[tag_name] = v

            # Convert GPS coordinates to decimal degrees if available
            lat = gps_dict.get('GPSLatitude')
            lat_ref = gps_dict.get('GPSLatitudeRef')
            lon = gps_dict.get('GPSLongitude')
            lon_ref = gps_dict.get('GPSLongitudeRef')

            if lat and lat_ref:
                decimal_lat = GPSExtractor._convert_gps_coord(lat, lat_ref)
                if decimal_lat is not None:
                    gps_dict['GPSLatitudeDecimal'] = decimal_lat

            if lon and lon_ref:
                decimal_lon = GPSExtractor._convert_gps_coord(lon, lon_ref)
                if decimal_lon is not None:
                    gps_dict['GPSLongitudeDecimal'] = decimal_lon

            # Keep only JSON-safe scalars; rationals (GPSAltitude) become floats.
            filtered_gps = {}
            for key, value in gps_dict.items():
                value = _exif_scalar(value)
                if value is not None:
                    filtered_gps[key] = value

            # GPSAltitudeRef 1 means the altitude is below sea level. Pillow
            # gives it as b"\x01" or 1 depending on how the file wrote it.
            altitude = filtered_gps.get("GPSAltitude")
            if isinstance(altitude, int | float) and gps_dict.get("GPSAltitudeRef") in (1, b"\x01"):
                filtered_gps["GPSAltitude"] = -abs(altitude)

            gps_time = _gps_time_string(gps_dict.get("GPSTimeStamp"))
            if gps_time is not None:
                filtered_gps["GPSTimeStamp"] = gps_time

            return filtered_gps

        except Exception as e:
            logger.warning("Failed to extract GPS data: %s", e)
            return {}

    @staticmethod
    def _convert_gps_coord(coord_tuple, ref) -> float | None:
        """Convert GPS coordinate from degrees/minutes/seconds to decimal degrees."""
        try:
            if not coord_tuple or len(coord_tuple) != 3:
                return None

            degrees, minutes, seconds = coord_tuple

            # Convert to float if they're fractions
            if hasattr(degrees, 'numerator'):
                degrees = float(degrees.numerator) / float(degrees.denominator)
            if hasattr(minutes, 'numerator'):
                minutes = float(minutes.numerator) / float(minutes.denominator)
            if hasattr(seconds, 'numerator'):
                seconds = float(seconds.numerator) / float(seconds.denominator)

            decimal = float(degrees) + float(minutes)/60 + float(seconds)/3600

            # Apply reference direction
            if ref in ['S', 'W']:
                decimal = -decimal

            return decimal

        except Exception as e:
            logger.warning("Failed to convert GPS coordinate %r: %s", coord_tuple, e)
            return None
