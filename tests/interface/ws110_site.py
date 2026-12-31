"""WS-110 시험용 로컬 사이트 — 응답 보류·헤더만·리다이렉트를 경로마다 정한다(공개 사이트 없음)."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Iterator, List, Union
from urllib.parse import urlsplit

HTML = "text/html; charset=utf-8"


@dataclass
class Reply:
    body: Union[str, bytes] = "HELLO"
    status: int = 200
    headers: Dict[str, str] = field(default_factory=dict)
    kind: str = HTML
    #: 응답을 이만큼(초) 붙잡는다. 시험이 끝나면(release) 바로 놓는다.
    hold: float = 0.0
    #: 헤더만 보내고 본문은 보내지 않은 채 연결을 붙잡는다.
    head_only: bool = False
    #: head_only 연결을 붙잡는 시간(초).
    tail: float = 30.0


class Site:
    def __init__(self, base: str, pages: Dict[str, Reply], release: threading.Event) -> None:
        self.base, self.pages, self.release = base, pages, release
        self.seen: List[str] = []

    def __call__(self, path: str) -> str:
        return self.base + path


@contextmanager
def serve(pages: Dict[str, Reply]) -> Iterator[Site]:
    release = threading.Event()
    site = Site("", {"/robots.txt": Reply("User-agent: *\nAllow: /\n", kind="text/plain"),
                     "/never": Reply(hold=30), **pages}, release)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            site.seen.append(path)
            page = site.pages.get(path, Reply("NOT FOUND", 404))
            if page.hold:
                release.wait(page.hold)
            body = page.body if isinstance(page.body, bytes) else page.body.encode()
            if page.kind == HTML:
                body = b"<!doctype html><meta charset=utf-8>" + body
            try:
                self.send_response(page.status)
                self.send_header("Content-Type", page.kind)
                self.send_header("Content-Length", str(len(body)))
                for name, value in page.headers.items():
                    self.send_header(name, value)
                self.end_headers()
                if page.head_only:
                    release.wait(page.tail)
                    return
                self.wfile.write(body)
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.block_on_close = False
    site.base = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield site
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def redirect(to: str) -> Reply:
    return Reply("", 302, {"Location": to})
