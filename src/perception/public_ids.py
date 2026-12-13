"""WS-105 (#321·#322): 공개 관찰 id 의 수명 — 번호 할당·작업 공간별 활성 표·호출 문맥.

확정 4(`.hermes/plans/ws103-104-confirmed.md`): 누를 수 있는 id 는 **가장 최근 응답에 실린 id** 뿐이고, 응답에서 잘린 id 는
등록하지 않는다. 설계는 `.hermes/plans/ws105-id-lifecycle.md` v2 확정 절.

* 번호(`IdAllocator`): `@eN` 의 N 은 서버 전체에서 겹치지 않는 십진수. 상태 폴더 파일에서 구간을 원자적으로 예약해(flock)
  서버를 다시 띄워도 이어진다 — 같은 (id, epoch) 쌍을 다른 대상에 다시 주지 않는다. 예약이 안 되면(폴더를 못 씀) 프로세스
  안 난수 시작값으로 물러나고 stderr 에 알린다(확률적 완화 — 보고서에 한계로 적음).
* 번호 유지(`IdSource.assign`): 직전 공개 표(활성 표)에 있던 id 이고, 같은 문서의 같은 실노드(격리 world WeakMap 표지)·같은
  역할/이름/testid/href 일 때 그 번호를 다시 쓴다. 재진입·clone·의미 변경은 새 번호.
* 묶음 신원(R1): 묶음은 번호를 매긴 **뒤** 계산되므로, 관찰 끝(`finalize_groups` — 반복 묶음 표시 블록을 만든 직후)에 각 id 의
  (공개 묶음 소속·표제, 실행 고정 group_path·group_heading)을 그 번호가 처음 정해질 때 기록한 값과 비교한다. 다르면(묶음 밖→안,
  표제·소속 변경) 그 관찰 안에서 새 번호로 바꾼다(`rename_observation`). 같으면 묶음 구성원(repeated 전용 포함)도 번호 유지.
  번호 하나의 묶음 신원은 한 epoch 동안 바뀌지 않는다 — 공개 응답에서 보이는 의미가 다르면 옛 번호가 가지 않는다.
* 활성 표(`WorkspaceIds`): 작업 공간마다. 최외곽 반환에서 가림·IPI·잘림·refit 을 모두 마친 응답의 표시 id(elements ∪
  repeated 구성원)만 동기 구간에서 한 번에 교체한다. 그 관찰 뒤 같은 작업 공간에 다른 dispatch 가 있었으면(경쟁에서 짐)
  교체하지 않는다.
* 호출 문맥: 외부 단건 호출(최외곽)만 공개 id 를 검사·발행한다. batch·레시피 재생·기억한 페이지 같은 서버 도구 안쪽 호출은
  내부 해석 문맥(`internal_scope`) — 검사하지 않고, 서버 도구가 끝날 때 최종 응답에 실린 관찰만 발행한다.
"""

from __future__ import annotations

import copy
import logging
import os
import secrets
import sys
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: 공개 id 접두(계약 문자열 모양 `@eN` 그대로).
PUBLIC_PREFIX = "@e"
#: 한 번에 예약하는 번호 구간 크기 — 재시작마다 최대 이만큼 건너뛴다(번호가 짧게 남게 작게).
BLOCK_SIZE = 256
#: 예약 파일 이름(상태 폴더 — 사람 인계·승인 증표와 같은 신뢰 구역, 0600).
COUNTER_FILE = "public-id-next"

#: 거부 응답 문구(고정 — id·페이지 글자를 싣지 않는다).
NOT_CURRENT_MESSAGE = ("element_id 가 이 작업 공간의 가장 최근 관찰 응답에 없습니다(잘렸거나 이전 관찰의 id) — "
                       "다시 관찰한 뒤 그 응답의 id 를 쓰세요.")
LOST_RACE_MESSAGE = ("같은 작업 공간의 다른 호출이 이 관찰보다 늦게 시작해 먼저 끝났습니다 — 이 관찰의 id 는 쓸 수 없습니다. "
                     "다시 관찰하세요.")

class IdAllocator:
    """서버 전체 공개 번호. root 가 있으면 그 폴더의 파일에서 BLOCK_SIZE 구간을 예약한다(프로세스 간 원자적 — flock)."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = Path(root) if root is not None else None
        self._next = 0
        self._end = 0
        self.strict = root is not None

    def next(self) -> int:
        if self._next >= self._end:
            self._reserve()
        n = self._next
        self._next += 1
        return n

    def _reserve(self) -> None:
        if self.root is not None and self.strict:
            try:
                start = _reserve_block(self.root, BLOCK_SIZE)
                self._next, self._end = start, start + BLOCK_SIZE
                return
            except OSError as exc:
                self.strict = False
                print(f"[agent-browser] 공개 id 번호 구간을 예약하지 못했습니다({type(exc).__name__}) — 프로세스 안 "
                      "난수 시작값으로 계속합니다(재시작 뒤 번호 비중복은 확률적).", file=sys.stderr)
        if self._end == 0:
            self._next = 1 if self.root is None else 10_000_000 + secrets.randbelow(80_000_000)
        else:
            self._next = self._end
        self._end = self._next + BLOCK_SIZE


def _reserve_block(root: Path, size: int) -> int:
    """root/COUNTER_FILE 의 다음 번호를 읽고 size 만큼 올려 쓴다(배타 잠금). 반환: 예약 구간 시작(1 이상)."""
    import fcntl

    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / COUNTER_FILE
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        raw = os.read(fd, 64).decode("ascii", "replace").strip()
        start = int(raw) if raw.isdigit() and int(raw) > 0 else 1
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        os.write(fd, str(start + size).encode("ascii"))
        os.fsync(fd)
        return start
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@dataclass(frozen=True)
class PublishedView:
    """작업 공간의 활성 표 — 가장 최근에 확정한 외부 관찰 응답의 표시 id."""

    ids: FrozenSet[str] = frozenset()
    epoch: int = -1
    engine: int = 0
    #: id → 번호 유지 키(같은 노드·같은 의미면 다음 관찰이 같은 번호를 쓴다)
    keys: Tuple[Tuple[str, Any], ...] = ()


@dataclass
class WorkspaceIds:
    """작업 공간 하나의 공개 id 상태."""

    view: PublishedView = field(default_factory=PublishedView)
    #: 이 작업 공간의 dispatch 순번(외부·내부 모두) — 관찰의 세대
    seq: int = 0
    #: 활성 표를 마지막으로 교체한 관찰의 dispatch 순번 — 이보다 앞선 관찰이 늦게 돌아오면 역전(패자 후보)
    published_seq: int = 0
    #: WS-104(#313, --observe-delta 켬): 증분 기준 — 최종 발행한 외부 관찰 또는 채택한 증분의 불변 공개 뷰·옵션·감시 기록.
    #: 꺼짐이면 늘 None(쓰지도 읽지도 않는다).
    delta: Any = None

    def current(self, engine: Any) -> Optional[PublishedView]:
        view = self.view
        if view.engine != id(engine) or view.epoch != getattr(engine, "epoch", None):
            return None
        return view

    def allows(self, engine: Any, element_id: str) -> bool:
        view = self.current(engine)
        return view is not None and element_id in view.ids

    def reusable(self, engine: Any) -> Dict[Any, str]:
        view = self.current(engine)
        if view is None:
            return {}
        return {key: eid for eid, key in view.keys if key is not None and eid in view.ids}

    def publish(self, engine: Any, visible: Iterable[str], seq: Optional[int] = None) -> PublishedView:
        shown = frozenset(v for v in visible if isinstance(v, str))
        if seq is not None:
            self.published_seq = max(self.published_seq, int(seq))
        keys_of = getattr(engine, "id_keys", {}) or {}
        self.view = PublishedView(ids=shown, epoch=int(getattr(engine, "epoch", 0)), engine=id(engine),
                                  keys=tuple((eid, keys_of.get(eid)) for eid in sorted(shown)))
        return self.view


class IdSource:
    """엔진에 붙이는 번호 공급원(서버 경로만) — 번호 유지 판정은 그 작업 공간의 활성 표 기준."""

    def __init__(self, allocator: IdAllocator, table: WorkspaceIds) -> None:
        self.allocator = allocator
        self.table = table

    def fresh(self) -> str:
        return f"{PUBLIC_PREFIX}{self.allocator.next()}"

    def reuse_map(self, engine: Any) -> Dict[Any, str]:
        return self.table.reusable(engine)


class _CandidateSource:
    """WS-104: 증분 후보 엔진 사본의 번호 공급원 — 번호 유지 판정은 **활성 엔진**의 공개 표 기준(사본은 활성 엔진의 상태를 그대로
    복사했으므로 같은 노드·같은 의미면 같은 공개 번호), 새 번호는 같은 서버 전체 할당원."""

    def __init__(self, source: IdSource, owner: Any) -> None:
        self.allocator = source.allocator
        self.table = source.table
        self._source = source
        self._owner = owner

    def fresh(self) -> str:
        return self._source.fresh()

    def reuse_map(self, engine: Any) -> Dict[Any, str]:
        return self._source.reuse_map(self._owner)


# ------------------------------------------------------------------ 호출 문맥

#: 외부 단건 호출(최외곽)의 발행 자리: {"seq": 관찰 dispatch 순번, "pins": 디스패처 후보 핀, ...}. 중첩 호출은 같은 자리.
_EXTERNAL: ContextVar[Optional[Dict[str, Any]]] = ContextVar("ws105_public_external", default=None)
#: 서버 도구 안쪽(batch·레시피·기억한 페이지) 내부 해석 문맥: {"seq": 마지막 관찰 dispatch 순번, "observed": bool}.
_INTERNAL: ContextVar[Optional[Dict[str, Any]]] = ContextVar("ws105_public_internal", default=None)
#: call_tool 중첩 깊이(헤드리스 재시도처럼 호출 안에서 다시 부른 call_tool 은 최외곽이 아니다).
_DEPTH: ContextVar[int] = ContextVar("ws105_public_depth", default=0)


def external_holder() -> Optional[Dict[str, Any]]:
    """지금이 외부 최외곽 호출 흐름이면 그 발행 자리, 아니면 None."""
    if _INTERNAL.get() is not None:
        return None
    return _EXTERNAL.get()


def internal_holder() -> Optional[Dict[str, Any]]:
    return _INTERNAL.get()


def is_external() -> bool:
    return external_holder() is not None


class _Scope:
    def __init__(self, var: ContextVar, value: Any) -> None:
        self.var, self.value, self.token = var, value, None

    def __enter__(self) -> Any:
        self.token = self.var.set(self.value)
        return self.value

    def __exit__(self, *exc: Any) -> None:
        self.var.reset(self.token)


def internal_scope() -> _Scope:
    """서버 도구 안쪽 호출 문맥(with). 이미 안쪽이면 같은 자리를 다시 쓴다."""
    holder = _INTERNAL.get()
    return _Scope(_INTERNAL, holder if holder is not None else {"seq": None, "observed": False})


class call_depth:  # noqa: N801 - with 로 쓰는 작은 범위 객체
    """call_tool 한 번의 범위: 최외곽(깊이 0)이고 내부 문맥이 아니면 새 발행 자리를 연다."""

    def __enter__(self) -> Optional[Dict[str, Any]]:
        depth = _DEPTH.get()
        self.depth_token = _DEPTH.set(depth + 1)
        self.ext_token = None
        if depth == 0 and _INTERNAL.get() is None:
            self.ext_token = _EXTERNAL.set({"seq": None, "pins": None})
            return _EXTERNAL.get()
        return None

    def __exit__(self, *exc: Any) -> None:
        if self.ext_token is not None:
            _EXTERNAL.reset(self.ext_token)
        _DEPTH.reset(self.depth_token)


def outermost() -> bool:
    """지금 call_tool 이 최외곽인가(깊이 1 = 자기 자신만)."""
    return _DEPTH.get() <= 1


def visible_ids(data: Any) -> Optional[FrozenSet[str]]:
    """응답 data 의 표시 id(elements ∪ repeated 구성원). 관찰이 없으면 None."""
    from perception.repeated import repeated_ids

    if not isinstance(data, dict):
        return None
    obs = data.get("observation")
    els = obs.get("elements") if isinstance(obs, dict) else None
    if not isinstance(els, list):
        return None
    out = {e.get("element_id") for e in els if isinstance(e, dict) and isinstance(e.get("element_id"), str)}
    return frozenset(out | set(repeated_ids(data.get("repeated"))))


# ------------------------------------------------------------------ 서버 경로 엔진

#: 번호를 유지할 때 그대로 옮기는 핸들 칸(같은 객체를 고쳐 써서 그 객체를 쥔 노드 핀이 살아 있게).
#: R1: 묶음 실행 고정(group_path·group_heading)은 옮기지 않는다 — 유지한 핸들은 활성 공개 id 의 핸들이기도 해서, 이 관찰이 묶음
#: 계산(repeated_v1160)을 다시 하기 전·진 관찰·취소된 관찰이 그 고정을 지우면 안 된다(묶음이 바뀌었으면 finalize_groups 가 새
#: 번호로 떼어 낸다).
_REUSE_FIELDS = ("epoch", "role", "name", "css_path", "is_shadow", "backend_node_id", "host_path", "testid", "href")
#: 관찰 끝 묶음 신원 비교를 기다리는 관찰 수 상한(실패·취소로 끝나지 않은 것은 오래된 것부터 버린다).
_OBS_INFO_MAX = 8
_MISSING = object()


def _default_top_n() -> int:
    from contracts import thresholds

    return int(thresholds.DEFAULT_PRUNE_TOP_N)


_DEFAULT_TOP_N = _default_top_n()
#: 부모 PerceptionEngine.observe_page 가 force_full_tree 때 남기는 단계 이름(관측용, 같은 값).
_FULL_TREE_STAGE = ("full_tree",)
#: 재사용 대기 번호 상한(한 epoch 안 서로 다른 노드 수 — 넘으면 새 번호만).
_SPARE_MAX = 4096


#: 서버 경로 수집 스크립트 = 동결된 sanitizer.COLLECT_SCRIPT 에 실노드 표지(문서별 WeakMap 순번 + 문서 표지)만 덧붙인 것. 같은
#: page.evaluate 한 번이라 왕복이 늘지 않는다(격리 world 별도 판독은 지연 예산 p50 +1ms 를 넘었다 — 보고서). 표지는 페이지
#: world 에 있어 페이지가 흔들 수 있지만, 번호 유지 키는 역할·이름·testid·href 를 함께 비교하므로 흔들어도 같은 의미의 노드끼리만
#: 번호가 이어지거나(재렌더와 같음) 새 번호가 될 뿐 — 보이는 의미가 다른 대상에 옛 번호가 가지 않는다.
_TAG_SETUP = (
    "const results = [];\n"
    "  const __abK = Symbol.for('agent-browser.public-ids');\n"
    "  let __abG = window[__abK];\n"
    "  if (!__abG || !(__abG.w instanceof WeakMap) || typeof __abG.n !== 'string') {\n"
    "    __abG = {n: Math.random().toString(36).slice(2) + Date.now().toString(36), w: new WeakMap(), i: 0};\n"
    "    try { Object.defineProperty(window, __abK, {value: __abG, configurable: true}); } catch (e) {}\n"
    "  }\n"
    "  const __abL = [];\n"
    "  const __abT = (el) => { let k = __abG.w.get(el); if (k === undefined) { k = ++__abG.i; __abG.w.set(el, k); }\n"
    "    __abL.push(k); };"
)


def _tagged_collect_script() -> Optional[str]:
    """표지는 원소마다 칸을 붙이지 않고 문자열 하나('문서표지:순번,순번,…' — results 순서)로 싣는다(전송·파싱 비용)."""
    from perception.sanitizer import COLLECT_SCRIPT

    head, push, ret = "const results = [];", "results.push({\n        seq: seq++,", "    elements: results,\n"
    if any(COLLECT_SCRIPT.count(x) != 1 for x in (head, push, ret)):
        return None  # 수집 스크립트 모양이 바뀜 — 표지 없이(번호 유지 없음, 안전한 쪽)
    return (COLLECT_SCRIPT.replace(head, _TAG_SETUP)
            .replace(push, "__abT(el);\n      " + push)
            .replace(ret, ret + "    __ab: __abG.n + ':' + __abL.join(','),\n"))


def _parse_tags(raw: Any, count: int) -> Optional[Tuple[str, List[str]]]:
    """'문서표지:1,2,…' → (문서표지, [순번 글자…]) — 개수만 확인한다. 각 순번은 쓸 때(표시판에 오른 후보만 — `_tag_at`) 확인한다
    (R1 지연: 전체 후보 수백 개를 매번 숫자로 바꾸지 않는다). 모양이 다르면 None(번호 유지 없음)."""
    if not isinstance(raw, str) or ":" not in raw:
        return None
    doc, _, rest = raw.partition(":")
    parts = rest.split(",") if rest else []
    if not doc or len(parts) != count:
        return None
    return doc, parts


def _tag_at(raws: List[Any], parts: List[str], seq: Any) -> Optional[int]:
    """수집 순번 seq 의 실노드 표지. 수집 스크립트는 results 를 seq 0,1,2… 순서로 쌓고 표지도 같은 순서라 seq 자리를 보되, 그 자리
    원소의 seq 가 같을 때만 쓴다(아니면 None — 번호 유지 없음, 안전한 쪽)."""
    if not isinstance(seq, int) or not 0 <= seq < len(parts):
        return None
    raw = raws[seq]
    tag = parts[seq]
    if not isinstance(raw, dict) or raw.get("seq") != seq or not tag.isdigit():
        return None
    return int(tag) or None


_TAGGED_COLLECT = _tagged_collect_script()


def _engine_cls() -> Any:
    from perception.engine import PerceptionEngine

    return PerceptionEngine


class PublicPerceptionEngine(_engine_cls()):  # type: ignore[misc]
    """MCP 서버 경로 엔진 — 동결된 perception/engine.py(바이트 고정 시험)를 고치지 않고 번호 규칙만 바꾼다.

    id_source 가 없으면(바인딩 전) 부모와 같은 번호(@e1..@eN). 있으면 서버 전체 비중복 번호 + 직전 공개 표 기준 번호 유지.
    실노드 표지는 node_keys[id] = (표지, 핸들 객체) — 번호 유지 판정에만 쓴다(실행 직전 실노드 결속 확인 #325 는 범위 밖:
    재렌더와 clone 을 구별할 수 없어 기준 동작 유지, 조정자 결정 C).
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.id_source: Any = None
        self.id_keys: Dict[str, Any] = {}
        self.node_keys: Dict[str, Tuple[Any, Any]] = {}
        self._keys_in_flight: Optional[list] = None
        #: 한 번도 공개되지 않은 후보 번호(잘림·패자·내부 관찰) — 같은 노드·같은 의미면 다시 쓴다(밖에 보인 적 없는 쌍이라
        #: 다른 대상에 간 적이 없다). 번호 소모·예약 파일 쓰기를 줄인다. 공개된 적 있는 번호는 여기 오지 않는다.
        self._spare: Dict[Any, str] = {}
        self._ever_published: set = set()
        #: id → 등록한 dispatch 순번(발행 때 그보다 뒤에 시작한 진행 중 후보의 핸들은 지우지 않는다)
        self._reg_seq: Dict[str, int] = {}
        #: R1: id → 묶음 신원(공개 묶음 표시, group_path, group_heading) — 그 번호가 처음 정해질 때 기록, 이후 불변.
        self.id_groups: Dict[str, Any] = {}
        #: R1: id(관찰 결과) → (결과, [(id, 핸들, 유지 종류, 되돌림)]) — finalize_groups 가 꺼낸다.
        self._obs_info: Dict[int, Tuple[Any, list]] = {}

    def _dispatch_seq(self) -> int:
        source = self.id_source
        return int(getattr(getattr(source, "table", None), "seq", 0) or 0)

    def _pending_reuse(self, shown: Any) -> Dict[Any, str]:
        """아직 한 번도 공개되지 않은(진행 중·잘림·패자) 번호의 유지 키 → id. 묶음 고정이 걸린 핸들은 뺀다."""
        out: Dict[Any, str] = {}
        for eid, k in self.id_keys.items():
            h = self._handles.get(eid)
            if k is not None and h is not None and h.group_path is None \
                    and eid not in self._ever_published and eid not in shown:
                out.setdefault(k, eid)
        return out

    def register_external_handle(self, element_id: str, handle: Any) -> None:
        super().register_external_handle(element_id, handle)
        self._reg_seq[element_id] = self._dispatch_seq()

    def candidate_copy(self) -> "PublicPerceptionEngine":
        """WS-104: 증분 후보 관찰용 격리 사본 — 핸들 객체까지 복사한다(후보 관찰이 번호 유지로 핸들 칸을 제자리 고쳐도 활성
        객체·노드 핀은 그대로). 번호 공급원(할당원·활성 표)은 공유한다(표는 읽기만, 번호는 서버 전체 비중복)."""
        twin = copy.copy(self)
        twins: Dict[int, Any] = {}

        def dup(h: Any) -> Any:
            got = twins.get(id(h))
            if got is None:
                got = twins[id(h)] = copy.copy(h)
            return got

        twin._handles = {eid: dup(h) for eid, h in self._handles.items()}
        twin.node_keys = {eid: (nk[0], dup(nk[1])) for eid, nk in self.node_keys.items()}
        twin.id_keys = dict(self.id_keys)
        twin._spare = dict(self._spare)
        twin._ever_published = set(self._ever_published)
        twin._reg_seq = dict(self._reg_seq)
        twin.id_groups = dict(self.id_groups)
        twin._obs_info = {}
        twin._keys_in_flight = None
        if self.id_source is not None:
            twin.id_source = _CandidateSource(self.id_source, self)
        return twin

    def adopt_candidate(self, twin: "PublicPerceptionEngine") -> None:
        """WS-104: 채택한 증분 후보의 엔진 상태로 동기 교체(발행 확정 구간에서만 — 같은 epoch·같은 엔진 확인 뒤)."""
        for name in ("_handles", "id_keys", "node_keys", "_spare", "_ever_published", "_reg_seq", "id_groups",
                     "_last_recovery", "_last_latency_ms"):
            setattr(self, name, getattr(twin, name))

    def bump_epoch(self, reason: str = "navigation") -> int:
        self.id_keys.clear()
        self.node_keys.clear()
        self._spare.clear()
        self._ever_published.clear()
        self._reg_seq.clear()
        self.id_groups.clear()
        self._obs_info.clear()
        return super().bump_epoch(reason)

    def retain_only(self, ids: Any, upto_seq: Optional[int] = None) -> None:
        """발행 때: 공개 id 밖 핸들·키를 지운다(이전 관찰에만 있던 id·잘린 id 가 엔진에 남지 않게). upto_seq 를 주면 그보다
        뒤 dispatch 가 등록한(진행 중 후보 — 아직 발행 전) 핸들은 남긴다(그 후보가 발행하면 자기 표로 정리된다)."""
        keep = set(ids)
        if upto_seq is not None:
            keep |= {eid for eid, reg in self._reg_seq.items() if reg > upto_seq and eid in self._handles}
        self._ever_published |= keep
        for eid in keep:
            key = self.id_keys.get(eid)
            if key is not None and self._spare.get(key) == eid:
                self._spare.pop(key, None)
        for eid, handle in list(self._handles.items()):
            key = self.id_keys.get(eid)
            if eid not in keep and key is not None and eid not in self._ever_published \
                    and len(self._spare) < _SPARE_MAX:
                self._spare[key] = eid
        for store in (self._handles, self.id_keys, self.node_keys, self._reg_seq, self.id_groups):
            for eid in [k for k in store if k not in keep]:
                store.pop(eid, None)

    async def observe_page(self, tab_id: Optional[str] = None, prune_top_n: int = _DEFAULT_TOP_N, force_full_tree: bool = False,
                           *, page: Any = None, cdp: Any = None, goal_keywords: Any = (),
                           tag_nodes: bool = False) -> Any:
        """부모 관찰과 같은 단계(모듈 함수 collect·prune_async 를 그대로 — 패치 가능). tag_nodes(서버 경로)면 같은 수집
        evaluate 에서 실노드 표지를 함께 받아, 표시판을 만들기 **전에** 번호 유지에 쓴다."""
        from perception.sanitizer import parse_collection
        import time

        from perception import engine as eng

        if page is None:
            raise ValueError("page 핸들이 필요합니다 (BrowserCore.get_active_page).")
        started = time.perf_counter()
        raws: List[Any] = []
        parts: List[str] = []
        doc = None
        if tag_nodes and self.id_source is not None and _TAGGED_COLLECT is not None:
            payload = await page.evaluate(_TAGGED_COLLECT)
            raws = (payload.get("elements") or []) if isinstance(payload, dict) else []
            parsed = _parse_tags(payload.pop("__ab", None) if isinstance(payload, dict) else None, len(raws))
            if parsed is not None:
                doc, parts = parsed
            sanitized = parse_collection(payload)
        else:
            sanitized = await eng.collect(page)
        candidates = list(sanitized.elements)
        shadow_result = None
        if self.enable_shadow_pierce and cdp is not None:
            shadow_result = await self._merge_shadow(candidates, cdp)
        top_n = prune_top_n or self.default_top_n
        # 회복 기록은 부모와 같은 값(force_full_tree 면 부모가 쓰는 단계 이름 하나) — 부모 observe_page 를 그대로 따른다.
        recovery = eng.RecoveryTrace(final_top_n=top_n)
        if force_full_tree:
            recovery.stages_used = list(_FULL_TREE_STAGE)
            scored = await eng.prune_async(candidates, len(candidates), goal_keywords)
        else:
            scored = await eng.prune_async(candidates, top_n, goal_keywords)
        self._last_recovery = recovery
        keys = None
        if doc is not None:
            keys = []
            for item in scored:
                tag = _tag_at(raws, parts, item.element.seq)
                keys.append((doc, tag) if tag else None)
        self._keys_in_flight = keys
        try:
            result = self._build_result(sanitized, scored, shadow_result)
        finally:
            self._keys_in_flight = None
        self._last_latency_ms = (time.perf_counter() - started) * 1000
        return result

    def _build_result(self, sanitized: Any, scored: Any, shadow: Any) -> Any:
        source = self.id_source
        if source is None:
            return super()._build_result(sanitized, scored, shadow)
        from contracts import ObserveResult
        from perception import engine as eng

        node_keys = self._keys_in_flight
        reuse = source.reuse_map(self)
        reg = self._dispatch_seq()
        shown = source.table.view.ids if getattr(source, "table", None) is not None else frozenset()
        pending: Optional[Dict[Any, str]] = None
        used: set = set()
        observed = []
        entries: list = []
        stores = (self._handles, self.id_keys, self.node_keys, self._reg_seq)
        for idx, item in enumerate(scored):
            el = item.element
            raw = node_keys[idx] if node_keys is not None and idx < len(node_keys) else None
            node_key = tuple(raw) if isinstance(raw, (list, tuple)) and len(raw) == 2 else None
            key = (node_key, el.role, el.name, bool(el.is_shadow), el.testid, el.href) if node_key else None
            element_id = reuse.get(key) if key is not None else None
            prev = self._handles.get(element_id) if element_id else None
            kind = "published"
            if element_id is None or element_id in used or prev is None:
                element_id, prev, kind = None, None, None
                spare = self._spare.pop(key, None) if key is not None else None
                if spare is None and key is not None:
                    # 진행 중(아직 발행 전) 다른 후보가 같은 노드·같은 의미에 준 번호 — 동시 관찰 둘이 같은 번호를 보게.
                    # 묶음 고정이 걸린 후보 핸들은 잇지 않는다(공개 번호 유지와 같은 조건).
                    if pending is None:
                        pending = self._pending_reuse(shown)
                    spare = pending.get(key)
                if spare is not None and spare not in used and spare not in self._ever_published:
                    element_id, kind = spare, "unpublished"  # 새 핸들 객체(옛 후보의 묶음 고정을 잇지 않는다 — 공개된 적 없는 번호)
                if element_id is None:
                    element_id = source.fresh()
            undo = tuple(s.get(element_id, _MISSING) for s in stores) if kind is not None else None
            used.add(element_id)
            self.id_keys[element_id] = key
            self._reg_seq[element_id] = reg
            observed.append(eng._to_observed(item, element_id))
            handle = eng.ElementHandle(element_id=element_id, epoch=self._epoch, role=el.role, name=el.name,
                                       css_path=el.css_path, is_shadow=el.is_shadow, testid=el.testid, href=el.href)
            if prev is not None:
                for name in _REUSE_FIELDS:
                    setattr(prev, name, getattr(handle, name))
                handle = prev
            else:
                self._handles[element_id] = handle
            if node_key is not None:
                self.node_keys[element_id] = (node_key, handle)
            else:
                self.node_keys.pop(element_id, None)
            entries.append((element_id, handle, kind, undo))
        summary = eng._summarize(observed)
        result = ObserveResult(title=sanitized.title, url=sanitized.url, snapshot_epoch=self._epoch, elements=observed,
                               axtree_summary=summary, token_count=eng.estimate_tokens(summary))
        info = self._obs_info
        while len(info) >= _OBS_INFO_MAX:
            info.pop(next(iter(info)))
        info[id(result)] = (result, entries)
        return result

    def finalize_groups(self, token: Any, block: Any) -> Dict[str, str]:
        """R1: 관찰 끝(반복 묶음 표시 블록을 만든 직후, 동기) — 이 관찰이 유지한 번호의 묶음 신원이 그 번호의 기록과 다르면 새 번호.
        token = 이 관찰의 observe_page 결과(그 객체). 반환: {옛 id: 새 id}(바꾼 것만). 처음 정해진 번호는 신원을 기록한다."""
        info = self._obs_info.pop(id(token), None)
        source = self.id_source
        if info is None or info[0] is not token or source is None:
            return {}
        shown = display_groups(block)
        groups = self.id_groups
        renamed: Dict[str, str] = {}
        stores = (self._handles, self.id_keys, self.node_keys, self._reg_seq)
        for eid, handle, kind, undo in info[1]:
            sig = (shown.get(eid), handle.group_path, handle.group_heading)
            known = groups.get(eid, _MISSING)
            if known is _MISSING:
                groups[eid] = sig
                continue
            if known == sig or kind is None:
                continue
            new = source.fresh()
            moved = copy.copy(handle)
            moved.element_id = new
            nk = self.node_keys.get(eid)
            self._handles[new] = moved
            self.id_keys[new] = self.id_keys.get(eid)
            self._reg_seq[new] = self._reg_seq.get(eid, 0)
            if nk is not None and nk[1] is handle:
                self.node_keys[new] = (nk[0], moved)
            if self._handles.get(eid) is handle:  # 뒤 관찰이 그 자리를 다시 쓰지 않았으면 옛 번호 자리를 되돌린다
                for store, old in zip(stores, undo or ()):
                    if old is _MISSING:
                        store.pop(eid, None)
                    else:
                        store[eid] = old
                if kind == "published":
                    # 유지한 핸들은 활성 공개 id 의 핸들 — 이 관찰의 묶음 계산이 덮은 고정을 그 번호의 기록으로 되돌린다.
                    handle.group_path, handle.group_heading = known[1], known[2]
            groups[new] = sig
            renamed[eid] = new
        return renamed


def display_groups(block: Any) -> Dict[str, Tuple[str, Any]]:
    """반복 묶음 표시 블록 → {구성원 id: ("g", 공개 묶음 표제 또는 None)}. 블록이 없으면 빈 dict(모두 묶음 밖)."""
    out: Dict[str, Tuple[str, Any]] = {}
    groups = block.get("groups") if isinstance(block, dict) else None
    for g in groups if isinstance(groups, list) else ():
        if not isinstance(g, dict):
            continue
        label = ("g", g.get("group"))
        for m in g.get("members") or ():
            if isinstance(m, dict) and isinstance(m.get("id"), str):
                out[m["id"]] = label
    return out


def rename_observation(observed: Any, extras: List[Any], block: Any, renamed: Dict[str, str]) -> Tuple[Any, List[Any]]:
    """R1: 관찰 안 id 바꾸기(묶음 신원이 바뀐 것) — elements·요약(새 결과 사본)·레이어 추가 구성원(사본)·묶음 블록(제자리)."""
    from perception import engine as eng
    from perception.repeated import HEADS_KEY

    def swap(e: Any) -> Any:
        new = renamed.get(e.element_id)
        return e if new is None else e.model_copy(update={"element_id": new})

    items = [swap(e) for e in observed.elements]
    summary = eng._summarize(items)
    observed = observed.model_copy(update={"elements": items, "axtree_summary": summary,
                                           "token_count": eng.estimate_tokens(summary)})
    if isinstance(block, dict):
        for g in block.get("groups") or ():
            for m in (g.get("members") if isinstance(g, dict) else None) or ():
                if isinstance(m, dict) and m.get("id") in renamed:
                    m["id"] = renamed[m["id"]]
        heads = block.get(HEADS_KEY)
        if isinstance(heads, dict):
            block[HEADS_KEY] = {renamed.get(k, k): v for k, v in heads.items()}
    return observed, [swap(e) for e in extras]


__all__ = [
    "BLOCK_SIZE", "COUNTER_FILE", "IdAllocator", "IdSource", "LOST_RACE_MESSAGE",
    "NOT_CURRENT_MESSAGE", "PUBLIC_PREFIX", "PublicPerceptionEngine", "PublishedView", "WorkspaceIds", "call_depth", "external_holder",
    "display_groups", "internal_holder", "internal_scope", "is_external", "outermost", "rename_observation", "visible_ids",
]
