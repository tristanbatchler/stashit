
from fastapi import HTTPException, Request
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.responses import JSONResponse
from starlette.status import HTTP_401_UNAUTHORIZED, HTTP_403_FORBIDDEN
from starlette.types import ASGIApp, Receive, Scope, Send

from .db.ops import db_conn_pool
from .dependencies import get_current_user, get_ip_addr


class BodyGuardMiddleware:
    """Decides how much body a request may send before any of it is read.

    FastAPI reads the whole body before it runs an endpoint's dependencies, so a login check inside
    the endpoint is too late to stop a stranger filling the disk. Only an admin's upload gets the
    large limit; everything else gets the small one.
    """

    def __init__(
        self, app: ASGIApp, upload_path: str, max_upload_size: int, max_body_size: int
    ) -> None:
        self._upload_path: str = upload_path
        self._upload_app: ASGIApp = RequestBodyLimitMiddleware(
            app, max_body_size=max_upload_size
        )
        self._default_app: ASGIApp = RequestBodyLimitMiddleware(
            app, max_body_size=max_body_size
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"].rstrip("/") != self._upload_path
        ):
            return await self._default_app(scope, receive, send)

        request = Request(scope)
        try:
            async with db_conn_pool.connection() as conn:
                await conn.set_autocommit(True)
                user = await get_current_user(request, conn)
                _ = await get_ip_addr(request, conn, user)
            if user is None:
                raise HTTPException(
                    HTTP_401_UNAUTHORIZED,
                    "You must log in first (or your session is expired/invalid)",
                )
            if not user.is_admin:
                raise HTTPException(
                    HTTP_403_FORBIDDEN, "Only admins can upload files"
                )
        except HTTPException as e:
            response = JSONResponse({"detail": e.detail}, status_code=e.status_code)
            return await response(scope, receive, send)

        await self._upload_app(scope, receive, send)
