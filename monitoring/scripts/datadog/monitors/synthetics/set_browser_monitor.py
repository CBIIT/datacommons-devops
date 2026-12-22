#!/usr/bin/python

"""

DataDog Browser synthetic test.



Replaces: New Relic Scripted Browser monitor (syntheticsCreateScriptBrowserMonitor,

          Chrome 100 runtime, WebDriver-style $browser/$driver script).



DataDog browser tests use a declarative "steps" array, not free-form

JavaScript. This module builds an assertion step from whichever of two

sources the CSV row provides:



Mode A — Browser_Query is set: the script is parsed (best-effort,

regex-based — not a JS engine):

  - the start URL comes from CONFIG.URL (falls back to the row's URL column).

  - the element locator comes from CONFIG.XPATH, passed to DataDog as a

    userLocator (the hand-specified locator format — DataDog's recorder-only

    multiLocator format can't be fabricated without a live browser session).

  - the wait timeout comes from the $driver.waitForAndFindElement(...) call's

    millisecond argument (default 20000ms if absent), converted to seconds.

  - if the script also sets CONFIG.DISMISS_XPATH and calls .click() on the

    element found via that locator (e.g. dismissing a consent/warning modal

    that would otherwise leave the target element present-but-invisible —

    DataDog's assertElementContent fails with "Element located but it's

    invisible" in that case), a "click" step is inserted before the

    assertElementContent step to dismiss it first.

This assumes the script has exactly one CONFIG block, and either one

waitForAndFindElement(...) call (no dismiss step), or exactly two — the

first for CONFIG.DISMISS_XPATH followed by .click(), the second for

CONFIG.XPATH — and an xpath-based locator throughout. Scripts that don't

match (more waits, non-xpath locators, no CONFIG block, a DISMISS_XPATH

with no matching .click()) are only partially translated: a URL-only

browser test is created (no content assertion) and a WARNING is logged so

it can be reviewed manually, rather than silently fabricating an assertion

that doesn't reflect the original script.



Mode B — Browser_Query is empty but Validation_Text is set: some pages

(e.g. JS-rendered SPAs) have no script at all in the CSV, only a validation

string, and a raw HTTP body-contains check can't see JS-rendered content.

The URL comes straight from the row's URL column, and the timeout defaults
to 20 seconds. Since there's no script, this is just a "does the page
contain this text" check (matching New Relic's plain validation) —
translated as an assertElementPresent step rather than assertElementContent,
since presence doesn't require the element to be visible (assertElementContent
does, and fails with "Element located but it's invisible" for text that's
present but currently hidden behind e.g. a consent modal — a real failure
mode hit on a page with no dismiss mechanism in either New Relic's original
config or this CSV). The "contains text" condition is encoded directly in
the XPath, since assertElementPresent takes no separate check/value.

The locator is two ordered fallback candidates in userLocator.values,
rather than one fixed XPath: a heading (h1-h4) match first, then a plain
any-element match. Real pages often have more than one element containing
the same text -- e.g. a site's <header> repeating the page's own <h1> text
as a logo/title, confirmed live on one page -- so matching "the first
element anywhere with this text" can land on a decorative duplicate
instead of the real content. Preferring headings avoids that without
excluding <header>/<nav>/<footer> outright, since the plain any-element
fallback still searches those regions too when nothing in the page's
headings matches.



In both modes, the assertion text prefers the CSV's Validation_Text column

when it's set (the same human-curated, authoritative field

set_api_http_monitor.py already treats as the source of truth for its

body-contains checks). Only when Validation_Text is blank does Mode A fall

back to text derived from the script itself: the case-exact literal

embedded in the XPath's own contains(text(), '<literal>') clause, then

CONFIG.EXPECTED_TEXT. The XPath literal is preferred over EXPECTED_TEXT

because the original script lowercases EXPECTED_TEXT before comparing

(`.toLowerCase().includes(...)`) but DataDog's `contains` operator is

case-sensitive — reusing EXPECTED_TEXT verbatim would likely fail the same

way a case-sensitive body-contains check just failed elsewhere.



Runs every 10 min (prod) or 30 min (other tiers).

"""



import re
from urllib.parse import urlparse



from monitors import dd_client

from monitors.synthetics import text_checks
from monitors.synthetics.script_parsing import extract_balanced_braces
from monitors.synthetics.set_api_multistep_monitor import (
    _parse_post_body,
    _parse_request,
    _parse_status_code,
)





_CONFIG_BLOCK_RE = re.compile(r"CONFIG\s*=\s*\{")

_CONFIG_URL_RE = re.compile(r"URL\s*:\s*(?:'([^']*)'|\"([^\"]*)\")")

_CONFIG_XPATH_RE = re.compile(r"(?<![_A-Za-z])XPATH\s*:\s*(?:'([^']*)'|\"([^\"]*)\")")

_CONFIG_EXPECTED_TEXT_RE = re.compile(r"EXPECTED_TEXT\s*:\s*(?:'([^']*)'|\"([^\"]*)\")")

_CONFIG_DISMISS_XPATH_RE = re.compile(r"DISMISS_XPATH\s*:\s*(?:'([^']*)'|\"([^\"]*)\")")

_XPATH_CONTAINS_TEXT_RE = re.compile(

    r"contains\(\s*text\(\)\s*,\s*(?:'([^']*)'|\"([^\"]*)\")\s*\)"

)

_WAIT_CALL_RE = re.compile(r"waitForAndFindElement\([^,]+,\s*(\d+)\s*\)")

_XPATH_LOCATOR_RE = re.compile(r"\$driver\.By\.xpath\(")

_CLICK_CALL_RE = re.compile(r"\.click\(\s*\)")

# Best-effort locator for a common interstitial "Continue"/consent-banner
# button (e.g. the federal ".gov warning" modal seen on several of these
# sites). Not restricted to a <button> tag: the visible "Continue" text is
# often nested one level deeper in a child element (e.g. MUI's
# <span class="MuiButton-label-...">Continue</span> inside the real
# <button>), and XPath's text() only matches an element's own direct text,
# not descendants -- so matching any tag finds the actual leaf holding the
# text regardless of markup. Pinned to the first match (same defensive
# pattern as the main text-assertion XPath) in case more than one element
# happens to match. Used with failTestOnCannotLocate=False so it's a safe
# no-op on pages that don't have one -- extend with more `|`-joined
# alternatives (e.g. "Accept", "I Agree") if other banner wordings show up.
_COMMON_DISMISS_XPATH = "(//*[contains(text(), 'Continue')])[1]"





def _first_group(match):

    return match.group(1) if match.group(1) is not None else match.group(2)





def _parse_browser_check(script):

    """

    Parse a Browser_Query script into {"url", "xpath", "script_assert_text",

    "timeout_s", "dismiss_xpath", "dismiss_timeout_s"}, or None if it

    doesn't match the supported CONFIG + wait(s) + xpath-locator shape.

    "script_assert_text" may itself be None if the script has no derivable

    expected text (e.g. no CONFIG.EXPECTED_TEXT and no contains(text(), ...)

    literal in the XPath) — callers should fall back to the CSV's

    Validation_Text in that case. "dismiss_xpath"/"dismiss_timeout_s" are

    None unless the script sets CONFIG.DISMISS_XPATH and clicks it (e.g. to

    dismiss a consent/warning modal) before waiting on CONFIG.XPATH.

    """

    script = script or ""



    config_marker = _CONFIG_BLOCK_RE.search(script)

    if not config_marker:

        return None

    config_block = extract_balanced_braces(script, config_marker.end() - 1)

    if config_block is None:

        return None



    url_match = _CONFIG_URL_RE.search(config_block)

    xpath_match = _CONFIG_XPATH_RE.search(config_block)

    if not url_match or not xpath_match:

        return None

    url = _first_group(url_match)

    xpath = _first_group(xpath_match)



    dismiss_match = _CONFIG_DISMISS_XPATH_RE.search(config_block)

    dismiss_xpath = _first_group(dismiss_match) if dismiss_match else None



    wait_calls = _WAIT_CALL_RE.findall(script)

    if not _XPATH_LOCATOR_RE.search(script):

        return None



    dismiss_timeout_s = None

    if dismiss_xpath:

        # Dismiss step present: expect exactly two waits (dismiss, then

        # target) and a .click() call to actually dismiss the interstitial

        # — otherwise this isn't safely translatable, so bail rather than

        # guess which wait is which.

        if len(wait_calls) != 2 or not _CLICK_CALL_RE.search(script):

            return None

        dismiss_timeout_s = max(1, round(int(wait_calls[0]) / 1000))

        timeout_s = max(1, round(int(wait_calls[1]) / 1000))

    else:

        # Only a single wait + an xpath-based locator is supported; anything

        # more complex (multiple waits, CSS/id locators, conditional logic)

        # isn't safely translatable without misrepresenting the original check.

        if len(wait_calls) != 1:

            return None

        timeout_s = max(1, round(int(wait_calls[0]) / 1000))



    contains_match = _XPATH_CONTAINS_TEXT_RE.search(xpath)

    if contains_match:

        script_assert_text = _first_group(contains_match)

    else:

        expected_match = _CONFIG_EXPECTED_TEXT_RE.search(config_block)

        script_assert_text = _first_group(expected_match) if expected_match else None



    return {

        "url": url,

        "xpath": xpath,

        "script_assert_text": script_assert_text,

        "timeout_s": timeout_s,

        "dismiss_xpath": dismiss_xpath,

        "dismiss_timeout_s": dismiss_timeout_s,

    }





def _xpath_string_literal(text):

    """XPath string literal for `text`, handling embedded quotes via concat()."""

    if "'" not in text:

        return "'{}'".format(text)

    if '"' not in text:

        return '"{}"'.format(text)

    # XPath 1.0 has no escape character, so a literal containing both quote

    # types has to be built as concat('part', "'", 'part', "'", ...).

    parts = text.split("'")

    pieces = []

    for i, part in enumerate(parts):

        if part:

            pieces.append("'{}'".format(part))

        if i != len(parts) - 1:

            pieces.append("\"'\"")

    return "concat({})".format(", ".join(pieces))





def _default_browser_check(url, validation_text):

    """Mode B: no Browser_Query, build a check straight from Validation_Text."""

    # Real pages frequently contain more than one element with the same
    # text -- a duplicate nav item hidden behind a mobile/hamburger menu,
    # or (confirmed live) a site logo/title in the page <header> repeating
    # the same text as the actual visible heading. DataDog's userLocator
    # also errors ("Multiple elements found") if a single XPath doesn't
    # resolve to exactly one node.
    #
    # Rather than excluding <header>/<nav>/<footer> outright (which would
    # also block legitimate matches that really do live there), this gives
    # DataDog two ordered candidates in "values": a heading (h1-h6) match
    # first -- headings are the semantic "main content" marker and, on the
    # one real case seen so far, correctly skipped the header's duplicate
    # logo text (which wasn't itself a heading) -- falling back to a plain
    # any-element match (header/nav/footer included) if no heading matches
    # at all, so text that's only ever found in header/nav/footer still
    # gets checked.
    literal = _xpath_string_literal(validation_text)
    heading_xpath = (
        "(//h1[contains(text(), {text})] | //h2[contains(text(), {text})] "
        "| //h3[contains(text(), {text})] | //h4[contains(text(), {text})])[1]"
    ).format(text=literal)
    anywhere_xpath = "(//*[contains(text(), {text})])[1]".format(text=literal)
    xpath = [heading_xpath, anywhere_xpath]

    return {

        "url": url,

        "xpath": xpath,

        "script_assert_text": None,

        "timeout_s": 20,

        "dismiss_xpath": None,

        "dismiss_timeout_s": None,

    }





# Browser-level reload, run before the dismiss/assertion steps.
#
# WHY: CDN edge nodes intermittently serve stale/broken cached static assets --
# manifest.json or JS chunks coming back as HTML, which surfaces in the browser
# console as "SyntaxError: Unexpected token '<'". Which edge node answers a
# given request varies, so whether a run sees good or broken assets is luck of
# the draw, and it looks like flaky failures scattered across projects and
# tiers with no pattern. This is an upstream CDN caching problem, NOT a bug in
# these scripts, the locators, or the monitoring setup.
#
# A reload is a second, independent roll of the dice: a different edge node may
# answer, and anything already revalidated stays warm. It asserts nothing, and
# is allowFailure/non-critical -- it exists to improve the odds, never to
# invent a new way for the monitor to fail.
def _refresh_step():
    """Second step of every browser test: force a genuine browser reload."""
    return {
        "name": "Reload page",
        "type": "refresh",
        "timeout": 15,
        "allowFailure": True,
        "isCritical": False,
        "params": {},
    }


def _element_present_step(name, xpath):
    """Critical step: an element matching `xpath` must be in the page within 60 s."""
    return {
        "name": name,
        "type": "assertElementPresent",
        "timeout": 60,
        "isCritical": True,
        "params": {
            "element": {
                "userLocator": {
                    "failTestOnCannotLocate": True,
                    "values": [{"type": "xpath", "value": xpath}],
                },
            },
        },
    }


def _click_step(name, xpath, timeout=30):
    """Critical step: click the element matching `xpath`."""
    return {
        "name": name,
        "type": "click",
        "timeout": timeout,
        "isCritical": True,
        "params": {
            "element": {
                "userLocator": {
                    "failTestOnCannotLocate": True,
                    "values": [{"type": "xpath", "value": xpath}],
                },
            },
        },
    }


# "<step name>: <XPath>" in a journey entry. The space after the colon is
# required, so a plain URL is not mistaken for one.
_NAMED_XPATH_RE = re.compile(r"^(?P<name>.*?):\s+(?P<xpath>\(*//.*)$")
# "Check: <text>" in CONFIG.STEPS: look for it instead of clicking it.
_STEP_CHECK_RE = re.compile(r"^Check:\s+(?P<target>.+)$", re.IGNORECASE)
_OPTIONAL_RE = re.compile(r"\s*\(optional\)$", re.IGNORECASE)
_JS_STRING_RE = re.compile(r"\s*(?:'([^']*)'|\"([^\"]*)\")\s*(,|(?=\]))")


_CONFIG_LISTS = ("STEPS", "CHECKS", "ERROR_TEXTS")


def _config_block(script):
    """The text inside CONFIG = { ... } of a Browser_Query script, or ""."""
    marker = _CONFIG_BLOCK_RE.search(script or "")
    return (extract_balanced_braces(script, marker.end() - 1) if marker else None) or ""


def uses_config_lists(script):
    """True if Browser_Query has any of the STEPS / CHECKS / ERROR_TEXTS lists."""
    return any(_config_list(script or "", key) for key in _CONFIG_LISTS)


def unknown_config_lists(script):
    """
    List names in CONFIG that the script does not know, e.g. a typo such as
    'STEP' or 'ERROR_TEXT'. They would be ignored, so the run warns about them.
    """
    block = re.sub(r"'[^']*'|\"[^\"]*\"", "''", _config_block(script))  # skip texts
    names = re.findall(r"(?<![\w.])([A-Za-z_]\w*)\s*:\s*\[", block)
    return [n for n in names if n.upper() not in _CONFIG_LISTS]


def _browser_query_checks(api):
    """
    Lower-case texts of the 'Check:' lines in STEPS and the CHECKS entries.
    Optional checks are left out: they may be skipped, so they do not replace
    a required check.
    """
    script = api.get("browser_query") or ""
    texts = []
    for entry in _config_list(script, "STEPS"):
        check = _STEP_CHECK_RE.match(entry)
        if check and not _OPTIONAL_RE.search(entry):
            texts.append(check.group("target"))
    texts += [e for e in _config_list(script, "CHECKS") if not _OPTIONAL_RE.search(e)]
    return [t.strip().lower() for t in texts]


def _config_list(script, key):
    """
    The strings in CONFIG.<key>: ['...', "..."] of a Browser_Query script.
    [] if the key is not there. Stops the run if the list cannot be read, so a
    typo never drops checks silently.
    """
    config = _config_block(script)
    # Upper/lower case of the list name does not matter: steps, Steps, STEPS.
    start = re.search(r"(?<!\w)" + key + r"\s*:\s*\[", config, re.IGNORECASE)
    if not start:
        return []
    values = []
    pos = start.end()
    while not re.compile(r"\s*\]").match(config, pos):
        match = _JS_STRING_RE.match(config, pos)
        if not match:
            raise SystemExit(
                "Browser_Query: cannot read CONFIG.{} near: {}".format(
                    key, config[pos : pos + 80].strip()
                )
            )
        values.append(_first_group(match).strip())
        pos = match.end()
    return [v for v in values if v]


# Skips buttons and links that are still greyed out.
_NOT_DISABLED = (
    "[not(ancestor-or-self::*[@disabled or @aria-disabled='true' "
    "or contains(concat(' ', normalize-space(@class), ' '), ' disabled ')])]"
)


def _ascii_lower(text):
    """Lower-case A-Z only, to match what the XPath translate() call does."""
    return re.sub(r"[A-Z]", lambda m: m.group().lower(), text)


def _journey_target(entry):
    """(step name or None, XPath) for one CONFIG.STEPS / CONFIG.CHECKS entry."""
    match = _NAMED_XPATH_RE.match(entry)
    if match:
        return match.group("name"), match.group("xpath")
    # Ignore upper/lower case: CSS often shows "Explore" as "EXPLORE".
    return None, (
        "//*[text()[translate(normalize-space(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', "
        "'abcdefghijklmnopqrstuvwxyz')={}]]".format(_xpath_string_literal(_ascii_lower(entry)))
    )


def _check_step(entry):
    """Step that checks one entry is on the page."""
    name, xpath = _journey_target(entry)
    if name is None:
        return text_checks.check_step(entry)
    return _element_present_step(name, xpath)


def _journey_steps(api):
    """
    Multistep user journey (strategy L1 work item 5), read from the CONFIG
    block in Browser_Query, for any project. Nothing here is specific to one
    site.

      STEPS   what to click, in order. Each entry is the full text of the link
              or button (upper/lower case does not matter), or
              "<step name>: <XPath>". "(optional)" at the end means the test
              goes on if it is not there (e.g. a popup).
              "Check: " in front means look for it, do not click it. Checks
              and clicks run in the order written, so one list can hold the
              whole journey: 'Check: X', 'X', 'Check: Y', 'Y', 'Check: Z'.
              'Check: Endpoint_query()' runs the row's Endpoint_Query API check at that
              place (without it, the API check runs after the journey).
      CHECKS  optional, older form: same as "Check: " lines at the end of
              STEPS.

    Between two clicks, a check confirms that the next thing to click is there
    and not disabled, so a failure shows which action did not work. It is
    left out when the line before is "Check: " for the same thing.
    """
    script = api.get("browser_query") or ""
    steps = []
    clicked = False
    checked = None
    for entry in _config_list(script, "STEPS"):
        optional = bool(_OPTIONAL_RE.search(entry))
        entry = _OPTIONAL_RE.sub("", entry)

        check = _STEP_CHECK_RE.match(entry)
        if check and text_checks.is_api(check.group("target")):
            # "Check: Endpoint_query()" runs the row's Endpoint_Query API check here.
            api_script = (api.get("api_check_script") or "").strip()
            if api_script:
                steps.append(_page_api_step(api_script))
            else:
                print("WARNING: {}: 'Check: Endpoint_query()' in STEPS but the row has no "
                      "Endpoint_Query API check; skipped.".format(api.get("name")))
            checked = None
            continue
        if check:
            target = check.group("target")
            # "Check: //xpath" has no step name of its own, so "Check" is used.
            step = _check_step(entry if target.lstrip("(").startswith("//") else target)
            if optional:
                step["allowFailure"] = True
                step["isCritical"] = False
                step["timeout"] = 15
            steps.append(step)
            checked = target.lower()
            continue

        name, xpath = _journey_target(entry)
        if name is None:
            xpath = "({}{})[1]".format(xpath, _NOT_DISABLED)
        label = name or entry

        # "Check: X" right before clicking X already checked it is there.
        just_checked, checked = checked == entry.lower(), None
        if clicked and not optional and not just_checked:
            steps.append(_element_present_step("Ready to click: {}".format(label), xpath))
        click = _click_step("Click: {}".format(label), xpath, timeout=15 if optional else 30)
        if optional:
            click["allowFailure"] = True
            click["isCritical"] = False
        else:
            clicked = True
        steps.append(click)

    steps.extend(_check_step(entry) for entry in _config_list(script, "CHECKS"))
    return steps


def page_api_script(api):
    """
    The row's Endpoint_Query script if it checks the API behind a web page,
    else "" (the script is then an API test of its own).

    It belongs to a page when the row has a Browser_Query, or when it has a Validation_Text and the script calls a different host than
    the row's URL (Portal page -> API host).
    """
    script = api.get("query") or ""
    _, url = _parse_request(script)
    if not url:
        return ""
    if api.get("browser_query") or api.get("click_steps"):
        return script
    if api.get("text") and urlparse(url).hostname != urlparse(api["url"]).hostname:
        return script
    return ""


# Checks understood in a page API script, and the Datadog assertions each one
# becomes. Values (header name, expected text) are captured from the script.
_ASSERT_START_RE = re.compile(r"\bassert\.\w+\(")
_PAGE_API_CHECKS = [
    # The expected code is read by _parse_status_code.
    (re.compile(r"assert\.equal\(\s*response\.statusCode\s*,\s*\d+"), lambda m: []),
    (
        re.compile(
            r"assert\.ok\(\s*response\.headers\[\s*'([^']+)'\s*\]"
            r"\.includes\(\s*'([^']+)'\s*\)\s*[,)]"
        ),
        lambda m: [
            {
                "type": "header",
                "property": m.group(1),
                "operator": "contains",
                "target": m.group(2),
            }
        ],
    ),
    (
        re.compile(r"assert\.ok\(\s*Array\.isArray\(\s*body\s*\)\s*[,)]"),
        lambda m: [{"type": "body", "operator": "matches", "target": r"^\s*\["}],
    ),
    (
        re.compile(r"assert\.ok\(\s*body\.length\s*>\s*0\s*[,)]"),
        lambda m: [
            {"type": "body", "operator": "doesNotMatch", "target": r"^\s*\[\s*\]\s*$"}
        ],
    ),
]


def _page_api_step(script):
    """Build the browser test's HTTP step from a page API script."""
    method, url = _parse_request(script)
    request = {"method": method, "url": url}
    if method == "POST":
        request["headers"] = {"Content-Type": "application/json"}
        request["body"] = _parse_post_body(script)
    assertions = [
        {"type": "statusCode", "operator": "is", "target": _parse_status_code(script)}
    ]
    for start in _ASSERT_START_RE.finditer(script):
        for pattern, build in _PAGE_API_CHECKS:
            match = pattern.match(script, start.start())
            if match:
                assertions.extend(build(match))
                break
        else:
            print(
                "WARNING: {}: this Endpoint_Query check is not supported in a "
                "browser test and was skipped: {}".format(
                    url, script[start.start() : start.start() + 80]
                )
            )

    return {
        "name": "API returns data",
        "type": "runApiTest",
        "isCritical": True,
        "params": {
            "request": {
                "subtype": "http",
                "config": {
                    "request": request,
                    "assertions": assertions,
                },
                "options": {},
            },
        },
    }


def _success_and_error_steps(api, project):
    """
    Optional "the page really loaded its data" checks from the CSV, appended
    after the main assertion. Blank cells add nothing, so rows without them
    are built exactly as before. Works for any project, in every tier.

      Click_Steps      the clicks, in order (text_checks.parse_click_steps).
      Validation_Text  texts separated by "|" that must be shown within 60 s;
                       "After(<click>):" = checked after that click
                       (text_checks.parse_validation). Used for strategy
                       pilot projects, rows whose Browser_Query uses the
                       CONFIG lists, and page rows using the text columns
                       (uses_text_columns). Other rows use it as described at
                       the top of this file (Mode A / Mode B).
      Error_Text       texts separated by "|" that must NOT be on the page,
                       added after CONFIG.ERROR_TEXTS (each text once).
      Endpoint_Query   $http script for the API call the page's data comes
                       from (see page_api_script). It becomes an HTTP step;
                       the URL and every check are read from the script.
      Browser_Query    CONFIG.STEPS / CONFIG.CHECKS: a multistep user journey
                       (see _journey_steps).
                       CONFIG.ERROR_TEXTS: texts the app shows when a backend
                       call fails. The page must not contain them; each
                       becomes its own step.
    """
    api_check_script = (api.get("api_check_script") or "").strip()

    def check_or_api(text):
        """A check step, or the page API check for Endpoint_query()."""
        if text_checks.is_api(text):
            if api_check_script:
                return _page_api_step(api_check_script)
            print("WARNING: {}: 'Endpoint_query()' given but the row has no Endpoint_Query "
                  "API check; skipped.".format(api.get("name")))
            return None
        return text_checks.check_step(text)

    # Click_Steps: the clicks only, in order.
    click_list = text_checks.parse_click_steps(api.get("click_steps"))

    # Validation_Text: texts for the first page, then "After(<click>):" texts
    # checked after that click. Used by any project that uses the new
    # columns or CONFIG lists; older rows keep their Mode A / Mode B check.
    use_text = (
        dd_client.pilot_config(project, api["name"])
        or uses_config_lists(api.get("browser_query"))
        or uses_text_columns(api)
    )
    first, after, unknown = text_checks.parse_validation(
        api.get("text") if use_text else "", [c for c, _ in click_list]
    )
    for name in unknown:
        print("WARNING: {}: Validation_Text says \"After({}):\" but Click_Steps has "
              "no such click (after the earlier labels); its texts were "
              "skipped.".format(api.get("name"), name))
    # A text that is also a "Check:" line in Browser_Query is checked there,
    # where it is written, not a second time here.
    already = _browser_query_checks(api)
    first = [t for t in first if t.lower() not in already]

    # Strict order, the same for every click: texts with no label first (the
    # page as it loads), then each click followed by its "After(click):"
    # texts. A check after a popup's 'Continue' needs After(Continue):.
    steps = []
    journey = _journey_steps(api)

    def lead(seq):
        n = 0
        while (
            n < len(seq)
            and seq[n].get("allowFailure")
            and not seq[n]["name"].startswith("Ready to click")
        ):
            n += 1
        return n
    steps += journey[: lead(journey)]
    journey = journey[lead(journey):]

    steps += [check_or_api(t) for t in first]
    for i in range(len(click_list)):
        text, optional = click_list[i]
        if not optional:
            steps.append(text_checks.ready_step(text))
        steps.append(text_checks.click_step(text, optional))
        steps += [check_or_api(t) for t in after.get(i, [])]
    steps = [x for x in steps + journey if x]

    # The API check runs where "Endpoint_query()" / "Check: Endpoint_query()" put it, else here.
    if api_check_script and not any(x.get("type") == "runApiTest" for x in steps):
        steps.append(_page_api_step(api_check_script))

    errors = _config_list(api.get("browser_query") or "", "ERROR_TEXTS")
    errors += dd_client.split_texts(api.get("error_text"))
    for text in dict.fromkeys(errors):  # each text once, in order
        steps.append(text_checks.error_step(text))

    # Any failed click, check, API or error step fails the test and sends
    # the Slack alert (isCritical), but the test goes on (allowFailure), so
    # every later step still runs and the result shows all that failed,
    # including any error text on the page. Optional steps never fail it.
    for step in steps:
        if step.get("isCritical"):
            step["allowFailure"] = True

    return steps


def uses_text_columns(api):
    """
    True for a page row without Browser_Query that uses the text columns in
    the newer way: several Validation_Text texts ("|"), or an Error_Text.
    Older rows with one Validation_Text keep their Mode B check unchanged.
    """
    if (api.get("browser_query") or "").strip():
        return False
    if (api.get("click_steps") or "").strip():
        return True
    text = api.get("text") or ""
    return (
        bool(dd_client.split_texts(api.get("error_text")))
        or len(dd_client.split_texts(text)) > 1
        or any(text_checks.is_after_label(t) for t in dd_client.split_texts(text))
    )


def setmonitor(project, tier, api, notification):

    monitor_name = dd_client.synthetic_test_name(project, tier, api["name"])

    freq = dd_client.tick_every(tier, project, api["name"])

    locations = dd_client.synthetics_location(api["location"])



    browser_query = (api.get("browser_query") or "").strip()

    # Pilot rows check Validation_Text in _success_and_error_steps instead
    # (exact text, 60 s), so it must not also trigger Mode B here.
    validation_text = (
        "" if dd_client.pilot_config(project, api["name"]) else (api.get("text") or "").strip()
    )



    mode_b = False

    if browser_query:

        parsed = _parse_browser_check(browser_query)  # Mode A

    elif validation_text and not uses_text_columns(api):

        parsed = _default_browser_check(api["url"], validation_text)  # Mode B

        mode_b = True

    else:

        parsed = None



    resolved_url = (parsed["url"] if parsed else None) or api["url"]

    # A reload runs first for every browser monitor, including the URL-only
    # fallbacks below -- see _refresh_step for the reasoning. Non-critical.
    steps = [_refresh_step()]
    csv_steps = _success_and_error_steps(api, project)

    for name in unknown_config_lists(browser_query):
        print(
            "WARNING: {}: Browser_Query list '{}' is not known and was "
            "skipped. Use STEPS or ERROR_TEXTS.".format(monitor_name, name)
        )

    if parsed is None and csv_steps:
        if browser_query and not uses_config_lists(browser_query):
            print(
                "WARNING: {}: Browser_Query was not understood and was "
                "skipped.".format(monitor_name)
            )
        # Row whose checks all come from the CSV columns (added below) -- not a URL-only test.
        pass

    elif parsed is None:

        print(

            "WARNING: {}: no Browser_Query or Validation_Text produced a "

            "usable wait-for-element + assert-text check; creating a "

            "URL-only browser test with no content assertion.".format(monitor_name)

        )

    else:

        assert_text = validation_text or parsed["script_assert_text"]

        if not assert_text:

            print(

                "WARNING: {}: found a URL/element locator in Browser_Query "

                "but no expected text (Validation_Text is blank and the "

                "script has no derivable text); creating a browser test "

                "with no content assertion.".format(monitor_name)

            )

        else:

            if parsed.get("dismiss_xpath"):

                steps.append(

                    {

                        "name": "Dismiss interstitial",

                        "type": "click",

                        "timeout": parsed["dismiss_timeout_s"],

                        "isCritical": True,

                        "params": {

                            "element": {

                                "userLocator": {

                                    "failTestOnCannotLocate": True,

                                    "values": [

                                        {"type": "xpath", "value": parsed["dismiss_xpath"]},

                                    ],

                                },

                            },

                        },

                    }

                )

            if mode_b:

                # Mode B has no CSV-configured dismiss step (there's no
                # script to put one in), so try a generic, best-effort
                # click at a common interstitial/consent-banner button
                # first. failTestOnCannotLocate=False makes this a safe
                # no-op on pages that don't have one.
                steps.append(
                    {
                        "name": "Dismiss interstitial (best effort)",
                        "type": "click",
                        "timeout": 10,
                        # DataDog only honors isCritical when allowFailure is
                        # also set -- without it, a failed "not found" click
                        # still blocks the rest of the run (retries, then
                        # fails the whole test) on any page with no
                        # "Continue" banner, e.g. a returning-visitor session
                        # that already dismissed it once.
                        "allowFailure": True,
                        "isCritical": False,
                        "params": {
                            "element": {
                                "userLocator": {
                                    "failTestOnCannotLocate": False,
                                    "values": [
                                        {"type": "xpath", "value": _COMMON_DISMISS_XPATH},
                                    ],
                                },
                                # DataDog requires multiLocator to be present
                                # (even empty) whenever failTestOnCannotLocate
                                # is False, or it rejects the step entirely
                                # with "Missing locator" -- a real quirk hit
                                # live, not something documented up front.
                                "multiLocator": {},
                            },
                        },
                    }
                )

                # Mode B has no script -- it's a plain "does this text exist

                # on the page" check, same as New Relic's simple validation.

                # assertElementContent requires the element to be visible

                # (fails "Element located but it's invisible" behind e.g. a

                # consent modal); assertElementPresent only requires DOM

                # presence, which is what a plain text-contains check should

                # actually mean, and matches New Relic's behavior here. The

                # "contains text" condition is already encoded in the XPath.

                # parsed["xpath"] is a list of ordered fallback candidates
                # for Mode B (heading match, then anywhere-on-page match),
                # or a single string for Mode A -- normalize to a list of
                # {"type": "xpath", "value": ...} locator values either way.
                xpath_candidates = parsed["xpath"]
                if isinstance(xpath_candidates, str):
                    xpath_candidates = [xpath_candidates]
                steps.append(
                    {
                        "name": "Assert element present",
                        "type": "assertElementPresent",
                        "timeout": parsed["timeout_s"],
                        "isCritical": True,
                        "params": {
                            "element": {
                                "userLocator": {
                                    "failTestOnCannotLocate": True,
                                    "values": [
                                        {"type": "xpath", "value": x}
                                        for x in xpath_candidates
                                    ],
                                },
                            },
                        },
                    }
                )

            else:

                # Mode A scripts call .getText() on the located element,

                # which (like real Selenium/WebDriver) only returns text for

                # visible elements -- assertElementContent's visibility

                # requirement is the faithful translation of that behavior.

                steps.append(

                    {

                        "name": "Assert element text",

                        "type": "assertElementContent",

                        "timeout": parsed["timeout_s"],

                        "isCritical": True,

                        "params": {

                            "check": "contains",

                            "value": assert_text,

                            "element": {

                                "userLocator": {

                                    "failTestOnCannotLocate": True,

                                    "values": [

                                        {"type": "xpath", "value": parsed["xpath"]},

                                    ],

                                },

                            },

                        },

                    }

                )



    steps.extend(csv_steps)

    payload = {

        "config": {

            "assertions": [],

            "request": {

                "headers": {},

                "method": "GET",

                "url": resolved_url,

            },

            "setCookie": "",

            "variables": [],

        },

        "steps": steps,

        "locations": locations,

        "message": dd_client.build_synthetic_alert_message(

            monitor_name, "GET {}".format(resolved_url), notification

        ),

        "name": monitor_name,

        "options": {

            "tick_every": freq,
            "monitor_options": dd_client.synthetic_monitor_options(),

            "device_ids": ["laptop_large"],

            # Deliberately no "retry" here. DataDog's retry marks a location
            # failed only after every retry fails, so a retry both delays the
            # alert (count x interval) and suppresses it entirely whenever a
            # retry passes -- which silently swallowed real browser failures
            # and stopped them reaching Slack. The cache-busting warm-up step
            # above handles the transient CDN case instead; alerting stays
            # immediate, matching the API monitors.
            #
            # Exception: projects in the strategy pilot (dd_client.STRATEGY_PILOT)
            # get one fast retry plus min_failure_duration. The failure-duration
            # rule means a real, persistent failure still alerts (after two
            # failed runs); the retry only absorbs a one-off blip.
            **dd_client.failure_options(project, tier, api["name"]),

        },

        "status": "live",

        "tags": dd_client.synthetic_tags(project, tier, api["name"]),

        "type": "browser",

    }



    return dd_client.upsert_and_report(monitor_name, "browser", payload)