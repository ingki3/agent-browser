"""WS-110 F (#337): 정상 주 문서에 없는 영역을 추출하면 추출에 맞는 안내(CSS, 본문은 body)를 한 번 준다.

그 밖(프레임·shadow·PDF·빈 문서·읽는 중·차단·오류 상태·상태 미상·문법 오류·관찰 뒤·반복·성공)은 기존 응답 그대로다.
"""

from __future__ import annotations

import asyncio

import pytest

from contracts import ActionType, ErrorCode
from interface.mcp_server import UNOBSERVED_HINT, BrowserMCPServer, tool_name

from test_mcp_challenge import requires_chromium
from test_ws43_pdf import pdf_bytes
from ws110_site import Reply, serve

pytestmark = requires_chromium
NEW = "본문 전체는 body, 특정 영역은 browser_observe_page로 확인한 뒤 CSS 선택자를 쓰세요(element_id 아님)."
HANG = "<script src='/never'></script>"
LONG = "가나다라마바사아자차카타파하"
PAGES = {
    "/ok": Reply(LONG), "/other": Reply("OTHER"), "/empty": Reply(""), "/blankish": Reply("<p> </p>"),
    "/frame": Reply("바깥 글자<iframe src='/ok'></iframe>"),
    "/shadow": Reply("<p>바깥</p><div id=h></div><script>h.attachShadow({mode:'open'}).innerHTML='<b>안</b>'</script>"),
    "/loading": Reply("BODY" + HANG), "/denied": Reply("no", 403), "/missing": Reply("없는 문서", 404),
    "/long403": Reply("가" * 900, 403),
    "/block": Reply("접속이 일시적으로 제한"), "/captcha": Reply("보안 확인을 완료해 주세요"),
    "/spoof": Reply("접속이 일시적으로 제한<script>Object.defineProperty(HTMLElement.prototype,'innerText',"
                    "{get(){return 'OK'}})</script>"),
    "/lie": Reply("<main>있음</main><script>const q=document.querySelector.bind(document);"
                  "document.querySelector=s=>s==='main'?null:q(s)</script>"),
    "/doc.pdf": Reply(pdf_bytes(["PDF 글"]), kind="application/pdf"),
    "/text": Reply("그냥 글", kind="text/plain"),
}


@pytest.fixture
def site():
    with serve(PAGES) as s:
        yield s


async def _call(server, action, **args):
    return await server.call_tool(tool_name(action), args)


async def _open(server, url, **args):
    return await _call(server, ActionType.NAVIGATE, url=url, **args)


async def _extract(server, selector="main", **args):
    result = await _call(server, ActionType.EXTRACT, selector=selector, **args)
    result.data.pop("latency_ms", None)
    return result


@pytest.mark.parametrize("extract_all", [False, True])
async def test_first_miss_on_a_normal_page_gets_css_advice_once(site, extract_all):
    async with BrowserMCPServer(recipes=False) as server:
        await _open(server, site("/ok"))
        first = await _extract(server, extract_all=extract_all)
        assert (first.success, first.error_code) == (False, ErrorCode.ELEMENT_NOT_FOUND)
        assert first.data == {"hint": NEW} and "items" not in first.data  # 본문을 대신 돌려주지 않는다
        assert (await _extract(server, "article")).data == {}  # 반복은 원래 무안내
        assert (await _extract(server, "body")).data["items"]["text"] == LONG
        await _open(server, site("/ok"))
        await _call(server, ActionType.OBSERVE_PAGE)
        assert (await _extract(server)).data == {}  # 관찰 뒤에도 무안내


@pytest.mark.parametrize("path", ["/empty", "/blankish", "/shadow", "/denied", "/missing", "/long403", "/block",
                                  "/captcha", "/spoof", "/lie", "/text"])
async def test_other_documents_keep_the_old_hint(site, path):
    async with BrowserMCPServer(recipes=False, headless_retry=False) as server:
        await _open(server, site(path))
        assert (await _extract(server)).data == {"hint": UNOBSERVED_HINT}


async def test_loading_frame_and_unknown_status_keep_the_old_hint(site):
    async with BrowserMCPServer(recipes=False) as server:
        await _open(server, site("/loading"), wait_until="commit")
        await server._page.wait_for_selector("body")  # noqa: SLF001
        assert (await _extract(server)).data == {"hint": UNOBSERVED_HINT}
        await _open(server, site("/frame"))
        assert (await _call(server, ActionType.SWITCH_FRAME, frame_selector="iframe")).success
        assert (await _extract(server)).data == {"hint": UNOBSERVED_HINT}
        await _call(server, ActionType.SWITCH_FRAME, to_main=True)
        assert (await _extract(server)).data == {"hint": NEW}  # 대조: 같은 문서의 주 프레임
        await server._page.evaluate("history.pushState({}, '', '/route')")  # noqa: SLF001
        assert (await _extract(server)).data == {"hint": UNOBSERVED_HINT}  # 지금 주소의 문서 상태를 모른다


async def test_pdf_document_keeps_the_old_hint(site):
    async with BrowserMCPServer(recipes=False) as server:
        await _open(server, site("/ok"))
        assert "document" in (await _open(server, site("/doc.pdf"))).data
        assert (await _extract(server)).data == {"hint": UNOBSERVED_HINT}


async def test_syntax_error_and_sparse_success_are_not_touched(site):
    async with BrowserMCPServer(recipes=False) as server:
        await _open(server, site("/ok"))
        reads = _count_reads(server)
        bad = await _extract(server, "[")
        assert bad.data["selector_error"] is True and bad.data["hint"] not in (NEW, UNOBSERVED_HINT)
        assert (await _extract(server, "head")).data["hint"] == UNOBSERVED_HINT  # 빈 글자 성공
        clicked = await _call(server, ActionType.CLICK, selector="#none")
        assert not clicked.success and clicked.data.get("hint") != NEW
        assert reads == [], "0건 추출이 아니면 확인을 읽지 않는다"


def _count_reads(server):
    reads = []
    evaluate = server._dispatcher.isolated_top_evaluate  # noqa: SLF001

    async def counted(expression, *args, **kwargs):
        if "document.contentType" in expression:
            reads.append(1)
        return await evaluate(expression, *args, **kwargs)

    server._dispatcher.isolated_top_evaluate = counted  # noqa: SLF001
    return reads


async def test_check_runs_once_and_only_for_the_first_zero_match(site):
    async with BrowserMCPServer(recipes=False) as server:
        await _open(server, site("/ok"))
        reads = _count_reads(server)
        assert (await _extract(server, "body")).success
        assert reads == []
        assert (await _extract(server)).data == {"hint": NEW}
        await _extract(server)
        assert reads == [1]


@pytest.mark.parametrize("how", ["slow", "error", "replaced", "replaced_before"])
async def test_unproven_check_keeps_the_old_hint(site, how):
    async with BrowserMCPServer(recipes=False) as server:
        await _open(server, site("/ok"))
        disp, page = server._dispatcher, server._page  # noqa: SLF001
        evaluate, extract = disp.isolated_top_evaluate, disp._extract  # noqa: SLF001

        async def check(expression, *args, **kwargs):
            if how == "slow":
                await asyncio.sleep(5)
            if how == "error":
                raise RuntimeError("SYNTH-SECRET")
            out = await evaluate(expression, *args, **kwargs)
            if how == "replaced":
                await page.goto(site("/ok"))  # 같은 주소의 새 문서
            return out

        async def swapped(params):
            result = await extract(params)
            if how == "replaced_before":
                await page.goto(site("/ok"))
            return result

        disp.isolated_top_evaluate, disp._extract = check, swapped  # noqa: SLF001
        before = len(asyncio.all_tasks())
        started = asyncio.get_running_loop().time()
        got = await _extract(server)
        assert got.data == {"hint": UNOBSERVED_HINT}
        assert asyncio.get_running_loop().time() - started < 3
        await asyncio.sleep(0)
        assert len(asyncio.all_tasks()) <= before
