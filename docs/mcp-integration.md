# MCP 클라이언트 연동 — 상세

[← 문서 목차](README.md)

기본 설정(Claude Desktop 예시·설정 파일 위치)은 [README의 MCP 클라이언트 연동](../README.md#mcp-클라이언트-연동)을 보십시오. 차단·주입·robots 신호는 [signals.md](signals.md), 사람 인계·로그인 유지·필요할 때만 창은 [human-handoff.md](human-handoff.md)에 있습니다. 대화와 정기 작업이 한 브라우저를 나눠 쓰는 작업 공간·`serve --attach` 는 [human-handoff.md의 함께 쓰기 절](human-handoff.md#대화와-정기-작업이-같은-프로필을-함께-쓰기-serve---attach-작업-공간)에 있습니다.

## 브라우저 방식 (`serve --browser`)

MCP 서버가 여는 브라우저를 시작 옵션으로 고릅니다. Egress 가드·HITL·차단 신호(`data.challenge`)는 네 방식 모두 같습니다.

| 방식 | 무엇 | 언제 |
| :--- | :--- | :--- |
| `headless` (기본) | 화면 없는 Playwright Chromium, 고정 뷰포트 1280×720 | 일반 사이트, CI, 가장 가볍고 빠름 |
| `on-demand` | 평소 headless, **사람 인계·승인 코드 때만 창**(아래 '필요할 때만 창' 절) | 에이전트가 혼자 돌다가 캡차·로그인·고위험 승인 때만 사람을 부를 때 |
| `human` | 창이 보이는 Chromium, 창 크기 그대로(`no_viewport`), `--locale` 값(기본 ko-KR) — 서버 수명 내내 창(디버그용 상시 창) | 사람이 계속 지켜보거나 디버그할 때 |
| `user-chrome` | 설치된 Google Chrome 을 자동화 플래그 없이 **전용 프로필**로 띄워 CDP(127.0.0.1)로 붙음 | headless·human 이 막히는 사이트(실측: G마켓은 이 방식만 검색까지 통과) |

```bash
agent-browser serve --browser human
agent-browser serve --browser user-chrome                        # 전용 프로필 ~/.agent-browser/chrome-profile
agent-browser serve --browser user-chrome --chrome-profile ~/ab-shop --keep-open
```

- **위장이 아닙니다.** UA 변경·`navigator.webdriver` 숨기기·stealth 스크립트·캡차 풀기는 하지 않습니다. `user-chrome` 에서 `navigator.webdriver` 가 `false` 인 것은 `--enable-automation` 없이 띄운 평범한 Chrome 이기 때문입니다.
- **전용 프로필만 씁니다.** 평소 Chrome 프로필(`~/Library/Application Support/Google/Chrome` 등)을 `--chrome-profile` 로 주면 서버가 시작을 거부합니다(쿠키·비밀번호 보호, Chrome 136+ 원격 디버깅 제약). 전용 폴더는 권한 700 으로 만듭니다. 그 창에서 한 번 로그인하면 전용 프로필에 남아 다음 실행에도 유지됩니다 — 그래서 `user-chrome` 은 저장 세션 주입(`session login` 세션)을 쓰지 않습니다.
- `user-chrome` 은 새 시크릿 창을 만들지 않고 Chrome 의 기본 창(프로필)을 그대로 씁니다. 처음 열린 빈 탭이 첫 탭이 됩니다. 컨텍스트는 하나만 씁니다.
- 서버가 끝나면 띄운 Chrome 도 닫습니다. `--keep-open` 이면 남겨 둡니다(시작 실패 때는 옵션과 무관하게 닫습니다). `--chrome-profile`·`--keep-open` 은 `--browser user-chrome` 과만 함께 쓸 수 있습니다.
- 서버를 신호로 끝내도(`SIGTERM`·`SIGHUP`·Ctrl+C) 같은 정리를 거쳐 닫고 종료 코드 128+신호 번호로 끝납니다. 정리는 최대 10초이고, 신호를 한 번 더 보내면 기다리지 않고 바로 끝납니다. 강제 종료(`kill -9`)하면 Chrome 창이 남을 수 있음, 그때는 창을 직접 닫으세요.
- 브라우저는 첫 툴 호출 때 뜹니다. 시작 로그는 stderr 한 줄이고 stdout 은 MCP 프로토콜 전용입니다.

Claude Desktop 설정에서 방식을 고르려면 `args` 에 붙입니다(Claude Code 는 `claude mcp add agent-browser -- uv run --directory /절대/경로/agent-browser agent-browser serve --browser user-chrome`).

```json
{
  "mcpServers": {
    "agent-browser": {
      "command": "uv",
      "args": ["run", "--directory", "/절대/경로/agent-browser",
               "agent-browser", "serve", "--browser", "user-chrome"]
    }
  }
}
```

`user-chrome` 은 Google Chrome 이 설치돼 있어야 하고 창이 뜹니다(화면 없는 서버에서는 `headless` 를 쓰십시오).

## Egress 허용 목록과 자격증명 출처 (`--allow-domain`, `--secrets`, `--secrets-any-origin`, WS-103)

| 옵션 | 기본값 | 의미 |
| :--- | :--- | :--- |
| `--allow-domain D`(반복) | 미지정 = open_sandbox | 지정하면 strict(그 도메인·하위 도메인만). 빈 값 `--allow-domain ""`·공백·쉼표뿐인 값은 허용 0개 = 전부 차단(루프백 포함) |
| `--secrets PATH` | 없음 | dotenv 키 치환. 파일의 소문자 메타행 `origins=https://a.example,https://b.example:8443` 이 **필수** — 실제 입력 칸이 속한 문서의 출처가 목록에 정확히 있을 때만 입력 |
| `--secrets-any-origin` | 끔 | 예전 동작(출처 제한 없음)을 명시적으로 켬. `origins=` 행과 동시에 쓰면 시작 오류 |

- 서버 API(`create_server`·`BrowserMCPServer`·`EgressRuntime`)는 `allowed_domains` 생략·`None` 만 open_sandbox 이고, `[]`·`()`·`""` 는 전부 차단, 문자열 하나는 항목 하나입니다. 서버를 만들 때 불변 사본으로 보관하며, 브라우저 없는 경로(YouTube 검색의 호출 단위 프록시)도 같은 의미를 씁니다.
- 출처 미지정·충돌·형식 오류는 서버가 열리기 전에 stderr 에 원문 없는 수정 안내를 쓰고 종료 코드 2 입니다. 거부된 입력은 `E_ELEMENT_NOT_INTERACTABLE`·`retry_safe: false`·`data.secret_resolved: false`·고정 문구입니다(자세한 판정 — iframe·`srcdoc`·리다이렉트·새 탭·문서 교체 — 은 [security.md](security.md#자격증명-다루기)).
- **이전 방법**: 기존 MCP 설정의 `--secrets ./secrets.env` 는 파일 맨 위에 `origins=<로그인할 사이트 출처>` 한 행을 넣으면 그대로 씁니다. 당장 예전 동작이 필요하면 `args` 에 `"--secrets-any-origin"` 을 더합니다. `--allow-domain ""` 로 "전부 허용"을 기대하던 설정은 옵션을 빼십시오(이제 전부 차단).
- **반영 시점**: 두 설정 모두 주 서버(`serve`)가 시작할 때 읽습니다 — 바꾸면 MCP 클라이언트에서 서버를 다시 시작하십시오. `serve --attach` 로 붙는 쪽은 먼저 뜬 주 서버의 허용 목록·저장소를 씁니다(붙는 쪽 값은 쓰이지 않음).

## 브라우저 언어 (`serve --locale <BCP47|none>`, WS-97 #293)

기본 `ko-KR` — headless·영속 프로필(`--profile`)·on-demand(창 전환 뒤 다시 열기 포함)·human 모두 같은 값을 Playwright 컨텍스트 `locale` 로 줍니다(`navigator.language`·`Intl`·`Accept-Language: ko-KR`). 사용자의 실제 언어를 주는 것이라 위장이 아닙니다(UA·`navigator.webdriver` 불변). `--locale en-US` 처럼 BCP 47 꼴만 받고(형식이 틀리면 serve 가 시작을 거부), `--locale none` 이면 덮어쓰지 않습니다(Chromium 기본 `en-US`, `Accept-Language` 머리 없음 — 이전 headless 동작). `run` 명령도 같은 `--locale`(기본 ko-KR)이고, `login` 은 기본 ko-KR 입니다. `--browser user-chrome` 에는 쓰지 않습니다(사용자 Chrome 설정 그대로). 환경변수는 없습니다. 한계: [limitations.md](limitations.md).

## 이동 대기 (`serve --nav-settle {on,off}`)

기본 `on` — `click`·`press_key` 등 페이지를 옮길 수 있는 액션 뒤 새 문서가 뜰 때까지 기다립니다(아래 "관찰 → 액션 흐름" 절의 이동 대기 설명). 대가로 이동이 없는 `click`/`press_key` 도 감지 창만큼(약 0.2초) 느려집니다.
`off` 는 이 대기를 끕니다. 액션을 많이 보내고 이동 여부를 스스로 판단하는 에이전트가 속도를 원할 때 씁니다(로컬 실측: 이동 없는 click p50 약 219ms → 26ms).
`off` 면 결과가 떠나는 중인 옛 문서 기준일 수 있고 `data` 에 `nav_wait_ms` 등 대기 키가 붙지 않습니다 — 이동 뒤 `wait_for`(`selector`·`network_idle`·`spa_route`)나 `observe_page` 로 새 문서를 확인할 책임이 호출자에게 있습니다(`stabilize` 는 옛 문서에서 곧바로 만족되므로 이 용도에 맞지 않습니다). 이동이 실제로 성공해도 그 액션 결과가 `E_TIMEOUT`·`E_PAGE_CRASHED` 로 올 수 있고, 그 결과의 `data.challenge`·`last_http_status` 도 옛 문서 기준입니다 — `reobserve_required` 면 다시 관찰해 판단하십시오. `run` 명령은 항상 `on` 입니다.

## 고위험 액션 허용 (`serve --pre-approve`, `--mode`)

무인 모드(기본)에서는 결제·주문·삭제·동의 같은 이름의 클릭, 폼 제출(`type_text(press_enter)`·폼 안 입력칸에서 `press_key("Enter")`·한 줄 입력칸에 줄바꿈 입력 — 아래 **입력칸의 Enter** 판정), 업로드·다운로드를 `E_HITL_UNATTENDED_BLOCKED`로 막습니다. 운영자가 서버를 띄울 때 `--pre-approve <액션>:<요소 이름>`(반복 가능, 예: `--pre-approve "click:결제 진행"`) 또는 `<액션>:*`로 미리 허용합니다. 차단 결과의 `data.pre_approve_hint`는 그 액션을 여는 값이고, 메시지 끝에 운영자용 안내가 붙습니다. `--mode interactive`는 차단 대신 승인 요청(`data.dialog`)을 돌려줍니다.
되돌리기 어려운 메일·계정 조작도 고위험입니다(WS-76): 휴지통 이동·비우기(`휴지통으로 이동`·`휴지통 비우기`·`장바구니 비우기`·`Move to trash`·`Empty trash`), 스팸 신고·표시(`스팸신고`·`Report spam`·`Mark as spam`), 사용자·번호 차단(`사용자 차단`·`차단하기`·`Block user`) — 동사+대상 구로만 맞추므로 폴더 열기(`휴지통`·`Trash`·`Spam`)·안내(`비우기 안내`)·복원(`스팸 아님`·`Not spam`·`차단 해제`·`Unblock`·`Restore`)은 그대로입니다. 활용형(`스팸으로 보내기`·`휴지통으로 옮겨`)·대상 지목(`Block "Alice"`)·동작 버튼 `Trash`(링크·탭의 `Trash` 는 폴더)·항목 조작 목적지(`/messages/42/trash`·`?action=spam`; `/mail/trash`·`?folder=trash` 는 폴더)도 고위험입니다. `… 취소`·`… 안내`·`How to …` 는 그 구와 **바로 붙어 있을 때만** 안내·취소로 봅니다(WS-85 #211 — 꼬리는 구 바로 뒤, 한국어는 `하기`·`기`·`을/를` 같은 어미·조사만 사이에, 머리는 구 바로 앞이면서 뒤에 다른 낱말이 없을 때): `휴지통 비우기 취소`·`스팸 신고하기 안내`·`How to report spam`·`Report spam help center` 는 그대로, `안내 확인 후 휴지통 비우기`·`How to report spam now`·`Report spam and cancel subscription` 은 고위험입니다. 도움말·안내 목적지(`/help/…`)로 가는 링크는 예전처럼 앞뒤 어디든 안내로 봅니다(추가 완화 사유). 단독 `차단`·`비우기` 는 고위험이되 실제 탭 목록의 `차단`·입력칸 옆 `비우기`(검색어 지우기)는 그대로입니다(WS-76 R1). 이 예외는 **격리 world 에서 읽은 보이는 배치**가 확인할 때만 줍니다(WS-85 #211, 6경로 모두 — 페이지 스크립트가 `hasAttribute`·`closest` 를 바꿔도 속지 않음): 탭은 대상(또는 가장 가까운 `role=tab`)이 실제 `role=tablist` 안이고 그 목록에 보이는 탭이 **2개 이상**이며 탭이 목록 상자 안에 한 줄(가로·세로)로 놓일 때, 입력칸은 같은 label·이웃 형제 2칸·`aria-controls` 의 텍스트 칸이 보이고(`checkVisibility`·투명도 0·문서 밖 아님) 비활성이 아니며 화면 안이면 가운데 hit-test 가 그 칸일 때입니다. 그래서 `role=tablist` 없는 `role=tab`·`aria-selected`/`aria-controls` 만 단 버튼·탭 1개 목록·숨긴/화면 밖/투명/덮인 입력칸 옆 단독 라벨은 승인입니다. 한계: 보이는 장식용 입력칸 바로 옆 `비우기` 는 진짜 검색어 지우기와 DOM·배치가 같아 구분하지 못합니다(라벨을 거짓으로 다는 것과 같은 한계).
`click(selector=…)`은 selector 문자열이 아니라 페이지에서 읽은 대상 이름으로 판정합니다. selector가 확실히 요소 0개에 맞거나(`data.match_count: 0`) 문법이 틀리면 사람 승인을 요청하지 않고 누르지 않은 채 `E_ELEMENT_NOT_FOUND`(`reobserve_required: true`, `retry_safe: true`)로 끝냅니다(WS-111, #338 — 허용 목록·승인 증표보다 먼저이고, 그 호출에서는 다시 찾지 않습니다). 그 밖의 이유로 읽을 수 없으면(문서가 바뀌는 중 포함) 판정할 수 없으므로 막습니다. 여러 개(2~50개)에 맞으면 누르지 않고, 후보를 하나씩 같은 규칙으로 판정해 모두 저위험이면 사람 승인 대신 `E_ELEMENT_NOT_FOUND`("selector 가 N개 요소에 맞습니다 — browser_observe_page 로 관찰한 뒤 element_id 로 다시 고르세요", `data.ambiguous_target={count, candidates:[{role, name, visible}] 최대 5개}`, `reobserve_required: true`)로 돌려줍니다 — 에이전트가 관찰 후 `element_id`로 다시 고르면 됩니다. 후보 중 하나라도 고위험(결제·제출·삭제 등 이름·selector·문맥 신호)이거나 50개를 넘으면 지금처럼 판정 불가로 막습니다(승인 경로). 이 이름은 `observe_page`와 같은 규칙(aria-label > aria-labelledby > label > 버튼형 input 의 value > 텍스트 > placeholder > title > alt …)으로 읽어, 같은 요소를 `element_id`·`selector`·포커스 후 `press_key("Enter"/"Space")`로 눌러도 판정이 같습니다.

**가운데가 덮인 대상 (WS-79, #205)** — `click`·`hover`·`check_box`·다운로드 클릭은 누르기 전에 대상 중앙이 대상 자신인지 읽기만 해서 봅니다. 중앙이 고정 띠 등에 덮였고 대상의 다른 자리가 비어 있으면 그 자리를 실제 마우스 입력으로 누르고 `data.click_point`(요소 기준 위치)를 붙입니다(덮지 않은 클릭은 응답 그대로). 비어 있는 자리가 없거나 열린 모달·배경막 밖의 대상이면 예전처럼 기다린 뒤(5초) 덮개를 누르지 않고 `E_ELEMENT_NOT_INTERACTABLE`(`retry_safe: true`) + `data.covered_by={tag, role, layer, modal, transparent, points_checked, points_covered, name}` 로 실패합니다 — 덮은 요소(배너 닫기 등)를 먼저 처리하거나 스크롤한 뒤 다시 시도하세요. 스크립트 클릭으로 대신하지 않습니다. 실패 문구에는 브라우저 엔진의 원문 호출 기록·덮개 HTML 을 싣지 않습니다.

**열린 모달 밖 대상 (WS-87, #222)** — `click`·`hover`·`check_box`·`select_option` 은 입력 직전 관찰 문서의 격리 world 에서(WS-82 와 같은 감지, 판정 노드 = 실행 노드의 경로) 열린 모달 — 보이는 `dialog:modal`(`top_layer`)·보이는 `aria-modal="true"`(`aria_modal`) — 이 있는지, 대상이 그 밖인지 봅니다. 밖이면 **누르기는 그대로** 하고 결과에 `data.outside_modal = {"kinds": [...]}` 와 고정 `data.hint`(이미 다른 hint 가 있으면 그것을 둠)를 붙입니다 — 모달을 먼저 처리해야 하는지 확인하고 다시 관찰하세요. 거부가 아니라 신호라서, 모달처럼 표시만 된 쿠키 띠·화면 밖 서랍·모달이 body 로 띄운 목록·1px 가짜 `aria-modal` 에서도 입력은 막히지 않습니다(신호만 붙을 수 있음). 모달이 없거나 대상이 모달 안이면 키가 없고(응답 그대로), 판독을 못 하면(격리 world 없음·0.25초 초과) 신호를 생략합니다. 배경막·showModal(inert)로 실제로 가려진 대상은 예전처럼 `covered_by` 로 실패하고(입력을 보내지 않았으니 `outside_modal` 없음), 좌표 클릭(대상 노드 없음)·shadow 안 대상(경로 없음)·shadow 안 모달·`switch_frame` 중의 최상위 문서 모달은 보지 않습니다.

**오류 문구 (WS-79·WS-87, #222)** — 요소 액션·대기·좌표 클릭·탭 제어·`navigate` 실패의 `error_message` 는 브라우저 엔진 예외의 **첫 줄만** 싣습니다(호출 기록 `Call log:` 의 요소 HTML·이동 대상 중복 줄 제외, 예: `탭 제어 실패: Page.goto: net::ERR_UNSAFE_PORT at …`). 이동 실패 종류(`data.nav_failure`)는 원문으로 판정해 예전과 같습니다. SoM 캡처 실패는 첫 줄도 페이지가 던진 문구일 수 있어 스크린샷 실패처럼 예외 종류 이름만(`SoM 캡처 실패: Error`) 싣습니다. `extract` 등에서 페이지 스크립트가 던진 문구가 첫 줄에 오는 경우는 남아 있습니다(#241, 주입 신호는 그대로 켜짐).

**select 선택지와 라벨로 고르기 (WS-80, #206)** — 관찰에 네이티브 `<select>`(combobox)가 있으면 `data.select_options` 에 요소 순서대로 선택지를 싣습니다: `[{element_id, total, options:[{index, label, selected?, disabled?, group?}], more, multiple?, hint?}]`. select 당 앞 10개 + 선택된 것(원래 `index` 유지, `multiple` 이면 선택된 것 전부), 라벨·optgroup 표제(`group`) 40자, select 12개, 블록 3,000자가 상한이고 넘친 select 수는 `data.select_options_omitted` 입니다. value(코드)는 싣지 않습니다. select 가 없으면 두 키 모두 없습니다(응답 그대로). 라벨은 페이지 글자라 `elements[].name` 과 같은 가림 규칙(도구가 아는 비밀만)·주입 신호 검사를 받고, 크기 상한에서는 요소보다 먼저 줄며 잘린 요소를 가리키는 항목은 지웁니다. `browser_batch` 응답의 현재 관찰에도 같은 두 키가 실립니다.
`select_option(value=…)` 은 ① option value 가 정확히 같은 것(여럿이면 첫 번째), ② 없으면 보이는 라벨(앞뒤 공백·연속 공백·NFKC 정규화 뒤 정확 일치)이 **하나뿐**인 것을 고릅니다 — 값과 라벨이 엇갈리면(`value=A`의 라벨이 `B`) value 가 이깁니다. 맞는 것이 없거나, 같은 라벨이 여럿이거나, 고를 선택지가 비활성(비활성 optgroup 포함)이면 기다리지 않고 `E_OPTION_NOT_FOUND`(`retry_safe: true`) + `data.select_candidates={reason: no_match|ambiguous|disabled, indices}` 로 실패합니다(라벨 글자는 싣지 않음 — 관찰 블록의 `index` 로 다시 고르세요). `index=` 는 예전 그대로이되 범위 밖이면 바로 `reason: out_of_range, total`. 고른 뒤 그 option 이 해석한 option 인지 다시 확인해, 그 사이 선택지가 바뀌었으면 `E_TOCTOU_MISMATCH`(`reobserve_required: true`)입니다. 이미 골라져 있는 값을 다시 고르면(페이지 변화가 없어도) 성공입니다 — `index` 로 골라도 같습니다(WS-111, #283: 처음에 이미 선택·활성이던 그 순번이 조작 뒤에도 그 선택지일 때. 그사이 다른 선택지로 바뀌었으면 다시 보내지 않고 `E_TOCTOU_MISMATCH`). `multiple` select 는 고른 하나만 남깁니다. 해석·확인·표시는 격리 world 에서 읽어(최상위 문서·iframe·shadow 모두 — iframe 은 그 프레임의 격리 world) 페이지가 `options`·내장 객체를 위조해도 속지 않습니다. 격리 world 를 얻지 못하거나 대상 노드를 하나로 정할 수 없으면 페이지 world 로 내려가지 않고 라벨 해석·사후 확인·그 프레임의 `data.select_options` 를 생략합니다(이때 `value` 는 브라우저 엔진의 기본 고르기 그대로). 사람 승인 판정은 대상 select 기준 그대로입니다.
select2·choices.js 같은 **대리 위젯**(보이는 combobox 가 실제 `<select>` 가 아님)에 `select_option` 을 보내면 숨긴 select 에 값을 넣지 않고 `E_ELEMENT_NOT_INTERACTABLE` + 고정 안내(`data.hint`)로 실패합니다 — `browser_click` 으로 위젯을 열고 `browser_observe_page` 로 다시 관찰한 뒤 나타난 항목(`option`)을 `browser_click` 하세요.

**대리 위젯의 선택지 표시 (WS-84, #224)** — 대리 위젯과 숨긴 `<select>` 사이에는 브라우저 접근성 연결이 없으므로, 짝은 **구조 규칙**으로만 증명합니다. select2 는 위젯의 `aria-labelledby`/`aria-controls` 가 `select2-<id>-container` 하나만 가리키고 그 표시 칸이 위젯 안에 있으며, `select#<id>.select2-hidden-accessible` 와 표시 칸 id 가 문서에 하나뿐이고, 그 select 바로 다음 형제가 위젯의 `.select2-container`(안에 combobox 는 위젯 하나·select 없음)이며 다른 요소가 표시 칸 id 를 주장하지 않을 때입니다. choices 류는 위젯 안에 select 가 정확히 하나이고 위젯 안·위 조상에 다른 combobox 가 없을 때입니다. 공통으로 숨긴 select 는 single·보이지 않음이어야 하고, 위젯이 가리키는(`aria-owns`/`aria-controls`) id 는 문서에 하나 이하, 연결된 listbox(가리킨 것 + 위젯 안)는 하나 이하여야 하며, listbox 가 있으면 그 id 가 하나뿐이고 다른 요소가 소유를 주장하지 않으며 **listbox 항목 라벨 집합이 숨긴 select 라벨 집합과 같아야** 합니다(잘못 연결된 목록·미끼 listbox·두 위젯이 한 목록·나중에 끼워 넣은 항목은 거부). 판정은 모두 격리 world 에서 합니다. 증명되면 `data.select_options` 에 그 **위젯의 `element_id`** 로 숨긴 select 의 선택지를 같은 모양으로 싣고 `proxy: true` 와 필드 라벨 `field`(숨긴 select 의 보이는 label 이 정확히 하나일 때, 40자)를 답니다 — 표시 전용입니다(값을 넣거나 위젯을 열지 않습니다). 고르기는 위 안내대로 위젯을 `browser_click` → 다시 관찰 → 블록에 실린 그 선택지 이름의 항목을 `browser_click` 입니다(`select_option` 은 계속 고정 안내로 실패). 하나라도 어긋나면 그 위젯 항목은 없습니다(예전 그대로). 선택지·필드 라벨은 페이지 글자라 네이티브 항목과 같은 가림·주입 신호·크기 상한 배선을 받습니다. AJAX·태그형·`multiple` select2 와 실제 choices.js(숨긴 select 에 고른 값만 남김)는 라벨 집합이 맞지 않아 표시되지 않습니다(과잉 거부 — 고정 안내로 진행). 짝 규칙은 실제 라이브러리가 아니라 흉내 fixture 로만 확인했습니다. 사람 승인: 짝이 증명된 위젯의 `click`·`select_option` 판정에는 위젯 이름(현재 값, 예: '카드')에 더해 숨긴 select 의 필드 라벨(예: '결제수단')을, `select_option` 이면 고르려는 값도 함께 넣습니다(강화만 — 증명되지 않은 위젯은 예전 그대로 이름만).

**숨긴 체크박스·라디오 (WS-81, #207)** — 메일 목록·커스텀 폼처럼 실제 `<input type=checkbox|radio>` 를 화면에서 숨기고(opacity 0·1px clip·`display:none`·`visibility:hidden`) 보이는 `<label>` 로 조작하는 페이지에서, 관찰은 `data.hidden_controls` 에 `[{element_id, kind: checkbox|radio, checked, operable, row_element_id?, group?, added?}]` 를 싣습니다(`element_id` 는 라벨, WS-85 #226: 숨긴 input 자신의 `aria-label`·`title` 이 위험 의미이고 보이는 라벨은 아니면 `name_risk: "high"` — 고정 어휘 하나, 글자는 싣지 않음). 짝은 브라우저의 label↔control 연결로만 짓고 하나로 정해질 때만 싣습니다 — 그 문서에서 같은 id 가 둘 이상이거나 보이는 라벨이 정확히 하나가 아니면 싣지 않습니다. 짝·상태는 격리 world 에서 읽어 페이지가 `checked`·`control`·`querySelectorAll` 등을 위조해도 속지 않습니다. 짝 라벨이 점수 상위에서 빠졌으면 그 라벨을 관찰 엔진이 매기는 그대로의 role(보통 `generic`)·이름·위치로 `elements` 끝에 덧붙이고 항목에 `added: true` 를 답니다(새 `element_id`, `score` 0, `axtree_summary` 에도 같은 형식). `row_element_id` 는 이름이 빈(아이콘만 있는) 라벨일 때만, 라벨에서 위로 올라가 처음 만나는 관찰된 링크가 정확히 하나이고 그 조상이 다른 checkbox/radio 를 품지 않으면 그 링크의 id 입니다(행 글자는 싣지 않습니다). `group` 은 같은 폼·같은 name 라디오 묶음 번호입니다. 상한은 30항목·2,000자이고 넘친 수는 `data.hidden_controls_omitted` 입니다. 응답 크기 상한에서는 이 블록과 덧붙인 라벨이 원래 요소보다 먼저 빠지고, 잘린 요소를 가리키는 항목·행 참조는 지웁니다. 숨긴 control 이 없으면 두 키도 덧붙인 요소도 없습니다(응답 그대로). `browser_batch` 응답의 현재 관찰에도 같은 두 키가 실립니다. 보이는 네이티브 checkbox 와 `role=checkbox`·`role=switch` 요소의 체크 상태는 이 블록에 없습니다(v1 범위 밖 — 상태가 실리는 것은 숨긴 control 뿐입니다). shadow DOM 안의 숨긴 control 은 블록이 없고, iframe 은 `switch_frame` 뒤 그 프레임의 격리 world 에서 읽습니다.
`operable: false` 는 라벨 자체에 명시 role(none·presentation 외)이 있거나, 라벨 안에 그 control 말고 링크·버튼·다른 입력·`onclick`·`tabindex≥0` 후손이 있거나, input 이 비활성일 때입니다 — 상태만 알리고 `check_box` 는 누르지 않고 `E_ELEMENT_NOT_INTERACTABLE`(고정 안내 `data.hint`, `retry_safe: true`)로 실패합니다. 짝이 하나로 정해지지 않는 라벨(같은 id 중복·라벨 여러 개)의 `check_box` 도 같은 방식으로 누르지 않습니다. 한계: role 없는 행 전체 라벨(라벨 자신의 클릭 핸들러로 행을 여는 경우)은 리스너를 탐지하지 않으므로 `operable: true` 로 남습니다 — 이때 페이지 효과는 이전과 같습니다.
`check_box(element_id=라벨)` 은 이전과 같은 입력 경로(실제 마우스 입력, 가운데 덮임 판정 포함)로 누르고, 끝난 뒤 격리 world 에서 숨긴 input 의 상태를 다시 읽어 기대값이면 성공합니다(이미 그 상태면 입력 없이 성공). 다르면 다시 누르지 않고 `E_TIMEOUT`(`reobserve_required: true`). `click(element_id=라벨)` 은 토글 그대로이며 상태가 바뀌었으면 성공 + `data.hidden_control={checked_before, checked_after}` 입니다(두 번 누르면 되돌아갑니다). 관찰은 노출한 라벨·input 노드 자체를 격리 world 에 고정해 두고(페이지가 닿거나 위조할 수 없음), 실행 직전과 사후에 지금 그 자리의 노드가 같은 노드인지 대조합니다 — 관찰 뒤 행이 빠져 같은 자리가 다른 행의 라벨을 가리키면(input id 가 없거나 같은 id 를 다시 써도) 또는 대조할 수 없으면 `check_box`·`click` 모두 누르지 않고 `E_TOCTOU_MISMATCH`(`reobserve_required: true`), 짝 라벨은 자가 치유하지 않습니다. 확인된 `check_box` 성공에는 기존 신호 `checked_applied: <값>` 이 붙어 레시피에 기록됩니다. 짝 라벨의 `click`(토글)은 레시피에 `check_box{checked: checked_after}` 단계로 기록되어, 재생 때 이미 그 상태면 풀지 않습니다(WS-84, #227). 격리 world 를 얻지 못하면 페이지 world 로 내려가지 않고 이전 동작 그대로입니다(블록·사후 확인 생략). 사람 승인 판정은 이전과 같이 라벨 이름 기준입니다(숨긴 input 의 aria-label·title 은 게이트에 넣지 않습니다 — '주문 내역 표시' 같은 평범한 표시 설정을 막지 않게. 둘이 어긋나면 위의 `name_risk` 신호만 붙습니다 — 누르기 전에 화면을 확인하십시오). 행 글자도 보지 않으므로 메일 제목의 '주문 확인' 이 선택을 막지 않습니다.
`press_key`의 Enter·Space는 키가 실제로 가는 요소(최상위 문서부터 포커스를 따라 iframe·shadow 안까지)로 판정합니다. Chromium 실측으로 Enter가 폼을 제출하는 포커스 대상 — 폼 안 한 줄 입력칸(text·search·email·number·password·tel·url·date·time·datetime-local·month·week), checkbox·radio·range, `<select>`, 제출 버튼(`<button>`·`input[type=submit|image]`, Space 포함) — 은 모두 폼 제출로 막습니다. 다른 출처 iframe 안 포커스는 포커스를 가진 프레임 사슬이 하나로 확정될 때 그 프레임 안에서 읽고, 포커스를 읽을 수 없거나 사슬을 확정할 수 없거나 폼 안의 알 수 없는 요소(사용자 정의 요소)면 판정 불가로 막습니다.

**입력칸의 Enter (WS-88, #248)** — `type_text(press_enter=true)`·`type_text` 의 줄바꿈·입력칸 포커스 뒤 `press_key("Enter")` 는 **한 판정 함수**로 그 칸에서 Enter 가 무엇을 하는지 봅니다(예전에는 `press_enter` 가 대상과 무관하게 언제나 폼 제출이었습니다). 같은 칸을 페이지 world 와 격리 world 에서 읽어 각각 판정하고 높은 쪽을 쓰며, 낮추는 판정은 격리 world 판독이 있을 때만 줍니다 — `type_text(press_enter)` 는 격리 판독을 못 하면 예전처럼 폼 제출(고위험)입니다. 규칙: ① **민감 칸**은 언제나 고위험 — `type=password`, `autocomplete` 가 `cc-*`·`one-time-code`·`current-password`·`new-password`, 칸 이름·aria·title·id·name 에 `카드번호`·`인증번호`·`비밀번호`·`패스워드`·`로그인`·`아이디`·`보안코드`·`계좌번호`·`password`·`otp`·`cvc`·`login`·`card number` 같은 낱말(이 경로만의 표 — 다른 판정의 키워드 표는 그대로), 입력값이 실제로 풀리는 SecretStore 키(그 값을 친 칸은 격리 world 에 표시해 뒤의 `press_key("Enter")` 도 같은 결론 — 격리 판독이 실패하면 `press_key` 는 페이지 world 판정, #240 사용자 결정 대기), 같은 폼 안에 그런 칸이 있는 경우. ② 폼 안 한 줄 입력칸(위 Chromium 표)은 폼 제출(고위험)이되, 폼에 `method="get"` 이 **명시**돼 있고(속성 없음 = JS 폼일 수 있어 예외 없음) 기본 제출 버튼(HTML 규칙 — 폼 소유 제출 버튼 `<button>`·`input[type=submit]`·`input[type=image]` 중 `form=` 으로 바깥에서 연결된 것까지 문서 순서 첫째, 정하지 못하면 예외 없음)에 `formmethod` 가 없거나 `get` 이고 폼 안에 iframe·frame·object·embed 가 없으면 '검색형 제출'로 보고 칸 이름·제출 목적지(경로와 **쿼리까지**, `formaction` 우선)·기본 제출 버튼 이름·폼 안 모든 컨트롤(hidden 포함)의 name·id·고정 value 를 문맥 신호로 판정합니다(`?op=delete_account`·`결제` 버튼은 고위험). 폼 소속은 `form=` 속성 연결도 셉니다. ③ 폼 밖 입력칸·textarea·contenteditable·combobox 의 Enter 는 제출이 아니라 그 칸의 동작으로 보고 칸 이름·문맥 신호와 `aria-activedescendant` 항목 이름으로 판정합니다(칸의 입력 내용은 보지 않음). 그래서 지도 길찾기 출발지·도착지 칸, 폼 밖 검색칸, `method=get` 검색 폼의 Enter 는 위험 신호가 없으면 승인 없이 지나가고, POST 로그인·결제 폼·민감 칸의 Enter 는 예전처럼 승인입니다. 다른 출처로 가는 GET 목적지는 허용하되 결과의 `data.gate_basis.enter_action_origin` 에 목적지 출처를 싣습니다. `type_text` 는 입력 뒤 Enter 직전에 같은 고정 노드를 다시 판정해 위험이 입력 전보다 올라갔으면(입력 중 폼이 POST 로·칸이 password 로 바뀜) Enter 를 보내지 않고 `E_HITL_UNATTENDED_BLOCKED` + `data.typed_without_enter: true`(`reobserve_required: true`)로 돌려줍니다 — 입력은 이미 됐습니다. 다시 판정한 노드가 입력한 노드가 아니면 같은 표시로 `E_TOCTOU_MISMATCH` 입니다. `press_enter` 도 게이트가 판정한 문서·노드에 묶여(WS-85) 입력 중 문서가 바뀌면 새 문서로 Enter 를 보내지 않습니다. 한계: 칸의 keydown 처리기가 포커스를 다른 버튼으로 옮겨 그 버튼을 누르게 하는 페이지는 어떤 사전 판정으로도 막지 못합니다(`press_key` 와 같은 기존 한계, #193). textarea·contenteditable 의 Enter(채팅 '전송')는 칸 이름에 위험 낱말이 없으면 통과합니다. `주문 검색`·`결제내역 검색` 처럼 이름에 위험 단어가 든 검색칸은 이름만으로 고위험입니다(과잉 거부 — 이번에 바꾸지 않음).

**판정 근거 — 이름 + 문맥 신호.** 이름에 위험 단어가 없어도 아래 원천 중 하나에 있으면 고위험입니다. `element_id`·`selector`·좌표 클릭과 포커스 후 Enter/Space(요소를 누르는 경우)가 같은 판정 함수를 씁니다.

| 원천(`source`) | 무엇을 보나 | 매칭 |
| :--- | :--- | :--- |
| `name` | 접근성 이름(관찰과 같은 규칙) | 부분 문자열 |
| `text`·`aria` | 보이는 글자와 aria-label **둘 다**(aria '확인' + 보이는 '결제' 불일치 차단) | 부분 문자열 |
| `title`·`child_title`·`alt`·`svg_title`·`child_aria`·`value` | title(대상 자신의 title 은 이름에 글자가 없을 때만 — 아이콘 버튼 `title=결제`는 차단, '저장' 버튼의 설명 문장은 무시), 자손 title·img alt·svg `<title>`·aria-label(신호를 가진 자손만 골라 400개까지 — 빈 요소를 앞에 끼워 피할 수 없음), 버튼 value | 부분 문자열 |
| `pseudo` | CSS `::before`/`::after`의 `content` 글자(대상·앞 자손 20개 + 스타일시트에 글자 든 `content` 규칙이 걸린 자손) | 부분 문자열 |
| `href` | 링크 목적지의 **마지막 경로 조각**과 값 전체가 키워드인 쿼리 값(`/account/delete`, `?action=delete`) — 조회 링크(`/order/123`, `?sort=order_date`)와 권한 명사(`/admin`, `grant`)는 막지 않음 | 단어 토큰 |
| `form_action`·`formaction` | 제출 버튼의 `formaction`, 소속 폼(`form=` 포함)의 `action` 경로 전체 — GET 제출은 쿼리를 보지 않음(`/search?type=order` 통과, `/checkout` 차단) | 단어 토큰(`/payroll-info`는 pay 아님) |
| `id`·`class`·`name_attr`·`testid` | id·class·name·data-testid 를 camelCase·kebab·snake 로 나눈 토큰(`btn-pay`, `deleteAccount`), 아이콘 클래스 사전(`fa-trash`, `bi-credit-card` … — 장바구니 아이콘은 '보기'가 흔해 제외) | 단어 토큰. `submit`·`confirm` 같은 폼 일반어는 제외(로그인 `btn-submit` 과차단 방지) |

같은 출처로 이동하는 링크(`a[href]`, download·`#`·`javascript:` 아님)는 이동일 뿐 부작용이 아니므로 `id`·`class`·`name_attr`·`testid`·`title` 원천을 적용하지 않습니다(`fa-trash` '휴지통 보기' 링크 통과). 이름·보이는 글자·aria·alt·href 는 그대로 봅니다(`/account/delete` 링크는 차단).

모든 텍스트는 NFKC 정규화, 보이지 않는 서식 문자(유니코드 범주 Cf 전체 — zero-width·방향 표시·soft hyphen 등)와 U+034F 제거, 공백 정리 뒤 매칭합니다(`결\u200b제`·`결\u200f제` → 결제). 차단 결과의 `data.gate_basis`(`{name, matched_keyword, source}`)와 메시지의 `출처 <source>`로 왜 막혔는지 알 수 있습니다. 판정할 수 없으면 `source: "unresolved"`입니다.

**좌표 클릭(`click(x, y)`).** 게이트 전에 최상위 화면에서 그 좌표의 요소를 찾고(같은 출처 iframe·open shadow 안까지 따라 내려감), 클릭을 실제로 받는 상호작용 조상(button, 링크, 입력칸, `role=button|link|…`, label, summary, `[onclick]`, `[tabindex]`)의 이름·문맥으로 판정합니다. 사전 승인 값은 해석된 이름(`click:<이름>`, `data.pre_approve_hint`)입니다. 좌표에 요소가 없거나, 다른 출처 iframe 위이거나, closed shadow 위(안을 읽을 수 없음)이거나, 해석 중 오류가 나거나, 폼 안의 비상호작용 요소 위면 판정 불가로 막습니다. 캔버스처럼 상호작용 조상이 없고 폼 밖이며 위험 신호도 없는 곳은 통과시키고 결과 `data.gate_basis.coordinate_target: "non_interactive"`로 알립니다(Tier-2 SoM의 본래 용도).

**페이지가 기본 기능을 지워도(격리 world 판정, WS-67).** 페이지 스크립트가 `HTMLInputElement.prototype.form`·`Element.prototype.closest`·`matches` 를 지우거나 `null` 을 돌려주게 바꾸면 페이지 안에서 읽는 판정은 '폼 밖'으로 속습니다. 그래서 `press_key`(포커스 요소)와 좌표 클릭은 같은 대상을 CDP 격리 world(`Page.createIsolatedWorld` — DOM 은 같고 JS 기본 기능은 원본)에서 한 번 더 판정합니다. 포커스는 격리 world 의 `document.activeElement` 에서 같은 출처 iframe(`contentDocument.activeElement`)·open shadow(`shadowRoot.activeElement`)를 따라 내려가고, 좌표는 `DOM.getNodeForLocation`(UA shadow 제외)이 맞힌 노드에서 상호작용 조상으로 올라갑니다. 두 판정을 각각 위험 분류해 더 높은 쪽(판정 불가 > 폼 제출 > 위험 신호 > 없음)을 씁니다. 격리 판정을 못 하면(다른 출처 iframe 안 포커스, 맞힌 노드가 iframe 자신, 오류) 기존 판정만 써서 지금보다 더 막지 않습니다. `element_id`·`selector` 클릭과 `type_text` 의 줄바꿈 제출 판정도 같은 대상을 격리 world 에서 한 번 더 읽어 높은 쪽을 씁니다(WS-85 #163, 같으면 페이지 판정 — 사용자 정의 요소가 정의한 `value`·`type` 처럼 격리 world 에서 안 보이는 값의 판정은 그대로). 격리 world 노드는 css 경로가 문서·열린 shadow 에서 정확히 하나이고 Playwright 도 하나로 볼 때 그 노드, 아니면(여럿·shadow 의 role+name 대상·Playwright 확장 selector) Playwright 대상과 네이티브 상자(1px)가 같은 후보가 정확히 하나일 때만 결속합니다. 이 두 경로는 읽을 수 있어야 하는 대상(페이지로는 읽힘)인데 격리 판독이 실패하고 페이지 판정이 고위험이 아니면 페이지 판정으로 내려가지 않고 `대상 판정 불가(격리 판정 불가)` — 승인 경로입니다(포커스·좌표 경로의 실패 규칙은 예전 그대로). 승인 결속의 실행 의미(목적지·method·target)도 고정할 때 격리 world 노드(backendNodeId)와 함께 읽어 두고, 실행 직전 그 노드를 다시 잡아 승인 노드와 상자가 같은지 본 뒤 비교합니다 — 페이지가 `HTMLFormElement.prototype.action` getter 로 옛 값을 돌려줘도 바뀐 목적지면 `E_TOCTOU_MISMATCH`, 격리 쪽을 못 읽으면 결속 불가입니다. 보안 확인·차단 화면 판정(`data.challenge`·`data.handoff`)도 같은 프로브를 최상위 문서 격리 world 에서 평가해 그 결과를 먼저 씁니다(WS-85 #171 — `innerText`·`document.title` getter 위조로 숨기지 못함, 격리 판독 실패면 예전 판정). 민감 칸(비밀번호) 판정은 페이지 판정 OR 입력 직후 격리 world 의 포커스 노드 `type` 입니다(WS-85 #218 — `type` getter 를 `text` 로 바꿔도 친 값을 가림 대상으로 등록, `press_key` 도 같음). 격리 판독을 못 하면 예전 판정 그대로이고 일반 칸을 민감으로 보지 않습니다. 한계(WS-89 #244): `press_key` 키 뒤 판독(페이지·격리·모달 감지)은 이동 대기 뒤부터 함께 쓰는 마감 0.3초 안에서만 기다리므로(이전 최대 약 0.85초) 격리 판독이 마감 뒤에 도착하면 그 키는 일반 판정입니다 — WS-85 이전(격리 판독 없음)보다 약하지 않고 포커스 노드 열쇠 일치 규칙은 그대로입니다.

**남은 한계.** ① `select_option`·`check_box`가 `onchange`로 폼을 자동 제출하는 페이지는 미리 알 수 없어 이름 판정만 합니다. ② 캔버스에 그린 결제 버튼은 DOM 신호가 없어 좌표 클릭이 통과합니다. ③ 서버 쪽에서만 아는 위험(무해한 이름·경로의 API 가 실제로 결제)은 알 수 없습니다. ④ 키워드 사전 기반이라 '결제 내역'·'주문 목록'·'Remove filter' 같은 조회·UI 조작도 막힙니다 — 필요한 것은 `--pre-approve`로 엽니다. ⑤ 게이트 판정과 실제 클릭 사이의 DOM·JS 변경(호버 시 글자 교체, 클릭을 아래로 전달하는 덮개)은 막지 못합니다. 캔버스 화면에서도 엄격하게 하려면 무인 모드에서 좌표 클릭을 쓰지 않거나 `--mode interactive`로 사람이 확인하게 하세요.

`download_file`의 `save_dir`는 절대 경로여야 합니다. 상대 경로는 서버 작업 폴더 기준이 되어 저장 위치를 알 수 없으므로 `E_DOWNLOAD_FAILED`로 거부하고, 절대 경로의 `..`·심볼릭 링크는 정규화한 경로에 저장합니다(`downloaded_path`).

MCP SDK는 1.x와 2.x를 모두 지원합니다. 두 메이저는 서버 등록 방식과 스키마 필드명이 달라, 런타임에 실제 API를 조회해 맞춥니다.

연동이 되는지 미리 확인하려면 다음을 실행하십시오. 실제 MCP 클라이언트 세션으로 `initialize → tools/list → tools/call` 왕복을 검증합니다.

```bash
uv run python -m harness.mcp_binding
```

노출되는 툴은 `browser_` 접두사를 가집니다.

```
browser_observe_page      페이지 관찰 (Top-20 요소 + 에포크)
browser_click             요소 클릭
browser_type_text         텍스트 입력
browser_navigate          URL 이동
...                       (전체 목록은 agent-browser tools)
```

## 관찰 → 액션 흐름

`observe_page`가 반환하는 `element_id`와 `epoch`을 액션에 그대로 넘깁니다.

페이지를 열거나 이동·새로고침·탭 전환한 뒤에는 먼저 `browser_observe_page`를 부르십시오. 관찰 없이 쓴 selector가 요소를 못 찾거나 모호해서 실패하면 `data.hint`로 관찰을 안내합니다. 성공한 `extract`도 텍스트 항목의 절반 이상이 공백이거나 전체 공백 제외 글자가 8자 미만이면 안내합니다. 정상 결과에는 붙이지 않고 같은 페이지에서는 한 번만 보냅니다. 이동하면 다시 한 번 보낼 수 있습니다. 정상으로 열린 주 문서(HTTP 2xx, 글자가 있고 차단·캡차 화면이 아님)에 없는 영역을 `extract` 하면 같은 자리의 문구만 추출용으로 바뀝니다(WS-110 #337): 본문 전체는 `selector="body"`, 특정 영역은 관찰로 확인한 뒤 **CSS 선택자**입니다(`extract` 는 `element_id` 를 받지 않음). 못 찾았을 때 본문을 대신 돌려주지는 않습니다.

상품·가격이 화면의 상호작용 요소에 없더라도 관찰 결과의 `data.page_data`에 **페이지 JSON-LD 요약**이 있을 수 있습니다. Product·Offer/AggregateOffer·Flight·Event·Article/NewsArticle·BreadcrumbList를 배열·`@graph`·중첩에서 찾고, 이름·sku·brand·offers(가격·통화·재고 상태, AggregateOffer의 가격 범위)·평점 요약을 싣습니다. BreadcrumbList는 이름만 제공합니다. 항목은 최대 5개, 압축 JSON은 1,200자 이하이고 문자열은 제어문자를 제거해 이름·brand 128자, sku·가격 등 64자, URL 256자로 제한합니다. offer의 `url`은 같은 출처(scheme·host·port)의 HTTP(S) 주소만 남깁니다. 없거나 깨진 JSON-LD는 해당 필드를 생략합니다. 이는 사이트가 제공한 값이므로 현재 결제 가격을 보증하지 않으며, 다른 웹 텍스트처럼 `data.injection_suspected` 검사 대상입니다. `extract` 인자는 그대로입니다.

`browser_navigate` 가 시간 초과로 실패해도 서버가 HTML 문서를 보내기 시작했을 수 있습니다(WS-110 #311). **이 이동**의 2xx·3xx 응답으로 열린 문서가 지금도 그대로 있으면 `data.hint` 가 "문서 응답 수신, 내용 준비 미확인"으로 시작합니다. 실패는 그대로 실패이고 본문이 다 왔다는 뜻도 아닙니다 — `browser_extract`·`browser_observe_page` 로 확인하거나 `wait_until="commit"` 으로 다시 여십시오. 응답이 전혀 없었거나 차단·캡차 화면이면 예전 안내가 나옵니다. `last_http_status` 는 이전 페이지의 값일 수 있으니 근거로 쓰지 마십시오.

`browser_navigate` 의 차단·캡차 확인은 `timeout_ms`(+50ms) 안에서만 기다립니다(WS-110 #260, `timeout_ms=0` 은 제한 없음). 시간이 다 돼 확인을 마치지 못한 성공은 `reobserve_required=true` 와 `data.hint` 의 **"차단 확인 미완료 — 재관찰 전 진행 금지"** 로 알립니다. 이때 `data.challenge: null` 은 '차단 없음'이 **아니라** '모름'이니 `browser_observe_page` 로 다시 보고 판단하십시오. 이런 이동은 레시피·기억한 페이지에 정상 방문으로 남지 않습니다. 이동 실패면 원래 실패 응답 그대로입니다. 지금 문서가 **HTTP 400 이상**으로 왔으면(403·429·404 등) 이 시한을 적용하지 않고 끝까지 확인하므로 `timeout_ms` 보다 늦게 돌아올 수 있습니다. 403 뒤의 자동 재시도(`data.identity`)는 별도의 이동이라 시한도 새로 셉니다.

글자가 나타나기를 기다리려면 `browser_wait_for(condition="selector", selector="text=결제 완료")` 를 쓰십시오(WS-110 #279). `text=` 뒤 글자는 **부분 일치**이고 영문 대소문자를 가리지 않습니다. 따옴표로 감싸면(`text="결제 완료"`) 요소 글자와 **정확히 일치**할 때만 맞습니다. 숨은 요소(`hidden`·`display:none`)는 보일 때까지 기다리지만, 투명한 글자(`opacity:0`)는 보이는 것으로 칩니다. 글자가 **사라지기를 기다리는 조건은 없습니다**. `condition:"text"` 는 `E_FEATURE_NOT_IMPLEMENTED` 와 함께 이 방법을 알려 줍니다.

응답 형식: 응답(`ActionResult` JSON)에서 **빠진 필드는 계약 기본값**입니다(`healed=false`, `downloaded_path`·`popup_tab_id`·`error_code`·`error_message`=`null`, `data`=`{}`, 관찰 요소의 `value`=`null`·`is_shadow`=`false`). `success`·`action`·`current_url`·`snapshot_epoch`·`tab_id`·`retry_safe`·`reobserve_required`는 항상 있고, 실패면 `error_code`·`error_message`도 있습니다. `data` 안의 `null`은 그대로 싣습니다(`data.challenge: null` = 차단 없음, 단 "차단 확인 미완료" 안내가 있으면 모름). 계약 모델(`ActionResult.model_validate`)로 다시 읽으면 빠짐없는 결과와 같은 객체입니다.

결과 크기 상한: `observe_page`·`extract` 응답이 `serve --max-result-chars`(기본 20,000자)를 넘으면 **항목 경계**(관찰 요소는 점수 순, 추출 행은 문서 순 앞쪽)에서 잘라 싣고 `data.truncated`에 `total_items`·`returned_items`·`total_chars`·`returned_chars`·`hint`를 붙입니다. `axtree_summary`도 남긴 요소들로 다시 만들어 요소와 같은 지점에서 끊기고 `token_count`도 그 기준입니다(이름에 줄바꿈이 있어도 요약에 `elements` 밖 id 가 남지 않음, WS-74). 기본값 근거: Claude Code 는 MCP 도구 결과가 25,000 토큰을 넘으면 결과를 통째로 버리고, 한글 본문은 1자 ≈ 1토큰(cl100k 실측 0.97)이라 2만 자면 여유가 있습니다(비교 시험에서 `observe_page(force_full_tree)` 143,456자·`extract` 58,620자가 버려졌습니다). 추출 항목 **하나**가 이미 상한을 넘으면 그 항목의 `text`만 글자 묶음(이모지·결합 문자) 경계, 가능하면 공백에서 자르고 `text_truncated: true`·`text_chars`(원래 글자 수), `data.truncated.item_text_truncated: true`를 붙입니다. 더 보려면 `extract`의 `selector`를 좁히거나 `observe_page`의 `prune_top_n`을 쓰십시오. `returned_chars` 는 그 응답 최종 wire(가림·창 보고·주입 신호까지 붙인 JSON) 길이입니다. `browser_batch` 응답도 같은 상한을 지킵니다(WS-78, #200): 묶음 메타(`batch`·`step_result`·`next`·성공/오류 문구)를 먼저 재서 안쪽 관찰의 실효 예산을 그만큼 줄이므로 성공·멈춤(`step_result` 포함)·`observation_error`·주입 신호 어느 출구든 최종 wire ≤ 상한이고, 묶음 응답의 `data.truncated.returned_chars` 는 **묶음 응답 전체**의 최종 wire 길이입니다(`hint` 에는 설정 상한과 실효 예산이 함께 적힙니다). 그래도 넘으면 관찰을 **다시 실행하지 않고** 처음 얻은 관찰(원본)에서 더 작은 예산으로 다시 맞추고(관찰 1회 — 이미 검출한 `injection_suspected`·`challenge`·`handoff`·`robots`·`page_not_found`·`dialogs` 신호는 그대로 남습니다), 바깥 메타만으로 넘치면(예: 긴 미지원 키의 `E_KEY_PRESS_FAILED` 문구) `step_result`·`batch.steps` 의 긴 글자를 가린 뒤 200자로 자르고(`data.truncated.meta_truncated: true`), 그래도 넘으면 현재 관찰을 생략합니다(`data.observation_omitted` 고정 문구 + `data.truncated.observation_omitted: true`, 신호는 유지). 마지막으로 `step_result` 를 성공 여부·오류 코드만 남긴 고정 모양(`omitted`)으로 줄입니다. 미지원 키 오류 문구 자체도 키를 가린 뒤 고정 길이로 자릅니다(WS-78 R1).
없는 주소 신호(`data.page_not_found`, WS-78 #139): 지금 화면의 문서가 서버에서 404·410 으로 왔고(판정용 상태 — 현재 URL 이 그 응답 URL 과 같을 때만, pushState 로 옮긴 SPA 화면은 제외) 차단·캡차(`data.challenge`)가 아니면 `{"status": 404|410, "hint": "없는 주소 — 차단 아님, 다른 경로를 찾으세요"}` 를 붙입니다. `data.challenge` 를 싣는 액션 전부(이동·뒤로·새로고침·클릭·키·입력·선택·체크·관찰·탭·대기)와 `browser_batch` 응답 관찰에 붙고, 403·429·451 같은 차단 신호와 겹치지 않습니다. 접근이 막힌 것이 아니니 다른 경로(검색·상위 경로·사이트 안 링크)를 찾으십시오. 200 으로 오는 SPA 의 '없는 페이지' 화면은 판정하지 않습니다(신호 없음).

```
observe_page  ->  @e3 (button "로그인"), epoch=0
click         ->  element_id="@e3", epoch=0
```

페이지가 바뀌면 `epoch`이 올라가고 이전 `element_id`는 무효가 됩니다. 오래된 ID로 액션을 보내면 `E_TOCTOU_MISMATCH`로 거부됩니다 — 다른 요소를 잘못 누르는 것보다 낫다는 판단입니다.

**id 수명 (WS-105, #321·#322)** — 누를 수 있는 id 는 **그 작업 공간의 가장 최근 관찰 응답에 실린 id**(`data.observation.elements[].element_id` ∪ `data.repeated.groups[].members[].id`)뿐입니다. 크기 상한·`prune_top_n` 으로 응답에서 잘린 요소, 이전 관찰에만 있던 요소, 다른 작업 공간의 id 는 `E_TOCTOU_MISMATCH` + `reobserve_required=true`(고정 문구, id·페이지 글자 없음)로 거부하고 누르지 않습니다 — 다시 관찰해 그 응답의 id 를 쓰십시오. `@eN` 의 N 은 서버 전체에서 겹치지 않는 번호라 연속이 아니고(`@e257` 등), 서버를 다시 띄워도 같은 (id, epoch) 쌍을 다른 대상에 주지 않습니다(상태 폴더의 번호 구간 예약, 폴더를 못 쓰면 난수 시작값 — 한계는 [limitations.md](limitations.md)). 같은 화면을 다시 관찰하면 직전 응답에 있던 같은 노드(같은 문서·같은 실노드·같은 역할/이름·같은 묶음 신원)는 같은 번호를 유지하고(묶음(`data.repeated`) 구성원 포함), 사라졌다 다시 나온 요소·같은 모양의 새 노드(clone)·의미가 바뀐 요소는 새 번호입니다. 묶음 신원은 응답에 보이는 묶음 소속·표제(`group`)와 실행 직전 확인에 쓰는 묶음 고정입니다 — 묶음 밖이던 요소가 묶음에 들어가거나 표제·소속 묶음이 바뀌면(한 달 보기 → 두 달 보기 등) 새 번호입니다. 그래서 옛 응답에서 복사한 id 도 그 번호가 최근 응답에 그대로 있으면 쓸 수 있습니다. 관찰하지 않는 액션(click·extract·wait_for 등)은 표를 바꾸지 않고, 빈 관찰은 빈 표입니다. 같은 작업 공간에서 관찰 두 개가 겹쳐 먼저 시작한 쪽이 뒤에 시작한 관찰보다 늦게 끝났을 때, 그 응답의 id 집합이 이미 공개된 뒤쪽 응답의 id 집합과 양방향으로 같으면(같은 화면) 그대로 성공이고, 한쪽에만 있는 id 가 있으면(그사이 항목이 추가·제거·교체됨) 늦게 끝난 쪽이 관찰 없이 `E_TOCTOU_MISMATCH` + `reobserve_required` 이며 뒤쪽 응답의 id 는 그대로 쓸 수 있습니다. 관찰 사이에 관찰 아닌 호출만 끼었으면 관찰은 그대로 공개되고(이동했으면 기존 epoch 거부), 취소된 관찰은 아무 id 도 공개하지 않습니다. 관찰 뒤 같은 모양의 새 노드로 바뀐 대상(재렌더·clone)을 옛 id 로 누를 때의 판정은 예전 그대로입니다(실행 직전 실노드 결속은 범위 밖 — 재렌더와 clone 을 구별할 수 없음). `browser_batch`·`browser_recipe` 안쪽의 해석 관찰·단계·재생·치유는 내부 문맥이라 이 검사를 받지 않고, 끝난 뒤 그 응답에 실린 관찰만 공개합니다(레시피는 실패로 멈춘 응답의 관찰 포함, 성공 재생은 관찰이 없어 표 그대로). 사람 승인(elicitation)을 기다린 뒤에는 그사이 공개된 표로 id 를 다시 검사합니다.

선언 밖 인자(WS-95b, #278): 도구 스키마에 없는 인자(예: `scroll` 의 `amount` — 선언은 `distance`)를 주면 기본값으로 실행하지 않고 `E_FEATURE_NOT_IMPLEMENTED`·`retry_safe=true` 로 거부합니다. 문구는 고정 문장 `선언되지 않은 인자 N개: [이름] — 허용: [...]` 이고, 이름은 `^[a-z_]{1,32}$` 모양만 최대 5개까지 그대로 보여 주고(넘으면 `외 N개`) 나머지는 개수만 셉니다 — 허용 목록은 잘리지 않습니다. 계약 입력 검증이 먼저이고(필수 인자 누락 등은 기존 오류 그대로), 서버 경계 키 `approval_id`·`switch_frame` 의 `to_main`·`workspace` 는 선언 키로 칩니다. 이 검사는 부작용 없는 순수 검증이라 브라우저 시작·작업 공간 탭 만들기·on-demand 창 전환·직접 조작 사이트 미리 창보다 먼저 돌려줍니다(R1) — 순서는 조작권(사람) 거부 > 계약 입력 검증 > 선언 밖 거부 그대로입니다. 서버 도구(`browser_batch`·`browser_recipe`·`control_*` 등)도 같은 규칙·같은 문장이지만 서버 도구 응답은 기존 모양 `success`·`error_code`·`error_message` 그대로라 `retry_safe` 키가 없습니다(새 응답 키 금지).

활성 오버레이(WS-82, #198): 관찰 문서에 열린 모달·레이어가 있으면 그 안 요소가 기본 관찰(`prune_top_n`, 기본 20) 안에 들어오도록 순서를 고칩니다 — 점수기는 그대로이고 관찰 뒤 후처리입니다. 감지는 격리 world 에서만 하며(페이지 스크립트가 위조할 수 없음) 켜지는 조건은 셋입니다: 보이는 `dialog:modal`(top layer, `top_layer`), 보이는 `aria-modal="true"`(`aria_modal`), 또는 fixed/absolute 레이어가 그 밖 대화형 요소 3개 이상의 가운데 점을 실제로 덮고(elementFromPoint) 화면 가운데를 포함할 때(`covering`). z-index 값·`role=dialog` 만으로는 켜지지 않고, 고정 머리띠·하단 쿠키 띠·옆 서랍·흐름 안 히어로·지도·작은 채팅 창·SPA 껍데기·`pointer-events:none` 막은 켜지지 않습니다(덮은 대상이 3개 미만인 성긴 화면 위 레이어도 켜지지 않음). 켜지면 기본 관찰은 원래 상위 N 의 앞부분을 그대로 두고 오버레이 안 요소가 최대 N/2 개까지 꼬리를 대신합니다(총 N 개 그대로, `data.overlay = {"kinds": [...], "promoted": k}`). `force_full_tree` 관찰은 오버레이 안 요소를 목록 앞에 둡니다(크기 상한이 앞쪽만 남겨도 남게). 이때 id 는 연속이 아닐 수 있고(`@e45` 등), 이번 관찰에 싣지 않은 id 는 등록이 풀려 예전 관찰의 id 로 다른 요소를 누르지 않습니다 — 항상 최근 관찰의 id 를 쓰십시오. 감지를 못 읽거나 꺼지면 관찰은 이전과 바이트가 같습니다. `click`·`press_key` 뒤 페이지 안 모달·레이어가 **새로** 열렸으면 결과에 `data.overlay_opened = {"kinds": [...]}` 가 붙습니다(JS 대화상자의 `dialog_opened`·`data.dialogs` 와 다른 신호, 종류 어휘만) — 다시 관찰하십시오.

Enter 뒤 상태(WS-91, #246·#253): `type_text(press_enter=true)`·`press_key("Enter")` 결과에 `data.after_enter = {"value": kept|cleared|changed|unknown, "field": same_node|replaced|gone|unknown, "listbox": open|closed|none, "options": 0~50, "document": same|navigating|navigated}` 가 붙습니다(성공·실패 모두, 값 원문 없음, 민감 칸이면 없음). 칸은 Enter 를 받은 그 노드로만 판정하고(css 재조회 없음), 목록은 그 칸의 `aria-controls`·`aria-owns` 대상만 셉니다(연결 없으면 `aria-expanded` 만). **Enter 뒤 0.3초 안 상태**라 늦게 뜨는 결과 목록은 다음 관찰로 확인하십시오. `nav_settle=false` 의 Enter 제출은 이동을 기다리지 않고, 0.3초 마감 안에 커밋된 문서는 그 문서로(상태 숫자 아님), 요청만 보이면 `navigation_started` 성공입니다 — 요청 실패·오류 문서는 반환 직전까지 확인해 실패(`E_TIMEOUT`)로, 마감 뒤 일반 문서·반환 뒤 실패는 이 결과가 알 수 없습니다(다음 관찰로 확인). 표와 규칙: [signals.md](signals.md#enter-뒤-상태-신호-dataafter_enter-ws-91-246).

본문 끝 줄바꿈(WS-111, #258): 한 줄 입력칸에 `type_text(text="검색어\n")` 처럼 본문 뒤 **마지막에 줄바꿈이 정확히 1개**(LF 또는 CR)면 결과를 `press_enter=true` 와 같은 기준으로 알립니다 — 그 Enter 뒤에 시작된 문서가 그 칸의 프레임이나 최상위에서 정상으로 열렸으면 성공(`signals: ["navigated"]`, `reobserve_required: true`), 이동이 없고 그 칸에 본문이 그대로 있으면 입력 적용 성공(`value_applied`)입니다. 둘 다 사실만 알리며 제출·검색이 됐다는 뜻이 아닙니다. HTTP 400 이상·오류 문서·204·다운로드·중단·`about:blank`·차단 화면, Enter 전에 시작된 이동, 해시·`pushState`·다른 탭만 바뀐 경우는 이동 성공이 아니고, 값이 비거나 바뀌었으면 예전처럼 `E_TIMEOUT` 입니다. 중간·반복 줄바꿈, CRLF, 줄바꿈만, `press_enter` 병용, textarea·contenteditable 의 성공 여부는 예전과 같습니다. 줄바꿈 입력 뒤 사라진 칸을 30초 기다리던 것은 모두 없앴습니다. 승인 판정과 민감 칸 가림은 그대로입니다.

두 달 달력처럼 표제가 다른 반복 묶음의 날짜 id 는, 관찰 뒤 그 달 패널의 표제 첫 조각만 바뀌어도(날짜 배치가 같은 다른 달) 누르지 않고 묶음 거부(`E_TOCTOU_MISMATCH`·`reobserve_required`·`data.group_changed.changed.kinds=["text"]`)를 돌려줍니다 — 다시 관찰한 뒤 새 id 로 누르십시오(WS-82, #157).

같은 `epoch` 안에서도 관찰한 자리의 요소가 바뀌었으면(이름이나 role이 달라짐 — 광고 로테이션으로 '결제하기' 자리에 '회원 탈퇴'가 들어온 경우) 부작용 액션(`click`·`type_text`·`select_option`·`check_box` 등, 읽기 액션 `observe_page`·`take_screenshot`·`scroll`·`hover`·`wait_for`·`extract` 밖 전부)은 자가 치유를 시도하지 않고 `E_TOCTOU_MISMATCH`, `reobserve_required=true`, `data.element_changed={before, after}`·`data.hint`로 거부합니다. testid가 남았거나 이름이 비슷해도('결제하기 취소') 마찬가지입니다. 요소가 사라진 경우는 자가 치유를 시도하지만, 부작용 액션은 찾은 대체 요소의 role과 이름(공백·영문 대소문자만 무시)이 원래와 같을 때만 누릅니다 — 같은 `data-testid`를 단 '회원 탈퇴'나 이름이 비슷한 '결제하기 취소'가 다른 자리에 들어왔다면 같은 방식으로 거부합니다. 읽기 액션은 이름이 달라도 치유합니다. 대가로 같은 버튼의 이름만 바뀐 경우도 다시 관찰해야 합니다: '장바구니(1)'→'장바구니(2)' 카운터, '장바구니'→'장바구니3' 배지, 누르기 직전 '구매하기'→'처리 중…' 로딩 문구, '한국어'→'English' 다국어 토글, 그리고 이름이 바뀌면서 위치도 옮겨진 버튼(사라진 경우로 판정되지만 이름이 달라 누르지 않음). 안내에 실리는 이름·role은 제어문자를 보이는 표기로 바꾸고 80자로 자릅니다.

`click`(좌표 포함)·`press_key`·`select_option`·`check_box`·`type_text(press_enter)` 뒤 200ms 안에 메인 프레임 문서 요청이 시작되면, 새 문서가 커밋되고 `domcontentloaded`가 될 때까지(상한 8초) 기다린 뒤 결과를 돌려줍니다. 결과 `data`에 `nav_wait_ms`·`nav_committed`(상한 초과면 `nav_timed_out`, 204·다운로드·요청 실패면 `nav_aborted`)가 남고, 새 문서가 떴으면 `reobserve_required=true`입니다. 떠나는 중인 페이지를 관찰해 판단하지 않게 하려는 것입니다(G마켓 실측: Enter 뒤 결과 문서가 0.7~0.9초 늦게 와 홈 화면에서 scroll을 골랐다). 대신 이동이 없는 이 액션들은 감지 창만큼(약 200ms) 느려집니다. 링크·리다이렉트 클릭은 Playwright `click()`이 커밋까지 기다린 뒤 반환하므로 `nav_wait_ms`가 0에 가깝게 찍힙니다 — 기다리지 않았다는 뜻이 아니라 `click()` 안에서 기다린 것입니다.

요소 액션의 성공 판정(사후조건)은 대상 문서의 변화 외에 다음도 효과로 봅니다: 새 메인 문서 커밋(`signals`에 `navigated: …`, 예: `type_text(press_enter)`로 폼이 결과 페이지로 감), `switch_frame`으로 들어간 프레임 안 액션이 바꾼 최상위 문서(`top:…`)나 연 새 탭, 네이티브 다이얼로그(`dialog_opened:<type>`, `data.dialogs`에 종류·문구·`accepted`/`dismissed`). 아무 변화도 없는 클릭은 여전히 `E_TIMEOUT`입니다 — 다만 바로 판정하지 않고, 효과가 전혀 없을 때만 **3초 동안 0.15초 주기로 다시 봅니다**(늦은 효과 창, WS-97 #280: 클릭 → 요청 → 응답 → 이동·새 탭이 1~3초 걸리는 사이트). 창 안에서는 이 클릭이 일으켰다고 확실한 근거만 성공입니다 — ① 대상 문서가 정상 문서로 커밋(오류 문서·`about:`·같은 주소 재요청·`reload`·HTTP status 400 이상 결과 문서 제외, 창 안 문서 요청은 남은 창 시간만 기다림) ② 이 클릭이 연 새 탭(popup 이벤트, 첫 응답이 늦은 탭은 opener 의 `Page.windowOpen` — 액션 밖에서 popup 을 연 적이 있는 탭은 제외) ③ 같은 문서 `pushState`(세션 이력 위치 증가). 판독은 CDP(`Page.getFrameTree`·`Page.getNavigationHistory`)·response 이벤트라 페이지 스크립트의 getter 위조가 닿지 않습니다. 글자·노드 변화, 대상 요소 상태(`aria-expanded`·`aria-pressed`·`checked`·`value`·class — WS-97 R3, 창 안에서 읽지 않고 창 결과에도 싣지 않음), 다이얼로그, 관계 탭 이동, 다른 탭, 포커스, `replaceState`·해시는 창 안 근거가 아니어서 **글자나 버튼 상태만 바뀌는 늦은 효과는 확인 안 됨**(그때도 `E_TIMEOUT`). 효과가 이미 있는 정상 클릭은 기다리지 않고, 진짜 무반응 클릭만 약 3초 느려집니다(그동안 같은 작업 공간의 다음 호출도 밀림). 창이 근거 없이 끝나면 반드시 실패(창 뒤 목적 신호 재판독으로도 성공하지 않음) — `E_TIMEOUT`·`retry_safe=false`·`reobserve_required=true` 에 고정 문구 `사후조건 미충족(클릭 뒤 3초 동안 확인 가능한 효과(이동·새 탭)가 보이지 않음 — 화면 글자나 버튼 상태만 바뀌었을 수 있음). click 은 재시도 시 부작용이 중복될 수 있어 중단합니다 — 다시 누르기 전에 observe_page·tab_control list 로 결과를 확인하세요.` 이고, 문서 요청은 보냈지만 204·중단으로 새 문서가 없었으면(`data.nav_aborted`) 괄호 안이 `문서 요청은 보냈지만 새 문서가 열리지 않음 — 응답 204·중단` 입니다. 창 안에서 생긴 다이얼로그·관계 탭 이동·popup 은 실패 봉투에 싣지 않습니다. 다시 누르기 전에 결과부터 확인하십시오(실제 예약이 확정된 사례가 있음). 응답 상한: 창 + 창 안 이동 대기 ≤ 3초, 그 뒤 차단 판정은 click 호출 시작부터 3.5초까지(넘으면 `challenge: null`·`reobserve_required`). 남은 위험: 탭의 첫 자발 popup·타이머 자기 이동이 마침 창 안에 오면 성공으로 셉니다([limitations.md](limitations.md)). 창 진입 전 즉시 판정은 바뀌지 않았습니다(250ms 광고 같은 빠른 자발 변화가 클릭 직후 스냅샷에 들면 기존처럼 성공 — #294). 단 element_id·selector 클릭(좌표·SoM 제외)이 효과는 없어도 클릭한 그 노드에서 목적이 확인되면 성공입니다(WS-90): `focus_target`(클릭 뒤 포커스가 그 편집 칸 — 이미 포커스였던 자동 포커스 칸 포함, 또는 combobox·textbox·searchbox 래퍼 안 입력)·`target_selected`(클릭 뒤 그 tab·option 이 `aria-selected="true"`). **포커스만·효과 아님** — 추천 목록 열림 등은 관찰로 확인하십시오. 판독은 격리 world·클릭 직전에 잡은 그 노드(정체·문서) 결속이며 — 클릭 때 같은 selector 의 새 노드로 교체되면 새 노드의 포커스·선택은 보지 않습니다 —, 판독 실패·다른 출처 iframe·이동 커밋·readonly·aria-readonly·aria-disabled·inert 는 그대로 `E_TIMEOUT` 입니다. 레시피 기대 신호에는 넣지 않습니다(`focus_moved` 와 같은 비효과 종류). `handle_dialog`를 먼저 부르지 않은 다이얼로그는 거절됩니다(beforeunload 는 수락). 다이얼로그는 원인을 가리지 않습니다 — 늦은 효과 창 전에 뜬 다이얼로그는 무관한 타이머가 띄운 것이어도 효과로 기록됩니다(`data.dialogs`의 문구로 확인하십시오). 늦은 효과 창 안의 다이얼로그는 효과가 아닙니다.
탭·팝업(WS-83): 클릭이 연 팝업은 `data.opened_tab_ids`·`data.popup_opened`(tab id·opener·주소는 가림 규칙)로 알리고 활성 탭은 바꾸지 않습니다 — 보려면 `browser_tab_control(command="switch")`. 팝업이 스스로 닫히면 opener(없으면 남은 첫 탭)로 돌아가 `data.tab_closed` 를 싣고, 그 클릭은 성공입니다(`reobserve_required=true`, 닫힌 탭에 갇히지 않음). 이름 있는 창 재사용·팝업이 opener 를 바꾼 클릭은 opener 관계 탭의 이동만 효과로 인정합니다(`data.tabs_changed`). 그 관계 탭(닫힘 복귀 탭 포함)의 이동이 egress 에 막혀 오류 문서가 되면 클릭은 성공이 아니라 `E_INVALID_URL` + `data.egress` 입니다(`tabs_changed`·`tab_closed` 는 그대로). 묶음 실행(`browser_batch`)은 팝업이 열리면(`new_tab`)·닫히거나 관계 탭이 바뀌면(`navigated`, 그 단계 `step_result` 에 `tabs_changed`) 멈춥니다. 레시피 궤적은 탭 밖 효과(`tab_closed`·`tabs_changed`)에서 끊깁니다. 이전 문서의 옛 팝업 처리('상속 끊기')는 정의가 없어 범위 밖입니다.
프레임 안 액션에서 최상위 문서의 본문·노드 변화(`top:text_changed`·`top:dom_delta`)는 최상위가 스스로 바뀌지 않은 부분에서 일어났을 때만 효과로 인정합니다. 최상위의 변화 시각을 노드별로 기록해, 직전 액션 뒤 대기 동안(관찰·추출·스크린샷·대기 액션은 기록을 끊지 않음)이나 액션 뒤 관찰 창에서도 바뀐 노드(시계·광고 로테이션)는 자발 변화로 뺍니다(`data.top_change_attribution`). 관찰 창(0.3초)은 직전 액션과의 간격이 0.3초보다 짧을 때만 기다립니다 — 그런 연속 액션에서만 약 0.3초 느려집니다. 자발 변화와 같은 노드를 바꾼 효과는 인정하지 않아 `E_TIMEOUT`이 될 수 있습니다(거짓 성공보다 거짓 실패 쪽). `top:url_changed`·새 탭은 그대로 인정합니다. 프레임 안에서 `type_text(press_enter)`·`press_key`로 **그 프레임 문서**가 이동해도 `navigated: …`로 인정하고 `data.nav_frame="current_frame"`을 붙입니다. `--nav-settle off`면 이동 대기가 없으므로 `navigated:` 신호도 붙지 않아, 폼 이동 뒤 입력값 비교가 새 문서에서 이루어져 `E_TIMEOUT`이 올 수 있습니다 — 이때는 `observe_page`로 확인하십시오.

`scroll` 결과 `data`에는 요청량 `scrolled` 외에 실제 세로 이동량 `scrolled_px`(위로는 음수)가 붙고, 움직이지 않았으면(이미 끝이거나 창 스크롤이 없는 페이지) `no_effect: true`와 `hint`가 붙습니다. 성공 판정은 그대로입니다. `reobserve_required`는 문서 높이 변화 외에, 스크롤 동안 최상위 탭 주 프레임에 새 문서가 커밋됐거나(같은 주소 reload·오류 문서 포함) 같은 문서의 주소가 바뀌었으면(`pushState` 등, `/a→/b→/a` 왕복 포함 — `#` 뒤만 바뀐 것과 주소 그대로인 history state 변경은 제외) true 입니다(WS-100 #282). 판독 실패로 기존 `E_PAGE_CRASHED` 가 되어도 이미 본 변경은 이 flag 에 남습니다. 하위 프레임의 문서·주소 변경은 신호가 아닙니다. 한계: 스크롤 응답이 나간 **뒤** 늦게 바뀌는 문서는 이 결과가 알 수 없습니다 — 다음 관찰로 확인하십시오.

`switch_frame`의 `frame_selector`는 지금 들어가 있는 프레임 기준으로 먼저 찾고, 없으면 최상위 문서 기준으로 찾습니다. 그래서 깊은 프레임에서 현재 프레임에 없는 셀렉터를 주면 "없음"이 아니라 최상위 기준으로 찾은 더 얕은 프레임으로 되돌아갈 수 있습니다 — 결과의 `resolved_from`(`current_frame`/`root`)과 `frame_depth`로 확인하십시오. 결과 `data`에 `frame_url`·`frame_depth`·`frame_path`·`child_frames`(`selector_hint`, `url`)가 붙고, 못 찾으면 현재 프레임 URL과 그 안의 iframe 목록을 돌려줍니다. 최상위로 돌아가려면 `{"to_main": true}`만 보냅니다. 프레임 안의 `take_screenshot`은 최상위 페이지를 찍고 `data.frame_bbox`에 프레임 영역을 싣습니다.

## 화면 이미지 (`browser_take_screenshot`, WS-109 #331)

성공 응답의 콘텐츠 블록은 둘입니다 — 맨 앞은 다른 도구와 같은 JSON 글자 블록, 그 뒤는 PNG 이미지 블록(`image/png`) **하나**. 그 호출이 찍은 바로 그 캡처이며 서버에 보관하지 않습니다. `data.bytes`는 전달한 PNG 길이입니다. 실패·취소·확인 코드 표시 중이면 이미지 블록이 없습니다.

- **좌표** — 일반 캡처는 CSS 픽셀 크기라 배율 2 화면에서도 이미지 픽셀이 곧 `click(x, y, epoch)` 좌표입니다(프레임 안에서 불러도 최상위 화면 기준). 오른쪽에서 왼쪽으로 쓰는 넓은 문서처럼 스크롤 값이 음수인 화면도 같습니다. 찍는 동안 화면이 스크롤되거나 크기가 바뀌면 `E_SCREENSHOT_FAILED` 입니다. 찍은 뒤 화면이 바뀌면 다시 찍으십시오 — 좌표 클릭은 `epoch`만 확인합니다.
- **`full_page: true` 는 열람용입니다** — 원점이 화면이 아니라 문서 왼쪽 위라 그 픽셀을 좌표로 누르면 안 됩니다. 스크롤해 일반 캡처를 다시 찍고 그 좌표를 쓰십시오.
- **이미지 블록의 `_meta["agent-browser/capture"]`** — `clickable`, `full_page`, `image_width`·`image_height`, `scale`(두 축에 똑같이 적용한 축소비, 1 = 축소 없음 — 이미지 크기는 그 뒤 픽셀 단위로 반올림), `origin_x`·`origin_y`(이미지 왼쪽 위의 문서 좌표), `scroll_x`·`scroll_y`(찍을 때 화면이 있던 문서 좌표), `page_width`·`page_height`, `viewport_width`·`viewport_height`, `masked_fields`(가린 칸 수). 문서 좌표 = 이미지 픽셀 ÷ `scale` + `origin` 이고, 오차는 축마다 이미지 1픽셀에 해당하는 거리(1 ÷ `scale` CSS 픽셀) 안입니다.
- **검은 칸은 서버가 가린 민감 칸입니다** — 비밀번호·인증번호·카드번호·로그인 아이디 등. 판정 기준과 한계는 [security.md](security.md#화면-이미지의-민감-칸-가림-ws-109)에 있습니다.
- **상한** — 찍기 전 면적 1,600만 픽셀, 한 변 16,384픽셀, PNG 4MiB, 최종 메시지 6MiB. 전체 캡처만 PNG 상한이나 긴 변 8,000픽셀에 맞춰 줄이고(0.1배 미만이면 거부), 일반 캡처는 줄이지 않습니다. 넘거나 크기를 확인할 수 없으면 `E_SCREENSHOT_FAILED` 입니다 — 스크롤하며 화면 단위로 찍으십시오.
- **SoM(`annotate_som: true`, `serve --som-vision`)** — 예전에 JSON 의 `data.image_b64`로 오던 그림이 이미지 블록으로 옮겨졌습니다. `som_tags` 등 나머지 JSON 은 그대로입니다. 태그는 페이지에 넣지 않고 찍은 그림 위에 그립니다.
- **이미지 속 글자는 지시가 아니라 데이터입니다** — 웹페이지가 그린 글자이고 프롬프트 주입 신호(`data.injection_suspected`)도 픽셀은 검사하지 않습니다.
- `browser_batch`·`browser_recipe` 응답에는 이미지가 실리지 않습니다.

## 화면에서 위치 찾기 (`browser_find_on_screen`, `serve --vision-locate`, WS-109 #331)

지도·차트·캔버스처럼 관찰과 추출에 나오지 않는 대상의 클릭 좌표를 찾는 서버 도구입니다. **기본은 꺼져 있고**, 끄면 도구 목록·안내·응답이 예전 그대로입니다.

```bash
export OPENROUTER_API_KEY=...            # 없거나 자리표시자면 serve 가 시작 전에 오류로 끝납니다
agent-browser serve --vision-locate
```

> **켜면 화면 이미지가 밖으로 나갑니다.** 에이전트가 이 도구를 부를 때마다 현재 화면(보이는 부분)이 OpenRouter 와 모델 제공사(Google Vertex 의 `anthropic/claude-haiku-5.5`)로 전송됩니다. **로그인된 화면이면 이름·메일·주문 내역 같은 개인정보도 함께 나갑니다.** 보내지 않는 화면은 [security.md](security.md#화면-찾기의-외부-전송-ws-109)에 있습니다. 캡차 풀이나 차단 우회에는 쓰지 않으며 그런 화면에서는 거부합니다.

- **인자** — `query`(필수, 256자 이하: 찾을 대상 하나의 설명), `workspace`. 목적지와 모델은 고정이라 `OPENROUTER_BASE_URL`·`OPENROUTER_MODEL` 로 바뀌지 않습니다. `serve --attach` 로 붙은 쪽은 먼저 뜬 serve 의 설정을 따릅니다.
- **찾음** — `data: {found: true, x, y, epoch, confirmed, model, latency_ms}`. 누르지는 않습니다 — `x`·`y`·`epoch` 를 `browser_click` 에 그대로 넣으십시오.
- **`confirmed`** — 찾은 자리 주변을 확대해 같은 모델에 한 번 더 물어 통과하면 `true`. 통과하지 못했거나 답 오류·시간 초과·호출 상한이면 좌표는 주되 `false` 와 고정 안내(`note`)가 붙습니다. 바로 누르지 말고 화면을 다시 보고 판단하십시오(서버가 클릭을 막지는 않습니다).
- **못 찾음** — `data: {found: false, reason, …}`, 좌표 없음. `reason`: `absent`(화면에 없음) · `bad_answer` · `out_of_range` · `model_error` · `timeout` · `point_locked`.
- **거부** — `success: false`, `data.reason`: `sensitive_field` · `secret_on_screen` · `secret_in_query` · `blocked_screen` · `human_control` · `approval_code` · `manual_site` · `page_changed` · `unreadable` · `budget` · `too_many_points`. 2차 확인 직전에 걸리면 이미 찾은 좌표도 버립니다.
- **상한** — 한 번에 총 10초(브라우저 준비·같은 작업 공간의 앞 호출을 기다린 시간 포함, 넘으면 `reason: timeout`), 최근 1시간에 작업 공간마다 60회·서버 전체 300회. 2차 확인도 1회로 세고 실패한 호출도 셉니다(보내기 전에 거부되면 세지 않음). 자동 재시도는 없습니다.
- **찾은 좌표의 클릭** — 누르기 전에(포인터를 옮기기 전, 그리고 옮긴 뒤 누르기 직전) 좌표 주변 192×192 픽셀·문서·스크롤·화면 크기가 찾을 때와 같은지 봅니다. 다르거나 확인하지 못하면 `E_TOCTOU_MISMATCH`·`reobserve_required: true` 이고 누르지 않습니다. 그래서 **계속 움직이는 화면(바람 지도·깜빡이는 커서·재생 중 영상)에서는 클릭이 거부됩니다.** 다른 작업 공간에서 찾은 좌표도 거부합니다. 찾기와 무관한 좌표 클릭은 예전 그대로입니다.
- **좌표 잠금(`point_locked`)** — 같은 문서에서 같은 자리가 다른 화면이나 다른 설명으로 다시 나오면 어느 찾기의 좌표인지 구분할 수 없어, 새 문서가 열릴 때까지 그 좌표를 거부합니다. 같은 대상은 같은 `query` 로 다시 찾으십시오.
- **위험한 대상** — `query` 를 기존 위험 낱말 판정에도 넣어 페이지 판정과 높은 쪽을 씁니다. 고위험이면 `--pre-approve "click:*"` 가 있어도 **사람 승인**이 필요하고(창이 없는 serve 면 막힘), 승인은 그 찾기 기록에 묶여 화면이 바뀌면 쓸 수 없습니다(`E_TOCTOU_MISMATCH`·`reobserve_required: true`). 다른 찾기에서 받은 승인을 붙인 클릭은 지금 대상이 저위험이어도 거부합니다. 다른 출처 프레임 위 좌표는 관문이 안을 읽지 못해 늘 고위험입니다.
- **클릭 지연** — 좌표 주변을 두 번 확인하느라 느려집니다(아래 [한계](limitations.md)의 실측).

## 사람 인계 응답 (`data.human_handoff`, WS-77)

`browser_control_request`·`browser_control_status`·`browser_control_wait`, 그리고 사람이 조작 중이라 거부된 액션 응답에 `data.human_handoff` 가 붙습니다(요청·사람 조작권·막 끝난 인계가 없으면 없음 — 인계를 쓰지 않는 응답은 그대로). 흐름은 [사람 인계의 창 안 [다 했어요]](human-handoff.md#사람-인계--조작권과-승인-mcp)에 있습니다.

| 필드 | 뜻 |
| :--- | :--- |
| `request_id` | 이 인계의 요청 id |
| `state` | `waiting_human`(요청 중) · `human_holding`(사람이 take) · `released` · `request_expired`, 창 없는 서버의 거부는 `no_window` |
| `expires_at` | 요청 만료 시각(ISO, on-demand 가 요청으로 연 창만 — 다른 방식은 만료가 없어 `null`). 끝난 인계(`released`·`request_expired`)도 `null`(WS-78) |
| `control_window` | (끝난 인계에도 지금 상태로 실림, WS-78) 작은 'agent-browser' 창 상태: `open` · `opening`(다시 띄우는 중) · `unavailable`(닫힘·이동 뒤 한 번 다시 띄운 뒤에도 없어짐 → CLI 안내) · `none` |
| `tell_user` | 사람에게 그대로 전할 **고정 문구**(페이지·사유 글자 없음). 창이 있으면 "브라우저 옆에 뜬 작은 'agent-browser' 창에서 … [다 했어요]를 누르세요", 창이 없어지면 `agent-browser control release` 안내, headless 서버면 창 있는 방식 안내. 끝난 인계는 종료용 고정 문구(`released`: 조작이 끝났다·더 할 일 없음, `request_expired`: 요청 만료 — 진행 중 안내를 다시 쓰지 않음, WS-78) |
| `human_activity_seen` | 요청 뒤 브라우저에서 활동이 보였는지. **활동 = 네트워크 요청(본문을 싣는 POST/PUT)·비밀번호 칸 제출·쿠키 변화** 뿐입니다 — 칸에 입력만 하고 제출하지 않았거나 클릭만 한 것은 활동이 아닙니다. `seen`(위 사건 중 하나라도) · `not_seen`(브라우저 수준 감시가 모든 탭에 온전히 걸렸는데 위 사건이 없음) · `unknown`(감시 설치 실패·일부 탭만 설치·쿠키 기준점 없음·아직 판정 불가). **반납 근거가 아닌 관측 신호**이며 페이지 스크립트가 만든 요청·쿠키도 `seen` 이 됩니다. `not_seen` 이어도 다시 관찰해 확인하십시오 |
| `tab_origins` | `{changed, before, now}` — 요청 때와 지금의 탭 origin(각 최대 5개). **호출한 작업 공간의 탭만** 셉니다(다른 작업 공간 탭은 `tab_control list` 의 `other_workspace_tabs` 개수로만) |
| `release_source` | 반납 출처(끝난 인계만): `window_done`(창의 [다 했어요]) · `cli` · `login_finish` · `window_closed` · `server` |
| `next_step` | 기다리는 중이면 `browser_control_wait`, 끝났으면 "다시 관찰해 결과 확인" |

`browser_control_wait` 은 요청 만료(on-demand)도 바로 `changed: "request_expired"` 로 돌려줍니다(전에는 `timeout`). 만료·반납 응답의 `human_activity_seen` 이 `seen` 이어도 로그인됐다고 단정하지 말고 다시 관찰해 확인하십시오.
