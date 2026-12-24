from datetime import datetime

from pydantic import BaseModel


class Message(BaseModel):
    detail: str


class GoogleLoginLocation(BaseModel):
    url: str


class CreatedStash(BaseModel):
    slug: str
    url: str
    is_protected: bool
    expires_at: datetime | None


class StashMetadata(BaseModel):
    slug: str
    is_binary: bool
    added: datetime
    revoked_at: datetime | None
    expires_at: datetime | None
    is_protected: bool
    # Only filled in for admins
    added_by_ip: str | None = None
    revoked_by_user_id: int | None = None
