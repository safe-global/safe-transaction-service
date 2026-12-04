# SPDX-License-Identifier: FSL-1.1-MIT
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import TestCase


class RedirectHandler(BaseHTTPRequestHandler):
    """Redirects every request to ``server.redirect_location``, setting a cookie."""

    def do_GET(self):
        self.send_response(302)
        self.send_header("Location", self.server.redirect_location)
        self.send_header("Set-Cookie", "session=attacker; Path=/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format, *args):
        pass


class JsonHandler(BaseHTTPRequestHandler):
    """Answers every request with ``{"name": "Octopus"}``."""

    def do_GET(self):
        body = b'{"name": "Octopus"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


def start_http_server(
    test_case: TestCase,
    handler_class: type[BaseHTTPRequestHandler],
    ssl_context: ssl.SSLContext | None = None,
) -> ThreadingHTTPServer:
    """
    Start an http server for the test.

    :param ssl_context: serves https with it when given
    :return: server listening on a free loopback port, stopped when ``test_case`` ends
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_class)
    if ssl_context:
        server.socket = ssl_context.wrap_socket(server.socket, server_side=True)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    test_case.addCleanup(server.server_close)
    test_case.addCleanup(server.shutdown)
    return server
