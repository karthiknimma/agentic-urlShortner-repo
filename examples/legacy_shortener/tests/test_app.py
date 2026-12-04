from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from shortener.app import build_app

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def make_client(now=T0):
    clock = {"now": now}
    app = build_app(clock=lambda: clock["now"])
    return TestClient(app, follow_redirects=False), clock


def test_shorten_and_redirect():
    c, _ = make_client()
    code = c.post("/api/links", json={"url": "https://example.com"}).json()["code"]
    r = c.get(f"/{code}")
    assert r.status_code == 302 and r.headers["location"] == "https://example.com"
    assert c.get(f"/api/links/{code}").json()["hits"] == 1


def test_bad_url():
    c, _ = make_client()
    assert c.post("/api/links", json={"url": "ftp://x"}).status_code == 400


def test_info_hides_expired_link():
    c, clock = make_client()
    code = c.post("/api/links", json={"url": "https://example.com",
                                      "expires_at": (T0 + timedelta(hours=1)).isoformat()}).json()["code"]
    clock["now"] = T0 + timedelta(hours=2)
    assert c.get(f"/api/links/{code}").status_code == 404
