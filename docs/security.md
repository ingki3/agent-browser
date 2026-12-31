# 보안 — 안전장치와 자격증명

[← 문서 목차](README.md)

## 안전장치

**예산 강제 차단** — 태스크당 $0.75 / 100,000토큰 / 30스텝 중 하나라도 넘으면 호출 자체를 막습니다. 경고가 아니라 차단이며, 응답을 받고 확인하면 이미 과금된 뒤라 호출 **전에** 검사합니다.

**Egress 차단** — allowlist 밖 도메인으로의 요청을 막습니다(`--allow-domain` 미지정이면 공개 주소는 모두 허용 — open_sandbox. WS-103: 빈 값 `--allow-domain ""`·서버 API 의 `allowed_domains=[]`·`()`·`""`·공백·쉼표뿐인 값은 **허용 0개 = 전부 차단**(strict, 루프백 `localhost`·`127.0.0.1` 포함)이고, open_sandbox 는 CLI 미지정과 API 생략·`None` 뿐입니다. 문자열 하나는 항목 하나입니다(`allowed_domains="a.test"` = `("a.test",)`). `serve`·`run` 모두 같은 정책이며, 브라우저는 127.0.0.1 무작위 포트의 **검증 프록시**로만 나갑니다. 프록시가 요청마다(리다이렉트 매 홉, 서비스워커, WebSocket 포함) 호스트를 판정하고, 도메인은 해석된 IP **전부**를 검사한 뒤 검사한 그 IP 로만 접속합니다(DNS 재바인딩 방지). HTTPS 는 `CONNECT` 터널만 하고 TLS 를 열어 보지 않습니다.

| 대역 | 기본 | 여는 옵션 |
| :--- | :--- | :--- |
| 루프백 `127/8`·`::1`·`localhost`·`*.localhost` | 허용(로컬 Mock·개발 서버) | `--block-loopback` 으로 차단 |
| 사설 `10/8`·`172.16/12`·`192.168/16`, 링크로컬 `169.254/16`·`fe80::/10`, CGNAT `100.64/10`, IPv6 ULA `fc00::/7`, 그 밖의 비공개 대역 | 차단 | `--allow-private-network`(로컬 NAS·사내망) |
| 클라우드 메타데이터(`169.254.169.254`, `fd00:ec2::254`, `metadata.google.internal`), `0.0.0.0`·`::`, 멀티캐스트·예약 대역 | 항상 차단 | 없음 |

IPv4-mapped IPv6(`[::ffff:192.168.1.1]`)·정수(`3232235777`)·16진(`0xc0.0xa8.1.1`)·8진·축약(`192.168.257`) 표기는 브라우저와 같은 규칙으로 정규화해 판정하고, 숫자로 끝나는데 해석할 수 없는 호스트는 막습니다. 도메인 해석 결과는 최대 30초 캐시하며, 해석이 실패하면 막지 않고 기록만 합니다(브라우저도 같은 이름을 찾지 못합니다). Chromium 은 `--disable-quic`(HTTP/3 끔)과 `--force-webrtc-ip-handling-policy=disable_non_proxied_udp`(프록시 밖 WebRTC UDP 끔)로 띄웁니다 — 영상 통화 같은 P2P WebRTC 는 동작하지 않습니다. 프록시가 죽으면 브라우저는 직접 접속으로 빠지지 않고 실패합니다.

차단된 문서 이동은 MCP 결과 `data.egress` 에 `{"code": "egress_blocked", "host", "category", "reason", "open_with"}` 로 알립니다(`navigate` 는 `success: false`, `E_INVALID_URL`). `open_with` 는 운영자 옵션 이름이며, 메타데이터처럼 열 수 없는 대역은 `null` 입니다. 허용된 목적지라도 프록시가 닿지 못하면(이름 해석 실패·접속 실패) 프록시 없이와 같이 이동 실패로 알립니다(`navigate` 는 `success: false`, `E_NAVIGATE_TIMEOUT`, `data.egress={"code": "resolve_failed"|"connect_failed", "host"}`). 사이트가 실제로 돌려준 502 는 그대로 이동 성공입니다(`data.last_http_status`). 차단 기록·로그의 URL 은 스킴·호스트·포트·경로까지만 남깁니다(쿼리·조각·사용자정보 제외). 문서가 뜬 뒤 스크립트(`location.href=…`)나 0초 meta refresh 로 비허용 호스트에 가다 막힌 이동도 HTTP 리다이렉트 차단과 같이 `E_INVALID_URL` + `data.egress`(`nav_failure.kind="blocked"`)입니다(WS-83 #138). 차단 이유는 **그 호출의 탭**(호출 전·후 탭, 이 호출이 연 팝업, 이 호출이 이동시킨 opener 관계 탭)의 기록만 붙습니다 — 같은 작업 공간의 다른 탭이 막힌 기록은 내 이동 오류가 아닙니다. 클릭이 연 새 창의 첫 문서가 막히면(새 탭 첫 요청은 탭을 알 수 없어 귀속 불가 기록) 그 창이 오류 문서이고 막힌 호스트가 클릭한 링크 호스트와 같을 때만 그 클릭에 `data.egress` 를 답니다(성공 유지). 0초 meta refresh 판정은 성공한 navigate 마다 격리 world 에서 그 태그를 한 번 읽고, 있을 때만 그 요청 결과를 최대 0.3초 기다립니다.

**남은 한계.** ① 검증 프록시는 자격을 요구하지 않는 127.0.0.1 무작위 포트입니다(모든 브라우저 모드 공통, WS-47 R3 — 브라우저에 프록시 자격을 주면 Playwright 가 그 자격을 사이트의 401 에도 보냈습니다, 실측). 같은 컴퓨터의 다른 프로세스가 포트를 찾으면 쓸 수 있으나 가드가 허용한 목적지로만 중계됩니다(접속한 프로세스 확인은 후속 과제). 설치된 Chrome 은 WebRTC 플래그를 무시해(Chrome 154 실측) 전용 프로필의 `webrtc.ip_handling_policy` 설정으로도 겁니다. 우리가 띄우지 않은(이미 떠 있는) Chrome 에 붙는 경로는 Egress 정책 밖입니다(`serve`·`run` 에는 그런 경로가 없습니다). ② 프록시는 해석한 IP 로 접속하므로 같은 IP 안의 가상 호스트는 구분하지 않습니다(HTTPS SNI·Host 는 브라우저가 보낸 그대로). ③ 하위 요청(이미지·비콘 등) 차단은 `data.egress` 에 싣지 않습니다(문서 이동만). ④ `session login`(사람이 직접 로그인하는 창)에는 Egress 정책을 걸지 않습니다. ⑤ 루프백은 포트와 무관하게 허용됩니다 — SSH 등 같은 컴퓨터의 로컬 서비스로도 터널이 열릴 수 있습니다. 막으려면 `--block-loopback` 을 쓰십시오.

**프롬프트 주입 신호** — `run`(내장 LLM 루프)은 웹 텍스트를 신뢰 경계 블록에 넣어 지시로 읽지 않게 합니다. `serve`(MCP)는 결과의 웹 유래 텍스트에 지시형 문구가 있으면 `data.injection_suspected` 신호를 붙입니다 — 차단이 아니라 신호이며 정규식 기반이라 우회될 수 있습니다([프롬프트 주입 신호](signals.md#프롬프트-주입-신호-datainjection_suspected)). 제품 경로(MCP 결과) 측정 탐지율 1.0, 오탐률 0.0(Mock 표본 기준).

**응답 주소의 비밀 값 가리기** — `serve`(MCP)가 돌려주는 주소 칸(`current_url`·`url`·`*_url`·`data.window.tabs[].url` — 스킴과 무관, `about:blank#…`·상대 주소 포함)과 자유 문장(오류 문구·robots 규칙·서버 stderr·로그 줄) 안의 주소는 쿼리·조각의 비밀 값을 `[REDACTED]` 로 가립니다 — 키 이름이 비밀 계열(token·session·code·sig·key 등, 퍼센트 디코딩 → Unicode NFKC → casefold 로 판정해 대소문자·퍼센트 인코딩·전각 `ｔｏｋｅｎ`·long-s `ſeſſion` 무시, 짧은 낱말은 낱말 단위 판정. 정렬·국가·우편·상태·언어·통화·상품 분류 같은 비밀 아닌 복합어 키 — `sortKey`·`country_code`·`productCode`·`statusCode` 등, 대소문자·`_`·`-` 를 무시한 정확 일치 허용 목록 — 는 키로는 가리지 않고 값 판정·레지스트리만 받으며, `promoCode`·`couponCode`·`token_type`·`code` 와 커서·페이지 토큰 키 `pagekey`·`cursorKey`·`next_key`·`pageToken` 등은 어떤 철자든 계속 가립니다 — WS-55)이거나 값이 JWT·24자 이상 무작위 문자열일 때만, 파라미터 구분자는 `&`·`;`이고 경로 matrix 매개변수(`/p;jsessionid=…;v=2` — 세그먼트마다)도 같은 판정·등록을 받으며(WS-55 R1), 사용자정보(`user:pass@`)는 뺍니다. 자유 문장(페이지 제목 포함)은 세 겹입니다 — ① **도구가 본 주소의 비밀 값은 어디서든 가립니다**: 이동 대상·리다이렉트 체인·main-frame 이동(같은 문서 안 이동 포함)·팝업·새 탭·다운로드 대상·응답의 주소 칸·복원한 탭·레시피 파일의 단계 주소에서 위 규칙으로 가린 바로 그 값과 주소 밖에서 도구가 비밀로 아는 값(`type_text` 의 SecretStore·자격증명 해석 값, 그 입력 액션 동안(clear·포커스 전·clear 후·입력 후) 한 번이라도 비밀번호 칸이던 입력칸에 친 값 — 첫 판정은 clear 전이라 clear 의 input 이벤트로 페이지가 type 을 바꾸거나 칸을 교체해도 유지(WS-55 R2), 로그인 칸에 채운 아이디·비밀번호 — WS-55 R1. 일반 칸에 에이전트가 친 검색어는 등록하지 않습니다)을 프로세스 메모리 안 레지스트리(디스크·로그·응답에 쓰지 않음, 값 256개·글자 16Mi 자 LRU — 값 단위로 통째로 잊고 살아 있는 값은 모든 표현을 가집니다. 값 하나의 표현 합이 16Mi 자를 넘으면 그 값만 남깁니다. 긴 값도 그대로 보관)에 기록해, 문장·로그·주소 칸 어디에 나와도 정해진 **표현 집합**(원문·퍼센트 — quote/quote_plus/JS encodeURIComponent·encodeURI 상당, 16진 대문자·소문자, 이중 퍼센트 · JSON 문자열 · repr · HTML 명명/숫자 참조 · 그 조합 일부, `security.secret_registry.representations`)으로 정확 일치해 가립니다(8자 이상은 부분 일치, 4~7자는 앞뒤가 영숫자가 아닐 때만, 256자 이상 값은 잘리거나 일부가 바뀐 꼴도 원문 연속 256자 이상이 남지 않게). 글자만으로 된 4~7자 값·4자 미만·도구 어휘(`navigate`·`E_INVALID_URL` 같은 액션·오류 코드)·도구가 만든 식별자(`tab-1`·`@e3`·`@r2`·시각 폴백 `@s10`·승인/요청 id·서버 id·레시피 id `r_`+16진 8자리·자동 레시피 매개변수 이름 `text1`·`choice1`)는 등록하지 않습니다(생산자 목록은 소스의 식별자 모양 문자열 조립 전수 조사로 고정 — `tests/security/test_ws51_r6_census.py`). 주소 칸에서는 8자 이상 값의 원문·퍼센트 꼴만 쓰고(호스트는 라벨 단위, 대소문자 무시) 4~7자 값은 쓰지 않습니다(`/archive/2026/` 같은 정상 경로 보존). 응답의 제어 필드(`action`·`error_code`·`*tab_id`·`element_id`·`approval_id`·레시피 `id`·`params`·`status`·`holder`·`nav_aborted`·`nav_frame`·`resolved_from`·`captured`·`dialogs[].handled`·`dialogs[].type`·`egress.code`·`egress.category`·`robots.scope`·`gate_basis.source`·`challenge.vendor`·`healing_attempts`(전략명과 복합 코드 `text_similarity(identity_changed)`·`…(ambiguous)`)·`signals[]` 의 순수 신호 코드·시각 등)는 값이 **그 키의 실제 열거 어휘**(코드 상수·라이브러리 문서에서 도출한 `CONTROL_VOCABULARY` — 예: `holder` 는 `agent`·`human`. 목록 안 dict 의 키 경로로 정한 칸은 `CONTROL_ITEM_VOCABULARY` — `dialogs[].type` 은 Playwright Dialog.type `alert`·`confirm`·`prompt`·`beforeunload` 이고 다른 위치의 `type` 은 면제하지 않습니다. 목록 바로 아래 문자열 원소로 정한 칸은 `CONTROL_LIST_VOCABULARY` — `healing_attempts[]` 의 전략명·복합 코드, `signals[]` 의 `text_changed`·`element_attr_changed`·`navigation_started`·`top:…`·`dialog_opened:…` 같은 도구 고정 코드만이고, 같은 목록의 `url_changed: A -> B`·`focus_moved: …`·`value_applied: …`·`dom_delta: 3 -> 5` 같은 `종류: 상세` 문장은 정제합니다)나 식별자 형식일 때만 그대로 둡니다(키 목록은 소비자 표와 무관한 소스 전수 조사 — 문자열 키 칸에 리터럴 값이 실리는 모든 자리(`tests/security/test_ws51_r7_census.py`)와 다른 객체의 속성·열거형 값을 옮겨 담는 모든 자리(`tests/security/test_ws51_r8_census.py`)·목록에 문자열(복합 f-string 코드 포함)을 쌓는 모든 자리(`tests/security/test_ws51_r9_census.py` — 치유·신호 코드는 생산 코드의 원소 틀에서 도출해 소비자 어휘와 같음을 고정)를 제어·식별자·주소·자유 문장·페이지 값·응답 출구 아님 등으로 분류해 고정). 자유 문장 칸(사람이 쓴 `reason`·`message`·`detail`·`note`·`hint`·`sticky_reason` 등)은 낱말 모양 값도 가립니다(그 키의 어휘와 똑같은 값만 예외). ② **출처 모를 문장은 URL 문법 경계만**: 공백·따옴표로 나뉜 주소 덩어리에 같은 규칙을 적용하고 공백은 주소의 끝으로 봅니다 — `?token=X 다음 말` 의 '다음 말' 은 남습니다. 비밀 키 값이 비었거나 `\` 뿐인데 바로 따옴표가 오면(`token="X"`·`token=\"X\"`·JSON·repr 을 몇 겹 거친 문자열 안 주소) 같은 깊이로 이스케이프된 짝 따옴표나 줄 끝까지 길이 상한 없이 가립니다. ③ JWT 모양. **위협 모델·허용 한계**(계획 `.hermes/plans/ws51-r4-plan.md` §1): 출구는 액션 19종 응답·서버 도구 응답·서버 stderr(줄 기록·logging 의 메시지/args/extra(중첩·키 포함)/traceback/stack·`sys`/`threading` excepthook)·MCP SDK 예외 문구입니다. 범위 밖 — 자식 프로세스(Chromium·드라이버) stderr, 화면 캡처 픽셀, 훅 설치 전 로그, 디스크용 파일(레시피 — `control.json`·ack 의 사유는 WS-78 부터 가린 투영본, [human-handoff.md](human-handoff.md)), switch_frame 전 하위 프레임 이동·XHR/fetch·POST 본문·Set-Cookie·서버 재시작 전에 본 값, 대소문자 섞인 16진·base64·`\u00XX` 전수·NFC/NFD 차이·말줄임(`abcd…wxyz`). 허용 한계 — 도구가 어떤 주소에서도 본 적 없는 비밀이 출처 모를 문장에만 공백 뒤로 이어지는 꼴(`/a?token=prefix X` 의 X, 페이지가 쓴 내용), 4~7자 순수 알파벳 값, 4~7자 값의 영숫자 인접, 상한을 넘어 잊힌 옛 값, 서로 다른 등록 값이 겹쳐 남는 일부 조각, 레지스트리가 프로세스 전역이라 탭 A 의 값이 탭 B 에서도 가려지는 것(의도), **호스트 라벨 부분 일치**(`xx<V>yy.example.com` — 라벨 전체가 V 일 때만 가림, 정상 도메인 보호), 제어 키의 값이 그 키의 열거 어휘와 똑같은 등록 값, **제어 어휘 누락**(등록 값이 도구 내부 코드 낱말과 똑같을 때만 그 코드가 `[REDACTED]` 로 바뀌는 종류 — 누출이 아니며 예: `종류: 상세` 신호의 종류 접두 `dom_delta` 는 문장째 정제. 새로 찾는 것은 후속 과제 NB 로 처리). 표현 합이 수십만 자를 넘는 거대 값은 그 값 하나가 메모리를 차지합니다(77만 자 값 → 표현 약 6,800만 자, 등록 약 1.3초) — 공격 페이지의 자가 부하입니다. **페이지 내용 경로**(`extract` 의 `data.items`·관찰 `data.observation.elements`·`axtree_summary`·`data.repeated`)는 아래 '아는 비밀은 내용에서도 가림' 규칙만 받습니다(WS-75). `?`·`#` 없는 `token=X` 대입식, 등호 없는 짧은 값, 상대 주소를 담은 `next=`, `?`·`#`·`://` 없는 상대 주소 문장의 경로 matrix(`/p;token=X` 단독), 터키어 `ı`·`İ` 처럼 casefold 동치가 아닌 키도 범위 밖입니다. 검색어·날짜·쪽 번호 같은 값은 그대로이고, 페이지 **내용**인 `extract` 항목(`data.items`)·관찰 요소(`data.observation.elements`·`axtree_summary`)·반복 묶음(`data.repeated`)은 도구가 비밀로 아는 값만 가리고 나머지는 원문입니다(아래). 규칙 기반이라 이 규칙에 맞지 않는 비밀(평범한 키 이름의 짧은 값 등)은 가려지지 않습니다. 처리는 입력 길이에 선형입니다(실 observe+응답 1MiB 제목, 5회 중앙값: 조밀한 `a…` 등록 값 8개 0.04초, 4자 값 256개 조밀 일치 0.12초. 함수 단위 1MiB 최악 — 특수 문자 값 256개 0.35초, 4~7자 경계 실패 조밀 0.32초, 64KiB 값 16개 블록 조회 0.24초). 로그는 포맷 **전에** 인자·`extra` 를 같은 모양으로 정제하고(문자열·dict 키·중첩·`extra` 속성 이름. 숫자(int·float·Decimal·IntEnum 등)는 가려질 때만 표지 문자열이 되고 가려지지 않은 숫자는 그대로라 `%d`·`%5.2f`·`%x` 출력이 같으며, 가려진 숫자 자리의 숫자 지정자는 `%s` 로 바꿔 형식 오류 없이 표지. bytes·datetime·UUID·Enum·객체는 str/repr 을 가리는 래퍼 — 가려지면 숫자로 바뀌지 않음. 표준·JSON 형 Formatter 가 extra 를 찍어도 원문 0. 문자열 `extra` 속성 이름은 바꾸지 않아 기존 Formatter 의 `%(name)s`·`{name}`·`${name}` 조회가 그대로 동작하고, 숫자·bytes 같은 비문자열 이름은 중첩 dict 키와 같은 규칙으로 가린 이름이 됩니다) 완성된 메시지를 한 번 더 가리고, handler 가 내보내는 최종 줄(속성 이름을 찍는 JSON 형 Formatter 포함)과 `Handler.handleError` 진단(Formatter 오류·emit 예외 traceback)에서도 등록 값을 가리며, 겹쳐 설치돼도 마지막 설치가 끝날 때까지 유지됩니다. 도구 처리 중 예외는 고정 문구 + 가린 예외 문구로 바꿔 MCP 오류로 보냅니다. 서버 안(탭 복원·창 전환·레시피 재생)은 원문 주소를 쓰고, 가린 주소를 `navigate`·`tab_control create` 에 넘기면 이동하지 않고 `E_INVALID_URL` 입니다(reload·go_back·탭 전환이나 링크 재추출 안내).

**아는 비밀은 내용에서도 가림 (WS-75, #199)** — 도구가 비밀로 **아는** 값(위 레지스트리 값)은 페이지 내용 경로(`data.items`·`data.observation.elements`·`axtree_summary`·`data.repeated`, `browser_batch` 응답의 관찰 포함)에서도 `[REDACTED]` 로 가립니다. 대상은 페이지 글자 칸(이름·값·본문·속성 값·묶음 표제)뿐이고 `element_id`·`role`·좌표 같은 구조 칸은 그대로이며, 그 밖의 페이지 글자(도구가 모르는 값·PII·`password=…` 같은 페이지 고유 글자)는 원문입니다(패턴 가림 없음). 값마다 출처 등급을 기억해 내용 경로 가림을 고릅니다 — 자격증명(SecretStore 해석 값·민감칸 입력·로그인 아이디·비밀번호·주소 `user:pass@`·`password`·`passwd`·`pwd`·`otp`·`passcode`·`otpcode` 계열 키의 값)은 4~7자 경계 규칙까지(6자리 OTP·짧은 PIN), 그 밖의 주소 비밀은 8자 이상만(`?key=2024` 를 본 뒤에도 본문 `2024-10` 은 원문), 비밀 키가 아닌 키 아래 순수 16진(`?id=<ObjectId>`)은 내용 경로에서 원문입니다(주소 칸·자유 문장은 예전대로 가림). 가림은 등록 값 **전체 일치**만입니다(앞부분·끝 조각은 보지 않음 — `Order # 2026` 같은 일반 글자는 원문, 레시피도 저장). **한계**: 화면 글자를 미리 자르는 위치(이름 120·값 200·묶음 40 등)가 등록 값 중간에 걸리면 앞부분이 보일 수 있습니다(v1.18.1 과 같음). 응답 크기 자르기는 가린 글자 위에서 하고(`text_chars` 는 가린 글자 길이), 크기 상한은 그대로 지킵니다. 결과: 가려진 `extract` href 는 `navigate` 로 따라갈 수 없으니(`E_INVALID_URL`) 관찰에서 같은 링크를 찾아 `element_id` 로 `click` 하세요. 로그인 아이디도 등록되므로 '환영합니다, 아이디' 같은 페이지 글자의 아이디도 가려집니다. `browser_batch` 의 대상 이름·`group` 은 응답에 보인 가린 글자로 맞춥니다(원문 이름은 맞지 않음; 가린 결과가 같은 두 대상은 `target_ambiguous`, 묶음 중 새 값 등록으로 이름이 달라지면 `target_not_found` 로 멈춤). 등록 값이 든 대상 이름·인자의 단계는 레시피로 저장하지 않습니다. 남는 한계 — 비밀 키가 아닌 키의 순수 16진 값(OAuth `?state=<32hex>` 등)은 본문에서 원문, 자격증명 낱말을 낱말 단위로 보므로 `?otp_ttl=3600` 같은 키를 본 뒤 본문의 `3600` 이 가려질 수 있음(과잉 가림), `agent-browser run --out` 의 `final_page_text`·`run` 모드 LLM 프롬프트는 원문(고정 파일), 이미 저장된 레시피·서버 재시작 뒤 잊은 값은 범위 밖, 내용 경로가 아닌 칸(`data.page_data` 등)에서 perception 이 자른 조각도 범위 밖입니다.

**구분자 변형 번호·계좌번호는 가리지 않음 (WS-107, #307)** — 공유 개인정보 가림은 기존 형식 밖의 구분자(`/`·`.`·en dash·전각 하이픈·공백과 기호 혼용)를 쓴 번호나 계좌번호를 별도로 탐지하지 않습니다. 확장 시험에서 날짜·시각·버전·소수를 잘못 가리고 실제 번호도 놓쳤습니다. MCP 페이지 본문에는 일반 개인정보 패턴을 적용하지 않으며, 도구가 아는 비밀은 위 WS-75 등록 조건에 따라 전체 값이 일치할 때 가립니다.

**키로 친 비밀번호 (WS-78, #142)** — `press_key` 로 한 글자씩(또는 `Control+V` 붙여넣기·Backspace) 비밀번호 칸에 친 값도 등록합니다. 키 **전** 포커스 노드(같은 출처 iframe·open shadow 를 따라 내려감)가 비밀번호 칸(`input[type=password]`)인지 보고, 키 **뒤** 그 노드(Tab 으로 포커스가 옮겨도 같은 노드)의 값 전체를 자격증명 등급으로 등록합니다. 키 전·키 뒤 어느 쪽이든 민감이면 민감이고(OR), 한 번 민감이던 그 노드는 입력 이벤트로 type 이 바뀌어도 다음 키에서도 민감입니다(sticky). 누적 값을 매번 통째로 등록하고 앞서 등록한 접두는 남깁니다. 키 뒤 값을 읽지 못하면(Enter 제출로 문서가 바뀜 등) 키 전 값만 등록하고 응답 `data.sensitive_input` 에 고정 신호(`{"value_read": false, "hint": …}`, 값 없음)를 붙입니다. `browser_batch` 의 `press_key` 단계도 같은 경로입니다. 레시피: 민감 칸으로 간 `press_key` 단계는 비밀 단계라 그 구간을 끊고(자동 저장·이름·메모리 궤적에 키 글자 없음), `type_text` 의 `clear_before=false` 덧붙이기도 친 글자뿐 아니라 칸 전체 값을 등록합니다. 일반 칸의 `press_key` 는 등록하지 않고 응답도 예전 그대로입니다. **한계**: 등록 규칙(4자 미만·4~7자 순수 알파벳은 등록 안 함)대로 입력 초반 1~3자와 알파벳만인 4~7자 접두는 그 키의 응답 자체(페이지가 제목·주소에 반사한 값)에서 가려지지 않습니다. 4~7자 숫자 접두(예: `2026…`)는 자격증명 등급이라 내용 경로에서 과잉 가림이 생길 수 있습니다. 포커스가 다른 출처 iframe(OOPIF)·닫힌 shadow 안에 있으면 판정할 수 없어 등록하지 않습니다(신호 없음). 민감 판정은 페이지 main world 의 type 만 봅니다. 판정 비용(WS-78 R1): 키 전 판정은 평가 한 번(포커스 노드의 type·sticky·위치 열쇠)이고 일반 칸은 핸들을 잡지 않습니다 — 일반 칸의 키 뒤 확인(OR)은 서버의 기존 차단 판정과 겹쳐 돌며, 포커스가 키 전 그 노드(같은 위치 열쇠)일 때만 봅니다. 따라서 키 하나로 포커스가 다른 칸으로 옮겨 가면서 원래의 일반 칸이 동시에 password 로 바뀌는 경우는 그 키에서 잡지 못합니다(다음 키 전 판정이 password 를 봅니다).

**공백이 든 등록 값 (WS-78, #208)** — 공백·줄바꿈·탭이 든 등록 값은 브라우저 `innerText`·perception 이 공백을 정리하므로 관찰 요소 이름·`extract` 본문(`data.items[].text`)·반복 묶음 표제에서 공백 정리된 모양(`Q7vx\nCanary83` → `Q7vx Canary83`)으로 남을 수 있습니다(가림은 등록 값 표현의 정확 일치, v1.18.1 과 같음).

**세션 암호화** — 쿠키와 로컬스토리지를 AES-256-GCM + Argon2id로 암호화해 `0600` 권한으로 저장합니다.

헤드리스 이름 재시도의 쿠키 장부(값 지문·영속 파일·보안 경계, WS-47·WS-52)는 [headless-retry.md](headless-retry.md)에 있습니다.

---

## 로그인 세션과 자격증명

**소셜 로그인 자동화는 지원하지 않습니다** — 구글·페이스북 등의 로그인 페이지를 에이전트가 직접 조작하는 것은 **의도적으로 지원 대상이 아닙니다.** 제공자들이 헤드리스 브라우저 지문, WebDriver 플래그, 비정상 로그인 타이밍을 능동적으로 탐지해 차단하기 때문입니다. 실측에서도 구글 검색이 `/sorry/index` CAPTCHA로, 쿠팡이 403으로 막혔습니다.

우회를 시도하면 계정 잠금이나 정지로 이어질 수 있습니다. 대신 아래 방식을 쓰십시오.

```bash
# 브라우저 창이 열립니다. 직접 로그인하십시오 (2FA·CAPTCHA도 여기서).
agent-browser session login naver --url https://nid.naver.com/nidlogin.login

agent-browser session list                        # 저장된 세션 목록
agent-browser session check naver --url https://mail.naver.com   # 유효성 확인
agent-browser session remove naver                # 삭제
```

비밀번호는 **어디에도 저장되지 않습니다.** 브라우저 안에서만 쓰이고, 저장되는 것은 로그인 결과물인 쿠키/localStorage입니다. 그마저 AES-256-GCM + Argon2id로 암호화해 `0600` 권한으로 보관합니다.

패스프레이즈는 OS 키체인 → 프롬프트 → `AGENT_AUTH_KEY_CI` 순으로 해석합니다. 무인 실행하려면 키체인에 저장해두면 됩니다(`login` 마지막에 물어봅니다).

이는 Playwright의 `storageState`, Browserbase의 Contexts, Steel의 세션 영속화와 같은 접근입니다. 2FA나 매직 링크가 걸린 경우 사람의 개입이 필요하며, 이는 회피 대상이 아니라 정상적인 설계입니다.

### 자격증명 다루기

`--secrets`로 플레이스홀더 치환을 쓰면 **자격증명이 LLM 컨텍스트에 들어가지 않습니다.**

```bash
cat > secrets.env <<'EOF'
origins=https://login.example.com
X-LOGIN=myaccount
X-PASSWORD=실제비밀번호
EOF
chmod 600 secrets.env        # 0600이 아니면 기동을 거부합니다

agent-browser serve --secrets=./secrets.env
```

**입력 허용 출처 (WS-103 — 이번 판부터 필수)** — 치환한 값은 **실제 입력 칸이 속한 문서의 출처**(scheme·host·포트)가 허용일 때만 입력합니다. 주소창 주소가 아니라 그 칸의 문서로 봅니다 — iframe 이면 그 프레임, `srcdoc`·`about:blank` 는 만든 부모의 출처를 물려받고, `data:`·sandbox 문서는 불투명 출처라 거부합니다. 출처는 페이지가 손댈 수 없는 격리 world 에서 읽고, 판정한 그 칸(노드)·그 문서에만 입력합니다 — clear·글자·줄바꿈·Enter 마다 같은 칸이 같은 문서에 붙어 있고 출처가 허용인지 다시 보며, 칸이 바뀌었거나 문서가 교체됐거나 출처를 확정할 수 없으면 보내지 않습니다(승인·레시피 재생·`browser_batch` 도 같은 기준).

- `--secrets` 파일: 파일 전체에 적용하는 **소문자** 메타행 한 줄 `origins=https://one.example,https://two.example:8443`(정확한 출처 — 하위 도메인으로 넓히지 않고, 포트를 안 쓰면 https 443·http 80). 메타행은 치환 키가 아니고, 대문자 `ORIGINS=` 는 예전처럼 평범한 키입니다.
- 예전처럼 출처 제한 없이 입력하려면 `serve --secrets ./secrets.env --secrets-any-origin` 을 명시합니다(파일에 `origins=` 가 있으면 함께 쓸 수 없음).
- 출처 미지정(메타행도 opt-in 도 없음)·`origins=` 빈 값·행 중복·항목 중복·형식 오류(경로 `/`·쿼리·조각·사용자 정보·`http(s)` 아닌 scheme·끝점 `a.test.`·비 ASCII 호스트 — 국제화 도메인은 `xn--` punycode 로 적음·비표준 IPv4 `127.1`·`0x7f.0.0.1`)·opt-in 과 동시 지정이면 **서버가 열리기 전에** stderr 에 원문 없는 수정 안내를 쓰고 종료 코드 2 로 끝납니다(실행 중 조용히 거부하지 않음). 파일 없음·권한 오류는 예전 그대로입니다.
- 파이썬 API: `SecretStore(값, origins=(...))` 또는 `SecretStore(값, any_origin=True)`, `SecretStore.from_env(prefix, origins=...)`/`any_origin=True` — 둘 다 없거나 둘 다 주면 `SecretsPolicyError`.
- 도메인 레코드(`credentials.yaml`·`BoundSecrets`): `origins` 를 생략하면 **https + 포트 443** 과 그 도메인·점 경계 하위 도메인만 허용합니다(IP 도메인은 정확 일치만). 다른 포트·http 가 필요하면 그 레코드에 `origins: ["http://login.example.com:8080"]` 처럼 명시합니다(기본값을 대체하고, 각 항목은 정확한 출처이며 host 는 그 레코드 도메인 범위 안). 레코드는 도메인 최장 일치로 고르고, 출처가 맞지 않아도 부모 레코드로 대체하지 않습니다. `browser/login_flow` 의 직접 채우기도 같은 레코드 의미입니다.
- 거부: `E_ELEMENT_NOT_INTERACTABLE`·`retry_safe: false`·`data.secret_resolved: false`·고정 문구(도메인·출처·값 원문 없음). 입력 호출을 하나라도 보낸 뒤 칸·문서가 바뀌어 멈춘 경우는 미입력으로 단정하지 않고 `reobserve_required: true` 이며 자동으로 다시 보내지 않습니다. 로그인 기록 장부는 입력이 성공했을 때만 갱신합니다.
- **설정 반영 시점**: 파일은 주 서버(`serve`)가 시작할 때 한 번 읽습니다. 바꾸면 주 서버를 다시 띄우십시오. `serve --attach` 로 붙는 쪽은 먼저 뜬 **주 서버의 저장소·허용 목록**을 씁니다(붙는 쪽의 `--secrets`·`--allow-domain` 은 쓰이지 않습니다).
- 이전 방법: 기존 `secrets.env` 맨 위에 `origins=<로그인할 사이트 출처>` 한 줄을 넣거나, 당장 예전 동작이 필요하면 `--secrets-any-origin` 을 붙입니다. 도메인 레코드를 http·다른 포트 사이트(로컬 개발 서버 등)에 쓰던 경우는 그 레코드에 `origins:` 를 적습니다.

에이전트는 키 이름만 사용합니다.

```
LLM이 보내는 것    type_text(text="X-PASSWORD")
실제 입력되는 것    실제비밀번호
트레이스에 남는 것  "X-PASSWORD"
```

등록되지 않은 키는 **치환하지 않고 그대로 입력**합니다(조용한 실패 방지). 치환 여부는 `ActionResult.data.secret_resolved`로 확인할 수 있습니다.

`secrets.env`는 반드시 `.gitignore`에 넣으십시오.

**한계** — 치환된 값은 페이지 DOM에 존재하므로 이후 관찰이나 스크린샷에 노출될 수 있습니다(값을 입력한 그 칸은 이미지에서 가리지만, 페이지가 다른 곳에 다시 그린 글자는 가리지 못합니다). 이 기능이 보장하는 것은 "LLM 컨텍스트 유입 차단"뿐이며 종단 간 기밀성이 아닙니다. 볼트 연동(1Password, HashiCorp Vault)은 v1.1 대상입니다.

트레이스 기록에는 비밀번호 필드(`input[type=password]`) 입력값 마스킹이 적용되지만, **이것을 보안 경계로 여기지 마십시오.** 마스킹은 방어의 한 겹일 뿐입니다. 스크린샷 속 칸 밖의 글자, 네트워크 페이로드, DOM 스냅샷 등 다른 경로는 덮지 못합니다. 로그인이 필요한 작업에는 위의 세션 저장 방식을 권장합니다.

### 화면 찾기의 외부 전송 (WS-109)

`serve --vision-locate` 를 켜고 에이전트가 `browser_find_on_screen` 을 부르면 보이는 화면의 PNG 와 `query` 가 OpenRouter 와 모델 제공사로 나갑니다. **로그인된 사이트라는 이유로는 막지 않습니다** — 화면에 보이는 개인정보가 함께 나갈 수 있음을 알고 켜십시오.

- **보내지 않는 화면** — 비밀번호·인증번호 칸이 하나라도 있는 문서(숨은 칸, 모든 프레임, open·closed shadow root 포함) · 등록된 비밀 값이 글자·입력값·대체 글자·CSS 생성 글자나 `query` 에 있음 · 차단·캡차 화면(보이는 프레임 하나라도 — 그 프레임 문서의 HTTP 403·418·429 포함) · 로그인 창 준비·사람 조작·비밀 입력 요청·창 전환 중 · 승인 확인 코드 표시 중 · 직접 조작할 사이트 · 이 중 하나라도 확인하지 못함.
- **언제 확인하나** — 처음 확인하기 전에 모든 프레임에 변경 감시를 걸고, 1차와 2차 전송 각각에서 연결을 맺은 뒤 **요청의 첫 바이트를 쓰기 직전**에 다시 확인합니다. 인계 조회처럼 기다림이 필요한 확인을 먼저 끝내고 화면과 서버 상태를 맨 뒤에 보며, 그사이 등록된 비밀 값은 화면 글자와 `query` 양쪽에서 다시 찾습니다. 그사이에만 나타났다 사라진 칸, 새로 생긴 프레임, 바뀐 문서도 전송을 막습니다. 감시와 판독은 페이지 스크립트가 손댈 수 없는 격리 world 에서 합니다.
- **가려서 보내는 칸** — 카드번호·계좌번호·로그인 아이디 같은 다른 민감 칸은 아래 가림 규칙대로 검게 칠한 이미지를 보냅니다.
- **남기지 않습니다** — 이미지·`query` 원문·모델이 쓴 글자·오류 본문·키를 응답·로그·레시피·상태·승인 파일에 쓰지 않습니다. 좌표 확인용으로는 주변 픽셀과 설명의 지문(프로세스마다 다른 열쇠의 HMAC)만 메모리에 둡니다.

### 화면 이미지의 민감 칸 가림 (WS-109)

`browser_take_screenshot`(일반·전체·SoM)은 이미지를 내보내기 전에 민감 칸을 **캡처된 픽셀 위에서** 검게 칠하고, 내보낼 PNG 를 다시 풀어 칠해졌는지 확인합니다. SoM 태그도 페이지에 넣지 않고 같은 픽셀 위에 그리며, 확인은 태그까지 얹은 최종 PNG 로 합니다(가린 자리에 검정과 태그 말고 다른 것이 있으면 거부). 캡처하는 동안 페이지 DOM 은 바꾸지 않고, 판독은 페이지 스크립트가 손댈 수 없는 격리 world 에서 합니다. SoM 은 찍기 전에 화면 크기를 1280×720 으로 맞추므로 크기에 반응하는 페이지는 스스로 배치를 바꿀 수 있습니다.

- **대상** — `type=password`, 자동완성 힌트(`one-time-code`·`current-password`·`new-password`·`cc-*`), 이름·라벨·식별자가 비밀번호·인증번호·카드번호·보안코드·계좌번호·주민등록번호·로그인 아이디 등인 칸(고위험 Enter 판정과 같은 표), 한 글자 입력칸이 **같은 root**(문서 하나 또는 shadow root 하나) 안에 넷 이상 모인 인증번호 칸, 도구가 `--secrets` 값을 입력한 칸. 최상위 문서·모든 프레임(다른 출처 포함)·open shadow root 에서 찾습니다.
- **확신할 수 없으면 이미지를 주지 않습니다** — 화면에 보이는 프레임을 읽지 못했거나, 캡처 앞뒤로 민감 칸이 나타나거나 움직였거나, 화면이 스크롤되거나 크기가 바뀌었거나(전체 캡처는 민감 칸이 있을 때), 문서가 바뀌었거나, 원근 변형된 프레임 안 민감 칸이면 `E_SCREENSHOT_FAILED` 입니다. 서버가 다시 찍지 않습니다 — 화면이 멈춘 뒤 다시 부르십시오.
- **남기지 않습니다** — 이미지 바이트를 JSON `data`·로그·레시피·상태 파일에 쓰지 않습니다(내부 `run` 루프의 SoM 결과만 예외로 메모리에서 씁니다).
- **가리지 못하는 것** — [limitations.md](limitations.md)의 '화면 이미지' 항목을 보십시오. 이미지는 부르는 에이전트와 그 모델 제공사로 갑니다.
