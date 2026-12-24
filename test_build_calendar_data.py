import json
import re
import subprocess
import tempfile
import unittest
from datetime import date
from pathlib import Path

import build_calendar_data
from build_calendar_data import _add_placeholders, _is_buffer_block, _is_preparation_time

REPO_ROOT = Path(__file__).resolve().parent


class PlaceholderPropertiesTest(unittest.TestCase):
    def test_missing_placeholder_is_added_with_no_events(self):
        properties = [{"name": "59 Oak Lane", "events": [{"uid": "a"}]}]

        result = _add_placeholders(properties, ["18 Coopers Vantage"])

        self.assertEqual(
            [prop["name"] for prop in result],
            ["59 Oak Lane", "18 Coopers Vantage"],
        )
        self.assertEqual(result[1]["events"], [])
        self.assertEqual(properties, [{"name": "59 Oak Lane", "events": [{"uid": "a"}]}])

    def test_placeholder_does_not_replace_a_live_feed(self):
        properties = [{"name": "18 Coopers Vantage", "events": [{"uid": "a"}]}]

        result = _add_placeholders(properties, ["18 Coopers Vantage"])

        self.assertEqual(result, properties)


class PreparationTimeTest(unittest.TestCase):
    def test_plain_and_masked_preparation_time_are_buffers(self):
        self.assertTrue(_is_preparation_time("Preparation Time"))
        self.assertTrue(_is_preparation_time("P********** T***"))

    def test_guest_stays_and_owner_blocks_are_not_buffers(self):
        self.assertFalse(_is_preparation_time("Closed Period"))
        self.assertFalse(_is_preparation_time("Not Available"))
        self.assertFalse(_is_preparation_time("J*** S****"))
        self.assertFalse(_is_preparation_time("P******* T**"))


class MinimumStayTest(unittest.TestCase):
    def test_one_night_booking_is_a_buffer(self):
        self.assertTrue(_is_buffer_block("Not Available", date(2026, 9, 15), date(2026, 9, 16)))
        self.assertTrue(_is_buffer_block("J*** S****", date(2026, 10, 4), date(2026, 10, 5)))

    def test_two_night_stay_and_one_night_owner_block_stay(self):
        self.assertFalse(_is_buffer_block("J*** S****", date(2026, 10, 2), date(2026, 10, 4)))
        self.assertFalse(_is_buffer_block("Closed Period", date(2026, 4, 12), date(2026, 4, 13)))


class CalendarEmbedBundleTest(unittest.TestCase):
    def test_stale_embed_json_fallback_is_retired(self):
        retired = REPO_ROOT / "calendar_embed" / "calendar_data.json"
        self.assertFalse(retired.exists())
        self.assertFalse(retired.is_symlink())

    def test_app_js_uses_live_window_data_without_stale_json_fallback(self):
        app_js = (REPO_ROOT / "calendar_embed" / "app.js").read_text(encoding="utf-8")
        self.assertIn("window.__CALENDAR_DATA__", app_js)
        self.assertNotIn("calendar_data.json", app_js)

    def test_pages_workflow_guards_against_stale_embed_json(self):
        workflow = (REPO_ROOT / ".github" / "workflows" / "pages.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("test -s calendar_embed/calendar_data.js", workflow)
        self.assertIn(
            "test ! -e calendar_embed/calendar_data.json && test ! -L calendar_embed/calendar_data.json",
            workflow,
        )
        with tempfile.TemporaryDirectory() as tmp:
            embed = Path(tmp) / "calendar_embed"
            embed.mkdir()
            dangling = embed / "calendar_data.json"
            dangling.symlink_to("nonexistent_target.json")
            res = subprocess.run(
                [
                    "sh",
                    "-c",
                    "test ! -e calendar_embed/calendar_data.json && test ! -L calendar_embed/calendar_data.json",
                ],
                cwd=tmp,
                check=False,
            )
            self.assertNotEqual(res.returncode, 0)

    def test_root_json_and_embed_js_rosters_match_and_match_builder_defaults(self):
        self.assertEqual(build_calendar_data.OUTPUT_JSON, "calendar_data.json")
        self.assertEqual(build_calendar_data.OUTPUT_JS, "calendar_embed/calendar_data.js")
        root_data = json.loads((REPO_ROOT / "calendar_data.json").read_text(encoding="utf-8"))
        js_text = (REPO_ROOT / "calendar_embed" / "calendar_data.js").read_text(
            encoding="utf-8"
        )
        match = re.fullmatch(
            r"\s*window\.__CALENDAR_DATA__\s*=\s*(\{.*\})\s*;\s*",
            js_text,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(match)
        js_data = json.loads(match.group(1))
        root_names = [prop["name"] for prop in root_data["properties"]]
        js_names = [prop["name"] for prop in js_data["properties"]]
        self.assertEqual(js_names, root_names)
        self.assertEqual(len(root_names), 10)
        self.assertNotIn("327 Crawfords Edge", root_names)
        self.assertNotIn("61 Bear Run", root_names)


if __name__ == "__main__":
    unittest.main()
