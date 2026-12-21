#!/usr/bin/python
"""
DataDog SSL certificate synthetic tests -- staged renewal reminders.

Replaces: New Relic Cert Check monitor (syntheticsCreateCertCheckMonitor)

Goal: treat certificate alerts as renewal reminders, not escalating noise.

    30 days before expiry  -> one notice
    20 days before expiry  -> one notice, only if still not renewed
    last 7 days            -> one reminder per day until renewed
    renewed cert detected  -> everything resolves, reminders stop

A single Datadog synthetic test is pass/fail, so it can only notify on a
state change (plus an optional fixed renotify interval). Three stages
therefore need three SSL tests against the same host, each with its own
threshold and notification behaviour:

    stage  assertion (fails when)     renotify       sends recovery?
    -----  -------------------------  -------------  ---------------
    30d    cert expires in < 30 days  never          yes ("renewed")
    20d    cert expires in < 20 days  never          no  (silent)
     7d    cert expires in <  7 days  every 24 h     no  (silent)

Why this tracks the real certificate and not a ticket: every test does a
live TLS handshake with the host and asserts on the expiry date of the
certificate actually served. Nothing resolves until that served
certificate has more than 30 days left, i.e. the renewed certificate is
installed and reachable. Creating a ticket, acknowledging or muting does
not change the result.

Only the 30d stage sends a recovery message, so a renewal produces exactly
one "renewed certificate detected" notification no matter how many stages
were alerting. The 20d and 7d stages put their @-handles inside
{{#is_alert}} only, so their own recoveries notify nobody.

Tests run once a day (same as the New Relic EVERY_DAY period). A renewal
is therefore detected, and the reminders stop, within 24 hours of the new
certificate going live.

No downtimes are applied to these tests (the caller skips them): an
expiring certificate is not something a maintenance window should hide,
and a recurring downtime could swallow the daily final-week reminder.

Created only for Prod Portal endpoints (caller decides when to invoke this).
"""

from urllib.parse import urlparse

from monitors import dd_client


TICK_EVERY = 86400  # seconds; check the certificate once a day
DAILY_MINUTES = 24 * 60  # renotify interval for the final-week reminders

# (days threshold, name suffix, renotify interval in minutes or None, notify on recovery)
# The 30d stage keeps the original monitor name so the existing test is
# updated in place (keeps its history).
STAGES = (
    (30, "", None, True),
    (20, " - 20 Days", None, False),
    (7, " - 7 Days", DAILY_MINUTES, False),
)

# --- Notification template variables (resolved by Datadog at send time) ---
# Certificate validity end date, epoch milliseconds.
_VALID_TO = "synthetics.attributes.result.cert.valid.to"
_EXPIRES_LOCAL = "{{local_time '%s' 'America/New_York'}}" % _VALID_TO
_DAYS_LEFT = (
    '{{eval "int((%s - synthetics.attributes.result.testFinishedAt) / 86400000)"}}'
    % _VALID_TO
)
_SERIAL = "{{synthetics.attributes.result.cert.serialNumber}}"
_FAILURE_CODE = "synthetics.attributes.result.failure.code"
_FAILURE_MSG = "{{synthetics.attributes.result.failure.message}}"


def _stage_message(monitor_name, domain, days, renotify, notify_recovery, notification):
    """
    Build the Slack/email body for one stage.

    Every alert names the host, the served certificate's serial number, its
    expiry date and days remaining, and states that a renewed certificate
    has NOT been detected yet. The recovery (30d stage only) states that
    the renewed certificate HAS been detected and shows its new expiry.

    A failed handshake (DNS, timeout, connection refused) also fails the
    assertion. That is called out separately so nobody mistakes a network
    problem for an expiring certificate.
    """
    link = "{}/synthetics/details/{{{{synthetics.attributes.test.id}}}}".format(
        dd_client.dd_app_base()
    )

    if days == 30:
        headline = "first notice: certificate expires in under 30 days"
        next_step = (
            "Next notice at 20 days if still not renewed, then daily for the "
            "final 7 days."
        )
    elif days == 20:
        headline = "second notice: certificate still not renewed, under 20 days left"
        next_step = "Daily reminders start at 7 days if still not renewed."
    else:
        headline = "FINAL WEEK: certificate expires in under 7 days"
        next_step = (
            "This reminder repeats once a day until the renewed certificate "
            "is detected."
        )

    reminder_tag = (
        "{{#is_renotify}}(daily reminder) {{/is_renotify}}" if renotify else ""
    )

    alert = (
        "{{#is_alert}}\n"
        "{{#is_exact_match \"%(fcode)s\" \"INCORRECT_ASSERTION\"}}\n"
        "🔔 %(title)s %(reminder)s— %(headline)s\n"
        "Certificate: %(domain)s:443 (serial %(serial)s)\n"
        "Expires: %(expires)s (%(days_left)s days left)\n"
        "Renewed certificate detected: NO — the host is still serving the "
        "expiring certificate.\n"
        "%(next_step)s\n"
        "{{/is_exact_match}}\n"
        "{{^is_exact_match \"%(fcode)s\" \"INCORRECT_ASSERTION\"}}\n"
        "⚠️ %(title)s — could not check the certificate on %(domain)s:443\n"
        "%(fmsg)s\n"
        "This is a connection/handshake failure, not an expiry finding.\n"
        "{{/is_exact_match}}\n"
        "\n"
        "[View Monitor](%(link)s)\n"
        "\n"
        "%(notification)s\n"
        "{{/is_alert}}\n"
    )

    recovery = ""
    if notify_recovery:
        recovery = (
            "\n"
            "{{#is_recovery}}\n"
            "✅ %(title)s — renewed certificate detected\n"
            "Certificate: %(domain)s:443 (serial %(serial)s)\n"
            "New expiry: %(expires)s (%(days_left)s days left)\n"
            "Renewed certificate detected: YES — confirmed in place. "
            "All certificate reminders for this host are resolved.\n"
            "\n"
            "[View Monitor](%(link)s)\n"
            "\n"
            "%(notification)s\n"
            "{{/is_recovery}}\n"
        )

    return (alert + recovery) % {
        "title": monitor_name,
        "reminder": reminder_tag,
        "headline": headline,
        "domain": domain,
        "serial": _SERIAL,
        "expires": _EXPIRES_LOCAL,
        "days_left": _DAYS_LEFT,
        "next_step": next_step,
        "fcode": _FAILURE_CODE,
        "fmsg": _FAILURE_MSG,
        "link": link,
        "notification": notification,
    }


def _monitor_options(renotify):
    options = dd_client.synthetic_monitor_options()
    if renotify:
        options["renotify_interval"] = renotify
    return options


def setmonitor(project, tier, api, notification):
    """
    Create/update the three staged SSL tests for this host.
    Returns the list of their public_ids (30d, 20d, 7d).
    """
    base_name = "{} {} Certificate Monitor".format(project, tier)
    # SSL tests take a bare hostname; drop scheme, path, query, and port
    domain = urlparse(api["url"]).hostname
    locations = dd_client.synthetics_location(api["location"])

    public_ids = []
    for days, suffix, renotify, notify_recovery in STAGES:
        monitor_name = base_name + suffix
        payload = {
            "config": {
                "assertions": [
                    # Fails when the served certificate expires in fewer than `days` days
                    {"operator": "isInMoreThan", "type": "certificate", "target": days},
                ],
                "request": {
                    "host": domain,
                    "port": 443,
                },
            },
            "locations": locations,
            "message": _stage_message(
                monitor_name, domain, days, renotify, notify_recovery, notification
            ),
            "name": monitor_name,
            "options": {
                "tick_every": TICK_EVERY,
                "monitor_options": _monitor_options(renotify),
                # Retry transient failures before alerting. These checks run
                # only once a day from a single location, so without retries
                # a lone network/handshake blip would fire a false alert even
                # when the certificate is valid.
                "retry": {"count": 2, "interval": 5000},  # interval in ms
            },
            "status": "live",
            "tags": dd_client.default_tags(project, tier)
            + ["cert-stage:{}d".format(days)],
            "type": "api",
            "subtype": "ssl",
        }
        public_ids.append(dd_client.upsert_and_report(monitor_name, "api", payload))

    return public_ids
