#!/usr/bin/env python3
"""
DAO - hvor er pakken? Baade returneringer paa vej ind og forsendelser paa vej ud.

Hvorfor det her modul findes: hverken SmartPack eller ReversHero laeser DAO's
track & trace. De ved kun, at der er lavet en label. DAO ved, om pakken faktisk
er afhentet, undervejs, eller afleveret.

To veje ind i DAO:
  token-stroemmen  ét kald henter alle haendelser siden sidste token, paa tvaers
                   af alle vores pakker. Billigt. Tokenet gemmes mellem koerslerne.
  enkeltopslag     stregkode -> haendelser + eta. Bruges til at hente huller,
                   som stroemmen ikke daekker (fx pakker aeldre end foerste token).

EN FAELDE, der er vaerd at kende: det samme tal betyder ikke det samme.
Kode 11 er "Pakke afleveret" for en Home-pakke, men "Ankommet til terminal"
for en Shop-pakke. Derfor slaar vi altid op i tabellen for haendelsens egen
pakketype, og vi henter tabellerne fra DAO i stedet for at skrive dem af.

Tilstand gemmes i state/dao.json, som workflowet i forvejen cacher:
  {"token": "5271", "koder": {...}, "pakker": {"<stregkode>": {...}}}

Miljoevariabler: DAO_KUNDEID, DAO_KODE. Mangler de, goer modulet ingenting.
Modulet laeser kun. Det skriver aldrig til DAO, SmartPack eller noget andet.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://api.dao.as"
HER = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HER, "state", "dao.json")

# Hoejst saa mange enkeltopslag pr. koersel. Stroemmen klarer det loebende
# arbejde; enkeltopslag er kun til at fylde huller, saa de maa gerne tage
# flere koersler om at indhente sig selv.
# 120 sprang bygningens tidsgraense paa 18 minutter - hvert opslag tager et
# par sekunder, og bygningen bruger i forvejen 7-9 minutter paa SmartPack.
MAKS_ENKELT = int(os.environ.get("DAO_MAKS_ENKELT") or 40)

# DAO svarer normalt paa under et sekund. Da byg-jobbet kun har 18 minutter i
# alt, maa opslagene aldrig kunne aede dem: 3 forsoeg a 120 sekunder gange 40
# opslag var op mod fire timer, og det haengte to byg (koersel 4252 og 4256).
# Enkeltopslagene er alligevel inkrementelle - det, vi ikke naar i dag, staar
# stadig i state og bliver slaaet op naeste gang - saa det koster kun, at
# hullerne lukkes lidt langsommere.
TIMEOUT = int(os.environ.get("DAO_TIMEOUT") or 20)
BUDGET = int(os.environ.get("DAO_BUDGET") or 240)

# Haendelsens pakketype -> hvilken kodetabel der gaelder.
TYPE_TIL_TABEL = {"home": "direkte", "shop": "pakkeshop", "natxpress": "natxpress"}

DIAG = {}


def _tael(hvad, n=1):
    DIAG[hvad] = DIAG.get(hvad, 0) + n


def diag_tekst():
    if not DIAG:
        return "DAO: ingen opslag"
    return "DAO: " + ", ".join(f"{k}={v}" for k, v in sorted(DIAG.items()))


def klar():
    return bool(os.environ.get("DAO_KUNDEID") and os.environ.get("DAO_KODE"))


# ---------------------------------------------------------------- HTTP

def _hent(sti, **ekstra):
    if not klar():
        return None
    q = {"kundeid": os.environ["DAO_KUNDEID"], "kode": os.environ["DAO_KODE"],
         "format": "json"}
    q.update({k: v for k, v in ekstra.items() if v is not None})
    url = f"{BASE}/{sti}?" + urllib.parse.urlencode(q)
    for n in range(3):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                krop = r.read()
            break
        except urllib.error.HTTPError as e:
            _tael(f"http_{e.code}")
            if e.code in (429, 500, 502, 503, 504) and n < 2:
                time.sleep(2 ** n)
                continue
            return None
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if n < 2:
                time.sleep(2 ** n)
                continue
            _tael("http_netvaerk")
            return None
    else:
        return None
    try:
        d = json.loads(krop or b"{}")
    except Exception:
        _tael("svar_ikke_json")
        return None
    if str(d.get("status", "")).upper() != "OK":
        # DAO svarer 200 med status=FEJL. Fejlkoden er deres, ikke kundedata.
        _tael("svar_fejl_" + str(d.get("fejlkode") or "ukendt"))
        return None
    return d


# ---------------------------------------------------------------- Tilstand

def laes_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("token", "0")
    s.setdefault("koder", {})
    s.setdefault("pakker", {})
    return s


def skriv_state(s):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    # Hold filen fra at vokse i det uendelige: kun de nyeste pakker beholdes.
    pk = s.get("pakker") or {}
    if len(pk) > 8000:
        nyeste = sorted(pk.items(), key=lambda kv: kv[1].get("tid") or "", reverse=True)[:6000]
        s["pakker"] = dict(nyeste)
        _tael("state_beskaaret")
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------- Koder

def hent_koder(s):
    """DAO's egen kodeliste. Hentes én gang og genbruges fra cachen."""
    if s.get("koder"):
        return s["koder"]
    d = _hent("TrackNTraceKoder.php")
    if not d:
        return {}
    res = d.get("resultat") or {}
    ud = {}
    for gruppe, raekker in (res.items() if isinstance(res, dict) else []):
        if isinstance(raekker, list):
            ud[gruppe] = {str(x.get("haendelse")): (x.get("beskrivelse") or "")
                          for x in raekker if x.get("haendelse") is not None}
    s["koder"] = ud
    _tael("koder_hentet")
    return ud


def kodetekst(koder, pakketype, kode):
    tabel = koder.get(TYPE_TIL_TABEL.get(str(pakketype or "").lower(), "direkte")) or {}
    return tabel.get(str(kode), "")


# ---------------------------------------------------------------- Haendelser

def _gem_haendelser(s, stregkode, haendelser):
    """Beholder den SENESTE haendelse pr. pakke - det er den, der siger hvor den er."""
    if not stregkode or not haendelser:
        return
    bedst = None
    for h in haendelser:
        t = str(h.get("tidspunkt") or "")
        if bedst is None or t > str(bedst.get("tidspunkt") or ""):
            bedst = h
    if bedst is None:
        return
    gl = (s["pakker"].get(stregkode) or {}).get("tid") or ""
    ny = str(bedst.get("tidspunkt") or "")
    if ny < gl:
        return
    s["pakker"][stregkode] = {
        "kode": str(bedst.get("haendelse") or ""),
        "type": str(bedst.get("pakketype") or ""),
        "tekst": str(bedst.get("beskrivelse") or ""),
        "sted": str(bedst.get("sted") or ""),
        "tid": ny,
        "antal": len(haendelser),
    }


def hent_stroem(s, maks_runder=20):
    """Alle haendelser siden sidste token. Opdaterer token og pakker i s."""
    runder = 0
    while runder < maks_runder:
        d = _hent("TrackNTrace_v2.php", token=s.get("token") or "0", sprog="DA")
        if not d:
            return
        runder += 1
        _tael("stroem_kald")
        res = d.get("resultat") or []
        if isinstance(res, dict):
            res = [res]
        for p in res:
            _gem_haendelser(s, str(p.get("stregkode") or ""), p.get("haendelser") or [])
        _tael("stroem_pakker", len(res))
        nyt = str(d.get("token") or "")
        if not nyt or nyt == str(s.get("token")):
            break
        s["token"] = nyt
        if not res:
            break


def hent_enkelt(s, stregkoder):
    """Fylder huller: slaar de stregkoder op, stroemmen ikke har daekket."""
    mangler = [k for k in stregkoder if k and k not in s["pakker"]]
    _tael("enkelt_mangler", len(mangler))
    frist = time.time() + BUDGET
    for k in mangler[:MAKS_ENKELT]:
        if time.time() > frist:
            _tael("enkelt_stoppet_af_budget")
            break
        d = _hent("TrackNTrace_v2.php", stregkode=k, sprog="DA")
        _tael("enkelt_kald")
        if not d:
            s["pakker"][k] = {"kode": "", "type": "", "tekst": "", "sted": "",
                              "tid": "", "antal": 0}   # kendt-som-ukendt
            _tael("enkelt_ukendt")
            continue
        r = d.get("resultat") or {}
        if isinstance(r, list):
            r = r[0] if r else {}
        h = r.get("haendelser") or []
        if h:
            _gem_haendelser(s, k, h)
        else:
            # DAO svarede pent, men kender ingen scanninger: labelen er lavet,
            # pakken aldrig indleveret. Det SKAL gemmes, ellers slaar vi den op
            # igen ved hver koersel og naar aldrig igennem listen.
            s["pakker"][k] = {"kode": "", "type": "", "tekst": "", "sted": "",
                              "tid": "", "antal": 0, "set": time.strftime("%Y-%m-%d")}
            _tael("enkelt_ingen_scanninger")
        if r.get("eta") and k in s["pakker"]:
            s["pakker"][k]["eta"] = str(r.get("eta"))


# ---------------------------------------------------------------- Indgang

def opdater(stregkoder, kun_gemt=False):
    """Henter nyt fra DAO og returnerer (pakker, koder).

    pakker: {stregkode: {kode, type, tekst, sted, tid, eta?, antal}}
    Pakker uden haendelser faar antal=0 - det betyder "DAO kender den ikke",
    altsaa at labelen er lavet, men pakken aldrig scannet.
    """
    if not klar():
        return {}, {}
    s = laes_state()
    koder = hent_koder(s)
    if kun_gemt:
        # Drift-opdatering: returnerer det, vi allerede ved, uden et eneste
        # DAO-kald. Statefilen roeres ikke, saa naeste fulde byg fortsaetter,
        # hvor stroemmen slap.
        _tael("kun_gemt")
        _tael("kendte_pakker", len(s["pakker"]))
        return s["pakker"], koder
    hent_stroem(s)
    hent_enkelt(s, list(stregkoder))
    skriv_state(s)
    _tael("kendte_pakker", len(s["pakker"]))
    return s["pakker"], koder


def fordeling(pakker, koder, udvalg=None, navn="alle"):
    """Hvilke slut-haendelser ser vi i praksis? Bruges til at afgoere, hvilken
    kode der betyder 'ankommet hos os', i stedet for at gaette paa det.

    Giver kun kodenumre, DAO's egne tekster og antal - ingen stregkoder."""
    t = {}
    n = 0
    for k, p in pakker.items():
        if udvalg is not None and k not in udvalg:
            continue
        n += 1
        if not p.get("antal"):
            t[("—", "ingen scanninger hos DAO")] = t.get(("—", "ingen scanninger hos DAO"), 0) + 1
            continue
        tekst = p.get("tekst") or kodetekst(koder, p.get("type"), p.get("kode")) or "(ingen tekst)"
        n_key = (f"{p.get('type') or '?'}/{p.get('kode')}", tekst)
        t[n_key] = t.get(n_key, 0) + 1
    linjer = [f"{navn}: {n} pakker"]
    for (kode, tekst), antal in sorted(t.items(), key=lambda kv: -kv[1])[:25]:
        linjer.append(f"   {antal:>5}  {kode:<14} {tekst[:60]}")
    return "\n".join(linjer)


# ---------------------------------------------------------------- Tilstand
#
# Koderne herunder er set i RIGTIGE data, ikke afskrevet fra dokumentationen -
# DAO's egen kodeliste stopper ved 42 for pakkeshop, men 48, 49, 481 og 491
# findes i praksis. Derfor gemmer vi ogsaa haendelsens egen tekst.
#
# FAELDEN: det samme tal betyder ikke det samme. Shop/11 er "Ankommet til
# terminal", Home/11 er "Pakke afleveret". Derfor altid (type, kode).

LEVERET_SHOP = {"491"}                      # Leveret
LEVERET_HOME = {"11", "13", "20", "24"}     # afleveret / leveret
LEVERET_NAT = {"09", "9"}
UDE_SHOP = {"481"}                          # Ude til levering
TERMINAL_SHOP = {"11", "28", "48", "49", "16", "27", "10", "12", "13", "15", "18"}
INDLEVERET_SHOP = {"25", "29", "26", "23"}
PROBLEM_SHOP = {"3", "41", "30"}            # annulleret, ikke afhentet, forkert shop
# Kun label lavet - pakken har aldrig vaeret i DAO's haender
KUN_LABEL_SHOP = {"1", "4", "5"}
KUN_LABEL_HOME = {"1", "4"}


def tilstand(p):
    """Hvor er pakken? Ét ord, som siden kan regne med.

    leveret        - afleveret hos modtageren (os, for en retur)
    ude            - ude med bud i dag
    terminal       - hos DAO, lander typisk naeste hverdag
    indleveret     - kunden har afleveret den, paa vej mod terminal
    ikke_indleveret- label lavet, men DAO har aldrig faaet pakken
    problem        - annulleret, ikke afhentet i tide, fejlsorteret
    ukendt         - vi har ikke slaaet den op endnu
    """
    if not p:
        return "ukendt"
    if not p.get("antal"):
        return "ikke_indleveret"
    kode = str(p.get("kode") or "")
    t = str(p.get("type") or "").lower()
    if t == "home":
        if kode in LEVERET_HOME:
            return "leveret"
        if kode in KUN_LABEL_HOME:
            return "ikke_indleveret"
        return "terminal"
    if t == "natxpress":
        return "leveret" if kode in LEVERET_NAT else "terminal"
    # Shop er langt det almindeligste for returneringer
    if kode in LEVERET_SHOP:
        return "leveret"
    if kode in UDE_SHOP:
        return "ude"
    if kode in PROBLEM_SHOP:
        return "problem"
    if kode in KUN_LABEL_SHOP:
        return "ikke_indleveret"
    if kode in INDLEVERET_SHOP:
        return "indleveret"
    if kode in TERMINAL_SHOP:
        return "terminal"
    return "terminal"


TILSTAND_TEKST = {
    "leveret": "Leveret hos os",
    "ude": "Ude med bud i dag",
    "terminal": "Hos DAO",
    "indleveret": "Indleveret af kunden",
    "ikke_indleveret": "Aldrig indleveret",
    "problem": "Problem hos DAO",
    "ukendt": "Ikke slået op endnu",
}
