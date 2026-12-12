"""자격증명 플레이스홀더 치환 (PRD 5.3).

목적은 단 하나다 — **자격증명 평문이 LLM 컨텍스트에 유입되는 것을 막는다.**

    LLM이 보는 것      type_text(text="X-PASSWORD")
    실제 실행되는 것    page.fill(..., "실제값")
    트레이스에 남는 것  text="X-PASSWORD"

WS-19에서 넣은 마스킹은 사후 방어였다. 값이 이미 프롬프트로 전송된 뒤
기록할 때만 가린다. 이 모듈은 전송 자체를 없앤다.

입력 허용 출처(WS-103 #317): 저장소는 값을 **어느 출처의 문서에 입력해도 되는지** 함께 가진다.
  - 파일: 파일 전체에 적용하는 소문자 메타행 ``origins=https://one.test,https://two.test:8443`` (정확한 출처 —
    scheme·host·유효 포트, 하위 도메인 확장 없음). 메타행은 치환 키가 아니다(대문자 ``ORIGINS`` 키는 예전대로 키).
  - 생성자·from_env: ``origins=(...)`` 인자.
  - 예전의 무제한 동작은 명시 opt-in(``any_origin=True`` / CLI ``--secrets-any-origin``)일 때만.
  둘 다 없거나 둘 다 있거나 형식이 틀리면 SecretsPolicyError — 실행 중 조용히 거부하지 않고 만들 때(서버 시작 전) 실패한다.

한계(중요):
치환된 값은 페이지 DOM에 존재하므로 이후 관찰·스크린샷에 노출될 수
있다. 이 기능은 "LLM 컨텍스트 유입 차단"만 보장하며 종단 간 기밀성을
보장하지 않는다. Playwright MCP도 같은 한계를 명시한다 — 응답 마스킹을
넣고 1년 뒤에야 콘솔 로그 경로를 막았고 트레이스/HAR은 미해결이다.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, Iterable, List, Optional, Tuple, Union

from security.origins import Origin, OriginError, parse_origin_list, parse_page_origin, url_origin

#: 시크릿 키로 인정할 형식. 우연한 일치를 막기 위해 좁게 잡는다.
#: 일반 텍스트가 키로 오인되면 사용자 입력이 조용히 바뀌므로 위험하다.
KEY_PATTERN = re.compile(r"^[A-Z][A-Z0-9_-]{2,63}$")

#: 파일 권한 요건. 그룹/기타 사용자에게 읽기 권한이 있으면 거부한다.
REQUIRED_MODE = 0o600

#: 파일 전체 입력 허용 출처 메타행 키(소문자 — 대문자 키 ORIGINS 와 겹치지 않는다).
ORIGINS_META = "origins"

#: 고치는 법(문구에 파일 원문을 싣지 않는다).
FILE_FIX_HINT = ("시크릿 파일에 입력을 허용할 출처를 `origins=https://로그인.사이트` 한 행으로 적으십시오"
                 "(여러 개는 쉼표로, 포트가 기본값이 아니면 `https://host:8443` 처럼). 예전처럼 출처 제한 없이 "
                 "입력하려면 serve 에 --secrets-any-origin 을 주십시오(origins= 행과 함께 쓸 수 없습니다)")
API_FIX_HINT = ("SecretStore(..., origins=(\"https://로그인.사이트\",)) 로 입력 허용 출처를 주거나, 예전처럼 출처 제한 "
                "없이 입력하려면 any_origin=True 를 명시하십시오(둘을 함께 줄 수 없습니다)")


class SecretsError(Exception):
    """시크릿 파일 로드 실패."""


class SecretsPolicyError(SecretsError):
    """입력 허용 출처 정책 누락·충돌·형식 오류(WS-103). 문구에 파일·설정 원문을 싣지 않는다."""


@dataclass(frozen=True)
class SecretResolution:
    """치환 결과.

    resolved가 False면 원본 문자열을 그대로 쓴다. **조용한 실패를 만들지
    않기 위해** 등록되지 않은 키는 치환하지 않고 입력값을 그대로 전달한다.
    """

    value: str
    resolved: bool
    key: Optional[str] = None


def _policy(origins: Optional[Union[str, Iterable[str]]], any_origin: bool,
            hint: str) -> Tuple[Optional[FrozenSet[Origin]], bool]:
    if origins is not None and any_origin:
        raise SecretsPolicyError(f"입력 허용 출처(origins)와 출처 제한 없음(any_origin)을 함께 줄 수 없습니다 — {hint}")
    if origins is None:
        if not any_origin:
            raise SecretsPolicyError(f"입력 허용 출처가 지정되지 않았습니다 — {hint}")
        return None, True
    try:
        return parse_origin_list(origins), False
    except OriginError as exc:
        raise SecretsPolicyError(f"입력 허용 출처 형식 오류({exc}) — {hint}") from None


class SecretStore:
    """dotenv 형식 시크릿 파일을 읽어 플레이스홀더를 해석한다.

    origins(정확한 출처 목록) 또는 any_origin=True(예전 무제한 동작) 중 정확히 하나가 필요하다.
    """

    def __init__(self, secrets: Optional[Dict[str, str]] = None, *,
                 origins: Optional[Union[str, Iterable[str]]] = None, any_origin: bool = False) -> None:
        self._secrets: Dict[str, str] = dict(secrets or {})
        self._origins, self.any_origin = _policy(origins, bool(any_origin), API_FIX_HINT)

    # -- 로드 -----------------------------------------------------------

    @classmethod
    def from_file(cls, path: str | Path, *, any_origin: bool = False) -> "SecretStore":
        """파일에서 로드한다. 권한이 느슨하면 거부한다. 입력 허용 출처는 파일의 ``origins=`` 행."""
        p = Path(path).expanduser()
        if not p.is_file():
            raise SecretsError(f"시크릿 파일이 없습니다: {p}")

        mode = stat.S_IMODE(p.stat().st_mode)
        if mode & 0o077:
            raise SecretsError(
                f"시크릿 파일 권한이 느슨합니다: {p} (현재 {mode:04o}, "
                f"필요 {REQUIRED_MODE:04o}). "
                f"`chmod 600 {p}` 후 다시 실행하십시오."
            )

        text = p.read_text(encoding="utf-8")
        origins = cls._parse_policy(text)
        if origins is not None and any_origin:
            raise SecretsPolicyError(
                "시크릿 파일의 origins= 행과 --secrets-any-origin 을 함께 쓸 수 없습니다 — 출처를 제한하려면 "
                "--secrets-any-origin 을 빼고, 제한하지 않으려면 origins= 행을 지우십시오")
        if origins is None and not any_origin:
            raise SecretsPolicyError(f"시크릿 파일에 입력 허용 출처(origins= 행)가 없습니다 — {FILE_FIX_HINT}")
        try:
            return cls(cls._parse(text), origins=origins, any_origin=any_origin)
        except SecretsPolicyError:
            raise SecretsPolicyError(f"시크릿 파일의 origins= 행 형식이 잘못됐습니다 — {FILE_FIX_HINT}") from None

    @staticmethod
    def _parse_policy(text: str) -> Optional[List[str]]:
        """파일 전체 메타행 ``origins=`` 의 항목들(없으면 None). 오류 문구에는 행 번호만(원문 없음)."""
        found: List[Tuple[int, str]] = []
        for lineno, raw in enumerate(text.splitlines(), 1):
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key == ORIGINS_META:
                found.append((lineno, value.strip()))
            elif key.lower() == ORIGINS_META and key != ORIGINS_META.upper():
                raise SecretsPolicyError(
                    f"시크릿 파일 {lineno}행: 메타행 키는 소문자 origins 로만 적습니다(대문자 ORIGINS 는 일반 키) — "
                    f"{FILE_FIX_HINT}")
        if not found:
            return None
        if len(found) > 1:
            lines = ", ".join(str(n) for n, _ in found)
            raise SecretsPolicyError(f"시크릿 파일에 origins= 행이 여러 개입니다({lines}행) — 한 행으로 합치십시오. "
                                     f"{FILE_FIX_HINT}")
        lineno, value = found[0]
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1].strip()
        if not value:
            raise SecretsPolicyError(f"시크릿 파일 {lineno}행: origins= 값이 비어 있습니다 — {FILE_FIX_HINT}")
        items = [item.strip() for item in value.split(",")]
        if any(not item for item in items):
            raise SecretsPolicyError(f"시크릿 파일 {lineno}행: origins= 에 빈 항목이 있습니다(쉼표 앞뒤) — {FILE_FIX_HINT}")
        try:
            parse_origin_list(items)
        except OriginError as exc:
            raise SecretsPolicyError(f"시크릿 파일 {lineno}행: origins= {exc} — {FILE_FIX_HINT}") from None
        return items

    @staticmethod
    def _parse(text: str) -> Dict[str, str]:
        """dotenv 형식을 파싱한다. 유효하지 않은 키는 건너뛴다."""
        out: Dict[str, str] = {}
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if not KEY_PATTERN.match(key):
                continue
            value = value.strip()
            # 따옴표로 감싼 값은 벗긴다
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            out[key] = value
        return out

    @classmethod
    def from_env(cls, prefix: str = "AGENT_BROWSER_SECRET_", *,
                 origins: Optional[Union[str, Iterable[str]]] = None, any_origin: bool = False) -> "SecretStore":
        """환경변수에서 로드한다 (컨테이너/CI용). 입력 허용 출처는 인자로(생성자와 같은 규칙)."""
        out = {
            k[len(prefix):]: v
            for k, v in os.environ.items()
            if k.startswith(prefix) and KEY_PATTERN.match(k[len(prefix):])
        }
        return cls(out, origins=origins, any_origin=any_origin)

    # -- 입력 허용 출처 ---------------------------------------------------

    @property
    def origin_bound(self) -> bool:
        """입력 직전 실제 입력 노드 문서의 출처 확인이 필요한가(any_origin 이면 예전 동작 그대로)."""
        return not self.any_origin

    def allowed_origin(self, serialized_origin: object) -> bool:
        """브라우저가 직렬화한 실효 출처(``self.origin``)에 입력해도 되는가. 불투명(``"null"``)은 거부."""
        if self.any_origin:
            return True
        origin = parse_page_origin(serialized_origin)
        return origin is not None and self._origins is not None and origin in self._origins

    def allowed_for(self, url: str) -> bool:
        """호환 API — http(s) 주소의 출처로 판정한다(디스패처는 주소가 아니라 입력 노드 문서의 출처를 쓴다)."""
        if self.any_origin:
            return True
        origin = url_origin(url)
        return origin is not None and self._origins is not None and origin in self._origins

    # -- 해석 -----------------------------------------------------------

    def resolve(self, text: str) -> SecretResolution:
        """입력이 등록된 키면 실제 값으로 바꾼다.

        키가 아니거나 등록되지 않았으면 **원본을 그대로** 반환한다.
        치환 실패를 조용히 넘기면 사용자가 빈 값이 들어간 줄 모른다.
        """
        if not text or not KEY_PATTERN.match(text):
            return SecretResolution(value=text, resolved=False)
        if text not in self._secrets:
            return SecretResolution(value=text, resolved=False)
        return SecretResolution(
            value=self._secrets[text], resolved=True, key=text
        )

    def is_key(self, text: str) -> bool:
        """등록된 시크릿 키인가."""
        return bool(text) and text in self._secrets

    def __len__(self) -> int:
        return len(self._secrets)

    def __repr__(self) -> str:  # pragma: no cover - 디버깅용
        # 값은 절대 노출하지 않는다.
        return f"SecretStore(keys={sorted(self._secrets)})"
