import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar

import httpx
import pydash
from pyotp.totp import TOTP

from app.modules.indexer_definitions.exceptions import (
    AuthenticationException,
    AuthenticationOtherException,
    CredentialsRequiredException,
    IndexerDefinitionException,
)
from app.modules.indexer_definitions.protocols import IndexerAccountStorage
from app.modules.indexer_definitions.schemas.internal import (
    AuthCredentialError,
    AuthError,
    AuthOtherError,
    AuthSessionError,
    IndexerDefinitionFindTorrentsResult,
    IndexerDefinitionLogin,
    IndexerDefinitionLoginPayload,
    IndexerDefinitionTorrent,
)

_TORRENTS_LIMIT = 300

# Igaz, ha az aktuális task épp bejelentkezést hajt végre. Az ilyenkor indított
# kérések nem indíthatnak újra-bejelentkezést, mert önmagukra várnának.
_login_running: ContextVar[bool] = ContextVar("login_running", default=False)

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/141.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;"
        "q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,"
        "application/signed-exchange;v=b3;q=0.7"
    ),
}


class IndexerClient(httpx.AsyncClient):
    def __init__(self, definition: "BaseIndexerDefinition", *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._definition = definition

    async def request(
        self, method: str, url: httpx.URL | str, **kwargs
    ) -> httpx.Response:
        # Concurrency limit (szemafor) kezelése
        async with self._definition._semaphore:
            response = await super().request(method, url, **kwargs)
        # Hitelesítési hibák detektálása a kliens szintű válaszon
        auth_error = self._definition._detect_authentication_error(response)

        match auth_error:
            case AuthSessionError() if _login_running.get():
                # A bejelentkező űrlap lekérése a login része, de ha az adatok
                # elküldése után is a login oldalon vagyunk, a belépés sikertelen.
                if method.upper() != "GET":
                    raise AuthenticationException(
                        f"Sikertelen bejelentkezés a(z) {self._definition.name} fiókba."
                    )
            case AuthSessionError():
                # Újra-bejelentkezés (a cookie-k frissülnek a kliensben)
                await self._definition.relogin()

                # Kérés újraindítása (az új cookie-k automatikusan bekerülnek!)
                async with self._definition._semaphore:
                    response = await super().request(method, url, **kwargs)

                # Ha a megismételt kérés is a login oldalra fut, azt nem adhatjuk
                # vissza: üres találatnak látszana, és az üres H&R lista miatt a
                # takarítás teljesítetlen torrenteket is törölhetne.
                self._raise_for_auth_error(
                    self._definition._detect_authentication_error(response)
                )
            case _:
                self._raise_for_auth_error(auth_error)

        return response

    def _raise_for_auth_error(self, auth_error: AuthError) -> None:
        match auth_error:
            case AuthSessionError():
                raise AuthenticationException(
                    f"A(z) {self._definition.name} munkamenete lejárt, és nem sikerült megújítani."
                )
            case AuthCredentialError(message=message):
                raise AuthenticationException(
                    message
                    or f"Sikertelen bejelentkezés a(z) {self._definition.name} fiókba."
                )
            case AuthOtherError(message=message):
                raise AuthenticationOtherException(message)
            case None:
                pass


class BaseIndexerDefinition(ABC):
    def __init__(
        self,
        indexer_account_storage: IndexerAccountStorage | None = None,
    ):
        self.logger = logging.getLogger(self.__class__.__name__)
        self._indexer_account_storage = indexer_account_storage

        self._semaphore = asyncio.Semaphore(self.max_concurrent)
        self._login_in_progress: asyncio.Future | None = None

        self._client = IndexerClient(
            definition=self,
            base_url=self.url,
            follow_redirects=True,
            headers=_DEFAULT_HEADERS,
            timeout=20.0,
        )

        if indexer_account_storage:
            try:
                account = indexer_account_storage.get_credentials(self.id)
                if account and account.cookies:
                    self._client.cookies.update(account.cookies)
            except Exception as e:
                self.logger.error(
                    "Failed to load persisted cookies for %s: %s", self.name, e
                )

    @property
    def cookies(self) -> dict[str, str]:
        """A kliens jelenlegi session cookie-jai."""
        return dict(self._client.cookies)

    @property
    def max_concurrent(self) -> int:
        """Max egyidejű HTTP kérések száma."""
        return 5

    # --- Absztrakt tulajdonságok ---

    @property
    @abstractmethod
    def id(self) -> str:
        """Az indexer egyedi azonosítója (pl. 'ncore')."""

    @property
    @abstractmethod
    def name(self) -> str:
        """A indexer megjelenített neve (pl. 'nCore')."""

    @property
    @abstractmethod
    def url(self) -> str:
        """A indexer alap URL-je (pl. 'https://ncore.pro')."""

    @property
    @abstractmethod
    def login_path(self) -> str:
        """A bejelentkezési útvonal (pl. '/login.php')."""

    @property
    @abstractmethod
    def details_path(self) -> str:
        """A torrent adatlap útvonala (pl. '/torrents.php?action=details&id={torrent_id}')."""

    @property
    @abstractmethod
    def requires_full_download(self) -> bool:
        """Szükséges-e a teljes .torrent letöltés a seedeléshez."""

    @property
    def disabled(self) -> bool:
        """Letiltott-e az indexer integráció (pl. törött működés miatt)."""
        return False

    @property
    def supports_totp(self) -> bool:
        """Támogatja-e az indexer a TOTP (2FA) bejelentkezést."""
        return False

    # --- Absztrakt üzleti metódusok ---

    @abstractmethod
    def _detect_authentication_error(self, response: httpx.Response) -> AuthError:
        """
        Kiszűri és detektálja a hitelesítési vagy munkamenet hibákat az httpx válasz alapján.

        Implementálandó:
        - Ha a kérés a login oldalra irányított és nem oda indítottuk: SESSION_ERROR
        - Ha a bejelentkezés közvetlenül meghiúsult: CREDENTIAL_ERROR
        - Egyéb esetben: None
        """

    @abstractmethod
    async def _login(self, payload: IndexerDefinitionLoginPayload) -> httpx.Response:
        """Végrehajtja a tényleges POST bejelentkezési kérést a indexer felé."""

    @abstractmethod
    async def _fetch_torrents(
        self, imdb_id: str, page: int | None = None
    ) -> IndexerDefinitionFindTorrentsResult:
        """
        Keresést hajt végre a indexer-en és visszaadja a találatokat.

        Visszatér:
        - torrents: a talált torrentek listája IndexerDefinitionTorrent-ként
        - next_page: a következő oldal száma, ha van; egyébként None
        """

    @abstractmethod
    async def _fetch_torrent(self, torrent_id: str) -> IndexerDefinitionTorrent | None:
        """Lekéri egy konkrét torrent részletes adatait az azonosítója alapján."""

    @abstractmethod
    async def _fetch_hit_and_run_ids(self) -> list[str]:
        """Lekéri a Hit 'n' Run listán lévő torrent azonosítókat."""

    # --- Megvalósított publikus API ---

    async def login(
        self,
        credential: IndexerDefinitionLogin | None = None,
    ) -> None:
        """
        A NestJS login() megfelelője.

        Ha nem adunk meg hitelesítési adatot, az account_storage-ból olvassa ki.
        """
        is_first_login = credential is not None
        if not credential:
            if not self._indexer_account_storage:
                raise CredentialsRequiredException(
                    f"{self.name} hitelesítési információk nincsenek megadva."
                )
            credential = await asyncio.to_thread(
                self._indexer_account_storage.get_credentials, self.id
            )

        if not credential:
            raise CredentialsRequiredException(
                f"{self.name} hitelesítési információk nincsenek megadva."
            )

        self._client.cookies.clear()

        totp_code: str | None = None
        if credential.totp_secret:
            try:
                totp_code = TOTP(credential.totp_secret).now()
            except Exception:
                raise AuthenticationException(
                    "Érvénytelen 2FA titkos kulcs (TOTP) formátum."
                )

        login_token = _login_running.set(True)
        try:
            response = await self._login(
                IndexerDefinitionLoginPayload(
                    username=credential.username,
                    password=credential.password,
                    totp_code=totp_code,
                )
            )
        finally:
            _login_running.reset(login_token)

        # Tiltás, Cloudflare vagy karbantartás: nem derült ki, jók-e az adatok,
        # ezért nem tekinthetjük sikeres bejelentkezésnek.
        if response.status_code in (403, 429) or response.is_server_error:
            raise AuthenticationOtherException(
                f"A(z) {self.name} jelenleg nem érhető el (HTTP {response.status_code}), próbáld újra később!"
            )

        if not is_first_login and self._indexer_account_storage:
            try:
                await asyncio.to_thread(
                    self._indexer_account_storage.save_cookies,
                    self.id,
                    dict(self._client.cookies),
                )
            except Exception as e:
                self.logger.error(
                    "Failed to save persisted cookies for %s: %s", self.name, e
                )

    async def find_torrents_by_imdb_id(
        self, imdb_id: str
    ) -> list[IndexerDefinitionTorrent]:
        return await self._find_all(imdb_id, None, [])

    async def find_torrent_by_id(
        self, torrent_id: str
    ) -> IndexerDefinitionTorrent | None:
        try:
            return await self._fetch_torrent(torrent_id)
        except Exception as e:
            error_msg = f"{self.name} nem érhető el vagy megváltozott a struktúrája."
            self.logger.error(error_msg, exc_info=e)
            raise IndexerDefinitionException(error_msg) from e

    async def download_torrent(self, download_url: str) -> bytes:
        try:
            response = await self._client.get(download_url)
            response.raise_for_status()
            return response.content
        except Exception as e:
            self.logger.error(
                f'‼️ Hiba történt a(z) "[{self.name}] - {download_url}" torrent letöltése közben.',
                exc_info=e,
            )
            raise

    async def find_hit_and_run_ids(self) -> list[str]:
        try:
            return await self._fetch_hit_and_run_ids()
        except Exception as e:
            error_msg = f"{self.name} nem érhető el vagy megváltozott a struktúrája."
            self.logger.error(error_msg, exc_info=e)
            raise IndexerDefinitionException(error_msg) from e

    async def _find_all(
        self,
        imdb_id: str,
        page: int | None,
        accumulator: list[IndexerDefinitionTorrent],
    ) -> list[IndexerDefinitionTorrent]:
        if len(accumulator) > _TORRENTS_LIMIT:
            return accumulator

        try:
            result = await self._fetch_torrents(imdb_id, page)
            accumulator.extend(result.torrents)

            if result.next_page is not None:
                return await self._find_all(imdb_id, result.next_page, accumulator)

            return pydash.uniq_by(
                (torrent for torrent in accumulator if torrent.imdb_id == imdb_id),
                lambda torrent: torrent.torrent_id,
            )
        except Exception as e:
            error_msg = f"{self.name} nem érhető el vagy megváltozott a struktúrája."
            self.logger.exception(error_msg)
            raise IndexerDefinitionException(error_msg) from e

    @asynccontextmanager
    async def exclusive_login(self) -> AsyncIterator[None]:
        """
        Kizárólagos bejelentkezési blokk (pl. belépési adatok cseréjéhez).

        Megvárja a folyamatban lévő újra-bejelentkezést, majd a blokk végéig
        foglalja a `_login_in_progress` helyet. Így a közben `AuthSessionError`-t
        kapó kérések nem jelentkeznek be a (még) tárolt régi adatokkal, hanem
        megvárják a blokk végét, és az akkori session-nel próbálkoznak újra.

        Ha a blokk bármilyen okból megszakad (hibás adatok, sikertelen mentés,
        megszakított kérés), hálózati kérés nélkül visszaáll az előző session.
        """
        while self._login_in_progress is not None:
            # Csak a befejeződésére várunk: a futó relogin hibája a saját hívóját
            # érinti, a mi megszakításunk pedig nem szakíthatja meg a közös future-t.
            await asyncio.wait({self._login_in_progress})

        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._login_in_progress = future

        # A teljes cookie objektumokat mentjük: a név-érték párokban elveszne a
        # domain, és azonos nevű cookie-knál a dict-té alakítás hibát is dobna.
        previous_cookies = list(self._client.cookies.jar)

        try:
            yield
        except BaseException:
            self._client.cookies.clear()
            for cookie in previous_cookies:
                self._client.cookies.jar.set_cookie(cookie)
            raise
        finally:
            # A várakozók a blokk eredményétől függetlenül az aktuális
            # session-nel ismétlik meg a kérést, ezért mindig sikerrel zárjuk.
            future.set_result(None)
            self._login_in_progress = None

    async def relogin(self) -> None:
        """
        Kezeli a párhuzamos újra-bejelentkezések összevonását.

        Több egyidejű SESSION_ERROR esetén
        csak egyszer fut le a bejelentkezés, a többi kérés megvárja azt.
        """
        if self._login_in_progress is not None:
            # A shield nélkül egy várakozó megszakítása (pl. keresési időtúllépés)
            # a közös future-t is megszakítaná.
            await asyncio.shield(self._login_in_progress)
            return

        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._login_in_progress = future

        try:
            self.logger.info(f"🔄 {self.name} session frissítése.")
            await self.login()
            future.set_result(None)
        except BaseException as e:
            # Megszakításkor is le kell zárni, különben a várakozók beragadnának.
            future.set_exception(
                e
                if isinstance(e, Exception)
                else AuthenticationOtherException(
                    f"A(z) {self.name} bejelentkezés megszakadt, próbáld újra!"
                )
            )
            # Várakozó nélkül se kerüljön "never retrieved" hiba a naplóba.
            future.exception()
            raise
        finally:
            self._login_in_progress = None

    async def close(self) -> None:
        """Lezárja a HTTP hálózati kapcsolatokat (alkalmazás leállásakor)."""
        await self._client.aclose()
