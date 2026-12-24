import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.healthcheck import HEALTH_PATH, is_healthy
from app.modules.monitoring.router import router


@contextmanager
def run_http_server(status_code: int) -> Iterator[int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status_code if self.path == HEALTH_PATH else 404)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_health_endpoint_returns_success() -> None:
    app = FastAPI()
    app.include_router(router, prefix="/api")

    response = TestClient(app).get(HEALTH_PATH)

    assert response.status_code == 200
    assert response.json()["success"] is True


def test_healthy_over_plain_http() -> None:
    with run_http_server(200) as port:
        assert is_healthy(port)


def test_unhealthy_on_error_status() -> None:
    with run_http_server(500) as port:
        assert not is_healthy(port)


def test_unhealthy_when_port_is_closed() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    assert not is_healthy(port)
