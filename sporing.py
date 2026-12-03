#!/usr/bin/env python3
"""
Sporing - retter forventet leveringsdato paa aabne indkoebsordrer ud fra Track & Trace.

Kort fortalt:
  1. henter aabne PO'er fra SmartPack (state=2)
  2. laeser feltet trackingNumbers (kommasepareret tekst)
  3. slaar hvert kolli op hos transportoeren (GLS eller PostNord)
  4. udleder PO'ens forventede leveringsdato som den SENESTE dato blandt kolliene -
     PO'en er foerst komplet, naar det sidste kolli er landet
  5. skriver datoen tilbage i SmartPack, hvis den afviger

Transportoer: bestemmes af leverandoeren via transportoerer.json (standard GLS,
Soya = PostNord). Svarer den valgte transportoer "kender ikke nummeret", proeves
den anden. Kan ingen af dem, staar PO'en som uafklaret og roeres ikke.

Er ALLE kolli leveret, rettes datoen ikke - saa er varerne ankommet, og PO'en
mangler bare at blive modtaget. Det staar i loggen i stedet.

Miljoevariabler:
  SMARTPACK_APP_ID, SMARTPACK_TOKEN    (kraeves)
  GLS_API_KEY                          (kraeves for GLS-opslag)
  POSTNORD_API_KEY                     (kraeves for PostNord-opslag)

Tilstande:
  --toerloeb     slaar op og viser hvad der VILLE ske, men skriver intet
  --probe NR     slaar et enkelt nummer op og printer det raa svar
                 (bruges til at faa parsningen rigtig foerste gang)

Loggen skriver leverandoer, PO-nummer og datoer - aldrig kundedata.
PO-numre og leverandoernavne er indkoeb, ikke personoplysninger, men
trackingnumre printes kun forkortet.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

SP_BASE = "https://lisen.smartpack.dk/api/v1"
HER = os.path.dirname(os.path.abspath(__file__))

# Hoejst saa mange kolli slaas op pr. PO. En PO kan have 160 kolli, og
# transportoerernes gratis kvote er 500 kald i doegnet. Vi tager et spredt
# udsnit inkl. foerste og sidste - de rejser sammen og lander samme dag.
MAKS_KOLLI = int(os.environ.get("MAKS_KOLLI") or 12)

# En dato laengere ude end dette er naesten altid en fejllaesning, ikke en levering.
MAKS_DAGE_FREM = 180


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- HTTP

def http(url, data=None, headers=None, method=None, tries=4, timeout=60):
    sidste = None
    for n in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=dict(headers or {}), method=method)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            krop = b""
            try:
                krop = e.read()
            except Exception:
                pass
            if e.code in (429, 500, 502, 503, 504) and n < tries - 1:
                time.sleep(min(30, 2 ** n * 2))
                sidste = (e.code, krop)
                continue
            return e.code, krop
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            sidste = (0, str(e).encode())
            if n < tries - 1:
                time.sleep(min(30, 2 ** n * 2))
                continue
    return sidste or (0, b"")


def jsonsvar(status, krop):
    try:
        return json.loads(krop or b"{}")
    except Exception:
        return {}


# ---------------------------------------------------------------- SmartPack

def sp_hoved():
    return {
        "X-SmartPack-AppId": os.environ["SMARTPACK_APP_ID"],
        "X-SmartPack-AccessToken": os.environ["SMARTPACK_TOKEN"],
    }


def hent_aabne_po():
    """Alle aabne PO'er. Kladder (state 1) er ikke bestilt endnu og er ikke med."""
    ud, sti, sider = [], "/purchaseorder/list?state=2&pageSize=300", 0
    while sti and sider < 40:
        status, krop = http(SP_BASE + sti if not sti.startswith("http") else sti,
                            headers=sp_hoved(), timeout=300)
        if status != 200:
            raise RuntimeError(f"SmartPack svarede {status} paa purchaseorder/list")
        d = jsonsvar(status, krop)
        ud += d.get("data") or []
        nxt = d.get("nextPage") or ""
        sti = nxt.split("/api/v1", 1)[1] if "/api/v1" in nxt else ""
        sider += 1
    return ud


def sp_skriv_dato(po_id, dato):
    krop = json.dumps({"id": po_id, "expectedDeliveryDate": dato}).encode()
    h = sp_hoved()
    h["Content-Type"] = "application/json"
    status, svar = http(SP_BASE + "/purchaseorder/update", data=krop, headers=h, method="POST")
    if status != 200:
        return False, f"status {status} {(svar or b'')[:160].decode('utf-8', 'replace')}"
    return True, ""


# ---------------------------------------------------------------- Transportoerer
#
# ADVARSEL: felterne herunder er skrevet efter transportoerernes dokumentation,
# men er endnu ikke set mod et rigtigt svar. Koer --probe en gang pr. transportoer,
# naar noeglerne findes, og ret parsningen efter det, FOER automatisk skrivning
# slaas til. Derfor staar workflowet paa toerloeb indtil da.

# (?<!\d) / (?!\d) i stedet for \b: et ISO-tidsstempel som 2026-12-05T10:00:00 har
# ingen ordgraense mellem "05" og "T", saa \b ville ikke matche datoen.
DATO_MOENSTRE = [
    (re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)"), lambda m: (m.group(1), m.group(2), m.group(3))),
    (re.compile(r"(?<!\d)(\d{2})-(\d{2})-(\d{4})(?!\d)"), lambda m: (m.group(3), m.group(2), m.group(1))),
    (re.compile(r"(?<!\d)(\d{2})\.(\d{2})\.(\d{4})(?!\d)"), lambda m: (m.group(3), m.group(2), m.group(1))),
]


def find_dato(x):
    """Trækker foerste gyldige dato ud af en streng. Returnerer YYYY-MM-DD eller ''."""
    s = str(x or "")
    for moenster, dele in DATO_MOENSTRE:
        m = moenster.search(s)
        if m:
            aa, mm, dd = dele(m)
            try:
                return date(int(aa), int(mm), int(dd)).isoformat()
            except ValueError:
                continue
    return ""


def dyb_find(obj, noegler):
    """Finder foerste vaerdi i et vilkaarligt JSON-traee, hvis noegle matcher."""
    fundet = []

    def gaa(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k.lower() in noegler and isinstance(v, (str, int, float)):
                    fundet.append(v)
                else:
                    gaa(v)
        elif isinstance(o, list):
            for v in o:
                gaa(v)

    gaa(obj)
    return fundet


LEVERET_ORD = ("delivered", "leveret", "udleveret", "delivery completed", "afleveret")


def tolk_svar(d):
    """Faelles tolkning: (dato, leveret) ud af et transportoersvar.

    Vi leder foerst efter et felt der ligner en forventet leveringsdato, saa efter
    en faktisk leveringsdato, og til sidst efter om teksten siger 'leveret'.
    """
    leveret = False
    for v in dyb_find(d, {"status", "statuscode", "statustext", "state", "eventdescription", "description"}):
        if any(o in str(v).lower() for o in LEVERET_ORD):
            leveret = True
            break
    for noegle in ({"estimateddeliverydate", "expecteddeliverydate", "estimateddelivery",
                    "estimatedtimeofarrival", "planneddeliverydate", "deliverydate", "edd"},
                   {"deliveredat", "deliverytime", "actualdeliverydate", "eventtime"}):
        for v in dyb_find(d, noegle):
            dt = find_dato(v)
            if dt:
                return dt, leveret
    return "", leveret


def gls_slaa_op(nummer):
    noegle = os.environ.get("GLS_API_KEY") or ""
    if not noegle:
        return None, "ingen GLS-noegle"
    url = ("https://api.gls-group.eu/public/v1/tracking/references/"
           + urllib.parse.quote(nummer))
    status, krop = http(url, headers={"Accept": "application/json", "x-api-key": noegle})
    if status == 404:
        return None, "ukendt nummer"
    if status != 200:
        return None, f"status {status}"
    return jsonsvar(status, krop), ""


def postnord_slaa_op(nummer):
    noegle = os.environ.get("POSTNORD_API_KEY") or ""
    if not noegle:
        return None, "ingen PostNord-noegle"
    url = ("https://api2.postnord.com/rest/shipment/v5/trackandtrace/findByIdentifier.json?"
           + urllib.parse.urlencode({"apikey": noegle, "id": nummer, "locale": "da"}))
    status, krop = http(url, headers={"Accept": "application/json"})
    if status in (204, 404):
        return None, "ukendt nummer"
    if status != 200:
        return None, f"status {status}"
    d = jsonsvar(status, krop)
    sendinger = (((d.get("TrackingInformationResponse") or {}).get("shipments")) or [])
    if not sendinger:
        return None, "ukendt nummer"
    return d, ""


TRANSPORTOERER = {"gls": gls_slaa_op, "postnord": postnord_slaa_op}


def laes_tabel():
    sti = os.path.join(HER, "transportoerer.json")
    try:
        with open(sti, encoding="utf-8") as f:
            t = json.load(f)
    except Exception:
        return "gls", {}
    return (t.get("standard") or "gls").lower(), {
        str(k).lower(): str(v).lower() for k, v in (t.get("leverandoerer") or {}).items()
    }


def vaelg_transportoer(leverandoer, standard, tabel):
    lav = (leverandoer or "").lower()
    for navn, tr in tabel.items():
        if navn and navn in lav:
            return tr
    return standard


# ---------------------------------------------------------------- Kolli

def numre(po):
    raa = str(po.get("trackingNumbers") or "")
    ud, set_ = [], set()
    for n in re.split(r"[,\s;]+", raa):
        n = n.strip()
        if n and n not in set_:
            set_.add(n)
            ud.append(n)
    return ud


def udsnit(liste, maks):
    """Spredt udsnit inkl. foerste og sidste - kolli paa samme PO rejser sammen."""
    if len(liste) <= maks:
        return liste
    skridt = (len(liste) - 1) / (maks - 1)
    idx = sorted({int(round(i * skridt)) for i in range(maks)})
    return [liste[i] for i in idx]


def skjul(nummer):
    return nummer[:4] + "…" + nummer[-3:] if len(nummer) > 9 else nummer


def spor_po(po, standard, tabel):
    lev = (po.get("supplier") or {}).get("name") or ""
    foerst = vaelg_transportoer(lev, standard, tabel)
    raekke = [foerst] + [t for t in TRANSPORTOERER if t != foerst]

    alle = numre(po)
    valgte = udsnit(alle, MAKS_KOLLI)
    datoer, leveret, uafklaret, grunde = [], 0, 0, {}

    for nummer in valgte:
        svar = None
        for tr in raekke:
            svar, grund = TRANSPORTOERER[tr](nummer)
            if svar is not None:
                break
            grunde[grund] = grunde.get(grund, 0) + 1
        if svar is None:
            uafklaret += 1
            continue
        dt, er_leveret = tolk_svar(svar)
        if er_leveret:
            leveret += 1
        if dt:
            datoer.append(dt)

    return {
        "id": po.get("id"),
        "lev": lev,
        "kolli_i_alt": len(alle),
        "slaaet_op": len(valgte),
        "leveret": leveret,
        "uafklaret": uafklaret,
        "datoer": datoer,
        "grunde": grunde,
        "nu": str(po.get("expectedDeliveryDate") or "")[:10],
    }


def foreslaa_dato(r):
    """Den dato PO'en boer have - eller '' hvis vi ikke skal roere den."""
    if not r["datoer"]:
        return "", "ingen dato fra transportoeren"
    if r["leveret"] and r["leveret"] == r["slaaet_op"] - r["uafklaret"] and r["uafklaret"] == 0:
        return "", "alle kolli leveret - PO'en mangler bare at blive modtaget"
    ny = max(r["datoer"])
    if (date.fromisoformat(ny) - date.today()).days > MAKS_DAGE_FREM:
        return "", f"dato {ny} ligger urimeligt langt ude - roeres ikke"
    if ny == r["nu"]:
        return "", "uaendret"
    return ny, ""


# ---------------------------------------------------------------- Kommandolinje

def probe(nummer):
    for navn, fn in TRANSPORTOERER.items():
        svar, grund = fn(nummer)
        log(f"--- {navn}: {'svar' if svar is not None else grund}")
        if svar is not None:
            log(json.dumps(svar, ensure_ascii=False, indent=1)[:6000])
            dt, lev = tolk_svar(svar)
            log(f"--- tolket: dato={dt or '(ingen)'} leveret={lev}")


def main():
    args = sys.argv[1:]
    if "--probe" in args:
        return probe(args[args.index("--probe") + 1])
    toerloeb = "--toerloeb" in args or os.environ.get("TOERLOEB") == "1"

    standard, tabel = laes_tabel()
    poer = hent_aabne_po()
    med = [p for p in poer if numre(p)]
    log(f"SmartPack: {len(poer)} aabne PO'er, {len(med)} med trackingnummer")
    if toerloeb:
        log("TOERLOEB - der skrives ikke til SmartPack")

    aendret = uaendret = sprunget = fejlet = ankommet = 0
    for po in sorted(med, key=lambda p: str(p.get("expectedDeliveryDate") or "")):
        r = spor_po(po, standard, tabel)
        ny, grund = foreslaa_dato(r)
        hoved = (f"PO {r['id']} {r['lev']}: {r['slaaet_op']}/{r['kolli_i_alt']} kolli slaaet op, "
                 f"{r['leveret']} leveret, {r['uafklaret']} uafklaret")
        if not ny:
            if "alle kolli leveret" in grund:
                ankommet += 1
                log(f"{hoved} -> ANKOMMET ({grund})")
            elif grund == "uaendret":
                uaendret += 1
                log(f"{hoved} -> dato {r['nu']} er allerede rigtig")
            else:
                sprunget += 1
                log(f"{hoved} -> springes over ({grund})"
                    + (f" {r['grunde']}" if r["grunde"] else ""))
            continue
        if toerloeb:
            aendret += 1
            log(f"{hoved} -> VILLE rette {r['nu'] or '(tom)'} til {ny}")
            continue
        ok, fejl = sp_skriv_dato(r["id"], ny)
        if ok:
            aendret += 1
            log(f"{hoved} -> rettet {r['nu'] or '(tom)'} til {ny}")
        else:
            fejlet += 1
            log(f"{hoved} -> KUNNE IKKE RETTES: {fejl}")

    log(f"Resultat: {aendret} {'ville blive rettet' if toerloeb else 'rettet'}, "
        f"{uaendret} allerede rigtige, {ankommet} ankommet, "
        f"{sprunget} uden dato, {fejlet} fejlede")
    return 1 if fejlet else 0


if __name__ == "__main__":
    sys.exit(main() or 0)
