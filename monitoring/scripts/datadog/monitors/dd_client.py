#!/usr/bin/python
"""
Shared DataDog API helpers used by all monitor/synthetic modules.
"""

import os
import json
import time

import requests


# Waits before each retry of a request that got an HTTP 5xx response.
RETRY_DELAYS = (1, 2, 4, 8, 16)


def _request_with_retry(method, url, **kwargs):
    """
    requests.request(), retried up to len(RETRY_DELAYS) times while Datadog
    answers with HTTP 5xx. 4xx and other responses are returned at once.
    The last response is returned either way, so the caller's
    raise_for_status() still fails the run if every attempt failed.
    """
    for delay in RETRY_DELAYS:
        response = requests.request(method, url, **kwargs)
        if response.status_code < 500:
            return response
        time.sleep(delay)
    return requests.request(method, url, **kwargs)


def dd_site():
    return os.getenv("DD_SITE", "datadoghq.com")


def dd_api_base():
    return "https://api.{}".format(dd_site())


def headers():
    return {
        "DD-API-KEY": os.getenv("DD_API_KEY"),
        "DD-APPLICATION-KEY": os.getenv("DD_APP_KEY"),
        "Content-Type": "application/json",
    }


# Where synthetic tests run from.
#
# PRIVATE: a Datadog Private Location agent installed on a host inside our AWS
# network. Required for any endpoint whose DNS only resolves internally (most
# Dev/Qa/Stage hosts). This replaces the New Relic private location we used
# before the migration -- see monitoring/locations/README.md.
#
# PUBLIC: a Datadog-managed location, i.e. Datadog's own infrastructure on the
# public internet. Only works for endpoints that are publicly reachable.
# This account is on the government site (DD_SITE=ddog-gov.com), so the
# managed location must be a GovCloud one; the commercial "aws:us-east-1"
# is not valid on that site.
#
# Both can be overridden with an environment variable, so the IDs can be
# rotated without a code change.
PRIVATE_LOCATION_ID = os.getenv(
    "DD_LOWER_TIER_PRIVATE_LOCATION_ID",
    "pl:datadog-lowerter-private-location-a4dfa43d0f1db3da041b9723807eba74",
)
PUBLIC_LOCATION_ID = os.getenv("DD_PUBLIC_LOCATION_ID", "aws:us-gov-west-1")


def synthetics_location(location= "private"):
    """
    Decide which Datadog location a synthetic test should run from.

    Driven entirely by the CSV's "Location" column:

        Location = Public   -> Datadog's managed location
        Location = Private  -> our private location inside the AWS network

    Set this on every row of FNL-Monitoring-List-datadog.csv. The value is
    not case-sensitive and surrounding spaces are ignored.

    A blank value defaults to Private. That is the safer default of the two:
    the private location sits inside the network and can still reach public
    endpoints, whereas a public location cannot reach internal-only hosts at
    all. A new row added without a Location therefore keeps working rather
    than failing the run.

    An unrecognised value still stops the run. A blank cell means "not filled
    in yet", but a value like 'privte' means someone intended something
    specific and mistyped it, and quietly treating that as a default could
    route a monitor to the wrong place.

    Returns a single-item list, which is the shape Datadog expects.
    """
    requested = (location or "").strip().lower()

    if requested in ("", "private"):
        return [PRIVATE_LOCATION_ID]

    if requested == "public":
        return [PUBLIC_LOCATION_ID]

    raise SystemExit(
        "Location is {!r} in the CSV. Expected 'Public' or 'Private' "
        "(leave blank to default to Private).".format(location)
    )


def tick_every(tier):
    """Standard synthetic-test run interval: 10 min in prod, 30 min elsewhere."""
    return 600 if tier.lower() == "prod" else 1800


def synthetic_monitor_options():
    """
    Notification options shared by every synthetic test.

    "hide_all" sends only our custom message (built by
    build_synthetic_alert_message) plus the event link. It drops Datadog's
    default enriched content -- the "Your test failed at least once from
    location ..." text, tags, footers -- and hides the @email / @slack
    handles from the rendered message. The handles still trigger delivery.

    It does NOT remove the "Triggered: [Synthetics] <name>" title or the
    Slack integration's own "Tags" / "Notified" fields; those are set per
    channel in the Datadog Slack integration, not on the test.
    """
    return {"notification_preset_name": "hide_all"}


def default_tags(project, tier):
    """The project/tier tag pair every monitor is tagged with."""
    # Tag values can't contain spaces (e.g. project "Datasharing Hub" ->
    # "datasharing-hub"); Datadog rejects such tags with a 400.
    return [
        "project:{}".format(_tag_value(project)),
        "tier:{}".format(_tag_value(tier)),
    ]


def _tag_value(value):
    """Lower-case a tag value and replace whitespace runs with '-'."""
    return "-".join((value or "").strip().lower().split())


def _raise_for_status_verbose(response):
    """raise_for_status(), but the error also carries Datadog's response body
    (which says exactly which field was rejected on a 400)."""
    try:
        response.raise_for_status()
    except requests.exceptions.HTTPError as e:
        raise requests.exceptions.HTTPError(
            "{} -- Datadog response: {}".format(e, response.text[:1000]),
            response=response,
        )


def dd_app_base():
    """
    Base URL of the Datadog web UI for the configured site.

    Single-label sites (datadoghq.com, datadoghq.eu, ddog-gov.com) are served
    from app.<site>; regional sites (us3.datadoghq.com, ...) are served from
    the site host itself.
    """
    site = dd_site()
    return "https://{}".format(site if site.count(".") >= 2 else "app." + site)


def build_synthetic_alert_message(monitor_name, endpoint, notification):
    """
    Standard Slack payload for every Datadog synthetic monitor:

        {{#is_alert}}
        🚨 {MONITOR_NAME} — ALARM
        {ENDPOINT} failing

        [View Monitor]({MONITOR_LINK})
        {{/is_alert}}

        {{#is_recovery}}
        ✅ {MONITOR_NAME} — Recovered
        {ENDPOINT}
        API check passing again.

        [View Monitor]({MONITOR_LINK})
        {{/is_recovery}}

        {NOTIFICATION}

    The link sits inside each block and the handles go last, after a blank
    line. If a handle sits on the same line as the link, Slack shows its
    leftover text right after "View Monitor".

    *monitor_name* is the test's own Datadog name (e.g. "CBIOPORTAL Dev
    Content Monitor"), so the Slack title always matches the monitor. It
    already carries project, tier and endpoint name; a generic
    "{PROJECT} {TIER} Browser Monitor" title cannot be used because several
    tests share a project/tier/type (e.g. CBIOPORTAL Portal and Content).

    *endpoint* is "<METHOD> <URL>" for API and browser tests (browser tests
    always load the page with GET) and the bare host for SSL tests, which
    make no HTTP request.

    *notification* is the @-handle line, e.g.
    "@team@example.gov @slack-<account>-<channel>". Email handles are
    "@<address>"; there is no "@email:" prefix in Datadog.

    Resolved when the alert fires:
      - ALARM vs Recovered: Datadog's {{#is_alert}} / {{#is_recovery}} blocks.
      - MONITOR_LINK: built from {{synthetics.attributes.test.id}}, so it
        points at whichever test fired. Datadog has no link variable for
        synthetic tests.

    Filled in when the monitor is created or updated, from the same values
    that set the monitor's tags and request:
      - MONITOR_NAME: built from the same project/tier values as the
        project:/tier: tags. Tags are stored in lower case and Datadog
        templates cannot upper-case them, so {{tags.project}} would print
        'crdc-hub' instead of 'CRDC-HUB'.
      - ENDPOINT: the test's request config.
    Every monitor goes through this one function, so no monitor has its own
    wording. Re-running the CSV sync picks up any tag or URL change.
    """
    link = "{}/synthetics/details/{{{{synthetics.attributes.test.id}}}}".format(
        dd_app_base()
    )

    return (
        "{{#is_alert}}\n"
        "🚨 %(title)s — ALARM\n"
        "%(endpoint)s failing\n"
        "\n"
        "[View Monitor](%(link)s)\n"
        "{{/is_alert}}\n"
        "\n"
        "{{#is_recovery}}\n"
        "✅ %(title)s — Recovered\n"
        "%(endpoint)s\n"
        "API check passing again.\n"
        "\n"
        "[View Monitor](%(link)s)\n"
        "{{/is_recovery}}\n"
        "\n"
        "%(notification)s"
    ) % {
        "title": monitor_name,
        "endpoint": endpoint,
        "link": link,
        "notification": notification,
    }


def _delete_synthetic_test(public_id):
    try:
        response = _request_with_retry(
            "POST",
            "{}/api/v1/synthetics/tests/delete".format(dd_api_base()),
            headers=headers(),
            data=json.dumps({"public_ids": [public_id]}),
        )
        _raise_for_status_verbose(response)
    except requests.exceptions.RequestException as e:
        raise SystemExit(e)


# Tests requested per page when listing synthetic tests.
LIST_PAGE_SIZE = 100
# Safety stop for the paging loop (LIST_PAGE_SIZE * this = most tests read).
LIST_MAX_PAGES = 200


def _list_synthetic_tests():
    """
    Return every synthetic test in the org, reading all pages.

    GET /api/v1/synthetics/tests is paged (page_size / page_number, from 0).
    Reading only the first response missed tests once the org grew past one
    page, so find-or-create could not find an existing test and created a
    second one with the same name.

    Stops when a page is short or empty. Also stops if a page brings back
    no test not already seen, so an API that ignores the paging parameters
    (and returns everything every time) cannot loop forever.
    """
    tests = []
    seen = set()
    for page_number in range(LIST_MAX_PAGES):
        try:
            response = _request_with_retry(
                "GET",
                "{}/api/v1/synthetics/tests".format(dd_api_base()),
                headers=headers(),
                params={"page_size": LIST_PAGE_SIZE, "page_number": page_number},
            )
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            raise SystemExit(e)

        page = response.json().get("tests", [])
        new = [t for t in page if t.get("public_id") not in seen]
        if not new:
            break
        tests.extend(new)
        seen.update(t.get("public_id") for t in new)
        if len(page) < LIST_PAGE_SIZE:
            break
    else:
        print(
            "  WARNING: stopped listing synthetic tests after {} pages; "
            "some tests may not have been checked.".format(LIST_MAX_PAGES)
        )
    return tests


def _find_synthetic_test_with_type(name):
    """
    Return (public_id, type) of the test named *name*, or (None, None).

    If several tests share the name (duplicates left by earlier runs), the
    first is used and all of them are listed so the extras can be deleted.
    Nothing is deleted automatically.
    """
    matches = [t for t in _list_synthetic_tests() if t.get("name") == name]
    if not matches:
        return None, None
    if len(matches) > 1:
        print(
            "  WARNING: {} synthetic tests are named {!r}: {}. Updating {}; "
            "delete the others in Datadog.".format(
                len(matches),
                name,
                ", ".join(t.get("public_id") for t in matches),
                matches[0].get("public_id"),
            )
        )
    return matches[0].get("public_id"), matches[0].get("type")


def find_synthetic_test(name):
    """
    Return the public_id of an existing DataDog synthetic test whose name
    exactly matches *name*, or None if not found.
    """
    return _find_synthetic_test_with_type(name)[0]


def _get_synthetic_test(public_id, test_type):
    """
    Return the full stored configuration of a test, or None if it cannot be
    read. Uses the type-specific endpoint because the generic one leaves
    out browser test steps.
    """
    try:
        response = _request_with_retry(
            "GET",
            "{}/api/v1/synthetics/tests/{}/{}".format(dd_api_base(), test_type, public_id),
            headers=headers(),
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        print("  WARNING: could not read {} to compare ({}); updating it.".format(public_id, e))
        return None
    return response.json()


def _contains(existing, wanted):
    """
    True if every value in *wanted* (our payload) is present and equal in
    *existing* (what Datadog has stored). Datadog adds its own fields and
    defaults (public_id, monitor_id, created_at, ...), so only the fields we
    send are compared. Lists must match in length and order.
    """
    if isinstance(wanted, dict):
        return isinstance(existing, dict) and all(
            k in existing and _contains(existing[k], v) for k, v in wanted.items()
        )
    if isinstance(wanted, list):
        return (
            isinstance(existing, list)
            and len(existing) == len(wanted)
            and all(_contains(e, w) for e, w in zip(existing, wanted))
        )
    return existing == wanted


def _changed_fields(existing, payload):
    """Top-level payload keys whose values differ from the stored test."""
    return [k for k, v in payload.items() if not _contains((existing or {}).get(k), v)]


def upsert_synthetic_test(public_id, test_type, payload):
    """
    Create or update a DataDog synthetic test.
    *test_type* is 'api' or 'browser' — used only for the create endpoint path.
    Returns the public_id of the upserted test.
    """
    h = headers()
    base = "{}/api/v1/synthetics/tests".format(dd_api_base())

    if public_id:
        # DataDog update endpoint: PUT /api/v1/synthetics/tests/{public_id}
        try:
            response = _request_with_retry(
                "PUT",
                "{}/{}".format(base, public_id),
                headers=h,
                data=json.dumps(payload),
            )
            _raise_for_status_verbose(response)
        except requests.exceptions.RequestException as e:
            raise SystemExit(e)
        return public_id
    else:
        # DataDog create endpoint: POST /api/v1/synthetics/tests/api  (or /browser)
        endpoint = "{}/{}".format(base, test_type)
        try:
            response = _request_with_retry(
                "POST",
                endpoint,
                headers=h,
                data=json.dumps(payload),
            )
            _raise_for_status_verbose(response)
        except requests.exceptions.RequestException as e:
            raise SystemExit(e)
        return response.json().get("public_id")


def upsert_and_report(monitor_name, test_type, payload):
    """
    Find-or-create + upsert + status prints, shared by every synthetic
    monitor module's setmonitor(). Returns the public_id.
    """
    public_id, existing_type = _find_synthetic_test_with_type(monitor_name)
    if public_id and existing_type and existing_type != test_type:
        # Datadog refuses to change a test's type in place ("Modifying test
        # type is not allowed: api -> browser"), e.g. when a CSV row gains a
        # Validation_Text and moves from an HTTP check to a browser test.
        # Delete the old test and recreate it under the same name.
        print(
            "{} exists as a '{}' test but the CSV now calls for '{}'; "
            "deleting {} and recreating it.".format(
                monitor_name, existing_type, test_type, public_id
            )
        )
        _delete_synthetic_test(public_id)
        public_id = None
    if public_id:
        # Skip the PUT when Datadog already holds this configuration. Saving
        # a test can reset its monitor, so an unchanged test that is failing
        # (e.g. a certificate under its threshold) would alert again as a
        # fresh "Triggered" on every sync run.
        # Any field we cannot match (including type differences such as 30
        # vs "30") falls through to a normal update, so the worst case is
        # the previous behaviour.
        existing = _get_synthetic_test(public_id, test_type)
        changed = _changed_fields(existing, payload) if existing is not None else ["(unread)"]
        if not changed:
            print("{} unchanged, skipping update (public_id: {}).".format(monitor_name, public_id))
            return public_id
        print(
            "{} already exists, updating with latest configuration "
            "(changed: {}).".format(monitor_name, ", ".join(changed))
        )
    else:
        print("{} not found, creating.".format(monitor_name))

    public_id = upsert_synthetic_test(public_id, test_type, payload)
    print("{} upserted (public_id: {}).".format(monitor_name, public_id))
    return public_id


def find_monitor(name):
    """
    Return the id of an existing DataDog metric monitor whose name exactly
    matches *name*, or None if not found.
    """
    try:
        response = requests.get(
            "{}/api/v1/monitor".format(dd_api_base()),
            headers=headers(),
            params={"name": name},
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        raise SystemExit(e)

    for m in response.json():
        if m.get("name") == name:
            return m.get("id")
    return None


def upsert_monitor(monitor_id, payload):
    """
    Create or update a DataDog monitor. Returns the monitor id.
    """
    h = headers()
    base = "{}/api/v1/monitor".format(dd_api_base())

    if monitor_id:
        try:
            response = requests.put(
                "{}/{}".format(base, monitor_id),
                headers=h,
                data=json.dumps(payload),
            )
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            raise SystemExit(e)
        return monitor_id
    else:
        try:
            response = requests.post(
                base,
                headers=h,
                data=json.dumps(payload),
            )
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            raise SystemExit(e)
        return response.json().get("id")