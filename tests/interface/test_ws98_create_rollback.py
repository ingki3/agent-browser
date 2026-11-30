"""WS-98 #172 — tab_control create 실패는 새 탭을 닫고 이전 활성 탭·디스패처 문맥으로 되돌린다.

* 프록시 502(연결 실패·이름 해석 실패 주입)·오류 문서 create: 기존에는 success=true + egress 만 → E_NAVIGATE_TIMEOUT,
  retry_safe=false (실패 종류는 새 탭에서 먼저 판정한 뒤 되돌린다).
* core.new_tab 의 이동 예외(redirect loop·금지 포트·정책 거부): 기존 E_PAGE_CRASHED '탭 제어 실패' 그대로 + 되돌림.
* 되돌림은 finally — 새 탭 닫기가 실패해도 활성·ctx(page·root·tab) 는 이전으로.
* 같은 작업 공간의 동시 호출(list)은 되돌린 뒤의 상태(이전 활성)를 본다. 다른 작업 공간 탭은 그대로.
* 대조군: 정상·url 없는·명시 blank·404/500/사이트 자체 502 create 는 성공 그대로, 가린 주소는 만들기 전 거부 그대로.

실제 BrowserMCPServer(헤드리스 Chromium) + 127.0.0.1 fixture 만, 값은 합성 값.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict

import pytest

from contracts import ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer

from test_run_cli import requires_chromium  # noqa: F401
from ws98_helpers import call, serve, tab_state


@pytest.fixture(scope="module")
def site():
    yield from serve()


async def _create(s: Any, url: Any) -> Any:
    args: Dict[str, Any] = {"command": "create"}
    if url is not None:
        args["url"] = url
    return await call(s, ActionType.TAB_CONTROL, args)


def _rolled_back(s: Any, before: Dict[str, Any]) -> None:
    now = tab_state(s)
    assert now["active"] == before["active"], (before, now)
    assert now["tabs"] == before["tabs"], (before, now)
    assert now["ctx_tab"] == before["ctx_tab"] and now["ctx_page"] is before["ctx_page"], (before, now)
    assert now["ctx_root"] is before["ctx_root"], (before, now)
    assert now["pages"] == before["pages"], (before, now)


async def _still_usable(s: Any, site: Any) -> None:
    """되돌린 뒤 이전 탭이 실제로 쓰인다(관찰이 이전 문서를 본다)."""
    obs = await call(s, ActionType.OBSERVE_PAGE, {})
    assert obs.success and obs.current_url == site.base + "/ok", (obs.current_url, obs.error_message)


def _new_failure(r: Any, kind: str) -> None:
    assert not r.success, r.data
    assert r.error_code is ErrorCode.NAVIGATE_TIMEOUT, (r.error_code, r.error_message)
    assert r.retry_safe is False, r
    assert r.data.get("nav_failure", {}).get("kind") == kind, r.data
    assert r.data.get("hint"), r.data


@requires_chromium
async def test_172_proxy_502_create_is_failure_and_rolls_back(site):
    """base RED: 응답 없는 포트 → 프록시 502 문서가 success=true + egress.connect_failed, 새 실패 탭이 활성으로 남았다."""
    async with BrowserMCPServer(recipes=False) as s:
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})).success
        before = tab_state(s)
        r = await _create(s, site.refused)
        assert r.data.get("egress", {}).get("code") == "connect_failed", r.data  # 새 탭에서 판정한 실패 종류
        _new_failure(r, "connect")
        _rolled_back(s, before)
        await _still_usable(s, site)


@requires_chromium
async def test_172_injected_dns_create_is_failure_and_rolls_back(site, monkeypatch):
    """이름 해석 실패(loopback 대상에만 합성 주입, 실제 egress 정책 아래) — 같은 입력 navigate 와 같은 dns 종류."""
    from security.egress_proxy import EgressProxy, UpstreamError

    old = EgressProxy._open_upstream

    async def nx(self, decision, port, *a, **k):
        if decision.host == "127.0.0.1" and port == site.port:  # create 동안만 바꿔 끼운다(아래)
            raise UpstreamError("synthetic loopback resolution failure", "resolve_failed")
        return await old(self, decision, port, *a, **k)

    async with BrowserMCPServer(recipes=False) as s:
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})).success
        before = tab_state(s)
        monkeypatch.setattr(EgressProxy, "_open_upstream", nx)
        r = await _create(s, site.base + "/dnsfail")
        monkeypatch.setattr(EgressProxy, "_open_upstream", old)
        assert r.data.get("egress", {}).get("code") == "resolve_failed", r.data
        _new_failure(r, "dns")
        _rolled_back(s, before)
        await _still_usable(s, site)


@requires_chromium
@pytest.mark.parametrize("kind", ["loop", "closed"])
async def test_172_create_exception_keeps_code_and_rolls_back(site, kind):
    """base RED(되돌림): core.new_tab 의 이동 예외 — core.active=새 탭, ctx=옛 탭, 새 탭 잔존이었다. 코드·문구는 기존 그대로."""
    async with BrowserMCPServer(recipes=False) as s:
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})).success
        before = tab_state(s)
        r = await _create(s, site.base + "/loop" if kind == "loop" else site.closed)
        assert not r.success and r.error_code is ErrorCode.PAGE_CRASHED, (r.error_code, r.error_message)
        assert (r.error_message or "").startswith("탭 제어 실패: "), r.error_message
        assert r.retry_safe is False and "nav_failure" in r.data, r.data
        _rolled_back(s, before)
        await _still_usable(s, site)


@requires_chromium
async def test_172_rollback_returns_to_previous_active_not_first_tab(site):
    """이전 활성이 첫 탭이 아닐 때(탭 3개, 활성 tab-2) — 닫기 규칙(남은 첫 탭)이 아니라 이전 활성 탭으로 되돌린다."""
    async with BrowserMCPServer(recipes=False) as s:
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})).success
        assert (await _create(s, site.base + "/ok")).success
        assert (await _create(s, site.base + "/ok")).success
        tabs = tab_state(s)["tabs"]
        assert len(tabs) == 3
        assert (await call(s, ActionType.TAB_CONTROL, {"command": "switch", "tab_id": tabs[1]})).success
        before = tab_state(s)
        assert before["active"] == tabs[1]
        for url in (site.base + "/loop", site.refused):  # core 예외 경로 · 서버 판정(프록시 502) 경로
            r = await _create(s, url)
            assert not r.success, r.data
            _rolled_back(s, before)


@requires_chromium
async def test_172_policy_denied_create_rolls_back(site):
    async with BrowserMCPServer(recipes=False, allowed_domains=("127.0.0.1",)) as s:
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})).success
        before = tab_state(s)
        r = await _create(s, "http://unlisted.invalid/x")
        assert not r.success, r.data
        _rolled_back(s, before)
        await _still_usable(s, site)


@requires_chromium
async def test_172_close_failure_still_restores_active_and_ctx(site, monkeypatch):
    """닫기가 실패해도(주입) 활성·ctx 는 이전 탭으로 — finally."""
    async with BrowserMCPServer(recipes=False) as s:
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})).success
        before = tab_state(s)
        context = s._dispatcher.ctx.page.context  # noqa: SLF001

        def on_page(page: Any) -> None:
            async def broken(*a: Any, **k: Any) -> None:
                raise RuntimeError("synthetic close failure")

            page.close = broken  # 이 호출이 만든 새 탭의 닫기만 실패

        context.on("page", on_page)
        try:
            r = await _create(s, site.refused)
        finally:
            context.remove_listener("page", on_page)
        assert not r.success, r.data
        now = tab_state(s)
        assert now["active"] == before["active"] and now["ctx_tab"] == before["ctx_tab"], (before, now)
        assert now["ctx_page"] is before["ctx_page"] and now["ctx_root"] is before["ctx_root"], (before, now)
        assert now["tabs"] == before["tabs"], (before, now)  # 닫기에 실패한 탭도 이 작업 공간 목록에 남기지 않는다
        await _still_usable(s, site)


@requires_chromium
async def test_172_create_failure_inside_frame_restores_frame_ctx(site):
    """switch_frame 안에서 create 실패 → ctx.page(프레임)·root_page 도 이전 그대로."""
    async with BrowserMCPServer(recipes=False) as s:
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/frames"})).success
        sw = await call(s, ActionType.SWITCH_FRAME, {"frame_selector": "#fr"})
        assert sw.success, sw.error_message
        before = tab_state(s)
        assert before["ctx_root"] is not None
        r = await _create(s, site.refused)
        assert not r.success, r.data
        _rolled_back(s, before)
        r = await _create(s, site.base + "/loop")
        assert not r.success, r.data
        _rolled_back(s, before)


@requires_chromium
async def test_172_concurrent_list_sees_previous_active_after_rollback(site):
    """같은 작업 공간: create 실패 처리 중 들어온 list 는 기다렸다가 되돌린 뒤의 활성(이전 탭)을 본다."""
    async with BrowserMCPServer(recipes=False) as s:
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})).success
        before = tab_state(s)
        failed, release = asyncio.Event(), asyncio.Event()
        original = s._core.new_tab  # noqa: SLF001

        async def held(*a: Any, **k: Any) -> Any:
            try:
                return await original(*a, **k)
            except Exception:
                failed.set()
                await release.wait()
                raise

        s._core.new_tab = held  # noqa: SLF001
        first = asyncio.ensure_future(_create(s, site.base + "/loop"))
        await asyncio.wait_for(failed.wait(), 10)
        second = asyncio.ensure_future(call(s, ActionType.TAB_CONTROL, {"command": "list"}))
        await asyncio.sleep(0.05)
        assert not second.done()  # 기존 작업 공간 직렬화가 list 를 기다리게 한다
        release.set()
        a, b = await asyncio.gather(first, second)
        assert not a.success
        assert b.success and b.data["active"] == before["active"], b.data
        assert [t["tab_id"] for t in b.data["tabs"]] == before["tabs"], b.data
        _rolled_back(s, before)

        # 프록시 502 실패(서버 판정 되돌림)도 같은 구간 안에서 끝난다.
        gate = asyncio.Event()
        orig_upstream = s._attach_upstream_failure  # noqa: SLF001

        def judged(*a: Any, **k: Any) -> Any:
            gate.set()
            return orig_upstream(*a, **k)

        s._attach_upstream_failure = judged  # noqa: SLF001
        first = asyncio.ensure_future(_create(s, site.refused))
        second = asyncio.ensure_future(call(s, ActionType.TAB_CONTROL, {"command": "list"}))
        a, b = await asyncio.gather(first, second)
        assert gate.is_set() and not a.success, a.data
        assert b.data["active"] == before["active"] and [t["tab_id"] for t in b.data["tabs"]] == before["tabs"], b.data


@requires_chromium
async def test_172_other_workspace_tabs_untouched(site):
    async with BrowserMCPServer(recipes=False) as s:
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok", "workspace": "w2"})).success
        other = [t.tab_id for t in s._core._tab_index.values() if t.workspace == "w2"]  # noqa: SLF001
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})).success
        before = tab_state(s)
        r = await _create(s, site.refused)
        assert not r.success
        _rolled_back(s, before)
        assert [t.tab_id for t in s._core._tab_index.values() if t.workspace == "w2"] == other  # noqa: SLF001


@requires_chromium
@pytest.mark.parametrize("path", ["/ok", None, "about:blank", "/status/404", "/status/500", "/status/502"])
async def test_172_controls_stay_success(site, path):
    async with BrowserMCPServer(recipes=False) as s:
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})).success
        before = tab_state(s)
        url = None if path is None else (path if ":" in path else site.base + path)
        r = await _create(s, url)
        assert r.success, (path, r.error_code, r.error_message)
        now = tab_state(s)
        assert len(now["tabs"]) == len(before["tabs"]) + 1 and now["active"] == r.data["tab_id"], now
        assert now["ctx_tab"] == r.data["tab_id"], now


@requires_chromium
async def test_172_redacted_url_refused_before_create(site):
    async with BrowserMCPServer(recipes=False) as s:
        assert (await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})).success
        before = tab_state(s)
        r = await _create(s, site.base + "/x?token=[REDACTED]")
        assert not r.success and r.error_code is ErrorCode.INVALID_URL and r.retry_safe is True, r
        _rolled_back(s, before)
