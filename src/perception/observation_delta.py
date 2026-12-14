"""WS-104 (#313): 조작 응답 증분 관찰 — 순수 계산(공개 뷰 투영·비교·생략 판정)과 활성 문서 감시.

설계: `.hermes/plans/ws104-observation-delta.md` 'v3 확정' 절과 `ws104-evidence/review-v3.md` 확정 권고 문구.

* 투영(`project`): 관찰 응답 data 의 **최종 표시 뷰** — elements(순서·공개 필드)와 반복 전용 id(repeated 구성원 중 elements
  밖), 그리고 선택 문맥 블록(repeated·select_options·hidden_controls·overlay). 이전·현재 모두 같은 방식으로 만든다.
* 조인: finalize_groups·이름 교체가 끝난 공개 id(같은 노드·같은 의미 = 같은 번호, 번호 교체는 삭제+추가).
* 변경 트리거: role·name·value·interactable·is_shadow. bbox·score 단독 이동은 변경이 아니다(예약 모형 K 1→14 원인).
  추가·변경에는 현재 공개 필드 전체를 싣고, 유지 id 의 옛 좌표·순위는 최신으로 내보내지 않는다.
* 통째 생략: K > 8 또는 2K > max(이전 수, 현재 수, 1), 문맥 불명(블록 다름·숨은 control·overlay·요소/반복 전용 이동),
  모르는 역할·JS 선절단 경계(이름 120·값 200 UTF-16 단위)의 글자. 크기(증분 > 4,000자·봉투 > 설정 상한)는 서버가 최종
  직렬화 뒤에 `fits` 로 판정한다. 부분 발행(`truncated`)은 없다.
* `unchanged: true` 는 공개 요소 투영이 같다는 뜻일 뿐 — 효과가 없었다는 판정이 아니다.
* v4(재계획 v4·v4 확정): 대상은 실제 id 경로의 click·check_box·select_option. 호출별 판정값(`Verdict` — 게이트 판정마다의
  HIGH 허용, 실제 승인 사용, 실행 노드·연결 control 의 제출/민감 성격, 입력 전~공개 확정 사이 submit 이벤트·이동 요청)이 모두
  확정 음성일 때만 후보를 만든다. 감시(`SubmitWatch`·`DocWatch.navs`)와 판정 기록(`HitlTap`)은 켜진 서버에서만 만든다.
* R2 결정: submit 감시 범위는 모든 프레임의 문서(window 캡처)와 모든 열린 shadow root(중첩 포함, 입력 직전 열거 — `SubmitWatch.scan`).
  닫힌 shadow root·감시를 붙이지 못한 프레임·열거 실패, 그리고 입력 뒤 다시 대조(`Verdict.rescan`)에서 새로 붙은 열린 root·닫힌
  root 가 보이면 제출 없음을 증명할 수 없다 — 후보 없이 원래 응답 그대로(조작은 거부하지 않는다).
* R3 결정: 제출을 다 찾는 대신 입력 직전부터 공개 확정까지 폼·shadow·프레임 **구조 변화**가 있으면 생략한다(`SubmitWatch.scan(arm)`·
  `structure`). 격리 world 의 MutationObserver(문서 + 입력 직전 열거한 모든 열린 root)가 일시 추가·제거까지 기록을 본다 — form·
  form 포함 노드·열린 root 호스트·이름에 '-' 가 있는 요소·iframe/frame/object/embed 추가·제거, form 속성·form 의 action/method/target
  변경. attachShadow 는 페이지 world 를 바꾸지 않고 결과(root 존재)로 본다: 연결된 요소는 입력 뒤 대조의 열린 root 열거·
  DOM.getDocument(pierce) 닫힌 root 확인(R2), 제거된 요소는 DOM.describeNode(pierce). 설치·회수 실패도 생략.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

#: 응답 data 키(계약 밖).
DELTA_KEY = "observation_delta"
#: 통째 생략 임계값(v3 확정 — 바꾸지 않는다).
K_MAX = 8
DELTA_MAX_CHARS = 4000
#: 관찰 수집 스크립트(sanitizer.COLLECT_SCRIPT)의 JS 선절단 — 이름(콘텐츠 텍스트) 120, 값 200(UTF-16 단위).
NAME_JS_CUT = 120
VALUE_JS_CUT = 200
#: 변경으로 세는 공개 필드(bbox·score 는 위치·순위라 빼고, element_id 는 조인 키).
COMPARE_FIELDS = ("role", "name", "value", "interactable", "is_shadow")
#: 선택 문맥 블록. hidden_controls(라벨 짝·nonce)·overlay(관찰마다 nonce)는 같은 짝을 보일 수 없어 있으면 생략한다.
CONTEXT_KEYS = ("repeated", "select_options", "hidden_controls", "overlay")
UNPROVABLE_CONTEXT = ("hidden_controls", "overlay")
#: 관찰 요소 칸 순서(ObservedElement) — 기본값과 같은 칸(value=None·is_shadow=False)은 봉투처럼 뺀다.
_FIELDS = ("element_id", "role", "name", "value", "bbox", "interactable", "is_shadow", "score")
_DEFAULTS = {"value": None, "is_shadow": False}


def _known_roles() -> FrozenSet[str]:
    from perception.sanitizer import INTERACTIVE_ROLES

    return frozenset(INTERACTIVE_ROLES) | {"generic"}


KNOWN_ROLES = _known_roles()


@dataclass(frozen=True)
class View:
    """불변 공개 뷰 — elements(id, 요소 dict) 순서, 반복 전용 id, 문맥 블록 정규 문자열, 생략 사유."""

    elements: Tuple[Tuple[str, Dict[str, Any]], ...] = ()
    rep_only: Tuple[str, ...] = ()
    context: str = ""
    blocked: str = ""
    trimmed: bool = False

    @property
    def count(self) -> int:
        return len(self.elements) + len(self.rep_only)

    @property
    def ids(self) -> FrozenSet[str]:
        return frozenset(eid for eid, _ in self.elements) | frozenset(self.rep_only)


def project(data: Any, visible: Optional[FrozenSet[str]] = None) -> View:
    """관찰 data → View. visible 을 주면 그 id(최종 응답의 표시 id)만 남긴다 — 줄었으면 trimmed."""
    if not isinstance(data, dict):
        return View(blocked="context")
    obs = data.get("observation")
    raw = obs.get("elements") if isinstance(obs, dict) else None
    if not isinstance(raw, list):
        return View(blocked="context")
    elements: List[Tuple[str, Dict[str, Any]]] = []
    for e in raw:
        if not isinstance(e, dict) or not isinstance(e.get("element_id"), str):
            return View(blocked="context")
        elements.append((e["element_id"], e))
    members = [m for m in _member_order(data.get("repeated"))]
    el_ids = {eid for eid, _ in elements}
    rep_only = tuple(dict.fromkeys(m for m in members if m not in el_ids))
    trimmed = False
    if visible is not None:
        trimmed = frozenset(visible) != frozenset(el_ids | set(rep_only))
        elements = [(eid, e) for eid, e in elements if eid in visible]
        rep_only = tuple(m for m in rep_only if m in visible)
    blocks = {k: data[k] for k in CONTEXT_KEYS if k in data and data[k] is not None}
    blocked = "context" if any(k in blocks for k in UNPROVABLE_CONTEXT) else ""
    try:
        context = json.dumps(blocks, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        context, blocked = "", "context"
    return View(elements=tuple(elements), rep_only=rep_only, context=context, blocked=blocked, trimmed=trimmed)


def _member_order(block: Any) -> List[str]:
    out: List[str] = []
    groups = block.get("groups") if isinstance(block, dict) else None
    for g in groups if isinstance(groups, list) else ():
        for m in (g.get("members") if isinstance(g, dict) else None) or ():
            if isinstance(m, dict) and isinstance(m.get("id"), str):
                out.append(m["id"])
    return out


def _utf16(text: Any) -> int:
    return len(text.encode("utf-16-le")) // 2 if isinstance(text, str) else 0


def _safe_text(e: Dict[str, Any]) -> bool:
    """알려진 역할만, JS 선절단 경계 길이의 이름·값은 안전을 증명할 수 없다(잘린 등록 값 앞부분일 수 있음)."""
    if e.get("role") not in KNOWN_ROLES:
        return False
    if _utf16(e.get("name")) == NAME_JS_CUT or _utf16(e.get("value")) == VALUE_JS_CUT:
        return False
    return True


def _shape(e: Dict[str, Any], prev: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """관찰 요소와 같은 모양(공개 칸만 재구성). 기본값 칸은 빼되, 이전에 값이 있다가 기본값이 된 칸은 null/false 로 싣는다."""
    out: Dict[str, Any] = {}
    for k in _FIELDS:
        v = e.get(k, _DEFAULTS.get(k))
        if k in _DEFAULTS and v == _DEFAULTS[k] and type(v) is type(_DEFAULTS[k]):
            if prev is None or prev.get(k, _DEFAULTS[k]) == _DEFAULTS[k]:
                continue
        if k == "bbox" and isinstance(v, dict):
            v = {b: v.get(b) for b in ("x", "y", "width", "height")}
        out[k] = v
    return out


def _differs(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    return any(a.get(k, _DEFAULTS.get(k)) != b.get(k, _DEFAULTS.get(k)) for k in COMPARE_FIELDS)


def compute_delta(base: View, cur: View) -> Tuple[Optional[Dict[str, Any]], str]:
    """(증분 dict, "") 또는 (None, 생략 사유: context·large·text)."""
    if base.blocked or cur.blocked or base.trimmed or cur.trimmed or base.context != cur.context:
        return None, "context"
    e0 = dict(base.elements)
    e1 = dict(cur.elements)
    r0, r1 = set(base.rep_only), set(cur.rep_only)
    if (set(e0) & r1) or (r0 & set(e1)):
        return None, "context"  # 요소 ↔ 반복 전용 이동 — 전체 필드 동등성을 보일 수 없다
    added = [eid for eid, _ in cur.elements if eid not in e0 and eid not in r0]
    removed = [eid for eid, _ in base.elements if eid not in e1 and eid not in r1] + \
        [eid for eid in base.rep_only if eid not in e1 and eid not in r1]
    changed = [eid for eid, e in cur.elements if eid in e0 and _differs(e0[eid], e)]
    k = len(added) + len(removed) + len(changed)
    if k > K_MAX or 2 * k > max(base.count, cur.count, 1):
        return None, "large"
    if not all(_safe_text(e1[eid]) for eid in added + changed):
        return None, "text"
    moved = set(added) | set(changed)
    retained = [eid for eid, _ in cur.elements if eid not in moved] + [eid for eid in cur.rep_only if eid not in moved]
    if k == 0:
        return {"unchanged": True, "retained_ids": retained}, ""
    return {"added": [_shape(e1[eid]) for eid in added],
            "changed": [_shape(e1[eid], e0[eid]) for eid in changed],
            "removed": removed,
            "retained_ids": retained}, ""


def published_ids(delta: Dict[str, Any]) -> FrozenSet[str]:
    """누를 수 있게 발행하는 id = added ∪ changed ∪ retained_ids."""
    out = set(delta.get("retained_ids") or ())
    for key in ("added", "changed"):
        out |= {e["element_id"] for e in delta.get(key) or () if isinstance(e, dict)}
    return frozenset(out)


def fits(delta_chars: int, envelope_chars: int, limit: int) -> bool:
    """최종 직렬화 뒤 크기 판정 — 증분 ≤ 4,000자 이고 전체 봉투 ≤ 설정 상한."""
    return delta_chars <= DELTA_MAX_CHARS and envelope_chars <= limit


def merge_signal(existing: Dict[str, Any], delta: Dict[str, Any], scan_chars: int) -> Dict[str, Any]:
    """기존 IPI 신호가 이미 있으면(attach_injection_signal 은 다시 계산하지 않는다) 증분 글자를 따로 검사해 합친다."""
    from security.injection_signal import _merge_signals, iter_web_texts, scan_texts

    extra = scan_texts(iter_web_texts({DELTA_KEY: delta}), scan_chars)
    return existing if extra is None else _merge_signals(existing, extra)


@dataclass(frozen=True)
class Baseline:
    """작업 공간의 증분 기준 — 최종 발행한 외부 관찰(또는 채택한 증분)의 불변 공개 뷰와 그때의 세대·문서·감시 기록."""

    view: View
    #: 발행한 활성 표 객체(WorkspaceIds.view) — 확정 때 같은 객체여야 한다(뒤 발행이 있었으면 다르다)
    published: Any
    #: 이 기준을 만든 dispatch 순번 — 증분은 바로 다음 dispatch(조작) 한 번에만 잇는다
    seq: int
    engine: Any
    dispatcher: Any
    page: Any
    epoch: int
    #: 기준 수집 시작 전부터 붙인 감시자와 그때의 수(주소·문서·팝업·닫힘)
    watch: Any
    count: int
    url: str
    #: 같은 옵션(prune_top_n·force_full_tree)으로 후보를 만든다
    opts: Tuple[Tuple[str, Any], ...] = ()


@dataclass
class ObserveStart:
    """외부 관찰 수집 **전** 감시 기록(서버 발행 자리에 둔다) — raw 는 꼬리 뒤 원본 data(가림·크기 맞춤 전)."""

    watch: Any
    count: int
    url: str
    page: Any
    opts: Tuple[Tuple[str, Any], ...]
    raw: Any = None


@dataclass
class Candidate:
    """준비한 증분 후보(격리 엔진·디스패처 핀까지) — 서버가 최종 직렬화 뒤 publish_if_current 로 확정하거나 버린다."""

    base: Baseline
    seq: int
    view: View
    delta: Dict[str, Any]
    engine: Any
    pins: Dict[str, Any]
    #: v4: 이 호출의 판정값 — 공개 확정 직전에 제출·이동 감시를 한 번 더 본다
    verdict: Any = None

    def payload(self, original: Any, scan_chars: int) -> Any:
        """원래 조작 결과 data(원본) + 증분 키(새 dict — 원본 불변). 기존 IPI 신호가 있으면 증분 글자 검사를 합친다."""
        from security.injection_signal import SIGNAL_KEY

        if not isinstance(original, dict):
            return original
        out = dict(original)
        out[DELTA_KEY] = self.delta
        if isinstance(out.get(SIGNAL_KEY), dict):
            out[SIGNAL_KEY] = merge_signal(out[SIGNAL_KEY], self.delta, scan_chars)
        return out


# ------------------------------------------------------------------ 활성 문서 감시


class DocWatch:
    """페이지 하나의 최상위 문서 이동(전체 URL — 해시·history 왕복·같은 URL 새 문서 포함)·팝업·닫힘을 센다(count).

    Playwright 는 같은 문서 이동(pushState·replaceState·해시)에도 framenavigated 를 낸다. 기준 관찰 수집 시작 전에 붙이고
    떼지 않는다(끊김 없음). 수가 기준 때와 다르면 그 사이 주소·문서·탭이 바뀐 것 — 증분을 생략한다.
    v4: 이 페이지(모든 프레임)의 **문서 이동 요청**(이동 시작 — form.submit()·링크·리다이렉트, 커밋 전·취소 포함)은 navs 로 따로
    센다. 판정 구간(입력 전~공개 확정) 사이에 하나라도 있으면 제출·이동 양성이다."""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.count = 0
        self.navs = 0
        page.on("framenavigated", self._nav)
        page.on("popup", self._bump)
        page.on("close", self._bump)
        page.on("request", self._request)

    def _nav(self, frame: Any) -> None:
        if getattr(frame, "parent_frame", None) is None:
            self.count += 1

    def _bump(self, *_: Any) -> None:
        self.count += 1

    def _request(self, request: Any) -> None:
        try:
            started = bool(request.is_navigation_request())
        except Exception:  # noqa: BLE001 - 판단 못 함은 이동 시작으로(양성) 본다
            started = True
        if started:
            self.navs += 1


# ------------------------------------------------------------------ v4: 호출별 판정값(ON 전용)

#: 가림 대상(민감) 칸 — 비밀번호, 비밀·카드 자동완성. 실행 노드·연결 control·조작 뒤 포커스에 같은 규칙.
_SENSITIVE_JS = """const SENS = (x) => {
  if (!x || x.nodeType !== 1) return false;
  if (x.tagName === 'INPUT' && String(x.type || '').toLowerCase() === 'password') return true;
  const ac = String(x.getAttribute('autocomplete') || '').toLowerCase().split(/\\s+/);
  return ac.some((k) => k === 'current-password' || k === 'new-password' || k === 'one-time-code' || k.indexOf('cc-') === 0);
};"""

#: 실행 노드(this — 격리 world 에서 Playwright 대상과 결속한 노드)와 연결 control 의 성격. s: 폼 소유자가 있는 submit/default
#: (type 생략 button)/image control 이 하나라도 있음, p: 가림 대상이 하나라도 있음, h: shadow root 안(그 안의 submit 이벤트는
#: 문서 감시에 닿지 않아 제출 없음을 증명할 수 없다). 연결: 라벨이면 그 control, 라벨 안이면 그 라벨과 control, button·input
#: 안이면 그 control(눌림이 그리로 간다).
NATURE_FN = "function () {\n" + _SENSITIVE_JS + """
  const SUB = (x) => {
    if (!x || x.nodeType !== 1 || !x.form) return false;
    const t = String(x.type || '').toLowerCase();
    return (x.tagName === 'BUTTON' && t === 'submit') || (x.tagName === 'INPUT' && (t === 'submit' || t === 'image'));
  };
  const nodes = [this];
  const add = (x) => { if (x && nodes.indexOf(x) < 0) nodes.push(x); };
  if (this.tagName === 'LABEL') add(this.control);
  const lab = this.closest ? this.closest('label') : null;
  if (lab) { add(lab); add(lab.control); }
  add(this.closest ? this.closest('button, input') : null);
  const h = nodes.some((x) => x.getRootNode && x.getRootNode() !== document);
  return {s: nodes.some(SUB), p: nodes.some(SENS), h: h};
}"""

#: 조작 뒤 포커스(열린 shadow 안까지): 1 = 가림 대상 아님, 2 = 가림 대상, 0 = 판단 불가(프레임 안 포커스).
_FOCUS_EXPR = "(() => {\n" + _SENSITIVE_JS + """
  let a = document.activeElement;
  while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
  if (!a || a === document.body || a === document.documentElement) return 1;
  if (a.tagName === 'IFRAME' || a.tagName === 'FRAME') return 0;
  return SENS(a) ? 2 : 1;
})()"""

#: 격리 world 의 submit 감시(캡처 단계 — 페이지가 preventDefault 로 취소한 제출·requestSubmit·합성 submit 까지). 페이지 world 의
#: 프로토타입·이벤트 흐름은 바꾸지 않는다. 바인딩 이름은 이 world 에만 노출된다(Runtime.addBinding executionContextName).
_SUBMIT_JS = """(() => {
  if (window.__abDeltaSubmitWatch) return 1;
  const B = globalThis[__BINDING__];
  if (typeof B !== 'function') return 0;
  window.__abDeltaSubmitWatch = 1;
  window.addEventListener('submit', () => { try { B('s'); } catch (e) {} }, true);
  return 1;
})()"""

#: R3: 구조 변화 판정(격리 world). 노드 하나(와 그 아래 light 트리)가 2 = 규칙 1 해당(form·iframe·frame·object·embed·이름에
#: '-' 가 있는 요소·열린 shadowRoot 호스트를 포함), 1 = attachShadow 를 받을 수 있는 요소(닫힌 root 여부는 JS 로 볼 수 없다 —
#: 제거된 노드면 CDP DOM.describeNode(pierce)로 확인), 0 = 해당 없음(글자·li·button 등).
_JUDGE_JS = """const CAP = /^(ARTICLE|ASIDE|BLOCKQUOTE|BODY|DIV|FOOTER|H[1-6]|HEADER|MAIN|NAV|P|SECTION|SPAN)$/;
const BAD = /^(FORM|IFRAME|FRAME|OBJECT|EMBED)$/;
const judge = (n) => {
  if (!n || n.nodeType !== 1) return 0;
  const all = [n].concat(Array.from(n.querySelectorAll('*')));
  let w = 0;
  for (let i = 0; i < all.length; i++) {
    const t = String(all[i].tagName || '').toUpperCase();
    if (BAD.test(t) || t.indexOf('-') >= 0 || all[i].shadowRoot) return 2;
    if (CAP.test(t)) w = 1;
  }
  return w;
};"""

#: R2: 열린 shadow root 안의 submit 은 composed 가 아니라 window 까지 오지 않는다 — 이 프레임 문서의 모든 열린 root(중첩 포함)를
#: 열거해 아직 감시하지 않은 root 에 캡처 리스너를 붙이고, 새로 붙인 수를 돌려준다(-1 = 설치 전·바인딩 없음).
#: R3: __ARM__ > 0 이면(입력 직전) 같은 동기 실행 안에서 구조 감시를 새로 건다 — 문서와 방금 열거한 모든 열린 root 에
#: MutationObserver(자식 추가·제거, 하위 전체, form·action·method·target 속성). 기록은 이 world 의 콜백·takeRecords 로만 읽는다
#: (페이지 world 의 프로토타입·이벤트 흐름은 바꾸지 않는다). 설치 실패면 -2.
_SCOPE_JS = """(() => {
  const B = globalThis[__BINDING__];
  if (typeof B !== 'function' || !window.__abDeltaSubmitWatch) return -1;
  const ARM = __ARM__;
  const seen = window.__abDeltaRoots || (window.__abDeltaRoots = new WeakSet());
  const roots = [];
  let added = 0;
  const walk = (root) => {
    const all = root.querySelectorAll('*');
    for (let i = 0; i < all.length; i++) {
      const r = all[i].shadowRoot;
      if (!r) continue;
      roots.push(r);
      if (!seen.has(r)) {
        seen.add(r);
        r.addEventListener('submit', () => { try { B('s'); } catch (e) {} }, true);
        added++;
      }
      walk(r);
    }
  };
  walk(document);
  if (ARM > 0) {
    const old = window.__abDeltaStruct;
    window.__abDeltaStruct = null;
    if (old && old.mo) { try { old.mo.disconnect(); } catch (e) {} }
    """ + _JUDGE_JS + """
    const OPTS = {childList: true, subtree: true, attributes: true,
                  attributeFilter: ['form', 'action', 'method', 'target']};
    const st = {gen: ARM, dirty: false, final: false, told: false, pending: [], resolving: [], mo: null};
    const tell = () => {
      if (st.told) return;
      st.told = true;
      try { st.mo.disconnect(); } catch (e) {}
      try { B('d' + ARM); } catch (e) {}
    };
    st.take = (recs) => {
      for (let i = 0; i < recs.length; i++) {
        const r = recs[i];
        if (r.type === 'attributes') {
          if (r.attributeName === 'form' || String(r.target.tagName || '').toUpperCase() === 'FORM') st.dirty = true;
          continue;
        }
        for (let k = 0; k < r.addedNodes.length; k++) if (judge(r.addedNodes[k]) === 2) st.dirty = true;
        for (let k = 0; k < r.removedNodes.length; k++) {
          const n = r.removedNodes[k];
          const j = judge(n);
          if (j === 2) { st.dirty = true; continue; }
          if (j !== 1) continue;
          st.pending.push(n);
          // 분리된 뒤에도 그 하위에서 다시 떼어내는 호스트를 놓치지 않게 제거된 노드도 감시한다
          try { st.mo.observe(n, OPTS); } catch (e) { st.dirty = true; }
        }
      }
      if (st.final && st.pending.length) st.dirty = true;
      if (st.dirty) tell();
    };
    try {
      st.mo = new MutationObserver((recs) => st.take(recs));
      st.mo.observe(document, OPTS);
      for (let i = 0; i < roots.length; i++) st.mo.observe(roots[i], OPTS);
    } catch (e) {
      return -2;
    }
    window.__abDeltaStruct = st;
  }
  return added;
})()"""

#: R3: 구조 감시 회수 — 밀린 기록을 지금 처리하고(takeRecords), 확인할 제거 노드를 resolving 으로 옮겨 그 수를 돌려준다.
#: -1 = 이 세대 감시 없음(회수 불가), -2 = 구조 변화(dirty). __FINAL__ 이면 이후의 확인 대상 제거도 곧바로 dirty 로 알린다.
_STRUCT_JS = """(() => {
  const st = window.__abDeltaStruct;
  if (!st || st.gen !== __GEN__ || !st.mo || typeof st.take !== 'function') return -1;
  if (!st.told) st.take(st.mo.takeRecords());
  if (st.dirty) return -2;
  st.resolving = st.pending.splice(0);
  if (__FINAL__) st.final = true;
  return st.resolving.length;
})()"""


#: R3: _SCOPE_JS 가 구조 감시를 걸지 못했을 때의 값
_ARM_FAILED = -2


def _has_any_root(node: Dict[str, Any]) -> bool:
    """DOM.describeNode(pierce) 트리에 shadow root(열림·닫힘)가 하나라도 있는가."""
    stack = [node]
    while stack:
        cur = stack.pop()
        if cur.get("shadowRoots"):
            return True
        stack.extend(cur.get("children") or ())
        if cur.get("contentDocument"):
            stack.append(cur["contentDocument"])
    return False


def _has_closed_root(node: Dict[str, Any]) -> bool:
    """DOM.getDocument(pierce) 트리에 닫힌 shadow root 가 있는가(같은 프로세스 프레임 문서 포함)."""
    stack = [node]
    while stack:
        cur = stack.pop()
        for root in cur.get("shadowRoots") or ():
            if root.get("shadowRootType") == "closed":
                return True
            stack.append(root)
        stack.extend(cur.get("children") or ())
        if cur.get("contentDocument"):
            stack.append(cur["contentDocument"])
    return False


def _frame_ids(tree: Dict[str, Any]) -> List[str]:
    out: List[str] = []
    stack = [tree]
    while stack:
        node = stack.pop(0)
        fid = (node.get("frame") or {}).get("id")
        if fid:
            out.append(str(fid))
        stack.extend(node.get("childFrames") or [])
    return out


class SubmitWatch:
    """페이지 하나의 submit 이벤트 수(count) — 격리 world 리스너가 바인딩으로 알린다(동기 확인 가능, 공개 확정 직전까지).

    ensure(doc): 지금 문서의 모든 프레임에 설치(이미 이 문서·같은 프레임 수면 왕복 0). 새 문서·새 프레임에는 새 문서 스크립트로
    붙는다. 설치하지 못한 프레임(다른 출처 iframe 등)이 있거나 프레임 수가 바뀌면 판정 불명(False).
    scan(): R2 — 설치한 프레임마다 열린 shadow root 를 열거해 감시를 더하고, 닫힌 root 가 있으면 판정 불명(None)."""

    WORLD = "agent-browser-delta-submit"

    def __init__(self, page: Any) -> None:
        import secrets

        self.page = page
        self.count = 0
        self.session: Any = None
        self.binding = "__abDeltaSubmit" + secrets.token_hex(6)
        self.doc: Optional[int] = None
        self.frames = -1
        self.context_id: Optional[int] = None
        self.contexts: List[int] = []
        #: R3: 구조 감시 세대(입력 직전 scan(arm=True) 마다 +1)와 격리 world 가 구조 변화를 알린 세대들
        self.gen = 0
        self.dirty: set = set()

    def _called(self, event: Any) -> None:
        if isinstance(event, dict) and event.get("name") == self.binding:
            payload = event.get("payload")
            if isinstance(payload, str) and payload[:1] == "d" and payload[1:].isdigit():
                self.dirty.add(int(payload[1:]))  # R3 구조 변화 알림(그 세대의 감시 구간)
                return
            self.count += 1

    def _source(self) -> str:
        return _SUBMIT_JS.replace("__BINDING__", json.dumps(self.binding))

    def frames_same(self) -> bool:
        try:
            return self.doc is not None and len(self.page.frames) == self.frames
        except Exception:  # noqa: BLE001
            return False

    async def ensure(self, doc: int) -> bool:
        if self.session is not None and self.doc == doc and self.frames_same():
            return True
        self.doc = None
        try:
            session = self.session
            source = self._source()
            if session is None:
                session = await self.page.context.new_cdp_session(self.page)
                session.on("Runtime.bindingCalled", self._called)
                await session.send("Runtime.enable")  # 없으면 이름 붙인 world 에 바인딩이 노출되지 않는다(실측)
                await session.send("Runtime.addBinding", {"name": self.binding, "executionContextName": self.WORLD})
                await session.send("Page.addScriptToEvaluateOnNewDocument", {"source": source, "worldName": self.WORLD})
                self.session = session
            ids = _frame_ids((await session.send("Page.getFrameTree")).get("frameTree") or {})
            if not ids or len(ids) != len(self.page.frames):
                return False
            contexts: List[int] = []
            for fid in ids:
                cid = await self._world(session, fid)
                out = await session.send("Runtime.evaluate", {"expression": source, "contextId": cid,
                                                              "returnByValue": True})
                if out.get("exceptionDetails") or (out.get("result") or {}).get("value") != 1:
                    return False
                contexts.append(cid)
        except Exception:  # noqa: BLE001 - 설치 실패 = 판정 불명(증분 생략, 조작은 그대로)
            return False
        self.frames, self.doc, self.context_id, self.contexts = len(ids), doc, contexts[0], contexts
        return True

    async def _world(self, session: Any, frame_id: str) -> int:
        """프레임의 격리 world 실행 문맥 id(접근할 수 없는 프레임이면 예외)."""
        world = await session.send("Page.createIsolatedWorld", {"frameId": frame_id, "worldName": self.WORLD})
        return int(world["executionContextId"])

    async def scan(self, arm: bool = False) -> Optional[int]:
        """R2 제출 감시 범위 대조: 설치한 모든 프레임에서 열린 shadow root(중첩 포함)를 열거해 새 root 에 감시를 붙이고, 새로 붙인
        root 수를 돌려준다. 닫힌 shadow root 가 있거나(그 안 폼의 제출을 볼 수 없다) 열거·설치가 실패하면 None(판정 불명).
        실패하면 다음 ensure 가 다시 설치한다.
        R3: arm 이면(입력 직전) 새 세대(self.gen)로 구조 감시를 같은 열거와 함께 건다 — 한 프레임이라도 못 걸면 None."""
        if self.session is None or self.doc is None or not self.frames_same():
            return None
        if arm:
            self.gen += 1
        expr = (_SCOPE_JS.replace("__BINDING__", json.dumps(self.binding))
                .replace("__ARM__", str(self.gen if arm else 0)))
        added = 0
        try:
            for cid in self.contexts:
                out = await self.session.send("Runtime.evaluate", {"expression": expr, "contextId": cid,
                                                                   "returnByValue": True})
                got = (out.get("result") or {}).get("value") if not out.get("exceptionDetails") else None
                if got == _ARM_FAILED:
                    return None  # R3 구조 감시 설치 실패 = 판정 불명
                if not isinstance(got, int) or isinstance(got, bool) or got < 0:
                    self.doc = None
                    return None
                added += got
            tree = await self.session.send("DOM.getDocument", {"depth": -1, "pierce": True})
            await self.session.send("DOM.disable")  # getDocument 가 켠 DOM 이벤트 추적을 끈다(페이지 변경마다 통지 방지)
        except Exception:  # noqa: BLE001 - 열거 실패 = 판정 불명
            self.doc = None
            return None
        if _has_closed_root(tree.get("root") or {}):
            return None
        return added

    async def structure(self, gen: int, final: bool = False) -> Optional[bool]:
        """R3 구조 감시 회수: True = 이 세대(gen) 감시 구간에 폼·shadow·프레임 구조 변화 없음(확정 음성), False = 변화(dirty),
        None = 회수 불가(감시 없음·프레임 바뀜·평가 실패). 제거된 노드 중 attachShadow 를 받을 수 있는 것은 DOM.describeNode(pierce)로
        닫힌 root 까지 확인한다. final 이면 이 뒤의 확인 대상 제거는 격리 world 가 곧바로 dirty 로 알린다(공개 확정까지 동기 확인)."""
        if self.session is None or self.doc is None or not self.frames_same():
            return None
        if gen in self.dirty:
            return False
        expr = _STRUCT_JS.replace("__GEN__", str(int(gen))).replace("__FINAL__", "true" if final else "false")
        try:
            for cid in self.contexts:
                out = await self.session.send("Runtime.evaluate", {"expression": expr, "contextId": cid,
                                                                   "returnByValue": True})
                got = (out.get("result") or {}).get("value") if not out.get("exceptionDetails") else None
                if not isinstance(got, int) or isinstance(got, bool) or got == -1:
                    return None
                if got == -2:
                    return False
                if got > 0 and await self._removed_roots(cid):
                    return False
        except Exception:  # noqa: BLE001 - 회수 실패 = 판정 불명
            return None
        return gen not in self.dirty

    async def _removed_roots(self, cid: int) -> bool:
        """이 프레임 격리 world 가 잡아 둔 제거 노드(resolving) 중 하나라도 shadow root(닫힌 것 포함)를 가졌는가."""
        group = "agent-browser-delta-struct"
        try:
            out = await self.session.send("Runtime.evaluate", {"expression": "window.__abDeltaStruct.resolving",
                                                               "contextId": cid, "objectGroup": group})
            oid = (out.get("result") or {}).get("objectId")
            if out.get("exceptionDetails") or not oid:
                raise RuntimeError("resolving unreadable")
            props = await self.session.send("Runtime.getProperties", {"objectId": oid, "ownProperties": True})
            for prop in props.get("result") or ():
                if not str(prop.get("name", "")).isdigit():
                    continue
                node_id = (prop.get("value") or {}).get("objectId")
                if not node_id:
                    raise RuntimeError("node unreadable")
                got = await self.session.send("DOM.describeNode", {"objectId": node_id, "depth": -1, "pierce": True})
                if _has_any_root(got.get("node") or {}):
                    return True
        finally:
            try:
                await self.session.send("Runtime.releaseObjectGroup", {"objectGroup": group})
            except Exception:  # noqa: BLE001
                pass
        return False

    async def focus_sensitive(self) -> Optional[bool]:
        """조작 뒤 포커스가 가림 대상인가(최상위 문서 격리 world). 판단 불가면 None."""
        if self.session is None or self.context_id is None:
            return None
        try:
            out = await self.session.send("Runtime.evaluate", {"expression": _FOCUS_EXPR, "contextId": self.context_id,
                                                               "returnByValue": True})
        except Exception:  # noqa: BLE001
            return None
        got = (out.get("result") or {}).get("value") if not out.get("exceptionDetails") else None
        return {1: False, 2: True}.get(got) if isinstance(got, int) else None


@dataclass
class Verdict:
    """한 외부 호출의 판정값 누적(ON 에서만 만든다 — 호출의 CALL_OWNER 에 클래스 키로 둔다).

    승인: 게이트 판정마다(최초·실행 직전 재판정·승인 뒤 재검사) (허용, HIGH) 를 더한다 — 뒤의 음성이 앞의 양성·불명을 지우지
    않는다. 제출·민감: 실행 노드·연결 control 의 성격(입력 전 격리 판독)과 입력 전~공개 확정 사이의 submit 이벤트·문서 이동 요청.
    확정 음성(승인 경로 없음·제출 없음·민감 아님)일 때만 통과다. 미확인(None)은 불명 — 통과하지 않는다."""

    watch: Any = None
    navs: int = -1
    submit: Any = None
    submit_mark: Optional[int] = None
    decisions: List[Tuple[bool, bool]] = field(default_factory=list)
    #: 실제 승인 증표·저장 정책·elicitation 사용(실행 직전 서버 값). None = 확인 전
    approved: Optional[bool] = None
    #: (submit/default/image, 가림 대상, shadow 안) — 입력 전 실행 노드 판독. None = 불명
    nature: Optional[Tuple[bool, bool, bool]] = None
    #: 입력 전 판독한 노드 (frameId, backendNodeId)
    node: Optional[Tuple[str, int]] = None
    #: 실제 입력한 노드(click — 게이트 묶음이 대조한 노드). None = 불명
    executed: Optional[Tuple[str, int]] = None
    #: R2: 제출 감시 범위(문서 + 모든 열린 shadow root, 닫힌 root 없음)를 입력 전에 확정했고, 그 뒤 대조에서 새 root·닫힌 root·
    #: 열거 실패가 없었다. False 면 제출 없음을 증명할 수 없다 — 후보 없이 원래 응답 그대로.
    scoped: bool = False
    #: R3: 이 호출의 구조 감시 세대(입력 직전에 건 것). 0 = 없음
    gen: int = 0

    def record(self, decision: Any) -> None:
        risk = getattr(getattr(decision, "risk", None), "value", None)
        self.decisions.append((getattr(decision, "allowed", False) is True, risk not in ("low", "medium")))

    def approvals_negative(self) -> bool:
        return self.approved is False and bool(self.decisions) and all(ok and not high for ok, high in self.decisions)

    def clean(self) -> bool:
        """지금까지 submit 이벤트·문서 이동 요청 0, 감시 프레임·범위 그대로(동기 — 공개 확정 때도 부른다)."""
        sub = self.submit
        return (self.scoped and sub is not None and self.submit_mark is not None and sub.count == self.submit_mark
                and sub.frames_same() and self.watch is not None and self.watch.navs == self.navs
                and self.gen > 0 and self.gen not in sub.dirty)

    async def rescan(self, final: bool = False) -> bool:
        """R2: 입력 뒤 다시 대조 — 열거 뒤 새로 붙은 열린 root(그 사이 제출을 볼 수 없었다)·닫힌 root·열거 실패면 범위를 잃는다.
        R3: 그리고 입력 직전부터의 구조 감시가 확정 음성이어야 한다(구조 변화·회수 불가면 범위를 잃는다)."""
        if self.scoped and (self.submit is None or await self.submit.scan() != 0
                            or await self.submit.structure(self.gen, final) is not True):
            self.scoped = False
        return self.scoped


class HitlTap:
    """ON 서버의 게이트 판정을 그대로 돌려주며, 이 호출에 판정값 기록(Verdict)이 있으면 결과를 더한다(판정 입력·결과 불변)."""

    def __init__(self, gate: Any) -> None:
        self.__dict__["_gate"] = gate

    def evaluate(self, ctx: Any) -> Any:
        decision = self._gate.evaluate(ctx)
        from actions.dispatcher import CALL_OWNER

        owner = CALL_OWNER.get()
        verdict = owner.get(Verdict) if isinstance(owner, dict) else None
        if verdict is not None:
            verdict.record(decision)
        return decision

    def __getattr__(self, name: str) -> Any:
        return getattr(self.__dict__["_gate"], name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self.__dict__["_gate"], name, value)


__all__ = ["Baseline", "Candidate", "ObserveStart", "CONTEXT_KEYS", "COMPARE_FIELDS", "DELTA_KEY", "DELTA_MAX_CHARS", "DocWatch", "K_MAX", "KNOWN_ROLES",
           "HitlTap", "NATURE_FN", "SubmitWatch", "Verdict",
           "View", "compute_delta", "fits", "merge_signal", "project", "published_ids"]
