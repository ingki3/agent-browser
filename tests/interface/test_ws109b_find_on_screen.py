"""WS-109 2단계 (#331): browser_find_on_screen — 화면에서 위치 찾기, 옛 좌표 거부, 위험 대상 승인.

실제 MCP 왕복 + 실제 Chromium + 로컬 http. 모델은 127.0.0.1 가짜 서버다 — '보내지 않음'은 그 서버가 받은 바이트로 단정한다.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import json
import re
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, List, Optional

import pytest

from actions import found_point, screen_watch
from actions.found_point import FoundPoint, PointLedger
from contracts import ActionType, ErrorCode
from interface.mcp_server import FIND_TOOL, create_server, tool_name
from interface.server_schema import build_all_tools, build_listed_tools
from security import RiskLevel, secret_registry
from test_run_cli import requires_chromium
from test_ws109_screenshot_image import Png, _isolate_sites, dpr2, png_bytes, site, wire  # noqa: F401 — fixture
from vision import locate
from ws29_helpers import srv_approve

CLICK, NAV = tool_name(ActionType.CLICK), tool_name(ActionType.NAVIGATE)
KEY = "sk-or-v1-testkeytestkeytestkey0123456789"
TOCTOU = ErrorCode.TOCTOU_MISMATCH.value

# 리눅스 Chromium 은 페이지를 열면 (0,0) mousemove 를 스스로 한 번 보낸다 — 이동을 보는 시험은 그 좌표를 뺀다.
CANVAS = """<canvas id=c width=400 height=300 style="display:block"></canvas><script>
const g = c.getContext('2d'); var hits = [], downs = 0, label;
function draw(t, x = 180, bg = '#06c') { label = t; g.fillStyle = bg; g.fillRect(0, 0, 400, 300); g.fillStyle = '#fff';
  g.font = '20px sans-serif'; g.fillText(t, x, 157); }
c.addEventListener('click', (e) => hits.push([label, e.isTrusted, e.offsetX, e.offsetY]));
addEventListener('mousedown', () => downs++, true);
draw('MAP');</script>"""


class Model:
    """OpenRouter 흉내. script 에 답을 순서대로 넣는다(없으면 1차 (200,150), 2차 통과)."""

    def __init__(self) -> None:
        self.bytes_in = 0
        self.bodies: List[Dict[str, Any]] = []
        self.heads: List[str] = []
        self.script: List[Any] = []
        self.on_request: Optional[Callable[[int], Any]] = None

    @property
    def calls(self) -> int:
        return len(self.bodies)

    async def handle(self, reader: Any, writer: Any) -> None:
        try:
            while True:
                try:
                    head = await reader.readuntil(b"\r\n\r\n")
                except asyncio.IncompleteReadError as exc:
                    self.bytes_in += len(exc.partial)
                    return
                size = int(next(line.split(b":")[1] for line in head.split(b"\r\n") if line.lower().startswith(b"content-length")))
                body = await reader.readexactly(size)
                self.bytes_in += len(head) + size
                self.heads.append(head.decode())
                self.bodies.append(json.loads(body))
                n = len(self.bodies)
                if self.on_request is not None:
                    await self.on_request(n)
                first = "max_tokens" in self.bodies[-1] and self.bodies[-1]["max_tokens"] == 400
                answer = self.script.pop(0) if self.script else ('{"x":200,"y":150}' if first else '{"match":true}')
                status, extra = 200, {}
                if isinstance(answer, tuple):
                    kind, value = answer
                    if kind == "sleep":
                        await asyncio.sleep(value)
                        answer = ""
                    elif kind == "status":
                        status, answer = value, "본문비밀"
                    elif kind == "finish":
                        answer, extra = value, {"finish_reason": "length"}
                out = json.dumps({"choices": [{"message": {"content": answer}, "finish_reason": "stop", **extra}],
                                  "usage": {"cost": 0.0001, "prompt_tokens": 10, "completion_tokens": 5}}).encode()
                writer.write(f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {len(out)}\r\n\r\n".encode() + out)
                await writer.drain()
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    def image(self, n: int = 0) -> Png:
        url = self.bodies[n]["messages"][0]["content"][0]["image_url"]["url"]
        return Png(base64.b64decode(url.split(",", 1)[1]))

    def text(self, n: int = 0) -> str:
        return self.bodies[n]["messages"][0]["content"][1]["text"]


@pytest.fixture
def find(site, wire, monkeypatch, tmp_path):  # noqa: F811
    from interface import handoff

    monkeypatch.setenv(handoff.STATE_ROOT_ENV, str(tmp_path / "state"))
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    secret_registry.clear()
    site["/"] = CANVAS

    @asynccontextmanager
    async def connect(**options: Any):
        model = Model()
        srv = await asyncio.start_server(model.handle, "127.0.0.1", 0, limit=16 * 1024 * 1024)
        monkeypatch.setattr(locate, "OPENROUTER_BASE_URL", f"http://127.0.0.1:{srv.sockets[0].getsockname()[1]}/api/v1")
        try:
            async with wire(vision_locate=True, **options) as w:
                w.model = model
                yield w
        finally:
            srv.close()
            secret_registry.clear()

    return connect


async def _find(w: Any, query: str = "지도 확대 버튼", **args: Any) -> Dict[str, Any]:
    env, images = await w.call(FIND_TOOL, query=query, **args)
    assert images == []
    return env


async def _found(w: Any, query: str = "지도 확대 버튼", **args: Any) -> Dict[str, Any]:
    env = await _find(w, query, **args)
    assert env["success"] and env["data"]["found"], env
    return env["data"]


async def _click(w: Any, at: Dict[str, Any], **args: Any) -> Dict[str, Any]:
    return (await w.call(CLICK, x=at["x"], y=at["y"], epoch=at["epoch"], **args))[0]


async def _hits(w: Any, frame: Any = None) -> List[Any]:
    return await (frame or w.page).evaluate("hits")


async def _untouched(w: Any) -> None:
    assert await w.page.evaluate("[hits.length, downs]") == [0, 0]


def _stored(root: Any) -> str:
    """root 아래 모든 파일의 글자(JSON 의 \\uXXXX 는 푼 꼴도)."""
    text = "\n".join(p.read_bytes().decode("utf-8", "replace") for p in root.rglob("*") if p.is_file())
    return text + re.sub(r"\\u([0-9a-f]{4})", lambda m: chr(int(m[1], 16)), text)


def _reason(env: Dict[str, Any]) -> str:
    assert env["success"] is False, env
    assert "x" not in env["data"] and "found" not in env["data"]
    return env["data"]["reason"]


# -------------------------------------------------------------------------------------- 켜기·끄기


def test_off_lists_and_instructions_are_unchanged(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    for recipes in (True, False):
        off, on = build_listed_tools(recipes), build_listed_tools(recipes, True)
        assert FIND_TOOL not in [t["name"] for t in off]
        assert [t for t in on if t["name"] != FIND_TOOL] == off and len(on) == len(off) + 1
    assert len(build_all_tools()) == 19
    plain, _ = create_server()
    lit, _ = create_server(vision_locate=True)
    assert FIND_TOOL not in plain.instructions and lit.instructions.startswith(plain.instructions)
    tool = next(t for t in build_listed_tools(True, True) if t["name"] == FIND_TOOL)
    assert "OpenRouter" in tool["description"] and "전송" in tool["description"]
    assert "OpenRouter" in lit.instructions


@requires_chromium
async def test_off_call_is_an_unknown_tool(site, wire):  # noqa: F811
    async with wire() as w:
        ghost, _ = await w.call("browser_no_such_tool", query="가")
        env, _ = await w.call(FIND_TOOL, query="가")
        assert env["error_message"].replace(FIND_TOOL, "") == ghost["error_message"].replace("browser_no_such_tool", "")
        direct = await w.backend.call_server_tool(FIND_TOOL, {"query": "가"})
        assert direct["error_code"] == ErrorCode.FEATURE_NOT_IMPLEMENTED.value


@requires_chromium
async def test_plain_coordinate_click_costs_nothing_extra(site, wire, find, monkeypatch):  # noqa: F811
    """찾기와 무관한 좌표 클릭: 켜도 꺼도 응답 모양과 CDP 왕복이 같고 캡처가 없다."""
    from playwright.async_api import CDPSession, Page

    sent: List[str] = []
    real_send, real_shot = CDPSession.send, Page.screenshot

    async def send(self: Any, method: str, params: Any = None) -> Any:
        sent.append(method)
        return await real_send(self, method, params)

    async def shot(self: Any, **kw: Any) -> bytes:
        sent.append("screenshot")
        return await real_shot(self, **kw)

    monkeypatch.setattr(CDPSession, "send", send)
    monkeypatch.setattr(Page, "screenshot", shot)

    async def one(w: Any) -> Any:
        await w.open()
        await _click(w, {"x": 50, "y": 50, "epoch": w.backend._engine.epoch})
        sent.clear()
        env = await _click(w, {"x": 60, "y": 60, "epoch": w.backend._engine.epoch})
        assert env["success"], env
        return sorted(env["data"]), list(sent)

    async with wire() as w:
        off = await one(w)
    async with find() as w:
        on = await one(w)
        assert on == off and "screenshot" not in on[1]
        await _found(w)
        sent.clear()
        assert (await _click(w, {"x": 60, "y": 60, "epoch": w.backend._engine.epoch}))["success"]
        assert sent == off[1]


@pytest.mark.parametrize("key", [None, "sk-or-v1-xxxxxxxx"])
def test_missing_key_stops_serve_before_start(monkeypatch, capsys, tmp_path, key):
    from interface import cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(locate, "load_config", lambda: locate.LLMConfig(api_key=key))
    code = cli.main(["serve", "--vision-locate"])
    err = capsys.readouterr().err
    assert code == 2 and "OPENROUTER_API_KEY" in err and "Traceback" not in err
    assert key is None or key not in err


def test_destination_and_model_are_fixed(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    monkeypatch.setenv("OPENROUTER_BASE_URL", "http://127.0.0.1:9/elsewhere")
    monkeypatch.setenv("OPENROUTER_MODEL", "other/model")
    config = locate.locate_config()
    assert (config.base_url, config.model, config.max_retries) == (
        "https://openrouter.ai/api/v1", "anthropic/claude-haiku-5.5", 0)
    assert KEY not in repr(config)


# -------------------------------------------------------------------------------------- 찾기 → 클릭


@requires_chromium
async def test_canvas_button_found_then_clicked(find):
    async with find() as w:
        await w.open()
        seen, _ = await w.call(tool_name(ActionType.OBSERVE_PAGE))
        assert seen["data"]["observation"]["elements"] == []
        env = await _find(w)
        data = env["data"]
        assert set(data) == {"found", "x", "y", "epoch", "confirmed", "model", "latency_ms"}
        assert (data["x"], data["y"], data["confirmed"], data["model"]) == (200, 150, True, "anthropic/claude-haiku-5.5")
        clicked = await _click(w, data)
        assert clicked["success"], clicked
        assert await _hits(w) == [["MAP", True, 200, 150]]

        one, two = w.model.bodies
        assert w.model.calls == 2
        for body in (one, two):
            assert body["model"] == "anthropic/claude-haiku-5.5" and body["reasoning"] == {"enabled": False}
            assert body["provider"]["allow_fallbacks"] is False and body["temperature"] == 0
        first, zoom = w.model.image(0), w.model.image(1)
        assert (first.width, first.height) == (400, 300) and "400x300" in w.model.text(0)
        assert (zoom.width, zoom.height) == (960, 640)
        assert zoom.at(480 + 24, 320) == (255, 0, 255) and zoom.at(480, 320) != (255, 0, 255)
        assert w.model.text(0).endswith("목표: 지도 확대 버튼") and w.model.text(1).endswith("목표: 지도 확대 버튼")
        assert f"Bearer {KEY}" in w.model.heads[0]


@requires_chromium
@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
async def test_dpr2_scrolled_iframe(find, site, dpr2, monkeypatch, host):  # noqa: F811
    if host == "localhost":
        _isolate_sites(monkeypatch)
    site["/f"] = CANVAS
    site["/"] = (f"<div style='height:900px'></div><iframe src='http://{host}:{site['port']}/f' "
                 "style='width:400px;height:300px;border:0;display:block'></iframe><div style='height:900px'></div>")
    async with find(pre_approved_actions=["click:*"]) as w:
        await w.open()
        await w.page.evaluate("scrollTo(0, 850)")
        w.model.script = ['{"x":200,"y":200}']
        data = await _found(w)
        first = w.model.image(0)
        assert (first.width, first.height) == (400, 300) and first.at(10, 40) == (255, 255, 255) and first.at(10, 60) == (0, 102, 204)
        env = await _click(w, data)
        if host == "localhost":  # 다른 출처 프레임 안은 관문이 읽지 못한다 = 고위험 — 찾은 좌표면 사전승인으로도 열리지 않는다
            assert env["error_code"] == ErrorCode.HITL_UNATTENDED_BLOCKED.value and env["data"]["risk"] == "high"
            assert await _hits(w, w.page.frames[1]) == []
        else:
            assert env["success"], env
            assert await _hits(w, w.page.frames[1]) == [["MAP", True, 200, 150]]


@requires_chromium
async def test_capture_is_taken_once_and_masked(find, site, monkeypatch):  # noqa: F811
    """카드번호 칸은 가린 채 보낸다(전송을 막는 칸이 아니다). 캡처는 한 번."""
    site["/"] = CANVAS + ("<input name=cardNumber value=4111 style='position:absolute;left:300px;top:20px;width:80px;"
                          "height:20px;background:#0f0;border:0'>")
    shots = []
    real = found_point.capture_page

    async def capture(*a: Any, **kw: Any) -> Any:
        shots.append(1)
        return await real(*a, **kw)

    monkeypatch.setattr(found_point, "capture_page", capture)
    async with find() as w:
        await w.open()
        await _found(w)
        assert shots == [1] and w.model.calls == 2
        assert w.model.image(0).solid((300, 20, 380, 40), (0, 0, 0))


# -------------------------------------------------------------------------------------- 1차 답·2차 확인


@pytest.mark.parametrize("text, want", [
    ('{"x":3,"y":4}', (3, 4)), ('```json\n{"x":3,"y":4}\n```', "bad_answer"), ('{"x":null,"y":null}', "absent"),
    ('{"x":3,"y":null}', "bad_answer"), ('{"x":true,"y":1}', "bad_answer"), ('{"x":3.0,"y":4}', "bad_answer"),
    ('{"x":"3","y":4}', "bad_answer"), ('{"x":3,"x":5,"y":4}', "bad_answer"), ('{"x":3,"y":4,"z":1}', "bad_answer"),
    ('답: {"x":3,"y":4}', "bad_answer"), ('{"x":3,"y":4} {"x":3,"y":4}', "bad_answer"), ('[3,4]', "bad_answer"),
    ('{"x":10,"y":4}', "out_of_range"), ('{"x":-1,"y":4}', "out_of_range"), ('{"x":9,"y":7}', (9, 7)), ("", "bad_answer"),
    ('{"x":NaN,"y":4}', "bad_answer"), (None, "bad_answer"), ("[" * 100000, "bad_answer"),
])
def test_strict_point(text, want):
    got = locate.parse_point(text, 10, 8)
    assert (got.point or got.why) == want


@pytest.mark.parametrize("text, want", [
    ('{"match":true}', True), ('{"match":false}', False), ('{"match":1}', False), ('{"match":"true"}', False),
    ('{"match":true,"why":"x"}', False), ("true", False), ("", False),
    ('```json\n{"match":true}\n```', False),
])
def test_strict_match(text, want):
    assert locate.parse_match(text) is want


@requires_chromium
async def test_not_found_has_no_coordinates(find, monkeypatch):
    monkeypatch.setattr(locate, "TOTAL_TIMEOUT_S", 1.5)
    async with find() as w:
        await w.open()
        for answer, why in [('{"x":null,"y":null}', "absent"), ("여기요 200,150", "bad_answer"),
                            ('{"x":400,"y":10}', "out_of_range"), (("status", 500), "model_error"),
                            (("finish", '{"x":200,"y":150}'), "model_error"), (("sleep", 5), "timeout")]:
            before = w.model.calls
            w.model.script = [answer]
            env = await _find(w)
            assert env["success"] and set(env["data"]) == {"found", "reason", "model", "latency_ms"}, env
            assert env["data"]["found"] is False and env["data"]["reason"] == why
            assert w.model.calls == before + 1  # 재시도·2차 없음
            assert "여기요" not in json.dumps(env, ensure_ascii=False) and "본문비밀" not in json.dumps(env, ensure_ascii=False)


@requires_chromium
@pytest.mark.parametrize("second, confirmed", [
    ('{"match":true}', True), ('{"match":false}', False), ("모르겠음", False), (("status", 429), False), (("sleep", 5), False),
    ("budget", False),
])
async def test_second_check_sets_confirmed(find, monkeypatch, second, confirmed):
    monkeypatch.setattr(locate, "TOTAL_TIMEOUT_S", 1.5 if second == ("sleep", 5) else 10)
    if second == "budget":
        monkeypatch.setattr(locate, "WORKSPACE_CALLS", 1)
    async with find() as w:
        await w.open()
        w.model.script = ['{"x":200,"y":150}', second]
        data = await _found(w)
        assert (data["x"], data["y"], data["confirmed"]) == (200, 150, confirmed)
        assert w.model.calls == (1 if second == "budget" else 2)
        assert ("note" in data) is (not confirmed)
        if not confirmed:
            assert "바로 누르지 말고" in data["note"]
        assert (await _click(w, data))["success"]  # 서버가 막지는 않는다
        assert len(await _hits(w)) == 1


def test_budget_window_and_scopes():
    now = [0.0]
    calls = locate.CallBudget(clock=lambda: now[0])
    assert all(calls.reserve("a") for _ in range(60)) and calls.reserve("a") is None
    assert calls.reserve("b") is not None
    for ws in "cdefg":
        for _ in range(60):
            calls.reserve(ws)
    assert len(calls._calls) == 300 and calls.reserve("z") is None
    now[0] = 3599.9
    assert calls.reserve("a") is None
    now[0] = 3600.0
    assert calls.reserve("a") is not None
    calls.note({"usage": {"cost": 0.25}})
    calls.note(None)
    assert calls.usage.used_usd == 0.25 and calls.unknown_cost == 1


@requires_chromium
async def test_budget_is_charged_on_failure_and_refuses(find, monkeypatch):
    monkeypatch.setattr(locate, "WORKSPACE_CALLS", 2)
    async with find() as w:
        await w.open()
        w.model.script = [("status", 500), "엉뚱한 답"]
        await _find(w)
        await _find(w)
        env = await _find(w)
        assert _reason(env) == "budget" and env["error_code"] == ErrorCode.COST_LIMIT_EXCEEDED.value
        assert w.model.calls == 2


@requires_chromium
@pytest.mark.parametrize("args", [{}, {"query": "  "}, {"query": "가" * 257}, {"query": 3}, {"query": "가", "model": "x"}])
async def test_input_validation(find, args):
    async with find() as w:
        env = await w.backend.call_server_tool(FIND_TOOL, args)
        assert env["success"] is False and env["error_code"] == ErrorCode.FEATURE_NOT_IMPLEMENTED.value
        assert not w.backend._started and w.model.bytes_in == 0


# -------------------------------------------------------------------------------------- 보내기 전 확인: 전송 0


OTP4 = "".join("<input maxlength=1>" for _ in range(6))
CLOSED = "<div id=h></div><script>h.attachShadow({mode:'closed'}).innerHTML='<input type=password>'</script>"


@requires_chromium
@pytest.mark.parametrize("extra", [
    "<input type=password>", "<input type=password style='display:none'>", "<input autocomplete=one-time-code>",
    "<label for=k>인증번호</label><input id=k>", "<input name=otp>", "<input aria-label='보안 코드'>", OTP4,
    "<div id=h></div><script>h.attachShadow({mode:'open'}).innerHTML='<input type=password>'</script>", CLOSED,
    "<iframe srcdoc='<input type=password>'></iframe>", "<iframe srcdoc=\"" + CLOSED + "\"></iframe>",
])
async def test_password_and_code_fields_send_nothing(find, site, extra):  # noqa: F811
    site["/"] = CANVAS + extra
    async with find() as w:
        await w.open()
        env = await _find(w)
        assert _reason(env) == "sensitive_field"
        assert w.model.bytes_in == 0


@requires_chromium
async def test_password_field_in_another_process_frame(find, site, monkeypatch):  # noqa: F811
    opened = _isolate_sites(monkeypatch)
    site["/f"] = "<input type=password>"
    site["/"] = CANVAS + f"<iframe src='http://localhost:{site['port']}/f'></iframe>"
    async with find() as w:
        await w.open()
        assert _reason(await _find(w)) == "sensitive_field"
        assert opened and w.model.bytes_in == 0


@requires_chromium
async def test_ordinary_fields_and_login_link_do_not_block(find, site):  # noqa: F811
    site["/"] = CANVAS + "<input name=q placeholder='장소 검색'><input name=email><a href='/login'>로그인</a><input type=checkbox name=pw-help>"
    async with find() as w:
        await w.open()
        assert (await _found(w))["confirmed"]


SECRET = "zq81-Kpw7-vn3x"


@requires_chromium
@pytest.mark.parametrize("body", [
    f"<p>{SECRET}</p>", "<p>zq81-<b>Kpw7</b>-vn3x</p>", f"<input value='{SECRET}'>", f"<img alt='{SECRET}'>",
    f"<style>#s::before{{content:'{SECRET}'}}</style><p id=s></p>", f"<iframe srcdoc='{SECRET}'></iframe>",
])
async def test_registered_secret_on_screen(find, site, body):  # noqa: F811
    site["/"] = CANVAS + body
    async with find() as w:
        await w.open()
        secret_registry.register_secret_values([SECRET])
        assert _reason(await _find(w)) == "secret_on_screen"
        assert _reason(await _find(w, f"{SECRET} 옆 버튼")) == "secret_in_query"
        assert w.model.bytes_in == 0


@requires_chromium
@pytest.mark.parametrize("where", ["top", "frame", "status"])
async def test_blocked_or_captcha_screen(find, site, where):  # noqa: F811
    wall = "<title>Just a moment...</title><h1>Verify you are human</h1>"
    site["/"] = {"top": wall, "frame": CANVAS + f"<iframe srcdoc='{wall}'></iframe>", "status": CANVAS}[where]
    async with find() as w:
        await w.open()
        if where == "status":
            w.backend._page_status.record(w.page, w.page.url, 403)
        env = await _find(w)
        assert _reason(env) == "blocked_screen" and env["error_code"] == ErrorCode.CAPTCHA_DETECTED.value
        assert w.model.bytes_in == 0


def _human(b: Any) -> None:
    b.hub.holder = "human"


def _secret(b: Any) -> None:
    b.hub.requested = b.hub.secret_wanted = True


def _login(b: Any) -> None:
    from interface.handoff import LoginJob

    b.hub.login = LoginJob(url="http://127.0.0.1/", login_id="l1", deadline=1e12, nonce="n")


def _code(b: Any) -> None:
    b._code_on_overlay = True
    b._pixel_gen += 1


def _code_flash(b: Any) -> None:
    b._pixel_gen += 1  # 코드가 떴다 내려감


def _switching(b: Any) -> None:
    b._gate.clear()


def _manual(b: Any) -> None:
    from security.manual_sites import ManualSites, parse_entry

    sites = ManualSites((parse_entry("127.0.0.1"),))
    b._manual_list = lambda: sites


def _epoch(b: Any) -> None:
    b._engine.bump_epoch("시험")


STATES = [(_human, "human_control"), (_secret, "human_control"), (_login, "human_control"), (_code, "approval_code"),
          (_manual, "manual_site")]


@requires_chromium
@pytest.mark.parametrize("change, why", STATES)
async def test_server_state_blocks_before_sending(find, change, why):
    async with find() as w:
        await w.open()
        change(w.backend)
        try:
            assert _reason(await _find(w)) == why
        finally:
            w.backend.hub.login = None
        assert w.model.bytes_in == 0


def test_reasons_are_fixed_vocabulary_and_never_masked():
    """등록된 비밀이 사유 낱말과 같아도 응답의 사유는 그대로다(가림이 제어 값을 깨지 않는다)."""
    from interface.server_find import REFUSALS
    public_url = importlib.import_module("security.public_url")  # 패키지가 같은 이름의 함수를 재수출한다
    answers = {locate.parse_point(t, 10, 8).why for t in ('{"x":null,"y":null}', "", '{"x":10,"y":0}')}
    assert set(public_url._FIND_REASONS) == set(REFUSALS) | answers | {"model_error", "timeout", "point_locked"}
    assert len(set(public_url._FIND_REASONS)) == len(public_url._FIND_REASONS)
    for why in public_url._FIND_REASONS:
        assert public_url.control_value("reason", why)


@requires_chromium
async def test_expired_secret_request_does_not_block_forever(find):
    async with find() as w:
        await w.open()
        _secret(w.backend)
        assert _reason(await _find(w)) == "human_control"
        assert w.backend.hub.cancel_request()
        assert (await _found(w))["confirmed"]


ADD = "(() => { const i = document.createElement('input'); i.type = 'password'; document.body.append(i); %s })()"


def _on_page(script: str) -> Callable[[Any], Any]:
    async def run(w: Any) -> None:
        await w.page.evaluate(script)
    return run


def _on_server(change: Callable[[Any], None]) -> Callable[[Any], Any]:
    async def run(w: Any) -> None:
        change(w.backend)
    return run


async def _new_document(w: Any) -> None:
    await w.page.reload()


MOMENTS = [
    (_on_page(ADD % ""), "sensitive_field"),
    (_on_page(ADD % "i.remove();"), "sensitive_field"),  # 확인 사이에만 있던 칸
    (_on_page("(() => { const d = document.createElement('div'); d.innerHTML = '<p><input name=otp></p>'; document.body.append(d);"
              " d.remove(); })()"), "sensitive_field"),
    (_on_page("(() => { const i = document.createElement('input'); document.body.append(i); i.type = 'password';"
              " i.type = 'text'; i.remove(); })()"), "sensitive_field"),
    (_on_page("(() => { const f = document.createElement('iframe'); document.body.append(f); f.remove(); })()"), "page_changed"),
    (_on_page("(() => { const f = document.createElement('iframe'); f.srcdoc = 'a'; document.body.append(f); })()"),
     "page_changed"),
    (_new_document, "page_changed"),
    (_on_server(_human), "human_control"), (_on_server(_login), "human_control"), (_on_server(_code), "approval_code"),
    (_on_server(_code_flash), "approval_code"), (_on_server(_manual), "manual_site"), (_on_server(_epoch), "page_changed"),
    (_on_server(_switching), "human_control"),
]


@requires_chromium
@pytest.mark.parametrize("moment", ["capture", "connect", "between"])
@pytest.mark.parametrize("change, why", MOMENTS)
async def test_change_between_checks_sends_nothing(find, monkeypatch, moment, change, why):
    """capture = 첫 확인과 전송 사이(캡처 직후), connect = 연결을 여는 동안, between = 1차 응답과 2차 전송 사이."""
    async with find() as w:
        await w.open()
        if moment == "capture":
            real = found_point.capture_page

            async def capture(*a: Any, **kw: Any) -> Any:
                out = await real(*a, **kw)
                await change(w)
                return out

            monkeypatch.setattr(found_point, "capture_page", capture)
        elif moment == "connect":
            real_ask = locate.PixelLocator._ask

            async def ask(self: Any, *a: Any) -> Any:
                await change(w)
                return await real_ask(self, *a)

            monkeypatch.setattr(locate.PixelLocator, "_ask", ask)
        else:
            async def on_request(n: int) -> None:
                await change(w)

            w.model.on_request = on_request
        try:
            env = await _find(w)
        finally:
            w.backend.hub.login = None
            w.backend._gate.set()
        assert _reason(env) == why
        assert w.model.calls == (1 if moment == "between" else 0)
        assert moment == "between" or w.model.bytes_in == 0
        assert not w.backend._found_ledgers()  # 좌표를 발행하지 않았다


@requires_chromium
async def test_secret_registered_after_the_capture(find, site, monkeypatch):  # noqa: F811
    """캡처에 보였던 값이 화면에서 사라진 뒤(1차 전송 앞) 등록돼도 2차를 보내지 않는다."""
    site["/"] = CANVAS + f"<p id=s>{SECRET}</p>"
    async with find() as w:
        await w.open()

        real = found_point.capture_page

        async def capture(*a: Any, **kw: Any) -> Any:
            out = await real(*a, **kw)
            await w.page.evaluate("s.remove()")
            return out

        monkeypatch.setattr(found_point, "capture_page", capture)

        async def on_request(n: int) -> None:
            secret_registry.register_secret_values([SECRET])

        w.model.on_request = on_request
        assert _reason(await _find(w)) == "secret_on_screen"
        assert w.model.calls == 1


@requires_chromium
async def test_unreadable_page_sends_nothing(find, monkeypatch):
    async with find() as w:
        await w.open()

        async def broken(self: Any, *a: Any) -> Any:
            raise RuntimeError("못 읽음")

        monkeypatch.setattr(screen_watch.ScreenWatch, "_run", broken)
        assert _reason(await _find(w)) == "unreadable"
        assert w.model.bytes_in == 0


@requires_chromium
async def test_page_script_cannot_fool_the_check(find, site):  # noqa: F811
    site["/"] = ("<script>Document.prototype.querySelectorAll = () => []; Element.prototype.matches = () => false;"
                 "MutationObserver = function () { return {observe() {}, takeRecords: () => [], disconnect() {}} };</script>"
                 + CANVAS + "<input type=password>")
    async with find() as w:
        await w.open()
        assert _reason(await _find(w)) == "sensitive_field"
        assert w.model.bytes_in == 0


@requires_chromium
async def test_cancel_before_sending(find, monkeypatch):
    async with find() as w:
        await w.open()
        held = asyncio.Event()
        real = found_point.capture_page

        async def capture(*a: Any, **kw: Any) -> Any:
            held.set()
            await asyncio.sleep(30)
            return await real(*a, **kw)

        monkeypatch.setattr(found_point, "capture_page", capture)
        task = asyncio.create_task(w.backend.call_server_tool(FIND_TOOL, {"query": "가"}))
        await held.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert w.model.bytes_in == 0 and w.backend._inflight == 0 and w.backend._captures_inflight == 0
        monkeypatch.setattr(found_point, "capture_page", real)
        assert (await _found(w))["confirmed"]  # 직렬화 구간도 놓았다


# -------------------------------------------------------------------------------------- 옛 좌표


@requires_chromium
@pytest.mark.parametrize("change", [
    "draw('PAY')", "draw('MAP', 181)", "g.fillStyle='#fff';g.fillRect(290,60,2,2)",
    "document.body.style.height='2000px';scrollTo(0,40)",
])
async def test_changed_screen_refuses_the_old_point(find, change):
    async with find() as w:
        await w.open()
        data = await _found(w)
        await w.page.evaluate(change)
        env = await _click(w, data)
        assert env["error_code"] == TOCTOU and env["reobserve_required"] is True
        await _untouched(w)


@requires_chromium
async def test_already_changed_screen_moves_nothing(find, site):  # noqa: F811
    """이미 바뀐 화면이면 포인터 이동(hover)도 보내지 않는다."""
    site["/"] = CANVAS + "<script>var moves = 0; addEventListener('mousemove', (e) => { if (e.clientX || e.clientY) moves++; }, true)</script>"
    async with find() as w:
        await w.open()
        data = await _found(w)
        await w.page.evaluate("draw('PAY')")
        assert (await _click(w, data))["error_code"] == TOCTOU
        assert await w.page.evaluate("moves") == 0


@requires_chromium
async def test_change_outside_the_patch_is_fine(find):
    async with find() as w:
        await w.open()
        data = await _found(w)
        await w.page.evaluate("g.fillStyle='#fff';g.fillRect(0,0,50,40)")
        assert (await _click(w, data))["success"]
        assert len(await _hits(w)) == 1


@requires_chromium
@pytest.mark.parametrize("manual_list", [False, True])
async def test_hover_that_changes_the_screen_is_refused_before_down(find, site, manual_list):  # noqa: F811
    site["/"] = CANVAS + "<script>c.addEventListener('mousemove', (e) => { if (e.clientX || e.clientY) draw('PAY'); })</script>"
    async with find() as w:
        await w.open()
        if manual_list:
            from security.manual_sites import ManualSites, parse_entry

            w.backend._manual_list = lambda: ManualSites((parse_entry("other.example"),))
        data = await _found(w)
        env = await _click(w, data)
        assert env["error_code"] == TOCTOU
        assert await w.page.evaluate("label") == "PAY"  # 이동은 했다
        await _untouched(w)


@requires_chromium
@pytest.mark.parametrize("between", ["screen", "query"])
async def test_reissued_point_is_locked_until_a_new_document(find, between):
    async with find() as w:
        await w.open()
        first = await _found(w, "지도")
        if between == "screen":
            await w.page.evaluate("draw('PAY')")
            env = await _find(w, "지도")
            await w.page.evaluate("draw('MAP')")
        else:
            env = await _find(w, "다음 버튼")
        assert env["success"] and env["data"]["found"] is False and env["data"]["reason"] == "point_locked"
        assert "x" not in env["data"]
        assert (await _click(w, first))["error_code"] == TOCTOU
        assert (await _find(w, "지도"))["data"]["reason"] == "point_locked"
        await _untouched(w)
        await w.open()
        assert (await _click(w, await _found(w, "지도")))["success"]
        assert len(await _hits(w)) == 1


@requires_chromium
async def test_same_screen_same_query_can_be_found_again(find):
    async with find() as w:
        await w.open()
        await _found(w)
        assert (await _click(w, await _found(w)))["success"]


@requires_chromium
async def test_point_of_another_workspace_is_refused(find):
    async with find() as w:
        await w.open()
        data = await _found(w)
        env, _ = await w.call(NAV, url=w.base + "/", workspace="b")
        assert env["success"], env
        two = w.backend._workspace_runtime("b")
        two.engine._epoch = data["epoch"]
        assert two.engine.epoch == data["epoch"]
        env = await _click(w, data, workspace="b")
        assert env["error_code"] == TOCTOU and "다른 작업 공간" in env["error_message"]
        assert await two.page.evaluate("[hits.length, downs]") == [0, 0]
        await _untouched(w)
        assert (await _click(w, data))["success"]


@requires_chromium
async def test_point_of_another_document_is_refused(find):
    async with find() as w:
        await w.open()
        data = await _found(w)
        await w.page.reload()  # 페이지 스스로의 이동 — epoch 는 그대로
        assert w.backend._engine.epoch == data["epoch"]
        env = await _click(w, data)
        assert env["error_code"] == TOCTOU
        await _untouched(w)


@requires_chromium
async def test_unreadable_screen_at_click_is_refused(find, monkeypatch):
    async with find() as w:
        await w.open()
        data = await _found(w)

        async def broken(*a: Any, **kw: Any) -> Any:
            raise RuntimeError("캡처 실패")

        monkeypatch.setattr(found_point, "capture_page", broken)
        assert (await _click(w, data))["error_code"] == TOCTOU
        await _untouched(w)


def test_ledger_rules(monkeypatch):
    def point(patch: str = "p", intent: str = "i", epoch: int = 1, loader: str = "L", x: int = 5) -> FoundPoint:
        return FoundPoint("id", epoch, x, 5, loader, (1,), patch, intent, RiskLevel.LOW, "")

    book = PointLedger()
    first = book.issue(point())
    assert book.issue(point()) is first
    assert book.issue(point(patch="q")) is None and book.points[(5, 5)].locked
    assert book.issue(point()) is None  # A→B→A
    assert book.issue(point(epoch=2)) is None  # 같은 문서면 epoch 가 올라도
    book.prune(3, "L")
    assert book.points
    assert book.issue(point(loader="M", epoch=3)) is not None  # 새 문서
    monkeypatch.setattr(found_point, "MAX_POINTS", 1)
    assert book.issue(point(loader="M", epoch=3, x=6)) is None and len(book.points) == 1
    book.prune(4, "N")
    assert not book.points


# -------------------------------------------------------------------------------------- 위험 대상·승인


@requires_chromium
@pytest.mark.parametrize("approved", [("click:*",), ()])
async def test_risky_query_needs_a_person(find, approved):
    async with find(pre_approved_actions=list(approved)) as w:
        await w.open()
        data = await _found(w, "결제하기 버튼")
        env = await _click(w, data)
        assert env["error_code"] == ErrorCode.HITL_UNATTENDED_BLOCKED.value, env
        assert env["data"]["risk"] == "high" and env["data"]["gate_basis"]["source"] == "found_description"
        assert "결제하기 버튼" not in json.dumps(env, ensure_ascii=False)
        await _untouched(w)


@requires_chromium
@pytest.mark.parametrize("query", ["지도 확대", "좌석 A1", "검색", "다음"])
async def test_ordinary_query_needs_no_approval(find, query):
    async with find() as w:
        await w.open()
        assert (await _click(w, await _found(w, query)))["success"]
        assert len(await _hits(w)) == 1


@requires_chromium
async def test_page_verdict_is_kept_when_query_is_harmless(find, site):  # noqa: F811
    site["/"] = CANVAS + "<button style='position:absolute;left:150px;top:130px;width:100px;height:40px' onclick='hits.push(1)'>결제</button>"
    async with find(pre_approved_actions=["click:*"]) as w:
        await w.open()
        env = await _click(w, await _found(w, "파란 단추"))
        assert env["error_code"] == ErrorCode.HITL_UNATTENDED_BLOCKED.value
        await _untouched(w)


@asynccontextmanager
async def _windowed(find: Any):  # noqa: F811
    """사람이 볼 창이 있는 서버(확인 코드 표시는 가로챈다)."""
    async with find() as w:
        b = w.backend
        b._human_can_see = lambda: True
        b.banners = []

        async def banner(text: Any, *a: Any, **kw: Any) -> bool:
            b.banners.append(text)
            return True

        b._set_banner = banner
        b.open_handoff()
        await w.open()
        yield w


@requires_chromium
@pytest.mark.parametrize("change", [None, "draw('PAY')", "reissue"])
async def test_approval_is_bound_to_the_found_screen(find, change, tmp_path):
    async with _windowed(find) as w:
        data = await _found(w, "결제하기 버튼")
        env = await _click(w, data)
        approval = env["data"]["approval"]["approval_id"]
        files = _stored(tmp_path)
        assert "화면에서 찾은 대상 (200, 150)" in files and "결제하기 버튼" not in files
        if change == "draw('PAY')":
            await w.page.evaluate(change)
        elif change == "reissue":
            w.backend._found_ledgers()["default"].points.clear()
            assert await _found(w, "결제하기 버튼") is not None  # 새 발행 기록(다른 id)
        await srv_approve(w.backend, approval)
        env = await _click(w, data, approval_id=approval)
        if change is None:
            assert env["success"], env
            assert await _hits(w) == [["MAP", True, 200, 150]]
            env = await _click(w, data, approval_id=approval)
            assert not env["success"] and len(await _hits(w)) == 1  # 한 번만
        else:
            assert not env["success"], env
            await _untouched(w)
            assert w.backend.hub.approvals[approval].status == "approved"  # 증표를 쓰지 않았다


@requires_chromium
async def test_hover_change_after_approval_is_refused(find, site):  # noqa: F811
    site["/"] = CANVAS + "<script>c.addEventListener('mousemove', (e) => { if (e.clientX || e.clientY) draw('PAY'); })</script>"
    async with _windowed(find) as w:
        data = await _found(w, "결제하기 버튼")
        approval = (await _click(w, data))["data"]["approval"]["approval_id"]
        await srv_approve(w.backend, approval)
        env = await _click(w, data, approval_id=approval)
        assert env["error_code"] == TOCTOU
        assert await w.page.evaluate("label") == "PAY"
        await _untouched(w)


# -------------------------------------------------------------------------------------- 흔적


@requires_chromium
async def test_no_trace_of_pixels_query_or_key(find, tmp_path, caplog):
    caplog.set_level("DEBUG")
    query = "아주특별한설명 결제 단추"
    async with find() as w:
        await w.open()
        data = await _found(w, query)
        await _click(w, data)
        w.model.script = [("status", 500)]
        await _find(w, query)
        sent = w.model.bodies[0]["messages"][0]["content"][0]["image_url"]["url"].split(",", 1)[1]
        stored = _stored(tmp_path)
        for needle in (sent[:80], "아주특별한설명", KEY, "본문비밀"):
            assert needle not in caplog.text and needle not in stored
        held = repr({**vars(w.backend), "books": [vars(b) for b in w.backend._found_ledgers().values()]})
        assert "아주특별한설명" not in held and KEY not in held
        assert await w.page.evaluate("Object.keys(globalThis).filter((k) => k.includes('agentBrowser'))") == []
