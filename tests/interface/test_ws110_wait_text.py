"""WS-110 D (#279): wait_for(condition="text") 는 계속 거부하되, 쓸 수 있는 모양을 고정 문구로 알려 준다.

다른 검증 실패(19종 도구)는 코드·문구가 기준 그대로다. `text=` 대기의 뜻(부분 일치·대소문자 무시·따옴표 = 정확히)은 실제 화면으로 고정한다.
"""

from __future__ import annotations

import json
from typing import Any, Dict

import pytest
from mcp import types as t

from contracts import ACTION_INPUT_MAP, ActionType, ErrorCode
from interface.mcp_server import BrowserMCPServer, tool_name

from test_mcp_challenge import requires_chromium
from test_ws29_mcp_handoff import _server
from ws110_site import Reply, serve

WAIT = tool_name(ActionType.WAIT_FOR)
MESSAGE = '입력 검증 실패: condition="selector", selector="text=…"를 쓰세요. 사라짐 대기는 지원하지 않습니다.'


@pytest.fixture
def srv(tmp_path):
    s = _server(tmp_path, visible=False)
    yield s
    s.hub.close()


@pytest.mark.parametrize("extra", [{}, {"text": "SYNTH-SECRET"}, {"selector": "#SYNTH", "timeout_ms": 5}])
async def test_text_condition_gets_the_fixed_advice(srv, extra):
    r = await srv.call_tool(WAIT, {"condition": "text", **extra})
    assert (r.success, r.error_code, r.error_message) == (False, ErrorCode.FEATURE_NOT_IMPLEMENTED, MESSAGE)
    assert r.retry_safe is True and r.data == {}
    assert srv._dispatcher.calls == []  # noqa: SLF001


@pytest.mark.parametrize("args", [
    {"condition": "hidden"}, {"condition": "TEXT"}, {"condition": ["text"]}, {"condition": None}, {},
    {"condition": "selector"}, {"condition": "text", "timeout_ms": "bad"}, {"condition": "text", "selector": 3},
])
async def test_other_wait_errors_are_unchanged(srv, args):
    _assert_base(srv, ActionType.WAIT_FOR, args)


def _assert_base(srv: BrowserMCPServer, action: ActionType, args: Dict[str, Any]) -> bool:
    """기준 규칙(코드 = 문구에 element_id 가 있는가, 문구 = 검증 오류 원문)과 같은가. 검증을 통과하는 입력이면 False."""
    try:
        ACTION_INPUT_MAP[action](**args)
    except Exception as exc:  # noqa: BLE001
        got = srv._validated_params(action, dict(args))  # noqa: SLF001
        want = ErrorCode.ELEMENT_NOT_FOUND if "element_id" in str(exc) else ErrorCode.INVALID_URL
        assert (got.error_code, got.error_message, got.data) == (want, f"입력 검증 실패: {exc}", {}), (action, args)
        return True
    return False


def test_all_tools_keep_their_validation_errors(srv):
    failed = set()
    for action, model in ACTION_INPUT_MAP.items():
        names = list(model.model_fields)
        # 'text' 라는 값이 다른 도구·다른 칸의 오류를 가로채지 않는지도 본다.
        for args in [{}, {n: {} for n in names}, {n: "text" for n in names}, *({n: {}} for n in names)]:
            if action is ActionType.WAIT_FOR and args == {n: "text" for n in names}:
                continue  # condition·timeout_ms 복합 오류 — 위 시험이 본다
            if _assert_base(srv, action, args):
                failed.add(action)
    assert len(failed) == len(ACTION_INPUT_MAP), set(ACTION_INPUT_MAP) - failed


async def test_sdk_round_trip_returns_the_advice():
    import anyio
    from mcp.client.session import ClientSession
    from mcp.shared.memory import create_client_server_memory_streams

    from interface.mcp_server import create_server

    server, backend = create_server(recipes=False)
    try:
        async with create_client_server_memory_streams() as (cs, ss):
            async with anyio.create_task_group() as tg:
                tg.start_soon(lambda: server.run(ss[0], ss[1], server.create_initialization_options()))
                async with ClientSession(*cs) as session:
                    await session.initialize()
                    reply = await session.call_tool(WAIT, {"condition": "text", "text": "SYNTH"})
                    assert isinstance(reply.content[0], t.TextContent)
                    out = json.loads(reply.content[0].text)
                tg.cancel_scope.cancel()
    finally:
        await backend.close()
        backend.hub.close()
    assert (out["error_code"], out["error_message"]) == ("E_FEATURE_NOT_IMPLEMENTED", MESSAGE)


@requires_chromium
async def test_documented_meaning_of_text_selector():
    """docs/mcp-integration.md 의 `text=` 설명과 같은 화면 사례."""
    page = "<span hidden>ONE</span><div>Prefix AbCdEF</div><span style='opacity:0'>FADE</span>"
    with serve({"/": Reply(page)}) as site:
        async with BrowserMCPServer(recipes=False) as server:
            assert (await server.call_tool(tool_name(ActionType.NAVIGATE), {"url": site("/")})).success
            for selector, found in (("text=bcd", True), ('text="bcd"', False), ('text="Prefix AbCdEF"', True),
                                    ("text=ONE", False), ("text=FADE", True)):
                r = await server.call_tool(WAIT, {"condition": "selector", "selector": selector, "timeout_ms": 400})
                assert r.success is found, (selector, r.error_message)
                assert found or r.error_code is ErrorCode.TIMEOUT
