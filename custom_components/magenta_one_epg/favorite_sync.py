"""Optional local file synchronization without manipulating the TV's UI."""
import json
from pathlib import Path

def read_favorites(path):
    path=Path(path)
    if path.stat().st_size>256*1024:raise ValueError("Favoritendatei zu groß")
    with path.open("r",encoding="utf-8") as fp:data=json.load(fp)
    rows=data.get("channels") if isinstance(data,dict) else data
    if not isinstance(rows,list) or not 1<=len(rows)<=1000:
        raise ValueError("Keine vollständige Senderliste")
    if isinstance(data,dict) and data.get("complete") is not True:
        raise ValueError("Vollständigkeit nicht bestätigt")
    seen=set();result=[]
    for row in rows:
        if not isinstance(row,dict):raise ValueError("Ungültiger Sender")
        n=row.get("number");name=row.get("name");quality=row.get("quality")
        if type(n) is not int or not 1<=n<=9999 or n in seen or not isinstance(name,str) or not 1<=len(name.strip())<=150:
            raise ValueError("Ungültige oder doppelte Sendernummer")
        if quality not in (None,"HD","UHD","SD","4K"):raise ValueError("Ungültige Senderqualität")
        seen.add(n);result.append({"number":n,"name":name.strip(),"quality":quality})
    return sorted(result,key=lambda r:r["number"])
