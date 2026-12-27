"""화면 그림을 밖으로 보내기 전 페이지 확인 (WS-109 2단계, #331) — 읽기만 한다.

`arm()` 이 모든 프레임에 변경 감시를 걸고 같은 동기 구간에서 첫 판독을 한다. `check()` 는 그 뒤 쌓인 변경과 지금 상태를
합쳐 돌려준다 — 판독과 판독 사이에만 나타났다 사라진 칸도 여기에 남는다. 감시·판독은 디스패처의 게이트 격리 world 에서 하므로
페이지 스크립트가 바꾼 함수가 닿지 않는다.

못 읽은 프레임, 감시가 끊긴 문서, 새로 생긴 프레임·shadow root, 상한 초과는 모두 사유가 된다(정상으로 치지 않는다).

한계(docs/limitations.md): 그림·캔버스 속 글자, 스크립트가 순간적으로만 바꾼 입력값, 기존 요소에 붙였다가 다음 확인 전에
떼어 낸 closed shadow root 는 알 수 없다.
"""

from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from actions.page_image import MAX_FRAMES, _Surveyor
from browser.challenge import STRICT_PROBE_EXPRESSION, detect_challenge_strict

#: 이 화면을 보내지 않는 칸 이름(비밀번호·인증번호) — 띄어쓰기를 뺀 꼴로 찾는다. 카드번호·아이디 등 다른 민감 칸은 캡처가 가린 채로 나간다.
_WORDS = ("비밀번호", "패스워드", "인증번호", "인증코드", "보안코드", "일회용비밀")
_TOKENS = frozenset({"password", "passwd", "pwd", "pw", "passcode", "otp"})
_PAIRS = frozenset({("verification", "code"), ("security", "code"), ("one", "time")})
_AUTOCOMPLETE = frozenset({"one-time-code", "current-password", "new-password"})

_GENERATIONS = itertools.count(1)

#: (mode "arm"|"check"|"end", 세대, 글자도 볼까, ...closed shadow root) → 판독 결과.
_WATCH_FN = r"""function (mode, gen, wantText, ...closed) {
  const KEY = "__agentBrowserScreenWatch", SET = "__SET__", G = globalThis;
  const MAX_FIELDS = 2000, MAX_TEXT = 1000000, MAX_NODES = 200000;
  let st = G[KEY];
  if (mode === "end") {
    if (st && st.gen === gen) { st.mo.disconnect(); delete G[KEY]; }
    return null;
  }
  if (mode === "check") {
    if (!st || st.gen !== gen) return {why: "gap"};
    st.take(st.mo.takeRecords());
    return st.report(closed, false);
  }
  if (st) st.mo.disconnect();
  const FIELD = 'input,textarea,select,[contenteditable],[role="textbox"],[role="combobox"],[role="searchbox"],[role="spinbutton"]';
  const FRAME = new Set(["iframe", "frame", "object", "embed", "fencedframe"]);
  const NOT_TYPED = new Set(["hidden", "submit", "button", "reset", "image", "checkbox", "radio", "range", "color", "file"]);
  const UNSEEN = new Set(["script", "style", "noscript", "template"]);
  const cut = (v) => String(v || "").slice(0, 200);
  const concealed = (el) => {
    for (let w = G, i = 0; i < 40; i++) {
      try { const s = w[SET]; if (s && typeof s.has === "function" && s.has(el)) return true; } catch (e) {}
      let up = null;
      try { up = w.parent; } catch (e) {}
      if (!up || up === w) return false;
      w = up;
    }
    return false;
  };
  const typed = (el) => el.matches(FIELD) && !(el.localName === "input" && NOT_TYPED.has(el.type));
  const entry = (el) => {
    const input = el.localName === "input", root = el.getRootNode();
    const texts = ["aria-label", "title", "placeholder", "id", "name", "class", "data-testid"].map((n) => cut(el.getAttribute(n)));
    try { for (const l of el.labels || []) texts.push(cut(l.textContent)); } catch (e) {}
    for (const id of cut(el.getAttribute("aria-labelledby")).split(/\s+/).slice(0, 5)) {
      const l = id && root.getElementById ? root.getElementById(id) : null;
      if (l) texts.push(cut(l.textContent));
    }
    return {
      password: input && el.type === "password", concealed: concealed(el), autocomplete: cut(el.getAttribute("autocomplete")),
      split: input && el.maxLength === 1 && root.querySelectorAll('input[maxlength="1"]').length >= 4,
      texts: texts.filter(Boolean),
    };
  };
  st = G[KEY] = {gen, why: "", roots: new Set(), fields: [], text: [], chars: 0};
  const say = (s) => {
    s = String(s || "");
    st.chars += s.length;
    if (st.chars > MAX_TEXT) st.why = st.why || "size"; else st.text.push(s);
  };
  const keep = (el) => {
    if (st.fields.length >= MAX_FIELDS) st.why = st.why || "size"; else st.fields.push(entry(el));
  };
  const sayRoot = (root) => {
    const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let t = walk.nextNode(); t; t = walk.nextNode()) {
      if (!t.parentNode || !UNSEEN.has(t.parentNode.localName)) say(t.data);
    }
    say("\n");
  };
  const sayDrawn = (el) => {  // 화면에는 보이지만 글자 노드가 아닌 것: 칸의 값·안내 글자, 대체 글자, CSS 가 만든 글자
    if ((el.localName === "input" && el.type !== "hidden") || el.localName === "textarea") {
      say("\n"); say(el.value); say("\n"); say(el.getAttribute("placeholder")); say("\n");
    }
    if (el.hasAttribute("alt")) { say("\n"); say(el.getAttribute("alt")); say("\n"); }
    for (const part of ["::before", "::after"]) {
      const c = getComputedStyle(el, part).content;
      if (c && c !== "none" && c !== "normal") {
        say("\n"); say(c.replace(/attr\(([\w-]+)[^)]*\)/g, (m, n) => el.getAttribute(n) || "").replace(/["']/g, "")); say("\n");
      }
    }
  };
  const OPTIONS = {subtree: true, childList: true, characterData: !!wantText, attributes: true, attributeOldValue: true, attributeFilter: [
    "type", "autocomplete", "name", "id", "class", "placeholder", "aria-label", "aria-labelledby", "title", "maxlength",
    "contenteditable", "role", "data-testid", ...(wantText ? ["value", "alt"] : [])]};
  const adopt = (root) => {
    if (st.roots.has(root)) return false;
    st.roots.add(root); st.mo.observe(root, OPTIONS);
    return true;
  };
  const moved = (node) => {  // 감시 중 붙거나 떨어진 가지
    if (node.nodeType !== 1) { if (wantText && node.nodeType === 3) say(node.data); return; }
    if (wantText) sayRoot(node);
    for (const el of [node, ...node.querySelectorAll("*")]) {
      if (FRAME.has(el.localName)) st.why = st.why || "frame";
      if (typed(el)) keep(el);
      if (el.shadowRoot && adopt(el.shadowRoot)) for (const child of el.shadowRoot.childNodes) moved(child);
    }
  };
  st.take = (records) => {
    const near = new Set();
    for (const r of records) {
      if (st.why) return;
      if (r.type === "childList") {
        for (const n of r.addedNodes) moved(n);
        for (const n of r.removedNodes) moved(n);
      } else if (r.type === "attributes" && r.target.matches(FIELD)) {
        if (typed(r.target)) keep(r.target);
        if (r.oldValue) {  // 같은 동기 구간에서 바꿨다 되돌린 값은 여기에만 남는다
          const was = cut(r.oldValue), name = r.attributeName;
          st.fields.push({password: name === "type" && was.toLowerCase() === "password", autocomplete: name === "autocomplete" ? was : "",
                          texts: name === "type" || name === "autocomplete" ? [] : [was]});
        }
      }
      if (r.target.nodeType === 3) { if (r.target.parentNode) near.add(r.target.parentNode); } else near.add(r.target);
    }
    if (!wantText) return;
    for (const el of near) {  // 바뀐 자리 주변의 이어진 글자(여러 요소로 나뉜 값) — 큰 묶음은 다음 판독이 통째로 본다
      const whole = el.textContent || "";
      if (whole.length <= 500) { say("\n"); say(whole); say("\n"); }
    }
  };
  st.mo = new MutationObserver(st.take);
  st.report = (closed, first) => {
    const queue = [document, ...closed];
    let nodes = 0;
    while (queue.length && !st.why) {
      const root = queue.pop();
      if (adopt(root) && !first) st.why = st.why || "root";
      for (const el of root.querySelectorAll("*")) {
        if (++nodes > MAX_NODES) { st.why = "size"; break; }
        if (el.shadowRoot) queue.push(el.shadowRoot);
        if (typed(el)) keep(el);
        if (wantText) sayDrawn(el);
      }
      if (wantText) sayRoot(root);
    }
    const out = {why: st.why, fields: st.fields, text: st.text.join("\u0001"), w: innerWidth, h: innerHeight, probe: __PROBE__,
                 status: (performance.getEntriesByType("navigation")[0] || {}).responseStatus};
    st.fields = []; st.text = []; st.chars = 0;
    return out;
  };
  return st.report(closed, true);
}"""


def blocks_sending(entry: Dict[str, Any]) -> bool:
    """이 칸이 화면에(숨어 있어도) 있으면 그림을 보내지 않는가."""
    from security.hitl import class_tokens, normalize_gate_text

    if entry.get("password") is True or entry.get("concealed") is True or entry.get("split") is True:
        return True
    if _AUTOCOMPLETE & set(str(entry.get("autocomplete") or "").lower().split()):
        return True
    for text in entry.get("texts") or ():
        norm, tokens = normalize_gate_text(str(text)).replace(" ", ""), class_tokens(str(text))
        if any(word in norm for word in _WORDS) or _TOKENS & set(tokens) or _PAIRS & set(zip(tokens, tokens[1:])):
            return True
    return False


@dataclass
class PageReading:
    """한 번의 판독. why 가 비어 있지 않으면 확신할 수 없다."""

    why: str = ""
    protected: bool = False
    secret: bool = False
    #: 최상위와 보이는 자식 프레임 각각의 (차단·캡차 확인 식의 값, 최상위인가, 그 문서를 받은 HTTP 상태 — 0 은 응답 없는 문서).
    probes: List[Tuple[Any, bool, Any]] = field(default_factory=list)
    #: 모든 프레임의 (frameId, loaderId).
    frames: Tuple[Tuple[str, str], ...] = ()


class ScreenWatch:
    """한 번의 찾기가 쓰는 감시. 디스패처의 게이트 CDP 세션·격리 world 를 쓴다."""

    def __init__(self, dispatcher: Any, page: Any, want_text: bool) -> None:
        from actions.dispatcher import _CONCEALED_SET

        self.dispatcher, self.page, self.want_text = dispatcher, page, want_text
        self.gen = next(_GENERATIONS)
        self._fn = _WATCH_FN.replace("__SET__", _CONCEALED_SET).replace("__PROBE__", STRICT_PROBE_EXPRESSION)
        self._armed: List[Tuple[Any, str]] = []
        #: 지금까지 읽은 글자와 그때의 등록부 판 — 그림을 찍은 뒤 등록된 값도 앞서 읽은 글자에서 다시 찾는다.
        self._texts: List[str] = []
        self._version = -1

    async def arm(self) -> PageReading:
        return await self._read("arm")

    async def check(self) -> PageReading:
        return await self._read("check")

    async def end(self) -> None:
        async def one(cdp: Any, frame_id: str) -> None:
            await self._run(cdp, frame_id, "end", [])

        await asyncio.gather(*(one(*f) for f in self._armed), return_exceptions=True)

    async def _sessions(self) -> List[Tuple[Any, List[Tuple[str, str]]]]:
        """[(CDP 세션, 그 세션이 보는 [(frameId, loaderId)])] — 다른 프로세스 프레임은 자기 세션."""
        top = await self.dispatcher._gate_cdp_for(self.page)

        async def frames_of(cdp: Any) -> List[Tuple[str, str]]:
            out, stack = [], [(await cdp.send("Page.getFrameTree")).get("frameTree") or {}]
            while stack:
                node = stack.pop()
                frame = node.get("frame") or {}
                out.append((str(frame.get("id") or ""), str(frame.get("loaderId") or "")))
                stack.extend(node.get("childFrames") or [])
            return out

        out = [(top, await frames_of(top))]
        if len(self.page.frames) != len(out[0][1]):
            surveyor = _Surveyor(self.dispatcher, self.page, False)
            for frame in list(self.page.frames)[1:]:
                await surveyor._open_oopif(frame)
            for session, _ in surveyor.sessions.values():
                out.append((session, await frames_of(session)))
        return out

    async def _run(self, cdp: Any, frame_id: str, mode: str, closed: List[int]) -> Any:
        async def run(context_id: int) -> Any:
            roots = []
            for backend in closed:
                got = await cdp.send("DOM.resolveNode", {"backendNodeId": backend, "executionContextId": context_id})
                roots.append({"objectId": got["object"]["objectId"]})
            return await cdp.send("Runtime.callFunctionOn", {
                "functionDeclaration": self._fn, "executionContextId": context_id, "returnByValue": True,
                "arguments": [{"value": mode}, {"value": self.gen}, {"value": self.want_text}, *roots]})

        got = await self.dispatcher._in_gate_world(cdp, frame_id, run)
        if got is None or got.get("exceptionDetails"):
            raise RuntimeError("frame")
        return (got.get("result") or {}).get("value")

    async def _closed_roots(self, cdp: Any, root_frame: str) -> Dict[str, List[int]]:
        """frameId → 그 문서의 closed shadow root 들(backendNodeId). 이 세션이 보는 문서 전체를 한 번에 읽는다."""
        async def run(context_id: int) -> Any:
            doc = await cdp.send("Runtime.evaluate", {"expression": "document", "contextId": context_id})
            object_id = doc["result"]["objectId"]
            try:
                return await cdp.send("DOM.describeNode", {"objectId": object_id, "depth": -1, "pierce": True})
            finally:
                await cdp.send("Runtime.releaseObject", {"objectId": object_id})

        got = await self.dispatcher._in_gate_world(cdp, root_frame, run)
        out: Dict[str, List[int]] = {}
        stack = [(got["node"], root_frame)]
        while stack:
            node, frame_id = stack.pop()
            for shadow in node.get("shadowRoots") or ():
                if shadow.get("shadowRootType") == "closed":
                    out.setdefault(frame_id, []).append(int(shadow["backendNodeId"]))
                if shadow.get("shadowRootType") != "user-agent":
                    stack.append((shadow, frame_id))
            stack.extend((child, frame_id) for child in node.get("children") or ())
            inner = node.get("contentDocument")
            if inner:
                stack.append((inner, str(node.get("frameId") or "")))
        return out

    async def _read(self, mode: str) -> PageReading:
        out = PageReading()
        try:
            sessions = await self._sessions()
            plan = []
            for cdp, frames in sessions:
                closed = await self._closed_roots(cdp, frames[0][0])
                plan.extend((cdp, frame_id, closed.get(frame_id, [])) for frame_id, _ in frames)
            out.frames = tuple(sorted(f for _, frames in sessions for f in frames))
            if len(plan) != len(self.page.frames) or len(plan) > MAX_FRAMES or not all(loader for _, loader in out.frames):
                out.why = "unreadable"
                return out
            if mode == "arm":
                self._armed = [(cdp, frame_id) for cdp, frame_id, _ in plan]
            seen = await asyncio.gather(*(self._run(cdp, frame_id, mode, closed) for cdp, frame_id, closed in plan))
        except Exception:  # noqa: BLE001 — 하나라도 못 읽으면 확신할 수 없다
            out.why = "unreadable"
            return out
        fresh: List[str] = []
        for index, got in enumerate(seen):
            if got["why"]:
                out.why = "unreadable" if got["why"] == "size" else "page_changed"
                continue
            out.protected = out.protected or any(blocks_sending(e) for e in got["fields"])
            fresh.append(got["text"])
            if index == 0 or (got["w"] > 0 and got["h"] > 0):
                out.probes.append((got["probe"], index == 0, got.get("status")))
        out.secret = self.has_secret(fresh)
        return out

    def has_secret(self, fresh: List[str]) -> bool:
        """새로 읽은 글자(등록 판이 바뀌었으면 지금까지 읽은 글자 전부)에 등록된 비밀이 있는가."""
        from security import secret_registry

        self._texts += fresh
        version = secret_registry.version()
        texts = fresh if version == self._version else self._texts
        self._version = version
        # 요소 경계에서 나뉜 값(이어 붙임)과 짧은 값의 낱말 경계(줄로 나눔)를 둘 다 본다.
        return any(secret_registry.mask_registered(view) != view
                   for text in texts for view in (text.replace("\u0001", ""), text.replace("\u0001", "\n")))


async def blocked_screen(page: Any, reading: PageReading, status: Optional[int]) -> Optional[bool]:
    """차단·캡차 화면(보이는 프레임 하나라도)이면 True, 아니면 False, 판정 불가면 None. 받아 둔 판독만 본다(기다림 없음).

    status 는 최상위 문서 상태(서버의 탭별 기록). 자식 프레임은 그 문서 자신의 이동 기록이 알려 주는 상태를 쓴다 — 같은 프레임의
    다른 문서와 섞이지 않는다."""
    for value, top, own in reading.probes:
        if not top and type(own) is not int:
            return None
        async def probe(_expression: str, value: Any = value) -> Any:
            return value

        found = await detect_challenge_strict(page, last_status=status if top else own, isolated=probe)
        if found is None:
            return None
        if found.detected:
            return True
    return False
