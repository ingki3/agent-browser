"""WS-111 (#258): 한 줄 칸에 친 본문 끝 줄바꿈(Enter)의 결과를 press_enter=true 와 같은 기준으로 알린다.

성공 근거는 둘뿐이다 — 그 Enter 뒤에 시작된 문서가 정상으로 도착했거나(navigated), 본문이 그 칸에 그대로 남았거나
(value_applied). 오류 문서·문서 없는 응답·미결·이전 이동은 성공이 아니다. 판정은 서버가 받은 요청 수와 함께 본다.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, Tuple

import pytest

from actions import dispatcher as dp
from actions.dispatcher import ActionDispatcher
from contracts import ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer, tool_name
from security import secret_registry
from security.manual_sites import ManualSites, parse_entry

from test_run_cli import requires_chromium
from ws110_site import Reply, redirect, serve

pytestmark = requires_chromium

FIELD = "<input id=q name=q aria-label=Search>"
MODES = {"on": {}, "off": {"nav_settle": False},
         "list": {"manual_sites": ManualSites([parse_entry("unrelated.test")])}}
#: 예전에는 사라진 칸을 30초 기다렸다.
FAST_S = 5.0


def _form(to: str = "/end", attrs: str = "", field: str = FIELD) -> str:
    return f"<form action={to} method=get {attrs}>{field}</form>"


def _on_enter(code: str, field: str = FIELD) -> str:
    return (field + "<script>document.getElementById('q').addEventListener('keydown', e => {"
            "if (e.key === 'Enter') { e.preventDefault(); " + code + " } })</script>")


@pytest.fixture
def site():
    with serve({
        "/end": Reply("<title>end</title><p>done</p>"),
        "/same": Reply("<input id=q name=q autofocus aria-label=Search>"),
        "/hop": redirect("/end"),
        "/empty": Reply("", 204),
        "/file": Reply("x", headers={"Content-Disposition": "attachment; filename=a.txt"}),
        "/e404": Reply("<p>none</p>", 404),
        "/e500": Reply("<p>broken</p>", 500),
        "/soon": Reply("<p>soon</p>", hold=1.0),
        "/late": Reply("<p>late</p>", hold=6.0),
    }) as s:
        yield s


async def _call(server: BrowserMCPServer, action: ActionType, **args: Any) -> Any:
    return await server.call_tool(tool_name(action), args)


async def _ready(server: BrowserMCPServer, site: Any, html: str, where: str = "") -> Dict[str, Any]:
    if where == "shadow":
        html = "<div id=h></div><script>h.attachShadow({mode:'open'}).innerHTML=" + json.dumps(html) + "</script>"
    elif where == "frame":
        site.pages["/inner"] = Reply(html)
        html = "<iframe id=f src=/inner></iframe>"
    site.pages["/go"] = Reply(html)
    assert (await _call(server, ActionType.NAVIGATE, url=site("/go"))).success
    if where == "frame":
        assert (await _call(server, ActionType.SWITCH_FRAME, frame_selector="#f")).success
    seen = (await _call(server, ActionType.OBSERVE_PAGE)).data["observation"]
    eid = next(e["element_id"] for e in seen["elements"] if e["role"] in ("textbox", "searchbox"))
    site.seen.clear()
    return {"element_id": eid, "epoch": seen["snapshot_epoch"]}


async def _type(server: BrowserMCPServer, target: Dict[str, Any], text: str = "abc\n", **more: Any) -> Tuple[Any, float]:
    started = time.monotonic()
    result = await _call(server, ActionType.TYPE_TEXT, **target, text=text, **more)
    return result, time.monotonic() - started


def _not_success(result: Any, took: float) -> None:
    assert not result.success, result.data
    assert "navigated" not in (result.data.get("signals") or []), result.data
    assert took < FAST_S, took


# ---------------------------------------------------------------- 이동 성공


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("html,where,text,path", [
    (_form(), "", "abc\n", "/end"),
    (_form(), "", "abc\r", "/end"),
    (_form("/same"), "", "abc\n", "/same"),
    (_form("/hop"), "", "abc\n", "/end"),
    (_form(attrs="onsubmit=\"event.preventDefault(); location.href='/end'\""), "", "abc\n", "/end"),
    (_form(), "shadow", "abc\n", "/end"),
    (_form(), "frame", "abc\n", "/end"),
    (_form(attrs="target=_top"), "frame", "abc\n", "/end"),
], ids=["gone", "cr", "same-field", "redirect", "script", "shadow", "frame", "frame-top"])
async def test_document_opened_by_the_newline_is_success(site, mode, html, where, text, path):
    async with BrowserMCPServer(**MODES[mode]) as server:
        target = await _ready(server, site, html, where)
        result, took = await _type(server, target, text)
    assert result.success, (result.error_code, result.error_message)
    assert result.data["signals"] == ["navigated"]  # 사실만 — 주소·입력값·'제출됨' 없음
    assert result.reobserve_required and not result.retry_safe
    assert site.seen.count(path) == 1, site.seen
    assert took < FAST_S, took


async def test_default_wait_follows_a_slow_document(site):
    async with BrowserMCPServer() as server:
        result, took = await _type(server, await _ready(server, site, _form("/soon")))
    assert result.success and result.data["signals"] == ["navigated"], (result.error_code, result.data)
    assert took >= 0.9


async def test_opened_document_stays_success_after_a_request_without_document(site):
    """열린 뒤의 204 는 그 문서를 바꾸지 않는다 — 최종 문서가 정상이면 성공."""
    site.pages["/then"] = Reply("<title>then</title><script>location.href = '/empty'</script>")
    async with BrowserMCPServer() as server:
        result, took = await _type(server, await _ready(server, site, _form("/then")))
    assert result.success and result.data["signals"] == ["navigated"], (result.error_code, result.data)
    assert "/empty" in site.seen and took < FAST_S


# ---------------------------------------------------------------- 이동 없음: 입력 적용


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("code", ["", "document.title = 'results'", "location.hash = 'x'", "history.pushState({}, '', '/x')"],
                         ids=["prevented", "script-search", "hash", "push-state"])
async def test_text_left_in_the_field_is_applied(site, mode, code):
    async with BrowserMCPServer(**MODES[mode]) as server:
        result, took = await _type(server, await _ready(server, site, _on_enter(code)))
    assert result.success, (result.error_code, result.error_message)
    assert result.data["signals"] == ["value_applied: 'abc'"]
    assert site.seen == [] and took < FAST_S


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("code", [
    "this.value = ''", "this.value = 'other'", "this.replaceWith(this.cloneNode())", "this.remove()",
    "this.value = ''; location.hash = 'x'", "this.value = ''; history.pushState({}, '', '/x')",
    "this.value = ''; window.open('/end')",
], ids=["cleared", "changed", "replaced", "removed", "hash", "push-state", "other-tab"])
async def test_text_not_left_is_not_success(site, mode, code):
    async with BrowserMCPServer(**MODES[mode]) as server:
        html = _on_enter(code.replace("this", "e.target"))
        result, took = await _type(server, await _ready(server, site, html))
    _not_success(result, took)


# ---------------------------------------------------------------- 새 성공 금지


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("to", ["/empty", "/file", "/e404", "/e500"])
async def test_error_or_missing_document_is_not_success(site, mode, to):
    async with BrowserMCPServer(**MODES[mode]) as server:
        result, took = await _type(server, await _ready(server, site, _form(to)))
    _not_success(result, took)
    assert site.seen.count(to) == 1


@pytest.mark.parametrize("reason", ["aborted", "blockedbyclient", "connectionrefused"])
async def test_failed_request_is_not_success(site, reason):
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, _form())
        await server._page.route("**/end*", lambda route: route.abort(reason))
        result, took = await _type(server, target)
    _not_success(result, took)


async def test_unexpected_blank_is_not_success(site):
    async with BrowserMCPServer() as server:
        result, took = await _type(server, await _ready(server, site, _on_enter("location.href = 'about:blank'")))
    _not_success(result, took)


@pytest.mark.parametrize("body", [
    "<script>location.replace('about:blank')</script>",
    "<script src=/js></script>",  # 늦게 온 스크립트가 오류 문서로 보낸다
], ids=["blank", "error-while-loading"])
async def test_document_that_moves_on_while_loading_is_not_success(site, body):
    site.pages["/then"] = Reply("<title>then</title>" + body)
    site.pages["/js"] = Reply("location.href = '/e404'", kind="text/javascript", hold=0.6)
    async with BrowserMCPServer() as server:
        result, took = await _type(server, await _ready(server, site, _form("/then")))
    _not_success(result, took)


async def test_settled_request_without_document_is_not_started(site):
    """기다리지 않는 설정: 이미 204 로 끝난 요청을 '이동 시작'으로 알리지 않는다."""
    site.pages["/then"] = Reply("", 204, hold=0.1)
    async with BrowserMCPServer(nav_settle=False) as server:
        result, took = await _type(server, await _ready(server, site, _form("/then")))
    _not_success(result, took)


async def test_unfinished_document_keeps_the_started_answer(site):
    """기다리지 않는 설정에서 아직 오지 않은 문서는 도착이 아니다 — 기존 '이동 시작' 답 그대로, 빨리."""
    async with BrowserMCPServer(nav_settle=False) as server:
        result, took = await _type(server, await _ready(server, site, _form("/late")))
    assert result.success and result.data["signals"] == ["navigation_started"], (result.error_code, result.data)
    assert took < 2.0, took


async def test_document_started_before_the_enter_is_not_its_result(site, monkeypatch):
    """도착한 문서가 그 Enter 보다 먼저 시작됐으면(보낸 시각을 뒤로 밀어 만든다) 이 입력의 이동이 아니다."""
    mark = ActionDispatcher._newline_mark

    def later(self: Any) -> None:
        mark(self)
        self._enter_watch.sent_at += 3.0

    monkeypatch.setattr(ActionDispatcher, "_newline_mark", later)
    async with BrowserMCPServer() as server:
        result, took = await _type(server, await _ready(server, site, _form()))
    _not_success(result, took)
    assert site.seen.count("/end") == 1


async def test_page_moving_before_the_enter_is_not_success(site):
    html = _form(attrs="onsubmit='event.preventDefault()'",
                 field=FIELD.replace("<input", "<input oninput=\"if (this.value === 'abc') location.href = '/soon'\""))
    async with BrowserMCPServer() as server:
        result, took = await _type(server, await _ready(server, site, html))
    _not_success(result, took)


@pytest.mark.parametrize("html,then", [(_form(), "/e404"), (_on_enter(""), "/soon")],
                         ids=["moved-error", "kept-moving"])
async def test_success_is_checked_again_just_before_return(site, monkeypatch, html, then):
    """판정 뒤 반환 전에 다음 이동이 시작되거나 오류 문서가 오면 성공으로 알리지 않는다."""
    verdict = ActionDispatcher._newline_verdict
    claims = []

    async def moved_on(self: Any, *args: Any) -> Any:
        result = await verdict(self, *args)
        claims.append(result is not None and result.success)
        page = self._top_page()
        async with page.expect_request("**" + then) as asked:
            await page.evaluate("to => { setTimeout(() => { location.href = to }, 0) }", then)
        if then == "/e404":
            await (await asked.value).response()
            await page.wait_for_url("**" + then)
        return result

    monkeypatch.setattr(ActionDispatcher, "_newline_verdict", moved_on)
    async with BrowserMCPServer() as server:
        result, _ = await _type(server, await _ready(server, site, html))
    assert claims == [True]
    assert not result.success and result.reobserve_required and not result.retry_safe
    assert result.error_code is ErrorCode.TIMEOUT and "signals" not in result.data
    assert then not in result.error_message


async def test_request_open_at_return_is_not_success(site, monkeypatch):
    final = ActionDispatcher.enter_error_final
    seen = []

    def asked(self: Any, result: Any, watch: Any = None) -> Any:
        seen.append(result.success)
        watch.open[0] = object()  # 반환 직전 새 문서 요청이 나갔다
        return final(self, result, watch)

    monkeypatch.setattr(ActionDispatcher, "enter_error_final", asked)
    async with BrowserMCPServer() as server:
        result, _ = await _type(server, await _ready(server, site, _form()))
    assert seen[0] is True
    assert result.error_code is ErrorCode.TIMEOUT and result.reobserve_required


# ---------------------------------------------------------------- 대상이 아닌 입력


@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("text,more", [("a\nb", {}), ("a\n\n", {}), ("a\r\n", {}), ("\n", {}), ("abc\n", {"press_enter": True})],
                         ids=["middle", "repeated", "crlf", "only", "with-press-enter"])
async def test_other_newlines_keep_their_result_without_the_long_wait(site, mode, text, more):
    async with BrowserMCPServer(**MODES[mode]) as server:
        result, took = await _type(server, await _ready(server, site, _form()), text, **more)
    assert "navigated" not in (result.data.get("signals") or []), result.data
    assert took < FAST_S, took


@pytest.mark.parametrize("text", ["abc\n", "a\nb", "a\n\n"])
async def test_textarea_keeps_newlines_as_text(site, text):
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, _form(field="<textarea id=q aria-label=Search></textarea>"))
        result, _ = await _type(server, target, text)
        value = await server._page.locator("#q").input_value()
    assert result.success and value == text and site.seen == []
    assert result.data["signals"] == [f"value_applied: {text!r}"]


async def test_textarea_script_navigation_keeps_its_result(site):
    html = _on_enter("location.href = '/end'", "<textarea id=q aria-label=Search></textarea>")
    async with BrowserMCPServer() as server:
        result, took = await _type(server, await _ready(server, site, html))
    _not_success(result, took)


NEW_STEPS = ("_single_line", "_newline_ident", "_sensitive_field_soon", "_newline_kept", "_newline_moved", "_newline_fresh",
             "_newline_document_ok")


@pytest.mark.parametrize("args,added", [({"text": "abc"}, False), ({"text": "abc", "press_enter": True}, False),
                                        ({"text": "abc\n"}, True)], ids=["plain", "press-enter", "newline"])
async def test_ordinary_typing_makes_no_extra_reads(site, monkeypatch, args, added):
    """새 판독은 모두 이 함수들 안에 있다 — 줄바꿈 없는 입력·명시 Enter·클릭은 하나도 부르지 않는다."""
    ran = []
    for name in NEW_STEPS:
        def spy(*a: Any, _orig: Any = getattr(ActionDispatcher, name), _name: str = name, **k: Any) -> Any:
            ran.append(_name)
            return _orig(*a, **k)
        static = isinstance(ActionDispatcher.__dict__[name], staticmethod)
        monkeypatch.setattr(ActionDispatcher, name, staticmethod(spy) if static else spy)
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, _form())
        assert (await _call(server, ActionType.CLICK, **target)).success
        assert ran == []
        result, _ = await _type(server, target, **args)
    assert result.success and bool(ran) is added, ran


# ---------------------------------------------------------------- 민감 칸


@pytest.mark.parametrize("html", [_form(), _form("/soon"), _on_enter("")], ids=["moved", "slow", "kept"])
async def test_password_field_stays_concealed_and_does_not_wait(site, html):
    """관문 밖 직접 실행: 덧붙인 비밀번호 칸 — 원래 값까지 전체가 등록되고, 입력값을 신호·문구에 싣지 않는다."""
    secret_registry.clear()
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, html.replace("<input", "<input type=password value=Tulip"))
        started = time.monotonic()
        result = await server._dispatcher.dispatch(
            ActionType.TYPE_TEXT, {"element_id": target["element_id"], "text": "Meadow42\n", "clear_before": False})
        took = time.monotonic() - started
        masked = secret_registry.mask_registered("Meadow42Tulip")  # 커서는 값 앞에 있다
    secret_registry.clear()
    assert result.success or "Tulip" not in str(result.error_message)
    assert took < FAST_S, took
    assert "Meadow42" not in str(result.data) + str(result.error_message)
    assert "Meadow42" not in masked and "Tulip" not in masked


async def test_field_turning_into_password_on_enter_is_concealed(site):
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, _on_enter("e.target.type = 'password'"))
        result, _ = await _type(server, target, "Orchid77\n")
    assert result.success, result.error_message
    assert "Orchid77" not in str(result.data)


async def test_field_turning_into_password_later_is_concealed(site):
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, _on_enter("setTimeout(() => { e.target.type = 'password' }, 100)"))
        result, _ = await _type(server, target, "Orchid77\n")
    assert result.success, result.error_message
    assert "Orchid77" not in str(result.data)


def _slow_focus(monkeypatch: Any, seconds: float) -> None:
    read = ActionDispatcher._isolated_focus_field

    async def slow(self: Any) -> Any:
        await asyncio.sleep(seconds)
        return await read(self)

    monkeypatch.setattr(ActionDispatcher, "_isolated_focus_field", slow)


async def test_sensitive_read_gives_up_only_while_a_document_is_pending(site, monkeypatch):
    """떠나는 문서의 판독은 짧게 끝내고(기존 성공 유지), 떠나지 않는 느린 페이지의 판독은 끝까지 기다려 가린다."""
    _slow_focus(monkeypatch, 3.0)
    async with BrowserMCPServer(nav_settle=False) as server:
        result, took = await _type(server, await _ready(server, site, _form("/late")))
        assert result.success and result.data["signals"] == ["navigation_started"], (result.error_code, result.data)
        assert took < 2.0, took
    _slow_focus(monkeypatch, 1.5)
    html = _on_enter("").replace("<input", "<input type=password") + (
        "<script>Object.defineProperty(document.getElementById('q'), 'type', {get: () => 'text'})</script>")
    async with BrowserMCPServer() as server:
        target = await _ready(server, site, html)
        result = await server._dispatcher.dispatch(
            ActionType.TYPE_TEXT, {"element_id": target["element_id"], "text": "Orchid77\n"})
    secret_registry.clear()
    assert result.success, result.error_message
    assert "Orchid77" not in str(result.data)


# ---------------------------------------------------------------- 리스너


def _listeners(page: Any) -> Dict[str, int]:
    return {e: len(page._impl_obj.listeners(e)) for e in (
        "request", "response", "requestfailed", "framenavigated", "domcontentloaded", "download")}


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("mode", list(MODES))
@pytest.mark.parametrize("to,cancel", [("/end", False), ("/e404", False), ("/late", True)])
async def test_listeners_are_released(site, mode, direct, to, cancel):
    async with BrowserMCPServer(**MODES[mode]) as server:
        target = await _ready(server, site, _form(to))
        before = _listeners(server._page)
        args = {**target, "text": "abc\n"}
        if direct:
            args.pop("epoch")
            call = asyncio.ensure_future(server._dispatcher.dispatch(ActionType.TYPE_TEXT, args))
        else:
            call = asyncio.ensure_future(_call(server, ActionType.TYPE_TEXT, **args))
        if cancel:
            while to not in site.seen and not call.done():
                await asyncio.sleep(0.01)
            call.cancel()
        await asyncio.gather(call, return_exceptions=True)
        assert _listeners(server._page) == before


def test_which_text_is_judged():
    body = dp._newline_body
    assert body({"text": "abc\n"}) == body({"text": "abc\r"}) == "abc"
    for text in ("abc", "\n", "a\nb", "a\n\n", "a\r\n", "a\nb\n", "", None):
        assert body({"text": text}) is None, text
    assert body({"text": "abc\n", "press_enter": True}) is None
