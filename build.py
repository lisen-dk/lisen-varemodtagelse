#!/usr/bin/env python3
"""
Varemodtagelse – overblik over åbne indkøbsordrer for lager og kundeservice.

Alt hentes direkte fra SmartPack (ingen Shopify-kald):
  1. åbne indkøbsordrer (PO'er)                 purchaseorder/list
  2. alle åbne ordrer inkl. ordrelinjer          order/list
  3. hyldeplaceringer for hele lageret           stock/list
  4. varedetaljer (navn, billede, total/reserveret) for ordrernes varer   item/list

Ordrerne klassificeres her med samme logik som Mechanic-opgaven "Lagertags på ordrer"
(se klassificer) – dashboardet afhænger ikke af tags.

Presell: ordrer med mindst én presell-linje; linjerne kobles til den tidligste åbne PO,
der har varianten på presell.

Flere lagre: ordrer, der hverken kan pakkes samlet i Ramløse (lager + butik) eller i Helsinge.
De varer på sådanne ordrer, der KUN ligger i Helsinge, skal flyttes til Ramløse – de samles på
en flytteliste.

Butik: butikken er sidste mulighed – kun det, som Lager Ramløse og Lager Helsinge ikke kan
dække, skal hentes i butikken (se beregn_butik).

Resultatet krypteres med adgangskoden (AES-GCM, nøgle fra PBKDF2) og skrives ind i
site/index.html, som GitHub Pages viser. Uden adgangskoden kan siden ikke læses.

Miljøvariabler (GitHub secrets):
  SMARTPACK_APP_ID, SMARTPACK_TOKEN, DASHBOARD_PASSWORD
Test uden netværk: TEST_DIR=mappe med po.json, sp_orders.json, stock.json og items.json
(samme format som SmartPacks API-svar).

Loggen skriver kun antal – aldrig ordrenumre eller varedata (repoet kan være offentligt).
"""
import base64
import collections
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

import flytlager
import sporing
import retur
import dao

SP_BASE = "https://lisen.smartpack.dk/api/v1"
PBKDF2_ITER = 310000
# Fast salt: så husker enhederne adgangen, indtil adgangskoden skiftes.
SALT = b"lisen-varemodtagelse/v1"
# Cloudflare-Workeren, som dashboardet sender datoændringer til
WORKER_URL = os.environ.get("WORKER_URL") or "https://lisen-varemodtagelse.lone-c5f.workers.dev"
TEST_DIR = os.environ.get("TEST_DIR")
# Maalingen hoerer ikke hjemme i den krypterede side - den fylder kun.
DAO_MAALING = "DAO: ikke koert"
HER = os.path.dirname(os.path.abspath(__file__))
UD = os.path.join(HER, "site")
SIDE_BASE = os.environ.get("SIDE_BASE") or "/lisen-varemodtagelse/"


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- HTTP

# 6 forsoeg a 300 sekunder var 30 minutter paa et enkelt kald - mere end hele
# byg-jobbets budget. SmartPack svarer normalt paa et sekund eller to.
def http(url, data=None, headers=None, method=None, tries=4, timeout=45):
    for n in range(tries):
        try:
            h = dict(headers or {})
            h.setdefault("Accept-Encoding", "gzip")
            req = urllib.request.Request(url, data=data, headers=h, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                    raw = gzip.decompress(raw)
                return raw
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and n < tries - 1:
                time.sleep(min(60, 2 ** n * 2))
                continue
            raise RuntimeError(f"HTTP {e.code} fra {url.split('?')[0]}")
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if n < tries - 1:
                time.sleep(min(60, 2 ** n * 2))
                continue
            raise


# ---------------------------------------------------------------- SmartPack

# Tael kaldene til SmartPack pr. endepunkt. Det er tallet, der afgoer, om
# webhook-udloeste byg er forsvarlige - ikke sekunderne.
SP_KALD = collections.Counter()


def sp_get(path):
    sti = path.split("/api/v1", 1)[1] if "/api/v1" in path else path
    SP_KALD[sti.split("?")[0].rstrip("/") or "/"] += 1
    url = path if path.startswith("http") else SP_BASE + path
    return json.loads(http(url, headers={
        "X-SmartPack-AppId": os.environ["SMARTPACK_APP_ID"],
        "X-SmartPack-AccessToken": os.environ["SMARTPACK_TOKEN"],
    }))


def sp_sider(path, maks=60):
    """Alle sider af en SmartPack-liste (følger nextPage; SmartPack giver højst 300 pr. side)."""
    out, sider, set_ids = [], 0, set()
    while path and sider < maks:
        d = sp_get(path)
        data = d.get("data") or []
        nye = [x for x in data if x.get("id") is None or x.get("id") not in set_ids]
        if not nye:
            break
        set_ids.update(x.get("id") for x in nye)
        out += nye
        nxt = d.get("nextPage") or ""
        path = nxt.split("/api/v1", 1)[1] if "/api/v1" in nxt else nxt
        sider += 1
    return out


def hent_po():
    if TEST_DIR:
        return json.load(open(os.path.join(TEST_DIR, "po.json")))
    # 2 = åben (bestilt hos leverandøren). Kladder (state 1) er ikke bestilt endnu
    # og kommer derfor slet ikke med i dashboardet.
    return sp_sider("/purchaseorder/list?state=2&pageSize=300")


# Åbne ordrer: alt andet end Pakket (5) og Annulleret (6).
# -30 er ikke dokumenteret af SmartPack, men indeholder ordrer, der venter på presell-varer.
SP_ORDRE_STATES = "0,1,2,3,4,-5,-10,-20,-30"


def hent_sp_ordrer():
    if TEST_DIR:
        return json.load(open(os.path.join(TEST_DIR, "sp_orders.json")))
    return sp_sider(f"/order/list/?state={SP_ORDRE_STATES}&orderType=1&pageSize=300&p=1")


LAGER_TEKST = {}


def ddmmyyyy(s):
    """SmartPacks "24-08-2026 13:13:50" -> "2026-08-24". Tom streng, hvis datoen ikke kan læses."""
    d = (s or "")[:10].split("-")
    return f"{d[2]}-{d[1]}-{d[0]}" if len(d) == 3 and len(d[2]) == 4 else ""


def hent_lager():
    """(sku -> [[hyldenavn, antal, flag]], returkasser) fra SmartPacks lagerliste. Flag K = karantæne.

    Returvarer, der er sat på en almindelig hylde, er almindeligt lager (SmartPack plukker dem).
    Returkasserne (Tote Retur…) er det, der er kommet retur og endnu ikke er sat på plads."""
    if TEST_DIR:
        rows = json.load(open(os.path.join(TEST_DIR, "stock.json")))
    else:
        rows = sp_get("/stock/list").get("data") or []
    pl = collections.defaultdict(lambda: collections.defaultdict(float))
    kasser = {}
    for r in rows:
        if r.get("description") and r.get("sku") not in LAGER_TEKST:
            # "X-Small - Lora Pants | Blå | Bukser fra French Laundry"
            LAGER_TEKST[r["sku"]] = (r["description"].split(" - ", 1)[-1] or "").strip()
        if (r.get("location") or "normal") != "normal":
            continue
        navn = r.get("placementName") or ""
        flag = "K" if r.get("quarantine") else ""
        pl[r.get("sku") or ""][(navn, flag)] += float(r.get("quantity") or 0)
        if "retur" in navn.lower():
            k = kasser.setdefault(navn, {"navn": navn, "stk": 0, "linjer": 0, "aeldst": ""})
            k["stk"] += float(r.get("quantity") or 0)
            k["linjer"] += 1
            d = ddmmyyyy(r.get("arrivalDate"))
            if d and (not k["aeldst"] or d < k["aeldst"]):
                k["aeldst"] = d
    for k in kasser.values():
        k["stk"] = tal(k["stk"])
    return ({sku: [[navn, tal(antal), flag] for (navn, flag), antal in d.items()] for sku, d in pl.items()},
            sorted(kasser.values(), key=lambda k: (k["aeldst"] or "9", -k["stk"])))


def hent_varer(skus):
    """sku -> varedetaljer (navn, størrelse, billede, total/reserveret) for de varer, ordrerne indeholder."""
    if TEST_DIR:
        rows = json.load(open(os.path.join(TEST_DIR, "items.json")))
    else:
        rows, skus = [], sorted(s for s in skus if s)
        pakke, laengde = [], 0
        def hent(pakke):
            q = urllib.parse.quote(",".join(pakke), safe="")
            return sp_sider(f"/item/list?includeDetails=true&pageSize=300&p=1&skus={q}", maks=5)
        for s in skus:
            if pakke and (len(pakke) >= 100 or laengde + len(s) > 3000):
                rows += hent(pakke)
                pakke, laengde = [], 0
            pakke.append(s)
            laengde += len(s) + 1
        if pakke:
            rows += hent(pakke)
    return {r.get("sku"): r for r in rows if r.get("sku")}


# ---------------------------------------------------------------- returneringer

# SmartPacks returpakker (/returnshipment/list): kunden opretter en retur og får en label,
# og pakken bliver først "færdig", når lageret har behandlet den.
#   state 1 = Ventende (oprettet, pakken er ikke modtaget)   3 = Færdig
#   state 2 = Modtaget                                       4 = Aflyst
# Listen kan ikke filtreres på dato eller status, så sagerne gemmes i state/retur.json
# (GitHub-cache mellem kørsler): de nyeste sider hentes hver gang, og hele vinduet
# gennemgås med mellemrum, fordi en sag skifter status uden at rykke op i listen.
RETUR_STATE = {1: "ventende", 2: "modtaget", 3: "faerdig", 4: "aflyst"}
RETUR_DAGE = int(os.environ.get("RETUR_DAGE") or 14)           # vindue for færdige sager
RETUR_VENT_DAGE = int(os.environ.get("RETUR_VENT_DAGE") or 60)  # ventende sager beholdes længere
RETUR_NYE_SIDER = int(os.environ.get("RETUR_NYE_SIDER") or 2)   # nyeste sider hver kørsel
RETUR_BAGUD_SIDER = int(os.environ.get("RETUR_BAGUD_SIDER") or 1)  # sider længere nede pr. kørsel
RETUR_TJEK = int(os.environ.get("RETUR_TJEK") or 60)            # ventende sager, der slås op enkeltvis
RETUR_DOED_DAGE = int(os.environ.get("RETUR_DOED_DAGE") or 7)   # ventende så længe = kunden har nok aldrig sendt pakken
RETUR_FIL = os.path.join(HER, "state", "retur.json")
# Hvornaar returlisten sidst blev hentet rigtigt. En drift-opdatering roerer den
# ikke, og saa skal RETUR-siden vise sit eget klokkeslaet i stedet for at laane
# varemodtagelsens friskere - ellers lyver tidsstemplet.
RETUR_HENTET = ""


def retur_fragt(url):
    u = (url or "").lower()
    return "dao" if "dao" in u else "gls" if "gls" in u else ""


def retur_sag(x):
    """Kun det, siden skal bruge – ingen kundeoplysninger."""
    pk = x.get("package") or {}
    return {
        "nr": x.get("shipmentNo"), "ordre": x.get("orderNo") or "", "oid": x.get("orderId"),
        "st": tal(x.get("state")), "op": (x.get("createdAt") or "")[:19],
        "fa": (x.get("finishedAt") or "")[:19],
        "stk": tal(sum(float(l.get("quantity") or 0) for l in (x.get("lines") or []))),
        "fragt": retur_fragt(pk.get("trackingUrl")), "tt": pk.get("trackingUrl") or "",
        # Stregkoden er noeglen til DAO. Den er ikke en kundeoplysning - det er
        # pakkens nummer - men den vises ikke paa siden, kun brugt til opslag.
        "kode": str(pk.get("trackingNumber") or ""),
    }


def hent_retur(kun_gemt=False):
    """Returpakker. Gemmes i state/retur.json og holdes ajour lidt ad gangen.

    Listen kan hverken filtreres på dato eller status, og en side langt nede tager
    ca. 40 sekunder. Derfor:
      - de nyeste sider hentes hver kørsel (nye sager)
      - én side længere nede pr. kørsel, indtil vinduet er dækket
      - ventende sager slås op enkeltvis (0,2 sek. pr. stk), for de skifter status,
        uden at rykke op i listen – ældste og længst utjekkede først
    """
    if TEST_DIR:
        sti = os.path.join(TEST_DIR, "returnshipments.json")
        raa = json.load(open(sti)) if os.path.exists(sti) else []
        return [retur_sag(x) for x in raa]
    global RETUR_HENTET
    nu = datetime.now(timezone.utc)
    graense = (nu - timedelta(days=RETUR_DAGE)).strftime("%Y-%m-%d")
    vent_graense = (nu - timedelta(days=RETUR_VENT_DAGE)).strftime("%Y-%m-%d")
    gemt = {"sager": {}, "bagud": 3, "faerdig": False}
    try:
        gemt.update(json.load(open(RETUR_FIL)))
    except Exception:
        pass
    sager = gemt["sager"]
    if kun_gemt:
        # Drift-opdatering: returlisten er den dyreste enkeltfase (30 sek), og
        # den er kun brugt paa RETUR-siden. Her laeses det gemte uden netkald,
        # og statefilen skrives ikke - saa det fulde byg henter videre bagud,
        # hvor det slap.
        ud = [v for v in sager.values()
              if (v.get("op", "")[:10] >= graense
                  or (v.get("st") == 1 and v.get("op", "")[:10] >= vent_graense))]
        RETUR_HENTET = gemt.get("hentet") or ""
        log(f"Returpakker: {len(ud)} gemte sager (drift - ingen opslag, hentet {RETUR_HENTET or 'ukendt'})")
        return ud
    nye, sider = 0, 0

    def laes(nr):
        d = sp_get(f"/returnshipment/list?pageSize=300&p={nr}")
        raekker = d.get("data") or []
        aeldst = ""
        for x in raekker:
            sag = retur_sag(x)
            sid = str(x.get("shipmentId"))
            dag = sag["op"][:10]
            if not aeldst or dag < aeldst:
                aeldst = dag
            if sid not in sager:
                sager[sid] = sag
                return_nye[0] += 1
            else:
                sager[sid].update(sag)
            sager[sid]["tjek"] = nu.strftime("%Y-%m-%dT%H:%M:%SZ")
        return len(raekker), aeldst

    return_nye = [0]
    for nr in range(1, RETUR_NYE_SIDER + 1):
        antal, _ = laes(nr)
        sider += 1
        if not antal:
            break
    if not gemt.get("faerdig"):
        for _ in range(RETUR_BAGUD_SIDER):
            nr = max(RETUR_NYE_SIDER + 1, tal(gemt.get("bagud")) or 3)
            antal, aeldst = laes(nr)
            sider += 1
            gemt["bagud"] = nr + 1
            if not antal or (aeldst and aeldst < graense):
                gemt["faerdig"] = True
                break
    nye = return_nye[0]

    # ventende sager: slå de ældste/længst utjekkede op enkeltvis
    ventende = sorted((sid for sid, s in sager.items() if s.get("st") == 1),
                      key=lambda sid: (sager[sid].get("tjek") or "", sager[sid].get("op") or ""))
    tjekket, aendret = 0, 0
    for sid in ventende[:RETUR_TJEK]:
        d = sp_get(f"/returnshipment/get/{sid}")
        x = d.get("data") if isinstance(d, dict) else None
        tjekket += 1
        if not x:
            continue
        sag = retur_sag(x)
        if sag["st"] != sager[sid].get("st"):
            aendret += 1
        sager[sid].update(sag)
        sager[sid]["tjek"] = nu.strftime("%Y-%m-%dT%H:%M:%SZ")

    gemt["sager"] = {k: v for k, v in sager.items()
                     if (v.get("op", "")[:10] >= graense
                         or (v.get("st") == 1 and v.get("op", "")[:10] >= vent_graense))}
    gemt["hentet"] = nu.strftime("%Y-%m-%dT%H:%M:%SZ")
    RETUR_HENTET = gemt["hentet"]
    try:
        os.makedirs(os.path.dirname(RETUR_FIL), exist_ok=True)
        json.dump(gemt, open(RETUR_FIL, "w"), separators=(",", ":"))
    except Exception as e:
        log(f"Kunne ikke gemme returdata: {e}")
    ud = list(gemt["sager"].values())
    log(f"Returpakker: {len(ud)} sager · {sider} sider ({nye} nye) · "
        f"{tjekket} ventende tjekket ({aendret} skiftede status)"
        + ("" if gemt.get("faerdig") else f" · henter stadig bagud (side {gemt.get('bagud')})"))
    return ud


def beregn_retur(sager, kasser):
    """Status, ventende sager efter alder, udvikling pr. dag og lagerets returkasser."""
    idag = datetime.now(timezone.utc).date()
    stat = collections.Counter(RETUR_STATE.get(s["st"], "andet") for s in sager)
    # En label, der stadig er ubrugt efter RETUR_DOED_DAGE dage, er sjældent en pakke på vej.
    # Den slags holdes ude af arbejdslisten og af tallene, men smides ikke væk.
    doed_graense = (idag - timedelta(days=RETUR_DOED_DAGE)).isoformat()
    alle_vent = sorted((s for s in sager if s["st"] == 1), key=lambda s: s["op"])
    ventende = [s for s in alle_vent if s["op"][:10] >= doed_graense]
    doede = [s for s in alle_vent if s["op"][:10] < doed_graense]
    behandling = []
    for s in sager:
        if s["st"] == 3 and s["op"] and s["fa"]:
            try:
                a = datetime.fromisoformat(s["op"][:10])
                b = datetime.fromisoformat(s["fa"][:10])
                behandling.append((b - a).days)
            except ValueError:
                pass
    behandling.sort()
    # fast akse: de sidste 14 dage, også dem uden sager
    dage = {(idag - timedelta(days=i)).isoformat(): {"op": 0, "fa": 0} for i in range(13, -1, -1)}
    for s in sager:
        if s["op"][:10] in dage:
            dage[s["op"][:10]]["op"] += 1
        if s["st"] == 3 and s["fa"][:10] in dage:
            dage[s["fa"][:10]]["fa"] += 1
    tal_stat = {k: stat.get(k, 0) for k in ("ventende", "modtaget", "faerdig", "aflyst")}
    tal_stat["ventende"] = len(ventende)   # kun dem, der reelt kan være på vej
    return {
        "dage_vindue": RETUR_DAGE,
        "doed_dage": RETUR_DOED_DAGE,
        "stat": tal_stat,
        "doede": len(doede),
        "doed_stk": tal(sum(s["stk"] for s in doede)),
        "doede_sager": doede[:400],
        "flere_doede": max(0, len(doede) - 400),
        "stk_ventende": tal(sum(s["stk"] for s in ventende)),
        "median": behandling[len(behandling) // 2] if behandling else None,
        "snit": round(sum(behandling) / len(behandling), 1) if behandling else None,
        "behandlet": len(behandling),
        "ventende": ventende[:400],
        "flere_ventende": max(0, len(ventende) - 400),
        "dage": [{"d": d, **v} for d, v in sorted(dage.items())],
        "kasser": kasser,
        "kasse_stk": tal(sum(k["stk"] for k in kasser)),
    }


# ---------------------------------------------------------------- salg de sidste dage

# SmartPacks ordreliste kan ikke filtreres på dato, og en side dybt nede i listen tager ca. 12 sekunder.
# Derfor tælles salget op lidt ad gangen og gemmes i state/salg.json (GitHub-cache mellem kørsler):
#   - forfra:  de nyeste sider, indtil vi møder ordrer, vi allerede har talt med
#   - bagud:   nogle få sider længere nede, indtil de sidste SALG_DAGE er dækket
SALG_DAGE = int(os.environ.get("SALG_DAGE") or 14)
SALG_FORFRA = int(os.environ.get("SALG_FORFRA") or 3)     # højst så mange nye sider pr. kørsel
SALG_BAGUD = int(os.environ.get("SALG_BAGUD") or 2)       # højst så mange sider bagud pr. kørsel
SALG_FIL = os.path.join(HER, "state", "salg.json")
SALG_STATES = "5,6"   # 5 = pakket, 6 = afsluttet

# Udgaaende kolli til kundeservice. Samles op gratis, mens salget alligevel
# sider gennem de afsendte ordrer, og lagres som returlisten: lidt ad gangen,
# beskaaret til vinduet. Formaalet er den ene ting, hverken SmartPack eller DAO
# kan sige alene - vi har meldt ordren afsendt, men DAO har aldrig scannet
# pakken. Saa staar den et sted paa lageret, og kunden venter forgaeves.
UDG_FIL = os.path.join(HER, "state", "udgaaende.json")
UDG_SET = {}


def _salg_side(nr):
    return sp_get(f"/order/list/?orderType=1&state={SALG_STATES}&pageSize=300&p={nr}").get("data") or []


def _salg_tael(ordrer, gemt, graense):
    """Lægger nye ordrer til optællingen. Returnerer (nye ordrer, ældste dato på siden)."""
    nye, aeldst = 0, ""
    for o in ordrer:
        dag = (o.get("orderDate") or "")[:10]
        if dag and (not aeldst or dag < aeldst):
            aeldst = dag
        oid = str(o.get("id"))
        # Kolli opsamles for alle ordrer paa siden - ogsaa dem salget allerede
        # har talt - ellers ville de kun blive set den ene gang, de var nye.
        if dag and dag >= graense and not o.get("isReturn"):
            for pk in (o.get("packages") or []):
                if pk.get("isReturn"):
                    continue
                kode = str(pk.get("trackingNumber") or "").strip()
                if not kode:
                    continue
                UDG_SET[kode] = {"nr": o.get("orderNo") or o.get("name") or "",
                                 "oid": oid, "dag": dag,
                                 "sendt": (pk.get("createdAt") or "")[:19],
                                 "metode": (pk.get("deliveryMethodName") or "")[:40]}
        if not dag or dag < graense or oid in gemt["ordrer"] or o.get("isReturn"):
            continue
        gemt["ordrer"][oid] = dag
        dagbog = gemt["dage"].setdefault(dag, {})
        for it in o.get("items") or []:
            if it.get("type") == 1:      # NonItem (fragt, gebyr)
                continue
            sku = (it.get("sku") or "").strip()
            antal = tal(it.get("qty"))
            if sku and antal > 0:
                dagbog[sku] = dagbog.get(sku, 0) + antal
        nye += 1
    return nye, aeldst


def hent_salg():
    """sku -> solgte stk de sidste SALG_DAGE dage. Tælles op lidt ad gangen mellem kørslerne."""
    if TEST_DIR:
        sti = os.path.join(TEST_DIR, "salg.json")
        solgt = json.load(open(sti)) if os.path.exists(sti) else {}
        return {"solgt": solgt, "dage": SALG_DAGE, "daekket": SALG_DAGE if solgt else 0}
    graense = (datetime.now(timezone.utc) - timedelta(days=SALG_DAGE)).strftime("%Y-%m-%d")
    gemt = {"dage": {}, "ordrer": {}, "bagud": 2, "faerdig": False}
    try:
        gemt.update(json.load(open(SALG_FIL)))
    except Exception:
        pass
    # gamle dage ud af vinduet
    gemt["dage"] = {d: v for d, v in gemt["dage"].items() if d >= graense}
    gemt["ordrer"] = {o: d for o, d in gemt["ordrer"].items() if d >= graense}

    nye_i_alt, sider = 0, 0
    for nr in range(1, SALG_FORFRA + 1):
        nye, _ = _salg_tael(_salg_side(nr), gemt, graense)
        sider += 1
        nye_i_alt += nye
        if not nye:            # siden er allerede talt med – resten længere nede er det også
            break
    # bagud, indtil vinduet er dækket – derefter holder de nyeste sider det ved lige
    if not gemt.get("faerdig") and (not gemt["dage"] or min(gemt["dage"]) > graense):
        nr = max(2, tal(gemt.get("bagud")) or 2)
        for _ in range(SALG_BAGUD):
            side = _salg_side(nr)
            sider += 1
            if not side:
                gemt["faerdig"] = True
                break
            nye, aeldst = _salg_tael(side, gemt, graense)
            nye_i_alt += nye
            nr += 1
            gemt["bagud"] = nr
            if aeldst and aeldst < graense:
                gemt["faerdig"] = True
                break
    gemt["hentet"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        os.makedirs(os.path.dirname(SALG_FIL), exist_ok=True)
        json.dump(gemt, open(SALG_FIL, "w"), separators=(",", ":"))
    except Exception as e:
        log(f"Kunne ikke gemme salgstal: {e}")

    # De udgaaende kolli lagres samlet. Listen vokser over et par koersler, til
    # vinduet er daekket - praecis som returlisten.
    udg = {}
    try:
        udg = json.load(open(UDG_FIL))
    except Exception:
        pass
    udg.update(UDG_SET)
    udg = {k: v for k, v in udg.items() if (v.get("dag") or "") >= graense}
    try:
        json.dump(udg, open(UDG_FIL, "w"), separators=(",", ":"))
    except Exception as e:
        log(f"Kunne ikke gemme udgaaende kolli: {e}")
    UDG_SET.clear()
    UDG_SET.update(udg)
    log(f"Udgaaende kolli: {len(udg)} i vinduet ({SALG_DAGE} dage)")
    solgt = collections.Counter()
    for dagbog in gemt["dage"].values():
        solgt.update(dagbog)
    dage = sorted(gemt["dage"])
    daekket = (datetime.now(timezone.utc).date() - date.fromisoformat(dage[0])).days + 1 if dage else 0
    log(f"Salg: {len(gemt['ordrer'])} ordrer · {len(solgt)} varer · {sum(solgt.values())} stk "
        f"· {daekket} af {SALG_DAGE} dage dækket · {sider} nye sider ({nye_i_alt} nye ordrer)")
    return {"solgt": dict(solgt), "dage": SALG_DAGE, "daekket": daekket}


def lille_billede(url):
    """Shopify-CDN-billeder hentes i thumbnail-størrelse."""
    if url and "cdn.shopify.com" in url and "width=" not in url:
        return url + ("&" if "?" in url else "?") + "width=120"
    return url or ""


# ---------------------------------------------------------------- packshots fra Shopify

# Produkterne i Shopify har metafeltet custom.packshot_url – et pænt pakkebillede på hvid bund.
# Det bruges som miniature i stedet for SmartPacks billede, når varen har et. Listen hentes
# højst én gang i døgnet og gemmes i state/packshot.json (GitHub-cache mellem kørsler).
# Mangler Shopify-nøglerne, springes det bare over, og SmartPacks billeder bruges som før.
SHOPIFY_SHOP = os.environ.get("SHOPIFY_SHOP") or "lisendk.myshopify.com"
SHOPIFY_API = os.environ.get("SHOPIFY_API_VERSION") or "2026-07"
PACKSHOT_FIL = os.path.join(HER, "state", "packshot.json")
PACKSHOT_TIMER = int(os.environ.get("PACKSHOT_TIMER") or 24)
PACKSHOT_SIDER = int(os.environ.get("PACKSHOT_SIDER") or 200)
PACKSHOT = {}

Q_PACKSHOT = """query V($after: String) {
  productVariants(first: 250, after: $after) {
    nodes { sku product { metafield(namespace: "custom", key: "packshot_url") { value } } }
    pageInfo { hasNextPage endCursor } } }"""


def shopify_token():
    data = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": os.environ["SHOPIFY_CLIENT_ID"],
        "client_secret": os.environ["SHOPIFY_CLIENT_SECRET"],
    }).encode()
    req = urllib.request.Request(f"https://{SHOPIFY_SHOP}/admin/oauth/access_token", data=data,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())["access_token"]


def shopify_gql(token, query, variables=None, forsoeg=6):
    url = f"https://{SHOPIFY_SHOP}/admin/api/{SHOPIFY_API}/graphql.json"
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    for n in range(forsoeg):
        req = urllib.request.Request(url, data=body, method="POST", headers={
            "Content-Type": "application/json", "X-Shopify-Access-Token": token})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                svar = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 502, 503) and n < forsoeg - 1:
                time.sleep(min(30, 2 ** n))
                continue
            raise
        fejl = svar.get("errors") or []
        if fejl and any((f.get("extensions") or {}).get("code") == "THROTTLED" for f in fejl):
            time.sleep(min(30, 2 ** n))
            continue
        if fejl:
            raise RuntimeError(json.dumps(fejl)[:300])
        kvote = (((svar.get("extensions") or {}).get("cost") or {}).get("throttleStatus") or {})
        if kvote.get("currentlyAvailable", 1000) < 300:
            time.sleep(2)
        return svar["data"]
    raise RuntimeError("Shopify: for mange forsøg")


def hent_packshots():
    """sku -> packshot-adresse. Hentes højst én gang i døgnet."""
    if TEST_DIR:
        sti = os.path.join(TEST_DIR, "packshot.json")
        return json.load(open(sti)) if os.path.exists(sti) else {}
    gemt = {"hentet": "", "map": {}}
    try:
        gemt.update(json.load(open(PACKSHOT_FIL)))
    except Exception:
        pass
    if not (os.environ.get("SHOPIFY_CLIENT_ID") and os.environ.get("SHOPIFY_CLIENT_SECRET")):
        if gemt["map"]:
            log(f"Packshots: bruger {len(gemt['map'])} gemte (Shopify-nøgler mangler)")
        else:
            log("Packshots: springes over – SHOPIFY_CLIENT_ID/SHOPIFY_CLIENT_SECRET mangler")
        return gemt["map"]
    frisk = False
    try:
        frisk = (datetime.now(timezone.utc) - datetime.strptime(gemt["hentet"], "%Y-%m-%dT%H:%M:%SZ")
                 .replace(tzinfo=timezone.utc)) < timedelta(hours=PACKSHOT_TIMER)
    except ValueError:
        frisk = False
    if frisk and gemt["map"]:
        return gemt["map"]
    try:
        token = shopify_token()
        ud, efter, sider = {}, None, 0
        while sider < PACKSHOT_SIDER:
            d = shopify_gql(token, Q_PACKSHOT, {"after": efter})
            v = d["productVariants"]
            sider += 1
            for n in v["nodes"]:
                url = ((n.get("product") or {}).get("metafield") or {}).get("value") or ""
                sku = (n.get("sku") or "").strip()
                if sku and url.startswith("http"):
                    ud[sku] = url
            if not v["pageInfo"]["hasNextPage"]:
                break
            efter = v["pageInfo"]["endCursor"]
        gemt = {"hentet": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "map": ud}
        os.makedirs(os.path.dirname(PACKSHOT_FIL), exist_ok=True)
        json.dump(gemt, open(PACKSHOT_FIL, "w"), separators=(",", ":"))
        log(f"Packshots: {len(ud)} varenumre hentet fra Shopify ({sider} sider)")
    except Exception as e:
        log(f"Packshots: kunne ikke hentes ({str(e)[:120]}) – bruger {len(gemt['map'])} gemte")
    return gemt["map"]


def vare_billede(sku, url=""):
    """Packshot fra Shopify, hvis varen har et – ellers billedet fra SmartPack/ordren."""
    return lille_billede(PACKSHOT.get((sku or "").strip()) or url)


def sp_til_noder(sp_ordrer, lager, varer):
    """SmartPack-ordrer i det interne format, som klassificeringen bruger."""
    noder = []
    for o in sp_ordrer:
        if o.get("isReturn") or o.get("exclude"):
            continue
        linjer = []
        for it in o.get("items") or []:
            if it.get("type") != 0:          # fragt, gebyrer o.l.
                continue
            sku = (it.get("sku") or "").strip()
            v = varer.get(sku) or {}
            qty = tal(it.get("qty"))
            leveret = it.get("_StateDescription") == "Delivered"
            rest = 0 if leveret else max(0, qty - tal(it.get("shippedQty")))
            produkt = v.get("productName") or it.get("description") or sku
            str_ = str_navn(v.get("variantName"))
            linjer.append({
                "sku": sku, "name": produkt + (" - " + str_ if str_ else ""),
                "currentQuantity": qty, "unfulfilledQuantity": rest,
                "image": {"url": lille_billede(v.get("imageUrl") or it.get("imageUrl"))},
                "sp_state": it.get("_StateDescription") or "",
                "variant": {"id": sku, "title": str_, "personale": {"jsonValue": {
                    "tot": tal(v.get("totalCombined")), "res": tal(v.get("reservedCombined")),
                    "pl": lager.get(sku) or []}}},
            })
        noder.append({"id": str(o.get("id")), "name": o.get("orderNo") or str(o.get("id")),
                      "createdAt": o.get("orderDate") or "", "sourceName": "", "sp_state": o.get("state"),
                      "lineItems": {"nodes": linjer}})
    return noder


# ---------------------------------------------------------------- beregning

def tal(x):
    x = float(x or 0)
    return int(x) if x == int(x) else round(x, 2)


def gid_id(g):
    """Shopify-gid ("gid://shopify/X/123") -> "123". Alt andet (SmartPack-id, SKU) returneres uændret –
    SKU'er kan indeholde "/"."""
    g = str(g or "")
    return g.rsplit("/", 1)[-1] if g.startswith("gid://") else g


def navn_farve(produktnavn):
    """"Navn | Farve | Type fra Mærke" -> (navn, farve). Mangler farven, er 2. del typen ("... fra ...")."""
    dele = [d.strip() for d in (produktnavn or "").split(" | ")]
    farve = dele[1] if len(dele) > 2 or (len(dele) == 2 and " fra " not in dele[1]) else ""
    return dele[0], farve


def omraade(hylde):
    if hylde.startswith("Hall Butik"):
        return "butik"
    if hylde.startswith("Hall Hel"):
        return "helsinge"
    return "lager"


VENTER_PAA_VARER = {"WaitingForStock", "OutOfStock"}


def placeringer(pl):
    """Hyldeplaceringer -> (antal pr. område, hylder pr. område).

    Karantæne (flag) og returkasser (Tote Retur…) tæller ikke som lager."""
    stk = {"lager": 0, "butik": 0, "helsinge": 0}
    hylder = {"lager": [], "butik": [], "helsinge": []}
    for r in pl or []:
        navn, antal, flag = (list(r) + [None, None, None])[:3]
        antal = tal(antal)
        if flag or antal <= 0 or (navn or "").startswith("Tote Retur"):
            continue
        omr = omraade(navn or "")
        stk[omr] += antal
        hylder[omr].append([navn, antal])
    return stk, hylder


STR_ORDEN = ["XXXS", "XXS", "XS", "XS/S", "S", "S/M", "M", "M/L", "L", "L/XL", "XL", "XL/XXL", "XXL", "XXXL",
             "2XL", "3XL", "4XL", "ONE SIZE", "OS"]


LANGE_STR = [("XXX-LARGE", "XXXL"), ("XX-LARGE", "XXL"), ("X-LARGE", "XL"), ("XXX-SMALL", "XXXS"),
             ("XX-SMALL", "XXS"), ("X-SMALL", "XS"), ("SMALL", "S"), ("MEDIUM", "M"), ("LARGE", "L"),
             ("ONESIZE", "ONE SIZE")]


def str_noegle(s):
    s = (s or "").strip().upper()
    for lang, kort in LANGE_STR:
        s = s.replace(lang, kort)
    s = s.replace(" / ", "/")
    if s in STR_ORDEN:
        return (0, STR_ORDEN.index(s), s)
    tal_del = "".join(c for c in s if c.isdigit() or c == ".")
    try:
        return (1, float(tal_del), s)
    except ValueError:
        return (2, 0, s)


# Størrelser skrives forskelligt fra leverandør til leverandør ("XS" og "X-Small",
# "One Size" og "Onesize", "85" og "85 cm", "S / Længde 30" og "30"). Her samles de,
# så et produkt kun står med hver størrelse én gang.
STR_KORT = {"XXXS": "XXX-Small", "XXS": "XX-Small", "XS": "X-Small", "S": "Small", "M": "Medium",
            "L": "Large", "XL": "X-Large", "XXL": "XX-Large", "XXXL": "XXX-Large",
            "2XL": "XX-Large", "3XL": "XXX-Large"}
ONESIZE = "Onesize"


def tal_navn(x):
    """"30,0" og "30.0" -> "30"."""
    try:
        f = float(str(x).replace(",", "."))
    except ValueError:
        return str(x)
    return str(int(f)) if f == int(f) else str(f)


def str_navn(s):
    """Ensartet navn på en størrelse."""
    t = " ".join(str(s or "").split()).strip(" -")
    if not t or t.lower() in ("(uden str.)", "uden str.", "no size", "n/a"):
        return ONESIZE
    lav = t.lower()
    lav = re.sub(r"^(str\.?|størrelse|size)\s+", "", lav)
    t = t[len(t) - len(lav):] if lav != t.lower() else t
    if lav.replace("-", " ").replace("  ", " ") in ("one size", "onesize", "os", "onze size"):
        return ONESIZE
    if re.fullmatch(r"[\d.,]+\s*ml\b.*", lav) or re.search(r"\d\s*ml\b", lav):
        return ONESIZE           # neglelak o.l. måles i ml – ikke en størrelse
    # "S / Længde 30" og "W28 / Længde 30" -> 30
    m = re.search(r"l[æa]ngde\s*([\d.,]+)", lav)
    if m:
        return tal_navn(m.group(1))
    # "85 cm" -> 85
    m = re.fullmatch(r"([\d.,]+)\s*(cm|centimeter)?", lav)
    if m:
        return tal_navn(m.group(1))
    # XS/S, S/M, XL/XXL … og de lange navne
    dele = [d.strip() for d in re.split(r"\s*/\s*", t) if d.strip()]
    ud = []
    for d in dele:
        stor = d.upper().replace("-", "").replace(" ", "")
        for lang, kort in LANGE_STR:
            if stor == lang.replace("-", ""):
                stor = kort
        ud.append(STR_KORT.get(stor, d))
    return "/".join(ud)


# Varetyper står i produktnavnet og staves både i ental og flertal.
TYPE_NAVN = {"bluser": "Bluse", "toppe": "Top", "tops": "Top", "t-shirts": "T-shirt", "t-shirt": "T-shirt",
             "tshirt": "T-shirt", "kjoler": "Kjole", "jakker": "Jakke", "skjorter": "Skjorte",
             "nederdele": "Nederdel", "veste": "Vest", "vests": "Vest", "buks": "Bukser", "bukser": "Bukser",
             "strik": "Strik", "strikvarer": "Strik", "jeans": "Jeans", "shorts": "Shorts",
             "sko": "Sko", "tasker": "Taske", "tørklæder": "Tørklæde", "smykker": "Smykke",
             "bælter": "Bælte", "huer": "Hue", "handsker": "Handske", "sokker": "Sokker",
             "strømpebukser": "Strømpebukser", "frakker": "Frakke", "cardigans": "Cardigan",
             "blazere": "Blazer", "jumpsuits": "Jumpsuit", "sæt": "Sæt"}


def type_navn(t):
    t = " ".join(str(t or "").split())
    if not t:
        return ""
    return TYPE_NAVN.get(t.lower(), t[0].upper() + t[1:])


def beregn_kun_helsinge(lager, varer, klass, salg=None):
    """Produkter med varianter, der KUN ligger i Helsinge (intet på Lager Ramløse eller i butikken)."""
    efterspurgt = collections.defaultdict(lambda: {"stk": 0, "ordrer": {}})
    for o, k in klass:
        for l in k["linjer"]:
            e = efterspurgt[l["sku"]]
            e["stk"] += l["q"]
            e["ordrer"][gid_id(o["id"])] = {"id": gid_id(o["id"]), "n": o["name"], "t": o["createdAt"]}
    grupper = {}
    for sku, pl in lager.items():
        stk, hylder = placeringer(pl)
        if stk["helsinge"] <= 0 or stk["lager"] > 0 or stk["butik"] > 0:
            continue
        v = varer.get(sku) or {}
        produkt = v.get("productName") or sku
        navn, farve = navn_farve(produkt)
        g = grupper.setdefault(produkt, {
            "navn": navn, "farve": farve, "maerke": v.get("manufacturerName") or "",
            "img": vare_billede(sku, v.get("imageUrl")), "stk": 0, "ord_stk": 0,
            "varianter": [], "_hylder": collections.Counter(), "_ordrer": {},
        })
        e = efterspurgt.get(sku) or {"stk": 0, "ordrer": {}}
        g["stk"] += stk["helsinge"]
        g["ord_stk"] += e["stk"]
        g["img"] = g["img"] or vare_billede(sku, v.get("imageUrl"))
        g["varianter"].append({"sku": sku, "str": str_navn(v.get("variantName")), "stk": tal(stk["helsinge"]),
                               "res": tal(v.get("reservedCombined")), "ord": tal(e["stk"]),
                               "solgt": tal((salg or {}).get(sku))})
        for h, a in hylder["helsinge"]:
            g["_hylder"][h] += a
        g["_ordrer"].update(e["ordrer"])
    ud = []
    for g in grupper.values():
        g["varianter"].sort(key=lambda x: str_noegle(x["str"]))
        g["hylder"] = [[h, tal(a)] for h, a in g.pop("_hylder").most_common(8)]
        g["solgt"] = tal(sum(v["solgt"] for v in g["varianter"]))
        ordrer = sorted(g.pop("_ordrer").values(), key=lambda x: x["t"])
        g["antal_ordrer"] = len(ordrer)
        g["ordrer"] = [{"id": x["id"], "n": x["n"]} for x in ordrer[:12]]
        g["stk"], g["ord_stk"] = tal(g["stk"]), tal(g["ord_stk"])
        ud.append(g)
    ud.sort(key=lambda g: (-g["stk"], g["navn"].lower(), g["farve"].lower()))
    return ud


def vare_type(produktnavn, kategorier=None):
    """"Navn | Farve | Kjole fra Mos Mosh" -> "Kjole". Ellers TYPE_-kategorien fra SmartPack."""
    dele = [d.strip() for d in (produktnavn or "").split(" | ")]
    for d in dele[1:]:
        if " fra " in d:
            t = d.split(" fra ")[0].strip()
            if t:
                return t
    for k in kategorier or []:
        if str(k).startswith("TYPE_"):
            return str(k)[5:].replace("_", " ")
    return ""


# Butikssalg: SmartPacks POS-ordrer (orderType 4) er det, der er solgt i butikken.
BUTIK_SALG_DAGE = int(os.environ.get("BUTIK_SALG_DAGE") or 14)
BUTIK_SALG_SIDER = int(os.environ.get("BUTIK_SALG_SIDER") or 4)
# Butikssalget er 14 dages historik og bruges kun til analysefanerne. Det kostede
# 23 sekunder af et varmt byg paa 102 - en fjerdedel af tiden for tal, der ikke
# aendrer sig time for time. Gemmes derfor som packshots: hoejst en gang i doegnet.
BUTIK_SALG_FIL = os.path.join(HER, "state", "butikssalg.json")
BUTIK_SALG_TIMER = int(os.environ.get("BUTIK_SALG_TIMER") or 12)


def hent_butikssalg():
    """sku -> solgte stk i butikken de sidste BUTIK_SALG_DAGE dage."""
    if TEST_DIR:
        sti = os.path.join(TEST_DIR, "butikssalg.json")
        return json.load(open(sti)) if os.path.exists(sti) else {}
    gemt = {"hentet": "", "map": {}}
    try:
        gemt.update(json.load(open(BUTIK_SALG_FIL)))
    except Exception:
        pass
    try:
        frisk = (datetime.now(timezone.utc) - datetime.strptime(gemt["hentet"], "%Y-%m-%dT%H:%M:%SZ")
                 .replace(tzinfo=timezone.utc)) < timedelta(hours=BUTIK_SALG_TIMER)
    except ValueError:
        frisk = False
    if frisk and gemt["map"]:
        log(f"Butikssalg: bruger {len(gemt['map'])} gemte varenumre (hentet {gemt['hentet']})")
        return gemt["map"]

    graense = (datetime.now(timezone.utc) - timedelta(days=BUTIK_SALG_DAGE)).strftime("%Y-%m-%d")
    solgt, ordrer, sider = collections.Counter(), 0, 0
    sti = "/order/list/?orderType=4&pageSize=300&p=1"
    while sti and sider < BUTIK_SALG_SIDER:
        d = sp_get(sti)
        raekker = d.get("data") or []
        sider += 1
        slut = False
        for o in raekker:
            if (o.get("orderDate") or "")[:10] < graense:
                slut = True
                continue
            if o.get("isReturn"):
                continue
            ordrer += 1
            for it in o.get("items") or []:
                if it.get("type") != 0:
                    continue
                sku = (it.get("sku") or "").strip()
                antal = tal(it.get("qty"))
                if sku and antal > 0:
                    solgt[sku] += antal
        if slut:
            break
        nxt = d.get("nextPage") or ""
        sti = nxt.split("/api/v1", 1)[1] if "/api/v1" in nxt else nxt
    log(f"Butikssalg: {sum(solgt.values())} stk i {ordrer} butiksordrer de sidste {BUTIK_SALG_DAGE} dage "
        f"({len(solgt)} varenumre, {sider} sider)")
    # Kun gemme et resultat, der ser rigtigt ud: en tom optaelling skyldes
    # snarere en afvist forespoergsel end en butik uden salg i 14 dage, og den
    # maa ikke faa lov at staa og se frisk ud i et halvt doegn.
    if solgt:
        try:
            os.makedirs(os.path.dirname(BUTIK_SALG_FIL), exist_ok=True)
            json.dump({"hentet": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                       "map": dict(solgt)}, open(BUTIK_SALG_FIL, "w"), separators=(",", ":"))
        except Exception as e:
            log(f"Butikssalg: kunne ikke gemmes ({e})")
    return dict(solgt)


def beregn_analyse(lager, detaljer, butikssalg, salg=None, salg_dage=0):
    """Butikkens lager holdt op mod salget – pr. mærke og pr. varetype."""
    salg = salg or {}
    maerker = collections.defaultdict(lambda: {"stk": 0, "solgt": 0, "web": 0, "vaerdi": 0.0,
                                               "kost": 0.0, "varianter": 0})
    typer = collections.defaultdict(lambda: {"stk": 0, "solgt": 0, "web": 0, "vaerdi": 0.0,
                                             "kost": 0.0, "varianter": 0})

    def nogler(sku):
        v = detaljer.get(sku) or {}
        navn = v.get("productName") or LAGER_TEKST.get(sku) or ""
        m = v.get("manufacturerName") or ""
        if not m and " fra " in navn:
            m = navn.rsplit(" fra ", 1)[-1].strip()
        t = type_navn(vare_type(navn, v.get("categoryNames")))
        return (m or "(uden mærke)"), (t or "(ukendt type)"), \
            float(v.get("salePrice") or v.get("normalPrice") or 0), float(v.get("cost") or 0)

    for sku, pl in lager.items():
        stk, _ = placeringer(pl)
        if stk["butik"] <= 0:
            continue
        m, t, pris, kost = nogler(sku)
        for d, n in ((maerker, m), (typer, t)):
            d[n]["stk"] += tal(stk["butik"])
            d[n]["vaerdi"] += stk["butik"] * pris
            d[n]["kost"] += stk["butik"] * kost
            d[n]["varianter"] += 1
    for sku, antal in (butikssalg or {}).items():
        m, t, _p, _k = nogler(sku)
        maerker[m]["solgt"] += tal(antal)
        typer[t]["solgt"] += tal(antal)
    for sku, antal in salg.items():
        m, t, _p, _k = nogler(sku)
        maerker[m]["web"] += tal(antal)
        typer[t]["web"] += tal(antal)

    def liste(d):
        ud = []
        for navn, v in d.items():
            if v["stk"] <= 0 and v["solgt"] <= 0:
                continue          # mærker, der kun sælger online, tages med nedenfor
            ud.append({"navn": navn, "stk": tal(v["stk"]), "solgt": tal(v["solgt"]),
                       "web": tal(v["web"]), "vaerdi": round(v["vaerdi"]), "kost": round(v["kost"]),
                       "varianter": v["varianter"]})
        return sorted(ud, key=lambda x: -x["stk"])

    mangler = sorted(({"navn": navn, "web": tal(v["web"])} for navn, v in maerker.items()
                      if v["stk"] <= 0 and v["solgt"] <= 0 and v["web"] > 0
                      and navn not in ("(uden mærke)", "(ukendt type)")),
                     key=lambda x: -x["web"])[:10]
    m_liste, t_liste = liste(maerker), liste(typer)
    return {
        "dage": BUTIK_SALG_DAGE, "web_dage": salg_dage or BUTIK_SALG_DAGE,
        "maerker": m_liste, "typer": t_liste, "uden_butik": mangler,
        "i_alt": {
            "stk": tal(sum(x["stk"] for x in m_liste)),
            "solgt": tal(sum(x["solgt"] for x in m_liste)),
            "web": tal(sum(x["web"] for x in m_liste)),
            "vaerdi": sum(x["vaerdi"] for x in m_liste),
            "kost": sum(x["kost"] for x in m_liste),
            "maerker": len([x for x in m_liste if x["stk"] > 0]),
        },
    }


def beregn_genopfyld(lager, detaljer, butikssalg, salg=None):
    """Varer, der er solgt i butikken og ikke står på hylden længere."""
    salg = salg or {}
    grupper = {}
    for sku, solgt in (butikssalg or {}).items():
        if solgt <= 0:
            continue
        stk, _ = placeringer(lager.get(sku) or [])
        v = detaljer.get(sku) or {}
        navn, farve = navn_farve(v.get("productName") or sku)
        maerke = v.get("manufacturerName") or ""
        farve = sku_farve(sku) or farve
        n = f"{maerke}|{sku_stamme(sku)}|{farve}"
        g = grupper.setdefault(n, {
            "navn": navn, "farve": farve, "maerke": maerke,
            "type": type_navn(vare_type(v.get("productName"), v.get("categoryNames"))),
            "img": vare_billede(sku, v.get("imageUrl")),
            "pris": tal(v.get("salePrice") or v.get("normalPrice") or 0),
            "solgt": 0, "butik": 0, "lager": 0, "hel": 0, "web": 0, "varianter": [],
        })
        g["img"] = g["img"] or vare_billede(sku, v.get("imageUrl"))
        g["maerke"] = g["maerke"] or maerke
        g["solgt"] += tal(solgt)
        g["butik"] += tal(stk["butik"])
        g["lager"] += tal(stk["lager"])
        g["hel"] += tal(stk["helsinge"])
        g["web"] += tal(salg.get(sku))
        g["varianter"].append({"sku": sku, "str": str_navn(v.get("variantName")), "solgt": tal(solgt),
                               "butik": tal(stk["butik"]), "lager": tal(stk["lager"]) + tal(stk["helsinge"])})
    ud = []
    for g in grupper.values():
        pr = {}
        for x in g["varianter"]:
            e = pr.setdefault(x["str"], {"str": x["str"], "solgt": 0, "butik": 0, "lager": 0})
            e["solgt"] += x["solgt"]
            e["butik"] += x["butik"]
            e["lager"] += x["lager"]
        g["varianter"] = sorted(pr.values(), key=lambda x: str_noegle(x["str"]))
        g["tomme"] = sum(1 for x in g["varianter"] if x["butik"] <= 0 and x["solgt"] > 0)
        g["kan_hentes"] = sum(1 for x in g["varianter"] if x["butik"] <= 0 and x["solgt"] > 0 and x["lager"] > 0)
        ud.append(g)
    # tomme hylder først, derefter mest solgte
    ud.sort(key=lambda g: (-(1 if g["butik"] <= 0 else 0), -g["kan_hentes"], -g["solgt"]))
    return {
        "dage": BUTIK_SALG_DAGE,
        "solgt": tal(sum(g["solgt"] for g in ud)),
        "varer": ud[:200],
        "udsolgt": sum(1 for g in ud if g["butik"] <= 0),
        "udsolgt_kan": sum(1 for g in ud if g["butik"] <= 0 and (g["lager"] + g["hel"]) > 0),
        "stoerrelser_tomme": sum(g["tomme"] for g in ud),
        "stoerrelser_kan": sum(g["kan_hentes"] for g in ud),
    }


def sku_stamme(sku):
    """"25388-17 XS (96910 NAVY MELANGE) XS" -> "25388-17" – alt før første mellemrum."""
    return (sku or "").strip().split(" ")[0]


def sku_farve(sku):
    """Farven står i parentes i SKU'en: "(8694 HOT FUDGE)" -> "Hot Fudge"."""
    m = re.search(r"\(([^)]*)\)", sku or "")
    if not m:
        return ""
    t = re.sub(r"^\d+\s*[-–]?\s*", "", m.group(1)).strip()
    return t.title() if t.isupper() else t


def beregn_butikslager(lager, detaljer, salg=None):
    """Alt, der står i butikken i Ramløse – med mærker, varetyper og størrelser."""
    salg = salg or {}
    produkter, varianter, i_alt, kun_butik_stk = {}, 0, 0, 0
    maerker, typer, stroer = collections.Counter(), collections.Counter(), collections.Counter()
    kost, salgsvaerdi = 0.0, 0.0
    for sku, pl in lager.items():
        stk, hylder = placeringer(pl)
        if stk["butik"] <= 0:
            continue
        v = detaljer.get(sku) or {}
        antal = tal(stk["butik"])
        navn, farve = navn_farve(v.get("productName") or sku)
        type_ = type_navn(vare_type(v.get("productName"), v.get("categoryNames")))
        maerke = v.get("manufacturerName") or ""
        str_ = str_navn(v.get("variantName"))
        andre = stk["lager"] + stk["helsinge"]
        varianter += 1
        i_alt += antal
        if andre <= 0:
            kun_butik_stk += antal
        maerker[maerke or "(uden mærke)"] += antal
        typer[type_ or "(ukendt type)"] += antal
        stroer[str_] += antal
        kost += antal * float(v.get("cost") or 0)
        salgsvaerdi += antal * float(v.get("salePrice") or v.get("normalPrice") or 0)
        n = f"{navn} | {farve}"
        g = produkter.setdefault(n, {
            "navn": navn, "farve": farve, "maerke": maerke, "type": type_,
            "img": vare_billede(sku, v.get("imageUrl")), "stk": 0, "kun": 0, "solgt": 0,
            "varianter": [], "pris": tal(v.get("salePrice") or v.get("normalPrice") or 0),
        })
        g["img"] = g["img"] or vare_billede(sku, v.get("imageUrl"))
        g["maerke"] = g["maerke"] or maerke
        g["type"] = g["type"] or type_
        g["stk"] += antal
        if andre <= 0:
            g["kun"] += antal
        g["solgt"] += tal(salg.get(sku))
        g["varianter"].append({"sku": sku, "str": str_, "stk": antal,
                               "lager": tal(stk["lager"]), "hel": tal(stk["helsinge"]),
                               "solgt": tal(salg.get(sku))})
    ud = []
    for g in produkter.values():
        g["varianter"].sort(key=lambda x: str_noegle(x["str"]))
        ud.append(g)
    ud.sort(key=lambda g: (-g["stk"], g["navn"].lower()))

    # Varer, der sælger på webshoppen, men ikke står i butikken – og som kan hentes på lagrene
    mangler = {}
    for sku, solgt in (salg or {}).items():
        if solgt <= 0 or sku not in lager:
            continue
        stk, _ = placeringer(lager[sku])
        paa_lager = stk["lager"] + stk["helsinge"]
        if stk["butik"] > 0 or paa_lager <= 0:
            continue
        v = detaljer.get(sku) or {}
        navn, farve = navn_farve(v.get("productName") or sku)
        maerke = v.get("manufacturerName") or ""
        farve = sku_farve(sku) or farve
        n = f"{maerke}|{sku_stamme(sku)}|{farve}"
        g = mangler.setdefault(n, {
            "navn": navn, "farve": farve, "maerke": maerke,
            "type": type_navn(vare_type(v.get("productName"), v.get("categoryNames"))),
            "img": vare_billede(sku, v.get("imageUrl")), "solgt": 0, "lager": 0, "hel": 0,
            "pris": tal(v.get("salePrice") or v.get("normalPrice") or 0), "varianter": [],
        })
        g["img"] = g["img"] or vare_billede(sku, v.get("imageUrl"))
        g["maerke"] = g["maerke"] or (v.get("manufacturerName") or "")
        g["solgt"] += tal(solgt)
        g["lager"] += tal(stk["lager"])
        g["hel"] += tal(stk["helsinge"])
        g["varianter"].append({"sku": sku, "str": str_navn(v.get("variantName")),
                               "solgt": tal(solgt), "lager": tal(stk["lager"]), "hel": tal(stk["helsinge"])})
    for g in mangler.values():
        # samme størrelse kan optræde i flere varenumre – læg salget sammen
        pr = {}
        for x in g["varianter"]:
            e = pr.setdefault(x["str"], {"str": x["str"], "solgt": 0, "lager": 0, "hel": 0})
            e["solgt"] += x["solgt"]
            e["lager"] += x["lager"]
            e["hel"] += x["hel"]
        g["varianter"] = sorted((e for e in pr.values() if e["solgt"] > 0),
                                key=lambda x: str_noegle(x["str"]))
    populaere = sorted(mangler.values(), key=lambda g: (-g["solgt"], -g["lager"]))[:40]
    return {
        "stk": tal(i_alt), "varianter": varianter, "produkter": len(ud),
        "kun_butik": tal(kun_butik_stk),
        "kost": round(kost), "vaerdi": round(salgsvaerdi),
        "maerker": [[m, tal(a)] for m, a in maerker.most_common(14)],
        "maerker_i_alt": len(maerker),
        "typer": [[t, tal(a)] for t, a in typer.most_common(14)],
        "stroer": [[x, tal(a)] for x, a in sorted(stroer.items(), key=lambda kv: str_noegle(kv[0]))],
        "varer": ud[:400],
        "flere": max(0, len(ud) - 400),
        "populaere": populaere,
    }


def klassificer(o):
    """Samme logik som Mechanic-opgaven "Lagertags på ordrer" – men beregnet her, uafhængigt af tags.

    Hver ikke-afsendt linje er enten
      - presell: SmartPack melder, at linjen venter på varer (WaitingForStock / OutOfStock), eller
      - lager:   med antal på Lager Ramløse, i butikken og i Helsinge.
    Butikken er sidste mulighed: en linje tæller kun som "Ramløse" via butikken, hvis varen
    hverken ligger på Lager Ramløse eller i Helsinge.
    Ordren er
      - PAK_Ramløse   alle lagerlinjer kan tages i Ramløse (har forrang)
      - PAK_Helsinge  ellers, hvis alle lagerlinjer kan tages i Helsinge
      - FlereLagre    ellers – varer uden for Lager Ramløse flyttes fra Helsinge
    Karantæne og returkasser (Tote Retur…) tæller ikke som lager. Varer i andre kasser
    (KlarTilPak, ButikOut, Modtagelse …) er i Ramløse. Kender vi ingen placering for en vare,
    som SmartPack har klar, regnes den som Ramløse.
    """
    linjer, antal_stk = [], 0
    for li in (o.get("lineItems") or {}).get("nodes") or []:
        antal_stk += tal(li.get("currentQuantity"))
        q = tal(li.get("unfulfilledQuantity"))
        v = li.get("variant")
        if q <= 0 or not v:
            continue
        p = ((v.get("personale") or {}).get("jsonValue")) or {}
        stk, hylder = placeringer(p.get("pl"))
        hel_hylder, butik_hylder = hylder["helsinge"], hylder["butik"]
        ramlose = stk["lager"] + stk["butik"]
        sp_state = li.get("sp_state")
        if sp_state:
            presell = sp_state in VENTER_PAA_VARER
        else:  # ældre dataformat uden SmartPack-linjestatus
            presell = tal(p.get("res")) > tal(p.get("tot")) or (ramlose <= 0 and stk["helsinge"] <= 0)
        ukendt_sted = ramlose <= 0 and stk["helsinge"] <= 0
        linjer.append({"li": li, "v": v, "vid": gid_id(v.get("id")), "sku": li.get("sku") or "", "q": q,
                       "presell": presell, "ramlose": ramlose, "hel": stk["helsinge"], "hylder": hel_hylder,
                       "lager_stk": stk["lager"], "butik_stk": stk["butik"], "butik_hylder": butik_hylder,
                       # butikken bruges kun, når varen hverken er på Lager Ramløse eller i Helsinge
                       "kan_r": stk["lager"] > 0 or ukendt_sted or (stk["butik"] > 0 and stk["helsinge"] <= 0)})
    lager = [l for l in linjer if not l["presell"]]
    pak = ""
    if lager:
        if all(l["kan_r"] for l in lager):
            pak = "PAK_Ramløse"
        elif all(l["hel"] > 0 for l in lager):
            pak = "PAK_Helsinge"
        else:
            pak = "FlereLagre"
    return {"linjer": linjer, "lager": lager, "presell": [l for l in linjer if l["presell"]],
            "pak": pak, "single": antal_stk == 1}


def beregn_flyt(klass, detaljer=None):
    """Ordrer, der ligger på to lagre, og de Helsinge-varer, der skal flyttes."""
    ordrer_ud, varer = [], {}
    for o, k in klass:
        if k["pak"] != "FlereLagre":
            continue
        venter = bool(k["presell"])
        oid = gid_id(o["id"])
        flyt = [l for l in k["lager"] if l["lager_stk"] <= 0 and l["hel"] > 0]
        ordrer_ud.append({
            "id": oid, "n": o["name"], "t": o["createdAt"],
            "linjer": len(k["lager"]), "flyt": tal(sum(l["q"] for l in flyt)), "presell": venter,
            # hvad der skal hentes i Helsinge til netop denne ordre
            "varer": [dict(vare_info(l, detaljer), stk=tal(l["q"]),
                           hylde=(sorted(l["hylder"], key=lambda h: -h[1])[:1] or [["", 0]])[0][0])
                      for l in flyt[:6]],
            "flere": max(0, len(flyt) - 6),
        })
        for l in flyt:
            li, v = l["li"], l["v"]
            vid = l["vid"]
            navn_str = li.get("name") or ""
            titel = v.get("title") or ""
            grund = navn_str[: -len(" - " + titel)] if titel and navn_str.endswith(" - " + titel) else navn_str
            navn, farve = navn_farve(grund)
            e = varer.setdefault(vid, {
                "vid": vid, "sku": l["sku"], "navn": navn, "farve": farve,
                "maerke": ((detaljer or {}).get(l["sku"]) or {}).get("manufacturerName") or "",
                "str": str_navn(titel), "img": vare_billede(l["sku"], ((li.get("image") or {}).get("url")) or ""),
                "stk": 0, "hel_stk": l["hel"], "hylder": sorted(l["hylder"], key=lambda h: -h[1])[:6],
                "ordrer": [], "aeldst": o["createdAt"],
            })
            e["stk"] += l["q"]
            e["ordrer"].append({"id": oid, "n": o["name"], "presell": venter})
            e["aeldst"] = min(e["aeldst"], o["createdAt"])
    ordrer_ud.sort(key=lambda x: x["t"])
    return {"ordrer": ordrer_ud, "varer": sorted(varer.values(), key=lambda x: (-x["stk"], x["aeldst"], x["sku"]))}


def vare_info(l, detaljer=None):
    li, v = l["li"], l["v"]
    navn_str = li.get("name") or ""
    titel = v.get("title") or ""
    grund = navn_str[: -len(" - " + titel)] if titel and navn_str.endswith(" - " + titel) else navn_str
    navn, farve = navn_farve(grund)
    return {"vid": l["vid"], "sku": l["sku"], "navn": navn, "farve": farve, "str": str_navn(titel),
            "maerke": ((detaljer or {}).get(l["sku"]) or {}).get("manufacturerName") or "",
            "img": vare_billede(l["sku"], ((li.get("image") or {}).get("url")) or "")}


def beregn_helsinge(klass, detaljer=None):
    """Ordrer uden presell, hvor alle varer kan plukkes i Helsinge.

    kun = 1: varerne kan ikke tages i Ramløse – ordren SKAL pakkes i Helsinge.
    kun = 0: ordren kan pakkes begge steder (Ramløse har forrang i pluk-reglen).
    """
    ordrer, varer = [], {}
    for o, k in klass:
        if k["presell"] or not k["lager"]:
            continue
        if not all(l["hel"] > 0 for l in k["lager"]):
            continue
        kun = 0 if all(l["kan_r"] for l in k["lager"]) else 1
        oid = gid_id(o["id"])
        ordrer.append({"id": oid, "n": o["name"], "t": o["createdAt"], "kun": kun,
                       "stk": tal(sum(l["q"] for l in k["lager"])), "linjer": len(k["lager"])})
        for l in k["lager"]:
            e = varer.setdefault(l["vid"], dict(vare_info(l, detaljer), stk=0, ordrer=0,
                                                stk_kun=0, ordrer_kun=0,
                                                hel_stk=l["hel"],
                                                hylder=sorted(l["hylder"], key=lambda h: -h[1])[:6],
                                                aeldst=o["createdAt"]))
            e["stk"] += l["q"]
            e["ordrer"] += 1
            if kun:
                e["stk_kun"] += l["q"]
                e["ordrer_kun"] += 1
            e["aeldst"] = min(e["aeldst"], o["createdAt"])
    ordrer.sort(key=lambda x: x["t"])
    for e in varer.values():
        e["stk"], e["stk_kun"] = tal(e["stk"]), tal(e["stk_kun"])
    return {"ordrer": ordrer, "varer": sorted(varer.values(), key=lambda x: (-x["stk"], x["aeldst"]))}


def beregn_butik(klass, detaljer=None):
    """Varer, der skal hentes i butikken i Ramløse til webshop-ordrer.

    Butikken er altid sidste mulighed: så længe varen kan plukkes på Lager Ramløse eller
    Lager Helsinge, tages den der. Kun det, som de to lagre ikke kan dække, hentes i butikken.
    Ordrer, der kan pakkes nu (uden presell-varer), får lagrene først – ældste ordre først.
    """
    varer = {}
    for o, k in sorted(klass, key=lambda x: x[0]["createdAt"]):
        klar = not k["presell"]
        for l in k["lager"]:
            if l["butik_stk"] <= 0:
                continue
            e = varer.get(l["vid"])
            if e is None:
                e = varer[l["vid"]] = dict(vare_info(l, detaljer), lager_stk=l["lager_stk"], hel_stk=l["hel"], butik_stk=l["butik_stk"],
                                           hylder=sorted(l["butik_hylder"], key=lambda h: -h[1])[:6],
                                           klar=0, senere=0, ordrer=[], aeldst=o["createdAt"])
            e["klar" if klar else "senere"] += l["q"]
            e["ordrer"].append({"id": gid_id(o["id"]), "n": o["name"], "t": o["createdAt"],
                                "q": l["q"], "presell": not klar})
    ud = []
    for e in varer.values():
        andre = e["lager_stk"] + e["hel_stk"]  # butikken er sidste mulighed
        nu = min(e["butik_stk"], max(0, e["klar"] - andre))
        rest_lager = max(0, andre - e["klar"])
        senere = min(e["butik_stk"] - nu, max(0, e["senere"] - rest_lager))
        if nu <= 0 and senere <= 0:
            continue
        e["nu"], e["senere_butik"] = tal(nu), tal(senere)
        e["ordrer"].sort(key=lambda x: (x["presell"], x["t"]))
        ud.append(e)
    ud.sort(key=lambda x: (x["nu"] <= 0, x["aeldst"], x["sku"]))
    return ud


# Ordrer i kø: hver åben ordre får én grund til, at den ikke er sendt – den værste først.
#   ingenpo  presell-varer, som ingen åben indkøbsordre har        (kræver handling)
#   po       presell-varer, der kommer på en åben indkøbsordre
#   flyt     kan ikke pakkes samlet – noget skal flyttes fra Helsinge
#   hel      hele ordren pakkes i Helsinge
#   butik    en vare findes kun i butikken i Ramløse
#   klar     ingen hindring – alt kan plukkes på Lager Ramløse
KOE_ORDEN = ["ingenpo", "po", "flyt", "hel", "butik", "klar"]


def beregn_ordrekoe(klass, var_po, detaljer=None):
    """Åbne ordrer grupperet efter, hvad de venter på. Ældste ordre først i hver gruppe."""
    ud = []
    for o, k in klass:
        ikke_sendt = sum(l["q"] for l in k["linjer"])
        if ikke_sendt <= 0:
            continue
        e = {"id": gid_id(o["id"]), "n": o["name"], "t": o["createdAt"],
             "stk": tal(ikke_sendt), "linjer": len(k["linjer"])}
        if k["presell"]:
            datoer, uden = [], False
            for l in k["presell"]:
                po = var_po.get(l["vid"])
                if po:
                    datoer.append(po[0])       # (dato, po-id) – tidligste PO med varen
                else:
                    uden = True
            e["g"] = "ingenpo" if uden else "po"
            if not uden and datoer:
                dato, pid = max(datoer)        # ordren kan først sendes, når den sidste vare er hjemme
                e["dato"], e["po"] = dato, pid
            vigtige = k["presell"]
            e["q"] = tal(sum(l["q"] for l in k["presell"]))
            e["mangler"] = sum(1 for l in k["presell"] if l["vid"] not in var_po)
        elif k["pak"] == "FlereLagre":
            e["g"] = "flyt"
            vigtige = [l for l in k["lager"] if l["lager_stk"] <= 0 and l["hel"] > 0]
            e["q"] = tal(sum(l["q"] for l in vigtige))
        elif k["pak"] == "PAK_Helsinge":
            e["g"] = "hel"
            vigtige = k["lager"]
            e["q"] = tal(sum(l["q"] for l in k["lager"]))
        else:
            butik = [l for l in k["lager"] if l["butik_stk"] > 0 and l["lager_stk"] <= 0 and l["hel"] <= 0]
            if butik:
                e["g"] = "butik"
                vigtige = butik
                e["q"] = tal(sum(l["q"] for l in butik))
            else:
                e["g"] = "klar"
                vigtige = []
                e["q"] = 0
        if vigtige:
            e["varer"] = [dict(vare_info(l, detaljer), q=tal(l["q"])) for l in vigtige[:4]]
            if len(vigtige) > 4:
                e["flere"] = len(vigtige) - 4
        ud.append(e)
    ud.sort(key=lambda e: (KOE_ORDEN.index(e["g"]), e["t"]))
    return ud


# Saettes af dao_paa_retur, saa kundeservice kan genbruge de samme opslag.
DAO_PAKKER = {}
KS_DIAG = "ikke koert"
# En pakke pakket i dag er ikke scannet endnu, og det er helt normalt. Foerst
# naar den har ligget et par dage, er der noget at tage fat i.
KS_DAGE = int(os.environ.get("KS_DAGE") or 2)
KS_HAENG = int(os.environ.get("KS_HAENG") or 5)
# Reklamationer, der venter paa godkendelse eller afvisning. ReversHeros API
# afviser os udefra (Cloudflare 1010), saa tallet kan ikke hentes i bygget endnu.
# Filen fyldes af den kilde, der kommer til at virke - enten retur.py, naar
# adgangen aabnes, eller en planlagt opgave, der bruger MCP-forbindelsen.
# Findes den ikke, viser siden feltet som ikke tilsluttet i stedet for at gaette.
# Ligger i repoet, ikke i state/ - state/ overskrives af Actions-cachen ved hver
# koersel, saa en fil lagt der ville forsvinde igen.
REK_FIL = os.path.join(HER, "reklamationer.json")

# ---------------------------------------------------------------- ugeopfyldning
# Flyt Lager, liste B: fyld Ramloese op med ca. 7 dages salg fra Helsinge.
# Reglerne staar i flytlager.py. Beregningen henter tre ugers ordrehistorik og er
# derfor dyr (ca. et minut), saa den koerer KUN naar nogen trykker paa knappen
# (OMFANG=uge). Resultatet gemmes og vises med sit eget tidsstempel indtil naeste
# gang - en uge gammel opfyldningsliste er stadig brugbar, en forkert er ikke.
UGE_FIL = os.path.join(HER, "state", "ugeopfyld.json")
UGE_DAGE = int(os.environ.get("UGE_DAGE") or 21)
UGE_SIDER = int(os.environ.get("UGE_SIDER") or 40)
# Kampagnedage, der ville skaeve salgstakten. Kommasepareret, fx Black Week.
UGE_UNDTAG = [x.strip() for x in (os.environ.get("UGE_UNDTAG") or "").split(",") if x.strip()]


UGE_HIST_FIL = os.path.join(HER, "state", "ugehistorik.json")


def top_op_historik(maks_sider):
    """Henter nye ordrer til historikken og gemmer dem.

    En ordreside tager ca. 14 sekunder, og tre uger er 35 sider - naesten ni
    minutter, hvis det skulle hentes forfra hver gang. Derfor samles historikken
    lidt ad gangen: de normale koersler tager en side med, og saa er der sjaeldent
    noget tilbage at hente, naar nogen trykker paa knappen.
    """
    graense = (datetime.now(timezone.utc) - timedelta(days=UGE_DAGE)).strftime("%Y-%m-%d")
    gemt = {}
    try:
        gemt = json.load(open(UGE_HIST_FIL)) or {}
    except Exception:
        pass
    nye, sider = 0, 0
    sti = "/order/list/?state=1,2,3,4,5,6,-10,-20,-30&orderType=1&pageSize=300&p=1"
    while sti and sider < maks_sider:
        d = sp_get(sti)
        raekker = d.get("data") or []
        if not raekker:
            break
        sider += 1
        ukendte = 0
        for o in raekker:
            oid = str(o.get("id") or "")
            dag = str(o.get("orderDate") or "")[:10]
            if not oid or dag < graense:
                continue
            if oid not in gemt:
                ukendte += 1
            gemt[oid] = flytlager.ordre(o)
        nye += ukendte
        if str(raekker[-1].get("orderDate") or "")[:10] < graense:
            break
        # Hele siden var kendt i forvejen - saa er resten laengere nede det ogsaa.
        if ukendte == 0:
            break
        nxt = d.get("nextPage") or ""
        sti = nxt.split("/api/v1", 1)[1] if "/api/v1" in nxt else nxt
    gemt = {k: v for k, v in gemt.items() if (v.get("dag") or "") >= graense}
    try:
        os.makedirs(os.path.dirname(UGE_HIST_FIL), exist_ok=True)
        json.dump(gemt, open(UGE_HIST_FIL, "w"), separators=(",", ":"))
    except Exception as e:
        log(f"Kunne ikke gemme ordrehistorikken: {e}")
    log(f"Ordrehistorik: {len(gemt)} ordrer i vinduet ({nye} nye paa {sider} sider)")
    return gemt


def beregn_ugeopfyld(aabne_raa, gemt):
    graense = (datetime.now(timezone.utc) - timedelta(days=UGE_DAGE)).strftime("%Y-%m-%d")
    lager = flytlager.del_lager(sp_get("/stock/list").get("data") or [])
    # /stock/list baerer ikke varebilleder - de kommer fra packshots som alle
    # andre steder paa siden.
    for sku in lager["H"]:
        if not lager["billede"].get(sku):
            b = vare_billede(sku, "")
            if b:
                lager["billede"][sku] = b
    ordrer = [o for o in gemt.values() if (o.get("dag") or "") >= graense]
    dage = len({o["dag"] for o in ordrer}) or UGE_DAGE
    aabne = [flytlager.ordre(o) for o in aabne_raa]
    raekker = flytlager.plan_uge(ordrer, aabne, lager, dage=dage, undtag_dage=UGE_UNDTAG)
    log(f"Ugeopfyldning: {len(raekker)} varer · {sum(r['flyt'] for r in raekker)} stk · "
        f"{len(ordrer)} ordrer paa {dage} dage")
    return {
        "hentet": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "dage": dage, "ordrer": len(ordrer), "undtaget": UGE_UNDTAG,
        "i_alt": sum(r["flyt"] for r in raekker), "varer": len(raekker),
        "haller": flytlager.pr_hal(raekker),
    }


def hent_ugeopfyld():
    try:
        d = json.load(open(UGE_FIL))
        return d if isinstance(d, dict) and "haller" in d else None
    except Exception:
        return None


def hent_reklamationer():
    """{antal, venter{...}, hentet} eller None, hvis ingen kilde har fyldt filen."""
    try:
        d = json.load(open(REK_FIL))
    except Exception:
        return None
    if not isinstance(d, dict) or "antal" not in d:
        return None
    try:
        alder = (datetime.now(timezone.utc) - datetime.strptime(d.get("hentet") or "", "%Y-%m-%dT%H:%M:%SZ")
                 .replace(tzinfo=timezone.utc)).total_seconds() / 3600
    except ValueError:
        alder = None
    # Et doegngammelt tal er vaerre end ingenting paa en arbejdsliste.
    if alder is not None and alder > 24:
        log(f"Reklamationer: springer over, tallet er {alder:.0f} timer gammelt")
        return None
    return {"antal": tal(d.get("antal")), "venter": d.get("venter") or {},
            "hentet": d.get("hentet") or "", "kilde": d.get("kilde") or ""}


def beregn_kundeservice(udg, pakker):
    """Udgaaende kolli set fra kundeservice.

    Den ene ting hverken SmartPack eller DAO kan svare paa hver for sig: ordren
    staar som afsendt hos os, men DAO har aldrig scannet pakken. Saa ligger den
    et sted paa lageret, mens kunden venter paa noget, vi har kvitteret for.
    """
    idag = datetime.now(timezone.utc).date()
    spande = collections.defaultdict(list)
    for kode, m in (udg or {}).items():
        pk = pakker.get(kode) or {}
        t = dao.tilstand(pk) if pakker else "ukendt"
        try:
            alder = (idag - datetime.strptime(m.get("dag") or "", "%Y-%m-%d").date()).days
        except Exception:
            alder = 0
        spande[t].append({"kode": kode, "nr": m.get("nr") or "", "oid": m.get("oid") or "",
                          "dag": m.get("dag") or "", "alder": alder,
                          "metode": m.get("metode") or "",
                          "tekst": pk.get("tekst") or "", "tid": (pk.get("tid") or "")[:16]})
    for v in spande.values():
        v.sort(key=lambda x: (-x["alder"], x["nr"]))
    # Diagnose: passer SmartPacks udgaaende trackingnumre overhovedet paa de
    # stregkoder, DAO kender? Kun former og tal - aldrig selve numrene.
    global KS_DIAG
    kender = set(pakker or {})
    laengder = collections.Counter(len(k) for k in (udg or {}))
    med_haendelser = sum(1 for k in (udg or {}) if (pakker.get(k) or {}).get("antal"))
    KS_DIAG = ("udgaaende=%d · i DAO-state=%d · med haendelser=%d · DAO kender i alt=%d\n"
               "  laengdefordeling udgaaende: %s\n"
               "  laengdefordeling DAO-kendte: %s\n"
               "  tilstande: %s\n"
               "  (type/kode -> DAO's egen tekst) x antal: %s"
               % (len(udg or {}), sum(1 for k in (udg or {}) if k in kender), med_haendelser, len(kender),
                  dict(laengder.most_common()),
                  dict(collections.Counter(len(k) for k in kender).most_common(6)),
                  {t: len(v) for t, v in sorted(spande.items())},
                  "; ".join(
                      "%s/%s %s = %d" % (t or "?", k or "?", (tx or "")[:34], n)
                      for (t, k, tx), n in collections.Counter(
                          ((pakker.get(c) or {}).get("type"), (pakker.get(c) or {}).get("kode"),
                           (pakker.get(c) or {}).get("tekst"))
                          for c in (udg or {}) if (pakker.get(c) or {}).get("antal")
                      ).most_common(25))))
    fast = [x for x in spande["ikke_indleveret"] if x["alder"] >= KS_DAGE]
    haenger = [x for x in (spande["terminal"] + spande["indleveret"] + spande["ude"])
               if x["alder"] >= KS_HAENG]
    haenger.sort(key=lambda x: -x["alder"])
    # Spaerre. DAO's haendelsesstroem spiller stadig historik igennem, og saa er
    # den nyeste haendelse, vi kender for en pakke, ofte "forsendelse oprettet"
    # - ogsaa for pakker, der for laengst er leveret. Hvis ikke EN eneste pakke
    # i vinduet har naaet en leveret-tilstand, ved vi for lidt til at paastaa,
    # at noget haenger. Saa siger siden det i stedet for at anklage lageret.
    # Spaerren falder af sig selv, naar stroemmen er indhentet.
    klar = len(spande["leveret"]) > 0 or len(udg or {}) <= 20
    return {
        "klar": klar,
        "rek": hent_reklamationer(),
        "i_alt": len(udg or {}), "dage": SALG_DAGE,
        "graense": KS_DAGE, "haeng_graense": KS_HAENG,
        "fast": fast[:150], "fast_antal": len(fast),
        "haenger": haenger[:150], "haenger_antal": len(haenger),
        "leveret": len(spande["leveret"]), "ukendt": len(spande["ukendt"]),
        "problem": len(spande["problem"]),
        "unge": len(spande["ikke_indleveret"]) - len(fast),
    }


def dao_paa_retur(r, kun_gemt=False):
    """Saetter DAO-tilstand paa hver ventende retursag og regner A/B/C sammen.

    A  leveret hos os, men SmartPack har den stadig som ventende
    B  ude med bud i dag, eller hos DAO og lander naeste hverdag
    C  behandlet og lagt i returkasse, men ikke sat paa plads (fra lageret)

    Returnerer ogsaa de aldrig indleverede - dem gaettede vi foer paa ud fra
    labelens alder; nu ved vi det, fordi DAO aldrig har set pakken.
    """
    ventende = r.get("ventende") or []
    if not dao.klar():
        r["dao"] = None
        return "DAO: ingen noegler"

    koder = {str(x.get("kode") or "") for x in ventende}
    koder.discard("")
    pakker, _k = dao.opdater(koder, kun_gemt=kun_gemt)
    global DAO_PAKKER
    DAO_PAKKER = pakker

    spande = {}
    for sag in ventende:
        t = dao.tilstand(pakker.get(str(sag.get("kode") or "")))
        sag["dao"] = t
        p = pakker.get(str(sag.get("kode") or "")) or {}
        sag["dao_tid"] = (p.get("tid") or "")[:16]
        sag["dao_tekst"] = p.get("tekst") or dao.TILSTAND_TEKST.get(t, "")
        spande.setdefault(t, []).append(sag)

    def saml(navn):
        liste = spande.get(navn) or []
        return {"sager": len(liste), "stk": tal(sum(s.get("stk") or 0 for s in liste))}

    r["dao"] = {
        "leveret": saml("leveret"),
        "ude": saml("ude"),
        "terminal": saml("terminal"),
        "indleveret": saml("indleveret"),
        "ikke_indleveret": saml("ikke_indleveret"),
        "problem": saml("problem"),
        "ukendt": saml("ukendt"),
        # listerne selv - kun det siden viser
        "liste_leveret": sorted(spande.get("leveret") or [],
                                key=lambda s: s.get("dao_tid") or "")[:200],
        "liste_ude": sorted(spande.get("ude") or [],
                            key=lambda s: s.get("dao_tid") or "")[:200],
        "liste_terminal": sorted(spande.get("terminal") or [],
                                 key=lambda s: s.get("dao_tid") or "")[:200],
    }
    tal_linjer = ", ".join(f"{k}={v['sager']}" for k, v in r["dao"].items()
                           if isinstance(v, dict))
    return "DAO paa returneringer: " + tal_linjer + "\n" + dao.diag_tekst()


def beregn(raw_po, raw_ordrer, lager=None, detaljer=None, salg=None):
    # PO'er i et enkelt format
    pos = []
    gls_til = bool(os.environ.get("GLS_API_KEY") and os.environ.get("GLS_API_SECRET"))
    if gls_til:
        log("GLS: henter Track og Trace-status")

    for p in raw_po:
        linjer = []
        for l in p.get("items") or []:
            it = l.get("item") or {}
            navn, farve = navn_farve(it.get("productName"))
            linjer.append({
                "sku": (l.get("sku") or "").strip(), "vid": (l.get("sku") or "").strip(),
                "qty": tal(l.get("qty")), "lev": tal(l.get("deliveredQty")),
                "under": tal(l.get("beingDeliveredQty")), "mangler": tal(l.get("undeliveredQty")),
                "ps": bool(l.get("preSell")), "navn": navn, "farve": farve,
                "str": str_navn(it.get("variantName")), "maerke": it.get("manufacturerName") or "",
                "pris": float(l.get("unitPrice") or l.get("price") or 0),
            })
        pos.append({
            "id": p["id"], "ref": (p.get("referenceNo") or "").strip(),
            "lev": ((p.get("supplier") or {}).get("name") or "").strip(),
            "bestilt": (p.get("orderDate") or "")[:10],
            "dato": (p.get("expectedDeliveryDate") or p.get("orderDate") or "")[:10],
            "note": (p.get("note") or "").replace("\r\n", "\n").strip(),
            "godkendt": bool(p.get("approved")), "linjer": linjer,
            "kladde": p.get("state") == 1, "valuta": p.get("orderCurrency") or "DKK",
            # SmartPack sender trackingNumbers som én kommasepareret tekst - ikke en
            # liste. Den gamle isinstance-test gav derfor altid [], saa dashboardet
            # paastod "intet trackingnummer" selv paa PO'er med otte kolli.
            "tracking": sporing.numre(p.get("trackingNumbers"))[:5],
            "tracking_antal": len(sporing.numre(p.get("trackingNumbers"))),
            # GLS' egen status. None naar der ikke er noget at vise. Vi skriver
            # ALDRIG datoen i SmartPack ud fra det her - den er jeres.
            "tt": sporing.opsummer(p.get("trackingNumbers")) if gls_til else None,
        })

    # vare -> åbne PO'er med varen, der ikke er leveret. Presell-markerede PO-linjer først,
    # derefter øvrige – hver gruppe tidligste først.
    var_po = collections.defaultdict(list)
    info = {}
    for p in pos:
        for l in p["linjer"]:
            if l["vid"]:
                info.setdefault(l["vid"], l)
            if l["mangler"] > 0 and l["vid"] and not p["kladde"]:   # kladder er ikke bestilt endnu
                var_po[l["vid"]].append((0 if l["ps"] else 1, p["dato"], p["id"]))
    for vid in var_po:
        var_po[vid] = [(d, pid) for _, d, pid in sorted(var_po[vid])]
    po_by_id = {p["id"]: p for p in pos}
    detaljer = detaljer or {}

    def billede(sku):
        return vare_billede(sku, (detaljer.get(sku) or {}).get("imageUrl"))

    def vare_navn(sku):
        v = detaljer.get(sku) or {}
        navn, farve = navn_farve(v.get("productName") or sku)
        return navn, farve, str_navn(v.get("variantName"))
    ps_paa_po = collections.Counter()
    for p in pos:
        for l in p["linjer"]:
            if l["ps"] and l["mangler"] > 0:
                ps_paa_po[l["vid"]] += l["mangler"]

    # ordrer – klassificeret med samme logik som Mechanic (ikke ud fra tags)
    klass = [(o, klassificer(o)) for o in raw_ordrer if (o.get("sourceName") or "") != "pos"]
    ordrer = []
    for o, k in klass:
        if not k["presell"]:
            continue
        ordrer.append({"id": gid_id(o["id"]), "n": o["name"], "t": o["createdAt"],
                       "pak": k["pak"], "single": k["single"],
                       "lines": [{"sku": l["sku"], "q": l["q"], "vid": l["vid"]} for l in k["presell"]]})
    ordrer.sort(key=lambda o: o["t"])

    po_ord = collections.defaultdict(dict)
    po_linje_vent = collections.defaultdict(collections.Counter)
    var_vent = {}
    uden = []
    for o in ordrer:
        koblet = False
        for l in o["lines"]:
            if l["vid"] not in var_po:
                continue
            koblet = True
            pid = var_po[l["vid"]][0][1]
            e = po_ord[pid].setdefault(o["id"], {
                "id": o["id"], "n": o["n"], "t": o["t"], "stk": 0,
                "pak": [o["pak"]] if o["pak"] else [], "single": o["single"]})
            e["stk"] += l["q"]
            po_linje_vent[pid][l["vid"]] += l["q"]
            vv = var_vent.setdefault(l["vid"], {"stk": 0, "ordrer": set(), "aeldst": o["t"]})
            vv["stk"] += l["q"]
            vv["ordrer"].add(o["id"])
        if not koblet:
            uden.append({"id": o["id"], "n": o["n"], "t": o["t"],
                         "skus": [l["sku"] for l in o["lines"]][:6],
                         "varer": [dict(zip(("navn", "farve", "str"), vare_navn(l["sku"])),
                                        sku=l["sku"], img=billede(l["sku"])) for l in o["lines"]][:6]})

    ud_po = []
    for p in pos:
        mangler = [l for l in p["linjer"] if l["mangler"] > 0]
        if not mangler or p["kladde"]:
            continue
        ud_po.append({
            "id": p["id"], "ref": p["ref"], "lev": p["lev"], "bestilt": p["bestilt"], "dato": p["dato"],
            "godkendt": p["godkendt"], "note": p["note"],
            "maerker": sorted({l["maerke"] for l in p["linjer"] if l["maerke"]}),
            "stk": tal(sum(l["mangler"] for l in mangler)),
            "under": tal(sum(l["under"] for l in p["linjer"])),
            "modtaget": tal(sum(l["lev"] for l in p["linjer"])),
            "bestilt_stk": tal(sum(l["qty"] for l in p["linjer"])),
            "ps": tal(sum(l["mangler"] for l in mangler if l["ps"])),
            "linjer": [{"sku": l["sku"], "navn": l["navn"], "farve": l["farve"], "str": l["str"],
                        "stk": l["mangler"], "ps": l["ps"], "img": billede(l["sku"]),
                        "vent": po_linje_vent[p["id"]].get(l["vid"], 0)} for l in mangler],
            "ordrer": sorted(po_ord.get(p["id"], {}).values(), key=lambda x: x["t"]),
        })

    alle_po = []
    for p in pos:
        L = p["linjer"]
        vent = po_linje_vent.get(p["id"], {})
        img = next((billede(l["sku"]) for l in L if billede(l["sku"])), "")
        maerker = collections.Counter(l["maerke"] for l in L if l["maerke"])
        alle_po.append({
            "id": p["id"], "ref": p["ref"], "lev": p["lev"], "note": p["note"],
            "maerker": [m for m, _ in maerker.most_common()],
            "bestilt": p["bestilt"], "dato": p["dato"], "kladde": p["kladde"], "godkendt": p["godkendt"],
            "linjer": len(L), "varer": len({l["sku"] for l in L}),
            "bestilt_stk": tal(sum(l["qty"] for l in L)), "modtaget": tal(sum(l["lev"] for l in L)),
            "under": tal(sum(l["under"] for l in L)), "mangler": tal(sum(l["mangler"] for l in L)),
            "ps": tal(sum(l["mangler"] for l in L if l["ps"])),
            "ps_linjer": sum(1 for l in L if l["ps"] and l["mangler"] > 0),
            "solgt": tal(sum(vent.values())), "ordrer": len(po_ord.get(p["id"], {})),
            "vaerdi": round(sum(l["qty"] * l["pris"] for l in L)),
            "vaerdi_mangler": round(sum(l["mangler"] * l["pris"] for l in L)),
            "valuta": p["valuta"], "tracking": p["tracking"], "img": img,
            "tracking_antal": p["tracking_antal"], "tt": p["tt"],
        })

    varer = []
    for vid, vv in var_vent.items():
        l = info.get(vid, {})
        pid = var_po[vid][0][1]
        pp = po_by_id[pid]
        varer.append({
            "sku": l.get("sku"), "navn": l.get("navn"), "farve": l.get("farve"),
            "maerke": l.get("maerke"), "str": l.get("str"), "img": billede(l.get("sku")),
            "stk": vv["stk"], "ordrer": len(vv["ordrer"]), "aeldst": vv["aeldst"],
            "ps_po": ps_paa_po.get(vid, 0),
            "dato": var_po[vid][0][0], "po": pid, "ref": pp["ref"], "lev": pp["lev"],
        })

    return {
        "hentet": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "po": ud_po, "alle_po": alle_po, "varer": varer, "uden_po": uden, "forsalg_ordrer": len(ordrer),
        "flyt": beregn_flyt(klass, detaljer),
        "butik": beregn_butik(klass, detaljer),
        "kun_hel": beregn_kun_helsinge(lager or {}, detaljer or {}, klass, (salg or {}).get("solgt")),
        "helsinge": beregn_helsinge(klass, detaljer),
        "salg": {"dage": (salg or {}).get("dage", 0), "daekket": (salg or {}).get("daekket", 0)},
        "koe": beregn_ordrekoe(klass, var_po, detaljer),
    }


# ---------------------------------------------------------------- kryptering og side

def komprimer_billeder(d):
    """Fælles start på billedadresserne gemmes én gang (d["imgp"]); hvert billede får "~" + resten."""
    felter = []

    def find(x):
        if isinstance(x, dict):
            for k, v in x.items():
                if k == "img" and isinstance(v, str) and v:
                    felter.append(x)
                else:
                    find(v)
        elif isinstance(x, list):
            for v in x:
                find(v)
    find(d)
    starter = collections.Counter(x["img"].rsplit("/", 1)[0] + "/" for x in felter)
    if not starter:
        return
    prefix = starter.most_common(1)[0][0]
    d["imgp"] = prefix
    for x in felter:
        if x["img"].startswith(prefix):
            x["img"] = "~" + x["img"][len(prefix):]


def krypter(data_bytes, adgangskode):
    salt, iv = SALT, os.urandom(12)
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=PBKDF2_ITER)
    noegle = kdf.derive(adgangskode.encode("utf-8"))
    ct = AESGCM(noegle).encrypt(iv, gzip.compress(data_bytes, 9), None)
    return {"v": 1, "iter": PBKDF2_ITER, "salt": base64.b64encode(salt).decode(),
            "iv": base64.b64encode(iv).decode(), "ct": base64.b64encode(ct).decode()}


TIDER = []


def _t(navn, fn, *a, **k):
    """Tager tid paa en hentefase, saa vi kan se hvor byggetiden faktisk gaar."""
    t0 = time.time()
    try:
        return fn(*a, **k)
    finally:
        TIDER.append((navn, round(time.time() - t0, 1)))


def main():
    adgangskode = os.environ.get("DASHBOARD_PASSWORD") or ""
    if len(adgangskode) < 6:
        sys.exit("DASHBOARD_PASSWORD mangler eller er kortere end 6 tegn.")

    # Omfang: "alt" henter alt (standard, og det de planlagte koersler bruger).
    # "drift" springer returneringer og DAO over og laeser dem fra state i
    # stedet - de staar for 50 af et varmt bygs 78 sekunder og bruges kun paa
    # RETUR-siden. Knappen paa de oevrige sider beder om "drift".
    omfang = (os.environ.get("OMFANG") or "alt").strip().lower()
    if omfang not in ("alt", "drift", "uge"):
        omfang = "alt"
    log(f"Omfang: {omfang}")

    global PACKSHOT
    PACKSHOT = _t("packshots", hent_packshots)
    raw_po = _t("po", hent_po)
    log(f"SmartPack: {len(raw_po)} åbne indkøbsordrer (kladder er ikke med)")
    sp_ordrer = _t("ordrer", hent_sp_ordrer)
    lager, retur_kasser = _t("lager", hent_lager)
    skus = {(it.get("sku") or "").strip() for o in sp_ordrer for it in (o.get("items") or []) if it.get("type") == 0}
    skus |= {(l.get("sku") or "").strip() for p in raw_po for l in (p.get("items") or [])}
    kun_hel = {sku for sku, pl in lager.items()
               if (lambda st: st["helsinge"] > 0 and st["lager"] <= 0 and st["butik"] <= 0)(placeringer(pl)[0])}
    i_butik = {sku for sku, pl in lager.items() if placeringer(pl)[0]["butik"] > 0}
    butikssalg = _t("butikssalg", hent_butikssalg)
    salg = _t("salg", hent_salg)
    solgt = salg.get("solgt") or {}
    saelger = {sku for sku, antal in sorted(solgt.items(), key=lambda kv: -kv[1])[:600] if sku in lager and antal > 0}
    alle_skus = skus | kun_hel | i_butik | saelger | set(butikssalg)
    varer = _t("varer", hent_varer, alle_skus)
    raw_ordrer = sp_til_noder(sp_ordrer, lager, varer)
    log(f"SmartPack: {len(raw_ordrer)} åbne ordrer · {len(lager)} varer på lager · "
        f"{len(alle_skus & set(varer))} af {len(alle_skus)} varer med detaljer")

    d = _t("beregn+sporing", beregn, raw_po, raw_ordrer, lager, varer, salg)
    # Returkasserne kommer fra lageret, som altid er friskt - ogsaa i drift.
    # Det er selve sagslisten og DAO-opslagene, der springes over.
    # "uge" er drift plus ugeopfyldningen - returneringerne hoerer ikke med dér.
    kun_gemt = omfang in ("drift", "uge")
    d["retur"] = beregn_retur(_t("retur", hent_retur, kun_gemt), retur_kasser)

    # DAO: hvor er pakkerne? Baade returneringer paa vej ind og forsendelser ud.
    # Lige nu kun en maaling: vi skal se hvilke slut-haendelser der optraeder i
    # praksis, foer vi afgoer hvilken kode der betyder "ankommet hos os".
    global DAO_MAALING
    DAO_MAALING = _t("dao", dao_paa_retur, d["retur"], kun_gemt)
    d["retur"]["hentet"] = RETUR_HENTET
    d["omfang"] = omfang
    # De normale koersler tager en side historik med, saa knappen sjaeldent
    # behoever hente noget. Drift springer det over for at blive under et minut.
    if omfang == "alt":
        _t("historik", top_op_historik, 1)
    if omfang == "uge":
        gemt = _t("historik", top_op_historik, UGE_SIDER)
        u = _t("ugeopfyld", beregn_ugeopfyld, sp_ordrer, gemt)
        try:
            os.makedirs(os.path.dirname(UGE_FIL), exist_ok=True)
            json.dump(u, open(UGE_FIL, "w"), separators=(",", ":"))
        except Exception as e:
            log(f"Kunne ikke gemme ugeopfyldningen: {e}")
    d["ugeopfyld"] = hent_ugeopfyld()

    d["kundeservice"] = beregn_kundeservice(UDG_SET, DAO_PAKKER)
    ks = d["kundeservice"]
    log(f"Kundeservice: {ks['fast_antal']} kolli meldt afsendt, men aldrig scannet hos DAO "
        f"(over {KS_DAGE} dage) · {ks['haenger_antal']} haenger undervejs over {KS_HAENG} dage · "
        f"{ks['leveret']} leveret · {ks['ukendt']} ikke slaaet op · af {ks['i_alt']} kolli")
    d["butikslager"] = beregn_butikslager(lager, varer, (salg or {}).get("solgt"))
    d["genopfyld"] = beregn_genopfyld(lager, varer, butikssalg, (salg or {}).get("solgt"))
    d["analyse"] = beregn_analyse(lager, varer, butikssalg, (salg or {}).get("solgt"),
                                  min((salg or {}).get("daekket") or 0, (salg or {}).get("dage") or 14))
    koblet = len({o["id"] for p in d["po"] for o in p["ordrer"]})
    log(f"PO'er med manglende varer: {len(d['po'])} · ordrer koblet til en PO: {koblet} · "
        f"uden PO: {len(d['uden_po'])} · presell-varianter i ordrer: {len(d['varer'])}")
    log(f"Butik: {len(d['butik'])} varianter skal hentes i butikken i Ramløse "
        f"({sum(v['nu'] for v in d['butik'])} stk nu, {sum(v['senere_butik'] for v in d['butik'])} stk senere)")
    log(f"Kun i Helsinge: {sum(len(g['varianter']) for g in d['kun_hel'])} varianter "
        f"({sum(g['stk'] for g in d['kun_hel'])} stk) i {len(d['kun_hel'])} produkter")
    log(f"Flere lagre: {len(d['flyt']['ordrer'])} ordrer · "
        f"{len(d['flyt']['varer'])} varianter skal flyttes fra Helsinge")
    hh = d["helsinge"]["ordrer"]
    log(f"Helsinge: {sum(1 for o in hh if o['kun'])} ordrer skal pakkes i Helsinge · "
        f"{len(hh)} kan pakkes der ({len(d['helsinge']['varer'])} varianter)")
    bl = d["butikslager"]
    log(f"Butikslager: {bl['stk']} stk · {bl['varianter']} varianter · {bl['produkter']} produkter · "
        f"{bl['kun_butik']} stk findes kun i butikken · {bl['maerker_i_alt']} mærker · "
        f"{len(bl['populaere'])} populære varer mangler i butikken")
    an = d["analyse"]
    log(f"Analyse: {an['i_alt']['maerker']} mærker i butikken · {an['i_alt']['stk']} stk · "
        f"{an['i_alt']['solgt']} solgt på {an['dage']} dage · {len(an['uden_butik'])} mærker sælger kun online")
    gf = d["genopfyld"]
    log(f"Genopfyldning: {gf['udsolgt']} varer er væk fra butikkens hylde "
        f"({gf['udsolgt_kan']} kan hentes på lagrene) · {gf['stoerrelser_tomme']} tomme størrelser")
    r = d["retur"]
    log(f"Returneringer: {r['stat']['ventende']} ventende · {r['doede']} uafsendte (over {r['doed_dage']} dage) · "
        f"{r['stat']['faerdig']} færdige · {r['kasse_stk']} stk i {len(r['kasser'])} returkasser")
    koe = collections.Counter(o["g"] for o in d["koe"])
    log("Ordrer i kø: " + " · ".join(f"{g} {koe.get(g, 0)}" for g in KOE_ORDEN))

    komprimer_billeder(d)
    blob = krypter(json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), adgangskode)
    skabelon = open(os.path.join(HER, "template.html"), encoding="utf-8").read()
    side = skabelon.replace("__WORKER__", WORKER_URL).replace("__DATA__", json.dumps(blob))
    os.makedirs(UD, exist_ok=True)
    # Hvert område får sin egen adresse (…/butik/), så de kan starte direkte på deres eget overblik.
    for mappe, fane in [("", ""), ("varemodtagelse", "idag"), ("pluk", "koe"), ("retur", "retur"),
                        ("helsinge", "hels"), ("butik", "butik"), ("kundeservice", "ks")]:
        sti = os.path.join(UD, mappe) if mappe else UD
        os.makedirs(sti, exist_ok=True)
        with open(os.path.join(sti, "index.html"), "w", encoding="utf-8") as f:
            f.write(side.replace("__BASE__", SIDE_BASE).replace("__START__", fane))
    with open(os.path.join(UD, "robots.txt"), "w") as f:
        f.write("User-agent: *\nDisallow: /\n")
    with open(os.path.join(UD, ".nojekyll"), "w") as f:
        f.write("")
    log(f"Side skrevet: {len(side) // 1024} KB · 6 adresser (rod + 5 områder)")

    # Diagnose for GLS-opslaget. Kun tal og HTTP-koder, aldrig numre eller
    # noegler - filen ligger offentligt sammen med siden. Kan slettes igen,
    # naar sporingen har kort stabilt et stykke tid.
    # Lille offentlig fil, som siden poller efter et tryk paa Opdatér. Kun
    # tidsstempler og omfang - ingen tal fra forretningen, for den er ukrypteret.
    with open(os.path.join(UD, "sidst.json"), "w", encoding="utf-8") as f:
        json.dump({"hentet": d["hentet"], "retur": d["retur"].get("hentet") or "",
                   "omfang": d.get("omfang") or "alt"}, f, separators=(",", ":"))

    with open(os.path.join(UD, "ks-status.txt"), "w", encoding="utf-8") as f:
        f.write(KS_DIAG + "\n")

    # Hvor gik byggetiden hen? Rene tal, ingen data - filen ligger offentligt.
    with open(os.path.join(UD, "tider.txt"), "w", encoding="utf-8") as f:
        i_alt = sum(v for _, v in TIDER)
        f.write("sek i alt (hentefaser): %.1f\n" % i_alt)
        f.write("SmartPack-kald i alt: %d\n" % sum(SP_KALD.values()))
        for sti, n in SP_KALD.most_common():
            f.write("   %-34s %4d\n" % (sti, n))
        f.write("\n")
        for navn, v in sorted(TIDER, key=lambda x: -x[1]):
            f.write("%-16s %7.1f s  %4.1f %%\n" % (navn, v, 100 * v / i_alt if i_alt else 0))
    log("Tider: " + " · ".join(f"{n}={v}s" for n, v in sorted(TIDER, key=lambda x: -x[1])))

    with open(os.path.join(UD, "gls-status.txt"), "w", encoding="utf-8") as f:
        f.write(sporing.diag_tekst() + "\n")
    log(sporing.diag_tekst())

    # Sonde for returneringerne (ReversHero + DAO). Midlertidig: den skal vise
    # os feltnavne og statusord, saa vi kan bygge paa det rigtige frem for at
    # gaette. Kun noeglenavne, statusord og antal - ingen kunde- eller pakkedata.
    try:
        rtekst = retur.probe() + "\n\n" + retur.diag_tekst()
    except Exception as e:
        rtekst = f"Retur-sonden fejlede: {type(e).__name__}"
    with open(os.path.join(UD, "retur-status.txt"), "w", encoding="utf-8") as f:
        f.write(rtekst + "\n")
    with open(os.path.join(UD, "dao-status.txt"), "w", encoding="utf-8") as f:
        f.write(DAO_MAALING + "\n")
    log("Retur-sonde skrevet")


if __name__ == "__main__":
    main()
