"""Standalone HA remote for the same local ADB connection."""
from homeassistant.components.remote import RemoteEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.exceptions import HomeAssistantError
from .const import DOMAIN, instance_name, reachable
from .remote_keys import make_key_command

async def async_setup_entry(hass,entry,async_add_entities):
    async_add_entities([MagentaRemote(entry,hass.data[DOMAIN][entry.entry_id])])

class MagentaRemote(CoordinatorEntity,RemoteEntity):
    _attr_icon="mdi:remote-tv"
    def __init__(self,entry,data):
        super().__init__(data["live"])
        self.data=data
        self._attr_unique_id=entry.entry_id+"_remote"
        self._attr_name=instance_name(entry)+" Fernbedienung"
        self._attr_device_info={"identifiers":{(DOMAIN,entry.entry_id)},"name":instance_name(entry),
                                "manufacturer":"Telekom","model":"MagentaTV One"}
    @property
    def available(self):
        return super().available and reachable(self.data,self.coordinator.data)
    @property
    def is_on(self):
        return (self.coordinator.data or {}).get("playback") not in (None,"off","unknown")
    async def async_turn_on(self,**kwargs):
        await self.data["device_command"]("turn_on")
    async def async_turn_off(self,**kwargs):
        await self.data["device_command"]("turn_off")
    async def async_send_command(self,command,**kwargs):
        try:
            cmd=make_key_command(command,kwargs.get("num_repeats",1),kwargs.get("delay_secs") if kwargs.get("delay_secs") is not None else 0.2,kwargs.get("hold_secs",0))
        except (ValueError,TypeError) as exc:
            raise HomeAssistantError(str(exc)) from exc
        await self.data["key_command"](cmd)
