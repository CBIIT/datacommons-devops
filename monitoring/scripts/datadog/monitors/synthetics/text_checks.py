"""
Generic page checks built from plain text in the CSV. Teams type text only;
every XPath is built here, so no project needs XPath or code.

CSV columns used (all optional, any project):
  Click_Steps      ONLY the clicks, in order, split by |
                     Optional() Continue | Datasets
  Validation_Text  ONLY the texts that must be shown, split by |.
                   Texts with no label are checked first, on the page as it
                   loads, before any click. To check after a click (also an
                   optional one) write "After(<click>):"; the texts from
                   there are checked after that click (until the next label):
                     After(Continue): Pediatric Cancer Studies | After(Datasets): Reference | Endpoint_query()
                   = after Continue: "Pediatric Cancer Studies", then
                     after Datasets: "Reference" and the Endpoint_Query API check.
                   A click with no checks after it needs no label.
  Error_Text       ONLY the texts that must NOT be shown, split by |

A text to check can be:
  plain text          an element showing it (upper/lower case ignored)
  Endpoint_query()    run the row's Endpoint_Query API check at this point

Where the text can be: anywhere in the page body, including iframes, the
banner, menus, footer, open dropdowns, chart labels, and the alt /
aria-label / title / placeholder / value of an element (icon buttons,
images, inputs). Copies in hidden places are skipped. A check passes when a
shown element's own text contains the text. A click takes the first shown
element whose own text is exactly the text, after "Ready to click" waited
for a clickable copy (link, button).
Not found: text split over several tags (type one part of it), text drawn
inside an image or canvas, CSS-generated text, and shadow DOM.
"""

import re

# Datadog refuses very long locators (a 20,000-character XPath was rejected;
# the older ~300-character ones were accepted), so every XPath here is kept
# short: one expression, no repeated copies. MAX_LOCATOR is a safety check.
MAX_LOCATOR = 1000

# A copy in a common hidden place is skipped. A page can have the same text
# more than once, and Datadog fails on an invisible element. Hidden means:
#   hidden / aria-hidden="true" / style "display: none"
#   a CLOSED dropdown: class dropdown-menu, unless it or its parent is
#     open ("show" / "open", Bootstrap)
#   a CLOSED section: class Collapse-hidden (Material UI accordion), or a
#     tab that is not open: class hiddenByPosition (moved off screen, cBio)
#   class sr-only (screen readers only)
#   a class starting with "mobile" (mobile-only menu; Datadog runs at laptop
#     size). Not "[&_.mobile]:hidden", which hides the mobile copy instead.
#   class "invisible", or sm: / md: / lg: / xl:hidden (Tailwind: hidden at
#     laptop size). Plain "hidden" is not used: "hidden md:flex" IS shown.
NOT_HIDDEN = (
    "[not(ancestor-or-self::*[@hidden or @aria-hidden='true' or contains(@style,'display: none')"
    " or contains(@class,'dropdown-menu') and not(contains(concat(@class,../@class),'show')"
    " or contains(../@class,'open')) or contains(@class,'Collapse-hidden')"
    " or contains(@class,'hiddenByPosition')"
    " or contains(@class,'sr-only') or contains(concat(' ',@class),' mobile')"
    " or contains(concat(' ',@class,' '),' invisible ')"
    # sm/md/lg/xl and the d of "hidden" become #, so one test covers all four.
    " or contains(translate(concat(' ',@class),'smdlgx','######'),' ##:hi##en')])]"
)
# Skips buttons and links that are still greyed out.
NOT_DISABLED = "[not(ancestor-or-self::*[@disabled or @aria-disabled='true'])]"
# Something a user can click: a link, button, label or an element marked as
# clickable. CLICKABLE: the element itself or up to 2 levels above it.
_CLICK_SELF = (
    "self::a or self::button or self::label or @onclick or @tabindex"
    " or @role[contains('|button|link|menuitem|tab|checkbox|',concat('|',.,'|'))]"
)
CLICKABLE = "[ancestor-or-self::*[position()<4][{}]]".format(_CLICK_SELF)

# "Optional()" in front of a click: click it if shown, else go on.
_OPTIONAL_RE = re.compile(r"^\s*optional\s*\(\s*\)\s*", re.IGNORECASE)


def _literal(text):
    """XPath string literal for any text, even one with both ' and "."""
    if "'" not in text:
        return "'{}'".format(text)
    if '"' not in text:
        return '"{}"'.format(text)
    return "concat({})".format(", \"'\", ".join("'{}'".format(p) for p in text.split("'")))


def _lower(expr, text):
    """
    `expr` in lower case, for comparing with `text` in lower case. Only the
    letters of `text` are converted: any other capital letter cannot match
    anyway, and this keeps the XPath short.
    """
    letters = sorted({c for c in text.lower() if c.upper() != c and len(c.upper()) == 1})
    if not letters:
        return expr
    return "translate({},{},{})".format(
        expr, _literal("".join(c.upper() for c in letters)), _literal("".join(letters))
    )


def _match(text, exact=True):
    """
    Predicate: the element shows `text` (case ignored), or an attribute
    (alt, aria-label, title, value...) is exactly `text` (icon buttons,
    images, inputs). exact: its own text is `text`; else contains it.
    """
    own = _lower("normalize-space()", text)
    lit = _literal(text.lower())
    test = "{}={}" if exact else "contains({},{})"
    return "[text()[{}] or @*[.={}]]".format(test.format(own, lit), _literal(text))


def _body(*predicates):
    return "//body//*" + "".join(predicates)


def _short(xpath, name):
    if len(xpath) > MAX_LOCATOR:
        print("WARNING: locator for '{}' is {} characters; Datadog may reject "
              "it. Use a shorter text.".format(name, len(xpath)))
    return xpath


def text_xpath(text):
    """A shown element whose own text contains `text` (case ignored), or
    that an attribute names exactly `text`."""
    return _short("({})[1]".format(_body(_match(text, exact=False), NOT_HIDDEN)), text)


def click_xpath(text):
    """
    The element to click for `text`: the first shown, not greyed out element
    whose own text is exactly `text`, then the nearest link or button around
    it (up to 2 levels up), else the element itself. The text is often in a
    tiny inner <span> that Datadog calls invisible; the button is not.
    The "Ready to click" step before it waits until that link or button is
    there, so a footer heading with the same words that loads first is not
    taken.
    """
    base = "({})[1]".format(_body(_match(text), NOT_HIDDEN, NOT_DISABLED))
    # Self and clickable ancestors, in page order (outer first, self last):
    # the one just before self is the nearest clickable; alone, it is self.
    return _short(
        "({}/ancestor-or-self::*[position()<4][{} or position()=1])"
        "[position()=last()-1 or last()=1]".format(base, _CLICK_SELF),
        text,
    )


def split(value, sep="|"):
    """A cell split on `sep` into its non-blank, trimmed parts."""
    return [t.strip() for t in (value or "").split(sep) if t.strip()]


def parse_click_steps(value):
    """
    Click_Steps cell -> [(click text, optional)], in order.
      "Optional() Continue | Datasets" -> [("Continue", True), ("Datasets", False)]
    """
    out = []
    for click in split(value, "|"):
        optional = bool(_OPTIONAL_RE.match(click))
        click = _OPTIONAL_RE.sub("", click, count=1).strip()
        if click:
            out.append((click, optional))
    return out


# "After(<click>):" at the start of a Validation_Text item.
_AFTER_RE = re.compile(r"^after\s*\(", re.IGNORECASE)
_AFTER_END_RE = re.compile(r"^\s*\)\s*:")


def parse_validation(value, clicks):
    """
    Validation_Text cell -> (texts for the first page,
                             {click number: texts checked after it},
                             "After(...)" labels that name no click).
    `clicks` are the Click_Steps texts, in order.
      "Home Page | After(Datasets): Reference | Endpoint_query()"
      with clicks ["Continue", "Datasets"]
      -> (["Home Page"], {1: ["Reference", "Endpoint_query()"]}, [])
    """
    first, after, unknown = [], {}, []
    target, last = first, -1
    for item in split(value, "|"):
        label = _AFTER_RE.match(item)
        if label:
            rest = item[label.end():].lstrip()
            # The click name inside the brackets, as in Click_Steps; spaces
            # before or after it are ignored. The longest name wins (a name
            # may hold its own brackets). A click repeated in Click_Steps: the next
            # one after the last label.
            found, end = None, None
            for i, click in enumerate(clicks):
                close = _AFTER_END_RE.match(rest[len(click):])
                if i > last and rest[: len(click)].lower() == click.lower() and close:
                    if found is None or len(click) > len(clicks[found]):
                        found, end = i, len(click) + close.end()
            if found is not None:
                last = found
                target = after.setdefault(found, [])
                item = rest[end:].strip()
            else:
                close = re.search(r"\)\s*:", rest)
                if close:
                    unknown.append(rest[: close.start()].strip())
                    target = []  # its texts have no click to follow; skipped
                    item = rest[close.end():].strip()
        if item:
            target.append(item)
    return first, after, unknown


def is_after_label(text):
    """True if a Validation_Text item starts with After(...)."""
    return bool(_AFTER_RE.match(text.strip()))


API_KEYWORD = "endpoint_query()"


def is_api(text):
    """True for the keyword Endpoint_query() (upper/lower case and spaces
    ignored): run the row's Endpoint_Query API check at this point."""
    return "".join(text.split()).lower() == API_KEYWORD


def check(text):
    """(step name, XPath) for one text to check."""
    return "Page shows: {}".format(text), text_xpath(text)


def _locator(xpath):
    return {
        "userLocator": {
            "failTestOnCannotLocate": True,
            "values": [{"type": "xpath", "value": xpath}],
        },
    }


def check_step(text):
    """Critical Datadog step: `text` is shown within 60 s."""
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
    Optional wait (up to 15 s) for the link or button with `text` before a
    click (the nearest one around the text, which has a real size). A page
    can load a footer heading or body text with the same words before its
    menu, and the click must not take that one. The test goes on if none
    appears (some sites make plain text clickable).
    """
    xpath = "({}/ancestor-or-self::*[position()<4][{}])[last()]".format(
        _body(_match(text), NOT_HIDDEN, NOT_DISABLED), _CLICK_SELF
    )
    return {
        "name": "Ready to click: {}".format(text),
        "type": "assertElementPresent",
        "timeout": 15,
        "isCritical": False,
        "allowFailure": True,
        "params": {"element": _locator(_short(xpath, text))},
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
