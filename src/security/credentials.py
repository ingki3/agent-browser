"""도메인별 로그인 자격증명 (YAML).

파일 형식 — 권한 600, 도메인·아이디·비밀번호를 짝으로 둔다::

    credentials:
      - domain: naver.com
        username: myid
        password: "p@ss"

모델에게는 실제 값 대신 **고정 키 이름**만 알려 준다::

    아이디 입력칸   → type_text(text="LOGIN_USERNAME")
    비밀번호 입력칸 → type_text(text="LOGIN_PASSWORD")

디스패처가 입력 직전에 치환한다(`secrets.SecretStore`와 같은 경로). 이때
치환기는 **허용된 출처의 문서에서만** 값을 내준다(`allowed_origin`). 에이전트가
다른 사이트로 이동한 뒤 같은 키를 입력해도 실제 값이 새 나가지 않는다.

입력 허용 출처(WS-103 #317) — 판정은 실제 입력 노드가 속한 문서의 실효 출처(scheme·host·유효 포트)로 한다:
  - ``origins`` 생략: https + 유효 포트 443 + domain 자신이거나 점 경계 하위 도메인(IP 는 정확 일치만).
  - ``origins: ["http://login.test:8080", ...]`` 명시: 기본값을 대체한다. 각 항목은 정확한 scheme·host·유효 포트이고
    host 는 그 레코드 domain 범위 안이어야 한다. 빈 목록·모호한 표기·경로 등은 설정 오류(security.origins).
  - 레코드는 domain 최장 일치로 고르고, 출처가 맞지 않아도 부모 레코드로 대체하지 않는다.

YAML 함정: 따옴표 없는 `123456`·`0012`·`no`·`2026-09-23`은 숫자·불리언·날짜로
읽힌다. `str()`로 되돌리면 `0012`→`10`(8진수), `no`→`False`처럼 **다른 값이
조용히 입력되고** 로그인 실패 원인을 알 수 없다. 문자열이 아니면 거부한다.
"""

from __future__ import annotations

import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple
from urllib.parse import urlparse

from security.origins import (
    Origin,
    OriginError,
    default_rule_allows,
    host_in_scope,
    normalize_host,
    parse_origin_list,
    parse_page_origin,
    url_origin,
)
from security.secrets import SecretStore

#: 모델이 쓰는 고정 키 이름. 사이트마다 다르게 두면 모델이 키를 지어내다 틀린다.
USERNAME_KEY = "LOGIN_USERNAME"
PASSWORD_KEY = "LOGIN_PASSWORD"

#: 기본 파일 위치
DEFAULT_PATH = Path("~/.config/agent-browser/credentials.yaml")

_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class CredentialError(Exception):
    """자격증명 파일 로드·검증 실패. 메시지에 값은 절대 넣지 않는다."""


@dataclass(frozen=True)
class Credential:
    domain: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    #: 입력 허용 출처(WS-103). None = 기본 규칙(https 443 + 점 경계 하위 도메인), 명시하면 그 목록만.
    origins: Optional[Tuple[str, ...]] = None

    def __post_init__(self) -> None:
        # 구성·선택·판정이 같은 정규화를 쓰게 만들 때 검사한다(문구에 원문 없음).
        try:
            domain = normalize_host(self.domain, allow_trailing_dot=True)
        except OriginError as exc:
            raise CredentialError(f"자격증명 도메인 형식 오류 — {exc}") from None
        object.__setattr__(self, "domain", domain)
        explicit: Optional[FrozenSet[Origin]] = None
        if self.origins is not None:
            if isinstance(self.origins, str) or not isinstance(self.origins, (list, tuple)):
                raise CredentialError("origins 는 출처 문자열의 목록이어야 합니다(예: [\"https://login.test:8443\"])")
            try:
                explicit = parse_origin_list(self.origins)
            except OriginError as exc:
                raise CredentialError(f"origins 설정 오류 — {exc}") from None
            for _, host, _ in explicit:
                if not host_in_scope(host, domain):
                    raise CredentialError("origins 설정 오류 — 출처의 host 가 이 레코드 도메인(또는 하위 도메인)이 아닙니다")
            object.__setattr__(self, "origins", tuple(self.origins))
        object.__setattr__(self, "_origin_set", explicit)

    def allows(self, origin: Optional[Origin]) -> bool:
        """이 레코드 값을 그 출처(3요소)의 문서에 입력해도 되는가."""
        explicit = getattr(self, "_origin_set", None)
        if explicit is not None:
            return origin is not None and origin in explicit
        return default_rule_allows(self.domain, origin)

    def __repr__(self) -> str:  # pragma: no cover - 디버깅용
        return f"Credential(domain={self.domain!r})"


def credential_allows_url(cred: Credential, url: str) -> bool:
    """주소로 판정하는 직접 입력 경로(browser.login_flow 의 page.fill — 최상위 문서 칸)의 같은 레코드 의미."""
    return cred.allows(url_origin(url))


def _host(url: str) -> Optional[str]:
    try:
        parsed = urlparse(url or "")
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    return (parsed.hostname or "").lower().rstrip(".") or None


def _matches(host: str, domain: str) -> bool:
    """host가 domain 자신이거나 그 하위 도메인인가 (점 경계 기준)."""
    return host == domain or host.endswith("." + domain)


class BoundSecrets(SecretStore):
    """한 레코드에 묶인 치환기. 그 레코드가 허용하는 출처의 문서에서만 값을 내준다."""

    def __init__(self, credential: Credential) -> None:
        # 출처 정책은 레코드가 가진다(SecretStore 의 origins/any_origin 인자를 쓰지 않는다).
        self._secrets = {
            USERNAME_KEY: credential.username,
            PASSWORD_KEY: credential.password,
        }
        self._origins = None
        self.any_origin = False
        self._credential = credential
        self.domain = credential.domain

    def allowed_origin(self, serialized_origin: object) -> bool:
        return self._credential.allows(parse_page_origin(serialized_origin))

    def allowed_for(self, url: str) -> bool:
        return credential_allows_url(self._credential, url)

    def __repr__(self) -> str:  # pragma: no cover
        return f"BoundSecrets(domain={self.domain!r})"


class CredentialStore:
    """도메인 → 자격증명. 값은 repr·예외 메시지에 나오지 않는다."""

    def __init__(self, credentials: List[Credential]) -> None:
        self._creds = list(credentials)

    @classmethod
    def from_file(cls, path: str | Path = DEFAULT_PATH) -> "CredentialStore":
        import yaml

        p = Path(path).expanduser()
        if not p.is_file():
            raise CredentialError(f"자격증명 파일이 없습니다: {p}")
        mode = stat.S_IMODE(p.stat().st_mode)
        if mode & 0o077:
            raise CredentialError(
                f"자격증명 파일 권한이 느슨합니다: {p} (현재 {mode:04o}, 필요 0600). "
                f"`chmod 600 {p}` 후 다시 실행하십시오."
            )
        try:
            data = yaml.safe_load(p.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            # 파서 메시지에 값 조각이 들어갈 수 있어 위치만 남긴다.
            mark = getattr(exc, "problem_mark", None)
            where = f" ({mark.line + 1}행)" if mark else ""
            raise CredentialError(f"YAML 형식 오류{where}") from None
        return cls(cls._parse(data))

    @staticmethod
    def _parse(data: object) -> List[Credential]:
        if not isinstance(data, dict) or "credentials" not in data:
            raise CredentialError("최상위에 'credentials:' 목록이 필요합니다.")
        items = data["credentials"]
        if not isinstance(items, list) or not items:
            raise CredentialError("'credentials' 목록이 비어 있습니다.")
        out: List[Credential] = []
        seen: set[str] = set()
        for i, item in enumerate(items, 1):
            if not isinstance(item, dict):
                raise CredentialError(f"{i}번째 항목이 domain/username/password 짝이 아닙니다.")
            for key in ("domain", "username", "password"):
                if key not in item:
                    raise CredentialError(f"{i}번째 항목에 '{key}'가 없습니다.")
                if not isinstance(item[key], str):
                    kind = "빈 값(null)" if item[key] is None else type(item[key]).__name__
                    raise CredentialError(
                        f"{i}번째 항목의 '{key}'가 문자열이 아닙니다"
                        f"(YAML이 {kind}로 읽음). "
                        "값을 따옴표로 감싸십시오 — 예: password: \"0012\""
                    )
            domain = item["domain"].strip().lower().rstrip(".")
            if not _DOMAIN_RE.match(domain):
                raise CredentialError(
                    f"{i}번째 항목의 도메인 형식이 잘못됐습니다: {domain!r} "
                    "(https://나 경로 없이 naver.com 처럼 적으십시오)"
                )
            if domain in seen:
                raise CredentialError(f"도메인이 중복됐습니다: {domain}")
            seen.add(domain)
            if not item["username"] or not item["password"]:
                raise CredentialError(f"{i}번째 항목({domain})의 아이디나 비밀번호가 비어 있습니다.")
            origins = item.get("origins")
            if origins is not None and (not isinstance(origins, list)
                                        or not all(isinstance(o, str) for o in origins)):
                raise CredentialError(f"{i}번째 항목의 'origins'는 출처 문자열 목록이어야 합니다"
                                      "(예: origins: [\"https://login.example.com:8443\"]).")
            try:
                out.append(Credential(domain=domain, username=item["username"],
                                      password=item["password"],
                                      origins=None if origins is None else tuple(origins)))
            except CredentialError as exc:
                raise CredentialError(f"{i}번째 항목: {exc}") from None
        return out

    def domains(self) -> List[str]:
        return [c.domain for c in self._creds]

    def for_url(self, url: str) -> Optional[Credential]:
        """URL에 맞는 자격증명. 여러 개가 맞으면 가장 구체적인(긴) 도메인."""
        host = _host(url)
        if not host:
            return None
        hits = [c for c in self._creds if _matches(host, c.domain)]
        return max(hits, key=lambda c: len(c.domain)) if hits else None

    def secrets_for(self, url: str) -> Optional[BoundSecrets]:
        cred = self.for_url(url)
        return BoundSecrets(cred) if cred else None

    def __repr__(self) -> str:  # pragma: no cover
        return f"CredentialStore(domains={self.domains()})"


def placeholders() -> Dict[str, str]:
    """모델 지시문에 넣을 키 이름."""
    return {"username": USERNAME_KEY, "password": PASSWORD_KEY}
