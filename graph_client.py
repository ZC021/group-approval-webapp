"""MS Graph client for SaaS group approval — delegated OAuth auth.

Operator signs in with browser or device code; group changes are made on behalf
of the signed-in operator's delegated permissions. Tokens are cached locally
(mode 600) and never logged.
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.parse
import urllib.request
import urllib.error
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent
CONFIG_DIR = ROOT / "config"
ENV_FILE = CONFIG_DIR / "entra.env"
TOKEN_CACHE = ROOT / "data" / ".token_cache.json"   # mode 600, gitignored (data/)
GRAPH_BASE = "https://graph.microsoft.com/v1.0"
SCOPE = "https://graph.microsoft.com/.default offline_access"
# Authorization-Code (browser SSO) scope: identity + Graph + refresh.
AUTH_SCOPE = "openid profile offline_access https://graph.microsoft.com/.default"


class GraphError(RuntimeError):
    pass


def load_config(env_path: Path = ENV_FILE) -> dict[str, str]:
    if not env_path.exists():
        example = Path(str(env_path) + ".example")
        if example.exists():
            env_path = example
        else:
            return {}
    cfg: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip()
    return cfg


def _token_url(cfg: dict) -> str:
    return "https://login.microsoftonline.com/" + cfg["ENTRA_TENANT_ID"] + "/oauth2/v2.0/"


def _client_secret(cfg: dict) -> str:
    """Confidential-client secret for Authorization-Code/refresh. Empty if not configured."""
    f = cfg.get("ENTRA_CLIENT_SECRET_FILE", "").strip()
    if f and os.path.exists(f):
        try:
            return open(f, encoding="utf-8").read().strip()
        except Exception:
            return ""
    return cfg.get("ENTRA_CLIENT_SECRET", "").strip()


def _post_form(url: str, fields: dict) -> dict:
    body = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            raise GraphError("HTTP %s" % e.code)


def _decode_claims(token: str) -> dict:
    try:
        pl = token.split(".")[1]; pl += "=" * (-len(pl) % 4)
        return json.loads(base64.urlsafe_b64decode(pl.encode()).decode("utf-8"))
    except Exception:
        return {}


# ---- authorization-code (browser SSO) login ----
def authorize_url(cfg: dict, redirect_uri: str, state: str) -> str:
    """Microsoft sign-in URL to redirect the operator's browser to."""
    params = {
        "client_id": cfg["ENTRA_CLIENT_ID"],
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": AUTH_SCOPE,
        "state": state,
    }
    return _token_url(cfg) + "authorize?" + urllib.parse.urlencode(params)


def exchange_code(cfg: dict, code: str, redirect_uri: str) -> dict:
    """Exchange the auth code for tokens; caches them for Graph. Returns identity or error."""
    fields = {
        "grant_type": "authorization_code",
        "client_id": cfg["ENTRA_CLIENT_ID"],
        "code": code,
        "redirect_uri": redirect_uri,
        "scope": AUTH_SCOPE,
    }
    sec = _client_secret(cfg)
    if sec:
        fields["client_secret"] = sec
    d = _post_form(_token_url(cfg) + "token", fields)
    if d.get("access_token"):
        _save_tokens(d)
        claims = _decode_claims(d["access_token"])
        return {"ok": True, "upn": (claims.get("upn") or claims.get("preferred_username") or ""), "name": claims.get("name", "")}
    return {"ok": False, "error": d.get("error", ""), "desc": (d.get("error_description", "") or "")[:300]}


# ---- device-code delegated login ----
def device_code_initiate(cfg: dict) -> dict:
    d = _post_form(_token_url(cfg) + "devicecode", {"client_id": cfg["ENTRA_CLIENT_ID"], "scope": SCOPE})
    if "device_code" not in d:
        raise GraphError(d.get("error_description", "devicecode failed"))
    return d  # {device_code, user_code, verification_uri, interval, expires_in, message}


def device_code_poll_once(cfg: dict, device_code: str) -> dict:
    """One poll. Returns {status: 'pending'|'ok'|'error', ...}."""
    d = _post_form(_token_url(cfg) + "token", {
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        "client_id": cfg["ENTRA_CLIENT_ID"], "device_code": device_code,
    })
    if d.get("access_token"):
        _save_tokens(d)
        return {"status": "ok"}
    err = d.get("error", "")
    if err in {"authorization_pending", "slow_down"}:
        return {"status": "pending", "error": err}
    return {"status": "error", "error": err, "desc": d.get("error_description", "")[:200]}


def _save_tokens(d: dict) -> None:
    TOKEN_CACHE.parent.mkdir(parents=True, exist_ok=True)
    claims = _decode_claims(d["access_token"])
    payload = {
        "access_token": d["access_token"],
        "refresh_token": d.get("refresh_token", ""),
        "expires_at": int(time.time()) + int(d.get("expires_in", 3600)) - 60,
        "upn": claims.get("upn") or claims.get("preferred_username") or "",
        "name": claims.get("name", ""),
        "scp": claims.get("scp", ""),
    }
    fd = os.open(str(TOKEN_CACHE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, json.dumps(payload).encode()); os.close(fd)


def _load_tokens() -> Optional[dict]:
    try:
        return json.loads(TOKEN_CACHE.read_text())
    except Exception:
        return None


def _refresh(cfg: dict, tok: dict) -> Optional[dict]:
    if not tok.get("refresh_token"):
        return None
    fields = {"grant_type": "refresh_token", "client_id": cfg["ENTRA_CLIENT_ID"],
              "refresh_token": tok["refresh_token"], "scope": SCOPE}
    sec = _client_secret(cfg)
    if sec:
        fields["client_secret"] = sec
    d = _post_form(_token_url(cfg) + "token", fields)
    if d.get("access_token"):
        if not d.get("refresh_token"):
            d["refresh_token"] = tok["refresh_token"]
        _save_tokens(d)
        return _load_tokens()
    return None


def auth_status(cfg: dict) -> dict:
    tok = _load_tokens()
    if not tok:
        return {"logged_in": False}
    if tok["expires_at"] <= int(time.time()):
        tok = _refresh(cfg, tok) or tok
        if tok["expires_at"] <= int(time.time()):
            return {"logged_in": False, "expired": True, "upn": tok.get("upn", "")}
    return {"logged_in": True, "upn": tok.get("upn", ""), "name": tok.get("name", ""),
            "can_write": True, "scp": tok.get("scp", "")}


def cached_graph(cfg: dict) -> Optional["GraphClient"]:
    tok = _load_tokens()
    if not tok:
        return None
    if tok["expires_at"] <= int(time.time()):
        tok = _refresh(cfg, tok)
        if not tok:
            return None
    return GraphClient(tok["access_token"])


def logout() -> None:
    try:
        TOKEN_CACHE.unlink()
    except FileNotFoundError:
        pass


# ---- delegated Graph calls (act as the signed-in operator) ----
class GraphClient:
    def __init__(self, access_token: str, timeout: int = 30):
        self._token = access_token
        self.timeout = timeout

    def _json(self, method: str, path_or_url: str, body: Any = None) -> Any:
        url = path_or_url if path_or_url.startswith("https://") else GRAPH_BASE + "/" + path_or_url.lstrip("/")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                ej = json.loads(e.read().decode("utf-8", errors="replace"))
                detail = (ej.get("error", {}) or {}).get("message", "") or ej.get("error_description", "")
            except Exception:
                pass
            raise GraphError("Graph %s %s: %s" % (e.code, method.upper(), detail[:200]))
        return json.loads(raw) if raw else {}

    def _paged(self, first_url: str) -> list[dict]:
        rows: list[dict] = []
        url = first_url
        while url:
            payload = self._json("GET", url)
            rows.extend(v for v in payload.get("value", []) if isinstance(v, dict))
            url = payload.get("@odata.nextLink") or ""
        return rows

    def find_user_by_email(self, email: str) -> Optional[dict]:
        e = email.replace("'", "''")
        flt = urllib.parse.quote("mail eq '%s' or userPrincipalName eq '%s'" % (e, e), safe="")
        rows = self._json("GET", "/users?$filter=" + flt + "&$select=id,userPrincipalName,mail,displayName,department&$top=5").get("value", [])
        return rows[0] if rows else None

    def list_users(self) -> list[dict]:
        return self._paged("/users?$select=id,userPrincipalName,mail,displayName,department&$top=999")

    def list_group_members(self, group_id: str) -> list[dict]:
        g = urllib.parse.quote(group_id, safe="")
        return self._paged("/groups/" + g + "/members/microsoft.graph.user?$select=id,userPrincipalName,mail,displayName&$top=999")

    def is_member(self, group_id: str, user_id: str) -> bool:
        return any(m.get("id") == user_id for m in self.list_group_members(group_id))

    def add_group_member(self, group_id: str, user_id: str) -> None:
        g = urllib.parse.quote(group_id, safe="")
        self._json("POST", "/groups/" + g + "/members/$ref", {"@odata.id": GRAPH_BASE + "/directoryObjects/" + user_id})

    def remove_group_member(self, group_id: str, user_id: str) -> None:
        g = urllib.parse.quote(group_id, safe="")
        u = urllib.parse.quote(user_id, safe="")
        self._json("DELETE", "/groups/" + g + "/members/" + u + "/$ref")
