"""화면에서 찾은 좌표의 발행 장부와 '아직 그 화면인가' 비교 (WS-109 2단계, #331).

click(x, y, epoch) 계약에는 어느 찾기의 좌표인지 적을 자리가 없다. 그래서 서버가 (epoch, x, y) 마다 그때 모델에게 보낸 그림의
주변 조각(192 CSS 픽셀 정사각형, 무손실 완전일치)·문서·스크롤·화면 크기를 기억했다가, 그 좌표의 클릭이 오면 누르기 전에 지금
화면과 비교한다. 같은 자리가 다른 화면이나 다른 설명으로 다시 나오면 새 문서가 열릴 때까지 잠근다.

장부에는 그림도 설명 원문도 두지 않는다 — 조각과 설명은 이 프로세스의 열쇠로 만든 HMAC 지문만 남긴다.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import secrets
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Dict, Optional, Tuple

from actions.page_image import PageImage, capture_page

PATCH_PX = 192
ZOOM_W, ZOOM_H, ZOOM = 240, 160, 4
#: 작업 공간 하나의 장부 상한. 넘으면 새 좌표를 내지 않는다(옛 것을 지우면 그 좌표가 일반 클릭으로 풀린다).
MAX_POINTS = 256
#: 클릭 전 비교 한 번의 시간 상한(초).
COMPARE_TIMEOUT_S = 5.0

_KEY = secrets.token_bytes(32)

#: (b64, x, y, patch, zw, zh, zoom) → {patch: 조각의 RGBA b64, size: [w, h], zoom: 원을 그린 확대 PNG b64 | null}
_CUT_FN = """async function (b64, x, y, patch, zw, zh, zoom) {
  const opts = {colorSpaceConversion: "none"};
  const src = await createImageBitmap(new Blob([Uint8Array.from(atob(b64), (c) => c.charCodeAt(0))], {type: "image/png"}), opts);
  const W = src.width, H = src.height, half = patch / 2;
  const text = async (blob) => {
    const url = await new Promise((ok, no) => {
      const r = new FileReader(); r.onload = () => ok(r.result); r.onerror = no; r.readAsDataURL(blob);
    });
    return url.slice(url.indexOf(",") + 1);
  };
  const l = Math.max(0, x - half), t = Math.max(0, y - half), w = Math.min(W, x + half) - l, h = Math.min(H, y + half) - t;
  const g = new OffscreenCanvas(w, h).getContext("2d", {willReadFrequently: true});
  g.drawImage(src, -l, -t);
  const out = {size: [w, h], patch: await text(new Blob([g.getImageData(0, 0, w, h).data])), zoom: null};
  if (zoom) {
    zw = Math.min(zw, W); zh = Math.min(zh, H);
    const zl = Math.min(Math.max(x - Math.floor(zw / 2), 0), W - zw), zt = Math.min(Math.max(y - Math.floor(zh / 2), 0), H - zh);
    const c = new OffscreenCanvas(zw * zoom, zh * zoom), z = c.getContext("2d");
    z.imageSmoothingQuality = "high";
    z.drawImage(src, zl, zt, zw, zh, 0, 0, zw * zoom, zh * zoom);
    z.strokeStyle = "#f0f"; z.lineWidth = 5;
    z.beginPath(); z.arc((x - zl) * zoom, (y - zt) * zoom, 24, 0, Math.PI * 2); z.stroke();
    out.zoom = await text(await c.convertToBlob({type: "image/png"}));
  }
  return out;
}"""


def _mark(data: bytes) -> str:
    return hmac.new(_KEY, data, hashlib.sha256).hexdigest()


def intent_mark(query: str) -> str:
    return _mark(query.casefold().encode("utf-8", "surrogatepass"))


@dataclass(frozen=True)
class FoundPoint:
    """발행한 좌표 하나(바뀌지 않는 기록). find_id 는 승인 증표를 이 기록에 묶는 불투명 값."""

    find_id: str
    epoch: int
    x: int
    y: int
    loader: str
    view: Tuple[int, ...]
    patch: str
    intent: str
    #: 설명만으로 본 위험 등급(security.RiskLevel)과 걸린 낱말(고정 표의 낱말 — 설명 원문이 아니다).
    risk: Any
    keyword: str
    locked: bool = False

    def same(self, other: "FoundPoint") -> bool:
        return (self.view, self.patch, self.intent) == (other.view, other.patch, other.intent)


class PointLedger:
    """작업 공간 하나의 발행 장부."""

    def __init__(self) -> None:
        self.points: Dict[Tuple[int, int], FoundPoint] = {}

    def prune(self, epoch: int, loader: str) -> None:
        """지금 epoch 도 지금 문서도 아닌 기록만 지운다."""
        self.points = {k: p for k, p in self.points.items() if p.epoch == epoch or p.loader == loader}

    @property
    def full(self) -> bool:
        return len(self.points) >= MAX_POINTS

    def issue(self, point: FoundPoint) -> Optional[FoundPoint]:
        """좌표를 발행한다. 같은 문서에서 같은 자리가 다른 화면·다른 설명으로 이미 나갔으면 잠그고 None."""
        key = (point.x, point.y)
        old = self.points.get(key)
        if old is not None and old.loader == point.loader and (old.locked or old.epoch == point.epoch):
            if not old.locked and old.same(point):
                return old
            self.points[key] = replace(old, epoch=point.epoch, locked=True)
            return None
        if old is None and self.full:
            return None
        self.points[key] = point
        return point


def new_find_id() -> str:
    return secrets.token_hex(8)


async def capture_viewport(dispatcher: Any, page: Any) -> PageImage:
    """최상위 화면 한 장 — take_screenshot 과 같은 가림·영역 확인(1단계). 확신할 수 없으면 CaptureRefused."""
    return await capture_page(dispatcher, page, lambda: page.screenshot(scale="css", caret="initial"))


def view_of(image: PageImage) -> Tuple[int, ...]:
    return image.width, image.height, image.scroll_x, image.scroll_y, image.viewport_width, image.viewport_height


async def cut_patch(dispatcher: Any, page: Any, png: bytes, x: int, y: int, zoom: bool = False) -> Tuple[str, bytes]:
    """(좌표 주변 조각의 지문, 원을 그린 확대 PNG — zoom 일 때만). 페이지의 격리 world 에서 그림을 푼다."""
    cdp = await dispatcher._gate_cdp_for(page)
    args = [base64.b64encode(png).decode("ascii"), x, y, PATCH_PX, ZOOM_W, ZOOM_H, ZOOM if zoom else 0]

    async def run(context_id: int) -> Any:
        return await cdp.send("Runtime.callFunctionOn", {
            "functionDeclaration": _CUT_FN, "executionContextId": context_id, "returnByValue": True, "awaitPromise": True,
            "arguments": [{"value": a} for a in args]})

    got = await dispatcher._in_gate_world(cdp, "", run)
    if got is None or got.get("exceptionDetails"):
        raise RuntimeError("cut")
    value = got["result"]["value"]
    width, height = value["size"]
    pixels = base64.b64decode(value["patch"], validate=True)
    if len(pixels) != width * height * 4:
        raise RuntimeError("cut")
    return _mark(b"%dx%d:" % (width, height) + pixels), base64.b64decode(value["zoom"] or "")


async def top_loader(dispatcher: Any, page: Any) -> str:
    """최상위 문서의 loaderId(새 문서면 바뀐다)."""
    return str((await dispatcher._frame_loader(await dispatcher._gate_cdp_for(page), ""))[1] or "")


async def screen_changed(dispatcher: Any, point: FoundPoint) -> Optional[str]:
    """지금 화면이 그 좌표를 찾은 화면과 다르면 고정 사유, 같으면 None. 확인하지 못해도 사유를 낸다."""
    page = dispatcher._top_page()

    async def compare() -> Optional[str]:
        image = await capture_viewport(dispatcher, page)
        patch, _ = await cut_patch(dispatcher, page, image.png, point.x, point.y)
        if await top_loader(dispatcher, page) != point.loader:
            return "문서가 바뀜"
        if view_of(image) != point.view:
            return "스크롤이나 화면 크기가 바뀜"
        return None if patch == point.patch else "좌표 주변 화면이 바뀜"

    try:
        return await asyncio.wait_for(compare(), COMPARE_TIMEOUT_S)
    except Exception:  # noqa: BLE001 — 캡처·판독 실패 = 같은 화면이라고 말할 수 없다
        return "지금 화면을 확인하지 못함"


#: 이 호출이 누르려는 '찾은 좌표'(서버가 그 호출 동안만 넣는다). 없으면 디스패처의 좌표 클릭은 예전 그대로다.
CLICKING: ContextVar[Optional[FoundPoint]] = ContextVar("agent_browser_found_point", default=None)
