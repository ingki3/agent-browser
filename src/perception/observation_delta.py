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
"""

from __future__ import annotations

import json
from dataclasses import dataclass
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
    """페이지 하나의 최상위 문서 이동(전체 URL — 해시·history 왕복·같은 URL 새 문서 포함)·팝업·닫힘을 센다.

    Playwright 는 같은 문서 이동(pushState·replaceState·해시)에도 framenavigated 를 낸다. 기준 관찰 수집 시작 전에 붙이고
    떼지 않는다(끊김 없음). 수가 기준 때와 다르면 그 사이 주소·문서·탭이 바뀐 것 — 증분을 생략한다."""

    def __init__(self, page: Any) -> None:
        self.page = page
        self.count = 0
        page.on("framenavigated", self._nav)
        page.on("popup", self._bump)
        page.on("close", self._bump)

    def _nav(self, frame: Any) -> None:
        if getattr(frame, "parent_frame", None) is None:
            self.count += 1

    def _bump(self, *_: Any) -> None:
        self.count += 1


__all__ = ["Baseline", "Candidate", "ObserveStart", "CONTEXT_KEYS", "COMPARE_FIELDS", "DELTA_KEY", "DELTA_MAX_CHARS", "DocWatch", "K_MAX", "KNOWN_ROLES",
           "View", "compute_delta", "fits", "merge_signal", "project", "published_ids"]
