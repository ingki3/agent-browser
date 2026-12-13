"""WS-104 (#313) 꺼짐 동등성 — `--observe-delta` 를 켜지 않은 서버의 최종 wire·관찰 횟수가 WS-105 확정본(2eafeb3)과 같다.

골든 `golden/ws104_off_base.json` 은 **기준 커밋 2eafeb3 의 src** 로 이 파일을 돌려 만들었다(WS104_WRITE_BASE=1 — 보고서에 명령).
비결정 입력은 생산 지점에서만 맞춘다: 공개 번호 할당원(ws105_pin — 관찰마다 @e1 부터), 로컬 포트·latency_ms·레시피 id 는
정규화. 나머지(키 순서·reobserve_required·hint·signals·관찰 요소 전체)는 그대로 비교한다. 엔진 관찰 횟수(observe_page 호출 수)도
호출마다 같아야 한다(꺼짐은 후보 관찰을 만들지 않는다).
"""

from __future__ import annotations

import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlsplit

import pytest

from contracts import ActionType
from interface.mcp_server import BrowserMCPServer, tool_name
from interface.server_envelope import envelope_dict

from test_run_cli import requires_chromium

pytestmark = requires_chromium

GOLDEN = Path(__file__).parent / "golden" / "ws104_off_base.json"
WRITE = os.environ.get("WS104_WRITE_BASE") == "1"

HEAD = "<!doctype html><meta charset=utf-8><title>start</title><script>window.hits=[]</script>"
QUIET = ('<button id=q{0} onclick="document.title=this.id;window.hits.push(this.id);'
         'this.setAttribute(\'aria-pressed\',\'true\')">Day{0:02}</button>')
MENU = "".join(QUIET.format(i) for i in range(6))
PAGES = {
    "/book": HEAD + "<button id=pick hidden onclick=\"document.title='picked';this.setAttribute('aria-pressed','true')\">"
             "Slot11</button><button id=open onclick=\"pick.hidden=false;this.setAttribute('aria-expanded','true')\">"
             "Dates</button>" + MENU
             + "<input aria-label=Query id=qq><select aria-label=Size id=s><option>S</option><option>M</option></select>"
             + '<input type=checkbox id=c style="display:none"><label for=c>Notify</label>',
}


@pytest.fixture(autouse=True)
def _pinned(monkeypatch):
    from ws105_pin import pin_allocator

    pin_allocator(monkeypatch)


@pytest.fixture(scope="module")
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = PAGES.get(urlsplit(self.path).path)
            data = (body or "<p>none</p>").encode()
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a: Any) -> None:
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def _norm(obj: Any, port: str) -> Any:
    text = json.dumps(obj, ensure_ascii=False, sort_keys=False)
    text = text.replace(f"127.0.0.1:{port}", "127.0.0.1:PORT")
    text = re.sub(r'"latency_ms": [0-9.]+', '"latency_ms": 0', text)
    text = re.sub(r'"r_[0-9a-f]{8}"', '"r_ID"', text)
    return json.loads(text)


async def test_off_wire_and_observe_count_match_base(site, monkeypatch):
    from perception import public_ids

    count = {"n": 0}
    real = public_ids.PublicPerceptionEngine.observe_page

    async def spy(self: Any, *a: Any, **kw: Any) -> Any:
        count["n"] += 1
        return await real(self, *a, **kw)

    monkeypatch.setattr(public_ids.PublicPerceptionEngine, "observe_page", spy)
    port = site.rsplit(":", 1)[1]
    out: List[Dict[str, Any]] = []

    async with BrowserMCPServer(allowed_domains=("127.0.0.1",)) as b:
        async def step(label: str, action: str, **kw: Any) -> Any:
            before = count["n"]
            r = await b.call_tool(tool_name(ActionType(action)), kw)
            out.append({"step": label, "observes": count["n"] - before, "wire": _norm(envelope_dict(r), port)})
            return r

        def eid(r: Any, name: str) -> Dict[str, Any]:
            e = next(x for x in r.data["observation"]["elements"] if x["name"] == name)
            return {"element_id": e["element_id"], "epoch": r.snapshot_epoch}

        await step("navigate", "navigate", url=site + "/book")
        a = await step("observe", "observe_page")
        await step("click_dates", "click", **eid(a, "Dates"))
        q = await step("observe_after", "observe_page")
        await step("click_slot", "click", **eid(q, "Slot11"))
        q = await step("observe2", "observe_page")
        await step("type", "type_text", text="hello", **eid(q, "Query"))
        q = await step("observe3", "observe_page")
        await step("tab", "press_key", key="Tab")
        await step("select", "select_option", value="M", **eid(q, "Size"))
        q = await step("observe4", "observe_page")
        await step("check", "check_box", checked=True, **eid(q, "Notify"))
        await step("stale", "click", **eid(a, "Day03"))
        await step("missing", "click", selector="#nothing-here")
        await step("selector_click", "click", selector="#q2")

    if WRITE:  # 기준 커밋 src 에서만(보고서의 생성 명령) — 쓴 파일 경로와 쓰인 src 를 알린다
        import interface.server_tools as st

        GOLDEN.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print("WS104 golden written from", st.__file__)
        return
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert [s["step"] for s in out] == [s["step"] for s in golden]
    for got, want in zip(out, golden):
        assert got == want, got["step"]
