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
from .const import DOMAIN, USER_AGENT

_LOGGER = logging.getLogger(__name__)
UTC = timezone.utc
LOGIN_PAGE = "https://www.telekom.de/tv-login"
SIGNAL_FAVORITES = DOMAIN + "_account_favorites"
FAVORITES_TITLE = "LiveTvFavoriteChannelList"
PERSONAL_TITLE = "LiveTvPersonalChannelList"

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
        self.shape = ""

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
        """Favourites and, for their order, the personal channel list."""
        authorization = await self._authorization()
        base = self.config["profile"].rstrip("/") + "/data/"

        async def read(name, **extra):
            return await self._request(
                "Favoriten abrufen", "GET", base + name, params={"form": "cjson", "schema": "1.3", **extra},
                headers={"Authorization": authorization, "CID": f"{self.session_id}::{uuid4()}"})

        entries = [row for row in (await read("UserList")).get("entries") or [] if isinstance(row, dict)]
        result, notes = {}, []
        for key, title in (("favorites", FAVORITES_TITLE), ("personal", PERSONAL_TITLE)):
            lists = [row for row in entries if row.get("title") == title]
            raw = [item for row in lists for item in row.get("items") or [] if isinstance(item, dict)]
            if lists and not raw:
                # Some lists only carry their items in a separate object.
                try:
                    reply = await read("UserListItem", byUserListId="|".join(numeric_id(row.get("id")) for row in lists))
                    raw = [item for item in reply.get("entries") or [] if isinstance(item, dict)]
                except AccountError as exc:
                    notes.append(exc.detail)
            result[key] = parse_items(raw)
            if key == "favorites":
                result["fields"] = parse_fields(raw)
            notes.append(describe(key, lists, raw, result[key]))
        self.shape = "; ".join(notes)
        _LOGGER.debug("MagentaTV-Listen: %s", self.shape)
        if not result["favorites"] and not result["personal"]:
            raise AccountError("Favoriten abrufen", f"keine Sender unter {len(entries)} Listen ({self.shape})")
        return result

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


def _index(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and re.fullmatch(r"\d{1,5}", value.strip()):
        return int(value)
    return int(value) if isinstance(value, (int, float)) and 0 <= value < 100000 and value == int(value) else None


def parse_items(raw):
    """(index or None, station ID) in the delivered order, without repetitions."""
    items = {}
    for item in raw:
        station = numeric_id(item.get("aboutId"))
        if station:
            items.setdefault(station, _index(item.get("index")))
    return [(index, station) for station, index in items.items()]


def _flat(item, prefix="", depth=0):
    for name, value in item.items():
        if isinstance(value, dict) and depth < 2:
            yield from _flat(value, f"{prefix}{name}.", depth + 1)
        else:
            yield prefix + str(name), value


def _sortable(name, value):
    """Numbers, and the numeric end of object IDs (the order of creation)."""
    if isinstance(value, bool) or name == "aboutId":
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d{1,18}", value.strip()):
        return int(value)
    return int(numeric_id(value)) if name == "id" and numeric_id(value) else None


def parse_fields(raw):
    """Every numeric field that could express an order: {field: {station: value}}."""
    fields = {}
    for item in raw:
        station = numeric_id(item.get("aboutId"))
        for name, value in _flat(item) if station else ():
            value = _sortable(name, value)
            if value is not None:
                fields.setdefault(name, {}).setdefault(station, value)
    return fields


def describe(key, lists, raw, items):
    """Structure only, to understand a failure: no channels, IDs or account data."""
    names = sorted({name[:40] for item in raw for name, _ in _flat(item)})
    numeric = parse_fields(raw)
    parts = []
    for name in names[:25]:
        values = numeric.get(name)
        if not values:
            parts.append(name)
            continue
        text = f"{name}[{len(values)}x, {len(set(values.values()))} versch."
        low, high = min(values.values()), max(values.values())
        # Small numbers are positions; IDs and times stay out of the text.
        parts.append(text + (f", {low}–{high}]" if -10 <= low and high < 100000 and not name.lower().endswith("id") else "]"))
    return f"{key}: {len(lists)} Liste(n), {len(raw)} Einträge, {len(items)} Sender, Felder {', '.join(parts) or '–'}"


def _by_index(items, offset=None):
    """Numbers from the index itself (offset) or from its order (None)."""
    indexes = [index for index, _ in items]
    if not items or None in indexes or len(set(indexes)) != len(indexes):
        return None
    if offset is not None:
        return [(index + offset, station) for index, station in items]
    return _ranked(station for _, station in sorted(items))


def _ranked(stations):
    return list(enumerate(stations, 1)) or None


def _order_from(favorites, order):
    """Favourites in the order of another list, if that covers all of them."""
    stations = [station for _, station in favorites]
    if not stations or any(station not in order for station in stations):
        return None
    return _ranked(sorted(stations, key=order.get))


def _by_field(data, name):
    """Sort by a numeric field; equal values keep the delivered order."""
    values = data.get("fields", {}).get(name, {})
    stations = [station for _, station in data["favorites"]]
    if not stations or any(station not in values for station in stations):
        return None
    if len(set(values.values())) * 2 < len(stations):
        return None  # Mostly the same value: this is not a position.
    return _ranked(sorted(stations, key=values.get))


def _personal_first(data):
    """Order of the personal list; favourites missing there follow at the end."""
    order = {station: place for place, (_, station) in enumerate(data["personal"])}
    index = {station: value for value, station in data["personal"]}
    if None not in index.values() and len(set(index.values())) * 2 >= len(index):
        order = index
    stations = [station for _, station in data["favorites"]]
    known = [station for station in stations if station in order]
    if not known or len(known) * 2 < len(stations):
        return None
    return _ranked(sorted(known, key=order.get) + [station for station in stations if station not in order])


def _personal(data):
    numbered = _by_index(data["personal"], 0)
    return {station: number for number, station in numbered or []}


def _with_personal_number(data, offset):
    numbers = _personal(data)
    if not data["favorites"] or any(station not in numbers for _, station in data["favorites"]):
        return None
    return [(numbers[station] + offset, station) for _, station in data["favorites"]]


# How stored entries become channel numbers is not documented. If several
# sensible readings differ, the user picks the one that matches the TV.
NUMBERING = {
    "position": lambda data, stations: _by_index(data["favorites"]),
    "index": lambda data, stations: _by_index(data["favorites"], 0),
    "index+1": lambda data, stations: _by_index(data["favorites"], 1),
    "position_repeated": lambda data, stations: _by_field(data, "index"),
    "personal_order": lambda data, stations: _personal_first(data),
    "personal_number": lambda data, stations: _with_personal_number(data, 0),
    "personal_number+1": lambda data, stations: _with_personal_number(data, 1),
    "listed": lambda data, stations: _ranked(station for _, station in data["favorites"]),
    "listed_reversed": lambda data, stations: _ranked(station for _, station in reversed(data["favorites"])),
    "standard_order": lambda data, stations: _order_from(data["favorites"], {
        key: channel["number"] for key, channel in stations.items() if type(channel.get("number")) is int}),
    "personal_list": lambda data, stations: _by_index(data["personal"], 0),
    "personal_list+1": lambda data, stations: _by_index(data["personal"], 1),
    "personal_list_order": lambda data, stations: _by_index(data["personal"]),
    "personal_list_listed": lambda data, stations: _ranked(station for _, station in data["personal"]),
}


def _stations(directory):
    stations = {}
    for channel in directory:
        for key in (channel.get("station"), channel["id"]):
            if key:
                stations.setdefault(key, channel)
    return stations


def build_channels(data, directory, mode):
    """Turn account entries into channel rows; returns (rows, unknown count)."""
    stations = _stations(directory)
    if mode.startswith("field:"):
        numbered = _by_field(data, mode.removeprefix("field:"))
    else:
        numbered = NUMBERING[mode](data, stations) if mode in NUMBERING else None
    if not numbered or min(number for number, _ in numbered) < 1:
        return [], 0  # There is no channel 0, so this reading is wrong.
    rows, unknown = [], 0
    for number, station in sorted(numbered):
        channel = stations.get(station)
        if not channel or number > 9999:
            unknown += 1  # Keep the gap: the other numbers must stay correct.
            continue
        quality = channel.get("quality") if channel.get("quality") in ("HD", "UHD", "4K", "SD") else None
        rows.append({"number": number, "name": channel["name"].strip()[:150], "quality": quality})
    return rows, unknown


def readings(data, directory):
    """All different channel lists the account data can mean, the likeliest first.

    Deliberately without looking at any earlier list: favourites may have changed.
    """
    found, seen = [], set()
    clear = _by_index(data["favorites"]) is not None
    modes = list(NUMBERING)
    at = modes.index("listed")
    modes[at:at] = ["field:" + name for name in sorted(data.get("fields", {}))]
    for mode in modes:
        if clear and mode not in ("position", "index", "index+1"):
            continue  # The account states the position: nothing to guess.
        if mode.startswith("personal_list") and data["favorites"]:
            continue
        rows, unknown = build_channels(data, directory, mode)
        key = tuple((row["number"], row["name"]) for row in rows)
        if rows and key not in seen:
            seen.add(key)
            found.append((mode, rows, unknown))
    return found[:12]


def examples(found, count=12):
    """Short labels made of the numbers on which the lists differ."""
    lists = [{row["number"]: row["name"] for row in rows} for _, rows, _ in found]
    numbers = sorted(set().union(*lists))
    different = [n for n in numbers if len({names.get(n) for names in lists}) > 1]
    shown = (different or numbers)[:count]
    return [", ".join(f"{n} = {names.get(n, '–')}" for n in shown) for names in lists]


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

    @property
    def shape(self):
        return self.state.get("shape")

    async def connect(self, client, mode, rows):
        async with self.lock:
            now = datetime.now(UTC).isoformat()
            self.state = {"device_id": client.device_id, "refresh_token": client.refresh_token,
                          "mode": mode, "shape": client.shape, "channels": rows, "updated": now, "checked": now}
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
                data = await self._client().favorites()
                try:
                    directory = await load_directory()
                except Exception as exc:
                    raise AccountError("Senderverzeichnis", type(exc).__name__) from exc
                rows, unknown = build_channels(data, directory, self.state.get("mode", "position"))
                if not rows:
                    raise AccountError("Sender zuordnen", "Sortierung nicht mehr eindeutig, bitte neu anmelden")
                if unknown * 10 > len(rows) + unknown:
                    raise AccountError("Sender zuordnen", f"{unknown} von {len(rows) + unknown} unbekannt")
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
