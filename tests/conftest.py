"""A simulated MagentaTV One behind the real ADB client interface."""
import re
import time
from unittest.mock import patch

import pytest
import custom_components.magenta_one_epg  # noqa: F401
from pytest_homeassistant_custom_component.common import MockConfigEntry

DOMAIN = "magenta_one_epg"
PACKAGE = "de.telekom.magentatv.androidtv"
CHANNELS = {1: "Das Erste", 2: "ZDF", 3: "RTL", 12: "NITRO"}


class FakeBox:
    """State of the receiver, shared by all connections to it."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.awake = True
        self.channel = 1
        self.app = PACKAGE
        self.volume = 5
        self.muted = False
        self.silent = False  # live TV without channel data, as while tuning
        self.error = None  # raised on every connect and command
        self.fail_next = 0
        self.authorized = True
        self.grep_works = True
        self.serial = "MTV123456A"
        self.commands = []
        self.keys_used = []
        self.connects = 0
        self.digits = ""
        self.digit_time = 0.0

    def check(self):
        if self.fail_next:
            self.fail_next -= 1
            raise TimeoutError("simulated hiccup")
        if self.error:
            raise self.error

    def key(self, name):
        if name == "WAKEUP":
            self.awake = True
        elif name == "SLEEP":
            self.awake = False
        elif name == "TV":
            self.app = PACKAGE
        elif name == "CHANNEL_UP":
            numbers = sorted(CHANNELS)
            self.channel = numbers[(numbers.index(self.channel) + 1) % len(numbers)]
        elif name == "VOLUME_UP":
            self.volume += 1
        elif name.isdigit():
            # Like the real one: digits in quick succession form one number.
            if time.monotonic() - self.digit_time > 2:
                self.digits = ""
            self.digits += name
            self.digit_time = time.monotonic()
            if int(self.digits) in CHANNELS:
                self.channel = int(self.digits)

    def status(self, compact):
        power = f"  mWakefulness={'Awake' if self.awake else 'Asleep'}\n"
        audio = f"- STREAM_MUSIC:\n   Muted: {str(self.muted).lower()}\n   Min: 0\n"
        if compact and not self.grep_works:
            power = audio = ""
        media = "MEDIA SESSION SERVICE (dumpsys media_session)\n"
        if self.app == PACKAGE and not self.silent:
            media += (
                f"  Media button session is {PACKAGE}/PlayerLtvService (userId=0)\n"
                f"    PlayerLtvService {PACKAGE}/PlayerLtvService (userId=0)\n"
                "      active=true\n"
                "      state=PlaybackState {state=3, position=0, speed=1.0}\n"
                f"      metadata: size=3, description=Tagesschau, {CHANNELS[self.channel]}, null\n"
            )
        return (
            f"{power}__MAGENTA_MEDIA__\n{media}__MAGENTA_VOLUME__\n"
            f"volume is {self.volume} in range [0..15]\n__MAGENTA_AUDIO__\n{audio}"
            f"__MAGENTA_APP__\n  topResumedActivity=ActivityRecord{{1 u0 {self.app}/.Main t1}}\n"
            "__MAGENTA_UPTIME__\n1000.00 900.00\n"
        )

    def run(self, command):
        self.commands.append(command)
        self.check()
        if "__MAGENTA_MEDIA__" in command:
            return self.status("dumpsys power |" in command)
        if command.startswith("getprop"):
            return f"{self.serial}\n\n__MAC__\n02:11:22:33:44:55\n"
        if command.startswith("pm path"):
            return "package:/system/app/magenta.apk"
        if "query-activities" in command:
            return "com.netflix.ninja/.MainActivity\n__MAGENTA_PACKAGES__\npackage:com.netflix.ninja\n"
        if command.startswith("am start"):
            self.app = "com.netflix.ninja" if "netflix" in command else PACKAGE
        if match := re.search(r"--set (\d+)", command):
            self.volume = int(match[1])
        for name in re.findall(r"KEYCODE_(\w+)", command):
            self.key(name)
        return ""


BOX = FakeBox()


class FakeDevice:
    def __init__(self, host, port, **_):
        self.host = host

    def connect(self, rsa_keys, auth_callback=None, **_):
        BOX.connects += 1
        BOX.check()
        BOX.keys_used.append(rsa_keys[0].GetPublicKey())
        if not BOX.authorized:
            auth_callback(self)
            raise TimeoutError
        return True

    def shell(self, command, **_):
        return BOX.run(command)

    def close(self):
        pass


def feed(url, params, headers=None):
    """The public MagentaTV feed, in the shape the real service returns."""
    if url.endswith("manifest"):
        return {}
    if "channel-stations" in url:
        rows = []
        for number, name in CHANNELS.items():
            for quality in ("SD", "HD") if name == "RTL" else ("HD",):
                rows.append({
                    "id": f"http://x/ChannelSchedule/{1000 + number}{int(quality == 'HD')}",
                    "dt$displayChannelNumber": number, "dt$isRadio": False, "dt$isAdult": False,
                    "stations": {f"http://x/Station/{9000 + number}": {
                        "title": name, "dt$quality": quality,
                        "thumbnails": {"stationLogoColored": {
                            "url": f"https://dt-image-storage.broadpeak-vcdn.com/{number}.png"}}}},
                })
        return {"entries": rows}
    now = time.time() * 1000
    return {"entries": [
        {"id": "http://x/ChannelSchedule/" + sid, "listings": [
            {"startTime": now - 6e5, "endTime": now + 6e5, "program": {
                "title": "Tagesschau", "thumbnails": {"a": {"url": "https://img.example.com/a.jpg", "width": 160, "height": 90}}}},
            {"startTime": now + 6e5, "endTime": now + 12e5, "program": {"title": "Danach"}}]}
        for sid in params["byId"].split("|")]}


PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 30 + b"IEND\xaeB`\x82"


@pytest.fixture(autouse=True)
def environment(enable_custom_integrations, hass_config_dir_tmp, hass):
    base = "custom_components.magenta_one_epg."
    BOX.reset()
    hass.config.components.add("zeroconf")
    hass.config.components.add("network")
    with (
        patch("adb_shell.adb_device.AdbDeviceTcp", FakeDevice),
        patch(base + "api.EPGClient._http", side_effect=feed),
        patch(base + "programme_cache.download_public_image", return_value=PNG),
        patch(base + "tvmovie_artwork.fetch", side_effect=OSError),
        patch(base + "artwork.XMLTVArtwork._fetch", side_effect=OSError),
        patch(base + "play_catalog.fetch_listing", return_value={}),
        patch(base + "icon_cache.IconCache.resolve", return_value=(None, None)),
        patch(base + "direct_adb.send_wol") as wol,
    ):
        BOX.wol = wol
        yield


@pytest.fixture
def hass_config_dir_tmp(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    return tmp_path


@pytest.fixture
def box():
    return BOX


@pytest.fixture
def options():
    return {"auto_channels": True}


@pytest.fixture
async def entry(hass, box, options):
    entry = MockConfigEntry(domain=DOMAIN, title="Test", data={
        "name": "Test", "host": "192.168.1.50", "port": 5555, "primary": True}, options=options)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
def mock_bluetooth_adapters():
    """Not needed here; the packaged version may not match habluetooth."""
