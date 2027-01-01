"""take_screenshot 이 찍은 **바로 그 캡처**를 안전한 PNG 로 만든다 (WS-109 1단계, #331).

흐름: 민감 칸 판독 → 캡처 한 번(Playwright, `scale="css"`) → 민감 칸 재판독 → 가림·(전체 캡처만) 축소 → 되읽어 확인.

* 좌표: 일반 캡처의 이미지 픽셀 = 최상위 뷰포트 CSS 픽셀 = `click(x, y)` 좌표. 전체 캡처는 문서 원점의 열람용.
  Playwright 는 스크롤 값이 음수인 문서(오른쪽에서 왼쪽으로 쓰는 넓은 문서 등)에서 화면이 아닌 곳을 찍는다 — 그 자리가 실제
  화면과 다르면 화면에 떠 있는 그림을 그대로 받는다(`_surface_png`). 앞뒤로 화면이 움직였으면 거부.
* 가림: 비밀번호·인증번호 등 민감 칸(Enter 게이트와 같은 판정표)을 모든 프레임·open shadow 에서 찾아 **캡처된 픽셀 위에**
  불투명하게 칠한다. 페이지 DOM 은 바꾸지 않는다(판독·합성은 격리 world, SoM 태그도 픽셀 위에 그린다).
* 못 찾거나(프레임 판독 실패) 자리를 확신할 수 없거나(캡처 앞뒤 자리가 다름, 원근 변형) 크기를 확인할 수 없으면
  `CaptureRefused` — 이미지를 주지 않는다. 다시 찍지 않는다.

한계(docs/limitations.md): 판독과 판독 사이에만 나타났다 사라진 칸, closed shadow root 안, 칸이 아닌 곳에 그려진 글자(본문·캔버스·
그림)는 가리지 못한다.
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

#: 캡처 전 면적 상한(CSS 픽셀).
MAX_AREA_PX = 16_000_000
#: 전달하는 PNG 상한.
MAX_PNG_BYTES = 4 * 1024 * 1024
#: 한 변 상한 — 창 있는 Chromium 은 16,384픽셀을 넘으면 그림이 처음부터 되풀이된다(실측).
MAX_SURFACE_SIDE_PX = 16_384
#: 전체 캡처의 한 변 — 이보다 길면 축소한다(주요 비전 모델 API 가 8,000px 넘는 그림을 거부한다).
MAX_FULL_SIDE_PX = 8_000
#: 축소해도 이 비율보다 작아져야 하면 읽을 수 없는 그림이므로 거부한다.
MIN_SCALE = 0.1
#: 판독·합성 한 단계의 시간 상한(초) — 멈춘 페이지가 호출을 붙잡지 않게.
STEP_TIMEOUT_S = 15.0
#: 자식 프레임이 지금 화면을 그릴 때까지 기다리는 상한(초).
PAINT_WAIT_S = 0.5
#: 가림 여백(CSS 픽셀)과 캡처 앞뒤 자리 허용 오차.
MASK_PAD_PX = 2.0
MOVE_TOLERANCE_PX = 1.0
MAX_FIELDS = 2_000
MAX_FRAMES = 200

Rect = Tuple[float, float, float, float]  # x0, y0, x1, y1
Point = Tuple[float, float]
Mapping = Callable[[float, float], Point]


class CaptureRefused(Exception):
    """이미지를 돌려주지 않는 이유(고정 문구 — 페이지 글자를 담지 않는다)."""


@dataclass
class PageImage:
    """가림·축소를 마친 한 장과 좌표 정보(CSS 픽셀)."""

    png: bytes
    width: int
    height: int
    full_page: bool = False
    masked: int = 0
    scale: float = 1.0
    page_width: int = 0
    page_height: int = 0
    scroll_x: int = 0
    scroll_y: int = 0
    viewport_width: int = 0
    viewport_height: int = 0


class ImageBuffer:
    """MCP 호출 하나가 소유하는 이미지 자리. 닫힌 뒤(호출이 끝나거나 취소된 뒤) 들어오는 이미지는 버린다."""

    def __init__(self) -> None:
        self.image: Optional[PageImage] = None
        self.closed = False

    def put(self, image: PageImage) -> None:
        if not self.closed:
            self.image = image

    def clear(self) -> None:
        self.image = None

    def close(self) -> None:
        self.closed = True
        self.image = None


#: 이 호출의 이미지 자리. MCP 바깥 호출만 연다 — run 루프·레시피·묶음 안쪽 캡처는 자리가 없어 이미지를 남기지 않는다.
IMAGE_BUFFER: ContextVar[Optional[ImageBuffer]] = ContextVar("agent_browser_image_buffer", default=None)


def offer_image(image: PageImage) -> None:
    buffer = IMAGE_BUFFER.get()
    if buffer is not None:
        buffer.put(image)


def drop_image() -> None:
    buffer = IMAGE_BUFFER.get()
    if buffer is not None:
        buffer.clear()


def png_size(png: bytes) -> Tuple[int, int]:
    """PNG 머리(IHDR)의 (너비, 높이). PNG 가 아니면 CaptureRefused."""
    if len(png) < 33 or png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
        raise CaptureRefused("캡처 결과가 PNG 가 아닙니다")
    width, height = struct.unpack(">II", png[16:24])
    return int(width), int(height)


# -- 민감 칸 판독 (프레임마다, 격리 world) ------------------------------------------------------------

#: {data: {w,h,dw,dh,zoom,count,more,fields:[...]}, owners: [보이는 iframe 요소...]}. open shadow 를 모두 따라간다.
_SURVEY_JS = """(() => {
  const SET = "__SET__", MAX = __MAX__, fields = [], owners = [];
  const skip = new Set(["hidden", "submit", "button", "reset", "image", "checkbox", "radio", "range", "color", "file"]);
  const kind = 'input,textarea,select,[contenteditable],[role="textbox"],[role="combobox"],[role="searchbox"],' +
    '[role="spinbutton"],iframe,frame,object,embed';
  const shown = (el, r) => r.width > 0 && r.height > 0 &&
    (typeof el.checkVisibility !== "function" || el.checkVisibility({visibilityProperty: true}));
  const cut = (v) => String(v || "").slice(0, 200);
  const attr = (el, n) => cut(el.getAttribute(n));
  const concealed = (el) => {
    for (let w = globalThis, i = 0; i < 40; i++) {
      try { const s = w[SET]; if (s && typeof s.has === "function" && s.has(el)) return true; } catch (e) {}
      let up = null;
      try { up = w.parent; } catch (e) {}
      if (!up || up === w) return false;
      w = up;
    }
    return false;
  };
  let more = false;
  const roots = [document];
  while (roots.length) {
    const root = roots.pop();
    const single = [...root.querySelectorAll('input[maxlength="1"]')].filter((el) => !skip.has(el.type)).length;
    for (const el of root.querySelectorAll("*")) {
      if (el.shadowRoot) roots.push(el.shadowRoot);
      if (!el.matches(kind)) continue;
      const tag = el.localName, r = el.getBoundingClientRect();
      if (!shown(el, r)) continue;
      if (["iframe", "frame", "object", "embed"].includes(tag)) { owners.push(el); continue; }
      if (tag === "input" && skip.has(el.type)) continue;
      if (fields.length >= MAX) { more = true; break; }
      const texts = ["aria-label", "title", "placeholder"].map((n) => attr(el, n));
      try { for (const l of el.labels || []) texts.push(cut(l.textContent)); } catch (e) {}
      for (const id of attr(el, "aria-labelledby").split(/\\s+/).slice(0, 5)) {
        const l = id && root.getElementById ? root.getElementById(id) : null;
        if (l) texts.push(cut(l.textContent));
      }
      fields.push({
        password: tag === "input" && el.type === "password", concealed: concealed(el),
        split: tag === "input" && el.maxLength === 1 && single >= 4, autocomplete: attr(el, "autocomplete"),
        texts: texts.concat(["id", "name", "class", "data-testid"].map((n) => attr(el, n))).filter(Boolean),
        rect: [r.left, r.top, r.right, r.bottom],
      });
    }
  }
  const d = document.documentElement, b = document.body || d, vv = globalThis.visualViewport;
  const most = (k) => Math.max(...["scroll", "offset", "client"].flatMap((p) => [b[p + k] || 0, d[p + k] || 0]));
  return {owners, data: {w: innerWidth, h: innerHeight, dw: most("Width"), dh: most("Height"),
                         zoom: vv ? vv.scale : 1, more, count: owners.length, fields}};
})()"""


_PAINTED_JS = "new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(() => done(true), 0))))"


@dataclass
class _Survey:
    """한 시점의 화면: 최상위 치수와 민감 칸 자리(최상위 뷰포트 CSS 좌표)."""

    loader: str
    width: float
    height: float
    scroll_x: float
    scroll_y: float
    page_width: float
    page_height: float
    #: Playwright 의 일반 캡처가 찍을 자리가 실제 화면과 같은가.
    aligned: bool = True
    masks: List[Rect] = field(default_factory=list)


def is_sensitive_entry(entry: Dict[str, Any]) -> bool:
    """판독한 칸이 민감 칸인가 — Enter 게이트의 민감 칸 표(server_hitl)를 그대로 쓴다. 한 글자 칸이 넷 이상이면 인증번호로 본다."""
    from interface.server_hitl import _enter_autocomplete_hit, _enter_words_hit

    if entry.get("password") is True or entry.get("concealed") is True or entry.get("split") is True:
        return True
    if _enter_autocomplete_hit(entry.get("autocomplete")):
        return True
    return any(_enter_words_hit(str(text)) for text in entry.get("texts") or ())


def _affine(quad: Sequence[float], width: float, height: float) -> Mapping:
    """프레임 안 좌표 → 그 프레임 내용 상자(quad 4점)가 놓인 좌표. 평행사변형이 아니면(원근 변형) 쓸 때 거부."""
    if len(quad) != 8 or width <= 0 or height <= 0:
        raise CaptureRefused("프레임 자리를 읽지 못했습니다")
    x0, y0, x1, y1, x2, y2, x3, y3 = (float(v) for v in quad)
    flat = abs(x1 + x3 - x0 - x2) <= 1.0 and abs(y1 + y3 - y0 - y2) <= 1.0

    def apply(x: float, y: float) -> Point:
        if not flat:
            raise CaptureRefused("원근 변형된 프레임 안 민감 칸의 자리를 확신할 수 없습니다")
        u, v = x / width, y / height
        return x0 + u * (x1 - x0) + v * (x3 - x0), y0 + u * (y1 - y0) + v * (y3 - y0)

    return apply


def _bounds(points: Sequence[Point]) -> Rect:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _clip(rect: Rect, area: Rect) -> Optional[Rect]:
    out = (max(rect[0], area[0]), max(rect[1], area[1]), min(rect[2], area[2]), min(rect[3], area[3]))
    return out if out[2] > out[0] and out[3] > out[1] else None


def _corners(rect: Rect) -> List[Point]:
    return [(rect[0], rect[1]), (rect[2], rect[1]), (rect[2], rect[3]), (rect[0], rect[3])]


class _Surveyor:
    """최상위 페이지의 민감 칸 판독기. CDP 세션·격리 world 는 디스패처의 게이트 것(가림 표식 집합을 공유)을 쓴다."""

    def __init__(self, dispatcher: Any, page: Any, full_page: bool) -> None:
        self.dispatcher = dispatcher
        self.page = page
        self.full_page = full_page
        self.sessions: Dict[str, Tuple[Any, set]] = {}
        self.visited = 0
        #: 화면에 보이는 자식 프레임 [(세션, frameId)] — settle 이 기다린다.
        self.children: List[Tuple[Any, str]] = []

    @staticmethod
    def _tree_ids(tree: Dict[str, Any]) -> List[str]:
        out, stack = [], [tree]
        while stack:
            node = stack.pop()
            out.append(str((node.get("frame") or {}).get("id") or ""))
            stack.extend(node.get("childFrames") or [])
        return out

    async def _open_oopif(self, frame: Any) -> None:
        for _ in range(2):
            session = await self.dispatcher._select_oopif_cdp(self.page, frame)
            if session is None:
                return  # 최상위와 같은 프로세스
            try:
                sub = self._tree_ids((await session.send("Page.getFrameTree")).get("frameTree") or {})
            except Exception:  # noqa: BLE001 — 프로세스가 바뀐 프레임의 옛 세션: 버리고 한 번 새로 연다(화면에 보이는데 못 읽으면 거부)
                self.dispatcher.__dict__.get("_select_oopif_sessions", {}).pop(id(frame), None)
                continue
            self.sessions[sub[0]] = (session, set(sub))
            return

    async def survey(self) -> _Survey:
        cdp = await self.dispatcher._gate_cdp_for(self.page)
        tree = (await cdp.send("Page.getFrameTree")).get("frameTree") or {}
        ids = self._tree_ids(tree)
        self.sessions = {}
        frames = list(self.page.frames)[1:]
        if len(frames) >= len(ids):  # 최상위 세션 트리에 없는 프레임이 있다 = 다른 프로세스 프레임(OOPIF)
            for frame in frames:
                await self._open_oopif(frame)
        self.visited = 0
        self.children = []
        data, owners = await self._read(cdp, ids[0])
        if data["zoom"] != 1:
            raise CaptureRefused("화면이 손가락 확대 상태라 좌표를 확신할 수 없습니다")
        # 문서 그림의 왼쪽 위에서 잰 화면 위치 — 오른쪽에서 왼쪽으로 쓰는 문서는 scrollX 가 0 이하라 그대로 쓰면 어긋난다(실측).
        metrics = await cdp.send("Page.getLayoutMetrics")
        at, shot_at = metrics["cssLayoutViewport"], metrics["cssVisualViewport"]
        out = _Survey(
            loader=str((tree.get("frame") or {}).get("loaderId") or ""), width=data["w"], height=data["h"],
            scroll_x=float(at["pageX"]), scroll_y=float(at["pageY"]), page_width=data["dw"], page_height=data["dh"],
            aligned=all(abs(float(at[k]) - float(shot_at[k])) < 0.01 for k in ("pageX", "pageY")),
        )
        area: Rect = (0.0, 0.0, out.width, out.height)
        if self.full_page:
            area = (-out.scroll_x, -out.scroll_y, out.page_width - out.scroll_x, out.page_height - out.scroll_y)

        def same(x: float, y: float) -> Point:
            return x, y

        await self._collect(cdp, set(ids), data, owners, same, same, area, out.masks)
        return out

    async def settle(self) -> None:
        """자식 프레임의 지금 화면이 실제로 그려질 때까지 두 프레임(최대 PAINT_WAIT_S) 기다린다. 자식 프레임이 없으면 왕복 0.

        다른 출처 프레임은 화면 밖에서 그리기를 멈추고(같은 프로세스여도), 다른 프로세스면 그림이 따로 만들어져 최상위 캡처보다
        늦을 수 있다 — 막 스크롤한 뒤 찍으면 옛 그림이 나온다(실측). 가림은 새 자리, 픽셀은 옛 자리가 되면 샌다.
        스크립트가 꺼진 프레임(sandbox)은 그림 신호를 받지 못해 상한까지 기다린다."""

        async def painted(cdp: Any, frame_id: str) -> None:
            async def run(context_id: int) -> Any:
                return await cdp.send("Runtime.evaluate", {
                    "expression": _PAINTED_JS, "contextId": context_id, "awaitPromise": True, "returnByValue": True})

            try:
                await asyncio.wait_for(self.dispatcher._in_gate_world(cdp, frame_id, run), PAINT_WAIT_S)
            except asyncio.TimeoutError:
                pass

        await asyncio.gather(*(painted(*child) for child in self.children))

    async def _read(self, cdp: Any, frame_id: str) -> Tuple[Dict[str, Any], List[Tuple[str, List[float]]]]:
        """한 프레임의 판독 결과와 보이는 자식 프레임 [(frameId, 내용 상자 quad — 그 세션 좌표)]."""
        from actions.dispatcher import _CONCEALED_SET

        self.visited += 1
        if self.visited > MAX_FRAMES:
            raise CaptureRefused("프레임이 너무 많아 민감 칸을 다 확인하지 못했습니다")
        expression = _SURVEY_JS.replace("__SET__", _CONCEALED_SET).replace("__MAX__", str(MAX_FIELDS))

        async def run(context_id: int) -> Any:
            res = await cdp.send("Runtime.evaluate", {"expression": expression, "contextId": context_id})
            root = (res.get("result") or {}).get("objectId")
            if res.get("exceptionDetails") or not root:
                raise CaptureRefused("프레임의 민감 칸을 읽지 못했습니다")

            async def on_root(function: str, by_value: bool, *args: Any) -> Dict[str, Any]:
                got = await cdp.send("Runtime.callFunctionOn", {
                    "objectId": root, "functionDeclaration": function, "returnByValue": by_value,
                    "arguments": [{"value": a} for a in args]})
                if got.get("exceptionDetails"):
                    raise CaptureRefused("프레임의 민감 칸을 읽지 못했습니다")
                return got.get("result") or {}

            try:
                data = (await on_root("function () { return this.data; }", True)).get("value")
                children: List[Tuple[str, List[float]]] = []
                for index in range(int(data["count"])):
                    owner = (await on_root("function (i) { return this.owners[i]; }", False, index)).get("objectId")
                    node = (await cdp.send("DOM.describeNode", {"objectId": owner})).get("node") or {}
                    child_id = str(node.get("frameId") or "")
                    if child_id:  # 없으면 문서를 담지 않은 object·embed
                        model = (await cdp.send("DOM.getBoxModel", {"objectId": owner})).get("model") or {}
                        children.append((child_id, list(model.get("content") or [])))
                return data, children
            finally:
                await cdp.send("Runtime.releaseObject", {"objectId": root})

        got = await self.dispatcher._in_gate_world(cdp, frame_id, run)
        data, children = got if got is not None else ({"more": True}, [])
        if data.get("more"):
            raise CaptureRefused("프레임의 민감 칸을 다 읽지 못했습니다")
        return data, children

    async def _collect(self, cdp: Any, ids: set, data: Dict[str, Any], owners: List[Tuple[str, List[float]]],
                       to_session: Mapping, to_top: Mapping, area: Rect, masks: List[Rect]) -> None:
        """data(한 프레임)의 민감 칸을 최상위 좌표로 옮겨 masks 에 넣고 보이는 자식 프레임으로 내려간다.

        to_session: 이 프레임 → 이 CDP 세션 좌표, to_top: 세션 → 최상위. area: 이 프레임이 실제로 보이는 범위(최상위 좌표)."""
        for entry in data["fields"]:
            if is_sensitive_entry(entry):
                box = _bounds([to_top(*to_session(x, y)) for x, y in _corners(tuple(entry["rect"]))])
                seen = _clip((box[0] - MASK_PAD_PX, box[1] - MASK_PAD_PX, box[2] + MASK_PAD_PX, box[3] + MASK_PAD_PX), area)
                if seen is not None:
                    masks.append(seen)
        for child_id, quad in owners:
            if len(quad) != 8:
                raise CaptureRefused("프레임 자리를 읽지 못했습니다")
            seen = _clip(_bounds([to_top(quad[i], quad[i + 1]) for i in range(0, 8, 2)]), area)
            if seen is None:
                continue  # 이 캡처에 찍히지 않는 프레임
            if child_id in ids:
                self.children.append((cdp, child_id))
                child, grand = await self._read(cdp, child_id)
                if child["w"] > 0 and child["h"] > 0:
                    await self._collect(cdp, ids, child, grand, _affine(quad, child["w"], child["h"]), to_top, seen, masks)
                continue
            other = self.sessions.get(child_id)
            if other is None:
                raise CaptureRefused("화면에 보이는 프레임 하나를 읽지 못했습니다")
            self.children.append((other[0], child_id))
            child, grand = await self._read(other[0], child_id)
            if child["w"] > 0 and child["h"] > 0:
                into = _affine(quad, child["w"], child["h"])

                def above(x: float, y: float, into: Mapping = into) -> Point:
                    return to_top(*into(x, y))

                await self._collect(other[0], other[1], child, grand, lambda x, y: (x, y), above, seen, masks)


# -- 가림·축소·태그 (캡처된 픽셀 위에서, 격리 world) -------------------------------------------------------

#: SoM 태그를 그림 위에 불투명하게 그린다. 좌상단이 그림 밖이면 안으로 당긴다. 페이지 그림(src)에는 닿지 않는다.
_TAGS_JS = """(g, labels) => {
  g.font = "bold 12px monospace"; g.textBaseline = "middle";
  for (const it of labels) {
    const x = Math.max(0, Math.round(it.x)), y = Math.max(0, Math.round(it.y));
    const tw = Math.ceil(g.measureText(it.tag).width) + 8;
    g.fillStyle = "#000"; g.fillRect(x, y, tw, 18);
    g.fillStyle = "#ffeb3b"; g.fillRect(x + 1, y + 1, tw - 2, 16);
    g.fillStyle = "#000"; g.fillText(it.tag, x + 4, y + 9);
  }
}"""

#: this 없음. (b64, 원래 크기 [w,h](CSS 픽셀), masks[[x0,y0,x1,y1] CSS 픽셀], labels[{tag,x,y}], limit, side, minScale, shrink)
#: → {b64, scale, masked} | {why}. scale 은 반올림하지 않은 축소비(두 축 공통).
_COMPOSE_JS = """async (b64, base, masks, labels, limit, side, minScale, shrink) => {
  const blobOf = (t) => new Blob([Uint8Array.from(atob(t), (c) => c.charCodeAt(0))], {type: "image/png"});
  const opts = {colorSpaceConversion: "none"};
  const canvas = (w, h) => {
    const c = new OffscreenCanvas(w, h);
    return [c, c.getContext("2d", {willReadFrequently: true})];
  };
  const src = await createImageBitmap(blobOf(b64), opts);
  const [W, H] = base;
  let scale = shrink ? Math.min(1, side / W, side / H) : 1;
  const paint = () => {
    const w = Math.max(1, Math.round(W * scale)), h = Math.max(1, Math.round(H * scale));
    const [c, g] = canvas(w, h);
    g.imageSmoothingQuality = "high";
    g.drawImage(src, 0, 0, w, h);
    const kx = w / W, ky = h / H, boxes = [];
    g.fillStyle = "#000";
    for (const [x0, y0, x1, y1] of masks) {
      const a = Math.max(0, Math.floor(x0 * kx)), b = Math.max(0, Math.floor(y0 * ky));
      const p = Math.min(w, Math.ceil(x1 * kx)), q = Math.min(h, Math.ceil(y1 * ky));
      if (p <= a || q <= b) continue;
      g.fillRect(a, b, p - a, q - b);
      boxes.push([a, b, p - a, q - b]);
    }
    drawTags(g, labels);  // 보낼 그림
    return [c, boxes];
  };
  for (let i = 0; i < 8; i++) {
    if (scale < minScale) return {why: "size"};
    const [c, boxes] = paint();
    const blob = await c.convertToBlob({type: "image/png"});
    if (blob.size > limit) {
      if (!shrink) return {why: "size"};
      scale *= Math.min(0.9, Math.sqrt(limit / blob.size) * 0.95);
      continue;
    }
    if (boxes.length) {  // 되읽어 확인: 보낼 PNG 를 실제로 복호화해 가린 자리에 검정과 태그만 있는가(페이지 그림을 모르는 판과 비교)
      const back = await createImageBitmap(blob, opts);
      const [, g] = canvas(back.width, back.height), [, r] = canvas(back.width, back.height);
      g.drawImage(back, 0, 0);
      r.fillStyle = "#000"; r.fillRect(0, 0, back.width, back.height);
      drawTags(r, labels);
      for (const box of boxes) {
        const d = new Uint32Array(g.getImageData(...box).data.buffer), want = new Uint32Array(r.getImageData(...box).data.buffer);
        if (d.some((v, i) => v !== want[i])) return {why: "mask"};
      }
    }
    const url = await new Promise((ok, no) => {
      const r = new FileReader(); r.onload = () => ok(r.result); r.onerror = no; r.readAsDataURL(blob);
    });
    return {b64: url.slice(url.indexOf(",") + 1), scale, masked: boxes.length};
  }
  return {why: "size"};
}"""


def _too_big() -> CaptureRefused:
    return CaptureRefused(f"PNG 가 상한({MAX_PNG_BYTES // (1024 * 1024)}MiB)을 넘습니다")


async def _surface_png(dispatcher: Any, page: Any) -> bytes:
    """지금 화면에 떠 있는 그림 그대로(자리 계산 없음 — 정의상 클릭이 닿는 화면). 창 배율만큼 클 수 있다.

    clip 을 주면 안 된다 — 이 세션은 Playwright 의 배율 흉내를 몰라 페이지의 devicePixelRatio 를 바꿔 놓는다(실측)."""
    cdp = await dispatcher._gate_cdp_for(page)
    return base64.b64decode((await cdp.send("Page.captureScreenshot"))["data"])  # 기본 형식이 PNG


async def _compose(dispatcher: Any, page: Any, png: bytes, size: Tuple[int, int], masks: List[Rect],
                   labels: Sequence[Dict[str, Any]], shrink: bool) -> Tuple[bytes, float]:
    cdp = await dispatcher._gate_cdp_for(page)
    args = [base64.b64encode(png).decode("ascii"), list(size), [list(m) for m in masks], list(labels), MAX_PNG_BYTES,
            MAX_FULL_SIDE_PX, MIN_SCALE, shrink]

    async def run(context_id: int) -> Any:
        return await cdp.send("Runtime.evaluate", {
            "expression": f"{{ const drawTags = {_TAGS_JS}; ({_COMPOSE_JS})(...{json.dumps(args)}) }}", "contextId": context_id,
            "awaitPromise": True, "returnByValue": True})

    res = await dispatcher._in_gate_world(cdp, "", run)
    value = ((res or {}).get("result") or {}).get("value")
    if not isinstance(value, dict) or (res or {}).get("exceptionDetails"):
        raise CaptureRefused("민감 칸 가림·축소를 마치지 못했습니다")
    if value.get("why") == "size":
        raise _too_big()
    if not value.get("b64") or value.get("why"):
        raise CaptureRefused("민감 칸이 가려졌는지 확인하지 못했습니다")
    if masks and value.get("masked") != len(masks):
        raise CaptureRefused("민감 칸이 가려졌는지 확인하지 못했습니다")
    return base64.b64decode(value["b64"], validate=True), float(value["scale"])


def _settled_masks(before: _Survey, after: _Survey) -> List[Rect]:
    """캡처 앞뒤에서 같은 자리에 있던 민감 칸들. 달라졌으면 픽셀의 어디에 찍혔는지 확신할 수 없다."""
    if before.loader != after.loader or not before.loader:
        raise CaptureRefused("캡처하는 동안 문서가 바뀌었습니다")
    same = len(before.masks) == len(after.masks) and all(
        abs(a - b) <= MOVE_TOLERANCE_PX for m, n in zip(before.masks, after.masks) for a, b in zip(m, n))
    if not same:
        raise CaptureRefused("캡처하는 동안 민감 칸이 나타나거나 움직였습니다")
    return [(min(m[0], n[0]), min(m[1], n[1]), max(m[2], n[2]), max(m[3], n[3]))
            for m, n in zip(before.masks, after.masks)]


def _same_view(before: _Survey, after: _Survey) -> bool:
    """캡처 앞뒤의 화면이 같은 자리·같은 크기인가 — 아니면 이미지 픽셀이 지금 클릭이 누르는 곳이 아니다."""
    return before.aligned == after.aligned and all(abs(a - b) <= 0.5 for a, b in (
        (before.scroll_x, after.scroll_x), (before.scroll_y, after.scroll_y),
        (before.width, after.width), (before.height, after.height)))


async def capture_page(dispatcher: Any, page: Any, shoot: Callable[[], Awaitable[bytes]], *, full_page: bool = False,
                       labels: Sequence[Dict[str, Any]] = ()) -> PageImage:
    """shoot() 이 찍은 한 장을 가리고(필요하면 줄이고 SoM 태그 labels 를 얹어) 돌려준다. 확신할 수 없으면 CaptureRefused."""
    surveyor = _Surveyor(dispatcher, page, full_page)

    async def step(work: Awaitable[Any]) -> Any:
        try:
            return await asyncio.wait_for(work, STEP_TIMEOUT_S)
        except CaptureRefused:
            raise
        except Exception as exc:  # noqa: BLE001 — 판독·합성 실패 = 가림을 확신할 수 없음(fail-closed)
            raise CaptureRefused(f"민감 칸을 확인하지 못했습니다({type(exc).__name__})") from None

    before: _Survey = await step(surveyor.survey())
    want_w, want_h = (before.page_width, before.page_height) if full_page else (before.width, before.height)
    if not (want_w > 0 and want_h > 0):
        raise CaptureRefused("화면 크기를 읽지 못했습니다")
    if want_w * want_h > MAX_AREA_PX:
        raise CaptureRefused(f"캡처 면적이 상한({MAX_AREA_PX:,}픽셀)을 넘습니다 — 스크롤하며 화면 단위로 찍으세요")
    if max(want_w, want_h) > MAX_SURFACE_SIDE_PX:
        raise CaptureRefused("한 변이 너무 길어 온전히 찍을 수 없습니다 — 스크롤하며 화면 단위로 찍으세요")

    await step(surveyor.settle())
    resize = False
    if full_page or before.aligned:
        raw = await shoot()
        width, height = png_size(raw)
    else:
        raw = await step(_surface_png(dispatcher, page))
        got = png_size(raw)
        ratio = got[0] / want_w  # 창 배율(레티나 창이면 2)
        if ratio < 0.99 or abs(got[1] - want_h * ratio) > ratio:
            raise CaptureRefused("이미지 크기가 화면 크기와 달라 좌표를 확신할 수 없습니다")
        width, height = round(want_w), round(want_h)
        resize = got != (width, height)
    if width * height > MAX_AREA_PX * 1.01:
        raise CaptureRefused("캡처하는 동안 페이지가 상한보다 커졌습니다")
    if not full_page and (abs(width - want_w) > 1 or abs(height - want_h) > 1):
        raise CaptureRefused("이미지 크기가 화면 크기와 달라 좌표를 확신할 수 없습니다")
    after: _Survey = await step(surveyor.survey())
    masks = _settled_masks(before, after)
    if not full_page and not _same_view(before, after):
        raise CaptureRefused("캡처하는 동안 화면이 스크롤되거나 크기가 바뀌어 좌표를 확신할 수 없습니다")
    if full_page and masks:
        if (before.scroll_x, before.scroll_y) != (after.scroll_x, after.scroll_y) \
                or abs(width - want_w) > 1 or abs(height - want_h) > 1:
            raise CaptureRefused("캡처하는 동안 문서 크기나 스크롤이 바뀌어 민감 칸 자리를 확신할 수 없습니다")
        masks = [(m[0] + after.scroll_x, m[1] + after.scroll_y, m[2] + after.scroll_x, m[3] + after.scroll_y)
                 for m in masks]

    png, scale = raw, 1.0
    if masks or labels or resize or (full_page and (len(raw) > MAX_PNG_BYTES or max(width, height) > MAX_FULL_SIDE_PX)):
        png, scale = await step(_compose(dispatcher, page, raw, (width, height), masks, labels, full_page))
    if len(png) > MAX_PNG_BYTES:
        raise _too_big()
    out_w, out_h = png_size(png)
    if abs(out_w - width * scale) > 1 or abs(out_h - height * scale) > 1:
        raise CaptureRefused("이미지 크기를 확인하지 못했습니다")
    return PageImage(
        png=png, width=out_w, height=out_h, full_page=full_page, masked=len(masks), scale=round(scale, 6),
        page_width=round(after.page_width), page_height=round(after.page_height),
        scroll_x=round(after.scroll_x), scroll_y=round(after.scroll_y),
        viewport_width=round(after.width), viewport_height=round(after.height),
    )
