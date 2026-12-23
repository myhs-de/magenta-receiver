"""Translate validated personal channel numbers into read-only-source remote keys."""
import re
from functools import lru_cache
import unicodedata
if __package__:
    from .web_favorites import WEB_FAVORITES, WEB_QUALITIES
else:
    from web_favorites import WEB_FAVORITES, WEB_QUALITIES

def clean_channel_name(name):
    return re.sub(r"\s*\(Sky\)", "", str(name or ""), flags=re.I).strip()

def channel_quality(name):
    match=re.search(r"(?:^|\s)(4K|UHD|HD|SD)$",clean_channel_name(name),re.I)
    return match.group(1).upper() if match else None

@lru_cache(maxsize=2048)
def channel_identity(name):
    value=unicodedata.normalize("NFKD",clean_channel_name(name).casefold())
    value=re.sub(r"\s+(?:uhd|hd|sd|4k)$","",value)
    return "".join(c for c in value if c.isascii() and c.isalnum())

# Only infer a suffix by name if that name has a single known quality.
_qualities={}
for i,name in enumerate(WEB_FAVORITES,1):
    _qualities.setdefault(channel_identity(name),set()).add(WEB_QUALITIES.get(i))
def display_channel_name(row):
    name=clean_channel_name(row.get("name"))
    if channel_quality(name):return name
    quality=row.get("quality")
    if not quality:
        known=_qualities.get(channel_identity(name),set())
        if len(known)==1:quality=next(iter(known))
    return f"{name} {quality}" if quality in ("HD","UHD","4K") else name

def channel_options(rows):
    valid=[r for r in rows if isinstance(r,dict) and isinstance(r.get("name"),str)
           and r["name"].strip() and re.fullmatch(r"[1-9][0-9]{0,3}",str(r.get("number","")))]
    return {f'{r["number"]} - {display_channel_name(r)}':r for r in sorted(valid,key=lambda r:int(r["number"]))}

def match_channel(options,active):
    """Resolve receiver metadata to exactly one source, never guess duplicates."""
    if not active:return None
    identity=channel_identity(active)
    if not identity:return None
    matches=[(label,row) for label,row in options.items() if channel_identity(row["name"])==identity]
    quality=channel_quality(active)
    if quality:
        exact=[label for label,row in matches if channel_quality(display_channel_name(row))==quality]
        if len(exact)==1:return exact[0]
        if exact:return None
        # Reject a known conflicting quality, but allow a single unknown one.
        matches=[(label,row) for label,row in matches if not channel_quality(display_channel_name(row))]
    return matches[0][0] if len(matches)==1 else None

def channel_confirmation(options, active, expected_label):
    """Return verified, ambiguous or mismatch for live receiver metadata.

    Do not infer HD versus UHD from a bare station name. This is a
    conservative comparison: the receiver does not expose a channel number.
    """
    if not active or expected_label not in options:
        return "mismatch"
    expected=options[expected_label]
    identity=channel_identity(expected.get("name"))
    if not identity or channel_identity(active)!=identity:
        return "mismatch"
    candidates=[(label,row) for label,row in options.items()
                if channel_identity(row.get("name"))==identity]
    actual_quality=channel_quality(active)
    if actual_quality:
        candidates=[(label,row) for label,row in candidates
                    if channel_quality(display_channel_name(row))==actual_quality]
        if not candidates:
            return "mismatch"
    if len(candidates)!=1:
        return "ambiguous"
    return "verified" if candidates[0][0]==expected_label else "mismatch"


def confirms_requested_channel(options, active, expected_label):
    """True only when the current receiver name uniquely identifies source."""
    return channel_confirmation(options, active, expected_label)=="verified"


def resolve_channel(options,source):
    """Accept the current label, previous labels, unique names or a number."""
    key=str(source)
    if key in options:return options[key]
    direct=[row for row in options.values()
            if key==str(row["number"]) or key==f'{row["name"]} ({row["number"]})'
            or key==f'{row["number"]} - {row["name"]}']
    if len(direct)==1:return direct[0]
    label=match_channel(options,key)
    return options.get(label)

def digit_command(number):
    n=str(number)
    if not re.fullmatch(r"[1-9][0-9]{0,3}",n):
        raise ValueError("Ungültige Kanalnummer")
    return "; sleep 0.20; ".join("input keyevent KEYCODE_"+digit for digit in n)

def transport_command(name):
    keys={"play":"MEDIA_PLAY","pause":"MEDIA_PAUSE","rewind":"MEDIA_REWIND",
          "fastforward":"MEDIA_FAST_FORWARD",
          "channel_up":"CHANNEL_UP","channel_down":"CHANNEL_DOWN"}
    if name not in keys: raise ValueError("Unbekannte Wiedergabeaktion")
    return "input keyevent KEYCODE_"+keys[name]
