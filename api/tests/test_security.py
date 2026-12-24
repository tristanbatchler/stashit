from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from api.main import app
from api.routers import google_auth

V1 = "/api/v1"


def ip(address: str) -> dict[str, str]:
    return {"x-forwarded-for": address}


VISITOR = ip("203.0.113.5")


def stash_text(client, content="hello", password=None, headers=VISITOR) -> str:
    r = client.post(
        f"{V1}/stashes/text", json={"content": content, "password": password}, headers=headers
    )
    assert r.status_code == 201, r.text
    return r.json()["slug"]


# Listing


def test_only_admins_can_list_stashes(client, user, admin):
    slug = stash_text(client)
    url = f"{V1}/stashes/?page=1&take=10"
    assert client.get(url, headers=VISITOR).status_code == 403
    assert client.get(url, headers=user | VISITOR).status_code == 403
    r = client.get(url, headers=admin | VISITOR)
    assert [s["slug"] for s in r.json()] == [slug]


def test_a_link_still_works_for_anyone(client):
    slug = stash_text(client, "shared")
    r = client.get(f"{V1}/stashes/text/{slug}", headers=ip("198.51.100.1"))
    assert (r.status_code, r.json()) == (200, "shared")
    r = client.get(f"{V1}/stashes/views/{slug}?unique=true", headers=VISITOR)
    assert r.json() == 1


def test_metadata_shows_the_uploader_only_to_admins(client, admin):
    slug = stash_text(client)
    url = f"{V1}/stashes/metadata/{slug}"
    r = client.get(url, headers=ip("198.51.100.1"))
    assert r.status_code == 200
    assert "203.0.113.5" not in r.text
    assert client.get(url, headers=admin | VISITOR).json()["added_by_ip"] == "203.0.113.5"


# Creating


def test_creating_a_stash_returns_only_what_its_creator_needs(client, admin):
    def check(r, is_protected, expires_at):
        assert r.status_code == 201, r.text
        slug = r.json()["slug"]
        assert r.json() == {
            "slug": slug,
            "url": f"https://testserver/{slug}",
            "is_protected": is_protected,
            "expires_at": expires_at,
        }

    expiry = "2099-01-01T00:00:00Z"
    url = f"{V1}/stashes/text"
    check(client.post(url, json={"content": "x"}, headers=VISITOR), False, None)
    r = client.post(
        f"{url}?expires_at={expiry}", json={"content": "x", "password": "p"}, headers=VISITOR
    )
    check(r, True, expiry)
    r = client.post(
        f"{V1}/stashes/file", files={"file": ("a.txt", b"x")}, headers=admin | VISITOR
    )
    check(r, False, None)


# Revoked and expired stashes


STASH_PATHS = ["metadata/{}", "views/{}?unique=true", "text/{}", "file/{}"]


def revoke(client, admin, slug) -> None:
    assert client.delete(f"{V1}/stashes/{slug}", headers=admin | VISITOR).status_code == 204


@pytest.mark.parametrize("password", [None, "right"])
def test_a_revoked_stash_looks_like_it_never_existed(client, admin, password):
    slug = stash_text(client, password=password)
    revoke(client, admin, slug)
    for path in STASH_PATHS:
        url = f"{V1}/stashes/{path}"
        revoked = client.get(url.format(slug), headers=VISITOR)
        missing = client.get(url.format("Nope"), headers=VISITOR)
        assert (revoked.status_code, revoked.text) == (404, missing.text), path
    for kind in ("text", "file"):
        url = f"{V1}/stashes/{kind}/{{}}/unlock"
        revoked = client.post(url.format(slug), json="wrong", headers=ip("198.51.100.1"))
        missing = client.post(url.format("Nope"), json="wrong", headers=ip("198.51.100.1"))
        assert (revoked.status_code, revoked.text) == (404, missing.text), kind


def test_a_revoked_stash_counts_as_a_wrong_guess(client, admin):
    slug = stash_text(client)
    revoke(client, admin, slug)
    url = f"{V1}/stashes/metadata/{slug}"
    codes = [client.get(url, headers=VISITOR).status_code for _ in range(11)]
    assert codes == [404] * 10 + [429]


def test_an_expired_stash_is_gone_everywhere(client, db):
    slug = stash_text(client)
    db.execute(
        "INSERT INTO stashes_expiries (stash_id, expires_at)"
        " SELECT id, now() - interval '1 h' FROM stashes"
    )
    for path in STASH_PATHS:
        r = client.get(f"{V1}/stashes/{path}".format(slug), headers=VISITOR)
        assert r.status_code == 410, path


def test_admins_still_see_revoked_and_expired_stashes(client, admin, db):
    slug = stash_text(client)
    db.execute(
        "INSERT INTO stashes_expiries (stash_id, expires_at)"
        " SELECT id, now() - interval '1 h' FROM stashes"
    )
    revoke(client, admin, slug)
    r = client.get(f"{V1}/stashes/metadata/{slug}", headers=admin | VISITOR)
    assert (r.status_code, r.json()["revoked_at"] is None) == (200, False)
    r = client.get(f"{V1}/stashes/views/{slug}?unique=true", headers=admin | VISITOR)
    assert (r.status_code, r.json()) == (200, 0)
    r = client.get(f"{V1}/stashes/text/{slug}", headers=admin | VISITOR)
    assert (r.status_code, r.json()["detail"]) == (404, "Stash does not exist by that slug")


# Guessing links


@pytest.mark.parametrize(
    "path", ["metadata/{}", "text/{}", "file/{}", "views/{}?unique=false"]
)
def test_guessing_links_is_limited(client, admin, path):
    slug = stash_text(client)
    guesser = ip("198.51.100.7")
    url = f"{V1}/stashes/" + path
    codes = [client.get(url.format(f"Guess{i}"), headers=guesser).status_code for i in range(12)]
    assert codes == [404] * 10 + [429] * 2
    # A real link looks the same as a wrong one now, but only to the guesser.
    real = f"{V1}/stashes/metadata/{slug}"
    assert client.get(real, headers=guesser).status_code == 429
    assert client.get(real, headers=VISITOR).status_code == 200
    assert client.get(real, headers=guesser | admin).status_code == 200


def test_unlocking_counts_as_guessing(client):
    for _ in range(10):
        r = client.post(f"{V1}/stashes/text/Nope/unlock", json="x", headers=VISITOR)
        assert r.status_code == 404
    r = client.post(f"{V1}/stashes/text/Nope/unlock", json="x", headers=VISITOR)
    assert r.status_code == 429


def test_one_ipv6_network_is_one_guesser(client):
    codes = [
        client.get(f"{V1}/stashes/metadata/x", headers=ip(f"2001:db8::{i:x}")).status_code
        for i in range(1, 12)
    ]
    assert codes == [404] * 10 + [429]


def test_limit_wears_off():
    from api.miss_limiter import MissLimiter

    now = 0.0
    limiter = MissLimiter(2, 60, max_visitors=2, clock=lambda: now)
    limiter.record_miss("1.1.1.1")
    assert not limiter.is_blocked("1.1.1.1")
    limiter.record_miss("1.1.1.1")
    assert limiter.is_blocked("1.1.1.1")
    now = 60.0
    assert not limiter.is_blocked("1.1.1.1")
    for address in ("1.1.1.1", "2.2.2.2", "3.3.3.3"):
        limiter.record_miss(address)
    assert len(limiter._misses) == 2


# Passwords


def test_password_lockout(client):
    slug = stash_text(client, "secret", password="right")
    url = f"{V1}/stashes/text/{slug}"
    assert client.get(url, headers=VISITOR).status_code == 401
    assert client.post(f"{url}/unlock", json="right", headers=VISITOR).json() == "secret"
    codes = {
        client.post(f"{url}/unlock", json="wrong", headers=VISITOR).status_code for _ in range(6)
    }
    assert codes == {401, 429}
    assert client.post(f"{url}/unlock", json="right", headers=VISITOR).status_code == 429


def test_password_lockout_covers_the_whole_ipv6_network(client):
    slug = stash_text(client, "secret", password="right")
    url = f"{V1}/stashes/text/{slug}/unlock"
    for i in range(1, 7):
        r = client.post(url, json="wrong", headers=ip(f"2001:db8::{i}"))
    assert r.status_code == 429
    assert client.post(url, json="right", headers=ip("2001:db8::99")).status_code == 429
    assert client.post(url, json="right", headers=ip("2001:db8:0:1::1")).status_code == 200


@pytest.mark.parametrize("as_admin", [False, True])
def test_unlocking_the_wrong_kind_of_stash_is_a_clear_error(client, admin, as_admin):
    def upload(password) -> str:
        r = client.post(
            f"{V1}/stashes/file",
            files={"file": ("a.txt", b"x")},
            data={"password": password} if password else None,
            headers=admin | VISITOR,
        )
        assert r.status_code == 201, r.text
        return r.json()["slug"]

    headers = VISITOR | (admin if as_admin else {})
    for kind, slug, detail in (
        ("text", stash_text(client), "This stash has no password"),
        ("file", upload(None), "This stash has no password"),
        ("text", upload("right"), "This is a file stash"),
        ("file", stash_text(client, password="right"), "This is a text stash"),
    ):
        r = client.post(f"{V1}/stashes/{kind}/{slug}/unlock", json="right", headers=headers)
        assert (r.status_code, r.json()["detail"]) == (400, detail)

    r = client.post(
        f"{V1}/stashes/file/{upload('right')}/unlock", json="right", headers=headers
    )
    assert (r.status_code, r.content) == (200, b"x")


# Bans


def ban(client, admin, address, expires="2099-01-01T00:00:00Z", reason="spam") -> int:
    r = client.post(
        f"{V1}/ip/{address}/ban", json={"expires": expires, "reason": reason}, headers=admin
    )
    assert r.status_code == 200, r.text
    return r.json()["id_"]


def test_a_ban_covers_every_route_until_revoked(client, admin):
    slug = stash_text(client)
    ban_id = ban(client, admin, "203.0.113.5")
    for path in (
        f"stashes/metadata/{slug}",
        f"stashes/text/{slug}",
        "auth/google",
        "auth/google/me",
        "config/max-upload-bytes",
    ):
        assert client.get(f"{V1}/{path}", headers=VISITOR).status_code == 403, path
    r = client.post(f"{V1}/stashes/text", json={"content": "x"}, headers=VISITOR)
    assert r.status_code == 403
    assert client.get(f"{V1}/auth/google/me", headers=ip("198.51.100.1")).status_code == 200

    # An admin who banned their own address can undo it.
    r = client.request(
        "DELETE",
        f"{V1}/ip/bans/{ban_id}",
        content="null",
        headers=admin | VISITOR | {"content-type": "application/json"},
    )
    assert r.status_code == 204
    assert client.get(f"{V1}/auth/google/me", headers=VISITOR).status_code == 200


def test_a_temporary_ban_ends(client, admin, db):
    ban(client, admin, "203.0.113.5")
    url = f"{V1}/auth/google/me"
    assert client.get(url, headers=VISITOR).status_code == 403
    db.execute("UPDATE ip_bans SET added = now() - interval '2 h', expires = now() - interval '1 h'")
    assert client.get(url, headers=VISITOR).status_code == 200


def test_a_ban_needs_no_expiry_or_reason(client, admin):
    ban(client, admin, "203.0.113.5", expires=None, reason=None)
    assert client.get(f"{V1}/auth/google/me", headers=VISITOR).status_code == 403


def test_a_nonsense_address_is_refused(client):
    r = client.post(f"{V1}/stashes/text", json={"content": "x"}, headers=ip("not-an-ip"))
    assert r.status_code == 401


def test_a_ban_covers_the_whole_ipv6_network(client, admin):
    url = f"{V1}/auth/google/me"
    ban_id = ban(client, admin, "2001:db8::1")
    assert client.get(url, headers=ip("2001:db8::2")).status_code == 403
    assert client.get(url, headers=ip("2001:db8:0:1::1")).status_code == 200
    r = client.get(f"{V1}/ip/2001:db8::2/bans/active", headers=admin)
    assert r.json()["id_"] == ban_id


def test_an_ipv4_ban_covers_one_address(client, admin):
    ban(client, admin, "203.0.113.5")
    assert client.get(f"{V1}/auth/google/me", headers=ip("203.0.113.6")).status_code == 200


@pytest.mark.parametrize("expires", ["2020-01-01T00:00:00Z", "2099-01-01T00:00:00"])
def test_a_ban_needs_a_future_expiry_with_a_time_zone(client, admin, expires):
    r = client.post(f"{V1}/ip/203.0.113.5/ban", json={"expires": expires}, headers=admin)
    assert r.status_code == 422


# Request sizes


FILE_START = b'--x\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n\r\n'


def send_body(client, path, content_type, start=b"", mb=8) -> tuple[int, int]:
    """Posts without a Content-Length, and says how much of the body the app chose to read."""
    sent = 0
    status = 0

    async def receive():
        nonlocal sent
        sent += 1
        body = (start if sent == 1 else b"") + b"a" * 2**20
        return {"type": "http.request", "body": body, "more_body": sent < mb}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "https", "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "client": ("203.0.113.5", 1), "server": ("testserver", 443),
        "headers": [(b"content-type", content_type.encode())],
    }  # fmt: skip
    client.portal.call(app, scope, receive, send)
    return status, sent


@pytest.mark.parametrize("path", ["stashes/file", "stashes/file/"])
def test_a_stranger_cannot_send_a_large_file(client, path):
    status, megabytes = send_body(
        client, f"{V1}/{path}", "multipart/form-data; boundary=x", FILE_START
    )
    assert (status, megabytes) == (401, 0)


def test_an_admin_upload_with_a_trailing_slash_is_redirected_not_refused(client, admin):
    r = client.post(
        f"{V1}/stashes/file/",
        files={"file": ("a", b"b" * 3 * 2**20)},
        headers=admin | VISITOR,
        follow_redirects=False,
    )
    assert (r.status_code, r.headers["location"].endswith("/stashes/file")) == (307, True)


def test_the_reported_text_limit_is_the_real_one(client):
    limit = client.get(f"{V1}/config/max-text-bytes", headers=VISITOR).json()
    empty = len('{"content":""}')
    for size, status in ((limit, 201), (limit + 1, 413)):
        body = '{"content":"' + "a" * (size - empty) + '"}'
        r = client.post(
            f"{V1}/stashes/text",
            content=body,
            headers=VISITOR | {"content-type": "application/json"},
        )
        assert r.status_code == status, size


def test_text_is_limited_to_a_megabyte(client):
    status, megabytes = send_body(client, f"{V1}/stashes/text", "application/json")
    assert status == 413
    assert megabytes <= 2


def test_only_admins_can_upload_files(client, user):
    r = client.post(f"{V1}/stashes/file", files={"file": ("a.txt", b"x")}, headers=user | VISITOR)
    assert (r.status_code, r.json()["detail"]) == (403, "Only admins can upload files")
    r = client.post(f"{V1}/stashes/text", json={"content": "x"}, headers=user | VISITOR)
    assert r.status_code == 201


def test_an_admin_upload_over_a_megabyte_works(client, admin):
    content = b"b" * 3 * 2**20
    r = client.post(
        f"{V1}/stashes/file", files={"file": ("../../a.bin", content)}, headers=admin | VISITOR
    )
    assert r.status_code == 201, r.text
    r = client.get(f"{V1}/stashes/file/{r.json()['slug']}", headers=ip("198.51.100.1"))
    assert r.content == content
    assert r.headers["content-disposition"] == 'attachment; filename="a.bin"'


def test_a_banned_user_cannot_upload(client, admin, user):
    ban(client, admin, "203.0.113.5")
    r = client.post(
        f"{V1}/stashes/file", files={"file": ("a.txt", b"x")}, headers=user | VISITOR
    )
    assert (r.status_code, r.json()["detail"]) == (403, "Your IP address has been banned.")


# Google login


@pytest.fixture
def google(monkeypatch):
    identity = {
        "sub": "1", "email": "Admin@example.com", "name": "A", "email_verified": True,
    }  # fmt: skip
    real_flow = google_auth.create_google_flow

    def flow():
        f = real_flow()
        f.fetch_token = lambda **_: None
        return f

    monkeypatch.setattr(google_auth, "create_google_flow", flow)
    monkeypatch.setattr(
        "google_auth_oauthlib.flow.Flow.credentials", SimpleNamespace(id_token="t")
    )
    monkeypatch.setattr(google_auth.id_token, "verify_oauth2_token", lambda *_: identity)
    return identity


def start_login(client) -> str:
    r = client.get(f"{V1}/auth/google", headers=VISITOR)
    return parse_qs(urlparse(r.json()["url"]).query)["state"][0]


def finish_login(client, state):
    return client.get(
        f"{V1}/auth/google/callback?code=c&state={state}", headers=VISITOR, follow_redirects=False
    )


def test_login_works_in_the_browser_that_started_it(client, google):
    assert finish_login(client, start_login(client)).status_code == 303
    assert client.get(f"{V1}/auth/google/me").json()["is_admin"] is True
    assert "oauth_state" not in client.cookies


def test_login_is_refused_in_another_browser(client, google):
    state = start_login(client)
    client.cookies.clear()
    assert finish_login(client, state).status_code == 400
    assert "session" not in client.cookies


def test_an_unverified_email_is_refused(client, google):
    google["email_verified"] = False
    assert finish_login(client, start_login(client)).status_code == 400
