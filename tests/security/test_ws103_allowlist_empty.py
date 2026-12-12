"""WS-103 (#316) — 명시적 빈 허용 목록 = 전부 차단(strict). 생략·None 만 open_sandbox.

API(create_server·BrowserMCPServer·EgressRuntime)와 CLI(serve --allow-domain) 가 같은 의미를 쓰는지, 문자열 하나가 항목
하나인지(예전 tuple('localhost') 는 9항목), 브라우저 없이 runtime 을 만드는 경로(youtube 검색)까지 같은 의미가 전달되는지
본다. 실제 요청은 loopback 합성 서버로만(공개 사이트 접속 없음).
"""
from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from interface import cli
from interface import mcp_server as mcp
from security.egress import EgressPolicy
from security.egress_runtime import EgressRuntime, normalize_allowed_domains


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


requires_chromium = pytest.mark.skipif(not _chromium_available(), reason="Chromium 없음")

EMPTY_VARIANTS = [[], (), "", "  ", ",", [""], ("  ",), [" , "]]
LOOPBACK = ("http://localhost:9/", "http://127.0.0.1:9/")


def blocked_both(guard) -> bool:
    return all(not guard.evaluate(u).allowed for u in LOOPBACK)


def test_normalizer_semantics():
    assert normalize_allowed_domains(None) is None
    for value in EMPTY_VARIANTS:
        assert normalize_allowed_domains(value) == (), value
    assert normalize_allowed_domains("localhost") == ("localhost",)        # 문자열 하나 = 항목 하나
    assert normalize_allowed_domains(["a.test", " b.test "]) == ("a.test", "b.test")
    assert normalize_allowed_domains(["a.test,b.test"]) == ("a.test,b.test",)  # 쉼표로 늘리지 않는다
    assert isinstance(normalize_allowed_domains(["a.test"]), tuple)


def test_omitted_or_none_is_open_sandbox():
    for rt in (EgressRuntime(), EgressRuntime(allowed_domains=None)):
        assert rt.guard.policy is EgressPolicy.OPEN_SANDBOX
        assert all(rt.guard.evaluate(u).allowed for u in LOOPBACK)


@pytest.mark.parametrize("value", EMPTY_VARIANTS, ids=repr)
def test_explicit_empty_is_strict_deny_all(value):
    rt = EgressRuntime(allowed_domains=value)
    assert rt.guard.policy is EgressPolicy.STRICT
    assert rt.guard.allowed_domains == ()
    assert blocked_both(rt.guard)


def test_single_string_is_one_entry():
    g = EgressRuntime(allowed_domains="localhost").guard
    assert g.policy is EgressPolicy.STRICT and tuple(g.allowed_domains) == ("localhost",)
    assert g.evaluate("http://localhost:9/").allowed
    assert not g.evaluate("http://127.0.0.1:9/").allowed


@pytest.mark.parametrize("value", [None, *EMPTY_VARIANTS, "localhost"], ids=repr)
def test_api_backends_keep_meaning_as_immutable_copy(value):
    _, backend = mcp.create_server(allowed_domains=value)
    assert backend.allowed_domains == normalize_allowed_domains(value)
    assert backend.allowed_domains is None or isinstance(backend.allowed_domains, tuple)
    direct = mcp.BrowserMCPServer(allowed_domains=value)
    assert direct.allowed_domains == backend.allowed_domains
    mutable = ["localhost"]
    held = mcp.BrowserMCPServer(allowed_domains=mutable)
    mutable.append("127.0.0.1")
    assert held.allowed_domains == ("localhost",)  # 구성 때 불변 사본


def test_cli_omitted_vs_empty():
    seen = []

    async def capture(**kwargs):
        seen.append(kwargs["allowed_domains"])

    with patch.object(mcp, "run_stdio", capture):
        for args in ([], ["--allow-domain", ""], ["--allow-domain", "  "], ["--allow-domain", ","],
                     ["--allow-domain", "localhost"], ["--allow-domain", "localhost", "--allow-domain", "127.0.0.1"]):
            assert cli.main(["serve", *args]) == 0
    assert seen[0] is None
    norm = [normalize_allowed_domains(v) for v in seen]
    assert norm == [None, (), (), (), ("localhost",), ("localhost", "127.0.0.1")]
    for value in seen[1:4]:
        assert blocked_both(EgressRuntime(allowed_domains=value).guard)
    assert EgressRuntime(allowed_domains=seen[0]).guard.policy is EgressPolicy.OPEN_SANDBOX


async def test_every_runtime_creator_gets_same_meaning(monkeypatch):
    """브라우저 없는 경로(youtube 검색의 이 호출만의 runtime)도 같은 의미 — 생성 인자를 기록한다."""
    import security.egress_runtime as er

    made = []

    class Recording(er.EgressRuntime):
        def __post_init__(self):
            super().__post_init__()
            made.append(self)

        async def start(self):
            raise RuntimeError("recorded")

    monkeypatch.setattr(er, "EgressRuntime", Recording)
    for value in (None, [], "localhost"):
        made.clear()
        backend = mcp.BrowserMCPServer(allowed_domains=value)
        await backend._youtube_tool({"query": "synthetic"})
        assert len(made) == 1
        assert made[0].guard.policy is (EgressPolicy.OPEN_SANDBOX if value is None else EgressPolicy.STRICT)
        assert tuple(made[0].guard.allowed_domains) == (normalize_allowed_domains(value) or ())


# -- 실제 요청(브라우저) — API·CLI 의미 그대로 loopback 두 호스트 ------------------------------------------------


class _Fixture(BaseHTTPRequestHandler):
    hits = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        _Fixture.hits.append(self.path)
        body = b"<!doctype html><title>ok</title><p>ok</p>"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain" if self.path == "/robots.txt" else "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def loopback_site():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Fixture)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield httpd.server_port
    finally:
        httpd.shutdown()
        t.join()
        httpd.server_close()


async def _probe(port, **kwargs):
    rows = []
    _, backend = mcp.create_server(nav_settle=False, recipes=False, headless_retry=False, **kwargs)
    async with backend as srv:
        for host in ("127.0.0.1", "localhost"):
            before = len(_Fixture.hits)
            r = await srv.call_tool("browser_navigate", {"url": f"http://{host}:{port}/field"})
            rows.append((r.success, len([h for h in _Fixture.hits[before:] if h == "/field"])))
    return rows


@requires_chromium
@pytest.mark.parametrize("value", [[], "", ","], ids=repr)
async def test_api_explicit_empty_blocks_both_loopback_hosts(value):
    with loopback_site() as port:
        assert await _probe(port, allowed_domains=value) == [(False, 0), (False, 0)]


@requires_chromium
async def test_api_omitted_stays_open_sandbox():
    with loopback_site() as port:
        assert await _probe(port) == [(True, 1), (True, 1)]


@requires_chromium
async def test_cli_empty_value_blocks_both_loopback_hosts():
    seen = []

    async def capture(**kwargs):
        seen.append(kwargs["allowed_domains"])

    with patch.object(mcp, "run_stdio", capture):
        assert await asyncio.to_thread(cli.main, ["serve", "--allow-domain", ""]) == 0
    with loopback_site() as port:
        assert await _probe(port, allowed_domains=seen[0]) == [(False, 0), (False, 0)]
