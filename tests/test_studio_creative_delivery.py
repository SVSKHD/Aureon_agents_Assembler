"""The creative editor contract, without PostgreSQL, a renderer or any paid AI call."""

from __future__ import annotations

import unittest

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from app.studio import creative_delivery as delivery
from app.studio.documents import Manifest, parse_json
from app.studio.errors import StudioError


class TestEditableDelivery(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest = Manifest.model_validate(dict(
            version=1, brand_id="motiondozze", project_id="ai-test", title="test",
            caption="Caption", native_project="project.json",
            assets=[
                {"id": "final", "path": "final.mp4", "role": "original_video"},
                {"id": "cover", "path": "cover.png", "role": "cover"},
                {"id": "hook-asset", "path": "hook.mp4", "role": "scene"},
                {"id": "explanation-asset", "path": "explanation.mp4", "role": "scene"},
            ],
        ))  # fmt: skip
        self.timeline = delivery.example_timeline("motiondozze", "ai-test")

    def assert_refused(self) -> None:
        with self.assertRaises(StudioError) as ctx:
            delivery.validate_delivery(self.manifest, self.timeline, "Caption")
        self.assertEqual(ctx.exception.code, "creative_delivery_invalid")

    def test_example_matches_editor_schema(self) -> None:
        Draft202012Validator.check_schema(parse_json(delivery.SCHEMA_FILE.read_bytes()))
        delivery.validate_delivery(self.manifest, self.timeline, "Caption")

    def test_flattened_is_not_an_editable_delivery(self) -> None:
        self.manifest.native_project = None
        self.assert_refused()

    def test_missing_cover_is_refused(self) -> None:
        self.manifest.assets = [a for a in self.manifest.assets if a.role != "cover"]
        self.assert_refused()

    def test_empty_caption_is_refused(self) -> None:
        with self.assertRaises(StudioError):
            delivery.validate_delivery(self.manifest, self.timeline, "  ")

    def test_missing_native_editor_fields_are_refused(self) -> None:
        del self.timeline["clips"][0]["transform"]
        self.assert_refused()

    def test_finished_video_as_source_is_refused(self) -> None:
        self.timeline["clips"][0]["assetId"] = "final"
        self.assert_refused()

    def test_uncovered_scene_is_refused(self) -> None:
        self.timeline["clips"] = [c for c in self.timeline["clips"] if c["sceneId"] != "hook"]
        self.assert_refused()

    def test_hidden_layers_do_not_count(self) -> None:
        for clip in self.timeline["clips"]:
            if clip["sceneId"] == "hook":
                clip["hidden"] = True
        self.assert_refused()

    def test_layers_nobody_can_see_do_not_count(self) -> None:
        for change in ({"scale": 0}, {"opacity": 0}, {"scaleX": 0}):
            with self.subTest(change=change):
                self.timeline = delivery.example_timeline("motiondozze", "ai-test")
                for clip in self.timeline["clips"]:
                    clip["transform"].update(change)
                self.assert_refused()
        # A layer that fades in from nothing is visible.
        for clip in self.timeline["clips"]:
            clip["transform"] = {"x": 50, "y": 50, "scale": 1, "rotation": 0, "opacity": 0}
            clip["keyframes"] = [{"frame": 10, "prop": "opacity", "value": 1}]
        delivery.validate_delivery(self.manifest, self.timeline, "Caption")

    def test_blank_text_does_not_count(self) -> None:
        self.timeline["clips"] = [c for c in self.timeline["clips"] if c["track"] == "text"]
        for clip in self.timeline["clips"]:
            clip["text"] = "  "
        self.assert_refused()

    def test_clip_cannot_extend_past_scene(self) -> None:
        self.timeline["clips"][0]["duration"] += 1
        self.assert_refused()

    def test_transition_cannot_extend_past_scene(self) -> None:
        self.timeline["scenes"][1]["transition"] = {"type": "fade", "frames": 451}
        self.assert_refused()

    def test_bad_asset_identity_is_refused(self) -> None:
        self.timeline["clips"][0]["assetId"] = "other-brand"
        with self.assertRaises(StudioError) as ctx:
            delivery.validate_delivery(self.manifest, self.timeline, "Caption")
        self.assertEqual(ctx.exception.code, "missing_asset")

    def test_exact_original_frame_grid(self) -> None:
        facts = {
            "kind": "video", "constantRate": True, "squarePixels": True, "width": 1080,
            "height": 1920, "frames": 900, "fps": "30",
        }  # fmt: skip
        delivery.validate_export_facts(self.timeline, facts)
        for key, value in (
            ("frames", 899),
            ("fps", "25"),
            ("fps", None),
            ("width", 720),
            ("constantRate", False),
            ("squarePixels", False),
            ("kind", "image"),
        ):
            with self.subTest(key=key, value=value):
                changed = {**facts, key: value}
                with self.assertRaises(StudioError):
                    delivery.validate_export_facts(self.timeline, changed)

    def test_sources_must_be_readable_separate_media(self) -> None:
        original = {"id": "final", "sha256": "final"}
        assets = [
            {"id": f"{s}-asset", "sha256": s, "media_type": "video/mp4",
             "meta": {"media": {"kind": "video", "seconds": 15}}}
            for s in ("hook", "explanation")
        ]  # fmt: skip
        delivery.validate_source_facts(self.timeline, assets, original)
        for key, value in (
            ("sha256", "final"),
            ("media_type", "application/octet-stream"),
            ("meta", {}),
            ("meta", {"media": {"kind": "video", "seconds": 5}}),
        ):
            with self.subTest(key=key, value=value):
                altered = [{**assets[0], key: value}, assets[1]]
                with self.assertRaises(StudioError):
                    delivery.validate_source_facts(self.timeline, altered, original)
