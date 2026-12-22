"""
monitors/downtime/set_recurring_downtime.py

Schedules (or updates) a recurring Datadog downtime for a single monitor,
identified by monitor_id. Designed to be called once per CSV row, right
after that row's synthetic test / metric monitor has been created and its
ID is known.

Uses the Datadog v2 Downtime API:
  https://docs.datadoghq.com/api/latest/downtimes/

Idempotency:
  Datadog's downtime API has no "upsert" — POSTing twice creates two
  downtimes. Before creating, we GET all downtimes (every page) and look
  for one that already targets this monitor_id with a recurring schedule.
  If found, we PATCH it instead of creating a duplicate.

Schedule:
  One downtime per monitor, holding one or more weekly recurrences. The
  nightly window (Downtime_Start -> Downtime_End on Downtime_Days) and,
  optionally, whole weekends are laid out on a Monday-to-Sunday week,
  overlapping pieces are merged, and each merged block becomes a
  recurrence. For example 18:50-07:45 on weekday nights plus weekends:

      Mon-Thu 18:50 for 12h55m   (each night until 07:45 next morning)
      Fri     18:50 for 60h55m   (through the weekend until Mon 07:45)

  Merging matters: two windows that merely touch (Fri night ending at
  Sat 07:45 and a weekend window starting then) would let monitors
  briefly come out of downtime and alert at the seam.

End-of-window behaviour:
  If a monitor is still failing when an occurrence ends, Datadog sends one
  alert ("app did not come back"). A monitor that started failing during
  the window and recovered before its end sends nothing, and the first
  recovery notification is muted, so a normal night produces no messages.
"""

import datetime
import os
import requests

DD_SITE = os.getenv("DD_SITE", "datadoghq.com")
BASE_URL = "https://api.{}/api/v2/downtime".format(DD_SITE)
SYNTHETICS_URL = "https://api.{}/api/v1/synthetics/tests".format(DD_SITE)

def _headers():
    return {
        "Content-Type": "application/json",
        "DD-API-KEY": os.environ["DD_API_KEY"],
        "DD-APPLICATION-KEY": os.environ["DD_APP_KEY"],
    }

def _resolve_monitor_id(identifier):
    """
    The Downtime API's monitor_identifier.monitor_id field needs the
    numeric monitor ID Datadog auto-creates behind every monitor/synthetic
    test — NOT a Synthetics public_id string (e.g. "dqp-fwf-y5c").

    If `identifier` is already an int (or a numeric string), it's assumed
    to be a real monitor_id and is returned as-is. Otherwise it's treated
    as a Synthetics public_id and resolved via GET /synthetics/tests/{id},
    whose response includes the underlying numeric "monitor_id".
    """
    if isinstance(identifier, int):
        return identifier

    identifier = str(identifier)
    if identifier.isdigit():
        return int(identifier)

    # Treat as a Synthetics public_id and look up its numeric monitor_id.
    resp = requests.get(
        "{}/{}".format(SYNTHETICS_URL, identifier), headers=_headers()
    )
    if not resp.ok:
        print(
            "  WARNING: could not resolve monitor_id for synthetics "
            "public_id {} ({}): {}".format(identifier, resp.status_code, resp.text)
        )
        return None

    data = resp.json()
    monitor_id = data.get("monitor_id")
    if monitor_id is None:
        print(
            "  WARNING: synthetics test {} has no monitor_id in its "
            "response — cannot schedule downtime.".format(identifier)
        )
        return None

    return monitor_id

PAGE_LIMIT = 100  # downtimes requested per page
MAX_PAGES = 200  # safety stop for the paging loop


def _list_downtimes():
    """
    Return every downtime in the org, reading all pages.

    GET /api/v2/downtime is paged (page[limit] / page[offset]) and returns
    only a small first page by default, so a single request stopped finding
    existing downtimes once the org had more than that and duplicates were
    created. Stops on a short page, or on a page with nothing new, so an API
    that ignores the paging parameters cannot loop forever.
    """
    downtimes = []
    seen = set()
    for page in range(MAX_PAGES):
        resp = requests.get(
            BASE_URL,
            headers=_headers(),
            params={"page[limit]": PAGE_LIMIT, "page[offset]": page * PAGE_LIMIT},
        )
        resp.raise_for_status()
        data = resp.json().get("data", [])
        new = [dt for dt in data if dt.get("id") not in seen]
        if not new:
            break
        downtimes.extend(new)
        seen.update(dt.get("id") for dt in new)
        if len(data) < PAGE_LIMIT:
            break
    else:
        print(
            "  WARNING: stopped listing downtimes after {} pages; some may "
            "not have been checked.".format(MAX_PAGES)
        )
    return downtimes


def _find_existing_downtime(monitor_id):
    """
    Look for an existing recurring downtime already scoped to this monitor_id.
    Returns the downtime's id if found, else None.

    If several match (duplicates left by earlier runs), the first is
    updated and all are listed so the extras can be cancelled. Nothing is
    cancelled automatically.
    """
    matches = []
    for dt in _list_downtimes():
        attrs = dt.get("attributes", {})
        identifier = attrs.get("monitor_identifier") or {}
        if identifier.get("monitor_id") == monitor_id and attrs.get("schedule", {}).get(
            "recurrences"
        ):
            matches.append(dt["id"])
    if len(matches) > 1:
        print(
            "  WARNING: monitor {} has {} recurring downtimes: {}. Updating {}; "
            "cancel the others in Datadog.".format(
                monitor_id, len(matches), ", ".join(matches), matches[0]
            )
        )
    return matches[0] if matches else None


WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")  # index = date.weekday()
DAY_MIN = 24 * 60
WEEK_MIN = 7 * DAY_MIN


def _minutes(hhmm):
    h, m = (int(x) for x in hhmm.split(":"))
    return h * 60 + m


def _duration_string(total_minutes):
    """
    Datadog's recurrence duration accepts a SINGLE unit -- "Nm", "Nh", "Nd"
    or "Nw". Combined strings like "12h30m" are rejected with a 400, so use
    whole hours when exact and minutes otherwise.
    """
    if total_minutes % 60 == 0:
        return "{}h".format(total_minutes // 60)
    return "{}m".format(total_minutes)


def _weekly_blocks(downtime_start, downtime_end, days_of_week=None, weekends_all_day=False):
    """
    Lay the downtime out on a Monday-00:00-based week (in minutes) and merge
    overlapping or touching windows. Returns a sorted list of
    (start_minute_of_week, duration_minutes).

    - Nightly window: Downtime_Start -> Downtime_End on each day in
      days_of_week (the day the window STARTS; None = every day). An end at
      or before the start means it finishes the next morning.
    - weekends_all_day: down from Saturday 00:00 until Downtime_End on
      Monday, so Sunday night is covered too.
    """
    start, end = _minutes(downtime_start), _minutes(downtime_end)
    nightly = end - start if end > start else end + DAY_MIN - start
    if nightly <= 0:
        raise ValueError(
            "Downtime_Start {} and Downtime_End {} give an empty window.".format(
                downtime_start, downtime_end
            )
        )

    days = days_of_week or list(WEEKDAYS)
    unknown = [d for d in days if d not in WEEKDAYS]
    if unknown:
        raise ValueError(
            "Downtime_Days has {}; use two-letter days like MO,TU,WE.".format(unknown)
        )

    windows = [(WEEKDAYS.index(d) * DAY_MIN + start, nightly) for d in days]
    if weekends_all_day:
        sat = WEEKDAYS.index("SA") * DAY_MIN
        windows.append((sat, 2 * DAY_MIN + end))  # Sat 00:00 -> Mon end time

    # Repeat each window one week either side so blocks that wrap from
    # Sunday into Monday merge correctly, then keep blocks starting this week.
    spans = sorted(
        (s + shift, s + shift + d) for s, d in windows for shift in (-WEEK_MIN, 0, WEEK_MIN)
    )
    merged = []
    for s, e in spans:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])

    blocks = [(s, e - s) for s, e in merged if 0 <= s < WEEK_MIN]
    if any(d >= WEEK_MIN for _, d in blocks):
        raise ValueError(
            "This downtime covers the whole week, so the monitors would never "
            "alert. Check Downtime_Start/End, Downtime_Days and Downtime_Weekends."
        )
    return blocks


def _recurrences(blocks, start_date):
    """
    Turn weekly blocks into Datadog recurrences. Blocks with the same start
    time and length share one recurrence (BYDAY lists their days); all seven
    days collapse to a plain daily rule.

    Each recurrence's first occurrence is put on the most recent date (on or
    before start_date) that falls on one of its days, so the first
    occurrence agrees with the rule. A past first occurrence is fine: Datadog
    carries on with the next one, and one still in progress is active now.
    """
    groups = {}
    for s, d in blocks:
        groups.setdefault((s % DAY_MIN, d), []).append(s // DAY_MIN)

    today = datetime.date.fromisoformat(start_date)
    recurrences = []
    for (minute, duration), day_idx in sorted(groups.items(), key=lambda g: min(g[1])):
        day_idx = sorted(day_idx)
        if len(day_idx) == 7:
            rrule = "FREQ=DAILY;INTERVAL=1"
        else:
            rrule = "FREQ=WEEKLY;BYDAY={}".format(",".join(WEEKDAYS[i] for i in day_idx))
        first = next(
            today - datetime.timedelta(days=back)
            for back in range(7)
            if (today - datetime.timedelta(days=back)).weekday() in day_idx
        )
        recurrences.append(
            {
                # Naive local datetime; schedule.timezone says how to read it.
                "start": "{}T{:02d}:{:02d}:00".format(first.isoformat(), minute // 60, minute % 60),
                "duration": _duration_string(duration),
                "rrule": rrule,
            }
        )
    return recurrences


def _describe(blocks):
    """Human-readable schedule for the run log, e.g. 'FR 18:50 +60h55m'."""
    return "; ".join(
        "{} {:02d}:{:02d} +{}h{:02d}m".format(
            WEEKDAYS[s // DAY_MIN], (s % DAY_MIN) // 60, s % 60, d // 60, d % 60
        )
        for s, d in blocks
    )

def setdowntime(
    monitor_id,
    downtime_start,
    downtime_end,
    timezone,
    message="",
    days_of_week=None,
    start_date=None,
    weekends_all_day=False,
):
    """
    Schedule a recurring downtime for a single monitor.

    Args:
        monitor_id (int): Datadog monitor or synthetics test's numeric monitor ID.
        downtime_start (str): "HH:MM" 24-hour start time, e.g. "19:00".
        downtime_end (str): "HH:MM" 24-hour end time, e.g. "07:00".
        timezone (str): IANA tz name, e.g. "America/New_York".
        message (str): optional note shown on the downtime.
        days_of_week (list[str] or None): days the nightly window STARTS,
            e.g. ["MO","TU","WE","TH","FR"]. None means every day.
        start_date (str): "YYYY-MM-DD", today's date from the caller. Used to
            place each recurrence's first occurrence on or before today.
        weekends_all_day (bool): also down from Saturday 00:00 until
            downtime_end on Monday.
    """
    if not monitor_id:
        print("  Skipping downtime — no monitor_id provided.")
        return None

    resolved_id = _resolve_monitor_id(monitor_id)
    if not resolved_id:
        print(
            "  Skipping downtime — could not resolve a numeric monitor_id "
            "from {!r}.".format(monitor_id)
        )
        return None
    monitor_id = resolved_id

    if not downtime_start or not downtime_end:
        print("  Skipping downtime — Downtime_Start/Downtime_End not set in CSV.")
        return None

    if not start_date:
        raise ValueError(
            "start_date is required (YYYY-MM-DD) — pass today's date in the "
            "target timezone from the caller."
        )

    blocks = _weekly_blocks(downtime_start, downtime_end, days_of_week, weekends_all_day)
    print("  Downtime blocks ({}): {}".format(timezone, _describe(blocks)))

    payload = {
        "data": {
            "type": "downtime",
            "attributes": {
                "monitor_identifier": {"monitor_id": monitor_id},
                "scope": "*",
                "display_timezone": timezone,
                "message": message,
                # Suppress a stray "Recovered" for a monitor that started
                # failing just before the window began.
                "mute_first_recovery_notification": True,
                # When an occurrence ends on schedule, alert once if the
                # monitor is still failing (the app did not come back).
                "notify_end_types": ["expired"],
                "notify_end_states": ["alert", "no data", "warn"],
                "schedule": {
                    "timezone": timezone,
                    "recurrences": _recurrences(blocks, start_date),
                },
            },
        }
    }

    existing_id = _find_existing_downtime(monitor_id)

    if existing_id:
        payload["data"]["id"] = existing_id
        print(
            "  Updating existing downtime {} for monitor {}".format(
                existing_id, monitor_id
            )
        )
        resp = requests.patch(
            "{}/{}".format(BASE_URL, existing_id),
            headers=_headers(),
            json=payload,
        )
    else:
        print("  Creating new downtime for monitor {}".format(monitor_id))
        resp = requests.post(BASE_URL, headers=_headers(), json=payload)

    if not resp.ok:
        print(
            "  WARNING: downtime request failed ({}): {}".format(
                resp.status_code, resp.text
            )
        )
        return None

    resp.raise_for_status()
    return resp.json()["data"]["id"]
