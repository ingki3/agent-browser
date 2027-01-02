"""WS-111 (#338): `click(selector)` 의 대상이 0개이거나 선택자 문법이 틀리면 사람 승인 없이 '대상 없음 + 재관찰'로 끝난다.

0개는 '저위험'이 아니라 **호출의 끝**이다: 0개를 본 뒤 다시 찾으면 그사이 나타난 (고위험일 수 있는) 노드를 판정 없이 누른다.
그래서 개수를 읽는 모든 지점에서 한 번씩 0개를 만들고 곧바로 되돌려, 클릭·HTTP 효과·새 증표가 없는지 본다.
"""

from __future__ import annotations

from typing import Any, List, Optional

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator

from actions.dispatcher import SELECTOR_NONE_MESSAGE, SELECTOR_SYNTAX_MESSAGE, _selector_parse_error
from contracts import ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer, tool_name
from interface.server_elicit import CURRENT_ELICITOR

from test_run_cli import requires_chromium
from ws110_site import Reply, serve

pytestmark = requires_chromium

HEAD = ("<script>window.n=0;const press=(b)=>{n++;fetch('/clicked');b.setAttribute('aria-pressed','true')}</script>")
PAGES = {
    "/": Reply(HEAD + "<button id=d onclick='press(this)'>Delete account</button>"
                      "<button id=o onclick='press(this)'>Open</button><div id=h></div><iframe id=f src=/inner></iframe>"
                      "<script>h.attachShadow({mode:'open'}).innerHTML="
                      "'<button id=sh onclick=\"press(this)\">View</button>'</script>"),
    "/inner": Reply("<script>const press=b=>{fetch('/clicked');b.setAttribute('aria-pressed','true')}</script>"
                    "<button id=inner onclick='press(this)'>Inside</button>"),
    "/slow": Reply("다음", hold=5), "/clicked": Reply("ok"),
}
ABSENT = ErrorCode.ELEMENT_NOT_FOUND


@pytest.fixture
def site():
    with serve(PAGES) as s:
        yield s


class _Server(BrowserMCPServer):
    """사람이 볼 창이 있다고 둔 서버 — 승인 경로면 증표가 실제로 발급된다."""

    def _human_can_see(self) -> bool:
        return True


async def _click(server: BrowserMCPServer, selector: str, **kw: Any) -> Any:
    return await server.call_tool(tool_name(ActionType.CLICK), {"selector": selector, **kw})


async def _open(server: BrowserMCPServer, site: Any) -> Any:
    assert (await server.call_tool(tool_name(ActionType.NAVIGATE), {"url": site("/")})).success
    return server._dispatcher.ctx.page


def _assert_absent(result: Any, message: str = SELECTOR_NONE_MESSAGE) -> None:
    assert result.error_code is ABSENT and result.error_message == message, (result.error_code, result.error_message)
    assert result.reobserve_required and result.retry_safe and not result.success
    assert (result.data.get("match_count") == 0) is (message == SELECTOR_NONE_MESSAGE)
    assert "approval" not in result.data and "pre_approve_hint" not in result.data


SYNTAX = ["##[", "button[[[", "[foo=", "button:foo", "a{}", "xpath=//*[", "role=button[name=", "role=",
          "button:has(:foo)", "div\n["]


@pytest.mark.parametrize("pre", [(), ("click:*",)], ids=["default", "pre-approved"])
async def test_absent_and_syntax_end_without_approval(site, pre):
    async with _Server(pre_approved_actions=pre) as server:
        page = await _open(server, site)
        _assert_absent(await _click(server, "#NOraw"))
        for selector in SYNTAX:
            result = await _click(server, selector)
            _assert_absent(result, SELECTOR_SYNTAX_MESSAGE)
        assert server.hub.approvals == {} and await page.evaluate("n") == 0
    assert "/clicked" not in site.seen


async def test_only_certain_zero_or_syntax_skips_approval(site, monkeypatch):
    """모르는 엔진·판독 실패(진단을 흉내 낸 예외 포함)·정수가 아닌 반환은 지금처럼 승인 경로다."""
    orig = Locator.count
    fakes = {
        "raise": RuntimeError('Locator.count: Unexpected token "" while parsing css selector "x". '
                              "Did you mean to CSS.escape it?"),
        "destroyed": PlaywrightError("Locator.count: Execution context was destroyed, most likely because of a navigation"),
        "false": False,
    }
    async with _Server() as server:
        await _open(server, site)
        results = [await _click(server, s) for s in ("xxx=abc", "text=/(/")]
        for value in fakes.values():
            async def count(self: Any, value: Any = value) -> Any:
                if isinstance(value, Exception):
                    raise value
                return value
            monkeypatch.setattr(Locator, "count", count)
            results.append(await _click(server, "#NOraw"))
            monkeypatch.setattr(Locator, "count", orig)
    assert len(results) == 5 and all(r.data["approval"]["approval_id"] for r in results)
    assert {r.error_code for r in results} == {ErrorCode.HITL_UNATTENDED_BLOCKED}


def test_syntax_diagnosis_is_anchored():
    """선택자 글자가 진단 문구를 담아도(따옴표 안) 다른 오류를 문법 오류로 보지 않는다."""
    fake = 'Unexpected token "x" while parsing css selector "y". Did you mean to CSS.escape it?'
    assert _selector_parse_error(PlaywrightError("Locator.count: " + fake))
    for text in (fake, 'Locator.count: Unknown engine "xxx" while parsing selector xxx=' + fake,
                 "Locator.count: Execution context was destroyed: " + fake,
                 "Locator.count: SyntaxError: Invalid regular expression: /(/: Unterminated group",
                 "Locator.count: SyntaxError: " + fake, "Locator.count: " + fake + " more"):
        assert not _selector_parse_error(PlaywrightError(text)), text
    assert not _selector_parse_error(SyntaxError("Locator.count: " + fake))


class _Accept:
    """버튼 승인을 바로 수락하는 클라이언트."""

    def supported(self) -> bool:
        return True

    async def ask(self, message: str, timeout_s: float) -> str:
        return "accept"


def _vanish_at(monkeypatch: Any, page: Any, number: int) -> List[int]:
    """number 번째 개수 조회에서만 #d 가 0개가 되고 곧바로 돌아온다. 조회 기록을 돌려준다."""
    orig, counts = Locator.count, []

    async def count(self: Any) -> int:
        turn = len(counts) + 1
        if turn == number:
            await page.evaluate("() => { d.id = 'd2' }")
        got = await orig(self)
        counts.append(got)
        if turn == number:
            await page.evaluate("() => { d2.id = 'd' }")
        return got

    monkeypatch.setattr(Locator, "count", count)
    return counts


@pytest.mark.parametrize("mode,points", [("pre", 5), ("token", 4), ("elicit", 10)])
async def test_target_back_after_zero_is_never_clicked(site, monkeypatch, mode, points):
    """한 지점만 0개 → 즉시 고위험 대상 복귀: 어느 지점이든 클릭·HTTP 효과·새 증표 0, 그 자리에서 끝(다시 찾지 않음)."""
    pre = ("click:*",) if mode == "pre" else ()
    orig = Locator.count
    async with _Server(pre_approved_actions=pre) as server:
        token = CURRENT_ELICITOR.set(_Accept()) if mode == "elicit" else None
        try:
            for number in range(points + 1):
                page = await _open(server, site)
                issued = len(server.hub.approvals)
                counts = _vanish_at(monkeypatch, page, number)
                result = await _click(server, "#d")
                monkeypatch.setattr(Locator, "count", orig)
                hits = await page.evaluate("n")
                if number == 0:  # 대조: 사라지지 않으면 기존 그대로(눌림 또는 증표), 지점 수도 그대로
                    assert counts == [1] * points, counts
                    assert (result.success, hits, len(server.hub.approvals) - issued) == \
                        ((False, 0, 1) if mode == "token" else (True, 1, 0)), (result.error_code, result.error_message)
                    await page.wait_for_timeout(100)
                    site.seen.clear()
                    continue
                assert counts == [1] * (number - 1) + [0], (number, counts)
                assert hits == 0 and len(server.hub.approvals) == issued, number
                if mode == "elicit" and result.error_code is ErrorCode.TOCTOU_MISMATCH:
                    assert not result.success  # 승인 뒤 잡은 노드의 재확인 — 기존 '승인한 대상이 바뀜' 거부 그대로
                else:
                    if mode == "elicit":  # 사람 승인 뒤 실행 단계의 실패면 그 경로(via·outcome)가 함께 실린다
                        result.data.pop("approval", None)
                    _assert_absent(result)
        finally:
            if token is not None:
                CURRENT_ELICITOR.reset(token)
    assert "/clicked" not in site.seen


async def test_approved_token_is_kept_when_target_is_gone(site):
    """승인된 증표로 다시 불렀는데 대상이 없으면 새 증표도 소비도 없고, 그 증표는 다른 대상에 쓸 수 없다."""
    async with _Server() as server:
        page = await _open(server, site)
        approval_id = (await _click(server, "#d")).data["approval"]["approval_id"]
        approval = server.hub.approvals[approval_id]
        server.hub._finish(approval, "approved")
        await page.evaluate("() => { d.remove() }")
        _assert_absent(await _click(server, "#d", approval_id=approval_id))
        assert approval.status == "approved" and len(server.hub.approvals) == 1
        await page.evaluate("() => { o.id = 'd'; d.textContent = 'Delete account' }")
        other = await _click(server, "#d", approval_id=approval_id)
        assert other.error_code is ErrorCode.TOCTOU_MISMATCH, (other.error_code, other.error_message)
        assert approval.status == "approved" and await page.evaluate("n") == 0


@pytest.mark.parametrize("pre", [False, True])
@pytest.mark.parametrize("why", ["leaving", "unreadable"])
async def test_zero_in_a_moving_document_is_unknown(site, monkeypatch, why, pre):
    """문서가 떠나는 중·판독 불능에 본 0개는 '없음'이 아니다 — 승인·문서 거부 그대로, 그래도 이 호출은 누르지 않는다."""
    orig = Locator.count
    async with _Server(pre_approved_actions=("click:*",) if pre else ()) as server:
        page = await _open(server, site)
        disp, calls = server._dispatcher, []
        loaders = disp._fence_loaders

        async def unread() -> Any:
            raise RuntimeError("no frame tree")

        async def count(self: Any) -> int:
            calls.append(1)
            if len(calls) > 1:
                return await orig(self)
            if why == "leaving":
                async with page.expect_request("**/slow"):
                    await page.evaluate("() => { location.href = '/slow' }")
            else:
                disp._fence_loaders = unread
            return 0

        async def restore(*a: Any, _orig: Any = disp._zero_read_moved) -> Optional[str]:
            got = await _orig()
            disp._fence_loaders = loaders  # 뒤의 문서 확인은 정상으로 돌아온다
            return got

        disp._zero_read_moved = restore
        monkeypatch.setattr(Locator, "count", count)
        result = await _click(server, "#o")
        monkeypatch.setattr(Locator, "count", orig)
        assert result.error_code is (ErrorCode.TOCTOU_MISMATCH if pre else ErrorCode.HITL_UNATTENDED_BLOCKED)
        assert result.reobserve_required is pre and "match_count" not in result.data
        if why == "leaving":
            site.release.set()
            await page.wait_for_url("**/slow")
        # 표식은 다음 호출로 넘어가지 않는다.
        page = await _open(server, site)
        assert (await _click(server, "#o")).success
    assert site.seen.count("/clicked") == 1


async def test_existing_targets_still_resolve(site):
    """열린 shadow·전환한 프레임·Playwright 선택자의 실재 대상은 그대로 누르고, 전환하지 않은 프레임 안은 '없음'."""
    async with _Server() as server:
        await _open(server, site)
        for selector in ("#sh", "text=Open", "role=button[name='View']"):
            before = site.seen.count("/clicked")
            result = await _click(server, selector)
            # 표준 CSS 가 아닌 선택자는 효과를 못 읽어 E_TIMEOUT 일 수 있다(기존 한계) — 실제로 눌렸는가로 본다.
            assert result.error_code in (None, ErrorCode.TIMEOUT), (selector, result.error_code, result.error_message)
            assert site.seen.count("/clicked") == before + 1, selector
        _assert_absent(await _click(server, "#inner"))
        moved = await server.call_tool(tool_name(ActionType.SWITCH_FRAME), {"frame_selector": "#f"})
        assert moved.success
        assert (await _click(server, "#inner")).success
        _assert_absent(await _click(server, "#o"))
        assert server.hub.approvals == {}


async def test_no_window_for_a_missing_target(site):
    """on-demand 에서도 대상이 없으면 승인 창을 띄우지 않는다."""
    async with BrowserMCPServer(browser_mode="on-demand") as server:
        await _open(server, site)
        before = server._window.state
        _assert_absent(await _click(server, "#NOraw"))
        assert server._window.state == before and server.hub.approvals == {}


async def test_manual_site_comes_first(site):
    from security.manual_sites import ManualSites, parse_entry

    async with _Server(manual_sites=ManualSites([parse_entry("127.0.0.1")])) as server:
        await _open(server, site)
        result = await _click(server, "#NOraw")
    assert result.error_code is ErrorCode.HITL_UNATTENDED_BLOCKED, (result.error_code, result.error_message)
