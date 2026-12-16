import pytest

from carstat.core.block_detector import Verdict, detect


def test_static_page_ok(fixture_html):
    assert detect(200, fixture_html("static_product.html")).verdict == Verdict.OK


def test_cloudflare_interstitial_blocked_even_with_200(fixture_html):
    d = detect(200, fixture_html("cloudflare_challenge.html"))
    assert d.verdict == Verdict.BLOCKED
    assert "cloudflare" in d.reason


def test_cloudflare_403_blocked(fixture_html):
    assert detect(403, fixture_html("cloudflare_challenge.html")).verdict == Verdict.BLOCKED


@pytest.mark.parametrize("status", [401, 403, 429])
def test_block_statuses(status):
    assert detect(status, b"<html><body>nope</body></html>").verdict == Verdict.BLOCKED


def test_cf_mitigated_header():
    d = detect(200, b"<html></html>", {"CF-Mitigated": "challenge"})
    assert d.verdict == Verdict.BLOCKED


def test_spa_shell_needs_js(fixture_html):
    assert detect(200, fixture_html("spa_shell.html")).verdict == Verdict.NEEDS_JS


def test_spa_shell_after_browser_is_empty(fixture_html):
    assert detect(200, fixture_html("spa_shell.html"), rendered=True).verdict == Verdict.EMPTY


def test_normal_page_with_cf_bot_script_is_not_blocked(fixture_html):
    assert detect(200, fixture_html("normal_with_cf_script.html")).verdict == Verdict.OK


def test_login_captcha_on_rich_page_not_blocked(fixture_html):
    html = fixture_html("normal_with_cf_script.html").replace(b"</body>", b'<div class="g-recaptcha"></div></body>')
    assert detect(200, html).verdict == Verdict.OK


def test_thin_captcha_page_blocked():
    html = b'<html><body><div class="g-recaptcha"></div>Please solve</body></html>'
    assert detect(200, html).verdict == Verdict.BLOCKED


def test_404_is_not_a_block():
    assert detect(404, b"<html><body>not found</body></html>").verdict == Verdict.EMPTY


def test_503_plain_thin_is_block_but_rich_is_error(fixture_html):
    assert detect(503, b"<html>busy</html>").verdict == Verdict.BLOCKED
    assert detect(503, fixture_html("normal_with_cf_script.html")).verdict == Verdict.EMPTY


def test_selectors_matched_nothing(fixture_html):
    html = fixture_html("static_product.html")
    assert detect(200, html, expected_hits=0).verdict == Verdict.NEEDS_JS
    assert detect(200, html, expected_hits=0, rendered=True).verdict == Verdict.EMPTY


def test_rendered_solved_page_ignores_stale_challenge_headers(fixture_html):
    # After solve_cloudflare the browser's headers/status can still be the challenge hop's.
    html = fixture_html("normal_with_cf_script.html")
    assert detect(200, html, {"cf-mitigated": "challenge"}, rendered=True).verdict == Verdict.OK
    assert detect(403, html, {"cf-mitigated": "challenge"}, rendered=True).verdict == Verdict.OK


def test_rendered_challenge_dom_still_blocked(fixture_html):
    html = fixture_html("cloudflare_challenge.html")
    assert detect(200, html, {"cf-mitigated": "challenge"}, rendered=True).verdict == Verdict.BLOCKED


def test_rendered_thin_page_with_challenge_header_still_blocked():
    assert detect(200, b"<html><body>hi</body></html>", {"cf-mitigated": "challenge"}, rendered=True).verdict == (
        Verdict.BLOCKED
    )


def test_unrendered_challenge_header_blocks(fixture_html):
    html = fixture_html("normal_with_cf_script.html")
    assert detect(200, html, {"cf-mitigated": "challenge"}).verdict == Verdict.BLOCKED


def test_page_naming_vendors_is_not_blocked_after_solve(fixture_html):
    # Synthetic stand-in for the solved nopecha /demo page: thin, names DataDome/PerimeterX/hCaptcha
    # in plain text, keeps Cloudflare's challenge-platform script, and may carry stale headers.
    html = fixture_html("solved_vendor_demo.html")
    assert detect(200, html, rendered=True).verdict == Verdict.OK
    assert detect(200, html, {"cf-mitigated": "challenge"}, rendered=True).verdict == Verdict.OK


def test_vendor_names_in_text_are_not_markers():
    html = b"<html><body><p>We compare DataDome and PerimeterX pricing.</p>" + b"x " * 150 + b"</body></html>"
    assert detect(200, html).verdict == Verdict.OK


def test_vendor_script_on_thin_http_page_is_block():
    html = b'<html><head><script src="https://js.datadome.co/tags.js"></script></head><body>hi</body></html>'
    assert detect(200, html).verdict == Verdict.BLOCKED


def test_vendor_script_on_rendered_page_is_not_block_by_itself():
    html = b'<html><head><script src="https://js.datadome.co/tags.js"></script></head><body>' + b"word " * 120
    assert detect(200, html + b"</body></html>", rendered=True).verdict == Verdict.OK


def test_rendered_captcha_widget_on_thin_page_still_blocked():
    html = b'<html><body><div class="g-recaptcha" data-sitekey="x"></div>Please verify</body></html>'
    assert detect(200, html, rendered=True).verdict == Verdict.BLOCKED
