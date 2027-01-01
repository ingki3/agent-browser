"""WS-110 E (#283-①): 사이트 고유 문구를 그 사이트 밖에서 만나면 이유에도 사이트 이름을 쓰지 않는다.

vendor 는 이미 주소로 가른다(WS-30b). 이유 문구만 '네이버 …' 로 남아 다른 사이트의 화면을 네이버 차단으로 전했다.
kind·vendor 와 다른 규칙(CDN·Bing 쌍·HTTP 상태)은 그대로다.
"""

from __future__ import annotations

import itertools

import pytest

from agent.loop import _challenge_key
from browser.challenge import ChallengeKind, classify, detect_challenge, detect_challenge_strict

from test_challenge import requires_chromium

SEC, LIMIT = "보안 확인을 완료해 주세요", "접속이 일시적으로 제한되었습니다"
CASES = ((SEC, ChallengeKind.CAPTCHA, "보안 확인 화면"), (LIMIT, ChallengeKind.BLOCKED, "접속 일시 제한"))
ON_SITE = ("https://naver.com/", "https://m.naver.com/x", "https://m.naver.com./")
OFF_SITE = ("https://etk.srail.kr/", "https://evil-naver.com/", "https://naver.com.invalid/", "http://127.0.0.1:1/",
            "about:blank", "http://[", "", None)


@pytest.mark.parametrize("text,kind,plain", CASES)
@pytest.mark.parametrize("url", ON_SITE + OFF_SITE)
def test_reason_names_the_site_only_on_its_domain(url, text, kind, plain):
    got = classify("", text, len(text), "", None, url=url)
    on = url in ON_SITE
    assert (got.kind, got.vendor) == (kind, "naver" if on else "generic")
    assert got.reason == ("네이버 " + plain if on else plain)


def test_other_rules_keep_their_reason():
    def reason(title, text, url="http://x.test/", status=None):
        return classify(title, text, len(text), "", status, url=url).reason

    assert reason("Just a moment", "x") == "Cloudflare 브라우저 확인 화면"
    assert reason("", "sorry, you have been blocked") == "Cloudflare 차단 화면"
    assert reason("", "access denied reference #1") == "Akamai 접근 거부(Access Denied)"
    assert reason("", "no", status=403) == "HTTP 403 + 짧은 본문(2자)"
    assert reason("", "마지막 한 단계 계속하려면 아래 과제 해결", "https://www.bing.com/") == (
        "Bing 과제 화면(계속하려면 과제 해결 요구)")
    assert reason("", "마지막 한 단계 계속하려면 아래 과제 해결") == ""


def test_forced_continue_keys_still_tell_judgements_apart():
    """강제 계속 키(kind·vendor·reason): 같은 판정은 같은 키, 다른 판정·다른 사이트 구분은 다른 키."""
    def key(text, url):
        return _challenge_key(classify("", text, len(text), "", None, url=url))

    assert key(SEC, "http://a.test/1") == key(SEC, "http://a.test/2")
    keys = [key(t, u) for t in (SEC, LIMIT) for u in ("http://a.test/", "https://naver.com/")]
    assert all(a != b for a, b in itertools.combinations(keys, 2))


@requires_chromium
@pytest.mark.parametrize("text,kind,plain", CASES)
async def test_page_and_isolated_worlds_agree(text, kind, plain):
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.route("**/*", lambda r: r.fulfill(
                status=200, content_type="text/html; charset=utf-8", body=f"<!doctype html><p>{text}</p>"))
            for url, name in (("https://shop.naver.com/", "네이버 " + plain), ("https://shop.test/", plain)):
                await page.goto(url)
                cdp = await page.context.new_cdp_session(page)
                frame = (await cdp.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
                world = (await cdp.send("Page.createIsolatedWorld", {"frameId": frame}))["executionContextId"]

                async def isolated(expression):
                    got = await cdp.send("Runtime.evaluate", {
                        "expression": expression, "contextId": world, "returnByValue": True})
                    return got["result"]["value"]

                seen = [await detect_challenge(page), await detect_challenge_strict(page, isolated=isolated)]
                assert [(c.kind, c.reason) for c in seen] == [(kind, name)] * 2, url
        finally:
            await browser.close()
