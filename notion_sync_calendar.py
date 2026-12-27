#!/usr/bin/env python3
import glob
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

import requests

LOG = logging.getLogger("notion-sync")
LOG.setLevel(os.getenv("LOG_LEVEL", "INFO"))
_handler = logging.StreamHandler()
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
LOG.addHandler(_handler)

ENV_FILE = os.getenv("ENV_FILE", ".env")
NOTION_TOKEN = os.getenv("NOTION_TOKEN")
NOTION_VERSION = os.getenv("NOTION_VERSION", "2022-06-28")
NOTION_DATABASE_ID = os.getenv("NOTION_DATABASE_ID")
NOTION_PARENT_PAGE_ID = os.getenv("NOTION_PARENT_PAGE_ID")

ICS_DIR = os.getenv("ICS_DIR", ".")
ICS_GLOB = os.getenv("ICS_GLOB", "*.ics")

TITLE_PREFIX = os.getenv("TITLE_PREFIX", "RES-")
CLOSED_PREFIX = os.getenv("CLOSED_PREFIX", "CLOSED-")
ARCHIVE_MISSING = os.getenv("ARCHIVE_MISSING", "true").lower() in {"1", "true", "yes"}

SOURCE_LABEL = os.getenv("SOURCE_LABEL", "Lodgify iCal")


def _load_env_file(path):
    if not path or not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip("'").strip('"')
                if key and key not in os.environ:
                    os.environ[key] = value
    except Exception as exc:
        LOG.warning("Failed to read %s: %s", path, exc)


def _slug_uid(uid):
    return re.sub(r"[^A-Za-z0-9]", "", uid or "")[:8]


def _parse_date(value):
    if not value:
        return None
    value = value.strip()
    if len(value) == 8 and value.isdigit():
        return date(int(value[:4]), int(value[4:6]), int(value[6:8]))
    try:
        return datetime.fromisoformat(value).date()
    except ValueError:
        return None


def _unfold_ics_lines(raw_text):
    lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    unfolded = []
    for line in lines:
        if not line:
            continue
        if line.startswith(" ") or line.startswith("\t"):
            if unfolded:
                unfolded[-1] += line[1:]
        else:
            unfolded.append(line)
    return unfolded


def _parse_ics_file(path):
    with open(path, "r", encoding="utf-8", errors="ignore") as handle:
        lines = _unfold_ics_lines(handle.read())

    events = []
    current = {}
    in_event = False

    for line in lines:
        if line == "BEGIN:VEVENT":
            in_event = True
            current = {}
            continue
        if line == "END:VEVENT":
            if current.get("uid") and current.get("dtstart") and current.get("dtend"):
                events.append(current)
            in_event = False
            current = {}
            continue
        if not in_event:
            continue

        if line.startswith("UID:"):
            current["uid"] = line.split(":", 1)[1].strip()
        elif line.startswith("SUMMARY:"):
            current["summary"] = line.split(":", 1)[1].strip()
        elif line.startswith("DTSTART"):
            current["dtstart"] = line.split(":", 1)[1].strip()
        elif line.startswith("DTEND"):
            current["dtend"] = line.split(":", 1)[1].strip()

    return events


def _stable_uid(event):
    """Lodgify regenerates every iCal UID on every feed download (verified
    2026-06-10: two back-to-back downloads of the same feed share zero UIDs).
    A uid-keyed sync therefore archives+recreates every Notion page each cycle.
    Derive a STABLE identity from what actually identifies a calendar block:
    property + date range + summary. A date change intentionally produces a new
    identity (old page archived, new created) — correct for a calendar."""
    key = "|".join([
        event.get("property", ""),
        event.get("dtstart", ""),
        event.get("dtend", ""),
        (event.get("summary") or "").strip().lower(),
    ])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def _configured_active_properties():
    """Return active property names from ICS_URLS_JSON, or None when unset.

    Fails closed on malformed ICS_URLS_JSON so a broken config never silently
    produces an empty event list under ARCHIVE_MISSING=true.
    """
    raw = os.getenv("ICS_URLS_JSON")
    if raw is None or not raw.strip():
        return None
    try:
        feeds = json.loads(raw)
    except ValueError as exc:
        raise ValueError("ICS_URLS_JSON is not valid JSON") from exc
    if not isinstance(feeds, dict) or not feeds:
        raise ValueError("ICS_URLS_JSON must be a non-empty {name: url} JSON object")
    active = {
        name.strip()
        for name in feeds
        if isinstance(name, str) and name.strip()
    }
    if not active:
        raise ValueError("ICS_URLS_JSON contains no non-empty property names")
    return active


def _collect_events(active_properties=None):
    if active_properties is None:
        active_properties = _configured_active_properties()

    pattern = os.path.join(ICS_DIR, ICS_GLOB)
    paths = sorted(glob.glob(pattern))
    if not paths:
        LOG.warning("No .ics files found at %s", pattern)
        return []

    all_events = []
    seen_properties = set()
    for path in paths:
        property_name = os.path.basename(path)
        if property_name.lower().endswith(".ics"):
            property_name = property_name[:-4]
        property_name = property_name.replace(" - availability", "").strip()

        if active_properties is not None and property_name not in active_properties:
            LOG.info(
                "Skipping unconfigured/obsolete .ics feed: %s (%s)",
                os.path.basename(path),
                property_name,
            )
            continue

        seen_properties.add(property_name)
        for event in _parse_ics_file(path):
            event["property"] = property_name
            # Replace the per-download rotating uid with the stable identity —
            # everything downstream (titles, matching, archiving) keys off this.
            event["uid"] = _stable_uid(event)
            all_events.append(event)

    if active_properties is not None:
        missing = sorted(active_properties - seen_properties)
        if missing:
            LOG.warning("Configured active feeds missing on disk: %s", ", ".join(missing))

    return all_events


def _notion_headers():
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


RETRYABLE_STATUS_CODES = {429, 502, 503, 504}


def _notion_request(method, path, payload=None, params=None):
    url = f"https://api.notion.com/v1{path}"
    max_attempts = 6
    last_exc = None
    for attempt in range(max_attempts):
        try:
            response = requests.request(
                method,
                url,
                headers=_notion_headers(),
                json=payload,
                params=params,
                timeout=30,
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            last_exc = exc
            if attempt + 1 >= max_attempts:
                raise RuntimeError(
                    f"Notion API request failed after {max_attempts} attempts: {exc}"
                ) from exc
            sleep_for = min(2 ** attempt, 30)
            LOG.warning(
                "Notion request %s %s failed (%s); retrying in %ss",
                method,
                path,
                type(exc).__name__,
                sleep_for,
            )
            time.sleep(sleep_for)
            continue

        if response.status_code in RETRYABLE_STATUS_CODES:
            if attempt + 1 >= max_attempts:
                raise RuntimeError(
                    f"Notion API error {response.status_code}: {response.text}"
                )
            retry_after = response.headers.get("Retry-After")
            sleep_for = min(2 ** attempt, 30)
            if response.status_code == 429 and retry_after and retry_after.isdigit():
                sleep_for = max(1, int(retry_after))
            LOG.warning(
                "Notion API %s on %s %s; sleeping %ss",
                response.status_code,
                method,
                path,
                sleep_for,
            )
            time.sleep(sleep_for)
            continue
        if not (200 <= response.status_code < 300):
            raise RuntimeError(
                f"Notion API error {response.status_code}: {response.text}"
            )
        return response.json()
    raise RuntimeError(f"Notion API error: too many retries ({last_exc})")


def _create_database(parent_page_id):
    payload = {
        "parent": {"type": "page_id", "page_id": parent_page_id},
        "title": [{"type": "text", "text": {"content": "Lodgify Calendar Sync"}}],
        "properties": {
            "Name": {"title": {}},
            "UID": {"rich_text": {}},
            "Property": {"select": {}},
            "Type": {"select": {}},
            "Stay": {"date": {}},
            "Check-in": {"date": {}},
            "Check-out": {"date": {}},
            "Source": {"rich_text": {}},
            "Last Sync": {"date": {}},
        },
    }
    data = _notion_request("POST", "/databases", payload=payload)
    return data.get("id")


def _query_database(database_id):
    results = []
    payload = {"page_size": 100}
    while True:
        data = _notion_request(
            "POST", f"/databases/{database_id}/query", payload=payload
        )
        results.extend(data.get("results", []))
        if data.get("has_more"):
            payload["start_cursor"] = data.get("next_cursor")
        else:
            break
    return results


def _rich_text_value(rich):
    if not isinstance(rich, list):
        return ""
    parts = []
    for item in rich:
        if not isinstance(item, dict):
            continue
        text = item.get("plain_text")
        if text is None:
            text_obj = item.get("text")
            if isinstance(text_obj, dict):
                text = text_obj.get("content")
        if text is not None:
            parts.append(str(text))
    return "".join(parts)


def _extract_uid_from_page(page):
    props = page.get("properties") or {}
    return _prop_text(props, "UID")


def _build_page_payload(event, sync_time):
    uid = event["uid"]
    summary = (event.get("summary") or "").strip()
    event_type = "Closed Period" if summary.lower() == "closed period" else "Reservation"

    dtstart = _parse_date(event["dtstart"])
    dtend = _parse_date(event["dtend"])
    if not dtstart or not dtend:
        return None

    stay_end = dtend - timedelta(days=1) if dtend > dtstart else dtend
    title_prefix = CLOSED_PREFIX if event_type == "Closed Period" else TITLE_PREFIX
    title = f"{title_prefix}{_slug_uid(uid)}"

    stay_range = {"start": dtstart.isoformat()}
    if stay_end and stay_end > dtstart:
        stay_range["end"] = stay_end.isoformat()

    return {
        "properties": {
            "Name": {"title": [{"text": {"content": title}}]},
            "UID": {"rich_text": [{"text": {"content": uid}}]},
            "Property": {"select": {"name": event["property"]}},
            "Type": {"select": {"name": event_type}},
            "Stay": {"date": stay_range},
            "Check-in": {"date": {"start": dtstart.isoformat()}},
            "Check-out": {"date": {"start": dtend.isoformat()}},
            "Source": {"rich_text": [{"text": {"content": SOURCE_LABEL}}]},
            "Last Sync": {"date": {"start": sync_time}},
        }
    }


def _prop_text(props, name):
    prop = props.get(name) or {}
    if not isinstance(prop, dict):
        return ""
    if "rich_text" in prop:
        return _rich_text_value(prop.get("rich_text"))
    return _rich_text_value(prop.get("title"))


def _prop_select(props, name):
    prop = props.get(name) or {}
    select = prop.get("select") or {}
    if isinstance(select, dict):
        return select.get("name") or ""
    return ""


def _prop_date(props, name):
    prop = props.get(name) or {}
    date_val = prop.get("date") or {}
    if isinstance(date_val, dict):
        return date_val.get("start"), date_val.get("end")
    return None, None


def _normalize_date_value(value):
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}(?:[T\s].*)?$", text):
        return text[:10]
    parsed = _parse_date(text)
    return parsed.isoformat() if parsed else text


def _normalize_date_range(start, end):
    norm_start = _normalize_date_value(start)
    norm_end = _normalize_date_value(end)
    if norm_end == norm_start:
        norm_end = None
    return norm_start, norm_end


def _page_needs_update(page, desired_props):
    props = page.get("properties") or {}

    if _prop_text(props, "UID") != _prop_text(desired_props, "UID"):
        return True
    if _prop_select(props, "Property") != _prop_select(desired_props, "Property"):
        return True
    if _prop_select(props, "Type") != _prop_select(desired_props, "Type"):
        return True
    if _prop_text(props, "Name") != _prop_text(desired_props, "Name"):
        return True
    if _prop_text(props, "Source") != _prop_text(desired_props, "Source"):
        return True

    if _normalize_date_range(*_prop_date(props, "Stay")) != _normalize_date_range(
        *_prop_date(desired_props, "Stay")
    ):
        return True

    checkin_start, _ = _normalize_date_range(*_prop_date(props, "Check-in"))
    desired_checkin, _ = _normalize_date_range(*_prop_date(desired_props, "Check-in"))
    if checkin_start != desired_checkin:
        return True

    checkout_start, _ = _normalize_date_range(*_prop_date(props, "Check-out"))
    desired_checkout, _ = _normalize_date_range(*_prop_date(desired_props, "Check-out"))
    if checkout_start != desired_checkout:
        return True

    return False


def _upsert_pages(database_id, events):
    existing_pages = _query_database(database_id)
    uid_to_page = {(_extract_uid_from_page(p) or ""): p for p in existing_pages}

    sync_time = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    created = 0
    updated = 0
    seen_uids = set()

    for event in events:
        uid = event.get("uid") or ""
        if not uid:
            continue
        seen_uids.add(uid)

        payload = _build_page_payload(event, sync_time)
        if not payload:
            continue

        page = uid_to_page.get(uid)
        if page:
            if _page_needs_update(page, payload["properties"]):
                _notion_request(
                    "PATCH",
                    f"/pages/{page['id']}",
                    payload=payload,
                )
                updated += 1
        else:
            payload_with_parent = dict(payload)
            payload_with_parent["parent"] = {"database_id": database_id}
            _notion_request(
                "POST",
                "/pages",
                payload=payload_with_parent,
            )
            created += 1

    archived = 0
    if ARCHIVE_MISSING:
        for uid, page in uid_to_page.items():
            if uid and uid not in seen_uids:
                _notion_request(
                    "PATCH",
                    f"/pages/{page['id']}",
                    payload={"archived": True},
                )
                archived += 1

    return created, updated, archived


def main():
    _load_env_file(ENV_FILE)
    global NOTION_TOKEN, NOTION_DATABASE_ID, NOTION_PARENT_PAGE_ID
    NOTION_TOKEN = os.getenv("NOTION_TOKEN")
    NOTION_DATABASE_ID = os.getenv("NOTION_DATABASE_ID")
    NOTION_PARENT_PAGE_ID = os.getenv("NOTION_PARENT_PAGE_ID")

    if not NOTION_TOKEN:
        LOG.error("Missing NOTION_TOKEN.")
        return 1

    if not NOTION_DATABASE_ID:
        if not NOTION_PARENT_PAGE_ID:
            LOG.error("Missing NOTION_PARENT_PAGE_ID to create database.")
            return 1
        LOG.info("Creating Notion database...")
        NOTION_DATABASE_ID = _create_database(NOTION_PARENT_PAGE_ID)
        LOG.info("Created database_id=%s", NOTION_DATABASE_ID)
        print(NOTION_DATABASE_ID)
        return 0

    events = _collect_events()
    LOG.info("Parsed %s events from %s", len(events), ICS_DIR)

    created, updated, archived = _upsert_pages(NOTION_DATABASE_ID, events)
    LOG.info(
        "Sync complete. Created=%s Updated=%s Archived=%s",
        created,
        updated,
        archived,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
