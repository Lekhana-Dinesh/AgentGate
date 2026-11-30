import socket
import threading
import unittest
from unittest.mock import patch

from network import GitHubTunnel


class TunnelTests(unittest.TestCase):
    def exchange(self, request: bytes) -> bytes:
        caller, accepted = socket.socketpair()
        with caller, accepted:
            caller.settimeout(3)
            thread = threading.Thread(
                target=GitHubTunnel, args=(accepted, ("local", 0), None)
            )
            thread.start()
            try:
                caller.sendall(request + b"\r\nHost: ignored.example\r\n\r\n")
                return caller.recv(4096)
            finally:
                caller.close()
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())

    @patch("network.socket.create_connection")
    def test_denies_every_request_except_the_github_tls_authority(self, upstream):
        for line in (
            b"GET http://api.github.com/ HTTP/1.1",
            b"CONNECT example.test:443 HTTP/1.1",
            b"CONNECT api.github.com.example.test:443 HTTP/1.1",
            b"CONNECT api.github.com:80 HTTP/1.1",
        ):
            with self.subTest(line=line):
                self.assertIn(b"403 Forbidden", self.exchange(line))
        upstream.assert_not_called()

    @patch("network.socket.create_connection", side_effect=OSError)
    def test_exact_authority_uses_fixed_upstream(self, upstream):
        self.assertIn(
            b"502 Bad Gateway", self.exchange(b"CONNECT api.github.com:443 HTTP/1.1")
        )
        upstream.assert_called_once_with(("api.github.com", 443), timeout=10)

    def test_allowed_tunnel_passes_bytes_in_both_directions(self):
        caller, accepted = socket.socketpair()
        upstream, provider = socket.socketpair()
        with caller, accepted, upstream, provider:
            caller.settimeout(3)
            provider.settimeout(3)
            with patch("network.socket.create_connection", return_value=upstream):
                thread = threading.Thread(
                    target=GitHubTunnel, args=(accepted, ("local", 0), None)
                )
                thread.start()
                try:
                    caller.sendall(b"CONNECT api.github.com:443 HTTP/1.1\r\n\r\n")
                    self.assertIn(b"200 Connection Established", caller.recv(4096))
                    caller.sendall(b"client bytes")
                    self.assertEqual(provider.recv(4096), b"client bytes")
                    provider.sendall(b"provider bytes")
                    self.assertEqual(caller.recv(4096), b"provider bytes")
                finally:
                    caller.close()
                    thread.join(timeout=3)
                    self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
