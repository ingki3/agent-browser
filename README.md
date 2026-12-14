# Agent Browser

> **AI 에이전트 네이티브 헤드리스 브라우징 런타임 & MCP 서버**
>
> Python 3.11+ / Playwright CDP / Model Context Protocol

에이전트가 웹을 다루려면 두 가지가 필요합니다. 페이지를 **토큰 예산 안에서 이해하는 것**, 그리고 **눌렀다고 착각하지 않는 것**입니다. 이 프로젝트는 그 두 가지를 목표로 만들었습니다.

원시 HTML 대신 접근성 트리를 정제해 상위 20개 요소만 넘기고(관찰 토큰 중앙값 13개), 모든 액션은 실행 후 DOM 상태로 성공을 검증합니다.

다른 에이전트(Claude Desktop·Claude Code 등 MCP 클라이언트)가 MCP 로 부르는 브라우저 도구입니다. 무엇을 할지는 부르는 에이전트가 판단하고, 이 도구는 페이지 조작·관찰, 차단·주입·robots 신호, 사람 인계를 맡습니다.

---

## 주요 기능

- **19종 액션 툴 + 서버 도구** — 관찰·클릭·입력·이동·탭·프레임·다운로드 등 액션과, 사람 인계·레시피·묶음 실행·YouTube 검색 서버 도구를 stdio MCP 로 노출합니다. → [MCP 클라이언트 연동](docs/mcp-integration.md)
- **관찰 → 액션 검증** — 접근성 트리를 정제한 상위 요소와 `epoch` 을 돌려주고, 오래된 `element_id` 는 `E_TOCTOU_MISMATCH` 로 거부하며(누를 수 있는 id 는 그 작업 공간의 가장 최근 관찰 응답에 실린 id 뿐 — 잘린·이전 관찰의 id 는 재관찰 요구), 성공은 실행 뒤 DOM 상태(사후조건)로 판정합니다. 입력칸·탭을 눌러 포커스·선택만 생긴 경우는 실패 대신 `focus_target`·`target_selected` 로 알리고(효과 아님 — 목록 열림 등은 관찰로 확인), Enter 뒤에는 값·자동완성 목록·문서 상태를 `data.after_enter` 로 붙입니다. → [관찰 → 액션 흐름](docs/mcp-integration.md#관찰--액션-흐름) · [Enter 뒤 상태](docs/signals.md#enter-뒤-상태-신호-dataafter_enter-ws-91-246)
- **고위험 액션 게이트** — 결제·주문·삭제·제출·업로드를 무인 모드에서 막고, `--pre-approve`·`--mode interactive`·사람 승인 코드로 엽니다. 판정은 페이지가 속일 수 없도록 격리 world 에서도 읽고, 판정한 대상과 실제로 누르는 대상을 묶습니다. 검색칸·자동완성 칸의 Enter 는 승인 없이 지나가고, 로그인·결제(POST) 폼과 비밀번호·카드번호 같은 민감 칸은 그대로 승인을 받습니다. → [고위험 액션 허용](docs/mcp-integration.md#고위험-액션-허용-serve---pre-approve---mode)
- **차단 대신 신호** — 차단·캡차(`data.challenge`), 프롬프트 주입(`data.injection_suspected`), robots.txt(`data.robots`)를 결과에 붙이고 판단은 부르는 에이전트에 맡깁니다. → [응답 신호](docs/signals.md)
- **이동 결과 신호** — networkidle 에 못 닿거나 문서가 2~3번 다시 열려도(같은 주소 새로고침·JS·meta 이동) 최종 문서가 열렸으면 부분 성공 + `load_state`(다시 열린 횟수 `documents`), 실패는 종류(`nav_failure`)와 함께 알립니다. → [이동 결과](docs/signals.md#이동-결과-신호--부분-성공실패-종류선택자-문법-오류-ws-69)
- **헤드리스 이름 재시도** — 헤드리스 이름만 막는 사이트에서 이름·Client Hints 만 바꿔 한 번 다시 열고, 그 사실을 `data.identity` 로 공개합니다. → [헤드리스 이름 재시도](docs/headless-retry.md)
- **사람 인계·로그인 유지** — 조작권(`control take/release`)·승인 코드, 필요할 때만 창(`--browser on-demand`), 영속 프로필(`--profile`), 미리 로그인(`agent-browser login`). → [사람 인계와 로그인](docs/human-handoff.md)
- **동작 캐시(레시피)** — 통과한 흐름을 자동 저장해 도구 호출 한 번으로 재생하고, 화면이 어긋나면 누르지 않고 멈춥니다. → [기능](docs/features.md#동작-캐시--레시피-browser_recipe)
- **묶음 실행** — 같은 화면에서 이어지는 여러 조작(두 달 달력의 날짜 둘 등)을 `browser_batch` 한 번으로 넘기면 단계마다 같은 관문을 지나며 차례로 하고, 위험·화면 변화·대상 불확실이면 멈춰 현재 관찰을 돌려줍니다. → [기능](docs/features.md#묶음-실행-browser_batch-ws-73)
- **도착 페이지 기억** — 사용자가 "이 페이지 기억해"라고 한 주소를 저장해 같은 출처를 관찰할 때 후보(`data.saved_pages`)로 붙입니다(자동 저장 없음). → [기능](docs/features.md#도착-페이지-기억-browser_recipe-remember_pagepagesforget_page-ws-61)
- **반복 묶음 대상 구분** — 두 달 달력의 같은 날짜·상품 행의 같은 '담기'처럼 같은 틀이 반복되면 관찰에 묶음 표제·위치(`data.repeated`)를 붙이고, 관찰 뒤 묶음(달)이 바뀐 대상은 누르지 않습니다. → [기능](docs/features.md#반복-묶음-대상-구분-datarepeated-ws-62)
- **PDF 읽기·YouTube 영상 검색** — PDF 본문을 `data.document` 로, YouTube 검색을 공식 Data API v3 로. → [기능](docs/features.md)
- **Egress 가드·출력 비밀 가림** — 검증 프록시로 사설망·메타데이터를 막고(`--allow-domain` 미지정 = open_sandbox, 빈 값 `""` = 전부 차단), 치환한 자격증명은 그 입력 칸 문서의 출처가 허용일 때만 입력하며(`--secrets` 파일의 `origins=` 행 필수, 예전 동작은 `--secrets-any-origin`), 응답 주소·문장 속 비밀 값을 `[REDACTED]` 로 가립니다. 도구가 비밀로 아는 값(주소 토큰·입력한 자격증명)은 관찰·추출 같은 페이지 내용에서도 전체 일치로 가립니다(가린 링크는 관찰의 `element_id` 로 클릭). 한계: 화면 글자를 미리 자르는 위치(이름 120·값 200·묶음 40 등)가 등록 값 중간에 걸리면 앞부분이 보일 수 있습니다(v1.18.1 과 같음). → [보안](docs/security.md)
- **직접 조작할 사이트** — 자동 조작을 막는 사이트(예: SRT 매크로 방지)를 사람이 `agent-browser manual-sites add srail.kr` 로 넣으면 그 사이트에서는 누르기·입력을 실행하지 않고 대상을 창에 표시해 사람이 직접 하게 합니다(`data.handoff.reason="manual_site"` → `browser_control_wait`). 목록은 사람만 바꿉니다. → [직접 조작할 사이트](docs/human-handoff.md#직접-조작할-사이트-agent-browser-manual-sites-ws-64)
- **우회하지 않습니다** — 캡차 자동 풀이·확인 화면 통과·IP 프록시 순환·자동화 지문 숨기기를 하지 않습니다. 막히면 사람에게 넘깁니다 — 보안 확인·차단 화면이면 결과의 `data.handoff` 가 사람 인계 절차(동의 → `browser_control_request` → `browser_control_wait` → 다시 읽기, 창 없는 serve 면 링크 직접 열기 안내)를 알려 주며 창을 자동으로 열거나 재시도하지 않습니다. → [차단 시 흐름](docs/signals.md#차단캡차-신호)

---

## 설치

### 요구 사항

- Python 3.11 이상
- [uv](https://docs.astral.sh/uv/) (권장) 또는 pip
- 디스크 약 500MB (Chromium 포함)

### 방법 1 — 개발/테스트용 (권장)

```bash
git clone https://github.com/ingki3/agent-browser.git
cd agent-browser

uv sync --extra dev              # 의존성 + 개발 도구
uv run playwright install chromium
```

브라우저 바이너리는 별도 다운로드가 필요합니다. Linux에서 시스템 라이브러리까지 함께 설치하려면 `--with-deps`를 붙이십시오(sudo 권한 필요).

### 방법 2 — 패키지로 설치

```bash
pip install git+https://github.com/ingki3/agent-browser.git
playwright install chromium
```

### 설치 확인

```bash
uv run agent-browser tools      # 방법 1
agent-browser tools             # 방법 2
```

19종 툴 목록이 출력되면 정상입니다.

> **주의**: npm에도 `agent-browser`라는 이름의 다른 패키지가 있습니다. `which agent-browser`가 `node_modules` 경로를 가리킨다면 그건 이 프로젝트가 아닙니다. 방법 1의 `uv run` 접두사를 쓰면 혼동이 없습니다.

---

## 빠른 시작

### 1. 동작 확인 (LLM 불필요, 비용 0)

브라우저 런타임만 검증합니다. 내장 Mock 사이트 25종(Tier-2 검증용 3종 포함)을 사용하므로 외부 네트워크가 필요 없습니다.

```bash
# 인지 엔진 — 요소 추출 정확도
uv run python -m harness.recall --pages 100 --top-n 20

# 액션 — 19종 전수 실행
uv run python -m harness.actions_test --tasks 40

# 자가 치유 — 셀렉터가 깨졌을 때 복구
uv run python -m harness.self_healing --tasks 60
```

각 명령은 JSON 한 줄을 출력하고 `passed: true`면 종료 코드 0입니다.

```json
{"metric": "element_recall_at_20", "value": 1.0, "threshold": 0.95, "passed": true, ...}
```

### 2. 전체 테스트

```bash
uv run pytest tests -q
```

10185개가 통과해야 합니다(8개 건너뜀, 6개 예상 실패). Chromium이 필요한 테스트가 포함되어 있습니다.

LLM 연동(`run` 명령)과 실환경 태스크 실행은 [docs/llm-agent.md](docs/llm-agent.md)를 보십시오.

---

## MCP 클라이언트 연동

19종 툴(과 사람 인계·레시피·YouTube 검색용 서버 도구)을 stdio로 노출합니다. Claude Desktop 설정 예시입니다.

```json
{
  "mcpServers": {
    "agent-browser": {
      "command": "uv",
      "args": ["run", "--directory", "/절대/경로/agent-browser",
               "agent-browser", "serve"]
    }
  }
}
```

`--directory`에는 클론한 디렉토리의 **절대 경로**를 넣으십시오. 설정 파일 위치는 다음과 같습니다.

| OS | 경로 |
| :--- | :--- |
| macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Windows | `%APPDATA%\Claude\claude_desktop_config.json` |

브라우저 방식(`--browser`)·고위험 액션 허용·관찰 → 액션 흐름 등 상세는 [docs/mcp-integration.md](docs/mcp-integration.md)에 있습니다.

**보안 옵션 (WS-103 — 기존 사용법이 바뀜)**

| 옵션 | 기본값 | 바뀐 점 · 이전 방법 |
| :--- | :--- | :--- |
| `--allow-domain D` | 미지정 = open_sandbox(공개 주소 허용) | 빈 값 `--allow-domain ""`(API `allowed_domains=[]`·`""`)은 허용 0개 = 전부 차단. 미지정·API 생략/`None` 만 open_sandbox |
| `--secrets PATH` | 없음 | 파일에 `origins=https://로그인.사이트` 한 행이 **필수** — 그 출처의 입력 칸 문서에만 입력. 없으면 시작 오류(종료 코드 2) |
| `--secrets-any-origin` | 끔 | 예전처럼 출처 제한 없이 입력(명시 opt-in, `origins=` 행과 함께 못 씀) |

설정은 주 서버(`serve`)가 시작할 때 읽습니다 — 바꾸면 주 서버를 다시 띄우십시오. `--attach` 로 붙는 serve 는 주 서버의 설정을 씁니다. 도메인 레코드(`credentials.yaml`)의 기본 입력 출처는 https 443 + 하위 도메인이고 다른 포트·http 는 레코드에 `origins:` 로 적습니다. 상세: [docs/security.md](docs/security.md#자격증명-다루기).

**응답 옵션 (WS-104 #313 — 기본 꺼짐)**

| 옵션 | 기본값 | 내용 |
| :--- | :--- | :--- |
| `--observe-delta` | 끔 | element_id 로 성공한 `click`·`check_box`·`select_option`(승인·제출·민감이 아닌 것만) 응답에 직전 관찰 대비 증분(`data.observation_delta`: `added`·`changed`·`removed`·`retained_ids`, 또는 `unchanged: true`)을 싣습니다. 새 id 는 다시 관찰하지 않고 바로 누를 수 있습니다. 주소·문서가 바뀌었거나 변화가 크면 싣지 않고 `reobserve_required=true`. 제출·폼/shadow 구조 변화는 입력 직전부터 후보 관찰 완료까지 판정하며(그 뒤 응답 직전 페이지 자체 동작은 관찰 결과가 낡는 것과 같은 한계), 확정 직전에 한 번 더 확인합니다. 꺼져 있으면 응답이 이전과 바이트까지 같습니다. 봇 적용은 별도 결정. 상세: [docs/mcp-integration.md](docs/mcp-integration.md#증분-관찰-serve---observe-delta-ws-104-313) |

---

## 검증 요약

수치는 전부 실제 실행 결과이며 CI의 릴리스 게이트에서 독립 재현됩니다 — Element Recall@20 1.0, 액션 성공률 1.0, 자가 치유율 1.0, 스텝 지연 p50 72ms(Mock 기준). 표 전체·2026-09-23 정정·실환경 태스크 완수율은 [무엇을 검증했는가](docs/development.md#무엇을-검증했는가)에 있습니다.

---

## 문서

| 문서 | 내용 |
| :--- | :--- |
| [docs/README.md](docs/README.md) | 문서 목차 |
| [docs/mcp-integration.md](docs/mcp-integration.md) | MCP 연동 상세 — `serve --browser`·`--nav-settle`·`--pre-approve`/`--mode`, 관찰 → 액션 흐름, 응답 형식 |
| [docs/signals.md](docs/signals.md) | 차단·캡차, 이동 결과(부분 성공·실패 종류), Enter 뒤 상태(`after_enter`), 프롬프트 주입, robots.txt 신호 |
| [docs/headless-retry.md](docs/headless-retry.md) | 헤드리스 이름 재시도, `data.identity`·`retry_skipped`·`cookie_change`, 쿠키 장부(WS-47·WS-52) |
| [docs/features.md](docs/features.md) | PDF 읽기, YouTube 영상 검색, 동작 캐시(레시피), 묶음 실행, 도착 페이지 기억 |
| [docs/human-handoff.md](docs/human-handoff.md) | 미리 로그인, 사람 인계(조작권·승인), 직접 조작할 사이트(`manual-sites`), 로그인 유지(`--profile`), 필요할 때만 창(`on-demand`) |
| [docs/llm-agent.md](docs/llm-agent.md) | 내장 LLM 에이전트(`run`)·실환경 태스크 실행 |
| [docs/security.md](docs/security.md) | 안전장치(예산·Egress·주입·출력 비밀 가림·세션 암호화), 로그인 세션과 자격증명 |
| [docs/architecture.md](docs/architecture.md) | 소스 구조 |
| [docs/troubleshooting.md](docs/troubleshooting.md) | 문제 해결 |
| [docs/limitations.md](docs/limitations.md) | 알려진 한계 |
| [docs/development.md](docs/development.md) | 개발 참여, 무엇을 검증했는가 |

---

## 라이선스

Apache-2.0
