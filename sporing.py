#!/usr/bin/env python3
"""
Sporing - henter GLS' Track & Trace-status for kolli paa indkoebsordrer.

Modulet SKRIVER ingenting. Det slaar op og rapporterer, og build.py viser
resultatet ved siden af den dato, I selv har sat i SmartPack. Datoen i
SmartPack er jeres - sporingen er kun et ekstra saet oejne.

Hvorfor ikke en forventet leveringsdato? Fordi GLS ikke giver en. Track &
Trace V1 svarer med en status pr. kolli (PREADVICE, INTRANSIT, DELIVERED ...)
og tidspunktet for sidste registrering. Alt andet ville vaere vores gaet.

GLS Track & Trace V1 (dev-portal.gls-group.net):
  OAuth2 client_credentials mod https://api.gls-group.net/oauth2/v1/token
  GET /tracking/simple/trackids/{unitnos}   - op til 10 kolli pr. kald
  Gratis kvote: 500 kald i doegnet.

Miljoevariabler: GLS_API_KEY (client id), GLS_API_SECRET (client secret).
Mangler de, returnerer modulet tomt - dashboardet bygger fint uden.

Proev et nummer:  python3 sporing.py 043344460277
"""
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GLS_BASE = "https://api.gls-group.net/track-and-trace-v1"
GLS_TOKEN_URL = "https://api.gls-group.net/oauth2/v1/token"
MAKS_PR_KALD = 10
# Hoejst saa mange kolli pr. PO. Med 10 pr. kald er 60 kun 6 kald, og
# kolli paa samme PO rejser sammen, saa et udsnit siger det samme som alle.
MAKS_KOLLI = int(os.environ.get("MAKS_KOLLI") or 60)

# Dokumentationen naevner 11- og 12-cifrede numre, men GLS' egne adviseringsmails
# til os sender 10-cifrede (fx 4336766727). Vi tager derfor 8-14 cifre, plus de
# korte TrackID-formater. 20-cifrede SSCC-numre (palleforsendelser) kender GLS
# ikke, og de holdes ude, saa de ikke aeder af kvoten.
GLS_FORMAT = re.compile(r"^(\d{8,14}|[A-Za-z0-9]{8}|[A-Za-z0-9]{6}|[A-Za-z0-9]{14})$")

# Taelleverk til fejlsoegning. Kun tal og HTTP-koder - aldrig numre eller noegler,
# for det her ender i en fil, som ligger offentligt.
DIAG = {}
def _tael(hvad):
    DIAG[hvad] = DIAG.get(hvad, 0) + 1

def diag_tekst():
    if not DIAG:
        return "GLS: ingen opslag foretaget (ingen noegler, eller ingen numre at slaa op)"
    return "GLS: " + ", ".join(f"{k}={v}" for k, v in sorted(DIAG.items()))

# Hvor langt kolliet er naaet. Lavest = mindst fremme. En PO er foerst i hus,
# naar det sidste kolli er landet, saa PO'ens overskrift er det LAVESTE trin.
TRIN = {
    "PREADVICE": 0, "PLANNEDPICKUP": 1, "INPICKUP": 2, "INTRANSIT": 3,
    "INWAREHOUSE": 4, "INDELIVERY": 5, "DELIVEREDPS": 6, "DELIVERED": 7, "FINAL": 8,
}
# Disse er ikke trin paa vejen - de er problemer, og de skal frem uanset hvad.
PROBLEM = {"NOTPICKEDUP", "NOTDELIVERED", "CANCELED"}

DANSK = {
    "PREADVICE": "Ikke afsendt endnu",
    "PLANNEDPICKUP": "Afhentning planlagt",
    "INPICKUP": "Bliver afhentet",
    "INTRANSIT": "På vej",
    "INWAREHOUSE": "På lager hos GLS",
    "INDELIVERY": "Ude med chaufføren",
    "DELIVEREDPS": "Leveret i pakkeshop",
    "DELIVERED": "Leveret",
    "FINAL": "Afsluttet",
    "NOTPICKEDUP": "Ikke afhentet hos afsender",
    "NOTDELIVERED": "Kunne ikke leveres",
    "CANCELED": "Annulleret",
}

_token = {"v": "", "udloeber": 0.0}


def _http(url, data=None, headers=None, method=None, tries=3, timeout=60):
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
            if e.code in (500, 502, 503, 504) and n < tries - 1:
                time.sleep(2 ** n)
                continue
            return e.code, krop
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if n < tries - 1:
                time.sleep(2 ** n)
                continue
    return 0, b""


def _json(krop):
    try:
        return json.loads(krop or b"{}")
    except Exception:
        return {}


def token():
    if _token["v"] and time.time() < _token["udloeber"]:
        return _token["v"]
    kid = os.environ.get("GLS_API_KEY") or ""
    hem = os.environ.get("GLS_API_SECRET") or ""
    if not kid or not hem:
        _tael("token_mangler_noegle")
        return ""
    grund = base64.b64encode(f"{kid}:{hem}".encode()).decode()
    status, svar = _http(GLS_TOKEN_URL,
                         data=urllib.parse.urlencode({"grant_type": "client_credentials"}).encode(),
                         headers={"Authorization": "Basic " + grund,
                                  "Content-Type": "application/x-www-form-urlencoded",
                                  "Accept": "application/json"},
                         method="POST")
    if status != 200:
        _tael(f"token_{status}")
        return ""
    _tael("token_ok")
    d = _json(svar)
    _token["v"] = d.get("access_token") or ""
    _token["udloeber"] = time.time() + max(60, int(d.get("expires_in") or 1800)) - 60
    return _token["v"]


def numre(raa):
    """SmartPacks trackingNumbers er én kommasepareret tekst - ikke en liste."""
    if isinstance(raa, list):
        bidder = raa
    else:
        bidder = re.split(r"[,\s;]+", str(raa or ""))
    ud, set_ = [], set()
    for n in bidder:
        n = str(n).strip()
        if n and n not in set_:
            set_.add(n)
            ud.append(n)
    return ud


def _slaa_op(gruppe, vej="trackids"):
    """Slaar op til 10 numre op. vej: 'trackids' (kollinumre) eller 'references'.

    GLS skelner mellem de to. Numrene i GLS' egne adviseringsmails er ikke altid
    kollinumre - nogle er afsenderens reference - saa vi proever begge veje.
    """
    t = token()
    if not t:
        return {}
    url = (f"{GLS_BASE}/tracking/simple/{vej}/"
           + urllib.parse.quote(",".join(gruppe)) + "?showEvents=false")
    status, krop = _http(url, headers={"Authorization": "Bearer " + t,
                                       "Accept": "application/json",
                                       "Accept-Language": "EN"})
    _tael(f"opslag_{vej}_{status}")
    if status != 200:
        return {"_fejl": {"status": status}}
    ud = {}
    for p in (_json(krop).get("parcels") or []):
        bedt = str(p.get("requested") or "")
        if not bedt:
            continue
        if p.get("errorCode"):
            ud.setdefault(bedt, p)      # kun hvis intet bedre findes
            continue
        _tael("kolli_ok")
        # En reference kan give flere kolli. PO'en er foerst i hus, naar det
        # sidste er landet, saa vi beholder det mindst fremskredne.
        gl = ud.get(bedt)
        if gl is None or gl.get("errorCode") or \
           TRIN.get(p.get("status") or "", 99) < TRIN.get(gl.get("status") or "", 99):
            ud[bedt] = p
    return ud


# --- PostNord -------------------------------------------------------------
# Soya (French Laundry og Statebird) sender med PostNord via DSV Solutions.
# Deres numre er 20-cifrede SSCC, som GLS slet ikke tager imod.
# API: https://developer.postnord.com - gratis noegle, feltet POSTNORD_API_KEY.
PN_URL = "https://api2.postnord.com/rest/shipment/v5/trackandtrace/findByIdentifier.json"

# PostNords status-ord er ikke de samme som GLS'. De her er de kendte; alt
# ukendt havner paa INTRANSIT, og det raa ord taelles med i diagnosen, saa vi
# kan se hvad de rent faktisk sender, i stedet for at gaette.
PN_TIL_GLS = {
    "CREATED": "PREADVICE",
    "INFORMED": "PREADVICE",
    "EN_ROUTE": "INTRANSIT",
    "AVAILABLE_FOR_DELIVERY": "INWAREHOUSE",
    "AVAILABLE_FOR_DELIVERY_PAR_LOCKER_LATEST": "INWAREHOUSE",
    "DELIVERED": "DELIVERED",
    "DELIVERY_IMPOSSIBLE": "NOTDELIVERED",
    "DELIVERY_REFUSED": "NOTDELIVERED",
    "RETURNED": "NOTDELIVERED",
    "STOPPED": "NOTDELIVERED",
    "CANCELLED": "CANCELED",
    "EXPECTED_DELAY": "INTRANSIT",
    "OTHER": "INTRANSIT",
}


def pn_slaa_op(nummer):
    """Et enkelt kolli hos PostNord. Returnerer {'status','tid'} eller None."""
    noegle = os.environ.get("POSTNORD_API_KEY") or ""
    if not noegle:
        _tael("pn_mangler_noegle")
        return None
    url = PN_URL + "?" + urllib.parse.urlencode(
        {"apikey": noegle, "id": nummer, "locale": "da"})
    status, krop = _http(url, headers={"Accept": "application/json"})
    _tael(f"pn_opslag_{status}")
    if status != 200:
        return None
    sendinger = (((_json(krop).get("TrackingInformationResponse") or {})
                  .get("shipments")) or [])
    if not sendinger:
        _tael("pn_ukendt")
        return None
    sd = sendinger[0]
    raa = str(sd.get("status") or "").upper()
    _tael("pn_status_" + (raa or "tom"))
    # Tidspunktet: helst seneste haendelse, ellers forventet ankomst.
    tider = []
    for v in dyb_find(sd, {"eventtime", "deliverydate", "estimatedtimeofarrival"}):
        t = str(v)
        if len(t) >= 10:
            tider.append(t)
    return {"status": PN_TIL_GLS.get(raa, "INTRANSIT"),
            "tid": max(tider)[:19] if tider else ""}


def dyb_find(obj, noegler):
    """Alle vaerdier i et JSON-traee, hvis noegle er med i noegler."""
    ud = []

    def gaa(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k.lower() in noegler and isinstance(v, (str, int, float)):
                    ud.append(v)
                else:
                    gaa(v)
        elif isinstance(o, list):
            for v in o:
                gaa(v)

    gaa(obj)
    return ud


def status_for(numre_liste):
    """Slaar en liste kolli op. Returnerer {nummer: {status, tid}} for dem GLS kender."""
    kendte = [n for n in numre_liste if GLS_FORMAT.match(n)]
    til_pn = [n for n in numre_liste if not GLS_FORMAT.match(n)]
    for n in numre_liste:
        _tael("format_ok" if GLS_FORMAT.match(n) else "til_postnord")
    ud, fejl = {}, 0
    rest = []
    for i in range(0, len(kendte), MAKS_PR_KALD):
        svar = _slaa_op(kendte[i:i + MAKS_PR_KALD])
        if "_fejl" in svar:
            fejl += 1
            continue
        for nummer, p in svar.items():
            if p.get("errorCode"):
                rest.append(nummer)
                continue
            ud[nummer] = {"status": p.get("status") or "", "tid": p.get("statusDateTime") or ""}

    # Dem GLS ikke kendte som kollinummer kan vaere en reference.
    mangler = set(rest)
    for i in range(0, len(rest), MAKS_PR_KALD):
        svar = _slaa_op(rest[i:i + MAKS_PR_KALD], vej="references")
        if "_fejl" in svar:
            fejl += 1
            continue
        for nummer, p in svar.items():
            if p.get("errorCode"):
                continue
            _tael("kolli_fundet_som_reference")
            ud[nummer] = {"status": p.get("status") or "", "tid": p.get("statusDateTime") or ""}
            mangler.discard(nummer)

    # Tredje forsoeg. GLS' egne adviseringsmails skriver pakkenummeret uden det
    # foranstillede nul: mailen siger 4336766727, mens GLS' eget system har
    # 04336766727. Numrene, der virker i forvejen, begynder alle med 0.
    nul = {"0" + n: n for n in mangler if n.isdigit() and len(n) == 10}
    nuller = list(nul)
    for i in range(0, len(nuller), MAKS_PR_KALD):
        svar = _slaa_op(nuller[i:i + MAKS_PR_KALD])
        if "_fejl" in svar:
            fejl += 1
            continue
        for nummer, p in svar.items():
            if p.get("errorCode"):
                _tael("kolli_ukendt_ogsaa_med_nul")
                continue
            _tael("kolli_fundet_med_foranstillet_nul")
            # nogles noegle er nummeret MED nul; vi rapporterer paa det oprindelige
            ud[nul.get(nummer, nummer)] = {"status": p.get("status") or "",
                                           "tid": p.get("statusDateTime") or ""}

    # Alt GLS ikke vil kendes ved - 20-cifrede SSCC fra Soya/DSV - til PostNord.
    for n in til_pn:
        sv = pn_slaa_op(n)
        if sv:
            _tael("pn_fundet")
            ud[n] = sv
    return ud, fejl


def opsummer(raa_tracking):
    """Samler én PO's kolli til det, dashboardet viser.

    Returnerer None, naar der ikke er noget at vise (ingen numre, ingen noegle,
    eller GLS kender ingen af numrene - fx 20-cifrede SSCC-pallenumre).
    """
    alle = numre(raa_tracking)
    if not alle:
        return None
    valgte = alle[:MAKS_KOLLI]
    fundet, _fejl = status_for(valgte)
    if not fundet:
        return None

    tael = {}
    for v in fundet.values():
        tael[v["status"]] = tael.get(v["status"], 0) + 1

    problemer = [s for s in tael if s in PROBLEM]
    if problemer:
        hoved = sorted(problemer)[0]
    else:
        kendte_trin = [s for s in tael if s in TRIN]
        hoved = min(kendte_trin, key=lambda s: TRIN[s]) if kendte_trin else ""

    sidst = max((v["tid"] for v in fundet.values() if v["tid"]), default="")
    leveret = sum(n for s, n in tael.items() if s in ("DELIVERED", "DELIVEREDPS", "FINAL"))

    return {
        "status": hoved,
        "tekst": DANSK.get(hoved, hoved or "Ukendt"),
        "sidst": sidst[:19],
        "kendt": len(fundet),
        "i_alt": len(alle),
        "leveret": leveret,
        "problem": bool(problemer),
        "fordeling": [{"status": s, "tekst": DANSK.get(s, s), "antal": n}
                      for s, n in sorted(tael.items(), key=lambda x: TRIN.get(x[0], 99))],
    }


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(0)
    if not token():
        print("Ingen GLS-adgang: saet GLS_API_KEY og GLS_API_SECRET.")
        sys.exit(1)
    for arg in sys.argv[1:]:
        liste = numre(arg)
        print(f"--- {len(liste)} nummer/numre")
        raa, fejl = status_for(liste)
        print(json.dumps(raa, ensure_ascii=False, indent=1))
        print("opsummeret:", json.dumps(opsummer(arg), ensure_ascii=False, indent=1))
