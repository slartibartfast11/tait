import json
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from taitd.panel import radio_health
from taitd.radio_health_push import panel_status, push_status


@contextmanager
def server(status, payload):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield httpd.server_port, requests
        finally:
            httpd.shutdown()
            thread.join()


def station(name, connected, phase="connected"):
    return SimpleNamespace(info={"name": name},
                           state={"connected": connected, "phase": phase})


class RadioHealthTests(unittest.TestCase):
    def test_health_reports_all_configured_radios(self):
        stations = {f"radio{i}": station(f"Tait {i}", True) for i in range(1, 5)}
        stations["simoco"] = station("UHF Omni", False, "offline")
        degraded = radio_health(stations)
        self.assertEqual((degraded["status"], degraded["connected"], degraded["total"]),
                         ("degraded", 4, 5))
        self.assertEqual(degraded["radios"][-1],
                         {"radio": "simoco", "name": "UHF Omni", "connected": False,
                          "phase": "offline"})
        with server(503, degraded) as (port, requests):
            self.assertEqual(panel_status(port), ("down", "4/5 radios connected; offline: simoco"))
            self.assertEqual(requests, ["/health"])

        stations["simoco"].state.update(connected=True, phase="connected")
        with server(200, radio_health(stations)) as (port, _):
            self.assertEqual(panel_status(port), ("up", "5/5 radios connected"))

    def test_replay_startup_and_empty_config_are_degraded(self):
        stations = {"replay": station("Replay", False, "complete"),
                    "starting": station("Starting", False, "connecting")}
        self.assertEqual(radio_health(stations)["status"], "degraded")
        self.assertEqual(radio_health({})["status"], "degraded")

    def test_invalid_response_fails_closed(self):
        for status, payload in ((200, {}), (200, radio_health({})), (404, {}),
                                (200, radio_health({"a": station("A", False, "offline")}))):
            with self.subTest(status=status, payload=payload):
                with server(status, payload) as (port, _):
                    self.assertEqual(panel_status(port)[0], "down")
        with server(200, {}) as (port, _):
            pass
        self.assertEqual(panel_status(port)[0], "down")

    def test_push_replaces_generated_query_parameters(self):
        with server(200, {"ok": True}) as (port, requests):
            push_status(f"http://127.0.0.1:{port}/api/push/fake-token?status=up&msg=OK&ping=&extra=1",
                        "down", "4/5 radios connected; offline: simoco")
            target = urlsplit(requests[0])
            self.assertEqual(target.path, "/api/push/fake-token")
            self.assertEqual(parse_qs(target.query, keep_blank_values=True),
                             {"status": ["down"], "msg": ["4/5 radios connected; offline: simoco"],
                              "ping": [""], "extra": ["1"]})

    def test_push_rejection_and_redirect_fail(self):
        for status, payload in ((200, {"ok": False}), (302, {}), (404, {})):
            with self.subTest(status=status):
                with server(status, payload) as (port, requests):
                    with self.assertRaises(ValueError):
                        push_status(f"http://127.0.0.1:{port}/api/push/fake-token", "up", "OK")
                    self.assertEqual(len(requests), 1)
