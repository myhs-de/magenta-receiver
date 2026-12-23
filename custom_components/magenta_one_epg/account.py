"""Read the personal favourites from the user's own Telekom account.

The user confirms a code on telekom.de; no password ever reaches Home Assistant.
Only the list of favourites is read, nothing in the account is changed.
"""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .api import numeric_id
from .channels import channel_identity
from .const import DOMAIN, USER_AGENT

_LOGGER = logging.getLogger(__name__)
UTC = timezone.utc
LOGIN_PAGE = "https://www.telekom.de/tv-login"
SIGNAL_FAVORITES = DOMAIN + "_account_favorites"
FAVORITES_TITLE = "LiveTvFavoriteChannelList"

BOOTSTRAP = "https://prod.dcm.telekom-dienste.de/v1/settings/atv-androidtv/bootstrap"
APP = {"model": "DT:ATV-AndroidTV", "appname": "MagentaTV", "appVersion": "104180",
       "firmware": "API level 30", "runtimeVersion": "1"}
TAA_VERSION = "3.134.4462"
TAA_SOURCE = "TDGIDM"
DEVICE_NAME = "Home Assistant"
GRANT_CODE = "urn:telekom:com:grant-type:remote-login"
# Addresses come from Telekom's configuration service. Credentials are still
# only ever sent to these domains.
HOSTS = (".telekom.com", ".telekom.de", ".telekom.net", ".telekom-dienste.de", ".t-online.de",
         ".magentatv.de", ".yo-digital.com", ".theplatform.eu")
PENDING = ("authorization_pending", "slow_down")


class AccountError(Exception):
    """Failure in a named step; never contains tokens or personal data."""

    def __init__(self, step, detail=""):
        super().__init__(f"{step}: {detail}" if detail else step)
        self.step = step
        self.detail = detail


class LoginPending(AccountError):
    """The code has not been confirmed yet."""


class LoginRequired(AccountError):
    """The stored access was revoked or has expired."""


def _trusted(url):
    try:
        parts = urlsplit(str(url or ""))
        return (parts.scheme == "https" and parts.port in (None, 443) and not parts.username
                and ("." + (parts.hostname or "")).endswith(HOSTS))
    except ValueError:
        return False


def jwt_payload(token):
    try:
        part = str(token).split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class TelekomAccount:
    """The sign-in and the single read request, independent of storage."""

    def __init__(self, session, device_id=None, refresh_token=None, on_token=None):
        self.session = session
        self.device_id = device_id or str(uuid4())
        self.refresh_token = refresh_token
        self.on_token = on_token
        self.session_id = str(uuid4())
        self.config = None
        self.login = None

    async def _request(self, step, method, url, headers=None, **kwargs):
        if not _trusted(url):
            raise AccountError(step, "unerwartete Adresse")
        try:
            async with self.session.request(
                method, url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=20),
                headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})}, **kwargs,
            ) as reply:
                text = await reply.text()
                status = reply.status
        except (aiohttp.ClientError, TimeoutError, UnicodeDecodeError) as exc:
            raise AccountError(step, type(exc).__name__) from exc
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if status in (200, 206) and isinstance(data, dict):
            return data
        error = data.get("error") if isinstance(data, dict) else None
        error = error if isinstance(error, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", error) else None
        failure = AccountError(step, f"HTTP {status}" + (f", {error}" if error else ""))
        failure.status, failure.error = status, error
        raise failure

    async def _configure(self):
        if self.config:
            return self.config
        base = await self._request("Konfiguration", "GET", BOOTSTRAP, params={"deviceid": self.device_id},
                                   headers={"X-DT-Session-ID": self.session_id, "X-DT-Call-ID": str(uuid4())})
        base = base.get("baseSettings") or {}
        manifest = await self._request("Gerätekonfiguration", "GET", base.get("deviceTokensUrl"),
                                       params={**APP, "deviceId": self.device_id, "duid": self.device_id},
                                       headers={"X-DT-Session-ID": self.session_id, "X-DT-Call-ID": str(uuid4())})
        settings = (manifest.get("settings") or {}).get("parameters") or []
        settings = {row.get("key"): row.get("value") for row in settings if isinstance(row, dict)}
        login = await self._request("Anmeldedienst", "GET", base.get("sam3Url"))
        config = {"client_id": base.get("sam3ClientId"), "taa": base.get("taaUrl"),
                  "start": login.get("backchannel_auth_start"), "token": login.get("token_endpoint"),
                  "revoke": login.get("revocation_endpoint"),
                  "profile": settings.get("mpxUserProfileUrl"), "account": settings.get("mpxAccountUri")}
        missing = [key for key in ("client_id", "taa", "start", "token", "profile", "account") if not config[key]]
        if missing:
            raise AccountError("Konfiguration", "fehlt: " + ", ".join(missing))
        self.config = config
        return config

    async def start_login(self):
        config = await self._configure()
        reply = await self._request("Code anfordern", "POST", config["start"], data={
            "client_id": config["client_id"], "scope": "tvhubs offline_access"})
        code = str(reply.get("initial_login_code") or "")
        if not re.fullmatch(r"[A-Za-z0-9 -]{4,20}", code) or not reply.get("auth_req_id"):
            raise AccountError("Code anfordern", "unerwartete Antwort")
        try:
            minutes = max(1, int(float(reply.get("expires_in") or 600)) // 60)
        except (TypeError, ValueError):
            minutes = 10
        self.login = reply
        return code, minutes

    async def finish_login(self):
        config = await self._configure()
        try:
            reply = await self._request("Anmeldung", "POST", config["token"], data={
                "grant_type": GRANT_CODE, "client_id": config["client_id"],
                "auth_req_id": self.login["auth_req_id"], "auth_req_sec": self.login.get("auth_req_sec") or ""})
        except AccountError as exc:
            if getattr(exc, "error", None) in PENDING:
                raise LoginPending("Anmeldung", exc.detail) from exc
            raise
        if not reply.get("refresh_token"):
            raise AccountError("Anmeldung", "kein Zugangsschlüssel erhalten")
        await self._keep(reply["refresh_token"])

    async def _keep(self, token):
        self.refresh_token = token
        if self.on_token:
            await self.on_token(token)

    async def _authorization(self):
        config = await self._configure()
        if not self.refresh_token:
            raise LoginRequired("Zugang", "nicht angemeldet")
        try:
            reply = await self._request("Zugang erneuern", "POST", config["token"], data={
                "grant_type": "refresh_token", "client_id": config["client_id"],
                "refresh_token": self.refresh_token, "scope": "taa offline_access"})
        except AccountError as exc:
            if getattr(exc, "error", None) in ("invalid_grant", "invalid_token"):
                raise LoginRequired(exc.step, exc.detail) from exc
            raise
        # The key may change with every use: store it before anything can fail.
        if reply.get("refresh_token"):
            await self._keep(reply["refresh_token"])
        device = {"id": self.device_id, "model": DEVICE_NAME, "os": APP["firmware"]}
        reply = await self._request("TV-Zugang", "POST", config["taa"], headers={"requestid": str(uuid4())}, json={
            "keyValue": f"{TAA_SOURCE}/{TAA_VERSION}/TokenChannelParams(id=Tv)/TokenDeviceParams("
                        f"id={device['id']}, model={device['model']}, os={device['os']})/DE/telekom",
            "accessToken": reply.get("access_token"), "accessTokenSource": TAA_SOURCE,
            "appVersion": TAA_VERSION, "channel": {"id": "Tv"}, "device": device,
            "natco": "DE", "type": "telekom"})
        if reply.get("deviceLimitExceeded"):
            raise AccountError("TV-Zugang", "Gerätelimit des Telekom-Kontos erreicht")
        persona = jwt_payload(reply.get("accessToken")).get("dc_cts_personaToken")
        if not persona:
            raise AccountError("TV-Zugang", "unerwartete Antwort")
        return "Basic " + base64.b64encode(f"{config['account']}:{persona}".encode()).decode()

    async def favorites(self):
        """Station IDs with their stored index, in the user's order."""
        authorization = await self._authorization()
        reply = await self._request(
            "Favoriten abrufen", "GET", self.config["profile"].rstrip("/") + "/data/UserList",
            params={"form": "cjson", "schema": "1.3"},
            headers={"Authorization": authorization, "CID": f"{self.session_id}::{uuid4()}"})
        lists = [row for row in reply.get("entries") or [] if isinstance(row, dict)]
        found = [row for row in lists if row.get("title") == FAVORITES_TITLE]
        if len(found) != 1:
            raise AccountError("Favoriten abrufen", f"{len(found)} Favoritenlisten unter {len(lists)} Listen")
        items = []
        for item in found[0].get("items") or []:
            station = numeric_id(item.get("aboutId")) if isinstance(item, dict) else ""
            if station and type(item.get("index")) is int:
                items.append((item["index"], station))
        if not items or len({index for index, _ in items}) != len(items):
            raise AccountError("Favoriten abrufen", "Liste leer oder nicht eindeutig sortiert")
        return sorted(items)

    async def revoke(self):
        """Best effort: withdraw the stored access when disconnecting."""
        if not self.refresh_token:
            return
        try:
            config = await self._configure()
            if _trusted(config["revoke"]):
                async with self.session.post(
                    config["revoke"], allow_redirects=False, timeout=aiohttp.ClientTimeout(total=10),
                    data={"client_id": config["client_id"], "token": self.refresh_token}):
                    pass
        except (AccountError, aiohttp.ClientError, TimeoutError):
            _LOGGER.debug("MagentaTV: Zugang konnte nicht widerrufen werden")


NUMBERING = {"position": lambda position, index: position,
             "index": lambda position, index: index,
             "index+1": lambda position, index: index + 1}


def build_channels(items, directory, mode):
    """Turn account entries into channel rows; returns (rows, unknown count)."""
    stations = {}
    for channel in directory:
        for key in (channel.get("station"), channel["id"]):
            if key:
                stations.setdefault(key, channel)
    rows, unknown = [], 0
    for position, (index, station) in enumerate(items, 1):
        number = NUMBERING[mode](position, index)
        channel = stations.get(station)
        if not channel or not 1 <= number <= 9999:
            unknown += 1  # Keep the gap: the other numbers must stay correct.
            continue
        quality = channel.get("quality") if channel.get("quality") in ("HD", "UHD", "4K", "SD") else None
        rows.append({"number": number, "name": channel["name"].strip()[:150], "quality": quality})
    return rows, unknown


def compare(rows, current):
    """Channels with the same station on the same number."""
    old = {int(row["number"]): channel_identity(row["name"]) for row in current}
    changed = [row for row in rows if old.get(row["number"]) != channel_identity(row["name"])]
    return len(rows) - len(changed), changed


def best_mode(items, directory, current):
    """The meaning of the stored index is not documented; the known list decides."""
    return max(NUMBERING, key=lambda mode: compare(build_channels(items, directory, mode)[0], current)[0])


class AccountFavorites:
    """One Telekom account for all receivers."""

    def __init__(self, hass):
        self.hass = hass
        self.store = Store(hass, 1, DOMAIN + ".account", private=True, atomic_writes=True)
        self.state = {}
        self.lock = asyncio.Lock()
        self.loaded = False

    async def load(self):
        async with self.lock:
            if not self.loaded:
                state = await self.store.async_load()
                self.state = state if isinstance(state, dict) else {}
                self.loaded = True

    @property
    def connected(self):
        return bool(self.state.get("refresh_token"))

    @property
    def rows(self):
        return self.state.get("channels") or [] if self.connected else []

    @property
    def updated(self):
        return self.state.get("updated")

    def _client(self):
        async def keep(token):
            self.state["refresh_token"] = token
            await self.store.async_save(self.state)

        return TelekomAccount(async_get_clientsession(self.hass), self.state.get("device_id"),
                              self.state.get("refresh_token"), keep)

    async def connect(self, client, mode, rows):
        async with self.lock:
            now = datetime.now(UTC).isoformat()
            self.state = {"device_id": client.device_id, "refresh_token": client.refresh_token,
                          "mode": mode, "channels": rows, "updated": now, "checked": now}
            await self.store.async_save(self.state)
        self._issue(None)

    async def disconnect(self):
        async with self.lock:
            await self._client().revoke()
            self.state = {}
            await self.store.async_remove()
        self._issue(None)

    def _issue(self, key):
        for name in ("account_login", "account_check"):
            if name == key:
                ir.async_create_issue(self.hass, DOMAIN, name, is_fixable=False,
                                      severity=ir.IssueSeverity.WARNING, translation_key=name)
            else:
                ir.async_delete_issue(self.hass, DOMAIN, name)

    async def refresh(self, load_directory, manual=False):
        """Daily or on request. Any failure keeps the last valid list."""
        async with self.lock:
            if not self.connected:
                return
            now = datetime.now(UTC)
            try:
                age = now - datetime.fromisoformat(self.state["checked"])
            except (KeyError, TypeError, ValueError):
                age = timedelta.max
            if not manual and age < timedelta(hours=24):
                return
            try:
                items = await self._client().favorites()
                try:
                    directory = await load_directory()
                except Exception as exc:
                    raise AccountError("Senderverzeichnis", type(exc).__name__) from exc
                rows, unknown = build_channels(items, directory, self.state.get("mode", "position"))
                if unknown * 10 > len(items):
                    raise AccountError("Sender zuordnen", f"{unknown} von {len(items)} unbekannt")
            except AccountError as exc:
                if isinstance(exc, LoginRequired):
                    self._issue("account_login")
                if not manual:
                    # Try again in about an hour, not on every status update.
                    self.state["checked"] = (now - timedelta(hours=23)).isoformat()
                    _LOGGER.debug("MagentaTV-Favoriten nicht aktualisiert: %s", exc)
                    return
                raise
            self.state["checked"] = now.isoformat()
            if not manual and len(rows) * 2 < len(self.rows):
                # A sudden loss is more likely a fault than a decision.
                self._issue("account_check")
                await self.store.async_save(self.state)
                return
            changed = rows != self.rows
            self.state.update(channels=rows, updated=now.isoformat())
            await self.store.async_save(self.state)
            self._issue(None)
        if changed:
            async_dispatcher_send(self.hass, SIGNAL_FAVORITES)


async def get_account(hass):
    account = hass.data.setdefault(DOMAIN + "_account", AccountFavorites(hass))
    await account.load()
    return account
