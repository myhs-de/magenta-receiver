"""Read the receiver's explicitly opened personal channel list, without editing it."""
import asyncio
from datetime import datetime, timezone
import re
import xml.etree.ElementTree as ET
if __package__:
    from .web_favorites import WEB_FAVORITES, WEB_QUALITIES
else:
    from web_favorites import WEB_FAVORITES, WEB_QUALITIES

DUMP = "uiautomator dump /sdcard/magenta_ui.xml >/dev/null && cat /sdcard/magenta_ui.xml"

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

def _bounds(node):
    return tuple(map(int, re.findall(r"-?\d+", node.get("bounds", ""))))

def parse_page(reply):
    if not isinstance(reply, str) or "<hierarchy" not in reply or "</hierarchy>" not in reply:
        raise ValueError("Keine vollständige XML-Antwort von der Box")
    xml=reply[reply.index("<hierarchy"):reply.index("</hierarchy>")+len("</hierarchy>")]
    root=ET.fromstring(xml)
    nodes=list(root.iter("node"))
    texts=[n.get("text","").strip() for n in nodes]
    if "Meine Favoriten" not in texts or "Alle Sender" in texts:
        raise ValueError("Bitte Meine Favoriten in der Senderverwaltung öffnen")
    counts=[re.fullmatch(r"(\d+)\s*/\s*(\d+)",t) for t in texts]
    counts=[m for m in counts if m]
    if len(counts)!=1:
        raise ValueError("Listenposition nicht eindeutig")
    pos,total=map(int,counts[0].groups())
    if not 1<=pos<=total<=1000:
        raise ValueError("Ungültige Listenposition")
    parents={c:p for p in root.iter() for c in p}
    rows=[]
    for marker in nodes:
        if marker.get("text","").strip()!="Favorit":
            continue
        parent=parents.get(marker)
        while parent is not None:
            labels=[n for n in parent.iter("node") if n.get("text","").strip()]
            nums=[n for n in labels if n.get("text","").strip().isdigit()]
            if nums:
                num=nums[0]
                nb=_bounds(num); mb=_bounds(marker)
                names=[n for n in labels if n is not num and len(_bounds(n))==4
                       and nb[0]<_bounds(n)[0]<mb[0] and _bounds(n)[1]==nb[1]]
                if len(nums)!=1 or len(names)!=1 or len(nb)!=4:
                    raise ValueError("Senderzeile nicht eindeutig")
                focused=any(n.get("focused")=="true" for n in parent.iter("node"))
                rows.append((nb[1],int(num.get("text").strip()),names[0].get("text").strip(),focused))
                break
            parent=parents.get(parent)
    rows.sort()
    focuses=[i for i,row in enumerate(rows) if row[3]]
    if not rows or len(focuses)!=1 or len({r[0] for r in rows})!=len(rows):
        raise ValueError("Keine eindeutige Senderzeile fokussiert; bitte Kanalnummer anwählen")
    if len(rows)>=3:
        gaps=[b[0]-a[0] for a,b in zip(rows,rows[1:])]
        if max(gaps)-min(gaps)>8:
            raise ValueError("Lücke in sichtbaren Senderzeilen")
    first=pos-focuses[0]
    result={first+i:{"number":r[1],"name":r[2]} for i,r in enumerate(rows)}
    if first<1 or first+len(rows)-1>total:
        raise ValueError("Senderpositionen widersprüchlich")
    return pos,total,result

def parse_focused_page(reply):
    """Read only the row containing the actual Android focus.

    The header gives the absolute position. Ignore clipped/virtualized
    neighboring rows: their geometry can change as the list scrolls.
    """
    if not isinstance(reply,str) or "<hierarchy" not in reply or "</hierarchy>" not in reply:
        raise ValueError("Keine vollständige XML-Antwort")
    xml=reply[reply.index("<hierarchy"):reply.index("</hierarchy>")+len("</hierarchy>")]
    root=ET.fromstring(xml)
    nodes=list(root.iter("node"))
    texts=[n.get("text","").strip() for n in nodes]
    if "Meine Favoriten" not in texts or "Alle Sender" in texts:
        raise ValueError("Meine Favoriten nicht geöffnet")
    positions={tuple(map(int,m.groups())) for t in texts
               if (m:=re.fullmatch(r"(\d+)\s*/\s*(\d+)",t))}
    if len(positions)!=1:
        raise ValueError("Listenposition fehlt oder ist mehrdeutig")
    pos,total=next(iter(positions))
    if not 1<=pos<=total<=1000:
        raise ValueError("Ungültige Listenposition")
    focused=[n for n in nodes if n.get("focused")=="true"]
    if len(focused)!=1:
        raise ValueError(f"Position {pos}: keine eindeutige fokussierte Zeile")
    parents={c:p for p in root.iter() for c in p}
    parent=focused[0]
    while parent is not None:
        labels=[(n,n.get("text","").strip(),_bounds(n)) for n in parent.iter("node")
                if n.get("text","").strip() and len(_bounds(n))==4]
        numbers=[(n,t,b) for n,t,b in labels if re.fullmatch(r"[1-9]\d{0,3}",t)]
        # The focused row must have its own favorite marker. Stop before
        # any ancestor with several channel numbers to avoid reading elsewhere.
        if len(numbers)>1:
            break
        if len(numbers)==1 and any(t=="Favorit" for _,t,_ in labels):
            _,number,nb=numbers[0]
            possible=[(t,b) for n,t,b in labels if t not in
                      ("Favorit","Sichtbar","Nicht sichtbar","Kein Favorit",number)
                      and b[0]>nb[0] and b[1]<nb[3] and b[3]>nb[1]
                      and not re.fullmatch(r"\d+\s*/\s*\d+",t)]
            # The sender name is the leftmost text after the channel number,
            # before the action icons. Verify one unique leftmost value.
            if possible:
                possible.sort(key=lambda x:x[1][0])
                left=possible[0][1][0]
                names={t for t,b in possible if b[0]==left}
                if len(names)==1:
                    return pos,total,{"number":int(number),"name":next(iter(names))}
            break
        parent=parents.get(parent)
    raise ValueError(f"Position {pos}: Kanalnummer oder Sendername der fokussierten Zeile nicht gefunden")


def _label(node):
    return (node.get("text","").strip() or node.get("content-desc","").strip())

def _root_header(reply):
    if not isinstance(reply,str) or "<hierarchy" not in reply or "</hierarchy>" not in reply:
        raise ValueError("Keine vollständige XML-Antwort")
    root=ET.fromstring(reply[reply.index("<hierarchy"):reply.index("</hierarchy>")+12])
    labels=[_label(n) for n in root.iter("node")]
    if "Meine Favoriten" not in labels or "Alle Sender" in labels:
        raise ValueError("Bitte Meine Favoriten öffnen")
    counts={tuple(map(int,m.groups())) for t in labels if (m:=re.fullmatch(r"(\d+)\s*/\s*(\d+)",t))}
    if len(counts)!=1:
        raise ValueError("Listenposition nicht eindeutig")
    pos,total=next(iter(counts))
    if not 1<=pos<=total<=1000:
        raise ValueError("Ungültige Listenposition")
    return root,pos,total

def ui_diagnosis(reply):
    """Only expose compact accessibility labels from the favorites view."""
    try:
        root,pos,total=_root_header(reply)
    except (ValueError,ET.ParseError) as exc:
        return str(exc)
    lines=[f"Position {pos}/{total}"]
    for n in root.iter("node"):
        t=n.get("text","").strip()
        d=n.get("content-desc","").strip()
        if t or d or n.get("focused")=="true":
            lines.append(f"{n.get('bounds','')} F={n.get('focused','')} T={t[:110]} D={d[:110]}")
        if len(lines)>=100:break
    return "\n".join(lines)[:10000]

def visible_page(reply):
    """Read names from the number control or the same row, without marker or focus."""
    root,pos,total=_root_header(reply)
    nodes=list(root.iter("node"))
    parents={c:p for p in root.iter() for c in p}
    ignored={"favorit","kein favorit","sichtbar","nicht sichtbar","optionen","meine favoriten",
             "alle sender","sender verschieben","verschieben","löschen","ausblenden","einblenden"}
    def usable(label):
        return bool(label and label.casefold() not in ignored
                    and not re.fullmatch(r"\d+|\d+\s*/\s*\d+",label))
    def area(n):
        b=_bounds(n)
        return b if len(b)==4 and b[2]>b[0] and b[3]>b[1] else None
    def overlap(b,c):
        return min(b[3],c[3])-max(b[1],c[1])>0
    def numeric(n):
        return bool(re.fullmatch(r"[1-9]\d{0,3}",_label(n)) and area(n))
    found={}
    for num in nodes:
        if not numeric(num):continue
        number=int(_label(num)); nb=area(num)
        parent=parents.get(num)
        candidates={}
        # Android's number control can contain the station-logo's accessible
        # name (content-desc). A wider row contains the text label. Require
        # the same row and never read names from a multi-row ancestor.
        while parent is not None:
            subtree=list(parent.iter("node"))
            nums={(_label(n),area(n)) for n in subtree if numeric(n)}
            if len({v for v,b in nums})>1:break
            for n in subtree:
                if n is num:continue
                b=area(n); name=_label(n)
                if not b or not usable(name) or not overlap(nb,b):continue
                if b[0]>=nb[2] and n.get("text","").strip():
                    # Right-hand station text; ignore action labels.
                    candidates.setdefault("right",[]).append((b[0],name))
                elif b[0]<=nb[0] and b[2]>=nb[2] and n.get("content-desc","").strip():
                    # Logo sits under the numeric label in the same control.
                    candidates.setdefault("logo",[]).append((b[2]-b[0],name))
                elif b[0]>=nb[2] and n.get("content-desc","").strip():
                    candidates.setdefault("right_desc",[]).append((b[0],name))
            if candidates.get("right") or candidates.get("logo") or candidates.get("right_desc"):
                # Climb once more to the full row when only its logo is found.
                if candidates.get("right") or candidates.get("right_desc"):
                    break
            parent=parents.get(parent)
        choice=None
        # Prefer explicit sender text, then the accessibility label on the logo.
        for kind in ("right","logo","right_desc"):
            vals=candidates.get(kind,[])
            if vals:
                best=min(v[0] for v in vals)
                names={name for k,name in vals if k==best}
                if len(names)==1:choice=next(iter(names))
                break
        if choice:
            y=(nb[1]+nb[3])/2; x=(nb[0]+nb[2])/2
            old=found.get(number)
            if old and old[2]!=choice:
                raise ValueError(f"Position {pos}: Kanal {number} mehrdeutig")
            if not old:found[number]=(y,x,choice)
    if not found:
        raise ValueError(f"Position {pos}: keine Kanalnummer mit Sendername erkannt")
    ordered=sorted((y,x,number,name) for number,(y,x,name) in found.items())
    # All numeric channel labels sit in one vertical column. Distinct columns
    # or two rows on one y-coordinate are not a valid sender-list page.
    if len({r[0] for r in ordered})!=len(ordered):
        raise ValueError(f"Position {pos}: mehrere Sender je Listenzeile")
    if len(ordered)>=3:
        gaps=[b[0]-a[0] for a,b in zip(ordered,ordered[1:])]
        typical=sorted(gaps)[len(gaps)//2]
        if max(r[1] for r in ordered)-min(r[1] for r in ordered)>max(24,typical*.75):
            raise ValueError(f"Position {pos}: Kanalnummern in mehreren Spalten")
        if any(g>typical*1.65 for g in gaps):
            raise ValueError(f"Position {pos}: Lücke in sichtbaren Sendern")
    return pos,total,[{"number":number,"name":name} for _,_,number,name in ordered]

async def scan_favorites(adb,progress,diagnostic=None):
    """Align consecutive visible pages by channel identity, not focus geometry."""
    async def read(expected=None, count=None, header_only=False, allow_blank=False):
        last=None
        blank=None
        for _ in range(5):
            blank=None
            try:
                reply=await adb(DUMP)
                if diagnostic is not None:diagnostic(reply)
                _,pos,total=_root_header(reply)
                if count is not None and total!=count:
                    raise ValueError("Listenlänge hat sich geändert")
                if expected is not None and pos!=expected:
                    raise ValueError(f"Position {pos} statt {expected}")
                if header_only:return pos,total,[]
                try:
                    _,_,rows=visible_page(reply)
                except (ValueError,ET.ParseError):
                    if allow_blank:blank=(pos,total,[])
                    raise
                return pos,total,rows
            except (ValueError,ET.ParseError) as exc:
                last=exc
                await asyncio.sleep(.5)
        if blank is not None:return blank
        raise ValueError(f"Position {expected or '?'}: {last}") from last

    pos,total,rows=await read(header_only=True)
    progress(0,total)
    # If import is started in the middle, safely go back one verified row at a time.
    while pos>1:
        await adb("input keyevent KEYCODE_DPAD_UP")
        await asyncio.sleep(.25)
        pos,_,rows=await read(pos-1,count=total,header_only=True)
    pos,_,rows=await read(1,count=total)
    captured=[]
    positions={}
    def merge(page,pos):
        if not captured:
            if pos!=1: raise ValueError("Startposition 1 fehlt")
            start=0
        else:
            offsets={positions[r["number"]]-i for i,r in enumerate(page) if r["number"] in positions}
            if len(offsets)!=1:
                raise ValueError(f"Position {pos}: sichtbare Sender überlappen nicht eindeutig")
            start=next(iter(offsets))
        if not 0<=start<=len(captured):
            raise ValueError(f"Position {pos}: Seitenversatz widersprüchlich")
        if not start<=pos-1<start+len(page):
            raise ValueError(f"Position {pos}: gewählte Zeile nicht in sichtbarer Liste")
        # Validate the entire page before committing any new rows.
        additions=[]
        for i,row in enumerate(page,start):
            if i<len(captured):
                if captured[i]!=row: raise ValueError(f"Position {pos}: Senderliste widersprüchlich")
            else:
                if row["number"] in positions or i>=total:
                    raise ValueError(f"Position {pos}: doppelte oder zusätzliche Kanalnummer")
                additions.append((i,row))
        for i,row in additions:
            positions[row["number"]]=i
            captured.append(row)
    while True:
        try:
            if rows:merge(rows,pos)
            elif pos>len(captured):raise ValueError(f"Position {pos}: unbekannte Senderzeile fehlt")
        except ValueError:
            # A transitional animation may temporarily expose stale rows.
            for retry in range(3):
                await asyncio.sleep(.5)
                _,_,rows=await read(pos,count=total)
                try:
                    merge(rows,pos)
                    break
                except ValueError:
                    if retry==2: raise
        progress(len(captured),total)
        if len(captured)==total:
            return captured
        if pos>=total:
            raise ValueError(f"Nur {len(captured)} von {total} Sendern erfasst")
        await adb("input keyevent KEYCODE_DPAD_DOWN")
        await asyncio.sleep(.25)
        pos,_,rows=await read(pos+1,count=total,allow_blank=pos+1<=len(captured))
