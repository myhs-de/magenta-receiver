"""Fetch the favourites from the connected Telekom account on request."""
from homeassistant.components.button import ButtonEntity
from homeassistant.exceptions import HomeAssistantError

from .account import AccountError, get_account
from .const import DOMAIN, instance_name


async def async_setup_entry(hass, entry, async_add_entities):
    if (await get_account(hass)).connected:
        async_add_entities([RefreshFavorites(entry, hass.data[DOMAIN][entry.entry_id])])


class RefreshFavorites(ButtonEntity):
    _attr_icon = "mdi:playlist-star"

    def __init__(self, entry, data):
        self._refresh = data["refresh_account"]
        self._attr_unique_id = entry.entry_id + "_refresh_favorites"
        self._attr_name = instance_name(entry) + " Favoriten aktualisieren"
        self._attr_device_info = {"identifiers": {(DOMAIN, entry.entry_id)}}

    async def async_press(self):
        try:
            await self._refresh(manual=True)
        except AccountError as exc:
            raise HomeAssistantError(f"Favoriten nicht aktualisiert ({exc}). Die bisherige Liste bleibt aktiv.") from exc
