"""Shared programme title, station and timing matching (no network access)."""
from datetime import datetime
import re
from .api import norm

ALIASES={
 "ard":"daserste","kabel1":"kabeleins","rtl2":"rtlzwei","rtlii":"rtlzwei",
 "homegardentv":"hgtv","homeplusgardentv":"hgtv","homeundgardentv":"hgtv",
 "history":"thehistorychannel","historychannel":"thehistorychannel",
 "disneytv":"disneychannel","marcopolotv":"marcopolo",
 "weltderwunder":"weltderwundertv","hrfernsehen":"hr",
 "swrfernsehenbw":"swrsr","srfernsehen":"swrsr",
 "brfernsehensud":"br","mdrfernsehensachsen":"mdr",
 "ndrfernsehenschleswigholstein":"ndr","rbbfernsehenberlin":"rbb",
 "wdrfernsehenkoln":"wdr","cnninternational":"cnn","cnbcinternational":"cnbc",
 "france24francais":"france24franz",
 "natgeo":"nationalgeographic","natgeowild":"nationalgeographicwild",
}

def channel_key(value):
    value=re.sub(r"(?i)\s*\(sky\)\s*"," ",str(value or ""))
    key=norm(value.replace("+"," plus "))
    return ALIASES.get(key,key)
def title_key(value):
    return norm(re.sub(r"(?i)^live(?:\s*:\s*|\s+)","",str(value or "").strip()))
def title_matches(a,b):
    if not a or not b:return False
    if title_key(a)==title_key(b):return True
    # A long editorial subtitle may be absent from the receiver's title.
    # Only permit an exact base title separated by an explicit dash/colon.
    for full,short in ((a,b),(b,a)):
        base=re.split(r"\s+[–—-]\s+|:\s+",full,maxsplit=1)[0]
        if base!=full and len(title_key(base))>=4 and title_key(base)==title_key(short):return True
    return False
def sport_sender(sender):
    return channel_key(sender).startswith(("skysport","eurosport","sport1","magentasport","dazn"))

def sport_event_key(value):
    # Strip only explicit presentation prefixes and matchday suffixes, never
    # team names, competition details, or the distinction between 1./2. BL.
    raw=re.sub(r"(?i)^live(?:\s*:\s*|\s+)","",str(value or "").strip())
    raw=re.sub(r"(?i)^(?:fußball\s*:\s*)?(?:2\.\s*)?(?:bl|bundesliga|premier league|dfb-pokal|formel 1|f1)\s*:\s*","",raw)
    raw=re.sub(r"(?i),?\s+\d+\.\s*spieltag\s*$","",raw)
    return title_key(raw)

def sport_competition(value):
    raw=re.sub(r"(?i)^live(?:\s*:\s*|\s+)","",str(value or "").strip())
    raw=re.sub(r"(?i)^fußball\s*:\s*","",raw)
    for pattern,key in ((r"2\.\s*(?:bl|bundesliga)\b","2bl"),(r"(?:1\.\s*)?(?:bl|bundesliga)\b","bl"),
                        (r"premier league\b","pl"),(r"dfb-pokal\b","pokal"),(r"(?:formel 1|f1)\b","f1")):
        if re.match(pattern,raw,re.I):return key
    return None

def sport_event_matches(title,heading,subtitle,programme):
    # The timed schedule already identifies the exact station. To accept
    # differently formatted titles, demand an exact substantive subtitle or
    # event name. Generic league labels alone are not evidence of a match.
    candidates=[title]
    if programme:candidates.extend([programme.get("title"),programme.get("sub_title")])
    targets=[heading,subtitle]
    for a in candidates:
        a_comp,b_comp=sport_competition(a),sport_competition(heading)
        if a_comp and b_comp and a_comp!=b_comp:continue
        key=sport_event_key(a)
        if len(key)<8 or key in {"bundesliga","premierleague","formel1","skysportnews","konferenz","highlights"}:continue
        if any(key==sport_event_key(b) for b in targets if b):return True
    return False

def timing(start,end,now,programme):
    if not start<=now<end:return False
    if programme:
        try:
            a=datetime.fromisoformat(programme["start"].replace("Z","+00:00"))
            b=datetime.fromisoformat(programme["end"].replace("Z","+00:00"))
            return abs((a-start).total_seconds())<=600 and abs((b-end).total_seconds())<=600
        except (TypeError,ValueError,KeyError):return False
    return True
