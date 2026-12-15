#!/usr/bin/python
"""
Shared DataDog API helpers used by all monitor/synthetic modules.
"""

import os
import json
import time

import requests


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


# Temporary Datadog API errors are retried, waiting 2, 4 and 8 seconds.
MAX_RETRIES = 3
BACKOFF_SECONDS = 2
RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
# A POST creates something. After a 500, 502, 504 or a lost connection Datadog
# may already have created it, and sending it again would make a duplicate.
# create() handles those errors by looking for the new item first.
RETRY_STATUS_CODES_POST = {429, 503}


def request(method, url, **kwargs):
    """
    Send a Datadog API request, retrying temporary errors. Returns the last
    response, so the caller still handles an error that does not go away.
    """
    is_post = method == "POST"
    retry_codes = RETRY_STATUS_CODES_POST if is_post else RETRY_STATUS_CODES
    delay = BACKOFF_SECONDS
    for attempt in range(MAX_RETRIES + 1):
        last_attempt = attempt == MAX_RETRIES
        wait = delay
        try:
            response = requests.request(method, url, **kwargs)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if is_post or last_attempt:
                raise
            reason = type(e).__name__
        else:
            if response.status_code not in retry_codes or last_attempt:
                return response
            reason = "HTTP {}".format(response.status_code)
            reset = response.headers.get("X-RateLimit-Reset", "")
            if response.status_code == 429 and reset.isdigit():
                wait = max(int(reset), 1)

        print("  {} from Datadog ({} {}), retry {} of {} in {}s".format(
            reason, method, url, attempt + 1, MAX_RETRIES, wait))
        time.sleep(wait)
        delay *= 2


# Tests Datadog refused (HTTP 4xx other than 429): bad test settings, which
# sending them again cannot fix. The run goes on with the other tests and
# fails at the end with this list (see monitor_update_csv.main).
REJECTED = []


class Rejected(Exception):
    """Datadog refused a test's settings (HTTP 4xx, not 429)."""


def _is_rejection(status):
    return status is not None and 400 <= status < 500 and status != 429


def _error_detail(response):
    """
    Datadog's reason for an error, from the response body. A long message
    (e.g. one that repeats a whole step) is cut in the middle, so its start
    and its end, where Datadog says what is wrong, are both shown.
    """
    try:
        body = response.json()
        errors = body.get("errors") if isinstance(body, dict) else None
        text = "; ".join(str(e) for e in errors) if errors else json.dumps(body)
    except ValueError:
        text = response.text or ""
    if len(text) > 900:
        text = "{} ... [{} characters cut] ... {}".format(text[:300], len(text) - 900, text[-600:])
    return text


def create(url, payload, find_existing, id_key):
    """
    Create a test or monitor and return its id. After an error where Datadog
    may already have created it, look it up by name with *find_existing*
    before sending it again, so a retry never makes a duplicate.
    """
    delay = BACKOFF_SECONDS
    for attempt in range(MAX_RETRIES + 1):
        try:
            response = request("POST", url, headers=headers(), data=json.dumps(payload))
            response.raise_for_status()
            return response.json().get(id_key)
        except requests.exceptions.RequestException as e:
            status = e.response.status_code if e.response is not None else None
            if _is_rejection(status):
                raise Rejected("{} ({})".format(e, _error_detail(e.response)))
            if status is None:
                unclear = isinstance(
                    e, (requests.exceptions.ConnectionError, requests.exceptions.Timeout))
            else:
                # request() has already retried RETRY_STATUS_CODES_POST.
                unclear = status in RETRY_STATUS_CODES - RETRY_STATUS_CODES_POST
            if not unclear or attempt == MAX_RETRIES:
                raise SystemExit(e)
            reason = "HTTP {}".format(status) if status else type(e).__name__

        print("  {} from Datadog while creating {}, retry {} of {} in {}s".format(
            reason, payload["name"], attempt + 1, MAX_RETRIES, delay))
        time.sleep(delay)
        delay *= 2
        existing_id = find_existing(payload["name"])
        if existing_id:
            return existing_id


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


# Tests piloting the Layered Monitoring Strategy (v2.6, Layer 1). Only the
# projects listed here get the strategy's test names, frequency, retry, failure
# duration, tags and extra API assertions; every other test is built exactly as
# before. Adding a test here renames it, so delete the old one in Datadog.
#
# The key is the CSV Project_Acronym (lower case).
#   app / team   values for the app: and team: tags
#   services     CSV Endpoint_Name (lower case) -> service: tag value
#                (an endpoint not listed gets "<app>-<endpoint name>")
#   only_endpoints  optional: CSV Endpoint_Names (lower case) in the pilot. The
#                project's other tests do not change. Leave it out to include
#                the whole project.
#
# What each test checks comes from the CSV, for every project.
STRATEGY_PILOT = {
    "cbioportal": {
        "app": "cbioportal",
        "display_name": "cBioPortal",
        "team": "devops",
        "services": {
            "portal": "cbio-site",
            "study summary": "cbio-site",
            "api cancer types": "cbio-backend",
            "api public virtual studies": "cbio-session",
        },
    },
}

# Strategy L1: one fast retry ~5 s after a failure, then the test must keep
# failing for one full run interval (5 min prod, 15 min lower tiers) before it
# alerts. Datadog counts that time from the first failed run, so the alert
# fires on the 2nd consecutive failed run ("≥2 consecutive runs (or ≥3–5
# minutes)" in the strategy). One location is used, so persistence over time
# replaces the strategy's ">=2 of 3 locations" rule.
_PILOT_TICK = {"prod": 300, "other": 900}  # 5 min prod, 15 min lower tiers
_PILOT_RETRY = {"count": 1, "interval": 5000}  # interval in ms
_PILOT_RESPONSE_TIME_MS = 2000


def pilot_config(project, endpoint_name):
    """The test's STRATEGY_PILOT entry, or None if the test is not in the pilot."""
    config = STRATEGY_PILOT.get((project or "").strip().lower())
    if not config:
        return None
    only = config.get("only_endpoints")
    if only and (endpoint_name or "").strip().lower() not in only:
        return None
    return config


def _pilot_tier_key(tier):
    return "prod" if tier.lower() == "prod" else "other"


def tick_every(tier, project, endpoint_name):
    """
    Synthetic-test run interval.

    Pilot tests: 5 min in prod, 15 min elsewhere (strategy L1).
    Everyone else: 10 min in prod, 30 min elsewhere.
    """
    if pilot_config(project, endpoint_name):
        return _PILOT_TICK[_pilot_tier_key(tier)]
    return 600 if tier.lower() == "prod" else 1800


def failure_options(project, tier, endpoint_name):
    """
    Extra synthetic options for pilot tests: one fast retry plus
    min_failure_duration of one run interval (5 min prod, 15 min lower
    tiers). The time counts from the first failed run, so the alert fires on
    the 2nd consecutive failed run and a single failed run never alerts.
    Returns {} for all other tests.
    """
    if not pilot_config(project, endpoint_name):
        return {}
    return {
        "retry": dict(_PILOT_RETRY),
        "min_failure_duration": _PILOT_TICK[_pilot_tier_key(tier)],
    }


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
    return [
        "project:{}".format(project.lower()),
        "tier:{}".format(tier.lower()),
    ]


def synthetic_test_name(project, tier, journey):
    """
    Datadog name of a synthetic test. Tests are matched by exact name on every
    sync, so changing this creates new tests: delete the old ones first.

    Pilot tests use '<App> - <journey> (<env>)', e.g.
    'cBioPortal - API Cancer Types (prod)'. The environment is
    appended so the four tiers stay unique. Everyone else keeps
    '<PROJECT> <Tier> <journey> Monitor'.
    """
    config = pilot_config(project, journey)
    if not config:
        return "{} {} {} Monitor".format(project, tier, journey)
    app = config.get("display_name") or config["app"]
    return "{} - {} ({})".format(app, journey, tier.lower())


def synthetic_tags(project, tier, endpoint_name):
    """
    Tags for a synthetic test.

    Pilot tests use the strategy's tag standard: service, env, app, team,
    and tier:page (the test is allowed to notify -- every pilot test does
    today). Here tier: means notification tier, so the environment moves to
    env:. Everyone else keeps default_tags (project:, tier:<environment>).
    """
    config = pilot_config(project, endpoint_name)
    if not config:
        return default_tags(project, tier)

    endpoint = (endpoint_name or "").strip().lower()
    service = config["services"].get(endpoint) or "{}-{}".format(
        config["app"], endpoint.replace(" ", "-")
    )
    return [
        "service:{}".format(service),
        "env:{}".format(tier.lower()),
        "app:{}".format(config["app"]),
        "team:{}".format(config["team"]),
        "tier:page",
    ]


def pilot_api_assertions(project, endpoint_name):
    """
    Assertions every API test in the pilot gets, per the strategy's API
    checklist. Empty for other tests. What the response must contain comes
    from the CSV (Endpoint_Query script and text_assertions).
    """
    if not pilot_config(project, endpoint_name):
        return []
    return [
        # A proxy/WAF HTML error page fails.
        {
            "type": "header",
            "property": "content-type",
            "operator": "contains",
            "target": "application/json",
        },
        # Generous; catches slow but working degradation.
        {
            "type": "responseTime",
            "operator": "lessThan",
            "target": _PILOT_RESPONSE_TIME_MS,
        },
    ]


def split_texts(value):
    """A CSV text cell split on "|" into its non-blank, trimmed texts."""
    return [t.strip() for t in (value or "").split("|") if t.strip()]


def text_assertions(api):
    """
    API-test body checks from the CSV text columns, separated by "|":
      Validation_Text  each text must be in the response body
      Error_Text       each text must NOT be in the response body
    More error texts can also come from the Endpoint_Query script
    (set_api_multistep_monitor._parse_error_texts).
    """
    return [
        {"type": "body", "operator": "contains", "target": text}
        for text in split_texts(api.get("text"))
    ] + error_text_assertions(api)


def error_text_assertions(api):
    """Body checks from Error_Text: each text must NOT be in the response."""
    return [
        {"type": "body", "operator": "doesNotContain", "target": text}
        for text in split_texts(api.get("error_text"))
    ]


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


def find_synthetic_test(name):
    """
    Return the public_id of an existing DataDog synthetic test whose name
    exactly matches *name*, or None if not found.
    """
    try:
        response = request(
            "GET",
            "{}/api/v1/synthetics/tests".format(dd_api_base()),
            headers=headers(),
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as e:
        raise SystemExit(e)

    for test in response.json().get("tests", []):
        if test.get("name") == name:
            return test.get("public_id")
    return None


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
            response = request(
                "PUT",
                "{}/{}".format(base, public_id),
                headers=h,
                data=json.dumps(payload),
            )
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            status = e.response.status_code if e.response is not None else None
            if _is_rejection(status):
                raise Rejected("{} ({})".format(e, _error_detail(e.response)))
            raise SystemExit(e)
        return public_id
    else:
        # DataDog create endpoint: POST /api/v1/synthetics/tests/api  (or /browser)
        endpoint = "{}/{}".format(base, test_type)
        return create(endpoint, payload, find_synthetic_test, "public_id")


def upsert_and_report(monitor_name, test_type, payload):
    """
    Find-or-create + upsert + status prints, shared by every synthetic
    monitor module's setmonitor(). Returns the public_id.
    """
    public_id = find_synthetic_test(monitor_name)
    if public_id:
        print("{} already exists, updating with latest configuration.".format(monitor_name))
    else:
        print("{} not found, creating.".format(monitor_name))

    try:
        public_id = upsert_synthetic_test(public_id, test_type, payload)
    except Rejected as e:
        # Sending the same settings again gets the same answer, so it is not
        # retried: report why, skip this test, and go on with the others.
        print("ERROR: Datadog rejected {}, skipped: {}".format(monitor_name, e))
        REJECTED.append("{}: {}".format(monitor_name, e))
        return None
    print("{} upserted (public_id: {}).".format(monitor_name, public_id))
    return public_id


def find_monitor(name):
    """
    Return the id of an existing DataDog metric monitor whose name exactly
    matches *name*, or None if not found.
    """
    try:
        response = request(
            "GET",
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
            response = request(
                "PUT",
                "{}/{}".format(base, monitor_id),
                headers=h,
                data=json.dumps(payload),
            )
            response.raise_for_status()
        except requests.exceptions.RequestException as e:
            raise SystemExit(e)
        return monitor_id
    else:
        return create(base, payload, find_monitor, "id")