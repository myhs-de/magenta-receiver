"""Choose the channel list a receiver starts with."""
if __package__:
    from .web_favorites import WEB_FAVORITES, WEB_QUALITIES
else:
    from web_favorites import WEB_FAVORITES, WEB_QUALITIES

def initial_favorites(saved, adb_id):
    """Use the saved per-receiver list or the verified web snapshot."""
    if saved and isinstance(saved.get("channels"), list) and saved["channels"]:
        count=len(saved["channels"])
        return {**saved,"status":"verfügbar","vollstaendig":True,
                "erfasst":count,"erwartet":count,"quelle":"ADB-Import"}
    if not WEB_FAVORITES:
        return {"channels":[],"status":"keine Senderliste eingerichtet","vollstaendig":False,
                "erfasst":0,"erwartet":None,"stamp":None,"quelle":None}
    # The supplied account web export explicitly marks positions 1–127 as
    # favorites. Use this verified snapshot for either receiver when it has
    # no complete per-entry import, never replace a successful saved import.
    channels=[{"number":i,"name":name,"quality":WEB_QUALITIES.get(i)} for i,name in enumerate(WEB_FAVORITES,1)]
    return {"channels":channels,"status":"verfügbar (Web-Liste)","vollstaendig":True,
            "erfasst":len(channels),"erwartet":len(channels),
            "stamp":None,"quelle":"MagentaTV-Websenderliste (08.12.2026)"}

def account_favorites(rows,updated):
    """The user's favourites as stored in the Telekom account."""
    return {"channels":rows,"status":"verfügbar (Telekom-Konto)","vollstaendig":True,
            "erfasst":len(rows),"erwartet":len(rows),"stamp":updated,"quelle":"Telekom-Konto"}

def copied_favorites(rows):
    """Last known personal list, if its file has gone missing."""
    return {"channels":rows,"status":"verfügbar (gespeicherte Kopie)","vollstaendig":True,
            "erfasst":len(rows),"erwartet":len(rows),"stamp":None,"quelle":"Gespeicherte Favoriten"}

def automatic_favorites(rows):
    """Only on request: the provider's public numbering, not the favourites order."""
    return {"channels":rows,"status":"verfügbar (automatisch)","vollstaendig":True,
            "erfasst":len(rows),"erwartet":len(rows),"stamp":None,"quelle":"MagentaTV-Senderverzeichnis"}
