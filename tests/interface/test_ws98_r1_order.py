"""WS-98 R1 — 검증 FAIL 2건의 회귀 시험.

* R1(레시피 순서): Enter·navigate 의 성공 기록은 public return 직전 최종 판정 뒤에 확정된다. 그 사이 같은 작업 공간의 뒤
  호출이 먼저 기록되면 궤적이 실행 순서와 뒤집혀 재생이 틀린 최종값을 '성공'으로 낸다(검증 재현 3건을 옮김). 궤적은 실행
  순서(직렬화 안에서 받은 자리)대로만 확정한다 — 앞 호출이 최종 실패로 바뀌면 그 자리는 제외(기존처럼 궤적을 끊음)되고 뒤
  호출은 기록된다.
* G1(기존 실패 보존): nav_settle=False type_text Enter 의 기존 실패 계열(E_TIMEOUT '사후조건 미충족')이 걸릴 수 있는 구간
  (서버 안쪽 꼬리 ~ enter_tail_final)에서 귀속 프록시 실패를 먼저 보아도 기존 모양이 우선한다.

실제 BrowserMCPServer(헤드리스 Chromium) + 127.0.0.1 fixture 만, 값은 합성 값. 결과를 위조하지 않고 실제 await 지점만 붙잡는다.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Tuple

import pytest

from contracts import ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer

from test_run_cli import requires_chromium  # noqa: F401
from ws98_helpers import call, serve, target

CLOSED = "http://127.0.0.1:9/x"  # 브라우저 금지 포트 — 문서 요청 실패 → chrome-error


@pytest.fixture(scope="module")
def site():
    yield from serve()


def _hold(s: Any, action: ActionType, match: Any) -> Tuple[asyncio.Event, asyncio.Event]:
    """가장 바깥 await(_attach_observation_guidance)에서 match 인 호출만 붙잡는다(릴리스까지)."""
    entered, release = asyncio.Event(), asyncio.Event()
    original = s._attach_observation_guidance  # noqa: SLF001

    async def held(act: Any, args: Dict[str, Any], result: Any) -> Any:
        if act is action and match(args):
            entered.set()
            await asyncio.wait_for(release.wait(), 10)
        return await original(act, args, result)

    s._attach_observation_guidance = held  # noqa: SLF001
    return entered, release


def _texts(entries: List[Dict[str, Any]]) -> List[Any]:
    return [(e.get("args") or {}).get("text") for e in entries if e.get("action") == "type_text"]


async def _value(s: Any) -> str:
    return await s._dispatcher.ctx.page.locator("#t").input_value()  # noqa: SLF001


async def _enter_then_type(s: Any, site: Any) -> Tuple[Any, Any]:
    """첫 Enter(type_text press_enter) 가 바깥 꼬리에 있는 동안 같은 작업 공간의 두 번째 일반 입력이 끝난다(실행 순서 first→second)."""
    eid, epoch = await target(s, site.base + "/noop")
    s._recipes.reset("probe_start")  # noqa: SLF001
    entered, release = _hold(s, ActionType.TYPE_TEXT, lambda a: a.get("text") == "first")
    first = asyncio.create_task(call(s, ActionType.TYPE_TEXT,
                                     {"element_id": eid, "epoch": epoch, "text": "first", "press_enter": True}))
    await asyncio.wait_for(entered.wait(), 10)
    second = await call(s, ActionType.TYPE_TEXT, {"element_id": eid, "epoch": epoch, "text": "second"})
    release.set()
    return await first, second


# ------------------------------------------------------------------ R1: 실행 순서 = 기록 순서


@requires_chromium
async def test_r1_enter_recording_order_matches_execution(site):
    """base GREEN·d5bb4d9 RED([second, first]): 궤적은 실제 실행 순서 first → second."""
    async with BrowserMCPServer(recipes=True, nav_settle=True) as s:
        one, two = await _enter_then_type(s, site)
        assert one.success and two.success, (one.error_code, two.error_code)
        assert await _value(s) == "second"
        assert _texts(list(s._recipes.trajectory.entries)) == ["first", "second"]  # noqa: SLF001


@requires_chromium
async def test_r1_enter_replay_reproduces_final_value(site):
    """base GREEN·d5bb4d9 RED(재생 최종값 'first' 인데 레시피 성공): 저장→재생이 원 실행의 최종값을 만든다."""
    async with BrowserMCPServer(recipes=True, nav_settle=True) as s:
        one, two = await _enter_then_type(s, site)
        assert one.success and two.success
        final = await _value(s)
        values = {"first_value": "first", "second_value": "second"}
        saved = await s.call_server_tool("browser_recipe", {"op": "save", "name": "order probe", "last_n": 2,
                                                            "params": values})
        assert saved.get("success"), saved
        run = await s.call_server_tool("browser_recipe", {"op": "run", "id": saved["data"]["recipe"]["id"],
                                                          "params": values})
        assert run.get("success") and run["data"]["recipe"]["ran"] == 2, run
        assert await _value(s) == final == "second"


@requires_chromium
async def test_r1_navigate_sibling_replay_reproduces_final_value(site):
    """base GREEN·d5bb4d9 RED(재생 최종값 ''): navigate 가 바깥 꼬리에 있는 동안 끝난 입력이 navigate 뒤에 기록된다."""
    async with BrowserMCPServer(recipes=True) as s:
        await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})
        s._recipes.reset("probe_start")  # noqa: SLF001
        entered, release = _hold(s, ActionType.NAVIGATE, lambda a: a.get("url") == site.base + "/noop")
        first = asyncio.create_task(call(s, ActionType.NAVIGATE, {"url": site.base + "/noop"}))
        await asyncio.wait_for(entered.wait(), 10)
        obs = await call(s, ActionType.OBSERVE_PAGE, {"force_full_tree": True})
        h = next(h for h in s._engine.handles.values() if h.name == "검색어")  # noqa: SLF001
        two = await call(s, ActionType.TYPE_TEXT, {"element_id": h.element_id, "epoch": obs.snapshot_epoch,
                                                   "text": "second"})
        release.set()
        one = await first
        assert one.success and two.success
        final = await _value(s)
        assert final == "second"
        entries = list(s._recipes.trajectory.entries)  # noqa: SLF001
        assert [e.get("action") for e in entries] == ["navigate", "type_text"], entries
        values = {"second_value": "second"}
        saved = await s.call_server_tool("browser_recipe", {"op": "save", "name": "navigate order probe",
                                                            "last_n": 2, "params": values})
        assert saved.get("success"), saved
        run = await s.call_server_tool("browser_recipe", {"op": "run", "id": saved["data"]["recipe"]["id"],
                                                          "params": values})
        assert run.get("success"), run
        assert await _value(s) == final


@requires_chromium
async def test_r1_earlier_final_failure_slot_excluded_later_recorded(site):
    """앞 Enter 가 바깥 꼬리에서 최종 실패(오류 문서)로 바뀌고 뒤 입력은 성공 — 실패한 호출은 기록되지 않고(기존처럼 궤적을
    끊음) 뒤 호출은 그 뒤에 기록된다. d5bb4d9 RED(뒤 기록이 앞 실패의 끊기에 지워짐)."""
    async with BrowserMCPServer(recipes=True, nav_settle=True) as s:
        eid, epoch = await target(s, site.base + "/noop")
        s._recipes.reset("probe_start")  # noqa: SLF001
        entered, release = _hold(s, ActionType.TYPE_TEXT, lambda a: a.get("text") == "first")
        first = asyncio.create_task(call(s, ActionType.TYPE_TEXT,
                                         {"element_id": eid, "epoch": epoch, "text": "first", "press_enter": True}))
        await asyncio.wait_for(entered.wait(), 10)
        two = await call(s, ActionType.TYPE_TEXT, {"element_id": eid, "epoch": epoch, "text": "second"})
        assert two.success, (two.error_code, two.error_message)
        page = s._dispatcher.ctx.page  # noqa: SLF001
        await page.evaluate(f"location.href = {CLOSED!r}")  # 첫 호출의 꼬리 중 주 프레임 문서 요청 실패(실제 브라우저 사건)
        t0 = time.monotonic()
        while not str(page.url).startswith("chrome-error://") and time.monotonic() - t0 < 5:
            await asyncio.sleep(0.01)
        assert str(page.url).startswith("chrome-error://"), page.url
        release.set()
        one = await first
        assert not one.success and one.error_code is ErrorCode.NAVIGATE_TIMEOUT, (one.error_code, one.error_message)
        assert _texts(list(s._recipes.trajectory.entries)) == ["second"]  # noqa: SLF001


# ------------------------------------------------------------------ G1: 기존 E_TIMEOUT 계열 우선


@requires_chromium
async def test_g1_tail_upstream_failure_before_enter_tail_keeps_base_timeout(site):
    """nav_settle=False type_text: 디스패처는 마감(0.3s) 안에 이동을 못 봐 성공을 냈고, 서버 안쪽 꼬리(차단 문서 대기)가 귀속
    프록시 502 를 enter_tail_final 보다 먼저 본다 — 그래도 기존 실패 계열 E_TIMEOUT('사후조건 미충족') 이 그대로다.
    d5bb4d9 RED(E_NAVIGATE_TIMEOUT connect_failed)."""
    async with BrowserMCPServer(recipes=False, nav_settle=False) as s:
        eid, epoch = await target(s, site.base + "/late/proxy")
        original = s._await_blocked_document  # noqa: SLF001
        seen: List[Any] = []

        async def held(*a: Any, **k: Any) -> Any:
            out = await original(*a, **k)
            page = s._dispatcher.ctx.page  # noqa: SLF001
            t0 = time.monotonic()
            while time.monotonic() - t0 < 5:
                status = s._page_status.status_for(page) if s._page_status is not None else None  # noqa: SLF001
                if str(page.url).startswith(site.refused) and status == 502:
                    break
                await asyncio.sleep(0.01)
            seen.append((page.url, s._page_status.status_for(page)))  # noqa: SLF001
            return out

        s._await_blocked_document = held  # noqa: SLF001
        r = await call(s, ActionType.TYPE_TEXT, {"element_id": eid, "epoch": epoch, "text": "abc", "press_enter": True})
        assert seen and str(seen[0][0]).startswith(site.refused) and seen[0][1] == 502, seen  # 조건 성립
        assert not r.success, r.data
        assert r.error_code is ErrorCode.TIMEOUT, (r.error_code, r.error_message, r.data)
        assert (r.error_message or "").startswith("사후조건 미충족(기대값 'abc' != 실제 None)"), r.error_message
        assert "nav_failure" not in r.data, r.data
