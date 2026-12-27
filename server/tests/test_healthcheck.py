import socket
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.healthcheck import HEALTH_PATH, is_healthy
from app.modules.monitoring.router import router
from app.modules.network.ddns.service import DDNSService
from app.modules.network.ssl.service import SslService


@contextmanager
def run_http_server(
    status_code: int,
    ssl_context: ssl.SSLContext | None = None,
) -> Iterator[int]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status_code if self.path == HEALTH_PATH else 404)
            self.end_headers()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    if ssl_context:
        server.socket = ssl_context.wrap_socket(server.socket, server_side=True)

    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def create_self_signed_context(directory: Path) -> ssl.SSLContext:
    # A tanúsítvány a HOST_IP-re szól, nem a loopback címre, akárcsak élesben.
    ssl_service = SslService(ddns_service=cast(DDNSService, None))
    certificate = ssl_service._generate_self_signed_certificate_fallback(
        "192.168.1.100"
    )

    cert_path = directory / "fullchain.pem"
    key_path = directory / "privkey.pem"
    cert_path.write_text(certificate.fullchain, encoding="utf-8")
    key_path.write_text(certificate.privkey, encoding="utf-8")

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context


def test_health_endpoint_returns_success() -> None:
    app = FastAPI()
    app.include_router(router, prefix="/api")

    response = TestClient(app).get(HEALTH_PATH)

    assert response.status_code == 200
    assert response.json()["success"] is True


def test_healthy_over_plain_http() -> None:
    with run_http_server(200) as port:
        assert is_healthy(port)


def test_healthy_over_https_with_self_signed_certificate(tmp_path: Path) -> None:
    ssl_context = create_self_signed_context(tmp_path)

    with run_http_server(200, ssl_context) as port:
        assert is_healthy(port)


def test_unhealthy_on_error_status() -> None:
    with run_http_server(500) as port:
        assert not is_healthy(port)


def test_unhealthy_when_port_is_closed() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    assert not is_healthy(port)
