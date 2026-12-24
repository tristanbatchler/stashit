import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import aiofiles
from argon2 import PasswordHasher
from argon2.exceptions import HashingError, VerifyMismatchError
from fastapi import (
    APIRouter,
    Body,
    HTTPException,
    Query,
    UploadFile,
)
from fastapi.responses import FileResponse
from psycopg import AsyncConnection
from psycopg.errors import UniqueViolation
from pydantic import SecretStr
from starlette.status import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_204_NO_CONTENT,
    HTTP_400_BAD_REQUEST,
    HTTP_401_UNAUTHORIZED,
    HTTP_403_FORBIDDEN,
    HTTP_404_NOT_FOUND,
    HTTP_410_GONE,
    HTTP_413_CONTENT_TOO_LARGE,
    HTTP_422_UNPROCESSABLE_CONTENT,
    HTTP_429_TOO_MANY_REQUESTS,
    HTTP_500_INTERNAL_SERVER_ERROR,
)

from ..db import models, query
from ..dependencies import CurrentUser, DBConn, IPAddr, stash_miss_limiter
from ..response_models import CreatedStash, Message, StashMetadata
from ..settings import settings
from ..slug_service import new_slug
from ..visitor import visitor_network

logger = logging.getLogger(Path(__file__).name)


router = APIRouter(prefix="/stashes")


@router.get(
    "/",
    status_code=HTTP_200_OK,
    response_model=Sequence[query.ListStashesRow],
    responses={HTTP_403_FORBIDDEN: {"model": Message}},
)
async def list_stashes(
    page: Annotated[int, Query(gt=0)],
    take: Annotated[int, Query(lt=settings.APP_MAX_PAGE_TAKE, gt=0)],
    db_conn: DBConn,
    current_user: CurrentUser,
    show_revoked: Annotated[bool, Query()] = False,
    show_expired: Annotated[bool, Query()] = False,
) -> Sequence[query.ListStashesRow]:
    if not current_user or not current_user.is_admin:
        raise HTTPException(HTTP_403_FORBIDDEN, "You are not allowed to list stashes")

    return await query.list_stashes(
        db_conn,
        limit=take,
        offset=(page - 1) * take,
        include_revoked=show_revoked,
        include_expired=show_expired,
    )


MAX_SLUG_ATTEMPTS = 10

# One message for every missing stash, so that it doesn't say which ones were revoked.
STASH_NOT_FOUND = "Stash does not exist by that slug"

password_hasher = PasswordHasher()


async def try_with_slug(
    operation: Callable[[int], Awaitable[None]],
    is_binary: bool,
    db_conn: AsyncConnection,
    ip_addr: str | None,
    user: models.User | None,
    expires_at: datetime | None = None,
    password: SecretStr | None = None,
) -> CreatedStash:
    if is_binary and user is None:
        raise HTTPException(HTTP_401_UNAUTHORIZED, "You must be logged in to do that")
    elif ip_addr is None:
        raise HTTPException(
            HTTP_401_UNAUTHORIZED, "Server could not determine your IP address"
        )

    for _ in range(MAX_SLUG_ATTEMPTS):
        slug = new_slug()
        try:
            async with db_conn.transaction():
                stash = await query.create_stash(
                    db_conn,
                    is_binary=is_binary,
                    slug=slug,
                    added_by_ip=ip_addr,
                    added_by_user_id=user.id_ if user else None,
                )
                if stash is None:
                    raise RuntimeError("stash insert returned no row")

                if expires_at is not None:
                    await query.create_stash_expiry(
                        db_conn, stash_id=stash.id_, expires_at=expires_at
                    )

                if password is not None:
                    try:
                        password_hash = password_hasher.hash(
                            password.get_secret_value()
                        )
                    except HashingError as e:
                        logger.error(e)
                        raise HTTPException(
                            HTTP_500_INTERNAL_SERVER_ERROR,
                            "Server could not generate password hash",
                        )
                    await query.create_stash_password_hash(
                        db_conn, stash_id=stash.id_, password_hash=password_hash
                    )

                await operation(stash.id_)
                return CreatedStash(
                    slug=stash.slug,
                    url=f"{settings.WEB_BASE_URL.rstrip('/')}/{stash.slug}",
                    is_protected=password is not None,
                    expires_at=expires_at,
                )
        except UniqueViolation:
            continue

    raise HTTPException(
        HTTP_500_INTERNAL_SERVER_ERROR, "Could not generate a unique slug"
    )


@router.delete(
    "/{slug}",
    status_code=HTTP_204_NO_CONTENT,
    responses={
        HTTP_403_FORBIDDEN: {"model": Message},
        HTTP_404_NOT_FOUND: {"model": Message},
    },
)
async def revoke_stash(
    slug: str,
    current_user: CurrentUser,
    db_conn: DBConn,
) -> None:
    if not current_user or not current_user.is_admin:
        raise HTTPException(
            HTTP_403_FORBIDDEN,
            "You are not allowed to do that",
        )

    file_path: str | None = None

    async with db_conn.transaction():
        stash = await query.create_stash_revocation(
            db_conn,
            slug=slug,
            revoked_by_user_id=current_user.id_,
        )

        if stash is None:
            raise HTTPException(
                HTTP_404_NOT_FOUND,
                "Stash does not exist by that slug, or is already revoked",
            )

        if stash.is_binary:
            file_path = await query.delete_stash_binary_path(
                db_conn,
                stash_id=stash.id_,
            )
        else:
            await query.delete_stash_text_content(
                db_conn,
                stash_id=stash.id_,
            )

    if file_path is not None:
        path = Path(file_path)

        try:
            path.unlink(missing_ok=True)

            if path.parent.exists() and not any(path.parent.iterdir()):
                path.parent.rmdir()
        except OSError:
            logger.exception(
                "Failed to delete revoked stash file: %s",
                path,
            )


@router.post("/text", status_code=HTTP_201_CREATED, response_model=CreatedStash)
async def add_text_stash(
    content: Annotated[str, Body()],
    db_conn: DBConn,
    ip_addr: IPAddr,
    current_user: CurrentUser,
    expires_at: datetime | None = None,
    password: Annotated[SecretStr | None, Body()] = None,
) -> CreatedStash:
    if ip_addr is None:
        raise HTTPException(
            status_code=HTTP_401_UNAUTHORIZED,
            detail="The server could not determine your IP address",
        )

    async def operation(stash_id: int):
        await query.create_stash_text_content(
            db_conn, stash_id=stash_id, content=content
        )

    return await try_with_slug(
        operation,
        is_binary=False,
        db_conn=db_conn,
        ip_addr=ip_addr,
        user=current_user,
        expires_at=expires_at,
        password=password,
    )


def maybe_raise_content_too_large_exception(current_bytes: int):
    max_bytes = settings.APP_MAX_UPLOAD_BYTES
    if current_bytes > max_bytes:
        raise HTTPException(
            HTTP_413_CONTENT_TOO_LARGE,
            f"Uploaded file exceeds the maximum allowed size ({max_bytes}B)",
        )


@router.post(
    "/file",
    status_code=HTTP_201_CREATED,
    response_model=CreatedStash,
    responses={
        HTTP_422_UNPROCESSABLE_CONTENT: {"model": Message},
        HTTP_413_CONTENT_TOO_LARGE: {"model": Message},
    },
)
async def add_binary_stash(
    file: UploadFile,
    db_conn: DBConn,
    ip_addr: IPAddr,
    current_user: CurrentUser,
    expires_at: datetime | None = None,
    password: Annotated[SecretStr | None, Body()] = None,
) -> CreatedStash:
    if current_user is None:
        raise HTTPException(
            status_code=HTTP_401_UNAUTHORIZED,
            detail="You must log in first (or your session is expired/invalid)",
        )
    if not current_user.is_admin:
        raise HTTPException(HTTP_403_FORBIDDEN, "Only admins can upload files")

    try:
        uploads_dir = settings.APP_UPLOADS_DIRECTORY

        if file.filename is None:
            raise HTTPException(
                HTTP_422_UNPROCESSABLE_CONTENT,
                "The uploaded file must have a valid filename",
            )

        if file.size in (None, 0):
            raise HTTPException(
                HTTP_422_UNPROCESSABLE_CONTENT,
                "The uploaded file is empty or corrupted",
            )

        maybe_raise_content_too_large_exception(file.size)

        uuid_str = uuid4().hex
        unique_folder = uploads_dir / uuid_str
        unique_folder.mkdir(parents=True, exist_ok=True)

        sanitized_filename = Path(file.filename).name
        destination = unique_folder / sanitized_filename

        try:
            written = 0
            async with aiofiles.open(destination, "wb") as buffer:
                while chunk := await file.read(
                    settings.APP_UPLOADS_STREAMING_CHUNK_SIZE
                ):
                    maybe_raise_content_too_large_exception(written + len(chunk))
                    written += await buffer.write(chunk)

            async def operation(stash_id: int):
                await query.create_stash_binary_path(
                    db_conn,
                    stash_id=stash_id,
                    file_path=str(destination),
                )

            return await try_with_slug(
                operation,
                is_binary=True,
                db_conn=db_conn,
                user=current_user,
                ip_addr=ip_addr,
                expires_at=expires_at,
                password=password,
            )
        except Exception:
            try:
                if destination.exists():
                    destination.unlink()

                if unique_folder.exists() and not any(unique_folder.iterdir()):
                    unique_folder.rmdir()
            except Exception:
                logger.exception(
                    "Failed to cleanup uploaded file error: %s",
                    destination,
                )

            raise

    finally:
        await file.close()


async def raise_if_password_checks_fail(
    stash_id: int,
    password: SecretStr | None,
    db_conn: DBConn,
    ip_addr: str,
    current_user: CurrentUser,
):
    if current_user and current_user.is_admin:
        return

    if password is None:
        raise HTTPException(
            HTTP_403_FORBIDDEN,
            "This stash is password protected",
        )

    network = visitor_network(ip_addr)
    lockout = await query.get_active_stash_lockout(
        db_conn,
        stash_id=stash_id,
        network=network,
    )

    if lockout is not None:
        raise HTTPException(
            HTTP_429_TOO_MANY_REQUESTS,
            "Too many incorrect password attempts. Try again later.",
        )

    stored_hash = await query.get_stash_password_hash(
        db_conn,
        stash_id=stash_id,
    )

    if stored_hash is None:
        raise HTTPException(
            HTTP_500_INTERNAL_SERVER_ERROR,
            "Could not obtain stored hash for protected stash",
        )

    successful = False

    try:
        successful = password_hasher.verify(
            stored_hash,
            password.get_secret_value(),
        )
    except VerifyMismatchError:
        pass

    now = datetime.now(UTC)

    await query.create_stash_password_attempt(
        db_conn,
        stash_id=stash_id,
        ip_address=ip_addr,
        successful=successful,
    )

    if not successful:
        lockout_minutes = settings.PASSWORD_LOCKOUT_EXPIRY_MINUTES
        failed_attempts = await query.get_recent_failed_stash_password_attempts(
            db_conn,
            stash_id=stash_id,
            network=network,
            attempted_since=now - timedelta(minutes=lockout_minutes),
        )

        if (
            failed_attempts
            and failed_attempts + 1 >= settings.PASSWORD_LOCKOUT_ATTEMPTS_THRESHOLD
        ):
            await query.create_stash_lockout(
                db_conn,
                stash_id=stash_id,
                ip_address=ip_addr,
                expires=now + timedelta(minutes=lockout_minutes),
            )

    if not successful:
        raise HTTPException(
            HTTP_401_UNAUTHORIZED,
            "Incorrect password",
        )


def raise_if_cannot_be_unlocked(stash: query.GetStashBySlugRow, as_binary: bool):
    if stash.is_binary != as_binary:
        kind = "file" if stash.is_binary else "text"
        raise HTTPException(HTTP_400_BAD_REQUEST, f"This is a {kind} stash")

    if not stash.is_protected:
        raise HTTPException(HTTP_400_BAD_REQUEST, "This stash has no password")


@router.post(
    "/file/{slug}/unlock",
    status_code=HTTP_200_OK,
    response_class=FileResponse,
    responses={
        HTTP_404_NOT_FOUND: {"model": Message},
        HTTP_400_BAD_REQUEST: {"model": Message},
        HTTP_200_OK: {"content": {"application/octet-stream": {}}},
        HTTP_410_GONE: {"model": Message},
        HTTP_401_UNAUTHORIZED: {"model": Message},
        HTTP_403_FORBIDDEN: {"model": Message},
        HTTP_429_TOO_MANY_REQUESTS: {"model": Message},
    },
)
async def unlock_protected_file_stash(
    slug: str,
    password: Annotated[SecretStr, Body()],
    db_conn: DBConn,
    ip_addr: IPAddr,
    current_user: CurrentUser,
) -> FileResponse:
    if ip_addr is None:
        raise HTTPException(
            HTTP_401_UNAUTHORIZED, "Server could not determine your IP address"
        )

    stash = await get_stash_from_slug(slug, db_conn, ip_addr, current_user)
    raise_if_cannot_be_unlocked(stash, as_binary=True)

    await raise_if_password_checks_fail(
        stash.id_, password, db_conn, ip_addr, current_user
    )
    return await _get_file_stash_file_response(stash.id_, db_conn, ip_addr)


@router.post(
    "/text/{slug}/unlock",
    status_code=HTTP_200_OK,
    response_model=str,
    responses={
        HTTP_404_NOT_FOUND: {"model": Message},
        HTTP_400_BAD_REQUEST: {"model": Message},
        HTTP_200_OK: {"content": {"application/octet-stream": {}}},
        HTTP_410_GONE: {"model": Message},
        HTTP_401_UNAUTHORIZED: {"model": Message},
        HTTP_403_FORBIDDEN: {"model": Message},
        HTTP_429_TOO_MANY_REQUESTS: {"model": Message},
    },
)
async def unlock_protected_text_stash(
    slug: str,
    password: Annotated[SecretStr, Body()],
    db_conn: DBConn,
    ip_addr: IPAddr,
    current_user: CurrentUser,
) -> str:
    if ip_addr is None:
        raise HTTPException(
            HTTP_401_UNAUTHORIZED, "Server could not determine your IP address"
        )

    stash = await get_stash_from_slug(slug, db_conn, ip_addr, current_user)
    raise_if_cannot_be_unlocked(stash, as_binary=False)

    await raise_if_password_checks_fail(
        stash.id_, password, db_conn, ip_addr, current_user
    )
    return await _get_text_stash_text_response(stash.id_, db_conn, ip_addr)


async def get_stash_from_slug(
    slug: str, db_conn: DBConn, ip_addr: str | None, current_user: CurrentUser
) -> query.GetStashBySlugRow:
    """Every lookup by slug goes through here, so that all routes agree on what a visitor may see.

    Admins see everything. For anyone else a revoked stash is a 404, exactly like one that never
    existed, and an expired stash is a 410. Guessing links is limited here too.
    """
    if ip_addr is None:
        raise HTTPException(
            HTTP_401_UNAUTHORIZED, "The server could not determine your IP address"
        )

    is_admin = current_user is not None and current_user.is_admin

    # Refuse real links too: answering those would tell a guesser which ones exist.
    if not is_admin and stash_miss_limiter.is_blocked(ip_addr):
        raise HTTPException(
            HTTP_429_TOO_MANY_REQUESTS,
            "Too many links that don't exist. Try again later.",
        )

    stash = await query.get_stash_by_slug(db_conn, slug=slug)

    # Revoked stashes count as misses too, or the limit would tell them apart from wrong links.
    if stash is None or (stash.revoked_at and not is_admin):
        if not is_admin:
            stash_miss_limiter.record_miss(ip_addr)
        raise HTTPException(
            status_code=HTTP_404_NOT_FOUND, detail=STASH_NOT_FOUND
        )

    if stash.expires_at and stash.expires_at <= datetime.now(UTC) and not is_admin:
        raise HTTPException(
            status_code=HTTP_410_GONE,
            detail="Stash has expired and is no longer available",
        )

    return stash


@router.get(
    "/file/{slug}",
    status_code=HTTP_200_OK,
    response_class=FileResponse,
    responses={
        HTTP_404_NOT_FOUND: {"model": Message},
        HTTP_400_BAD_REQUEST: {"model": Message},
        HTTP_200_OK: {"content": {"application/octet-stream": {}}},
        HTTP_410_GONE: {"model": Message},
        HTTP_401_UNAUTHORIZED: {"model": Message},
        HTTP_403_FORBIDDEN: {"model": Message},
    },
)
async def get_file_stash(
    slug: str,
    db_conn: DBConn,
    ip_addr: IPAddr,
    current_user: CurrentUser,
) -> FileResponse:
    if ip_addr is None:
        raise HTTPException(
            status_code=HTTP_401_UNAUTHORIZED,
            detail="The server could not determine your IP address",
        )

    stash = await get_stash_from_slug(slug, db_conn, ip_addr, current_user)

    if not stash.is_binary:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST, detail="This is a text stash"
        )

    if stash.is_protected and not (current_user and current_user.is_admin):
        raise HTTPException(HTTP_401_UNAUTHORIZED, "This stash requires a password")

    return await _get_file_stash_file_response(stash.id_, db_conn, ip_addr)


async def _get_file_stash_file_response(
    stash_id: int, db_conn: DBConn, ip_addr: str
) -> FileResponse:
    file_path = await query.get_stash_binary_path(db_conn, stash_id=stash_id)
    if file_path is None:
        raise HTTPException(HTTP_404_NOT_FOUND, STASH_NOT_FOUND)

    path = Path(file_path)
    if not path.is_file():
        logger.error("Missing file on disk for stash %d: %s", stash_id, path)
        raise HTTPException(
            status_code=HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stored file is missing",
        )

    async with db_conn.transaction():
        await query.create_stash_view(db_conn, stash_id=stash_id, ip_address=ip_addr)

    return FileResponse(
        path,
        filename=path.name,
    )


@router.get(
    "/text/{slug}",
    status_code=HTTP_200_OK,
    response_model=str,
    responses={
        HTTP_404_NOT_FOUND: {"model": Message},
        HTTP_400_BAD_REQUEST: {"model": Message},
        HTTP_410_GONE: {"model": Message},
        HTTP_401_UNAUTHORIZED: {"model": Message},
        HTTP_403_FORBIDDEN: {"model": Message},
    },
)
async def get_text_stash(
    slug: str,
    db_conn: DBConn,
    ip_addr: IPAddr,
    current_user: CurrentUser,
) -> str:
    if ip_addr is None:
        raise HTTPException(
            status_code=HTTP_401_UNAUTHORIZED,
            detail="The server could not determine your IP address",
        )

    stash = await get_stash_from_slug(slug, db_conn, ip_addr, current_user)

    if stash.is_binary:
        raise HTTPException(
            status_code=HTTP_400_BAD_REQUEST, detail="This is a file stash"
        )

    if stash.is_protected and not (current_user and current_user.is_admin):
        raise HTTPException(HTTP_401_UNAUTHORIZED, "This stash requires a password")

    return await _get_text_stash_text_response(stash.id_, db_conn, ip_addr)


async def _get_text_stash_text_response(
    stash_id: int, db_conn: DBConn, ip_addr: str
) -> str:
    content = await query.get_stash_text_content(db_conn, stash_id=stash_id)
    if content is None:
        raise HTTPException(HTTP_404_NOT_FOUND, STASH_NOT_FOUND)

    async with db_conn.transaction():
        await query.create_stash_view(db_conn, stash_id=stash_id, ip_address=ip_addr)

    return content


@router.get(
    "/metadata/{slug}",
    status_code=HTTP_200_OK,
    response_model=StashMetadata,
    responses={
        HTTP_404_NOT_FOUND: {"model": Message},
        HTTP_410_GONE: {"model": Message},
        HTTP_429_TOO_MANY_REQUESTS: {"model": Message},
    },
)
async def get_stash_metadata(
    slug: str, db_conn: DBConn, ip_addr: IPAddr, current_user: CurrentUser
) -> StashMetadata:
    stash = await get_stash_from_slug(slug, db_conn, ip_addr, current_user)
    is_admin = current_user is not None and current_user.is_admin

    return StashMetadata(
        slug=stash.slug,
        is_binary=stash.is_binary,
        added=stash.added,
        revoked_at=stash.revoked_at,
        expires_at=stash.expires_at,
        is_protected=stash.is_protected,
        added_by_ip=stash.added_by_ip if is_admin else None,
        revoked_by_user_id=stash.revoked_by_user_id if is_admin else None,
    )


@router.get(
    "/views/{slug}",
    status_code=HTTP_200_OK,
    response_model=int,
    responses={
        HTTP_404_NOT_FOUND: {"model": Message},
        HTTP_410_GONE: {"model": Message},
        HTTP_429_TOO_MANY_REQUESTS: {"model": Message},
    },
)
async def get_stash_views(
    slug: str,
    unique: bool,
    db_conn: DBConn,
    ip_addr: IPAddr,
    current_user: CurrentUser,
) -> int:
    _ = await get_stash_from_slug(slug, db_conn, ip_addr, current_user)

    views: int | None = None
    if unique:
        views = await query.get_stash_unique_views_by_slug(db_conn, slug=slug)
    else:
        views = await query.get_stash_views_by_slug(db_conn, slug=slug)

    if views is None:
        raise RuntimeError(f"Could not get views for slug {slug}")

    return views
