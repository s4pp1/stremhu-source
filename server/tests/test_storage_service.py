import asyncio
import datetime
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.common.database import Base
from app.modules.indexer_accounts.schemas import IndexerAccountUpdate
from app.modules.indexers.service import IndexersService
from app.modules.relay.schemas import RelayTorrentStorage
from app.modules.settings.repository import SettingsRepository
from app.modules.settings.schemas.api import SystemSettingsUpdateRequest
from app.modules.settings.schemas.internal import SystemSettings
from app.modules.settings.service import SettingsService
from app.modules.storage import service as storage_module
from app.modules.storage.service import StorageService
from app.modules.system.router import update_settings
from app.modules.torrents.models import TorrentModel
from app.modules.torrents.repository import TorrentRepository

GIB = 1024**3


@pytest.fixture
def db() -> Generator[Session, None, None]:
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.execute(text("PRAGMA foreign_keys=OFF"))
        old = datetime.datetime.now() - datetime.timedelta(days=5)
        for indexer_id in ("ncore", "insane"):
            session.add(
                TorrentModel(
                    info_hash=indexer_id,
                    indexer_id=indexer_id,
                    torrent_id="1",
                    created_at=old,
                )
            )
        session.flush()
        repository = TorrentRepository(session)
        repository.set_evictable("ncore", ["ncore"])
        repository.set_evictable("insane", ["insane"])
        yield session
    engine.dispose()


def evictable(db: Session) -> set[str]:
    return {torrent.info_hash for torrent in TorrentRepository(db).find_evictable()}


def test_exceeded_manual_limit_is_restored_in_one_run(monkeypatch, tmp_path):
    torrents = {f"t{i}": 10 * GIB for i in range(120)}
    monkeypatch.setattr(
        storage_module, "config", SimpleNamespace(downloads_dir=tmp_path)
    )
    monkeypatch.setattr(
        storage_module.shutil,
        "disk_usage",
        lambda _: SimpleNamespace(total=4000 * GIB, free=2000 * GIB),
    )
    torrents_service = Mock()
    torrents_service.delete.side_effect = torrents.pop
    repository = Mock()
    repository.find_evictable.side_effect = lambda: [
        SimpleNamespace(info_hash=info_hash)
        for info_hash in list(torrents)
        if int(info_hash[1:]) < 60
    ]
    relay_service = Mock()
    relay_service.get_active_info_hashes.return_value = set()
    relay_service.get_storage_usage.side_effect = lambda: [
        RelayTorrentStorage(info_hash=info_hash, downloaded=size, remaining_wanted=0)
        for info_hash, size in torrents.items()
    ]
    settings = SystemSettings(
        seed_until_space_needed=True, storage_limit_bytes=1000 * GIB
    )
    service = StorageService(
        repository,
        torrents_service,
        Mock(find_system=Mock(return_value=settings)),
        relay_service,
    )

    assert service.get_status().free_bytes == 0
    assert service.get_status().available_bytes == -200 * GIB

    # 200 GiB túllépés + 5 GiB tartalék = 21 darab 10 GiB-os torrent
    assert len(service.ensure_free_space()) == 21
    assert service.ensure_free_space() == []


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"keep_seed_seconds": 30 * 86400}, set()),
        ({"hit_and_run": False}, set()),
        # Változatlan szabály vagy más beállítás nem törli a jelöléseket
        ({"keep_seed_seconds": 0, "hit_and_run": True}, {"ncore", "insane"}),
        ({"cache_retention_seconds": 60}, {"ncore", "insane"}),
    ],
)
def test_system_rule_change_clears_evictable_marks(db, payload, expected):
    update_settings(
        payload=SystemSettingsUpdateRequest(**payload),
        background_tasks=Mock(),
        settings_service=SettingsService(SettingsRepository(db)),
        torrents_service=cast(
            Any,
            SimpleNamespace(clear_evictable=TorrentRepository(db).clear_evictable),
        ),
        db=db,
        _=cast(Any, None),
    )
    assert evictable(db) == expected


def test_settings_are_committed_before_background_check(tmp_path):
    """A háttérellenőrzés külön kapcsolaton olvas, ezért valódi fájl kell."""
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    seen: list[SystemSettings | None] = []

    def add_task(_: Any) -> None:
        with Session(engine) as other:
            seen.append(SettingsService(SettingsRepository(other)).find_system())

    with Session(engine) as session:
        update_settings(
            payload=SystemSettingsUpdateRequest(seed_until_space_needed=True),
            background_tasks=cast(Any, SimpleNamespace(add_task=add_task)),
            settings_service=SettingsService(SettingsRepository(session)),
            torrents_service=Mock(),
            db=session,
            _=cast(Any, None),
        )
    engine.dispose()

    assert len(seen) == 1 and seen[0] is not None
    assert seen[0].seed_until_space_needed is True


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (IndexerAccountUpdate(keep_seed_seconds=30 * 86400), {"insane"}),
        (IndexerAccountUpdate(keep_seed_seconds=60), {"ncore", "insane"}),
    ],
)
def test_indexer_rule_change_clears_only_its_marks(db, payload, expected):
    account = SimpleNamespace(hit_and_run=None, keep_seed_seconds=60)

    def update(_: str, data: IndexerAccountUpdate) -> SimpleNamespace:
        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(account, key, value)
        return account

    service = IndexersService(
        indexer_definitions_service=Mock(),
        indexer_accounts_service=Mock(
            get_by_id=Mock(return_value=account), update=update
        ),
        torrents_service=cast(
            Any,
            SimpleNamespace(clear_evictable=TorrentRepository(db).clear_evictable),
        ),
        settings_service=Mock(),
    )
    asyncio.run(service.update("ncore", payload))
    assert evictable(db) == expected
