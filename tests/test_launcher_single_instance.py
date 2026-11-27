"""Unit tests for the launcher single-instance guard (running_instance_url)."""

from __future__ import annotations

import os
import socket
import threading
import time
import types
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from backend.architectos.launcher import (
    _pid_is_alive,
    open_window_unless_reconnected,
    running_instance_url,
    wait_for_previous_window,
)


class _ArchitectosMarkedHandler(BaseHTTPRequestHandler):
    """Serves a page that looks like the ArchitectOS SPA shell."""

    def do_GET(self) -> None:  # noqa: N802
        body = (
            b'<html><head><meta name="architectos-token" content="t">'
            b"</head><body>ArchitectOS Memory Graph</body></html>"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:  # silence test noise
        pass


class _ReconnectingService:
    """Service stand-in whose valid-token contact shows up only after a few reads."""

    stale_client_seen_at = 1.0

    def __init__(self, reads_before_reconnect: int) -> None:
        self.reads_left = reads_before_reconnect

    @property
    def last_client_seen_at(self) -> float | None:
        if self.reads_left > 0:
            self.reads_left -= 1
            return None
        return 2.0


class LauncherSingleInstanceTests(unittest.TestCase):
    def test_free_port_reports_no_running_instance(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        sock.close()
        self.assertIsNone(running_instance_url("127.0.0.1", port))

    def test_foreign_listener_is_not_mistaken_for_architectos(self) -> None:
        # A non-ArchitectOS process on the port must NOT be "reused".
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = int(sock.getsockname()[1])
        try:
            self.assertIsNone(running_instance_url("127.0.0.1", port))
        finally:
            sock.close()

    def test_architectos_marked_listener_is_reused(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _ArchitectosMarkedHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = running_instance_url("127.0.0.1", int(server.server_port))
            self.assertEqual(url, f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()

    def test_pid_liveness_guard(self) -> None:
        self.assertTrue(_pid_is_alive(os.getpid()))
        self.assertFalse(_pid_is_alive(0))
        self.assertFalse(_pid_is_alive(-1))
        self.assertFalse(_pid_is_alive(2_000_000_000))

    def test_window_is_not_opened_when_a_previous_window_reconnected(self) -> None:
        service = types.SimpleNamespace(last_client_seen_at=123.0)
        with (
            mock.patch("backend.architectos.launcher.open_app_window") as open_app,
            mock.patch("backend.architectos.launcher.open_default_browser") as open_browser,
        ):
            result = open_window_unless_reconnected(service, "http://127.0.0.1:1", True)
        self.assertIsNone(result)
        open_app.assert_not_called()
        open_browser.assert_not_called()

    def test_window_is_opened_when_no_previous_window_reconnected(self) -> None:
        service = types.SimpleNamespace(last_client_seen_at=None)
        launch = {"mode": "app-window", "status": "ok"}
        with mock.patch("backend.architectos.launcher.open_app_window", return_value=launch) as open_app:
            result = open_window_unless_reconnected(service, "http://127.0.0.1:1", True)
        open_app.assert_called_once_with("http://127.0.0.1:1")
        self.assertEqual(result, launch)

    def test_waiter_opens_nothing_when_a_valid_contact_is_present(self) -> None:
        service = types.SimpleNamespace(stale_client_seen_at=None, last_client_seen_at=5.0)
        with (
            mock.patch("backend.architectos.launcher.open_app_window") as open_app,
            mock.patch("backend.architectos.launcher.open_default_browser") as open_browser,
        ):
            result = wait_for_previous_window(service, "http://127.0.0.1:1", True, 0.0)
        self.assertIsNone(result)
        open_app.assert_not_called()
        open_browser.assert_not_called()

    def test_waiter_opens_a_window_when_no_contact_arrives_within_the_grace_period(self) -> None:
        service = types.SimpleNamespace(stale_client_seen_at=None, last_client_seen_at=None)
        launch = {"mode": "app-window", "status": "ok"}
        with (
            mock.patch.multiple(
                "backend.architectos.launcher",
                WINDOW_RECONNECT_GRACE_SECONDS=0.0,
                WINDOW_RECONNECT_POLL_SECONDS=0.001,
                WINDOW_RELOAD_TIMEOUT_SECONDS=30.0,
            ),
            mock.patch("backend.architectos.launcher.open_app_window", return_value=launch) as open_app,
        ):
            result = wait_for_previous_window(service, "http://127.0.0.1:1", True, time.monotonic())
        open_app.assert_called_once_with("http://127.0.0.1:1")
        self.assertEqual(result, launch)

    def test_waiter_keeps_waiting_past_the_grace_period_after_a_stale_contact(self) -> None:
        service = _ReconnectingService(reads_before_reconnect=5)
        with (
            mock.patch.multiple(
                "backend.architectos.launcher",
                WINDOW_RECONNECT_GRACE_SECONDS=0.0,
                WINDOW_RECONNECT_POLL_SECONDS=0.001,
                WINDOW_RELOAD_TIMEOUT_SECONDS=30.0,
            ),
            mock.patch("backend.architectos.launcher.open_app_window") as open_app,
            mock.patch("backend.architectos.launcher.open_default_browser") as open_browser,
        ):
            result = wait_for_previous_window(service, "http://127.0.0.1:1", True, time.monotonic())
        self.assertIsNone(result)
        open_app.assert_not_called()
        open_browser.assert_not_called()


if __name__ == "__main__":
    unittest.main()
