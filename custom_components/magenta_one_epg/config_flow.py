"""Configure a receiver directly using local network ADB and an individual name."""
from datetime import datetime, timezone
import ipaddress
import logging
import uuid
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from .account import (LOGIN_PAGE, AccountError, LoginPending, TelekomAccount, best_mode,
                      compare, examples, get_account, readings)
from .favorites import initial_favorites
from homeassistant.helpers.selector import (SelectOptionDict, SelectSelector, SelectSelectorConfig,
                                            SelectSelectorMode)
from .const import DOMAIN, CONF_NAME, CONF_PRIMARY, CONF_HOST, CONF_PORT, CONF_KEY_ID, CONF_SERIAL, CONF_MACS, instance_name, option
from .direct_adb import DirectADB, NotAuthorized, default_key_id

_LOGGER=logging.getLogger(__name__)

class MagentaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION=1
    async def async_step_zeroconf(self,discovery_info):
        from .discovery import candidate, discovered_serial
        endpoint=candidate(discovery_info)
        if not endpoint:return self.async_abort(reason="not_magenta")
        host,port=endpoint
        if any(option(e,CONF_HOST,None)==host and option(e,CONF_PORT,5555)==port for e in self.hass.config_entries.async_entries(DOMAIN)):
            return self.async_abort(reason="already_configured")
        serial=discovered_serial(discovery_info)
        if serial:
            for entry in self.hass.config_entries.async_entries(DOMAIN):
                if entry.data.get(CONF_SERIAL)==serial:
                    self._follow_address(entry,host,port)
                    return self.async_abort(reason="already_configured")
        await self.async_set_unique_id("magenta:"+(serial or f"{host}:{port}"))
        self._abort_if_unique_id_configured()
        # ADB service discovery is not proof of MagentaTV; a user must confirm
        # the local IP, and the existing probe must find the MagentaTV app.
        self._discovered_endpoint=endpoint
        self.context["title_placeholders"]={"name":"Mögliche MagentaTV One ("+host+")"}
        return await self.async_step_user()

    def _follow_address(self,entry,host,port):
        """The same receiver got a new IP address: update and reconnect."""
        loaded=self.hass.data.get(DOMAIN,{}).get(entry.entry_id)
        if loaded and (loaded["live"].data or {}).get("connected"):return
        address={CONF_HOST:host,CONF_PORT:port}
        options={**entry.options,**{k:v for k,v in address.items() if k in entry.options}}
        self.hass.config_entries.async_update_entry(entry,data={**entry.data,**address},options=options)
        self.hass.config_entries.async_schedule_reload(entry.entry_id)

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
                transport=DirectADB(host,port,self.hass.config.path(".storage",DOMAIN,"keys"),auth_timeout=25)
                identity={}
                try:
                    identity=await self.hass.async_add_executor_job(transport.probe)
                except NotAuthorized:
                    errors["base"]="not_authorized"
                except ValueError:
                    errors["base"]="not_magenta"
                except Exception:
                    errors["base"]="cannot_connect"
                if not errors:
                    serial=identity.get("serial")
                    if serial and any(e.data.get(CONF_SERIAL)==serial for e in entries):
                        return self.async_abort(reason="already_configured")
                    # The serial number survives address changes. Without one, a
                    # random ID avoids confusing two receivers on a reused address.
                    await self.async_set_unique_id("magenta:"+(serial or str(uuid.uuid4())),raise_on_progress=False)
                    self._abort_if_unique_id_configured()
                    data={CONF_NAME:name,CONF_HOST:host,CONF_PORT:port,CONF_PRIMARY:not bool(entries),
                          CONF_KEY_ID:default_key_id(host,port)}
                    if serial:data[CONF_SERIAL]=serial
                    if identity.get("macs"):data[CONF_MACS]=identity["macs"]
                    return self.async_create_entry(title=name,data=data)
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
    _client=None
    _code=None
    _readings=None
    _known=None

    async def async_step_init(self,user_input=None):
        connected=(await get_account(self.hass)).connected
        return self.async_show_menu(step_id="init",menu_options=
            ["settings","account_login","account_disconnect"] if connected else ["settings","account_login"])

    def _finish_account(self):
        """The account serves every receiver, so all of them take over the list."""
        for entry in self.hass.config_entries.async_loaded_entries(DOMAIN):
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_create_entry(title="",data=dict(self.config_entry.options))

    def _account_failed(self,exc):
        _LOGGER.warning("Anmeldung für MagentaTV-Favoriten fehlgeschlagen: %s",exc)
        return self.async_abort(reason="account_failed",description_placeholders={"error":str(exc)})

    async def async_step_account_disconnect(self,user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="account_disconnect",data_schema=vol.Schema({}))
        await (await get_account(self.hass)).disconnect()
        return self._finish_account()

    async def async_step_account_login(self,user_input=None):
        self._client=TelekomAccount(async_get_clientsession(self.hass))
        try:self._code=await self._client.start_login()
        except AccountError as exc:return self._account_failed(exc)
        return await self.async_step_account_code()

    def _show_code(self,errors=None):
        code,minutes=self._code
        return self.async_show_form(step_id="account_code",data_schema=vol.Schema({}),errors=errors or {},
            description_placeholders={"url":LOGIN_PAGE,"code":code,"minutes":str(minutes)})

    async def async_step_account_code(self,user_input=None):
        if user_input is None:return self._show_code()
        try:
            if not self._client.refresh_token:await self._client.finish_login()
        except LoginPending:
            return self._show_code({"base":"code_pending"})
        except AccountError as exc:
            # Not confirmed in time or refused: offer a fresh code once more.
            _LOGGER.warning("MagentaTV-Code nicht bestätigt: %s",exc)
            try:self._code=await self._client.start_login()
            except AccountError as again:return self._account_failed(again)
            return self._show_code({"base":"code_failed"})
        try:
            found=await self._client.favorites()
            directory=await self._directory()
        except AccountError as exc:return self._account_failed(exc)
        current=self._known_favorites()
        mode=best_mode(found,directory,current)
        self._readings=readings(found,directory,mode)
        if not self._readings:
            return self._account_failed(AccountError("Sender zuordnen","kein Sender erkannt; "+self._client.shape))
        self._known=current
        return await self.async_step_account_confirm()

    def _known_favorites(self):
        """A personal list to compare with; the standard order proves nothing."""
        own=initial_favorites(None,None)["channels"]
        if own:return own
        data=self.hass.data.get(DOMAIN,{}).get(self.config_entry.entry_id)
        shown=(data["favorites"].data or {}) if data else {}
        return [] if shown.get("quelle")=="MagentaTV-Senderverzeichnis" else shown.get("channels",[])

    async def _directory(self):
        from .programme_cache import get_shared
        try:return await get_shared(self.hass).directory(self.hass,datetime.now(timezone.utc))
        except Exception as exc:raise AccountError("Senderverzeichnis",type(exc).__name__) from exc

    async def async_step_account_confirm(self,user_input=None):
        choices={mode:(rows,unknown) for mode,rows,unknown in self._readings}
        if user_input is None:
            mode,rows,unknown=self._readings[0]
            labels=examples(self._readings)
            if self._known:
                labels=[f"{label} ({compare(row[1],self._known)[0]}/{len(row[1])} ✓)" for label,row in zip(labels,self._readings,strict=True)]
            schema=vol.Schema({vol.Required("order",default=mode):SelectSelector(SelectSelectorConfig(
                options=[SelectOptionDict(value=row[0],label=label) for row,label in zip(self._readings,labels,strict=True)],
                mode=SelectSelectorMode.LIST))}) if len(choices)>1 else vol.Schema({})
            return self.async_show_form(step_id="account_confirm",data_schema=schema,description_placeholders={
                "total":str(len(rows)),"known":str(len(self._known)),
                "same":str(compare(rows,self._known)[0]),"unknown":str(unknown)})
        mode=user_input.get("order",self._readings[0][0])
        await (await get_account(self.hass)).connect(self._client,mode,choices[mode][0])
        return self._finish_account()

    async def async_step_settings(self,user_input=None):
        from .const import (option,CONF_POLL,CONF_EPG_POLL,CONF_APP_POLL,CONF_ARTWORK,
                            CONF_FAVORITES_FILE,DEFAULT_POLL,DEFAULT_EPG_POLL,DEFAULT_APP_POLL,
                            CONF_STANDBY_POLL,DEFAULT_STANDBY_POLL,CONF_FAVORITES_PATH,CONF_AUTO_CHANNELS)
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
            vol.Required(CONF_AUTO_CHANNELS,default=option(entry,CONF_AUTO_CHANNELS,False)):bool,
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
                        transport=DirectADB(host,port,self.hass.config.path(".storage",DOMAIN,"keys"),auth_timeout=25,
                                            key_id=entry.data.get(CONF_KEY_ID))
                        try:await self.hass.async_add_executor_job(transport.probe)
                        except NotAuthorized:errors["base"]="not_authorized"
                        except ValueError:errors["base"]="not_magenta"
                        except Exception:errors["base"]="cannot_connect"
            if not errors:
                return self.async_create_entry(title="",data=user_input)
        return self.async_show_form(step_id="settings",data_schema=vol.Schema(fields),errors=errors)
