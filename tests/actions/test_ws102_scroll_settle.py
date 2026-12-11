"""WS-102 (#314): JS 부드러운 스크롤이 정착하기 전 위치로 성공을 보고하지 않는다.

확정 스펙(.hermes/plans/ws102-confirmed.md, ws102-evidence/v2-confirmed.md §1):
- 일반 스크롤은 새 고정 대기 없이 기존 150ms 유예 안에서 약 50·100ms 보조 판독을 겹친다. 응답 봉투는 v1.28.0 과
  바이트 동일(아래 시험은 v1.28.0 `_scroll_once` 사본과 같은 서버·같은 페이지에서 번갈아 비교).
- 유예 안에서 움직임이 보였을 때만 50ms 폴링으로 100ms 안정 구간을 확인한다(두 판독이 같다는 것만으로 정착이 아님).
- 추가 상한 1500ms 는 단조 deadline — sleep 과 판독 모두 남은 예산만 쓴다.
- 상한이면 success 유지 + 기존 reobserve_required 만 true. 새 data 키 없음.
- 정착 구간은 WS-100 문서 변경 latch 안(280ms 뒤 새 문서·URL 왕복도 flag).

로컬 loopback 서버만 쓴다(외부 요청 없음). 페이지 값은 모두 합성.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

import pytest

from contracts import ActionType

from test_scroll_navigation import requires_chromium  # noqa: E402

#: 페이지 자체 JS 애니메이션(rAF 선형 / 32ms 타이머 + cubic) — 라이브러리 스크롤을 닮은 독립 모형.
_JS_SCROLL = """const native=window.scrollTo.bind(window); let serial=0;
window.scrollBy=(x,y)=>{const id=++serial,start=scrollY,end=start+y,t=performance.now();
function step(now){if(id!==serial)return;let p=Math.min(1,(now-t)/DURATION);native(0,start+(end-start)*EASE);
if(p<1)SCHEDULE;} SCHEDULE;};"""


def _js(duration: int, cubic: bool) -> str:
    ease = "(p<0.5?4*p*p*p:1-Math.pow(-2*p+2,3)/2)" if cubic else "p"
    sched = "setTimeout(()=>step(performance.now()),32)" if cubic else "requestAnimationFrame(step)"
    return (_JS_SCROLL.replace("DURATION", str(duration)).replace("EASE", ease)
            .replace("SCHEDULE", sched))


def _page(mode: str) -> str:
    css = "smooth" if mode == "css" else "auto"
    script = ""
    if mode == "js700":
        script = _js(700, cubic=False)
    elif mode == "js1600":
        script = _js(1600, cubic=True)
    elif mode == "step70":
        # 거친 타이머 라이브러리 모형: 70ms 마다 200px 씩 15번(약 1050ms) — 50ms 간격 두 판독이 같은 순간이 자주 있다.
        script = ("window.scrollBy=(x,y)=>{let n=0;const h=setInterval(()=>{scrollTo(0,scrollY+200);"
                  "if(++n>=15)clearInterval(h)},70)};")
    elif mode == "endless":
        # 멈추지 않는 페이지(자동 슬라이드 모형): 스크롤 요청 뒤 16ms 마다 계속 움직인다.
        script = "window.scrollBy=(x,y)=>{setInterval(()=>scrollTo(0,(scrollY+13)%7000),16)};"
    elif mode == "endless_block":
        # 계속 움직이다 600ms 에 주 스레드를 2.5초 붙잡는다 — 판독이 상한 넘어 매달리는 경우.
        script = ("window.scrollBy=(x,y)=>{setInterval(()=>scrollTo(0,(scrollY+13)%7000),16);"
                  "setTimeout(()=>{const t=performance.now();while(performance.now()-t<2500){}},600)};")
    elif mode == "newdoc":
        # 계속 움직이다 280ms 에 새 문서(같은 높이)로 — 정착 확인 중에 문서가 바뀐다.
        script = ("window.scrollBy=(x,y)=>{function f(){scrollTo(0,scrollY+7);requestAnimationFrame(f)}f();"
                  "setTimeout(()=>{location.href='/scroll?mode=auto'},280)};")
    elif mode == "roundtrip":
        # 350ms 동안 움직이고 280ms 에 주소 왕복(/scroll → /elsewhere → /scroll) — 끝 주소는 시작과 같다.
        script = ("window.scrollBy=(x,y)=>{let t=performance.now();function f(){scrollTo(0,scrollY+7);"
                  "if(performance.now()-t<350)requestAnimationFrame(f)}f();setTimeout(()=>{"
                  "history.pushState({},'','/elsewhere');history.replaceState({},'','/scroll?mode=roundtrip')},280)};")
    return (f"<!doctype html><html><head><style>html{{scroll-behavior:{css}}}body{{margin:0;height:9000px}}"
            f"</style></head><body><p id=read>scroll</p><script>{script}</script></body></html>")


@pytest.fixture
def local():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            u = urlsplit(self.path)
            if u.path == "/robots.txt":
                body = b"User-agent: *\nAllow: /\n"
            else:
                body = _page(parse_qs(u.query).get("mode", ["auto"])[0]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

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


async def _scroll(local: str, mode: str, distance: int = 3000):
    """mode 페이지에서 SCROLL 하고 (결과, 걸린 초, 반환 직후 y, 충분히 뒤 y, 시작 y, 리스너 전·후, dispatcher)."""
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)
        p = await b.new_page(viewport={"width": 800, "height": 600})
        await p.goto(f"{local}/scroll?mode={mode}")
        d = _dispatcher(p)
        start_listeners = _listeners(p)
        start_y = await p.evaluate("Math.round(scrollY)")
        t = time.perf_counter()
        # 상한이 깨져 끝나지 않으면 시험이 매달리지 않고 실패하도록 넉넉한 바깥 상한(10초).
        r = await asyncio.wait_for(d.dispatch(ActionType.SCROLL, {"direction": "down", "distance": distance}), 10)
        elapsed = time.perf_counter() - t
        end_listeners = _listeners(p)
        try:
            y_now = await p.evaluate("Math.round(scrollY)")
        except Exception:  # noqa: BLE001 — 문서 교체 중
            y_now = None
        await asyncio.sleep(2.0)
        try:
            y_late = await p.evaluate("Math.round(scrollY)")
        except Exception:  # noqa: BLE001
            y_late = None
        await b.close()
    return r, elapsed, y_now, y_late, start_y, (start_listeners, end_listeners), d


@requires_chromium
async def test_js700_reports_settled_position(local):
    """rAF 700ms 애니메이션: 정착한 위치를 보고한다. base: 150ms 시점 위치(수백 px)로 재관찰 없이 성공."""
    r, elapsed, y_now, y_late, start, _, _ = await _scroll(local, "js700")
    assert y_late == start + 3000, "fixture: 페이지 스크롤은 결국 3000px 를 간다"
    assert r.success is True and r.error_code is None
    assert r.data["scrolled_px"] == 3000, f"정착 전 위치 보고: {r.data} ({elapsed:.3f}s)"
    assert r.reobserve_required is False
    assert set(r.data) - {"latency_ms"} == {"scrolled", "scrolled_px"}
    assert elapsed < 0.15 + 1.5 + 0.6


@requires_chromium
async def test_coarse_steps_need_100ms_stable_window(local):
    """70ms 간격 계단 이동: 두 판독이 같다는 것만으로는 정착이 아니다 — 100ms 안정 구간이 있어야 끝난 것."""
    r, elapsed, _, y_late, start, _, _ = await _scroll(local, "step70")
    assert y_late == start + 3000
    assert r.success is True and r.error_code is None
    assert r.data["scrolled_px"] == 3000 and r.reobserve_required is False, f"{r.data} {elapsed:.3f}s"


@requires_chromium
async def test_js1600_never_claims_unsettled_pixel(local):
    """타이머+cubic 1600ms: 상한(추가 1.5초) 안에 정착을 확인하지 못하면 success 유지 + reobserve_required.

    정착 확인 없이 재관찰도 요구하지 않는다면, 보고한 px 는 실제 최종 위치여야 한다."""
    r, elapsed, y_now, y_late, start, _, _ = await _scroll(local, "js1600")
    assert y_late == start + 3000
    assert r.success is True and r.error_code is None
    assert r.reobserve_required is True or r.data["scrolled_px"] == 3000, f"{r.data} {elapsed:.3f}s"
    # 1600ms 애니메이션은 150 + 1500ms 안에 100ms 안정 구간을 만들 수 없다 → 상한 종료.
    assert r.reobserve_required is True
    assert r.data["scrolled_px"] > 1000, "마지막 유효 판독 위치를 쓴다(150ms 시점 위치 아님)"
    assert set(r.data) - {"latency_ms"} == {"scrolled", "scrolled_px"}
    assert elapsed < 0.15 + 1.5 + 0.6


@requires_chromium
async def test_endless_motion_stops_at_cap_and_asks_reobserve(local):
    """계속 움직이는 페이지는 상한에서 끊는다 — success 유지, reobserve_required=true, 새 data 키 없음."""
    r, elapsed, _, _, _, (l0, l1), _ = await _scroll(local, "endless")
    assert r.success is True and r.error_code is None
    assert r.reobserve_required is True
    assert set(r.data) <= {"scrolled", "scrolled_px", "no_effect", "hint", "latency_ms"}
    assert 1.5 <= elapsed < 0.15 + 1.5 + 0.6, elapsed
    assert l0 == l1, "리스너가 남지 않는다"


@requires_chromium
async def test_deadline_is_shared_by_hanging_reads(local):
    """상한 근처 판독이 매달려도(주 스레드 2.5초 점유) 남은 예산에서 끊는다 — deadline 마다 새 1.5초 아님."""
    r, elapsed, _, _, _, (l0, l1), _ = await _scroll(local, "endless_block")
    assert r.success is True and r.error_code is None
    assert r.reobserve_required is True
    assert elapsed < 0.15 + 1.5 + 0.5, f"판독이 상한을 넘겨 매달림: {elapsed:.3f}s"
    assert l0 == l1


@requires_chromium
async def test_url_roundtrip_during_settle_keeps_ws100_flag(local):
    """280ms 뒤 URL 왕복 — 정착 구간이 WS-100 latch 안이라 flag 가 켜진다(base 는 150ms 에 반환해 놓침).

    움직임은 350ms 에 멈춰 정착은 확인된다 — reobserve_required 는 latch 에서만 온다."""
    r, _, _, _, _, (l0, l1), d = await _scroll(local, "roundtrip")
    assert r.success is True and r.error_code is None
    assert d._scroll_doc_changed is True, "latch 가 정착 구간의 주소 왕복을 봐야 한다"
    assert r.reobserve_required is True
    assert r.data["scrolled_px"] > 0
    assert l0 == l1


@requires_chromium
async def test_new_document_during_settle_asks_reobserve_without_fake_no_effect(local):
    """280ms 뒤 새 문서 — success 유지 + reobserve_required. 새 문서의 위치(0)를 이 스크롤 결과로 쓰지 않는다
    (마지막 유효 위치 — no_effect 를 만들지 않는다). base: 150ms 에 반환, 재관찰 없음."""
    r, _, _, _, _, (l0, l1), _ = await _scroll(local, "newdoc")
    assert r.success is True and r.error_code is None
    assert r.reobserve_required is True
    assert r.data.get("scrolled_px", 0) > 0 and "no_effect" not in r.data, r.data
    assert l0 == l1


# -- 대조: 일반 스크롤·CSS smooth 는 v1.28.0 과 봉투 바이트 동일 -----------------------------------------


async def _base_scroll_once(page: Any, delta: int) -> Tuple[bool, Optional[int]]:
    """v1.28.0 (996cf1e) `ActionDispatcher._scroll_once` 사본 — 바이트 대조 기준."""
    from actions.dispatcher import _SCROLL_STATE_JS

    def _state(v: Any) -> Tuple[Any, Optional[int]]:
        if isinstance(v, (list, tuple)) and len(v) == 2:
            try:
                return v[0], int(v[1])
            except (TypeError, ValueError):
                return v[0], None
        return v, None

    before_height, before_y = _state(await page.evaluate(_SCROLL_STATE_JS))
    await page.evaluate(f"window.scrollBy(0, {delta})")
    await page.wait_for_timeout(150)
    after_height, after_y = _state(await page.evaluate(_SCROLL_STATE_JS))
    moved = None if before_y is None or after_y is None else after_y - before_y
    return after_height != before_height, moved


class _Clock:
    """dispatcher 지연 생산자(time.perf_counter)만 고정 — 봉투의 지연 값이 같아지도록(다른 필드는 손대지 않음)."""

    def __getattr__(self, key: str) -> Any:
        return getattr(time, key)

    def perf_counter(self) -> float:
        return 1000.0


@requires_chromium
@pytest.mark.parametrize("mode,args", [
    ("auto", {"direction": "down", "distance": 500}),
    ("auto", {"direction": "up", "distance": 500}),  # no_effect·hint 경로
    ("css", {"direction": "down", "distance": 3000}),
])
async def test_ordinary_and_css_smooth_envelope_bytes_identical(local, monkeypatch, mode, args):
    from actions import dispatcher as dmod
    from actions.dispatcher import ActionDispatcher
    from interface.mcp_server import BrowserMCPServer, envelope_json

    current = ActionDispatcher.__dict__["_scroll_once"]
    wires = {"base": [], "candidate": []}
    async with BrowserMCPServer(headless_retry=False) as s:
        for side in ("base", "candidate", "base", "candidate"):
            nav = await s.call_tool("browser_navigate", {"url": f"{local}/scroll?mode={mode}"})
            assert nav.success, nav.error_message
            s._dispatcher.ctx.engine._epoch = 1000
            monkeypatch.setattr(ActionDispatcher, "_scroll_once",
                                staticmethod(_base_scroll_once) if side == "base" else current)
            monkeypatch.setattr(dmod, "time", _Clock())
            try:
                r = await s.call_tool("browser_scroll", dict(args))
            finally:
                monkeypatch.setattr(dmod, "time", time)
            wires[side].append(envelope_json(r))
    assert wires["base"][0] == wires["base"][1], "fixture: 기준 봉투가 실행마다 같아야 비교가 성립"
    assert wires["candidate"] == wires["base"]
    body = json.loads(wires["base"][0])
    assert body["success"] is True


@requires_chromium
async def test_batch_scroll_uses_same_settle(local, monkeypatch):
    """batch 의 scroll 도 같은 단건 경로 — JS700 에서 정착 위치(단건 결과를 그 경로에서 붙잡아 본다)."""
    from actions.dispatcher import ActionDispatcher
    from interface.mcp_server import BrowserMCPServer

    seen = []
    real = ActionDispatcher._scroll_and_judge

    async def spy(self, action, params, page):
        r = await real(self, action, params, page)
        seen.append(r)
        return r

    monkeypatch.setattr(ActionDispatcher, "_scroll_and_judge", spy)
    async with BrowserMCPServer(headless_retry=False) as s:
        nav = await s.call_tool("browser_navigate", {"url": f"{local}/scroll?mode=js700"})
        assert nav.success, nav.error_message
        r = await s.call_server_tool("browser_batch", {"steps": [
            {"action": "scroll", "args": {"direction": "down", "distance": 3000}}]})
        page = s._page
        await asyncio.sleep(1.0)
        y = await page.evaluate("Math.round(scrollY)")
    assert y == 3000
    assert r["success"] is True, json.dumps(r, ensure_ascii=False)[:600]
    assert len(seen) == 1
    assert seen[0].data["scrolled_px"] == 3000, seen[0].data
    assert seen[0].reobserve_required is False
