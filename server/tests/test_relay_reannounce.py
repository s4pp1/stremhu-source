import hashlib
import http.server
import socketserver
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import libtorrent
import pytest

from app.common.constants import PRIO_0, PRIO_1
from app.common.torrent_info import TorrentFileInfo, TorrentInfo, parse_torrent_info
from app.modules.relay.entities import (
    REANNOUNCE_COOLDOWN_SECONDS,
    Stream,
    Torrent,
)
from app.modules.relay.service import RelayService


@dataclass
class FakeStatus:
    is_finished: bool
    num_peers: int


class FakeTorrentHandle:
    def __init__(
        self,
        num_pieces: int = 8,
        have_pieces: set[int] | None = None,
        is_finished: bool = True,
        num_peers: int = 0,
    ) -> None:
        self._priorities = [PRIO_0] * num_pieces
        self._have_pieces = set(have_pieces or set())
        self.is_finished = is_finished
        self.num_peers = num_peers
        self.deadlines: dict[int, int] = {}
        self.reannounce_calls = 0
        self.events: list[str] = []

    def status(self) -> FakeStatus:
        return FakeStatus(is_finished=self.is_finished, num_peers=self.num_peers)

    def piece_priorities(self) -> list[int]:
        return list(self._priorities)

    def prioritize_pieces(self, priorities: list[int]) -> None:
        self._priorities = list(priorities)

    def set_max_connections(self, limit: int) -> None:
        _ = limit

    def have_piece(self, piece_index: int) -> bool:
        return piece_index in self._have_pieces

    def set_piece_deadline(self, piece_index: int, deadline: int) -> None:
        self.deadlines[piece_index] = deadline
        self.is_finished = False
        self.events.append("set_deadline")

    def reset_piece_deadline(self, piece_index: int) -> None:
        self.deadlines.pop(piece_index, None)

    def force_reannounce(self) -> None:
        self.reannounce_calls += 1
        self.events.append("force_reannounce")


def _make_service() -> RelayService:
    service = object.__new__(RelayService)
    service._torrent_connections_limit = 10
    return service


def _make_two_episode_info(piece_size: int = 1024 * 1024) -> TorrentInfo:
    ep_size = 4 * piece_size
    return TorrentInfo(
        info_hash="b" * 40,
        name="Series.S01",
        size=2 * ep_size,
        piece_size=piece_size,
        files=[
            TorrentFileInfo(
                name="Series.S01E01.mkv",
                path="Series.S01/Series.S01E01.mkv",
                index=0,
                size=ep_size,
                offset=0,
                start_piece_index=0,
                end_piece_index=3,
                is_video=True,
            ),
            TorrentFileInfo(
                name="Series.S01E02.mkv",
                path="Series.S01/Series.S01E02.mkv",
                index=1,
                size=ep_size,
                offset=ep_size,
                start_piece_index=4,
                end_piece_index=7,
                is_video=True,
            ),
        ],
    )


def _make_torrent_with_stream(
    *,
    file_index: int,
    have_pieces: set[int] | None = None,
    is_finished: bool = True,
    num_peers: int = 0,
    default_priority: int = PRIO_0,
) -> tuple[Torrent, FakeTorrentHandle]:
    fake_handle = FakeTorrentHandle(
        have_pieces=have_pieces,
        is_finished=is_finished,
        num_peers=num_peers,
    )
    torrent = Torrent(
        torrent_handle=cast(libtorrent.torrent_handle, fake_handle),
        torrent_info=_make_two_episode_info(),
        service=_make_service(),
        default_priority=default_priority,
    )
    episode = torrent.files[file_index]
    _ = Stream(
        stream_id="s1",
        playback_id="p1",
        user_id="u1",
        torrent=torrent,
        file=episode,
        stream_start_byte=0,
        stream_end_byte=episode.size - 1,
    )
    return torrent, fake_handle


def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.05)


def test_reannounces_after_deadlines_when_resuming_from_finished_state() -> None:
    torrent, fake_handle = _make_torrent_with_stream(
        file_index=1,
        have_pieces={0, 1, 2, 3},
        is_finished=True,
        num_peers=1,
    )

    torrent.priority_manager()

    assert fake_handle.reannounce_calls == 1
    assert fake_handle.events[-1] == "force_reannounce"
    assert "set_deadline" in fake_handle.events[:-1]


def test_does_not_reannounce_when_episode_is_already_downloaded() -> None:
    torrent, fake_handle = _make_torrent_with_stream(
        file_index=0,
        have_pieces={0, 1, 2, 3},
        is_finished=True,
        num_peers=0,
    )

    torrent.priority_manager()

    assert fake_handle.deadlines == {}
    assert fake_handle.reannounce_calls == 0


def test_does_not_reannounce_when_already_downloading_with_peers() -> None:
    torrent, fake_handle = _make_torrent_with_stream(
        file_index=0,
        is_finished=False,
        num_peers=5,
        default_priority=PRIO_1,
    )

    torrent.priority_manager()

    assert fake_handle.reannounce_calls == 0


def test_reannounce_cooldown_prevents_rapid_duplicate_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1000.0
    monkeypatch.setattr("app.modules.relay.entities.time.monotonic", lambda: now)

    torrent, fake_handle = _make_torrent_with_stream(
        file_index=0,
        is_finished=True,
        num_peers=0,
    )

    torrent.priority_manager()
    assert fake_handle.reannounce_calls == 1

    now += 5.0
    torrent.priority_manager()
    assert fake_handle.reannounce_calls == 1

    now += REANNOUNCE_COOLDOWN_SECONDS
    fake_handle.is_finished = True
    torrent.priority_manager()
    assert fake_handle.reannounce_calls == 2


def test_libtorrent_reannounces_to_tracker_when_next_episode_starts() -> None:
    announces: list[dict[str, str]] = []

    class TrackerHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            announces.append(
                {k: v[0] for k, v in query.items() if k in ("event", "left", "numwant")}
            )
            payload = libtorrent.bencode(
                {
                    b"interval": 1800,
                    b"min interval": 1,
                    b"complete": 10,
                    b"incomplete": 0,
                    b"peers": b"",
                }
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            _ = (format, args)

    session = libtorrent.session(
        {
            "listen_interfaces": "127.0.0.1:0",
            "enable_dht": False,
            "enable_lsd": False,
        }
    )
    with (
        socketserver.TCPServer(("127.0.0.1", 0), TrackerHandler) as server,
        tempfile.TemporaryDirectory() as tmp_dir,
    ):
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            piece_len = 256 * 1024
            ep1_data = b"A" * (2 * piece_len)
            ep2_data = b"B" * (2 * piece_len)
            full_data = ep1_data + ep2_data
            pieces_hashes = b"".join(
                hashlib.sha1(full_data[i : i + piece_len]).digest()
                for i in range(0, len(full_data), piece_len)
            )

            show_dir = Path(tmp_dir) / "show"
            show_dir.mkdir()
            (show_dir / "ep1.mkv").write_bytes(ep1_data)

            torrent_bytes = libtorrent.bencode(
                {
                    b"announce": f"http://127.0.0.1:{port}/announce".encode(),
                    b"info": {
                        b"name": b"show",
                        b"piece length": piece_len,
                        b"pieces": pieces_hashes,
                        b"private": 1,
                        b"files": [
                            {b"length": len(ep1_data), b"path": [b"ep1.mkv"]},
                            {b"length": len(ep2_data), b"path": [b"ep2.mkv"]},
                        ],
                    },
                }
            )
            ti = libtorrent.torrent_info(torrent_bytes)

            params = libtorrent.add_torrent_params()
            params.ti = ti
            params.save_path = tmp_dir
            handle = session.add_torrent(params)
            handle.prioritize_pieces([PRIO_0] * ti.num_pieces())

            torrent = Torrent(
                torrent_handle=handle,
                torrent_info=parse_torrent_info(ti),
                service=_make_service(),
                default_priority=PRIO_0,
            )

            _wait_until(lambda: handle.status().is_finished and len(announces) >= 1)
            assert handle.status().is_finished is True
            assert len(announces) >= 1

            time.sleep(1.1)
            announces.clear()

            ep2 = torrent.files[1]
            _ = Stream(
                stream_id="s2",
                playback_id="p2",
                user_id="u1",
                torrent=torrent,
                file=ep2,
                stream_start_byte=0,
                stream_end_byte=ep2.size - 1,
            )
            torrent.priority_manager()

            _wait_until(lambda: len(announces) >= 1)
            assert len(announces) >= 1
            assert int(announces[-1].get("numwant", "0")) > 0
        finally:
            del session
            server.shutdown()
