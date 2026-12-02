"""Sign in with Google, and the access token the page uses for the user's Google Drive (standard library only).

The server keeps NO user data. Who is signed in lives in one signed cookie (`yabai_google`: Google's account id,
email and name, plus the refresh token once Google Drive is connected), so every host can read it and nothing is
written to a database or replicated. Word lists and settings live in the browser (local storage) and, once Drive is
connected, in a file in the user's Drive app-data folder, which the page reads and writes itself (app.js "Google
Drive sync") with an access token from /api/google/token.

Flow (OAuth 2.0 authorization code, https://developers.google.com/identity/protocols/oauth2/web-server):
    /auth/google/start?next=/...[&drive=1]  -> Google's consent page (drive=1 also asks for Drive's app-data folder)
    /auth/google/callback                   <- Google; the code is exchanged here, the cookie is set
    /api/google/token                       -> a fresh Drive access token (from the refresh token), or 401
    /auth/google/logout (POST)              -> the cookie is removed

Configuration (per host, deploy/env.local; never in a committed file):
    YABAI_GOOGLE_CLIENT_ID            the OAuth client's ID (not secret)
    YABAI_GOOGLE_CLIENT_SECRET_FILE   a file holding its secret (default /var/lib/secrets/yabai-google-client-secret)
    YABAI_PUBLIC_ORIGIN               the address visitors use (https://yabaisearch.org) when a proxy changes the host
Without both, the sign-in button is not shown.

The refresh token in the cookie is signed, not encrypted. It is only usable together with the client secret, which
never leaves the server, and the cookie is HttpOnly and Secure.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from django.conf import settings
from django.core import signing
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseRedirect, JsonResponse
from django.views.decorators.http import require_POST, require_safe

COOKIE = "yabai_google"
STATE_COOKIE = "yabai_google_state"
COOKIE_AGE = 60 * 60 * 24 * 180  # half a year; Google may revoke the refresh token sooner
SALT = "yabai.google"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
LOGIN_SCOPES = "openid email profile"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.appdata"


def client_id() -> str:
    return os.environ.get("YABAI_GOOGLE_CLIENT_ID", "").strip()


def _client_secret() -> str:
    path = Path(os.environ.get("YABAI_GOOGLE_CLIENT_SECRET_FILE", "/var/lib/secrets/yabai-google-client-secret"))
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def configured() -> bool:
    return bool(client_id() and _client_secret())


def signed_in(request) -> dict | None:
    """The signed-in Google user ({sub, email, name, drive}), or None."""
    raw = request.COOKIES.get(COOKIE)
    if not raw:
        return None
    try:
        data = signing.loads(raw, salt=SALT, max_age=COOKIE_AGE)
    except signing.BadSignature:
        return None
    if not isinstance(data, dict) or not data.get("sub"):
        return None
    return data


def page_info(request) -> dict | None:
    """What the page may know: no tokens."""
    user = signed_in(request)
    if not user:
        return None
    return {"email": user.get("email", ""), "name": user.get("name", ""), "drive": bool(user.get("refresh"))}


def _redirect_uri(request) -> str:
    # Behind the Cloudflare Worker the request arrives on the host's tunnel name (laptop.yabaisearch.org), not
    # the address the visitor used: YABAI_PUBLIC_ORIGIN (deploy/env.local) names the public one. It must be one
    # of the redirect URIs registered with the OAuth client.
    origin = os.environ.get("YABAI_PUBLIC_ORIGIN", "").strip().rstrip("/")
    if origin:
        return origin + "/auth/google/callback"
    return request.build_absolute_uri("/auth/google/callback")


def _safe_next(value: str) -> str:
    """Only a path on this site (no //host, no scheme)."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    return value


def _set_cookie(response, name: str, value: str, max_age: int) -> None:
    # Secure everywhere except a plain-http DEBUG test server.
    response.set_cookie(
        name, value, max_age=max_age, httponly=True, secure=not settings.DEBUG, samesite="Lax", path="/"
    )


@require_safe
def login_page(request):
    """/accounts/login/ and /accounts/signup/: the only way in is a Google account."""
    from django.shortcuts import render  # noqa: PLC0415
    from yabai_search import services  # noqa: PLC0415

    return render(request, "accounts/google.html", {
        "configured": configured(),
        "next": _safe_next(request.GET.get("next", "/")),
        "asset_version": services.asset_version(),
    })


@require_safe
def start(request):
    if not configured():
        return _not_here()
    # Signing in also connects Google Drive (the word lists and settings are kept there); there is no separate
    # "Connect Google Drive" step any more. ?drive=0 signs in without it.
    drive = request.GET.get("drive", "1") != "0"
    state = secrets.token_urlsafe(24)
    params = {
        "client_id": client_id(),
        "redirect_uri": _redirect_uri(request),
        "response_type": "code",
        "scope": LOGIN_SCOPES + (" " + DRIVE_SCOPE if drive else ""),
        "state": state,
        "include_granted_scopes": "true",
        "prompt": "select_account",
    }
    if drive:
        # A refresh token is only issued with offline access, and again only when consent is shown.
        params["access_type"] = "offline"
        params["prompt"] = "consent"
        user = signed_in(request)
        if user and user.get("email"):
            params["login_hint"] = user["email"]
    response = HttpResponseRedirect(AUTH_URL + "?" + urllib.parse.urlencode(params))
    payload = signing.dumps({"state": state, "next": _safe_next(request.GET.get("next", "/"))}, salt=SALT)
    _set_cookie(response, STATE_COOKIE, payload, 600)
    return response


def _post_form(url: str, fields: dict) -> dict:
    body = urllib.parse.urlencode(fields).encode()
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode())


def _id_token_claims(token: str) -> dict:
    """The ID token's claims. It came straight from Google's token endpoint over TLS, which OpenID Connect
    accepts in place of checking its signature; its audience and issuer are still checked."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError):
        return {}
    if claims.get("aud") != client_id() or claims.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        return {}
    return claims


def _not_here():
    """A host without the OAuth client answers 503, which the Worker treats as "this host failed": it then uses
    the answer of a host that can sign people in instead of this one's (it sends a slow GET to a second host)."""
    return HttpResponse("Sign in with Google is not set up on this server.", status=503)


@require_safe
def callback(request):
    if not configured():
        return _not_here()
    try:
        saved = signing.loads(request.COOKIES.get(STATE_COOKIE, ""), salt=SALT, max_age=600)
    except signing.BadSignature:
        return HttpResponseBadRequest("The sign-in took too long or was started elsewhere. Please try again.")
    if not secrets.compare_digest(str(saved.get("state", "")), request.GET.get("state", "")):
        return HttpResponseBadRequest("The sign-in could not be verified. Please try again.")
    next_url = _safe_next(saved.get("next", "/"))
    if request.GET.get("error") or not request.GET.get("code"):
        # Cancelled on Google's page: back where the user was.
        response = HttpResponseRedirect(next_url)
        response.delete_cookie(STATE_COOKIE, path="/")
        return response
    try:
        tokens = _post_form(TOKEN_URL, {
            "code": request.GET["code"],
            "client_id": client_id(),
            "client_secret": _client_secret(),
            "redirect_uri": _redirect_uri(request),
            "grant_type": "authorization_code",
        })
    except (urllib.error.URLError, ValueError):
        return HttpResponse("Google did not answer. Please try again.", status=502)
    claims = _id_token_claims(tokens.get("id_token", ""))
    if not claims.get("sub"):
        return HttpResponseBadRequest("Google's answer could not be verified. Please try again.")
    old = signed_in(request) or {}
    user = {
        "sub": claims["sub"],
        "email": claims.get("email", ""),
        "name": claims.get("name") or claims.get("email", ""),
    }
    scopes = set((tokens.get("scope") or "").split())
    refresh = tokens.get("refresh_token") or (old.get("refresh") if old.get("sub") == claims["sub"] else "")
    if refresh and (DRIVE_SCOPE in scopes or old.get("refresh")):
        user["refresh"] = refresh
    response = HttpResponseRedirect(next_url)
    _set_cookie(response, COOKIE, signing.dumps(user, salt=SALT), COOKIE_AGE)
    response.delete_cookie(STATE_COOKIE, path="/")
    return response


@require_safe
def token(request):
    """A fresh Drive access token for the signed-in user, or 401 when Drive is not connected."""
    if not configured():
        return _not_here()
    user = signed_in(request)
    if not user or not user.get("refresh"):
        return JsonResponse({"drive": False}, status=401)
    try:
        tokens = _post_form(TOKEN_URL, {
            "client_id": client_id(),
            "client_secret": _client_secret(),
            "refresh_token": user["refresh"],
            "grant_type": "refresh_token",
        })
    except urllib.error.HTTPError as error:
        if error.code in (400, 401):
            # Revoked or expired: Drive is no longer connected.
            response = JsonResponse({"drive": False}, status=401)
            user.pop("refresh", None)
            _set_cookie(response, COOKIE, signing.dumps(user, salt=SALT), COOKIE_AGE)
            return response
        return JsonResponse({"error": "google"}, status=502)
    except (urllib.error.URLError, ValueError):
        return JsonResponse({"error": "google"}, status=502)
    response = JsonResponse({"access_token": tokens.get("access_token", ""), "expires_at": int(time.time()) + int(tokens.get("expires_in", 3600))})
    response["Cache-Control"] = "no-store"
    return response


@require_POST
def logout(request):
    response = HttpResponseRedirect(_safe_next(request.POST.get("next", "/")))
    response.delete_cookie(COOKIE, path="/")
    return response
