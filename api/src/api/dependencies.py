import hashlib
import ipaddress
import logging
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Request
from fastapi.exceptions import HTTPException
from psycopg import AsyncConnection
from starlette.status import HTTP_403_FORBIDDEN

from .db import models, query
from .db.ops import get_db_conn
from .miss_limiter import MissLimiter
from .settings import settings
from .visitor import visitor_network

logger = logging.getLogger(Path(__file__).name)

stash_miss_limiter = MissLimiter(
    max_misses=settings.STASH_MISS_LIMIT,
    window_seconds=settings.STASH_MISS_WINDOW_MINUTES * 60,
)

DBConn = Annotated[AsyncConnection, Depends(get_db_conn)]


async def get_current_user(
    request: Request,
    db_conn: DBConn,
) -> models.User | None:
    session_token = request.cookies.get("session")

    if session_token is None:
        return None

    token_hash = hashlib.sha256(session_token.encode()).hexdigest()

    user = await query.get_user_by_session_token_hash(
        db_conn,
        token_hash=token_hash,
    )

    return user


CurrentUser = Annotated[models.User | None, Depends(get_current_user)]


async def get_ip_addr(
    request: Request, db_conn: DBConn, current_user: CurrentUser
) -> str | None:
    # nginx and the web server both set X-Forwarded-For, and nothing else can reach this API.
    forwarded_for = request.headers.get("x-forwarded-for")
    if forwarded_for:
        candidate = forwarded_for.split(",", 1)[0].strip()
    elif request.client:
        candidate = request.client.host
    else:
        return None

    try:
        ip = str(ipaddress.ip_address(candidate))
    except ValueError:
        return None

    # An admin can still get in from a banned address, or they couldn't undo banning themselves.
    if current_user and current_user.is_admin:
        return ip

    if await query.get_active_i_p_ban(db_conn, network=visitor_network(ip)):
        raise HTTPException(
            status_code=HTTP_403_FORBIDDEN,
            detail="Your IP address has been banned.",
        )

    return ip


IPAddr = Annotated[str | None, Depends(get_ip_addr)]
