"""Bundesliga programme and active channel sensors."""
from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from .const import DOMAIN, instance_label

async def async_setup_entry(hass,entry,async_add_entities):
    data=hass.data[DOMAIN][entry.entry_id]
    async_add_entities([LiveSensor(entry,data["live"],"sender","MagentaTV One Aktueller Sender"),
      LiveSensor(entry,data["live"],"titel","MagentaTV One Aktuelle Sendung"),
      BundesligaSensor(entry,data["epg"]), DirectorySensor(entry,data["favorites"])])

class LiveSensor(CoordinatorEntity,SensorEntity):
    def __init__(self,entry,coord,key,name):
        super().__init__(coord);self.key=key;self._attr_name=instance_label(entry,name, "Aktueller Sender" if key=="sender" else "Aktuelle Sendung")
        self._attr_unique_id=entry.entry_id+"_"+key
        self._attr_icon="mdi:television"
    @property
    def native_value(self):return (self.coordinator.data or {}).get(self.key)

class BundesligaSensor(CoordinatorEntity,SensorEntity):
    _unrecorded_attributes=frozenset({"geprueft"})
    _attr_name="Bundesliga MagentaTV EPG"
    _attr_icon="mdi:television-guide"
    def __init__(self,entry,coord):
        super().__init__(coord);self._attr_unique_id=entry.entry_id+"_bundesliga"
        self._attr_name=instance_label(entry,"Bundesliga MagentaTV EPG","Bundesliga EPG")
    @property
    def data(self):return (self.coordinator.data or {}).get("bundesliga",{})
    @property
    def native_value(self):return self.data.get("status","wartet")
    @property
    def extra_state_attributes(self):
        return {k:self.data.get(k) for k in ("datum","geprueft","programme","kanale","fehler")}

class DirectorySensor(CoordinatorEntity,SensorEntity):
    _unrecorded_attributes=frozenset({"sender","diagnose","letzter_import"})
    _attr_name="MagentaTV One Favoritenliste"
    _attr_icon="mdi:format-list-numbered"
    def __init__(self,entry,coord):
        super().__init__(coord);self._attr_unique_id=entry.entry_id+"_directory"
        self._attr_name=instance_label(entry,"MagentaTV One Favoritenliste","Favoritenliste")
    @property
    def data(self):return self.coordinator.data or {}
    @property
    def native_value(self):
        return len(self.data.get("channels",[]))
    @property
    def extra_state_attributes(self):
        return {"sender":self.data.get("channels",[]),"status":self.data.get("status","wartet"),
          "fehler":self.data.get("fehler"),"diagnose":self.data.get("diagnose"),"letzter_import":self.data.get("stamp"),"erfasst":self.data.get("erfasst"),"erwartet":self.data.get("erwartet"),
          "vollstaendig":self.data.get("vollstaendig",False),"quelle":self.data.get("quelle")}
