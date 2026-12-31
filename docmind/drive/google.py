"""Google OAuth 2.0 (authorization code + PKCE) and a small Drive v3 client over httpx.

Only Google's own hosts are called, so the URL SSRF guard isn't involved. The HTTP transport can be replaced in tests.
"""

import base64
import contextlib
import hashlib
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from docmind.core.config import get_settings
from docmind.drive.types import FOLDER_MIME, SUPPORTED, DriveAuthError, DriveError, DriveItem

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/drive/v3"
SCOPE = "https://www.googleapis.com/auth/drive.readonly"
FILE_FIELDS = "id,name,mimeType,version,size,modifiedTime,webViewLink"
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024

# Tests set this to an httpx.MockTransport.
transport: httpx.BaseTransport | None = None


def _http() -> httpx.Client:
    return httpx.Client(transport=transport, timeout=30.0)


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def consent_url(state: str, code_challenge: str) -> str:
    s = get_settings()
    params = {
        "client_id": s.google_client_id,
        "redirect_uri": s.drive_redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        # offline + consent: Google returns a refresh token, also when the user connected before.
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTH_URL}?{urlencode(params)}"


def _token_request(data: dict[str, str]) -> dict[str, Any]:
    s = get_settings()
    body = {"client_id": s.google_client_id or "", "client_secret": s.google_client_secret or "", **data}
    with _http() as h:
        r = h.post(TOKEN_URL, data=body)
    payload: dict[str, Any] = (
        r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    )
    if r.status_code == 400 and payload.get("error") == "invalid_grant":
        raise DriveAuthError("Google no longer accepts this connection. Reconnect Google Drive.")
    if r.status_code != 200:
        raise DriveError(
            f"Google token endpoint returned {r.status_code}: {payload.get('error', 'unknown error')}"
        )
    return payload


def exchange_code(code: str, verifier: str) -> dict[str, Any]:
    """Returns Google's token response (access_token, refresh_token, expires_in...)."""
    return _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": get_settings().drive_redirect_uri,
        }
    )


def revoke(refresh_token: str) -> None:
    """Best effort: the connection is removed on our side either way."""
    try:
        with _http() as h:
            h.post(REVOKE_URL, data={"token": refresh_token})
    except httpx.HTTPError:
        pass


def _item(f: dict[str, Any]) -> DriveItem:
    return DriveItem(
        id=f["id"],
        name=f.get("name", ""),
        mime=f.get("mimeType", ""),
        version=str(f.get("version", "")),
        web_url=f.get("webViewLink") or f"https://drive.google.com/open?id={f['id']}",
        size=int(f["size"]) if f.get("size") else None,
        modified=f.get("modifiedTime"),
    )


class GoogleDrive:
    """Drive v3 with a refresh token. The access token is refreshed on expiry and once on a 401."""

    def __init__(self, refresh_token: str) -> None:
        self._refresh_token = refresh_token
        self._access: str | None = None
        self._expires = 0.0

    @classmethod
    def from_access_token(cls, refresh_token: str, access_token: str, expires_in: int) -> "GoogleDrive":
        d = cls(refresh_token)
        d._access, d._expires = access_token, time.time() + expires_in - 60
        return d

    def _token(self, force: bool = False) -> str:
        if force or not self._access or time.time() >= self._expires:
            t = _token_request({"grant_type": "refresh_token", "refresh_token": self._refresh_token})
            self._access = str(t["access_token"])
            self._expires = time.time() + int(t.get("expires_in", 3600)) - 60
        return self._access

    def _get(self, path: str, params: dict[str, str] | None = None) -> httpx.Response:
        for attempt in (0, 1):
            with _http() as h:
                r = h.get(
                    f"{API}{path}",
                    params=params,
                    headers={"Authorization": f"Bearer {self._token(attempt == 1)}"},
                )
            if r.status_code == 401 and attempt == 0:
                continue
            if r.status_code == 401:
                raise DriveAuthError("Google rejected the access token. Reconnect Google Drive.")
            if r.status_code == 404:
                raise DriveError("Not found in Google Drive (deleted, or no longer shared with this account)")
            if r.status_code >= 400:
                reason = ""
                with contextlib.suppress(ValueError, KeyError, IndexError, TypeError):
                    reason = r.json()["error"]["errors"][0]["reason"]
                raise DriveError(f"Google Drive returned {r.status_code}{f' ({reason})' if reason else ''}")
            return r
        raise DriveError("unreachable")  # pragma: no cover

    def account_email(self) -> str:
        return str(self._get("/about", {"fields": "user(emailAddress)"}).json()["user"]["emailAddress"])

    def get(self, item_id: str) -> DriveItem:
        if item_id == "root":
            return DriveItem(
                id="root",
                name="My Drive",
                mime=FOLDER_MIME,
                version="",
                web_url="https://drive.google.com/drive/my-drive",
            )
        return _item(
            self._get(f"/files/{item_id}", {"fields": FILE_FIELDS, "supportsAllDrives": "true"}).json()
        )

    def children(self, folder_id: str) -> list[DriveItem]:
        items: list[DriveItem] = []
        token: str | None = None
        while True:
            params = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": f"nextPageToken,files({FILE_FIELDS})",
                "pageSize": "1000",
                "orderBy": "folder,name",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if token:
                params["pageToken"] = token
            data = self._get("/files", params).json()
            items.extend(_item(f) for f in data.get("files", []))
            token = data.get("nextPageToken")
            if not token:
                break
        if folder_id == "root":
            # Shared drives appear next to My Drive's folders.
            drives = self._get("/drives", {"pageSize": "100"}).json().get("drives", [])
            items.extend(
                DriveItem(
                    id=d["id"],
                    name=f"{d['name']} (shared drive)",
                    mime=FOLDER_MIME,
                    version="",
                    web_url=f"https://drive.google.com/drive/folders/{d['id']}",
                )
                for d in drives
            )
        return items

    def download(self, item: DriveItem) -> bytes:
        export = SUPPORTED[item.mime][0]
        if export:
            r = self._get(f"/files/{item.id}/export", {"mimeType": export})
        else:
            if item.size and item.size > MAX_DOWNLOAD_BYTES:
                raise DriveError("File is larger than 20 MB")
            r = self._get(f"/files/{item.id}", {"alt": "media", "supportsAllDrives": "true"})
        if len(r.content) > MAX_DOWNLOAD_BYTES:
            raise DriveError("File is larger than 20 MB")
        return r.content
