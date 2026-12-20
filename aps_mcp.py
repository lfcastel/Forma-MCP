import os
import io
import sys
import re
import csv
import zipfile
import shutil
import contextlib
import base64
import json
import time
import asyncio
import getpass
import hashlib
import secrets
import argparse
import webbrowser
import urllib.parse
from datetime import datetime, timezone, timedelta
from typing import Any
from http.server import HTTPServer, BaseHTTPRequestHandler

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent, CallToolResult

# Read leniently so a missing value surfaces as a readable error from run(), not a
# bare KeyError at import (which an MCP client just reports as "failed to connect").
APS_CLIENT_ID = os.environ.get("APS_CLIENT_ID", "")
# The client secret is read per call by `_client_secret()`: env first, then the OS keychain.
APS_BASE = "https://developer.api.autodesk.com"
# The callback port must match the redirect URI registered on the APS app. Override with
# APS_CALLBACK_PORT (and register http://localhost:<port>/oauth/callback) if 8080 is taken.
CALLBACK_PORT = int(os.environ.get("APS_CALLBACK_PORT", "8080"))
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}/oauth/callback"
# `data:search` enables the recursive Data Management folder search used by `find_files`.
# It was added after the other scopes: a refresh token granted without it is refreshed
# with the scopes minus `data:search` (see `_refresh_tokens`), so nobody is forced to log
# in again; `find_files` then falls back to walking the folders until the next login.
SEARCH_SCOPE = "data:search"
SCOPES = "data:read data:write data:create data:search account:read account:write"
# Read-only mode (`FORMA_MCP_READ_ONLY=1` / `forma-mcp --read-only`): the tokens are
# requested with read scopes only, so APS itself rejects any write (403) whatever tool
# is called. A safety net for testers, not access control — the user can drop the flag.
READ_ONLY_SCOPES = "data:read data:search account:read"
APP_SCOPES = "account:read account:write"
READ_ONLY_APP_SCOPES = "account:read"


def _read_only() -> bool:
    return os.environ.get("FORMA_MCP_READ_ONLY", "").strip().lower() in ("1", "true", "yes", "on")


def _user_scopes() -> str:
    return READ_ONLY_SCOPES if _read_only() else SCOPES


def _app_scopes() -> str:
    return READ_ONLY_APP_SCOPES if _read_only() else APP_SCOPES


def _refresh_token_key() -> str:
    """Keychain key of the refresh token. Read-only mode keeps its own token so a stored
    full-scope login is never reused for a read-only session (and vice versa)."""
    return "refresh_token_readonly" if _read_only() else "refresh_token"

# The ACC Issues API routes per-region; all our Issues traffic is EMEA. Sent as
# the `x-ads-region` header on every Issues call (avoids the auto-route latency).
# One-line change here if a US hub is ever added.
ISSUES_REGION = "EMEA"

# The ACC Reviews (approval workflows) API is region-routed just like Issues; set this
# to your hubs' region. Sent as `x-ads-region` on every Reviews call.
REVIEWS_REGION = "EMEA"


def _data_dir() -> str:
    """Per-user state directory (tokens, audit logs, role cache): `FORMA_MCP_HOME`, else
    `~/.forma-mcp`. Deliberately not next to this script — under `uvx` the script lives in
    uv's cache env, which uv may wipe or rebuild at any time. Not created here; writers
    `makedirs` it on demand."""
    return os.environ.get("FORMA_MCP_HOME") or os.path.join(os.path.expanduser("~"), ".forma-mcp")


_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# Pre-packaging location (repo clone): still read so existing installs don't re-auth;
# the next save migrates the tokens to the data dir.
LEGACY_TOKEN_FILE = os.path.join(_SCRIPT_DIR, "tokens.json")


def _token_file() -> str:
    name = "tokens.readonly.json" if _read_only() else "tokens.json"
    return os.path.join(_data_dir(), name)

app = Server("aps-mcp")

# Default product access granted to users added/updated via bulk tools.
# docs = document management (core); insight = required by the Admin API.
DEFAULT_PRODUCTS = [
    {"key": "docs", "access": "member"},
    {"key": "insight", "access": "member"},
]

# The project `users:import` call is asynchronous (returns 202 + a jobId), so after a
# live bulk assign we poll the members list to confirm each user landed with their roles.
# Best-effort: a user unconfirmed within the budget is reported as `submitted`, not failed.
# (Tests set the delay to 0 so they never actually sleep.)
_ASSIGN_POLL_ATTEMPTS = 10
_ASSIGN_POLL_DELAY = 3.0

# Recursive tree walks (find_files, list_all_files, find_folder, find_recent_activity,
# export_permission_matrix) fan out one listing per folder. This caps how many
# listings are in flight at once — a burst/connection guard; the per-endpoint
# token buckets (`_pace_request`) do the actual rate pacing.
_WALK_CONCURRENCY = 8

# ---------------------------------------------------------------------------
# Credential storage (OS keychain, plaintext-file fallback)
# ---------------------------------------------------------------------------
# Secrets live in the OS keychain via `keyring` (Windows Credential Manager / DPAPI,
# macOS Keychain, Secret Service on Linux), keyed per APS client id. Only the refresh
# token is persisted — the 1-hour access token stays in memory. Without a usable
# keychain (headless Linux, or `FORMA_MCP_KEYRING=0`) keychain-only mode — the default —
# keeps the refresh token in memory only and finds no client secret; opting out with
# `FORMA_MCP_REQUIRE_KEYCHAIN=0` allows `APS_CLIENT_SECRET` and an owner-only
# `<data dir>/tokens.json`. The client secret never touches disk.

KEYRING_SERVICE = "forma-mcp"


def _keyring():
    """The `keyring` module when a real backend is available, else None."""
    if os.environ.get("FORMA_MCP_KEYRING", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    try:
        import keyring
        from keyring.backends import fail, null
    except ImportError:
        return None
    try:
        backend = keyring.get_keyring()
    except Exception:
        return None
    if isinstance(backend, (fail.Keyring, null.Keyring)):
        return None
    return keyring


def _kr_user(key: str, client_id: str | None = None) -> str:
    return f"{key}:{client_id or APS_CLIENT_ID}"


def _kr_get(key: str, client_id: str | None = None) -> str | None:
    kr = _keyring()
    if not kr:
        return None
    try:
        return kr.get_password(KEYRING_SERVICE, _kr_user(key, client_id))
    except Exception:
        return None


def _kr_set(key: str, value: str, client_id: str | None = None) -> bool:
    kr = _keyring()
    if not kr:
        return False
    try:
        kr.set_password(KEYRING_SERVICE, _kr_user(key, client_id), value)
        return True
    except Exception:
        return False


def _kr_delete(key: str, client_id: str | None = None) -> bool:
    kr = _keyring()
    if not kr:
        return False
    try:
        kr.delete_password(KEYRING_SERVICE, _kr_user(key, client_id))
        return True
    except Exception:  # PasswordDeleteError when absent
        return False


def _require_keychain() -> bool:
    """Keychain-only mode, on by default: the `APS_CLIENT_SECRET` env var is ignored (so
    the secret can't sit in plaintext in an MCP config file) and the refresh token is
    never written to a plaintext file. `FORMA_MCP_REQUIRE_KEYCHAIN=0` (or false/no/off)
    opts out, for a machine with no usable OS keychain (headless Linux, a container)."""
    value = os.environ.get("FORMA_MCP_REQUIRE_KEYCHAIN", "").strip().lower()
    return value not in ("0", "false", "no", "off")


def _client_secret() -> str:
    """`APS_CLIENT_SECRET` from the environment, else the keychain (`forma-mcp auth set-secret`).
    In keychain-only mode (the default) the env var is ignored."""
    env = "" if _require_keychain() else os.environ.get("APS_CLIENT_SECRET")
    return env or _kr_get("client_secret") or ""


def _env_secret_warning() -> str | None:
    """A warning about `APS_CLIENT_SECRET`: in keychain-only mode (the default) it is set
    but ignored; with the opt-out it is used although an OS keychain is available —
    either way it usually sits in plaintext in an MCP config file."""
    if not os.environ.get("APS_CLIENT_SECRET"):
        return None
    if _require_keychain():
        return ("APS_CLIENT_SECRET is set but ignored: keychain-only mode is the default. "
                "Store the secret with `forma-mcp auth set-secret` and remove it from the "
                "config; only on a machine with no OS keychain set "
                "FORMA_MCP_REQUIRE_KEYCHAIN=0 to use the env var.")
    if not _keyring():
        return None
    return ("APS_CLIENT_SECRET is set in the environment (typically in plaintext in the MCP "
            "config file) although an OS keychain is available. Move it there with "
            "`forma-mcp auth set-secret`, remove it from the config, and drop "
            "FORMA_MCP_REQUIRE_KEYCHAIN=0 so the env var is refused again.")


def _check_private_dir(path: str) -> None:
    """Refuse a state directory that is a symlink or (on POSIX) not owned by this user,
    and tighten it to 0700 — another local user must not be able to plant entries in it."""
    if os.path.islink(path):
        raise RuntimeError(f"Refusing to use {path}: it is a symbolic link.")
    if hasattr(os, "getuid"):
        st = os.stat(path)
        if st.st_uid != os.getuid():
            raise RuntimeError(f"Refusing to use {path}: it is owned by another user.")
        if st.st_mode & 0o077:
            os.chmod(path, 0o700)


def _write_private_file(path: str, text: str) -> None:
    """Write `text` readable by the owner only (0600 on POSIX; on Windows the user-profile
    ACLs already restrict it). Symlink-safe: the directory is checked, the content goes to
    a fresh temp file created with O_EXCL (+ O_NOFOLLOW where available) and is then
    atomically renamed over `path` — a pre-planted symlink at `path` is replaced, never
    followed."""
    directory = os.path.dirname(os.path.abspath(path))
    _check_private_dir(directory)
    tmp = os.path.join(directory, f".{os.path.basename(path)}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _plaintext_token_paths() -> tuple[str, ...]:
    # The legacy file predates read-only mode, so it always holds a full-scope token.
    return (_token_file(),) if _read_only() else (_token_file(), LEGACY_TOKEN_FILE)


def _read_plaintext_refresh_token() -> str | None:
    for path in _plaintext_token_paths():
        if os.path.islink(path):
            continue  # never read a token through a planted symlink
        try:
            with open(path) as f:
                rt = json.load(f).get("refresh_token")
        except (OSError, json.JSONDecodeError, AttributeError):
            continue
        if rt:
            return rt
    return None


def _remove_plaintext_tokens() -> list[str]:
    removed = []
    for path in _plaintext_token_paths():
        try:
            os.remove(path)
            removed.append(path)
        except OSError:
            pass
    return removed


def _load_refresh_token() -> str | None:
    """The stored refresh token. A plaintext `tokens.json` left by an older version is
    moved into the keychain (and the file deleted) the first time it's read."""
    rt = _kr_get(_refresh_token_key())
    if rt:
        return rt
    rt = _read_plaintext_refresh_token()
    if rt and _kr_set(_refresh_token_key(), rt):
        _remove_plaintext_tokens()
    return rt


def _save_refresh_token(rt: str) -> None:
    if _kr_set(_refresh_token_key(), rt):
        _remove_plaintext_tokens()
        return
    if _require_keychain():
        # Keychain-only mode: keep the refresh token in memory for this process only;
        # the next process does a fresh browser login rather than touch disk.
        print("[APS Auth] Keychain-only mode but no OS keychain is usable; the refresh "
              "token is kept in memory only (set FORMA_MCP_REQUIRE_KEYCHAIN=0 to allow an "
              "owner-only tokens.json instead).", file=sys.stderr, flush=True)
        return
    os.makedirs(_data_dir(), mode=0o700, exist_ok=True)
    _write_private_file(_token_file(), json.dumps({"refresh_token": rt}, indent=2))


def _clear_tokens(client_id: str | None = None) -> None:
    _kr_delete(_refresh_token_key(), client_id)
    _remove_plaintext_tokens()
    _user_token_cache.update(token=None, expires_at=0)


# ---------------------------------------------------------------------------
# 3-legged OAuth flow (authorization code + PKCE, with a `state` check)
# ---------------------------------------------------------------------------

# Access token for the 3-legged flow; memory only (see the storage note above).
_user_token_cache: dict = {"token": None, "expires_at": 0}

# How long the local callback server waits for the browser login before giving up.
_AUTH_CALLBACK_TIMEOUT = 300


def _pkce_pair() -> tuple[str, str]:
    """(code_verifier, S256 code_challenge) per RFC 7636."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def _build_auth_url(state: str, code_challenge: str) -> str:
    params = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": APS_CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "scope": _user_scopes(),
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    })
    return f"{APS_BASE}/authentication/v2/authorize?{params}"


def _bind_callback_server(handler_cls=BaseHTTPRequestHandler) -> HTTPServer:
    """Bind the local OAuth callback listener, failing with a clear message if the port
    is taken (another process squatting it would otherwise only surface after the
    browser login)."""
    try:
        return HTTPServer(("localhost", CALLBACK_PORT), handler_cls)
    except OSError as e:
        raise RuntimeError(
            f"Can't start the Autodesk login callback on localhost:{CALLBACK_PORT} ({e}). "
            "Another program is using that port: close it, or set APS_CALLBACK_PORT to a free "
            "port and register http://localhost:<port>/oauth/callback as a callback URL on "
            "your APS app."
        ) from e


def _wait_for_callback(expected_state: str, timeout: float | None = None,
                       server: "HTTPServer | None" = None) -> str:
    """Spin up a one-shot HTTP server on port 8080 and block until the auth code arrives.

    A callback whose `state` doesn't match this login is rejected (login CSRF / code
    injection), and the server gives up after `timeout` seconds instead of listening forever."""
    received: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            code = qs.get("code", [None])[0]
            state = qs.get("state", [None])[0]
            error = qs.get("error", [None])[0]
            if state is None or not secrets.compare_digest(state, expected_state):
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"<h2>Invalid or missing state parameter.</h2>")
            elif error:
                received["error"] = error
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"<h2>Authorization was not granted. You can close this tab.</h2>")
            elif code:
                received["code"] = code
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<h2>Authorization successful. You can close this tab.</h2>")
            else:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"<h2>Missing code parameter.</h2>")

        def log_message(self, *args):
            pass  # suppress access log noise

    deadline = time.monotonic() + (timeout or _AUTH_CALLBACK_TIMEOUT)
    if server is None:
        server = _bind_callback_server(Handler)
    else:
        server.RequestHandlerClass = Handler
    try:
        while "code" not in received and "error" not in received:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Timed out waiting for the Autodesk login callback.")
            server.timeout = min(remaining, 5)
            server.handle_request()
    finally:
        server.server_close()
    if "error" in received:
        raise RuntimeError(f"Autodesk authorization failed: {received['error']}")
    return received["code"]


def _get_basic_auth_header() -> str:
    """Build the Basic auth header value for client_credentials flows."""
    return base64.b64encode(
        f"{APS_CLIENT_ID}:{_client_secret()}".encode()
    ).decode()


async def _exchange_code(code: str, code_verifier: str) -> dict:
    creds = _get_basic_auth_header()
    async with httpx.AsyncClient() as client:
        res = await client.post(
            f"{APS_BASE}/authentication/v2/token",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {creds}",
            },
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": code_verifier,
            },
        )
        res.raise_for_status()
        return res.json()


def _without_search_scope(scopes: str) -> str:
    return " ".join(s for s in scopes.split() if s != SEARCH_SCOPE)


async def _refresh_tokens(refresh_token: str) -> dict:
    creds = _get_basic_auth_header()
    scopes = _user_scopes()
    async with httpx.AsyncClient() as client:
        async def _post(scope: str) -> httpx.Response:
            return await client.post(
                f"{APS_BASE}/authentication/v2/token",
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Authorization": f"Basic {creds}",
                },
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    # Re-request the session's scopes so a refreshed token never widens.
                    "scope": scope,
                },
            )

        res = await _post(scopes)
        if res.status_code == 400 and SEARCH_SCOPE in scopes.split():
            # A refresh token from a login made before `data:search` was requested can't
            # be refreshed with a wider scope: retry without it rather than forcing a new
            # browser login (`find_files` falls back to the folder walk without it).
            res = await _post(_without_search_scope(scopes))
        res.raise_for_status()
        return res.json()


def _remember_tokens(data: dict, previous_refresh_token: str | None = None) -> str:
    """Cache the access token in memory and persist the (rotated) refresh token."""
    _user_token_cache.update(
        token=data["access_token"],
        expires_at=time.time() + data.get("expires_in", 3600),
    )
    # APS rotates refresh tokens — always save the new one
    rt = data.get("refresh_token") or previous_refresh_token
    if rt:
        _save_refresh_token(rt)
    return data["access_token"]


async def _refresh_from_store() -> str | None:
    """Refresh using the stored refresh token; None when there is none or it's dead."""
    rt = _load_refresh_token()
    if not rt:
        return None
    try:
        data = await _refresh_tokens(rt)
    except httpx.HTTPStatusError:
        # Another forma-mcp process may have rotated the token under us — retry once
        # with whatever is stored now; otherwise it has expired (14-day window).
        latest = _load_refresh_token()
        if not latest or latest == rt:
            return None
        try:
            data = await _refresh_tokens(latest)
        except httpx.HTTPStatusError:
            return None
        rt = latest
    return _remember_tokens(data, rt)


async def get_access_token() -> str:
    """Return a valid 3-legged access token, refreshing or re-authorizing as needed."""
    # Happy path: valid access token still in window
    if _user_token_cache["token"] and time.time() < _user_token_cache["expires_at"] - 60:
        return _user_token_cache["token"]

    token = await _refresh_from_store()
    if token:
        return token

    # Full re-authorization needed — open browser and wait for callback
    state = secrets.token_urlsafe(32)
    verifier, challenge = _pkce_pair()
    auth_url = _build_auth_url(state, challenge)
    # Bind the listener first: if the port is taken we fail before sending the user to log in.
    server = _bind_callback_server()
    # stderr: stdout is the MCP stdio channel
    print(f"\n[APS Auth] Opening browser for authorization...\n{auth_url}\n", file=sys.stderr, flush=True)
    webbrowser.open(auth_url)

    # _wait_for_callback blocks the thread; run in executor so asyncio loop stays alive
    loop = asyncio.get_event_loop()
    code = await loop.run_in_executor(None, _wait_for_callback, state, None, server)

    data = await _exchange_code(code, verifier)
    return _remember_tokens(data)


def auth_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def _force_refresh_access_token() -> str:
    """Force a fresh 3-legged access token, ignoring the cached-token window.

    Used when APS returns 401 mid-batch: a long bulk run can outlive a token
    even though our cached `expires_at` hasn't elapsed (e.g. the token was
    revoked). Refreshes via the stored refresh token; falls back to the full
    `get_access_token` flow (browser re-auth) if that isn't possible.
    """
    _user_token_cache.update(token=None, expires_at=0)
    return await get_access_token()


def _bearer_refresher(hdrs: dict):
    """Return an async callback that force-refreshes the 3-legged token and
    updates `hdrs['Authorization']` in place.

    Pass the result as `on_unauthorized` to `_request_with_retry` (directly or
    via `get_all_folder_contents`) so a single shared headers dict keeps working
    across a token expiry without re-resolving anything. Guarded by an internal
    lock so concurrent bulk requests trigger at most one refresh."""
    lock = asyncio.Lock()

    async def _refresh() -> None:
        async with lock:
            current = hdrs.get("Authorization")
            new_token = await _force_refresh_access_token()
            new_auth = f"Bearer {new_token}"
            # If another concurrent request already refreshed, don't refresh again.
            if hdrs.get("Authorization") == current:
                hdrs["Authorization"] = new_auth

    return _refresh


def _to_bare_id(aps_id: str) -> str:
    """Strip the 'b.' prefix from APS hub/project IDs."""
    return aps_id.removeprefix("b.")


def _ensure_b_prefix(aps_id: str) -> str:
    """Re-add the 'b.' prefix used by Data-Management hub/project IDs (idempotent)."""
    return aps_id if aps_id.startswith("b.") else f"b.{aps_id}"


_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


def _extract_uuid(query: str) -> str | None:
    """Return the first UUID found in a bare ID, 'b.'-ID, or ACC URL — else None.

    A UUID means the query is an ID/URL (fast Admin-API path); its absence means
    the query is a project name (fan-out-by-name path)."""
    if not query:
        return None
    m = _UUID_RE.search(query)
    return m.group(0).lower() if m else None


def _is_url(query: str) -> bool:
    return "://" in (query or "")


def _extract_response_items(data: "Any") -> list:
    """Extract an item list from APS responses that use 'results', 'data', or bare lists."""
    if isinstance(data, list):
        return data
    return data.get("results", data.get("data", []))


def _norm_emails(emails: list[str]) -> list[str]:
    return [e.lower().strip() for e in emails]


def _norm_region(arguments: dict) -> str:
    return (arguments.get("region") or "EMEA").strip().upper()


def _error_body(r: "httpx.Response") -> "Any":
    """Return parsed JSON from a response, falling back to raw text."""
    try:
        return r.json()
    except Exception:
        return r.text


class APSQuotaError(Exception):
    """Raised when APS responds 429 (rate/quota limit) and the call cannot proceed.

    Carries a user-facing message and the `Retry-After` hint (seconds) if present,
    so the tool can report a clean "can't proceed right now" result instead of
    hanging on long retries or surfacing an opaque exception.
    """

    def __init__(self, message: str, retry_after: "int | None" = None):
        super().__init__(message)
        self.retry_after = retry_after


def _safe_int(value: "Any") -> "int | None":
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _quota_message(r: "httpx.Response") -> str:
    """Build a clear, user-facing message for a 429 response."""
    detail = ""
    try:
        body = r.json()
        if isinstance(body, dict):
            detail = body.get("developerMessage") or body.get("title") or body.get("detail") or ""
    except Exception:
        pass
    retry_after = r.headers.get("Retry-After")
    parts = ["Autodesk APS rate/quota limit reached (HTTP 429)."]
    if detail:
        parts.append(str(detail))
    if retry_after:
        parts.append(f"Retry-After: {retry_after}s.")
    parts.append(
        "The MCP server waited out the Retry-After period and retried, but the "
        "limit persisted — please wait a minute and try again."
    )
    return " ".join(parts)


# ---------------------------------------------------------------------------
# Client-side rate limiting (APS Data Management per-endpoint limits)
# ---------------------------------------------------------------------------
#
# APS enforces Data Management rate limits *per endpoint, per client ID, per
# minute* (https://aps.autodesk.com/en/docs/data/v2/overview/rate-limits/).
# A concurrency cap alone doesn't respect that (8 in-flight requests at ~200 ms
# each is ~2,400 rpm against a 300 rpm limit), so every request the dispatch
# client sends is paced through a token bucket keyed by its normalised
# endpoint. The buckets refill at the published limit scaled by
# `_RATE_LIMIT_HEADROOM` (other apps/sessions on the same client ID share the
# real bucket) and allow a burst of ~10 s worth of requests. A 429 response
# empties that endpoint's bucket for the `Retry-After` period so concurrent
# waiters hold off too, instead of each hitting the wall in turn.
#
# Limits from the published table (requests/minute). Paths are the URL path
# with `/project/v1` / `/data/v1` stripped and every id segment replaced by
# `{id}`. Data Management endpoints not listed here get `_DM_DEFAULT_LIMIT`
# (the table's floor). The other APS services publish their own limits —
# per endpoint (BIM 360 Docs) or per endpoint *group* (Admin, HQ, Issues,
# Reviews, RFIs, Submittals, Data Connector, OSS) — see `_rate_limit_for()`.

_DM_ENDPOINT_LIMITS: dict[tuple[str, str], int] = {
    ("GET", "/hubs"): 50,
    ("GET", "/hubs/{id}"): 50,
    ("GET", "/hubs/{id}/projects"): 50,
    ("GET", "/hubs/{id}/projects/{id}"): 50,
    ("GET", "/hubs/{id}/projects/{id}/hub"): 50,
    ("GET", "/hubs/{id}/projects/{id}/topFolders"): 300,
    ("GET", "/projects/{id}/downloads/{id}"): 300,
    ("GET", "/projects/{id}/jobs/{id}"): 300,
    ("POST", "/projects/{id}/downloads"): 50,
    ("POST", "/projects/{id}/storage"): 300,
    ("GET", "/projects/{id}/folders/{id}"): 300,
    ("GET", "/projects/{id}/folders/{id}/contents"): 300,
    ("GET", "/projects/{id}/folders/{id}/parent"): 50,
    ("GET", "/projects/{id}/folders/{id}/refs"): 50,
    ("GET", "/projects/{id}/folders/{id}/relationships/links"): 50,
    ("GET", "/projects/{id}/folders/{id}/relationships/refs"): 50,
    ("GET", "/projects/{id}/folders/{id}/search"): 300,
    ("POST", "/projects/{id}/folders"): 50,
    ("POST", "/projects/{id}/folders/{id}/relationships/refs"): 50,
    ("PATCH", "/projects/{id}/folders/{id}"): 50,
    ("GET", "/projects/{id}/items/{id}"): 300,
    ("GET", "/projects/{id}/items/{id}/parent"): 50,
    ("GET", "/projects/{id}/items/{id}/refs"): 300,
    ("GET", "/projects/{id}/items/{id}/relationships/refs"): 50,
    ("GET", "/projects/{id}/items/{id}/relationships/links"): 50,
    ("GET", "/projects/{id}/items/{id}/tip"): 50,
    ("GET", "/projects/{id}/items/{id}/versions"): 800,
    ("POST", "/projects/{id}/items"): 50,
    ("POST", "/projects/{id}/items/{id}/relationships/refs"): 50,
    ("PATCH", "/projects/{id}/items/{id}"): 50,
    ("GET", "/projects/{id}/versions/{id}"): 300,
    ("GET", "/projects/{id}/versions/{id}/downloadFormats"): 50,
    ("GET", "/projects/{id}/versions/{id}/downloads"): 50,
    ("GET", "/projects/{id}/versions/{id}/item"): 50,
    ("GET", "/projects/{id}/versions/{id}/refs"): 50,
    ("GET", "/projects/{id}/versions/{id}/relationships/links"): 50,
    ("GET", "/projects/{id}/versions/{id}/relationships/refs"): 50,
    ("POST", "/projects/{id}/versions"): 300,
    ("POST", "/projects/{id}/versions/{id}/relationships/refs"): 50,
    ("POST", "/projects/{id}/versions/{id}/relationships/links"): 50,
    ("PATCH", "/projects/{id}/versions/{id}"): 50,
    ("PATCH", "/projects/{id}/versions/{id}/relationships/links/{id}"): 50,
    ("POST", "/projects/{id}/commands"): 300,
}
_DM_DEFAULT_LIMIT = 50

# Fraction of the published limit we allow ourselves (the bucket is shared by
# every session using this client ID). Overridable via APS_RATE_HEADROOM.
_RATE_LIMIT_HEADROOM = float(os.environ.get("APS_RATE_HEADROOM", "0.8"))
# Master switch — tests turn pacing off (conftest) so mocked calls never sleep.
_RATE_LIMITING_ENABLED = os.environ.get("APS_RATE_LIMITING", "1") != "0"
# Longest single wait we'll honour from a Retry-After header, in seconds.
_RETRY_AFTER_CAP = 60

# Segments that are always followed by an id in Data Management URLs.
_DM_ID_PARENTS = frozenset({
    "hubs", "projects", "folders", "items", "versions", "downloads", "jobs", "links",
})


def _dm_endpoint_key(method: str, url: str) -> "tuple[str, str] | None":
    """Normalise a request into the `(METHOD, /path/with/{id}s)` key used by the
    rate-limit table, or None when the URL isn't a Data Management endpoint
    (those aren't paced). Ids are recognised positionally: any segment that
    follows `hubs`, `projects`, `folders`, … is an id, so URN-shaped ids with
    colons/dots are handled without needing to parse them."""
    path = urllib.parse.urlsplit(url).path
    for prefix in ("/project/v1", "/data/v1"):
        if path.startswith(prefix + "/"):
            path = path[len(prefix):]
            break
    else:
        return None
    out: list[str] = []
    prev = ""
    for seg in path.strip("/").split("/"):
        out.append("{id}" if prev in _DM_ID_PARENTS else seg)
        prev = seg
    return method.upper(), "/" + "/".join(out)


# BIM 360 Docs (Document Management) limits are per endpoint
# (https://aps.autodesk.com/en/docs/bim360/v1/overview/rate-limits/document-management-rate-limits/).
# Keys use the `bim360/docs/v1` path with ids replaced by `{id}`.
_DOCS_ENDPOINT_LIMITS: dict[tuple[str, str], int] = {
    ("POST", "/projects/{id}/versions/{id}/exports"): 100,
    ("GET", "/projects/{id}/versions/{id}/exports/{id}"): 1000,
    ("GET", "/projects/{id}/folders/{id}/permissions"): 100,
    ("POST", "/projects/{id}/folders/{id}/permissions:batch-create"): 50,
    ("POST", "/projects/{id}/folders/{id}/permissions:batch-update"): 50,
    ("POST", "/projects/{id}/folders/{id}/permissions:batch-delete"): 50,
    ("POST", "/projects/{id}/versions:batch-get"): 100,
    ("GET", "/projects/{id}/folders/{id}/custom-attribute-definitions"): 100,
    ("POST", "/projects/{id}/versions/{id}/custom-attributes:batch-update"): 50,
    ("POST", "/projects/{id}/folders/{id}/custom-attribute-definitions"): 50,
    ("GET", "/projects/{id}/naming-standards/{id}"): 100,
}
_DOCS_DEFAULT_LIMIT = 50
_DOCS_ID_PARENTS = frozenset({"projects", "folders", "versions", "exports", "naming-standards"})

_READ_METHODS = frozenset({"GET", "HEAD"})


def _rate_limit_for(method: str, url: str) -> "tuple[tuple[str, str], int] | None":
    """Map a request to `(bucket_key, published_limit_per_minute)`, or None for
    endpoints we don't pace (auth, signed S3 URLs, unknown APIs).

    Data Management and BIM 360 Docs are limited per endpoint; every other APS
    service publishes one limit for a whole endpoint *group*, so all of the
    group's requests share one bucket (key `("*", "<group>")`). Published limits:
    Hub Admin `construction/admin` 600 GET / 100 write, `hq` 100 combined;
    Issues 500; Reviews 200 GET / 100 POST; RFIs 100; Submittals 600; Data
    Connector 60; OSS 1000 overall."""
    method = method.upper()
    dm = _dm_endpoint_key(method, url)
    if dm is not None:
        return dm, _DM_ENDPOINT_LIMITS.get(dm, _DM_DEFAULT_LIMIT)
    parts = urllib.parse.urlsplit(url)
    if parts.hostname != _API_HOST:
        return None
    path = parts.path
    if path.startswith("/bim360/docs/v1/"):
        out: list[str] = []
        prev = ""
        for seg in path[len("/bim360/docs/v1"):].strip("/").split("/"):
            out.append("{id}" if prev in _DOCS_ID_PARENTS else seg)
            prev = seg
        key = (method, "/docs/" + "/".join(out))
        return key, _DOCS_ENDPOINT_LIMITS.get((method, "/" + "/".join(out)), _DOCS_DEFAULT_LIMIT)
    read = method in _READ_METHODS
    if path.startswith("/construction/admin/"):
        return (("*", "admin-read"), 600) if read else (("*", "admin-write"), 100)
    if path.startswith("/hq/"):
        return ("*", "hq"), 100
    if path.startswith("/construction/issues/"):
        return ("*", "issues"), 500
    if path.startswith("/construction/reviews/"):
        return (("*", "reviews-read"), 200) if read else (("*", "reviews-write"), 100)
    if path.startswith("/construction/rfis/"):
        return ("*", "rfis"), 100
    if path.startswith("/construction/submittals/"):
        return ("*", "submittals"), 600
    if path.startswith("/data-connector/"):
        return ("*", "data-connector"), 60
    if path.startswith("/oss/"):
        return ("*", "oss"), 1000
    return None


class _TokenBucket:
    """Token bucket that lets waiters *reserve* a token (balance may go negative)
    and sleep for exactly as long as their reservation is in the future, so N
    queued callers are spaced evenly at the refill rate instead of all waking at
    once. `penalize(seconds)` drains the bucket so nobody sends for that long."""

    def __init__(self, rate_per_min: float, burst_seconds: float = 10.0):
        self.rate = rate_per_min / 60.0                       # tokens per second
        self.capacity = max(1.0, self.rate * burst_seconds)
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self.blocked_until = 0.0

    def _refill(self, now: float) -> None:
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now

    def reserve(self) -> float:
        """Take one token; return the seconds the caller must wait before sending."""
        now = time.monotonic()
        self._refill(now)
        self.tokens -= 1.0
        wait = max(0.0, -self.tokens / self.rate)
        return max(wait, self.blocked_until - now)

    def penalize(self, seconds: float) -> None:
        """A 429 came back: stop sending on this endpoint for `seconds`."""
        now = time.monotonic()
        self._refill(now)
        self.tokens = min(self.tokens, 0.0)
        self.blocked_until = max(self.blocked_until, now + seconds)


_rate_buckets: dict[tuple[str, str], _TokenBucket] = {}


def _bucket_for(key: tuple[str, str], limit: "int | None" = None) -> _TokenBucket:
    """The shared bucket for `key`; `limit` (requests/minute) defaults to the
    Data Management table, for callers that pass a DM endpoint key."""
    bucket = _rate_buckets.get(key)
    if bucket is None:
        if limit is None:
            limit = _DM_ENDPOINT_LIMITS.get(key, _DM_DEFAULT_LIMIT)
        bucket = _rate_buckets[key] = _TokenBucket(limit * _RATE_LIMIT_HEADROOM)
    return bucket


async def _pace_request(request: httpx.Request) -> None:
    """httpx `request` event hook: wait for the endpoint's token before sending."""
    if not _RATE_LIMITING_ENABLED:
        return
    rl = _rate_limit_for(request.method, str(request.url))
    if rl is None:
        return
    wait = _bucket_for(*rl).reserve()
    if wait > 0:
        await asyncio.sleep(wait)


async def _note_rate_limited(response: httpx.Response) -> None:
    """httpx `response` event hook: on a 429, drain the endpoint's bucket for the
    Retry-After period so concurrent callers back off together."""
    if response.status_code != 429 or not _RATE_LIMITING_ENABLED:
        return
    rl = _rate_limit_for(response.request.method, str(response.request.url))
    if rl is None:
        return
    wait = _safe_int(response.headers.get("Retry-After")) or 10
    _bucket_for(*rl).penalize(min(wait, _RETRY_AFTER_CAP))


_API_HOST = urllib.parse.urlsplit(APS_BASE).hostname


async def _guard_request(request: httpx.Request) -> None:
    """httpx `request` event hook: a bearer/basic credential may only ever be sent over
    HTTPS to the APS API host. Requests without credentials (e.g. the pre-signed S3
    download URL a Data Connector job hands back) may go elsewhere."""
    if "authorization" not in request.headers:
        return
    if request.url.scheme != "https" or request.url.host != _API_HOST:
        raise RuntimeError(
            f"Refusing to send APS credentials to {request.url.scheme}://{request.url.host} "
            f"(only https://{_API_HOST} is allowed)."
        )


def _make_client(**kwargs) -> httpx.AsyncClient:
    """The AsyncClient every tool dispatch uses: credentials are pinned to the APS host,
    all requests are paced through the per-endpoint buckets, and every 429 is fed back
    into them."""
    return httpx.AsyncClient(
        event_hooks={"request": [_guard_request, _pace_request], "response": [_note_rate_limited]},
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 2-legged OAuth (app-only endpoints like HQ account users)
# ---------------------------------------------------------------------------

_app_token_cache: dict = {"token": None, "expires_at": 0}


async def get_app_token() -> str:
    """Return a valid 2-legged (client_credentials) access token."""
    now = time.time()
    if _app_token_cache["token"] and now < _app_token_cache["expires_at"] - 60:
        return _app_token_cache["token"]

    creds = _get_basic_auth_header()
    async with httpx.AsyncClient() as client:
        res = await client.post(
            f"{APS_BASE}/authentication/v2/token",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {creds}",
            },
            data={"grant_type": "client_credentials", "scope": _app_scopes()},
        )
        res.raise_for_status()
        data = res.json()
        _app_token_cache["token"] = data["access_token"]
        _app_token_cache["expires_at"] = now + data.get("expires_in", 3600)
        return _app_token_cache["token"]


# ---------------------------------------------------------------------------
# Pagination helper
# ---------------------------------------------------------------------------

async def get_all_pages(
    client: httpx.AsyncClient, url: str, headers: dict, params: dict | None = None
) -> list:
    items = []
    params = dict(params or {})
    params.setdefault("limit", 200)
    offset = 0
    while True:
        params["offset"] = offset
        res = await _request_with_retry(client, "get", url, headers=headers, params=params)
        res.raise_for_status()
        body = res.json()
        data = body.get("data") or body.get("results") or []
        items.extend(data)
        meta = body.get("meta", {})
        pagination = meta.get("pagination", {})
        total = pagination.get("totalResults", len(items))
        if len(items) >= total or not data:
            break
        offset = len(items)
    return items


async def _get_all_issues(
    client: httpx.AsyncClient,
    url: str,
    headers: dict,
    params: dict | None = None,
    *,
    page_limit: int = 100,
) -> list:
    """Fetch ALL rows from an ACC Issues API list endpoint (issues, issue-types,
    attribute-definitions/mappings).

    Same limit/offset scheme as `get_all_pages`, but the Issues API places the
    `pagination` object at the **top level** of the body (not under `meta`), so
    `get_all_pages` can't read `totalResults` and would stop after the first
    page. This loop reads it from the right place. Issues cap each page at 100;
    the type/attribute endpoints allow up to 200 (pass `page_limit`)."""
    items: list = []
    params = dict(params or {})
    params.setdefault("limit", page_limit)
    offset = 0
    while True:
        params["offset"] = offset
        res = await _request_with_retry(client, "get", url, headers=headers, params=params)
        res.raise_for_status()
        body = res.json()
        page = body.get("results") or []
        items.extend(page)
        total = (body.get("pagination") or {}).get("totalResults", len(items))
        if len(items) >= total or not page:
            break
        offset = len(items)
    return items


async def get_all_folder_contents(
    client: httpx.AsyncClient,
    project_id: str,
    folder_id: str,
    headers: dict,
    *,
    raise_on_error: bool = True,
    on_unauthorized=None,
    include_hidden: bool = False,
) -> list:
    """Return ALL items in a folder, following JSON:API `links.next` pagination.

    The Data Management `folders/{id}/contents` endpoint caps each page at 200
    items and exposes further pages via `links.next` — not the limit/offset +
    `meta.pagination` scheme that `get_all_pages` handles. Use this for any
    folder that may hold more than 200 files/subfolders.

    With `raise_on_error=False`, a non-success response (e.g. a 403 on a
    restricted subfolder) stops pagination and returns what was collected so
    far instead of raising — used by best-effort tree walks.

    With `include_hidden=True` the listing also returns soft-deleted (hidden)
    items and folders (`includeHidden=true`), each carrying `attributes.hidden`.
    The flag is re-applied to every `next` page so a long listing can't drop it.
    """
    url = f"{APS_BASE}/data/v1/projects/{project_id}/folders/{folder_id}/contents"
    params: dict | None = {"page[limit]": 200}
    if include_hidden:
        params["includeHidden"] = "true"
    items: list = []
    while url:
        res = await _request_with_retry(
            client, "get", url, headers=headers, params=params,
            on_unauthorized=on_unauthorized,
        )
        if not res.is_success:
            if raise_on_error:
                res.raise_for_status()
            break
        body = res.json()
        items.extend(body.get("data", []))
        nxt = (body.get("links") or {}).get("next")
        if isinstance(nxt, dict):
            url = nxt.get("href")
        elif isinstance(nxt, str):
            url = nxt
        else:
            url = None
        params = None  # the `next` href already carries pagination params
        if include_hidden and url and "includeHidden" not in url:
            params = {"includeHidden": "true"}
    return items


async def _resolve_start_folders(
    client: httpx.AsyncClient,
    token: str,
    headers: dict,
    hub_id: str,
    project_id: str,
    folder_path: str | None,
) -> list:
    """Return the folder(s) a recursive walk should start from: the resolved
    `folder_path` when given, else the project's top-level folders. Shared by
    `find_files`, `find_folder`, and `list_all_files`."""
    if folder_path:
        folder_id, _ = await _resolve_folder(client, token, hub_id, project_id, folder_path)
        return [{"id": folder_id, "attributes": {"displayName": folder_path}}]
    res = await client.get(
        f"{APS_BASE}/project/v1/hubs/{hub_id}/projects/{project_id}/topFolders",
        headers=headers,
    )
    res.raise_for_status()
    return res.json().get("data", [])


async def _walk_project_files(
    client: httpx.AsyncClient,
    project_id: str,
    headers: dict,
    start_folders: list,
    predicate=None,
    max_depth: int = 8,
) -> list[dict]:
    """Recursively collect files under each start folder (depth-bounded), returning
    file dicts with full display-name paths, newest first. `predicate(name_lower)`
    filters files; None keeps every file. Sub-folder listing errors are skipped
    (best-effort walk). Shared by `find_files` (substring predicate) and
    `list_all_files` (no predicate)."""
    results: list[dict] = []
    sem = asyncio.Semaphore(_WALK_CONCURRENCY)

    async def walk(folder_id: str, path: str, depth: int):
        if depth > max_depth:
            return
        async with sem:
            contents = await get_all_folder_contents(
                client, project_id, folder_id, headers, raise_on_error=False
            )
        tasks = []
        for item in contents:
            a = item.get("attributes", {})
            if item["type"] == "folders":
                tasks.append(walk(item["id"], f"{path}/{_folder_name(a)}", depth + 1))
                continue
            display_name = a.get("displayName", "")
            if predicate is None or predicate(display_name.lower()):
                results.append({
                    "name": display_name,
                    "path": f"{path}/{display_name}",
                    "id": item["id"],
                    "last_modified": a.get("lastModifiedTime"),
                    "modified_by": a.get("lastModifiedUserName"),
                })
        await asyncio.gather(*tasks)

    await asyncio.gather(*[
        walk(f["id"], _folder_name(f["attributes"]), 0) for f in start_folders
    ])
    results.sort(key=lambda x: x.get("last_modified") or "", reverse=True)
    return results


# Folder search (`GET folders/{id}/search`) serves page numbers 0-49 only: a search with
# more results than that is cut off, and `find_files` then walks the folders instead.
_SEARCH_MAX_PAGES = 50
# How far up `_search_folder_paths` climbs from a hit's folder looking for a start folder.
_SEARCH_PATH_MAX_DEPTH = 25


class _SearchUnavailable(Exception):
    """The folder search can't answer this query; the caller walks the folders instead.
    `reason` says why (no `data:search` scope, results cut off, ...)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _search_case_variants(query: str) -> list[str]:
    """Spellings of `query` to OR together in a `-contains` filter. Data Management
    filters are case-sensitive, so the common casings are sent and the hits are then
    matched case-insensitively on our side; a mixed-case file name the variants miss is
    the one known gap of the search compared with the walk."""
    variants: list[str] = []
    for v in (query, query.lower(), query.upper(), query.capitalize(), query.title()):
        if v and v not in variants:
            variants.append(v)
    return variants


async def _search_folder(
    client: httpx.AsyncClient,
    project_id: str,
    folder_id: str,
    headers: dict,
    query: str,
) -> tuple[list, dict]:
    """Search one folder and all its subfolders server-side for files whose name contains
    `query`. Returns (tip versions, {item_id: item}) across every page. Raises
    `_SearchUnavailable` when the endpoint refuses (e.g. 403 without the `data:search`
    scope) or the results run past the last servable page."""
    url = f"{APS_BASE}/data/v1/projects/{project_id}/folders/{folder_id}/search"
    params: dict | None = {
        "filter[attributes.name]-contains": ",".join(_search_case_variants(query)),
    }
    versions: list = []
    items: dict = {}
    pages = 0
    while url:
        if pages >= _SEARCH_MAX_PAGES:
            raise _SearchUnavailable("too_many_results")
        res = await _request_with_retry(client, "get", url, headers=headers, params=params)
        if not res.is_success:
            raise _SearchUnavailable(f"search_http_{res.status_code}")
        body = res.json()
        versions.extend(body.get("data") or [])
        for inc in body.get("included") or []:
            if inc.get("type") == "items" and inc.get("id"):
                items[inc["id"]] = inc
        pages += 1
        nxt = (body.get("links") or {}).get("next")
        url = nxt.get("href") if isinstance(nxt, dict) else (nxt if isinstance(nxt, str) else None)
        params = None  # the `next` href already carries the filter and page number
    return versions, items


def _parent_id(resource: dict) -> str | None:
    return (((resource.get("relationships") or {}).get("parent") or {}).get("data") or {}).get("id")


async def _search_folder_paths(
    client: httpx.AsyncClient,
    project_id: str,
    headers: dict,
    folder_ids: set,
    start_labels: dict,
) -> dict:
    """Map each folder id in `folder_ids` to its display path, climbing parent links
    (one folder GET per distinct ancestor, cached) until a start folder from
    `start_labels` ({folder_id: label}) is reached. A folder whose chain can't be read
    gets a best-effort partial path."""
    info: dict = {}  # folder_id -> (name, parent_id), or None when unreadable
    sem = asyncio.Semaphore(_WALK_CONCURRENCY)

    async def fetch(fid: str):
        async with sem:
            res = await _request_with_retry(
                client, "get", f"{APS_BASE}/data/v1/projects/{project_id}/folders/{fid}",
                headers=headers,
            )
        if not res.is_success:
            info[fid] = None
            return
        data = res.json().get("data") or {}
        info[fid] = (_folder_name(data.get("attributes") or {}), _parent_id(data))

    frontier = {f for f in folder_ids if f not in start_labels}
    for _ in range(_SEARCH_PATH_MAX_DEPTH):
        todo = [f for f in frontier if f not in info]
        if not todo:
            break
        await asyncio.gather(*[fetch(f) for f in todo])
        frontier = {
            info[f][1] for f in todo
            if info[f] and info[f][1] and info[f][1] not in start_labels
        }

    def path_of(fid: str) -> str:
        parts: list[str] = []
        cur = fid
        for _ in range(_SEARCH_PATH_MAX_DEPTH + 1):
            if cur in start_labels:
                parts.append(start_labels[cur])
                break
            node = info.get(cur)
            if not node:
                break
            parts.append(node[0])
            cur = node[1]
            if not cur:
                break
        return "/".join(reversed(parts))

    return {fid: path_of(fid) for fid in folder_ids}


async def _search_project_files(
    client: httpx.AsyncClient,
    project_id: str,
    headers: dict,
    start_folders: list,
    query: str,
    include_paths: bool = True,
) -> list[dict]:
    """`find_files` via the server-side folder search: one search per start folder, hits
    re-matched case-insensitively, rows shaped like `_walk_project_files`' (newest first).
    Raises `_SearchUnavailable` so the caller can fall back to the walk."""
    if "," in query:
        raise _SearchUnavailable("query_contains_comma")  # commas separate filter values
    found = await asyncio.gather(*[
        _search_folder(client, project_id, f["id"], headers, query) for f in start_folders
    ])
    q = query.lower()
    rows: dict = {}
    parents: dict = {}
    for versions, items in found:
        for v in versions:
            item_id = (((v.get("relationships") or {}).get("item") or {}).get("data") or {}).get("id")
            if not item_id or item_id in rows:
                continue
            item = items.get(item_id) or {}
            ia = item.get("attributes") or {}
            va = v.get("attributes") or {}
            name = ia.get("displayName") or va.get("name") or va.get("displayName") or ""
            if q not in name.lower():
                continue
            rows[item_id] = {
                "name": name,
                "path": name,
                "id": item_id,
                "last_modified": ia.get("lastModifiedTime") or va.get("lastModifiedTime"),
                "modified_by": ia.get("lastModifiedUserName") or va.get("lastModifiedUserName"),
            }
            parent = _parent_id(item)
            if parent:
                parents[item_id] = parent
    if include_paths and parents:
        start_labels = {f["id"]: _folder_name(f.get("attributes") or {}) for f in start_folders}
        paths = await _search_folder_paths(
            client, project_id, headers, set(parents.values()), start_labels
        )
        for item_id, parent in parents.items():
            folder_path = paths.get(parent)
            if folder_path:
                rows[item_id]["path"] = f"{folder_path}/{rows[item_id]['name']}"
    results = list(rows.values())
    results.sort(key=lambda x: x.get("last_modified") or "", reverse=True)
    return results


async def _walk_deleted_items(
    client: httpx.AsyncClient,
    project_id: str,
    headers: dict,
    start_folders: list,
    *,
    recursive: bool = True,
    include_folders: bool = True,
    max_depth: int = 8,
) -> dict:
    """Collect soft-deleted (hidden) files and folders under each start folder.

    Lists every folder with `includeHidden=true` and keeps the rows whose
    `attributes.hidden` is true (`deleted_via: "self"`). With `recursive`, the
    walk descends into live AND deleted sub-folders; anything found inside a
    deleted folder is reported too, even when not flagged hidden itself, with
    `deleted_via: "parent_folder"` and the deleted ancestor in `deleted_folder`
    (it disappears from the UI along with that folder). A start folder that is
    itself hidden (passed by URN) marks its whole subtree deleted. Sub-folder
    listing errors are collected in `errors`, not raised (best-effort walk).
    Read-only.
    """
    files: list[dict] = []
    folders: list[dict] = []
    errors: list[dict] = []
    sem = asyncio.Semaphore(_WALK_CONCURRENCY)

    async def walk(folder_id: str, path: str, depth: int, deleted_anc: str | None):
        if depth > max_depth:
            return
        async with sem:
            try:
                contents = await get_all_folder_contents(
                    client, project_id, folder_id, headers, include_hidden=True,
                )
            except httpx.HTTPStatusError as e:
                errors.append({"folder": path, "folder_id": folder_id,
                               "status": e.response.status_code})
                return
        tasks = []
        for item in contents:
            a = item.get("attributes") or {}
            hidden = bool(a.get("hidden"))
            is_folder = item.get("type") == "folders"
            name_ = _folder_name(a) if is_folder else (a.get("displayName") or a.get("name") or "")
            item_path = f"{path}/{name_}"
            if hidden or deleted_anc:
                row = {
                    "name": name_,
                    "path": item_path,
                    "id": item["id"],
                    "deleted_via": "self" if hidden else "parent_folder",
                    "last_modified": a.get("lastModifiedTime"),
                    "modified_by": a.get("lastModifiedUserName"),
                    "created": a.get("createTime"),
                    "created_by": a.get("createUserName"),
                }
                if not hidden:
                    row["deleted_folder"] = deleted_anc
                if is_folder:
                    if include_folders:
                        folders.append(row)
                else:
                    files.append(row)
            if is_folder and recursive:
                child_anc = deleted_anc or (item_path if hidden else None)
                tasks.append(walk(item["id"], item_path, depth + 1, child_anc))
        await asyncio.gather(*tasks)

    await asyncio.gather(*[
        walk(f["id"], _folder_name(f.get("attributes") or {}), 0,
             _folder_name(f.get("attributes") or {}) if (f.get("attributes") or {}).get("hidden") else None)
        for f in start_folders
    ])
    key = lambda x: x.get("last_modified") or ""
    files.sort(key=key, reverse=True)
    folders.sort(key=key, reverse=True)
    return {"files": files, "folders": folders, "errors": errors}


async def _request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    max_retries: int = 3,
    on_unauthorized=None,
    raise_on_exhausted: bool = True,
    **kwargs,
) -> httpx.Response:
    """Issue an HTTP request, retrying 429s (honouring `Retry-After`) and transient 503s.

    A 429 is APS's *rate-limit* signal — its body reads "Quota limit exceeded."
    even for an ordinary per-minute rate limit — so it is always worth waiting
    out: we sleep for the `Retry-After` the server asks for (capped at
    `_RETRY_AFTER_CAP`, falling back to a short exponential back-off when the
    header is missing) and retry. Only once `max_retries` are exhausted do we
    raise `APSQuotaError`, so the caller surfaces a clear "can't proceed" message
    rather than an opaque exception. (The client-side buckets in `_pace_request`
    exist to make this path rare.)

    When `on_unauthorized` is given (an async callback), a single 401 triggers it
    once — typically to refresh an expired token by mutating the shared headers
    dict in place — then the request is retried with the updated credentials. This
    lets a long bulk batch outlive a token. Without the callback, a 401 is returned
    unchanged (existing behaviour).

    `raise_on_exhausted=False` returns the final 429 response instead of raising,
    for bulk tools that record each row's outcome rather than aborting the batch.
    A `Retry-After` longer than `_RETRY_AFTER_CAP` is never retried early (APS
    asks callers to wait the full period): the call gives up straight away.
    """
    refreshed = False
    for attempt in range(max_retries + 1):
        r = await getattr(client, method)(url, **kwargs)
        # One-time token refresh on 401 (long batches can outlive a token).
        if r.status_code == 401 and on_unauthorized is not None and not refreshed:
            await on_unauthorized()
            refreshed = True
            continue
        # Transient 503 → brief, capped back-off, then retry.
        if r.status_code == 503 and attempt < max_retries:
            await asyncio.sleep(min(2 ** attempt, 10))
            continue
        if r.status_code != 429:
            return r
        # Rate limited → wait the full period APS asks for, then retry.
        wait = _safe_int(r.headers.get("Retry-After"))
        if wait is None:
            wait = min(5 * 2 ** attempt, 30)
        if attempt == max_retries or wait > _RETRY_AFTER_CAP:
            if not raise_on_exhausted:
                return r
            raise APSQuotaError(_quota_message(r), _safe_int(r.headers.get("Retry-After")))
        await asyncio.sleep(max(wait, 0))
    return r  # unreachable; keeps type-checkers happy


# ---------------------------------------------------------------------------
# Name → ID resolver layer
# ---------------------------------------------------------------------------

async def resolve_hub(
    client: httpx.AsyncClient,
    token: str,
    region: str = "EMEA",
    hub_name: str | None = None,
) -> tuple[str, str]:
    res = await client.get(f"{APS_BASE}/project/v1/hubs", headers=auth_headers(token))
    res.raise_for_status()
    hubs = res.json().get("data", [])
    if not hubs:
        raise ValueError("No hubs found for this account.")
    region_upper = region.upper()
    matched = [h for h in hubs if (h["attributes"].get("region") or "").upper() == region_upper]
    if not matched:
        available = [(h["attributes"]["name"], h["attributes"].get("region")) for h in hubs]
        raise ValueError(f"No {region_upper} hub found. Available hubs: {available}")
    if hub_name:
        hub_name_lower = hub_name.lower()
        exact = [h for h in matched if h["attributes"]["name"].lower() == hub_name_lower]
        partial = [h for h in matched if hub_name_lower in h["attributes"]["name"].lower()]
        name_matched = exact or partial
        if not name_matched:
            available_names = [h["attributes"]["name"] for h in matched]
            raise ValueError(f"Hub '{hub_name}' not found in {region_upper}. Available: {available_names}")
        hub = name_matched[0]
    else:
        hub = matched[0]
    return hub["id"], hub["attributes"]["name"]


async def resolve_project(
    client: httpx.AsyncClient,
    token: str,
    project_name: str,
    hub_id: str | None = None,
    region: str = "EMEA",
    hub_name: str | None = None,
) -> tuple[str, str, str]:
    if hub_id is None:
        hub_id, _ = await resolve_hub(client, token, region, hub_name=hub_name)

    projects = await get_all_pages(
        client, f"{APS_BASE}/project/v1/hubs/{hub_id}/projects", auth_headers(token)
    )

    name_lower = project_name.lower()
    exact = [p for p in projects if p["attributes"]["name"].lower() == name_lower]
    partial = [p for p in projects if name_lower in p["attributes"]["name"].lower()]

    candidates = exact or partial
    if not candidates:
        names = [p["attributes"]["name"] for p in projects[:20]]
        raise ValueError(
            f"Project '{project_name}' not found. Available projects (first 20): {names}"
        )
    if len(candidates) > 1 and not exact:
        names = [p["attributes"]["name"] for p in candidates]
        raise ValueError(
            f"Ambiguous project name '{project_name}'. Matches: {names}. Be more specific."
        )

    project = candidates[0]
    return hub_id, project["id"], project["attributes"]["name"]


async def _get_all_hubs(client: httpx.AsyncClient, token: str) -> list:
    """Return the raw hub list (data array) the account can see."""
    res = await client.get(f"{APS_BASE}/project/v1/hubs", headers=auth_headers(token))
    res.raise_for_status()
    return res.json().get("data", [])


def _project_ref(project_id: str, project_name: str, hub: dict | None,
                 platform: str | None, matched_by: str) -> dict:
    """Assemble a ProjectRef, always emitting 'b.'-prefixed IDs (see spec)."""
    hub = hub or {}
    hub_id = hub.get("id")
    attrs = hub.get("attributes", {})
    return {
        "project_id": _ensure_b_prefix(project_id),
        "project_name": project_name,
        "hub_id": _ensure_b_prefix(hub_id) if hub_id else None,
        "hub_name": attrs.get("name"),
        "region": attrs.get("region"),
        "platform": platform,
        "matched_by": matched_by,
    }


async def _resolve_project_ref(
    client: httpx.AsyncClient,
    token: str,
    query: str,
    region: str = "EMEA",
    hub_name: str | None = None,
    allow_multiple: bool = False,
) -> dict:
    """Resolve a project from a name, bare/'b.'-prefixed ID, or ACC URL, together
    with its owning hub. Returns a ProjectRef dict, or — for a name matching more
    than one project when ``allow_multiple`` — ``{"ambiguous": True, "candidates": [...]}``.

    ID/URL queries take the ACC Admin fast path (one call, auto-routed, no hub
    iteration). Name queries fan out across hubs. Raises ValueError on not-found
    and on ambiguity when ``allow_multiple`` is False."""
    if not query or not query.strip():
        raise ValueError("Empty project query — provide a project name, ID, or ACC URL.")
    query = query.strip()

    uuid = _extract_uuid(query)
    if uuid:
        return await _resolve_by_id(client, token, uuid, is_url=_is_url(query))
    return await _resolve_by_name(
        client, token, query, region=region, hub_name=hub_name, allow_multiple=allow_multiple
    )


async def _resolve_by_id(
    client: httpx.AsyncClient, token: str, bare_uuid: str, is_url: bool
) -> dict:
    """ID/URL fast path: ask the ACC Admin API for the project's owning account
    (hub) directly. 2-legged token, NO Region header (auto-routes across regions)."""
    app_token = await get_app_token()
    r = await client.get(
        f"{APS_BASE}/construction/admin/v1/projects/{bare_uuid}",
        params={"fields": "accountId,name,platform"},
        headers=auth_headers(app_token),
    )
    if r.status_code == 404:
        raise ValueError(
            f"Project {bare_uuid} not found — check the ID or your token's account access."
        )
    if r.status_code in (401, 403):
        # Token lacks account:read for the Admin GET — fall back to matching the id
        # across the hubs the 3-legged user token can see.
        return await _resolve_id_by_enumeration(client, token, bare_uuid, is_url=is_url)
    r.raise_for_status()
    data = r.json()

    account_id = data.get("accountId")
    hub = None
    if account_id:
        hubs = await _get_all_hubs(client, token)
        hub = next((h for h in hubs if _to_bare_id(h["id"]) == account_id), None)
        if hub is None:
            # The app token can see the project, but the signed-in user can't see its hub:
            # treat it as not found rather than disclose the project's name and account.
            raise ValueError(
                f"Project {bare_uuid} not found — check the ID or your token's account access."
            )
    return _project_ref(
        _ensure_b_prefix(bare_uuid),
        data.get("name"),
        hub,
        data.get("platform"),
        "url" if is_url else "id",
    )


async def _resolve_id_by_enumeration(
    client: httpx.AsyncClient, token: str, bare_uuid: str, is_url: bool
) -> dict:
    """Fallback ID resolver: scan every hub's project list for a matching project id."""
    hubs = await _get_all_hubs(client, token)
    results = await _gather_bounded(
        8,
        [
            (lambda h=h: get_all_pages(
                client, f"{APS_BASE}/project/v1/hubs/{h['id']}/projects", auth_headers(token)
            ))
            for h in hubs
        ],
    )
    for hub, projects in zip(hubs, results):
        for p in projects:
            if _to_bare_id(p["id"]) == bare_uuid:
                return _project_ref(
                    p["id"], p["attributes"]["name"], hub, None, "url" if is_url else "id"
                )
    raise ValueError(
        f"Project {bare_uuid} not found — check the ID or your token's account access."
    )


async def _resolve_by_name(
    client: httpx.AsyncClient,
    token: str,
    query: str,
    region: str = "EMEA",
    hub_name: str | None = None,
    allow_multiple: bool = False,
) -> dict:
    """Name path: fan out across hubs and partial-match the project name. Searching
    every hub (not just the region's first) is the wrong-hub fix."""
    hubs = await _get_all_hubs(client, token)
    if not hubs:
        raise ValueError("No hubs found for this account.")

    search_hubs = hubs
    if hub_name:
        hn = hub_name.lower()
        exact = [h for h in hubs if h["attributes"]["name"].lower() == hn]
        partial = [h for h in hubs if hn in h["attributes"]["name"].lower()]
        search_hubs = exact or partial
        if not search_hubs:
            available = [h["attributes"]["name"] for h in hubs]
            raise ValueError(f"Hub '{hub_name}' not found. Available hubs: {available}")

    project_lists = await _gather_bounded(
        8,
        [
            (lambda h=h: get_all_pages(
                client, f"{APS_BASE}/project/v1/hubs/{h['id']}/projects", auth_headers(token)
            ))
            for h in search_hubs
        ],
    )

    name_lower = query.lower()
    exact_matches, partial_matches = [], []
    for hub, projects in zip(search_hubs, project_lists):
        for p in projects:
            pname = p["attributes"]["name"]
            if pname.lower() == name_lower:
                exact_matches.append((p, hub))
            elif name_lower in pname.lower():
                partial_matches.append((p, hub))

    matches = exact_matches or partial_matches
    if not matches:
        searched = [h["attributes"]["name"] for h in search_hubs]
        raise ValueError(f"Project '{query}' not found — searched hubs: {searched}")

    if len(matches) > 1 and not exact_matches:
        candidates = [
            _project_ref(p["id"], p["attributes"]["name"], hub, None, "name")
            for p, hub in matches
        ]
        if allow_multiple:
            return {"ambiguous": True, "candidates": candidates}
        names = [f"{c['project_name']} ({c['hub_name']})" for c in candidates]
        raise ValueError(
            f"Ambiguous project name '{query}'. Matches: {names}. Be more specific "
            f"(pass a project ID/URL or hub_name)."
        )

    project, hub = matches[0]
    return _project_ref(project["id"], project["attributes"]["name"], hub, None, "name")


async def _resolve_project_arg(
    client: httpx.AsyncClient, token: str, arguments: dict
) -> tuple[str, str, str]:
    """Entry-point resolver for project-scoped tools: accepts either the new
    ``project`` param (name / ID / ACC URL) or the legacy ``project_name`` alias,
    and returns the ``(hub_id, project_id, project_name)`` tuple every call site
    already expects. Raises on not-found/ambiguous (single-project semantics)."""
    query = arguments.get("project") or arguments.get("project_name")
    if not query:
        raise ValueError(
            "Provide 'project' (project name, ID, or ACC URL) or 'project_name'."
        )
    ref = await _resolve_project_ref(
        client,
        token,
        query,
        region=_norm_region(arguments),
        hub_name=arguments.get("hub_name"),
        allow_multiple=False,
    )
    return ref["hub_id"], ref["project_id"], ref["project_name"]


async def _resolve_issue_project(
    client: httpx.AsyncClient, token: str, arguments: dict
) -> tuple[str, str]:
    """Resolve a project for the Issues API: same resolution as every other tool,
    but returns the **bare** project id (no 'b.' prefix) that the Issues endpoints
    require, plus the resolved display name."""
    _, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
    return _to_bare_id(project_id), resolved_name


async def _resolve_issue_ref(
    client: httpx.AsyncClient, issue_hdrs: dict, project_id: str, arguments: dict
) -> str:
    """Return an issue's UUID from either ``issue_id`` (a UUID, preferred) or
    ``display_id`` (the friendly issue number, e.g. 191). A display id is resolved
    with one cheap list call filtered on ``filter[displayId]``. Raises ValueError
    if neither is given or the display id matches nothing."""
    issue_id = arguments.get("issue_id")
    if issue_id:
        return issue_id
    display_id = arguments.get("display_id")
    if display_id is None:
        raise ValueError("Provide 'issue_id' (UUID) or 'display_id' (the issue number).")
    url = f"{APS_BASE}/construction/issues/v1/projects/{project_id}/issues"
    rows = await _get_all_issues(
        client, url, issue_hdrs,
        {"filter[displayId]": display_id, "fields": "id,displayId"}, page_limit=2,
    )
    if not rows:
        raise ValueError(f"No issue with displayId {display_id} in this project.")
    return rows[0]["id"]


# ---------------------------------------------------------------------------
# Approval-workflow (ACC Reviews API) helpers
# ---------------------------------------------------------------------------

WORKFLOWS_URL = APS_BASE + "/construction/reviews/v1/projects/{pid}/workflows"


async def _resolve_review_project(
    client: httpx.AsyncClient, token: str, arguments: dict
) -> tuple[str, str]:
    """Resolve a project for the Reviews API → (bare project UUID, display name).
    Same resolution as every other tool; the Reviews endpoints want the bare id."""
    _, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
    return _to_bare_id(project_id), resolved_name


async def _resolve_workflow_ref(
    client: httpx.AsyncClient, wf_hdrs: dict, bare_project_id: str, arguments: dict
) -> str:
    """Return an approval workflow's UUID from ``workflow_id`` (a UUID, preferred)
    or ``name`` (one list call, exact case-insensitive match). Raises ValueError if
    neither is given, the name matches nothing, or it is ambiguous."""
    workflow_id = arguments.get("workflow_id")
    if workflow_id:
        return workflow_id
    name = arguments.get("name")
    if not name:
        raise ValueError("Provide 'workflow_id' (UUID) or 'name'.")
    rows = await _get_all_issues(
        client, WORKFLOWS_URL.format(pid=bare_project_id), wf_hdrs, page_limit=50
    )
    matches = [w for w in rows if (w.get("name") or "").lower() == name.lower()]
    if not matches:
        raise ValueError(f"No workflow named '{name}' in this project.")
    if len(matches) > 1:
        raise ValueError(f"Multiple workflows named '{name}' — pass 'workflow_id' instead.")
    return matches[0]["id"]


REVIEWS_URL = APS_BASE + "/construction/reviews/v1/projects/{pid}/reviews"

# list_reviews: friendly snake_case param → Reviews API query key.
_REVIEW_FILTER_MAP = {
    "workflow_id": "filter[workflowId]",
    "status": "filter[status]",
    "name": "filter[name]",
    "sequence_id": "filter[sequenceId]",
    "current_step_due_date": "filter[currentStepDueDate]",
    "created_at": "filter[createdAt]",
    "updated_at": "filter[updatedAt]",
    "finished_at": "filter[finishedAt]",
    "next_action_by_user": "filter[nextActionByUser]",
    "next_action_by_role": "filter[nextActionByRole]",
    "next_action_by_company": "filter[nextActionByCompany]",
    "archived_by": "filter[archivedBy]",
    "archived_at": "filter[archivedAt]",
    "approved_by": "filter[approvedBy]",
    "approved_at": "filter[approvedAt]",
    "sort": "sort",
}


def _review_list_params(arguments: dict) -> dict:
    """Map list_reviews' friendly args onto the Reviews API query keys (only the
    ones provided). ``archived`` is a bool → 'true'/'false'; ``approved_by`` may be
    a list (≤10 ids), sent comma-joined."""
    params: dict = {}
    for arg, key in _REVIEW_FILTER_MAP.items():
        value = arguments.get(arg)
        if value is None or value == "":
            continue
        if isinstance(value, list):
            value = ",".join(str(v) for v in value)
        params[key] = str(value)
    if arguments.get("archived") is not None:
        params["filter[archived]"] = str(arguments["archived"]).lower()
    return params


async def _resolve_review_file_versions(
    client: httpx.AsyncClient, token: str, hub_id: str, project_id: str,
    hdrs: dict, arguments: dict,
) -> list[dict]:
    """Collect create_review's ``fileVersions`` (``[{urn}]``) from raw version URNs
    (``file_versions``) and/or ``files`` given as ``{folder_path, file_name}`` — the
    latter resolved to each file's tip (latest) version, listing each folder once.
    Raises ValueError on an unknown folder/file or when no file is given."""
    files = arguments.get("files") or []
    requested = len(arguments.get("file_versions") or []) + len(files)
    if requested > 1000:
        raise ValueError(f"A review holds at most 1000 file versions (got {requested}).")
    out: list[dict] = []
    for v in (arguments.get("file_versions") or []):
        out.append(v if isinstance(v, dict) else {"urn": v})
    listings: dict[str, list] = {}
    for f in files:
        folder_path = f.get("folder_path")
        file_name = (f.get("file_name") or "").strip()
        if not folder_path or not file_name:
            raise ValueError("Each 'files' entry needs 'folder_path' and 'file_name'.")
        if folder_path not in listings:
            folder_id, _ = await _resolve_folder(client, token, hub_id, project_id, folder_path)
            contents = await get_all_folder_contents(client, project_id, folder_id, hdrs)
            listings[folder_path] = [i for i in contents if i["type"] == "items"]
        items = listings[folder_path]
        match = next(
            (i for i in items
             if (i["attributes"].get("displayName") or "").lower() == file_name.lower()),
            None,
        )
        if match is None:
            available = [i["attributes"].get("displayName") for i in items]
            raise ValueError(
                f"File '{file_name}' not found in '{folder_path}'. Available files: {available}"
            )
        tip = match.get("relationships", {}).get("tip", {}).get("data", {}).get("id")
        if not tip:
            item_r = await client.get(
                f"{APS_BASE}/data/v1/projects/{project_id}/items/{match['id']}", headers=hdrs,
            )
            item_r.raise_for_status()
            tip = (item_r.json().get("data", {})
                   .get("relationships", {}).get("tip", {}).get("data", {}).get("id"))
        if not tip:
            raise ValueError(f"Could not determine tip version for '{file_name}'.")
        out.append({"urn": tip})

    if not out:
        raise ValueError("Provide at least one file via 'file_versions' or 'files'.")
    if len(out) > 1000:
        raise ValueError(f"A review holds at most 1000 file versions (got {len(out)}).")
    return out


# ---------------------------------------------------------------------------
# File download (Data Management version -> OSS storage object -> signed S3 URL)
# ---------------------------------------------------------------------------

_DOWNLOAD_DEFAULT_MAX_MB = 200
_DOWNLOAD_HARD_MAX_MB = 2048
_STORAGE_URN_PREFIX = "urn:adsk.objects:os.object:"
_BUCKET_KEY_RE = re.compile(r"^[a-z0-9._-]{3,128}$")


def _downloads_dir() -> str:
    """Where download_file saves files. Fixed under the per-user data dir — the model
    never picks the destination, so a download can't overwrite an arbitrary file."""
    return os.path.join(_data_dir(), "downloads")


def _safe_download_name(display_name: str, version_number: "int | None") -> str:
    """A local file name derived from an ACC display name: the basename only (no
    directory parts), control/reserved characters replaced, the version number
    inserted before the extension (`MIDP.xlsx` -> `MIDP.v12.xlsx`)."""
    base = (display_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = re.sub(r'[\x00-\x1f<>:"|?*]', "_", base).strip(" .") or "download"
    stem, ext = os.path.splitext(base)
    if not stem:
        stem, ext = ext or "download", ""
    if version_number is not None:
        stem = f"{stem}.v{version_number}"
    return stem[:180] + ext[:20]


def _parse_storage_urn(urn: str) -> tuple[str, str]:
    """Split a version's storage id (`urn:adsk.objects:os.object:<bucket>/<key>`) into
    (bucket_key, object_key)."""
    if not isinstance(urn, str) or not urn.startswith(_STORAGE_URN_PREFIX):
        raise ValueError(f"Unexpected storage id: {str(urn)[:120]!r}")
    bucket, _, key = urn[len(_STORAGE_URN_PREFIX):].partition("/")
    if not _BUCKET_KEY_RE.match(bucket) or not key:
        raise ValueError(f"Unexpected storage id: {urn[:120]!r}")
    return bucket, key


async def _find_item_in_folder(
    client: httpx.AsyncClient, token: str, hub_id: str, project_id: str,
    hdrs: dict, folder_path: str, file_name: str,
) -> dict:
    """Return the item whose display name matches `file_name` (case-insensitive) in
    `folder_path`; ValueError listing the available names otherwise."""
    folder_id, _ = await _resolve_folder(client, token, hub_id, project_id, folder_path)
    contents = await get_all_folder_contents(client, project_id, folder_id, hdrs)
    items = [i for i in contents if i["type"] == "items"]
    wanted = file_name.strip().lower()
    match = next(
        (i for i in items if (i["attributes"].get("displayName") or "").lower() == wanted),
        None,
    )
    if match is None:
        available = [i["attributes"].get("displayName") for i in items]
        raise ValueError(
            f"File '{file_name}' not found in '{folder_path}'. Available files: {available}"
        )
    return match


async def _resolve_download_version(
    client: httpx.AsyncClient, token: str, hub_id: str, project_id: str,
    hdrs: dict, arguments: dict,
) -> dict:
    """Return the Data Management version object download_file should fetch: an
    explicit `version_urn`, else the item's (`item_id`, or `folder_path`+`file_name`)
    tip, or the version with `version_number`."""
    version_urn = arguments.get("version_urn")
    if version_urn:
        if not isinstance(version_urn, str) or not version_urn.startswith("urn:adsk.") \
                or len(version_urn) > 512:
            raise ValueError("version_urn must be a version URN (urn:adsk.wipprod:fs.file:...?version=N).")
        r = await _request_with_retry(
            client, "get",
            f"{APS_BASE}/data/v1/projects/{project_id}/versions/"
            f"{urllib.parse.quote(version_urn, safe='')}",
            headers=hdrs,
        )
        r.raise_for_status()
        return r.json().get("data") or {}

    item_id = arguments.get("item_id")
    if not item_id:
        folder_path, file_name = arguments.get("folder_path"), arguments.get("file_name")
        if not folder_path or not (file_name or "").strip():
            raise ValueError(
                "Identify the file with 'version_urn', 'item_id', or 'folder_path' + 'file_name'."
            )
        item = await _find_item_in_folder(
            client, token, hub_id, project_id, hdrs, folder_path, file_name,
        )
        item_id = item["id"]

    version_number = arguments.get("version_number")
    if version_number is None:
        r = await _request_with_retry(
            client, "get", f"{APS_BASE}/data/v1/projects/{project_id}/items/{item_id}/tip",
            headers=hdrs,
        )
        r.raise_for_status()
        return r.json().get("data") or {}

    url: "str | None" = f"{APS_BASE}/data/v1/projects/{project_id}/items/{item_id}/versions"
    seen: list = []
    while url:
        r = await _request_with_retry(client, "get", url, headers=hdrs)
        r.raise_for_status()
        body = r.json()
        for v in body.get("data", []):
            n = (v.get("attributes") or {}).get("versionNumber")
            if n == int(version_number):
                return v
            seen.append(n)
        nxt = (body.get("links") or {}).get("next")
        url = nxt.get("href") if isinstance(nxt, dict) else (nxt if isinstance(nxt, str) else None)
    raise ValueError(f"Version {version_number} not found. Available versions: {sorted(n for n in seen if n is not None)}")


@contextlib.contextmanager
def _private_output(dest_path: str):
    """Yield a binary file object whose content lands at `dest_path` owner-only and
    symlink-safe like `_write_private_file()`: the directory is created/checked, bytes go
    to a fresh temp file (O_EXCL|O_NOFOLLOW, 0600) that is atomically renamed over
    `dest_path` on success and removed on any error."""
    directory = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(directory, mode=0o700, exist_ok=True)
    _check_private_dir(directory)
    tmp = os.path.join(directory, f".{os.path.basename(dest_path)}.{secrets.token_hex(8)}.part")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            yield f
        os.replace(tmp, dest_path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


async def _stream_to_private_file(
    client: httpx.AsyncClient, urls: list[str], dest_path: str, max_bytes: int,
) -> tuple[int, str]:
    """Stream the (pre-signed, credential-free) `urls` — concatenated in order — into
    `dest_path` via `_private_output()`. Aborts once more than `max_bytes` arrive.
    Returns (size_bytes, sha1_hex)."""
    sha1 = hashlib.sha1()
    size = 0
    with _private_output(dest_path) as f:
        for url in urls:
            if urllib.parse.urlsplit(url).scheme != "https":
                raise ValueError("Refusing a non-HTTPS download URL.")
            async with client.stream(
                "GET", url, timeout=httpx.Timeout(30.0, read=300.0),
            ) as r:
                r.raise_for_status()
                async for chunk in r.aiter_bytes():
                    size += len(chunk)
                    if size > max_bytes:
                        raise ValueError(
                            f"File exceeds max_size_mb ({max_bytes // (1024 * 1024)} MB); "
                            "raise max_size_mb to download it."
                        )
                    sha1.update(chunk)
                    f.write(chunk)
    return size, sha1.hexdigest()


# ---------------------------------------------------------------------------
# File attributes (Docs custom attributes, revision, approval status)
# ---------------------------------------------------------------------------

_ATTR_BATCH_SIZE = 50          # versions:batch-get accepts at most 50 URNs per call
_ATTR_DEFAULT_MAX_FILES = 5000
_ATTR_HARD_MAX_FILES = 20000
_ATTR_CSV_THRESHOLD = 200     # output "auto" switches to a CSV file above this many files
_ATTR_BASE_COLUMNS = (
    "path", "name", "item_id", "version_urn", "version_number", "revision_number",
    "approval_status", "approval_status_value", "title", "number", "process_state",
    "created", "created_by", "last_modified", "last_modified_by",
)


def _file_attributes_dir() -> str:
    return os.path.join(_data_dir(), "file_attributes")


def _write_attributes_csv(rows: list[dict], project_name: str) -> tuple[str, list[str]]:
    """Write get_file_attributes rows to an owner-only CSV (one column per custom attribute,
    prefixed 'attr:'). Returns (path, attribute_names)."""
    attr_names = sorted({k for r in rows for k in (r.get("custom_attributes") or {})}, key=str.lower)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(
        _file_attributes_dir(),
        _safe_download_name(f"{project_name}_{stamp}_{secrets.token_hex(3)}.csv", None),
    )
    with _private_output(path) as raw:
        f = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        w = csv.writer(f)
        w.writerow(list(_ATTR_BASE_COLUMNS) + [f"attr:{a}" for a in attr_names])
        for r in rows:
            ca = r.get("custom_attributes") or {}
            w.writerow([r.get(c) if r.get(c) is not None else "" for c in _ATTR_BASE_COLUMNS]
                       + [ca.get(a, "") for a in attr_names])
        f.flush()
        f.detach()  # leave closing the raw file to _private_output
    return path, attr_names


def _check_adsk_urn(value: "Any", what: str) -> str:
    if not isinstance(value, str) or not value.startswith("urn:adsk.") or len(value) > 512:
        raise ValueError(f"{what} must be an ACC URN (urn:adsk....), got {str(value)[:80]!r}.")
    return value


def _version_number_from_urn(urn: "str | None") -> "int | None":
    m = re.search(r"[?&]version=(\d+)", urn or "")
    return int(m.group(1)) if m else None


def _fmt_version_attrs(r: dict) -> dict:
    """One versions:batch-get result -> a flat, token-lean row. Custom attributes become
    a {name: value} map (only attributes that hold a value are returned by the API)."""
    approval = r.get("approvalStatus") or {}
    return {
        "name": r.get("name"),
        "item_id": r.get("itemUrn"),
        "version_urn": r.get("urn"),
        "version_number": _version_number_from_urn(r.get("urn")),
        "revision_number": r.get("revisionNumber"),
        "approval_status": approval.get("label"),
        "approval_status_value": approval.get("value"),
        "title": r.get("title") or None,
        "number": r.get("number") or None,
        "process_state": r.get("processState"),
        # created = when this version was added ("Version added at" in the Files log);
        # last_modified also moves on attribute-only edits (e.g. a status change).
        # The API sends "" as the user name for system actions -> None.
        "created": r.get("createTime"),
        "created_by": r.get("createUserName") or None,
        "last_modified": r.get("lastModifiedTime"),
        "last_modified_by": r.get("lastModifiedUserName") or None,
        "custom_attributes": {
            ca.get("name"): ca.get("value") for ca in (r.get("customAttributes") or [])
            if ca.get("name") is not None
        },
    }


async def _batch_get_version_attrs(
    client: httpx.AsyncClient, hdrs: dict, bare_project_id: str, urns: list[str],
) -> tuple[list[dict], list[dict]]:
    """POST versions:batch-get in chunks of 50 (bounded fan-out). Returns
    (results, errors); a failed chunk reports one error row per URN in it."""
    url = f"{APS_BASE}/bim360/docs/v1/projects/{bare_project_id}/versions:batch-get"
    post_hdrs = {**hdrs, "Content-Type": "application/json"}
    chunks = [urns[i:i + _ATTR_BATCH_SIZE] for i in range(0, len(urns), _ATTR_BATCH_SIZE)]

    def _factory(chunk):
        async def run():
            r = await _request_with_retry(client, "post", url, headers=post_hdrs, json={"urns": chunk})
            if not r.is_success:
                body = _error_body(r)
                return [], [{"urn": u, "code": r.status_code, "detail": body} for u in chunk]
            body = r.json()
            return body.get("results") or [], body.get("errors") or []
        return run

    results: list[dict] = []
    errors: list[dict] = []
    for res, errs in await _gather_bounded(4, [_factory(c) for c in chunks]):
        results.extend(res)
        errors.extend(errs)
    return results, errors


async def _get_attribute_definitions(
    client: httpx.AsyncClient, hdrs: dict, bare_project_id: str, folder_id: str,
) -> list[dict]:
    """Every custom attribute defined on a folder (incl. unset ones and drop-down values)."""
    rows = await _get_all_issues(
        client,
        f"{APS_BASE}/bim360/docs/v1/projects/{bare_project_id}/folders/"
        f"{urllib.parse.quote(folder_id, safe='')}/custom-attribute-definitions",
        hdrs, page_limit=200,
    )
    return [
        {k: v for k, v in (("id", d.get("id")), ("name", d.get("name")),
                           ("type", d.get("type")), ("values", d.get("arrayValues"))) if v is not None}
        for d in rows
    ]


# ---------------------------------------------------------------------------
# Data Connector: generic data requests + extract download
# ---------------------------------------------------------------------------

DC_STANDARD_SERVICE_GROUPS = (
    "all", "activities", "admin", "assets", "checklists", "cost", "dailylogs", "forms", "iq",
    "issues", "locations", "markups", "meetingminutes", "photos", "relationships", "reviews",
    "rfis", "schedule", "sheets", "submittals", "submittalsacc", "transmittals",
)
DC_CDC_SERVICE_GROUPS = (
    "cdcadmin", "cdccost", "cdcissues", "cdclocations", "cdcrfis", "cdcschedule",
    "cdcsubmittalsacc", "cdcsheets", "cdcmeetingminutes", "cdctransmittals",
)
DC_DATE_RANGES = ("TODAY", "YESTERDAY", "PAST_7_DAYS", "MONTH_TO_DATE", "LAST_MONTH", "CUSTOM")
_DC_MAX_PROJECTS = 50
_DC_POLL_INTERVAL = 15          # seconds between job-status polls (tests set 0)
_DC_DEFAULT_WAIT = 600
_DC_MAX_WAIT = 1500
_DC_DEFAULT_MAX_ZIP_MB = 500
_DC_MAX_UNCOMPRESSED = 4 * 1024 ** 3


def _data_connector_dir() -> str:
    return os.path.join(_data_dir(), "data_connector")


def _dc_request_payload(arguments: dict, bare_project_ids: list[str]) -> dict:
    """Validate the friendly create_data_request args and build the one-time request body."""
    groups = arguments.get("service_groups") or []
    if isinstance(groups, str):
        groups = [groups]
    allowed = set(DC_STANDARD_SERVICE_GROUPS) | set(DC_CDC_SERVICE_GROUPS)
    bad = [g for g in groups if g not in allowed]
    if not groups or bad:
        raise ValueError(
            f"service_groups must be a non-empty list of: {sorted(allowed)}"
            + (f" (unknown: {bad})" if bad else "")
        )
    date_range = arguments.get("date_range")
    start, end = arguments.get("start_date"), arguments.get("end_date")
    if date_range is not None and date_range not in DC_DATE_RANGES:
        raise ValueError(f"date_range must be one of {list(DC_DATE_RANGES)}.")
    if date_range == "CUSTOM" and not (start and end):
        raise ValueError("date_range CUSTOM needs both start_date and end_date.")
    payload: dict = {
        "description": (arguments.get("description") or
                        f"forma-mcp extract: {', '.join(groups)}")[:255],
        "scheduleInterval": "ONE_TIME",
        "effectiveFrom": datetime.now(timezone.utc).isoformat(),
        "serviceGroups": list(dict.fromkeys(groups)),
        "projectIdList": bare_project_ids,
        "sendEmail": bool(arguments.get("send_email", False)),
    }
    if start:
        payload["startDate"] = start
    if end:
        payload["endDate"] = end
    if date_range:
        payload["dateRange"] = date_range
    return payload


async def _dc_poll_job(
    client: httpx.AsyncClient, hdrs: dict, account_id: str, request_id: str, wait_seconds: int,
) -> "dict | None":
    """Return the request's newest job once it is no longer running (complete / failed /
    cancelled), or None if it's still running after `wait_seconds`."""
    waited = 0
    while True:
        r = await client.get(
            f"{APS_BASE}/data-connector/v1/accounts/{account_id}/requests/{request_id}/jobs",
            headers=hdrs, params={"sort": "desc", "limit": 1},
        )
        r.raise_for_status()
        jobs = r.json().get("results", [])
        if jobs and (jobs[0].get("status") or "").lower() in ("complete", "failed", "cancelled", "canceled"):
            return jobs[0]
        if waited >= wait_seconds:
            return None
        await asyncio.sleep(_DC_POLL_INTERVAL)
        waited += max(_DC_POLL_INTERVAL, 1)


def _extract_csv_tables(zip_path: str, out_dir: str, include_columns: bool = True) -> list[dict]:
    """Unpack only the CSV tables of a Data Connector extract into `out_dir` (basenames
    only — zip-slip safe; total uncompressed size capped against zip bombs) and describe
    each: table name, local file, row count, and (optionally) its column names."""
    csv.field_size_limit(min(sys.maxsize, 2 ** 31 - 1))
    tables: list[dict] = []
    with zipfile.ZipFile(zip_path) as zf:
        infos = [i for i in zf.infolist()
                 if not i.is_dir() and i.filename.lower().endswith(".csv")]
        if sum(i.file_size for i in infos) > _DC_MAX_UNCOMPRESSED:
            raise ValueError("Extract is too large to unpack (> 4 GB uncompressed).")
        budget = _DC_MAX_UNCOMPRESSED
        for info in infos:
            local = os.path.join(out_dir, _safe_download_name(info.filename, None))
            with zf.open(info) as src, _private_output(local) as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    budget -= len(chunk)
                    if budget < 0:
                        raise ValueError("Extract is too large to unpack (> 4 GB uncompressed).")
                    dst.write(chunk)
            with open(local, newline="", encoding="utf-8-sig", errors="replace") as f:
                reader = csv.reader(f)
                header = next(reader, [])
                rows = sum(1 for _ in reader)
            row = {"table": os.path.splitext(os.path.basename(local))[0], "file": local, "rows": rows}
            if include_columns:
                row["columns"] = header
            tables.append(row)
    tables.sort(key=lambda t: t["table"])
    return tables


_REVIEWER_KEYS = ("reviewer_users", "reviewer_roles", "reviewer_companies")


def _review_step_overrides(arguments: dict) -> list[dict]:
    """create_review's per-step candidate overrides: the raw ``workflow_options.steps``
    followed by the friendly ``step_reviewers`` entries."""
    raw = (arguments.get("workflow_options") or {}).get("steps") or []
    return list(raw) + list(arguments.get("step_reviewers") or [])


def _review_create_payload(
    arguments: dict,
    workflow_id: str,
    file_versions: list[dict],
    directory: "dict | None" = None,
    step_ids_by_name: "dict | None" = None,
    copy_folder_urn: "str | None" = None,
) -> dict:
    """Build the POST body for a review (snake_case → API camelCase, supplied keys
    only). ``workflow_options`` is the base of the API's ``workflowOptions``; on top
    of it, ``step_reviewers`` (step by ``step_id``/``step_name``, reviewers by
    name via ``directory`` — same resolver as create_workflow) become
    ``steps:[{id, candidates}]`` and ``copy_folder_urn`` sets
    ``copyFilesOptions.folderUrn``. Raises ValueError on an unknown step name or a
    step override with no candidates (the API requires at least one)."""
    if not arguments.get("name"):
        raise ValueError("Review 'name' is required.")
    body: dict = {
        "name": arguments["name"],
        "workflowId": workflow_id,
        "fileVersions": file_versions,
    }
    if arguments.get("notes") is not None:
        body["notes"] = arguments["notes"]

    opts = dict(arguments.get("workflow_options") or {})
    steps_out = []
    for step in _review_step_overrides(arguments):
        step_id = step.get("id") or step.get("step_id")
        if not step_id and step.get("step_name"):
            step_id = (step_ids_by_name or {}).get(step["step_name"].lower())
            if not step_id:
                raise ValueError(
                    f"No step named '{step['step_name']}' in the workflow. "
                    f"Available: {sorted((step_ids_by_name or {}).keys())}"
                )
        if not step_id:
            raise ValueError("Each step override needs 'step_id' or 'step_name'.")
        candidates = _resolve_candidates(step, directory) if directory is not None else {}
        if not candidates and step.get("candidates"):
            candidates = step["candidates"]
        if not candidates:
            raise ValueError(
                f"Step '{step.get('step_name') or step_id}': give at least one reviewer "
                f"(reviewer_users / reviewer_roles / reviewer_companies)."
            )
        steps_out.append({"id": step_id, "candidates": candidates})
    if steps_out:
        opts["steps"] = steps_out
    elif "steps" in opts:
        del opts["steps"]
    if copy_folder_urn:
        opts["copyFilesOptions"] = {**(opts.get("copyFilesOptions") or {}), "folderUrn": copy_folder_urn}
    if opts:
        body["workflowOptions"] = opts
    return body


def _workflow_options_need_directory(arguments: dict) -> bool:
    """True when create_review's step overrides name reviewers that must be resolved
    to Autodesk IDs (so the project directory is only built when needed)."""
    return any(s.get(k) for s in _review_step_overrides(arguments) for k in _REVIEWER_KEYS)


def _workflow_step_ids_by_name(workflow: dict) -> dict:
    """{lower-cased step name: step id} for a workflow, used to address a step by the
    name shown in the UI. Raises ValueError if two steps share a name."""
    out: dict = {}
    for s in workflow.get("steps") or []:
        key = (s.get("name") or "").lower()
        if not key:
            continue
        if key in out:
            raise ValueError(f"Workflow has several steps named '{s['name']}' — use step_id.")
        out[key] = s.get("id")
    return out


async def _resolve_review_ref(
    client: httpx.AsyncClient, rv_hdrs: dict, bare_project_id: str, arguments: dict
) -> str:
    """Return a review's UUID from ``review_id`` (preferred) or ``sequence_id`` (the
    number shown in the Reviews UI). The API's ``filter[sequenceId]`` is a *partial*
    match (11 → 113, 211), so the exact hit is picked client-side; archived reviews
    are hidden by default, so a miss among active reviews retries with archived=true."""
    review_id = arguments.get("review_id")
    if review_id:
        return review_id
    seq = arguments.get("sequence_id")
    if seq is None or seq == "":
        raise ValueError("Provide 'review_id' (UUID) or 'sequence_id'.")
    url = REVIEWS_URL.format(pid=bare_project_id)
    for archived in ("false", "true"):
        rows = await _get_all_issues(
            client, url, rv_hdrs,
            {"filter[sequenceId]": str(seq), "filter[archived]": archived}, page_limit=50,
        )
        matches = [r for r in rows if str(r.get("sequenceId")) == str(seq)]
        if matches:
            return matches[0]["id"]
    raise ValueError(f"No review with sequence ID {seq} in this project.")


def _looks_like_autodesk_id(value: str) -> bool:
    """Heuristic: an opaque Autodesk ID (alphanumeric, ≥8 chars, contains a digit) —
    distinguishes a pasted raw id from a person/role/company name (which rarely
    contains a digit and often has spaces)."""
    return bool(re.fullmatch(r"[A-Za-z0-9]{8,}", value)) and any(c.isdigit() for c in value)


async def _build_project_directory(
    client: httpx.AsyncClient, token: str, bare_project_id: str
) -> dict:
    """Build case-insensitive lookup maps that resolve friendly reviewer references
    (user names/emails, role names, company names) → the ``autodeskId`` values the
    Reviews Workflows API requires for step candidates.

    Two distinct ID spaces, so two distinct sources:

    * **Users** — from the ACC Admin ``projects/{id}/users`` endpoint (3-legged, same
      source as list_project_members). A user's opaque ``autodeskId`` there is exactly
      what the Reviews API wants.
    * **Roles & companies** — the Reviews API keys these by a *numeric* ``autodeskId``
      that is **not** the project-role UUID from the Admin API, and Autodesk exposes no
      endpoint to discover it. The only reliable source is the candidates already
      embedded in the project's existing workflows, so we harvest role/company
      name→autodeskId from them. Names unused by any existing workflow can't be
      resolved (pass a raw autodeskId instead)."""
    hdrs = auth_headers(token)
    users_by_name: dict[str, str] = {}
    users_by_email: dict[str, str] = {}
    roles_by_name: dict[str, str] = {}
    companies_by_name: dict[str, str] = {}
    params: dict = {"limit": 200, "offset": 0}
    while True:
        r = await client.get(
            f"{APS_BASE}/construction/admin/v1/projects/{bare_project_id}/users",
            headers=hdrs, params=params,
        )
        if not r.is_success:
            break
        users = _extract_response_items(r.json())
        for u in users:
            aid = u.get("autodeskId")
            if aid:
                name = u.get("name") or f"{u.get('firstName','')} {u.get('lastName','')}".strip()
                if name:
                    users_by_name[name.lower()] = aid
                email = u.get("email")
                if email:
                    users_by_email[email.lower()] = aid
            # Roles & companies (Tier 1): the Reviews API's numeric candidate autodeskId
            # for a role is that role's `roleGroupId`, and for a company the user's
            # `companyGroupId` — both already present in this same admin users payload
            # (verified live: identical to the value embedded in existing workflow
            # candidates). Free, and covers every role/company that has ≥1 member.
            for role in (u.get("roles") or []):
                rname, rgid = role.get("name"), role.get("roleGroupId")
                if rname and rgid:
                    roles_by_name.setdefault(rname.lower(), str(rgid))
            cname, cgid = u.get("companyName"), u.get("companyGroupId")
            if cname and cgid:
                companies_by_name.setdefault(cname.lower(), str(cgid))
        if len(users) < params["limit"]:
            break
        params["offset"] += params["limit"]

    # Tier 2: harvest role/company autodeskIds from existing workflows' candidates. This
    # adds a role/company that is *used by a workflow but currently has no member* (so
    # Tier 1 missed it). Best-effort — a project with no workflows yet simply yields
    # nothing extra here.
    try:
        wf_hdrs = {**hdrs, "x-ads-region": REVIEWS_REGION}
        workflows = await _get_all_issues(
            client, WORKFLOWS_URL.format(pid=bare_project_id), wf_hdrs, page_limit=50
        )
        for wf in workflows:
            for step in (wf.get("steps") or []):
                cands = step.get("candidates") or {}
                for role in cands.get("roles", []):
                    if role.get("name") and role.get("autodeskId"):
                        roles_by_name.setdefault(role["name"].lower(), role["autodeskId"])
                for comp in cands.get("companies", []):
                    if comp.get("name") and comp.get("autodeskId"):
                        companies_by_name.setdefault(comp["name"].lower(), comp["autodeskId"])
    except Exception:
        pass  # harvesting is best-effort; unresolved names fall back to the cache / raw id

    # Tier 3: fill any remaining gaps (a role with zero members that no workflow uses
    # either — a genuinely empty role) from the oxygen-id cache. That value is the Data
    # Connector 'admin' export's `role_oxygen_id`, the only source that lists empty roles'
    # Reviews IDs. Same cache mechanic as the role-UUID cache; refreshed on a miss.
    for nm, oid in _load_role_oxygen_id().items():
        roles_by_name.setdefault(nm, oid)
    for nm, oid in _load_company_oxygen_id().items():
        companies_by_name.setdefault(nm, oid)

    return {
        "users_by_name": users_by_name,
        "users_by_email": users_by_email,
        "roles_by_name": roles_by_name,
        "companies_by_name": companies_by_name,
    }


def _resolve_candidates(step: dict, directory: dict) -> dict:
    """Translate a step's friendly reviewer references into the Reviews API
    ``candidates`` shape: ``{users:[{autodeskId}], roles:[...], companies:[...]}``.

    Accepts per step: ``reviewer_users`` (names or emails), ``reviewer_roles`` (role
    names), ``reviewer_companies`` (company names). A value that is already an
    autodeskId (matches a directory value or looks like one) is passed through. Any
    unmatched reference raises ValueError naming every unresolved entry, so a bad
    Excel row fails loudly instead of silently dropping a reviewer."""
    unresolved: list[str] = []

    def _lookup(value, by_name: dict, by_email: "dict | None" = None):
        key = str(value).strip()
        low = key.lower()
        if by_email and low in by_email:
            return by_email[low]
        if low in by_name:
            return by_name[low]
        known_ids = set(by_name.values())
        if by_email:
            known_ids |= set(by_email.values())
        if key in known_ids or _looks_like_autodesk_id(key):
            return key
        unresolved.append(key)
        return None

    candidates: dict = {}
    users = [
        {"autodeskId": aid}
        for v in (step.get("reviewer_users") or [])
        if (aid := _lookup(v, directory["users_by_name"], directory["users_by_email"]))
    ]
    roles = [
        {"autodeskId": aid}
        for v in (step.get("reviewer_roles") or [])
        if (aid := _lookup(v, directory["roles_by_name"]))
    ]
    companies = [
        {"autodeskId": aid}
        for v in (step.get("reviewer_companies") or [])
        if (aid := _lookup(v, directory["companies_by_name"]))
    ]
    if unresolved:
        raise ValueError(
            "Could not resolve these reviewer references to Autodesk IDs: "
            + ", ".join(unresolved)
            + ". Users come from list_project_members (the 'autodesk_id' field). Role and "
            "company IDs use a separate numeric space, resolved from (1) any member holding "
            "the role / in the company, (2) a workflow already using it, or (3) the "
            "role_id_cache.json 'roles_name_to_oxygen_id' map. An unresolved name is a "
            "genuinely empty role (no member, no workflow) missing from the cache — refresh "
            "it via a Data Connector export (its role_oxygen_id column) and merge, or pass "
            "the raw numeric autodeskId from get_workflow."
        )
    if users:
        candidates["users"] = users
    if roles:
        candidates["roles"] = roles
    if companies:
        candidates["companies"] = companies
    return candidates


def _workflow_create_payload(spec: dict, directory: dict) -> dict:
    """Build the POST body for an approval workflow from a friendly ``spec``
    (snake_case → API camelCase), resolving each step's reviewer references via
    ``directory``. Only supplied keys are included. Shared by create_workflow and
    bulk_create_workflows. Raises ValueError on a missing name or unresolved
    reviewer."""
    if not spec.get("name"):
        raise ValueError("Workflow 'name' is required.")
    body: dict = {"name": spec["name"]}
    for src in ("description", "notes"):
        if spec.get(src) is not None:
            body[src] = spec[src]
    if spec.get("initiator_edit_permissions") is not None:
        body["additionalOptions"] = {
            "initiatorEditPermissions": spec["initiator_edit_permissions"]
        }
    if spec.get("additional_approval_status_options") is not None:
        body["additionalApprovalStatusOptions"] = spec["additional_approval_status_options"]

    steps_out = []
    for step in (spec.get("steps") or []):
        s: dict = {"name": step.get("name"), "type": step.get("type")}
        if step.get("duration") is not None:
            s["duration"] = step["duration"]
        if step.get("due_date_type") is not None:
            s["dueDateType"] = step["due_date_type"]
        elif step.get("type") in ("REVIEWER", "APPROVER"):
            # The API rejects a REVIEWER/APPROVER step with no dueDateType (400),
            # even though CALENDAR_DAY is its documented default — supply it.
            s["dueDateType"] = "CALENDAR_DAY"
        if step.get("group_review") is not None:
            s["groupReview"] = step["group_review"]
        candidates = _resolve_candidates(step, directory)
        if not candidates and step.get("candidates"):
            candidates = step["candidates"]  # allow a pre-built passthrough candidates dict
        if candidates:
            s["candidates"] = candidates
        # A MINIMUM group review whose `min` exceeds the step's candidate count is a
        # guaranteed 400 ("groupReview.min is greater than the total number of
        # candidates") — catch it here with a clear message instead of a raw API error.
        gr = s.get("groupReview") or {}
        if gr.get("enabled") and gr.get("type") == "MINIMUM" and gr.get("min"):
            cand_count = sum(len(v) for v in (candidates or {}).values() if isinstance(v, list))
            if gr["min"] > cand_count:
                raise ValueError(
                    f"Step '{s.get('name')}': groupReview min ({gr['min']}) exceeds the "
                    f"number of reviewers on the step ({cand_count}). Add more reviewers "
                    f"or lower min."
                )
        steps_out.append(s)
    body["steps"] = steps_out

    # copyFilesOptions is required by the API; default to "don't copy" when omitted.
    cfo = spec.get("copy_files_options")
    body["copyFilesOptions"] = cfo if cfo is not None else {"enabled": False}
    if spec.get("attached_attributes") is not None:
        body["attachedAttributes"] = spec["attached_attributes"]
    if spec.get("update_attributes_options") is not None:
        body["updateAttributesOptions"] = spec["update_attributes_options"]
    return body


async def _resolve_folder_with_hub(
    client: httpx.AsyncClient,
    token: str,
    hub_id: str,
    project_id: str,
    folder_path: str,
) -> tuple[str, str]:
    hdrs = auth_headers(token)
    res = await client.get(
        f"{APS_BASE}/project/v1/hubs/{hub_id}/projects/{project_id}/topFolders",
        headers=hdrs,
    )
    res.raise_for_status()
    current_items = res.json().get("data", [])

    parts = [p.strip() for p in folder_path.strip("/").split("/") if p.strip()]
    if not parts:
        raise ValueError("folder_path cannot be empty.")

    current_id = current_name = None
    for i, part in enumerate(parts):
        part_lower = part.lower()
        match = next(
            (f for f in current_items if _folder_name_matches(f["attributes"], part_lower)),
            None,
        )
        if match is None:
            available = [_folder_name(f["attributes"]) for f in current_items]
            raise ValueError(f"Folder '{part}' not found. Available: {available}")
        current_id = match["id"]
        current_name = _folder_name(match["attributes"])
        if i < len(parts) - 1:
            contents = await get_all_folder_contents(client, project_id, current_id, hdrs)
            current_items = [x for x in contents if x["type"] == "folders"]

    return current_id, current_name


async def _resolve_folder(
    client: "httpx.AsyncClient",
    token: str,
    hub_id: str,
    project_id: str,
    folder_path_or_urn: str,
) -> tuple[str, str]:
    """Resolve a display-name path or a raw folder URN to (folder_id, folder_name).
    URNs (starting with 'urn:') skip path traversal entirely with a single GET.
    """
    if folder_path_or_urn.startswith("urn:"):
        r = await client.get(
            f"{APS_BASE}/data/v1/projects/{project_id}/folders/{folder_path_or_urn}",
            headers=auth_headers(token),
        )
        r.raise_for_status()
        attrs = r.json().get("data", {}).get("attributes", {})
        name = _folder_name(attrs) or folder_path_or_urn
        return folder_path_or_urn, name
    return await _resolve_folder_with_hub(client, token, hub_id, project_id, folder_path_or_urn)


async def _subtree_has_files(
    client: httpx.AsyncClient,
    project_id: str,
    folder_id: str,
    hdrs: dict,
) -> bool:
    """Return True if any files (items) exist anywhere in the folder's subtree."""
    contents = await get_all_folder_contents(client, project_id, folder_id, hdrs)
    for item in contents:
        if item["type"] == "items":
            return True
    for item in contents:
        if item["type"] == "folders":
            if await _subtree_has_files(client, project_id, item["id"], hdrs):
                return True
    return False


async def _subtree_file_info(
    client: httpx.AsyncClient,
    project_id: str,
    folder_id: str,
    hdrs: dict,
    *,
    sample_limit: int = 5,
    on_unauthorized=None,
) -> tuple[int, list[str]]:
    """Count files anywhere in a folder's subtree and collect up to `sample_limit`
    file names. Returns (file_count, sample_names).

    Used by `bulk_delete_folders` to populate the `skipped_has_files` rows the
    orchestrator surfaces to the user. The common case (an empty legacy folder)
    costs a single listing that returns no files and recurses into empty
    subfolders only; folders that DO hold files are the minority and are skipped,
    so the full count walk there is acceptable.
    """
    count = 0
    sample: list[str] = []
    contents = await get_all_folder_contents(
        client, project_id, folder_id, hdrs, on_unauthorized=on_unauthorized
    )
    for item in contents:
        if item["type"] == "items":
            count += 1
            if len(sample) < sample_limit:
                sample.append(item.get("attributes", {}).get("displayName") or item["id"])
    for item in contents:
        if item["type"] == "folders":
            sub_count, sub_sample = await _subtree_file_info(
                client, project_id, item["id"], hdrs,
                sample_limit=sample_limit, on_unauthorized=on_unauthorized,
            )
            count += sub_count
            for name in sub_sample:
                if len(sample) < sample_limit:
                    sample.append(name)
    return count, sample


async def _gather_bounded(max_concurrency: int, factories: list) -> list:
    """Run a list of zero-arg async factories concurrently, capped at
    `max_concurrency` in flight at once, preserving input order in the results."""
    # A fixed pool of workers pulls the next factory — only `max_concurrency` coroutines
    # ever exist at once, however long the input list is.
    results: list = [None] * len(factories)
    it = iter(enumerate(factories))

    async def _worker():
        for i, factory in it:
            results[i] = await factory()

    await asyncio.gather(*[_worker() for _ in range(min(max(1, max_concurrency), len(factories)) or 1)])
    return results


def _folder_create_payload(folder_name: str, parent_id: str) -> dict:
    """JSON:API body to create a folder under `parent_id` (shared by the single
    `create_folder` tool and `bulk_create_folders`)."""
    return {
        "jsonapi": {"version": "1.0"},
        "data": {
            "type": "folders",
            "attributes": {
                "name": folder_name,
                "displayName": folder_name,
                "extension": {
                    "type": "folders:autodesk.bim360:Folder",
                    "version": "1.0",
                },
            },
            "relationships": {
                "parent": {"data": {"type": "folders", "id": parent_id}},
            },
        },
    }


def _folder_hide_payload(folder_id: str) -> dict:
    """JSON:API body to soft-delete (hide) a folder (shared by the single
    `delete_folder` tool and `bulk_delete_folders`)."""
    return {
        "jsonapi": {"version": "1.0"},
        "data": {
            "type": "folders",
            "id": folder_id,
            "attributes": {"hidden": True},
        },
    }


def _reparent_payload(entity_type: str, entity_id: str, dest_parent_id: str) -> dict:
    """JSON:API body to move an item or folder by changing its parent (shared by
    the single `move_file`/`move_folder` tools and their bulk counterparts).
    `entity_type` is "items" (file) or "folders"."""
    return {
        "jsonapi": {"version": "1.0"},
        "data": {
            "type": entity_type,
            "id": entity_id,
            "relationships": {
                "parent": {"data": {"type": "folders", "id": dest_parent_id}},
            },
        },
    }


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------

def _fmt_project(p: dict) -> dict:
    a = p.get("attributes", {})
    return {"id": p["id"], "name": a.get("name"), "status": a.get("status"), "type": a.get("projectType")}


def _folder_name(attrs: dict) -> str:
    """Human-facing folder name. Forma/ACC folders carry both `name` and
    `displayName`; the ACC/Forma UI shows `name`, so prefer it and fall back
    to `displayName` (and then "") when absent."""
    return attrs.get("name") or attrs.get("displayName") or ""


def _folder_name_matches(attrs: dict, target_lower: str) -> bool:
    """Whether a folder path segment matches this folder, comparing against
    BOTH `name` and `displayName` (case-insensitive) so paths typed from either
    label resolve."""
    for key in ("name", "displayName"):
        val = attrs.get(key)
        if val and val.lower() == target_lower:
            return True
    return False


def _naming_standard_ids(attrs: dict) -> list:
    """Return the naming-standard IDs assigned to a folder (empty list if none).

    ACC/Forma folders carry these under `extension.data.namingStandardIds`. A
    folder with a configured naming convention has a non-empty list; a folder
    without any has it absent or empty. Every subfolder's value is already
    present in its parent's `contents` listing, so a tree audit reads it for
    free — no per-folder GET needed."""
    data = (attrs.get("extension") or {}).get("data") or {}
    ids = data.get("namingStandardIds")
    return [i for i in ids if i] if isinstance(ids, list) else []


def _fmt_folder(f: dict) -> dict:
    return {"id": f["id"], "name": _folder_name(f["attributes"]), "type": "folder"}


def _fmt_item(i: dict) -> dict:
    a = i.get("attributes", {})
    return {
        "id": i["id"],
        "name": a.get("displayName"),
        "type": i.get("type"),
        "last_modified": a.get("lastModifiedTime"),
        "created_by": a.get("createUserName"),
    }


# ---------------------------------------------------------------------------
# Permission matrix helpers
# ---------------------------------------------------------------------------

async def _get_folder_perms(
    client: httpx.AsyncClient, project_id: str, folder_id: str, hdrs: dict
) -> "tuple[list[dict], dict | None]":
    """A folder's permission entries, plus an error dict when they couldn't be read.

    The endpoint allows only 100 requests/minute, so a wide tree can hit a 429;
    it is retried, and a failure is reported rather than read as "no permissions"
    (an empty list would make the matrix silently show the folder as unrestricted).
    """
    bare_project_id = _to_bare_id(project_id)
    r = await _request_with_retry(
        client, "get",
        f"{APS_BASE}/bim360/docs/v1/projects/{bare_project_id}/folders/{folder_id}/permissions",
        headers=hdrs, raise_on_exhausted=False,
    )
    if not r.is_success:
        return [], {"status": r.status_code, "response": _error_body(r)}
    data = r.json()
    return (data if isinstance(data, list) else data.get("data", [])), None


async def _walk_folder_tree(
    client: httpx.AsyncClient,
    project_id: str,
    bare_id: str,
    folder_id: str,
    folder_path: str,
    hdrs: dict,
    max_depth: int,
    depth: int = 0,
    sem: "asyncio.Semaphore | None" = None,
) -> list[dict]:
    """Collect every folder's permissions in a subtree. `sem` bounds how many
    folders are being fetched at once across the whole recursion (created at
    the root when not given)."""
    if sem is None:
        sem = asyncio.Semaphore(_WALK_CONCURRENCY)
    async with sem:
        perms, err = await _get_folder_perms(client, project_id, folder_id, hdrs)
    entry = {"folder_id": folder_id, "folder_path": folder_path, "permissions": perms}
    if err is not None:
        entry["permissions_error"] = err
    results = [entry]

    if depth >= max_depth:
        return results

    async with sem:
        contents = await get_all_folder_contents(
            client, project_id, folder_id, hdrs, raise_on_error=False
        )

    tasks = [
        _walk_folder_tree(
            client, project_id, bare_id, item["id"],
            f"{folder_path}/{_folder_name(item['attributes'])}",
            hdrs, max_depth, depth + 1, sem,
        )
        for item in contents
        if item["type"] == "folders"
    ]
    for sub in await asyncio.gather(*tasks):
        results.extend(sub)
    return results


async def _walk_naming_standards(
    client: httpx.AsyncClient,
    project_id: str,
    folder_id: str,
    folder_path: str,
    folder_attrs: dict,
    hdrs: dict,
    max_depth: int,
    sem: asyncio.Semaphore,
    depth: int = 0,
    *,
    on_unauthorized=None,
) -> list[dict]:
    """Flatten a folder subtree into one row per folder describing its assigned
    naming standard(s). The current folder's `folder_attrs` (carrying the
    `namingStandardIds`) come from the parent's `contents` listing, so each
    subfolder is read for free; only the listing call to enumerate children
    costs a request, bounded by `sem`. A restricted subfolder (403) stops that
    branch without aborting the audit (`raise_on_error=False`)."""
    ids = _naming_standard_ids(folder_attrs)
    rows = [{
        "path": folder_path,
        "folder_id": folder_id,
        "naming_standard_ids": ids,
        "has_standard": bool(ids),
    }]
    if depth >= max_depth:
        return rows

    async with sem:
        contents = await get_all_folder_contents(
            client, project_id, folder_id, hdrs,
            raise_on_error=False, on_unauthorized=on_unauthorized,
        )

    tasks = [
        _walk_naming_standards(
            client, project_id, sf["id"],
            f"{folder_path}/{_folder_name(sf['attributes'])}",
            sf["attributes"], hdrs, max_depth, sem, depth + 1,
            on_unauthorized=on_unauthorized,
        )
        for sf in contents
        if sf["type"] == "folders"
    ]
    for sub in await asyncio.gather(*tasks):
        rows.extend(sub)
    return rows


async def _fetch_project_roles(
    client: httpx.AsyncClient, project_id: str, hdrs: dict
) -> dict[str, str]:
    """Return a role_id → role_name map by paging GET construction/admin/v1/projects/{projectId}/users."""
    bare_id = _to_bare_id(project_id)
    role_map: dict[str, str] = {}
    params: dict = {"limit": 200, "offset": 0}
    while True:
        r = await client.get(
            f"{APS_BASE}/construction/admin/v1/projects/{bare_id}/users",
            headers=hdrs,
            params=params,
        )
        if not r.is_success:
            break
        data = r.json()
        users = _extract_response_items(data)
        for user in users:
            for role in user.get("roles", []):
                rid = role.get("id", "")
                rname = role.get("name", "")
                if rid and rname:
                    role_map[rid] = rname
        if len(users) < params["limit"]:
            break
        params["offset"] += params["limit"]
    return role_map


# ---------------------------------------------------------------------------
# Bulk user management helpers
# ---------------------------------------------------------------------------

async def _get_project_members_map(
    client: httpx.AsyncClient, project_id: str, hdrs: dict
) -> dict[str, dict]:
    """Return email.lower() → user dict for all members (Admin API)."""
    bare_id = _to_bare_id(project_id)
    members: dict[str, dict] = {}
    params: dict = {"limit": 200, "offset": 0}
    while True:
        r = await client.get(
            f"{APS_BASE}/construction/admin/v1/projects/{bare_id}/users",
            headers=hdrs,
            params=params,
        )
        if not r.is_success:
            break
        data = r.json()
        users = _extract_response_items(data)
        for u in users:
            email = (u.get("email") or "").lower()
            if email:
                members[email] = u
        if len(users) < params["limit"]:
            break
        params["offset"] += params["limit"]
    return members


async def _get_account_users_map(
    client: httpx.AsyncClient, account_id: str, app_token: str
) -> dict[str, dict]:
    """Return email.lower() → user dict for all account users (HQ API, 2-legged)."""
    users: dict[str, dict] = {}
    offset = 0
    while True:
        r = await client.get(
            f"{APS_BASE}/hq/v1/accounts/{account_id}/users",
            headers=auth_headers(app_token),
            params={"limit": 100, "offset": offset},
        )
        if not r.is_success:
            break
        page = r.json()
        if not isinstance(page, list) or not page:
            break
        for u in page:
            email = (u.get("email") or "").lower()
            if email:
                users[email] = u
        if len(page) < 100:
            break
        offset += 100
    return users


async def _get_all_hubs_filtered(
    client: httpx.AsyncClient, token: str, hub_name: str | None = None
) -> list[dict]:
    """Return every hub (raw data entries), or the ``hub_name``-filtered subset (exact
    then partial match). Fanning across all hubs — not just the region's first — is the
    wrong-hub fix that lets the bulk-user tools reach a project or account roster living
    in a non-default hub (the two-EMEA-hubs trap)."""
    hubs = await _get_all_hubs(client, token)
    if not hubs:
        raise ValueError("No hubs found for this account.")
    if hub_name:
        hn = hub_name.lower()
        exact = [h for h in hubs if h["attributes"]["name"].lower() == hn]
        partial = [h for h in hubs if hn in h["attributes"]["name"].lower()]
        selected = exact or partial
        if not selected:
            available = [h["attributes"]["name"] for h in hubs]
            raise ValueError(f"Hub '{hub_name}' not found. Available hubs: {available}")
        return selected
    return hubs


async def _get_all_accounts_users_map(
    client: httpx.AsyncClient, token: str, app_token: str, hub_name: str | None = None
) -> dict[str, dict]:
    """Merge the per-hub account user rosters across every hub (or the ``hub_name``-
    filtered subset) into one email→user map. The HQ roster is per-hub-account, so a user
    who lives only in a non-default hub's account would otherwise be wrongly flagged
    'not in roster' — fanning across hubs is the wrong-hub fix. A 2-legged app token can
    read every account the app is authorised on, so one token serves all hubs."""
    hubs = await _get_all_hubs_filtered(client, token, hub_name)
    maps = await _gather_bounded(
        8,
        [(lambda h=h: _get_account_users_map(client, _to_bare_id(h["id"]), app_token)) for h in hubs],
    )
    merged: dict[str, dict] = {}
    for m in maps:
        merged.update(m)
    return merged


async def _get_account_companies(
    client: httpx.AsyncClient, account_id: str, app_token: str
) -> list[dict]:
    """Return all companies in the account (ACC Admin GET companies, 2-legged).

    Pages `construction/admin/v1/accounts/{id}/companies`, which returns a
    `{pagination, results}` envelope (limit max 200). Used both to expose the
    account company directory (`list_account_companies`) and to resolve a
    company name → id for `bulk_add_hub_users`."""
    companies: list[dict] = []
    offset = 0
    limit = 200
    while True:
        r = await client.get(
            f"{APS_BASE}/construction/admin/v1/accounts/{account_id}/companies",
            headers=auth_headers(app_token),
            params={"limit": limit, "offset": offset},
        )
        if not r.is_success:
            break
        page = _extract_response_items(r.json())
        if not page:
            break
        companies.extend(page)
        if len(page) < limit:
            break
        offset += limit
    return companies


def _resolve_company_id(companies: list[dict], name: str) -> "str | None":
    """Case-insensitive company name → id lookup (exact match on `name`)."""
    name_lower = name.lower().strip()
    for c in companies:
        if (c.get("name") or "").lower().strip() == name_lower:
            return c.get("id")
    return None


def _import_item_key(item: "Any", key_field: str) -> str:
    """Best-effort extract the identifying key (e.g. 'email' or 'name') from a
    success/failure entry in an HQ bulk-import envelope, tolerating both flat
    ({email: ...}) and nested ({item: {email: ...}}) shapes. Lower-cased."""
    if not isinstance(item, dict):
        return ""
    if item.get(key_field):
        return str(item[key_field]).lower().strip()
    inner = item.get("item") or item.get("data") or {}
    if isinstance(inner, dict) and inner.get(key_field):
        return str(inner[key_field]).lower().strip()
    return ""


def _import_item_error(item: "Any") -> str:
    """Best-effort human-readable error from a failure entry in an import envelope."""
    if not isinstance(item, dict):
        return "import failed"
    errs = item.get("errors") or item.get("error")
    if errs:
        return errs if isinstance(errs, str) else json.dumps(errs)
    return json.dumps(item)


_BARE_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _looks_like_uuid(value: str) -> bool:
    """True if the value is a bare role UUID — i.e. already a raw ID, not a name."""
    return bool(_BARE_UUID_RE.match(str(value).strip()))


def _role_cache_path() -> "str | None":
    """Locate the role-name → UUID cache JSON. Precedence: the `APS_ROLE_CACHE` env var,
    then `role_id_cache.json` in the data dir (`_data_dir()`), then a repo-local copy, then the conventional aps-skill copy under
    `~/.claude/skills/aps/`. Returns None if none exist (resolution then degrades to the
    member-walk only)."""
    env = os.environ.get("APS_ROLE_CACHE")
    if env:
        return env if os.path.exists(env) else None
    for path in (os.path.join(_data_dir(), "role_id_cache.json"),
                 os.path.join(_SCRIPT_DIR, "role_id_cache.json")):
        if os.path.exists(path):
            return path
    skill = os.path.expanduser(os.path.join("~", ".claude", "skills", "aps", "role_id_cache.json"))
    return skill if os.path.exists(skill) else None


def _load_role_name_to_id() -> dict[str, str]:
    """Load a lowercase role-name → UUID map from the role cache (see `_role_cache_path`).
    This is the ONE source that lists empty/newly-created roles the member-walk can't see
    (it's built from a Data Connector 'admin' export). Read fresh each call — the file is
    tiny — and returns {} on a missing/unreadable/malformed file so resolution degrades
    gracefully to the member-walk. Lets a human pass a role *name* even for a role no
    member holds yet, instead of having to look up its UUID."""
    path = _role_cache_path()
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    out: dict[str, str] = {}
    for name, rid in (data.get("roles_name_to_id") or {}).items():
        if name and rid:
            out[str(name).strip().lower()] = str(rid)
    return out


def _load_role_id_to_name() -> dict[str, str]:
    """Inverse of `_load_role_name_to_id`: role UUID → display name (original casing kept),
    from the cache's ``roles_name_to_id`` map. Used to LABEL role IDs in
    export_permission_matrix when the permissions endpoint returns a role subject with no
    inline name — the same Data Connector cache the assign/workflow resolvers use, so
    labeling stays consistent with resolution. Read fresh each call; returns {} on a
    missing/unreadable/malformed file so it degrades to the inline name / id placeholder."""
    path = _role_cache_path()
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    out: dict[str, str] = {}
    for name, rid in (data.get("roles_name_to_id") or {}).items():
        if name and rid:
            out[str(rid)] = str(name)
    return out


def _load_oxygen_map(key: str) -> dict[str, str]:
    """Load a lowercase name → oxygen-id map from the role cache under ``key``.

    The 'oxygen id' is the short *numeric* Autodesk ID the **Reviews Workflows** API
    wants for a role/company step candidate (a different ID space than the role UUID in
    ``roles_name_to_id``). It comes from the Data Connector 'admin' export's
    ``role_oxygen_id`` column — the one source that also lists **empty** roles' Reviews
    IDs. Read fresh each call; returns {} on a missing/unreadable/malformed file so
    resolution degrades gracefully to the members-payload / workflow-harvest sources."""
    path = _role_cache_path()
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    out: dict[str, str] = {}
    for name, oid in (data.get(key) or {}).items():
        if name and oid:
            out[str(name).strip().lower()] = str(oid)
    return out


def _load_role_oxygen_id() -> dict[str, str]:
    """Role name → Reviews-API numeric autodeskId, from the cache's
    ``roles_name_to_oxygen_id`` map (see `_load_oxygen_map`)."""
    return _load_oxygen_map("roles_name_to_oxygen_id")


def _load_company_oxygen_id() -> dict[str, str]:
    """Company name → Reviews-API numeric autodeskId, from the cache's
    ``companies_name_to_oxygen_id`` map (see `_load_oxygen_map`)."""
    return _load_oxygen_map("companies_name_to_oxygen_id")


def _resolve_role_id(role_name: str, role_map: dict[str, str]) -> str | None:
    """Case-insensitive role name → role ID lookup."""
    name_lower = role_name.lower()
    for rid, rname in role_map.items():
        if rname.lower() == name_lower:
            return rid
    return None


def _as_role_list(role_spec: "Any") -> list[str]:
    """Normalize a role spec — a single role name/ID string, or a list of them — into a
    de-duplicated, blank-stripped list. The project `users:import` `roleIds` field is an
    array, so a user can hold several roles at once (not just one)."""
    if role_spec is None:
        return []
    items = [role_spec] if isinstance(role_spec, str) else list(role_spec)
    out: list[str] = []
    for it in items:
        s = str(it).strip()
        if s and s not in out:
            out.append(s)
    return out


def _resolve_role_ids(
    role_spec: "Any", role_map: dict[str, str], name_cache: "dict[str, str] | None" = None
) -> list[str]:
    """Resolve every role in the spec to its ID. Order per entry: the project member-walk
    map, then the hub-wide role-name cache (the only source for an empty/unused role's ID —
    see `_load_role_name_to_id`), then pass the value through unchanged as a raw ID so the
    ACC API stays the authority. This lets a human pass a role *name* even for a role no
    member holds yet, without ever handling a UUID."""
    if name_cache is None:
        name_cache = _load_role_name_to_id()
    out: list[str] = []
    for name in _as_role_list(role_spec):
        rid = _resolve_role_id(name, role_map) or name_cache.get(str(name).strip().lower()) or name
        out.append(rid)
    return out


def _unresolved_role_names(
    role_spec: "Any", role_map: dict[str, str], name_cache: "dict[str, str] | None" = None
) -> list[str]:
    """Role tokens that resolve to neither a member-held role nor a cached role and don't
    look like a raw UUID — i.e. a likely typo or a role missing from the cache. Surfaced as
    a warning so a bare 'Invalid UUID format' 400 from ACC isn't the only feedback."""
    if name_cache is None:
        name_cache = _load_role_name_to_id()
    out: list[str] = []
    for name in _as_role_list(role_spec):
        if _resolve_role_id(name, role_map) or name_cache.get(str(name).strip().lower()):
            continue
        if _looks_like_uuid(name):
            continue
        out.append(name)
    return out


def _role_display(role_spec: "Any") -> str:
    """Human-readable rendering of a role spec (one or many) for result rows / audit CSV."""
    return ", ".join(_as_role_list(role_spec))


def _write_audit_csv(rows: list[dict], operation: str) -> str:
    """Write audit rows to a timestamped CSV in the data dir's audit_logs/ folder. Returns file path."""
    # Microsecond timestamp + random suffix, created exclusively ("x"): two runs of the
    # same operation in the same second can never overwrite each other's audit record.
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    audit_dir = os.path.join(_data_dir(), "audit_logs")
    os.makedirs(audit_dir, exist_ok=True)
    filepath = os.path.join(audit_dir, f"audit_{operation}_{timestamp}_{secrets.token_hex(3)}.csv")
    if not rows:
        open(filepath, "x", encoding="utf-8").close()
    if rows:
        # Union of keys across all rows (first-seen order) so heterogeneous rows
        # — e.g. only error rows carry a "message" — don't trip DictWriter.
        fieldnames = list(dict.fromkeys(k for row in rows for k in row.keys()))
        with open(filepath, "x", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, restval="")
            writer.writeheader()
            writer.writerows(rows)
    return filepath


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Build & Docs workflow tools: RFIs, Submittals, Transmittals, File packages
# ---------------------------------------------------------------------------
# All user-scoped (3-legged) and region-routed like Issues/Reviews. Every list
# endpoint returns the `{results, pagination:{limit, offset, totalResults}}`
# envelope, so `_get_all_issues` pages them — except RFIs, whose list is a
# `POST search:rfis` with limit/offset in the JSON body (`_search_all_rfis`).
# Writes post immediately (no dry_run), like create_issue/update_issue.

BUILD_REGION = "EMEA"

_RFIS_BASE = APS_BASE + "/construction/rfis/v3/projects/{pid}"
_SUBMITTALS_BASE = APS_BASE + "/construction/submittals/v2/projects/{pid}"
_TRANSMITTALS_BASE = APS_BASE + "/construction/transmittals/v1/projects/{pid}"
_FILE_PACKAGES_BASE = APS_BASE + "/construction/packages/v1/projects/{pid}"

# Shared schema fragments for the project argument (same contract as every tool).
_PROJECT_PROPS = {
    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
    "hub_name": {"type": "string", "description": "Hub display name (partial match ok). Use when multiple hubs share the same region."},
    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
}
_ACTOR_LIST = {"type": "array", "items": {"type": "string"},
               "description": "Autodesk IDs of users (from list_project_members `autodesk_id`)."}


def _as_list(value: "Any") -> "list | None":
    """Accept a list or a comma-separated string; None/'' → None."""
    if value is None or value == "":
        return None
    if isinstance(value, list):
        return value
    return [v.strip() for v in str(value).split(",") if v.strip()]


def _users_ref(ids: "Any") -> "list | None":
    """RFI actor lists are `[{id, type:'user'}]`; accept bare Autodesk IDs too."""
    vals = _as_list(ids)
    if vals is None:
        return None
    return [v if isinstance(v, dict) else {"id": v, "type": "user"} for v in vals]


def _map_body(arguments: dict, body_map: dict, transforms: "dict | None" = None) -> dict:
    """snake_case args → API camelCase body, only for supplied keys."""
    transforms = transforms or {}
    body = {}
    for arg_key, body_key in body_map.items():
        val = arguments.get(arg_key)
        if val is None:
            continue
        body[body_key] = transforms[arg_key](val) if arg_key in transforms else val
    return body


def _json_result(payload: "Any") -> list:
    return [TextContent(type="text", text=json.dumps(payload, indent=2))]


def _api_error(r: "httpx.Response") -> list:
    return _json_result({"error": r.status_code, "body": _error_body(r)})


async def _search_all_rfis(client: "httpx.AsyncClient", hdrs: dict, pid: str, body: dict) -> list:
    """Page through `POST search:rfis` (limit/offset live in the JSON body, max 200)."""
    url = _RFIS_BASE.format(pid=pid) + "/search:rfis"
    items: list = []
    offset = 0
    while True:
        page_body = {**body, "limit": 200, "offset": offset}
        res = await _request_with_retry(client, "post", url, headers=hdrs, json=page_body)
        res.raise_for_status()
        data = res.json()
        page = data.get("results") or []
        items.extend(page)
        total = (data.get("pagination") or {}).get("totalResults", len(items))
        if len(items) >= total or not page:
            return items
        offset = len(items)


async def _resolve_rfi_ref(client, hdrs: dict, pid: str, arguments: dict) -> str:
    """An RFI's UUID from `rfi_id`, or from `custom_identifier` (the number shown in
    the UI, e.g. '012') via one slim search over id/customIdentifier."""
    if arguments.get("rfi_id"):
        return arguments["rfi_id"]
    ident = arguments.get("custom_identifier")
    if not ident:
        raise ValueError("Provide 'rfi_id' (UUID) or 'custom_identifier' (the RFI number).")
    rows = await _search_all_rfis(client, hdrs, pid, {"fields": ["id", "customIdentifier"]})
    want = str(ident).strip().lower()
    for row in rows:
        if str(row.get("customIdentifier", "")).strip().lower() == want:
            return row["id"]
    raise ValueError(f"No RFI with custom identifier '{ident}' in this project.")


_RFI_BODY_MAP = {
    "title": "title", "status": "status", "question": "question",
    "suggested_answer": "suggestedAnswer", "assigned_to": "assignedTo",
    "due_date": "dueDate", "priority": "priority", "discipline": "discipline",
    "category": "category", "reference": "reference", "rfi_type_id": "rfiTypeId",
    "location_description": "locationDescription", "locations": "locations",
    "cost_impact": "costImpact", "schedule_impact": "scheduleImpact",
    "watchers": "watchers", "co_reviewers": "coReviewers",
    "custom_attributes": "customAttributes",
}
_RFI_UPDATE_EXTRA = {
    "official_response": "officialResponse",
    "official_response_status": "officialResponseStatus",
}
_RFI_TRANSFORMS = {
    "assigned_to": _users_ref, "watchers": _users_ref, "co_reviewers": _users_ref,
    "discipline": _as_list, "category": _as_list, "locations": _as_list,
}

_SUBMITTAL_BODY_MAP = {
    "custom_identifier": "customIdentifier", "type_id": "typeId", "spec_id": "specId",
    "subsection": "subsection", "title": "title", "description": "description",
    "priority": "priority", "state_id": "stateId", "manager": "manager",
    "manager_type": "managerType", "subcontractor": "subcontractor",
    "subcontractor_type": "subcontractorType", "watchers": "watchers",
    "required_on_job_date": "requiredOnJobDate", "lead_time": "leadTime",
    "required_date": "requiredDate", "required_approval_date": "requiredApprovalDate",
    "submitter_due_date": "submitterDueDate", "manager_due_date": "managerDueDate",
    "package_id": "packageId", "template_id": "templateId",
}

# Submittal manager/subcontractor types are numeric codes in the API.
_SUBMITTAL_ACTOR_TYPES = {"user": "1", "company": "2", "role": "3"}
_SUBMITTAL_STATES = (
    "sbc-1 = Waiting for submission (responsible contractor), mgr-1 = Open - submitted "
    "(manager prepares for review), rev = Open - in review, mgr-2 = Open - reviewed (manager "
    "sets the final response), sbc-2 = Closed, void = Voided. Items can leave draft but never return to it."
)


def _submittal_actor_type(value: "Any") -> str:
    """Accept user/company/role or the API's codes 1/2/3."""
    v = str(value).strip().lower()
    if v in _SUBMITTAL_ACTOR_TYPES:
        return _SUBMITTAL_ACTOR_TYPES[v]
    if v in _SUBMITTAL_ACTOR_TYPES.values():
        return v
    raise ValueError(f"Unknown actor type '{value}': use user, company or role (or 1, 2, 3).")


_SUBMITTAL_TRANSFORMS = {
    "manager_type": _submittal_actor_type, "subcontractor_type": _submittal_actor_type,
}


def _submittal_transitions(item: dict) -> dict:
    """Summarise the `Item::wf_transition` permitted action of a submittal item: the
    transitions the *current user* may make right now and the fields each requires."""
    acts = item.get("permittedActions") or []
    if isinstance(acts, dict):
        acts = list(acts.values())
    wf = next((a for a in acts if isinstance(a, dict) and a.get("id") == "Item::wf_transition"), None)
    if not wf:
        return {"can_transition": False, "transitions": []}
    general = [f for f in (wf.get("mandatoryFields") or []) if f != "stateId"]
    out = []
    for t in wf.get("transitions") or []:
        out.append({
            "to": (t.get("stateTo") or {}).get("id"),
            "name": t.get("name"),
            "required_fields": sorted(set(general) | set(t.get("mandatoryFields") or [])),
            "optional_fields": [f for f in (t.get("transitionFields") or [])
                                if f not in (t.get("mandatoryFields") or [])],
        })
    return {"can_transition": True, "transitions": out}


# snake_case arg → camelCase body field, for the transition endpoint.
_TRANSITION_BODY_MAP = {
    "mail_note": "mailNote", "step_due_date": "stepDueDate", "response_id": "responseId",
    "response_comment": "responseComment", "manager": "manager", "manager_type": "managerType",
    "subcontractor": "subcontractor", "subcontractor_type": "subcontractorType",
    "submitter_due_date": "submitterDueDate", "manager_due_date": "managerDueDate",
    "custom_identifier": "customIdentifier",
}


async def _resolve_submittal_response(client, hdrs: dict, sbase: str, arguments: dict) -> "str | None":
    """A review response id from `response_id`, or from `response` (its name, e.g. 'Approved')."""
    if arguments.get("response_id"):
        return arguments["response_id"]
    name = arguments.get("response")
    if not name:
        return None
    rows = await _get_all_issues(client, f"{sbase}/responses", hdrs, page_limit=50)
    want = str(name).strip().lower()
    for row in rows:
        labels = [str(row.get(k, "")).strip().lower() for k in ("value", "name", "label", "title")]
        if want in labels:
            return row["id"]
    known = sorted({str(row.get("value") or row.get("name") or row.get("label") or row.get("id")) for row in rows})
    raise ValueError(f"No submittal response named '{name}'. Known responses: {known}")

_RFI_STATUS_HELP = (
    "Single-reviewer (US) workflow: draft, submitted, open, answered, rejected, closed, void. "
    "Multi-reviewer (EMEA) workflow: draft, submitted, openRev1, openRev2, answeredRev1, "
    "answeredManager, closed, void. list_rfi_types(include_my_permissions=true) shows the project's workflowType."
)
_RFI_WRITE_PROPS = {
    "question": {"type": "string", "description": "The RFI question."},
    "suggested_answer": {"type": "string", "description": "Suggested answer."},
    "assigned_to": {**_ACTOR_LIST, "description": "Assignee Autodesk IDs (required when moving out of draft). get_rfi's permittedActions lists allowed assignees per status."},
    "due_date": {"type": "string", "description": "Due date, ISO 8601 (e.g. 2026-12-01T12:00:00.000Z). Not auto-calculated: list_rfi_types gives dueDateOffset."},
    "priority": {"type": "string", "description": "Priority, as configured in the project (e.g. High, Normal, Low)."},
    "discipline": {"type": "array", "items": {"type": "string"}, "description": "Disciplines (project-specific; see list_rfi_types)."},
    "category": {"type": "array", "items": {"type": "string"}, "description": "Categories (project-specific, case-sensitive; see list_rfi_types)."},
    "reference": {"type": "string", "description": "External reference, max 20 chars."},
    "rfi_type_id": {"type": "string", "description": "RFI type UUID (from list_rfi_types)."},
    "location_description": {"type": "string", "description": "Free-text location."},
    "locations": {"type": "array", "items": {"type": "string"}, "description": "Location (LBS) node IDs."},
    "cost_impact": {"type": "string", "description": "Yes, No or Unknown."},
    "schedule_impact": {"type": "string", "description": "Yes, No or Unknown."},
    "watchers": {**_ACTOR_LIST, "description": "Watcher Autodesk IDs."},
    "co_reviewers": {**_ACTOR_LIST, "description": "Co-reviewer Autodesk IDs."},
    "custom_attributes": {"type": "array", "items": {"type": "object"}, "description": "Raw custom attributes: [{id, values:[...]}]."},
}
_SUBMITTAL_WRITE_PROPS = {
    "custom_identifier": {"type": "string", "description": "Custom number; omit to let ACC assign the next one."},
    "type_id": {"type": "string", "description": "Item type UUID (from list_submittal_types)."},
    "spec_id": {"type": "string", "description": "Spec section UUID (from list_submittal_specs)."},
    "subsection": {"type": "string", "description": "Spec subsection, e.g. '2.1.A'."},
    "title": {"type": "string", "description": "Item title."},
    "description": {"type": "string", "description": "Item description."},
    "priority": {"type": "string", "description": "Low, Normal or High."},
    "manager": {"type": "string", "description": "Manager Autodesk ID (user) or role/company ID per manager_type."},
    "manager_type": {"type": "string", "description": "Type of `manager`: user, company or role (sent as the API codes 1/2/3)."},
    "subcontractor": {"type": "string", "description": "Responsible contractor/submitter ID."},
    "subcontractor_type": {"type": "string", "description": "Type of `subcontractor`: user, company or role (sent as the API codes 1/2/3)."},
    "watchers": {"type": "array", "items": {"type": "object"}, "description": "Raw watcher objects as the API expects ([{id, type}])."},
    "required_on_job_date": {"type": "string", "description": "YYYY-MM-DD."},
    "lead_time": {"type": "integer", "description": "Lead time in days."},
    "required_date": {"type": "string", "description": "YYYY-MM-DD."},
    "required_approval_date": {"type": "string", "description": "YYYY-MM-DD."},
    "submitter_due_date": {"type": "string", "description": "YYYY-MM-DD."},
    "manager_due_date": {"type": "string", "description": "YYYY-MM-DD."},
    "package_id": {"type": "string", "description": "Submittal package UUID (from list_submittal_packages)."},
}


def _paging_props(what: str) -> dict:
    return {"sort": {"type": "string", "description": f"Sort fields for {what}, comma-separated, as the API expects (e.g. 'title asc')."}}


_BUILD_TOOLS = [
    # --- RFIs -------------------------------------------------------------
    Tool(
        name="list_rfis",
        description=(
            "List RFIs in an ACC/Forma project (Project Management → RFIs). Auto-paginates all "
            "matches. RFI objects are large — use `fields` to slim rows. Assignees and creators "
            "are Autodesk IDs (decode with list_project_members). Not compatible with BIM 360."
        ),
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "search": {"type": "string", "description": "Free text over title, question and official response."},
            "status": {"type": "array", "items": {"type": "string"}, "description": "Status filter (one or more). " + _RFI_STATUS_HELP},
            "assigned_to": {**_ACTOR_LIST, "description": "Filter by assignee Autodesk IDs."},
            "created_by": {**_ACTOR_LIST, "description": "Filter by creator Autodesk IDs."},
            "due_date": {"type": "string", "description": "Due-date filter: an ISO date or a range 'start..end'."},
            "priority": {"type": "string", "description": "Filter by priority."},
            "discipline": {"type": "string", "description": "Filter by discipline."},
            "category": {"type": "string", "description": "Filter by category."},
            "rfi_type_id": {"type": "array", "items": {"type": "string"}, "description": "Filter by RFI type UUIDs."},
            "official_response_status": {"type": "string", "description": "answered or unanswered."},
            "include_hidden": {"type": "boolean", "description": "Include hidden RFIs."},
            "sort_by": {"type": "string", "description": "Field to sort on, e.g. createdAt, dueDate, customIdentifier."},
            "sort_order": {"type": "string", "description": "ASC or DESC (default DESC when sort_by is set)."},
            "fields": {"type": "array", "items": {"type": "string"}, "description": "Only return these attributes per RFI, e.g. ['id','customIdentifier','title','status','dueDate']."},
        }, "required": []},
    ),
    Tool(
        name="get_rfi",
        description=(
            "Get one RFI with its responses, attachments and permittedActions (which statuses you "
            "may move it to, required attributes and allowed assignees — check this before "
            "update_rfi). Address it by rfi_id or by custom_identifier (the RFI number)."
        ),
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "rfi_id": {"type": "string", "description": "RFI UUID."},
            "custom_identifier": {"type": "string", "description": "The RFI number shown in ACC (alternative to rfi_id)."},
            "include_comments": {"type": "boolean", "description": "Also return the RFI's comments (default true)."},
        }, "required": []},
    ),
    Tool(
        name="list_rfi_types",
        description=(
            "List the project's RFI types with their defaults and allowed values (priority, "
            "discipline, category, cost/schedule impact, dueDateOffset). With "
            "include_my_permissions, also returns GET users/me: your workflowType (US single- vs "
            "EMEA multi-reviewer) and whether you may create RFIs."
        ),
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "include_my_permissions": {"type": "boolean", "description": "Also return users/me (default true)."},
        }, "required": []},
    ),
    Tool(
        name="create_rfi",
        description=(
            "Create an RFI. Posts immediately (no dry_run). Requires the creator or manager RFI "
            "workflow role. Leaving draft needs an assignee. " + _RFI_STATUS_HELP
        ),
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "title": {"type": "string", "description": "RFI title."},
            "status": {"type": "string", "description": "Initial status, usually 'draft' or 'submitted'/'open'."},
            **_RFI_WRITE_PROPS,
        }, "required": ["title", "status"]},
    ),
    Tool(
        name="update_rfi",
        description=(
            "Update an RFI (fields and/or status transition). Posts immediately. Only the creator "
            "(in draft) or the current assignee may update. To close: set status 'closed' with "
            "official_response and official_response_status. Call get_rfi first and follow its "
            "permittedActions."
        ),
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "rfi_id": {"type": "string", "description": "RFI UUID."},
            "custom_identifier": {"type": "string", "description": "RFI number (alternative to rfi_id)."},
            "title": {"type": "string", "description": "New title."},
            "status": {"type": "string", "description": "New status. " + _RFI_STATUS_HELP},
            "official_response": {"type": "string", "description": "Final official response (when closing)."},
            "official_response_status": {"type": "string", "description": "answered or rejected (when closing)."},
            **_RFI_WRITE_PROPS,
        }, "required": []},
    ),
    Tool(
        name="add_rfi_comment",
        description="Add a comment to an RFI. Posts immediately.",
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "rfi_id": {"type": "string", "description": "RFI UUID."},
            "custom_identifier": {"type": "string", "description": "RFI number (alternative to rfi_id)."},
            "body": {"type": "string", "description": "Comment text."},
        }, "required": ["body"]},
    ),
    # --- Submittals -------------------------------------------------------
    Tool(
        name="list_submittals",
        description=(
            "List submittal items in an ACC/Forma project (Build → Submittals). Auto-paginates. "
            "IDs (type, spec, package, status) are UUIDs: decode with list_submittal_types, "
            "list_submittal_specs and list_submittal_packages."
        ),
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "search": {"type": "string", "description": "Free text over identifier, title, spec identifier and ball-in-court."},
            "title": {"type": "string", "description": "Filter by title."},
            "state_id": {"type": "string", "description": "Filter by workflow state ID (e.g. draft, sbc-1 = with submitter, mgr-1 = with manager); comma-separate multiple."},
            "status_id": {"type": "string", "description": "Filter by status ID; comma-separate multiple."},
            "spec_id": {"type": "string", "description": "Filter by spec section UUID."},
            "package_id": {"type": "string", "description": "Filter by submittal package UUID."},
            "type_id": {"type": "string", "description": "Filter by item type UUID."},
            "manager": {"type": "string", "description": "Filter by manager ID."},
            "subcontractor": {"type": "string", "description": "Filter by responsible contractor ID."},
            "ball_in_court_users": {"type": "string", "description": "Filter by ball-in-court user Autodesk ID(s)."},
            "due_date": {"type": "string", "description": "Filter by due date (YYYY-MM-DD or 'start..end')."},
            **_paging_props("items"),
        }, "required": []},
    ),
    Tool(
        name="get_submittal",
        description="Get one submittal item; optionally with its review steps (with tasks), revisions and attachments.",
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "submittal_id": {"type": "string", "description": "Submittal item UUID (from list_submittals)."},
            "include_steps": {"type": "boolean", "description": "Include review steps and their tasks (default true)."},
            "include_revisions": {"type": "boolean", "description": "Include revisions (default false)."},
            "include_attachments": {"type": "boolean", "description": "Include attachments (default false)."},
        }, "required": ["submittal_id"]},
    ),
    Tool(
        name="list_submittal_types",
        description="List the project's submittal item types and (by default) the review responses (e.g. Approved, Revise and resubmit) — the reference data for create/update and for decoding list_submittals.",
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "include_responses": {"type": "boolean", "description": "Also list review responses (default true)."},
        }, "required": []},
    ),
    Tool(
        name="list_submittal_specs",
        description="List the project's submittal spec sections (identifier + title + UUID).",
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "search": {"type": "string", "description": "Free-text search."},
            "identifier": {"type": "string", "description": "Filter by spec identifier, e.g. '033000'."},
            **_paging_props("specs"),
        }, "required": []},
    ),
    Tool(
        name="list_submittal_packages",
        description="List submittal packages (read-only in the API — packages are created in the ACC UI). Pass package_id to get one package.",
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "package_id": {"type": "string", "description": "Return only this package (UUID)."},
            "search": {"type": "string", "description": "Free-text search."},
            "title": {"type": "string", "description": "Filter by title."},
            "identifier": {"type": "string", "description": "Filter by package identifier."},
            "spec_id": {"type": "string", "description": "Filter by spec section UUID."},
            **_paging_props("packages"),
        }, "required": []},
    ),
    Tool(
        name="create_submittal",
        description=(
            "Create a submittal item. Posts immediately (no dry_run). state_id sets the starting "
            "point and decides which fields are required: 'draft'; 'sbc-1' (with submitter — needs "
            "manager + manager_type); 'mgr-1' (with manager — needs subcontractor, "
            "subcontractor_type and submitter_due_date)."
        ),
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            **_SUBMITTAL_WRITE_PROPS,
            "state_id": {"type": "string", "description": "draft, sbc-1 or mgr-1."},
            "template_id": {"type": "string", "description": "Review template UUID (optional)."},
        }, "required": ["title", "type_id", "spec_id", "state_id"]},
    ),
    Tool(
        name="update_submittal",
        description="Update a submittal item's fields (not its workflow state). Posts immediately.",
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "submittal_id": {"type": "string", "description": "Submittal item UUID."},
            **_SUBMITTAL_WRITE_PROPS,
        }, "required": ["submittal_id"]},
    ),
    Tool(
        name="transition_submittal",
        description=(
            "Move a submittal item to another workflow state. Posts immediately, but first checks "
            "the item's live permittedActions: if the transition isn't allowed for you, or a "
            "required field is missing, nothing is posted and the allowed transitions (with their "
            "required fields) are returned. States: " + _SUBMITTAL_STATES + " Moving to rev needs "
            "a review template with steps and a custom identifier. Reviewers don't use this — "
            "they use submit_submittal_review."
        ),
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "submittal_id": {"type": "string", "description": "Submittal item UUID."},
            "state_id": {"type": "string", "description": "Target state: sbc-1, mgr-1, rev, mgr-2, sbc-2 or void."},
            "mail_note": {"type": "string", "description": "Note sent in the notification email and shown in the activity log."},
            "step_due_date": {"type": "string", "description": "Due date of the next review step, YYYY-MM-DD (when moving to rev)."},
            "response": {"type": "string", "description": "Final response by name, e.g. 'Approved' (when closing: mgr-2 → sbc-2)."},
            "response_id": {"type": "string", "description": "Final response UUID (alternative to `response`)."},
            "response_comment": {"type": "string", "description": "Comment with the final response."},
            "manager": {"type": "string", "description": "Manager ID (e.g. when submitting to the manager)."},
            "manager_type": {"type": "string", "description": "user, company or role."},
            "subcontractor": {"type": "string", "description": "Responsible contractor ID (e.g. when sending to the submitter)."},
            "subcontractor_type": {"type": "string", "description": "user, company or role."},
            "submitter_due_date": {"type": "string", "description": "YYYY-MM-DD."},
            "manager_due_date": {"type": "string", "description": "YYYY-MM-DD."},
            "custom_identifier": {"type": "string", "description": "Set the custom number in the same call (required before moving to rev if not set yet)."},
        }, "required": ["submittal_id", "state_id"]},
    ),
    Tool(
        name="submit_submittal_review",
        description=(
            "As a reviewer, submit your response on a submittal's review task (e.g. 'Approved', "
            "'Revise and resubmit'). Posts immediately. Finds your open task automatically when "
            "step_id/task_id are omitted (the task where you have the close action). When the "
            "last required task of the last step is done, ACC moves the item to mgr-2 itself."
        ),
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "submittal_id": {"type": "string", "description": "Submittal item UUID."},
            "response": {"type": "string", "description": "Response by name, e.g. 'Approved' (see list_submittal_types)."},
            "response_id": {"type": "string", "description": "Response UUID (alternative to `response`)."},
            "response_comment": {"type": "string", "description": "Your review comment."},
            "step_id": {"type": "string", "description": "Review step UUID (optional; auto-detected)."},
            "task_id": {"type": "string", "description": "Review task UUID (optional; auto-detected)."},
        }, "required": ["submittal_id"]},
    ),
    # --- Docs: transmittals & file packages (read-only APIs) ---------------
    Tool(
        name="list_transmittals",
        description="List transmittals sent from the project's Docs (read-only API): sequence number, title, status, sender, recipients and document count.",
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            **_paging_props("transmittals"),
        }, "required": []},
    ),
    Tool(
        name="get_transmittal",
        description="Get one transmittal with its documents (file versions), recipients and folders.",
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "transmittal_id": {"type": "string", "description": "Transmittal UUID (from list_transmittals)."},
            "include": {"type": "array", "items": {"type": "string", "enum": ["documents", "recipients", "folders"]},
                        "description": "Sub-resources to include (default all three)."},
        }, "required": ["transmittal_id"]},
    ),
    Tool(
        name="list_file_packages",
        description=(
            "List Docs file packages (read-only API). Pass package_id to list the files "
            "(resources) inside one package instead."
        ),
        inputSchema={"type": "object", "properties": {
            **_PROJECT_PROPS,
            "package_id": {"type": "string", "description": "List the resources of this package (UUID)."},
            **_paging_props("packages"),
        }, "required": []},
    ),
]

BUILD_TOOL_NAMES = frozenset(t.name for t in _BUILD_TOOLS)


async def _dispatch_build_tool(name: str, arguments: dict, client: "httpx.AsyncClient", token: str) -> list:
    pid, resolved_name = await _resolve_issue_project(client, token, arguments)
    hdrs = {**auth_headers(token), "x-ads-region": BUILD_REGION}
    jhdrs = {**hdrs, "Content-Type": "application/json"}

    # --- RFIs -------------------------------------------------------------
    if name == "list_rfis":
        flt = _map_body(arguments, {
            "status": "status", "assigned_to": "assignedTo", "created_by": "createdBy",
            "due_date": "dueDate", "priority": "priority", "discipline": "discipline",
            "category": "category", "rfi_type_id": "rfiTypeId",
            "official_response_status": "officialResponseStatus", "include_hidden": "includeHidden",
        }, {"status": _as_list, "assigned_to": _as_list, "created_by": _as_list, "rfi_type_id": _as_list})
        body: dict = {}
        if flt:
            body["filter"] = flt
        if arguments.get("search"):
            body["search"] = arguments["search"]
        if arguments.get("fields"):
            body["fields"] = _as_list(arguments["fields"])
        if arguments.get("sort_by"):
            body["sort"] = [{"field": arguments["sort_by"], "order": (arguments.get("sort_order") or "DESC").upper()}]
        rfis = await _search_all_rfis(client, jhdrs, pid, body)
        return _json_result({"project": resolved_name, "result_count": len(rfis), "rfis": rfis})

    if name == "get_rfi":
        rfi_id = await _resolve_rfi_ref(client, jhdrs, pid, arguments)
        base = _RFIS_BASE.format(pid=pid)
        r = await client.get(f"{base}/rfis/{rfi_id}", headers=hdrs)
        if not r.is_success:
            return _api_error(r)
        payload = {"project": resolved_name, "rfi": r.json()}
        if arguments.get("include_comments", True):
            payload["comments"] = await _get_all_issues(client, f"{base}/rfis/{rfi_id}/comments", hdrs, page_limit=200)
        return _json_result(payload)

    if name == "list_rfi_types":
        base = _RFIS_BASE.format(pid=pid)
        payload = {"project": resolved_name,
                   "types": await _get_all_issues(client, f"{base}/rfi-types", hdrs, page_limit=200)}
        if arguments.get("include_my_permissions", True):
            r = await client.get(f"{base}/users/me", headers=hdrs)
            payload["me"] = r.json() if r.is_success else {"error": r.status_code, "body": _error_body(r)}
        return _json_result(payload)

    if name == "create_rfi":
        body = _map_body(arguments, _RFI_BODY_MAP, _RFI_TRANSFORMS)
        r = await client.post(_RFIS_BASE.format(pid=pid) + "/rfis", headers=jhdrs, json=body)
        if not r.is_success:
            return _api_error(r)
        return _json_result({"project": resolved_name, "status": "created", "rfi": r.json()})

    if name == "update_rfi":
        rfi_id = await _resolve_rfi_ref(client, jhdrs, pid, arguments)
        body = _map_body(arguments, {**_RFI_BODY_MAP, **_RFI_UPDATE_EXTRA}, _RFI_TRANSFORMS)
        if not body:
            raise ValueError("Nothing to update — supply at least one field to change.")
        r = await client.patch(_RFIS_BASE.format(pid=pid) + f"/rfis/{rfi_id}", headers=jhdrs, json=body)
        if not r.is_success:
            return _api_error(r)
        return _json_result({"project": resolved_name, "status": "updated", "rfi": r.json()})

    if name == "add_rfi_comment":
        rfi_id = await _resolve_rfi_ref(client, jhdrs, pid, arguments)
        r = await client.post(_RFIS_BASE.format(pid=pid) + f"/rfis/{rfi_id}/comments",
                              headers=jhdrs, json={"body": arguments["body"]})
        if not r.is_success:
            return _api_error(r)
        return _json_result({"project": resolved_name, "status": "created", "comment": r.json()})

    # --- Submittals -------------------------------------------------------
    sbase = _SUBMITTALS_BASE.format(pid=pid)

    if name == "list_submittals":
        params = _map_body(arguments, {
            "search": "search", "title": "filter[title]", "state_id": "filter[stateId]",
            "status_id": "filter[statusId]", "spec_id": "filter[specId]",
            "package_id": "filter[packageId]", "type_id": "filter[typeId]",
            "manager": "filter[manager]", "subcontractor": "filter[subcontractor]",
            "ball_in_court_users": "filter[ballInCourtUsers]", "due_date": "filter[dueDate]",
            "sort": "sort",
        })
        items = await _get_all_issues(client, f"{sbase}/items", hdrs, params, page_limit=50)
        return _json_result({"project": resolved_name, "result_count": len(items), "submittals": items})

    if name == "get_submittal":
        sid = arguments["submittal_id"]
        r = await client.get(f"{sbase}/items/{sid}", headers=hdrs)
        if not r.is_success:
            return _api_error(r)
        item = r.json()
        payload = {"project": resolved_name, "submittal": item,
                   "allowed_transitions": _submittal_transitions(item)}
        if arguments.get("include_steps", True):
            steps = await _get_all_issues(client, f"{sbase}/items/{sid}/steps", hdrs, page_limit=50)
            for step in steps:
                if step.get("id"):
                    step["tasks"] = await _get_all_issues(
                        client, f"{sbase}/items/{sid}/steps/{step['id']}/tasks", hdrs, page_limit=50)
            payload["steps"] = steps
        if arguments.get("include_revisions"):
            payload["revisions"] = await _get_all_issues(client, f"{sbase}/items/{sid}/revisions", hdrs, page_limit=50)
        if arguments.get("include_attachments"):
            payload["attachments"] = await _get_all_issues(client, f"{sbase}/items/{sid}/attachments", hdrs, page_limit=50)
        return _json_result(payload)

    if name == "list_submittal_types":
        payload = {"project": resolved_name,
                   "item_types": await _get_all_issues(client, f"{sbase}/item-types", hdrs, page_limit=50)}
        if arguments.get("include_responses", True):
            payload["responses"] = await _get_all_issues(client, f"{sbase}/responses", hdrs, page_limit=50)
        return _json_result(payload)

    if name == "list_submittal_specs":
        params = _map_body(arguments, {"search": "search", "identifier": "filter[identifier]", "sort": "sort"})
        specs = await _get_all_issues(client, f"{sbase}/specs", hdrs, params, page_limit=50)
        return _json_result({"project": resolved_name, "result_count": len(specs), "specs": specs})

    if name == "list_submittal_packages":
        if arguments.get("package_id"):
            r = await client.get(f"{sbase}/packages/{arguments['package_id']}", headers=hdrs)
            if not r.is_success:
                return _api_error(r)
            return _json_result({"project": resolved_name, "package": r.json()})
        params = _map_body(arguments, {
            "search": "search", "title": "filter[title]", "identifier": "filter[identifier]",
            "spec_id": "filter[specId]", "sort": "sort",
        })
        pkgs = await _get_all_issues(client, f"{sbase}/packages", hdrs, params, page_limit=50)
        return _json_result({"project": resolved_name, "result_count": len(pkgs), "packages": pkgs})

    if name == "create_submittal":
        body = _map_body(arguments, _SUBMITTAL_BODY_MAP, _SUBMITTAL_TRANSFORMS)
        r = await client.post(f"{sbase}/items", headers=jhdrs, json=body)
        if not r.is_success:
            return _api_error(r)
        return _json_result({"project": resolved_name, "status": "created", "submittal": r.json()})

    if name == "update_submittal":
        body = _map_body(arguments, {k: v for k, v in _SUBMITTAL_BODY_MAP.items()
                                     if k not in ("state_id", "template_id")}, _SUBMITTAL_TRANSFORMS)
        if not body:
            raise ValueError("Nothing to update — supply at least one field to change.")
        r = await client.patch(f"{sbase}/items/{arguments['submittal_id']}", headers=jhdrs, json=body)
        if not r.is_success:
            return _api_error(r)
        return _json_result({"project": resolved_name, "status": "updated", "submittal": r.json()})

    if name == "transition_submittal":
        sid = arguments["submittal_id"]
        target = str(arguments["state_id"]).strip()
        r = await client.get(f"{sbase}/items/{sid}", headers=hdrs)
        if not r.is_success:
            return _api_error(r)
        allowed = _submittal_transitions(r.json())
        match = next((t for t in allowed["transitions"] if t["to"] == target), None)
        if match is None:
            return _json_result({"error": "transition_not_allowed", "project": resolved_name,
                                 "message": f"You can't move this submittal to '{target}' right now.",
                                 "allowed_transitions": allowed})
        body = {"stateId": target, **_map_body(arguments, _TRANSITION_BODY_MAP, _SUBMITTAL_TRANSFORMS)}
        response_id = await _resolve_submittal_response(client, hdrs, sbase, arguments)
        if response_id:
            body["responseId"] = response_id
        missing = [f for f in match["required_fields"] if f not in body]
        if missing:
            return _json_result({"error": "missing_required_fields", "project": resolved_name,
                                 "message": f"Moving to '{target}' ({match['name']}) requires: {missing}.",
                                 "transition": match})
        r = await client.post(f"{sbase}/items/{sid}:transition", headers=jhdrs, json=body)
        if not r.is_success:
            return _api_error(r)
        return _json_result({"project": resolved_name, "status": "transitioned",
                             "transition": match["name"], "submittal": r.json()})

    if name == "submit_submittal_review":
        sid = arguments["submittal_id"]
        response_id = await _resolve_submittal_response(client, hdrs, sbase, arguments)
        if not response_id:
            raise ValueError("Provide 'response' (e.g. 'Approved') or 'response_id'.")
        step_id, task_id = arguments.get("step_id"), arguments.get("task_id")
        if not (step_id and task_id):
            candidates = []
            for step in await _get_all_issues(client, f"{sbase}/items/{sid}/steps", hdrs, page_limit=50):
                if step_id and step.get("id") != step_id:
                    continue
                tasks = await _get_all_issues(
                    client, f"{sbase}/items/{sid}/steps/{step['id']}/tasks", hdrs, page_limit=50)
                for task in tasks:
                    acts = task.get("permittedActions") or []
                    ids = [a.get("id") if isinstance(a, dict) else a for a in acts]
                    if "Task::close" in ids and (not task_id or task.get("id") == task_id):
                        candidates.append((step["id"], task["id"]))
            if len(candidates) != 1:
                return _json_result({
                    "error": "no_open_task" if not candidates else "multiple_open_tasks",
                    "project": resolved_name,
                    "message": ("You have no review task to close on this submittal." if not candidates
                                else "You have several open review tasks — pass step_id and task_id."),
                    "candidates": [{"step_id": s_, "task_id": t_} for s_, t_ in candidates],
                })
            step_id, task_id = candidates[0]
        body = {"responseId": response_id}
        if arguments.get("response_comment"):
            body["responseComment"] = arguments["response_comment"]
        r = await client.post(f"{sbase}/items/{sid}/steps/{step_id}/tasks/{task_id}:close",
                              headers=jhdrs, json=body)
        if not r.is_success:
            return _api_error(r)
        return _json_result({"project": resolved_name, "status": "review_submitted",
                             "step_id": step_id, "task_id": task_id, "task": r.json()})

    # --- Transmittals & file packages ------------------------------------
    tbase = _TRANSMITTALS_BASE.format(pid=pid)

    if name == "list_transmittals":
        params = _map_body(arguments, {"sort": "sort"})
        rows = await _get_all_issues(client, f"{tbase}/transmittals", hdrs, params, page_limit=50)
        return _json_result({"project": resolved_name, "result_count": len(rows), "transmittals": rows})

    if name == "get_transmittal":
        tid = arguments["transmittal_id"]
        r = await client.get(f"{tbase}/transmittals/{tid}", headers=hdrs)
        if not r.is_success:
            return _api_error(r)
        payload = {"project": resolved_name, "transmittal": r.json()}
        for sub in (_as_list(arguments.get("include")) or ["documents", "recipients", "folders"]):
            if sub in ("documents", "recipients", "folders"):
                payload[sub] = await _get_all_issues(client, f"{tbase}/transmittals/{tid}/{sub}", hdrs, page_limit=50)
        return _json_result(payload)

    if name == "list_file_packages":
        fbase = _FILE_PACKAGES_BASE.format(pid=pid)
        if arguments.get("package_id"):
            res = await _get_all_issues(
                client, f"{fbase}/packages/{arguments['package_id']}/resources", hdrs, page_limit=200)
            return _json_result({"project": resolved_name, "package_id": arguments["package_id"],
                                 "result_count": len(res), "resources": res})
        params = _map_body(arguments, {"sort": "sort"})
        pkgs = await _get_all_issues(client, f"{fbase}/packages", hdrs, params, page_limit=200)
        return _json_result({"project": resolved_name, "result_count": len(pkgs), "packages": pkgs})

    raise ValueError(f"Unknown tool: {name}")


@app.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="list_hubs",
            description="List all ACC/BIM360 hubs the account has access to. Entry point for hub IDs.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="list_projects",
            description=(
                "List all projects in the account's primary hub. "
                "Returns project names and IDs. Use project names with other tools."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "hub_id": {"type": "string", "description": "Hub ID (b.xxxx). Omit to use hub_name or first hub."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
            },
        ),
        Tool(
            name="resolve_project",
            description=(
                "Resolve an ACC project from a name, a project ID (b.xxxx or bare UUID), "
                "or a full ACC URL, and return it together with its owning hub in one call. "
                "For an ID/URL this is a single Admin-API call (auto-routed across regions, "
                "no hub guessing) — the reliable way to pin a project when multiple hubs "
                "share a region. A name matching more than one project returns candidates."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Project name (partial ok), project ID (b.xxxx or bare UUID), or full ACC URL."},
                    "region": {"type": "string", "description": "Hub region hint for name searches (e.g. EMEA, US). Defaults to EMEA; ignored for ID/URL queries."},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="list_top_folders",
            description=(
                "List top-level folders of a project (e.g. 'Project Files', 'Plans'). "
                "Accepts project name — no need to know the project ID."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="list_folder_contents",
            description=(
                "List files and sub-folders inside a folder path within a project. "
                "folder_path is slash-separated display names, e.g. 'Project Files/Drawings/Structural'."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder_path": {"type": "string", "description": "Slash-separated path e.g. 'Project Files/Drawings', or a raw folder URN for faster resolution."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
                "required": ["folder_path"],
            },
        ),
        Tool(
            name="rename_folder",
            description=(
                "Rename a single folder in an ACC project. "
                "folder_path is the slash-separated display-name path to the folder to rename, "
                "e.g. 'Project Files/Drawings/Old Name'. "
                "Returns folder_id, old_name, and new_name on success."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder_path": {
                        "type": "string",
                        "description": "Slash-separated path e.g. 'Project Files/Drawings/My Folder', or a raw folder URN for faster resolution.",
                    },
                    "new_name": {"type": "string", "description": "New display name for the folder."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["folder_path", "new_name"],
            },
        ),
        Tool(
            name="rename_file",
            description=(
                "Rename a file in an ACC project by creating a new version with the new name "
                "(no re-upload needed). "
                "folder_path is the slash-separated path to the folder containing the file, "
                "e.g. 'Project Files/Drawings'. "
                "file_name is the current display name of the file (exact match, case-insensitive). "
                "Returns item_id, old_name, new_name, and the new version ID on success."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder_path": {
                        "type": "string",
                        "description": "Slash-separated path to the folder containing the file, or a raw folder URN for faster resolution.",
                    },
                    "file_name": {"type": "string", "description": "Current display name of the file."},
                    "new_name": {"type": "string", "description": "New display name for the file."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["folder_path", "file_name", "new_name"],
            },
        ),
        Tool(
            name="find_folder",
            description=(
                "Search for folders by name (substring, case-insensitive) across a project. "
                "Optionally limit the search to a starting folder_path. "
                "Returns matching folder names, full paths, and IDs."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "query": {"type": "string", "description": "Folder name substring to search for."},
                    "folder_path": {"type": "string", "description": "Limit search to this folder and its descendants (optional). Accepts a slash-separated path or a raw folder URN."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="create_folder",
            description=(
                "Create a new folder inside an existing parent folder in an ACC project. "
                "parent_folder_path is the slash-separated path to the folder that will contain "
                "the new folder, e.g. 'Project Files/Drawings'. "
                "Returns the new folder_id and name on success."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "parent_folder_path": {
                        "type": "string",
                        "description": "Slash-separated path to the parent folder, e.g. 'Project Files/Drawings', or a raw folder URN for faster resolution.",
                    },
                    "folder_name": {"type": "string", "description": "Name for the new folder."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["parent_folder_path", "folder_name"],
            },
        ),
        Tool(
            name="delete_folder",
            description=(
                "Soft-delete (hide) a folder in an ACC project by setting hidden=true. "
                "ACC does not permanently delete folders — this is reversible by an admin. "
                "Refuses to delete if any files exist anywhere in the folder's subtree. "
                "Set dry_run=true (default) to preview without making changes."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder_path": {
                        "type": "string",
                        "description": "Slash-separated path e.g. 'Project Files/Drawings/Old Folder', or a raw folder URN.",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "description": "If true (default), preview without making changes.",
                    },
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["folder_path"],
            },
        ),
        Tool(
            name="move_file",
            description=(
                "Move a single file from one folder to another within an ACC project "
                "by changing its parent folder (no re-upload — the file keeps its version history). "
                "source_folder_path is the slash-separated path to the folder currently containing the file; "
                "file_name is its current display name (exact match, case-insensitive); "
                "destination_folder_path is the slash-separated path to the target folder. "
                "Note: cloud-workshared Revit models (C4RModel) cannot be moved via the API and will return a 403. "
                "Set dry_run=true (default) to preview without making changes."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "source_folder_path": {
                        "type": "string",
                        "description": "Slash-separated path to the folder currently containing the file, or a raw folder URN.",
                    },
                    "file_name": {"type": "string", "description": "Current display name of the file to move."},
                    "destination_folder_path": {
                        "type": "string",
                        "description": "Slash-separated path to the destination folder, or a raw folder URN.",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "description": "If true (default), preview without making changes.",
                    },
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["source_folder_path", "file_name", "destination_folder_path"],
            },
        ),
        Tool(
            name="move_folder",
            description=(
                "Move a folder into a different parent folder within an ACC project "
                "by changing its parent relationship. The folder and all of its contents move together. "
                "folder_path is the slash-separated path to the folder to move; "
                "destination_parent_path is the slash-separated path to the folder that will become its new parent. "
                "Set dry_run=true (default) to preview without making changes."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder_path": {
                        "type": "string",
                        "description": "Slash-separated path to the folder to move, e.g. 'Project Files/Drawings/My Folder', or a raw folder URN.",
                    },
                    "destination_parent_path": {
                        "type": "string",
                        "description": "Slash-separated path to the new parent folder, or a raw folder URN.",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "description": "If true (default), preview without making changes.",
                    },
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["folder_path", "destination_parent_path"],
            },
        ),
        Tool(
            name="list_project_members",
            description=(
                "List all members of an ACC project with their roles and companies. "
                "Requires Account Admin access on the service account."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="list_account_users",
            description=(
                "List all users in the ACC account (hub level) with name, email, company, role, "
                "status, and last sign-in date. Use this to audit inactive users, find who hasn't "
                "logged in recently, or get a full account-wide user overview."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
            },
        ),
        Tool(
            name="find_recent_activity",
            description=(
                "Show recently modified files in a project since a given date. "
                "since_date format: YYYY-MM-DD. Defaults to last 7 days."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "since_date": {"type": "string", "description": "YYYY-MM-DD, defaults to 7 days ago"},
                    "limit": {"type": "integer", "description": "Max items (default 50)"},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="find_files",
            description=(
                "Search for files by name (substring, case-insensitive) across a project. "
                "Optionally limit to a folder_path. Useful when you don't know the folder. "
                "Uses the fast server-side folder search when the login has the data:search "
                "scope and falls back to walking every folder otherwise (or when the search "
                "would return more results than it can serve); the response's 'method' says "
                "which ran."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "query": {"type": "string", "description": "Filename substring"},
                    "folder_path": {"type": "string", "description": "Limit search to this folder (optional). Accepts a slash-separated path or a raw folder URN."},
                    "method": {"type": "string", "enum": ["auto", "search", "walk"], "description": "auto (default): server-side search, falling back to the folder walk. search: search only (error instead of falling back). walk: always walk every folder (slow on big projects, but never misses an oddly-cased name)."},
                    "include_paths": {"type": "boolean", "description": "Search method only: rebuild each hit's folder path (one folder lookup per distinct parent folder). Default true; false returns bare names, fastest."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="list_all_files",
            description=(
                "List every file in a project (or in one folder and all its subfolders), "
                "recursively. Omit folder_path for the whole project; pass it to scope to a "
                "subtree. Returns each file's full path, id, and last-modified info, newest "
                "first. This is the unfiltered companion to find_files — use it to inventory "
                "or export all file URNs."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder_path": {"type": "string", "description": "Limit to this folder and its subfolders (optional). Slash-separated path or a raw folder URN. Omit for the entire project."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="list_deleted_items",
            description=(
                "Audit soft-deleted (hidden) files and folders: everything removed in ACC "
                "Docs that sits in the recycle bin until an admin restores it. Scope to one "
                "folder with folder_path (a path, or a raw folder URN, which also works for "
                "a folder that is itself deleted), or omit it for the whole project. "
                "Recursive by default: it also descends into deleted folders and reports "
                "their contents as deleted_via='parent_folder' (with the deleted ancestor "
                "in deleted_folder); items deleted directly are deleted_via='self'. Each "
                "row gives full path, id, last-modified time and user (for a deleted item "
                "this is usually the deletion), plus created time and user. Newest first. "
                "Read-only (data:read); it does not restore anything."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder_path": {"type": "string", "description": "Folder to audit (optional). Slash-separated path of a live folder, or a raw folder URN (works for a deleted folder too). Omit for the entire project."},
                    "recursive": {"type": "boolean", "description": "Include all subfolders, live and deleted (depth ≤ 8). Default true; false lists only the folder's own direct deleted children."},
                    "include_folders": {"type": "boolean", "description": "Also list deleted folders (default true). False returns deleted files only."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="export_deliverables_manifest",
            description=(
                "Return a compact, plain-text list of every file NAME under a project (or one "
                "folder and all its subfolders), deduplicated and sorted A→Z, one per line. "
                "Purpose-built for cross-checking what's actually present against an external "
                "deliverable list (e.g. an Excel checklist): it strips all metadata (no ids, "
                "paths, dates, or owners) so the output stays token-lean even for large trees. "
                "Optionally filter to specific file extensions. Omit folder_path for the whole "
                "project; pass it to scope to a subtree. For full per-file detail (paths/URNs/"
                "dates) use list_all_files instead."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder_path": {"type": "string", "description": "Limit to this folder and its subfolders (optional). Slash-separated path or a raw folder URN. Omit for the entire project."},
                    "extensions": {"type": "array", "items": {"type": "string"}, "description": "Optional list of file extensions to include (e.g. ['rvt','ifc','pdf']). Leading dots and case are ignored. Omit to include every file."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="get_file_attributes",
            description=(
                "Read ACC Docs file metadata that the Data Management listing doesn't carry: "
                "revision number, review/approval status (label + value), title, number, "
                "process state, created at/by (when the version was added) and last modified at/by "
                "(also moved by attribute-only edits such as a status change; empty user = system "
                "action) and every CUSTOM ATTRIBUTE that holds a value (e.g. status "
                "codes like S0/A2, naming-convention fields, description) as a {name: value} "
                "map. Pick files by 'folder_path' (optionally 'recursive', filter with "
                "'name_contains'), by 'item_ids' (latest version) and/or by exact "
                "'version_urns'. Live and current — use this, not a Data Connector request, "
                "for current file status/revision/attributes. Omit all selectors for a full "
                "project file register (folder walk + 50-file batches; large results go to a "
                "CSV file, see 'output'). 'include_definitions' adds the "
                "folder's full custom-attribute catalogue (incl. unset attributes and drop-down "
                "options) so blanks can be spotted. Read-only (data:read)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder_path": {"type": "string", "description": "Folder whose files to read: slash-separated path or raw folder URN. Omit (with no item_ids/version_urns) for the ENTIRE project."},
                    "recursive": {"type": "boolean", "description": "With folder_path: include all subfolders (depth ≤ 8). Default false. The whole-project mode is always recursive."},
                    "name_contains": {"type": "string", "description": "With folder_path: only files whose name contains this text (case-insensitive)."},
                    "item_ids": {"type": "array", "items": {"type": "string"}, "description": "Item (lineage) URNs — returns their latest version."},
                    "version_urns": {"type": "array", "items": {"type": "string"}, "description": "Exact version URNs (urn:adsk.wipprod:fs.file:vf.xxx?version=N)."},
                    "include_definitions": {"type": "boolean", "description": "With folder_path: also return the folder's custom-attribute definitions. Default false."},
                    "max_files": {"type": "integer", "minimum": 1, "maximum": _ATTR_HARD_MAX_FILES, "description": f"Stop after this many files (default {_ATTR_DEFAULT_MAX_FILES}); 'truncated' is set when hit."},
                    "output": {"type": "string", "enum": ["auto", "json", "csv"], "description": f"'auto' (default) returns rows inline up to {_ATTR_CSV_THRESHOLD} files and otherwise writes a CSV to ~/.forma-mcp/file_attributes/ and returns its path + summary (per-attribute missing counts). 'json' forces inline, 'csv' forces the file."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="create_data_request",
            description=(
                "STEP 1 of 2 for heavy / project-wide analytics: start a one-time ACC Data "
                "Connector extract (bulk CSV tables) for up to 50 projects of one hub. Use it "
                "when a question spans many records (all issues incl. custom fields, all "
                "reviews and per-document review outcomes, every member's roles, RFIs, "
                "submittals, transmittals, history) rather than paging the live APIs. Pick "
                "service_groups from the question: 'admin' = users, companies, project roles "
                "and member↔role links; 'issues' = issues + custom attribute values, comments, "
                "attachments; 'reviews' = file reviews, review_documents (status per file "
                "version), steps/tasks/candidates; 'rfis'; 'submittalsacc' (ACC submittals; "
                "'submittals' = legacy); 'transmittals'; 'sheets'; 'markups'; 'checklists'; "
                "'forms'; 'dailylogs'; 'meetingminutes'; 'photos'; 'locations'; 'assets'; "
                "'cost'; 'schedule'; 'relationships' (links between entities); 'activities' = "
                "event log incl. Docs file activity (revision/approval/custom-attribute "
                "changes) — max 31-day window, default YESTERDAY, set date_range or "
                "start/end_date; 'cdc*' = delta-only variants (need a date range); 'all' = "
                "everything (large). NOT a source of CURRENT Docs file status/revision/custom "
                "attributes — use get_file_attributes for that. Limits: 24 jobs per hub AND per "
                "user per 24 h; needs project-admin (or executive overview) rights and the "
                "data:create scope, so it fails in read-only mode. A job takes minutes. Then "
                "call get_data_request_results with the returned request_id."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "One project: name (partial ok), ID, or ACC URL."},
                    "projects": {"type": "array", "items": {"type": "string"}, "description": "Several projects (≤ 50, same hub): names, IDs or ACC URLs. Combined with 'project'."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only)."},
                    "service_groups": {"type": "array", "items": {"type": "string", "enum": list(DC_STANDARD_SERVICE_GROUPS + DC_CDC_SERVICE_GROUPS)}, "description": "Which datasets to extract (see description). Keep it to what the question needs."},
                    "date_range": {"type": "string", "enum": list(DC_DATE_RANGES), "description": "Only for 'activities' and cdc* groups. CUSTOM uses start_date/end_date."},
                    "start_date": {"type": "string", "description": "ISO 8601 start for date-range groups (activities ≤ 31 days)."},
                    "end_date": {"type": "string", "description": "ISO 8601 end for date-range groups."},
                    "description": {"type": "string", "description": "Label shown in the Data Connector UI."},
                    "send_email": {"type": "boolean", "description": "Email the requester when the job finishes. Default false."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["service_groups"],
            },
        ),
        Tool(
            name="get_data_request_results",
            description=(
                "STEP 2 of 2 (after create_data_request): wait for the request's job (polls "
                "every 15 s up to 'wait_seconds'), download the extract ZIP and unpack its CSV "
                "tables to ~/.forma-mcp/data_connector/<job_id>/. Returns one row per table: "
                "name, local CSV path, row count and column names — NOT the data itself. Read "
                "or query only the CSVs the question needs with your own file tools (tables "
                "join on ids such as bim360_project_id, issue_id, review_id, user ids). If the "
                "job is still running it returns status 'running' — call again. Pass 'project' "
                "or 'hub_name' so the right hub (account) is used."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "Returned by create_data_request."},
                    "job_id": {"type": "string", "description": "Optional: a specific finished job of the request (default: its newest job)."},
                    "project": {"type": "string", "description": "Any project in the request's hub (pins the account)."},
                    "project_name": {"type": "string", "description": "Alias of 'project'."},
                    "wait_seconds": {"type": "integer", "minimum": 0, "maximum": _DC_MAX_WAIT, "description": f"How long to wait for a running job (default {_DC_DEFAULT_WAIT})."},
                    "include_columns": {"type": "boolean", "description": "List each table's column names. Default true."},
                    "max_size_mb": {"type": "integer", "minimum": 1, "maximum": _DOWNLOAD_HARD_MAX_MB, "description": f"Refuse a ZIP larger than this (default {_DC_DEFAULT_MAX_ZIP_MB})."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok)."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["request_id"],
            },
        ),
        Tool(
            name="download_file",
            description=(
                "Download a file's contents from ACC Docs to the local machine (read-only; needs "
                "only data:read). Identify the file by 'folder_path' + 'file_name', by 'item_id' "
                "(lineage URN), or by an exact 'version_urn'. Defaults to the latest version; "
                "pass 'version_number' for an older one. The file is saved under the server's "
                "data dir (~/.forma-mcp/downloads/, or $FORMA_MCP_HOME/downloads/) as "
                "'<name>.v<N>.<ext>' — the destination is fixed, not chosen by the caller — and "
                "re-downloading the same version overwrites it. Returns the local path, size and "
                "SHA-1; read the file with your own file tools afterwards (e.g. a PDF/XLSX "
                "converter). Files larger than max_size_mb are refused."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder_path": {"type": "string", "description": "Folder holding the file: slash-separated path or a raw folder URN. Use with file_name."},
                    "file_name": {"type": "string", "description": "Display name of the file (exact match, case-insensitive). Use with folder_path."},
                    "item_id": {"type": "string", "description": "Item (lineage) URN, e.g. from list_all_files/find_files. Alternative to folder_path + file_name."},
                    "version_urn": {"type": "string", "description": "Exact version URN (urn:adsk.wipprod:fs.file:vf.xxx?version=N). Overrides the other file selectors and version_number."},
                    "version_number": {"type": "integer", "minimum": 1, "description": "Version to download (default: latest)."},
                    "max_size_mb": {"type": "integer", "minimum": 1, "maximum": _DOWNLOAD_HARD_MAX_MB, "description": f"Refuse files larger than this (default {_DOWNLOAD_DEFAULT_MAX_MB}, max {_DOWNLOAD_HARD_MAX_MB})."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region (e.g. EMEA, US). Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="list_project_roles",
            description=(
                "List all roles defined in an ACC project and show which members hold each role. "
                "Returns a deduplicated role list (role_id + name) and a members list with each "
                "person's email, display name, company, and assigned role names. "
                "Use the role list to resolve role IDs; use the members list to audit who has what access."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="list_project_companies",
            description=(
                "List all companies linked to an ACC project. "
                "Returns company_id and name. Use to resolve company IDs when reading the permission matrix."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="export_permission_matrix",
            description=(
                "Walk a folder tree and export all permissions as a matrix: "
                "rows = folders, columns = roles only, "
                "cells = effective permission level name (e.g. 'View/Download'), "
                "tagged '(inherited)' when the permission comes only from a parent folder. "
                "Empty cell means the role has no access to that folder. "
                "Returns a 'matrix' pivot table for visual review and a 'flat_rows' list "
                "(one row per folder×role, with 'actions', 'inherit_actions', and "
                "'permission_level') for use with apply_permission_changes. "
                "Subject names and inherited permissions are resolved directly from the "
                "permissions endpoint — no prerequisite export steps required."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder_path": {
                        "type": "string",
                        "description": "Root folder to scan, e.g. 'Project Files/20_SHARED_Extern', or a raw folder URN for faster resolution.",
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "Folder levels to scan below the root (default 2).",
                    },
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["folder_path"],
            },
        ),
        Tool(
            name="create_role_data_export",
            description=(
                "STEP 1 of 2 to resolve the FULL project-roles catalog (id <-> name), "
                "INCLUDING empty roles that are assigned to no members yet. Forma exposes no "
                "project-roles endpoint, so this one-time Data Connector export (admin service "
                "group) is the only supported way to see roles the members API can't. "
                "Use the returned role IDs for EITHER use case: "
                "(1) ASSIGN users to a role via bulk_assign_users / update_user_roles by passing "
                "the role_id as the role — the only way to place the first person into an "
                "empty/newly-created role; or "
                "(2) LABEL role IDs with names in export_permission_matrix. "
                "Rate limited to 24 jobs per hub per day. "
                "After calling this, immediately call get_data_connector_requests (STEP 2) "
                "with the returned request_id to poll until complete and download the role map."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "send_email": {
                        "type": "boolean",
                        "description": "Send completion email. Default: true.",
                    },
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="get_data_connector_requests",
            description=(
                "STEP 2 of 2 to resolve the full project-roles catalog (see create_role_data_export). "
                "Lists Data Connector requests and, when a completed job is found, immediately "
                "downloads and parses the role CSV from the signed ZIP URL (valid only 60 s). "
                "Pass request_id (returned by create_role_data_export) to wait for that specific "
                "job — the tool polls internally every 15 s (up to 10 min) so you never need to "
                "call it repeatedly. Returns a role_id→name map (EMPTY roles included) ready to "
                "feed into bulk_assign_users / update_user_roles (assign to a role by its id) or "
                "export_permission_matrix (label role ids with names). Also returns "
                "'roles_name_to_oxygen_id' (name→Reviews numeric autodeskId, from the export's "
                "role_oxygen_id column) — merge it into role_id_cache.json to let the approval-"
                "workflow tools resolve reviewer roles by name, including empty ones."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                    "request_id": {
                        "type": "string",
                        "description": "Poll for this specific request until complete. Returned by create_role_data_export.",
                    },
                },
            },
        ),
        Tool(
            name="apply_permission_changes",
            description=(
                "Apply permission changes to one or more folders in an ACC project. "
                "Each change specifies a folder_id, a subject (role or company by ID), "
                "and the desired full action list. Pass an empty actions list to remove "
                "all permissions for that subject on that folder. "
                "Use the folder_id and subject_id values from export_permission_matrix output."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "changes": {
                        "type": "array",
                        "description": "Permission changes to apply.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "folder_id": {"type": "string"},
                                "subject_id": {"type": "string"},
                                "subject_type": {
                                    "type": "string",
                                    "description": "ROLE or COMPANY",
                                },
                                "actions": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": (
                                        "Full desired action list, e.g. ['VIEW','DOWNLOAD','COLLABORATE']. "
                                        "Empty list = remove this subject's permissions entirely."
                                    ),
                                },
                            },
                            "required": ["folder_id", "subject_id", "subject_type", "actions"],
                        },
                    },
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["changes"],
            },
        ),
        Tool(
            name="bulk_assign_users",
            description=(
                "Add one or more users (by email) to one or more ACC projects with specified roles. "
                "Supports a default role for all projects plus per-project role overrides. "
                "Set dry_run=true (default) to preview what would happen before executing. "
                "Covers: internal/external onboarding, project-specific roles, no-licence onboarding."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of project names (partial match ok).",
                    },
                    "user_emails": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "List of user email addresses to add.",
                    },
                    "default_role": {
                        "type": ["string", "array"],
                        "items": {"type": "string"},
                        "description": "Role applied to all projects unless overridden by role_overrides. A role name OR role ID; pass a list to assign multiple roles per user, e.g. [\"Editor\", \"BIM Coordinator\"].",
                    },
                    "role_overrides": {
                        "type": "object",
                        "description": "Per-project role map, e.g. {\"Project A\": \"Editor\", \"Project B\": [\"Viewer\", \"EXT Architect\"]}. Each value is a role name/ID or a list of them (multiple roles per user).",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "description": "If true (default), return a preview without making any changes.",
                    },
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["project_names", "user_emails"],
            },
        ),
        Tool(
            name="update_user_roles",
            description=(
                "Change the role of existing project members across one or more ACC projects. "
                "Only users already in the project are updated — others are skipped without error. "
                "Set dry_run=true (default) to preview changes before executing."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project_names": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "user_emails": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "default_role": {
                        "type": ["string", "array"],
                        "items": {"type": "string"},
                        "description": "New role(s) to apply across all projects unless overridden. A role name OR role ID; pass a list to set multiple roles per member. This REPLACES the member's existing roles.",
                    },
                    "role_overrides": {
                        "type": "object",
                        "description": "Per-project role map, e.g. {\"Project A\": \"Admin\", \"Project B\": [\"Editor\", \"Viewer\"]}. Each value is a role name/ID or a list of them.",
                    },
                    "dry_run": {"type": "boolean"},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["project_names", "user_emails", "default_role"],
            },
        ),
        Tool(
            name="remove_users_from_projects",
            description=(
                "Remove one or more users from one or more ACC projects (Leaver / offboarding). "
                "Pass an empty project_names list to remove users from every project they are a member of "
                "in ONE hub (the hub resolved from hub_name/region); set all_hubs=true to cover every hub "
                "you can see. The response lists the hubs scanned. "
                "Set dry_run=true (default) to preview before executing."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_emails": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "project_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Projects to remove users from. Empty list = all their projects in the resolved hub (or in every hub with all_hubs=true).",
                    },
                    "dry_run": {"type": "boolean"},
                    "all_hubs": {"type": "boolean", "description": "With an empty project_names: scan every hub you can see, not just the resolved one (full offboarding). Default false."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["user_emails"],
            },
        ),
        Tool(
            name="clone_user_access",
            description=(
                "Copy all project memberships and roles from a reference user to one or more target users. "
                "Scans all hub projects, finds the reference user's role in each, then applies "
                "the same roles to the target users. "
                "Set dry_run=true (default) to preview. Note: slow for accounts with many projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "reference_user_email": {
                        "type": "string",
                        "description": "Email of the user whose access profile to copy.",
                    },
                    "target_user_emails": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Emails of users who should receive the same access.",
                    },
                    "dry_run": {"type": "boolean"},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["reference_user_email", "target_user_emails"],
            },
        ),
        Tool(
            name="bulk_assign_company_users",
            description=(
                "Add all (or a filtered subset of) users from a named company to one or more ACC projects. "
                "Looks up company members from the account, then calls the same bulk-assign logic. "
                "Use user_filter to restrict to specific email addresses within the company. "
                "Set dry_run=true (default) to preview."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "company_name": {
                        "type": "string",
                        "description": "Company name (partial match ok).",
                    },
                    "project_names": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "default_role": {
                        "type": ["string", "array"],
                        "items": {"type": "string"},
                        "description": "Role(s) applied to every company member unless overridden. A role name OR role ID; pass a list for multiple roles per user.",
                    },
                    "role_overrides": {
                        "type": "object",
                        "description": "Per-project role map; each value is a role name/ID or a list of them.",
                    },
                    "user_filter": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional: restrict to these emails within the company.",
                    },
                    "dry_run": {"type": "boolean"},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["company_name", "project_names", "default_role"],
            },
        ),
        Tool(
            name="list_account_companies",
            description=(
                "List every company in the hub's company directory (account-level), "
                "with id, name, trade and status. Read-only. Use this to find a "
                "company's id, to check whether a company already exists before "
                "importing, or to see the trades in use. Account-wide — not the "
                "project-scoped `list_project_companies`."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="bulk_add_hub_users",
            description=(
                "Onboard users to the HUB member directory in bulk (account-level), "
                "each with a company and an optional default role. This is the "
                "account-onboarding step that must happen BEFORE a user can be added "
                "to a project — distinct from `bulk_assign_users`, which assigns "
                "already-existing hub members to projects. Idempotent: emails already "
                "in the hub are reported `already_exists` and skipped. `company_name` "
                "is required and resolved to a company id via the account directory "
                "(run `bulk_add_hub_companies` / `list_account_companies` first if the "
                "company does not exist yet). Batches of 50 per API call. "
                "Set dry_run=true (default) to preview. Note: this cannot elevate a "
                "user to account admin."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_emails": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Emails of the users to add to the hub.",
                    },
                    "company_name": {
                        "type": "string",
                        "description": "Company to assign to every new user (required; resolved to a company id via the account directory).",
                    },
                    "default_role": {
                        "type": "string",
                        "description": "Optional default role string applied to every new user.",
                    },
                    "names": {
                        "type": "object",
                        "description": "Optional map of email -> {\"first_name\": ..., \"last_name\": ...} to set display names.",
                    },
                    "dry_run": {"type": "boolean"},
                    "response_detail": {
                        "type": "string",
                        "enum": ["summary", "changes", "full"],
                        "description": "Output verbosity. 'changes' (default) returns the summary plus only rows that were added or errored (drops already_exists no-ops). 'full' echoes every row. 'summary' omits results but keeps a failures array. Counts are accurate regardless.",
                    },
                    "max_concurrency": {"type": "integer", "description": "Max import batches in flight at once (default 8)."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["user_emails", "company_name"],
            },
        ),
        Tool(
            name="bulk_add_hub_companies",
            description=(
                "Import partner companies into the hub's company directory in bulk "
                "(account-level). Idempotent: a company whose name already exists is "
                "reported `already_exists` and skipped. Each company needs a `name` "
                "and a `trade`; optional address/contact fields are passed through. "
                "Batches of 50 per API call. Set dry_run=true (default) to preview."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "companies": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "trade": {"type": "string"},
                                "address_line_1": {"type": "string"},
                                "address_line_2": {"type": "string"},
                                "city": {"type": "string"},
                                "state_or_province": {"type": "string"},
                                "postal_code": {"type": "string"},
                                "country": {"type": "string"},
                                "phone": {"type": "string"},
                                "website_url": {"type": "string"},
                                "description": {"type": "string"},
                                "erp_id": {"type": "string"},
                                "tax_id": {"type": "string"},
                            },
                            "required": ["name", "trade"],
                        },
                        "description": "Companies to import. Each requires name + trade.",
                    },
                    "dry_run": {"type": "boolean"},
                    "response_detail": {
                        "type": "string",
                        "enum": ["summary", "changes", "full"],
                        "description": "Output verbosity. 'changes' (default) returns the summary plus only rows that were added or errored (drops already_exists no-ops). 'full' echoes every row. 'summary' omits results but keeps a failures array. Counts are accurate regardless.",
                    },
                    "max_concurrency": {"type": "integer", "description": "Max import batches in flight at once (default 8)."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["companies"],
            },
        ),
        Tool(
            name="deactivate_hub_users",
            description=(
                "Offboard users from the hub by setting their account status to "
                "inactive (account-level). The HQ API has no hard delete, so this is "
                "the soft-offboard path. Idempotent-ish: an email not found in the hub "
                "is reported `not_found`. Set dry_run=true (default) to preview."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "user_emails": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Emails of the hub users to deactivate.",
                    },
                    "dry_run": {"type": "boolean"},
                    "response_detail": {
                        "type": "string",
                        "enum": ["summary", "changes", "full"],
                        "description": "Output verbosity. 'changes' (default) returns the summary plus only rows that were deactivated or errored. 'full' echoes every row. 'summary' omits results but keeps a failures array.",
                    },
                    "max_concurrency": {"type": "integer", "description": "Max PATCHes in flight at once (default 8)."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["user_emails"],
            },
        ),
        Tool(
            name="deactivate_hub_companies",
            description=(
                "Deactivate companies in the hub's company directory by setting their "
                "status to inactive (account-level). Soft-offboard path (no hard "
                "delete). A company name not found is reported `not_found`. "
                "Set dry_run=true (default) to preview."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "company_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Names of the companies to deactivate.",
                    },
                    "dry_run": {"type": "boolean"},
                    "response_detail": {
                        "type": "string",
                        "enum": ["summary", "changes", "full"],
                        "description": "Output verbosity. 'changes' (default) returns the summary plus only rows that were deactivated or errored. 'full' echoes every row. 'summary' omits results but keeps a failures array.",
                    },
                    "max_concurrency": {"type": "integer", "description": "Max PATCHes in flight at once (default 8)."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["company_names"],
            },
        ),
        Tool(
            name="bulk_list_folder_contents",
            description=(
                "Audit engine (read-only): list the immediate contents of many folders in one call. "
                "Either pass an explicit `folders` list (slash-separated paths and/or raw folder URNs), "
                "OR pass `children_of` to list the contents of EVERY immediate subfolder of that folder "
                "(e.g. audit all building folders under 'Project Files' in a single call). "
                "Returns each folder's subfolders (name + id) and files, so an orchestrator can diff "
                "against a desired template without extra lookups. No dry_run (read-only)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folders": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Explicit folders to list (slash-separated paths or raw folder URNs). Use this OR children_of.",
                    },
                    "children_of": {
                        "type": "string",
                        "description": "List the contents of every immediate subfolder of this folder (path or URN). Use this OR folders.",
                    },
                    "include_regex": {
                        "type": "string",
                        "description": "With children_of: only audit subfolders whose display name matches this regex (e.g. '^B-B-').",
                    },
                    "exclude": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Subfolder display names to skip (exact, case-insensitive).",
                    },
                    "include_files": {
                        "type": "boolean",
                        "description": "If true (default), return each folder's files; if false, return only subfolders + file_count.",
                    },
                    "fields": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["files", "subfolders"]},
                        "description": "Restrict each folder row to these sections (default: both). When provided, file entries are returned lean (id + name only, dropping last_modified/created_by) — ideal when you only need URNs to feed into a move.",
                    },
                    "include_naming_standard": {
                        "type": "boolean",
                        "description": "If true, each subfolder row also carries its assigned naming convention as `naming_standard_ids` (empty list = none). Free — the data is already in the listing — so you get folder contents and naming conventions in one pass instead of also calling audit_folder_naming_standards. Default false.",
                    },
                    "response_detail": {
                        "type": "string",
                        "enum": ["summary", "changes", "full"],
                        "description": "Output verbosity. 'changes' (default) returns the summary plus only folders that have files or subfolders (empties dropped). 'full' echoes every folder. 'summary' returns only the counts (the always-present 'errors' array still surfaces any folder that failed to list). Counts are accurate regardless.",
                    },
                    "max_concurrency": {"type": "integer", "description": "Max folders listed in parallel (default 8)."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="audit_folder_naming_standards",
            description=(
                "Read-only audit: walk a folder subtree and report which naming "
                "convention (naming standard) each folder enforces, and which have "
                "none. Reads each folder's assigned standard from its parent's "
                "listing — no per-folder lookup. Pass `folder` (slash-separated path "
                "or raw folder URN) to audit that folder and everything beneath it; "
                "omit it to audit every top-level folder of the project. The summary "
                "groups folders by standard id (`by_standard`) and counts the gaps; "
                "the folders WITHOUT any standard are the noteworthy rows. No dry_run "
                "(read-only). NOTE: a folder's assigned standard governs file naming "
                "in that folder — this does not check whether existing files comply."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folder": {
                        "type": "string",
                        "description": "Folder to audit (slash-separated path or raw folder URN), including its whole subtree. Omit to audit every top-level folder of the project.",
                    },
                    "max_depth": {
                        "type": "integer",
                        "description": "How many levels below the start folder(s) to descend (default 25 — effectively the whole tree). 0 audits only the start folder(s) themselves.",
                    },
                    "response_detail": {
                        "type": "string",
                        "enum": ["summary", "changes", "full"],
                        "description": "Output verbosity. 'changes' (default) returns the summary plus only folders that have NO naming standard (the gaps to fix). 'full' echoes every folder with its standard id(s). 'summary' omits the per-folder rows but still surfaces the no-standard folders via a 'failures' array. The 'summary.by_standard' counts are accurate regardless.",
                    },
                    "max_concurrency": {"type": "integer", "description": "Max folder listings in flight at once (default 8)."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="bulk_create_folders",
            description=(
                "Idempotent batch folder create. Each item is {parent, name} where parent is a "
                "slash-separated path or a raw folder URN. With skip_if_exists=true (default), a child "
                "folder whose name already exists under its parent is reported as 'exists' and never "
                "duplicated — so re-running a partially-completed batch converges cleanly. "
                "Set dry_run=true (default) to preview ('would_create' / 'would_exist')."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "parent": {"type": "string", "description": "Parent folder path or URN."},
                                "name": {"type": "string", "description": "Name for the new child folder."},
                            },
                            "required": ["parent", "name"],
                        },
                        "description": "Folders to create.",
                    },
                    "skip_if_exists": {"type": "boolean", "description": "If true (default), never create a duplicate same-named child."},
                    "dry_run": {"type": "boolean", "description": "If true (default), preview without making changes."},
                    "continue_on_error": {"type": "boolean", "description": "If true (default), one failing item never aborts the batch."},
                    "max_concurrency": {"type": "integer", "description": "Max creates in parallel (default 8)."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["items"],
            },
        ),
        Tool(
            name="bulk_delete_folders",
            description=(
                "File-safe batch soft-delete (hide) of many folders. Each target is a slash-separated "
                "path or a raw folder URN. Identical safety to the single delete_folder: a folder with "
                "any file anywhere in its subtree is NEVER deleted — it is reported as 'skipped_has_files' "
                "with file_count + sample_files (these are the 'stuck files', typically cloud-workshared "
                "Revit models, for a human to move). Empty folders are soft-deleted (admin-reversible). "
                "Set dry_run=true (default) to preview ('would_delete')."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "folders": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Folders to soft-delete (slash-separated paths or raw folder URNs).",
                    },
                    "dry_run": {"type": "boolean", "description": "If true (default), preview without making changes."},
                    "continue_on_error": {"type": "boolean", "description": "If true (default), one failing item never aborts the batch."},
                    "response_detail": {
                        "type": "string",
                        "enum": ["summary", "changes", "full"],
                        "description": "Output verbosity. 'changes' (default) returns the summary plus only the rows needing attention (skipped_has_files + errors; the deleted/would_delete/not_found no-ops are dropped). 'full' echoes every row. 'summary' returns only the counts, but failures (skipped_has_files + errors) are still surfaced via a 'failures' array. Counts are accurate regardless.",
                    },
                    "max_concurrency": {"type": "integer", "description": "Max folders processed in parallel (default 8)."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["folders"],
            },
        ),
        Tool(
            name="bulk_move_files",
            description=(
                "Batch-move many files into new folders (changes each file's parent; no re-upload, "
                "version history preserved). Each item gives a destination plus EITHER a raw `item_id` "
                "(e.g. a file id from bulk_list_folder_contents) OR a `source` folder + `name` to look it "
                "up by. Idempotent: a file already in its destination is reported 'already_there'. "
                "Cloud-workshared Revit models (C4RModel) return 403 and are reported 'skipped_unmovable' "
                "(move them in the Revit/ACC UI). Set dry_run=true (default) to preview ('would_move')."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "item_id": {"type": "string", "description": "Raw file (item) URN. Use this OR source+name."},
                                "source": {"type": "string", "description": "Folder (path or URN) currently containing the file. Use with name."},
                                "name": {"type": "string", "description": "File display name within source (exact, case-insensitive)."},
                                "destination": {"type": "string", "description": "Target folder (path or URN)."},
                            },
                            "required": ["destination"],
                        },
                        "description": "Files to move.",
                    },
                    "dry_run": {"type": "boolean", "description": "If true (default), preview without making changes."},
                    "continue_on_error": {"type": "boolean", "description": "If true (default), one failing item never aborts the batch."},
                    "response_detail": {
                        "type": "string",
                        "enum": ["summary", "changes", "full"],
                        "description": "Output verbosity. 'changes' (default) returns the summary plus only the rows needing attention (errors + skipped_unmovable + not_found; the moved/would_move/already_there no-ops are dropped). 'full' echoes every row. 'summary' returns only the counts, but failures (errors + skipped_unmovable + not_found) are still surfaced via a 'failures' array. Counts are accurate regardless.",
                    },
                    "max_concurrency": {"type": "integer", "description": "Max moves in parallel (default 8)."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["items"],
            },
        ),
        Tool(
            name="bulk_move_folders",
            description=(
                "Batch-move many folders (with all their contents) under new parent folders by changing "
                "each folder's parent. Each item gives a `folder` to move (path or URN) and a `destination` "
                "parent (path or URN). Idempotent: a folder already directly under its destination is "
                "reported 'already_there'. Set dry_run=true (default) to preview ('would_move')."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "folder": {"type": "string", "description": "Folder to move (path or URN)."},
                                "destination": {"type": "string", "description": "Target parent folder (path or URN)."},
                            },
                            "required": ["folder", "destination"],
                        },
                        "description": "Folders to move.",
                    },
                    "dry_run": {"type": "boolean", "description": "If true (default), preview without making changes."},
                    "continue_on_error": {"type": "boolean", "description": "If true (default), one failing item never aborts the batch."},
                    "response_detail": {
                        "type": "string",
                        "enum": ["summary", "changes", "full"],
                        "description": "Output verbosity. 'changes' (default) returns the summary plus only the rows needing attention (errors + not_found; the moved/would_move/already_there no-ops are dropped). 'full' echoes every row. 'summary' returns only the counts, but failures (errors + not_found) are still surfaced via a 'failures' array. Counts are accurate regardless.",
                    },
                    "max_concurrency": {"type": "integer", "description": "Max moves in parallel (default 8)."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region. Defaults to EMEA."},
                },
                "required": ["items"],
            },
        ),
        Tool(
            name="list_issues",
            description=(
                "List issues in an ACC project (Issues module). Returns file-related "
                "(pushpin) and general issues with their comments/attachments metadata; "
                "sheet-related issues from the Forma Build Sheets tool are not returned. "
                "Auto-paginates all matches. Issue objects are large — narrow with the "
                "filters below and/or pass `fields` to slim each row. Type/subtype come "
                "back as UUIDs; use list_issue_types to decode them. Not compatible with "
                "BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "status": {"type": "string", "description": "Filter by status (comma-separate multiple). Values: draft, open, pending, in_progress, completed, in_review, not_approved, in_dispute, closed."},
                    "search": {"type": "string", "description": "Free-text search over issue title and display id."},
                    "display_id": {"type": "string", "description": "Filter by the user-friendly numeric display id (comma-separate multiple)."},
                    "assigned_to": {"type": "string", "description": "Filter by current assignee Autodesk ID (comma-separate multiple)."},
                    "created_by": {"type": "string", "description": "Filter by the Autodesk ID of the issue creator (comma-separate multiple)."},
                    "due_date": {"type": "string", "description": "Filter by due date. YYYY-MM-DD, a range 'YYYY-MM-DD..YYYY-MM-DD', or an open-ended range."},
                    "issue_type_id": {"type": "string", "description": "Filter by issue type (category) UUID (comma-separate multiple)."},
                    "issue_subtype_id": {"type": "string", "description": "Filter by issue subtype (type) UUID (comma-separate multiple)."},
                    "linked_document_urn": {"type": "string", "description": "Retrieve pushpin issues linked to the given file item IDs (3D model or PDF lineage URNs; comma-separate multiple)."},
                    "deleted": {"type": "boolean", "description": "If true, return only deleted issues; if false (default on the API), only undeleted. Requires elevated permissions to see others' deleted issues."},
                    "sort_by": {"type": "string", "description": "Sort fields, comma-separated; prefix a field with '-' for descending (e.g. 'status,-displayId')."},
                    "fields": {"type": "string", "description": "Comma-separated fields to return per issue (slims the payload). id, title, status, issueTypeId are always included."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="create_issue",
            description=(
                "Create an issue in an ACC project. Posts immediately (no dry_run). "
                "`issue_subtype_id` and `status` are required — get a valid "
                "`issue_subtype_id` from list_issue_types (the API's 'subtype' = the "
                "product's 'Type'). Assignee/watcher/root-cause/location IDs are NOT "
                "discoverable via this API; per Autodesk, extract them with the Data "
                "Connector. Custom fields come from list_issue_attribute_definitions. "
                "Not compatible with BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "title": {"type": "string", "description": "Issue title (max 100 chars)."},
                    "issue_subtype_id": {"type": "string", "description": "UUID of the issue subtype (the product's 'Type') — from list_issue_types."},
                    "status": {"type": "string", "description": "Initial status. Values: draft, open, pending, in_progress, completed, in_review, not_approved, in_dispute, closed."},
                    "description": {"type": "string", "description": "Issue description (max 1000 chars)."},
                    "assigned_to": {"type": "string", "description": "Autodesk ID of the assignee (member/company/role). Requires assigned_to_type."},
                    "assigned_to_type": {"type": "string", "description": "Assignee type: user, company, or role. Requires assigned_to."},
                    "due_date": {"type": "string", "description": "Due date, ISO8601 (YYYY-MM-DD)."},
                    "start_date": {"type": "string", "description": "Start date, ISO8601 (YYYY-MM-DD)."},
                    "location_id": {"type": "string", "description": "LBS location UUID."},
                    "location_details": {"type": "string", "description": "Free-text location (max 250 chars)."},
                    "root_cause_id": {"type": "string", "description": "Root-cause type UUID."},
                    "published": {"type": "boolean", "description": "Publish the issue (default false = unpublished draft)."},
                    "watchers": {"type": "array", "items": {"type": "string"}, "description": "Autodesk IDs of members to add as watchers."},
                    "custom_attributes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "attributeDefinitionId": {"type": "string", "description": "Custom-attribute UUID (from list_issue_attribute_definitions)."},
                                "value": {"description": "Value: string, number, or null."},
                            },
                            "required": ["attributeDefinitionId", "value"],
                        },
                        "description": "Custom field values to set on the issue.",
                    },
                    "gps_coordinates": {
                        "type": "object",
                        "properties": {
                            "latitude": {"type": "number"},
                            "longitude": {"type": "number"},
                        },
                        "description": "Optional GPS location of the issue.",
                    },
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": ["title", "issue_subtype_id", "status"],
            },
        ),
        Tool(
            name="list_issue_types",
            description=(
                "List an ACC project's issue categories (API 'type') and, by default, "
                "their types (API 'subtype') with the 3-char pushpin code. Use this to "
                "find a valid issue_subtype_id for create_issue and to decode the "
                "type/subtype UUIDs returned by list_issues. Does not return deleted "
                "items. Not compatible with BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "include_subtypes": {"type": "boolean", "description": "Include each category's types (subtypes). Default true."},
                    "is_active": {"type": "boolean", "description": "If set, filter to active (true) or inactive (false) categories only. Default: both."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="list_issue_attribute_definitions",
            description=(
                "List an ACC project's issue custom fields (custom attributes): id, "
                "title, description, dataType (list/text/paragraph/numeric), and — for "
                "list-type fields — the dropdown options with their ids. Use to "
                "interpret and populate the customAttributes on issues. Not compatible "
                "with BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "data_type": {"type": "string", "description": "Filter by data type (comma-separate multiple). Values: list, text, paragraph, numeric."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="list_issue_attribute_mappings",
            description=(
                "List which issue custom fields are assigned to which issue categories "
                "(mappedItemType 'issueType') and types ('issueSubtype'). By default "
                "returns only directly-assigned mappings, not inherited ones. Pair with "
                "list_issue_attribute_definitions to know each field's shape. Not "
                "compatible with BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "attribute_definition_id": {"type": "string", "description": "Filter by custom-attribute definition UUID (comma-separate multiple)."},
                    "mapped_item_id": {"type": "string", "description": "Filter by mapped item UUID — a project, type, or subtype (comma-separate multiple)."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="get_issue",
            description=(
                "Get a single issue by its UUID (`issue_id`) or its friendly number "
                "(`display_id`, e.g. 191). Returns the full issue object. Not "
                "compatible with BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "issue_id": {"type": "string", "description": "The issue UUID (preferred). Provide this or display_id."},
                    "display_id": {"type": "integer", "description": "The friendly issue number (e.g. 191). Resolved to the UUID via one lookup. Provide this or issue_id."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="update_issue",
            description=(
                "Update an existing issue (edit fields, change status, reassign). "
                "Identify it by `issue_id` (UUID) or `display_id`. Posts immediately. "
                "Only the fields you supply are changed. Check an issue's "
                "permittedStatuses/permittedAttributes (via get_issue) if a change is "
                "rejected. Updating a deleted issue is not allowed. Not compatible with "
                "BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "issue_id": {"type": "string", "description": "The issue UUID (preferred). Provide this or display_id."},
                    "display_id": {"type": "integer", "description": "The friendly issue number (e.g. 191). Provide this or issue_id."},
                    "title": {"type": "string", "description": "New title (max 100 chars)."},
                    "description": {"type": "string", "description": "New description (max 1000 chars)."},
                    "issue_subtype_id": {"type": "string", "description": "New issue subtype (the product's 'Type') UUID — from list_issue_types."},
                    "status": {"type": "string", "description": "New status. Values: draft, open, pending, in_progress, completed, in_review, not_approved, in_dispute, closed."},
                    "assigned_to": {"type": "string", "description": "Autodesk ID of the assignee (member/company/role). Requires assigned_to_type."},
                    "assigned_to_type": {"type": "string", "description": "Assignee type: user, company, or role. Requires assigned_to."},
                    "due_date": {"type": "string", "description": "Due date, ISO8601 (YYYY-MM-DD)."},
                    "start_date": {"type": "string", "description": "Start date, ISO8601 (YYYY-MM-DD)."},
                    "location_id": {"type": "string", "description": "LBS location UUID."},
                    "location_details": {"type": "string", "description": "Free-text location (max 250 chars)."},
                    "root_cause_id": {"type": "string", "description": "Root-cause type UUID."},
                    "published": {"type": "boolean", "description": "Publish (true) or unpublish (false) the issue."},
                    "watchers": {"type": "array", "items": {"type": "string"}, "description": "Autodesk IDs of members to set as watchers."},
                    "custom_attributes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "attributeDefinitionId": {"type": "string", "description": "Custom-attribute UUID (from list_issue_attribute_definitions)."},
                                "value": {"description": "Value: string, number, or null."},
                            },
                            "required": ["attributeDefinitionId", "value"],
                        },
                        "description": "Custom field values to set on the issue.",
                    },
                    "gps_coordinates": {
                        "type": "object",
                        "properties": {
                            "latitude": {"type": "number"},
                            "longitude": {"type": "number"},
                        },
                        "description": "GPS location of the issue.",
                    },
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="list_workflows",
            description=(
                "List approval workflows (ACC Reviews module) in a project. Each "
                "workflow defines the steps, reviewers/approvers, durations, approval "
                "statuses, and post-review copy/attribute actions used when creating "
                "file reviews. Auto-paginates all matches. By default the API returns "
                "only ACTIVE workflows — pass status=INACTIVE for disabled ones. Not "
                "compatible with BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "status": {"type": "string", "description": "Filter by status: ACTIVE (default) or INACTIVE. Cannot be combined with initiator."},
                    "initiator": {"type": "boolean", "description": "If true, return only workflows initiated by the current user (ignored for project admins). Cannot be combined with status."},
                    "sort": {"type": "string", "description": "Sort field: name, status, or updatedAt; append ' desc' for descending (e.g. 'name desc')."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="get_workflow",
            description=(
                "Get a single approval workflow by its UUID (`workflow_id`) or by its "
                "`name` (one lookup among the project's ACTIVE workflows). Returns the "
                "full workflow object including every step's resolved candidates "
                "(users/roles/companies with their Autodesk IDs). Not compatible with "
                "BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "workflow_id": {"type": "string", "description": "The workflow UUID (preferred). Provide this or name."},
                    "name": {"type": "string", "description": "The workflow name (exact, case-insensitive). Resolved to the UUID via one list call. Provide this or workflow_id."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="create_workflow",
            description=(
                "Create an approval workflow in an ACC project. Posts immediately (no "
                "dry_run — use bulk_create_workflows for a previewable batch). Reviewers "
                "are given as friendly names/emails/role names/company names per step "
                "(reviewer_users / reviewer_roles / reviewer_companies) and resolved to "
                "Autodesk IDs automatically; raw autodeskId values also pass through. A "
                "name collision returns a 409. Not compatible with BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "name": {"type": "string", "description": "Workflow name — must be unique within the project (max 255)."},
                    "description": {"type": "string", "description": "Workflow description (max 4096)."},
                    "notes": {"type": "string", "description": "Custom note shown to all reviewers during the review (max 4096)."},
                    "initiator_edit_permissions": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["REVIEWER_ASSIGNMENTS_AND_DURATION", "APPROVERS"]},
                        "description": "Extra edit permissions granted to the review initiator in the UI. Omit/empty = none.",
                    },
                    "additional_approval_status_options": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string", "description": "Display name, unique across all statuses (max 255)."},
                                "value": {"type": "string", "enum": ["APPROVED", "REJECTED"], "description": "Underlying outcome the custom status maps to."},
                            },
                            "required": ["label", "value"],
                        },
                        "description": "Custom approval statuses added on top of the built-in APPROVED/REJECTED (up to 50).",
                    },
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "description": "Step name (max 255)."},
                                "type": {"type": "string", "enum": ["INITIATOR", "REVIEWER", "APPROVER"], "description": "INITIATOR (first, launches review), REVIEWER (intermediate), or APPROVER (final decision)."},
                                "duration": {"type": "integer", "description": "Days allowed for the step (1–99). REVIEWER/APPROVER only."},
                                "due_date_type": {"type": "string", "enum": ["CALENDAR_DAY", "WORKDAY"], "description": "How the due date is counted (REVIEWER/APPROVER only). Defaults to CALENDAR_DAY — the API requires this field on those steps, so the tool fills it in when omitted."},
                                "group_review": {
                                    "type": "object",
                                    "properties": {
                                        "enabled": {"type": "boolean", "description": "Allow multiple reviewers on this step."},
                                        "type": {"type": "string", "enum": ["ALL", "MINIMUM"], "description": "ALL reviewers must respond, or a MINIMUM number."},
                                        "min": {"type": "integer", "description": "Minimum responders when type=MINIMUM (1–30)."},
                                    },
                                    "description": "Group-review rule. REVIEWER steps only.",
                                },
                                "reviewer_users": {"type": "array", "items": {"type": "string"}, "description": "Reviewers/approvers by user name or email (resolved to Autodesk IDs via project members). Raw autodeskId also accepted."},
                                "reviewer_roles": {"type": "array", "items": {"type": "string"}, "description": "Reviewers/approvers by role name. Resolved to the Reviews numeric autodeskId from: any member holding the role, a workflow already using it, or the role_id_cache.json 'roles_name_to_oxygen_id' map. Only a genuinely empty role (no member, no workflow, not cached) needs the raw numeric autodeskId (see get_workflow)."},
                                "reviewer_companies": {"type": "array", "items": {"type": "string"}, "description": "Reviewers/approvers by company name. Resolved from any member's company, a workflow already using it, or the cache — otherwise pass the raw autodeskId."},
                                "candidates": {"type": "object", "description": "Advanced: a pre-built candidates object ({users/roles/companies:[{autodeskId}]}). Used only if no reviewer_* keys are given."},
                            },
                            "required": ["name", "type"],
                        },
                        "description": "Ordered workflow steps. Steps run in the order given.",
                    },
                    "copy_files_options": {
                        "type": "object",
                        "properties": {
                            "enabled": {"type": "boolean", "description": "Copy approved files to a target folder when the review completes."},
                            "allowOverride": {"type": "boolean", "description": "Let the initiator change the target folder."},
                            "condition": {"type": "string", "enum": ["ANY", "ALL"], "description": "Copy when ANY or ALL files are approved."},
                            "folderUrn": {"type": "string", "description": "Target folder URN for approved copies."},
                            "includeMarkups": {"type": "boolean", "description": "Include published markups on copied files."},
                            "disableOverrideMarkupSetting": {"type": "boolean", "description": "Lock the markup setting during review setup."},
                        },
                        "description": "Post-review copy-approved-files action. Defaults to {enabled:false} when omitted.",
                    },
                    "attached_attributes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "integer", "description": "Custom attribute id to apply after completion."},
                                "required": {"type": "boolean", "description": "Whether the approver must supply a value."},
                            },
                            "required": ["id"],
                        },
                        "description": "Custom attributes applied to approved files (Update Attributes action).",
                    },
                    "update_attributes_options": {
                        "type": "object",
                        "properties": {
                            "enableAttachedAttributes": {"type": "boolean"},
                            "updateSourceAndCopiedFiles": {"type": "boolean"},
                            "allowApproverToUpdateRejectedFiles": {"type": "boolean"},
                        },
                        "description": "Controls how the attached_attributes are applied. Requires a copy action.",
                    },
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": ["name", "steps"],
            },
        ),
        Tool(
            name="bulk_create_workflows",
            description=(
                "Create many approval workflows in one project from a list of specs — "
                "purpose-built for pushing an Excel template of workflows into ACC. Each "
                "item has the same shape as create_workflow (minus the project). "
                "Reviewer names/emails/roles/companies are resolved to Autodesk IDs once "
                "up front and reused across all rows. Defaults to dry_run=true "
                "('would_create'); a live run writes a timestamped audit CSV. A name "
                "collision is reported per-row as 'already_exists' (409). Not compatible "
                "with BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "workflows": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "description": "Workflow name (unique within the project)."},
                                "description": {"type": "string"},
                                "notes": {"type": "string"},
                                "initiator_edit_permissions": {"type": "array", "items": {"type": "string"}},
                                "additional_approval_status_options": {"type": "array", "items": {"type": "object"}},
                                "steps": {"type": "array", "items": {"type": "object"}, "description": "Same step shape as create_workflow (name, type, duration, due_date_type, group_review, reviewer_users/roles/companies)."},
                                "copy_files_options": {"type": "object"},
                                "attached_attributes": {"type": "array", "items": {"type": "object"}},
                                "update_attributes_options": {"type": "object"},
                            },
                            "required": ["name", "steps"],
                        },
                        "description": "The workflows to create.",
                    },
                    "dry_run": {"type": "boolean", "description": "If true (default), preview ('would_create') without posting."},
                    "continue_on_error": {"type": "boolean", "description": "If true (default), one failing row never aborts the batch."},
                    "max_concurrency": {"type": "integer", "description": "Max workflow POSTs in parallel (default 8)."},
                    "response_detail": {
                        "type": "string",
                        "enum": ["summary", "changes", "full"],
                        "description": "Output verbosity. 'changes' (default) returns summary plus only the rows needing attention (errors + already_exists). 'full' echoes every row. 'summary' omits results but still surfaces a 'failures' array. Counts are accurate regardless.",
                    },
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": ["workflows"],
            },
        ),
        Tool(
            name="list_reviews",
            description=(
                "List file reviews (ACC Reviews module — the review *instances* started "
                "from an approval workflow) in a project. Each row has id, sequenceId (the "
                "number shown in the UI), name, status (OPEN/CLOSED/VOID/FAILED), initiator, "
                "current step + due date, workflowId, approver, archive info and "
                "nextActionBy (claimers + candidate users/roles/companies). Auto-paginates "
                "all matches. Archived reviews are excluded unless archived=true. Use "
                "get_review for a review's progress, files/versions and workflow. Not "
                "compatible with BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "workflow_id": {"type": "string", "description": "Only reviews created from this approval workflow (UUID)."},
                    "workflow_name": {"type": "string", "description": "Only reviews created from the workflow with this exact name (case-insensitive) — resolved to workflow_id via one list call."},
                    "status": {"type": "string", "enum": ["OPEN", "CLOSED", "VOID", "FAILED"], "description": "Filter by review status. FAILED reviews are only visible to project admins."},
                    "name": {"type": "string", "description": "Review name contains this text (case-insensitive)."},
                    "sequence_id": {"type": "integer", "description": "Review sequence ID — partial match on the API side (11 matches 113 and 211)."},
                    "current_step_due_date": {"type": "string", "description": "Current step due date range. Date range 'start..end', both ISO 8601 (e.g. '2026-06-01..2026-06-30')."},
                    "created_at": {"type": "string", "description": "Creation date range. Date range 'start..end', both ISO 8601 (e.g. '2026-06-01..2026-06-30')."},
                    "updated_at": {"type": "string", "description": "Last-updated date range. Date range 'start..end', both ISO 8601 (e.g. '2026-06-01..2026-06-30')."},
                    "finished_at": {"type": "string", "description": "Finished date range. Date range 'start..end', both ISO 8601 (e.g. '2026-06-01..2026-06-30')."},
                    "next_action_by_user": {"type": "string", "description": "Autodesk ID of a user responsible for the next action (incl. via their role/company). Get it from list_project_members' autodesk_id."},
                    "next_action_by_role": {"type": "string", "description": "Reviews numeric autodeskId of a role responsible for the next action (= the role's roleGroupId; see get_workflow candidates)."},
                    "next_action_by_company": {"type": "string", "description": "Reviews numeric autodeskId of a company responsible for the next action."},
                    "archived": {"type": "boolean", "description": "true → only archived reviews; false → only active. Omit for active only (API default)."},
                    "archived_by": {"type": "string", "description": "Autodesk ID of the user who archived the review (requires archived=true)."},
                    "archived_at": {"type": "string", "description": "Archive date range (requires archived=true). Date range 'start..end', both ISO 8601 (e.g. '2026-06-01..2026-06-30')."},
                    "approved_by": {"type": "array", "items": {"type": "string"}, "description": "Autodesk IDs (≤10) of the user who submitted the final step."},
                    "approved_at": {"type": "string", "description": "Final-approval date range. Date range 'start..end', both ISO 8601 (e.g. '2026-06-01..2026-06-30')."},
                    "sort": {"type": "string", "description": "One of name, status, sequenceId, currentStepDueDate, createdAt, finishedAt; append ' desc' for descending (e.g. 'createdAt desc')."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="get_review",
            description=(
                "Get one file review by its UUID (`review_id`) or the number shown in the "
                "Reviews UI (`sequence_id`). Returns the review summary (status, current "
                "step, due date, initiator, approver, nextActionBy). Optional `include` "
                "adds: 'progress' (per-step state of the current round — claimed/"
                "submitted/void, who acted, when, notes; newest first), 'versions' (the "
                "files in the latest round with their approval status, pending review "
                "name, custom attributes and copied-version URN), and 'workflow' (the "
                "exact workflow snapshot the review was created with). Not compatible "
                "with BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "review_id": {"type": "string", "description": "The review UUID (preferred). Provide this or sequence_id."},
                    "sequence_id": {"type": "integer", "description": "The review number shown in the Reviews UI — resolved to the UUID via one list call (archived reviews included). Provide this or review_id."},
                    "include": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["progress", "versions", "workflow"]},
                        "description": "Extra sections to fetch alongside the review. Omit for the summary only.",
                    },
                    "approve_status": {"type": "array", "items": {"type": "string"}, "description": "With include 'versions': only files whose approval status *label* (as defined in the workflow, e.g. 'Approved with comments') is one of these."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": [],
            },
        ),
        Tool(
            name="create_review",
            description=(
                "Start a file review in an ACC project from an existing approval "
                "workflow (by workflow_id or workflow_name). Files are given as raw "
                "version URNs (file_versions) and/or as {folder_path, file_name} pairs "
                "(files), which resolve to each file's latest version. Posts immediately "
                "and notifies the workflow's reviewers — pass dry_run=true to preview the "
                "resolved request body first. Optional overrides for this review only: "
                "step_reviewers replaces a step's default reviewers (step by id or name, "
                "reviewers by name/email/role/company, resolved like create_workflow) and "
                "copy_to_folder sets where approved files are copied. Not compatible "
                "with BIM 360 projects."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name (partial ok), ID (b.xxx or bare UUID), or full ACC URL — preferred over project_name; pins the exact hub."},
                    "project_name": {"type": "string", "description": "Alias of 'project' (name only). Kept for backward compatibility."},
                    "name": {"type": "string", "description": "Review name (max 255)."},
                    "workflow_id": {"type": "string", "description": "Approval workflow UUID (see list_workflows). Provide this or workflow_name."},
                    "workflow_name": {"type": "string", "description": "Approval workflow name (exact, case-insensitive) — resolved via one list call. Provide this or workflow_id."},
                    "notes": {"type": "string", "description": "Review description shown in the UI (max 4096)."},
                    "file_versions": {"type": "array", "items": {"type": "string"}, "description": "File version URNs (e.g. 'urn:adsk.wipemea.fs.file:vf.xxx?version=2') to review."},
                    "files": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "folder_path": {"type": "string", "description": "Folder path from the project root, e.g. 'Project Files/Design'."},
                                "file_name": {"type": "string", "description": "File display name in that folder (case-insensitive exact match)."},
                            },
                            "required": ["folder_path", "file_name"],
                        },
                        "description": "Files to review by location — each resolves to its latest version. Combined with file_versions (≤1000 total).",
                    },
                    "step_reviewers": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "step_id": {"type": "string", "description": "Workflow step ID (see get_workflow). Provide this or step_name."},
                                "step_name": {"type": "string", "description": "Workflow step name as shown in the UI (case-insensitive) — resolved via one get_workflow call."},
                                "reviewer_users": {"type": "array", "items": {"type": "string"}, "description": "Users by name or email (raw autodeskId also accepted)."},
                                "reviewer_roles": {"type": "array", "items": {"type": "string"}, "description": "Roles by name (resolved like create_workflow) or raw numeric autodeskId."},
                                "reviewer_companies": {"type": "array", "items": {"type": "string"}, "description": "Companies by name or raw autodeskId."},
                            },
                        },
                        "description": "Replace the workflow's default reviewers/approvers for specific steps of this review. Steps not listed keep the workflow defaults. Each entry needs at least one reviewer.",
                    },
                    "copy_to_folder": {"type": "string", "description": "Folder path (e.g. 'Project Files/Approved') or folder URN to copy approved files to when the review completes — overrides the workflow's target folder (sets workflowOptions.copyFilesOptions.folderUrn)."},
                    "workflow_options": {"type": "object", "description": "Advanced: a raw workflowOptions object ({copyFilesOptions:{folderUrn}, steps:[{id, candidates:{users/roles/companies:[{autodeskId}]}}]}) used as the base; step_reviewers and copy_to_folder are applied on top."},
                    "dry_run": {"type": "boolean", "description": "If true, return the resolved request body without posting. Default false."},
                    "hub_name": {"type": "string", "description": "Hub display name (partial match ok, e.g. 'My Company - EU Hub'). Use when multiple hubs share the same region."},
                    "region": {"type": "string", "description": "Hub region for name resolution. Defaults to EMEA."},
                },
                "required": ["name"],
            },
        ),
    ] + _BUILD_TOOLS


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

def _quota_error_result(message: str, retry_after: "int | None") -> CallToolResult:
    """Build a tool result for a 429: readable JSON content AND `isError=True`, so
    the calling agent both sees it's a failure and can read why / when to retry."""
    return CallToolResult(
        isError=True,
        content=[TextContent(type="text", text=json.dumps({
            "error": "quota_exceeded",
            "status": 429,
            "message": message,
            "retry_after_seconds": retry_after,
        }, indent=2))],
    )


# ---------------------------------------------------------------------------
# Argument hardening: IDs that get interpolated into API URL paths
# ---------------------------------------------------------------------------
# Tool arguments come from the LLM, which may be steered by content it read (a file
# name, an issue description). An ID like `x/../../hq/v1/accounts/...` dropped into
# an f-string URL would reach a *different* APS endpoint with the same bearer token.
# Every argument that ends up in a URL path is therefore checked against a strict
# charset before any request is made. Real APS ids (UUIDs, `b.`-prefixed ids,
# `urn:adsk...` URNs) only ever use these characters.

class UnsafeArgumentError(ValueError):
    """A tool argument that would end up in a URL path is not a well-formed id."""


# Arguments whose value is placed in an APS URL path as-is.
_URL_ID_ARG_KEYS = frozenset({
    "hub_id", "folder_id", "item_id", "issue_id", "review_id", "workflow_id", "request_id",
    "rfi_id", "submittal_id", "transmittal_id", "package_id", "step_id", "task_id", "job_id",
})
# Folder-path arguments: a display-name path is matched against listings (never put in
# a URL), but a value starting with `urn:` is used directly in the URL, so it's checked.
_FOLDER_PATH_ARG_KEYS = frozenset({
    "folder_path", "source", "destination", "parent", "source_folder_path",
    "destination_folder_path", "destination_parent_path", "parent_folder_path",
})
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:~=-]{1,512}$")


def _check_url_id(key: str, value: "Any") -> None:
    if not isinstance(value, str):
        return
    if not _SAFE_ID_RE.match(value) or ".." in value:
        raise UnsafeArgumentError(
            f"Argument '{key}' is not a well-formed APS id: {value[:80]!r}. "
            "Ids may only contain letters, digits and . _ : ~ = - (no '/', '?', '#', "
            "'%', spaces or '..')."
        )


def _validate_id_args(obj: "Any", _key: str = "") -> None:
    """Recursively reject unsafe URL-bound ids anywhere in a tool's arguments
    (incl. inside bulk-tool row lists, e.g. `items[].item_id`)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in _URL_ID_ARG_KEYS:
                if isinstance(v, list):
                    for x in v:
                        _check_url_id(k, x)
                else:
                    _check_url_id(k, v)
            elif k in _FOLDER_PATH_ARG_KEYS and isinstance(v, str) and v.startswith("urn:"):
                _check_url_id(k, v)
            else:
                _validate_id_args(v, k)
    elif isinstance(obj, list):
        for x in obj:
            _validate_id_args(x, _key)


_MAX_LIST_ITEMS = 5000


def _check_list_sizes(obj: "Any", _key: str = "") -> None:
    """Reject absurdly long list arguments (resource exhaustion guard)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            _check_list_sizes(v, k)
    elif isinstance(obj, list):
        if len(obj) > _MAX_LIST_ITEMS:
            raise UnsafeArgumentError(
                f"Argument '{_key}' has {len(obj)} items; at most {_MAX_LIST_ITEMS} per call — split the batch."
            )
        for x in obj:
            _check_list_sizes(x, _key)


def _unsafe_argument_result(message: str) -> CallToolResult:
    return CallToolResult(
        isError=True,
        content=[TextContent(type="text", text=json.dumps({
            "error": "unsafe_argument",
            "message": message,
        }, indent=2))],
    )


def _shape_bulk_response(payload: dict, results: list, detail: "str | None",
                         noteworthy, failure=None) -> dict:
    """Gate a bulk tool's per-item `results` array on `response_detail`, leaving the
    already-computed `summary` counts untouched.

    - "full": echo every row (legacy behaviour).
    - "changes" (default): keep only rows for which `noteworthy(row)` is true — the
      no-op/success-noise (moved/already_there/deleted/empty folders) is dropped.
    - "summary": omit `results` entirely, but NEVER drop failures: any row matching
      `failure(row)` is still surfaced under a `failures` array (so a summary run
      still returns the locked/unmovable list a caller must act on).

    `failure` defaults to `noteworthy` (for the mutating tools every noteworthy row
    is a problem); pass an explicit predicate where the two differ (the audit tool:
    a non-empty folder is noteworthy but not a failure).
    """
    detail = detail or "changes"
    if failure is None:
        failure = noteworthy
    if detail == "full":
        payload["results"] = results
    elif detail == "summary":
        fails = [r for r in results if failure(r)]
        if fails:
            payload["failures"] = fails
    else:  # "changes"
        payload["results"] = [r for r in results if noteworthy(r)]
    return payload


@app.call_tool()
async def call_tool(name: str, arguments: dict) -> "list[TextContent] | CallToolResult":
    """Entry point: dispatch the tool, converting any 429 rate/quota limit into a
    clean error result (`isError=True` with a readable message) so the calling
    agent is told it can't proceed (and why) instead of hanging or seeing an
    opaque error."""
    try:
        _validate_id_args(arguments or {})
        _check_list_sizes(arguments or {})
    except UnsafeArgumentError as e:
        return _unsafe_argument_result(str(e))
    try:
        return await _dispatch_tool(name, arguments)
    except APSQuotaError as e:
        return _quota_error_result(str(e), e.retry_after)
    except httpx.HTTPStatusError as e:
        if e.response is not None and e.response.status_code == 429:
            return _quota_error_result(
                _quota_message(e.response),
                _safe_int(e.response.headers.get("Retry-After")),
            )
        raise


async def _dispatch_tool(name: str, arguments: dict) -> list[TextContent]:
    token = await get_access_token()

    async with _make_client(timeout=30) as client:
        hdrs = auth_headers(token)

        if name in BUILD_TOOL_NAMES:
            return await _dispatch_build_tool(name, arguments, client, token)

        if name == "list_hubs":
            res = await client.get(f"{APS_BASE}/project/v1/hubs", headers=hdrs)
            res.raise_for_status()
            hubs = res.json().get("data", [])
            summary = [
                {"id": h["id"], "name": h["attributes"]["name"],
                 "region": h["attributes"].get("region"), "type": h["attributes"].get("hubType")}
                for h in hubs
            ]
            return [TextContent(type="text", text=json.dumps(summary, indent=2))]

        if name == "list_projects":
            hub_id = arguments.get("hub_id")
            if hub_id is None:
                hub_id, _ = await resolve_hub(client, token, _norm_region(arguments), hub_name=arguments.get("hub_name"))
            projects = await get_all_pages(
                client, f"{APS_BASE}/project/v1/hubs/{hub_id}/projects", hdrs
            )
            return [TextContent(type="text", text=json.dumps([_fmt_project(p) for p in projects], indent=2))]

        if name == "resolve_project":
            try:
                ref = await _resolve_project_ref(
                    client, token, arguments["query"],
                    region=_norm_region(arguments), allow_multiple=True,
                )
            except ValueError as e:
                ref = {"error": "not_found", "message": str(e)}
            return [TextContent(type="text", text=json.dumps(ref, indent=2))]

        if name == "list_top_folders":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            res = await client.get(
                f"{APS_BASE}/project/v1/hubs/{hub_id}/projects/{project_id}/topFolders",
                headers=hdrs,
            )
            res.raise_for_status()
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "top_folders": [_fmt_folder(f) for f in res.json().get("data", [])],
            }, indent=2))]

        if name == "list_folder_contents":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            folder_path = arguments["folder_path"]
            folder_id, _ = await _resolve_folder(client, token, hub_id, project_id, folder_path)
            items = await get_all_folder_contents(client, project_id, folder_id, hdrs)
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "path": folder_path,
                "folders": [_fmt_folder(i) for i in items if i["type"] == "folders"],
                "files": [_fmt_item(i) for i in items if i["type"] == "items"],
            }, indent=2))]

        if name == "rename_folder":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            folder_path = arguments["folder_path"]
            new_name = arguments["new_name"].strip()
            if not new_name:
                raise ValueError("new_name cannot be empty.")

            folder_id, old_name = await _resolve_folder(
                client, token, hub_id, project_id, folder_path
            )
            payload = {
                "jsonapi": {"version": "1.0"},
                "data": {
                    "type": "folders",
                    "id": folder_id,
                    "attributes": {"name": new_name},
                },
            }
            patch_hdrs = {**hdrs, "Content-Type": "application/vnd.api+json"}
            r = await client.patch(
                f"{APS_BASE}/data/v1/projects/{project_id}/folders/{folder_id}",
                headers=patch_hdrs,
                json=payload,
            )
            if not r.is_success:
                body = _error_body(r)
                return [TextContent(type="text", text=json.dumps({
                    "error": r.status_code, "body": body,
                }, indent=2))]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "folder_id": folder_id,
                "old_name": old_name,
                "new_name": new_name,
                "status": "renamed",
            }, indent=2))]

        if name == "rename_file":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            folder_path = arguments["folder_path"]
            file_name = arguments["file_name"].strip()
            new_name = arguments["new_name"].strip()
            if not new_name:
                raise ValueError("new_name cannot be empty.")

            folder_id, _ = await _resolve_folder(client, token, hub_id, project_id, folder_path)

            contents = await get_all_folder_contents(client, project_id, folder_id, hdrs)
            items = [i for i in contents if i["type"] == "items"]
            name_lower = file_name.lower()
            match = next(
                (i for i in items if (i["attributes"].get("displayName") or "").lower() == name_lower),
                None,
            )
            if match is None:
                available = [i["attributes"].get("displayName") for i in items]
                raise ValueError(
                    f"File '{file_name}' not found in '{folder_path}'. Available files: {available}"
                )

            item_id = match["id"]
            tip_version_id = (
                match.get("relationships", {}).get("tip", {}).get("data", {}).get("id")
            )
            if not tip_version_id:
                # Fallback: fetch the item directly
                item_r = await client.get(
                    f"{APS_BASE}/data/v1/projects/{project_id}/items/{item_id}",
                    headers=hdrs,
                )
                item_r.raise_for_status()
                tip_version_id = (
                    item_r.json().get("data", {})
                    .get("relationships", {}).get("tip", {}).get("data", {}).get("id")
                )
            if not tip_version_id:
                raise ValueError(f"Could not determine tip version for '{file_name}'.")

            payload = {
                "jsonapi": {"version": "1.0"},
                "data": {
                    "type": "versions",
                    "attributes": {
                        "name": new_name,
                        "extension": {"version": "1.0"},
                    },
                    "relationships": {
                        "item": {"data": {"type": "items", "id": item_id}},
                    },
                },
            }
            post_hdrs = {**hdrs, "Content-Type": "application/vnd.api+json"}
            r = await client.post(
                f"{APS_BASE}/data/v1/projects/{project_id}/versions",
                headers=post_hdrs,
                params={"copyFrom": tip_version_id},
                json=payload,
            )
            if not r.is_success:
                body = _error_body(r)
                return [TextContent(type="text", text=json.dumps({
                    "error": r.status_code, "body": body,
                }, indent=2))]

            resp_data = r.json().get("data", {})
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "item_id": item_id,
                "old_name": file_name,
                "new_name": new_name,
                "new_version_id": resp_data.get("id"),
                "status": "renamed",
            }, indent=2))]

        if name == "move_file":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            source_folder_path = arguments["source_folder_path"]
            file_name = arguments["file_name"].strip()
            destination_folder_path = arguments["destination_folder_path"]
            dry_run = arguments.get("dry_run", True)

            src_folder_id, _ = await _resolve_folder(
                client, token, hub_id, project_id, source_folder_path
            )

            contents = await get_all_folder_contents(client, project_id, src_folder_id, hdrs)
            items = [i for i in contents if i["type"] == "items"]
            name_lower = file_name.lower()
            match = next(
                (i for i in items if (i["attributes"].get("displayName") or "").lower() == name_lower),
                None,
            )
            if match is None:
                available = [i["attributes"].get("displayName") for i in items]
                raise ValueError(
                    f"File '{file_name}' not found in '{source_folder_path}'. Available files: {available}"
                )
            item_id = match["id"]

            dest_folder_id, _ = await _resolve_folder(
                client, token, hub_id, project_id, destination_folder_path
            )

            if dry_run:
                return [TextContent(type="text", text=json.dumps({
                    "project": resolved_name,
                    "item_id": item_id,
                    "file_name": file_name,
                    "from": source_folder_path,
                    "to": destination_folder_path,
                    "destination_folder_id": dest_folder_id,
                    "status": "would_move",
                    "dry_run": True,
                }, indent=2))]

            payload = _reparent_payload("items", item_id, dest_folder_id)
            patch_hdrs = {**hdrs, "Content-Type": "application/vnd.api+json"}
            r = await client.patch(
                f"{APS_BASE}/data/v1/projects/{project_id}/items/{item_id}",
                headers=patch_hdrs,
                json=payload,
            )
            if not r.is_success:
                body = _error_body(r)
                return [TextContent(type="text", text=json.dumps({
                    "error": r.status_code, "body": body,
                }, indent=2))]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "item_id": item_id,
                "file_name": file_name,
                "from": source_folder_path,
                "to": destination_folder_path,
                "destination_folder_id": dest_folder_id,
                "status": "moved",
            }, indent=2))]

        if name == "move_folder":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            folder_path = arguments["folder_path"]
            destination_parent_path = arguments["destination_parent_path"]
            dry_run = arguments.get("dry_run", True)

            folder_id, folder_name = await _resolve_folder(
                client, token, hub_id, project_id, folder_path
            )
            dest_parent_id, _ = await _resolve_folder(
                client, token, hub_id, project_id, destination_parent_path
            )

            if dry_run:
                return [TextContent(type="text", text=json.dumps({
                    "project": resolved_name,
                    "folder_id": folder_id,
                    "name": folder_name,
                    "from": folder_path,
                    "to": destination_parent_path,
                    "destination_parent_id": dest_parent_id,
                    "status": "would_move",
                    "dry_run": True,
                }, indent=2))]

            payload = _reparent_payload("folders", folder_id, dest_parent_id)
            patch_hdrs = {**hdrs, "Content-Type": "application/vnd.api+json"}
            r = await client.patch(
                f"{APS_BASE}/data/v1/projects/{project_id}/folders/{folder_id}",
                headers=patch_hdrs,
                json=payload,
            )
            if not r.is_success:
                body = _error_body(r)
                return [TextContent(type="text", text=json.dumps({
                    "error": r.status_code, "body": body,
                }, indent=2))]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "folder_id": folder_id,
                "name": folder_name,
                "from": folder_path,
                "to": destination_parent_path,
                "destination_parent_id": dest_parent_id,
                "status": "moved",
            }, indent=2))]

        if name == "create_folder":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            parent_path = arguments["parent_folder_path"]
            folder_name = arguments["folder_name"].strip()
            if not folder_name:
                raise ValueError("folder_name cannot be empty.")

            parent_id, _ = await _resolve_folder(client, token, hub_id, project_id, parent_path)

            payload = _folder_create_payload(folder_name, parent_id)
            post_hdrs = {**hdrs, "Content-Type": "application/vnd.api+json"}
            r = await client.post(
                f"{APS_BASE}/data/v1/projects/{project_id}/folders",
                headers=post_hdrs,
                json=payload,
            )
            if not r.is_success:
                body = _error_body(r)
                return [TextContent(type="text", text=json.dumps({
                    "error": r.status_code, "body": body,
                }, indent=2))]

            new_folder = r.json().get("data", {})
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "parent_folder_id": parent_id,
                "folder_id": new_folder.get("id"),
                "folder_name": folder_name,
                "status": "created",
            }, indent=2))]

        if name == "delete_folder":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            folder_path = arguments["folder_path"]
            dry_run = arguments.get("dry_run", True)

            folder_id, folder_name = await _resolve_folder(
                client, token, hub_id, project_id, folder_path
            )

            has_files = await _subtree_has_files(client, project_id, folder_id, hdrs)

            if dry_run:
                return [TextContent(type="text", text=json.dumps({
                    "dry_run": True,
                    "project": resolved_name,
                    "folder_id": folder_id,
                    "folder_name": folder_name,
                    "has_files_in_subtree": has_files,
                    "would_delete": not has_files,
                    "message": (
                        "Folder cannot be deleted: files exist in its subtree."
                        if has_files else
                        "Folder is empty and can be deleted. Set dry_run=false to proceed."
                    ),
                }, indent=2))]

            if has_files:
                raise ValueError(
                    f"Refusing to delete '{folder_name}': files exist in its subtree. "
                    "Remove all files first, then retry."
                )

            payload = _folder_hide_payload(folder_id)
            patch_hdrs = {**hdrs, "Content-Type": "application/vnd.api+json"}
            r = await client.patch(
                f"{APS_BASE}/data/v1/projects/{project_id}/folders/{folder_id}",
                headers=patch_hdrs,
                json=payload,
            )
            if not r.is_success:
                body = _error_body(r)
                return [TextContent(type="text", text=json.dumps({
                    "error": r.status_code, "body": body,
                }, indent=2))]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "folder_id": folder_id,
                "folder_name": folder_name,
                "status": "deleted",
                "note": "Folder is hidden (soft-deleted). It can be restored by an ACC admin.",
            }, indent=2))]

        if name == "list_project_members":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            proj_id_clean = _to_bare_id(project_id)
            account_id = _to_bare_id(hub_id)

            # Fetch project members (3-legged) and account users (2-legged) in parallel
            app_token = await get_app_token()
            proj_res, acct_res = await asyncio.gather(
                client.get(
                    f"{APS_BASE}/construction/admin/v1/projects/{proj_id_clean}/users",
                    headers=hdrs,
                    params={"limit": 200},
                ),
                client.get(
                    f"{APS_BASE}/hq/v1/accounts/{account_id}/users",
                    headers=auth_headers(app_token),
                    params={"limit": 100},
                ),
            )

            if proj_res.status_code == 404:
                return [TextContent(type="text", text=f"Member list unavailable for '{resolved_name}'. Service account needs Account Admin access.")]
            proj_res.raise_for_status()

            # Build email → last_sign_in lookup from HQ endpoint
            last_sign_in: dict[str, str] = {}
            if acct_res.status_code == 200:
                for u in acct_res.json():
                    email = u.get("email")
                    if email:
                        last_sign_in[email.lower()] = u.get("last_sign_in")

            users = proj_res.json().get("results", proj_res.json().get("data", []))
            members = [
                {
                    "name": u.get("name") or f"{u.get('firstName','')} {u.get('lastName','')}".strip(),
                    "email": u.get("email"),
                    "autodesk_id": u.get("autodeskId"),
                    "role": u.get("role") or u.get("roleId"),
                    "status": u.get("status"),
                    "company": u.get("companyName"),
                    "last_sign_in": last_sign_in.get((u.get("email") or "").lower()),
                }
                for u in users
            ]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name, "member_count": len(members), "members": members
            }, indent=2))]

        if name == "list_account_users":
            hub_id, _ = await resolve_hub(client, token, _norm_region(arguments), hub_name=arguments.get("hub_name"))
            account_id = _to_bare_id(hub_id)
            app_token = await get_app_token()
            # HQ API returns a plain array (not wrapped in {"data": []}), max limit 100
            users = []
            offset = 0
            while True:
                res = await client.get(
                    f"{APS_BASE}/hq/v1/accounts/{account_id}/users",
                    headers=auth_headers(app_token),
                    params={"limit": 100, "offset": offset},
                )
                res.raise_for_status()
                page = res.json()
                if not isinstance(page, list) or not page:
                    break
                users.extend(page)
                if len(page) < 100:
                    break
                offset += 100
            summary = [
                {
                    "name": f"{u.get('first_name','')} {u.get('last_name','')}".strip() or u.get("name"),
                    "email": u.get("email"),
                    "company": u.get("company_name"),
                    "role": u.get("role"),
                    "status": u.get("status"),
                    "last_sign_in": u.get("last_sign_in"),
                }
                for u in users
            ]
            return [TextContent(type="text", text=json.dumps({
                "account_id": account_id,
                "user_count": len(summary),
                "users": summary,
            }, indent=2))]

        if name == "find_recent_activity":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            limit = int(arguments.get("limit", 50))
            since_raw = arguments.get("since_date")
            since_dt = (
                datetime.fromisoformat(since_raw).replace(tzinfo=timezone.utc)
                if since_raw
                else datetime.now(timezone.utc) - timedelta(days=7)
            )

            walk_sem = asyncio.Semaphore(_WALK_CONCURRENCY)

            async def collect_recent(folder_id: str, collected: list, depth: int = 0):
                if len(collected) >= limit or depth > 6:
                    return
                async with walk_sem:
                    contents = await get_all_folder_contents(
                        client, project_id, folder_id, hdrs, raise_on_error=False
                    )
                tasks = []
                for item in contents:
                    a = item.get("attributes", {})
                    if item["type"] == "folders":
                        tasks.append(collect_recent(item["id"], collected, depth + 1))
                    else:
                        lm = a.get("lastModifiedTime")
                        if lm:
                            item_dt = datetime.fromisoformat(lm.replace("Z", "+00:00"))
                            if item_dt >= since_dt:
                                collected.append({
                                    "name": a.get("displayName"),
                                    "last_modified": lm,
                                    "modified_by": a.get("lastModifiedUserName"),
                                    "created_by": a.get("createUserName"),
                                })
                await asyncio.gather(*tasks)

            res = await client.get(
                f"{APS_BASE}/project/v1/hubs/{hub_id}/projects/{project_id}/topFolders",
                headers=hdrs,
            )
            res.raise_for_status()
            collected: list = []
            await asyncio.gather(*[collect_recent(f["id"], collected) for f in res.json().get("data", [])])
            collected.sort(key=lambda x: x["last_modified"], reverse=True)
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "since": since_dt.date().isoformat(),
                "activity_count": len(collected[:limit]),
                "activity": collected[:limit],
            }, indent=2))]

        if name == "find_files":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            raw_query = arguments["query"]
            query = raw_query.lower()
            method = arguments.get("method") or "auto"
            if method not in ("auto", "search", "walk"):
                raise ValueError("method must be 'auto', 'search' or 'walk'")
            start_folders = await _resolve_start_folders(
                client, token, hdrs, hub_id, project_id, arguments.get("folder_path")
            )
            used, fallback_reason, results = "walk", None, None
            if method != "walk":
                try:
                    results = await _search_project_files(
                        client, project_id, hdrs, start_folders, raw_query,
                        include_paths=arguments.get("include_paths", True),
                    )
                    used = "search"
                except _SearchUnavailable as e:
                    if method == "search":
                        return [TextContent(type="text", text=json.dumps({
                            "error": "search_unavailable", "reason": e.reason,
                            "hint": (
                                "search_http_403 usually means the login predates the "
                                "data:search scope: run `forma-mcp auth logout` and log in "
                                "again, or use method 'walk'."
                            ),
                        }, indent=2))]
                    fallback_reason = e.reason
            if results is None:
                results = await _walk_project_files(
                    client, project_id, hdrs, start_folders, predicate=lambda n: query in n
                )
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name, "query": query, "method": used,
                **({"fallback_reason": fallback_reason} if fallback_reason else {}),
                "result_count": len(results), "files": results,
            }, indent=2))]

        if name == "list_all_files":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            folder_path = arguments.get("folder_path")
            start_folders = await _resolve_start_folders(
                client, token, hdrs, hub_id, project_id, folder_path
            )
            results = await _walk_project_files(
                client, project_id, hdrs, start_folders
            )
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "scope": folder_path or "(entire project)",
                "result_count": len(results), "files": results,
            }, indent=2))]

        if name == "list_deleted_items":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            folder_path = arguments.get("folder_path")
            if folder_path and folder_path.startswith("urn:"):
                # A raw URN may name a deleted folder, which path resolution can't see;
                # read its own attributes so a hidden start folder marks its subtree.
                fres = await client.get(
                    f"{APS_BASE}/data/v1/projects/{project_id}/folders/{folder_path}",
                    headers=hdrs,
                )
                fres.raise_for_status()
                fd = fres.json().get("data") or {}
                start_folders = [{"id": fd.get("id", folder_path), "attributes": fd.get("attributes") or {}}]
            else:
                start_folders = await _resolve_start_folders(
                    client, token, hdrs, hub_id, project_id, folder_path
                )
            found = await _walk_deleted_items(
                client, project_id, hdrs, start_folders,
                recursive=arguments.get("recursive", True) is not False,
                include_folders=arguments.get("include_folders", True) is not False,
            )
            out = {
                "project": resolved_name,
                "scope": folder_path or "(entire project)",
                "summary": {
                    "deleted_files": len(found["files"]),
                    "deleted_files_self": sum(1 for f in found["files"] if f["deleted_via"] == "self"),
                    "deleted_files_in_deleted_folder": sum(1 for f in found["files"] if f["deleted_via"] == "parent_folder"),
                    "deleted_folders": len(found["folders"]),
                    "folders_unreadable": len(found["errors"]),
                },
                "files": found["files"],
            }
            if arguments.get("include_folders", True) is not False:
                out["folders"] = found["folders"]
            if found["errors"]:
                out["errors"] = found["errors"]
            return [TextContent(type="text", text=json.dumps(out, indent=2))]

        if name == "get_file_attributes":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            bare_pid = _to_bare_id(project_id)
            max_files = int(arguments.get("max_files") or _ATTR_DEFAULT_MAX_FILES)
            urns: list[str] = []
            paths: dict[str, str] = {}
            for u in arguments.get("version_urns") or []:
                urns.append(_check_adsk_urn(u, "version_urns entry"))
            for u in arguments.get("item_ids") or []:
                urns.append(_check_adsk_urn(u, "item_ids entry"))
            folder_path = arguments.get("folder_path")
            folder_id = None
            whole_project = not folder_path and not urns
            if folder_path or whole_project:
                needle = (arguments.get("name_contains") or "").lower()
                pred = (lambda n: needle in n) if needle else None
                if whole_project or arguments.get("recursive"):
                    start = await _resolve_start_folders(client, token, hdrs, hub_id, project_id, folder_path)
                    folder_id = start[0]["id"] if (start and folder_path) else None
                    files = await _walk_project_files(client, project_id, hdrs, start, predicate=pred)
                    for f in files:
                        urns.append(f["id"])
                        paths[f["id"]] = f["path"]
                else:
                    folder_id, _ = await _resolve_folder(client, token, hub_id, project_id, folder_path)
                    for i in await get_all_folder_contents(client, project_id, folder_id, hdrs):
                        name_ = (i.get("attributes") or {}).get("displayName") or ""
                        if i["type"] == "items" and (pred is None or pred(name_.lower())):
                            urns.append(i["id"])
                            paths[i["id"]] = f"{folder_path.rstrip('/')}/{name_}"
            urns = list(dict.fromkeys(urns))
            if not urns:
                raise ValueError("No files found for the given selection.")
            max_files = max(1, min(max_files, _ATTR_HARD_MAX_FILES))
            truncated = len(urns) > max_files
            urns = urns[:max_files]

            results, errors = await _batch_get_version_attrs(client, hdrs, bare_pid, urns)
            rows = []
            for r in results:
                row = _fmt_version_attrs(r)
                if row["item_id"] in paths:
                    row["path"] = paths[row["item_id"]]
                rows.append(row)
            by_status: dict[str, int] = {}
            for row in rows:
                key = row["approval_status"] or "(none)"
                by_status[key] = by_status.get(key, 0) + 1
            out: dict = {
                "project": resolved_name,
                "scope": folder_path or ("(entire project)" if whole_project else "(selected files)"),
                "file_count": len(rows),
                "truncated": truncated,
                "by_approval_status": by_status,
            }
            mode = arguments.get("output") or "auto"
            if mode == "csv" or (mode == "auto" and len(rows) > _ATTR_CSV_THRESHOLD):
                csv_path, attr_names = _write_attributes_csv(rows, resolved_name)
                out["csv_file"] = csv_path
                out["attribute_columns"] = [f"attr:{a}" for a in attr_names]
                out["files_missing_attribute"] = {
                    a: sum(1 for r in rows if (r["custom_attributes"].get(a) in (None, "")))
                    for a in attr_names
                }
                out["hint"] = ("Rows are in csv_file (one line per file, one column per custom "
                               "attribute) — read or query it instead of re-calling this tool.")
            else:
                out["files"] = rows
            if errors:
                out["errors"] = errors
            if arguments.get("include_definitions"):
                if folder_id:
                    out["attribute_definitions"] = await _get_attribute_definitions(
                        client, hdrs, bare_pid, folder_id)
                else:
                    out["attribute_definitions_note"] = "include_definitions needs folder_path."
            return [TextContent(type="text", text=json.dumps(out, indent=2))]

        if name == "create_data_request":
            refs = list(arguments.get("projects") or [])
            if arguments.get("project") or arguments.get("project_name"):
                refs.insert(0, arguments.get("project") or arguments.get("project_name"))
            if not refs:
                raise ValueError("Provide 'project' or 'projects' (up to 50 in one hub).")
            if len(refs) > _DC_MAX_PROJECTS:
                raise ValueError(f"A data request covers at most {_DC_MAX_PROJECTS} projects.")
            resolved = []
            for q in refs:
                ref = await _resolve_project_ref(
                    client, token, q, region=_norm_region(arguments),
                    hub_name=arguments.get("hub_name"), allow_multiple=False,
                )
                resolved.append(ref)
            hubs = {r["hub_id"] for r in resolved}
            if len(hubs) > 1:
                raise ValueError("All projects of one data request must be in the same hub; "
                                 f"got projects in {len(hubs)} hubs — make one request per hub.")
            account_id = _to_bare_id(resolved[0]["hub_id"])
            bare_ids = list(dict.fromkeys(_to_bare_id(r["project_id"]) for r in resolved))
            payload = _dc_request_payload(arguments, bare_ids)
            r = await client.post(
                f"{APS_BASE}/data-connector/v1/accounts/{account_id}/requests",
                headers={**hdrs, "Content-Type": "application/json"}, json=payload,
            )
            if not r.is_success:
                hint = (" Data requests need the data:create scope (not available in read-only "
                        "mode) and project-admin rights." if r.status_code in (401, 403) else "")
                return [TextContent(type="text", text=json.dumps({
                    "error": r.status_code, "message": "Data request was not created." + hint,
                    "body": _error_body(r),
                }, indent=2))]
            data = r.json()
            return [TextContent(type="text", text=json.dumps({
                "request_id": data.get("id"),
                "status": "created",
                "projects": [r["project_name"] for r in resolved],
                "service_groups": payload["serviceGroups"],
                "date_range": payload.get("dateRange"),
                "next_step": "Call get_data_request_results with this request_id (and the "
                             "same project) — it waits for the job and unpacks the CSVs.",
            }, indent=2))]

        if name == "get_data_request_results":
            if arguments.get("project") or arguments.get("project_name"):
                hub_id, _, _ = await _resolve_project_arg(client, token, arguments)
            else:
                hub_id, _ = await resolve_hub(client, token, _norm_region(arguments), hub_name=arguments.get("hub_name"))
            account_id = _to_bare_id(hub_id)
            request_id = arguments["request_id"]
            wait = max(0, min(int(arguments.get("wait_seconds", _DC_DEFAULT_WAIT)), _DC_MAX_WAIT))
            max_mb = int(arguments.get("max_size_mb") or _DC_DEFAULT_MAX_ZIP_MB)
            if arguments.get("job_id"):
                jr = await client.get(
                    f"{APS_BASE}/data-connector/v1/accounts/{account_id}/jobs/{arguments['job_id']}",
                    headers=hdrs,
                )
                jr.raise_for_status()
                job = jr.json()
            else:
                job = await _dc_poll_job(client, hdrs, account_id, request_id, wait)
            if job is None:
                return [TextContent(type="text", text=json.dumps({
                    "request_id": request_id, "status": "running",
                    "message": f"No finished job after {wait}s — call again in a few minutes.",
                }, indent=2))]
            job_id = job.get("id")
            info = {
                "request_id": request_id, "job_id": job_id,
                "status": job.get("status"), "completion_status": job.get("completionStatus"),
                "completed_at": job.get("completedAt"),
            }
            if (job.get("completionStatus") or "").lower() != "success" or not job_id:
                return [TextContent(type="text", text=json.dumps({
                    **info, "error": "job_not_successful",
                }, indent=2))]
            if not _SAFE_ID_RE.match(str(job_id)) or ".." in str(job_id):
                raise ValueError("Unexpected job id from Data Connector.")
            sr = await client.get(
                f"{APS_BASE}/data-connector/v1/accounts/{account_id}/jobs/{job_id}/data/autodesk_data_extract.zip",
                headers=hdrs,
            )
            sr.raise_for_status()
            signed_url = sr.json().get("signedUrl")
            if not signed_url:
                return [TextContent(type="text", text=json.dumps({
                    **info, "error": "no_download_url", "body": sr.json(),
                }, indent=2))]
            out_dir = os.path.join(_data_connector_dir(), str(job_id))
            zip_path = os.path.join(out_dir, "autodesk_data_extract.zip")
            size, _ = await _stream_to_private_file(client, [signed_url], zip_path, max_mb * 1024 * 1024)
            tables = _extract_csv_tables(
                zip_path, out_dir, include_columns=arguments.get("include_columns", True) is not False,
            )
            return [TextContent(type="text", text=json.dumps({
                **info,
                "folder": out_dir,
                "zip_size_bytes": size,
                "table_count": len(tables),
                "tables": tables,
                "hint": "Read only the CSVs you need; tables join on their *_id columns.",
            }, indent=2))]

        if name == "download_file":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            max_mb = int(arguments.get("max_size_mb") or _DOWNLOAD_DEFAULT_MAX_MB)
            if not 1 <= max_mb <= _DOWNLOAD_HARD_MAX_MB:
                raise ValueError(f"max_size_mb must be between 1 and {_DOWNLOAD_HARD_MAX_MB}.")
            max_bytes = max_mb * 1024 * 1024

            version = await _resolve_download_version(
                client, token, hub_id, project_id, hdrs, arguments,
            )
            attrs = version.get("attributes") or {}
            rels = version.get("relationships") or {}
            display_name = attrs.get("displayName") or attrs.get("name") or "download"
            version_number = attrs.get("versionNumber")
            base_info = {
                "project": resolved_name,
                "file_name": display_name,
                "version_number": version_number,
                "version_urn": version.get("id"),
                "item_id": ((rels.get("item") or {}).get("data") or {}).get("id"),
            }
            storage_id = ((rels.get("storage") or {}).get("data") or {}).get("id")
            if not storage_id:
                return [TextContent(type="text", text=json.dumps({
                    **base_info,
                    "error": "no_storage",
                    "message": "This version has no downloadable storage object (e.g. a "
                               "cloud-workshared model or a still-processing upload).",
                }, indent=2))]
            if attrs.get("storageSize") and attrs["storageSize"] > max_bytes:
                return [TextContent(type="text", text=json.dumps({
                    **base_info,
                    "error": "too_large",
                    "size_bytes": attrs["storageSize"],
                    "message": f"File is larger than max_size_mb ({max_mb} MB).",
                }, indent=2))]

            bucket, key = _parse_storage_urn(storage_id)
            r = await _request_with_retry(
                client, "get",
                f"{APS_BASE}/oss/v2/buckets/{bucket}/objects/"
                f"{urllib.parse.quote(key, safe='')}/signeds3download",
                headers=hdrs,
            )
            if not r.is_success:
                return [TextContent(type="text", text=json.dumps({
                    **base_info,
                    "error": r.status_code,
                    "message": "Could not get a download URL"
                               + (" — you may lack download permission on this folder."
                                  if r.status_code == 403 else "."),
                    "body": _error_body(r),
                }, indent=2))]
            signed = r.json()
            urls = [signed["url"]] if signed.get("url") else list(signed.get("urls") or [])
            if not urls:
                return [TextContent(type="text", text=json.dumps({
                    **base_info, "error": "no_download_url", "body": signed,
                }, indent=2))]
            if signed.get("size") and signed["size"] > max_bytes:
                return [TextContent(type="text", text=json.dumps({
                    **base_info,
                    "error": "too_large",
                    "size_bytes": signed["size"],
                    "message": f"File is larger than max_size_mb ({max_mb} MB).",
                }, indent=2))]

            dest = os.path.join(_downloads_dir(), _safe_download_name(display_name, version_number))
            size, sha1 = await _stream_to_private_file(client, urls, dest, max_bytes)
            expected = signed.get("sha1")
            if expected and expected.lower() != sha1:
                try:
                    os.remove(dest)
                except OSError:
                    pass
                return [TextContent(type="text", text=json.dumps({
                    **base_info, "error": "checksum_mismatch",
                    "expected_sha1": expected, "actual_sha1": sha1,
                }, indent=2))]
            return [TextContent(type="text", text=json.dumps({
                **base_info,
                "file_type": attrs.get("fileType"),
                "mime_type": attrs.get("mimeType"),
                "last_modified": attrs.get("lastModifiedTime"),
                "size_bytes": size,
                "sha1": sha1,
                "saved_to": dest,
                "status": "downloaded",
            }, indent=2))]

        if name == "export_deliverables_manifest":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            folder_path = arguments.get("folder_path")
            # Normalise the optional extension filter to a lowercase, dot-prefixed set.
            raw_exts = arguments.get("extensions") or []
            exts = {("." + e.lstrip(".")).lower() for e in raw_exts if e and e.strip()}
            predicate = None
            if exts:
                predicate = lambda n: any(n.endswith(e) for e in exts)  # noqa: E731
            start_folders = await _resolve_start_folders(
                client, token, hdrs, hub_id, project_id, folder_path
            )
            results = await _walk_project_files(
                client, project_id, hdrs, start_folders, predicate=predicate
            )
            total = len(results)
            names = sorted({r["name"] for r in results}, key=str.lower)
            scope = folder_path or "(entire project)"
            header = (
                f"project: {resolved_name} | scope: {scope} | "
                f"{total} files ({len(names)} unique names)"
            )
            if exts:
                header += f" | extensions: {', '.join(sorted(exts))}"
            body = "\n".join(names) if names else "(no files found)"
            return [TextContent(type="text", text=f"{header}\n\n{body}")]

        if name == "find_folder":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            query = arguments["query"].lower()
            start_folders = await _resolve_start_folders(
                client, token, hdrs, hub_id, project_id, arguments.get("folder_path")
            )

            results: list[dict] = []
            walk_sem = asyncio.Semaphore(_WALK_CONCURRENCY)

            async def search_folders(folder_id: str, path: str, depth: int = 0):
                if depth > 8:
                    return
                async with walk_sem:
                    contents = await get_all_folder_contents(
                        client, project_id, folder_id, hdrs, raise_on_error=False
                    )
                tasks = []
                for item in contents:
                    if item["type"] != "folders":
                        continue
                    folder_name = _folder_name(item["attributes"])
                    item_path = f"{path}/{folder_name}"
                    if query in folder_name.lower():
                        results.append({
                            "name": folder_name,
                            "path": item_path,
                            "id": item["id"],
                        })
                    tasks.append(search_folders(item["id"], item_path, depth + 1))
                await asyncio.gather(*tasks)

            await asyncio.gather(*[
                search_folders(f["id"], _folder_name(f["attributes"])) for f in start_folders
            ])
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name, "query": query,
                "result_count": len(results), "folders": results,
            }, indent=2))]

        if name == "list_project_roles":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            bare_id = _to_bare_id(project_id)
            role_map: dict[str, str] = {}
            members = []
            params: dict = {"limit": 200, "offset": 0}
            while True:
                r = await client.get(
                    f"{APS_BASE}/construction/admin/v1/projects/{bare_id}/users",
                    headers=hdrs,
                    params=params,
                )
                if not r.is_success:
                    break
                data = r.json()
                users = _extract_response_items(data)
                for u in users:
                    for role in u.get("roles", []):
                        rid, rname = role.get("id", ""), role.get("name", "")
                        if rid and rname:
                            role_map[rid] = rname
                    members.append({
                        "email": u.get("email", ""),
                        "name": u.get("name", ""),
                        "autodesk_id": u.get("autodeskId"),
                        "company": u.get("companyName", u.get("company_name", "")),
                        "roles": [r.get("name", "") for r in u.get("roles", []) if r.get("name")],
                    })
                if len(users) < params["limit"]:
                    break
                params["offset"] += params["limit"]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "roles": [{"role_id": rid, "name": rname} for rid, rname in role_map.items()],
                "members": members,
            }, indent=2))]

        if name == "list_project_companies":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            bare_project_id = _to_bare_id(project_id)
            account_id = _to_bare_id(hub_id)
            app_token = await get_app_token()
            companies = []
            offset = 0
            while True:
                r = await client.get(
                    f"{APS_BASE}/hq/v1/accounts/{account_id}/projects/{bare_project_id}/companies",
                    headers=auth_headers(app_token),
                    params={"limit": 100, "offset": offset},
                )
                r.raise_for_status()
                page = r.json()
                batch = _extract_response_items(page)
                for c in batch:
                    companies.append({"company_id": c["id"], "name": c["name"]})
                if len(batch) < 100:
                    break
                offset += 100
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "company_count": len(companies),
                "companies": companies,
            }, indent=2))]

        if name == "export_permission_matrix":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            folder_path = arguments["folder_path"]
            max_depth = int(arguments.get("max_depth", 2))
            bare_id = _to_bare_id(project_id)

            folder_id, _ = await _resolve_folder(client, token, hub_id, project_id, folder_path)
            folder_data = await _walk_folder_tree(
                client, project_id, bare_id, folder_id, folder_path, hdrs, max_depth
            )

            # Ordered from most to least permissive so the first match wins.
            _PERMISSION_LEVELS: list[tuple[str, frozenset]] = [
                ("Full controller",                          frozenset({"PUBLISH", "VIEW", "DOWNLOAD", "COLLABORATE", "PUBLISH_MARKUP", "EDIT", "CONTROL"})),
                ("View/Download+PublishMarkups+Upload+Edit", frozenset({"PUBLISH", "VIEW", "DOWNLOAD", "COLLABORATE", "PUBLISH_MARKUP", "EDIT"})),
                ("View/Download+PublishMarkups+Upload",      frozenset({"PUBLISH", "VIEW", "DOWNLOAD", "COLLABORATE", "PUBLISH_MARKUP"})),
                ("View/Download+PublishMarkups",             frozenset({"VIEW", "DOWNLOAD", "COLLABORATE", "PUBLISH_MARKUP"})),
                ("View/Download",                            frozenset({"VIEW", "DOWNLOAD", "COLLABORATE"})),
                ("View Only",                                frozenset({"VIEW", "COLLABORATE"})),
            ]

            def _actions_to_level(actions: list) -> str:
                s = frozenset(actions)
                if not s:
                    return ""
                for label, required in _PERMISSION_LEVELS:
                    if s == required:
                        return label
                return ",".join(sorted(s))

            # Collect ROLE subjects only (not users or companies) in encounter order.
            # Names come from the permissions response; a nameless role (e.g. empty/unused)
            # falls back to the shared role_id_cache.json (id -> name) — the same Data
            # Connector cache the assign/workflow resolvers use — before the id placeholder.
            role_id_to_name = _load_role_id_to_name()
            subject_order: list[str] = []
            subject_meta: dict[str, dict] = {}
            for fd in folder_data:
                for p in fd["permissions"]:
                    sid = p.get("subjectId", "")
                    stype = p.get("subjectType", "")
                    if not sid or stype != "ROLE" or sid in subject_meta:
                        continue
                    name_val = (
                        p.get("name") or p.get("subjectName") or p.get("displayName")
                        or role_id_to_name.get(sid) or f"[{stype} {sid[:8]}]"
                    )
                    subject_meta[sid] = {"id": sid, "type": stype, "name": name_val}
                    subject_order.append(sid)

            # Pivot matrix: rows = folders, columns = roles/companies.
            # Cell = effective permission level (union of actions + inheritActions).
            # Tag "(inherited)" when the folder has no explicit actions of its own.
            matrix = []
            for fd in folder_data:
                perm_lookup = {p["subjectId"]: p for p in fd["permissions"] if p.get("subjectId")}
                row: dict = {"folder_path": fd["folder_path"], "folder_id": fd["folder_id"]}
                for sid in subject_order:
                    sname = subject_meta[sid]["name"]
                    entry = perm_lookup.get(sid)
                    if entry:
                        explicit = entry.get("actions", [])
                        inherited = entry.get("inheritActions", [])
                        effective = list(set(explicit) | set(inherited))
                        level = _actions_to_level(effective)
                        row[sname] = level + (" (inherited)" if not explicit and inherited else "")
                    else:
                        row[sname] = ""
                matrix.append(row)

            # Flat rows for apply_permission_changes: one row per folder × role.
            flat_rows = []
            for fd in folder_data:
                for p in fd["permissions"]:
                    sid = p.get("subjectId", "")
                    stype = p.get("subjectType", "")
                    if not sid or stype != "ROLE":
                        continue
                    meta = subject_meta.get(sid, {"id": sid, "type": stype, "name": sid})
                    explicit = sorted(p.get("actions", []))
                    inherited = sorted(p.get("inheritActions", []))
                    effective = sorted(set(explicit) | set(inherited))
                    flat_rows.append({
                        "folder_path": fd["folder_path"],
                        "folder_id": fd["folder_id"],
                        "subject_name": meta["name"],
                        "subject_id": sid,
                        "subject_type": stype,
                        "permission_level": _actions_to_level(effective),
                        "actions": explicit,
                        "inherit_actions": inherited,
                    })

            matrix_columns = ["folder_path", "folder_id"] + [subject_meta[s]["name"] for s in subject_order]
            flat_columns = [
                "folder_path", "folder_id", "subject_name", "subject_id",
                "subject_type", "permission_level", "actions", "inherit_actions",
            ]

            # Folders whose permissions couldn't be read (e.g. a 429 that outlasted the
            # retries): their matrix cells are blank because the data is missing, not
            # because nobody has access — list them so the gap isn't mistaken for one.
            perm_errors = [
                {"folder_path": fd["folder_path"], "folder_id": fd["folder_id"], **fd["permissions_error"]}
                for fd in folder_data if "permissions_error" in fd
            ]
            out = {
                "project": resolved_name,
                "folder_root": folder_path,
                "subjects": [subject_meta[s] for s in subject_order],
                "matrix_columns": matrix_columns,
                "matrix": matrix,
                "flat_columns": flat_columns,
                "flat_rows": flat_rows,
            }
            if perm_errors:
                out["permission_errors"] = perm_errors
                out["warning"] = (
                    f"Permissions could not be read for {len(perm_errors)} folder(s); "
                    "their matrix rows are incomplete. Re-run later to fill them in."
                )
            return [TextContent(type="text", text=json.dumps(out, indent=2))]

        if name == "create_role_data_export":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            account_id = _to_bare_id(hub_id)
            bare_project_id = _to_bare_id(project_id)
            payload = {
                "description": f"Role export for {resolved_name}",
                "scheduleInterval": "ONE_TIME",
                "effectiveFrom": datetime.now(timezone.utc).isoformat(),
                "serviceGroups": ["admin"],
                "projectIdList": [bare_project_id],
                "sendEmail": arguments.get("send_email", True),
            }
            r = await client.post(
                f"{APS_BASE}/data-connector/v1/accounts/{account_id}/requests",
                headers=hdrs,
                json=payload,
            )
            if not r.is_success:
                body = _error_body(r)
                return [TextContent(type="text", text=json.dumps({"error": r.status_code, "body": body}, indent=2))]
            data = r.json()
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "request_id": data.get("id"),
                "status": "created",
                "note": (
                    "Job is running. Call get_data_connector_requests with this request_id — "
                    "it will poll internally until complete and download roles automatically."
                ),
                "response": data,
            }, indent=2))]

        if name == "get_data_connector_requests":
            hub_id, _ = await resolve_hub(client, token, _norm_region(arguments), hub_name=arguments.get("hub_name"))
            account_id = _to_bare_id(hub_id)
            request_id = arguments.get("request_id")

            async def _poll_for_job(req_id: str) -> dict:
                poll_interval = 15
                poll_timeout = 600
                elapsed = 0
                while elapsed < poll_timeout:
                    r = await client.get(
                        f"{APS_BASE}/data-connector/v1/accounts/{account_id}/requests/{req_id}/jobs",
                        headers=hdrs,
                        params={"sort": "desc", "limit": 1},
                    )
                    r.raise_for_status()
                    jobs = r.json().get("results", [])
                    if jobs and (jobs[0].get("status") or "").lower() == "complete":
                        return jobs[0]
                    await asyncio.sleep(poll_interval)
                    elapsed += poll_interval
                raise TimeoutError(f"Job for request {req_id} did not complete within {poll_timeout}s.")

            async def _get_signed_url(job_id: str) -> str:
                r = await client.get(
                    f"{APS_BASE}/data-connector/v1/accounts/{account_id}/jobs/{job_id}/data/autodesk_data_extract.zip",
                    headers=hdrs,
                )
                r.raise_for_status()
                return r.json()["signedUrl"]

            async def _download_roles(signed_url: str) -> tuple[dict[str, str], dict[str, str]]:
                """Return ``(roles, roles_oxygen)`` from the admin_project_roles CSV:
                ``roles`` = {role_id(UUID): role_name} (feeds the role-UUID cache and
                export_permission_matrix); ``roles_oxygen`` = {role_name: role_oxygen_id},
                the Reviews-API numeric autodeskId for the reviewer-workflow tools."""
                dl = await client.get(signed_url, timeout=120)
                dl.raise_for_status()
                roles: dict[str, str] = {}
                roles_oxygen: dict[str, str] = {}
                zf = zipfile.ZipFile(io.BytesIO(dl.content))
                for zfname in zf.namelist():
                    if "role" in zfname.lower() and zfname.endswith(".csv"):
                        csv_text = zf.read(zfname).decode("utf-8-sig")
                        for row in csv.DictReader(io.StringIO(csv_text)):
                            rid = row.get("role_id") or row.get("roleId") or row.get("id", "")
                            rname = row.get("name") or row.get("role_name") or row.get("roleName", "")
                            oxy = row.get("role_oxygen_id") or row.get("roleOxygenId") or ""
                            if rid and rname:
                                roles[rid] = rname
                            if rname and oxy:
                                roles_oxygen[rname] = str(oxy)
                return roles, roles_oxygen

            if request_id:
                job = await _poll_for_job(request_id)
                job_id = job.get("id")
                result: dict = {
                    "request_id": request_id,
                    "job_id": job_id,
                    "status": job.get("status"),
                    "completion_status": job.get("completionStatus"),
                    "completed_at": job.get("completedAt"),
                }
                if (job.get("completionStatus") or "").lower() == "success" and job_id:
                    signed_url = await _get_signed_url(job_id)
                    roles, roles_oxygen = await _download_roles(signed_url)
                    result["roles"] = roles
                    result["role_count"] = len(roles)
                    # Reviews-API numeric IDs (role_oxygen_id) for the approval-workflow
                    # tools — merge into role_id_cache.json's 'roles_name_to_oxygen_id'.
                    result["roles_name_to_oxygen_id"] = roles_oxygen
                return [TextContent(type="text", text=json.dumps(result, indent=2))]

            # No request_id: list requests only (no polling)
            r = await client.get(
                f"{APS_BASE}/data-connector/v1/accounts/{account_id}/requests",
                headers=hdrs,
                params={"sort": "desc", "limit": 20},
            )
            r.raise_for_status()
            raw = r.json()
            requests_list = raw if isinstance(raw, list) else raw.get("results", [])
            return [TextContent(type="text", text=json.dumps([
                {
                    "id": req.get("id"),
                    "description": req.get("description"),
                    "created_at": req.get("createdAt"),
                    "schedule": req.get("scheduleInterval"),
                    "service_groups": req.get("serviceGroups"),
                    "project_ids": req.get("projectIdList"),
                    "last_queued_at": req.get("lastQueuedAt"),
                }
                for req in requests_list
            ], indent=2))]

        if name == "apply_permission_changes":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            changes = arguments["changes"]

            applied = []
            errors = []

            for change in changes:
                fid = change["folder_id"].strip()
                sid = change["subject_id"]
                stype = change.get("subject_type", "COMPANY")
                actions = change["actions"]

                bare_pid = _to_bare_id(project_id)
                if not actions:
                    url = f"{APS_BASE}/bim360/docs/v1/projects/{bare_pid}/folders/{fid}/permissions:batch-delete"
                    payload = [{"subjectId": sid, "subjectType": stype}]
                else:
                    url = f"{APS_BASE}/bim360/docs/v1/projects/{bare_pid}/folders/{fid}/permissions:batch-create"
                    payload = [{"subjectId": sid, "subjectType": stype, "actions": actions}]

                r = await _request_with_retry(
                    client, "post", url, headers=hdrs, json=payload, raise_on_exhausted=False,
                )
                if r.is_success:
                    applied.append({
                        "folder_id": fid, "subject_id": sid,
                        "subject_type": stype, "actions": actions,
                    })
                else:
                    body = _error_body(r)
                    errors.append({
                        "folder_id": fid, "subject_id": sid,
                        "error": str(r.status_code), "response": body,
                    })

            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "applied_count": len(applied),
                "error_count": len(errors),
                "applied": applied,
                "errors": errors,
            }, indent=2))]

        # ------------------------------------------------------------------
        # Shared logic for bulk add / clone / company-assign
        # ------------------------------------------------------------------
        async def _execute_bulk_assign(
            resolved_projects: list[dict],
            user_emails: list[str],
            default_role: "str | list[str]",
            role_overrides: "dict[str, str | list[str]]",
            dry_run: bool,
        ) -> tuple[list[dict], list[str], bool]:
            """
            Core assign logic reused by bulk_assign_users, clone_user_access,
            and bulk_assign_company_users.
            Returns (results, warnings, api_calls_made).

            A live run is a SINGLE `users:import` per project carrying the resolved
            `roleIds` — membership and roles are applied together in one atomic call
            (verified live: the import honours a valid role UUID, incl. a role no
            member holds yet). Role names resolve via the member walk → the hub-wide
            role cache (lists empty roles) → raw pass-through. The import is
            asynchronous (202 + jobId), so we poll the members list to confirm each
            user landed with their roles; a user unconfirmed within the poll budget is
            reported `submitted` (queued), not failed.
            """
            warnings: list[str] = []
            BATCH = 200
            sem = asyncio.Semaphore(5)
            api_calls_made_flag = [False]

            async def _process_project(proj: dict) -> list[dict]:
                async with sem:
                    pid = proj["id"]
                    pname = proj["name"]
                    # Project id first (clone_user_access keys by id, so same-named
                    # projects can't swap role profiles), then the user's name-keyed overrides.
                    role_spec = role_overrides.get(pid, role_overrides.get(pname.lower(), default_role))
                    role_display = _role_display(role_spec) or "(none)"
                    proj_results: list[dict] = []

                    role_ids: list[str] = []
                    if _as_role_list(role_spec):
                        role_map = await _fetch_project_roles(client, pid, hdrs)
                        # Resolve each friendly role name to its ID: first from the roles a
                        # member already holds, then from the hub-wide role cache (which
                        # DOES list empty/newly-created roles the member walk can't see), and
                        # finally pass an unresolved value through as a raw ID for the ACC
                        # API to validate. roleIds is an array — several roles per user.
                        name_cache = _load_role_name_to_id()
                        role_ids = _resolve_role_ids(role_spec, role_map, name_cache)
                        unknown = _unresolved_role_names(role_spec, role_map, name_cache)
                        if unknown:
                            warnings.append(
                                f"Role name(s) {unknown} not found among {pname}'s members or "
                                f"the role cache — sent to ACC as-is (will be rejected if not a "
                                f"valid role ID). Refresh role_id_cache.json via a Data "
                                f"Connector export if this is a new role."
                            )

                    if dry_run:
                        members = await _get_project_members_map(client, pid, hdrs)
                        for email in user_emails:
                            if email in members:
                                proj_results.append({
                                    "user": email, "project": pname, "role": role_display,
                                    "status": "already_member",
                                    "message": "Already a member — no change",
                                })
                            else:
                                proj_results.append({
                                    "user": email, "project": pname, "role": role_display,
                                    "status": "would_add",
                                    "message": (
                                        f"Would add with role(s) '{role_display}'"
                                        if role_ids else "Would add (no role)"
                                    ),
                                })
                        return proj_results

                    bare_pid = _to_bare_id(pid)

                    # --- Single import per batch, carrying roleIds -------------------
                    # One `users:import` applies membership AND roles together. The call
                    # is async (202 + jobId); we confirm by polling the members list below.
                    # submitted = emails the POST accepted; post_errors = per-email failures.
                    submitted: list[str] = []
                    post_errors: dict[str, str] = {}
                    for i in range(0, len(user_emails), BATCH):
                        batch = user_emails[i : i + BATCH]
                        users_payload = []
                        for email in batch:
                            entry: dict = {"email": email, "products": DEFAULT_PRODUCTS}
                            if role_ids:
                                entry["roleIds"] = role_ids
                            users_payload.append(entry)
                        api_calls_made_flag[0] = True
                        r = await _request_with_retry(
                            client, "post",
                            f"{APS_BASE}/construction/admin/v2/projects/{bare_pid}/users:import",
                            headers=hdrs,
                            json={"users": users_payload, "suppressAdministrativeEmails": False},
                            raise_on_exhausted=False,
                        )
                        if r.is_success:
                            submitted.extend(batch)
                        else:
                            body = _error_body(r)
                            for email in batch:
                                post_errors[email] = f"HTTP {r.status_code}: {body}"

                    # --- Confirm the async job by polling the members list ----------
                    # A user is confirmed when they're a member holding every requested
                    # role. Best-effort within the poll budget; unconfirmed → `submitted`.
                    confirmed: set[str] = set()
                    members: dict[str, dict] = {}
                    role_id_set = set(role_ids)
                    if submitted:
                        for attempt in range(_ASSIGN_POLL_ATTEMPTS):
                            members = await _get_project_members_map(client, pid, hdrs)
                            confirmed = {
                                e for e in submitted
                                if e in members and role_id_set.issubset(
                                    {rr.get("id") for rr in members[e].get("roles", [])}
                                )
                            }
                            if len(confirmed) == len(submitted):
                                break
                            if attempt < _ASSIGN_POLL_ATTEMPTS - 1:
                                await asyncio.sleep(_ASSIGN_POLL_DELAY)

                    # --- One row per requested user ---------------------------------
                    for email in user_emails:
                        if email in post_errors:
                            proj_results.append({
                                "user": email, "project": pname, "role": role_display,
                                "status": "error", "message": post_errors[email],
                            })
                        elif email in confirmed:
                            proj_results.append({
                                "user": email, "project": pname, "role": role_display,
                                "status": "success", "message": "",
                            })
                        else:
                            proj_results.append({
                                "user": email, "project": pname, "role": role_display,
                                "status": "submitted",
                                "message": "Queued (async import) — not confirmed within the "
                                           "poll window; re-check membership shortly",
                            })
                    return proj_results

            gathered = await asyncio.gather(*[_process_project(p) for p in resolved_projects])
            results: list[dict] = []
            for proj_results in gathered:
                results.extend(proj_results)
            return results, warnings, api_calls_made_flag[0]

        # ------------------------------------------------------------------

        if name == "bulk_assign_users":
            region = _norm_region(arguments)
            dry_run = arguments.get("dry_run", True)
            project_names = arguments["project_names"]
            user_emails = _norm_emails(arguments["user_emails"])
            default_role = arguments.get("default_role") or ""
            role_overrides = {k.lower(): v for k, v in (arguments.get("role_overrides") or {}).items()}

            resolved_projects: list[dict] = []
            project_errors: list[dict] = []
            for pname in project_names:
                try:
                    ref = await _resolve_project_ref(
                        client, token, pname, region=region, hub_name=arguments.get("hub_name")
                    )
                    resolved_projects.append({"id": ref["project_id"], "name": ref["project_name"]})
                except ValueError as e:
                    project_errors.append({"project": pname, "error": str(e)})

            warnings: list[str] = []
            invalid_email_set: set[str] = set()
            if resolved_projects:
                app_token = await get_app_token()
                # Roster check across EVERY hub account (the roster is per-hub-account, so
                # a project in a non-default hub must not wrongly skip valid users).
                account_users = await _get_all_accounts_users_map(
                    client, token, app_token, hub_name=arguments.get("hub_name")
                )
                for email in user_emails:
                    if email not in account_users:
                        invalid_email_set.add(email)
                        warnings.append(f"'{email}' not found in account roster — skipping")

            valid_emails = [e for e in user_emails if e not in invalid_email_set]
            results, extra_warnings, api_calls_made = await _execute_bulk_assign(
                resolved_projects, valid_emails, default_role, role_overrides, dry_run
            )
            warnings.extend(extra_warnings)

            for email in invalid_email_set:
                for proj in resolved_projects:
                    role_display = _role_display(role_overrides.get(proj["name"].lower(), default_role))
                    results.append({
                        "user": email, "project": proj["name"], "role": role_display,
                        "status": "error", "message": "Not found in account roster",
                    })

            for pentry in project_errors:
                role_display = _role_display(role_overrides.get(pentry["project"].lower(), default_role))
                for email in user_emails:
                    results.append({
                        "user": email, "project": pentry["project"], "role": role_display,
                        "status": "error", "message": f"Project not found: {pentry['project']}",
                    })

            audit_file = None
            if not dry_run and api_calls_made:
                audit_file = _write_audit_csv(results, "bulk_assign")

            summary = {
                k: sum(1 for r in results if r["status"] == k)
                for k in ("success", "submitted", "would_add", "already_member", "error")
            }
            summary["total"] = len(results)
            return [TextContent(type="text", text=json.dumps({
                "dry_run": dry_run, "operation": "bulk_assign_users",
                "summary": summary, "results": results,
                "warnings": warnings, "audit_file": audit_file,
            }, indent=2))]

        if name == "update_user_roles":
            region = _norm_region(arguments)
            dry_run = arguments.get("dry_run", True)
            project_names = arguments["project_names"]
            user_emails = _norm_emails(arguments["user_emails"])
            default_role = arguments["default_role"]
            role_overrides = {k.lower(): v for k, v in (arguments.get("role_overrides") or {}).items()}

            resolved_projects: list[dict] = []
            project_errors: list[dict] = []
            for pname in project_names:
                try:
                    ref = await _resolve_project_ref(
                        client, token, pname, region=region, hub_name=arguments.get("hub_name")
                    )
                    resolved_projects.append({"id": ref["project_id"], "name": ref["project_name"]})
                except ValueError as e:
                    project_errors.append({"project": pname, "error": str(e)})

            invalid_email_set: set[str] = set()
            if resolved_projects:
                app_token = await get_app_token()
                # Roster check across EVERY hub account (see bulk_assign_users).
                account_users = await _get_all_accounts_users_map(
                    client, token, app_token, hub_name=arguments.get("hub_name")
                )
                for email in user_emails:
                    if email not in account_users:
                        invalid_email_set.add(email)

            valid_emails = [e for e in user_emails if e not in invalid_email_set]

            results: list[dict] = []
            warnings: list[str] = []
            for email in invalid_email_set:
                for proj in resolved_projects:
                    role_display = _role_display(role_overrides.get(proj["name"].lower(), default_role))
                    results.append({
                        "user": email, "project": proj["name"], "role": role_display,
                        "status": "error", "message": "Not found in account roster",
                    })

            for pentry in project_errors:
                role_display = _role_display(role_overrides.get(pentry["project"].lower(), default_role))
                for email in user_emails:
                    results.append({
                        "user": email, "project": pentry["project"], "role": role_display,
                        "status": "error", "message": f"Project not found: {pentry['project']}",
                    })

            api_calls_made = False
            for proj in resolved_projects:
                pid = proj["id"]
                pname = proj["name"]
                role_spec = role_overrides.get(pname.lower(), default_role)
                role_display = _role_display(role_spec)

                role_map = await _fetch_project_roles(client, pid, hdrs)
                # Resolve names via the member walk, then the hub-wide role cache (which
                # lists empty/unused roles the walk can't see), else pass through as a raw
                # ID for the ACC API to validate. roleIds is an array (multiple roles).
                name_cache = _load_role_name_to_id()
                role_ids = _resolve_role_ids(role_spec, role_map, name_cache)
                unknown = _unresolved_role_names(role_spec, role_map, name_cache)
                if unknown:
                    warnings.append(
                        f"Role name(s) {unknown} not found among {pname}'s members or the "
                        f"role cache — sent to ACC as-is (will be rejected if not a valid "
                        f"role ID). Refresh role_id_cache.json via a Data Connector export "
                        f"if this is a new role."
                    )

                members = await _get_project_members_map(client, pid, hdrs)
                bare_pid = _to_bare_id(pid)

                for email in valid_emails:
                    member = members.get(email)
                    if not member:
                        results.append({
                            "user": email, "project": pname, "role": role_display,
                            "status": "skipped", "message": "Not a member of this project",
                        })
                        continue

                    user_id = member.get("id") or member.get("userId") or member.get("autodeskId")
                    if not user_id:
                        results.append({
                            "user": email, "project": pname, "role": role_display,
                            "status": "error", "message": "Could not determine user ID from member record",
                        })
                        continue

                    if dry_run:
                        current_role_id = member.get("roleId") or member.get("role") or ""
                        current_role_name = role_map.get(current_role_id) or current_role_id or "(unknown)"
                        results.append({
                            "user": email, "project": pname, "role": role_display,
                            "status": "would_update",
                            "message": f"Would change role from '{current_role_name}' to '{role_display}'",
                        })
                        continue

                    api_calls_made = True
                    r = await _request_with_retry(
                        client, "patch",
                        f"{APS_BASE}/construction/admin/v1/projects/{bare_pid}/users/{user_id}",
                        headers=hdrs,
                        json={"roleIds": role_ids, "products": DEFAULT_PRODUCTS},
                        raise_on_exhausted=False,
                    )
                    if r.is_success:
                        results.append({
                            "user": email, "project": pname, "role": role_display,
                            "status": "success", "message": "",
                        })
                    else:
                        body = _error_body(r)
                        results.append({
                            "user": email, "project": pname, "role": role_display,
                            "status": "error", "message": f"HTTP {r.status_code}: {body}",
                        })

            audit_file = None
            if not dry_run and api_calls_made:
                audit_file = _write_audit_csv(results, "update_roles")

            summary = {
                k: sum(1 for r in results if r["status"] == k)
                for k in ("success", "would_update", "skipped", "error")
            }
            summary["total"] = len(results)
            return [TextContent(type="text", text=json.dumps({
                "dry_run": dry_run, "operation": "update_user_roles",
                "summary": summary, "results": results,
                "warnings": warnings, "audit_file": audit_file,
            }, indent=2))]

        if name == "remove_users_from_projects":
            region = _norm_region(arguments)
            dry_run = arguments.get("dry_run", True)
            user_emails = _norm_emails(arguments["user_emails"])
            project_names = arguments.get("project_names") or []

            hub_id, _ = await resolve_hub(client, token, region, hub_name=arguments.get("hub_name"))

            resolved_projects_list: list[dict] = []
            project_errors_list: list[dict] = []
            hubs_scanned: "list | None" = None
            if project_names:
                for pname in project_names:
                    try:
                        ref = await _resolve_project_ref(
                            client, token, pname, region=region, hub_name=arguments.get("hub_name")
                        )
                        resolved_projects_list.append({"id": ref["project_id"], "name": ref["project_name"]})
                    except ValueError as e:
                        project_errors_list.append({"project": pname, "error": str(e)})
            else:
                # All projects in the resolved hub — or in every visible hub with all_hubs.
                scan_hubs = (await _get_all_hubs(client, token)) if arguments.get("all_hubs") \
                    else [{"id": hub_id, "attributes": {}}]
                for h in scan_hubs:
                    all_projs = await get_all_pages(
                        client, f"{APS_BASE}/project/v1/hubs/{h['id']}/projects", hdrs
                    )
                    resolved_projects_list.extend(
                        {"id": p["id"], "name": p["attributes"]["name"]} for p in all_projs
                    )
                hubs_scanned = [h.get("attributes", {}).get("name") or h["id"] for h in scan_hubs]

            results: list[dict] = []
            for pentry in project_errors_list:
                for email in user_emails:
                    results.append({
                        "user": email, "project": pentry["project"],
                        "status": "error", "message": f"Project not found: {pentry['project']}",
                    })
            for proj in resolved_projects_list:
                pid = proj["id"]
                pname = proj["name"]
                bare_pid = _to_bare_id(pid)
                members = await _get_project_members_map(client, pid, hdrs)

                for email in user_emails:
                    member = members.get(email)
                    if not member:
                        if project_names:
                            results.append({
                                "user": email, "project": pname,
                                "status": "skipped", "message": "Not a member of this project",
                            })
                        continue

                    user_id = member.get("id") or member.get("userId") or member.get("autodeskId")
                    if not user_id:
                        results.append({
                            "user": email, "project": pname,
                            "status": "error", "message": "Could not determine user ID",
                        })
                        continue

                    if dry_run:
                        results.append({
                            "user": email, "project": pname,
                            "status": "would_remove", "message": "Would remove from project",
                        })
                        continue

                    r = await _request_with_retry(
                        client, "delete",
                        f"{APS_BASE}/construction/admin/v1/projects/{bare_pid}/users/{user_id}",
                        headers=hdrs,
                        raise_on_exhausted=False,
                    )
                    if r.is_success or r.status_code == 204:
                        results.append({
                            "user": email, "project": pname,
                            "status": "success", "message": "Removed",
                        })
                    else:
                        body = _error_body(r)
                        results.append({
                            "user": email, "project": pname,
                            "status": "error", "message": f"HTTP {r.status_code}: {body}",
                        })

            audit_file = None
            if not dry_run and results:
                audit_file = _write_audit_csv(results, "remove_users")

            summary = {
                k: sum(1 for r in results if r["status"] == k)
                for k in ("success", "would_remove", "skipped", "error")
            }
            summary["total"] = len(results)
            return [TextContent(type="text", text=json.dumps({
                "dry_run": dry_run, "operation": "remove_users_from_projects",
                "summary": summary, "results": results,
                "audit_file": audit_file,
                **({"scope": {"hubs_scanned": hubs_scanned,
                              "note": None if arguments.get("all_hubs") else
                              "Only this hub was scanned — memberships in other hubs are untouched. "
                              "Use all_hubs=true for a full offboarding."}}
                   if hubs_scanned is not None else {}),
            }, indent=2))]

        if name == "clone_user_access":
            dry_run = arguments.get("dry_run", True)
            ref_email = arguments["reference_user_email"].lower().strip()
            target_emails = _norm_emails(arguments["target_user_emails"])

            # Scan projects across EVERY hub (or the hub_name-filtered subset) — the
            # reference user may hold access in a non-default hub, so a single-hub scan
            # would miss it (the wrong-hub fix).
            hubs = await _get_all_hubs_filtered(client, token, arguments.get("hub_name"))
            project_lists = await _gather_bounded(
                8,
                [(lambda h=h: get_all_pages(
                    client, f"{APS_BASE}/project/v1/hubs/{h['id']}/projects", hdrs
                )) for h in hubs],
            )
            all_projs = [p for plist in project_lists for p in plist]

            # Find all projects where the reference user is a member
            # Use a semaphore to limit concurrency across potentially 200+ projects
            sem = asyncio.Semaphore(10)
            ref_project_roles: list[dict] = []

            async def _check_project(proj_raw: dict):
                pid = proj_raw["id"]
                pname = proj_raw["attributes"]["name"]
                async with sem:
                    members = await _get_project_members_map(client, pid, hdrs)
                member = members.get(ref_email)
                if member:
                    role_names = [r["name"] for r in member.get("roles", []) if r.get("name")]
                    ref_project_roles.append({"id": pid, "name": pname, "role_names": role_names})

            await asyncio.gather(*[_check_project(p) for p in all_projs])

            if not ref_project_roles:
                return [TextContent(type="text", text=json.dumps({
                    "error": f"Reference user '{ref_email}' not found in any project.",
                }, indent=2))]

            # Build role_overrides using project names — role names come directly from the API.
            # Clone ALL of the reference user's roles per project (roleIds is an array), not
            # just the first.
            role_overrides: dict[str, list[str]] = {}
            for entry in ref_project_roles:
                role_names = entry["role_names"]
                role_overrides[entry["id"]] = role_names or ["Viewer"]

            results, warnings, api_calls_made = await _execute_bulk_assign(
                ref_project_roles, target_emails, "", role_overrides, dry_run
            )
            warnings.insert(0, f"Reference user '{ref_email}' found in {len(ref_project_roles)} projects.")

            audit_file = None
            if not dry_run and api_calls_made:
                audit_file = _write_audit_csv(results, "clone_access")

            summary = {
                k: sum(1 for r in results if r["status"] == k)
                for k in ("success", "submitted", "would_add", "already_member", "error")
            }
            summary["total"] = len(results)
            return [TextContent(type="text", text=json.dumps({
                "dry_run": dry_run, "operation": "clone_user_access",
                "reference_user": ref_email,
                "projects_cloned": len(ref_project_roles),
                "summary": summary, "results": results,
                "warnings": warnings, "audit_file": audit_file,
            }, indent=2))]

        if name == "bulk_assign_company_users":
            region = _norm_region(arguments)
            dry_run = arguments.get("dry_run", True)
            company_name = (arguments.get("company_name") or "").strip().lower()
            if not company_name:
                raise ValueError("company_name must not be empty — it would match every user in the account.")
            project_names = arguments["project_names"]
            default_role = arguments.get("default_role") or ""
            role_overrides = {k.lower(): v for k, v in (arguments.get("role_overrides") or {}).items()}
            user_filter = _norm_emails(arguments.get("user_filter") or [])

            app_token = await get_app_token()

            # Resolve the company's users across EVERY hub account (the roster is per-hub-
            # account, so a company whose members live in a non-default hub is still found
            # without a hub_name hint — the wrong-hub fix).
            account_users = await _get_all_accounts_users_map(
                client, token, app_token, hub_name=arguments.get("hub_name")
            )
            def _company_of(u: dict) -> str:
                return (u.get("company_name") or u.get("companyName") or "").strip()

            matched = {_company_of(u) for u in account_users.values()
                       if company_name in _company_of(u).lower()}
            exact = {c for c in matched if c.lower() == company_name}
            if len(matched) > 1 and not exact:
                return [TextContent(type="text", text=json.dumps({
                    "error": "ambiguous_company",
                    "message": f"'{arguments['company_name']}' matches several companies — use the full name.",
                    "matches": sorted(matched),
                }, indent=2))]
            chosen = exact or matched
            company_emails = [email for email, u in account_users.items() if _company_of(u) in chosen]

            if not company_emails:
                return [TextContent(type="text", text=json.dumps({
                    "error": f"No users found for company matching '{arguments['company_name']}'. "
                             f"Check company_name or use list_account_users to see available companies.",
                }, indent=2))]

            if user_filter:
                company_emails = [e for e in company_emails if e in set(user_filter)]

            resolved_projects: list[dict] = []
            project_errors: list[dict] = []
            for pname in project_names:
                try:
                    ref = await _resolve_project_ref(
                        client, token, pname, region=region, hub_name=arguments.get("hub_name")
                    )
                    resolved_projects.append({"id": ref["project_id"], "name": ref["project_name"]})
                except ValueError as e:
                    project_errors.append({"project": pname, "error": str(e)})

            results, warnings, api_calls_made = await _execute_bulk_assign(
                resolved_projects, company_emails, default_role, role_overrides, dry_run
            )
            warnings.insert(0, f"Found {len(company_emails)} users for company '{arguments['company_name']}'.")
            for pentry in project_errors:
                role_display = _role_display(role_overrides.get(pentry["project"].lower(), default_role))
                for email in company_emails:
                    results.append({
                        "user": email, "project": pentry["project"], "role": role_display,
                        "status": "error", "message": f"Project not found: {pentry['project']}",
                    })

            audit_file = None
            if not dry_run and api_calls_made:
                audit_file = _write_audit_csv(results, "company_assign")

            summary = {
                k: sum(1 for r in results if r["status"] == k)
                for k in ("success", "submitted", "would_add", "already_member", "error")
            }
            summary["total"] = len(results)
            return [TextContent(type="text", text=json.dumps({
                "dry_run": dry_run, "operation": "bulk_assign_company_users",
                "company": arguments["company_name"],
                "users_found": len(company_emails),
                "summary": summary, "results": results,
                "warnings": warnings, "audit_file": audit_file,
            }, indent=2))]

        if name == "list_account_companies":
            hub_id, _ = await resolve_hub(client, token, _norm_region(arguments), hub_name=arguments.get("hub_name"))
            account_id = _to_bare_id(hub_id)
            app_token = await get_app_token()
            companies = await _get_account_companies(client, account_id, app_token)
            listing = [
                {
                    "company_id": c.get("id"),
                    "name": c.get("name"),
                    "trade": c.get("trade"),
                    "status": c.get("status"),
                }
                for c in companies
            ]
            return [TextContent(type="text", text=json.dumps({
                "count": len(listing), "companies": listing,
            }, indent=2))]

        if name == "bulk_add_hub_users":
            dry_run = arguments.get("dry_run", True)
            user_emails = _norm_emails(arguments.get("user_emails") or [])
            company_name = arguments["company_name"]
            default_role = arguments.get("default_role") or ""
            names = {k.lower().strip(): v for k, v in (arguments.get("names") or {}).items()}
            detail = arguments.get("response_detail")
            max_conc = arguments.get("max_concurrency", 8)

            hub_id, _ = await resolve_hub(client, token, _norm_region(arguments), hub_name=arguments.get("hub_name"))
            account_id = _to_bare_id(hub_id)
            app_token = await get_app_token()

            # Company is required on every hub user — resolve name → id up front.
            companies = await _get_account_companies(client, account_id, app_token)
            company_id = _resolve_company_id(companies, company_name)
            if company_id is None:
                return [TextContent(type="text", text=json.dumps({
                    "error": f"Company '{company_name}' not found in the hub directory. "
                             f"Create it first with bulk_add_hub_companies, or check "
                             f"list_account_companies for the exact name.",
                }, indent=2))]

            existing = await _get_account_users_map(client, account_id, app_token)

            results: list[dict] = []
            to_add: list[dict] = []
            for email in user_emails:
                if email in existing:
                    results.append({"email": email, "company": company_name, "role": default_role, "status": "already_exists"})
                    continue
                if dry_run:
                    results.append({"email": email, "company": company_name, "role": default_role, "status": "would_add"})
                    continue
                obj = {"email": email, "company_id": company_id}
                if default_role:
                    obj["default_role"] = default_role
                nm = names.get(email) or {}
                if nm.get("first_name"):
                    obj["first_name"] = nm["first_name"]
                if nm.get("last_name"):
                    obj["last_name"] = nm["last_name"]
                to_add.append(obj)

            api_calls_made = False
            if not dry_run and to_add:
                BATCH = 50  # HQ users/import accepts max 50 per call
                batches = [to_add[i:i + BATCH] for i in range(0, len(to_add), BATCH)]

                async def _import_users_batch(batch):
                    r = await _request_with_retry(
                        client, "post",
                        f"{APS_BASE}/hq/v1/accounts/{account_id}/users/import",
                        headers={**auth_headers(app_token), "Content-Type": "application/json"},
                        json=batch,
                        raise_on_exhausted=False,
                    )
                    return batch, r

                api_calls_made = True
                responses = await _gather_bounded(
                    max_conc, [(lambda b=b: _import_users_batch(b)) for b in batches]
                )
                for batch, r in responses:
                    if not r.is_success:
                        for obj in batch:
                            results.append({"email": obj["email"], "company": company_name, "role": default_role,
                                            "status": "error", "message": f"HTTP {r.status_code}: {_error_body(r)}"})
                        continue
                    body = r.json() if r.content else {}
                    failures = {_import_item_key(it, "email"): it for it in (body.get("failure_items") or [])}
                    for obj in batch:
                        em = obj["email"]
                        if em in failures:
                            results.append({"email": em, "company": company_name, "role": default_role,
                                            "status": "error", "message": _import_item_error(failures[em])})
                        else:
                            results.append({"email": em, "company": company_name, "role": default_role, "status": "added"})

            audit_file = None
            if not dry_run and api_calls_made:
                audit_file = _write_audit_csv(results, "add_hub_users")

            summary = {}
            for r in results:
                summary[r["status"]] = summary.get(r["status"], 0) + 1
            summary["total"] = len(results)

            payload = {
                "dry_run": dry_run, "operation": "bulk_add_hub_users",
                "company": company_name, "summary": summary, "audit_file": audit_file,
            }
            _shape_bulk_response(
                payload, results, detail,
                noteworthy=lambda r: r["status"] in ("added", "would_add", "error"),
                failure=lambda r: r["status"] == "error",
            )
            return [TextContent(type="text", text=json.dumps(payload, indent=2))]

        if name == "bulk_add_hub_companies":
            dry_run = arguments.get("dry_run", True)
            companies_in = arguments.get("companies") or []
            detail = arguments.get("response_detail")
            max_conc = arguments.get("max_concurrency", 8)

            hub_id, _ = await resolve_hub(client, token, _norm_region(arguments), hub_name=arguments.get("hub_name"))
            account_id = _to_bare_id(hub_id)
            app_token = await get_app_token()

            existing = await _get_account_companies(client, account_id, app_token)
            existing_names = {(c.get("name") or "").lower().strip() for c in existing}

            results = []
            to_add = []
            for comp in companies_in:
                nm = (comp.get("name") or "").strip()
                trade = (comp.get("trade") or "").strip()
                if not nm or not trade:
                    results.append({"name": nm, "trade": trade, "status": "error",
                                    "message": "both name and trade are required"})
                    continue
                if nm.lower() in existing_names:
                    results.append({"name": nm, "trade": trade, "status": "already_exists"})
                    continue
                if dry_run:
                    results.append({"name": nm, "trade": trade, "status": "would_add"})
                    continue
                to_add.append(comp)

            api_calls_made = False
            if not dry_run and to_add:
                BATCH = 50  # HQ companies/import accepts max 50 per call
                batches = [to_add[i:i + BATCH] for i in range(0, len(to_add), BATCH)]

                async def _import_companies_batch(batch):
                    r = await _request_with_retry(
                        client, "post",
                        f"{APS_BASE}/hq/v1/accounts/{account_id}/companies/import",
                        headers={**auth_headers(app_token), "Content-Type": "application/json"},
                        json=batch,
                        raise_on_exhausted=False,
                    )
                    return batch, r

                api_calls_made = True
                responses = await _gather_bounded(
                    max_conc, [(lambda b=b: _import_companies_batch(b)) for b in batches]
                )
                for batch, r in responses:
                    if not r.is_success:
                        for comp in batch:
                            results.append({"name": comp.get("name"), "trade": comp.get("trade"),
                                            "status": "error", "message": f"HTTP {r.status_code}: {_error_body(r)}"})
                        continue
                    body = r.json() if r.content else {}
                    failures = {_import_item_key(it, "name"): it for it in (body.get("failure_items") or [])}
                    for comp in batch:
                        key = (comp.get("name") or "").lower().strip()
                        if key in failures:
                            results.append({"name": comp.get("name"), "trade": comp.get("trade"),
                                            "status": "error", "message": _import_item_error(failures[key])})
                        else:
                            results.append({"name": comp.get("name"), "trade": comp.get("trade"), "status": "added"})

            audit_file = None
            if not dry_run and api_calls_made:
                audit_file = _write_audit_csv(results, "add_hub_companies")

            summary = {}
            for r in results:
                summary[r["status"]] = summary.get(r["status"], 0) + 1
            summary["total"] = len(results)

            payload = {
                "dry_run": dry_run, "operation": "bulk_add_hub_companies",
                "summary": summary, "audit_file": audit_file,
            }
            _shape_bulk_response(
                payload, results, detail,
                noteworthy=lambda r: r["status"] in ("added", "would_add", "error"),
                failure=lambda r: r["status"] == "error",
            )
            return [TextContent(type="text", text=json.dumps(payload, indent=2))]

        if name == "deactivate_hub_users":
            dry_run = arguments.get("dry_run", True)
            user_emails = _norm_emails(arguments.get("user_emails") or [])
            detail = arguments.get("response_detail")
            max_conc = arguments.get("max_concurrency", 8)

            hub_id, _ = await resolve_hub(client, token, _norm_region(arguments), hub_name=arguments.get("hub_name"))
            account_id = _to_bare_id(hub_id)
            app_token = await get_app_token()

            existing = await _get_account_users_map(client, account_id, app_token)
            results = []
            targets = []
            for email in user_emails:
                u = existing.get(email)
                if not u:
                    results.append({"email": email, "status": "not_found"})
                    continue
                if dry_run:
                    results.append({"email": email, "status": "would_deactivate"})
                    continue
                targets.append((email, u.get("id")))

            api_calls_made = False
            if not dry_run and targets:
                async def _deactivate_user(email, uid):
                    r = await _request_with_retry(
                        client, "patch",
                        f"{APS_BASE}/hq/v1/accounts/{account_id}/users/{uid}",
                        headers={**auth_headers(app_token), "Content-Type": "application/json"},
                        json={"status": "inactive"},
                        raise_on_exhausted=False,
                    )
                    return email, r

                api_calls_made = True
                responses = await _gather_bounded(
                    max_conc, [(lambda e=e, i=i: _deactivate_user(e, i)) for e, i in targets]
                )
                for email, r in responses:
                    if r.is_success:
                        results.append({"email": email, "status": "deactivated"})
                    else:
                        results.append({"email": email, "status": "error",
                                        "message": f"HTTP {r.status_code}: {_error_body(r)}"})

            audit_file = None
            if not dry_run and api_calls_made:
                audit_file = _write_audit_csv(results, "deactivate_hub_users")

            summary = {}
            for r in results:
                summary[r["status"]] = summary.get(r["status"], 0) + 1
            summary["total"] = len(results)

            payload = {
                "dry_run": dry_run, "operation": "deactivate_hub_users",
                "summary": summary, "audit_file": audit_file,
            }
            _shape_bulk_response(
                payload, results, detail,
                noteworthy=lambda r: r["status"] in ("deactivated", "would_deactivate", "error", "not_found"),
                failure=lambda r: r["status"] in ("error", "not_found"),
            )
            return [TextContent(type="text", text=json.dumps(payload, indent=2))]

        if name == "deactivate_hub_companies":
            dry_run = arguments.get("dry_run", True)
            company_names = list(dict.fromkeys(arguments.get("company_names") or []))  # de-dupe, keep order
            detail = arguments.get("response_detail")
            max_conc = arguments.get("max_concurrency", 8)

            hub_id, _ = await resolve_hub(client, token, _norm_region(arguments), hub_name=arguments.get("hub_name"))
            account_id = _to_bare_id(hub_id)
            app_token = await get_app_token()

            companies = await _get_account_companies(client, account_id, app_token)
            results = []
            targets = []
            for nm in company_names:
                cid = _resolve_company_id(companies, nm)
                if not cid:
                    results.append({"name": nm, "status": "not_found"})
                    continue
                if dry_run:
                    results.append({"name": nm, "status": "would_deactivate"})
                    continue
                targets.append((nm, cid))

            api_calls_made = False
            if not dry_run and targets:
                async def _deactivate_company(cname, cid):
                    r = await _request_with_retry(
                        client, "patch",
                        f"{APS_BASE}/hq/v1/accounts/{account_id}/companies/{cid}",
                        headers={**auth_headers(app_token), "Content-Type": "application/json"},
                        json={"status": "inactive"},
                        raise_on_exhausted=False,
                    )
                    return cname, r

                api_calls_made = True
                responses = await _gather_bounded(
                    max_conc, [(lambda n=n, i=i: _deactivate_company(n, i)) for n, i in targets]
                )
                for cname, r in responses:
                    if r.is_success:
                        results.append({"name": cname, "status": "deactivated"})
                    else:
                        results.append({"name": cname, "status": "error",
                                        "message": f"HTTP {r.status_code}: {_error_body(r)}"})

            audit_file = None
            if not dry_run and api_calls_made:
                audit_file = _write_audit_csv(results, "deactivate_hub_companies")

            summary = {}
            for r in results:
                summary[r["status"]] = summary.get(r["status"], 0) + 1
            summary["total"] = len(results)

            payload = {
                "dry_run": dry_run, "operation": "deactivate_hub_companies",
                "summary": summary, "audit_file": audit_file,
            }
            _shape_bulk_response(
                payload, results, detail,
                noteworthy=lambda r: r["status"] in ("deactivated", "would_deactivate", "error", "not_found"),
                failure=lambda r: r["status"] in ("error", "not_found"),
            )
            return [TextContent(type="text", text=json.dumps(payload, indent=2))]

        if name == "bulk_list_folder_contents":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            # One shared headers dict, mutated in place by the refresher on a 401,
            # so a long batch outlives a token without re-resolving anything.
            b_hdrs = dict(hdrs)
            refresher = _bearer_refresher(b_hdrs)

            include_files = arguments.get("include_files", True)
            max_conc = arguments.get("max_concurrency") or 8
            exclude_lower = {e.strip().lower() for e in (arguments.get("exclude") or [])}
            fields_arg = arguments.get("fields")
            fields_set = {f.strip().lower() for f in fields_arg} if fields_arg else None
            lean_files = fields_set is not None  # caller signalled they want minimal rows
            want_subfolders = fields_set is None or "subfolders" in fields_set
            want_files = include_files and (fields_set is None or "files" in fields_set)
            # The contents payload already carries each subfolder's namingStandardIds,
            # so surfacing them here is free — saves a second pass for an orchestrator
            # that needs both the listing and the naming conventions.
            include_naming = arguments.get("include_naming_standard", False)
            children_of = arguments.get("children_of")
            explicit = arguments.get("folders")
            if bool(children_of) == bool(explicit):
                raise ValueError("Provide exactly one of 'children_of' or 'folders'.")

            targets: list[dict] = []  # {label, id|None, path|None}
            if children_of:
                parent_id, _ = await _resolve_folder(client, token, hub_id, project_id, children_of)
                contents = await get_all_folder_contents(
                    client, project_id, parent_id, b_hdrs, on_unauthorized=refresher
                )
                rx = re.compile(arguments["include_regex"]) if arguments.get("include_regex") else None
                for it in contents:
                    if it["type"] != "folders":
                        continue
                    nm = _folder_name(it["attributes"])
                    if rx and not rx.search(nm):
                        continue
                    if nm.lower() in exclude_lower:
                        continue
                    targets.append({"label": nm, "id": it["id"], "path": None})
            else:
                for f in explicit:
                    targets.append({"label": f, "id": None, "path": f})

            async def _list_one(t):
                try:
                    if t["id"]:
                        fid, fname = t["id"], t["label"]
                    else:
                        fid, fname = await _resolve_folder(client, token, hub_id, project_id, t["path"])
                    items = await get_all_folder_contents(
                        client, project_id, fid, b_hdrs, on_unauthorized=refresher
                    )
                    files = [i for i in items if i["type"] == "items"]
                    row = {
                        "folder": fname,
                        "folder_id": fid,
                        "file_count": len(files),
                    }
                    if want_subfolders:
                        def _sub(i):
                            s = {"name": _folder_name(i["attributes"]), "id": i["id"]}
                            if include_naming:
                                s["naming_standard_ids"] = _naming_standard_ids(i["attributes"])
                            return s
                        row["subfolders"] = [_sub(i) for i in items if i["type"] == "folders"]
                    if want_files:
                        if lean_files:
                            row["files"] = [{
                                "name": i.get("attributes", {}).get("displayName"),
                                "id": i["id"],
                            } for i in files]
                        else:
                            row["files"] = [{
                                "name": i.get("attributes", {}).get("displayName"),
                                "id": i["id"],
                                "last_modified": i.get("attributes", {}).get("lastModifiedTime"),
                                "created_by": i.get("attributes", {}).get("createUserName"),
                            } for i in files]
                    return ("ok", row)
                except APSQuotaError:
                    raise
                except Exception as e:
                    return ("error", {"folder": t["label"], "error": str(e)})

            outcomes = await _gather_bounded(max_conc, [lambda t=t: _list_one(t) for t in targets])
            results = [p for s, p in outcomes if s == "ok"]
            errors = [p for s, p in outcomes if s == "error"]
            # A non-empty folder is noteworthy (keep under 'changes'); failures are
            # carried by the always-present 'errors' array, so under 'summary' the
            # 'results' array is simply omitted (failure=None).
            payload = {
                "project": resolved_name,
                "summary": {"folders_listed": len(results), "errors": len(errors)},
            }
            _shape_bulk_response(
                payload, results, arguments.get("response_detail"),
                noteworthy=lambda r: r.get("file_count", 0) > 0 or bool(r.get("subfolders")),
            )
            payload["errors"] = errors
            return [TextContent(type="text", text=json.dumps(payload, indent=2))]

        if name == "audit_folder_naming_standards":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            b_hdrs = dict(hdrs)
            refresher = _bearer_refresher(b_hdrs)
            max_depth = arguments.get("max_depth")
            if max_depth is None:
                max_depth = 25
            sem = asyncio.Semaphore(max(1, arguments.get("max_concurrency") or 8))

            # Build the list of start folders, each with its own attributes (which
            # carry namingStandardIds) so the root of each subtree is audited too.
            starts: list[tuple[str, str, dict]] = []  # (folder_id, name, attrs)
            folder_arg = arguments.get("folder")
            if folder_arg:
                fid, _ = await _resolve_folder(client, token, hub_id, project_id, folder_arg)
                r = await _request_with_retry(
                    client, "get",
                    f"{APS_BASE}/data/v1/projects/{project_id}/folders/{fid}",
                    headers=b_hdrs, on_unauthorized=refresher,
                )
                r.raise_for_status()
                attrs = r.json().get("data", {}).get("attributes", {})
                starts.append((fid, _folder_name(attrs) or folder_arg, attrs))
            else:
                r = await client.get(
                    f"{APS_BASE}/project/v1/hubs/{hub_id}/projects/{project_id}/topFolders",
                    headers=hdrs,
                )
                r.raise_for_status()
                for f in r.json().get("data", []):
                    starts.append((f["id"], _folder_name(f["attributes"]), f["attributes"]))

            walked = await asyncio.gather(*[
                _walk_naming_standards(
                    client, project_id, fid, name_, attrs, b_hdrs, max_depth, sem,
                    on_unauthorized=refresher,
                )
                for fid, name_, attrs in starts
            ])
            rows = [row for sub in walked for row in sub]

            by_standard: dict[str, int] = {}
            for row in rows:
                for sid in row["naming_standard_ids"]:
                    by_standard[sid] = by_standard.get(sid, 0) + 1
            without = sum(1 for row in rows if not row["has_standard"])
            payload = {
                "project": resolved_name,
                "summary": {
                    "total_folders": len(rows),
                    "with_standard": len(rows) - without,
                    "without_standard": without,
                    "by_standard": by_standard,
                },
            }
            _shape_bulk_response(
                payload, rows, arguments.get("response_detail"),
                noteworthy=lambda r: not r["has_standard"],
            )
            return [TextContent(type="text", text=json.dumps(payload, indent=2))]

        if name == "bulk_create_folders":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            b_hdrs = {**hdrs, "Content-Type": "application/vnd.api+json"}
            refresher = _bearer_refresher(b_hdrs)

            skip_if_exists = arguments.get("skip_if_exists", True)
            dry_run = arguments.get("dry_run", True)
            cont = arguments.get("continue_on_error", True)
            max_conc = arguments.get("max_concurrency") or 8

            # Dedupe identical (parent, name) pairs (case-insensitive), keeping first.
            seen: set = set()
            deduped: list[dict] = []
            for it in (arguments.get("items") or []):
                parent = (it.get("parent") or "").strip()
                nm = (it.get("name") or "").strip()
                key = (parent, nm.lower())
                if not parent or not nm or key in seen:
                    continue
                seen.add(key)
                deduped.append({"parent": parent, "name": nm})

            # Resolve each unique parent once; cache its child names for skip_if_exists.
            parents: dict = {}
            for parent in {d["parent"] for d in deduped}:
                try:
                    pid, _ = await _resolve_folder(client, token, hub_id, project_id, parent)
                    names: set = set()
                    if skip_if_exists:
                        contents = await get_all_folder_contents(
                            client, project_id, pid, b_hdrs, on_unauthorized=refresher
                        )
                        for c in contents:
                            if c["type"] == "folders":
                                for k in ("name", "displayName"):
                                    v = c["attributes"].get(k)
                                    if v:
                                        names.add(v.lower())
                    parents[parent] = {"id": pid, "names": names, "error": None}
                except APSQuotaError:
                    raise
                except Exception as e:
                    parents[parent] = {"id": None, "names": set(), "error": str(e)}

            results = []
            to_create = []
            for d in deduped:
                p = parents[d["parent"]]
                if p["error"]:
                    results.append({"parent": d["parent"], "name": d["name"], "action": "error", "folder_id": None, "error": p["error"]})
                    continue
                if skip_if_exists and d["name"].lower() in p["names"]:
                    results.append({"parent": d["parent"], "name": d["name"], "action": ("would_exist" if dry_run else "exists"), "folder_id": None, "error": None})
                    continue
                if dry_run:
                    results.append({"parent": d["parent"], "name": d["name"], "action": "would_create", "folder_id": None, "error": None})
                    continue
                to_create.append(d)

            if to_create:
                async def _create_one(d):
                    p = parents[d["parent"]]
                    try:
                        r = await _request_with_retry(
                            client, "post", f"{APS_BASE}/data/v1/projects/{project_id}/folders",
                            headers=b_hdrs, json=_folder_create_payload(d["name"], p["id"]),
                            on_unauthorized=refresher,
                        )
                        if not r.is_success:
                            msg = f"HTTP {r.status_code}: {json.dumps(_error_body(r))[:300]}"
                            if not cont:
                                raise RuntimeError(msg)
                            return {"parent": d["parent"], "name": d["name"], "action": "error", "folder_id": None, "error": msg}
                        return {"parent": d["parent"], "name": d["name"], "action": "created", "folder_id": r.json().get("data", {}).get("id"), "error": None}
                    except APSQuotaError:
                        raise
                    except Exception as e:
                        if not cont:
                            raise
                        return {"parent": d["parent"], "name": d["name"], "action": "error", "folder_id": None, "error": str(e)}

                results.extend(await _gather_bounded(max_conc, [lambda d=d: _create_one(d) for d in to_create]))

            summary = {"created": 0, "exists": 0, "errors": 0}
            for r in results:
                a = r["action"]
                if a in ("created", "would_create"):
                    summary["created"] += 1
                elif a in ("exists", "would_exist"):
                    summary["exists"] += 1
                else:
                    summary["errors"] += 1
            return [TextContent(type="text", text=json.dumps({
                "dry_run": dry_run, "project": resolved_name,
                "summary": summary, "results": results,
            }, indent=2))]

        if name == "bulk_delete_folders":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            b_hdrs = {**hdrs, "Content-Type": "application/vnd.api+json"}
            refresher = _bearer_refresher(b_hdrs)

            dry_run = arguments.get("dry_run", True)
            cont = arguments.get("continue_on_error", True)
            max_conc = arguments.get("max_concurrency") or 8

            def _err_row(target, fid, fname, exc):
                return {"folder": fname or target, "folder_id": fid, "action": "error",
                        "file_count": 0, "sample_files": [], "error": str(exc)}

            def _not_found(target):
                return {"folder": target, "folder_id": None, "action": "not_found",
                        "file_count": 0, "sample_files": [], "error": None}

            async def _del_one(target):
                # Resolve (path or URN). Misses → not_found; other failures → error.
                try:
                    fid, fname = await _resolve_folder(client, token, hub_id, project_id, target)
                except APSQuotaError:
                    raise
                except ValueError as e:
                    if "not found" in str(e).lower():
                        return _not_found(target)
                    if not cont:
                        raise
                    return _err_row(target, None, None, e)
                except httpx.HTTPStatusError as e:
                    if e.response is not None and e.response.status_code == 404:
                        return _not_found(target)
                    if not cont:
                        raise
                    return _err_row(target, None, None, e)
                except Exception as e:
                    if not cont:
                        raise
                    return _err_row(target, None, None, e)

                try:
                    count, sample = await _subtree_file_info(
                        client, project_id, fid, b_hdrs, on_unauthorized=refresher
                    )
                    if count > 0:
                        return {"folder": fname, "folder_id": fid, "action": "skipped_has_files",
                                "file_count": count, "sample_files": sample, "error": None}
                    if dry_run:
                        return {"folder": fname, "folder_id": fid, "action": "would_delete",
                                "file_count": 0, "sample_files": [], "error": None}
                    r = await _request_with_retry(
                        client, "patch", f"{APS_BASE}/data/v1/projects/{project_id}/folders/{fid}",
                        headers=b_hdrs, json=_folder_hide_payload(fid), on_unauthorized=refresher,
                    )
                    if not r.is_success:
                        msg = f"HTTP {r.status_code}: {json.dumps(_error_body(r))[:300]}"
                        if not cont:
                            raise RuntimeError(msg)
                        return _err_row(target, fid, fname, msg)
                    return {"folder": fname, "folder_id": fid, "action": "deleted",
                            "file_count": 0, "sample_files": [], "error": None}
                except APSQuotaError:
                    raise
                except Exception as e:
                    if not cont:
                        raise
                    return _err_row(target, fid, fname, e)

            rows = await _gather_bounded(max_conc, [lambda t=t: _del_one(t) for t in (arguments.get("folders") or [])])
            summary = {"deleted": 0, "skipped_has_files": 0, "not_found": 0, "errors": 0}
            for r in rows:
                a = r["action"]
                if a in ("deleted", "would_delete"):
                    summary["deleted"] += 1
                elif a == "skipped_has_files":
                    summary["skipped_has_files"] += 1
                elif a == "not_found":
                    summary["not_found"] += 1
                else:
                    summary["errors"] += 1
            payload = {"dry_run": dry_run, "project": resolved_name, "summary": summary}
            _shape_bulk_response(
                payload, rows, arguments.get("response_detail"),
                noteworthy=lambda r: r["action"] in ("skipped_has_files", "error"),
            )
            return [TextContent(type="text", text=json.dumps(payload, indent=2))]

        if name == "bulk_move_files":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            b_hdrs = {**hdrs, "Content-Type": "application/vnd.api+json"}
            refresher = _bearer_refresher(b_hdrs)

            dry_run = arguments.get("dry_run", True)
            cont = arguments.get("continue_on_error", True)
            max_conc = arguments.get("max_concurrency") or 8
            items = arguments.get("items") or []

            # Resolve + list every unique source/destination folder once. The
            # files map enables source-by-name lookup AND 'already_there' idempotency.
            unique_folders: set = set()
            for it in items:
                if it.get("destination"):
                    unique_folders.add(it["destination"])
                if it.get("source"):
                    unique_folders.add(it["source"])
            fcache: dict = {}
            for s in unique_folders:
                try:
                    fid, _ = await _resolve_folder(client, token, hub_id, project_id, s)
                    contents = await get_all_folder_contents(
                        client, project_id, fid, b_hdrs, on_unauthorized=refresher
                    )
                    by_name: dict = {}
                    ids: set = set()
                    for i in contents:
                        if i["type"] == "items":
                            by_name[(i["attributes"].get("displayName") or "").lower()] = i["id"]
                            ids.add(i["id"])
                    fcache[s] = {"id": fid, "error": None, "by_name": by_name, "ids": ids}
                except APSQuotaError:
                    raise
                except Exception as e:
                    fcache[s] = {"id": None, "error": str(e), "by_name": {}, "ids": set()}

            def _mv_row(it, item_id, action, error=None):
                return {"file": it.get("name") or item_id, "item_id": item_id,
                        "from": it.get("source"), "to": it.get("destination"),
                        "action": action, "error": error}

            results = []
            to_move = []  # (it, item_id, dest_id)
            for it in items:
                dest = it.get("destination")
                dentry = fcache.get(dest)
                if not dest or dentry is None or dentry["error"]:
                    results.append(_mv_row(it, it.get("item_id"), "error",
                                           (dentry["error"] if dentry else "destination missing")))
                    continue
                item_id = it.get("item_id")
                if item_id:
                    if item_id in dentry["ids"]:
                        results.append(_mv_row(it, item_id, "already_there"))
                        continue
                else:
                    src, nm = it.get("source"), it.get("name")
                    if not src or not nm:
                        results.append(_mv_row(it, None, "error", "Provide item_id or source+name."))
                        continue
                    sentry = fcache.get(src)
                    if sentry is None or sentry["error"]:
                        results.append(_mv_row(it, None, "error", sentry["error"] if sentry else "source missing"))
                        continue
                    key = nm.strip().lower()
                    if key in sentry["by_name"]:
                        item_id = sentry["by_name"][key]
                    elif key in dentry["by_name"]:
                        results.append(_mv_row(it, dentry["by_name"][key], "already_there"))
                        continue
                    else:
                        results.append(_mv_row(it, None, "not_found"))
                        continue
                if dry_run:
                    results.append(_mv_row(it, item_id, "would_move"))
                    continue
                to_move.append((it, item_id, dentry["id"]))

            if to_move:
                async def _move_one(it, item_id, dest_id):
                    try:
                        r = await _request_with_retry(
                            client, "patch", f"{APS_BASE}/data/v1/projects/{project_id}/items/{item_id}",
                            headers=b_hdrs, json=_reparent_payload("items", item_id, dest_id),
                            on_unauthorized=refresher,
                        )
                        if r.status_code == 403:
                            return _mv_row(it, item_id, "skipped_unmovable",
                                           "403 — likely a cloud-workshared C4R model; move it in the Revit/ACC UI.")
                        if not r.is_success:
                            msg = f"HTTP {r.status_code}: {json.dumps(_error_body(r))[:300]}"
                            if not cont:
                                raise RuntimeError(msg)
                            return _mv_row(it, item_id, "error", msg)
                        return _mv_row(it, item_id, "moved")
                    except APSQuotaError:
                        raise
                    except Exception as e:
                        if not cont:
                            raise
                        return _mv_row(it, item_id, "error", str(e))

                results.extend(await _gather_bounded(max_conc, [lambda a=a: _move_one(*a) for a in to_move]))

            summary = {"moved": 0, "already_there": 0, "skipped_unmovable": 0, "not_found": 0, "errors": 0}
            for r in results:
                a = r["action"]
                if a in ("moved", "would_move"):
                    summary["moved"] += 1
                elif a == "already_there":
                    summary["already_there"] += 1
                elif a == "skipped_unmovable":
                    summary["skipped_unmovable"] += 1
                elif a == "not_found":
                    summary["not_found"] += 1
                else:
                    summary["errors"] += 1
            payload = {"dry_run": dry_run, "project": resolved_name, "summary": summary}
            _shape_bulk_response(
                payload, results, arguments.get("response_detail"),
                noteworthy=lambda r: r["action"] in ("error", "skipped_unmovable", "not_found"),
            )
            return [TextContent(type="text", text=json.dumps(payload, indent=2))]

        if name == "bulk_move_folders":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            b_hdrs = {**hdrs, "Content-Type": "application/vnd.api+json"}
            refresher = _bearer_refresher(b_hdrs)

            dry_run = arguments.get("dry_run", True)
            cont = arguments.get("continue_on_error", True)
            max_conc = arguments.get("max_concurrency") or 8
            items = arguments.get("items") or []

            # Resolve + list every unique destination once; its subfolder ids give
            # 'already_there' idempotency.
            dcache: dict = {}
            for s in {it["destination"] for it in items if it.get("destination")}:
                try:
                    did, _ = await _resolve_folder(client, token, hub_id, project_id, s)
                    contents = await get_all_folder_contents(
                        client, project_id, did, b_hdrs, on_unauthorized=refresher
                    )
                    dcache[s] = {"id": did, "error": None,
                                 "sub_ids": {i["id"] for i in contents if i["type"] == "folders"}}
                except APSQuotaError:
                    raise
                except Exception as e:
                    dcache[s] = {"id": None, "error": str(e), "sub_ids": set()}

            def _mvf_row(folder_label, fid, dest, action, error=None):
                return {"folder": folder_label, "folder_id": fid, "to": dest,
                        "action": action, "error": error}

            async def _movef_one(it):
                folder, dest = it.get("folder"), it.get("destination")
                dentry = dcache.get(dest)
                if not folder or not dest or dentry is None or dentry["error"]:
                    return _mvf_row(folder, None, dest, "error",
                                    (dentry["error"] if dentry else "destination missing"))
                try:
                    fid, fname = await _resolve_folder(client, token, hub_id, project_id, folder)
                except APSQuotaError:
                    raise
                except ValueError as e:
                    if "not found" in str(e).lower():
                        return _mvf_row(folder, None, dest, "not_found")
                    if not cont:
                        raise
                    return _mvf_row(folder, None, dest, "error", str(e))
                except httpx.HTTPStatusError as e:
                    if e.response is not None and e.response.status_code == 404:
                        return _mvf_row(folder, None, dest, "not_found")
                    if not cont:
                        raise
                    return _mvf_row(folder, None, dest, "error", str(e))
                except Exception as e:
                    if not cont:
                        raise
                    return _mvf_row(folder, None, dest, "error", str(e))

                if fid in dentry["sub_ids"]:
                    return _mvf_row(fname, fid, dest, "already_there")
                if dry_run:
                    return _mvf_row(fname, fid, dest, "would_move")
                try:
                    r = await _request_with_retry(
                        client, "patch", f"{APS_BASE}/data/v1/projects/{project_id}/folders/{fid}",
                        headers=b_hdrs, json=_reparent_payload("folders", fid, dentry["id"]),
                        on_unauthorized=refresher,
                    )
                    if not r.is_success:
                        msg = f"HTTP {r.status_code}: {json.dumps(_error_body(r))[:300]}"
                        if not cont:
                            raise RuntimeError(msg)
                        return _mvf_row(fname, fid, dest, "error", msg)
                    return _mvf_row(fname, fid, dest, "moved")
                except APSQuotaError:
                    raise
                except Exception as e:
                    if not cont:
                        raise
                    return _mvf_row(fname, fid, dest, "error", str(e))

            rows = await _gather_bounded(max_conc, [lambda it=it: _movef_one(it) for it in items])
            summary = {"moved": 0, "already_there": 0, "not_found": 0, "errors": 0}
            for r in rows:
                a = r["action"]
                if a in ("moved", "would_move"):
                    summary["moved"] += 1
                elif a == "already_there":
                    summary["already_there"] += 1
                elif a == "not_found":
                    summary["not_found"] += 1
                else:
                    summary["errors"] += 1
            payload = {"dry_run": dry_run, "project": resolved_name, "summary": summary}
            _shape_bulk_response(
                payload, rows, arguments.get("response_detail"),
                noteworthy=lambda r: r["action"] in ("error", "not_found"),
            )
            return [TextContent(type="text", text=json.dumps(payload, indent=2))]

        if name == "list_issues":
            project_id, resolved_name = await _resolve_issue_project(client, token, arguments)
            issue_hdrs = {**hdrs, "x-ads-region": ISSUES_REGION}
            params = {}
            filter_map = {
                "status": "filter[status]",
                "search": "filter[search]",
                "display_id": "filter[displayId]",
                "assigned_to": "filter[assignedTo]",
                "created_by": "filter[createdBy]",
                "due_date": "filter[dueDate]",
                "issue_type_id": "filter[issueTypeId]",
                "issue_subtype_id": "filter[issueSubtypeId]",
                "linked_document_urn": "filter[linkedDocumentUrn]",
                "sort_by": "sortBy",
                "fields": "fields",
            }
            for arg_key, q_key in filter_map.items():
                val = arguments.get(arg_key)
                if val is not None and val != "":
                    params[q_key] = val
            if arguments.get("deleted") is not None:
                params["filter[deleted]"] = str(arguments["deleted"]).lower()
            issues = await _get_all_issues(
                client,
                f"{APS_BASE}/construction/issues/v1/projects/{project_id}/issues",
                issue_hdrs, params, page_limit=100,
            )
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "result_count": len(issues),
                "issues": issues,
            }, indent=2))]

        if name == "create_issue":
            project_id, resolved_name = await _resolve_issue_project(client, token, arguments)
            issue_hdrs = {**hdrs, "x-ads-region": ISSUES_REGION, "Content-Type": "application/json"}
            body = {
                "title": arguments["title"],
                "issueSubtypeId": arguments["issue_subtype_id"],
                "status": arguments["status"],
            }
            body_map = {
                "description": "description",
                "assigned_to": "assignedTo",
                "assigned_to_type": "assignedToType",
                "due_date": "dueDate",
                "start_date": "startDate",
                "location_id": "locationId",
                "location_details": "locationDetails",
                "root_cause_id": "rootCauseId",
                "published": "published",
                "watchers": "watchers",
                "custom_attributes": "customAttributes",
                "gps_coordinates": "gpsCoordinates",
            }
            for arg_key, body_key in body_map.items():
                val = arguments.get(arg_key)
                if val is not None:
                    body[body_key] = val
            r = await client.post(
                f"{APS_BASE}/construction/issues/v1/projects/{project_id}/issues",
                headers=issue_hdrs, json=body,
            )
            if not r.is_success:
                return [TextContent(type="text", text=json.dumps(
                    {"error": r.status_code, "body": _error_body(r)}, indent=2))]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "status": "created",
                "issue": r.json(),
            }, indent=2))]

        if name == "list_issue_types":
            project_id, resolved_name = await _resolve_issue_project(client, token, arguments)
            issue_hdrs = {**hdrs, "x-ads-region": ISSUES_REGION}
            params = {}
            if arguments.get("include_subtypes", True):
                params["include"] = "subtypes"
            if arguments.get("is_active") is not None:
                params["filter[isActive]"] = str(arguments["is_active"]).lower()
            types = await _get_all_issues(
                client,
                f"{APS_BASE}/construction/issues/v1/projects/{project_id}/issue-types",
                issue_hdrs, params, page_limit=200,
            )
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "result_count": len(types),
                "types": types,
            }, indent=2))]

        if name == "list_issue_attribute_definitions":
            project_id, resolved_name = await _resolve_issue_project(client, token, arguments)
            issue_hdrs = {**hdrs, "x-ads-region": ISSUES_REGION}
            params = {}
            if arguments.get("data_type"):
                params["filter[dataType]"] = arguments["data_type"]
            definitions = await _get_all_issues(
                client,
                f"{APS_BASE}/construction/issues/v1/projects/{project_id}/issue-attribute-definitions",
                issue_hdrs, params, page_limit=200,
            )
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "result_count": len(definitions),
                "definitions": definitions,
            }, indent=2))]

        if name == "list_issue_attribute_mappings":
            project_id, resolved_name = await _resolve_issue_project(client, token, arguments)
            issue_hdrs = {**hdrs, "x-ads-region": ISSUES_REGION}
            params = {}
            if arguments.get("attribute_definition_id"):
                params["filter[attributeDefinitionId]"] = arguments["attribute_definition_id"]
            if arguments.get("mapped_item_id"):
                params["filter[mappedItemId]"] = arguments["mapped_item_id"]
            mappings = await _get_all_issues(
                client,
                f"{APS_BASE}/construction/issues/v1/projects/{project_id}/issue-attribute-mappings",
                issue_hdrs, params, page_limit=200,
            )
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "result_count": len(mappings),
                "mappings": mappings,
            }, indent=2))]

        if name == "get_issue":
            project_id, resolved_name = await _resolve_issue_project(client, token, arguments)
            issue_hdrs = {**hdrs, "x-ads-region": ISSUES_REGION}
            issue_id = await _resolve_issue_ref(client, issue_hdrs, project_id, arguments)
            r = await client.get(
                f"{APS_BASE}/construction/issues/v1/projects/{project_id}/issues/{issue_id}",
                headers=issue_hdrs,
            )
            if not r.is_success:
                return [TextContent(type="text", text=json.dumps(
                    {"error": r.status_code, "body": _error_body(r)}, indent=2))]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "issue": r.json(),
            }, indent=2))]

        if name == "update_issue":
            project_id, resolved_name = await _resolve_issue_project(client, token, arguments)
            issue_hdrs = {**hdrs, "x-ads-region": ISSUES_REGION, "Content-Type": "application/json"}
            issue_id = await _resolve_issue_ref(client, issue_hdrs, project_id, arguments)
            body = {}
            body_map = {
                "title": "title",
                "description": "description",
                "issue_subtype_id": "issueSubtypeId",
                "status": "status",
                "assigned_to": "assignedTo",
                "assigned_to_type": "assignedToType",
                "due_date": "dueDate",
                "start_date": "startDate",
                "location_id": "locationId",
                "location_details": "locationDetails",
                "root_cause_id": "rootCauseId",
                "published": "published",
                "watchers": "watchers",
                "custom_attributes": "customAttributes",
                "gps_coordinates": "gpsCoordinates",
            }
            for arg_key, body_key in body_map.items():
                val = arguments.get(arg_key)
                if val is not None:
                    body[body_key] = val
            if not body:
                raise ValueError("Nothing to update — supply at least one field to change.")
            r = await client.patch(
                f"{APS_BASE}/construction/issues/v1/projects/{project_id}/issues/{issue_id}",
                headers=issue_hdrs, json=body,
            )
            if not r.is_success:
                return [TextContent(type="text", text=json.dumps(
                    {"error": r.status_code, "body": _error_body(r)}, indent=2))]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "status": "updated",
                "issue": r.json(),
            }, indent=2))]

        if name == "list_workflows":
            bare_id, resolved_name = await _resolve_review_project(client, token, arguments)
            wf_hdrs = {**hdrs, "x-ads-region": REVIEWS_REGION}
            params: dict = {}
            if arguments.get("status"):
                params["filter[status]"] = arguments["status"]
            if arguments.get("initiator") is not None:
                params["filter[initiator]"] = str(arguments["initiator"]).lower()
            if arguments.get("sort"):
                params["sort"] = arguments["sort"]
            workflows = await _get_all_issues(
                client, WORKFLOWS_URL.format(pid=bare_id), wf_hdrs, params, page_limit=50,
            )
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "result_count": len(workflows),
                "workflows": workflows,
            }, indent=2))]

        if name == "get_workflow":
            bare_id, resolved_name = await _resolve_review_project(client, token, arguments)
            wf_hdrs = {**hdrs, "x-ads-region": REVIEWS_REGION}
            workflow_id = await _resolve_workflow_ref(client, wf_hdrs, bare_id, arguments)
            r = await client.get(
                f"{WORKFLOWS_URL.format(pid=bare_id)}/{workflow_id}", headers=wf_hdrs,
            )
            if not r.is_success:
                return [TextContent(type="text", text=json.dumps(
                    {"error": r.status_code, "body": _error_body(r)}, indent=2))]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "workflow": r.json(),
            }, indent=2))]

        if name == "create_workflow":
            bare_id, resolved_name = await _resolve_review_project(client, token, arguments)
            wf_hdrs = {**hdrs, "x-ads-region": REVIEWS_REGION, "Content-Type": "application/json"}
            directory = await _build_project_directory(client, token, bare_id)
            body = _workflow_create_payload(arguments, directory)
            r = await client.post(
                WORKFLOWS_URL.format(pid=bare_id), headers=wf_hdrs, json=body,
            )
            if not r.is_success:
                return [TextContent(type="text", text=json.dumps(
                    {"error": r.status_code, "body": _error_body(r)}, indent=2))]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "status": "created",
                "workflow": r.json(),
            }, indent=2))]

        if name == "bulk_create_workflows":
            bare_id, resolved_name = await _resolve_review_project(client, token, arguments)
            wf_hdrs = {**hdrs, "x-ads-region": REVIEWS_REGION, "Content-Type": "application/json"}
            specs = arguments.get("workflows") or []
            dry_run = arguments.get("dry_run", True)
            continue_on_error = arguments.get("continue_on_error", True)
            max_concurrency = arguments.get("max_concurrency", 8)
            url = WORKFLOWS_URL.format(pid=bare_id)
            directory = await _build_project_directory(client, token, bare_id)

            # Build payloads up front so a bad spec is reported without a POST.
            prepared: list[dict] = []
            for spec in specs:
                wf_name = spec.get("name")
                try:
                    prepared.append({"name": wf_name, "payload": _workflow_create_payload(spec, directory)})
                except ValueError as e:
                    prepared.append({"name": wf_name, "error": str(e)})

            if dry_run:
                results = [
                    {"name": p["name"], "action": "error", "message": p["error"]}
                    if "error" in p else
                    {"name": p["name"], "action": "would_create"}
                    for p in prepared
                ]
            else:
                async def _post_one(p: dict) -> dict:
                    if "error" in p:
                        return {"name": p["name"], "action": "error", "message": p["error"]}
                    try:
                        resp = await _request_with_retry(
                            client, "post", url, headers=wf_hdrs, json=p["payload"],
                            raise_on_exhausted=False,
                        )
                    except Exception as e:  # noqa: BLE001
                        if not continue_on_error:
                            raise
                        return {"name": p["name"], "action": "error", "message": str(e)}
                    if resp.status_code == 409:
                        return {"name": p["name"], "action": "already_exists"}
                    if not resp.is_success:
                        return {"name": p["name"], "action": "error",
                                "message": json.dumps(_error_body(resp))}
                    created = resp.json()
                    return {"name": p["name"], "action": "created", "workflow_id": created.get("id")}

                results = await _gather_bounded(
                    max_concurrency, [lambda p=p: _post_one(p) for p in prepared]
                )

            counts: dict = {}
            for r in results:
                counts[r["action"]] = counts.get(r["action"], 0) + 1
            payload: dict = {
                "project": resolved_name,
                "dry_run": dry_run,
                "total": len(results),
                "summary": counts,
            }
            if not dry_run:
                payload["audit_file"] = _write_audit_csv(results, "bulk_create_workflows")
            _shape_bulk_response(
                payload, results, arguments.get("response_detail"),
                noteworthy=lambda r: r["action"] in ("error", "already_exists"),
            )
            return [TextContent(type="text", text=json.dumps(payload, indent=2))]

        if name == "list_reviews":
            bare_id, resolved_name = await _resolve_review_project(client, token, arguments)
            rv_hdrs = {**hdrs, "x-ads-region": REVIEWS_REGION}
            params = _review_list_params(arguments)
            if arguments.get("workflow_name") and not arguments.get("workflow_id"):
                params["filter[workflowId]"] = await _resolve_workflow_ref(
                    client, rv_hdrs, bare_id, {"name": arguments["workflow_name"]},
                )
            reviews = await _get_all_issues(
                client, REVIEWS_URL.format(pid=bare_id), rv_hdrs, params, page_limit=50,
            )
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "result_count": len(reviews),
                "reviews": reviews,
            }, indent=2))]

        if name == "get_review":
            bare_id, resolved_name = await _resolve_review_project(client, token, arguments)
            rv_hdrs = {**hdrs, "x-ads-region": REVIEWS_REGION}
            review_id = await _resolve_review_ref(client, rv_hdrs, bare_id, arguments)
            review_url = f"{REVIEWS_URL.format(pid=bare_id)}/{review_id}"
            r = await client.get(review_url, headers=rv_hdrs)
            if not r.is_success:
                return [TextContent(type="text", text=json.dumps(
                    {"error": r.status_code, "body": _error_body(r)}, indent=2))]
            payload = {"project": resolved_name, "review": r.json()}
            include = set(arguments.get("include") or [])
            if "progress" in include:
                payload["progress"] = await _get_all_issues(
                    client, f"{review_url}/progress", rv_hdrs, page_limit=50,
                )
            if "versions" in include:
                v_params = {}
                if arguments.get("approve_status"):
                    v_params["filter[approveStatus]"] = list(arguments["approve_status"])
                payload["versions"] = await _get_all_issues(
                    client, f"{review_url}/versions", rv_hdrs, v_params, page_limit=50,
                )
            if "workflow" in include:
                wr = await client.get(f"{review_url}/workflow", headers=rv_hdrs)
                payload["workflow"] = (
                    wr.json() if wr.is_success
                    else {"error": wr.status_code, "body": _error_body(wr)}
                )
            return [TextContent(type="text", text=json.dumps(payload, indent=2))]

        if name == "create_review":
            hub_id, project_id, resolved_name = await _resolve_project_arg(client, token, arguments)
            bare_id = _to_bare_id(project_id)
            rv_hdrs = {**hdrs, "x-ads-region": REVIEWS_REGION, "Content-Type": "application/json"}
            if not arguments.get("workflow_id") and not arguments.get("workflow_name"):
                raise ValueError("Provide 'workflow_id' or 'workflow_name'.")
            workflow_id = await _resolve_workflow_ref(client, rv_hdrs, bare_id, {
                "workflow_id": arguments.get("workflow_id"),
                "name": arguments.get("workflow_name"),
            })
            file_versions = await _resolve_review_file_versions(
                client, token, hub_id, project_id, hdrs, arguments,
            )
            directory = (
                await _build_project_directory(client, token, bare_id)
                if _workflow_options_need_directory(arguments) else None
            )
            step_ids_by_name = None
            if any(s.get("step_name") and not (s.get("id") or s.get("step_id"))
                   for s in _review_step_overrides(arguments)):
                wr = await client.get(
                    f"{WORKFLOWS_URL.format(pid=bare_id)}/{workflow_id}", headers=rv_hdrs,
                )
                wr.raise_for_status()
                step_ids_by_name = _workflow_step_ids_by_name(wr.json())
            copy_folder_urn = None
            if arguments.get("copy_to_folder"):
                copy_folder_urn, _ = await _resolve_folder(
                    client, token, hub_id, project_id, arguments["copy_to_folder"],
                )
            body = _review_create_payload(
                arguments, workflow_id, file_versions, directory,
                step_ids_by_name, copy_folder_urn,
            )
            if arguments.get("dry_run", False):
                return [TextContent(type="text", text=json.dumps({
                    "project": resolved_name,
                    "dry_run": True,
                    "status": "would_create",
                    "request_body": body,
                }, indent=2))]
            r = await client.post(REVIEWS_URL.format(pid=bare_id), headers=rv_hdrs, json=body)
            if not r.is_success:
                return [TextContent(type="text", text=json.dumps(
                    {"error": r.status_code, "body": _error_body(r)}, indent=2))]
            return [TextContent(type="text", text=json.dumps({
                "project": resolved_name,
                "status": "created",
                "review": r.json(),
            }, indent=2))]

    raise ValueError(f"Unknown tool: {name}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main():
    async with stdio_server() as (r, w):
        await app.run(r, w, app.create_initialization_options())


def _auth_cli(command: str, client_id: str) -> int:
    """`forma-mcp auth <command>`: manage the credentials stored in the OS keychain."""
    if command == "status":
        kr = _keyring()
        backend = type(kr.get_keyring()).__name__ if kr else "none (plaintext-file fallback)"
        if os.environ.get("APS_CLIENT_SECRET") and not _require_keychain():
            secret_src = "APS_CLIENT_SECRET environment variable"
        elif client_id and _kr_get("client_secret", client_id):
            secret_src = "OS keychain"
        else:
            secret_src = "MISSING"
        if client_id and _kr_get(_refresh_token_key(), client_id):
            token_src = "OS keychain"
        elif _read_plaintext_refresh_token():
            token_src = f"plaintext file ({_token_file()})"
        else:
            token_src = "none (browser login on next use)"
        print(f"keychain backend : {backend}")
        print(f"client id        : {client_id or 'MISSING (set APS_CLIENT_ID or pass --client-id)'}")
        print(f"client secret    : {secret_src}")
        print(f"refresh token    : {token_src}")
        print(f"keychain-only    : {'on (default)' if _require_keychain() else 'off (FORMA_MCP_REQUIRE_KEYCHAIN=0)'}")
        print(f"mode             : {'READ-ONLY' if _read_only() else 'read/write'} "
              f"(scopes: {_user_scopes()})")
        warning = _env_secret_warning()
        if warning:
            print(f"WARNING          : {warning}")
        return 0

    if command == "logout":
        _clear_tokens(client_id or None)
        print("Stored login removed; the next tool call opens a browser login.")
        return 0

    if not client_id:
        print("forma-mcp: no client id — set APS_CLIENT_ID or pass --client-id.", file=sys.stderr)
        return 2
    if not _keyring():
        hint = ("keychain-only mode (the default) also disables the APS_CLIENT_SECRET "
                "fallback; set FORMA_MCP_REQUIRE_KEYCHAIN=0 to use it." if _require_keychain()
                else "keep the secret in APS_CLIENT_SECRET instead.")
        print(f"forma-mcp: no OS keychain available — {hint}", file=sys.stderr)
        return 1

    if command == "set-secret":
        secret = getpass.getpass(f"APS client secret for {client_id}: ").strip()
        if not secret:
            print("forma-mcp: empty secret, nothing stored.", file=sys.stderr)
            return 1
        if not _kr_set("client_secret", secret, client_id):
            print("forma-mcp: could not write to the OS keychain.", file=sys.stderr)
            return 1
        print("Client secret stored in the OS keychain. You can now remove APS_CLIENT_SECRET "
              "from your MCP server config.")
        return 0

    if command == "delete-secret":
        if _kr_delete("client_secret", client_id):
            print("Client secret removed from the OS keychain.")
        else:
            print("No client secret was stored for this client id.")
        return 0

    raise ValueError(f"Unknown auth command: {command}")


def run(argv: list[str] | None = None):
    """Console-script entry point (`forma-mcp`, e.g. via `uvx`).

    With no arguments it serves MCP over stdio; `forma-mcp auth ...` manages credentials."""
    parser = argparse.ArgumentParser(prog="forma-mcp", description="Forma / ACC MCP server")
    parser.add_argument("--read-only", action="store_true",
                        help="request read-only OAuth scopes (same as FORMA_MCP_READ_ONLY=1)")
    sub = parser.add_subparsers(dest="command")
    auth = sub.add_parser("auth", help="manage stored credentials (OS keychain)")
    auth.add_argument("action", choices=["set-secret", "delete-secret", "logout", "status"])
    auth.add_argument("--read-only", action="store_true", dest="auth_read_only",
                      help="act on the read-only login (same as FORMA_MCP_READ_ONLY=1)")
    auth.add_argument("--client-id", default=os.environ.get("APS_CLIENT_ID", ""),
                      help="APS client id (defaults to APS_CLIENT_ID)")
    args = parser.parse_args(argv)
    if args.read_only or getattr(args, "auth_read_only", False):
        os.environ["FORMA_MCP_READ_ONLY"] = "1"
    if args.command == "auth":
        sys.exit(_auth_cli(args.action, args.client_id.strip()))

    missing = []
    if not os.environ.get("APS_CLIENT_ID"):
        missing.append("APS_CLIENT_ID")
    elif not _client_secret():
        missing.append("client secret (OS keychain)" if _require_keychain() else "APS_CLIENT_SECRET")
    if missing:
        sys.exit(
            f"forma-mcp: missing {', '.join(missing)}. Set APS_CLIENT_ID in your MCP server config "
            "and store the secret in the OS keychain with `forma-mcp auth set-secret`"
            + (". On a machine with no OS keychain, set FORMA_MCP_REQUIRE_KEYCHAIN=0 and "
               "APS_CLIENT_SECRET instead." if _require_keychain()
               else " (or set APS_CLIENT_SECRET in the config).")
        )
    warning = _env_secret_warning()
    if warning:
        print(f"[forma-mcp] WARNING: {warning}", file=sys.stderr, flush=True)
    if _read_only():
        print(f"[forma-mcp] READ-ONLY mode (scopes: {_user_scopes()}); APS rejects writes.",
              file=sys.stderr, flush=True)
    asyncio.run(main())


if __name__ == "__main__":
    run()
