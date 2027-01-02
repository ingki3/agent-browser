"""WS-111 (#283-②): 이미 골라져 있는 선택지를 순번(index)으로 다시 골라도 성공 — value 로 고를 때와 같다.

성공 근거는 '처음에 이미 선택·활성이던 그 순번이, 조작이 끝나고 정착한 뒤에도 그 선택지인가' 하나다. 도로 바뀐 선택은 성공으로
알리지 않고 다시 보내지도 않는다. 판정은 결과가 아니라 실제 selectedOptions·change 횟수로 한다.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import pytest
from playwright.async_api import CDPSession

from actions.dispatcher import ActionDispatcher
from contracts import ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer, tool_name
from perception import select_options as so

from test_run_cli import requires_chromium
from ws110_site import Reply, serve

pytestmark = requires_chromium

OPTS = "<option value=a selected>A</option><option value=b>B</option>"
STATE = "() => [window.ch, [...window.n.selectedOptions].map(o => [o.index, o.value, o.label])]"


def _select(opts: str = OPTS, attrs: str = "") -> str:
    return f"<select id=s aria-label=City {attrs}>{opts}</select>"


@pytest.fixture
def site():
    with serve({"/go": Reply(""), "/inner": Reply(""), "/next": Reply(_select(OPTS.replace(" selected", "")
                                                                            .replace("value=b", "value=b selected")))}) as s:
        yield s


async def _call(server: BrowserMCPServer, action: ActionType, **args: Any) -> Any:
    return await server.call_tool(tool_name(action), args)


async def _ready(server: BrowserMCPServer, site: Any, html: str, on_change: str = "", where: str = "") -> Dict[str, Any]:
    """화면을 열고 관찰해 select 의 클릭 인자를 돌려준다. on_change 는 change 처리기 안 코드(n = select)."""
    if where == "shadow":
        html = "<div id=h></div><script>h.attachShadow({mode:'open'}).innerHTML=" + json.dumps(html) + "</script>"
    elif where == "frame":
        site.pages["/inner"] = Reply(html)
        html = "<iframe id=f src=/inner></iframe>"
    site.pages["/go"] = Reply(html)
    await _call(server, ActionType.SWITCH_FRAME, to_main=True)
    assert (await _call(server, ActionType.NAVIGATE, url=site("/go"))).success
    if where == "frame":
        assert (await _call(server, ActionType.SWITCH_FRAME, frame_selector="#f")).success
    seen = (await _call(server, ActionType.OBSERVE_PAGE)).data["observation"]
    eid = next(e["element_id"] for e in seen["elements"] if e["role"] in ("combobox", "listbox"))
    await server._dispatcher.ctx.page.locator("#s").evaluate(
        "n => { window.n = n; window.ch = 0; n.onchange = () => { ch++; " + on_change + " } }")
    return {"element_id": eid, "epoch": seen["snapshot_epoch"]}


async def _pick(server: BrowserMCPServer, target: Dict[str, Any], **how: Any) -> Any:
    return await _call(server, ActionType.SELECT_OPTION, **target, **how)


A = [[0, "a", "A"]]


@pytest.mark.parametrize("html,where,left", [
    (_select(), "", A), (_select(), "frame", A), (_select(), "shadow", A),
    (_select(f"<optgroup label=G>{OPTS}</optgroup>"), "", A),
    (_select(attrs="multiple"), "", A),
    (_select(OPTS.replace("value=b", "value=b selected"), "multiple"), "", A),  # 둘 다 선택 → 고른 하나만
    (_select(OPTS.replace("value=b", "value=a")), "", A),  # 같은 value 가 둘 — 순번으로 구분
], ids=["plain", "frame", "shadow", "optgroup", "multiple", "multiple-two", "same-value"])
async def test_reselecting_current_index_succeeds_once(site, html, where, left):
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, html, where=where)
        result = await _pick(server, target, index=0)
        state = await server._dispatcher.ctx.page.evaluate(STATE)
    assert result.success, (result.error_code, result.error_message)
    assert state == [1, left]  # change 1회 — 다시 보내지 않음
    assert result.data["signals"] == []  # 가짜 변화 신호를 만들지 않는다


async def test_same_meaning_rebuild_still_succeeds(site):
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, _select(), "n.innerHTML = n.innerHTML")
        result = await _pick(server, target, index=0)
        state = await server._dispatcher.ctx.page.evaluate(STATE)
    assert result.success and state == [1, A], (result.error_code, state)


@pytest.mark.parametrize("html,on_change,left", [
    (_select(), "n.selectedIndex = 1", [[1, "b", "B"]]),
    (_select(), "setTimeout(() => { n.selectedIndex = 1 }, 60)", [[1, "b", "B"]]),
    (_select(OPTS.replace("value=b", "value=a")), "setTimeout(() => { n.selectedIndex = 1 }, 60)", [[1, "a", "B"]]),
    (_select(attrs="multiple"), "setTimeout(() => { n.options[1].selected = true }, 60)", [[0, "a", "A"], [1, "b", "B"]]),
    (_select(), "n.options[0].label = 'New'", [[0, "a", "New"]]),
], ids=["undo", "late-undo", "late-undo-same-value", "late-extra", "relabeled"])
async def test_selection_that_did_not_stay_is_not_success(site, html, on_change, left):
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, html, on_change)
        result = await _pick(server, target, index=0)
        state = await server._dispatcher.ctx.page.evaluate(STATE)
    assert result.error_code is ErrorCode.TOCTOU_MISMATCH and result.reobserve_required, result.error_code
    assert result.error_message == so.MISMATCH_MESSAGE
    assert state == [1, left]  # 다시 보내지 않음


async def test_changed_value_on_the_same_option_keeps_old_success(site):
    """그 순번이 계속 선택돼 있고 기존 변화 신호로 이미 성공인 조작은 실패로 바꾸지 않는다."""
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, _select(), "n.options[0].value = 'c'")
        result = await _pick(server, target, index=0)
        state = await server._dispatcher.ctx.page.evaluate(STATE)
    assert result.success and state == [1, [[0, "c", "A"]]], (result.error_code, state)


def _counted(monkeypatch: Any) -> List[Any]:
    """select 판독(해석·확인)별 (종류, CDP 왕복 수)."""
    orig, send, log = ActionDispatcher._select_eval, CDPSession.send, []

    async def evaluate(self: Any, fn: str, *args: Any) -> Any:
        sent: List[str] = []

        async def count(session: Any, method: str, *a: Any, **k: Any) -> Any:
            sent.append(method)
            return await send(session, method, *a, **k)

        monkeypatch.setattr(CDPSession, "send", count)
        try:
            return await orig(self, fn, *args)
        finally:
            monkeypatch.setattr(CDPSession, "send", send)
            if fn in (so.RESOLVE_FN, so.CONFIRM_FN):
                log.append(("confirm" if fn is so.CONFIRM_FN else "resolve", len(sent)))

    monkeypatch.setattr(ActionDispatcher, "_select_eval", evaluate)
    return log


@pytest.mark.parametrize("where,how,expect", [
    ("", {"index": 0}, [("resolve", 2), ("confirm", 2)]),
    ("frame", {"index": 0}, [("resolve", 5), ("confirm", 5)]),
    ("shadow", {"index": 0}, [("resolve", 5), ("confirm", 5)]),
    ("", {"index": 1}, [("resolve", 2)]),  # 일반 변경: 추가 왕복 0
    ("", {"value": "a"}, [("resolve", 2), ("confirm", 2)]),  # value 경로 그대로
])
async def test_only_candidates_read_once_more(site, monkeypatch, where, how, expect):
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, _select(), where=where)
        log = _counted(monkeypatch)
        result = await _pick(server, target, **how)
    assert result.success, (result.error_code, result.error_message)
    assert log == expect


@pytest.mark.parametrize("html,index,code,changes", [
    (_select(OPTS.replace("selected", "selected disabled")), 0, ErrorCode.ELEMENT_NOT_INTERACTABLE, 0),
    (_select(f"<optgroup label=G disabled>{OPTS}</optgroup>"), 0, ErrorCode.ELEMENT_NOT_INTERACTABLE, 0),
    (_select(), 2, ErrorCode.OPTION_NOT_FOUND, 0), (_select(), -1, ErrorCode.OPTION_NOT_FOUND, 0),
    # 같은 value 의 **다른** 순번: 재선택이 아니다 — 재시도 때 이미 선택돼 있어도 성공으로 올리지 않는다.
    (_select(OPTS.replace("value=b", "value=a")), 1, ErrorCode.TIMEOUT, 2),
], ids=["disabled", "disabled-group", "range", "negative", "other-same-value"])
async def test_not_a_reselection_keeps_old_answer(site, html, index, code, changes):
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, html)
        result = await _pick(server, target, index=index)
        state = await server._dispatcher.ctx.page.evaluate(STATE)
    assert result.error_code is code and state[0] == changes, (result.error_code, state)


@pytest.mark.parametrize("why,code,changes", [("unreadable", ErrorCode.TIMEOUT, 2), ("gone", None, 1)])
async def test_unknown_confirmation_keeps_old_answer(site, monkeypatch, why, code, changes):
    """확인을 못 읽거나 대상이 사라지면 기존 사후조건 판정(실패면 1회 재시도) 그대로."""
    orig = ActionDispatcher._select_eval

    async def evaluate(self: Any, fn: str, *args: Any) -> Optional[Any]:
        return None if fn is so.CONFIRM_FN and why == "unreadable" else await orig(self, fn, *args)

    async with BrowserMCPServer() as server:
        target = await _ready(server, site, _select(), "n.remove()" if why == "gone" else "")
        monkeypatch.setattr(ActionDispatcher, "_select_eval", evaluate)
        result = await _pick(server, target, index=0)
        state = await server._dispatcher.ctx.page.evaluate(STATE)
    assert result.error_code is code and state[0] == changes, (result.error_code, state)


@pytest.mark.parametrize("nav_settle", [True, False])
async def test_new_document_is_not_read_as_the_old_select(site, nav_settle):
    """다시 고르기가 이동을 일으키면 새 문서의 같은 경로 select 로 '바뀜' 을 말하지 않는다 — 기존 이동 판정 그대로."""
    async with BrowserMCPServer(nav_settle=nav_settle) as server:
        target = await _ready(server, site, _select(), "location.href = '/next'")
        result = await _pick(server, target, index=0)
    if nav_settle:
        assert result.success, (result.error_code, result.error_message)
    else:  # 기다리지 않는 모드는 떠나는 순간에 따라 기존 판정이 갈린다 — 선택이 바뀌었다고만 하지 않는다
        assert result.error_code in (None, ErrorCode.PAGE_CRASHED), result.error_code
