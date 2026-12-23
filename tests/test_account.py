"""Telekom sign-in with a code, against a simulated Telekom service."""
import base64
import json
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.magenta_one_epg.account import AccountError, TelekomAccount, _trusted, best_mode, get_account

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
        self.first_index = 0
        self.failure = None
        self.log = []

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
            items = [{"aboutId": station(name), "index": i} for i, name in enumerate(self.names, self.first_index)]
            return Reply(200, {"entries": [
                {"title": "LiveTvPersonalChannelList", "items": []},
                {"title": "LiveTvFavoriteChannelList", "items": items[::-1]}]})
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
    assert (values["total"], values["same"], values["current"]) == ("4", "1", "3")
    assert "2 – ZDF" in values["changes"]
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


def test_index_meaning_is_taken_from_known_list():
    directory = [{"id": str(n), "station": str(9000 + n), "name": name} for n, name in CHANNELS.items()]
    current = [{"number": 2, "name": "ZDF"}, {"number": 5, "name": "RTL"}]
    assert best_mode([(2, "9002"), (5, "9003")], directory, current) == "index"
    assert best_mode([(1, "9002"), (4, "9003")], directory, current) == "index+1"


async def test_credentials_only_go_to_known_domains():
    assert _trusted("https://accounts.login.idm.telekom.com/x")
    for url in ("http://accounts.login.idm.telekom.com/x", "https://telekom.com.example.org/x",
                "https://eviltelekom.com/x", "https://user@telekom.com/", None):
        assert not _trusted(url)
    with pytest.raises(AccountError):
        await TelekomAccount(None)._request("x", "GET", "https://example.org")
