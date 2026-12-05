"""WS-100 (#282): 스크롤 중 주 프레임 문서가 바뀌면 reobserve_required=true.

확정 스펙(.hermes/plans/ws100-confirmed.md, v2-confirmed.md 1~10):
- 스크롤 동안 최상위 Page 주 프레임의 **새 문서 커밋**(navigate 의 기존 계수기) 또는 **같은 문서의 주소 변경**
  (해시 제외, 이벤트마다 누적 — /a→/b→/a 도 감지)이 보이면 reobserve_required 만 true 로 합친다.
- 하위 프레임 변경·hash-only 는 신호가 아니다. 성공 판정·오류 코드·data 는 그대로.
- 판독 실패가 기존 E_PAGE_CRASHED 로 합류해도 이미 본 변경은 flag 에 남는다.
- 리스너는 성공·실패·취소 모두 해제된다(반복 호출로 늘지 않는다).

경계 제어 시험은 제품의 150ms 대기(wait_for_timeout)를 감싸 그 안에서 실제 이동을 일으킨다(높이 판독·scrollBy 는
그대로). 무주입 시험은 페이지 자신의 scroll 이벤트만으로 이동한다. 로컬 loopback 서버만 쓴다(외부 요청 없음).
"""

from __future__ import annotations

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from contracts import ActionType, ErrorCode

from test_scroll_navigation import requires_chromium  # noqa: E402

#: 높이 5000px 고정 문서 — 새 문서로 바뀌어도 높이가 같아 기존 높이 신호로는 잡히지 않는다.
LONG = '<!doctype html><body style="margin:0"><div style="height:5000px">same height</div></body>'
SHORT = '<!doctype html><body style="margin:0">short</body>'
INFINITE = LONG + ("<script>addEventListener('scroll',()=>{let n=document.createElement('div');"
                   "n.style.height='1000px';document.body.append(n)},{once:true})</script>")

ADD_CHILD = ("() => {let f=document.createElement('iframe');f.src='/child';f.style.position='fixed';"
             "f.style.height='20px';document.body.append(f)}")


@pytest.fixture
def local():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.startswith("/loop"):
                # 리다이렉트 고리 → 브라우저 오류 문서(chrome-error://)
                self.send_response(302)
                self.send_header("Location", "/loop")
                self.end_headers()
                return
            if self.path.startswith("/reload"):
                time.sleep(0.025)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(LONG.encode())

        def log_message(self, *args):  # noqa: ANN002
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join()


def _dispatcher(page):
    from actions import ActionDispatcher, DispatchContext
    from perception import PerceptionEngine

    return ActionDispatcher(DispatchContext(page=page, engine=PerceptionEngine()))


def _listeners(page):
    em = page.main_frame._impl_obj._event_emitter
    return len(em.listeners("navigated")), len(page._impl_obj.listeners("framenavigated"))


async def _heights(page):
    return await page.evaluate("[document.body.scrollHeight, document.documentElement.scrollHeight]")


async def _wait_url(page, prefix, timeout=5.0):
    end = time.monotonic() + timeout
    while not page.url.startswith(prefix):
        assert time.monotonic() < end, f"fixture: 주소가 {prefix} 로 가지 않음 ({page.url})"
        await asyncio.sleep(0.01)


async def _seam_scroll(local, case):
    """제품 150ms 대기 안에서 case 의 이동을 일으키고 SCROLL 결과를 돌려준다."""
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)
        p = await b.new_page(viewport={"width": 800, "height": 600})
        await p.goto(local + ("/reload" if case == "same_url" else "/"))
        if case == "child":
            await p.evaluate(ADD_CHILD)
            await p.frames[-1].wait_for_load_state()
        d = _dispatcher(p)
        before = await _heights(p)
        real_wait = p.wait_for_timeout

        async def seam(ms):
            if ms != 150:
                return await real_wait(ms)
            if case == "new_document":
                await asyncio.gather(real_wait(ms), p.goto(local + "/reload", wait_until="domcontentloaded"))
            elif case == "same_url":
                await asyncio.gather(real_wait(ms), p.reload(wait_until="domcontentloaded"))
            elif case == "pending_commit":
                await asyncio.gather(real_wait(ms), p.wait_for_url(local + "/reload", wait_until="domcontentloaded"))
            elif case == "push":
                await p.evaluate("history.pushState({}, '', '/spa')")
                await real_wait(ms)
            elif case == "roundtrip":
                await p.evaluate("() => { history.pushState({}, '', '/spa'); history.replaceState({}, '', '/'); }")
                await real_wait(ms)
            elif case == "hash":
                await p.evaluate("history.pushState({}, '', '#only')")
                await real_wait(ms)
            elif case == "state_only":
                await p.evaluate("history.replaceState({k: 1}, '')")
                await real_wait(ms)
            elif case == "child":
                await p.frames[-1].goto(local + "/other-child")
                await real_wait(ms)
            elif case == "error_document":
                await p.evaluate("location.href = '/loop'")
                await _wait_url(p, "chrome-error:")
                await real_wait(ms)

        p.wait_for_timeout = seam
        if case == "pending_commit":
            # 문서 요청은 액션 전에 시작, 커밋은 스크롤 대기 안에서(25ms 지연 서버).
            await p.evaluate("location.href = '/reload'")
        r = await d.dispatch(ActionType.SCROLL, {"direction": "down", "distance": 500})
        url = p.url
        try:
            after = await _heights(p)
        except Exception:  # noqa: BLE001 — 오류 문서
            after = None
        await b.close()
    return r, url, before, after


@requires_chromium
async def test_same_height_new_document_asks_reobserve(local):
    """높이가 같은 새 문서(예외 없음) — base 에서는 높이 신호가 없어 false 였다."""
    r, url, before, after = await _seam_scroll(local, "new_document")
    assert before == after, "fixture: 새 문서의 높이가 같아야 한다"
    assert url.endswith("/reload")
    assert r.success is True and r.error_code is None
    assert r.reobserve_required is True


@requires_chromium
async def test_same_url_reload_asks_reobserve(local):
    """같은 URL·같은 높이 reload — 주소는 그대로라 새 문서 커밋 계수만이 판별한다."""
    r, url, before, after = await _seam_scroll(local, "same_url")
    assert before == after and url.endswith("/reload")
    assert r.success is True
    assert r.reobserve_required is True


@requires_chromium
async def test_pending_navigation_committed_during_scroll(local):
    """스크롤 직전에 시작된 이동이 스크롤 중 커밋돼도 변경으로 센다."""
    r, url, _, _ = await _seam_scroll(local, "pending_commit")
    assert url.endswith("/reload")
    assert r.success is True
    assert r.reobserve_required is True


@requires_chromium
async def test_push_state_asks_reobserve(local):
    """같은 문서의 주소 변경(pushState) — 새 문서 커밋 0."""
    r, url, _, _ = await _seam_scroll(local, "push")
    assert url.endswith("/spa")
    assert r.success is True
    assert r.reobserve_required is True


@requires_chromium
async def test_round_trip_spa_asks_reobserve(local):
    """/ → /spa → / — 시작·끝 주소가 같아도 중간 변경을 잃지 않는다(latch)."""
    r, url, _, _ = await _seam_scroll(local, "roundtrip")
    assert url == local + "/"
    assert r.success is True
    assert r.reobserve_required is True


@requires_chromium
async def test_error_document_counts_as_document_change(local):
    """오류 문서(chrome-error)로 교체돼도 문서가 바뀐 것으로 본다. 성공 판정은 스크롤 기준 그대로."""
    r, url, _, _ = await _seam_scroll(local, "error_document")
    assert url.startswith("chrome-error:")
    assert r.success is True
    assert r.reobserve_required is True


@requires_chromium
@pytest.mark.parametrize("case", ["hash", "state_only", "child"])
async def test_hash_state_child_changes_do_not_signal(local, case):
    """hash-only·주소 그대로인 history state·하위 프레임 교체만으로는 신호를 올리지 않는다(기존 동작)."""
    r, url, _, _ = await _seam_scroll(local, case)
    if case == "hash":
        assert url.endswith("/#only")
    assert r.success is True
    assert r.reobserve_required is False


async def _native_scroll(local, case):
    """주입 없이 페이지 자신의 scroll 이벤트만으로 이동시키고 SCROLL 한다."""
    from playwright.async_api import async_playwright

    actions = {
        "new_document": "location.href='/reload'",
        "push": "history.pushState({}, '', '/spa')",
        "roundtrip": "history.pushState({}, '', '/spa'); history.replaceState({}, '', '/')",
        "hash": "history.pushState({}, '', '#only')",
        "child": "document.querySelector('iframe').src='/child-next'",
    }
    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)
        p = await b.new_page(viewport={"width": 800, "height": 600})
        await p.goto(local + "/")
        if case == "child":
            await p.evaluate(ADD_CHILD)
            await p.frames[-1].wait_for_load_state()
        await p.evaluate("() => { addEventListener('scroll', () => {" + actions[case] + "}, {once: true}) }")
        events = []
        p.on("framenavigated", lambda f: events.append((f is p.main_frame, f.url)))
        d = _dispatcher(p)
        r = await d.dispatch(ActionType.SCROLL, {"direction": "down", "distance": 500})
        url = p.url
        await b.close()
    return r, url, events


@requires_chromium
@pytest.mark.parametrize("case", ["new_document", "push", "roundtrip"])
async def test_native_scroll_event_change_asks_reobserve(local, case):
    r, url, events = await _native_scroll(local, case)
    assert any(main for main, _ in events), "fixture: 주 프레임이 실제로 이동해야 한다"
    if case == "roundtrip":
        assert url == local + "/"
    assert r.success is True
    assert r.reobserve_required is True


@requires_chromium
@pytest.mark.parametrize("case", ["hash", "child"])
async def test_native_scroll_event_hash_or_child_stays_false(local, case):
    r, _, events = await _native_scroll(local, case)
    assert events, "fixture: 프레임 이동이 실제로 일어나야 한다"
    assert r.success is True
    assert r.reobserve_required is False


@requires_chromium
async def test_commit_then_reader_failure_keeps_flag_on_existing_error(local):
    """실제 커밋 뒤 판독 실패(합성)가 기존 E_PAGE_CRASHED 로 합류해도 flag 는 남는다 — 오류 모양은 그대로."""
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)
        p = await b.new_page()
        await p.goto(local + "/reload")
        d = _dispatcher(p)

        async def fail(ms):
            await p.reload(wait_until="domcontentloaded")
            raise RuntimeError("synthetic scroll reader failure after real document commit")

        p.wait_for_timeout = fail
        r = await d.dispatch(ActionType.SCROLL, {"direction": "down"})
        await b.close()
    assert r.success is False
    assert r.error_code is ErrorCode.PAGE_CRASHED
    assert "synthetic scroll reader failure" in (r.error_message or "")
    assert r.reobserve_required is True


@requires_chromium
async def test_reader_failure_without_change_stays_false():
    """변경이 없으면 실패 응답의 flag 도 기존 그대로(false)."""
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)
        p = await b.new_page()
        await p.set_content(LONG)
        d = _dispatcher(p)

        async def fail(ms):
            raise RuntimeError("synthetic failure")

        p.wait_for_timeout = fail
        r = await d.dispatch(ActionType.SCROLL, {"direction": "down"})
        await b.close()
    assert r.success is False and r.error_code is ErrorCode.PAGE_CRASHED
    assert r.reobserve_required is False


@requires_chromium
@pytest.mark.parametrize(
    "html,start_y,direction,distance,expect",
    [
        (INFINITE, 0, "down", 100000, {"reobserve": True}),  # 무한 스크롤: 높이 증가 → 지금처럼 재관찰
        (LONG, 0, "up", 500, {"reobserve": False, "no_effect": True}),  # 긴 본문 상단에서 위로: no_effect
        (LONG, 900, "up", 200, {"reobserve": False, "px": -200}),  # 실제 위로 이동
        (SHORT, 0, "down", 500, {"reobserve": False, "no_effect": True}),  # 짧은 본문
    ],
    ids=["infinite", "no_effect", "up", "short"],
)
async def test_unchanged_document_controls_keep_existing_signals(html, start_y, direction, distance, expect):
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)
        p = await b.new_page(viewport={"width": 800, "height": 600})
        await p.set_content(html)
        await p.evaluate(f"window.scrollTo(0, {start_y})")
        d = _dispatcher(p)
        r = await d.dispatch(ActionType.SCROLL, {"direction": direction, "distance": distance})
        await b.close()
    assert r.success is True
    assert r.reobserve_required is expect["reobserve"]
    if "no_effect" in expect:
        assert r.data.get("no_effect") is True
    if "px" in expect:
        assert r.data["scrolled_px"] == expect["px"]


@requires_chromium
async def test_listeners_do_not_accumulate():
    """반복 호출·실패·취소 모두 리스너가 호출 전과 같은 수로 돌아온다."""
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)
        p = await b.new_page()
        await p.set_content(LONG)
        d = _dispatcher(p)
        start = _listeners(p)
        for _ in range(12):
            r = await d.dispatch(ActionType.SCROLL, {"direction": "down", "distance": 1})
            assert r.success
            assert _listeners(p) == start
        real_wait = p.wait_for_timeout

        async def fail(ms):
            raise RuntimeError("synthetic failure")

        p.wait_for_timeout = fail
        r = await d.dispatch(ActionType.SCROLL, {"direction": "down"})
        assert r.success is False
        assert _listeners(p) == start

        async def cancel(ms):
            raise asyncio.CancelledError()

        p.wait_for_timeout = cancel
        with pytest.raises(asyncio.CancelledError):
            await d.dispatch(ActionType.SCROLL, {"direction": "down"})
        assert _listeners(p) == start
        p.wait_for_timeout = real_wait
        # 취소 뒤 다음 호출(변경 없음)에 이전 호출의 상태가 새지 않는다.
        r = await d.dispatch(ActionType.SCROLL, {"direction": "down", "distance": 1})
        assert r.success and r.reobserve_required is False
        await b.close()


async def test_fake_page_without_event_api_keeps_behavior():
    """이벤트 API 가 없는 가짜 페이지에서도 새 예외 없이 기존 판정."""
    from test_scroll_navigation import _FakePage

    page = _FakePage(lambda: RuntimeError("x"), fail_times=0)
    r = await _dispatcher(page).dispatch(ActionType.SCROLL, {"direction": "down"})
    assert r.success is True
    assert r.reobserve_required is False


@requires_chromium
async def test_mcp_public_call_round_trip_and_hash(local):
    """실제 MCP call_tool — 왕복 SPA 는 true, hash-only 는 false."""
    from interface.mcp_server import BrowserMCPServer

    async with BrowserMCPServer() as server:
        nav = await server.call_tool("browser_navigate", {"url": local + "/"})
        assert nav.success, nav.error_message
        p = server._page
        await p.evaluate("() => { addEventListener('scroll', () => { history.pushState({}, '', '/spa');"
                         " history.replaceState({}, '', '/') }, {once: true}) }")
        r = await server.call_tool("browser_scroll", {"direction": "down"})
        assert r.success is True
        assert r.reobserve_required is True
        await p.evaluate("() => { addEventListener('scroll', () => { history.pushState({}, '', '#h') }, {once: true}) }")
        r = await server.call_tool("browser_scroll", {"direction": "down"})
        assert r.success is True
        assert r.reobserve_required is False
