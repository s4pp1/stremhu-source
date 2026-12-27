from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy.orm import Session

from app.common.database import get_db
from app.modules.auth.dependencies import SessionGuard
from app.modules.indexers.dependencies import get_indexers_service
from app.modules.indexers.service import IndexersService
from app.modules.roles.constants import UserRoleKey
from app.modules.roles.schemas.api import RoleResponse
from app.modules.settings.dependencies import get_settings_service
from app.modules.settings.schemas.api import (
    SystemSettingsResponse,
    SystemSettingsUpdateRequest,
)
from app.modules.settings.schemas.internal import SystemSettings
from app.modules.settings.service import SettingsService
from app.modules.storage.background_tasks import run_storage_check
from app.modules.storage.dependencies import get_storage_service
from app.modules.storage.schemas.api import StorageStatusResponse
from app.modules.storage.service import StorageService
from app.modules.system.dependencies import get_system_service
from app.modules.system.schemas.api import SystemStatusResponse
from app.modules.system.service import SystemService
from app.modules.torrent_files.dependencies import get_torrent_files_service
from app.modules.torrent_files.service import TorrentFilesService
from app.modules.torrents.dependencies import get_torrents_service
from app.modules.torrents.service import TorrentsService
from app.modules.users.models import UserModel

router = APIRouter(
    prefix="/system",
    tags=["System"],
)


@router.get(
    "/roles",
    response_model=list[RoleResponse],
)
def get_roles(
    system_service: Annotated[SystemService, Depends(get_system_service)],
):
    return system_service.get_roles()


@router.get(
    "/status",
    response_model=SystemStatusResponse,
)
def get_status(
    system_service: Annotated[SystemService, Depends(get_system_service)],
):
    return system_service.status()


@router.get(
    "/settings",
    response_model=SystemSettingsResponse,
)
def get_settings(
    settings_service: Annotated[SettingsService, Depends(get_settings_service)],
    _: Annotated[UserModel, Depends(SessionGuard([UserRoleKey.ADMIN]))],
):
    return settings_service.get_system()


@router.put(
    "/settings",
    response_model=SystemSettingsResponse,
)
def update_settings(
    payload: SystemSettingsUpdateRequest,
    background_tasks: BackgroundTasks,
    settings_service: Annotated[SettingsService, Depends(get_settings_service)],
    torrents_service: Annotated[TorrentsService, Depends(get_torrents_service)],
    db: Annotated[Session, Depends(get_db)],
    _: Annotated[UserModel, Depends(SessionGuard([UserRoleKey.ADMIN]))],
):
    previous = settings_service.find_system() or SystemSettings()
    system_settings = settings_service.save_system(payload)

    if (previous.hit_and_run, previous.keep_seed_seconds) != (
        system_settings.hit_and_run,
        system_settings.keep_seed_seconds,
    ):
        # A korábbi szabály szerint törölhetőnek jelölt torrentek az új szerint
        # védettek lehetnek: a következő takarítás jelöli újra őket.
        torrents_service.clear_evictable()

    # Tárhely korlát vagy seed mód változásakor azonnal ellenőrizzük a helyet,
    # nem várjuk meg az 5 percenkénti ellenőrzést.
    if payload.model_fields_set & {"storage_limit_bytes", "seed_until_space_needed"}:
        # A háttérfeladat a `get_db` lezárása előtt, külön sessionben fut, ezért
        # commit nélkül még a régi beállításokat és jelöléseket látná.
        db.commit()
        background_tasks.add_task(run_storage_check)

    return system_settings


@router.get(
    "/storage",
    response_model=StorageStatusResponse,
)
def get_storage(
    storage_service: Annotated[StorageService, Depends(get_storage_service)],
    _: Annotated[UserModel, Depends(SessionGuard([UserRoleKey.ADMIN]))],
):
    return storage_service.get_status()


@router.post(
    "/torrent-files/cleanup",
)
def torrent_files_cleanup(
    torrent_files_service: Annotated[
        TorrentFilesService, Depends(get_torrent_files_service)
    ],
    _: Annotated[UserModel, Depends(SessionGuard([UserRoleKey.ADMIN]))],
):
    torrent_files_service.run_retention_cleanup(retention_seconds=0)


@router.post(
    "/indexers/cleanup",
)
async def indexers_cleanup(
    indexers_service: Annotated[IndexersService, Depends(get_indexers_service)],
    _: Annotated[UserModel, Depends(SessionGuard([UserRoleKey.ADMIN]))],
):
    await indexers_service.cleanup_torrents_by_rules()


@router.post(
    "/restart",
)
def restart(
    background_tasks: BackgroundTasks,
    system_service: Annotated[SystemService, Depends(get_system_service)],
    _: Annotated[UserModel, Depends(SessionGuard([UserRoleKey.ADMIN]))],
):
    background_tasks.add_task(system_service.restart)
