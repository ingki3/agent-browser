"""WS-103 (#317) — 비밀값은 실제 입력 노드가 속한 문서의 실효 출처가 허용일 때만 입력한다 (브라우저 시험 행렬).

로컬 루프백 서버 두 개(A·B, 임의 포트)와 Playwright route 로 흉내 낸 https 출처만 쓴다. 값은 합성 canary 다.
판정 오라클 두 가지:
  - 입력 칸의 DOM 값(입력 문서에서 직접 읽음)
  - 입력 칸이 입력 이벤트마다 자기 출처 서버로 보내는 값(/seen) — B(허용 아님)는 어떤 값도 받으면 안 된다.
모든 응답 봉투·로그·레시피·장부(프로필 폴더)에 canary 원문이 0 이어야 한다.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
from unittest.mock import patch

import pytest

from interface import cli
from interface import mcp_server as mcp
from interface.mcp_server import BrowserMCPServer
from interface.server_envelope import envelope_json
from security.credentials import BoundSecrets, Credential, CredentialError
from security.secrets import SecretStore
from test_run_cli import requires_chromium

SYN = "Synth103CanaryValue"
KEY = "LOGIN_PASSWORD"
REFUSE_CODE = "E_ELEMENT_NOT_INTERACTABLE"

FIELD = ("<!doctype html><meta charset=utf-8><title>f</title>"
         "<input id='pw' type='password' aria-label='Password' "
         "oninput=\"fetch('/seen?v='+encodeURIComponent(this.value)).catch(()=>{})\">")


class _Handler(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *args):
        pass

    def _reply(self, code, body, headers=()):
        raw = body.encode()
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Type", "text/plain" if self.path == "/robots.txt" else "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parts = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        port = self.server.server_port
        if parts.path == "/seen":
            _Handler.seen.append((port, q.get("v", "")))
            return self._reply(204, "")
        if parts.path == "/robots.txt":
            return self._reply(200, "User-agent: *\nAllow: /\n")
        if parts.path == "/redirect":
            return self._reply(302, "", [("Location", q["to"])])
        page = {
            "/field": FIELD,
            "/plain": FIELD.replace("oninput", "data-off"),  # 값을 어디에도 보내지 않는 칸(브라우저 캐시에도 남지 않게)
            "/frame": f"<!doctype html><iframe id='child' src='{html.escape(q.get('to', ''), quote=True)}'></iframe>",
            "/inline": f"<!doctype html><iframe id='child' srcdoc=\"{html.escape(FIELD, quote=True)}\"></iframe>",
            "/sandbox": ("<!doctype html><iframe id='child' sandbox='allow-scripts' "
                         f"srcdoc=\"{html.escape(FIELD, quote=True)}\"></iframe>"),
            "/data": f"<!doctype html><iframe id='child' src=\"data:text/html,{quote(FIELD)}\"></iframe>",
            "/blank": ("<!doctype html><iframe id='child'></iframe><script>"
                       "document.getElementById('child').contentDocument.body.innerHTML = "
                       + json.dumps(FIELD.split("<title>f</title>")[1]) + ";</script>"),
        }.get(parts.path)
        if page is None:
            return self._reply(404, "")
        return self._reply(200, page)


@contextmanager
def two_sites():
    servers = []
    try:
        for _ in range(2):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            servers.append((httpd, t))
        _Handler.seen.clear()
        yield tuple(f"http://127.0.0.1:{h.server_port}" for h, _ in servers)
    finally:
        for httpd, t in servers:
            httpd.shutdown()
            t.join()
            httpd.server_close()


def port_of(origin):
    return int(origin.rsplit(":", 1)[1])


def seen_at(origin):
    return [v for p, v in _Handler.seen if p == port_of(origin)]


def bound_for(origin):
    return BoundSecrets(Credential(domain="127.0.0.1", username="synthetic-user", password=SYN, origins=(origin,)))


async def server_for(store, **kw):
    kw.setdefault("recipes", False)
    return BrowserMCPServer(nav_settle=False, headless_retry=False, secrets=store, **kw)


async def nav(srv, url, ws=None):
    r = await srv.call_tool("browser_navigate", {"url": url, **({"workspace": ws} if ws else {})})
    assert r.success, r.error_message
    return r


async def type_secret(srv, ws=None, **extra):
    w = {"workspace": ws} if ws else {}
    obs = await srv.call_tool("browser_observe_page", dict(w))
    assert obs.success, obs.error_message
    el = next(e for e in obs.data["observation"]["elements"] if e["name"] == "Password")
    return await srv.call_tool("browser_type_text", {"element_id": el["element_id"], "text": KEY,
                                                     "epoch": obs.data["observation"]["snapshot_epoch"], **w, **extra})


async def field_value(srv):
    return await srv._dispatcher.ctx.page.locator("#pw").input_value()  # noqa: SLF001 — 입력 문서에서 직접


def assert_refused(result, partial=False):
    wire = envelope_json(result)
    assert result.success is False, wire
    assert str(getattr(result.error_code, "value", result.error_code)) == REFUSE_CODE, wire
    assert result.retry_safe is False
    assert result.data.get("secret_resolved") is False
    assert bool(result.reobserve_required) is partial
    assert SYN not in wire
    assert "도메인" in (result.error_message or "")


def assert_typed(result):
    wire = envelope_json(result)
    assert result.success, wire
    assert result.data.get("secret_resolved") is True
    assert SYN not in wire


async def settle(ms=300):
    await asyncio.sleep(ms / 1000)


@pytest.fixture(autouse=True)
def _no_leak_in_logs(caplog):
    caplog.set_level(logging.DEBUG)
    yield
    assert SYN not in caplog.text


# -- 기대 = 입력 ---------------------------------------------------------------------------------------------


@requires_chromium
async def test_explicit_http_other_port_origin_types():
    with two_sites() as (a, b):
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + "/field")
            assert_typed(await type_secret(srv))
            assert await field_value(srv) == SYN
            await settle()
            assert SYN in seen_at(a) and seen_at(b) == []


@requires_chromium
@pytest.mark.parametrize("page", ["/inline", "/blank"])
async def test_srcdoc_and_blank_inherit_allowed_parent(page):
    with two_sites() as (a, b):
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + page)
            assert (await srv.call_tool("browser_switch_frame", {"frame_selector": "#child"})).success
            assert_typed(await type_secret(srv))
            assert await field_value(srv) == SYN


@requires_chromium
async def test_oopif_allowed_frame_in_other_site_top_types(monkeypatch):
    """판정 단위는 입력 노드의 문서 — 허용 아닌 최상위(localhost:B) 안의 허용 출처 iframe(127.0.0.1:A, 별도 프로세스)."""
    _site_per_process(monkeypatch)
    with two_sites() as (a, b):
        top_b = b.replace("127.0.0.1", "localhost")
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, top_b + "/frame?to=" + quote(a + "/field", safe=""))
            assert (await srv.call_tool("browser_switch_frame", {"frame_selector": "#child"})).success
            assert (await srv._dispatcher._select_frame_world())[2] is True  # noqa: SLF001 — 실제 OOPIF
            assert_typed(await type_secret(srv))
            assert await field_value(srv) == SYN


# -- 기대 = 거부 ---------------------------------------------------------------------------------------------


@requires_chromium
async def test_same_host_other_port_refused():
    with two_sites() as (a, b):
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, b + "/field")
            assert_refused(await type_secret(srv))
            assert await field_value(srv) == ""
            await settle()
            assert seen_at(b) == []


@requires_chromium
async def test_other_port_iframe_refused_even_when_top_allowed():
    with two_sites() as (a, b):
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + "/frame?to=" + quote(b + "/field", safe=""))
            assert (await srv.call_tool("browser_switch_frame", {"frame_selector": "#child"})).success
            assert_refused(await type_secret(srv))
            assert await field_value(srv) == ""
            await settle()
            assert seen_at(b) == []


@requires_chromium
async def test_redirect_302_to_other_port_refused():
    with two_sites() as (a, b):
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + "/redirect?to=" + quote(b + "/field", safe=""))
            assert srv._dispatcher.ctx.page.url.startswith(b)  # noqa: SLF001 — 최종 문서는 B
            assert_refused(await type_secret(srv))
            assert await field_value(srv) == ""


def _site_per_process(monkeypatch):
    import browser.core as core

    orig = core.BrowserCore._launch_kwargs

    def launch_kwargs(self):  # noqa: ANN001, ANN202
        kw = orig(self)
        kw["args"] = list(kw.get("args") or []) + ["--site-per-process"]
        return kw

    monkeypatch.setattr(core.BrowserCore, "_launch_kwargs", launch_kwargs)


@requires_chromium
async def test_oopif_other_origin_refused(monkeypatch):
    _site_per_process(monkeypatch)
    with two_sites() as (a, b):
        other = b.replace("127.0.0.1", "localhost")
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + "/frame?to=" + quote(other + "/field", safe=""))
            assert (await srv.call_tool("browser_switch_frame", {"frame_selector": "#child"})).success
            assert (await srv._dispatcher._select_frame_world())[2] is True  # noqa: SLF001 — 실제 OOPIF
            assert_refused(await type_secret(srv))
            assert await field_value(srv) == ""
            await settle()
            assert seen_at(b) == []


@requires_chromium
@pytest.mark.parametrize("page", ["/inline", "/blank"])
async def test_srcdoc_and_blank_inherit_disallowed_parent(page):
    with two_sites() as (a, b):
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, b + page)
            assert (await srv.call_tool("browser_switch_frame", {"frame_selector": "#child"})).success
            assert_refused(await type_secret(srv))
            assert await field_value(srv) == ""


@requires_chromium
@pytest.mark.parametrize("page", ["/data", "/sandbox"])
async def test_opaque_documents_refused_even_inside_allowed_parent(page):
    with two_sites() as (a, b):
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + page)
            assert (await srv.call_tool("browser_switch_frame", {"frame_selector": "#child"})).success
            assert_refused(await type_secret(srv))
            assert await field_value(srv) == ""


@requires_chromium
async def test_new_tab_other_origin_refused():
    with two_sites() as (a, b):
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + "/field")
            created = await srv.call_tool("browser_tab_control", {"command": "create", "url": b + "/field"})
            assert created.success, created.error_message
            assert_refused(await type_secret(srv))
            assert await field_value(srv) == ""
            await settle()
            assert seen_at(b) == []


@requires_chromium
async def test_document_replaced_just_before_input_refused(monkeypatch):
    """결속(판정) 뒤 첫 입력 전에 입력 문서가 다른 출처로 바뀐다 — 그 노드는 사라졌고 새 문서에는 보내지 않는다."""
    from actions.dispatcher import ActionDispatcher

    orig = ActionDispatcher._mark_sensitive_input
    with two_sites() as (a, b):
        calls = []

        async def swap(self, *args, **kw):  # 결속 직후·첫 부작용 전(민감 칸 표시 자리)
            calls.append(1)
            if len(calls) == 1:
                await self.ctx.page.goto(b + "/field")
            return await orig(self, *args, **kw)

        monkeypatch.setattr(ActionDispatcher, "_mark_sensitive_input", swap)
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + "/field")
            assert_refused(await type_secret(srv))
            assert calls, "교체 훅이 불리지 않았다(측정 조건)"
            assert srv._dispatcher.ctx.page.url.startswith(b)  # noqa: SLF001
            assert await field_value(srv) == ""
            await settle()
            assert seen_at(b) == []


@requires_chromium
async def test_node_swapped_mid_input_aborts_with_reobserve(monkeypatch):
    """clear 뒤(입력 호출 하나가 이미 나감) 입력 칸 노드가 다른 출처 문서로 바뀐다 — 미입력으로 단정하지 않는 중단 모양."""
    from actions.dispatcher import ActionDispatcher

    orig = ActionDispatcher._mark_sensitive_input
    with two_sites() as (a, b):
        calls = []

        async def swap(self, *args, **kw):
            calls.append(1)
            if len(calls) == 2:  # clear(fill("")) 뒤
                await self.ctx.page.goto(b + "/field")
            return await orig(self, *args, **kw)

        monkeypatch.setattr(ActionDispatcher, "_mark_sensitive_input", swap)
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + "/field")
            assert_refused(await type_secret(srv), partial=True)
            assert len(calls) >= 2
            assert await field_value(srv) == ""
            await settle()
            assert seen_at(b) == []


@requires_chromium
async def test_same_document_node_replaced_refused(monkeypatch):
    """판정 노드와 입력 노드 결속 — 같은 문서에서 칸을 새 노드로 바꿔 끼우면 보내지 않는다(새 노드로 이어 보내지 않음)."""
    from actions.dispatcher import ActionDispatcher

    orig = ActionDispatcher._mark_sensitive_input
    with two_sites() as (a, _b):
        calls = []

        async def swap(self, *args, **kw):
            calls.append(1)
            if len(calls) == 1:
                await self.ctx.page.evaluate("() => { const o = document.getElementById('pw'); o.replaceWith(o.cloneNode(true)); }")
            return await orig(self, *args, **kw)

        monkeypatch.setattr(ActionDispatcher, "_mark_sensitive_input", swap)
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + "/field")
            assert_refused(await type_secret(srv))
            assert await field_value(srv) == ""


# -- https 기본 레코드(route 로 흉내 낸 출처 — 네트워크 없음) ---------------------------------------------------------


async def _routed_type(url, cred):
    from playwright.async_api import async_playwright

    from actions import ActionDispatcher, DispatchContext
    from contracts import ActionType
    from perception import PerceptionEngine

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context()
        await context.route("**/*", lambda r: r.fulfill(body=FIELD.replace("oninput", "data-x"), content_type="text/html"))
        page = await context.new_page()
        await page.goto(url)
        engine = PerceptionEngine()
        cdp = await context.new_cdp_session(page)
        disp = ActionDispatcher(DispatchContext(page=page, engine=engine, cdp=cdp, secrets=BoundSecrets(cred)))
        obs = await engine.observe_page(page=page, prune_top_n=20)
        result = await disp.dispatch(ActionType.TYPE_TEXT, {"element_id": obs.elements[0].element_id,
                                                            "epoch": obs.snapshot_epoch, "text": KEY})
        typed = await page.input_value("#pw")
        origin = await page.evaluate("self.origin")
        await browser.close()
    return result, typed, origin


@requires_chromium
@pytest.mark.parametrize("url,ok", [
    ("https://login.test/signin", True),             # https 기본 443
    ("https://accounts.login.test/signin", True),    # 하위 도메인
    ("https://login.test:443/x", True),
    ("http://login.test/signin", False),             # http(기본 레코드)
    ("https://login.test:8443/signin", False),       # 같은 host 다른 포트
    ("https://evil-login.test/", False),
])
async def test_default_record_https_matrix(url, ok):
    result, typed, _ = await _routed_type(url, Credential(domain="login.test", username="u", password=SYN))
    if ok:
        assert result.success and result.data["secret_resolved"] is True and typed == SYN
    else:
        assert result.success is False and result.data["secret_resolved"] is False and typed == ""
        assert SYN not in result.model_dump_json()


@requires_chromium
async def test_idn_spelling_variant_refused():
    """레코드 fass.test — 브라우저는 faß.test 를 xn--fa-hia.test 로 본다(파이썬 내장 IDNA 는 fass.test 로 접어 같다고 봄)."""
    result, typed, origin = await _routed_type("https://faß.test/", Credential(domain="fass.test", username="u",
                                                                              password=SYN))
    assert origin == "https://xn--fa-hia.test"
    assert result.success is False and typed == ""
    ok, typed_ok, _ = await _routed_type("https://fass.test/", Credential(domain="fass.test", username="u",
                                                                         password=SYN))
    assert ok.success and typed_ok == SYN  # 대조군


@pytest.mark.parametrize("raw", ["127.1", "0x7f.0.0.1", "017.0.0.1", "2130706433"])
def test_nonstandard_ipv4_records_refused_at_config(raw):
    with pytest.raises(CredentialError):
        Credential(domain=raw, username="u", password=SYN)
    with pytest.raises(CredentialError):
        Credential(domain="127.0.0.1", username="u", password=SYN, origins=(f"http://{raw}:8080",))


# -- --secrets 일반 저장소 -----------------------------------------------------------------------------------------


def write_secrets(tmp_path, text, name="s.env"):
    p = tmp_path / name
    p.write_text(text)
    p.chmod(0o600)
    return p


@requires_chromium
async def test_secrets_file_origins_allow_and_refuse(tmp_path):
    with two_sites() as (a, b):
        store = SecretStore.from_file(write_secrets(tmp_path, f"origins={a}\n{KEY}={SYN}\n"))
        async with await server_for(store) as srv:
            await nav(srv, a + "/field")
            assert_typed(await type_secret(srv))
            assert await field_value(srv) == SYN
            await nav(srv, b + "/field")
            assert_refused(await type_secret(srv))
            assert await field_value(srv) == ""
            await settle()
            assert seen_at(b) == []


@requires_chromium
async def test_secrets_any_origin_keeps_old_behavior(tmp_path):
    with two_sites() as (a, b):
        store = SecretStore.from_file(write_secrets(tmp_path, f"{KEY}={SYN}\n"), any_origin=True)
        async with await server_for(store) as srv:
            await nav(srv, b + "/field")
            assert_typed(await type_secret(srv))
            assert await field_value(srv) == SYN


@pytest.mark.parametrize("text,flags", [
    (f"{KEY}={SYN}\n", []),                                      # 미지정
    (f"origins=https://a.test\n{KEY}={SYN}\n", ["--secrets-any-origin"]),  # 충돌
    (f"origins=https://a.test/login\n{KEY}={SYN}\n", []),       # 형식 오류
    (f"origins=\n{KEY}={SYN}\n", []),                            # 빈 값
    (f"origins=https://a.test\norigins=https://b.test\n{KEY}={SYN}\n", []),  # 중복
])
def test_cli_secrets_policy_errors_exit_2_before_server(tmp_path, capsys, text, flags):
    path = write_secrets(tmp_path, text)
    opened = []
    with patch.object(mcp, "create_server", lambda **kw: opened.append(kw)):
        code = cli.main(["serve", "--secrets", str(path), *flags])
    err = capsys.readouterr()
    assert code == 2
    assert opened == [], "서버를 열기 전에 끝나야 한다"
    assert err.out == ""
    assert SYN not in err.err and "a.test" not in err.err and "b.test" not in err.err
    assert "origins=" in err.err and "--secrets-any-origin" in err.err
    assert "Traceback" not in err.err


def test_cli_any_origin_requires_secrets(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve", "--secrets-any-origin"])
    assert exc.value.code == 2


def test_cli_passes_any_origin_to_loader(tmp_path):
    path = write_secrets(tmp_path, f"{KEY}={SYN}\n")
    stores = []

    class _Stop(Exception):
        pass

    def boundary(**kw):
        stores.append(kw["secrets"])
        raise _Stop

    with patch.object(mcp, "create_server", boundary):
        with pytest.raises(_Stop):
            cli.main(["serve", "--secrets", str(path), "--secrets-any-origin"])
    assert stores[0].origin_bound is False and stores[0].resolve(KEY).resolved


def test_main_server_restart_reloads_policy(tmp_path):
    """설정 반영 시점 = 주 서버 시작(run_stdio). 파일을 바꾸고 다시 띄우면 새 정책, 같은 인스턴스를 재사용하지 않는다."""
    path = write_secrets(tmp_path, f"origins=http://127.0.0.1:8081\n{KEY}={SYN}\n")
    stores = []

    class _Stop(Exception):
        pass

    def boundary(**kw):
        stores.append(kw["secrets"])
        raise _Stop

    with patch.object(mcp, "create_server", boundary):
        with pytest.raises(_Stop):
            asyncio.run(mcp.run_stdio(secrets_path=str(path)))
        path.write_text(f"origins=http://127.0.0.1:8082\n{KEY}={SYN}\n")
        with pytest.raises(_Stop):
            asyncio.run(mcp.run_stdio(secrets_path=str(path)))
    first, second = stores
    assert first is not second
    assert first.allowed_origin("http://127.0.0.1:8081") and not first.allowed_origin("http://127.0.0.1:8082")
    assert second.allowed_origin("http://127.0.0.1:8082") and not second.allowed_origin("http://127.0.0.1:8081")


# -- 동시 호출 ----------------------------------------------------------------------------------------------------


@requires_chromium
async def test_parallel_two_workspaces_allowed_and_refused():
    with two_sites() as (a, b):
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + "/field", ws="green")
            await nav(srv, b + "/field", ws="blue")
            green, blue = await asyncio.gather(type_secret(srv, ws="green"), type_secret(srv, ws="blue"))
            assert_typed(green)
            assert_refused(blue)
            await settle()
            assert SYN in seen_at(a)
            assert seen_at(b) == []


@requires_chromium
async def test_parallel_same_workspace_never_reaches_other_origin():
    with two_sites() as (a, b):
        async with await server_for(bound_for(a)) as srv:
            await nav(srv, a + "/field")
            typed, moved = await asyncio.gather(type_secret(srv), nav(srv, b + "/field"))
            assert moved.success
            assert SYN not in envelope_json(typed)
            if typed.success:
                assert SYN in seen_at(a)
            else:
                assert typed.data.get("secret_resolved") is not True
            typed2 = await type_secret(srv)
            assert_refused(typed2)
            await settle()
            assert seen_at(b) == []


# -- 원문 0 (응답·로그·레시피·장부) ------------------------------------------------------------------------------------


@requires_chromium
async def test_no_raw_secret_in_responses_recipes_or_ledger(_isolated_profile_root):
    with two_sites() as (a, b):
        wires = []
        async with await server_for(bound_for(a), recipes=True, profile="ws103") as srv:
            await nav(srv, a + "/plain")
            ok = await type_secret(srv)
            assert_typed(ok)
            await nav(srv, b + "/plain")
            no = await type_secret(srv)
            assert_refused(no)
            wires += [envelope_json(ok), envelope_json(no)]
            wires.append(envelope_json(await srv.call_tool("browser_observe_page", {})))
            assert srv._headless_retry.logins.memory.get(a)  # noqa: SLF001 — 성공한 입력만 장부에
            assert b not in srv._headless_retry.logins.memory  # noqa: SLF001
        for wire in wires:
            assert SYN not in wire
        files = [p for p in Path(_isolated_profile_root).rglob("*") if p.is_file()]
        assert any(p.name == "login_ledger.json" for p in files), "장부 파일이 없다(측정 조건)"
        for p in files:
            try:
                raw = p.read_bytes()
            except OSError:
                continue
            assert SYN.encode() not in raw, p.name
