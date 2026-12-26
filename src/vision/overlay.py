"""SoM 오버레이 렌더러 (PRD §3.1 Tier-2, Stage 4 Task 3).

태그 없는 화면을 한 장 찍고, 후보 bbox 좌상단에 해당하는 **그 그림의 픽셀 위에** 태그 라벨을 그린다.

설계 결정:
* 뷰포트를 계약값 1280×720으로 **강제**한다 — `SOM_IMAGE_TOKENS_PER_CAPTURE`
  (1,600토큰/장) 산정 기준이므로 캡처 크기가 달라지면 예산이 틀어진다.
* 페이지 DOM 을 바꾸지 않는다(WS-109 R1). 라벨을 DOM 에 넣으면 `body:last-child`
  같은 CSS 가 풀려 배치가 바뀌고, 가림 자리와 찍힌 자리가 어긋난다.
* 민감 칸 가림·크기 확인은 일반 캡처와 같은 `actions.page_image.capture_page` 가 한다.
* 에포크는 올리지 않는다 — 기존 `@eN` 핸들은 그대로 유효하다(관찰 무효화 방지).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Sequence

from contracts import thresholds
from vision.candidates import SomCandidate

if TYPE_CHECKING:
    from actions.page_image import PageImage


async def ensure_viewport(page: Any) -> None:
    target = {
        "width": thresholds.VIEWPORT_WIDTH,
        "height": thresholds.VIEWPORT_HEIGHT,
    }
    if getattr(page, "viewport_size", None) != target:
        await page.set_viewport_size(target)


async def capture_som(dispatcher: Any, page: Any, candidates: Sequence[SomCandidate]) -> "PageImage":
    """태그를 얹고 민감 칸을 가린 뷰포트 한 장. 가림·좌표를 확신할 수 없으면 CaptureRefused."""
    from actions.page_image import capture_page

    await ensure_viewport(page)
    # full_page=False — 뷰포트 크기가 곧 토큰 산정 기준이다. scale="css" — 이미지 픽셀 = 뷰포트 좌표.
    # caret="initial" — 기본값은 입력칸마다 style 을 고쳐 페이지 DOM 을 바꾼다.
    return await capture_page(
        dispatcher, page, lambda: page.screenshot(type="png", full_page=False, scale="css", caret="initial"),
        labels=[{"tag": c.tag, "x": c.bbox.x, "y": c.bbox.y} for c in candidates])


async def render_som(page: Any, candidates: Sequence[SomCandidate]) -> bytes:
    """디스패처 없이 쓰는 `capture_som` — 태그 라벨을 얹은 뷰포트 PNG 를 반환한다.

    후보가 비어 있으면 라벨 없는 일반 스크린샷을 반환한다 — 순수 Canvas
    페이지에서 좌표 모드로 넘어갈 때 VLM에 보낼 원본이 필요하다.
    """
    from actions import ActionDispatcher, DispatchContext
    from perception import PerceptionEngine

    dispatcher = ActionDispatcher(DispatchContext(page=page, engine=PerceptionEngine()))
    return (await capture_som(dispatcher, page, candidates)).png
