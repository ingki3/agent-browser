"""WS-110 C (#260): navigate 뒤 차단 확인은 그 navigate 의 마감(timeout_ms + 50ms) 안에서만 기다린다.

다 읽지 못했으면 '차단 없음'으로 치지 않는다 — 성공은 유지하되 재관찰을 요구하고 정상 기록에서 뺀다. 실패는 원래 응답 그대로.
먼저 끝난 양성은 버리지 않는다. 다른 행동(관찰·클릭 등)의 확인은 예전 그대로다.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from actions.nav_failure import NAV_FAILURE_HINTS
from browser import challenge as challenge_mod
from contracts import ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer, tool_name

from test_mcp_challenge import requires_chromium
from ws110_site import Reply, serve

pytestmark = requires_chromium
UNCHECKED = "차단 확인 미완료 — 재관찰 전 진행 금지"
OLD = NAV_FAILURE_HINTS["timeout"]
HANG = "<script src='/never'></script>"
POLL = "<script>setInterval(()=>fetch('/ok'),100)</script>"
CAPTCHA = "보안 확인을 완료해 주세요"
PAGES = {
    "/never": Reply(hold=8), "/ok": Reply("OK 본문"), "/poll": Reply("BODY" + POLL),
    "/first": Reply("FIRST" + POLL + "<script>onload=()=>setTimeout(()=>location.href='/never',50)</script>"),
    "/captcha": Reply(CAPTCHA), "/captcha-hang": Reply(CAPTCHA + HANG), "/dcl": Reply("BODY" + HANG),
    "/spoof": Reply(CAPTCHA + "<script>Object.defineProperty(HTMLElement.prototype,'innerText',"
                              "{get(){return 'OK'}})</script>"),
    "/denied": Reply("no", 403), "/missing": Reply("없는 문서", 404),
}


@pytest.fixture
def site():
    with serve(PAGES) as s:
        yield s


@pytest.fixture
async def server():
    async with BrowserMCPServer(recipes=False, headless_retry=False) as s:
        yield s


async def _nav(server, url, wait="domcontentloaded", ms=700, **args):
    started = time.monotonic()
    r = await server.call_tool(tool_name(ActionType.NAVIGATE),
                               {"url": url, "wait_until": wait, "timeout_ms": ms, **args})
    r.data.pop("latency_ms", None)
    return r, time.monotonic() - started


def _slow(monkeypatch, server, *worlds, by=5.0):
    """페이지·격리·오류 문서 확인 판독을 늦춘다. 돌려주는 목록에는 끝까지 가지 못하고 회수된 판독이 쌓인다."""
    cancelled = []

    def late(name, real):
        async def call(*args, **kwargs):
            try:
                await asyncio.sleep(by)
            except asyncio.CancelledError:
                cancelled.append(name)
                raise
            return await real(*args, **kwargs)
        return call

    disp = server._dispatcher  # noqa: SLF001
    if "page" in worlds:
        monkeypatch.setattr(challenge_mod, "detect_challenge", late("page", challenge_mod.detect_challenge))
    if "isolated" in worlds:
        monkeypatch.setattr(disp, "isolated_top_evaluate", late("isolated", disp.isolated_top_evaluate))
    if "unreachable" in worlds:
        monkeypatch.setattr(disp, "top_document_unreachable", late("unreachable", disp.top_document_unreachable))
    return cancelled


async def test_pending_navigation_does_not_outlive_the_timeout(server, site):
    r, took = await _nav(server, site("/first"), "networkidle", 1500)
    assert took < 2.5, took  # 1.5초 + 이탈 확인 0.3초 — 예전에는 /never 가 놓일 때까지
    assert (r.success, r.error_code, r.reobserve_required) == (False, ErrorCode.NAVIGATE_TIMEOUT, False)
    assert r.data == {"nav_failure": {"kind": "timeout"}, "hint": OLD, "challenge": None, "last_http_status": 200}


@pytest.mark.parametrize("worlds", [("page",), ("isolated",), ("page", "isolated")])
async def test_unfinished_check_keeps_success_but_demands_a_new_look(server, site, monkeypatch, worlds):
    cancelled = _slow(monkeypatch, server, *worlds)
    r, took = await _nav(server, site("/ok"))
    assert took < 2 and sorted(cancelled) == sorted(worlds)
    assert (r.success, r.reobserve_required) == (True, True)
    assert r.data["challenge"] is None and r.data["hint"] == UNCHECKED


async def test_page_made_disguise_is_not_reported_as_normal(server, site, monkeypatch):
    seen, _ = await _nav(server, site("/spoof"))
    assert seen.data["challenge"]["kind"] == "captcha"  # 대조: 격리 판독이 끝나면 잡힌다
    _slow(monkeypatch, server, "isolated")
    r, _ = await _nav(server, site("/spoof"))
    assert (r.success, r.reobserve_required, r.data["hint"]) == (True, True, UNCHECKED)


@pytest.mark.parametrize("worlds", [("page",), ("isolated",), ("page", "unreachable")])
@pytest.mark.parametrize("path,ok", [("/captcha", True), ("/captcha-hang", False)])
async def test_finished_positive_survives_the_other_reader(server, site, monkeypatch, worlds, path, ok):
    want, _ = await _nav(server, site(path))
    _slow(monkeypatch, server, *worlds)
    r, took = await _nav(server, site(path))
    assert took < 2 and r.success is ok
    assert r.data == want.data and r.data["challenge"]["kind"] == "captcha" and r.data["handoff"]
    assert r.reobserve_required is want.reobserve_required is False


async def test_isolated_only_positive_survives_a_slow_error_document_check(server, site, monkeypatch):
    want, _ = await _nav(server, site("/spoof"))
    _slow(monkeypatch, server, "unreachable")
    r, took = await _nav(server, site("/spoof"))
    assert took < 2 and r.data == want.data and r.data["challenge"]["kind"] == "captcha"


async def test_refused_and_missing_documents_are_not_called_harmless(server, site, monkeypatch):
    _slow(monkeypatch, server, "page", "isolated")
    denied, _ = await _nav(server, site("/denied"))
    assert denied.success and denied.reobserve_required and UNCHECKED in denied.data["hint"]
    missing, _ = await _nav(server, site("/missing"))
    assert missing.data["hint"] == UNCHECKED and "page_not_found" not in missing.data  # '차단 아님' 이라고 하지 않는다


async def test_failure_keeps_its_own_answer_and_suppresses_the_received_hint(server, site, monkeypatch):
    normal, _ = await _nav(server, site("/dcl"))
    assert normal.data["hint"].startswith("문서 응답 수신")
    _slow(monkeypatch, server, "isolated")
    for path in ("/dcl", "/captcha-hang"):
        r, took = await _nav(server, site(path))
        assert took < 2 and r.error_code is ErrorCode.NAVIGATE_TIMEOUT
        if path == "/dcl":
            assert (r.data["hint"], r.data["challenge"], r.reobserve_required) == (OLD, None, False)


async def test_partial_success_does_not_also_say_it_is_safe_to_read(server, site, monkeypatch):
    normal, _ = await _nav(server, site("/poll"), "networkidle")
    assert normal.success and "바로 읽어도" in normal.data["hint"] and normal.reobserve_required is False
    _slow(monkeypatch, server, "page", "isolated")
    r, _ = await _nav(server, site("/poll"), "networkidle")
    assert r.success and r.reobserve_required and r.data["hint"] == UNCHECKED
    assert r.data["load_state"] == normal.data["load_state"]


@pytest.mark.parametrize("ms", [0, 5000])
async def test_time_left_or_no_limit_waits_as_before(server, site, monkeypatch, ms):
    want, _ = await _nav(server, site("/spoof"))
    cancelled = _slow(monkeypatch, server, "page", "isolated", by=0.4)
    r, took = await _nav(server, site("/spoof"), ms=ms)
    assert took >= 0.4 and cancelled == [] and r.data == want.data and r.reobserve_required is False


async def test_other_actions_keep_waiting_for_the_check(server, site, monkeypatch):
    await _nav(server, site("/spoof"))
    cancelled = _slow(monkeypatch, server, "page", "isolated", by=1.0)
    for action, args in ((ActionType.OBSERVE_PAGE, {}), (ActionType.RELOAD, {}),
                         (ActionType.WAIT_FOR, {"condition": "stabilize", "timeout_ms": 500})):
        r = await server.call_tool(tool_name(action), args)
        assert r.data["challenge"]["kind"] == "captcha", action
    assert cancelled == []


async def test_cancelling_the_call_releases_both_readers(server, site, monkeypatch):
    await _nav(server, site("/ok"))
    cancelled = _slow(monkeypatch, server, "page", "isolated")
    call = asyncio.ensure_future(_nav(server, site("/ok"), ms=8000))
    await asyncio.sleep(0.6)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert sorted(cancelled) == ["isolated", "page"]


async def test_repeated_unfinished_checks_leave_no_tasks(server, site, monkeypatch):
    await _nav(server, site("/ok"))
    _slow(monkeypatch, server, "page", "isolated")

    def readers():
        return [t for t in asyncio.all_tasks() if "EgressProxy" not in repr(t)]  # 연결마다 도는 프록시 작업 제외

    before = len(readers())
    for _ in range(4):
        r, _ = await _nav(server, site("/ok"), ms=300)
        assert r.reobserve_required
    assert len(readers()) <= before


async def test_unfinished_check_is_not_recorded_as_a_good_visit(site, monkeypatch):
    """기억한 페이지 사용 횟수·레시피 궤적: 확인하지 못한 이동은 정상 방문으로 세지 않는다."""
    async with BrowserMCPServer(headless_retry=False) as server:
        async def tool(**args):
            return await server.call_server_tool("browser_recipe", args)

        async def uses():
            await server.call_tool(tool_name(ActionType.OBSERVE_PAGE), {})
            return (await tool(op="pages"))["data"]["pages"][0]["uses"]

        await _nav(server, site("/ok"), ms=5000)
        assert (await tool(op="remember_page", name="쪽"))["success"]
        await _nav(server, site("/ok"), ms=5000)
        assert await uses() == 1  # 대조
        resets, real = [], server._recipes.reset  # noqa: SLF001
        monkeypatch.setattr(server._recipes, "reset", lambda why: (resets.append(why), real(why)))  # noqa: SLF001
        with monkeypatch.context() as m:
            _slow(m, server, "isolated")
            r, _ = await _nav(server, site("/ok"))
        assert r.success and r.reobserve_required and "navigation_blocked" in resets
        refused = await tool(op="remember_page", name="쪽")
        assert refused["success"] is False
        assert await uses() == 1


async def test_unfinished_check_is_not_a_success_of_the_name_retry(monkeypatch):
    from test_ws44_headless_retry import local_site

    with local_site() as other:
        async with BrowserMCPServer(recipes=False) as server:
            origin = other.url
            real = challenge_mod.detect_challenge_strict
            calls = []

            async def second_slow(*args, **kwargs):
                calls.append(1)
                if len(calls) > 1:
                    await asyncio.sleep(5)
                return await real(*args, **kwargs)

            monkeypatch.setattr(challenge_mod, "detect_challenge_strict", second_slow)
            kept = []
            monkeypatch.setattr(server._headless_retry, "commit_success", lambda *a: kept.append(a))  # noqa: SLF001
            r, _ = await _nav(server, origin + "/read", ms=1500)
            assert kept == []
            assert r.data["identity"]["reason"] == "headless_ua_blocked" and "retry_failed" not in r.data["identity"]
            assert r.reobserve_required and UNCHECKED in r.data["hint"]
            assert server._headless_retry.state(origin) is None  # noqa: SLF001 - 성공도 실패도 아님


async def test_normal_navigate_makes_no_extra_round_trip(server, site, monkeypatch):
    """새 기록·마감을 끈 navigate 와 드라이버로 보내는 메시지 목록이 같다."""
    from playwright._impl._connection import Connection

    sent = []
    real = Connection._send_message_to_server  # noqa: SLF001

    def counted(self, obj, method, params, *args, **kwargs):
        sent.append(method if method != "send" else f"send:{params.get('method')}")
        return real(self, obj, method, params, *args, **kwargs)

    monkeypatch.setattr(Connection, "_send_message_to_server", counted)

    async def run():
        sent.clear()
        r, _ = await _nav(server, site("/ok"), "load", 5000)
        assert r.success and r.data["challenge"] is None and "hint" not in r.data
        return sorted(sent)

    await run()  # 세션 준비
    on = await run()
    disp = server._dispatcher  # noqa: SLF001
    with monkeypatch.context() as m:
        m.setattr(disp, "_nav_receipt", lambda page: None)
        m.setattr(server, "_navigate_deadline", lambda result: None)
        off = await run()
    assert on == off and "goto" in on and "send:Runtime.evaluate" in on
