"""
Bot d'alerte CROUS -> Telegram (Île-de-France, stage chez Ipsos)

Toutes les 5 minutes :
  1. regarde les logements CROUS disponibles en Île-de-France (Paris, Créteil, Versailles) ;
  2. pour chaque nouveau logement, vérifie sur le site du CROUS s'il est libre pour tes dates
     (entrée entre le 15 février et le 1er avril 2027, sortie le 31 août 2027).
     C'est la même vérification que le bouton « Vérifier les disponibilités » et elle
     ne demande AUCUNE connexion : ton compte MesServices n'est jamais utilisé ;
  3. si c'est bon, t'envoie un message Telegram avec le loyer, les dates et le trajet jusqu'à Ipsos.

Variables d'environnement :
  TELEGRAM_TOKEN    token du bot donné par @BotFather
  TELEGRAM_CHAT_ID  ton identifiant de chat Telegram
  TEST_MESSAGE=1    (optionnel) envoie juste un message de test
"""
import json
import math
import os
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import requests

# ---------------- RÉGLAGES ----------------
TOOL_ID = 48                          # campagne « Mon logement pour cette année 2026-2027 »
IPSOS = (48.8336, 2.3505)             # 35 rue du Val de Marne, 75013 (lat, lon)
BUDGET_EUR = 600                      # au-dessus : prévenu quand même, avec ⚠️
# Dates d'entrée testées, de la plus tôt à la plus tard. La 1re qui marche est retenue.
ARRIVAL_DATES = ["2027-02-15", "2027-03-01", "2027-03-15", "2027-04-01"]
IDEAL_LAST_ARRIVAL = "2027-03-01"     # au-delà : avertissement « entrée tardive »
DEPARTURE_DATE = "2027-08-31"
# Toute l'Île-de-France (lon, lat)
BOUNDS = {"nw": (1.40, 49.25), "se": (3.60, 48.10)}
RECHECK_HOURS = 6                     # revérifie les dates d'un logement refusé toutes les 6 h
STATE_FILE = Path(__file__).with_name("seen.json")
# ------------------------------------------

BASE = "https://trouverunlogement.lescrous.fr"
SEARCH_API = f"{BASE}/api/fr/search/{TOOL_ID}"
HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (alerte-crous perso, 1 requete / 5 min)",
    "Origin": BASE,
    "Referer": f"{BASE}/tools/{TOOL_ID}/search",
}
OCCUPATION = {"alone": "seul", "couple": "couple", "house_sharing": "colocation"}
session = requests.Session()
session.headers.update(HEADERS)


def distance_km(a, b):
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def estimate_minutes(d):
    """Estimation grossière porte-à-porte en transports (métro dans Paris, RER au-delà)."""
    if d <= 8:
        return round(12 + 3.0 * d)
    return round(12 + 24 + 2.2 * (d - 8))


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
        r = session.post(SEARCH_API, json=body, timeout=30)
        r.raise_for_status()
        res = r.json()["results"]
        items += res["items"]
        if len(items) >= res["total"]["value"] or not res["items"] or page >= 20:
            return items
        page += 1


def check_dates(item):
    """Renvoie (mode, arrivée, départ) pour la 1re période qui convient, sinon None."""
    modes = [m["type"] for m in item.get("occupationModes", [])] or ["alone"]
    for arrival in ARRIVAL_DATES:
        for mode in modes:
            url = f"{BASE}/api/fr/tools/{TOOL_ID}/accommodations/{item['id']}/availabilities"
            r = session.get(url, params={"occupationMode": mode, "arrivalDate": arrival,
                                         "departureDate": DEPARTURE_DATE}, timeout=30)
            time.sleep(1.5)  # on reste poli avec le site
            if r.status_code != 200:
                continue
            periods = r.json().get("periodsAvailable") or []
            if periods:
                p = periods[0]
                return mode, p["arrivalDate"][:10], p["departureDate"][:10]
    return None


def fr_date(iso):
    mois = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]
    d = date.fromisoformat(iso)
    return f"{d.day} {mois[d.month - 1]} {d.year}"


def format_item(item, match):
    mode, arr, dep = match
    res = item.get("residence") or {}
    loc = res.get("location") or {}
    d = distance_km(IPSOS, (loc["lat"], loc["lon"]))
    rents = {m.get("type"): (m.get("rent") or {}).get("min") for m in item.get("occupationModes", [])}
    rent = rents.get(mode)
    rent_txt = f"{rent / 100:.0f} € / mois ({OCCUPATION.get(mode, mode)})" if rent else "loyer non indiqué"
    budget_warn = f"\n⚠️ Au-dessus de ton budget de {BUDGET_EUR} €" if rent and rent / 100 > BUDGET_EUR else ""
    date_warn = "" if arr <= IDEAL_LAST_ARRIVAL else "\n⚠️ Entrée plus tardive que ton début de stage (1er mars)"
    area = (item.get("area") or {}).get("min", "?")
    crous = (res.get("entity") or {}).get("name", "?")
    url = f"{BASE}/tools/{TOOL_ID}/accommodations/{item['id']}"
    itin = (f"https://www.google.com/maps/dir/?api=1&origin={loc['lat']},{loc['lon']}"
            f"&destination=35+rue+du+Val+de+Marne+75013+Paris&travelmode=transit")
    return (
        f"🏠 <b>Logement CROUS libre pour tes dates !</b>\n"
        f"<b>{item.get('label', '?')}</b> – {res.get('label', '?')} (CROUS {crous})\n"
        f"📍 {res.get('address', '?')}\n"
        f"📅 Du {fr_date(arr)} au {fr_date(dep)}{date_warn}\n"
        f"💶 {rent_txt}{budget_warn}\n"
        f"📐 {area} m²\n"
        f"🚇 ≈ {estimate_minutes(d)} min jusqu'à Ipsos (estimation, {d:.1f} km)\n\n"
        f"👉 <a href=\"{url}\">Réserver sur le CROUS</a>\n"
        f"🗺️ <a href=\"{itin}\">Vrai trajet sur Google Maps</a>"
    )


def send(text):
    token, chat = os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      data={"chat_id": chat, "text": text, "parse_mode": "HTML",
                            "disable_web_page_preview": "true"}, timeout=30)
    r.raise_for_status()


def main():
    if os.environ.get("TEST_MESSAGE") == "1":
        send("✅ Ton bot CROUS est bien branché. Tu recevras un message ici dès qu'un logement "
             "en Île-de-France est libre pour tes dates de stage.")
        print("Message de test envoyé.")
        return

    # state = {id: {"status": "notified" | "nodate", "checked": timestamp}}
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    if isinstance(state, list):  # ancien format
        state = {}
    now = datetime.now(timezone.utc).timestamp()

    items = [it for it in search_all()
             if it.get("available") and not it.get("inUnavailabilityPeriod")
             and "lat" in ((it.get("residence") or {}).get("location") or {})]
    new_state, sent = {}, 0
    for it in items:
        key = str(it["id"])
        old = state.get(key)
        if old and (old["status"] == "notified" or now - old["checked"] < RECHECK_HOURS * 3600):
            new_state[key] = old
            continue
        match = check_dates(it)
        if match:
            send(format_item(it, match))
            sent += 1
            new_state[key] = {"status": "notified", "checked": now}
            time.sleep(1)
        else:
            new_state[key] = {"status": "nodate", "checked": now}

    print(f"{len(items)} logements disponibles en IDF, {sent} alerte(s) envoyée(s).")
    # Un logement qui disparaît puis revient sera revérifié (et re-notifié s'il convient).
    STATE_FILE.write_text(json.dumps(new_state, indent=1, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except requests.RequestException as e:
        print(f"Erreur réseau : {e}", file=sys.stderr)
        sys.exit(1)
