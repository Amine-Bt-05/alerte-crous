"""
Bot d'alerte CROUS -> Telegram (Île-de-France)

À chaque passage (toutes les 5 à 15 min, lancé par GitHub) :
  1. lit tes commandes Telegram (/crous, /arpej, /statut, /aide) et y répond ;
  2. vérifie que la campagne CROUS surveillée est toujours la bonne ;
  3. regarde les logements CROUS disponibles en Île-de-France ;
  4. vérifie les dates de chaque nouveau logement (même vérification que le bouton
     « Vérifier les disponibilités », SANS connexion : ton compte n'est jamais utilisé) ;
  5. t'envoie les alertes, les rappels, et le résumé du soir.

En cas d'erreur, rien n'est perdu : le bot réessaie, te prévient si le site ne répond plus,
et t'envoie quand même l'alerte si seules les dates n'ont pas pu être vérifiées.

Variables d'environnement :
  TELEGRAM_TOKEN    token du bot donné par @BotFather
  TELEGRAM_CHAT_ID  ton identifiant de chat Telegram
  TEST_MESSAGE=1    (optionnel) envoie juste un message de test
"""
import html
import json
import math
import os
import re
import sys
import time
import traceback
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ---------------- RÉGLAGES ----------------
TOOL_ID = 48                          # campagne « Mon logement pour cette année 2026-2027 »
DESTINATION = (48.8336, 2.3505)       # point d'arrivée du trajet (lat, lon)
BUDGET_EUR = 600                      # au-dessus : prévenu quand même, avec ⚠️
ARRIVAL_DATES = ["2027-02-15", "2027-03-01", "2027-03-15", "2027-04-01"]  # testées dans l'ordre
IDEAL_LAST_ARRIVAL = "2027-03-01"     # après : ⚠️ entrée tardive
DEPARTURE_DATE = "2027-08-31"
ALMOST_DEPARTURE = "2027-07-31"       # sortie plus tôt acceptée en « presque bon »
BOUNDS = {"nw": (1.40, 49.25), "se": (3.60, 48.10)}  # toute l'Île-de-France (lon, lat)
RECHECK_HOURS = 6                     # revérifie un logement « pas libre » toutes les 6 h
REMIND_HOURS = 4                      # rappel si un logement signalé est toujours libre
MAX_REMINDERS = 3
FAILS_BEFORE_ALERT = 3                # passages ratés d'affilée avant de te prévenir (~15-30 min)
SUMMARY_HOUR = 20                     # résumé quotidien à partir de 20 h (heure de Paris)
STATE_FILE = Path(__file__).with_name("seen.json")
# ------------------------------------------

PARIS = ZoneInfo("Europe/Paris")
BASE = "https://trouverunlogement.lescrous.fr"
OCCUPATION = {"alone": "seul", "couple": "couple", "house_sharing": "colocation"}
HELP = (
    "🤖 <b>Commandes</b>\n"
    "/crous : tous les logements CROUS libres en Île-de-France, avec leurs dates vérifiées\n"
    "/arpej : les places ARPEJ libres à moins de 1 h 30 d'Ipsos, sans code d'accès\n"
    "/statut : état du bot (dernier passage, erreurs)\n"
    "/aide : cette liste\n\n"
    "Je lis tes commandes à chaque passage : la réponse arrive en 5 à 15 min."
)

session = requests.Session()
session.headers.update({
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (alerte-crous perso, 1 requete / 5 min)",
    "Origin": BASE,
    "Referer": f"{BASE}/tools/{TOOL_ID}/search",
})
# Réessaie tout seul 3 fois (après 2 s, 4 s, 8 s) en cas d'erreur réseau ou de serveur.
_retry = Retry(total=3, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504],
               allowed_methods=["GET", "POST"])
session.mount("https://", HTTPAdapter(max_retries=_retry))


arpej_session = requests.Session()
arpej_session.headers.update({"User-Agent": "Mozilla/5.0 (alerte-logement perso)", "Accept": "text/html"})
arpej_session.mount("https://", HTTPAdapter(max_retries=Retry(
    total=2, backoff_factor=1, status_forcelist=[429, 502, 503, 504], allowed_methods=["GET"])))


class SiteError(Exception):
    pass


# ---------------- Outils ----------------
def now_ts():
    return datetime.now(timezone.utc).timestamp()


def paris_now():
    return datetime.now(PARIS)


def fmt_time(ts):
    return datetime.fromtimestamp(ts, PARIS).strftime("%d/%m à %H:%M") if ts else "jamais"


def fr_date(iso):
    mois = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
    d = date.fromisoformat(iso[:10])
    return f"{'1er' if d.day == 1 else d.day} {mois[d.month - 1]} {d.year}"


def distance_km(a, b):
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def estimate_minutes(d):
    return round(12 + 3.0 * d) if d <= 8 else round(36 + 2.2 * (d - 8))


# ---------------- Telegram ----------------
class TelegramError(Exception):
    pass


def tg(method, **data):
    """Appelle Telegram. Les erreurs ne contiennent JAMAIS le token."""
    token = os.environ["TELEGRAM_TOKEN"]
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=30)
    except requests.RequestException as e:
        raise TelegramError(f"Telegram injoignable ({e.__class__.__name__})") from None
    if r.status_code != 200:
        try:
            desc = r.json().get("description", "")
        except ValueError:
            desc = ""
        raise TelegramError(f"Telegram {r.status_code} : {desc[:150]}")
    return r.json()


def strip_tags(text):
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def send(text):
    """Envoie un message (découpé si trop long). Réessaie 3 fois."""
    chunks, cur = [], ""
    for block in text.split("\n\n"):
        if len(cur) + len(block) > 3800:
            chunks.append(cur)
            cur = ""
        cur += block + "\n\n"
    chunks.append(cur)
    for chunk in chunks:
        if not chunk.strip():
            continue
        for attempt in range(3):
            try:
                tg("sendMessage", chat_id=os.environ["TELEGRAM_CHAT_ID"], text=chunk.strip(),
                   parse_mode="HTML", disable_web_page_preview="true")
                break
            except TelegramError as e:
                if "400" in str(e):  # mise en forme refusée : on renvoie en texte brut
                    tg("sendMessage", chat_id=os.environ["TELEGRAM_CHAT_ID"],
                       text=strip_tags(chunk).strip(), disable_web_page_preview="true")
                    break
                if attempt == 2:
                    raise
                time.sleep(3)
        time.sleep(1)


def read_commands(meta):
    """Renvoie la liste des commandes reçues depuis le dernier passage."""
    try:
        res = tg("getUpdates", offset=meta.get("tg_offset", 0), timeout=0)
    except TelegramError:
        return []
    cmds = []
    for upd in res.get("result", []):
        meta["tg_offset"] = upd["update_id"] + 1
        msg = upd.get("message") or {}
        if str((msg.get("chat") or {}).get("id")) != str(os.environ["TELEGRAM_CHAT_ID"]):
            continue  # on ignore toute autre personne
        text = (msg.get("text") or "").strip().lower()
        if text.startswith("/"):
            cmds.append(text.split()[0].split("@")[0])
    return cmds


# ---------------- Site du CROUS ----------------
def check_campaign(meta):
    """Te prévient (une fois) si le CROUS change de campagne."""
    try:
        r = session.get(f"{BASE}/api/global/context", timeout=30)
        r.raise_for_status()
        tools = r.json().get("tools", {})
    except (requests.RequestException, ValueError):
        return
    cur = tools.get("currentSchoolYear") or {}
    sig = f"{cur.get('id')}|{cur.get('isEnabled')}|{cur.get('accommodationEndDate')}"
    if meta.get("campaign_sig") == sig:
        return
    if "campaign_sig" in meta or cur.get("id") != TOOL_ID or not cur.get("isEnabled"):
        send("📢 <b>Changement de campagne CROUS</b>\n"
             f"Campagne actuelle du site : n°{cur.get('id')} (année {cur.get('managementYear')}, "
             f"active : {'oui' if cur.get('isEnabled') else 'non'}, "
             f"logements jusqu'au {str(cur.get('accommodationEndDate'))[:10]}).\n"
             f"Le bot surveille la campagne n°{TOOL_ID}. "
             "Si le numéro a changé, demande à Claude s'il faut mettre à jour le bot.")
    meta["campaign_sig"] = sig


def search_all():
    items, page = [], 1
    while True:
        body = {
            "idTool": TOOL_ID, "need_aggregation": False, "page": page, "pageSize": 50,
            "sector": None, "occupationModes": [], "residence": None, "precision": 6,
            "location": [{"lon": BOUNDS["nw"][0], "lat": BOUNDS["nw"][1]},
                         {"lon": BOUNDS["se"][0], "lat": BOUNDS["se"][1]}],
            "equipment": [], "price": {"max": 10000000}, "area": {"min": 0},
        }
        try:
            r = session.post(f"{BASE}/api/fr/search/{TOOL_ID}", json=body, timeout=30)
            r.raise_for_status()
            res = r.json()["results"]
        except (requests.RequestException, ValueError, KeyError) as e:
            raise SiteError(f"recherche impossible ({e.__class__.__name__}: {str(e)[:150]})")
        items += res["items"]
        if len(items) >= res["total"]["value"] or not res["items"] or page >= 20:
            break
        page += 1
        time.sleep(1)
    return [it for it in items
            if it.get("available") and not it.get("inUnavailabilityPeriod")
            and "lat" in ((it.get("residence") or {}).get("location") or {})]


def _periods(item_id, mode, arrival, departure):
    """Renvoie la liste des périodes, ou None si le site a renvoyé une erreur."""
    url = f"{BASE}/api/fr/tools/{TOOL_ID}/accommodations/{item_id}/availabilities"
    try:
        r = session.get(url, params={"occupationMode": mode, "arrivalDate": arrival,
                                     "departureDate": departure}, timeout=30)
        time.sleep(1.5)  # on reste poli avec le site
        if r.status_code != 200:
            return None
        return r.json().get("periodsAvailable") or []
    except (requests.RequestException, ValueError):
        return None


def check_dates(item):
    """
    Renvoie (statut, détail) avec statut parmi :
      ok      libre pour tes dates (entrée au plus tard le 1er mars)
      late    libre, mais entrée après le 1er mars (au plus tard le 1er avril)
      almost  libre seulement avec une sortie fin juillet
      none    pas libre pour tes dates
      error   le site n'a pas répondu : dates non vérifiées
    """
    modes = [m["type"] for m in item.get("occupationModes", [])] or ["alone"]
    errors = 0
    for departure in (DEPARTURE_DATE, ALMOST_DEPARTURE):
        for arrival in ARRIVAL_DATES:
            for mode in modes:
                p = _periods(item["id"], mode, arrival, departure)
                if p is None:
                    errors += 1
                    continue
                if p:
                    arr, dep = p[0]["arrivalDate"][:10], p[0]["departureDate"][:10]
                    if departure == ALMOST_DEPARTURE:
                        status = "almost"
                    else:
                        status = "ok" if arr <= IDEAL_LAST_ARRIVAL else "late"
                    return status, {"mode": mode, "arr": arr, "dep": dep}
        if errors:
            break  # inutile de tester « presque bon » si le site renvoie des erreurs
    return ("error", None) if errors else ("none", None)


# ---------------- Messages ----------------
def describe(item, status, detail, title):
    res = item.get("residence") or {}
    loc = res["location"]
    d = distance_km(DESTINATION, (loc["lat"], loc["lon"]))
    rents = {m.get("type"): (m.get("rent") or {}).get("min") for m in item.get("occupationModes", [])}
    mode = (detail or {}).get("mode") or next(iter(rents), "alone")
    rent = rents.get(mode)
    def e(x):
        return html.escape(x, quote=False)
    lines = [title,
             f"<b>{e(str(item.get('label', '?')))}</b> – {e(str(res.get('label', '?')))} "
             f"(CROUS {e(str((res.get('entity') or {}).get('name', '?')))})",
             f"📍 {e(str(res.get('address', '?')))}"]
    if detail:
        lines.append(f"📅 Du {fr_date(detail['arr'])} au {fr_date(detail['dep'])}")
    if status == "late":
        lines.append(f"⚠️ Entrée après le {fr_date(IDEAL_LAST_ARRIVAL)}")
    if status == "almost":
        lines.append(f"⚠️ Sortie avant le {fr_date(DEPARTURE_DATE)} : il te faudra une solution pour la fin")
    if status == "error":
        lines.append("⚠️ Dates NON vérifiées (le site n'a pas répondu) : regarde vite toi-même")
    rent_txt = f"{rent / 100:.0f} € / mois ({OCCUPATION.get(mode, mode)})" if rent else "loyer non indiqué"
    lines.append(f"💶 {rent_txt}")
    if rent and rent / 100 > BUDGET_EUR:
        lines.append(f"⚠️ Au-dessus de ton budget de {BUDGET_EUR} €")
    lines.append(f"📐 {(item.get('area') or {}).get('min', '?')} m²")
    lines.append(f"🚇 ≈ {estimate_minutes(d)} min de trajet (estimation, {d:.1f} km)")
    url = f"{BASE}/tools/{TOOL_ID}/accommodations/{item['id']}"
    itin = (f"https://www.google.com/maps/dir/?api=1&origin={loc['lat']},{loc['lon']}"
            f"&destination={DESTINATION[0]},{DESTINATION[1]}&travelmode=transit")
    lines.append(f"\n👉 <a href=\"{url}\">Réserver sur le CROUS</a>")
    lines.append(f"🗺️ <a href=\"{itin}\">Vrai trajet sur Google Maps</a>")
    return "\n".join(lines)


TITLES = {
    "ok": "🏠 <b>Logement CROUS libre pour tes dates !</b>",
    "late": "🏠 <b>Logement CROUS libre (entrée tardive)</b>",
    "almost": "🟡 <b>Logement CROUS presque bon (sortie fin juillet)</b>",
    "error": "❓ <b>Nouveau logement CROUS : dates non vérifiées</b>",
}
ICON = {"ok": "✅", "late": "⚠️", "almost": "🟡", "none": "❌", "error": "❓"}
ALERT_STATUSES = ("ok", "late", "almost")


# ---------------- Commandes ----------------
def cmd_crous(items, known, now):
    if not items:
        send("📋 Aucun logement CROUS libre en Île-de-France en ce moment.")
        return
    send(f"📋 Je vérifie les dates de {len(items)} logement(s), un instant…")
    rows = []
    for it in items:
        k = known.get(str(it["id"])) or {}
        if k.get("status") not in (None, "error") and now - k.get("checked", 0) < 15 * 60:
            status, detail = k["status"], k.get("detail")  # vérifié il y a moins de 15 min
        else:
            status, detail = check_dates(it)
        res = it["residence"]
        rents = [(m.get("rent") or {}).get("min") for m in it.get("occupationModes", [])]
        rents = [r for r in rents if r]
        dates = f" · {fr_date(detail['arr'])} → {fr_date(detail['dep'])}" if detail else ""
        rent = f" · {min(rents) / 100:.0f} €" if rents else ""
        url = f"{BASE}/tools/{TOOL_ID}/accommodations/{it['id']}"
        rows.append((list(ICON).index(status),
                     f"{ICON[status]} <a href=\"{url}\">{html.escape(str(it.get('label', '?')), quote=False)} – "
                     f"{html.escape(str(res.get('label', '?')), quote=False)}</a>"
                     f"{rent}{dates}"))
    rows.sort()
    send("📋 <b>Logements CROUS libres en Île-de-France</b>\n"
         "✅ tes dates · ⚠️ entrée tardive · 🟡 sortie fin juillet · ❌ pas libre pour tes dates · "
         "❓ non vérifié\n\n" + "\n\n".join(r for _, r in rows))


def cmd_statut(meta, n_items):
    err = meta.get("last_error")
    send("🤖 <b>Statut du bot</b>\n"
         f"Dernier passage réussi : {fmt_time(meta.get('last_ok'))}\n"
         f"Logements libres en Île-de-France : {n_items if n_items is not None else '?'}\n"
         f"Compatibles avec tes dates : {meta.get('n_compatible', '?')}\n"
         f"Passages ratés d'affilée : {meta.get('fails', 0)}\n"
         f"Dernière erreur : {fmt_time(meta.get('last_error_at')) + ' – ' + err if err else 'aucune'}")


# ---------------- Programme principal ----------------
def load_state():
    if not STATE_FILE.exists():
        return {"meta": {}, "items": {}}
    data = json.loads(STATE_FILE.read_text())
    if isinstance(data, list):
        return {"meta": {}, "items": {}}
    if "items" not in data:  # ancien format : {id: {"status": "notified"|"nodate", "checked": ...}}
        items = {}
        for k, v in data.items():
            if v.get("status") == "notified":
                items[k] = {"status": "ok", "checked": v["checked"], "notified_at": v["checked"],
                            "reminders": 0, "detail": None}
            else:
                items[k] = {"status": "none", "checked": v.get("checked", 0)}
        return {"meta": {}, "items": items}
    return data


def redact(text):
    """Retire tout ce qui ressemble à un token (le fichier seen.json est public)."""
    tok = os.environ.get("TELEGRAM_TOKEN", "")
    text = str(text)
    if tok:
        text = text.replace(tok, "***")
    return re.sub(r"\d{6,}:[A-Za-z0-9_-]{20,}", "***", text)


def save_state(state):
    meta = state.get("meta", {})
    if "last_error" in meta:
        meta["last_error"] = redact(meta["last_error"])
    STATE_FILE.write_text(json.dumps(state, indent=1, sort_keys=True))


# ---------------- ARPEJ (résidences étudiantes) ----------------
ARPEJ = "https://ibail.arpej.fr"
# Trajet estimé (minutes) jusqu'à Ipsos selon la ville de la résidence.
# Le bot surveille toutes les résidences ARPEJ d'Île-de-France à moins de ARPEJ_MAX_MIN.
ARPEJ_MAX_MIN = 90
PARIS_ARR_MIN = {5: 10, 13: 10, 14: 15, 6: 20, 12: 25, 15: 25, 4: 20, 11: 30,
                 18: 45, 19: 45, 20: 40, 17: 40, 16: 40}
CITY_MIN = {
    "kremlin": 20, "ivry": 25, "villejuif": 25, "charenton": 30, "saint mande": 35,
    "cachan": 35, "alfortville": 35, "vincennes": 35, "creteil": 40, "joinville": 40,
    "fresnes": 45, "thiais": 45, "bonneuil": 50, "valenton": 55,
    "montreuil": 40, "saint-ouen": 40, "saint ouen": 40, "saint-denis": 45, "saint denis": 45,
    "aubervilliers": 45, "noisy le sec": 50, "neuilly-plaisance": 55, "pierrefitte": 55,
    "neuilly-sur-seine": 40, "meudon": 45, "suresnes": 50, "nanterre": 50, "courbevoie": 50,
    "gennevilliers": 55, "garenne colombes": 55, "colombes": 55,
    "massy": 45, "evry": 60, "palaiseau": 70,
    "velizy": 50, "vesinet": 55, "guyancourt": 65, "port-marly": 70, "voisins": 70,
    "bois-d'arcy": 75, "mantes": 100,
    "noisiel": 50, "champs-sur-marne": 50, "cesson": 70,
    "bezons": 60, "eaubonne": 65, "cergy": 85,
}
IDF_DEPTS = ("75", "77", "78", "91", "92", "93", "94", "95")


def arpej_minutes(city):
    """(lieu lisible, minutes estimées) ou None si hors Île-de-France."""
    city = html.unescape(city).replace("🔓", "").strip()
    cp = re.match(r"(\d{5})", city)
    if not cp or not cp.group(1).startswith(IDF_DEPTS):
        return None
    place = " ".join(city[5:].split()).title()
    if cp.group(1).startswith("75"):
        arr = int(cp.group(1)[3:])
        return f"Paris {arr}e", PARIS_ARR_MIN.get(arr, 35)
    low = city.lower().replace("é", "e").replace("è", "e")
    for k, v in CITY_MIN.items():
        if k in low:
            return place, v
    return place, 75  # ville inconnue d'Île-de-France : estimation prudente


MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]
GOOD_MONTHS = {(2027, 2), (2027, 3)}     # entrée idéale
_BLOCK = re.compile(r'<h3[^>]*>\s*<a[^>]*href="([^"]*)"[^>]*>([^<]+)</a>\s*</h3>\s*'
                    r'<p[^>]*>([^<]*)</p>(.*?)(?=<h3|<h2|$)', re.S)
_MONTH = re.compile(r'href="/residences/(\d+)/offers\?month=(\d+)&amp;year=(\d+)"')



def parse_offers(page):
    """Découpe la page des offres d'un mois : (type, nb, availability_id, loyer)."""
    out = []
    for chunk in page.split("<h3")[1:]:
        typ = re.search(r'>([^<]+)</h3>', chunk)
        nb = re.search(r'(\d+)\s+disponible', chunk)
        av = re.search(r'availability_id=(\d+)', chunk)
        rent = re.search(r'Loyer TTC :</dt>\s*<dd[^>]*>([^<]+)</dd>', chunk)
        if typ and nb and av:
            out.append((typ.group(1), nb.group(1), av.group(1), rent.group(1) if rent else ""))
    return out


def arpej_get(path):
    r = arpej_session.get(ARPEJ + path, timeout=30)
    r.raise_for_status()
    time.sleep(1)
    return r.text


def arpej_scan():
    """Renvoie la liste des offres libres dans les résidences surveillées."""
    page = arpej_get("/residences")
    offers = []
    for url, name, city, rest in _BLOCK.findall(page):
        watch = arpej_minutes(city)
        m = re.search(r'href="/residences/(\d+)"[^>]*>\s*R\S*server', rest)
        if not watch or watch[1] > ARPEJ_MAX_MIN or not m:
            continue
        rid, nb_total = m.group(1), re.search(r'R\S*server\s*\((\d+)\)', rest)
        reserved = "🔓" in city
        if reserved:  # résidence réservée aux partenaires (code d'accès) : ignorée
            continue
        base = {"rid": rid, "name": html.unescape(name).replace("Résidence ", "").strip(),
                "place": watch[0], "minutes": watch[1], "reserved": reserved}
        try:  # une page cassée chez ARPEJ ne doit pas bloquer les autres résidences
            res_page = arpej_get(f"/residences/{rid}")
            months = sorted({(int(y), int(mo)) for _, mo, y in _MONTH.findall(res_page)})
        except requests.RequestException:
            months = []
        for y, mo in months or [(None, None)]:
            parsed = []
            if y is not None:
                try:
                    parsed = parse_offers(arpej_get(f"/residences/{rid}/offers?month={mo:02d}&year={y}"))
                except requests.RequestException:
                    parsed = []
            if not parsed:  # détail illisible : on signale quand même la place
                offers.append({**base, "key": f"{rid}-{y}-{mo}-x", "type": "détails illisibles sur le site d'ARPEJ",
                               "nb": int(nb_total.group(1)) if nb_total else 1, "year": y, "month": mo,
                               "rent": "voir sur le site"})
            for typ, nb, avail, rent in parsed:
                offers.append({**base, "key": f"{rid}-{y}-{mo}-{avail}",
                               "type": " ".join(typ.split()), "nb": int(nb), "year": y, "month": mo,
                               "rent": html.unescape(rent or "").strip() or "loyer non indiqué"})
    return offers


def arpej_line(o):
    mois = f"{MOIS[o['month'] - 1]} {o['year']}" if o["month"] else "?"
    if not o["month"]:
        when = "❓ mois d'entrée non lisible, regarde sur le site"
    elif (o["year"], o["month"]) in GOOD_MONTHS:
        when = f"✅ entrée {mois}"
    elif (o["year"], o["month"]) < min(GOOD_MONTHS):
        when = f"⚠️ entrée {mois} (tu paierais avant ton stage)"
    else:
        when = f"⚠️ entrée {mois} (après le début de ton stage)"
    lock = "\n🔒 Résidence réservée aux partenaires d'ARPEJ (code d'accès nécessaire)" if o["reserved"] else ""
    def e(x):
        return html.escape(x, quote=False)
    return (f"<b>{e(o['name'])}</b> – {e(o['place'])} (≈ {o['minutes']} min d'Ipsos, estimation)\n"
            f"🏠 {e(o['type'])} · {o['nb']} disponible(s)\n💶 {e(o['rent'])}\n📅 {when}{lock}\n"
            f"👉 <a href=\"{ARPEJ}/residences/{o['rid']}\">Déposer mon dossier sur ARPEJ</a>")


def arpej_check(state, now):
    """Alerte sur chaque nouvelle offre ARPEJ. Renvoie les offres actuelles (ou None si erreur)."""
    meta = state["meta"]
    seen = state.setdefault("arpej", {})
    try:
        offers = arpej_scan()
    except Exception as e:  # ARPEJ en panne : on ne bloque pas le reste du bot
        meta["arpej_fails"] = meta.get("arpej_fails", 0) + 1
        meta["last_error"], meta["last_error_at"] = f"ARPEJ : {e.__class__.__name__}", now
        print(redact(f"Erreur ARPEJ : {e}"), file=sys.stderr)
        if meta["arpej_fails"] == FAILS_BEFORE_ALERT:
            send("⚠️ Le bot n'arrive plus à lire le site d'ARPEJ. "
                 "La surveillance du CROUS continue. Je te préviens dès que ARPEJ remarche.")
        return None
    if meta.get("arpej_fails", 0) >= FAILS_BEFORE_ALERT:
        send("✅ Le bot arrive de nouveau à lire le site d'ARPEJ.")
    meta["arpej_fails"] = 0
    new_seen = {}
    for o in offers:
        if o["key"] not in seen:
            send("🏢 <b>Place libre chez ARPEJ !</b>\n" + arpej_line(o))
            time.sleep(1)
        new_seen[o["key"]] = seen.get(o["key"], now)
    state["arpej"] = new_seen  # une offre qui disparaît puis revient sera re-signalée
    print(f"ARPEJ : {len(offers)} offre(s) dans les résidences surveillées.")
    return offers


def main():
    if os.environ.get("TEST_MESSAGE") == "1":
        send("✅ Ton bot CROUS est bien branché.\n\n" + HELP)
        return

    state = load_state()
    meta, known = state["meta"], state["items"]
    now = now_ts()
    cmds = read_commands(meta)
    known_cmds = {"/crous", "/arpej", "/statut", "/aide", "/start", "/help"}
    if "/aide" in cmds or "/start" in cmds or "/help" in cmds or any(c not in known_cmds for c in cmds):
        send(HELP)

    arpej_offers = arpej_check(state, now)
    if "/arpej" in cmds:
        if arpej_offers is None:
            send("🏢 ARPEJ : site illisible pour l'instant, je réessaie au prochain passage.")
        elif not arpej_offers:
            send("🏢 <b>ARPEJ</b> : aucune place libre dans les résidences d'Île-de-France "
                 f"à moins de {ARPEJ_MAX_MIN} min d'Ipsos et sans code d'accès.")
        else:
            ordered = sorted(arpej_offers, key=lambda o: (o["minutes"], o["name"], o["year"] or 0, o["month"] or 0))
            send("🏢 <b>ARPEJ : places libres sans code d'accès</b> (de la plus proche à la plus loin)\n\n"
                 + "\n\n".join(arpej_line(o) for o in ordered))

    items = None
    try:
        check_campaign(meta)
        items = search_all()
    except SiteError as e:
        meta["fails"] = meta.get("fails", 0) + 1
        meta["last_error"], meta["last_error_at"] = str(e), now
        print(f"Erreur : {e}", file=sys.stderr)
        if meta["fails"] == FAILS_BEFORE_ALERT:
            send(f"⚠️ <b>Le bot n'arrive plus à lire le site du CROUS</b> "
                 f"({meta['fails']} passages ratés d'affilée).\n{e}\n\n"
                 "Je continue d'essayer et je te préviens dès que ça remarche. "
                 "En attendant, va voir le site toi-même de temps en temps.")
        if "/crous" in cmds:
            send("📋 Impossible de lire le site du CROUS pour l'instant. Je réessaie au prochain passage.")
        if "/statut" in cmds:
            cmd_statut(meta, None)
        save_state(state)
        return

    if meta.get("fails", 0) >= FAILS_BEFORE_ALERT:
        send("✅ <b>C'est reparti</b> : le bot arrive de nouveau à lire le site du CROUS.")
    meta["fails"], meta["last_ok"], meta["unexpected"] = 0, now, 0

    new_known, sent = {}, 0
    for it in items:
        key = str(it["id"])
        old = known.get(key) or {}
        st = old.get("status")
        due = now - old.get("checked", 0) >= RECHECK_HOURS * 3600
        remind_due = (st in ALERT_STATUSES and old.get("reminders", 0) < MAX_REMINDERS
                      and now - max(old.get("notified_at", 0), old.get("last_reminder", 0))
                      >= REMIND_HOURS * 3600)
        # Rien à faire : déjà signalé (pas encore l'heure du rappel) ou refusé récemment.
        if old and not remind_due and (st in ALERT_STATUSES or (st == "none" and not due)):
            new_known[key] = old
            continue

        status, detail = check_dates(it)
        if status == "error" and st in ALERT_STATUSES:
            new_known[key] = old  # déjà signalé : on réessaiera le rappel au prochain passage
            continue
        entry = {"status": status, "checked": now, "detail": detail,
                 "notified_at": old.get("notified_at", 0), "reminders": old.get("reminders", 0),
                 "last_reminder": old.get("last_reminder", 0)}
        if status in ALERT_STATUSES:
            if st in ALERT_STATUSES:  # rappel
                send(describe(it, status, detail,
                              f"🔁 <b>Rappel : toujours libre</b> (signalé le {fmt_time(old['notified_at'])})"))
                entry["reminders"] += 1
                entry["last_reminder"] = now
            else:
                send(describe(it, status, detail, TITLES[status]))
                entry["notified_at"], entry["reminders"] = now, 0
            sent += 1
        elif status == "error":
            if not old.get("error_sent"):
                send(describe(it, status, None, TITLES["error"]))
                sent += 1
            entry["error_sent"] = True
            entry["checked"] = 0  # on revérifie dès le prochain passage
        new_known[key] = entry

    state["items"] = new_known
    meta["n_compatible"] = sum(1 for v in new_known.values() if v["status"] in ALERT_STATUSES)
    print(f"{len(items)} logements disponibles en IDF, {sent} alerte(s) envoyée(s).")

    if "/crous" in cmds:
        cmd_crous(items, new_known, now)
    if "/statut" in cmds:
        cmd_statut(meta, len(items))

    # Résumé quotidien
    pnow = paris_now()
    today = pnow.date().isoformat()
    meta.setdefault("day", today)
    if meta["day"] != today:
        meta["day"], meta["runs_today"] = today, 0
    meta["runs_today"] = meta.get("runs_today", 0) + 1
    if pnow.hour >= SUMMARY_HOUR and meta.get("last_summary") != today:
        send("🌙 <b>Résumé du jour</b>\n"
             f"Bot OK : {meta['runs_today']} passages aujourd'hui.\n"
             f"Logements libres en Île-de-France : {len(items)}\n"
             f"Compatibles avec tes dates : {meta['n_compatible']}\n"
             f"Places ARPEJ libres à moins de 1 h 30 d'Ipsos : {len(state.get('arpej', {}))}\n"
             "Envoie /crous ou /arpej pour les listes complètes.")
        meta["last_summary"] = today

    save_state(state)


def run():
    state_before = STATE_FILE.read_text() if STATE_FILE.exists() else None
    try:
        main()
    except Exception as e:  # filet de sécurité : on note l'erreur sans perdre la mémoire
        print(redact(traceback.format_exc()), file=sys.stderr)
        # On garde la mémoire d'avant, et on ne te prévient qu'une fois (pas à chaque passage).
        state = json.loads(state_before) if state_before else {"meta": {}, "items": {}}
        if isinstance(state, dict) and "meta" in state:
            state["meta"]["unexpected"] = state["meta"].get("unexpected", 0) + 1
            state["meta"]["last_error"] = redact(f"erreur inattendue {e.__class__.__name__}: {str(e)[:150]}")
            state["meta"]["last_error_at"] = now_ts()
            if state["meta"]["unexpected"] == FAILS_BEFORE_ALERT:
                try:
                    send(f"⚠️ Le bot rencontre une erreur inattendue ({e.__class__.__name__}) "
                         f"depuis {FAILS_BEFORE_ALERT} passages. Il continue d'essayer. "
                         "Montre ce message à Claude.")
                except Exception:
                    pass
            save_state(state)
        sys.exit(1)


if __name__ == "__main__":
    run()
