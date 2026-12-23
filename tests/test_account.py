"""Telekom sign-in with a code, against a simulated Telekom service."""
import base64
import json
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.magenta_one_epg.account import (
    AccountError, TelekomAccount, _trusted, describe, get_account, parse_fields, parse_items, readings)

from .conftest import CHANNELS, DOMAIN
from .test_magenta import FAVORITES_LABELS, PLAYER, favorites, parts, reload, sources  # noqa: F401

LOGIN = "https://accounts.login.idm.telekom.com"
PROFILE = "https://data.userprofile.community.theplatform.eu/userprofile"


def station(name):
    number = next(n for n, known in CHANNELS.items() if known == name)
    return f"http://x/Station/{9000 + number}"


class Reply:
    def __init__(self, status, data):
        self.status, self.data = status, data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def text(self):
        return json.dumps(self.data)


class Telekom:
    def __init__(self):
        self.confirmed = False
        self.revoked = False
        self.token = 0
        self.names = ["RTL", "Das Erste", "ZDF"]
        self.personal = []
        self.index = int
        self.separate = False
        self.failure = None
        self.log = []

    def items(self, names):
        return [{"aboutId": station(name), "index": self.index(i)} for i, name in enumerate(names)]

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def request(self, method, url, headers=None, data=None, params=None, **kwargs):
        assert kwargs["allow_redirects"] is False
        self.log.append((url, headers or {}, data))
        if self.failure and self.failure in url:
            return Reply(500, {"error": "server_error"})
        if "bootstrap" in url:
            assert headers["X-DT-Session-ID"]
            return Reply(200, {"baseSettings": {
                "deviceTokensUrl": "https://x.t-online.de/device", "sam3Url": LOGIN + "/.well-known/openid-configuration",
                "sam3ClientId": "client", "taaUrl": "https://x.yo-digital.com/taa"}})
        if url.endswith("/device"):
            return Reply(200, {"settings": {"parameters": [
                {"key": "mpxUserProfileUrl", "value": PROFILE},
                {"key": "mpxAccountUri", "value": "http://access.auth.theplatform.com/data/Account/1"}]}, "sts": {}})
        if "openid" in url:
            return Reply(200, {"backchannel_auth_start": LOGIN + "/start", "token_endpoint": LOGIN + "/tokens",
                               "revocation_endpoint": LOGIN + "/revoke"})
        if url.endswith("/start"):
            return Reply(200, {"initial_login_code": "12345678", "expires_in": "600", "auth_req_id": "id", "auth_req_sec": "s"})
        if url.endswith("/revoke"):
            self.revoked = True
            return Reply(200, {})
        if url.endswith("/tokens"):
            if data["grant_type"] == "refresh_token":
                # Every key is valid only once, like a strict real service.
                if self.revoked or data["refresh_token"] != f"key{self.token}":
                    return Reply(400, {"error": "invalid_grant"})
            elif not self.confirmed:
                return Reply(400, {"error": "authorization_pending"})
            self.token += 1
            return Reply(200, {"refresh_token": f"key{self.token}", "access_token": "access"})
        if url.endswith("/taa"):
            payload = base64.urlsafe_b64encode(json.dumps({"dc_cts_personaToken": "persona"}).encode()).decode().rstrip("=")
            return Reply(200, {"accessToken": f"h.{payload}.s"})
        if url == PROFILE + "/data/UserList":
            expected = base64.b64encode(b"http://access.auth.theplatform.com/data/Account/1:persona").decode()
            assert headers["Authorization"] == "Basic " + expected
            items = [] if self.separate else self.items(self.names)
            return Reply(200, {"entries": [
                {"title": "LiveTvPersonalChannelList", "id": "http://x/UserList/2",
                 "items": [{"aboutId": station(name), "index": i} for i, name in enumerate(self.personal)]},
                {"title": "LiveTvFavoriteChannelList", "id": "http://x/UserList/1", "items": items[::-1]}]})
        if url == PROFILE + "/data/UserListItem":
            return Reply(200, {"entries": self.items(self.names) if params["byUserListId"] == "1" else []})
        raise AssertionError(url)


@pytest.fixture
def telekom(hass):
    server = Telekom()
    base = "custom_components.magenta_one_epg."
    with (patch(base + "account.async_get_clientsession", return_value=server),
          patch(base + "config_flow.async_get_clientsession", return_value=server)):
        yield server


async def step(hass, entry, choice):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": choice})


async def submit(hass, result):
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    await hass.async_block_till_done(wait_background_tasks=True)
    return result


async def connect(hass, entry, telekom):
    result = await step(hass, entry, "account_login")
    assert result["description_placeholders"]["code"] == "12345678"
    telekom.confirmed = True
    result = await submit(hass, result)
    assert result["step_id"] == "account_confirm"
    return result


async def test_login_preview_and_takeover(hass, favorites, entry, telekom, hass_storage):  # noqa: F811
    result = await step(hass, entry, "account_login")
    result = await submit(hass, result)
    assert result["errors"] == {"base": "code_pending"}
    telekom.confirmed = True
    telekom.names = ["RTL", "ZDF", "Das Erste", "NITRO"]
    result = await submit(hass, result)
    values = result["description_placeholders"]
    assert values["total"] == "4"
    assert values["first"].startswith("1 = RTL, 2 = ZDF")
    # Nothing is stored or changed before the confirmation.
    assert DOMAIN + ".account" not in hass_storage
    assert sources(hass) == FAVORITES_LABELS

    result = await submit(hass, result)
    assert result["type"] == "create_entry"
    assert sources(hass) == ["1 - RTL", "2 - ZDF HD", "3 - Das Erste HD", "4 - NITRO HD"]
    assert hass.states.get(PLAYER).attributes["favoriten_quelle"] == "Telekom-Konto"


async def test_button_and_failures_keep_list(hass, favorites, entry, telekom):  # noqa: F811
    await submit(hass, await connect(hass, entry, telekom))
    button = {"entity_id": "button.test_favoriten_aktualisieren"}
    telekom.names = ["ZDF", "RTL", "Das Erste"]
    await hass.services.async_call("button", "press", button, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    expected = ["1 - ZDF HD", "2 - RTL", "3 - Das Erste HD"]
    assert sources(hass) == expected

    telekom.failure = "UserList"
    with pytest.raises(HomeAssistantError, match="HTTP 500"):
        await hass.services.async_call("button", "press", button, blocking=True)
    assert sources(hass) == expected
    telekom.failure = None
    await reload(hass, entry)  # the rotated key and the list survive a restart
    assert sources(hass) == expected
    await hass.services.async_call("button", "press", button, blocking=True)


async def test_daily_refresh_rejects_sudden_loss(hass, favorites, entry, telekom):  # noqa: F811
    await submit(hass, await connect(hass, entry, telekom))
    account = await get_account(hass)
    before = sources(hass)
    requests = len(telekom.log)
    await parts(hass, entry)["refresh_account"]()
    assert len(telekom.log) == requests  # not due yet

    def due():
        account.state["checked"] = "2020-01-01T00:00:00+00:00"

    due()
    telekom.names = ["ZDF"]
    await parts(hass, entry)["refresh_account"]()
    assert sources(hass) == before
    assert ir.async_get(hass).async_get_issue(DOMAIN, "account_check")
    due()
    telekom.revoked = True
    await parts(hass, entry)["refresh_account"]()
    assert sources(hass) == before
    assert ir.async_get(hass).async_get_issue(DOMAIN, "account_login")


async def test_disconnect_deletes_access(hass, favorites, entry, telekom, hass_storage):  # noqa: F811
    telekom.names = ["ZDF", "RTL", "Das Erste"]
    await submit(hass, await connect(hass, entry, telekom))
    assert "key" in json.dumps(hass_storage[DOMAIN + ".account"])
    await submit(hass, await step(hass, entry, "account_disconnect"))
    assert telekom.revoked
    assert DOMAIN + ".account" not in hass_storage
    assert sources(hass) == FAVORITES_LABELS
    assert hass.states.get("button.test_favoriten_aktualisieren") is None


async def test_service_error_leaves_everything_unchanged(hass, favorites, entry, telekom):  # noqa: F811
    telekom.failure = "taa"
    result = await step(hass, entry, "account_login")
    telekom.confirmed = True
    result = await submit(hass, result)
    assert result["reason"] == "account_failed"
    assert "TV-Zugang: HTTP 500" in result["description_placeholders"]["error"]
    assert sources(hass) == FAVORITES_LABELS


async def test_settings_still_available(hass, entry, telekom):
    result = await step(hass, entry, "settings")
    assert result["step_id"] == "settings"


DIRECTORY = [{"id": str(n), "station": str(9000 + n), "name": name, "number": n} for n, name in CHANNELS.items()]


@pytest.mark.parametrize(("found", "personal", "mode"), [
    ([(0, "9003"), (1, "9001"), (2, "9002")], [], "position"),
    ([(None, "9003"), (None, "9001"), (None, "9002")], [], "listed"),  # no index at all
    ([(0, "9001"), (0, "9002"), (0, "9003")], [(10, "9003"), (20, "9001"), (30, "9002"), (40, "9012")], "personal_order"),
    ([(0, "9001"), (0, "9002"), (0, "9003")], [(0, "9003"), (1, "9001"), (2, "9002"), (3, "9012")], "personal_order"),
    ([], [(1, "9003"), (2, "9001"), (3, "9002"), (4, "9012")], "personal_list"),
])
def test_order_comes_only_from_the_account(found, personal, mode):
    best, rows, unknown = readings({"favorites": found, "personal": personal}, DIRECTORY)[0]
    assert best == mode
    assert [row["name"] for row in rows][:3] == ["RTL", "Das Erste", "ZDF"]
    assert not unknown


def lists(items, personal=()):
    return {"favorites": parse_items(items), "fields": parse_fields(items), "personal": list(personal)}


def entry_of(name, **fields):
    return {"id": "http://x/UserListItem/77", "aboutId": station(name), **fields}


def orders(data):
    return {mode: [row["name"] for row in rows] for mode, rows, _ in readings(data, DIRECTORY)}


def test_repeated_positions_and_other_fields():
    names = ["NITRO", "ZDF", "RTL", "Das Erste"]
    repeated = lists([entry_of(name, index=index) for name, index in zip(names, (9, 5, 1, 1), strict=True)])
    assert next(iter(orders(repeated).values())) == ["RTL", "Das Erste", "ZDF", "NITRO"]
    custom = lists([entry_of(name, index=0, **{"dt$data": {"sort": str(value)}})
                    for name, value in zip(names, (40, 30, 10, 20), strict=True)])
    assert orders(custom)["field:dt$data.sort"] == ["RTL", "Das Erste", "ZDF", "NITRO"]


def test_personal_list_may_miss_favourites():
    items = [entry_of(name) for name in ("NITRO", "ZDF", "RTL", "Das Erste")]
    data = lists(items, [(4, "9003"), (7, "9001"), (9, "9002")])
    assert orders(data)["personal_order"] == ["RTL", "Das Erste", "ZDF", "NITRO"]


def test_structure_reveals_no_personal_data():
    items = [entry_of("ZDF", index=3, title="Geheim", updated=1785311774000)]
    text = describe("favorites", [{}], items, parse_items(items))
    assert "index[1x, 1 versch., 3–3]" in text
    assert "updated[1x, 1 versch.]" in text
    assert not any(secret in text for secret in ("Geheim", "1785311774000", "9002", "77"))


def test_clear_position_needs_no_choice():
    data = {"favorites": [(2, "9002"), (0, "9003"), (1, "9001")], "personal": []}
    found = [mode for mode, _, _ in readings(data, DIRECTORY)]
    assert found == ["position"]


async def test_list_is_cached_and_works_offline(hass, favorites, entry, telekom):  # noqa: F811
    telekom.names = ["ZDF", "RTL", "Das Erste"]
    await submit(hass, await connect(hass, entry, telekom))
    expected = sources(hass)
    requests = len(telekom.log)
    for _ in range(3):  # like several restarts, with a fresh read from storage
        hass.data.pop(DOMAIN + "_account")
        await reload(hass, entry)
        await parts(hass, entry)["live"].async_refresh()
        assert sources(hass) == expected
    assert len(telekom.log) == requests
    # Even when due, a failing service leaves the cached list in place.
    account = await get_account(hass)
    account.state["checked"] = "2020-01-01T00:00:00+00:00"
    telekom.failure = "http"
    await parts(hass, entry)["refresh_account"]()
    assert sources(hass) == expected
    failed = len(telekom.log)
    await parts(hass, entry)["refresh_account"]()
    assert len(telekom.log) == failed  # no immediate repetition


@pytest.mark.parametrize("options", [{}])
async def test_later_changes_follow_the_chosen_order(hass, favorites, entry, telekom):  # noqa: F811
    telekom.index = lambda i: 0
    telekom.names = ["ZDF", "RTL", "Das Erste"]
    result = await connect(hass, entry, telekom)
    await hass.config_entries.options.async_configure(result["flow_id"], {"order": "listed"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sources(hass) == ["1 - Das Erste HD", "2 - RTL", "3 - ZDF HD"]
    account = await get_account(hass)
    for names, expected in (
        (["NITRO", "ZDF", "RTL", "Das Erste"], ["1 - Das Erste HD", "2 - RTL", "3 - ZDF HD", "4 - NITRO HD"]),
        (["NITRO", "ZDF", "Das Erste"], ["1 - Das Erste HD", "2 - ZDF HD", "3 - NITRO HD"]),
    ):
        telekom.names = names
        account.state["checked"] = "2020-01-01T00:00:00+00:00"
        await parts(hass, entry)["refresh_account"]()  # the daily run, no button
        await hass.async_block_till_done(wait_background_tasks=True)
        assert sources(hass) == expected


async def test_repeated_index_uses_personal_list(hass, favorites, entry, telekom):  # noqa: F811
    telekom.index = lambda i: 0
    telekom.personal = ["NITRO", "RTL", "Das Erste", "ZDF"]
    telekom.names = ["ZDF", "RTL", "Das Erste"]
    result = await connect(hass, entry, telekom)
    values = result["description_placeholders"]
    assert values["total"] == "3"
    assert options_of(result)[0]["value"] == "personal_order"


def options_of(result):
    return next(iter(result["data_schema"].schema.values())).config["options"]


@pytest.mark.parametrize("options", [{"auto_channels": True}])
async def test_user_chooses_order_without_own_list(hass, entry, telekom):
    # Without a stored position, and with only the standard list for comparison.
    telekom.index = lambda i: 0
    telekom.names = ["ZDF", "RTL", "Das Erste"]  # delivered in reverse
    result = await connect(hass, entry, telekom)
    choices = {row["value"]: row["label"] for row in options_of(result)}
    assert choices["listed"] == "1 = Das Erste, 2 = RTL, 3 = ZDF"
    assert choices["standard_order"] == "1 = Das Erste, 2 = ZDF, 3 = RTL"
    assert next(iter(choices)) == "listed"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"order": "standard_order"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] == "create_entry"
    assert sources(hass) == ["1 - Das Erste HD", "2 - ZDF HD", "3 - RTL"]


async def test_separate_items_and_text_index(hass, favorites, entry, telekom):  # noqa: F811
    telekom.separate = True
    telekom.index = str
    result = await connect(hass, entry, telekom)
    assert result["description_placeholders"]["first"] == "1 = RTL, 2 = Das Erste, 3 = ZDF"


async def test_empty_lists_explain_structure(hass, favorites, entry, telekom):  # noqa: F811
    telekom.names = []
    result = await step(hass, entry, "account_login")
    telekom.confirmed = True
    result = await submit(hass, result)
    assert result["reason"] == "account_failed"
    assert "favorites: 1 Liste(n), 0 Einträge" in result["description_placeholders"]["error"]


async def test_credentials_only_go_to_known_domains():
    assert _trusted("https://accounts.login.idm.telekom.com/x")
    for url in ("http://accounts.login.idm.telekom.com/x", "https://telekom.com.example.org/x",
                "https://eviltelekom.com/x", "https://user@telekom.com/", None):
        assert not _trusted(url)
    with pytest.raises(AccountError):
        await TelekomAccount(None)._request("x", "GET", "https://example.org")
