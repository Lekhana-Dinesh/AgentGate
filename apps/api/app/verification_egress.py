"""Private CONNECT relay for the verifier. TLS terminates at the provider."""
import select
import socket
import time
from socketserver import StreamRequestHandler, ThreadingTCPServer
from threading import BoundedSemaphore

DESTINATION = ("api.github.com", 443)


class Tunnel(StreamRequestHandler):
    rbufsize = 0
    timeout = 4

    def handle(self) -> None:
        try:
            line = self._request_line()
            if line not in (
                [b"CONNECT", b"api.github.com:443", b"HTTP/1.1"],
                [b"CONNECT", b"api.github.com:443", b"HTTP/1.0"],
            ):
                self.wfile.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                return
            with socket.create_connection(DESTINATION, timeout=4) as upstream:
                self.connection.settimeout(4)
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                peers = {self.connection: upstream, upstream: self.connection}
                deadline = time.monotonic() + 20
                while (remaining := deadline - time.monotonic()) > 0:
                    readable, _, _ = select.select(list(peers), [], [], remaining)
                    for source in readable:
                        data = source.recv(16384)
                        if not data:
                            return
                        peers[source].sendall(data)
        except OSError:
            return

    def _request_line(self) -> list[bytes]:
        deadline = time.monotonic() + 4
        request = bytearray()
        while len(request) < 8192 and (remaining := deadline - time.monotonic()) > 0:
            self.connection.settimeout(remaining)
            chunk = self.connection.recv(8192 - len(request))
            if not chunk:
                break
            request.extend(chunk)
            headers, separator, extra = request.partition(b"\r\n\r\n")
            if separator:
                return headers.split(b"\r\n", 1)[0].split() if not extra else []
        return []


class EgressServer(ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    slots = BoundedSemaphore(8)

    def verify_request(self, request, client_address) -> bool:
        return self.slots.acquire(blocking=False)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


if __name__ == "__main__":
    with EgressServer(("0.0.0.0", 3128), Tunnel) as server:  # nosec B104 - private Compose network
        server.serve_forever()
