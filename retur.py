#!/usr/bin/env python3
"""
Retur - kobler ReversHero (hvilke returneringer findes) med DAO (hvor er pakken).

Hvorfor begge: ReversHero laeser IKKE DAO's track & trace. Deres eget
shipment-status staar paa PENDING, ogsaa paa sager der er 3 uger gamle, saa
feltet siger kun "label lavet" - ikke hvor pakken er. Stregkoden har de
derimod, og den kan DAO slaa op.

  ReversHero  ->  stregkoder paa aabne returneringer
  DAO         ->  hvilke af dem der er leveret hos os
  Dashboard   ->  "Ankommet - mangler at blive behandlet"

ReversHero Public API:  Authorization: Bearer <market secret>
  GET https://returns.revershero.com/public-api/v1/search
DAO TrackNTrace v2 (kundeid + kode som parametre - deres API, ikke vores valg):
  GET https://api.dao.as/TrackNTrace_v2.php?stregkode=...   enkelt pakke
  GET https://api.dao.as/TrackNTrace_v2.php?token=0         aendringsstroem
  GET https://api.dao.as/TrackNTraceKoder.php               hele kodelisten

Miljoevariabler: REVERSHERO_TOKEN, DAO_KUNDEID, DAO_KODE.
Mangler de, returnerer modulet tomt og dashboardet bygger uden returafsnittet.

Modulet SKRIVER ingenting nogen steder. Det laeser.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

RH_BASE = "https://returns.revershero.com/public-api/v1"
DAO_BASE = "https://api.dao.as"

# Taellere til fejlsoegning. Kun tal og statusord - aldrig stregkoder,
# kundenavne eller noegler: filen her ender offentligt ved siden af siden.
DIAG = {}
RH_FEJL = ""


def _tael(hvad, n=1):
    DIAG[hvad] = DIAG.get(hvad, 0) + n


def diag_tekst():
    if not DIAG:
        return "Retur: ingen opslag foretaget (ingen noegler)"
    return "Retur: " + ", ".join(f"{k}={v}" for k, v in sorted(DIAG.items()))


def _http(url, headers=None, tries=3, timeout=60):
    for n in range(tries):
        try:
            req = urllib.request.Request(url, headers=dict(headers or {}))
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            krop = b""
            try:
                krop = e.read()
            except Exception:
                pass
            if e.code in (429, 500, 502, 503, 504) and n < tries - 1:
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


# ---------------------------------------------------------------- ReversHero

def rh_klar():
    return bool(os.environ.get("REVERSHERO_TOKEN"))


def rh_side(side=1, limit=100, status=None):
    if not rh_klar():
        return None
    q = {"limit": limit, "page": side}
    if status:
        q["status"] = status
    url = f"{RH_BASE}/search?" + urllib.parse.urlencode(q)
    kode, krop = _http(url, headers={
        "Authorization": "Bearer " + os.environ["REVERSHERO_TOKEN"],
        "Accept": "application/json",
    })
    _tael(f"rh_{kode}")
    if kode != 200:
        # Gem ReversHeros egen fejlbesked, saa vi kan se OM det er tokenet,
        # adgangen eller stien der er gal. Beskeden er deres tekst, ikke vores
        # noegle - men vi klipper den kort for en sikkerheds skyld.
        global RH_FEJL
        RH_FEJL = (krop or b"")[:200].decode("utf-8", "replace").replace("\n", " ")
        return None
    return _json(krop)


# ---------------------------------------------------------------- DAO

def dao_klar():
    return bool(os.environ.get("DAO_KUNDEID") and os.environ.get("DAO_KODE"))


def _dao(sti, **ekstra):
    if not dao_klar():
        return None
    q = {"kundeid": os.environ["DAO_KUNDEID"], "kode": os.environ["DAO_KODE"],
         "format": "json"}
    q.update({k: v for k, v in ekstra.items() if v is not None})
    kode, krop = _http(f"{DAO_BASE}/{sti}?" + urllib.parse.urlencode(q),
                       headers={"Accept": "application/json"})
    _tael(f"dao_{sti.split('.')[0]}_{kode}")
    if kode != 200:
        return None
    d = _json(krop)
    if str(d.get("status", "")).upper() != "OK":
        _tael("dao_svar_fejl")
        return None
    return d


def dao_koder():
    """Hele DAO's kodeliste. Hentes fra dem - vi gaetter ikke paa betydninger."""
    return _dao("TrackNTraceKoder.php")


def dao_pakke(stregkode):
    """Én pakke: haendelser og eta."""
    return _dao("TrackNTrace_v2.php", stregkode=stregkode, sprog="DA")


def dao_stroem(token="0"):
    """Alle haendelser siden sidste token. Svarer med et nyt token."""
    return _dao("TrackNTrace_v2.php", token=token, sprog="DA")


# ---------------------------------------------------------------- Sonde
#
# Koeres én gang for at se, hvad de to systemer faktisk svarer, i stedet for at
# gaette paa feltnavne og statusord. Alt herunder er sikkert at offentliggoere:
# noeglenavne, statusord, DAO's egne kodetekster og antal. Aldrig stregkoder,
# kundenavne eller ordrenumre.

def _noegler(x, praefiks="", dybde=2):
    ud = []
    if isinstance(x, dict) and dybde > 0:
        for k, v in list(x.items())[:25]:
            t = type(v).__name__
            ud.append(f"{praefiks}{k}:{t}")
            if isinstance(v, dict):
                ud += _noegler(v, praefiks + k + ".", dybde - 1)
            elif isinstance(v, list) and v and isinstance(v[0], dict):
                ud += _noegler(v[0], praefiks + k + "[].", dybde - 1)
    return ud


def mcp_probe():
    """Er Cloudflare-spaerren bundet til /public-api/, eller rammer den hele vaerten?

    Svarer en MCP-sti 401 eller 404 i stedet for 403/1010, er blokeringen
    sti-bundet, og en MCP-rute fra bygget er farbar. Rene statuskoder - vi sender
    ingen noegle og forsoeger ikke at komme forbi noget.
    """
    ud = []
    for sti in ("/mcp", "/api/mcp", "/mcp/v1"):
        kode, krop = _http("https://returns.revershero.com" + sti,
                           headers={"Accept": "application/json, text/event-stream"})
        raa = (krop or b"").decode("utf-8", "replace").replace("\n", " ")
        # "1010" staar omkring tegn 95 i Cloudflares svar, saa der skal kigges
        # paa hele kroppen - ikke bare de foerste tegn.
        kilde = "CLOUDFLARE-1010" if "1010" in raa else ("error-10" if "cloudflare" in raa.lower() else "appen selv")
        ud.append(f"  {sti} -> {kode} [{kilde}] {raa[:150]}")
    return ud


def probe():
    L = []
    L.append("MCP-sti kontra Cloudflare-spaerren:")
    L += mcp_probe()

    # --- ReversHero ---
    if not rh_klar():
        L.append("ReversHero: ingen noegle")
    else:
        d = rh_side(side=1, limit=100)
        if d is None:
            L.append("ReversHero: kaldet gik ikke igennem")
            if RH_FEJL:
                L.append("  deres svar: " + RH_FEJL)
            # proev ogsaa den anden dokumenterede sti, saa vi kan se om det er
            # stien eller adgangen der er problemet
            for alt in ("rma/search?query=test", "search"):
                k2, b2 = _http(f"{RH_BASE}/{alt}", headers={
                    "Authorization": "Bearer " + os.environ["REVERSHERO_TOKEN"],
                    "Accept": "application/json"})
                L.append(f"  /{alt.split('?')[0]} -> {k2} {(b2 or b'')[:120].decode('utf-8','replace')}")
        else:
            L.append("ReversHero topnoegler: " + ", ".join(sorted(d.keys()))
                     if isinstance(d, dict) else f"ReversHero svar er {type(d).__name__}")
            # find listen af returneringer, uanset hvad den hedder
            raekker = d if isinstance(d, list) else next(
                (v for v in d.values() if isinstance(v, list) and v and isinstance(v[0], dict)), [])
            L.append(f"ReversHero raekker paa side 1: {len(raekker)}")
            if raekker:
                L.append("felter paa en retur: " + ", ".join(_noegler(raekker[0])[:40]))
                st = {}
                m_tracking = 0
                for r in raekker:
                    sh = r.get("shipping") or {}
                    s = str(sh.get("status") or "(tom)")
                    st[s] = st.get(s, 0) + 1
                    if sh.get("trackingNumber"):
                        m_tracking += 1
                L.append("shipping.status fordeling: "
                         + ", ".join(f"{k}={v}" for k, v in sorted(st.items())))
                L.append(f"har trackingNumber: {m_tracking} af {len(raekker)}")

    # --- DAO kodeliste ---
    if not dao_klar():
        L.append("DAO: ingen noegler")
        return "\n".join(L)

    k = dao_koder()
    if k is None:
        L.append("DAO kodeliste: kaldet gik ikke igennem")
    else:
        res = k.get("resultat") or {}
        for gruppe, vaerdi in (res.items() if isinstance(res, dict) else []):
            if isinstance(vaerdi, list):
                L.append(f"DAO koder [{gruppe}]: " + "; ".join(
                    f"{x.get('haendelse')}={x.get('beskrivelse')}" for x in vaerdi[:40]))

    # --- DAO opslag paa en rigtig stregkode fra ReversHero ---
    kode = None
    if rh_klar():
        d = rh_side(side=1, limit=100)
        raekker = d if isinstance(d, list) else (next(
            (v for v in (d or {}).values() if isinstance(v, list) and v and isinstance(v[0], dict)), [])
            if isinstance(d, dict) else [])
        for r in raekker:
            t = (r.get("shipping") or {}).get("trackingNumber")
            if t:
                kode = str(t)
                break
    if not kode:
        L.append("DAO opslag: fandt ingen stregkode at proeve med")
    else:
        p = dao_pakke(kode)
        if p is None:
            L.append("DAO opslag: kaldet gik ikke igennem eller svarede FEJL")
        else:
            r = p.get("resultat") or {}
            L.append("DAO resultat-felter: " + ", ".join(sorted(r.keys())) if isinstance(r, dict) else "DAO resultat er en liste")
            h = (r.get("haendelser") if isinstance(r, dict) else None) or []
            L.append(f"DAO haendelser paa den pakke: {len(h)}")
            for x in h[:12]:
                L.append(f"   {x.get('haendelse')} · {x.get('beskrivelse')} · {str(x.get('tidspunkt'))[:16]}")
            if isinstance(r, dict) and r.get("eta"):
                L.append(f"DAO eta findes: ja")
    return "\n".join(L)


if __name__ == "__main__":
    print(probe())
    print()
    print(diag_tekst())
