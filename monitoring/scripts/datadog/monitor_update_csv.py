#!/usr/bin/python
"""
DataDog monitoring automation — CSV-driven entrypoint.

Reads the same FNL-Monitoring-List.csv used by the New Relic scripts and
provisions the equivalent DataDog resources:
  - Synthetic tests (API HTTP, multi-step API, browser, SSL)
  - Metric alert monitors (ALB, ECS Fargate, OpenSearch)

Required environment variables:
  DD_API_KEY              DataDog API key
  DD_APP_KEY              DataDog application key
  DD_ALERT_EMAIL          Fallback alert email (used when CSV Alert_Email is blank)
  DD_PRIVATE_LOCATION_ID  Private synthetics location ID (e.g. pl:name:abc123)
  DD_SITE                 Optional — DataDog site, defaults to datadoghq.com

DataDog Slack notifications use @slack-<workspace>-<channel> syntax. The
Slack_Channel values in the CSV are channel IDs; these must match a channel
name configured in the DataDog Slack integration. Update the slack_channel
handling in _make_notification() if your workspace uses a different scheme.

CSV column "Location" — where each synthetic test runs from. The value is
not case-sensitive.
  Public    DataDog's managed location (public internet). Use for endpoints
            that are publicly reachable.
  Private   Our private location inside the AWS network. Required for
            endpoints whose DNS only resolves internally, which is most
            Dev/Qa/Stage hosts.
  (blank)   Defaults to Private, which can reach both internal and public
            endpoints. Still worth setting explicitly.
An unrecognised value stops the run so the CSV can be corrected.

HOW TO ADD A TEST FOR ANY PROJECT: fill in the columns of one CSV row with
plain text. No XPath, no code and no Python changes are needed: the script
finds each text on the page (see monitors/synthetics/text_checks.py).
  Project_Name, Project_Acronym, Program, Tier, Endpoint_Name
                   which test this is. The Datadog test name is built from
                   them, so keep them the same or a new test is created.
  URL              the page or API to test.
  Click_Steps      ONLY the clicks a user makes, in order, split by |.
                     Optional() Continue | Datasets
                   "Optional()" in front = the test goes on if it is not there
                   (a popup). Optional clicks do not open a new page.
  Validation_Text  ONLY the texts that MUST be shown, split by |.
                   Texts with no label are checked first, before any click.
                   Write "After(<click>):" before the texts to check after
                   that click, optional clicks too (the click name as in
                   Click_Steps):
                     After(Continue): Pediatric Cancer Studies | After(Datasets): Reference | Endpoint_query()
                   A click with no checks after it needs no label.
                   URL-only test: the text must be in the response.
  Error_Text       ONLY the texts that must NOT be shown, split by |.
                   Page: checked at the end. URL-only: not in the response.
                   Click_Steps, Validation_Text and Error_Text are for browser
                   (page and journey) tests. Not used on an API test.
  Endpoint_Query   an $http script for an API test, with ALL its checks:
                     assert.equal(response.statusCode, 200, '...');
                     assert.ok(Array.isArray(body), '...');
                     assert.ok(!response.body.includes('"error"'), '...');
                   (the last form = this text must NOT be in the response).
                   On a page row it is the
                   page's API check; write "Endpoint_query()" in Validation_Text to
                   choose when it runs (else it runs after the clicks).
  Slack_Channel    where alerts go. Location: Public or Private.

A text to check in Validation_Text can be:
  plain text        a shown element whose text contains it; upper/lower
                    case does not matter. A click needs the exact text.
  Endpoint_query()  run the Endpoint_Query API check here.
Do not use | inside a text.

How the script finds a text: anywhere in the page body, including iframes,
the banner, menus, footer, open dropdowns, chart labels, and an element's
alt / aria-label / title / placeholder / value (icon buttons, images,
inputs). Copies in common hidden places (a closed dropdown, a mobile-only
menu, hidden elements) are skipped. Before a click, the test waits up to
15 s for a link or button with the text ("Ready to click"). Not found:
text split over several tags (type one part of it) or drawn in an image.

Example (cBioPortal Portal):
  Click_Steps      Optional() Continue | Datasets
  Validation_Text  After(Continue): Pediatric Cancer Studies | After(Datasets): Reference | Endpoint_query()
  Error_Text       Request has been terminated | Unsuccessful HTTP response
Runs: Click Continue (if shown) -> Pediatric Cancer Studies shown -> Click
Datasets -> Reference shown -> API check -> error texts not shown.

Example (Datasharing Hub About ODS, checks only after the last click):
  Click_Steps      Optional() Continue | About | About the Office of Data Sharing
  Validation_Text  After(About the Office of Data Sharing): About the NCI
                   Office of Data Sharing (ODS) | Joe Flores-Toro, Ph.D.

Which test is made: Endpoint_Query alone -> API test; Click_Steps,
Validation_Text or Browser_Query on a page -> browser test; URL only ->
simple HTTP test (Error_Text alone keeps it a simple HTTP test).
An "SSL" test is added for the Prod row named Portal.
(An older row with ONE Validation_Text and nothing else keeps its original
single-element check.)

OLDER FORMAT, still read: Browser_Query with a CONFIG block. New rows should
use the columns above instead.

User journey and page error texts (optional, any project): put this in
Browser_Query. Each list can be left out. List names can be in any case.
  const CONFIG = {
      STEPS: [
          'Continue (optional)',
          'Check: Home Page Heading',
          'Explore Studies',
          'Check: Study Name',
          'Check: Table has rows: //table//tbody/tr',
          'Check: Endpoint_query()'
      ],
      ERROR_TEXTS: [
          'Something went wrong'
      ]
  };
  STEPS    the whole journey, run top to bottom, in the order written.
           'Explore Studies'   click it, by the full text a user sees
                               (upper/lower case does not matter). The click
                               itself waits for it and fails if it is not
                               there, so no 'Check:' is needed before it.
           'Check: Study Name' look for it, do not click it. Use it for
                               things you do not click (a value, a chart, a
                               heading). Pick a text that is not on the page
                               before the click, or it can pass too early.
           'Check: <step name>: <XPath>'  when text alone is not enough.
           'Check: Endpoint_query()'  run the row's Endpoint_Query API check here.
                               Without it, the API check runs after STEPS.
           '... (optional)'    the test goes on if it is not there, e.g. a
                               popup. Optional lines at the start of STEPS
                               run before the Validation_Text check.
  ERROR_TEXTS  texts that must NOT be on the page at the end.
  CHECKS   older form, still read: same as 'Check: ' lines at the end of
           STEPS.
  Order in the test: reload, popup, Validation_Text, the rest of STEPS
  (with 'Check: Endpoint_query()' where it is written; without it, the API check runs
  after STEPS), ERROR_TEXTS.
  Put a text that contains ' in double quotes. Do not add // comments.
  An unknown list name (e.g. a typo like ERROR_TEXT) is skipped with a
  WARNING in the run log, so check the log after adding a row.
The test opens the row's URL. To add a journey to a site, add a NEW row with
its own Endpoint_Name. Filling Browser_Query on an existing API-test row can
change that test's type, which Datadog may reject, and a rejected test stops
the run.

New CSV columns (all optional — leave Downtime_Start blank to skip):
  Downtime_Start   "HH:MM" 24-hour local start time, e.g. "19:00"
  Downtime_End     "HH:MM" 24-hour local end time, e.g. "07:00"
  Downtime_TZ      IANA timezone, e.g. "America/New_York"
  Downtime_Days    optional comma list of weekdays, e.g. "MO,TU,WE,TH,FR"
                    (blank = every day)

Slack channel display (runs after all monitors are created/updated):
  Turns off the "Tags" section in Slack alerts by setting display.tags =
  false on every Slack channel in the CSV's Slack_Channel column. Other
  display settings and the monitors' own tags are left alone. Needs the
  DD_APP_KEY user to have the "Integrations Manage" permission; problems are
  logged as warnings and never fail the run. The Slack account and channel
  are parsed from each Slack_Channel value. See
  monitors/integrations/set_slack_channel_display.py.

Usage:
    python3 monitor_update_csv.py -f <CSV_URL>
    python3 monitor_update_csv.py -f <CSV_URL> --skip-slack-display
        Normal run without the Slack display step.
"""

import sys
import getopt
import json
import os
import csv
import codecs
import contextlib
import datetime

import requests

from monitors import dd_client
from monitors.synthetics import (
    set_api_http_monitor,
    set_api_multistep_monitor,
    set_browser_monitor,
    set_ssl_monitor,
)
from monitors.alerts.fargate import (
    set_fargate_cpu_monitor,
    set_fargate_mem_monitor,
    set_fargate_restarts_monitor,
)
from monitors.alerts.alb import (
    set_alb_4xx_monitor,
    set_alb_5xx_monitor,
    set_alb_target_5xx_monitor,
    set_alb_response_time_monitor,
    set_alb_tls_monitor,
    set_alb_unhealthy_hosts_monitor,
)
from monitors.alerts.opensearch import set_os_cluster_red_monitor
from monitors.downtime import set_recurring_downtime
from monitors.integrations import set_slack_channel_display


USAGE = "monitor_update_csv.py -f <file> [--skip-slack-display]"


def main(argv):
    try:
        opts, args = getopt.getopt(
            argv, "hf:", ["file=", "skip-slack-display"]
        )
    except getopt.GetoptError:
        print("File URL required:   " + USAGE)
        sys.exit(2)

    input_url = None
    skip_slack_display = False
    for opt, arg in opts:
        if opt == "-h":
            print(USAGE)
            sys.exit()
        elif opt in ("-f", "--file"):
            input_url = arg
        elif opt == "--skip-slack-display":
            skip_slack_display = True

    if not input_url:
        print("File URL required:   " + USAGE)
        sys.exit(2)

    setMonitors(input_url)
    setSynthetics(input_url)

    # Runs after every monitor is created or updated. Never fails the run.
    if skip_slack_display:
        print("Skipping Slack channel display step (--skip-slack-display).")
    else:
        set_slack_channel_display.ensure_slack_tags_hidden(
            _slack_channels(input_url)
        )

    # Tests Datadog refused were skipped so the rest could run; fail now so
    # the workflow shows red and lists them with Datadog's reason.
    if dd_client.REJECTED:
        print()
        print("{} test(s) were rejected by Datadog and NOT updated:".format(
            len(dd_client.REJECTED)))
        for line in dd_client.REJECTED:
            print("  - " + line)
        sys.exit(1)


def _slack_channels(input_url):
    """Unique, non-empty Slack_Channel values from the CSV, in file order."""
    channels = []
    with contextlib.closing(requests.get(input_url, stream=True)) as csvfile:
        for row in csv.DictReader(codecs.iterdecode(csvfile.iter_lines(), "utf-8")):
            value = (row.get("Slack_Channel") or "").strip()
            if value and value not in channels:
                channels.append(value)
    return channels


def _make_notification(alert_email, slack_channel):
    """Build the @-mention notification string embedded in every DD monitor message."""
    parts = []
    # DataDog email: "@<address>". There is no "@email:" prefix; with one,
    # Datadog reads "@email" as the handle and prints ":<address>" as text
    # (and the email is not delivered).
    if alert_email:
        parts.append("@{}".format(alert_email.strip().lstrip("@")))
    # DataDog Slack: @slack-<workspace>-<channel-name>
    # The CSV stores channel IDs; update accordingly once your DD Slack
    # integration is configured with matching channel names.
    if slack_channel:
        parts.append("@slack-{}".format(slack_channel))
    return " ".join(parts)

def _maybe_set_downtime(row, monitor_id, label):
    """
    Reads Downtime_Start / Downtime_End / Downtime_TZ / Downtime_Days from
    the CSV row and, if present, schedules/updates a recurring downtime for
    the given monitor_id. No-ops silently if Downtime_Start is blank.
    """
    downtime_start = (row.get("Downtime_Start") or "").strip()
    if not downtime_start:
        return

    if not monitor_id:
        print(
            "  Skipping downtime for {} — monitor was not created "
            "(or its ID wasn't returned) this run.".format(label)
        )
        return

    downtime_end = (row.get("Downtime_End") or "").strip()
    downtime_tz = (row.get("Downtime_TZ") or "UTC").strip()
    days_raw = (row.get("Downtime_Days") or "").strip()
    days_of_week = [d.strip().upper() for d in days_raw.split(",")] if days_raw else None

    if not downtime_end:
        print(
            "  Skipping downtime for {} — Downtime_Start given but "
            "Downtime_End is blank.".format(label)
        )
        return

    # First occurrence date: today, in whatever local date the box running
    # this script considers "today". Since the schedule recurs daily (or on
    # specific weekdays) indefinitely, the exact first date mostly just
    # needs to be "on or before now" — Datadog will roll forward to the
    # next valid occurrence per the rrule.
    start_date = datetime.date.today().isoformat()

    print(
        "  Scheduling downtime for {}: {}-{} {} (days={})".format(
            label, downtime_start, downtime_end, downtime_tz, days_of_week or "daily"
        )
    )

    set_recurring_downtime.setdowntime(
        monitor_id=monitor_id,
        downtime_start=downtime_start,
        downtime_end=downtime_end,
        timezone=downtime_tz,
        message="Auto-scheduled: service shut down for cost savings during this window.",
        days_of_week=days_of_week,
        start_date=start_date,
    )

# Lower-tier CSV rows have shown up spelled several ways for the same
# environment (Dev/dev, QA/Qa/qa, Stage/stage). Monitor names embed the tier
# verbatim, so without this, 'PROJECT QA Portal Monitor' and
# 'PROJECT qa Portal Monitor' would be two live monitors for one environment.
# Prod is deliberately excluded: Popsci's rows use lowercase 'prod' while
# every other project uses 'Prod', and normalising that here would rename
# Popsci's already-live monitor into a duplicate instead of updating it.
_LOWER_TIER_CANONICAL = {"dev": "Dev", "qa": "Qa", "stage": "Stage", "perf": "Perf"}


def _canonical_tier(raw_tier):
    """Normalise non-prod tier spelling; prod passes through unchanged."""
    tier = (raw_tier or "").strip()
    return _LOWER_TIER_CANONICAL.get(tier.lower(), tier)


def _is_blank_csv_row(row):
    """Return whether a CSV row contains only empty or whitespace values."""
    return not any(isinstance(value, str) and value.strip() for value in row.values())


def setMonitors(input_url):
    """Provision infrastructure metric-alert monitors (ALB, Fargate, OpenSearch)."""
    with contextlib.closing(requests.get(input_url, stream=True)) as csvfile:
        data = csv.DictReader(codecs.iterdecode(csvfile.iter_lines(), "utf-8"))
        tiers_set = []

        for row in data:
            if _is_blank_csv_row(row):
                continue

            project = row["Project_Acronym"].upper()
            tier = _canonical_tier(row["Tier"])
            alert_email = row["Alert_Email"] or os.getenv("DD_ALERT_EMAIL", "")
            slack_channel = row["Slack_Channel"]
            resources = [r.strip() for r in row["Monitored_Resources"].split(",")]
            notification = _make_notification(alert_email, slack_channel)

            if project + "-" + tier not in tiers_set:
                print()
                print("Adding Monitor Configuration For: {} {}".format(project, tier))
                print()

                if "opensearch" in resources:
                    print("adding opensearch config")
                    monitor_id = set_os_cluster_red_monitor.setmonitor(project, tier, notification)
                    _maybe_set_downtime(row, monitor_id, "{} {} opensearch".format(project, tier))

                if "alb" in resources:
                    print("adding alb config")
                    monitor_id = set_alb_4xx_monitor.setmonitor(project, tier, notification)
                    _maybe_set_downtime(row, monitor_id, "{} {} alb-4xx".format(project, tier))

                    monitor_id = set_alb_5xx_monitor.setmonitor(project, tier, notification)
                    _maybe_set_downtime(row, monitor_id, "{} {} alb-5xx".format(project, tier))

                    monitor_id = set_alb_target_5xx_monitor.setmonitor(project, tier, notification)
                    _maybe_set_downtime(
                        row, monitor_id, "{} {} alb-target-5xx".format(project, tier)
                    )

                    monitor_id = set_alb_response_time_monitor.setmonitor(project, tier, notification)
                    _maybe_set_downtime(
                        row, monitor_id, "{} {} alb-response-time".format(project, tier)
                    )

                    monitor_id = set_alb_tls_monitor.setmonitor(project, tier, notification)
                    _maybe_set_downtime(row, monitor_id, "{} {} alb-tls".format(project, tier))

                    monitor_id = set_alb_unhealthy_hosts_monitor.setmonitor(project, tier, notification)
                    _maybe_set_downtime(
                        row, monitor_id, "{} {} alb-unhealthy-hosts".format(project, tier)
                    )

                if "fargate" in resources:
                    print("adding fargate config")
                    monitor_id = set_fargate_cpu_monitor.setmonitor(project, tier, notification)
                    _maybe_set_downtime(
                        row, monitor_id, "{} {} fargate-cpu".format(project, tier)
                    )

                    monitor_id = set_fargate_mem_monitor.setmonitor(project, tier, notification)
                    _maybe_set_downtime(
                        row, monitor_id, "{} {} fargate-mem".format(project, tier)
                    )

                    monitor_id = set_fargate_restarts_monitor.setmonitor(project, tier, notification)
                    _maybe_set_downtime(
                        row, monitor_id, "{} {} fargate-restarts".format(project, tier)
                    )

                tiers_set.append(project + "-" + tier)


def setSynthetics(input_url):
    """Provision DataDog Synthetic tests for each endpoint row in the CSV."""
    with contextlib.closing(requests.get(input_url, stream=True)) as csvfile:
        data = csv.DictReader(codecs.iterdecode(csvfile.iter_lines(), "utf-8"))

        for row in data:
            if _is_blank_csv_row(row):
                continue

            project = row["Project_Acronym"].upper()
            tier = _canonical_tier(row["Tier"])
            endpoint_name = row["Endpoint_Name"]
            monitor_url = row["URL"]
            alert_email = row["Alert_Email"] or os.getenv("DD_ALERT_EMAIL", "")
            slack_channel = row["Slack_Channel"]
            notification = _make_notification(alert_email, slack_channel)
            label = "{} {} {}".format(project, tier, endpoint_name)

            print()
            print("Adding Synthetics Configuration For: {}".format(label))
            print()

            api = {
                "name": endpoint_name,
                "url": monitor_url,
                # The CSV "Location" column ("Public" or "Private") decides
                # where the test runs from -- see synthetics_location() in
                # dd_client.py. Lowercased here so the comparison downstream
                # is not affected by how the value was typed in the sheet.
                "location": (row.get("Location") or "").strip().lower(),
                "query": row["Endpoint_Query"],
                "browser_query": row["Browser_Query"],
                "text": row["Validation_Text"],
                # Optional column; older copies of the CSV do not have it.
                "error_text": row.get("Error_Text") or "",
                "click_steps": row.get("Click_Steps") or "",
            }
            # On a web page row, an Endpoint_Query script checks the API behind
            # the page. It becomes a step in the browser test instead of an
            # API test.
            api["api_check_script"] = set_browser_monitor.page_api_script(api)
            if api["api_check_script"]:
                api["query"] = ""

            monitor_id = None

            if api["query"]:
                # NR Scripted API → DD multi-step API test
                monitor_id = set_api_multistep_monitor.setmonitor(project, tier, api, notification)
            elif (
                api["browser_query"]
                or api["click_steps"]
                or api["text"]
                or api["api_check_script"]
            ):
                # NR Scripted Browser, or Validation_Text with no script at
                # all (assume the page may be JS-rendered, so a raw HTTP
                # body-contains check can't be trusted) → DD browser test
                monitor_id = set_browser_monitor.setmonitor(project, tier, api, notification)
                if tier.lower() == "prod" and api["name"].lower() == "portal":
                    ssl_id = set_ssl_monitor.setmonitor(project, tier, api, notification)
                    _maybe_set_downtime(row, ssl_id, label + " ssl")
            elif tier.lower() == "prod" and api["name"].lower() == "portal":
                # Prod portal with no script/validation text: HTTP check + SSL certificate check
                monitor_id = set_api_http_monitor.setmonitor(project, tier, api, notification)
                ssl_id = set_ssl_monitor.setmonitor(project, tier, api, notification)
                _maybe_set_downtime(row, ssl_id, label + " ssl")
            else:
                # All other endpoints: simple HTTP availability check
                monitor_id = set_api_http_monitor.setmonitor(project, tier, api, notification)
            _maybe_set_downtime(row, monitor_id, label)


if __name__ == "__main__":
    main(sys.argv[1:])
