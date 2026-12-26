import asyncio
import threading
from collections.abc import Generator
from typing import Any, cast
from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.common.database import Base
from app.modules.indexer_accounts.models import IndexerAccountModel
from app.modules.indexer_accounts.repository import IndexerAccountsRepository
from app.modules.indexer_accounts.service import IndexerAccountsService
from app.modules.indexer_definitions.base_indexer_definition import (
    BaseIndexerDefinition,
)
from app.modules.indexer_definitions.exceptions import (
    AuthenticationException,
    AuthenticationOtherException,
)
from app.modules.indexer_definitions.integrations.bithumen import (
    BithumenIndexerDefinition,
)
from app.modules.indexer_definitions.integrations.filelist import (
    FilelistIndexerDefinition,
)
from app.modules.indexer_definitions.integrations.huntorrent import (
    HunTorrentIndexerDefinition,
)
from app.modules.indexer_definitions.integrations.insane import (
    InsaneIndexerDefinition,
)
from app.modules.indexer_definitions.integrations.iptorrents import (
    IptorrentsIndexerDefinition,
)
from app.modules.indexer_definitions.schemas.internal import (
    AuthError,
    IndexerDefinitionFindTorrentsResult,
    IndexerDefinitionLogin,
    IndexerDefinitionLoginPayload,
    IndexerDefinitionTorrent,
)
from app.modules.indexers.schemas.internal import IndexerCredentialsUpdate
from app.modules.indexers.service import IndexersService

INDEXER_ID = "fake"
OLD_COOKIES = {"session": "old-session"}


class FakeIndexerDefinition(BaseIndexerDefinition):
    """Hálózat nélküli indexer: csak a `good-password` jelszóval enged be."""

    def __init__(self, storage: "FakeStorage") -> None:
        super().__init__(storage)
        self.login_payloads: list[IndexerDefinitionLoginPayload] = []
        self.login_gate: asyncio.Event | None = None
        self.login_started = asyncio.Event()

    @property
    def id(self) -> str:
        return INDEXER_ID

    @property
    def name(self) -> str:
        return "Fake"

    @property
    def url(self) -> str:
        return "https://fake.invalid"

    @property
    def login_path(self) -> str:
        return "/login"

    @property
    def details_path(self) -> str:
        return "/details/{torrent_id}"

    @property
    def requires_full_download(self) -> bool:
        return False

    def _detect_authentication_error(self, response: httpx.Response) -> AuthError:
        return None

    async def _login(self, payload: IndexerDefinitionLoginPayload) -> httpx.Response:
        self.login_payloads.append(payload)
        self.login_started.set()
        if self.login_gate is not None:
            await self.login_gate.wait()
        if payload.password != "good-password":
            raise AuthenticationException("Hibás felhasználónév vagy jelszó.")
        self._client.cookies.set("session", f"{payload.username}-new-session")
        return httpx.Response(200)

    async def _fetch_torrents(
        self, imdb_id: str, page: int | None = None
    ) -> IndexerDefinitionFindTorrentsResult:
        return IndexerDefinitionFindTorrentsResult()

    async def _fetch_torrent(self, torrent_id: str) -> IndexerDefinitionTorrent | None:
        return None

    async def _fetch_hit_and_run_ids(self) -> list[str]:
        return []


class FakeStorage:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def get_credentials(self, indexer_id: str) -> IndexerDefinitionLogin | None:
        with self._session_factory() as db:
            model = db.get(IndexerAccountModel, indexer_id)
            if model is None:
                return None
            return IndexerDefinitionLogin(
                username=model.username,
                password=model.password,
                totp_secret=model.totp_secret,
                cookies=model.cookies,
            )

    def save_cookies(self, indexer_id: str, cookies: dict[str, str]) -> None:
        with self._session_factory() as db:
            model = db.get(IndexerAccountModel, indexer_id)
            if model is not None:
                model.cookies = cookies
                db.commit()


class FakeIndexerDefinitionsService:
    def __init__(self, definition: FakeIndexerDefinition) -> None:
        self._definition = definition

    def get_by_id(self, indexer_id: str) -> FakeIndexerDefinition:
        if indexer_id != self._definition.id:
            raise HTTPException(status_code=404, detail="Nincs ilyen indexer!")
        return self._definition


@pytest.fixture
def session_factory() -> Generator[sessionmaker[Session], None, None]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with engine.connect() as connection:
        # Az indexer definíció sor nem kell a teszthez.
        connection.execute(text("PRAGMA foreign_keys=OFF"))
        connection.commit()

    factory = sessionmaker(bind=engine, expire_on_commit=False)

    with factory() as db:
        db.add(
            IndexerAccountModel(
                indexer_id=INDEXER_ID,
                username="old-user",
                password="old-password",
                totp_secret=None,
                hit_and_run=True,
                keep_seed_seconds=3600,
                download_full_torrent=True,
                cookies=OLD_COOKIES,
            )
        )
        db.commit()

    yield factory
    engine.dispose()


def make_service(
    session_factory: sessionmaker[Session],
    definition: FakeIndexerDefinition,
) -> tuple[IndexersService, Session]:
    db = session_factory()
    accounts_service = IndexerAccountsService(
        IndexerAccountsRepository(db),
        cast(Any, None),
    )
    service = IndexersService(
        indexer_definitions_service=cast(
            Any, FakeIndexerDefinitionsService(definition)
        ),
        indexer_accounts_service=accounts_service,
        torrents_service=cast(Any, None),
        settings_service=cast(Any, None),
    )
    return service, db


def load_account(session_factory: sessionmaker[Session]) -> IndexerAccountModel:
    with session_factory() as db:
        model = db.get(IndexerAccountModel, INDEXER_ID)
        assert model is not None
        return model


def test_unknown_indexer_account_returns_404(session_factory):
    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))
        service, db = make_service(session_factory, definition)

        with session_factory() as other_db:
            other_db.query(IndexerAccountModel).delete()
            other_db.commit()

        with pytest.raises(HTTPException) as exc_info:
            await service.update_credentials(
                INDEXER_ID,
                IndexerCredentialsUpdate(username="old-user", password="good-password"),
            )

        assert exc_info.value.status_code == 404
        assert definition.login_payloads == []
        db.close()

    asyncio.run(scenario())


def test_wrong_password_keeps_credentials_and_restores_cookies(session_factory):
    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))
        service, db = make_service(session_factory, definition)
        assert definition.cookies == OLD_COOKIES

        with pytest.raises(HTTPException) as exc_info:
            await service.update_credentials(
                INDEXER_ID,
                IndexerCredentialsUpdate(username="old-user", password="bad"),
            )
        db.commit()
        db.close()

        assert exc_info.value.status_code == 400
        # Csak a próbabejelentkezés ment ki, visszaállító bejelentkezés nem.
        assert [p.password for p in definition.login_payloads] == ["bad"]
        assert definition.cookies == OLD_COOKIES

        account = load_account(session_factory)
        assert account.username == "old-user"
        assert account.password == "old-password"
        assert account.cookies == OLD_COOKIES

    asyncio.run(scenario())


def test_successful_update_keeps_account_settings(session_factory):
    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))
        service, db = make_service(session_factory, definition)

        result = await service.update_credentials(
            INDEXER_ID,
            IndexerCredentialsUpdate(
                username="old-user",
                password="good-password",
                totp_secret=None,
            ),
        )
        db.commit()
        db.close()

        assert result.password == "good-password"
        assert result.has_totp is False

        account = load_account(session_factory)
        assert account.username == "old-user"
        assert account.password == "good-password"
        assert account.cookies == {"session": "old-user-new-session"}
        assert account.hit_and_run is True
        assert account.keep_seed_seconds == 3600
        assert account.download_full_torrent is True
        assert definition.cookies == {"session": "old-user-new-session"}

    asyncio.run(scenario())


def test_relogin_waits_for_credentials_update_instead_of_using_old_credentials(
    session_factory,
):
    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))
        definition.login_gate = asyncio.Event()
        service, db = make_service(session_factory, definition)

        update_task = asyncio.create_task(
            service.update_credentials(
                INDEXER_ID,
                IndexerCredentialsUpdate(username="old-user", password="good-password"),
            )
        )
        await definition.login_started.wait()

        # Egy párhuzamos kérés AuthSessionError miatt relogint indít.
        relogin_task = asyncio.create_task(definition.relogin())
        await asyncio.sleep(0)
        assert not relogin_task.done()

        definition.login_gate.set()
        await update_task
        await relogin_task
        db.commit()
        db.close()

        # A relogin nem jelentkezett be a régi adatokkal, az új session maradt.
        assert [p.password for p in definition.login_payloads] == ["good-password"]
        assert definition.cookies == {"session": "old-user-new-session"}
        assert load_account(session_factory).cookies == {
            "session": "old-user-new-session"
        }

    asyncio.run(scenario())


def test_credentials_update_waits_for_running_relogin(session_factory):
    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))
        definition.login_gate = asyncio.Event()
        service, db = make_service(session_factory, definition)

        # A tárolt (régi) jelszó már nem jó, a relogin el fog hasalni.
        relogin_task = asyncio.create_task(definition.relogin())
        await definition.login_started.wait()

        update_task = asyncio.create_task(
            service.update_credentials(
                INDEXER_ID,
                IndexerCredentialsUpdate(username="old-user", password="good-password"),
            )
        )
        await asyncio.sleep(0)
        assert len(definition.login_payloads) == 1

        definition.login_gate.set()
        with pytest.raises(AuthenticationException):
            await relogin_task
        await update_task
        db.commit()
        db.close()

        assert [p.password for p in definition.login_payloads] == [
            "old-password",
            "good-password",
        ]
        assert load_account(session_factory).password == "good-password"

    asyncio.run(scenario())


def test_failed_save_restores_cookies(session_factory, monkeypatch):
    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))
        service, db = make_service(session_factory, definition)

        def fail(*_: Any) -> None:
            raise RuntimeError("database is locked")

        monkeypatch.setattr(
            service._indexer_accounts_service, "update_credentials", fail
        )

        with pytest.raises(RuntimeError):
            await service.update_credentials(
                INDEXER_ID,
                IndexerCredentialsUpdate(username="old-user", password="good-password"),
            )
        db.close()

        assert definition.cookies == OLD_COOKIES
        assert definition._login_in_progress is None

    asyncio.run(scenario())


def test_cancelled_update_restores_cookies(session_factory):
    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))
        definition.login_gate = asyncio.Event()
        service, db = make_service(session_factory, definition)

        update_task = asyncio.create_task(
            service.update_credentials(
                INDEXER_ID,
                IndexerCredentialsUpdate(username="old-user", password="good-password"),
            )
        )
        await definition.login_started.wait()
        update_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await update_task
        db.close()

        assert definition.cookies == OLD_COOKIES
        assert definition._login_in_progress is None

    asyncio.run(scenario())


def test_cancelled_waiter_does_not_break_credentials_update(session_factory):
    """A keresések időkorlátja a várakozó relogint megszakíthatja."""

    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))

        async with definition.exclusive_login():
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(definition.relogin(), timeout=0.01)

        assert definition._login_in_progress is None

    asyncio.run(scenario())


def test_cancelled_relogin_releases_waiters(session_factory):
    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))
        definition.login_gate = asyncio.Event()

        leader = asyncio.create_task(definition.relogin())
        await definition.login_started.wait()

        async def update() -> None:
            async with definition.exclusive_login():
                pass

        update_task = asyncio.create_task(update())
        waiter = asyncio.create_task(definition.relogin())
        await asyncio.sleep(0)
        leader.cancel()

        await asyncio.wait_for(update_task, timeout=1)
        with pytest.raises(AuthenticationOtherException):
            await asyncio.wait_for(waiter, timeout=1)

    asyncio.run(scenario())


def test_restore_handles_same_cookie_name_on_multiple_domains(session_factory):
    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))
        # Az oldal saját domainnel frissíti az adatbázisból betöltött cookie-t.
        definition._client.cookies.set("session", "refreshed", domain="fake.invalid")
        before = {(c.domain, c.name, c.value) for c in definition._client.cookies.jar}
        assert len(before) == 2
        service, db = make_service(session_factory, definition)

        with pytest.raises(HTTPException):
            await service.update_credentials(
                INDEXER_ID,
                IndexerCredentialsUpdate(username="old-user", password="bad"),
            )
        db.close()

        after = {(c.domain, c.name, c.value) for c in definition._client.cookies.jar}
        assert after == before

    asyncio.run(scenario())


@pytest.mark.parametrize("accepted", [True, False])
def test_filelist_login_form_does_not_deadlock(accepted):
    """A FileList login előbb lekéri a /login.php űrlapot, ami nem session hiba."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/takelogin.php":
            target = "/browse.php" if accepted else "/login.php"
            return httpx.Response(302, headers={"location": target})
        if request.url.path == "/login.php":
            return httpx.Response(
                200, html='<form><input name="username"><input name="validator"></form>'
            )
        return httpx.Response(200, html="ok")

    async def scenario() -> None:
        definition = FilelistIndexerDefinition()
        definition._client._transport = httpx.MockTransport(handler)
        definition._client._mounts = {}

        async def login() -> None:
            async with definition.exclusive_login():
                await definition.login(
                    IndexerDefinitionLogin(username="user", password="password")
                )

        if accepted:
            await asyncio.wait_for(login(), timeout=2)
        else:
            with pytest.raises(AuthenticationException):
                await asyncio.wait_for(login(), timeout=2)
        await definition.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("definition_class", "login_page"),
    [
        (InsaneIndexerDefinition, "/login.php"),
        (BithumenIndexerDefinition, "/login.php"),
        (HunTorrentIndexerDefinition, "/login/"),
        (IptorrentsIndexerDefinition, "/login.php"),
    ],
)
def test_expired_session_after_failed_update_skips_cleanup(
    definition_class, login_page
):
    """Lejárt session mellett a H&R lekérés nem adhat üres listát, mert a
    takarítás akkor a teljesítetlen torrenteket is törölhetné."""
    requested = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == login_page:
            requested.set()
            return httpx.Response(200, html="<form id='loginForm'></form>")
        return httpx.Response(302, headers={"location": login_page})

    async def scenario() -> None:
        definition = definition_class(None)
        if isinstance(definition, BithumenIndexerDefinition):
            definition._cached_user_id = "1"
        definition._client._transport = httpx.MockTransport(handler)
        definition._client._mounts = {}

        torrents_service = Mock()
        service = IndexersService(
            indexer_definitions_service=Mock(get_by_id=Mock(return_value=definition)),
            indexer_accounts_service=Mock(),
            torrents_service=torrents_service,
            settings_service=Mock(),
        )
        cleanup = service.cleanup_torrent_by_rules(
            cast(
                Any,
                Mock(
                    indexer_id=definition.id, hit_and_run=True, keep_seed_seconds=None
                ),
            ),
            cast(Any, Mock(hit_and_run=True, keep_seed_seconds=0)),
        )

        cleanup_task = asyncio.create_task(cleanup)
        with pytest.raises(AuthenticationException):
            async with definition.exclusive_login():
                await asyncio.wait_for(requested.wait(), timeout=2)
                await asyncio.sleep(0.01)
                assert not cleanup_task.done()
                raise AuthenticationException("Hibás új jelszó.")

        await asyncio.wait_for(cleanup_task, timeout=2)
        torrents_service.cleanup_tracker_torrents.assert_not_called()
        await definition.close()

    asyncio.run(scenario())


def test_credentials_are_committed_before_lock_is_released(session_factory, tmp_path):
    """A relogin külön kapcsolaton olvas, ezért itt valódi adatbázisfájl kell."""
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    with session_factory() as db:
        with engine.connect() as connection:
            connection.execute(text("PRAGMA foreign_keys=OFF"))
            table = Base.metadata.tables["indexer_accounts"]
            row = db.execute(table.select()).mappings().one()
            connection.execute(table.insert().values(**row))
            connection.commit()
    file_factory = sessionmaker(bind=engine, expire_on_commit=False)

    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(file_factory))
        service, db = make_service(file_factory, definition)

        await service.update_credentials(
            INDEXER_ID,
            IndexerCredentialsUpdate(username="new-user", password="good-password"),
        )
        # A kérés adatbázis-sessionje még nyitva van.
        await definition.relogin()
        db.close()

        assert [p.username for p in definition.login_payloads] == [
            "new-user",
            "new-user",
        ]

    asyncio.run(scenario())
    engine.dispose()


def test_failed_commit_restores_cookies(session_factory, monkeypatch):
    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))
        service, db = make_service(session_factory, definition)

        def fail() -> None:
            raise RuntimeError("database is locked")

        monkeypatch.setattr(db, "commit", fail)

        with pytest.raises(RuntimeError):
            await service.update_credentials(
                INDEXER_ID,
                IndexerCredentialsUpdate(username="old-user", password="good-password"),
            )
        db.rollback()
        db.close()

        assert definition.cookies == OLD_COOKIES
        assert load_account(session_factory).password == "old-password"

    asyncio.run(scenario())


def test_bithumen_login_resets_cached_user_id():
    """Fiókváltás után nem a régi felhasználó H&R listáját kell lekérni."""

    async def scenario() -> None:
        definition = BithumenIndexerDefinition(None)
        definition._client._transport = httpx.MockTransport(
            lambda _: httpx.Response(200, html="ok")
        )
        definition._client._mounts = {}
        definition._cached_user_id = "1"

        await definition.login(
            IndexerDefinitionLogin(username="new-user", password="password")
        )

        assert definition._cached_user_id is None
        await definition.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("status_code", [403, 429, 503])
def test_login_rejects_error_page(status_code):
    """Hibaoldal (pl. Cloudflare) után nem írhatjuk felül a működő adatokat."""

    async def scenario() -> None:
        definition = BithumenIndexerDefinition(None)
        definition._client._transport = httpx.MockTransport(
            lambda _: httpx.Response(status_code, html="Just a moment...")
        )
        definition._client._mounts = {}

        with pytest.raises(AuthenticationOtherException):
            await definition.login(
                IndexerDefinitionLogin(username="user", password="password")
            )
        await definition.close()

    asyncio.run(scenario())


def test_cancel_during_commit_keeps_client_and_database_in_sync(
    session_factory, monkeypatch
):
    async def scenario() -> None:
        definition = FakeIndexerDefinition(FakeStorage(session_factory))
        service, db = make_service(session_factory, definition)
        loop = asyncio.get_running_loop()
        commit_started = asyncio.Event()
        commit_gate = threading.Event()
        original_commit = db.commit

        def slow_commit() -> None:
            loop.call_soon_threadsafe(commit_started.set)
            commit_gate.wait(timeout=2)
            original_commit()

        monkeypatch.setattr(db, "commit", slow_commit)

        update_task = asyncio.create_task(
            service.update_credentials(
                INDEXER_ID,
                IndexerCredentialsUpdate(username="new-user", password="good-password"),
            )
        )
        await asyncio.wait_for(commit_started.wait(), timeout=2)
        update_task.cancel()
        await asyncio.sleep(0.01)
        assert not update_task.done()

        commit_gate.set()
        with pytest.raises(asyncio.CancelledError):
            await update_task
        db.close()

        account = load_account(session_factory)
        assert account.username == "new-user"
        assert definition.cookies == account.cookies

    asyncio.run(scenario())
