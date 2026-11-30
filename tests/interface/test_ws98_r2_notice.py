"""WS-98 R2 — 자동 저장 안내(data.recipe_saved)가 실제로 반환되는 응답에 실린다(검증 R1 P2 BLOCKING 재현을 옮김).

R1 의 실행 순서 자리는 앞 Enter 의 최종 판정 때(바깥 꼬리 끝) 줄 선 뒤 호출의 기록을 실행한다. 그때 저장이 일어나면 안내를
그 기록의 결과(이미 반환한 ActionResult)에 붙여 어느 응답에도 실리지 않았다(5795643 RED). 안내는 그 순간 아직 반환하지 않은
응답(지금 자리를 확정하는 호출)에 붙인다 — 이미 반환한 결과는 바꾸지 않는다. 동시 호출이 없으면 기존과 같다.

실제 BrowserMCPServer(헤드리스 Chromium) + 127.0.0.1 fixture 만, 값은 합성 값. 응답은 반환 순간 envelope_dict 사본으로 본다.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Tuple

import pytest

from contracts import ActionType
from interface.mcp_server import BrowserMCPServer
from interface.server_envelope import envelope_dict

from test_run_cli import requires_chromium  # noqa: F401
from ws98_helpers import call, serve, target

CLOSED = "http://127.0.0.1:9/x"  # 브라우저 금지 포트 — 문서 요청 실패 → chrome-error


@pytest.fixture(scope="module")
def site():
    yield from serve()


def _hold(s: Any) -> Tuple[asyncio.Event, asyncio.Event, Any]:
    """가장 바깥 await(_attach_observation_guidance)에서 text='first' 인 type_text 만 붙잡는다(릴리스까지)."""
    entered, release = asyncio.Event(), asyncio.Event()
    original = s._attach_observation_guidance  # noqa: SLF001

    async def held(act: Any, args: Dict[str, Any], result: Any) -> Any:
        if act is ActionType.TYPE_TEXT and args.get("text") == "first":
            entered.set()
            await asyncio.wait_for(release.wait(), 15)
        return await original(act, args, result)

    s._attach_observation_guidance = held  # noqa: SLF001
    return entered, release, original


def _texts(s: Any) -> List[Any]:
    return [(e.get("args") or {}).get("text") for e in s._recipes.trajectory.entries  # noqa: SLF001
            if e.get("action") == "type_text"]


def _saved(wires: List[Dict[str, Any]]) -> List[int]:
    return [i for i, w in enumerate(wires) if "recipe_saved" in (w.get("data") or {})]


async def _recipes(s: Any) -> List[Dict[str, Any]]:
    listing = await s.call_server_tool("browser_recipe", {"op": "list"})
    assert listing.get("success"), listing
    return list(listing["data"]["recipes"])


def _matches(notice: Dict[str, Any], recipes: List[Dict[str, Any]]) -> None:
    """안내 형식·값은 기존 규칙({id, steps, params}) 그대로, 저장된 레시피와 맞는다."""
    assert set(notice) == {"id", "steps", "params"}, notice
    rec = next((r for r in recipes if r.get("id") == notice["id"]), None)
    assert rec is not None, (notice, recipes)
    assert notice["steps"] == rec.get("steps"), (notice, rec)


async def _start(s: Any, site: Any) -> Tuple[str, int, asyncio.Event, Any]:
    eid, epoch = await target(s, site.base + "/noop")
    s._recipes.reset("probe_start")  # noqa: SLF001
    entered, release, original = _hold(s)
    return eid, epoch, release, (entered, original)


# ------------------------------------------------------------------ 동시: 반환된 응답 중 정확히 하나


@requires_chromium
async def test_r2_concurrent_notice_reaches_exactly_one_returned_response(site):
    """5795643 RED(반환된 두 응답 모두 안내 없음, 반환 뒤 둘째 결과에 생김): 정확히 하나에 실리고 반환한 결과는 바뀌지 않는다."""
    async with BrowserMCPServer(recipes=True, nav_settle=True) as s:
        eid, epoch, release, (entered, _orig) = await _start(s, site)
        first = asyncio.create_task(call(s, ActionType.TYPE_TEXT,
                                         {"element_id": eid, "epoch": epoch, "text": "first", "press_enter": True}))
        await asyncio.wait_for(entered.wait(), 10)
        two = await call(s, ActionType.TYPE_TEXT, {"element_id": eid, "epoch": epoch, "text": "second"})
        two_at_return = envelope_dict(two)
        release.set()
        one = await first
        one_at_return = envelope_dict(one)
        assert one.success and two.success, (one.error_code, two.error_code)
        assert envelope_dict(two) == two_at_return, "이미 반환한 결과를 바꿨다"
        assert _texts(s) == ["first", "second"]
        assert not s._recipes._order  # noqa: SLF001
        recipes = await _recipes(s)
        assert len(recipes) == 1, recipes
        wires = [one_at_return, two_at_return]
        hit = _saved(wires)
        assert len(hit) == 1, {"first_keys": list(one_at_return["data"]), "second_keys": list(two_at_return["data"])}
        _matches(wires[hit[0]]["data"]["recipe_saved"], recipes)
        assert wires[hit[0]]["data"]["recipe_saved"]["steps"] == 2


# ------------------------------------------------------------------ 직렬: 기존과 같은 응답·자리


@requires_chromium
async def test_r2_serial_notice_unchanged(site):
    """동시 호출 없음 — 안내는 기존처럼 저장이 처음 일어난 둘째 응답에만(바이트 대조는 증거 하네스가 base 와 비교)."""
    async with BrowserMCPServer(recipes=True, nav_settle=True) as s:
        eid, epoch = await target(s, site.base + "/noop")
        s._recipes.reset("probe_start")  # noqa: SLF001
        one = await call(s, ActionType.TYPE_TEXT,
                         {"element_id": eid, "epoch": epoch, "text": "first", "press_enter": True})
        one_wire = envelope_dict(one)
        two = await call(s, ActionType.TYPE_TEXT, {"element_id": eid, "epoch": epoch, "text": "second"})
        two_wire = envelope_dict(two)
        assert one.success and two.success
        assert _saved([one_wire, two_wire]) == [1]
        _matches(two_wire["data"]["recipe_saved"], await _recipes(s))
        assert envelope_dict(one) == one_wire
        assert _texts(s) == ["first", "second"]


@requires_chromium
async def test_r2_serial_enter_saving_step_notice_on_itself(site):
    """동시 호출 없음, 저장이 Enter(미룬 자리) 단계에서 일어남 — 안내는 기존처럼 그 Enter 응답 자신에만."""
    async with BrowserMCPServer(recipes=True, nav_settle=True) as s:
        eid, epoch = await target(s, site.base + "/noop")
        s._recipes.reset("probe_start")  # noqa: SLF001
        one = await call(s, ActionType.TYPE_TEXT, {"element_id": eid, "epoch": epoch, "text": "first"})
        one_wire = envelope_dict(one)
        two = await call(s, ActionType.TYPE_TEXT,
                         {"element_id": eid, "epoch": epoch, "text": "second", "press_enter": True})
        two_wire = envelope_dict(two)
        assert one.success and two.success
        assert _saved([one_wire, two_wire]) == [1]
        _matches(two_wire["data"]["recipe_saved"], await _recipes(s))
        assert envelope_dict(one) == one_wire
        assert _texts(s) == ["first", "second"]


# ------------------------------------------------------------------ 앞 최종 실패 + 뒤 성공


@requires_chromium
async def test_r2_earlier_failure_later_success_notice_and_record(site):
    """앞 Enter 가 바깥 꼬리에서 최종 실패, 그동안 뒤 입력 둘은 성공 — 실패한 호출은 기록되지 않고(궤적을 끊음) 뒤 둘이 그
    순서로 기록·저장된다. 그 저장 안내는 반환된 응답 중 정확히 하나(아직 반환하지 않았던 앞 호출의 최종 응답)에만 실린다.
    5795643 RED(안내가 이미 반환한 셋째 결과에 생김 — 반환된 응답엔 0개)."""
    async with BrowserMCPServer(recipes=True, nav_settle=True) as s:
        eid, epoch, release, (entered, _orig) = await _start(s, site)
        first = asyncio.create_task(call(s, ActionType.TYPE_TEXT,
                                         {"element_id": eid, "epoch": epoch, "text": "first", "press_enter": True}))
        await asyncio.wait_for(entered.wait(), 10)
        wires: List[Dict[str, Any]] = []
        later = []
        for text in ("second", "third"):
            r = await call(s, ActionType.TYPE_TEXT, {"element_id": eid, "epoch": epoch, "text": text})
            assert r.success, (r.error_code, r.error_message)
            later.append(r)
            wires.append(envelope_dict(r))
        assert _saved(wires) == []  # 앞 자리가 남아 아직 기록 전
        page = s._dispatcher.ctx.page  # noqa: SLF001
        await page.evaluate(f"location.href = {CLOSED!r}")
        t0 = time.monotonic()
        while not str(page.url).startswith("chrome-error://") and time.monotonic() - t0 < 5:
            await asyncio.sleep(0.01)
        assert str(page.url).startswith("chrome-error://"), page.url
        release.set()
        one = await first
        one_wire = envelope_dict(one)
        assert not one.success
        assert _texts(s) == ["second", "third"]
        assert not s._recipes._order  # noqa: SLF001
        recipes = await _recipes(s)
        assert len(recipes) == 1 and recipes[0]["steps"] == 2, recipes
        assert [envelope_dict(r) for r in later] == wires, "이미 반환한 결과를 바꿨다"
        all_wires = wires + [one_wire]
        assert _saved(all_wires) == [2], [list(w["data"]) for w in all_wires]
        _matches(one_wire["data"]["recipe_saved"], recipes)


# ------------------------------------------------------------------ 예외·취소·마지막 탭 닫힘 뒤


@requires_chromium
@pytest.mark.parametrize("mode", ["exception", "cancel", "close"])
async def test_r2_after_abnormal_end_next_record_and_notice(site, mode):
    """앞 Enter 가 예외·취소·탭 닫힘으로 끝난 뒤에도 자리는 비고(대기열 0), 다음 두 직렬 입력의 기록과 안내가 정상이다 —
    반환된 응답 중 정확히 하나에 안내, 저장된 레시피와 맞다, 반환한 결과는 바뀌지 않는다."""
    async with BrowserMCPServer(recipes=True, nav_settle=True) as s:
        eid, epoch, release, (entered, original) = await _start(s, site)
        if mode == "exception":
            held = s._attach_observation_guidance  # noqa: SLF001

            async def raises(act: Any, args: Dict[str, Any], result: Any) -> Any:
                out = await held(act, args, result)
                if act is ActionType.TYPE_TEXT and args.get("text") == "first":
                    raise RuntimeError("synthetic lifecycle exception")
                return out

            s._attach_observation_guidance = raises  # noqa: SLF001
        first = asyncio.create_task(call(s, ActionType.TYPE_TEXT,
                                         {"element_id": eid, "epoch": epoch, "text": "first", "press_enter": True}))
        await asyncio.wait_for(entered.wait(), 10)
        two = await call(s, ActionType.TYPE_TEXT, {"element_id": eid, "epoch": epoch, "text": "second"})
        wires = [envelope_dict(two)]
        assert two.success
        if mode == "cancel":
            first.cancel()
        elif mode == "close":
            closed = await call(s, ActionType.TAB_CONTROL, {"command": "close",
                                                            "tab_id": s._dispatcher.ctx.tab_id})  # noqa: SLF001
            assert closed.success, (closed.error_code, closed.error_message)
            wires.append(envelope_dict(closed))
            release.set()
        else:
            release.set()
        try:
            one = await asyncio.wait_for(first, 15)
            wires.append(envelope_dict(one))
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 - 예외·취소는 응답이 없다
            pass
        s._attach_observation_guidance = original  # noqa: SLF001
        assert not s._recipes._order  # noqa: SLF001
        eid, epoch = await asyncio.wait_for(target(s, site.base + "/noop"), 10)
        s._recipes.reset("after_probe")  # noqa: SLF001
        after: List[Dict[str, Any]] = []
        for text in ("after1", "after2"):
            r = await asyncio.wait_for(call(s, ActionType.TYPE_TEXT,
                                            {"element_id": eid, "epoch": epoch, "text": text}), 10)
            assert r.success, (r.error_code, r.error_message)
            after.append(envelope_dict(r))
        assert _texts(s)[-2:] == ["after1", "after2"]
        assert not s._recipes._order  # noqa: SLF001
        assert _saved(after) == [1], [list(w["data"]) for w in after]
        _matches(after[1]["data"]["recipe_saved"], await _recipes(s))
        assert len(_saved(wires)) <= 1, wires  # 이상 종료 구간: 안내는 많아야 하나(저장이 없으면 없음)
