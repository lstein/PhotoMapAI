"""Tests for the top-level metadata-formatting dispatcher.

The interesting cases here aren't the renderers themselves (those are covered
in ``test_invoke_metadata.py``) but the orchestration: deciding which renderer
to call and conditionally appending the standalone "Use as Ref Image" button
to the non-Invoke paths whenever an InvokeAI backend is configured.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.responses import JSONResponse

from photomap.backend.config import get_config_manager
from photomap.backend.metadata_formatting import format_metadata
from photomap.backend.metadata_modules import format_duration, format_fps
from photomap.backend.video import VIDEO_METADATA_KEY


@pytest.fixture
def clear_invokeai_config():
    manager = get_config_manager()
    manager.set_invokeai_settings(url=None, username=None, password=None)
    yield
    manager.set_invokeai_settings(url=None, username=None, password=None)


@pytest.fixture
def with_invokeai_url(clear_invokeai_config):
    manager = get_config_manager()
    manager.set_invokeai_settings(url="http://localhost:9090")
    yield "http://localhost:9090"
    manager.set_invokeai_settings(url=None, username=None, password=None)


def _filepath() -> Path:
    return Path("/tmp/example.png")


class TestNoMetadata:
    def test_renders_placeholder_without_invokeai(self, clear_invokeai_config):
        result = format_metadata(_filepath(), {}, 0, 1)
        assert "No metadata available" in result.description
        assert "invoke-recall-controls" not in result.description

    def test_appends_use_ref_button_when_invokeai_configured(self, with_invokeai_url):
        result = format_metadata(_filepath(), {}, 0, 1)
        assert "No metadata available" in result.description
        assert 'data-recall-mode="use_ref"' in result.description
        # No Recall/Remix without parameters to recall.
        assert 'data-recall-mode="recall"' not in result.description
        assert 'data-recall-mode="remix"' not in result.description


class TestExifMetadata:
    EXIF = {"Make": "Canon", "Model": "EOS R5", "FNumber": 2.8}

    def test_no_button_without_invokeai(self, clear_invokeai_config):
        result = format_metadata(_filepath(), self.EXIF, 0, 1)
        assert "Canon" in result.description
        assert "invoke-recall-controls" not in result.description

    def test_use_ref_button_added_when_invokeai_configured(self, with_invokeai_url):
        result = format_metadata(_filepath(), self.EXIF, 0, 1)
        assert "Canon" in result.description
        assert 'data-recall-mode="use_ref"' in result.description
        assert 'data-recall-mode="recall"' not in result.description
        assert 'data-recall-mode="remix"' not in result.description
        # Any image can go to either InvokeAI tab.
        assert 'class="invoke-ref-target-select"' in result.description


class TestExifFieldRendering:
    """Verify individual EXIF fields render with expected labels and formatting."""

    def test_datetime_original_rendered_with_date_taken_label(self, clear_invokeai_config):
        metadata = {"DateTimeOriginal": "2021:08:28 13:40:19"}
        result = format_metadata(_filepath(), metadata, 0, 1)
        assert "Date Taken" in result.description
        assert "2021:08:28 13:40:19" in result.description

    def test_orientation_rendered_as_human_readable(self, clear_invokeai_config):
        result = format_metadata(_filepath(), {"Orientation": 1}, 0, 1)
        assert "Orientation" in result.description
        assert "Normal" in result.description

        result = format_metadata(_filepath(), {"Orientation": 6}, 0, 1)
        assert "Rotated 90° CW" in result.description

    def test_exif_image_dimensions_share_one_size_row(self, clear_invokeai_config):
        metadata = {"ExifImageWidth": 2048, "ExifImageHeight": 1536}
        result = format_metadata(_filepath(), metadata, 0, 1)
        assert "<th>Size</th><td>2048 × 1536 pixels</td>" in result.description
        assert "<th>Width</th>" not in result.description
        assert "<th>Height</th>" not in result.description

    def test_lone_dimension_keeps_its_own_label(self, clear_invokeai_config):
        result = format_metadata(_filepath(), {"ExifImageWidth": 2048}, 0, 1)
        assert "<th>Width</th><td>2048 pixels</td>" in result.description

    def test_image_and_exif_image_dimensions_dedupe(self, clear_invokeai_config):
        # ImageWidth wins over ExifImageWidth because it comes first.
        metadata = {"ImageWidth": 4000, "ExifImageWidth": 2048, "ImageLength": 3000}
        result = format_metadata(_filepath(), metadata, 0, 1)
        assert result.description.count("<th>Size</th>") == 1
        assert "4000 × 3000 pixels" in result.description
        assert "2048" not in result.description


class TestExifRowMerging:
    """Related EXIF fields share a row to keep the drawer short."""

    def test_camera_make_and_model_share_a_row(self, clear_invokeai_config):
        result = format_metadata(_filepath(), {"Make": "Nikon", "Model": "LS-5000"}, 0, 1)
        assert "<th>Camera</th><td>Nikon LS-5000</td>" in result.description
        assert "Camera Make" not in result.description

    @pytest.mark.parametrize(
        ("make", "model"),
        [("Canon", "Canon EOS R5"), ("NIKON CORPORATION", "NIKON D90"), ("Eastman Kodak Company", "KODAK EASYSHARE")],
    )
    def test_brand_repeated_in_model_is_not_doubled(self, clear_invokeai_config, make, model):
        result = format_metadata(_filepath(), {"Make": make, "Model": model}, 0, 1)
        assert f"<th>Camera</th><td>{model}</td>" in result.description

    def test_brand_match_is_whole_word(self, clear_invokeai_config):
        result = format_metadata(_filepath(), {"Make": "LG Electronics", "Model": "LGE-Nexus"}, 0, 1)
        assert "<th>Camera</th><td>LG Electronics LGE-Nexus</td>" in result.description

    def test_exposure_settings_share_a_row(self, clear_invokeai_config):
        metadata = {"FNumber": 2.8, "ExposureTime": 0.004, "ISOSpeedRatings": 200, "FocalLength": 50}
        result = format_metadata(_filepath(), metadata, 0, 1)
        assert "<th>Exposure</th><td>f/2.8 · 1/250s · ISO 200 · 50mm</td>" in result.description
        assert result.description.count("<tr>") == 1

    def test_extracted_float_exposure_settings_read_cleanly(self, clear_invokeai_config):
        # What extraction now stores for IFDRational values (#437).
        metadata = {"FNumber": 2.8, "ExposureTime": 1 / 60, "ISOSpeedRatings": 100, "FocalLength": 50.0}
        result = format_metadata(_filepath(), metadata, 0, 1)
        assert "<th>Exposure</th><td>f/2.8 · 1/60s · ISO 100 · 50mm</td>" in result.description

    @pytest.mark.parametrize(
        ("exposure", "shown"),
        [
            (0.8, "0.8s"),
            (0.6, "0.6s"),
            (10 / 13, "0.77s"),
            (0.5, "1/2s"),
            (1 / 3, "1/3s"),
            (1 / 600, "1/600s"),
            (0.3, "0.3s"),
            (2.5, "2.5s"),
            (30, "30s"),
        ],
    )
    def test_exposure_time_is_never_misrounded(self, clear_invokeai_config, exposure, shown):
        result = format_metadata(_filepath(), {"ExposureTime": exposure}, 0, 1)
        assert f"<th>Exposure</th><td>{shown}</td>" in result.description

    def test_long_rational_focal_length_is_rounded(self, clear_invokeai_config):
        result = format_metadata(_filepath(), {"FocalLength": 173 / 32, "FNumber": 2.79999}, 0, 1)
        assert "<th>Exposure</th><td>f/2.8 · 5.4mm</td>" in result.description

    def test_zero_exposure_time_does_not_crash(self, clear_invokeai_config):
        result = format_metadata(_filepath(), {"ExposureTime": 0.0}, 0, 1)
        assert "<th>Exposure</th><td>0s</td>" in result.description

    def test_gps_altitude_and_time_rendered(self, clear_invokeai_config):
        metadata = {
            "GPSLatitudeDecimal": 40.5,
            "GPSLongitudeDecimal": -74.01,
            "GPSAltitude": 123.4,
            "GPSTimeStamp": "14:05:09",
        }
        result = format_metadata(_filepath(), metadata, 0, 1)
        assert "123.4m" in result.description
        assert "<th>GPS Time</th><td>14:05:09</td>" in result.description

    def test_identical_datetime_is_not_repeated(self, clear_invokeai_config):
        stamp = "2021:08:28 13:40:19"
        result = format_metadata(_filepath(), {"DateTimeOriginal": stamp, "DateTime": stamp}, 0, 1)
        assert result.description.count(stamp) == 1
        assert "Date/Time" not in result.description

    def test_differing_datetime_is_kept(self, clear_invokeai_config):
        metadata = {"DateTimeOriginal": "2021:08:28 13:40:19", "DateTime": "2022:01:01 00:00:00"}
        result = format_metadata(_filepath(), metadata, 0, 1)
        assert "Date Taken" in result.description
        assert "<th>Date/Time</th><td>2022:01:01 00:00:00</td>" in result.description

    def test_gps_coordinates_share_a_row(self, clear_invokeai_config):
        metadata = {"GPSLatitudeDecimal": 40.5, "GPSLongitudeDecimal": -74.25, "GPSAltitude": 12}
        result = format_metadata(_filepath(), metadata, 0, 1)
        assert "<th>GPS</th><td>40.500000°, -74.250000°, 12m</td>" in result.description

    def test_lone_gps_coordinate_keeps_its_label(self, clear_invokeai_config):
        result = format_metadata(_filepath(), {"GPSLatitudeDecimal": 40.5}, 0, 1)
        assert "<th>GPS Latitude</th><td>40.500000°</td>" in result.description
        assert "<th>GPS</th>" not in result.description

    def test_no_empty_location_column_without_gps(self, clear_invokeai_config):
        result = format_metadata(_filepath(), {"Make": "Nikon"}, 0, 1)
        assert "gps-info" not in result.description

    def test_exif_values_are_escaped(self, clear_invokeai_config):
        result = format_metadata(_filepath(), {"Make": "<b>x</b>", "Software": "<i>y</i>"}, 0, 1)
        assert "<b>" not in result.description
        assert "<i>y" not in result.description


class TestInvokeMetadata:
    INVOKE = {
        "metadata_version": 3,
        "app_version": "3.5.0",
        "positive_prompt": "anything",
        "seed": 1,
        "model": {"model_name": "m"},
    }

    def test_no_buttons_without_invokeai(self, clear_invokeai_config):
        result = format_metadata(_filepath(), self.INVOKE, 0, 1)
        assert "anything" in result.description
        assert "invoke-recall-controls" not in result.description

    def test_full_recall_group_when_invokeai_configured(self, with_invokeai_url):
        result = format_metadata(_filepath(), self.INVOKE, 0, 1)
        assert 'data-recall-mode="recall"' in result.description
        assert 'data-recall-mode="remix"' in result.description
        assert 'data-recall-mode="use_ref"' in result.description
        # The use_ref button should be inside the same control group as the
        # recall buttons (one container, three buttons), not a duplicate
        # standalone container appended afterwards.
        assert result.description.count('class="invoke-recall-controls"') == 1

    def test_send_and_append_share_a_row_with_the_tab_choice_above_remix_and_recall(
        self, with_invokeai_url
    ):
        description = format_metadata(_filepath(), self.INVOKE, 0, 1).description
        rows = description.split('<div class="invoke-recall-buttons">')[1:]

        assert len(rows) == 2
        assert 'data-recall-mode="use_ref"' in rows[0]
        assert 'data-recall-mode="append_ref"' in rows[0]
        assert 'class="invoke-ref-target-select"' in rows[0]
        assert '<option value="image">image generation</option>' in rows[0]
        assert '<option value="video">video generation</option>' in rows[0]
        assert 'data-recall-mode="remix"' in rows[1]
        assert 'data-recall-mode="recall"' in rows[1]


class TestVideoMetadata:
    """Videos get a Video panel, keep any EXIF, and never get the ref button."""

    VIDEO_INFO = {
        "duration": 125.0,
        "fps": 29.97,
        "width": 1920,
        "height": 1080,
        "codec": "h264",
        "container": "mov,mp4,m4a,3gp,3g2,mj2",
        "playable": True,
    }

    def _metadata(self, **extra):
        return {VIDEO_METADATA_KEY: dict(self.VIDEO_INFO), **extra}

    def _video_path(self) -> Path:
        return Path("/tmp/example.mp4")

    def test_marks_the_slide_as_video(self, clear_invokeai_config):
        result = format_metadata(self._video_path(), self._metadata(), 0, 1)
        assert result.media_type == "video"
        assert result.video_info["codec"] == "h264"

    def test_renders_the_video_panel(self, clear_invokeai_config):
        result = format_metadata(self._video_path(), self._metadata(), 0, 1)
        assert "🎬 Video" in result.description
        assert "<th>Duration</th>" in result.description
        assert "2:05" in result.description  # 125s
        assert "29.97 fps" in result.description
        assert "1920 × 1080" in result.description
        assert "h264" in result.description

    def test_keeps_the_exif_panel_alongside(self, clear_invokeai_config):
        """Phone videos carry a creation date and GPS worth showing."""
        result = format_metadata(
            self._video_path(),
            self._metadata(Make="Pixel", DateTimeOriginal="2021:08:28 13:40:19"),
            0,
            1,
        )
        assert "🎬 Video" in result.description
        assert "Pixel" in result.description
        assert "Date Taken" in result.description

    def test_never_offers_the_image_use_ref_button(self, with_invokeai_url):
        """Send Image uploads the file to InvokeAI as a reference *image*.

        Handing it an .mkv is a live bug, so videos get the video group
        (Initial Video / Ref Video) instead — and no Recall/Remix, which need
        an InvokeAI video generation record.
        """
        result = format_metadata(self._video_path(), self._metadata(), 0, 1)
        assert 'data-recall-mode="use_ref"' not in result.description
        assert 'data-recall-mode="append_ref"' not in result.description
        assert "invoke-video-controls" in result.description
        assert 'data-recall-mode="video_initial"' in result.description
        assert 'data-recall-mode="video_ref"' in result.description
        assert 'data-recall-mode="video_recall"' not in result.description
        assert 'data-recall-mode="video_remix"' not in result.description

    def test_no_video_buttons_without_invokeai(self, clear_invokeai_config):
        result = format_metadata(self._video_path(), self._metadata(), 0, 1)
        assert "invoke-recall-controls" not in result.description

    def test_renders_without_any_probe_details(self, clear_invokeai_config):
        """A video whose banner could not be parsed still renders sensibly."""
        result = format_metadata(self._video_path(), {VIDEO_METADATA_KEY: {}}, 0, 1)
        assert result.media_type == "video"
        assert "No video details available" in result.description

    def test_renders_when_metadata_is_entirely_absent(self, clear_invokeai_config):
        result = format_metadata(self._video_path(), {}, 0, 1)
        assert result.media_type == "video"
        assert "🎬 Video" in result.description

    def test_escapes_hostile_probe_values(self, clear_invokeai_config):
        hostile = {VIDEO_METADATA_KEY: {"codec": "<script>alert(1)</script>"}}
        result = format_metadata(self._video_path(), hostile, 0, 1)
        assert "<script>" not in result.description
        assert "&lt;script&gt;" in result.description

    def test_flags_containers_browsers_cannot_play(self, clear_invokeai_config):
        info = dict(self.VIDEO_INFO, playable=False)
        result = format_metadata(
            Path("/tmp/example.avi"), {VIDEO_METADATA_KEY: info}, 0, 1
        )
        assert "Not supported by most browsers" in result.description


class TestGeneratedVideoMetadata:
    """An InvokeAI-generated video gets the Invoke panel under the probe panel.

    The indexer stores the record it lifted out of the MP4 flat in the same
    metadata dict, exactly as a generated PNG's record is stored, so the
    dispatcher's job here is to notice it and route to the Invoke renderer
    instead of the EXIF one.
    """

    VIDEO_INFO = {
        "duration": 5.0,
        "fps": 16.0,
        "width": 832,
        "height": 480,
        "codec": "h264",
        "container": "mov,mp4,m4a,3gp,3g2,mj2",
        "playable": True,
    }

    RECORD = {
        "metadata_version": "1.0.0",
        "app_version": "7.0.0",
        "generation_mode": "wan_i2v",
        "positive_prompt": "a paper boat crossing a puddle",
        "seed": 99,
        "num_frames": 81,
        "fps": 16,
        "first_frame_image": {"image_name": "first.png"},
        "model": {"name": "Wan 2.2 I2V A14B", "base": "wan", "type": "main"},
    }

    def _metadata(self, **extra):
        return {VIDEO_METADATA_KEY: dict(self.VIDEO_INFO), **self.RECORD, **extra}

    def _video_path(self) -> Path:
        return Path("/tmp/generated.mp4")

    def test_both_panels_are_rendered(self, clear_invokeai_config):
        """The probe panel describes the file; the Invoke panel describes the
        generation. They are two sources and both are worth showing."""
        result = format_metadata(self._video_path(), self._metadata(), 0, 1)

        assert "🎬 Video" in result.description
        assert "<th>Codec</th>" in result.description
        assert "a paper boat crossing a puddle" in result.description
        assert "<th>Mode</th><td>wan_i2v</td>" in result.description
        assert "<th>Frames</th><td>81</td>" in result.description

    def test_the_probe_dict_is_not_rendered_as_a_generation_field(
        self, clear_invokeai_config
    ):
        """Our reserved key rides in the same dict and must stay out of it."""
        result = format_metadata(self._video_path(), self._metadata(), 0, 1)

        assert VIDEO_METADATA_KEY not in result.description

    def test_the_record_is_not_also_dumped_through_the_exif_renderer(
        self, clear_invokeai_config
    ):
        """The record *is* the non-probe metadata here, so the EXIF path
        would render it a second time as raw ``key``/``value`` rows."""
        result = format_metadata(self._video_path(), self._metadata(), 0, 1)

        assert "<th>generation_mode</th>" not in result.description
        assert "<th>num_frames</th>" not in result.description
        assert result.description.count("a paper boat crossing a puddle") == 1

    def test_keyframes_are_offered_for_thumbnailing(self, clear_invokeai_config):
        result = format_metadata(self._video_path(), self._metadata(), 0, 1)

        assert result.reference_images == ["first.png"]

    def test_video_recall_buttons_with_invokeai_configured(self, with_invokeai_url):
        """A generated video gets the whole video group, and none of the
        image buttons: those post an image-generation payload or upload the
        file as a reference *image*."""
        result = format_metadata(self._video_path(), self._metadata(), 0, 1)

        for mode in ("video_initial", "video_ref", "video_remix", "video_recall"):
            assert f'data-recall-mode="{mode}"' in result.description
        for mode in ("use_ref", "append_ref", "remix", "recall"):
            assert f'data-recall-mode="{mode}"' not in result.description
        assert "invoke-ref-target-select" not in result.description
        # Exactly one controls table: the Invoke panel must not add its own.
        assert result.description.count("invoke-recall-controls") == 1

    def test_no_buttons_without_invokeai(self, clear_invokeai_config):
        result = format_metadata(self._video_path(), self._metadata(), 0, 1)
        assert "data-recall-mode" not in result.description

    def test_a_phone_video_still_gets_the_exif_panel(self, clear_invokeai_config):
        """Routing to the Invoke renderer must be conditional, not the rule."""
        result = format_metadata(
            self._video_path(),
            {VIDEO_METADATA_KEY: dict(self.VIDEO_INFO), "Make": "Pixel"},
            0,
            1,
        )

        assert "Pixel" in result.description
        assert "<th>Mode</th>" not in result.description

    def test_the_slide_is_still_marked_as_a_video(self, clear_invokeai_config):
        """The Invoke branch must not cost the drawer its player."""
        result = format_metadata(self._video_path(), self._metadata(), 0, 1)

        assert result.media_type == "video"
        assert result.video_info["codec"] == "h264"


class TestVideoDurationAndFpsFormatting:
    @pytest.mark.parametrize(
        "seconds, expected",
        [
            (0, "0:00"),
            (7.4, "0:07"),
            (65, "1:05"),
            (125.0, "2:05"),
            (3725, "1:02:05"),
            (None, "Unknown"),
            (-5, "Unknown"),
            ("nonsense", "Unknown"),
            # round(inf) raises OverflowError, which is neither TypeError nor
            # ValueError — the guard has to cover the conversion too.
            (float("inf"), "Unknown"),
            (float("nan"), "Unknown"),
        ],
    )
    def test_format_duration(self, seconds, expected):
        assert format_duration(seconds) == expected

    @pytest.mark.parametrize(
        "fps, expected",
        [
            (30, "30 fps"),
            (30.0, "30 fps"),
            (29.97, "29.97 fps"),
            (None, "Unknown"),
            (0, "Unknown"),
            ("nonsense", "Unknown"),
            (float("inf"), "Unknown"),
            (float("nan"), "Unknown"),
        ],
    )
    def test_format_fps(self, fps, expected):
        assert format_fps(fps) == expected


class TestVideoMetadataAgainstBadProbeData:
    """The probe dict comes from parsing ffmpeg's stderr, so it can hold
    anything. A bad value must cost one row, never the response."""

    def _path(self) -> Path:
        return Path("/tmp/example.mp4")

    @pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
    def test_non_finite_numbers_are_dropped_rather_than_rendered(
        self, bad, clear_invokeai_config
    ):
        """Reachable: the banner's numeric patterns match arbitrarily long
        digit runs, and float("9" * 400) is inf with no exception at all.

        Sanitizing drops the field outright, so no row appears — better than
        an "Unknown" row, which would imply the probe reported something.
        """
        result = format_metadata(
            self._path(),
            {VIDEO_METADATA_KEY: {"duration": bad, "fps": bad, "codec": "h264"}},
            0,
            1,
        )
        assert "Duration" not in result.description
        assert "Frame Rate" not in result.description
        assert "h264" in result.description

    def test_non_finite_numbers_are_dropped_from_the_response_model(
        self, clear_invokeai_config
    ):
        """A second, independent failure site from the formatters.

        Starlette serializes with allow_nan=False, so an inf on the response
        model 500s the request even when every formatter handles it.
        """
        result = format_metadata(
            self._path(),
            {VIDEO_METADATA_KEY: {"duration": float("inf"), "codec": "h264"}},
            0,
            1,
        )
        assert "duration" not in result.video_info
        assert result.video_info["codec"] == "h264"
        JSONResponse({"video_info": result.video_info})  # must not raise

    def test_a_non_dict_probe_value_does_not_crash(self, clear_invokeai_config):
        """An older or hand-edited index can hold a JSON string here."""
        result = format_metadata(
            self._path(), {VIDEO_METADATA_KEY: '{"codec": "h264"}'}, 0, 1
        )
        assert result.media_type == "video"
        assert result.video_info is None

    def test_an_unparseable_resolution_drops_only_that_row(
        self, clear_invokeai_config
    ):
        result = format_metadata(
            self._path(),
            {VIDEO_METADATA_KEY: {"width": "1920.0", "height": "1080", "codec": "h264"}},
            0,
            1,
        )
        assert "Resolution" not in result.description
        assert "h264" in result.description

    def test_the_response_model_does_not_alias_the_index_cache(
        self, clear_invokeai_config
    ):
        """The dict handed in belongs to the lru_cached npz view."""
        source = {VIDEO_METADATA_KEY: {"codec": "h264"}}
        result = format_metadata(self._path(), source, 0, 1)
        assert result.video_info is not source[VIDEO_METADATA_KEY]

    def test_the_panel_uses_a_class_the_drawer_actually_styles(
        self, clear_invokeai_config
    ):
        """metadata-drawer.css targets `.exif-metadata table`, nothing else.

        A bare `video-metadata` wrapper matched no rule in any stylesheet, so
        the table rendered with no borders, padding or width — and since the
        indexer writes only the video dict, this panel is normally the only
        panel, so nothing else pulled the styling in.
        """
        result = format_metadata(
            self._path(), {VIDEO_METADATA_KEY: {"codec": "h264"}}, 0, 1
        )
        assert "exif-metadata" in result.description
