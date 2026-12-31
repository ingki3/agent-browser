"""WS-110 B (#290): 마감까지 간 2단계 대기의 끝에서 readyState 판독을 겹쳐 시작한다.

대기 시간·마감(timeout_ms + 50ms)은 그대로다. 겹친 판독은 렌더러를 깨우기만 하고 값은 버린다. 부분 성공의 근거는 시간 초과
**뒤에** 새로 시작해 마감 안에 끝난 판독과 확인 판독이며, 그 뒤 문서가 바뀌었거나 떠나는 중이면 실패다. 로컬 서버만 쓴다.
"""

from __future__ import annotations

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from actions import ActionDispatcher, DispatchContext
from actions import dispatcher as dmod
from actions import nav_late_read
from actions.nav_failure import DOCUMENT_CHANGED_HINT, NAV_FAILURE_HINTS
from contracts import ActionType, ErrorCode
from perception import PerceptionEngine

from test_ws69_navigate_load_state import _chromium_available

pytestmark = pytest.mark.skipif(not _chromium_available(), reason="Chromium 없음")

POLL = "BODY<script>setInterval(()=>fetch('/ok').catch(()=>0),100)</script>"
PAGES = {
    "/ok": "OK", "/img": "BODY<img src='/never'>", "/img2": "SECOND<img src='/never'>", "/gated": "BODY<img src='/gate'>",
    "/poll": POLL, "/js": "A<script>onload=()=>setTimeout(()=>location.replace('/poll'),50)</script>",
    "/lateblank": "A<img src='/never'><script>setTimeout(()=>location.replace('about:blank'),960)</script>",
    "/stay": "A<img src='/never'><script>setTimeout(()=>{location.href='/204'},300)</script>",
    "/loop": "A<script>onload=()=>setTimeout(()=>location.replace('/loop'),50)</script>",
}
MS = 1000


@pytest.fixture
def site():
    stop, gate = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            path = self.path.split("?")[0]
            if path == "/never":
                stop.wait(20)
            if path == "/gate":
                gate.wait(20)
            body = ("<!doctype html><meta charset=utf-8>" + PAGES.get(path, "")).encode()
            try:
                self.send_response(204 if path == "/204" else 200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads, srv.block_on_close = True, False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    Handler.gate = gate
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", gate
    finally:
        stop.set()
        gate.set()
        srv.shutdown()
        srv.server_close()


@pytest.fixture
async def page():
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            yield await browser.new_page()
        finally:
            await browser.close()


def _dispatcher(page):
    return ActionDispatcher(DispatchContext(page=page, engine=PerceptionEngine()))


async def _nav(d, url, wait="load", ms=MS):
    started = time.monotonic()
    r = await asyncio.wait_for(
        d.dispatch(ActionType.NAVIGATE, {"url": url, "wait_until": wait, "timeout_ms": ms}), 20)
    return r, time.monotonic() - started


@pytest.fixture
def roomy(monkeypatch):
    """판정만 보는 시험: 느린 기계에서 50ms 유예가 주입을 먼저 끊지 않게 한다(마감 시험은 제품 값 그대로)."""
    monkeypatch.setattr(dmod, "_NAV_READ_GRACE_S", 3.0)


class _Reads:
    """readyState 판독을 시간 초과 앞(early)·뒤(after)로 나눠 세고 그 사이에 끼어든다."""

    def __init__(self, d, page, *, early=None, after=None):
        self.early, self.after = 0, 0
        self.timed_out = asyncio.Event()
        real, wait = d._main_ready_state, page.wait_for_load_state  # noqa: SLF001

        async def waited(*args, **kwargs):
            try:
                return await wait(*args, **kwargs)
            except Exception:
                self.timed_out.set()
                raise

        async def read(p):
            if self.timed_out.is_set():
                self.after += 1
                n = self.after
                got = await real(p)
                return got if after is None else await after(n, got)
            self.early += 1
            got = await real(p)
            return got if early is None else await early(got)

        page.wait_for_load_state, d._main_ready_state = waited, read  # noqa: SLF001


def _failed(r, *hints):
    assert (r.success, r.error_code) == (False, ErrorCode.NAVIGATE_TIMEOUT), r.data
    assert "load_state" not in r.data and r.data["hint"] in hints, r.data


@pytest.mark.parametrize("path,wait,documents", [("/img", "load", 1), ("/poll", "networkidle", 1),
                                                 ("/js", "networkidle", 2), ("/stay", "load", 1)])
async def test_two_reads_after_the_timeout_open_the_document(site, page, roomy, path, wait, documents):
    d = _dispatcher(page)
    reads = _Reads(d, page)
    r, _ = await _nav(d, site[0] + path, wait)
    assert r.success, (r.error_message, r.data)
    want = {"requested": wait, "reached": "domcontentloaded", "timed_out": True}
    assert r.data["load_state"] == (want if documents == 1 else {**want, "documents": documents})
    assert (reads.early, reads.after) == (1, 2)  # 앞 판독은 깨우기만 — 뒤의 판독과 확인이 근거다


@pytest.mark.parametrize("held", [False, True])
async def test_a_document_reopened_after_the_early_read_is_not_open(site, page, roomy, held):
    """앞 판독이 'interactive' 를 읽은 뒤 document.open — 커밋은 없다. 값이 언제 도착했든 쓰지 않는다."""
    d = _dispatcher(page)
    values = []

    async def reopen(got):
        values.append(got)
        await page.evaluate("() => { document.open(); document.write('<p>NEW') }")
        if held:  # 시간 초과 순간에 아직 진행 중이던 판독
            await reads.timed_out.wait()
        return got

    reads = _Reads(d, page, early=reopen)
    r, _ = await _nav(d, site[0] + "/img")
    assert values == ["interactive"] and reads.after == 1
    _failed(r, NAV_FAILURE_HINTS["timeout"])


async def test_an_early_read_is_no_substitute_for_a_fresh_one(site, page):
    """시간 초과 때 진행 중이던 판독이 마감 안에 값을 줘도, 새 판독이 못 끝나면 실패다."""
    d = _dispatcher(page)
    got_early = []

    async def early(got):
        await reads.timed_out.wait()
        got_early.append(got)
        return got

    async def never(n, got):
        await asyncio.Event().wait()

    reads = _Reads(d, page, early=early, after=never)
    r, took = await _nav(d, site[0] + "/img")
    assert got_early == ["interactive"]
    _failed(r, NAV_FAILURE_HINTS["timeout"])
    assert took < MS / 1000 + 0.15, took


@pytest.mark.parametrize("confirm", ["late", "error", "loading"])
async def test_without_a_confirming_read_the_first_value_is_not_used(site, page, monkeypatch, confirm):
    if confirm != "late":
        monkeypatch.setattr(dmod, "_NAV_READ_GRACE_S", 3.0)
    d = _dispatcher(page)
    firsts = []

    async def after(n, got):
        if n == 1:
            firsts.append(got)
            return got
        if confirm == "late":
            await asyncio.Event().wait()
        if confirm == "error":
            raise RuntimeError("x")
        return "loading"

    reads = _Reads(d, page, after=after)
    r, took = await _nav(d, site[0] + "/img")
    assert firsts == ["interactive"] and reads.after == 2
    _failed(r, NAV_FAILURE_HINTS["timeout"])
    assert took < MS / 1000 + 0.15, took


@pytest.mark.parametrize("nth", [1, 2])
@pytest.mark.parametrize("to", ["/img2", "about:blank", "http://127.0.0.1:1/"])
async def test_a_document_replaced_during_the_reads_is_not_promoted(site, page, roomy, to, nth):
    d = _dispatcher(page)
    before = []

    async def after(n, got):
        if n == nth:
            before.append(page.url)
            await page.evaluate("u => { location.href = u }", to if ":" in to else site[0] + to)
            end = time.monotonic() + 2
            while page.url == before[0] and time.monotonic() < end:
                await asyncio.sleep(0.002)
        return got

    _Reads(d, page, after=after)
    r, _ = await _nav(d, site[0] + "/img")
    assert before and page.url != before[0]  # 전제: 판독 도중 다른 문서로 바뀌었다
    assert r.success is False and "load_state" not in r.data


@pytest.mark.parametrize("nth", [1, 2])
async def test_a_document_that_is_leaving_is_not_promoted(site, page, roomy, nth):
    d = _dispatcher(page)

    async def after(n, got):
        if n == nth:
            async with page.expect_request("**/never"):
                await page.evaluate("() => { location.href = '/never' }")
        return "interactive"

    reads = _Reads(d, page, after=after)
    r, _ = await _nav(d, site[0] + "/poll", "networkidle")
    _failed(r, NAV_FAILURE_HINTS["timeout"])
    assert reads.after >= nth  # 전제: 옛 문서의 값은 마감 안에 돌아왔다


async def test_without_the_early_read_the_judgement_is_the_old_one(site, page, roomy, monkeypatch):
    """깨우지 않았으면 판독 1회 — 떠나는 중이어도 예전처럼 부분 성공이다."""
    monkeypatch.setattr(nav_late_read.LateRead, "arm", lambda self, delay_s: None)
    d = _dispatcher(page)

    async def after(n, got):
        async with page.expect_request("**/never"):
            await page.evaluate("() => { location.href = '/never' }")
        return got

    reads = _Reads(d, page, after=after)
    r, _ = await _nav(d, site[0] + "/poll", "networkidle")
    assert r.success and r.data["load_state"]["timed_out"] and (reads.early, reads.after) == (0, 1)


async def test_redirect_loop_is_not_promoted(site, page, roomy):
    d = _dispatcher(page)
    _Reads(d, page)
    r, _ = await _nav(d, site[0] + "/loop", "networkidle")
    _failed(r, DOCUMENT_CHANGED_HINT.format(requested="networkidle"))


async def test_a_blank_page_already_on_its_way_is_not_opened(site, page):
    """겹친 판독이 렌더러를 깨워, 마감 직전에 떠난 빈 문서 이동의 커밋보다 새 판독 값이 먼저 온다 — 확인 판독이 막는다."""
    d = _dispatcher(page)
    for _ in range(4):
        r, _took = await _nav(d, site[0] + "/lateblank")
        assert r.success is False and "load_state" not in r.data, r.data
        await page.wait_for_url("about:blank")  # 전제: 실제로 그 문서로 갔다


async def test_a_load_that_arrives_in_the_last_moment_is_a_full_success(site, page):
    """선차감이면 잃었을 구간: 겹친 판독이 시작된 뒤 load 가 온다."""
    d = _dispatcher(page)
    reads = []

    async def read(_page):
        reads.append(1)
        site[1].set()
        await asyncio.Event().wait()

    d._main_ready_state = read  # noqa: SLF001
    r, took = await _nav(d, site[0] + "/gated", ms=1500)
    assert r.success and "load_state" not in r.data and "hint" not in r.data
    assert reads == [1] and took < 1.55


async def test_waits_that_leave_time_do_not_overlap_a_read(site, page, monkeypatch):
    armed, real = [], nav_late_read.LateRead.arm
    monkeypatch.setattr(nav_late_read.LateRead, "arm", lambda self, s: (armed.append(s), real(self, s)))
    d = _dispatcher(page)
    r, _ = await _nav(d, site[0] + "/ok", ms=0)  # 무제한
    assert r.success and armed == []
    r, _ = await _nav(d, site[0] + "/ok", "domcontentloaded")
    assert r.success and armed == []
    monkeypatch.setattr(dmod, "_NAV_IDLE_CAP_MS", 200.0)
    r, _ = await _nav(d, site[0] + "/poll", "networkidle", dmod._NAV_IDLE_CAP_DEFAULT_TIMEOUT_MS)  # noqa: SLF001
    assert r.success and r.data["load_state"]["timed_out"] is True
    assert len(armed) == 1 and armed[0] > 10  # load 대기에만 걸리고, 상한에서 끝난 networkidle 에는 없다


@pytest.mark.parametrize("remaining_ms,start_s", [(100, 0.09), (400, 0.36), (750, 0.675), (1000, 0.925), (9000, 8.925)])
def test_lead_is_75ms_or_a_tenth_of_the_wait(remaining_ms, start_s):
    armed = []

    class Late:
        arm = staticmethod(armed.append)

    ActionDispatcher._arm_late_read(Late, remaining_ms)  # noqa: SLF001
    assert armed == [pytest.approx(start_s)]


async def test_everything_is_released_on_success_failure_and_cancel(site, page, monkeypatch):
    made, real = [], nav_late_read.LateRead.__init__

    def tracked(self, *args):
        real(self, *args)
        assert len(self._undo) == 3  # noqa: SLF001 - 전제: 실제로 걸렸다
        made.append(self)

    monkeypatch.setattr(nav_late_read.LateRead, "__init__", tracked)
    d = _dispatcher(page)
    await _nav(d, site[0] + "/ok")

    def state():
        impl, frame = page._impl_obj, page.main_frame._impl_obj._event_emitter  # noqa: SLF001
        return ([len(impl.listeners(e)) for e in ("request", "requestfailed")] + [len(frame.listeners("navigated"))],
                {t for t in asyncio.all_tasks() if t is not asyncio.current_task()})

    before = state()
    for _ in range(3):
        assert (await _nav(d, site[0] + "/ok"))[0].success
        assert (await _nav(d, site[0] + "/img", ms=200))[0].data["load_state"]
        assert not (await _nav(d, "http://127.0.0.1:1/", ms=500))[0].success
        while not page.url.startswith("chrome-error://"):  # 늦은 오류 문서가 다음 이동을 끊지 않게
            await asyncio.sleep(0.01)
        for reading in (False, True):  # 예약 중·판독 중 취소
            started = asyncio.Event()

            async def stuck(_page):
                started.set()
                await asyncio.Event().wait()

            with monkeypatch.context() as m:
                m.setattr(d, "_main_ready_state", stuck)
                call = asyncio.ensure_future(_nav(d, site[0] + "/img", ms=1000))
                await (asyncio.wait_for(started.wait(), 3) if reading else asyncio.sleep(0.2))
                call.cancel()
                got = await asyncio.gather(call, return_exceptions=True)
                assert isinstance(got[0], asyncio.CancelledError), (reading, got)
    await asyncio.sleep(0.1)
    listeners, tasks = state()
    assert listeners == before[0]
    assert tasks <= before[1], tasks - before[1]
    assert len(made) == 16 and all(r._undo == [] and r._task is None for r in made)  # noqa: SLF001


async def test_normal_navigate_through_the_server_sends_nothing_new(site, monkeypatch):
    """서버를 거친 정상 navigate 가 드라이버로 보내는 메시지 목록이 겹친 판독이 있으나 없으나 같다."""
    from playwright._impl._connection import Connection

    from interface.mcp_server import BrowserMCPServer

    sent, real = [], Connection._send_message_to_server  # noqa: SLF001

    def counted(self, obj, method, params, *args, **kwargs):
        sent.append(method)
        return real(self, obj, method, params, *args, **kwargs)

    class Absent(nav_late_read.LateRead):
        def __init__(self, *args):
            super().__init__(None, *args[1:])

    monkeypatch.setattr(Connection, "_send_message_to_server", counted)
    async with BrowserMCPServer(recipes=False) as server:
        async def run():
            sent.clear()
            r = await server.call_tool("browser_navigate", {"url": site[0] + "/ok", "wait_until": "load",
                                                            "timeout_ms": 5000})
            assert r.success and "hint" not in r.data
            return sorted(sent)

        await run()
        on = await run()
        monkeypatch.setattr(nav_late_read, "LateRead", Absent)
        assert on == await run() and "goto" in on
