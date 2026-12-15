"""
Generic page checks built from plain text in the CSV. Teams type text only;
every XPath is built here, so no project needs XPath or code.

CSV columns used (all optional, any project):
  Click_Steps      ONLY the clicks, in order, split by |
                     Continue (optional) | Datasets
  Validation_Text  ONLY the texts that must be shown, split by |.
                   ">" moves to the page the next click opens (clicks
                   marked (optional) do not count). Leave a page empty
                   with "> >" when a click needs no check after it.
                     Pediatric Cancer Studies > Reference | API
                   = "Pediatric Cancer Studies" on the first page, then
                     after the click on Datasets: "Reference" and the API.
  Error_Text       ONLY the texts that must NOT be shown, split by |

A text to check can be:
  plain text          an element showing it (upper/lower case ignored)
  Number: <label>     the number next to <label> is shown and is not 0,
                      e.g. "Number: samples" for "1,168 samples"
  Chart: <title>      a chart titled <title> is drawn
  API                 run the row's Endpoint_Query API check at this point

Where the text can be: anywhere in the page body, including iframes, the
banner, menus, footer, open dropdowns, chart labels, text split over
several tags (<b>Pediatric</b> Cancer), and the alt / aria-label / title /
placeholder / value of an element (icon buttons, images, inputs). If a text
is on the page more than once, a copy that is shown (and for a click, one
that can be clicked) is used; an exact match comes before a partial one.
Not found: text drawn inside an image or canvas, CSS-generated text, and
shadow DOM.
"""

import re

_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_LOWER = "abcdefghijklmnopqrstuvwxyz"

# An element inside a common hidden place (closed dropdown, mobile-only menu,
# hidden attribute, display:none, ...) is skipped when a shown one exists. A page can have the
# same text more than once, and Datadog fails on an invisible element.
# Only class names that always mean hidden. "hidden" and "d-none" are not
# used: Tailwind / Bootstrap write "hidden md:flex" / "d-none d-md-block" for
# things that ARE shown at desktop size.
_HIDDEN_CLASSES = ("dropdown-menu", "sr-only", "visually-hidden")
NOT_HIDDEN = (
    "[not(ancestor-or-self::*[@hidden or @aria-hidden='true'"
    " or contains(translate(@style, ' ', ''), 'display:none')"
    " or contains(translate(@style, ' ', ''), 'visibility:hidden')"
    + "".join(
        " or contains(concat(' ', normalize-space(@class), ' '), ' {} ')".format(c)
        for c in _HIDDEN_CLASSES
    )
    # A mobile-only menu repeats the page's links; Datadog runs at desktop size.
    + " or contains(translate(@class, '{}', '{}'), 'mobile')".format(_UPPER, _LOWER)
    + " or self::script or self::style or self::template or self::noscript or self::title"
    + " or self::input[@type='hidden']])]"
)
# Skips buttons and links that are still greyed out.
NOT_DISABLED = (
    "[not(ancestor-or-self::*[@disabled or @aria-disabled='true' "
    "or contains(concat(' ', normalize-space(@class), ' '), ' disabled ')])]"
)

_OPTIONAL_RE = re.compile(r"\s*\(optional\)\s*$", re.IGNORECASE)
_NUMBER_RE = re.compile(r"^number:\s*(?P<label>.+)$", re.IGNORECASE)
_CHART_RE = re.compile(r"^chart:\s*(?P<title>.+)$", re.IGNORECASE)


def _literal(text):
    """XPath string literal for any text, even one with both ' and "."""
    if "'" not in text:
        return "'{}'".format(text)
    if '"' not in text:
        return '"{}"'.format(text)
    return "concat({})".format(", \"'\", ".join("'{}'".format(p) for p in text.split("'")))


def _lower(expr):
    return "translate({}, '{}', '{}')".format(expr, _UPPER, _LOWER)


def _first_of(*xpaths):
    """
    One XPath that returns the first match of the first XPath that matches
    anything, so the order is kept inside a single Datadog locator.
    """
    parts = []
    for i, xp in enumerate(xpaths):
        earlier = "".join("[not({})]".format(x) for x in xpaths[:i])
        parts.append("({})[1]{}".format(xp, earlier))
    return " | ".join(parts)


def _own_text(text, exact=True):
    """Elements in the page body whose own text is (or contains) `text`.
    The <head> (browser tab title, meta data) is never shown, so it is left out."""
    lit = _literal(text.lower())
    test = "{}={}" if exact else "contains({}, {})"
    return "//body//*[text()[{}]]".format(test.format(_lower("normalize-space()"), lit))


# Attributes that hold text a user sees or that names an element.
_TEXT_ATTRS = ("alt", "aria-label", "title", "placeholder", "value")


def _exact(text):
    """
    Elements showing exactly `text` (case ignored): in their own text, or as
    text split over child tags (the innermost such element).
    """
    lit = _literal(text.lower())
    full = _lower("normalize-space(.)")
    return "//body//*[text()[{own}={lit}] or ({full}={lit} and not(*[{full}={lit}]))]".format(
        own=_lower("normalize-space()"), full=full, lit=lit
    )


def _attr(text):
    """Elements named exactly `text` by an alt / aria-label / title /
    placeholder / value attribute (icon buttons, images, inputs)."""
    attrs = " or ".join("name()='{}'".format(a) for a in _TEXT_ATTRS)
    return "//body//*[not(self::option)][@*[{}][{}={}]]".format(
        attrs, _lower("normalize-space()"), _literal(text.lower())
    )


def text_xpath(text):
    """
    An element showing `text`: shown exact text first, then a shown element
    named by an attribute, then exact text anywhere, then text that contains
    it. A part match only counts when the exact
    text is nowhere, so a short word does not match inside a sentence.
    """
    exact, part = _exact(text), _own_text(text, exact=False)
    return _first_of(
        exact + NOT_HIDDEN, _attr(text) + NOT_HIDDEN, exact, part + NOT_HIDDEN, part
    )


# Something a user can click: a link, a button, or an element marked as
# clickable, itself or up to 2 levels above the text.
CLICKABLE = (
    "[ancestor-or-self::*[position()<=3][self::a or self::button or self::label"
    " or @role='button' or @role='link' or @role='menuitem' or @role='tab'"
    " or @role='checkbox' or @onclick or @tabindex]]"
)


def click_xpath(text):
    """
    The element to click for `text`, not greyed out. A text can be on a page
    several times (menu, footer heading, body); the one a user can click is
    preferred, then any shown one, then exact text anywhere; a part match
    only when the exact text is nowhere.
    """
    exact, part = _exact(text), _own_text(text, exact=False)
    shown = NOT_HIDDEN + NOT_DISABLED
    return _first_of(
        exact + shown + CLICKABLE,
        exact + shown,
        _attr(text) + shown,
        exact + NOT_DISABLED,
        part + shown + CLICKABLE,
        part + shown,
    )


def number_xpath(label):
    """
    The label `label` with a number next to it that is not 0: the element just
    before or after the label, or a number in the label's own text
    ("1,168 samples", "Samples: 1168").
    """
    number = (
        "[translate(normalize-space(), '0123456789,.', '')='' and normalize-space()!='']"
    )
    not_zero = "[translate(normalize-space(), '0,.', '')!='']"
    # A number in the label's own short text ("1,168 samples"), not a long
    # sentence that happens to hold the word and some digit.
    own_digit = "[text()[translate(., '123456789', '')!=. and string-length(normalize-space()) <= {}]]".format(
        len(label) + 20
    )
    base = _own_text(label, exact=False)
    return "({b}[preceding-sibling::*[1]{n}{z} or following-sibling::*[1]{n}{z}] | {b}{d})[1]".format(
        b=base, n=number, z=not_zero, d=own_digit
    )


def chart_xpath(title):
    """A chart titled `title` that is drawn: an svg with shapes near the title."""
    shapes = (
        ".//*[local-name()='svg']//*[local-name()='path' or local-name()='rect' "
        "or local-name()='circle' or local-name()='line']"
    )
    return "({}/ancestor-or-self::*[position()<=4][{}])[1]".format(
        _own_text(title, exact=False), shapes
    )


def split(value, sep="|"):
    """A cell split on `sep` into its non-blank, trimmed parts."""
    return [t.strip() for t in (value or "").split(sep) if t.strip()]


def parse_click_steps(value):
    """
    Click_Steps cell -> [(click text, optional)], in order.
      "Continue (optional) | Datasets"
    """
    out = []
    for click in split(value, "|"):
        optional = bool(_OPTIONAL_RE.search(click))
        click = _OPTIONAL_RE.sub("", click).strip()
        if click:
            out.append((click, optional))
    return out


def parse_validation(value):
    """
    Validation_Text cell -> one list of texts per page: [first page, page
    after click 1, page after click 2, ...] (optional clicks do not count).
      "Pediatric Cancer Studies > Reference | API"
      -> [["Pediatric Cancer Studies"], ["Reference", "API"]]
    """
    return [split(page, "|") for page in (value or "").split(">")]


def is_api(text):
    return text.strip().lower() == "api"


def check(text):
    """(step name, XPath) for one text to check."""
    match = _NUMBER_RE.match(text)
    if match:
        label = match.group("label").strip()
        return "Number shown: {}".format(label), number_xpath(label)
    match = _CHART_RE.match(text)
    if match:
        title = match.group("title").strip()
        return "Chart drawn: {}".format(title), chart_xpath(title)
    return "Page shows: {}".format(text), text_xpath(text)


def _locator(xpath):
    return {
        "userLocator": {
            "failTestOnCannotLocate": True,
            "values": [{"type": "xpath", "value": xpath}],
        },
    }


def check_step(text):
    """Critical Datadog step: `text` (plain, Number: or Chart:) is shown within 60 s."""
    name, xpath = check(text)
    return {
        "name": name,
        "type": "assertElementPresent",
        "timeout": 60,
        "isCritical": True,
        "params": {"element": _locator(xpath)},
    }


def ready_step(text):
    """
    Optional wait (up to 15 s) for a shown, clickable element with `text`
    before a click. A page can load a footer heading or body text with the
    same words before its menu, and the click must not take that one. The
    test goes on if none appears (some sites make plain text clickable).
    """
    exact, part = _exact(text), _own_text(text, exact=False)
    shown = NOT_HIDDEN + NOT_DISABLED + CLICKABLE
    attr = _attr(text) + NOT_HIDDEN + NOT_DISABLED
    return {
        "name": "Ready to click: {}".format(text),
        "type": "assertElementPresent",
        "timeout": 15,
        "isCritical": False,
        "allowFailure": True,
        "params": {"element": _locator(_first_of(exact + shown, attr, part + shown))},
    }


def click_step(text, optional=False):
    """Datadog click step. Optional: 15 s and the test goes on if not there."""
    step = {
        "name": "Click: {}".format(text),
        "type": "click",
        "timeout": 15 if optional else 30,
        "isCritical": not optional,
        "params": {"element": _locator(click_xpath(text))},
    }
    if optional:
        step["allowFailure"] = True
    return step


def error_step(text):
    """Critical Datadog step: `text` must NOT be on the page."""
    return {
        "name": "Error text not shown: {}".format(text),
        "type": "assertPageLacks",
        "timeout": 10,
        "isCritical": True,
        "params": {"value": text},
    }
