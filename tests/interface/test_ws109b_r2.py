"""WS-109 2단계 R2 (#331): 돌려주지 않은 좌표는 장부에 남지 않고, 감시는 끝까지 회수한다.

도구·가짜 모델 서버·화면은 test_ws109b_find_on_screen 의 것을 쓴다.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict

import pytest

from actions import screen_watch
from interface.mcp_server import FIND_TOOL
from test_run_cli import requires_chromium
from test_ws109_screenshot_image import site, wire  # noqa: F401 — fixture
from test_ws109b_find_on_screen import (  # noqa: F401 — fixture
    TOCTOU,
    _click,
    _find,
    _found,
    _hits,
    _reason,
    find,
)
from vision import locate

LIMIT = 2.0
SLACK = 0.4
FIRST, OTHER = '{"x":100,"y":60}', '{"x":200,"y":150}'


def _records(w: Any) -> Dict[Any, Any]:
    return {(name, key): point for name, book in w.backend._found_ledgers().items() for key, point in book.points.items()}


async def _watching(w: Any) -> int:
    """지금 문서에 걸린 감시의 세대. 없으면 0."""
    return await w.backend._dispatcher.isolated_eval("globalThis.__agentBrowserScreenWatch?.gen ?? 0")


async def _settled(w: Any) -> None:
    async with asyncio.timeout(5):
        while w.backend.__dict__.get("_find_late"):
            await asyncio.sleep(0.02)


class _SlowEnd:
    """감시 해제에 들어간 뒤 실제 해제를 delay 초(또는 gate 가 열릴 때까지) 미룬다."""

    def __init__(self, monkeypatch: Any, delay: float) -> None:
        self.delay, self.entered, self.gate = delay, asyncio.Event(), asyncio.Event()
        self.real = real = screen_watch.ScreenWatch.end

        async def end(watch: Any) -> None:
            self.entered.set()
            try:
                await asyncio.wait_for(self.gate.wait(), self.delay)
            except asyncio.TimeoutError:
                pass
            await real(watch)

        self.patch = monkeypatch
        monkeypatch.setattr(screen_watch.ScreenWatch, "end", end)

    def restore(self) -> None:
        self.patch.setattr(screen_watch.ScreenWatch, "end", self.real)


@requires_chromium
@pytest.mark.parametrize("how", ["timeout", "cancel"])
@pytest.mark.parametrize("before", [False, True], ids=["empty", "issued"])
async def test_unreturned_point_leaves_nothing_behind(find, monkeypatch, how, before):  # noqa: F811
    """timeout = 2차 지연 뒤 해제까지 늦어 상한을 넘김, cancel = 해제를 기다리는 중 외부 취소."""
    async with find() as w:
        await w.open()
        kept = None
        if before:  # 앞서 실제로 돌려준 두 좌표 — 하나는 실패할 찾기와 같은 자리
            w.model.script = [FIRST]
            kept = await _found(w, "왼쪽 위 메뉴")
            await _found(w, "지도 확대")
        records = _records(w)
        assert len(records) == (2 if before else 0)

        slow = _SlowEnd(monkeypatch, 0.8)
        monkeypatch.setattr(locate, "TOTAL_TIMEOUT_S", LIMIT if how == "timeout" else 10.0)
        w.model.script = [OTHER, ("sleep", 5)] if how == "timeout" else [OTHER]
        start = time.monotonic()
        job = asyncio.create_task(w.backend.call_server_tool(FIND_TOOL, {"query": "결제하기"}))
        await asyncio.wait_for(slow.entered.wait(), 8)
        if how == "timeout":
            env = await job
            assert time.monotonic() - start <= LIMIT + SLACK
            assert env["success"] and env["data"]["reason"] == "timeout" and "x" not in env["data"], env
        else:
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        assert _records(w) == records  # 돌려주지 않았으니 그대로
        await _settled(w)
        assert _records(w) == records
        assert await _watching(w) == 0 and w.backend._inflight == 0

        slow.restore()
        monkeypatch.setattr(locate, "TOTAL_TIMEOUT_S", 10.0)
        w.model.script = []
        again = await _found(w, "지도 확대")  # 실패한 찾기와 같은 자리, 다른 설명
        assert again["confirmed"] is True
        assert (await _click(w, again))["success"]
        assert await _hits(w) == [["MAP", True, 200, 150]]
        if before:
            assert _records(w) == records
            assert (await _click(w, kept))["success"]
            assert len(await _hits(w)) == 2


@requires_chromium
async def test_points_really_returned_still_lock(find):  # noqa: F811
    async with find() as w:
        await w.open()
        at = await _found(w, "지도 확대")
        assert (await _find(w, "결제하기"))["data"]["reason"] == "point_locked"
        assert (await _click(w, at))["error_code"] == TOCTOU


@requires_chromium
async def test_late_end_does_not_stop_the_next_watch(find, monkeypatch):  # noqa: F811
    """취소된 찾기의 해제가 다음 찾기의 감시가 걸린 뒤에 닿는다 — 새 감시는 살아서 그 뒤의 변경을 잡는다."""
    async with find() as w:
        await w.open()
        slow = _SlowEnd(monkeypatch, 30)
        job = asyncio.create_task(w.backend.call_server_tool(FIND_TOOL, {"query": "결제하기"}))
        await asyncio.wait_for(slow.entered.wait(), 8)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        old = await _watching(w)
        slow.restore()
        seen = []

        async def on_request(n: int) -> None:
            if seen:
                return
            seen.append(await _watching(w))  # 새 찾기의 1차를 보낸 뒤
            slow.gate.set()
            await _settled(w)
            seen.append(await _watching(w))
            await w.page.evaluate("(() => { const i = document.createElement('input'); i.type = 'password';"
                                  " document.body.append(i); i.remove(); })()")

        w.model.on_request = on_request
        sent = w.model.calls
        env = await _find(w, "지도 확대")
        assert old and seen[0] > old and seen[1] == seen[0]
        assert _reason(env) == "sensitive_field" and w.model.calls == sent + 1
        await _settled(w)
        assert await _watching(w) == 0 and not _records(w)


@requires_chromium
@pytest.mark.parametrize("change, why", [("epoch", "page_changed"), ("human", "human_control")])
async def test_state_is_read_again_after_the_cleanup(find, monkeypatch, change, why):  # noqa: F811
    """해제를 기다리는 동안 문서·상태가 바뀌었으면 발행하지 않는다."""
    async with find() as w:
        await w.open()
        slow = _SlowEnd(monkeypatch, 5)
        job = asyncio.create_task(w.backend.call_server_tool(FIND_TOOL, {"query": "지도 확대"}))
        await asyncio.wait_for(slow.entered.wait(), 8)
        if change == "epoch":
            w.backend._engine.bump_epoch("test")
        else:
            w.backend._gate.clear()
        slow.gate.set()
        env = await job
        w.backend._gate.set()
        assert _reason(env) == why and not _records(w)


@requires_chromium
async def test_past_the_limit_at_the_last_read_is_a_timeout(find, monkeypatch):  # noqa: F811
    """이벤트 루프가 막혀 바깥 제한 시간이 늦게 울려도, 상한을 넘겼으면 적지도 돌려주지도 않는다."""
    from interface import server_find

    async with find() as w:
        await w.open()
        await _found(w, "왼쪽 위 메뉴")
        records, real = _records(w), server_find.top_loader

        async def late(*a: Any) -> str:
            out = await real(*a)
            time.sleep(LIMIT)
            return out

        monkeypatch.setattr(server_find, "top_loader", late)
        monkeypatch.setattr(locate, "TOTAL_TIMEOUT_S", LIMIT)
        w.model.script = ['{"x":100,"y":60}']
        env = await w.backend.call_server_tool(FIND_TOOL, {"query": "지도 확대"})
        assert env["data"]["reason"] == "timeout" and "x" not in env["data"]
        assert _records(w) == records
