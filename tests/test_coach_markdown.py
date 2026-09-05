"""The coach replies in markdown, so the chat has to render it.

The model writes "**Growth Phase**" and the thread printed exactly that -
asterisks and all - because addTurn escaped the text and converted newlines but
never interpreted anything else.

The subset rendered here is deliberately small, and the ordering is the whole
safety argument: esc() runs first, so every "<" in model output is already
&lt; before any markup is added. The only HTML that can reach the DOM is what
mdFormat and mdInline emit themselves. Links are not linkified, because an href
is an attribute whose contents the model would be choosing.
"""

from __future__ import annotations

import os
import pathlib

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = ROOT / "ui" / "product" / "coach.html"
SOURCE = PAGE.read_text(encoding="utf-8")


def _formatter() -> str:
    """The two functions, lifted out of the page for direct evaluation."""
    return SOURCE[SOURCE.index("function esc(s)"):SOURCE.index("/* ── session state ── */")]


SAMPLE = """Hi. Let me cut straight to it.

I see you're in a **Growth Phase** aiming to **Scale**, with stability as your
primary motivator.

**What's your current role?**

- more *people*
- more `revenue`

1. first
2. second

## A heading
"""


# -- Source-level guarantees ---------------------------------------------------


def test_the_bubble_renders_markdown_rather_than_escaping_it():
    assert '<div class="bubble">${mdFormat(text)}</div>' in SOURCE
    # The old behaviour printed the raw text with newlines swapped for breaks.
    assert 'esc(text).replace(/\\n/g,"<br>")' not in SOURCE


def test_escaping_happens_before_any_markup_is_added():
    """The ordering is the safety property: if markup were added first, model
    output could close a tag and inject an element."""
    body = SOURCE[SOURCE.index("function mdFormat"):]
    body = body[:body.index("/* ── session state")]
    assert "esc(raw).split" in body


def test_links_are_not_linkified():
    """An href is an attribute whose contents the model would choose."""
    block = _formatter()
    for unsafe in ("<a href", "javascript:", "createElement('a')"):
        assert unsafe not in block, unsafe


@pytest.mark.parametrize("element", ["strong", "em", "code", "ul", "ol", "li"])
def test_the_supported_subset_is_declared(element):
    block = _formatter()
    assert f"<{element}>" in block, element


# -- Rendered behaviour --------------------------------------------------------


def _render(sample: str) -> dict:
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run browser tests")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_content("<div id='out'></div>")
        page.add_script_tag(content=_formatter())
        page.evaluate(
            "([s]) => { window.pwned = false;"
            " document.getElementById('out').innerHTML = mdFormat(s); }",
            [sample],
        )
        result = {
            "strong": [
                page.locator("#out strong").nth(index).inner_text()
                for index in range(page.locator("#out strong").count())
            ],
            "em": page.locator("#out em").count(),
            "code": page.locator("#out code").count(),
            "ul_items": page.locator("#out ul li").count(),
            "ol_items": page.locator("#out ol li").count(),
            "headings": page.locator("#out .mdh").count(),
            "images": page.locator("#out img").count(),
            "scripts": page.locator("#out script").count(),
            "svgs": page.locator("#out svg").count(),
            "executed": page.evaluate("window.pwned"),
            "text": page.locator("#out").inner_text(),
        }
        browser.close()
        return result


def test_bold_reaches_the_reader_as_bold():
    rendered = _render(SAMPLE)

    assert "Growth Phase" in rendered["strong"]
    assert "Scale" in rendered["strong"]
    # ...and the asterisks are gone from the visible text.
    assert "**" not in rendered["text"]


def test_the_rest_of_the_subset_renders():
    rendered = _render(SAMPLE)

    assert rendered["em"] == 1
    assert rendered["code"] == 1
    assert rendered["ul_items"] == 2
    assert rendered["ol_items"] == 2
    assert rendered["headings"] == 1


def test_model_supplied_html_is_still_inert():
    """The same guarantee the plan panel already had: an AI field that contains
    markup is shown, not run."""
    rendered = _render(
        'before <img src=x onerror="window.pwned=true"> '
        '<script>window.pwned=true</script> '
        '<svg onload="window.pwned=true"></svg> after'
    )

    assert rendered["images"] == 0
    assert rendered["scripts"] == 0
    assert rendered["svgs"] == 0
    assert rendered["executed"] is False
    assert "<img src=x" in rendered["text"]


def test_an_unmatched_asterisk_is_left_alone():
    """A lone asterisk in prose must not swallow the rest of the line."""
    rendered = _render("2 * 3 is six, and a lone * here")

    assert rendered["em"] == 0
    assert "2 * 3 is six" in rendered["text"]
