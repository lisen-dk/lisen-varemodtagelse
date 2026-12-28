"""Flyt Lager: ugeopfyldning Helsinge -> Ramloese.

Reglerne staar i flyt_lager_regler.md, afsnit 5. Modulet har ingen netkald, saa
beregningen kan testes for sig.

Den vigtigste regel, der ikke maa glemmes: butikkens lager taeller ALDRIG som
Ramloese-lager. Butikken vil gerne beholde varerne og saelge dem i butikken, saa
ligger en vare baade i butikken og i Helsinge, hentes den i Helsinge.
"""

import collections
import math
import re

# Placeringer der taeller som plukbart lager i Ramloese. "OBS | Vare paa tur" er
# varer, der allerede er flyttet fra Helsinge og staar i kasser i Ramloese uden
# at vaere sat paa plads - de taeller som undervejs, saa de ikke flyttes to gange.
RAMLOESE = re.compile(r"^(Hall (A|Varemodtagelse)\b|Tote (Modtagelse|ButikOut)|Hall OBS \| Vare på tur)")
HELSINGE = re.compile(r"^Hall (Hel-\d)")

# L2 er ordrer, der pakkes i Helsinge. De genkendes paa ordrenummer + modtager,
# ALDRIG paa ordretags: afhentningsordrer baerer AFHENTNING_HELSINGE og maa ikke
# ryge med.
L2_INTERN = re.compile(r"PAKKER SELV|\bL2\b|SPONS|Helsinge|LYKKE|Intern", re.I)

# Afhentningsordrer og ordrer uden leveringsmetode pakkes altid i Ramloese -
# ingen Helsinge-plukprofil tager dem.
KUN_RAMLOESE = re.compile(r"pickup|^none$", re.I)

OVERTOEJ = re.compile(
    r"(Jakke|Frakke|Uldfrakke|Termodragt|Teddy vest|Jumpsuit|Parka|Vinterjakke|"
    r"Coat|Jacket|Waistcoat|Teddy Zip|Puffer|Down|Trench|Vest|Bomber|Blazer)", re.I)

DAGE_FREM = 7


def norm(s):
    """SKU'er kan have dobbelte mellemrum - normaliser altid foer sammenligning."""
    return re.sub(r"\s+", " ", str(s or "")).strip()


def placering(navn):
    """'Hall Hel-2 | A17 | 2 | 1' -> ('Hel-2', 'A17 2-1').

    Placeringer vises altid med hyldeniveau, aldrig kun reolen.
    """
    m = HELSINGE.match(navn or "")
    hal = m.group(1) if m else ""
    dele = [d.strip() for d in str(navn or "").split("|")]
    rest = [d for d in dele[1:] if d]
    if not rest:
        return hal, ""
    pl = rest[0] + (" " + "-".join(rest[1:]) if len(rest) > 1 else "")
    return hal, pl.strip()


def del_lager(raekker):
    """Lagerlinjer fra /stock/list i tre spande: R (Ramloese), H (Helsinge), resten."""
    R = collections.Counter()
    H = collections.defaultdict(list)
    navn, vare_id, billede = {}, {}, {}
    for r in raekker:
        try:
            q = int(r.get("quantity") or 0)
        except (TypeError, ValueError):
            continue
        if q <= 0:
            continue
        sku = norm(r.get("sku"))
        if not sku:
            continue
        pn = str(r.get("placementName") or "")
        if r.get("description") and sku not in navn:
            navn[sku] = r["description"]
        if r.get("itemId"):
            vare_id[sku] = r["itemId"]
        if r.get("imageUrl"):
            billede.setdefault(sku, r["imageUrl"])
        if HELSINGE.match(pn):
            hal, pl = placering(pn)
            H[sku].append({"hal": hal, "pl": pl, "stk": q, "pid": r.get("placementId")})
        elif RAMLOESE.match(pn):
            R[sku] += q
    return {"R": dict(R), "H": dict(H), "navn": navn, "vare_id": vare_id, "billede": billede}


def ordre(o):
    """Ordre fra /order/list i den form beregningen bruger."""
    mod = o.get("recipient") or {}
    navn = mod.get("name") if isinstance(mod, dict) else (mod or "")
    linjer = [{"sku": norm(l.get("sku")), "stk": int(l.get("qty") or 0),
               "beskr": l.get("description") or ""}
              for l in (o.get("items") or [])
              if l.get("type") == 0 and (l.get("qty") or 0) > 0 and l.get("sku")]
    return {
        "id": o.get("id"), "nr": o.get("orderNo") or "", "navn": f"{o.get('orderNo') or ''} {navn or ''}",
        "dag": str(o.get("orderDate") or "")[:10], "dm": o.get("deliveryMethod") or "",
        "paused": bool(o.get("paused")), "state": o.get("state"), "linjer": linjer,
    }


def kraever_ramloese(o):
    """Salg, der ikke kan pakkes direkte i Helsinge.

    En ordre med én vare kan pakkes i Helsinge og belaster derfor ikke Ramloese.
    """
    n = sum(l["stk"] for l in o["linjer"])
    return n > 1 or not o["dm"] or bool(KUN_RAMLOESE.search(o["dm"]))


def plan_uge(historik, aabne, lager, dage, undtag_dage=(), med_overtoej=False):
    """Hvad skal flyttes til Ramloese for at daekke ca. 7 dages salg?

    historik: ordrer fra perioden (alle states)   aabne: aabne ordrer nu
    undtag_dage: kampagnedage, fx Black Week, der ville skaeve takten
    """
    undtag = set(undtag_dage or ())
    solgt = collections.Counter()
    beskr = {}
    for o in historik:
        if o["dag"] in undtag:
            continue
        if L2_INTERN.search(o["navn"]) or not kraever_ramloese(o):
            continue
        for l in o["linjer"]:
            solgt[l["sku"]] += l["stk"]
            beskr.setdefault(l["sku"], l["beskr"])

    aaben_r, aaben_l2 = collections.Counter(), collections.Counter()
    for o in aabne:
        if o["paused"]:
            continue
        maal = aaben_l2 if L2_INTERN.search(o["navn"]) else (aaben_r if kraever_ramloese(o) else None)
        if maal is None:
            continue
        for l in o["linjer"]:
            maal[l["sku"]] += l["stk"]

    ud = []
    for sku, antal in solgt.items():
        navn = lager["navn"].get(sku) or beskr.get(sku, "")
        if not med_overtoej and OVERTOEJ.search(f"{beskr.get(sku, '')} {navn}"):
            continue
        pladser = [p for p in lager["H"].get(sku, []) if p["stk"] > 0]
        if not pladser:
            continue
        h_stk = sum(p["stk"] for p in pladser)
        takt = antal / dage * DAGE_FREM
        behov = math.ceil(takt)
        raadighed = lager["R"].get(sku, 0) - aaben_r.get(sku, 0)
        flyt = min(h_stk - aaben_l2.get(sku, 0), behov - raadighed)
        if flyt <= 0:
            continue
        # Tag fra pladsen med FAERREST af varen, saa der ryddes op undervejs.
        rest, tag = flyt, []
        for p in sorted(pladser, key=lambda x: (x["stk"], x["hal"], x["pl"])):
            if rest <= 0:
                break
            t = min(rest, p["stk"])
            tag.append({"hal": p["hal"], "pl": p["pl"], "tag": t, "staar": p["stk"]})
            rest -= t
        ud.append({
            "sku": sku, "navn": navn, "flyt": flyt, "takt": round(takt, 1),
            "ramloese": lager["R"].get(sku, 0), "aabne": aaben_r.get(sku, 0),
            "helsinge": h_stk, "tag": tag, "billede": lager["billede"].get(sku, ""),
            "overtoej": bool(OVERTOEJ.search(f"{beskr.get(sku, '')} {navn}")),
        })
    return sorted(ud, key=lambda x: (-x["flyt"], x["navn"]))


def pr_hal(raekker):
    """Samme plan grupperet pr. hal og sorteret efter placering - lagerets rute."""
    haller = collections.defaultdict(list)
    for r in raekker:
        for t in r["tag"]:
            haller[t["hal"]].append({
                "pl": t["pl"], "tag": t["tag"], "staar": t["staar"],
                "sku": r["sku"], "navn": r["navn"], "billede": r["billede"],
                "ramloese": r["ramloese"], "takt": r["takt"],
            })
    def noegle(x):
        # Naturlig sortering, saa A2 kommer foer A17
        return [int(d) if d.isdigit() else d.lower() for d in re.split(r"(\d+)", x["pl"])]
    return {h: sorted(v, key=noegle) for h, v in sorted(haller.items())}
