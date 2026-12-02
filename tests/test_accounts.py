"""Accounts, staff-only pages and request validation (needs pytest-django)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

pytestmark = pytest.mark.django_db

PASSWORD = "correct-horse-battery-9"


@pytest.fixture
def web():
    return Client()


@pytest.fixture
def user():
    return get_user_model().objects.create_user("alice", password=PASSWORD)


@pytest.fixture
def staff():
    return get_user_model().objects.create_user("boss", password=PASSWORD, is_staff=True)


def test_reports_page_is_staff_only(web, user, staff):
    anonymous = web.get("/reports")
    assert anonymous.status_code == 302 and "/accounts/login/" in anonymous["Location"]
    web.force_login(user)
    assert web.get("/reports").status_code == 404
    web.force_login(staff)
    assert web.get("/reports").status_code == 200


def test_report_deletion_requires_staff_and_csrf(user, staff):
    anonymous = Client(enforce_csrf_checks=True)
    assert anonymous.post("/reports/delete?received_at=x").status_code == 403
    member = Client()
    member.force_login(user)
    assert member.post("/reports/delete?received_at=x").status_code == 404
    admin = Client()
    admin.force_login(staff)
    assert admin.post("/reports/delete?received_at=x").status_code == 303


def test_search_log_is_not_public(web, staff):
    assert web.get("/api/search-log").status_code == 403
    web.force_login(staff)
    assert web.get("/api/search-log").status_code == 200


def test_search_validation_matches_the_old_api(web):
    assert web.get("/api/search?q=a&limit=0").status_code == 422
    assert web.get("/api/search?q=a&limit=26").status_code == 422
    assert web.get("/api/search?q=a&offset=-1").status_code == 422
    assert web.get("/api/search?q=a&taiwan=maybe").status_code == 422


def test_annotate_rejects_bad_bodies(web):
    assert web.post("/api/annotate", "not json", content_type="application/json").status_code == 422
    assert web.post("/api/annotate", json.dumps({"text": 5}), content_type="application/json").status_code == 422


def test_report_endpoint_is_throttled(web, tmp_path, monkeypatch):
    from dictionary import views

    monkeypatch.setattr(views, "_REPORTS_PATH", tmp_path / "reports.jsonl")
    views._report_hits.clear()
    body = json.dumps({"kind": "bug", "word": "好", "message": "hi"})
    codes = [web.post("/api/report", body, content_type="application/json").status_code for _ in range(12)]
    assert codes[:10] == [200] * 10 and codes[10:] == [429, 429]


# --- multi-host: only the global writer may write ---------------------------------------


@pytest.fixture
def host(monkeypatch, tmp_path, settings):
    """Pretend to be the host called 'laptop' on a multi-host install."""
    monkeypatch.setenv("YABAI_REPL_NODE", "laptop")
    from django.http import HttpResponse
    from yabai_site import middleware

    gate = middleware.WriterGateMiddleware(lambda request: HttpResponse("ran"))
    gate.epoch_file = tmp_path / "writer-epoch"
    return gate


def _request(path, method="POST", **headers):
    from django.test import RequestFactory

    meta = {f"HTTP_{k.upper().replace('-', '_')}": v for k, v in headers.items()}
    return getattr(RequestFactory(), method.lower())(path, **meta)


def test_gate_refuses_a_write_without_the_worker_headers(host):
    assert host(_request("/accounts/signup/")).status_code == 421


def test_gate_refuses_a_write_meant_for_another_host_or_an_old_epoch(host):
    assert host(_request("/accounts/signup/", x_yabai_writer="tablet", x_yabai_writer_epoch="3")).status_code == 421
    assert host(_request("/accounts/signup/", x_yabai_writer="laptop", x_yabai_writer_epoch="4")).status_code == 200
    assert host(_request("/accounts/signup/", x_yabai_writer="laptop", x_yabai_writer_epoch="3")).status_code == 421


def test_gate_lets_reads_and_logins_through_on_any_host(host):
    assert host(_request("/api/search", "GET")).status_code == 200
    assert host(_request("/accounts/login/")).status_code == 200  # sessions are cookies: no write
    assert host(_request("/api/convert")).status_code == 200


def test_gate_is_off_without_a_node_name(monkeypatch):
    monkeypatch.delenv("YABAI_REPL_NODE", raising=False)
    from django.http import HttpResponse
    from yabai_site import middleware

    gate = middleware.WriterGateMiddleware(lambda request: HttpResponse("ran"))
    assert gate(_request("/accounts/signup/")).status_code == 200


# --- Sign in with Google (username/password accounts are retired; the server keeps no user data) -------------


@pytest.fixture
def google(monkeypatch, tmp_path):
    """A configured Google OAuth client, with Google's token endpoint replaced by `answers`."""
    from dictionary import google_auth

    secret = tmp_path / "secret"
    secret.write_text("shh")
    monkeypatch.setenv("YABAI_GOOGLE_CLIENT_ID", "cid.apps.googleusercontent.com")
    monkeypatch.setenv("YABAI_GOOGLE_CLIENT_SECRET_FILE", str(secret))
    answers = []
    sent = []

    def post_form(url, fields):
        sent.append(fields)
        return answers.pop(0)

    monkeypatch.setattr(google_auth, "_post_form", post_form)
    return google_auth, answers, sent


def _id_token(**claims):
    import base64

    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"x.{payload}.y"


def _sign_in(web, google, drive=False):
    google_auth, answers, _sent = google
    start = web.get("/auth/google/start?next=/?q=hi" + ("" if drive else "&drive=0"))
    assert start.status_code == 302 and start["Location"].startswith(google_auth.AUTH_URL)
    from urllib.parse import parse_qs, urlparse

    query = parse_qs(urlparse(start["Location"]).query)
    tokens = {"id_token": _id_token(sub="123", email="a@example.com", name="Alice",
                                     aud="cid.apps.googleusercontent.com", iss="https://accounts.google.com"),
              "scope": "openid email profile" + (" " + google_auth.DRIVE_SCOPE if drive else "")}
    if drive:
        tokens["refresh_token"] = "refresh-1"
    answers.append(tokens)
    back = web.get(f"/auth/google/callback?state={query['state'][0]}&code=abc")
    assert back.status_code == 302 and back["Location"] == "/?q=hi"
    return query


def test_login_and_signup_pages_offer_only_google(web, google):
    for path in ("/accounts/login/", "/accounts/signup/"):
        html = web.get(path).content.decode()
        assert "Sign in with Google" in html and 'type="password"' not in html


def test_login_page_says_when_google_is_not_set_up(web, monkeypatch):
    monkeypatch.delenv("YABAI_GOOGLE_CLIENT_ID", raising=False)
    assert "not set up" in web.get("/accounts/login/").content.decode()


def test_signing_in_asks_for_drive_by_default(web, google):
    from urllib.parse import parse_qs, urlparse

    start = web.get("/auth/google/start?next=/")
    query = parse_qs(urlparse(start["Location"]).query)
    assert "drive.appdata" in query["scope"][0] and query["access_type"] == ["offline"]


def test_google_sign_in_sets_a_cookie_and_shows_the_name_without_tokens(web, google):
    query = _sign_in(web, google)
    assert "drive.appdata" not in query["scope"][0]
    html = web.get("/").content.decode()
    assert 'class="menu-account-name">Alice<' in html and ">Log out<" in html
    assert '"drive": false' in html and "refresh-1" not in html and "shh" not in html
    # Nothing about the user is written to the database.
    assert get_user_model().objects.count() == 0


def test_connecting_drive_asks_for_the_app_data_folder_and_gives_tokens(web, google):
    query = _sign_in(web, google, drive=True)
    assert "drive.appdata" in query["scope"][0] and query["access_type"] == ["offline"]
    assert '"drive": true' in web.get("/").content.decode()
    google_auth, answers, sent = google
    answers.append({"access_token": "at-1", "expires_in": 3600})
    data = web.get("/api/google/token").json()
    assert data["access_token"] == "at-1" and sent[-1]["refresh_token"] == "refresh-1"


def test_token_needs_drive_and_a_forged_cookie_is_ignored(web, google):
    assert web.get("/api/google/token").status_code == 401
    _sign_in(web, google)
    assert web.get("/api/google/token").status_code == 401  # signed in, Drive not connected
    web.cookies["yabai_google"] = "forged"
    assert ">Log in<" in web.get("/").content.decode()


def test_callback_refuses_a_wrong_state_and_next_stays_on_the_site(web, google):
    web.get("/auth/google/start?next=//evil.example/")
    assert web.get("/auth/google/callback?state=wrong&code=abc").status_code == 400
    google_auth = google[0]
    assert google_auth._safe_next("//evil.example/") == "/" and google_auth._safe_next("https://x") == "/"


def test_google_logout_removes_the_cookie(google):
    web = Client()
    _sign_in(web, google)
    response = web.post("/auth/google/logout", {"next": "/"})
    assert response.status_code == 302
    assert ">Log in<" in web.get("/").content.decode()


# --- Word list export ---------------------------------------------------------------------------------------------


def test_word_list_apkg_is_an_anki_package_with_one_note_per_word(web):
    import io
    import sqlite3
    import tempfile
    import zipfile

    cards = [
        {"simplified": "学习", "traditional": "學習", "pinyin": "xué xí", "definition": "<b>CC-CEDICT</b><br>1. to learn"},
        {"simplified": "中国", "traditional": "中國", "pinyin": "Zhōng guó", "definition": "China"},
    ]
    response = web.post("/api/wordlist/apkg", json.dumps({"name": "HSK 1", "cards": cards}),
                        content_type="application/json")
    assert response.status_code == 200 and "HSK%201.apkg" in response["Content-Disposition"]
    archive = zipfile.ZipFile(io.BytesIO(response.content))
    assert sorted(archive.namelist()) == ["collection.anki2", "media"]
    with tempfile.NamedTemporaryFile(suffix=".anki2") as handle:
        handle.write(archive.read("collection.anki2"))
        handle.flush()
        connection = sqlite3.connect(handle.name)
        notes = [row[0].split("\x1f") for row in connection.execute("SELECT flds FROM notes ORDER BY id")]
        decks = json.loads(connection.execute("SELECT decks FROM col").fetchone()[0])
        assert connection.execute("SELECT COUNT(*) FROM cards").fetchone()[0] == 2
        connection.close()
    assert sorted(note[0] for note in notes) == ["中国", "学习"] and any(n[3].startswith("<b>CC") for n in notes)
    assert "HSK 1" in {deck["name"] for deck in decks.values()}
    assert web.post("/api/wordlist/apkg", "nope", content_type="application/json").status_code == 400


def test_redirect_uri_uses_the_public_origin_behind_the_worker(web, google, monkeypatch):
    from urllib.parse import parse_qs, urlparse

    monkeypatch.setenv("YABAI_PUBLIC_ORIGIN", "https://yabaisearch.org/")
    query = parse_qs(urlparse(web.get("/auth/google/start", HTTP_HOST="laptop.yabaisearch.org")["Location"]).query)
    assert query["redirect_uri"] == ["https://yabaisearch.org/auth/google/callback"]


def test_a_host_without_the_oauth_client_answers_503_so_the_worker_uses_another(web, monkeypatch):
    monkeypatch.delenv("YABAI_GOOGLE_CLIENT_ID", raising=False)
    for path in ("/auth/google/start", "/auth/google/callback?state=x&code=y", "/api/google/token"):
        assert web.get(path).status_code == 503
