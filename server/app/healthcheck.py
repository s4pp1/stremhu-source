"""Konténer health check: `python -m app.healthcheck` (0 = egészséges, 1 = hibás)."""

import http.client
import ssl
import sys

from app.config import config

HEALTH_HOST = "127.0.0.1"
HEALTH_PATH = "/api/health"
TIMEOUT_SECONDS = 4.0


def _create_connections(port: int) -> list[http.client.HTTPConnection]:
    # A tanúsítvány a publikus hosztnévre szól (vagy self-signed), ezért a
    # loopback kapcsolatnál nem ellenőrizhető.
    ssl_context = ssl._create_unverified_context()

    # MANUAL hálózati módban a szerver HTTP-n, egyébként HTTPS-en fut.
    return [
        http.client.HTTPSConnection(
            HEALTH_HOST, port, timeout=TIMEOUT_SECONDS, context=ssl_context
        ),
        http.client.HTTPConnection(HEALTH_HOST, port, timeout=TIMEOUT_SECONDS),
    ]


def is_healthy(port: int) -> bool:
    for connection in _create_connections(port):
        try:
            connection.request("GET", HEALTH_PATH)
            if connection.getresponse().status == 200:
                return True
        except (OSError, http.client.HTTPException) as e:
            print(f"{type(connection).__name__}: {e!r}", file=sys.stderr)
        finally:
            connection.close()

    return False


if __name__ == "__main__":
    sys.exit(0 if is_healthy(config.port) else 1)
