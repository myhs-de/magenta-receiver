import asyncio
import time
from ipaddress import ip_address

import pytest
from homeassistant.config_entries import SOURCE_USER, SOURCE_ZEROCONF
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from custom_components.magenta_one_epg.const import reachable_image
from custom_components.magenta_one_epg.direct_adb import NotAuthorized, parse_identity
from custom_components.magenta_one_epg.programme_cache import ProgrammeImageCache

from .conftest import DOMAIN, PNG

PLAYER = "media_player.test"


def call(hass, service, **data):
    return hass.services.async_call("media_player", service, {"entity_id": PLAYER, **data}, blocking=True)


def parts(hass, entry):
    return hass.data[DOMAIN][entry.entry_id]


async def poll(hass, entry, times=1):
    for _ in range(times):
        await parts(hass, entry)["live"].async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)


def digits(box):
    return [c for c in box.commands if "KEYCODE_1" in c or "KEYCODE_2" in c or "KEYCODE_3" in c]


async def test_automatic_channels_programme_and_image(hass, entry):
    state = hass.states.get(PLAYER)
    assert state.state == "playing"
    # RTL is offered as SD and HD under one number: no quality is claimed.
    assert state.attributes["source_list"] == ["1 - Das Erste HD", "2 - ZDF HD", "3 - RTL", "12 - NITRO HD"]
    assert state.attributes["source"] == "1 - Das Erste HD"
    assert state.attributes["naechste_sendung"] == "Danach"
    assert state.attributes["epg_bild_quelle"] == "MagentaTV"
    player = hass.data["media_player"].get_entity(PLAYER)
    assert await player.async_get_media_image() == (PNG, "image/png")
    assert player.station_logo("ZDF").endswith("%2F2.png")


async def test_select_source(hass, entry, box):
    started = time.monotonic()
    await call(hass, "select_source", source="2 - ZDF HD")
    assert box.channel == 2
    assert hass.states.get(PLAYER).attributes["source"] == "2 - ZDF HD"
    assert time.monotonic() - started < 2


async def test_fast_zapping_last_one_wins_without_errors(hass, entry, box):
    await asyncio.gather(*(
        _later(call(hass, "select_source", source=source), delay)
        for source, delay in (("1 - Das Erste HD", 0), ("3 - RTL", 0.1), ("2 - ZDF HD", 0.2))))
    # Digits of different selections must never merge into channel 12.
    assert box.channel == 2
    assert len(digits(box)) == 2


async def _later(action, delay):
    await asyncio.sleep(delay)
    await action


async def test_wrong_channel_is_reported(hass, entry, box, monkeypatch):
    monkeypatch.setattr("custom_components.magenta_one_epg.TUNE_TIMEOUT", 1)
    monkeypatch.setattr(box, "key", lambda name: None)
    with pytest.raises(HomeAssistantError, match="Nummer 2 sollte „ZDF“ sein, die Box meldet „Das Erste“"):
        await call(hass, "select_source", source="2 - ZDF HD")


async def test_next_track_switches_channel_only_in_live_tv(hass, entry, box):
    await call(hass, "media_next_track")
    assert box.channel == 2
    await call(hass, "play_media", media_content_type="app", media_content_id="Netflix")
    assert hass.states.get(PLAYER).attributes["app_name"] == "Netflix"


async def test_short_hiccup_keeps_state(hass, entry, box):
    # Each status is tried twice, so this is two completely failed polls.
    box.fail_next = 4
    await poll(hass, entry, 2)
    assert hass.states.get(PLAYER).state == "playing"
    await poll(hass, entry)
    assert hass.states.get(PLAYER).state == "playing"


async def test_unreachable_is_off_and_recovers(hass, entry, box, monkeypatch):
    box.error = ConnectionRefusedError()
    await poll(hass, entry, 3)
    assert hass.states.get(PLAYER).state == "off"
    assert hass.states.get("remote.test_fernbedienung").state == "off"
    # Wake-on-LAN brings the port back, turn_on then wakes the screen.
    box.awake = False
    box.wol.side_effect = lambda macs, host: setattr(box, "error", None)
    await call(hass, "turn_on")
    assert box.wol.call_args[0] == (["02:11:22:33:44:55"], "192.168.1.50")
    assert box.awake
    await poll(hass, entry)
    assert hass.states.get(PLAYER).state == "playing"


async def test_missing_authorization_is_a_fault(hass, entry, box):
    parts(hass, entry)["direct"].close()
    box.authorized = False
    await poll(hass, entry, 3)
    assert hass.states.get(PLAYER).state == "unavailable"
    with pytest.raises(NotAuthorized):
        await hass.async_add_executor_job(parts(hass, entry)["direct"].shell, "true")


async def test_turn_off_and_volume_show_immediately(hass, entry, box):
    await call(hass, "volume_set", volume_level=0.6)
    assert box.volume == 9
    assert hass.states.get(PLAYER).attributes["volume_level"] == 0.6
    await call(hass, "volume_up")
    assert hass.states.get(PLAYER).attributes["volume_level"] == pytest.approx(10 / 15)
    await call(hass, "turn_off")
    assert hass.states.get(PLAYER).state == "off"
    await poll(hass, entry)
    assert hass.states.get(PLAYER).state == "off"


async def test_filtered_status_only_if_equivalent(hass, entry, box):
    direct = parts(hass, entry)["direct"]
    assert direct.compact
    box.grep_works = False
    direct._command = None
    status = await hass.async_add_executor_job(direct.status)
    assert not direct.compact
    assert status["is_volume_muted"] is False


async def test_new_address_keeps_key(hass, entry, box):
    assert entry.data["serial"] == "MTV123456A"
    old_key = box.keys_used[-1]
    parts(hass, entry)["direct"].close()
    box.error = ConnectionRefusedError()
    await poll(hass, entry, 3)
    box.error = None
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_ZEROCONF}, data=ZeroconfServiceInfo(
        ip_address=ip_address("192.168.1.77"), ip_addresses=[ip_address("192.168.1.77")], port=5555,
        hostname="android.local.", type="_adb._tcp.local.", name="adb-MTV123456A._adb._tcp.local.", properties={}))
    assert result["reason"] == "already_configured"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data["host"] == "192.168.1.77"
    assert parts(hass, entry)["direct"].host == "192.168.1.77"
    assert box.keys_used[-1] == old_key
    assert hass.states.get(PLAYER).state == "playing"


async def test_working_receiver_ignores_foreign_announcement(hass, entry):
    await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_ZEROCONF}, data=ZeroconfServiceInfo(
        ip_address=ip_address("192.168.1.99"), ip_addresses=[ip_address("192.168.1.99")], port=5555,
        hostname="x.local.", type="_adb._tcp.local.", name="adb-MTV123456A._adb._tcp.local.", properties={}))
    assert entry.data["host"] == "192.168.1.50"


async def test_setup_flow(hass, box):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    data = {"name": "Wohnzimmer", "host": "192.168.1.60", "port": 5555}
    box.authorized = False
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert result["errors"] == {"base": "not_authorized"}
    box.authorized = True
    result = await hass.config_entries.flow.async_configure(result["flow_id"], data)
    assert result["type"] == "create_entry"
    assert result["result"].unique_id == "magenta:MTV123456A"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await hass.config_entries.async_unload(result["result"].entry_id)


async def test_diagnostics_and_test_service(hass, entry):
    from custom_components.magenta_one_epg.diagnostics import async_get_config_entry_diagnostics
    from homeassistant.loader import async_get_integration

    data = await async_get_config_entry_diagnostics(hass, entry)
    assert data["version"] == str((await async_get_integration(hass, DOMAIN)).version)
    assert "MTV123456A" not in str(data) and "192.168" not in str(data)
    result = await hass.services.async_call(DOMAIN, "test_channels", {"entity_id": PLAYER, "count": 1},
                                            blocking=True, return_response=True)
    assert result["sender"][0]["pruefung"] == "verified"


async def test_slow_image_does_not_delay_programme(hass, entry, box, monkeypatch):
    epg = parts(hass, entry)["epg"]
    monkeypatch.setattr(hass.data[DOMAIN + "_programme_images"], "valid", lambda url: time.sleep(1) or True)
    box.channel = 2
    started = time.monotonic()
    await parts(hass, entry)["live"].async_refresh()
    while epg.data["current"].get("sender") != "ZDF":  # noqa: ASYNC110
        await asyncio.sleep(0.02)
    assert time.monotonic() - started < 0.8
    assert hass.states.get(PLAYER).attributes["naechste_sendung"] == "Danach"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert epg.data["current"]["aktuell"]["image"]


def test_image_cache_downloads_in_parallel():
    from concurrent.futures import ThreadPoolExecutor

    loads = []

    def fetch(url):
        loads.append(url)
        time.sleep(0.2)
        return PNG

    cache = ProgrammeImageCache(fetch)
    urls = [f"https://img.example.com/{n}.png" for n in range(4)] * 2
    started = time.monotonic()
    with ThreadPoolExecutor(8) as pool:
        assert all(pool.map(cache.valid, urls))
    assert time.monotonic() - started < 0.6
    assert len(loads) == 4


def test_identity_rejects_placeholders():
    found = parse_identity("unknown\n0123456789ABCDEF\n__MAC__\n02:00:00:00:00:00\nAA:BB:CC:DD:EE:01\n")
    assert found == {"serial": None, "macs": ["aa:bb:cc:dd:ee:01"]}


FAVORITES = ("RTL", "Das Erste", "ZDF")  # deliberately not the standard order
FAVORITES_LABELS = ["1 - RTL", "2 - Das Erste", "3 - ZDF"]


@pytest.fixture
def favorites(monkeypatch):
    base = "custom_components.magenta_one_epg."

    def use(names):
        for module in ("", "favorites.", "media_player."):
            monkeypatch.setattr(base + module + "WEB_FAVORITES", names)

    use(FAVORITES)
    return use


async def reload(hass, entry):
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def sources(hass):
    return hass.states.get(PLAYER).attributes.get("source_list")


@pytest.mark.parametrize("options", [{}, {"auto_channels": True}])
async def test_personal_favourites_always_win(hass, favorites, entry):
    assert sources(hass) == FAVORITES_LABELS
    await parts(hass, entry)["bundesliga"].async_refresh()  # directory is loaded here
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sources(hass) == FAVORITES_LABELS


@pytest.mark.parametrize("options", [{}])
async def test_missing_file_keeps_last_favourites(hass, favorites, entry):
    favorites(())
    await reload(hass, entry)
    assert sources(hass) == FAVORITES_LABELS
    assert hass.states.get(PLAYER).attributes["favoriten_quelle"] == "Gespeicherte Favoriten"


@pytest.mark.parametrize("options", [{}])
async def test_standard_list_is_never_used_silently(hass, entry):
    assert not sources(hass)
    # Logos from the directory still work.
    assert hass.data["media_player"].get_entity(PLAYER).station_logo("ZDF").endswith("%2F2.png")


async def test_announced_images_are_always_delivered(hass, entry, box, monkeypatch, hass_client_no_auth):
    client = await hass_client_no_auth()
    cache = hass.data[DOMAIN + "_programme_images"]

    async def load(url):
        reply = await client.get(url)
        return reply.status, reply.content_type, await reply.read()

    assert await load(hass.states.get(PLAYER).attributes["entity_picture"]) == (200, "image/png", PNG)
    player = hass.data["media_player"].get_entity(PLAYER)
    guide = await player.async_browse_media("channel", "2 - ZDF HD")
    preview = guide.children[0].thumbnail
    assert preview.startswith("/api/media_player_proxy/")
    assert (await load(preview))[0] == 200
    # An address from outside is never fetched on request.
    assert (await player.async_get_browse_image("channel", "2 - ZDF HD", "https://img.example.com/x.png"))[0]

    # No image source works at all: still a picture, for player and guide.
    monkeypatch.setattr(cache, "get", lambda url: (None, None))
    for url in (hass.states.get(PLAYER).attributes["entity_picture"], preview):
        status, mime, data = await load(url)
        assert (status, mime) == (200, "image/png")
        assert data != PNG and data.startswith(b"\x89PNG")


async def test_replacement_does_not_block_the_real_picture(hass, entry, monkeypatch):
    player = hass.data["media_player"].get_entity(PLAYER)
    first = hass.states.get(PLAYER).attributes["entity_picture"]
    cache = hass.data[DOMAIN + "_programme_images"]
    with monkeypatch.context() as broken:
        broken.setattr(cache, "get", lambda url: (None, None))
        assert (await player.async_get_media_image())[0] != PNG
        # Browsers cache per address for an hour: the next try needs a new one.
        second = hass.states.get(PLAYER).attributes["entity_picture"]
        assert second != first
        await player.async_get_media_image()  # no endless loop of new addresses
        assert hass.states.get(PLAYER).attributes["entity_picture"] == second
    assert await player.async_get_media_image() == (PNG, "image/png")


async def test_logos_use_reachable_service_and_are_preloaded(hass, entry):
    url = hass.data["media_player"].get_entity(PLAYER).station_logo("NITRO")
    assert url.startswith("https://ngiss.t-online.de/iss?")
    assert "dt-image-storage.broadpeak-vcdn.com%2F12.png" in url
    assert url in hass.data[DOMAIN + "_programme_images"].cache
    assert reachable_image("https://img.example.com/a.jpg", 1, 1) == "https://img.example.com/a.jpg"


async def test_missing_logo_file_uses_directory_logo(hass, entry, monkeypatch):
    player = hass.data["media_player"].get_entity(PLAYER)
    assert await player._station_image("ZDF", 99999) == (PNG, "image/png")
    # Never the logo of the running channel for another one.
    assert await player._station_image("Unbekannt") == (None, None)


async def test_station_logo_instead_of_app_logo_while_tuning(hass, entry, box, monkeypatch):
    player = hass.data["media_player"].get_entity(PLAYER)
    tuning = hass.async_create_task(call(hass, "select_source", source="2 - ZDF HD"))
    await asyncio.sleep(0.05)
    # Shown at once, long before the receiver confirms the channel.
    assert player.media_image_url.endswith("%2F2.png")
    assert await player.async_get_media_image() == (PNG, "image/png")
    await tuning
    await hass.async_block_till_done(wait_background_tasks=True)
    assert player.media_image_url.endswith("/a.jpg")

    # Changed with the original remote: a short gap keeps the last station ...
    box.silent = True
    await poll(hass, entry)
    assert player.media_channel is None
    assert player.media_image_url.endswith("%2F2.png")
    # ... but the MagentaTV menu gets its own logo after a while.
    monkeypatch.setattr("custom_components.magenta_one_epg.STATION_GAP", 0)
    assert player.media_image_url == player.current_app_logo


async def test_logos_survive_restart_without_directory(hass, entry, monkeypatch):
    def offline(*_, **__):
        raise OSError

    hass.data.pop(DOMAIN + "_shared_epg")
    monkeypatch.setattr("custom_components.magenta_one_epg.api.EPGClient._http", offline)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    player = hass.data["media_player"].get_entity(PLAYER)
    assert player.media_image_url.endswith("%2F1.png")
