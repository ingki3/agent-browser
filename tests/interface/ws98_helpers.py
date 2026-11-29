"""WS-98 공용 fixture — 127.0.0.1 로컬 HTTP 만, 값은 합성 값(#257 #259 #172 #167).

페이지 설계는 리뷰 재현(.hermes/plans/ws98-evidence/probe_ws98.py·extra_ws98.py)을 저장소 시험으로 옮긴 것이다.
"""

from __future__ import annotations

import asyncio
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

from contracts import ActionType
from interface.server_schema import tool_name

HEAD = "<!doctype html><meta charset=utf-8><title>local fixture</title>"
#: 합성 묶음 지문 원문(#167) — 응답·로그·기록 어디에도 나오면 안 된다.
CANARY = "FloralCanary"


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _form(dest: str, late: bool = False) -> str:
    body = HEAD + f"<form id=f method=get action=\"{dest}\"><input id=t name=q aria-label='검색어'></form>"
    if late:
        # 제출을 Enter 뒤 450ms 로 미룬다 — 오류 이동이 서버 꼬리(가장 바깥 await) 구간에 오게(리뷰 extra outer_tail).
        body += ("<script>document.getElementById('t').addEventListener('keydown',e=>{if(e.key==='Enter'){"
                 "e.preventDefault();setTimeout(()=>document.getElementById('f').submit(),450)}})</script>")
    return body


def _enter_js(body: str) -> str:
    return (HEAD + "<input id=t name=q aria-label='검색어'>"
            "<script>document.getElementById('t').addEventListener('keydown',e=>{if(e.key==='Enter'){"
            "e.preventDefault();" + body + "}})</script>")


class Site:
    base = ""
    refused = ""
    closed = "http://127.0.0.1:9/x"  # 브라우저 금지 포트 — 요청 실패 → chrome-error
    port = 0


def serve(port: int = 0) -> Iterator[Site]:
    st = Site()
    st.refused = f"http://127.0.0.1:{closed_port()}/x"  # 아무도 듣지 않음 — egress 프록시 502(connect_failed)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:
            pass

        def _send(self, code: int, body: str, headers: Optional[Dict[str, str]] = None) -> None:
            raw = body.encode()
            try:
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self) -> None:  # noqa: N802
            p = urlsplit(self.path).path
            parts = p.strip("/").split("/")
            if p == "/robots.txt":
                return self._send(200, "User-agent: *\nAllow: /\n")
            if p == "/loop":
                return self._send(302, "", {"Location": "/loop"})
            if p == "/slow":
                time.sleep(1.0)
                return self._send(200, HEAD + "<p>slow</p>")
            if parts[0] == "status":
                return self._send(int(parts[1]), HEAD + f"<p>status page {parts[1]}</p><input id=t aria-label='검색어'>")
            if parts[0] in ("form", "late"):
                kind = parts[1]
                dest = {"loop": "/loop", "closed": st.closed, "proxy": st.refused}.get(kind, f"/status/{kind}")
                return self._send(200, _form(dest, late=parts[0] == "late"))
            if p == "/noop":
                return self._send(200, _enter_js(""))
            if p == "/aborted":
                # 첫 문서 요청(/slow)을 다음 이동이 끊는다(ERR_ABORTED) — 최종 문서는 정상 /ok.
                return self._send(200, _enter_js("location.href='/slow';setTimeout(()=>{location.href='/ok'},80)"))
            if p == "/subframe":
                return self._send(200, _enter_js(f"document.getElementById('fr').src='{st.closed}'")
                                  .replace("<input", "<iframe id=fr src='/ok'></iframe><input", 1))
            if p == "/popup":
                return self._send(200, _enter_js(f"window.open('{st.closed}')"))
            if parts[0] == "blank":
                script = "location.replace('about:blank')"
                phase = parts[1]
                if phase == "inline":
                    body = HEAD + "<script>" + script + "</script>"
                elif phase == "dcl":
                    body = HEAD + ("<script>document.addEventListener('DOMContentLoaded',()=>setTimeout(()=>{"
                                   + script + "},10))</script>")
                elif phase == "late":
                    body = HEAD + "<p>late blank</p><script>setTimeout(()=>{" + script + "},400)</script>"
                else:
                    body = HEAD + "<script>window.addEventListener('load',()=>setTimeout(()=>{" + script + "},10))</script>"
                return self._send(200, body)
            if p == "/transient":
                return self._send(200, HEAD + "<script>window.open('/controller','controller')</script>")
            if p == "/controller":
                return self._send(200, HEAD + "<script>opener.location='about:blank';"
                                  "setTimeout(()=>opener.location='/ok',80)</script>")
            if p == "/popupblank":
                return self._send(200, HEAD + "<p>main</p><script>const w=window.open('/ok');"
                                  "setTimeout(()=>{w.location='about:blank'},10)</script>")
            if p == "/frames":
                return self._send(200, HEAD + "<p>top</p><iframe id=fr src='/inner'></iframe>")
            if p == "/inner":
                return self._send(200, HEAD + "<button>inner</button>")
            if p in ("/panels", "/approval"):
                names = ["Pick", "Check", "Keep"] if p == "/panels" else ["결제하기", "Check", "Keep"]
                body = HEAD + "<div style=\"display:flex\">" + "".join(
                    f"<section class=panel><h3>Month {m}</h3><p>{CANARY}Before</p><ul>" + "".join(
                        "<li><button>" + x + "</button></li>" for x in names) + "</ul></section>" for m in (10, 11)
                ) + "</div>"
                return self._send(200, body)
            if p == "/hidden":
                # 숨긴 체크박스 짝 라벨(WS-81)이 반복 묶음 안에 있다.
                body = HEAD + "<div style=\"display:flex\">" + "".join(
                    f"<section class=panel><h3>Month {m}</h3><p>{CANARY}Before</p><ul>"
                    f"<li><input type=checkbox id=c{m} style='display:none'><label for=c{m}>Agree</label></li>"
                    "<li><button>Keep</button></li></ul></section>" for m in (10, 11)) + "</div>"
                return self._send(200, body)
            return self._send(200, HEAD + "<p>ordinary result</p><input id=t aria-label='검색어' value=abc>")

    server = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    st.port = server.server_address[1]
    st.base = f"http://127.0.0.1:{st.port}"
    try:
        yield st
    finally:
        server.shutdown()
        server.server_close()


async def call(s: Any, action: ActionType, args: Dict[str, Any]) -> Any:
    return await s.call_tool(tool_name(action), args)


async def target(s: Any, url: str, name: str = "검색어") -> Tuple[str, int]:
    nav = await call(s, ActionType.NAVIGATE, {"url": url})
    assert nav.success, (nav.error_code, nav.error_message)
    obs = await call(s, ActionType.OBSERVE_PAGE, {"force_full_tree": True})
    for e in obs.data["observation"]["elements"]:
        if e["name"] == name:
            return e["element_id"], obs.snapshot_epoch
    raise AssertionError(f"{name} 없음: {[e['name'] for e in obs.data['observation']['elements']]}")


async def enter(s: Any, url: str, route: str) -> Any:
    """route='type' → type_text(press_enter), 'key' → type_text 뒤 press_key Enter."""
    eid, epoch = await target(s, url)
    args = {"element_id": eid, "epoch": epoch, "text": "abc", "press_enter": route == "type"}
    if route == "type":
        return await call(s, ActionType.TYPE_TEXT, args)
    typed = await call(s, ActionType.TYPE_TEXT, args)
    assert typed.success, (typed.error_code, typed.error_message)
    return await call(s, ActionType.PRESS_KEY, {"key": "Enter"})


def hold_outer_tail(s: Any, until: Any, limit_s: float = 1.5) -> List[Dict[str, Any]]:
    """가장 바깥 await(_attach_observation_guidance)가 until(page_url) 이 참이 될 때까지(≤limit_s) 기다리게 한다.

    오류·빈 문서 커밋이 디스패처·서버 안쪽 꼬리 뒤, public return 전에 오는 경우를 결정적으로 만든다(결과 위조 없음).
    """
    original = s._attach_observation_guidance  # noqa: SLF001
    seen: List[Dict[str, Any]] = []

    async def hold(*a: Any, **k: Any) -> Any:
        page = s._dispatcher.ctx.page  # noqa: SLF001
        t0 = time.monotonic()
        seen.append({"stage": "entry", "url": page.url})
        while not until(page.url) and time.monotonic() - t0 < limit_s:
            await asyncio.sleep(0.005)
        seen.append({"stage": "exit", "url": page.url, "waited": time.monotonic() - t0})
        return await original(*a, **k)

    s._attach_observation_guidance = hold  # noqa: SLF001
    return seen


def tab_state(s: Any) -> Dict[str, Any]:
    d = s._dispatcher  # noqa: SLF001
    core = s._core  # noqa: SLF001
    return {"ctx_page": d.ctx.page, "ctx_root": d.ctx.root_page, "ctx_tab": d.ctx.tab_id,
            "active": core.active_tab_id, "tabs": [t.tab_id for t in core.tabs()],
            "pages": len(d.ctx.page.context.pages) if hasattr(d.ctx.page, "context") else None}
