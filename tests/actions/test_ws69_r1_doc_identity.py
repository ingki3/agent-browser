"""WS-69 R1 — navigate 부분 성공은 1단계 문서가 그대로일 때만, 오류 문서(chrome-error://)는 언제나 실패 (로컬만).

검증(B1): DCL 70ms 뒤 `location.href='http://127.0.0.1:1/'` + 끝나지 않는 이미지 문서를 networkidle/load 로 열면
최초 문서는 사라지고 주 프레임이 chrome-error://chromewebdata/ 인데 success=true 였다. 형제 load 완료 경로는
기준(cf70270)부터 같은 거짓 성공이었다.
"""

from __future__ import annotations

import asyncio
import math
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import pytest

from contracts import ActionType, ErrorCode


def _chromium_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            pw.chromium.launch(headless=True).close()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _chromium_available(), reason="Chromium 없음")


def _hop(target: str) -> str:
    """DCL 뒤 70ms 에 target 으로 옮기는 문서 — 끝나지 않는 이미지 때문에 load·networkidle 은 오지 않는다."""
    return ("<!doctype html><meta charset=utf-8><title>최초</title><h1 id=t>INITIAL_DOCUMENT</h1><img src='/hang'>"
            f"<script>setTimeout(()=>location.href={target!r},70)</script>")


POLL = ("<!doctype html><meta charset=utf-8><title>폴링</title><h1 id=t>본문 열림</h1>"
        "<script>setInterval(()=>fetch('/ping?'+Math.random()).catch(()=>0),150)</script>")
#: 같은 문서 안의 이동(pushState) + 끝없는 폴링 — 문서 신원(loaderId)은 그대로다.
SPA_POLL = POLL.replace("<script>", "<script>setTimeout(()=>history.pushState({}, '', '/spa/next'),60);")
HANG_IMG = "<!doctype html><meta charset=utf-8><title>이미지</title><p id=t>둘째 문서</p><img src='/hang'>"


def _closed_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


@pytest.fixture
def server():
    stop = threading.Event()
    refused = f"http://127.0.0.1:{_closed_port()}/"

    class Handler(BaseHTTPRequestHandler):
        def _send(self, body: str) -> None:
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body.encode())))
                self.end_headers()
                self.wfile.write(body.encode())
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):  # noqa: N802
            path = urlparse(self.path).path
            if path == "/hang":
                stop.wait(20)
            elif path == "/to-error":
                self._send(_hop("http://127.0.0.1:1/"))
            elif path == "/to-refused":
                self._send(_hop(refused))
            elif path == "/to-poll":
                self._send(_hop("/poll"))
            elif path == "/to-img":
                self._send(_hop("/img"))
            elif path == "/poll":
                self._send(POLL)
            elif path == "/spa":
                self._send(SPA_POLL)
            elif path == "/img":
                self._send(HANG_IMG)
            else:
                self._send("ok")

        def log_message(self, *args):  # noqa: ANN002
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    srv.block_on_close = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        stop.set()
        srv.shutdown()
        srv.server_close()


async def _run(url: str, wait_until: str, timeout_ms: int = 1500):
    from playwright.async_api import async_playwright

    from actions import ActionDispatcher, DispatchContext
    from perception import PerceptionEngine

    async with async_playwright() as pw:
        b = await pw.chromium.launch(headless=True)
        try:
            page = await (await b.new_context()).new_page()
            d = ActionDispatcher(DispatchContext(page=page, engine=PerceptionEngine()))
            r = await d.dispatch(ActionType.NAVIGATE, {"url": url, "wait_until": wait_until, "timeout_ms": timeout_ms})
            return r, page.url
        finally:
            await b.close()


# -- 1. DCL 뒤 오류 문서로 바뀜(witness 재현) -------------------------------------------------


@pytest.mark.parametrize("wait_until", ["networkidle", "load"])
async def test_post_dcl_error_document_is_navigate_failure(server, wait_until):
    """witness 그대로(600ms). 원인 kind 는 오류 문서로 끝난 주 프레임 문서 요청의 net::ERR_* —
    Chromium 은 포트 1 을 '안전하지 않은 포트'로 막는다(ERR_UNSAFE_PORT → other)."""
    r, final = await _run(server + "/to-error", wait_until, timeout_ms=600)
    assert final.startswith("chrome-error://")
    assert r.success is False, r.data
    assert r.error_code is ErrorCode.NAVIGATE_TIMEOUT
    assert "load_state" not in r.data
    assert r.data["nav_failure"] == {"kind": "other", "net_error": "ERR_UNSAFE_PORT"}
    assert "문서는 열렸" not in r.data["hint"]


@pytest.mark.parametrize("wait_until", ["networkidle", "load"])
async def test_post_dcl_refused_document_has_connect_kind(server, wait_until):
    r, final = await _run(server + "/to-refused", wait_until, timeout_ms=600)
    assert final.startswith("chrome-error://")
    assert r.success is False, r.data
    assert r.error_code is ErrorCode.NAVIGATE_TIMEOUT
    assert r.data["nav_failure"] == {"kind": "connect", "net_error": "ERR_CONNECTION_REFUSED"}


@pytest.mark.parametrize("wait_until", ["networkidle", "load"])
async def test_post_dcl_error_document_fails_with_long_timeout(server, wait_until):
    """2단계가 시간 안에 끝나는 쪽(오류 문서가 load/networkidle 도달)도 실패 — 기준부터 있던 거짓 성공."""
    r, final = await _run(server + "/to-error", wait_until, timeout_ms=4000)
    assert final.startswith("chrome-error://")
    assert r.success is False, r.data
    assert r.error_code is ErrorCode.NAVIGATE_TIMEOUT
    assert r.data["nav_failure"]["net_error"] == "ERR_UNSAFE_PORT"


# -- 2. DCL 뒤 다른 정상 문서로 바뀜 — WS-92 (#247) 의도된 시험 변경 ------------------------------------
# 기준(WS-69 R1·R2)은 이 경우를 보수 실패로 고정했다(test_post_dcl_other_document_is_conservative_failure). WS-92 는
# 커밋 2..3회 + 판독 전후 커밋 불변 + 최종 http(s) + readyState interactive 이상이면 #170 과 같은 부분 성공으로 바꾼다
# (실사용: 같은 주소 404 문서의 자기 reload 가 14.5s 실패였다). 그래서 지우지 않고 대체 시험으로 바꾼다. 나머지 대체
# 시험(404 reload·3홉 상한·고리 실패·판독 중 커밋 실패)은 tests/interface/test_ws92_client_redirect.py, DCL 직후
# parser-blocked 둘째 문서 실패는 test_ws69_r2_commit_count.py::test_dcl_immediate_hop_never_partial_success_unhooked 유지.


@pytest.mark.parametrize("path,wait_until", [("/to-poll", "networkidle"), ("/to-img", "load")])
async def test_post_dcl_other_document_is_partial_success_with_documents(server, path, wait_until):
    r, final = await _run(server + path, wait_until, timeout_ms=1200)
    assert not final.startswith("chrome-error://") and final != server + path
    assert r.success is True, (r.error_code, r.data)
    assert r.data["url"] == final
    assert r.data["load_state"] == {"requested": wait_until, "reached": "domcontentloaded", "timed_out": True,
                                    "documents": 2}
    assert "nav_failure" not in r.data
    assert "문서는 열렸" in r.data["hint"]


# -- 3. 같은 문서 유지 — 부분 성공 그대로 ---------------------------------------------------------
# WS-107 (#195): 2단계 시간 초과 뒤 readyState 판독은 시작+timeout_ms+유예 마감 안에서만 한다(제품 예산·판정 불변).
# 부하로 판독 직전 루프가 멈춰 마감을 넘기면 의도된 보수 실패(b)가 난다. 응답 모양만으로는 '정상 ready 를 거부한
# 결함'과 '예산 소진'을 가를 수 없으므로(리뷰 P1), 시험 안에서만 원래 판독을 감싸 원인(진입·반환 잔여, 반환값, 내부
# 판독 취소)을 기록하고 원인이 확인된 경우에만 (b) 를 받는다. 문서 수는 응답 밖 실제 커밋 계수로 본다(리뷰 P2).

_LOAD_STATE_A = {"requested": "networkidle", "reached": "domcontentloaded", "timed_out": True}
_HINT_B = "응답이 느려 문서가 열리지 않음 — 주소를 확인하거나 timeout_ms 를 늘려 다시 시도하세요."
_FINAL = {"/poll": "/poll", "/spa": "/spa/next"}  # 같은 문서 안 이동(pushState)은 문서 교체가 아니다
#: 2단계 시간 초과 예외의 첫 줄(D:_navigate_failure → public_error_text). 숫자는 고정하지 않는다(실측 1189.52…ms).
_TIMEOUT_MESSAGE = re.compile(r"Timeout \d+(?:\.\d+)?ms exceeded\.")
#: 이벤트 루프 시계 해상도 — asyncio 는 예정 시각보다 이만큼 이른 타이머도 실행한다(BaseEventLoop._run_once).
_CLOCK_RESOLUTION_S = time.get_clock_info("monotonic").resolution


def _probe_read(monkeypatch, server: str, *, pause_s: float = 0.0) -> dict:
    """원래 판독(`_bounded_ready_state`·`_main_ready_state`)과 커밋 계수기를 감싸 원인을 기록한다(시험 안에서만).

    기록: 판독 호출 수, 진입(enter_s)·반환(leave_s) 잔여, 반환값, 내부 판독 취소 여부와 **첫 취소 요청 시점의
    잔여**(cancel_s) — 판독 안 정리가 끝나 예외가 전파된 시점(cancel_done_s)과 따로 잰다.

    pause_s 는 원래 판독 **직전** 정지(부하로 루프가 멈춘 상황의 결정적 재현) — 0 이면 정지 없음.
    """
    import time

    from actions import ActionDispatcher

    watch = ActionDispatcher._watch_document_commits
    bounded = ActionDispatcher._bounded_ready_state
    main_read = ActionDispatcher._main_ready_state
    rec: dict = {"calls": 0, "pings": 0, "cancelled": False, "commits": None}
    left: list = [None]

    def spy_watch(self, page):  # noqa: ANN001
        state = watch(self, page)
        rec["commits"] = state

        def on_request(req):  # noqa: ANN001
            if req.url.startswith(server + "/ping?"):
                rec["pings"] += 1

        page.on("request", on_request)
        return state

    async def spy_bounded(self, page, deadline, loop):  # noqa: ANN001
        rec["calls"] += 1
        rec["commits_before"] = rec["commits"]["count"]
        rec["pings_before"] = rec["pings"]
        if pause_s:
            time.sleep(pause_s)  # 루프 전체 정지(이벤트 처리도 멈춤) — 실제 부하 정지와 같은 꼴
        left[0] = lambda: deadline - loop.time()  # 이 판독의 마감까지 남은 시간(내부 취소 시점 기록용)
        rec["enter_s"] = deadline - loop.time()
        value = await bounded(self, page, deadline, loop)
        rec["leave_s"] = deadline - loop.time()
        rec["ready"] = value
        rec["commits_after"] = rec["commits"]["count"]
        return value

    async def spy_main(self, page):  # noqa: ANN001
        # 원래 판독은 자식 태스크로 돌리고 shield 너머로 기다린다 — 이 태스크에 온 취소 **요청**은 판독 안 정리(예:
        # page.evaluate 가 취소 뒤 정리하고 다시 던짐)를 기다리지 않고 곧바로 여기서 보인다(R1 검증 P1).
        read = asyncio.ensure_future(main_read(self, page))
        try:
            return await asyncio.shield(read)
        except asyncio.CancelledError:
            rec["cancel_s"] = left[0]()  # 첫 취소 요청 시점의 잔여 — 예외 전파·반환 시점이 아니다(R1 P1, R1 검증 P1)
            me = asyncio.current_task()
            assert me is not None
            requests = me.cancelling()  # 바깥이 실제로 cancel() 을 불렀다(판독 자체 예외가 아님)
            read.cancel()  # 판독에 취소를 넘기고 판독 안 정리가 끝날 때까지 기다린다(동작은 감싸기 전과 같음)
            await asyncio.wait({read})
            rec["cancel_done_s"] = left[0]()  # 실제 취소 전파(판독 종료) 시점의 잔여 — 판정에 쓰지 않음
            rec["cancelled"] = requests >= 1 and read.cancelled()  # 요청이 있었고 판독이 실제로 취소로 끝났다
            raise

    monkeypatch.setattr(ActionDispatcher, "_watch_document_commits", spy_watch)
    monkeypatch.setattr(ActionDispatcher, "_bounded_ready_state", spy_bounded)
    monkeypatch.setattr(ActionDispatcher, "_main_ready_state", spy_main)
    return rec


def _is_shape_a(r, final: str) -> bool:  # noqa: ANN001
    """(a) 기존 부분 성공 — 정확한 모양(`documents` 키 없음, `nav_failure` 없음)."""
    return (r.success is True and r.error_code is None and r.data.get("url") == final
            and r.data.get("load_state") == _LOAD_STATE_A and "nav_failure" not in r.data)


def _is_shape_b(r) -> bool:  # noqa: ANN001
    """(b) 예산 소진 보수 실패 — 실측 모양 그대로(D:7608→_navigate_failure). latency_ms 값은 고정하지 않는다."""
    return (r.success is False and r.action == "navigate" and r.retry_safe is True
            and r.error_code is ErrorCode.NAVIGATE_TIMEOUT and set(r.data) == {"nav_failure", "hint", "latency_ms"}
            and r.data["nav_failure"] == {"kind": "timeout"} and r.data["hint"] == _HINT_B
            and isinstance(r.error_message, str) and _TIMEOUT_MESSAGE.fullmatch(r.error_message) is not None
            and _is_finite_non_negative(r.data["latency_ms"]))


def _is_finite_non_negative(value) -> bool:  # noqa: ANN001
    """지연값 형태만 본다 — 소진 증거로 쓰지 않는다(리뷰 P1: latency 는 판독 뒤 지연으로도 커진다)."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
            and value >= 0)


def _assert_read_outcome(rec: dict, r, final: str) -> None:  # noqa: ANN001
    """원인 확인형 오라클 — ready 를 읽었으면 (a) 만, 판독이 마감에 걸린 것이 확인될 때만 (b), 나머지는 RED."""
    if rec["ready"] in ("interactive", "complete"):
        assert _is_shape_a(r, final), (rec, r.error_code, r.data)
    elif rec["ready"] is None and (rec["enter_s"] <= 0
                                   or (rec["cancelled"] and rec["cancel_s"] <= _CLOCK_RESOLUTION_S)):
        # 진입 때 이미 마감이 지났거나, 내부 판독의 **첫 취소 요청 시점**에 마감에 닿아 있었다 — 반환·예외 전파
        # 시점은 보지 않는다(조기 취소 뒤 정리만 늦어도 — 판독 밖이든 안이든 — 그 잔여는 음수가 된다, R1 P1·검증 P1).
        assert _is_shape_b(r), (rec, r.error_code, r.error_message, r.data)  # 예산 소진 — 의도된 보수 실패
    else:
        raise AssertionError(f"판독 원인이 예산 소진이 아닌데 부분 성공이 아니다: {rec} {r.error_code} {r.data}")


def _assert_same_document_evidence(rec: dict, r, final: str, expected: str) -> None:  # noqa: ANN001
    """공통 전제 — 최종 주소 정확 일치, 실제 폴링, 판독 1회, 판독 전후·끝 주 문서 커밋 1회."""
    assert final == r.current_url == expected, (final, r.current_url, expected)
    assert rec["calls"] == 1, rec
    assert rec["pings_before"] >= 2, rec  # 끝없는 폴링이 실제로 돌았다(networkidle 이 오지 않는 이유)
    assert rec["commits_before"] == rec["commits_after"] == rec["commits"]["count"] == 1, rec


def _stage_two_times_out_early(monkeypatch, rec: dict) -> None:  # noqa: ANN001
    """실제 `/ping` 2회 뒤 2단계(networkidle) 시간 초과를 앞당긴다 — 판독 진입 때 예산이 넉넉히 남는다(시험 안에서만)."""
    from playwright.async_api import Page
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError

    async def early_timeout(self, state=None, **kwargs):  # noqa: ANN001
        assert state == "networkidle", state
        async with asyncio.timeout(0.95):
            while rec["pings"] < 2:
                await asyncio.sleep(0.005)
        raise PlaywrightTimeoutError("Timeout 300ms exceeded.")

    monkeypatch.setattr(Page, "wait_for_load_state", early_timeout)


@pytest.mark.parametrize("path", ["/poll", "/spa"])
async def test_same_document_endless_polling_stays_partial_success(server, path, monkeypatch):
    """원래 두 경로·1200ms. ready 를 읽었으면 (a) 만, 판독이 마감에 걸린 것이 확인될 때만 (b) — 나머지는 RED."""
    rec = _probe_read(monkeypatch, server)
    r, final = await _run(server + path, "networkidle", timeout_ms=1200)
    _assert_same_document_evidence(rec, r, final, server + _FINAL[path])
    _assert_read_outcome(rec, r, final)


@pytest.mark.parametrize("path", ["/poll", "/spa"])
async def test_same_document_read_after_stall_is_conservative_failure(server, path, monkeypatch):
    """원래 판독 직전 150ms 정지 → 진입 잔여 음수, ready=None, (b) 만 (WS-99 실측 재현의 결정적 고정)."""
    rec = _probe_read(monkeypatch, server, pause_s=0.15)
    r, final = await _run(server + path, "networkidle", timeout_ms=1200)
    _assert_same_document_evidence(rec, r, final, server + _FINAL[path])
    assert rec["enter_s"] < 0 and rec["ready"] is None, rec
    assert _is_shape_b(r), (rec, r.error_code, r.data)


@pytest.mark.parametrize("path", ["/poll", "/spa"])
async def test_same_document_read_with_margin_is_strict_partial_success(server, path, monkeypatch):
    """여유 대조 — 실제 폴링 2회 뒤 2단계 시간 초과를 앞당겨 판독 예산을 넉넉히 남긴다. 실제 판독·판정은 그대로, (a) 만."""
    rec = _probe_read(monkeypatch, server)
    _stage_two_times_out_early(monkeypatch, rec)
    r, final = await _run(server + path, "networkidle", timeout_ms=1200)
    _assert_same_document_evidence(rec, r, final, server + _FINAL[path])
    assert rec["enter_s"] > 0 and rec["ready"] in ("interactive", "complete"), rec
    assert _is_shape_a(r, final), (rec, r.error_code, r.data)


# -- 3-1. 오라클 자체의 반례 (WS-107 R1 독립 검증 P1·P2) ---------------------------------------------
# 오라클이 '마감 전에 이미 끝난 판독'·'모양만 같은 실패'를 예산 소진 (b) 로 받아 주면 위 시험은 결함을 놓친다.
# 시험 안에서만 판독·실패 결과를 고장 내고, 같은 오라클(_assert_read_outcome)이 그것을 거부하는지 직접 본다.


def _hanging_read(monkeypatch) -> None:  # noqa: ANN001
    """내부 판독이 끝나지 않는다 — 판독은 바깥 대기(wait_for)의 취소로만 끝난다."""
    from actions import ActionDispatcher

    async def hang(self, page):  # noqa: ANN001
        await asyncio.Event().wait()

    monkeypatch.setattr(ActionDispatcher, "_main_ready_state", hang)


def _hanging_browser_read(monkeypatch, cleanup) -> None:  # noqa: ANN001
    """실제 판독(`_main_ready_state` → `page.evaluate`)은 그대로 두고 브라우저 판독만 끝나지 않게 한다. 취소를 받으면
    **판독 안에서** cleanup() 초만큼 정리한 뒤 다시 던진다(R1 검증 P1 — 정리가 판독 안에 있으면 예외 전파 시각은
    취소 시각보다 늦다). 다른 evaluate 는 원래대로."""
    from playwright.async_api import Page

    original = Page.evaluate

    async def evaluate(self, expression, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        if expression != "document.readyState":
            return await original(self, expression, *args, **kwargs)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(cleanup())
            raise

    monkeypatch.setattr(Page, "evaluate", evaluate)


@pytest.mark.parametrize("cleanup", ["none", "outer", "inner"], ids=["early", "earlyLate", "earlyInner"])
@pytest.mark.parametrize("path", ["/poll", "/spa"])
async def test_oracle_rejects_read_cancelled_before_deadline(server, path, cleanup, monkeypatch):
    """마감 전 조기 취소 — 취소 뒤 정리가 판독 밖(earlyLate)이든 판독 안(earlyInner)이든 반환을 마감 뒤로 늦춰도
    소진이 아니다. 예외 전파 시각이 아니라 **첫 취소 요청 시점** 잔여로 판단한다(R1 P1, R1 검증 P1)."""
    from actions import ActionDispatcher

    end: list = [None]
    if cleanup == "inner":
        loop_time = asyncio.get_running_loop().time
        _hanging_browser_read(monkeypatch, lambda: end[0] - loop_time() + 0.06)  # 판독 안 정리로 마감 너머까지
    else:
        _hanging_read(monkeypatch)

    async def cut_short(self, page, deadline, loop):  # noqa: ANN001
        budget = deadline - loop.time()
        assert budget > 0.2, budget  # 여유 대조와 같은 조건 — 조기 취소가 마감보다 확실히 앞선다
        end[0] = deadline
        try:
            return await asyncio.wait_for(self._main_ready_state(page), budget / 4)
        except TimeoutError:
            if cleanup == "outer":
                await asyncio.sleep(deadline - loop.time() + 0.06)  # 취소 뒤 반환만 마감 너머로
            return None

    monkeypatch.setattr(ActionDispatcher, "_bounded_ready_state", cut_short)
    rec = _probe_read(monkeypatch, server)
    _stage_two_times_out_early(monkeypatch, rec)
    r, final = await _run(server + path, "networkidle", timeout_ms=1200)
    _assert_same_document_evidence(rec, r, final, server + _FINAL[path])
    assert rec["enter_s"] > 0 and rec["cancelled"] and rec["ready"] is None, rec
    assert (rec["leave_s"] <= 0) is (cleanup != "none"), rec  # 반환 잔여만 보면 소진처럼 보인다
    if cleanup == "inner":
        assert rec["cancel_done_s"] <= 0 < rec["cancel_s"], rec  # 전파는 마감 뒤, 첫 취소 요청은 마감 전
    assert _is_shape_b(r), (rec, r.error_code, r.error_message, r.data)  # 응답 모양도 (b) 그대로
    with pytest.raises(AssertionError, match="예산 소진이 아닌데"):
        _assert_read_outcome(rec, r, final)


@pytest.mark.parametrize("cleanup", ["none", "inner"], ids=["deadline", "deadlineInner"])
@pytest.mark.parametrize("path", ["/poll", "/spa"])
async def test_oracle_accepts_read_cancelled_at_deadline(server, path, cleanup, monkeypatch):
    """대조 — 원래 대기가 끝나지 않는 판독을 마감에 실제로 취소하면 (b) 를 받는다. 판독 안 정리(75ms)가 있어도
    (deadlineInner) 첫 취소 요청이 마감에 닿아 있으므로 받는다(R1 검증 P1 의 genuine)."""
    if cleanup == "inner":
        _hanging_browser_read(monkeypatch, lambda: 0.075)
    else:
        _hanging_read(monkeypatch)
    rec = _probe_read(monkeypatch, server)
    _stage_two_times_out_early(monkeypatch, rec)
    r, final = await _run(server + path, "networkidle", timeout_ms=1200)
    _assert_same_document_evidence(rec, r, final, server + _FINAL[path])
    assert rec["enter_s"] > 0 and rec["cancelled"] and rec["ready"] is None and rec["leave_s"] <= 0, rec
    if cleanup == "inner":
        assert rec["cancel_done_s"] < -0.05, rec  # 정리가 실제로 판독 안에서 일어났다
    _assert_read_outcome(rec, r, final)


@pytest.mark.parametrize("field,value", [
    ("error_message", "not a timeout"),
    ("error_message", "Timeout ms exceeded."),
    ("latency_ms", None),
    ("latency_ms", -1.0),
    ("latency_ms", float("inf")),
])
async def test_oracle_rejects_wrong_timeout_failure_shape(server, field, value, monkeypatch):
    """(b) 는 2단계 시간 초과 문구(`Timeout <숫자>ms exceeded.`)와 유한한 비음수 지연값까지 본다(R1 P2, 숫자는 고정 안 함)."""
    from actions import ActionDispatcher

    original = ActionDispatcher._navigate_failure

    def broken(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        result = original(self, *args, **kwargs)
        if field == "error_message":
            result.error_message = value
        else:
            result.data["latency_ms"] = value  # 디스패처 끝 setdefault 가 이 값을 그대로 둔다
        return result

    monkeypatch.setattr(ActionDispatcher, "_navigate_failure", broken)
    rec = _probe_read(monkeypatch, server, pause_s=0.15)
    r, final = await _run(server + "/poll", "networkidle", timeout_ms=1200)
    _assert_same_document_evidence(rec, r, final, server + "/poll")
    assert rec["enter_s"] < 0 and rec["ready"] is None, rec
    assert (r.error_message if field == "error_message" else r.data["latency_ms"]) == value  # 고장이 결과에 남았다
    with pytest.raises(AssertionError):
        _assert_read_outcome(rec, r, final)


# -- 4. 1단계만 쓰는 경로(commit·domcontentloaded) — goto 가 끝났는데 오류 문서면 실패 -------------


class _ErrorDocPage:
    """goto 는 예외 없이 끝났지만 주 프레임이 오류 문서인 페이지(Chromium 이 실제로 그렇게 끝나는 경우의 대역)."""

    url = "chrome-error://chromewebdata/"

    async def goto(self, url, wait_until=None, timeout=None):  # noqa: ANN001
        return None


@pytest.mark.parametrize("wait_until", ["commit", "domcontentloaded"])
async def test_stage_one_only_error_document_is_failure(wait_until):
    from actions import ActionDispatcher, DispatchContext
    from perception import PerceptionEngine

    d = ActionDispatcher(DispatchContext(page=_ErrorDocPage(), engine=PerceptionEngine()))
    r = await d.dispatch(ActionType.NAVIGATE, {"url": "http://127.0.0.1:9/", "wait_until": wait_until,
                                               "timeout_ms": 1000})
    assert r.success is False
    assert r.error_code is ErrorCode.NAVIGATE_TIMEOUT
    assert r.data["nav_failure"]["kind"] == "other"


async def test_stage_one_only_normal_document_unchanged(server):
    r, _ = await _run(server + "/poll", "domcontentloaded")
    assert r.success is True and "load_state" not in r.data and "nav_failure" not in r.data
