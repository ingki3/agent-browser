"""WS-110 A (#311): 문서 응답은 왔는데 DCL 이 시간 안에 오지 않은 navigate 의 안내.

이 이동의 최종 HTML 응답이 커밋된 문서와 같은 요청일 때만 안내 문구를 바꾼다(실패는 그대로 실패). 무응답·이전 페이지의 200·
다른 문서·차단·2단계 시간 초과는 기준 안내 그대로다.
"""

from __future__ import annotations

import asyncio
import socket

import pytest

from actions.nav_failure import DOCUMENT_CHANGED_HINT, NAV_FAILURE_HINTS
from contracts import ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer, tool_name

from test_mcp_challenge import requires_chromium
from test_ws43_pdf import pdf_bytes
from ws110_site import Reply, redirect, serve

pytestmark = requires_chromium
OLD = NAV_FAILURE_HINTS["timeout"]
NEW = ("문서 응답 수신, 내용 준비 미확인 — browser_extract/browser_observe_page로 확인하거나 "
       "wait_until=\"commit\"으로 다시 여세요.")
HANG = "<script src='/never'></script>"
PAGES = {
    "/never": Reply(hold=4),  # 모든 시험의 timeout_ms 보다 길다
    "/ok": Reply("OK"), "/dcl": Reply("BODY" + HANG), "/head": Reply("BODY", head_only=True, tail=4),
    "/r-dcl": redirect("/dcl"), "/r-r-dcl": redirect("/r-dcl"), "/r-never": redirect("/never"),
    "/denied": Reply("no" + HANG, 403), "/missing": Reply("없음" + HANG, 404), "/broken": Reply("오류" + HANG, 500),
    "/slowed": Reply("no" + HANG, 429),
    "/captcha": Reply("보안 확인을 완료해 주세요" + HANG), "/block": Reply("접속이 일시적으로 제한" + HANG),
    "/hop": Reply("A<script>location.replace('/dcl')</script>" + HANG),
    "/same": Reply("A<script>if(!sessionStorage.n){sessionStorage.n=1;location.reload()}</script>" + HANG),
    "/meta": Reply("<meta http-equiv=refresh content='0;url=/dcl'>A"),
    "/leaving": Reply("A<script>location.href='/never?x'</script>" + HANG),
    "/iframe": Reply("바깥<iframe src='/dcl'></iframe>", hold=4),
    "/with-iframe": Reply("<iframe src='/denied'></iframe>" + HANG),
    "/img": Reply("BODY<img src='/never'>"),
    "/hang.pdf": Reply(pdf_bytes(["글"]), kind="application/pdf", head_only=True, tail=4),
    "/file": Reply("x", headers={"Content-Disposition": "attachment; filename=a.html"}, head_only=True, tail=4),
    "/plain": Reply("x", kind="text/plain", headers={"X-Content-Type-Options": "nosniff"}, head_only=True, tail=4),
}


@pytest.fixture
def site():
    with serve(PAGES) as s:
        yield s


async def _nav(server, url, wait="domcontentloaded", ms=700, **args):
    return await server.call_tool(tool_name(ActionType.NAVIGATE),
                                  {"url": url, "wait_until": wait, "timeout_ms": ms, **args})


@pytest.mark.parametrize("path", ["/dcl", "/r-dcl", "/r-r-dcl", "/head", "/with-iframe"])
@pytest.mark.parametrize("wait", ["domcontentloaded", "load", "networkidle"])
async def test_received_document_changes_only_the_hint(site, path, wait):
    async with BrowserMCPServer(recipes=False) as server:
        await _nav(server, site("/ok"), ms=5000)
        r = await _nav(server, site(path), wait)
    assert (r.success, r.error_code, r.retry_safe) == (False, ErrorCode.NAVIGATE_TIMEOUT, True)
    assert r.data["nav_failure"] == {"kind": "timeout"} and r.data["last_http_status"] == 200
    assert r.data["hint"] == NEW


async def test_advice_works_as_written(site):
    async with BrowserMCPServer(recipes=False) as server:
        assert (await _nav(server, site("/dcl"))).data["hint"] == NEW
        got = await server.call_tool(tool_name(ActionType.EXTRACT), {"selector": "body"})
        assert got.data["items"]["text"] == "BODY"
        again = await _nav(server, site("/dcl"), "commit")
        assert again.success and "hint" not in again.data


@pytest.mark.parametrize("path", ["/never", "/r-never", "/iframe", "/plain"])
async def test_no_usable_answer_keeps_the_old_hint_despite_an_old_200(site, path):
    async with BrowserMCPServer(recipes=False) as server:
        await _nav(server, site("/ok"), ms=5000)
        r = await _nav(server, site(path))
    assert r.error_code is ErrorCode.NAVIGATE_TIMEOUT and r.data["hint"] == OLD
    if path in ("/never", "/iframe"):
        assert r.data["last_http_status"] == 200  # 이전 페이지의 상태 — 근거로 쓰지 않는다


async def test_connection_failures_are_not_received_documents(site):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed = sock.getsockname()[1]
    async with BrowserMCPServer(recipes=False) as server:
        await _nav(server, site("/ok"), ms=5000)
        for url, kind in ((f"http://127.0.0.1:{closed}/x", "connect"), ("http://ws110.invalid/x", "dns")):
            r = await _nav(server, url, ms=5000)
            assert r.data["nav_failure"]["kind"] == kind and r.data["hint"] == NAV_FAILURE_HINTS[kind]


@pytest.mark.parametrize("path", ["/denied", "/missing", "/broken", "/slowed", "/captcha", "/block"])
async def test_refusals_and_challenges_come_first(site, path):
    async with BrowserMCPServer(recipes=False, headless_retry=False) as server:
        r = await _nav(server, site(path))
    assert r.error_code is ErrorCode.NAVIGATE_TIMEOUT
    assert r.data["hint"].startswith(OLD) and "문서 응답 수신" not in r.data["hint"]
    if path in ("/captcha", "/block"):
        assert r.data["handoff"] and r.data["challenge"]["vendor"] == "generic"


@pytest.mark.parametrize("path", ["/hop", "/same", "/leaving"])
async def test_a_second_navigation_is_not_claimed(site, path):
    async with BrowserMCPServer(recipes=False) as server:
        r = await _nav(server, site(path), ms=900)
    assert r.error_code is ErrorCode.NAVIGATE_TIMEOUT and "문서 응답 수신" not in r.data["hint"]


async def test_commit_and_second_stage_are_untouched(site):
    async with BrowserMCPServer(recipes=False) as server:
        # 0초 meta refresh 는 첫 문서의 DCL 뒤에 떠난다 — 둘째 문서에서 멈추면 2단계 이야기다
        r = await _nav(server, site("/meta"), "load", ms=1000)
        assert "문서 응답 수신" not in str(r.data.get("hint"))
        r = await _nav(server, site("/never"), "commit")
        assert r.data["hint"] == OLD
        r = await _nav(server, site("/img"), "load")
        assert r.success and r.data["load_state"]["timed_out"] is True
        # 2단계 실패(readyState 를 못 읽음)는 응답을 받았어도 기존 안내
        async def unread(_page):
            raise RuntimeError("x")

        server._dispatcher._main_ready_state = unread  # noqa: SLF001
        r = await _nav(server, site("/img"), "load")
        assert not r.success and r.data["hint"] == OLD != DOCUMENT_CHANGED_HINT


@pytest.mark.parametrize("path", ["/hang.pdf", "/file"])
async def test_downloads_are_not_documents(site, path):
    async with BrowserMCPServer(recipes=False) as server:
        r = await _nav(server, site(path))
    assert "문서 응답 수신" not in str(r.data.get("hint"))


async def test_unfinished_challenge_check_suppresses_the_hint(site):
    async with BrowserMCPServer(recipes=False) as server:
        real = server._attach_challenge  # noqa: SLF001

        async def unchecked(result):
            await real(result)
            server._call_state()["challenge_unchecked"] = True  # noqa: SLF001

        server._attach_challenge = unchecked  # noqa: SLF001
        assert (await _nav(server, site("/dcl"))).data["hint"] == OLD


@pytest.mark.parametrize("to", ["/ok", "/dcl"])
async def test_document_replaced_during_the_server_tail(site, to):
    """시간 초과 뒤 서버 꼬리에서 다른 문서(같은 주소 포함)로 바뀌면 옛 문서의 안내를 붙이지 않는다."""
    async with BrowserMCPServer(recipes=False) as server:
        real = server._attach_robots  # noqa: SLF001

        async def swapped(result):
            await real(result)
            await server._page.goto(site(to), wait_until="commit")  # noqa: SLF001

        server._attach_robots = swapped  # noqa: SLF001
        assert (await _nav(server, site("/dcl"))).data["hint"] == OLD


async def test_simultaneous_workspaces_do_not_mix(site):
    async with BrowserMCPServer(recipes=False) as server:
        for name in ("one", "two"):
            await _nav(server, site("/ok"), ms=5000, workspace=name)
        for _ in range(3):
            got, lost = await asyncio.gather(_nav(server, site("/dcl"), workspace="one"),
                                             _nav(server, site("/never"), workspace="two"))
            assert (got.data["hint"], lost.data["hint"]) == (NEW, OLD)


async def test_listeners_are_released(site, monkeypatch):
    from actions import nav_receipt

    made, real = [], nav_receipt.NavReceipt.__init__

    def tracked(self, page):
        made.append(self)
        real(self, page)
        assert len(self._undo) == 3  # noqa: SLF001 - 전제: 실제로 걸렸다

    monkeypatch.setattr(nav_receipt.NavReceipt, "__init__", tracked)

    def listeners(page):
        impl, frame = page._impl_obj, page.main_frame._impl_obj._event_emitter  # noqa: SLF001
        return [len(impl.listeners(e)) for e in ("request", "response")] + [len(frame.listeners("navigated"))]

    async with BrowserMCPServer(recipes=False) as server:
        await _nav(server, site("/ok"), ms=5000)
        await _nav(server, site("/dcl"))
        page = server._page  # noqa: SLF001
        before = listeners(page)
        for _ in range(3):
            await _nav(server, site("/ok"), ms=5000)
            assert (await _nav(server, site("/dcl"), ms=400)).data["hint"] == NEW
        assert listeners(page) == before
        for _ in range(3):
            call = asyncio.ensure_future(_nav(server, site("/never"), ms=5000))
            await asyncio.sleep(0.2)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        await asyncio.sleep(0.1)
        assert len(made) == 11 and all(r._undo == [] for r in made)  # noqa: SLF001
        assert listeners(page)[2] == before[2]
