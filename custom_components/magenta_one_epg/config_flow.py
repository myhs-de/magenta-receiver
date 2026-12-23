"""Configure a receiver directly using local network ADB and an individual name."""
import ipaddress
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from .const import DOMAIN, CONF_NAME, CONF_PRIMARY, CONF_HOST, CONF_PORT, instance_name, option
from .direct_adb import DirectADB

class MagentaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION=1
    async def async_step_zeroconf(self,discovery_info):
        from .discovery import candidate
        endpoint=candidate(discovery_info)
        if not endpoint:return self.async_abort(reason="not_magenta")
        host,port=endpoint
        if any(option(e,CONF_HOST,None)==host and option(e,CONF_PORT,5555)==port for e in self.hass.config_entries.async_entries(DOMAIN)):
            return self.async_abort(reason="already_configured")
        # ADB service discovery is not proof of MagentaTV; a user must confirm
        # the local IP, and the existing probe must find the MagentaTV app.
        self._discovered_endpoint=endpoint
        self.context["title_placeholders"]={"name":"Mögliche MagentaTV One ("+host+")"}
        return await self.async_step_user()

    async def async_step_user(self,user_input=None):
        entries=self.hass.config_entries.async_entries(DOMAIN)
        used_names={instance_name(e).casefold() for e in entries}
        errors={}
        default_name="MagentaTV"
        n=2
        while default_name.casefold() in used_names:
            default_name=f"MagentaTV {n}"
            n+=1
        default_host,default_port=getattr(self,"_discovered_endpoint",("",5555))
        if user_input:
            name=str(user_input[CONF_NAME]).strip()
            host=str(user_input[CONF_HOST]).strip()
            port=int(user_input[CONF_PORT])
            default_name,default_host,default_port=name,host,port
            if not name or name.casefold() in used_names:
                errors[CONF_NAME]="duplicate_name" if name else "invalid_name"
            try:
                ip=ipaddress.IPv4Address(host)
                if not ip.is_private or ip.is_loopback or ip.is_unspecified or ip.is_multicast:
                    raise ValueError
                host=str(ip)
            except ValueError:
                errors[CONF_HOST]="invalid_host"
            if not errors:
                if any(option(e,CONF_HOST,None)==host and option(e,CONF_PORT,5555)==port for e in entries):
                    return self.async_abort(reason="already_configured")
                # A unique ID remains stable after a later IP change; a historic
                # endpoint may be reused by a different receiver.
                import uuid
                await self.async_set_unique_id("magenta:"+str(uuid.uuid4()))
                self._abort_if_unique_id_configured()
                transport=DirectADB(host,port,self.hass.config.path(".storage",DOMAIN,"keys"),auth_timeout=25)
                try:
                    await self.hass.async_add_executor_job(transport.probe)
                except ValueError:
                    errors["base"]="not_magenta"
                except Exception:
                    errors["base"]="cannot_connect"
                if not errors:
                    return self.async_create_entry(title=name,data={
                        CONF_NAME:name,CONF_HOST:host,CONF_PORT:port,CONF_PRIMARY:not bool(entries)})
        schema=vol.Schema({
            vol.Required(CONF_NAME,default=default_name):str,
            vol.Required(CONF_HOST,default=default_host):str,
            vol.Required(CONF_PORT,default=default_port):vol.All(vol.Coerce(int),vol.Range(min=1,max=65535)),
        })
        return self.async_show_form(step_id="user",data_schema=schema,errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return MagentaOptionsFlow()

class MagentaOptionsFlow(config_entries.OptionsFlowWithReload):
    async def async_step_init(self,user_input=None):
        from .const import (option,CONF_POLL,CONF_EPG_POLL,CONF_APP_POLL,CONF_ARTWORK,
                            CONF_FAVORITES_FILE,DEFAULT_POLL,DEFAULT_EPG_POLL,DEFAULT_APP_POLL,
                            CONF_STANDBY_POLL,DEFAULT_STANDBY_POLL,CONF_FAVORITES_PATH)
        entry=self.config_entry
        errors={}
        direct=CONF_HOST in entry.data
        fields={
            vol.Required(CONF_POLL,default=option(entry,CONF_POLL,DEFAULT_POLL)):vol.All(vol.Coerce(int),vol.Range(min=3,max=60)),
            vol.Required(CONF_STANDBY_POLL,default=option(entry,CONF_STANDBY_POLL,DEFAULT_STANDBY_POLL)):vol.All(vol.Coerce(int),vol.Range(min=10,max=120)),
            vol.Required(CONF_FAVORITES_PATH,default=option(entry,CONF_FAVORITES_PATH,"magenta_one_favorites.json")):str,
            vol.Required(CONF_EPG_POLL,default=option(entry,CONF_EPG_POLL,DEFAULT_EPG_POLL)):vol.All(vol.Coerce(int),vol.Range(min=1,max=30)),
            vol.Required(CONF_APP_POLL,default=option(entry,CONF_APP_POLL,DEFAULT_APP_POLL)):vol.All(vol.Coerce(int),vol.Range(min=5,max=120)),
            vol.Required(CONF_ARTWORK,default=option(entry,CONF_ARTWORK,True)):bool,
            vol.Required(CONF_FAVORITES_FILE,default=option(entry,CONF_FAVORITES_FILE,False)):bool,
        }
        if direct:
            fields[vol.Required(CONF_HOST,default=option(entry,CONF_HOST,entry.data[CONF_HOST]))]=str
            fields[vol.Required(CONF_PORT,default=option(entry,CONF_PORT,5555))]=vol.All(vol.Coerce(int),vol.Range(min=1,max=65535))
        if user_input is not None:
            import re
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}\.json",user_input[CONF_FAVORITES_PATH]):
                errors[CONF_FAVORITES_PATH]="invalid_favorites_path"
            if direct:
                try:
                    addr=ipaddress.IPv4Address(user_input[CONF_HOST])
                    if not addr.is_private or addr.is_loopback or addr.is_unspecified or addr.is_multicast:raise ValueError
                    user_input[CONF_HOST]=str(addr)
                except ValueError:errors[CONF_HOST]="invalid_host"
                if not errors:
                    host,port=user_input[CONF_HOST],user_input[CONF_PORT]
                    for other in self.hass.config_entries.async_entries(DOMAIN):
                        if other.entry_id!=entry.entry_id and option(other,CONF_HOST,None)==host and option(other,CONF_PORT,5555)==port:
                            errors["base"]="already_used"
                    changed=(host,port)!=(option(entry,CONF_HOST,None),option(entry,CONF_PORT,5555))
                    if changed and not errors:
                        transport=DirectADB(host,port,self.hass.config.path(".storage",DOMAIN,"keys"),auth_timeout=25)
                        try:await self.hass.async_add_executor_job(transport.probe)
                        except ValueError:errors["base"]="not_magenta"
                        except Exception:errors["base"]="cannot_connect"
            if not errors:
                return self.async_create_entry(title="",data=user_input)
        return self.async_show_form(step_id="init",data_schema=vol.Schema(fields),errors=errors)
