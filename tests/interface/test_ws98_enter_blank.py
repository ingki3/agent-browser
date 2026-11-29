"""WS-98 #257·#259 — Enter 가 연 오류 문서·요청하지 않은 about:blank 를 성공으로 내지 않는다.

판정은 응답 상태 숫자가 아니라 **대상 탭 주 프레임의 최종 문서 상태**다(기존 navigate 판정과 같다):

* #257: type_text(press_enter)·press_key Enter × nav_settle True/False 에서 chrome-error·문서 요청 실패(ERR_ABORTED 제외)·
  귀속 프록시 502 문서면 기존 navigate 실패 모양(E_NAVIGATE_TIMEOUT + nav_failure + hint), retry_safe=false·재관찰, 효과 신호
  (signals·element_id) 없음. 이미 실패하던 nav_settle=False type_text 의 E_TIMEOUT 은 그대로. 정상으로 그려진 404·500·무이동
  Enter·ERR_ABORTED·하위 프레임/다른 탭 실패는 그대로 성공.
* #259: navigate 요청이 about:blank 가 아닌데 대상 탭 최종 주소가 about:blank 면 E_NAVIGATE_TIMEOUT(retry_safe=true,
  nav_failure.kind=other, 고정 문구). 명시 about:blank·blank 를 거친 정상 이동·data:·다른 탭 blank 는 그대로.

실제 BrowserMCPServer(헤드리스 Chromium) + 127.0.0.1 fixture 만, 값은 합성 값.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from contracts import ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer

from test_run_cli import requires_chromium  # noqa: F401
from ws98_helpers import call, enter, hold_outer_tail, serve, target

BLANK_MESSAGE = "요청하지 않은 빈 문서로 이동이 끝남"


@pytest.fixture(scope="module")
def site():
    yield from serve()


def _is_error_doc(url: str) -> bool:
    return str(url).startswith("chrome-error://")


def _enter_failure(r: Any) -> None:
    """#257 새 실패: 기존 navigate 실패 모양 + Enter retry_safe=false·재관찰, 효과 신호 없음."""
    assert not r.success, (r.error_code, r.data)
    assert r.error_code is ErrorCode.NAVIGATE_TIMEOUT, (r.error_code, r.error_message)
    assert r.retry_safe is False and r.reobserve_required is True, r
    assert "signals" not in r.data and "element_id" not in r.data, r.data
    assert isinstance(r.data.get("nav_failure"), dict) and r.data["nav_failure"].get("kind"), r.data
    assert r.data.get("hint"), r.data


def _old_type_failure(r: Any) -> None:
    """WS-91 기준 실패(nav_settle=False type_text) — 그대로 보존."""
    assert not r.success, r.data
    assert r.error_code is ErrorCode.TIMEOUT, (r.error_code, r.error_message)
    assert (r.error_message or "").startswith("사후조건 미충족(기대값 'abc' != 실제 None)"), r.error_message
    assert "nav_failure" not in r.data, r.data


# ------------------------------------------------------------------ #257 오류 문서


@requires_chromium
@pytest.mark.parametrize("route", ["type", "key"])
@pytest.mark.parametrize("kind", ["loop", "closed", "proxy"])
async def test_257_settle_true_enter_error_document_is_failure(site, route, kind):
    """base RED: nav_settle=True 는 이동 대기 뒤 chrome-error·프록시 502 를 success=true 로 냈다."""
    async with BrowserMCPServer(recipes=False, nav_settle=True) as s:
        r = await enter(s, site.base + f"/form/{kind}", route)
        url = s._dispatcher.ctx.page.url  # noqa: SLF001
        if kind == "proxy":
            assert url.startswith(site.refused), url
            assert r.data.get("egress", {}).get("code") == "connect_failed", r.data
        else:
            assert _is_error_doc(url), url
        _enter_failure(r)
        if kind == "proxy":
            assert r.data["nav_failure"]["kind"] == "connect", r.data


@requires_chromium
@pytest.mark.parametrize("route", ["type", "key"])
@pytest.mark.parametrize("settle", [True, False])
async def test_257_enter_error_document_in_outer_tail_is_failure(site, route, settle):
    """결정적 RED(리뷰 outer_tail): 제출을 450ms 미루고 가장 바깥 await 가 오류 문서 커밋까지 기다린다 — public return 직전
    확인이 잡는다."""
    async with BrowserMCPServer(recipes=False, nav_settle=settle) as s:
        eid, epoch = await target(s, site.base + "/late/loop")
        args = {"element_id": eid, "epoch": epoch, "text": "abc", "press_enter": route == "type"}
        if route == "key":
            assert (await call(s, ActionType.TYPE_TEXT, args)).success
        seen = hold_outer_tail(s, _is_error_doc)
        if route == "type":
            r = await call(s, ActionType.TYPE_TEXT, args)
        else:
            r = await call(s, ActionType.PRESS_KEY, {"key": "Enter"})
        assert _is_error_doc(s._dispatcher.ctx.page.url), seen  # noqa: SLF001
        assert seen and seen[0]["url"] != seen[-1]["url"], seen  # 조건 성립: 꼬리 진입 뒤에 오류 문서가 커밋됐다
        _enter_failure(r)  # 기준은 네 경우 모두 success=true(반환 때 chrome-error) — 새 실패는 navigate 코드


@requires_chromium
@pytest.mark.parametrize("route", ["type", "key"])
@pytest.mark.parametrize("kind", ["loop", "closed"])
async def test_257_settle_false_error_document_at_return_is_not_success(site, route, kind):
    """nav_settle=False: 반환 때 대상 탭이 이미 오류 문서면 성공 0(반환 뒤에만 일어난 오류는 문서화된 한계)."""
    async with BrowserMCPServer(recipes=False, nav_settle=False) as s:
        r = await enter(s, site.base + f"/form/{kind}", route)
        if _is_error_doc(s._dispatcher.ctx.page.url):  # noqa: SLF001
            if route == "type":
                assert not r.success, r.data  # 기존 E_TIMEOUT(보존) 또는 바깥 경계의 새 E_NAVIGATE_TIMEOUT
                if r.error_code is ErrorCode.TIMEOUT:
                    _old_type_failure(r)
                else:
                    _enter_failure(r)
            else:
                _enter_failure(r)


@requires_chromium
@pytest.mark.parametrize("route", ["type", "key"])
async def test_257_direct_dispatcher_enter_error_document_is_failure(site, route):
    """run CLI 처럼 디스패처를 직접 부르는 경로(서버 꼬리 없음)도 디스패처 끝에서 판정한다."""
    async with BrowserMCPServer(recipes=False, nav_settle=True) as s:
        eid, epoch = await target(s, site.base + "/form/loop")
        args = {"element_id": eid, "epoch": epoch, "text": "abc", "press_enter": route == "type"}
        d = s._dispatcher  # noqa: SLF001
        if route == "key":
            assert (await d.dispatch(ActionType.TYPE_TEXT, dict(args, press_enter=False))).success
            r = await d.dispatch(ActionType.PRESS_KEY, {"key": "Enter"})
        else:
            r = await d.dispatch(ActionType.TYPE_TEXT, args)
        # 반환 때 오류 문서가 아직 커밋 전이어도(문서 요청 실패는 이미 봄) 성공이면 안 된다.
        await d.ctx.page.wait_for_url("chrome-error://**", timeout=5000)
        _enter_failure(r)


@requires_chromium
async def test_257_batch_step_result_is_failure(site):
    """browser_batch 단계도 같은 call_tool — 단계 결과가 성공으로 실리지 않는다."""
    async with BrowserMCPServer(recipes=False, nav_settle=True) as s:
        await target(s, site.base + "/form/loop")
        out = await s.call_server_tool("browser_batch", {"steps": [
            {"action": "type_text", "target": {"role": "textbox", "name": "검색어"},
             "args": {"text": "abc", "press_enter": True}}]})
        step = out["data"].get("step_result") or {}
        assert step.get("success") is False, json.dumps(out["data"], ensure_ascii=False)[:800]
        assert step.get("error_code") == ErrorCode.NAVIGATE_TIMEOUT.value, step


@requires_chromium
async def test_257_recipe_not_recorded_until_final_judgment(site, tmp_path):
    """레시피 성공 기록은 최종 판정 뒤에만 — 바깥 꼬리에서 실패로 바뀐 Enter 는 궤적에 들어가지 않는다."""
    async with BrowserMCPServer(recipes=True, nav_settle=True) as s:
        eid, epoch = await target(s, site.base + "/late/loop")
        hold_outer_tail(s, _is_error_doc)
        r = await call(s, ActionType.TYPE_TEXT, {"element_id": eid, "epoch": epoch, "text": "abc", "press_enter": True})
        _enter_failure(r)
        entries = list(s._recipes.trajectory.entries)  # noqa: SLF001
        assert all(e.get("action") != "type_text" for e in entries), entries


@requires_chromium
async def test_257_other_call_does_not_release_this_calls_watch(site):
    """watch 는 호출 소유 — 이 호출의 바깥 꼬리 중에 같은 작업 공간의 다른 호출(관찰)이 dispatch 입구 초기화를 해도 이 호출의
    리스너는 남아 오류 문서를 본다."""
    async with BrowserMCPServer(recipes=False, nav_settle=True) as s:
        eid, epoch = await target(s, site.base + "/late/loop")
        original = s._attach_observation_guidance  # noqa: SLF001
        other = []
        started = []

        async def hold(*a: Any, **k: Any) -> Any:
            if not started:
                started.append(True)  # 다른 호출 자신의 꼬리는 그대로 통과
                other.append(await call(s, ActionType.OBSERVE_PAGE, {}))  # 다른 호출의 dispatch 입구(_enter_reset)
                page = s._dispatcher.ctx.page  # noqa: SLF001
                for _ in range(300):
                    if _is_error_doc(page.url):
                        break
                    await asyncio.sleep(0.005)
            return await original(*a, **k)

        s._attach_observation_guidance = hold  # noqa: SLF001
        r = await call(s, ActionType.TYPE_TEXT, {"element_id": eid, "epoch": epoch, "text": "abc", "press_enter": True})
        assert other and other[0].success, other
        assert _is_error_doc(s._dispatcher.ctx.page.url)  # noqa: SLF001
        _enter_failure(r)


@requires_chromium
@pytest.mark.parametrize("settle", [True, False])
@pytest.mark.parametrize("route", ["type", "key"])
async def test_257_listeners_released_after_call(site, settle, route):
    """watch 는 호출 소유 — 호출이 끝나면(성공·실패 모두) 대상 탭에 리스너가 남지 않는다."""
    async with BrowserMCPServer(recipes=False, nav_settle=settle) as s:
        for path in ("/form/404", "/form/loop"):
            eid, epoch = await target(s, site.base + path)
            page = s._dispatcher.ctx.page._impl_obj  # noqa: SLF001 — 실제 이벤트 발신자(pyee)
            before = {e: len(page.listeners(e)) for e in ("request", "requestfailed", "framenavigated")}
            args = {"element_id": eid, "epoch": epoch, "text": "abc", "press_enter": route == "type"}
            if route == "key":
                await call(s, ActionType.TYPE_TEXT, dict(args, press_enter=False))
                await call(s, ActionType.PRESS_KEY, {"key": "Enter"})
            else:
                await call(s, ActionType.TYPE_TEXT, args)
            after = {e: len(page.listeners(e)) for e in before}
            assert after == before, (path, before, after)


@requires_chromium
@pytest.mark.parametrize("settle", [True, False])
@pytest.mark.parametrize("route", ["type", "key"])
@pytest.mark.parametrize("path", ["/form/404", "/form/500", "/noop", "/aborted", "/subframe", "/popup"])
async def test_257_controls_stay_success(site, settle, route, path):
    """대조군: 정상으로 그려진 404·500 결과, 무이동 Enter, ERR_ABORTED 뒤 정상 문서, 하위 프레임·다른 탭의 실패 — 성공."""
    async with BrowserMCPServer(recipes=False, nav_settle=settle) as s:
        r = await enter(s, site.base + path, route)
        if path == "/aborted":
            await s._dispatcher.ctx.page.wait_for_url("**/ok", timeout=5000)  # noqa: SLF001
        assert not _is_error_doc(s._dispatcher.ctx.page.url)  # noqa: SLF001
        assert r.error_code is not ErrorCode.NAVIGATE_TIMEOUT, (r.error_code, r.error_message, r.data)
        if route == "key" or settle:
            assert r.success, (r.error_code, r.error_message, r.data)


# ------------------------------------------------------------------ #259 about:blank


def _blank_failure(r: Any) -> None:
    assert not r.success, r.data
    assert r.error_code is ErrorCode.NAVIGATE_TIMEOUT, (r.error_code, r.error_message)
    assert r.retry_safe is True, r
    assert r.data.get("nav_failure") == {"kind": "other"}, r.data
    assert BLANK_MESSAGE in (r.error_message or ""), r.error_message
    assert "chrome-error" not in (r.error_message or ""), r.error_message


@requires_chromium
@pytest.mark.parametrize("wait", ["commit", "domcontentloaded", "load", "networkidle"])
@pytest.mark.parametrize("phase", ["inline", "dcl", "load"])
async def test_259_unrequested_final_blank_is_failure(site, phase, wait):
    """base RED(inline 전부·load/networkidle): 대상 탭 최종 주소가 요청하지 않은 about:blank 인데 success=true."""
    async with BrowserMCPServer(recipes=False) as s:
        r = await call(s, ActionType.NAVIGATE, {"url": site.base + f"/blank/{phase}", "wait_until": wait,
                                                "timeout_ms": 4000})
        final = s._dispatcher.ctx.page.url  # noqa: SLF001
        if r.success:
            assert final != "about:blank", (phase, wait, r.data)
        elif final == "about:blank" and r.error_code is ErrorCode.NAVIGATE_TIMEOUT and BLANK_MESSAGE in str(r.error_message):
            _blank_failure(r)
        if phase == "inline":
            assert final == "about:blank"
            _blank_failure(r)


@requires_chromium
async def test_259_blank_in_outer_tail_is_failure(site):
    """결정적 RED: 문서가 열린 뒤(400ms) 스스로 about:blank 로 바뀌고, 가장 바깥 await 가 그것을 기다린다."""
    async with BrowserMCPServer(recipes=False) as s:
        seen = hold_outer_tail(s, lambda u: u == "about:blank")
        r = await call(s, ActionType.NAVIGATE, {"url": site.base + "/blank/late"})
        assert s._dispatcher.ctx.page.url == "about:blank", seen  # noqa: SLF001
        assert seen[0]["url"] != "about:blank", seen
        _blank_failure(r)


@requires_chromium
async def test_259_direct_dispatcher_blank_is_failure(site):
    async with BrowserMCPServer(recipes=False) as s:
        await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})
        r = await s._dispatcher.dispatch(ActionType.NAVIGATE, {"url": site.base + "/blank/inline"})  # noqa: SLF001
        _blank_failure(r)


@requires_chromium
@pytest.mark.parametrize("wait", ["domcontentloaded", "networkidle"])
async def test_259_dispatcher_join_point_alone_catches_blank(site, wait):
    """성공 합류점 자체의 판정(서버 소유 자리가 있으면 디스패처 끝 판정은 건너뛴다 — 합류점만 남긴 배선 시험)."""
    from actions.dispatcher import CALL_OWNER

    async with BrowserMCPServer(recipes=False) as s:
        await call(s, ActionType.NAVIGATE, {"url": site.base + "/ok"})
        owner: dict = {}
        token = CALL_OWNER.set(owner)
        try:
            r = await s._dispatcher.dispatch(ActionType.NAVIGATE, {"url": site.base + "/blank/inline",  # noqa: SLF001
                                                                   "wait_until": wait})
        finally:
            CALL_OWNER.reset(token)
        _blank_failure(r)
        assert owner.get("nav") is None, owner  # 실패한 navigate 는 바깥 판정 대상(nav)을 남기지 않는다


@requires_chromium
@pytest.mark.parametrize("url,wait", [("about:blank", "domcontentloaded"), ("data:text/html,hello", "domcontentloaded"),
                                      ("/transient", "networkidle"), ("/popupblank", "load"),
                                      ("/status/404", "domcontentloaded"), ("/status/500", "domcontentloaded")])
async def test_259_controls_stay_success(site, url, wait):
    """대조군: 명시 about:blank, data:, blank 를 거쳐 /ok 로 가는 정상 이동, 다른 탭의 blank, 정상 404·500 — 성공."""
    async with BrowserMCPServer(recipes=False) as s:
        r = await call(s, ActionType.NAVIGATE, {"url": url if ":" in url else site.base + url, "wait_until": wait})
        assert r.success, (url, r.error_code, r.error_message)
