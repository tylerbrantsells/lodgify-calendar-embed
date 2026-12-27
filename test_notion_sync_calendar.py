#!/usr/bin/env python3
"""Offline unit tests for notion_sync_calendar.py and refresh_ics.py.

Never touches live Notion API or live network endpoints.
"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

import notion_sync_calendar as nsc
import refresh_ics


def _notion_read_page(
    *,
    page_id="page-1",
    uid="abc1234567890",
    name="RES-abc12345",
    prop_name="59 Oak Lane",
    event_type="Reservation",
    source="Lodgify iCal",
    stay_start="2026-12-27",
    stay_end="2026-12-29",
    checkin="2026-12-27",
    checkout="2026-12-30",
    last_sync="2026-12-26T12:00:00+00:00",
):
    return {
        "id": page_id,
        "properties": {
            "Name": {
                "id": "title",
                "type": "title",
                "title": [{"type": "text", "text": {"content": name}, "plain_text": name}],
            },
            "UID": {
                "id": "uid",
                "type": "rich_text",
                "rich_text": [{"type": "text", "text": {"content": uid}, "plain_text": uid}],
            },
            "Property": {
                "id": "prop",
                "type": "select",
                "select": {"id": "opt-1", "name": prop_name, "color": "blue"},
            },
            "Type": {
                "id": "type",
                "type": "select",
                "select": {"id": "opt-2", "name": event_type, "color": "green"},
            },
            "Stay": {
                "id": "stay",
                "type": "date",
                "date": {"start": stay_start, "end": stay_end},
            },
            "Check-in": {
                "id": "ci",
                "type": "date",
                "date": {"start": checkin, "end": None},
            },
            "Check-out": {
                "id": "co",
                "type": "date",
                "date": {"start": checkout, "end": None},
            },
            "Source": {
                "id": "src",
                "type": "rich_text",
                "rich_text": [{"type": "text", "text": {"content": source}, "plain_text": source}],
            },
            "Last Sync": {
                "id": "sync",
                "type": "date",
                "date": {"start": last_sync, "end": None},
            },
        },
    }


def _sample_ics(uid="lodgify-1", dtstart="20261227", dtend="20261230", summary="Reserved"):
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        f"DTSTART;VALUE=DATE:{dtstart}\r\n"
        f"DTEND;VALUE=DATE:{dtend}\r\n"
        f"SUMMARY:{summary}\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )


class PropertyTextAndDiffTests(unittest.TestCase):
    def test_prop_text_reads_both_notion_read_and_write_payloads(self):
        event = {
            "uid": "deadbeef12345678",
            "property": "59 Oak Lane",
            "dtstart": "20261227",
            "dtend": "20261230",
            "summary": "Reserved",
        }
        desired = nsc._build_page_payload(event, "2026-12-27T17:00:00+00:00")["properties"]
        self.assertEqual(nsc._prop_text(desired, "UID"), "deadbeef12345678")
        self.assertEqual(nsc._prop_text(desired, "Name"), "RES-deadbeef")
        self.assertEqual(nsc._prop_text(desired, "Source"), nsc.SOURCE_LABEL)

        multi = {
            "Source": {
                "rich_text": [
                    {"plain_text": "Lodgify "},
                    {"text": {"content": "iCal"}},
                ]
            }
        }
        self.assertEqual(nsc._prop_text(multi, "Source"), "Lodgify iCal")

    def test_unchanged_multi_night_page_does_not_need_update(self):
        event = {
            "property": "59 Oak Lane",
            "dtstart": "20261227",
            "dtend": "20261230",
            "summary": "Reserved",
        }
        event["uid"] = nsc._stable_uid(event)
        desired = nsc._build_page_payload(event, "2026-12-27T17:00:00+00:00")["properties"]
        page = _notion_read_page(
            uid=event["uid"],
            name=f"RES-{nsc._slug_uid(event['uid'])}",
            prop_name="59 Oak Lane",
            event_type="Reservation",
            stay_start="2026-12-27",
            stay_end="2026-12-29",
            checkin="2026-12-27",
            checkout="2026-12-30",
            last_sync="2026-12-20T01:00:00+00:00",
        )
        self.assertFalse(nsc._page_needs_update(page, desired))

    def test_unchanged_single_night_event_handles_null_or_equal_stay_end_and_timestamps(self):
        event = {
            "property": "111 Eagles",
            "dtstart": "20261227",
            "dtend": "20261228",
            "summary": "Closed Period",
        }
        event["uid"] = nsc._stable_uid(event)
        desired = nsc._build_page_payload(event, "2026-12-27T17:00:00+00:00")["properties"]
        self.assertEqual(desired["Stay"]["date"], {"start": "2026-12-27"})

        for stay_end in (None, "2026-12-27", "2026-12-27T00:00:00.000+00:00"):
            page = _notion_read_page(
                uid=event["uid"],
                name=f"CLOSED-{nsc._slug_uid(event['uid'])}",
                prop_name="111 Eagles",
                event_type="Closed Period",
                stay_start="2026-12-27T00:00:00.000+00:00",
                stay_end=stay_end,
                checkin="2026-12-27T00:00:00.000+00:00",
                checkout="2026-12-28T00:00:00.000+00:00",
            )
            self.assertFalse(nsc._page_needs_update(page, desired))

    def test_real_field_changes_trigger_update(self):
        event = {
            "property": "59 Oak Lane",
            "dtstart": "20261227",
            "dtend": "20261230",
            "summary": "Reserved",
        }
        event["uid"] = nsc._stable_uid(event)
        desired = nsc._build_page_payload(event, "2026-12-27T17:00:00+00:00")["properties"]
        base_kwargs = {
            "uid": event["uid"],
            "name": f"RES-{nsc._slug_uid(event['uid'])}",
            "prop_name": "59 Oak Lane",
            "event_type": "Reservation",
            "stay_start": "2026-12-27",
            "stay_end": "2026-12-29",
            "checkin": "2026-12-27",
            "checkout": "2026-12-30",
        }
        mutations = [
            {"prop_name": "111 Eagles"},
            {"event_type": "Closed Period"},
            {"name": "RES-different"},
            {"source": "Other Source"},
            {"stay_end": "2026-12-30"},
            {"checkin": "2026-12-26"},
            {"checkout": "2026-12-31"},
            {"uid": "other-uid"},
        ]
        for patch in mutations:
            page = _notion_read_page(**{**base_kwargs, **patch})
            self.assertTrue(nsc._page_needs_update(page, desired), msg=f"missed {patch}")


class UpsertPagesTests(unittest.TestCase):
    def test_upsert_skips_unchanged_pages_and_patches_only_real_diffs(self):
        ev1 = {
            "property": "59 Oak Lane",
            "dtstart": "20261227",
            "dtend": "20261230",
            "summary": "Reserved",
        }
        ev1["uid"] = nsc._stable_uid(ev1)

        ev2 = {
            "property": "111 Eagles",
            "dtstart": "20261228",
            "dtend": "20261231",
            "summary": "Reserved",
        }
        ev2["uid"] = nsc._stable_uid(ev2)

        unchanged_page = _notion_read_page(
            page_id="page-unchanged",
            uid=ev1["uid"],
            name=f"RES-{nsc._slug_uid(ev1['uid'])}",
            prop_name="59 Oak Lane",
            stay_start="2026-12-27",
            stay_end="2026-12-29",
            checkin="2026-12-27",
            checkout="2026-12-30",
        )
        drifted_page = _notion_read_page(
            page_id="page-drifted",
            uid=ev2["uid"],
            name=f"RES-{nsc._slug_uid(ev2['uid'])}",
            prop_name="111 Eagles",
            stay_start="2026-12-28",
            stay_end="2026-12-29",  # drifted end date
            checkin="2026-12-28",
            checkout="2026-12-31",
        )
        obsolete_page = _notion_read_page(
            page_id="page-retired",
            uid="retired-uid-1",
            name="RES-retired1",
            prop_name="327 Crawfords Edge",
        )

        with (
            mock.patch.object(
                nsc,
                "_query_database",
                return_value=[unchanged_page, drifted_page, obsolete_page],
            ),
            mock.patch.object(nsc, "_notion_request", return_value={}) as req_mock,
            mock.patch.object(nsc, "ARCHIVE_MISSING", True),
        ):
            created, updated, archived = nsc._upsert_pages("db-1", [ev1, ev2])

        self.assertEqual((created, updated, archived), (0, 1, 1))
        calls = [(c.args[0], c.args[1], c.kwargs.get("payload")) for c in req_mock.call_args_list]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "PATCH")
        self.assertEqual(calls[0][1], "/pages/page-drifted")
        self.assertEqual(calls[1], ("PATCH", "/pages/page-retired", {"archived": True}))

    def test_upsert_makes_zero_writes_when_all_pages_unchanged(self):
        ev = {
            "property": "59 Oak Lane",
            "dtstart": "20261227",
            "dtend": "20261230",
            "summary": "Reserved",
        }
        ev["uid"] = nsc._stable_uid(ev)
        page = _notion_read_page(
            page_id="page-1",
            uid=ev["uid"],
            name=f"RES-{nsc._slug_uid(ev['uid'])}",
            prop_name="59 Oak Lane",
            stay_start="2026-12-27",
            stay_end="2026-12-29",
            checkin="2026-12-27",
            checkout="2026-12-30",
        )
        with (
            mock.patch.object(nsc, "_query_database", return_value=[page]),
            mock.patch.object(nsc, "_notion_request", return_value={}) as req_mock,
        ):
            created, updated, archived = nsc._upsert_pages("db-1", [ev])

        self.assertEqual((created, updated, archived), (0, 0, 0))
        req_mock.assert_not_called()


class ActiveIcsFilteringTests(unittest.TestCase):
    def test_collect_events_filters_to_configured_active_properties_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "59 Oak Lane - availability.ics").write_text(
                _sample_ics(uid="oak-1", dtstart="20261227", dtend="20261229"),
                encoding="utf-8",
            )
            (root / "111 Eagles - availability.ics").write_text(
                _sample_ics(uid="eag-1", dtstart="20261228", dtend="20261230"),
                encoding="utf-8",
            )
            (root / "327 Crawfords Edge - availability.ics").write_text(
                _sample_ics(uid="ret-1", dtstart="20261001", dtend="20261003"),
                encoding="utf-8",
            )
            (root / "61 Bear Run - availability.ics").write_text(
                _sample_ics(uid="off-1", dtstart="20261001", dtend="20261003"),
                encoding="utf-8",
            )

            env_patch = {
                "ICS_URLS_JSON": json.dumps(
                    {
                        "59 Oak Lane": "https://example.invalid/oak.ics",
                        "111 Eagles": "https://example.invalid/eagles.ics",
                    }
                )
            }
            with (
                mock.patch.object(nsc, "ICS_DIR", str(root)),
                mock.patch.object(nsc, "ICS_GLOB", "*.ics"),
                mock.patch.dict(os.environ, env_patch, clear=False),
            ):
                events = nsc._collect_events()

        props = {e["property"] for e in events}
        self.assertEqual(props, {"59 Oak Lane", "111 Eagles"})
        self.assertNotIn("327 Crawfords Edge", props)
        self.assertNotIn("61 Bear Run", props)

    def test_collect_events_fails_closed_on_malformed_ics_urls_json(self):
        with mock.patch.dict(os.environ, {"ICS_URLS_JSON": "{bad json"}, clear=False):
            with self.assertRaises(ValueError):
                nsc._configured_active_properties()

        with mock.patch.dict(os.environ, {"ICS_URLS_JSON": "{}"}, clear=False):
            with self.assertRaises(ValueError):
                nsc._configured_active_properties()

    def test_collect_events_without_ics_urls_json_parses_all_ics(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "59 Oak Lane - availability.ics").write_text(
                _sample_ics(uid="oak-1"), encoding="utf-8"
            )
            env_without = {k: v for k, v in os.environ.items() if k != "ICS_URLS_JSON"}
            with (
                mock.patch.object(nsc, "ICS_DIR", str(root)),
                mock.patch.object(nsc, "ICS_GLOB", "*.ics"),
                mock.patch.dict(os.environ, env_without, clear=True),
            ):
                events = nsc._collect_events()
        self.assertEqual([e["property"] for e in events], ["59 Oak Lane"])

    def test_refresh_ics_prunes_obsolete_availability_files_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "59 Oak Lane - availability.ics").write_text("active", encoding="utf-8")
            (root / "327 Crawfords Edge - availability.ics").write_text("retired", encoding="utf-8")
            (root / "61 Bear Run - availability.ics").write_text("offline", encoding="utf-8")
            (root / "calendar_data.json").write_text("{}", encoding="utf-8")

            removed = refresh_ics._prune_stale_ics_files(str(root), {"59 Oak Lane"})
            self.assertEqual(
                removed,
                [
                    "327 Crawfords Edge - availability.ics",
                    "61 Bear Run - availability.ics",
                ],
            )
            self.assertTrue((root / "59 Oak Lane - availability.ics").exists())
            self.assertTrue((root / "calendar_data.json").exists())
            self.assertFalse((root / "327 Crawfords Edge - availability.ics").exists())
            self.assertFalse((root / "61 Bear Run - availability.ics").exists())


class NotionRequestRetryTests(unittest.TestCase):
    def test_retries_read_timeout_and_succeeds(self):
        ok_resp = mock.Mock(status_code=200, headers={}, text='{"ok": true}')
        ok_resp.json.return_value = {"ok": True}

        with (
            mock.patch.object(
                requests,
                "request",
                side_effect=[requests.exceptions.ReadTimeout("timed out"), ok_resp],
            ) as req_mock,
            mock.patch.object(nsc.time, "sleep") as sleep_mock,
        ):
            result = nsc._notion_request("PATCH", "/pages/p1", payload={})

        self.assertEqual(result, {"ok": True})
        self.assertEqual(req_mock.call_count, 2)
        sleep_mock.assert_called_once_with(1)

    def test_retries_429_with_retry_after_and_503(self):
        r429 = mock.Mock(status_code=429, headers={"Retry-After": "3"}, text="rate limited")
        r503 = mock.Mock(status_code=503, headers={}, text="unavailable")
        ok_resp = mock.Mock(status_code=200, headers={}, text='{"ok": true}')
        ok_resp.json.return_value = {"ok": True}

        with (
            mock.patch.object(requests, "request", side_effect=[r429, r503, ok_resp]),
            mock.patch.object(nsc.time, "sleep") as sleep_mock,
        ):
            result = nsc._notion_request("POST", "/databases/d1/query", payload={})

        self.assertEqual(result, {"ok": True})
        self.assertEqual([c.args[0] for c in sleep_mock.call_args_list], [3, 2])

    def test_does_not_retry_client_400_error(self):
        r400 = mock.Mock(status_code=400, headers={}, text="bad request")
        with (
            mock.patch.object(requests, "request", return_value=r400) as req_mock,
            mock.patch.object(nsc.time, "sleep") as sleep_mock,
        ):
            with self.assertRaises(RuntimeError):
                nsc._notion_request("PATCH", "/pages/p1", payload={})

        self.assertEqual(req_mock.call_count, 1)
        sleep_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
