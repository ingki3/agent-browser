"""WS-111 (#325): 관찰한 버튼이 같은 자리·같은 이름의 새 노드로 바뀐 뒤 기존 id 로 누르기 — 보고와 실제 효과가 맞는가.

#325 의 '실패라고 하면서 효과가 있었다'는 준비 코드가 만든 것이었다: `evaluate` 에 넘긴 마지막 대입식의 값이 함수라
Playwright 가 그것을 바로 실행해, 클릭 전에 이미 효과가 나 있었다. 그래서 여기서는 (1) 처리기를 **반환값 없는 블록**으로
설치하고 (2) 클릭 직전 상태를 먼저 단언하고 (3) 직후 결과·신뢰된 클릭 수·효과를 **함께** 단언한다.
"""

from __future__ import annotations

from typing import Any, Dict

import pytest

from contracts import ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer, tool_name

from test_run_cli import requires_chromium
from ws110_site import Reply, serve

pytestmark = requires_chromium

BUTTON = "<button id=b{0} onclick=\"document.title=this.id;this.textContent+=' ok'\">Day{0:02}</button>"
MENU = "".join(BUTTON.format(i) for i in range(12))
#: 원 하네스의 두 처리기(title 과 함께 이름을 통째로 / 덧붙여 바꾼다) → 효과 뒤 이름.
HANDLERS = {
    "replace": ("document.title='clone';b3.textContent='changed'", "changed"),
    "append": ("document.title='clone';b3.textContent+=' ok'", "Day03 ok"),
}
WATCH = """() => { window.hits = []; window.old = document.getElementById('b3');
  document.addEventListener('click', e => { hits.push([e.target.id, e.isTrusted]); }, true); }"""
READ = "() => ({title: document.title, name: b3.textContent, hits: window.hits, old: window.old.isConnected})"
UNTOUCHED = {"title": "", "name": "Day03", "hits": [], "old": False}


@pytest.fixture
def site():
    with serve({"/simple": Reply(MENU)}) as s:
        yield s


async def _call(server: BrowserMCPServer, action: ActionType, **args: Any) -> Any:
    return await server.call_tool(tool_name(action), args)


async def _observed(server: BrowserMCPServer, site: Any) -> Any:
    """새로 연 12버튼 화면을 관찰하고 Day03 의 (페이지, 클릭 인자)를 돌려준다."""
    assert (await _call(server, ActionType.NAVIGATE, url=site("/simple"))).success
    seen = (await _call(server, ActionType.OBSERVE_PAGE)).data["observation"]
    eid = next(e["element_id"] for e in seen["elements"] if e["name"] == "Day03")
    page = server._dispatcher.ctx.page
    await page.evaluate(WATCH)
    return page, {"element_id": eid, "epoch": seen["snapshot_epoch"]}


def _assert_report_matches_effect(result: Any, after: Dict[str, Any], name: str) -> None:
    """성공이면 신뢰된 b3 클릭 1회와 그 효과가, 실패면 클릭 0·효과 0 이 함께 있어야 한다."""
    if result.success:
        assert (after["hits"], after["title"], after["name"]) == ([["b3", True]], "clone", name)
    else:
        assert after["hits"] == [] and after["title"] != "clone", (result.error_code, after)


@pytest.mark.parametrize("kind", sorted(HANDLERS))
async def test_clone_click_reports_what_happened(site, kind):
    js, name = HANDLERS[kind]
    async with BrowserMCPServer() as server:
        page, target = await _observed(server, site)
        await page.evaluate("() => { b3.replaceWith(b3.cloneNode(true)); b3.onclick = () => { " + js + " }; }")
        assert await page.evaluate(READ) == UNTOUCHED  # 누르기 전 효과 0, 관찰한 노드는 떨어져 나감
        result = await _call(server, ActionType.CLICK, **target)
        after = await page.evaluate(READ)
    assert result.success, (result.error_code, result.error_message)
    _assert_report_matches_effect(result, after, name)
    # 이 판정기는 #325 가 말한 모양(실패 보고 + 실제 효과)을 통과시키지 않는다.
    with pytest.raises(AssertionError):
        _assert_report_matches_effect(result.model_copy(update={"success": False}), after, name)


async def test_renamed_clone_is_refused_without_effect(site):
    """누르기 전에 이름이 바뀐 새 노드는 거부 — 클릭도 효과도 없다(원 하네스가 실제로 밟은 경로)."""
    js, name = HANDLERS["replace"]
    async with BrowserMCPServer() as server:
        page, target = await _observed(server, site)
        await page.evaluate("() => { b3.replaceWith(b3.cloneNode(true)); b3.textContent = 'Other';"
                            " b3.onclick = () => { " + js + " }; }")
        before = await page.evaluate(READ)
        result = await _call(server, ActionType.CLICK, **target)
        after = await page.evaluate(READ)
    assert result.error_code is ErrorCode.TOCTOU_MISMATCH and result.reobserve_required
    assert before == after == dict(UNTOUCHED, name="Other")
    _assert_report_matches_effect(result, after, name)


async def test_plain_rerender_click_succeeds(site):
    """같은 내용으로 통째로 다시 그린 화면(처리기도 그대로)은 정상 클릭 성공."""
    async with BrowserMCPServer() as server:
        page, target = await _observed(server, site)
        await page.evaluate("() => { const h = document.body.innerHTML; document.body.innerHTML = h; }")
        assert await page.evaluate(READ) == UNTOUCHED
        result = await _call(server, ActionType.CLICK, **target)
        after = await page.evaluate(READ)
    assert result.success, (result.error_code, result.error_message)
    assert after == {"title": "b3", "name": "Day03 ok", "hits": [["b3", True]], "old": False}
