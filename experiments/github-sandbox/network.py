from __future__ import annotations

import argparse
import json
import select
import socket
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import StreamRequestHandler, ThreadingTCPServer
from urllib.parse import parse_qs, urlsplit

from sandbox import (
    FIXTURE_BASE,
    FIXTURE_BOT,
    FIXTURE_OBSERVER_TOKEN,
    ISSUE_PATH,
    REPOSITORY,
)

INSTALLATION_PATH = "/app/installations/67890/access_tokens"
FIXTURE_WRITE_TOKEN = "local-fixture-installation"
ALLOWED_ADDRESS = ("api.github.com", 443)


class Fixture(BaseHTTPRequestHandler):
    # HTTPServer is single-threaded. Each accepted mutation is counted once before the reply.
    comments: list[dict] = []

    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, value: dict | list) -> None:
        body = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        auth = self.headers.get("Authorization", "")
        if (
            self.path == INSTALLATION_PATH
            and auth.startswith("Bearer ")
            and auth.count(".") == 2
        ):
            expires = datetime.now(timezone.utc) + timedelta(minutes=20)
            self.reply(
                201, {"token": FIXTURE_WRITE_TOKEN, "expires_at": expires.isoformat()}
            )
            return
        if (
            self.path != f"{ISSUE_PATH}/comments"
            or auth != f"Bearer {FIXTURE_WRITE_TOKEN}"
        ):
            self.reply(403, {"message": "Synthetic permission denied."})
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["body"]
        identifier = len(self.comments) + 1
        comment = {
            "id": identifier,
            "body": body,
            "user": {"login": FIXTURE_BOT},
            "html_url": f"https://github.example.test/{REPOSITORY}/issues/1#issuecomment-{identifier}",
            "issue_url": f"{FIXTURE_BASE}{ISSUE_PATH}",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.comments.append(comment)
        if "Marker: agentgate-sandbox-lost-" in body:
            # Simulate provider acceptance followed by loss of the complete HTTP response.
            self.connection.shutdown(socket.SHUT_WR)
            self.close_connection = True
            return
        self.reply(201, comment)

    def do_GET(self) -> None:
        if self.headers.get("Authorization") != f"Bearer {FIXTURE_OBSERVER_TOKEN}":
            self.reply(
                403, {"message": "Independent synthetic read credential required."}
            )
            return
        path = urlsplit(self.path)
        if path.path == f"{ISSUE_PATH}/comments":
            page = int(parse_qs(path.query).get("page", [1])[0])
            start = (page - 1) * 100
            self.reply(200, self.comments[start : start + 100])
            return
        for comment in self.comments:
            if path.path == f"/repos/{REPOSITORY}/issues/comments/{comment['id']}":
                self.reply(200, comment)
                return
        self.reply(404, {"message": "Comment not found."})


class GitHubTunnel(StreamRequestHandler):
    # Keep TLS end to end. This process never receives cleartext provider credentials.
    rbufsize = 0
    timeout = 20

    def handle(self) -> None:
        try:
            request_line = self.rfile.readline(4096).split()
            allowed = request_line in (
                [b"CONNECT", b"api.github.com:443", b"HTTP/1.1"],
                [b"CONNECT", b"api.github.com:443", b"HTTP/1.0"],
            )
            if not allowed:
                self.wfile.write(
                    b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                return
            for _ in range(32):
                line = self.rfile.readline(4096)
                if line == b"\r\n":
                    break
                if not line or not line.endswith(b"\r\n"):
                    return
            else:
                return
            try:
                upstream = socket.create_connection(ALLOWED_ADDRESS, timeout=10)
            except OSError:
                self.wfile.write(
                    b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
                return
            with upstream:
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                peers = {self.connection: upstream, upstream: self.connection}
                while readable := select.select(list(peers), [], [], 30)[0]:
                    for source in readable:
                        chunk = source.recv(16384)
                        if not chunk:
                            return
                        peers[source].sendall(chunk)
        except OSError:
            return


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("service", choices=("fixture", "proxy"))
    args = parser.parse_args()
    if args.service == "fixture":
        server = HTTPServer(("0.0.0.0", 8080), Fixture)
    else:
        server = ThreadingTCPServer(("0.0.0.0", 3128), GitHubTunnel)
    with server:
        server.serve_forever()


if __name__ == "__main__":
    main()
