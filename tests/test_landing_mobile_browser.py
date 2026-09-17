"""Mobile browser coverage for the marketing landing pages (``ui/landing``).

Opt-in like the rest of the browser suite: ``RUN_BROWSER_TESTS=1``.

This lives beside ``test_starity_mobile_browser.py`` rather than inside it
because that module covers the signed-in product pages; the two suites share
nothing but a static file server, and a landing regression should not be read
as a product-navigation failure.

What is pinned here is the bug these tests were written for: on a phone the
landing page opened on a black screen with one line of text, no logo, no
navigation and no call to action, and stayed that way for thousands of pixels
because the whole page was a scroll-jacked runway sized for a desktop.
"""

from __future__ import annotations

import http.server
import os
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

PHONES = [(390, 844), (360, 740)]


def _require_browser_tests():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run Starity browser tests")
    return pytest.importorskip("playwright.sync_api")


@contextmanager
def _serve_ui():
    ui_dir = Path(__file__).resolve().parents[1] / "ui"

    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    handler = lambda *args, **kwargs: http.server.SimpleHTTPRequestHandler(  # noqa: E731
        *args,
        directory=str(ui_dir),
        **kwargs,
    )
    with ReusableTCPServer(("127.0.0.1", 0), handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_address[1]}"
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


@contextmanager
def _phone(playwright, base_url, page_path, width, height):
    browser = playwright.chromium.launch()
    page = browser.new_page(viewport={"width": width, "height": height})
    errors: list[str] = []
    requests: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("request", lambda request: requests.append(request.url))
    # Fonts and stock photography are third party; keep the test offline.
    page.route("https://**/*", lambda route: route.abort())
    page.goto(f"{base_url}/{page_path}", wait_until="load")
    page.wait_for_timeout(700)
    try:
        yield page, errors, requests
    finally:
        browser.close()


LANDING_PROBE = """
() => {
  const nav = document.getElementById('s0-nav');
  const style = getComputedStyle(nav);
  const box = el => {
    const b = el.getBoundingClientRect();
    return {left: b.left, right: b.right, top: b.top, bottom: b.bottom,
            width: b.width, height: b.height};
  };
  const offsetTop = el => el.getBoundingClientRect().top + window.scrollY;
  const spilling = sel => [...document.querySelectorAll(sel)]
    .filter(el => {
      const b = el.getBoundingClientRect();
      return b.width === 0 || b.left < -0.5 || b.right > window.innerWidth + 0.5;
    })
    .map(el => el.textContent.trim().slice(0, 30));
  return {
    viewportWidth: window.innerWidth,
    documentWidth: document.documentElement.scrollWidth,
    navOpacity: Number(style.opacity),
    navPointerEvents: style.pointerEvents,
    navCta: box(nav.querySelector('.nav-cta')),
    navLogo: box(nav.querySelector('.nav-logo')),
    heroCta: box(document.querySelector('#story-cta .btn-primary')),
    howItWorksTop: offsetTop(document.getElementById('s4-how')),
    cardsOffScreen: spilling('.s2-card'),
    chipsOffScreen: spilling('.s3-chip'),
    heroVideoDisplay: getComputedStyle(document.getElementById('hero-video')).display,
  };
}
"""


@pytest.mark.parametrize(("width", "height"), PHONES)
def test_landing_page_is_readable_on_a_phone(width: int, height: int):
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        with _phone(
            playwright, base_url, "landing/index.html", width, height
        ) as (page, errors, requests):
            probe = page.evaluate(LANDING_PROBE)

    # The nav is there before a single pixel of scrolling — logo and call to
    # action both inside the viewport, and tappable.
    assert probe["navOpacity"] == 1
    assert probe["navPointerEvents"] == "auto"
    for element in ("navLogo", "navCta", "heroCta"):
        element_box = probe[element]
        assert element_box["width"] > 0, element
        assert element_box["left"] >= 0, element
        assert element_box["right"] <= width, element
        assert element_box["top"] < height, element

    # No horizontal overflow, and nothing parked outside the viewport where
    # `overflow-x: hidden` makes it unreachable.
    assert probe["documentWidth"] <= probe["viewportWidth"]
    assert probe["cardsOffScreen"] == []
    assert probe["chipsOffScreen"] == []

    # The first "how it works" content is a couple of screens down, not the
    # ~10,400px the desktop runways used to impose.
    assert probe["howItWorksTop"] < 4000

    # A phone is not made to download the 7.2MB hero video for a static frame.
    assert probe["heroVideoDisplay"] == "none"
    assert not any("hero.mp4" in url for url in requests)
    assert errors == []


@pytest.mark.parametrize(
    "page_path",
    ["landing/faq.html", "landing/pricing.html", "landing/career-blog.html"],
)
def test_secondary_landing_pages_keep_their_navigation_on_a_phone(
    page_path: str,
):
    """The shared `.pg-nav` used to be hidden wholesale under 768px, taking
    the primary call to action with it."""

    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        with _phone(playwright, base_url, page_path, 390, 844) as (
            page,
            errors,
            _requests,
        ):
            probe = page.evaluate(
                """
                () => {
                  const links = [...document.querySelectorAll('.pg-nav-links a')];
                  const cta = document.querySelector('.pg-nav-cta');
                  const ctaBox = cta.getBoundingClientRect();
                  return {
                    viewportWidth: window.innerWidth,
                    documentWidth: document.documentElement.scrollWidth,
                    visibleLinks: links.filter(
                      a => a.getBoundingClientRect().width > 0
                    ).length,
                    ctaLeft: ctaBox.left,
                    ctaRight: ctaBox.right,
                    ctaWidth: ctaBox.width,
                    ctaPadding: [
                      parseFloat(getComputedStyle(cta).paddingLeft),
                      parseFloat(getComputedStyle(cta).paddingRight),
                    ],
                    ctaLabelWidth: (() => {
                      const range = document.createRange();
                      range.selectNodeContents(cta);
                      return range.getBoundingClientRect().width;
                    })(),
                  };
                }
                """
            )

    assert probe["visibleLinks"] >= 4
    assert probe["ctaLeft"] >= 0
    assert probe["ctaRight"] <= probe["viewportWidth"]
    # The label sits inside the button instead of being squeezed out of it.
    # A bare `.pg-nav-links a` rule outranks `.pg-nav-cta` and flattened the
    # padding to zero, leaving the text touching both edges of the pill.
    pad_left, pad_right = probe["ctaPadding"]
    assert pad_left >= 10 and pad_right >= 10
    assert probe["ctaLabelWidth"] <= probe["ctaWidth"] - pad_left - pad_right + 1
    assert probe["documentWidth"] <= probe["viewportWidth"]
    assert errors == []


def test_desktop_landing_story_is_untouched():
    """Mobile must not be bought by flattening the desktop experience."""

    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        with _phone(
            playwright, base_url, "landing/index.html", 1440, 900
        ) as (page, errors, requests):
            probe = page.evaluate(
                """
                () => ({
                  heroRunway: document.getElementById('s1-hero').offsetHeight,
                  stickyPosition: getComputedStyle(
                    document.getElementById('s1-sticky')
                  ).position,
                  navVisibleAtTop: document
                    .getElementById('s0-nav')
                    .classList.contains('visible'),
                  videoDisplay: getComputedStyle(
                    document.getElementById('hero-video')
                  ).display,
                })
                """
            )

    assert probe["heroRunway"] == pytest.approx(900 * 4.8, rel=0.02)
    assert probe["stickyPosition"] == "sticky"
    assert probe["navVisibleAtTop"] is False
    assert probe["videoDisplay"] != "none"
    assert any("hero.mp4" in url for url in requests)
    assert errors == []


DEEP_SCROLL = 14_000


def _nav_state(page):
    return page.evaluate(
        """
        () => {
          const nav = document.getElementById('s0-nav');
          const style = getComputedStyle(nav);
          return {
            scrollY: window.scrollY,
            navOpacity: Number(style.opacity),
            navPointerEvents: style.pointerEvents,
          };
        }
        """
    )


def test_desktop_nav_survives_a_load_already_scrolled_past_the_hero():
    """Regression: the nav toggle used to live inside the hero rAF loop.

    That loop only runs while ``#s1-hero`` is near the viewport, so a desktop
    load that starts deep in the page — a reload mid-article, or a
    back-navigation that misses bfcache — never ran the toggle once and the
    nav stayed at its base ``opacity: 0; pointer-events: none`` for good. It
    did not self-heal either: scrolling further down keeps the hero off
    screen, so the only way back was scrolling to the very top.
    """

    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        with _phone(
            playwright, base_url, "landing/index.html", 1440, 900
        ) as (page, errors, _requests):
            page.evaluate(f"window.scrollTo(0, {DEEP_SCROLL})")
            page.wait_for_timeout(300)
            page.reload(wait_until="load")
            page.wait_for_timeout(700)
            restored = _nav_state(page)

            # And it must not depend on the browser restoring scroll: a deep
            # link lands past the hero on a fresh load too.
            page.goto(f"{base_url}/landing/index.html#s4-how", wait_until="load")
            page.wait_for_timeout(700)
            deep_link = _nav_state(page)

            page.evaluate("window.scrollBy(0, 900)")
            page.wait_for_timeout(400)
            after_scrolling = _nav_state(page)

    for label, probe in (
        ("reload", restored),
        ("deep link", deep_link),
        ("after scrolling further", after_scrolling),
    ):
        assert probe["scrollY"] > 2000, f"{label}: expected a deep scroll position"
        assert probe["navOpacity"] == 1, label
        assert probe["navPointerEvents"] == "auto", label

    assert errors == []


def test_desktop_nav_still_reveals_on_scroll_and_hides_again_at_the_top():
    """The reveal itself must survive being hoisted out of the rAF loop.

    Hidden over the hero runway, present once the hero bottom is halfway
    past the viewport, hidden again on the way back to the top.
    """

    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        with _phone(
            playwright, base_url, "landing/index.html", 1440, 900
        ) as (page, errors, _requests):
            states = {}
            for label, y in (("top", 0), ("mid_hero", 2500), ("past_hero", 8000)):
                page.evaluate(f"window.scrollTo(0, {y})")
                page.wait_for_timeout(400)
                states[label] = _nav_state(page)
            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(600)
            states["back_at_top"] = _nav_state(page)

    assert states["top"]["navPointerEvents"] == "none"
    assert states["mid_hero"]["navPointerEvents"] == "none"
    # Mid-transition when the frame is sampled; the class is what matters.
    assert states["past_hero"]["navOpacity"] > 0.9
    assert states["past_hero"]["navPointerEvents"] == "auto"
    assert states["back_at_top"]["navPointerEvents"] == "none"
    assert errors == []
