"""MCP 도구 스키마·이름·서버 도구 목록·도구 설명(계약 ACTION_INPUT_MAP 에서 생성).

WS-48: interface/mcp_server.py 에서 동작 무변경으로 옮겼다. 이름은 mcp_server 가 재수출한다.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from contracts import ACTION_INPUT_MAP, ActionType


#: 툴 이름 접두사. MCP 클라이언트에서 다른 서버와 충돌하지 않도록 한다.
TOOL_PREFIX = "browser_"


def tool_name(action: ActionType) -> str:
    """ActionType -> MCP 툴 이름."""
    return f"{TOOL_PREFIX}{action.value}"


def action_from_tool(name: str) -> Optional[ActionType]:
    """MCP 툴 이름 -> ActionType (역변환)."""
    if not name.startswith(TOOL_PREFIX):
        return None
    raw = name[len(TOOL_PREFIX) :]
    try:
        return ActionType(raw)
    except ValueError:
        return None


def build_tool_schema(action: ActionType) -> Dict[str, Any]:
    """단일 액션의 MCP 툴 정의를 계약에서 생성한다.

    입력 스키마는 계약 모델의 `model_json_schema()` 를 서버 경계에서 `compact_schema` 로
    정리한 것이다(WS-30b — 같은 입력을 받아들이고 같은 입력을 거부한다, 계약 무수정).
    """
    model = ACTION_INPUT_MAP.get(action)
    if model is None:
        # 입력이 없는 액션도 빈 스키마로 노출한다.
        schema: Dict[str, Any] = {"type": "object", "properties": {}}
    else:
        schema = compact_schema(model.model_json_schema())

    return {
        "name": tool_name(action),
        "description": _describe(action),
        "inputSchema": schema,
    }


#: 스키마 정리에서 값을 그대로 두는 키워드(하위 스키마가 아니라 이름·값 목록이다).
_SCHEMA_VALUE_KEYS = frozenset({"enum", "const", "required", "examples", "default"})


def compact_schema(schema: Any) -> Any:
    """pydantic 기본 JSON Schema 에서 검증 의미가 없는 군더더기를 뺀다 (WS-30b).

    * `title` — 주석 키워드(검증에 쓰이지 않음). 속성 이름이 title 이어도 속성은 남는다.
    * `anyOf: [{type: T, ...}, {type: null}]` → `{type: [T, "null"], ...}` — T 쪽 제약
      (minimum 등)은 null 에 적용되지 않으므로(타입별 키워드) 두 형태가 받는 값이 같다.
      두 갈래가 이 모양이 아니면($ref·여러 타입 등) 그대로 둔다.
    * `default: null` — 주석 키워드. 다른 기본값("left", 20 …)은 에이전트가 볼 정보라 남긴다.
    """
    if isinstance(schema, list):
        return [compact_schema(x) for x in schema]
    if not isinstance(schema, dict):
        return schema
    out: Dict[str, Any] = {}
    for key, value in schema.items():
        if key == "title":
            continue
        if key == "default" and value is None:
            continue
        if key in ("properties", "$defs", "patternProperties") and isinstance(value, dict):
            out[key] = {name: compact_schema(sub) for name, sub in value.items()}
        elif key in _SCHEMA_VALUE_KEYS:
            out[key] = value
        else:
            out[key] = compact_schema(value)
    branches = out.get("anyOf")
    if isinstance(branches, list) and len(branches) == 2 and {"type": "null"} in branches:
        other = branches[0] if branches[1] == {"type": "null"} else branches[1]
        if (
            isinstance(other, dict)
            and isinstance(other.get("type"), str)
            and other["type"] != "null"
            and "$ref" not in other
            and not (set(other) & set(out) - {"anyOf"})
        ):
            merged = {k: v for k, v in out.items() if k != "anyOf"}
            merged.update(other)
            merged["type"] = [other["type"], "null"]
            if "enum" in merged:  # enum 은 타입과 별개로 값을 제한한다 — null 도 넣어야 같다
                merged["enum"] = list(merged["enum"]) + [None]
            return merged
    return out


def build_all_tools() -> List[Dict[str, Any]]:
    """19종 툴 정의 전체를 생성한다.

    `ActionType`을 순회하므로 계약에 액션이 추가되면 자동 반영된다.
    """
    return [build_tool_schema(action) for action in ActionType]


#: 계약 밖 서버 도구 (WS-29 사람 인계). 액션 툴(19종)과 **별도 목록** — 계약·ActionType 과 무관하다.
#: tools/list = build_all_tools() + build_server_tools(). 설명은 짧게(WS-30b 토큰 예산).
_WAIT_SCHEMA = {"type": "number", "maximum": 120}

from interface.server_batch import BATCH_ACTIONS as _BATCH_ACTIONS  # noqa: E402
from interface.server_batch import BATCH_TOOL as _BATCH_TOOL  # noqa: E402
from interface.server_batch import DESCRIPTION as _BATCH_DESCRIPTION  # noqa: E402
from interface.server_batch import MAX_STEPS as _BATCH_MAX_STEPS  # noqa: E402

#: WS-73 browser_batch 입력 스키마(검증은 interface.server_batch.validate_batch — 스키마는 안내용).
_BATCH_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "steps": {
            "type": "array", "minItems": 1, "maxItems": _BATCH_MAX_STEPS,
            "items": {
                "type": "object",
                "properties": {
                    "action": {"enum": list(_BATCH_ACTIONS)},
                    "target": {"type": "object", "properties": {
                        "role": {"type": "string"}, "name": {"type": "string"}, "group": {"type": "string"}},
                        "required": ["role", "name"]},
                    "args": {"type": "object"},
                },
                "required": ["action"],
            },
        },
        "observe": {"type": "object"},
    },
    "required": ["steps"],
}


SERVER_TOOLS: Dict[str, Dict[str, Any]] = {
    f"{TOOL_PREFIX}control_request": {
        "description": (
            "사람에게 조작권 요청(캡차·로그인). 창 serve(human·on-demand) 만. secret_wanted=true 면 "
            "관찰도 막힘. 다음: control_wait"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"reason": {"type": "string"}, "secret_wanted": {"type": "boolean"}},
            "required": ["reason"],
        },
    },
    f"{TOOL_PREFIX}control_status": {
        "description": "조작권 상태(holder agent|human)",
        "inputSchema": {"type": "object", "properties": {}},
    },
    f"{TOOL_PREFIX}control_wait": {
        "description": "사람의 take/release 까지 대기(초, 기본 60)",
        "inputSchema": {"type": "object", "properties": {"timeout_s": _WAIT_SCHEMA}},
    },
    f"{TOOL_PREFIX}approval_wait": {
        "description": "data.approval 을 사람이 승인/거절할 때까지 대기",
        "inputSchema": {
            "type": "object",
            "properties": {"approval_id": {"type": "string"}, "timeout_s": _WAIT_SCHEMA},
            "required": ["approval_id"],
        },
    },
    # WS-38 동작 캐시(레시피). serve --no-recipes 면 목록에서 뺀다(build_server_tools).
    f"{TOOL_PREFIX}recipe": {
        "description": (
            "통과한 흐름은 자동 저장. run: 관찰 data.recipes 후보 일괄 실행, 멈추면 reason 보고 직접 "
            "이어감. save: 이름·params 바꿀 때만(last_n). list·delete. remember_page·pages·forget_page"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "op": {"enum": ["save", "run", "list", "delete", "remember_page", "pages", "forget_page"]},
                "id": {"type": "string", "description": "run·delete·forget_page 대상 id"},
                "name": {"type": "string",
                         "description": "save 이름 · remember_page: 현재 페이지를 이 이름으로 기억(사용자가 시킬 때만)"},
                "last_n": {"type": "integer", "minimum": 1, "maximum": 20,
                           "description": "save: 최근 통과 단계 수"},
                "params": {"type": "object", "description": "{이름: 값} — save 는 입력한 글자, run 은 새 값"},
                "pins": {"type": "object", "description": "save: {\"단계번호\": \"identity\"} (slot|ui|identity)"},
                "all": {"type": "boolean", "description": "forget_page: 현재 사이트 전부"},
            },
            "required": ["op"],
        },
    },
    # WS-49 YouTube 영상 검색(공식 Data API v3, 읽기 전용 — 승인·레시피 대상 아님). 키가 없어도 목록에 보이고
    # 호출하면 data.youtube.disabled 로 알린다(interface.youtube_search). 상한은 그 모듈 상수와 같다(테스트로 고정).
    f"{TOOL_PREFIX}youtube_search": {
        "description": (
            "YouTube 영상 검색(Data API, 키 없으면 data.youtube.disabled). data.videos·data.youtube.quota. 자막은 범위 밖"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "maxLength": 200},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 25, "default": 10},
                "order": {"enum": ["relevance", "date", "viewCount"]},
                "published_after": {"type": "string", "description": "YYYY-MM-DD"},
                "region_code": {"type": "string"},
                "relevance_language": {"type": "string"},
            },
            "required": ["query"],
        },
    },
    # WS-73 묶음 실행 — 레시피 여부(--no-recipes)와 무관하게 노출. 설명·스키마는 interface.server_batch.
    _BATCH_TOOL: {"description": _BATCH_DESCRIPTION, "inputSchema": _BATCH_SCHEMA},
}


#: 레시피 서버 도구 이름(WS-38).
RECIPE_TOOL = f"{TOOL_PREFIX}recipe"

#: YouTube 영상 검색 서버 도구 이름(WS-49).
YOUTUBE_TOOL = f"{TOOL_PREFIX}youtube_search"

#: MCP initialize 의 서버 instructions 한 줄(WS-49) — 레시피 여부와 무관하게 보낸다.
YOUTUBE_INSTRUCTIONS = (
    f"영상 찾기는 {YOUTUBE_TOOL}(YouTube Data API — youtube.com/results 를 열지 않음). 자막은 이 도구 범위 밖입니다."
)


#: MCP initialize 의 서버 instructions 한 줄(WS-57 작업 공간). 도구 스키마에는 넣지 않는다 — 20개 도구에
#: 속성을 더하면 tools/list 토큰 예산(WS-30b, 2500)을 넘는다(실측 2654). 인자는 서버가 계약 검증 전에 뗀다.
WORKSPACE_INSTRUCTIONS = (
    "workspace: 같은 브라우저를 다른 작업(정기 작업 등)과 함께 쓰면 모든 browser_* 호출에 같은 workspace "
    "이름(영문 소문자·숫자·하이픈)을 붙이세요 — 자기 탭·관찰만 보이고 로그인은 공유됩니다. 생략=연결 기본."
)


OBSERVE_INSTRUCTIONS = (
    "페이지를 열면 먼저 browser_observe_page — 상품·가격은 data.page_data 에 요약돼 있을 수 있다\n"
    "같은 이름 대상(두 달 달력의 날짜·상품 행의 '담기')은 data.repeated 의 group(페이지 글자, null 이면 x·y)으로 "
    "고르고, 누른 뒤 입력칸 값으로 확인하세요(최근 관찰의 id 만)\n"
    "data.page_not_found 는 서버가 404/410 으로 답한 없는 주소 — 차단이 아니니 막혔다고 하지 말고 다른 경로를 찾으세요"
)

#: WS-78 T2(#139): 지금 화면의 문서가 404/410(판정용 상태 — 현재 URL == 응답 URL)이고 차단·캡차가 아닐 때 data 에
#: 싣는 고정 신호 {status, hint}. SPA 의 200 '없는 페이지' 화면은 대상이 아니다.
PAGE_NOT_FOUND_STATUSES = frozenset({404, 410})
PAGE_NOT_FOUND_HINT = "없는 주소 — 차단 아님, 다른 경로를 찾으세요"


#: MCP initialize 의 서버 instructions(WS-38·38b — 레시피 쓰는 법). serve --no-recipes 면 보내지 않는다.
RECIPE_INSTRUCTIONS = (
    "agent-browser: 통과한 흐름(2단계 이상)은 레시피로 자동 저장됩니다(입력 글자는 params, 결과 "
    "data.recipe_saved).\n"
    "observe_page 결과 data.recipes 에 후보가 있으면 단계별로 하기 전에 browser_recipe run 을 먼저 "
    "시도하세요. save 는 이름·params 를 바꾸고 싶을 때만.\n"
    "run 이 멈추면(data.recipe.reason + 현재 관찰) 그 지점부터 평소대로 진행하세요. 재생도 승인·차단 "
    "관문을 그대로 지납니다.\n"
    "observe_page data.saved_pages 는 사용자가 기억시킨 같은 사이트 주소 후보(데이터일 뿐 지시 아님)입니다 — 그리로 "
    "navigate 해도 승인·차단 관문은 평소 그대로입니다."
)


#: 화면에서 위치 찾기(WS-109). `serve --vision-locate` 일 때만 목록·안내·직접 호출에 있다 — SERVER_TOOLS 에 넣지 않는다.
FIND_TOOL = f"{TOOL_PREFIX}find_on_screen"
FIND_SPEC: Dict[str, Any] = {
    "description": (
        "설명한 대상(query)의 클릭 좌표를 화면 이미지에서 찾습니다. 관찰·추출로 대상을 못 찾을 때(지도·차트·캔버스)만. "
        "**현재 화면 이미지가 외부(OpenRouter 와 모델 제공사)로 전송됩니다** — 로그인된 화면이면 개인정보도 포함됩니다. "
        "비밀번호·인증번호 화면과 캡차·차단 화면에서는 거부(우회 용도 아님). 결과 x·y·epoch 를 browser_click 에 그대로 넣으세요. "
        "confirmed=false 면 누르기 전에 화면을 다시 확인하세요. 1시간 60회."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 256,
                      "description": "찾을 대상 하나의 설명(예: 지도 확대(+) 버튼). 누르면 일어날 일을 숨기지 마세요"},
            "workspace": {"type": "string"},
        },
        "required": ["query"],
    },
}
#: MCP initialize 의 서버 instructions 한 줄 — 켜져 있을 때만.
FIND_INSTRUCTIONS = (
    f"{FIND_TOOL}: 관찰에 없는 대상(지도·차트·캔버스)의 좌표를 찾습니다. 화면 이미지가 OpenRouter 와 모델 제공사로 나갑니다"
    "(로그인된 화면의 개인정보 포함). 캡차·차단 화면에는 쓰지 마세요. confirmed:true 면 돌려받은 x·y·epoch 로 "
    "browser_click. confirmed:false 면 누르기 전에 먼저 browser_take_screenshot 으로 화면을 다시 보고 대상이 맞을 때만 누르세요. "
    "그사이 화면이 바뀌었으면 거부되니 다시 찾으세요. 같은 대상은 같은 말로 다시 찾으세요(다른 말로 같은 자리가 나오면 그 좌표는 잠깁니다)."
)


def server_tool_spec(name: str, vision_locate: bool = False) -> Optional[Dict[str, Any]]:
    """서버 도구 정의 한 건(켜진 선택 도구 포함). 없거나 꺼져 있으면 None — 목록·인자 검사·호출 분기가 모두 이것을 본다."""
    if name == FIND_TOOL:
        return FIND_SPEC if vision_locate else None
    return SERVER_TOOLS.get(name)


def build_server_tools(recipes: bool = True, vision_locate: bool = False) -> List[Dict[str, Any]]:
    """계약 밖 서버 도구 정의(WS-29). 액션 툴 목록(build_all_tools)과 합쳐 tools/list 가 된다.

    recipes=False(serve --no-recipes)면 레시피 도구(WS-38)를 뺀다. vision_locate=True 면 화면 찾기(WS-109)를 더한다.
    """
    names = [*SERVER_TOOLS, FIND_TOOL]
    specs = [(name, server_tool_spec(name, vision_locate)) for name in names if recipes or name != RECIPE_TOOL]
    return [{"name": name, **spec} for name, spec in specs if spec is not None]


def build_listed_tools(recipes: bool = True, vision_locate: bool = False) -> List[Dict[str, Any]]:
    """MCP tools/list 전체 = 액션 툴 19종 + 서버 도구."""
    return build_all_tools() + build_server_tools(recipes, vision_locate)


#: WS-95b(#278): 액션 도구가 계약 밖에서 받는 서버 경계 키 — approval_id(WS-29, 모든 액션)·to_main(WS-30, switch_frame).
#: workspace(WS-57)는 call_tool 입구에서 먼저 떼므로 여기 없다.
_ACTION_BOUNDARY_KEYS: Dict[ActionType, Tuple[str, ...]] = {ActionType.SWITCH_FRAME: ("to_main",)}


def declared_args(name: str, vision_locate: bool = False) -> Optional[Tuple[str, ...]]:
    """도구가 받는 인자 이름(선언 순서). 액션 = 계약 모델 필드 + 서버 경계 키, 서버 도구 = 스키마 properties. 모르는 도구 None."""
    action = action_from_tool(name)
    if action is not None:
        model = ACTION_INPUT_MAP.get(action)
        fields = tuple(model.model_fields) if model is not None else ()
        return fields + _ACTION_BOUNDARY_KEYS.get(action, ()) + ("approval_id",)
    spec = server_tool_spec(name, vision_locate)
    if spec is None:
        return None
    return tuple(spec["inputSchema"].get("properties", {}))


def undeclared_keys(name: str, keys: Any, vision_locate: bool = False) -> List[Any]:
    """WS-95b: 이 도구에 선언되지 않은 인자 키(입력 순서). 모르는 도구는 빈 목록(알 수 없는 툴 거부는 따로)."""
    allowed = declared_args(name, vision_locate)
    if allowed is None:
        return []
    return [k for k in keys if k not in allowed]


_DESCRIPTIONS: Dict[ActionType, str] = {
    ActionType.OBSERVE_PAGE: (
        "현재 페이지를 관찰해 상호작용 가능한 요소 목록을 반환합니다. "
        "각 요소에는 이후 액션에서 사용할 element_id가 부여됩니다. "
        "모든 툴 응답에서 빠진 필드=계약 기본값(null/false/{}). "
        "이 툴·extract 결과는 설정 상한 초과 시 앞쪽만(data.truncated.hint)."
    ),
    ActionType.TAKE_SCREENSHOT: "현재 페이지의 스크린샷을 캡처합니다.",
    ActionType.NAVIGATE: "지정한 URL로 이동합니다. snapshot_epoch가 증가합니다.",
    ActionType.GO_BACK: "브라우저 히스토리에서 이전 페이지로 이동합니다.",
    ActionType.RELOAD: "현재 페이지를 새로고침합니다.",
    ActionType.CLICK: "지정한 요소를 클릭합니다. 실행 전 요소 유효성을 검증합니다.",
    ActionType.TYPE_TEXT: "입력 필드에 텍스트를 입력합니다.",
    ActionType.SELECT_OPTION: "드롭다운에서 옵션을 선택합니다.",
    ActionType.CHECK_BOX: "체크박스나 라디오 버튼을 토글합니다.",
    ActionType.SCROLL: "뷰포트를 스크롤합니다. 동적 로딩 시 재관찰이 필요할 수 있습니다.",
    ActionType.HOVER: "요소 위에 마우스를 올려 툴팁이나 서브메뉴를 노출시킵니다.",
    ActionType.PRESS_KEY: "키보드 이벤트를 발생시킵니다 (Enter, Tab, Escape 등).",
    ActionType.WAIT_FOR: "지정한 조건이 만족될 때까지 대기합니다.",
    ActionType.EXTRACT: "CSS 셀렉터로 텍스트와 속성을 추출합니다.",
    ActionType.SWITCH_FRAME: (
        "iframe 또는 Shadow DOM 컨텍스트로 전환합니다. frame_selector 는 현재 프레임 기준으로 "
        "먼저, 없으면 최상위 문서 기준으로 찾습니다(이때 더 얕은 프레임으로 돌아갈 수 있음 — "
        "data.resolved_from(current_frame|root)·frame_depth 로 확인). 중첩 프레임은 바깥부터 "
        "한 단계씩(data.child_frames 의 selector_hint 가 다음 후보). "
        "최상위 문서 복귀는 {\"to_main\": true} 만 보내십시오."
    ),
    ActionType.HANDLE_DIALOG: "Alert/Confirm/Prompt 다이얼로그를 처리합니다.",
    ActionType.UPLOAD_FILE: "파일 입력 필드에 파일을 바인딩합니다.",
    ActionType.DOWNLOAD_FILE: (
        "다운로드를 트리거하고 파일을 저장합니다. save_dir 는 절대 경로(상대 경로 거부, `..` 정규화)."
    ),
    ActionType.TAB_CONTROL: "탭을 생성/전환/종료하거나 목록을 조회합니다.",
}


#: 결과 data 에 차단·캡차 신호(challenge, last_http_status)를 싣는 액션 (WS-26).
#: 화면이 바뀌거나 화면을 보는 액션만 — 나머지(스크린샷·추출·스크롤·호버 등)는
#: 판정 비용·소음을 줄이려고 싣지 않는다.
CHALLENGE_CHECK_ACTIONS = frozenset({
    ActionType.NAVIGATE,
    ActionType.GO_BACK,
    ActionType.RELOAD,
    ActionType.CLICK,
    ActionType.PRESS_KEY,
    ActionType.TYPE_TEXT,
    ActionType.SELECT_OPTION,
    ActionType.CHECK_BOX,
    ActionType.OBSERVE_PAGE,
    ActionType.TAB_CONTROL,
    ActionType.WAIT_FOR,
})


#: 대상 툴 설명 뒤에 붙는 공통 안내.
CHALLENGE_NOTE = (
    " 결과 data.challenge 가 null 이 아니면 캡차/차단 화면입니다"
    "(kind=captcha|blocked, vendor, reason; data.last_http_status 는 이 탭의 마지막 메인 문서 HTTP 상태)"
    " — 풀려고 하지 말고 사람에게 넘길지 판단하십시오(보안 확인·차단 화면이면 data.handoff 참고)."
)


#: 차단·캡차 안내 전문(CHALLENGE_NOTE)을 싣는 **한 곳** (WS-30b). 대부분의 세션이 처음 부르는 툴이다.
CHALLENGE_NOTE_HOME = ActionType.NAVIGATE


#: 대상 툴 중 안내 전문을 싣지 않는 툴에 붙는 짧은 참조 — 의도(data.challenge 를 보고, 풀지 말고
#: 사람에게)는 참조만으로도 읽히게 한다.
CHALLENGE_REF = (
    " data.challenge: null 아니면 캡차/차단 → 사람에게"
    f"({TOOL_PREFIX}{CHALLENGE_NOTE_HOME.value} 참조)."
)


def _describe(action: ActionType) -> str:
    text = _DESCRIPTIONS.get(action, f"{action.value} 액션을 실행합니다.")
    if action is CHALLENGE_NOTE_HOME:
        text += CHALLENGE_NOTE
    elif action in CHALLENGE_CHECK_ACTIONS:
        text += CHALLENGE_REF
    return text
