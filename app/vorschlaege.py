"""Persönliche Vorschläge: pro Plex-Benutzer aus den zuletzt gesehenen Titeln (Plex-Verlauf)
TMDB-Empfehlungen holen, Bekanntes aussortieren, die ANZAHL besten zurückgeben.

Ablauf (vorschlaege_fuer_user):
  1. Plex-Konto-ID des Benutzers bestimmen (Besitzer läuft in Plex als Konto 1, geteilte
     Benutzer unter ihrer plex.tv-ID = User.plex_user_id).
  2. Wiedergabe-Verlauf holen (/status/sessions/history/all?accountID=…), Folgen auf die Serie
     zusammenfassen (einzelne Folgen zählen als ein Serientitel), die letzten VERLAUF_TITEL
     eindeutigen Titel behalten.
  3. Je Titel die TMDB-ID aus den Plex-GUIDs lesen und bei TMDB die Empfehlungen abfragen.
  4. Punkte: jeder Treffer zählt, neuere Verlaufstitel zählen mehr; Bonus für Bewertung.
     Filme bringen nur Film-Empfehlungen, Serien nur Serien-Empfehlungen: wer nie Serien
     schaut, bekommt keine vorgeschlagen (und umgekehrt).
     Ausgeschlossen: schon gesehen, schon in der Mediathek (Radarr/Sonarr), als gesehen
     markiert, zu wenig Stimmen.
     Nur Erschienenes: Filme mindestens FILM_MIN_ALTER_TAGE nach dem Kinostart (vorher gibt es
     in der Regel keinen Download), Serien ab Erstausstrahlung; ohne Datum raus.
  5. Aktualität: letzte 10 Jahre volles Gewicht, danach 3 % pro Jahr weniger, vor 1990 halb;
     höchstens MAX_KLASSIKER Titel von vor KLASSIKER_JAHR.
  6. Status je Vorschlag (für das Abzeichen auf der Karte): Filme werden bei Radarr nachgeschlagen,
     'offen' = Digital- oder Heimkino-Release liegt zurück (ladbar), 'unsicher' = noch nicht
     (Fragezeichen). Serien 'offen'. Der Seerr-Status (angefragt/verfügbar/blockiert) wird in
     routes.vorschlaege_json() überlagert, weil er sich schneller ändert als dieser Cache.
  7. Ergebnis ANZAHL Vorschläge, im Speicher je Benutzer CACHE_SEKUNDEN gehalten.
"""
import logging
import threading
import time
import xml.etree.ElementTree as ET
from datetime import date, timedelta

import requests

VERLAUF_TITEL = 20
ANZAHL = 8
CACHE_SEKUNDEN = 6 * 3600
MIN_STIMMEN = 150
MAX_KLASSIKER = 1       # höchstens so viele Titel von vor KLASSIKER_JAHR
KLASSIKER_JAHR = 2000
FILM_MIN_ALTER_TAGE = 60  # Kinostart muss so lange zurückliegen, sonst gilt der Film als noch nicht ladbar
_TMDB = "https://api.themoviedb.org/3"
_POSTER = "https://image.tmdb.org/t/p/w342"

_cache = {}            # user_id -> {'ts': float, 'data': list, 'basis': list}
_lock = threading.Lock()


def _plex_get(url, token, params=None, timeout=15):
    p = dict(params or {})
    p['X-Plex-Token'] = token
    r = requests.get(url, params=p, headers={'Accept': 'application/xml'}, timeout=timeout)
    r.raise_for_status()
    return ET.fromstring(r.text)


def _plex_konto_id(plex_url, token, user):
    """Konto-ID im Plex-Server: Besitzer = 1 (Name stimmt mit /accounts überein), sonst plex.tv-ID."""
    try:
        root = _plex_get(f"{plex_url}/accounts", token)
        for acc in root.findall('Account'):
            if acc.get('id') == '1' and (acc.get('name') or '').lower() == (user.username or '').lower():
                return 1
    except Exception as e:
        logging.warning(f"Vorschläge: Plex /accounts nicht lesbar: {e}")
    try:
        return int(user.plex_user_id)
    except (TypeError, ValueError):
        return None


def _verlauf(plex_url, token, konto_id):
    """Zuletzt gesehene Titel (Filme und Serien, je einmal), neueste zuerst."""
    root = _plex_get(f"{plex_url}/status/sessions/history/all", token,
                     params={'accountID': konto_id, 'sort': 'viewedAt:desc', 'X-Plex-Container-Size': 300})
    titel, gesehen = [], set()
    for v in root.findall('Video'):
        if v.get('type') == 'episode':
            key, name, art = v.get('grandparentKey'), v.get('grandparentTitle'), 'tv'
        elif v.get('type') == 'movie':
            key, name, art = v.get('key'), v.get('title'), 'movie'
        else:
            continue
        if not key or key in gesehen:
            continue
        gesehen.add(key)
        titel.append({'key': key, 'title': name, 'media_type': art})
        if len(titel) >= VERLAUF_TITEL:
            break
    return titel


def _tmdb_id_aus_plex(plex_url, token, key):
    try:
        root = _plex_get(f"{plex_url}{key}", token, params={'includeGuids': 1})
        el = root[0]
        for g in el.findall('Guid'):
            gid = g.get('id') or ''
            if gid.startswith('tmdb://'):
                return int(gid[7:])
    except Exception:
        return None
    return None


def _tmdb_empfehlungen(api_key, media_type, tmdb_id):
    r = requests.get(f"{_TMDB}/{media_type}/{tmdb_id}/recommendations",
                     params={'api_key': api_key, 'language': 'de-DE', 'page': 1}, timeout=15)
    r.raise_for_status()
    return r.json().get('results') or []


def _berechne(user, settings, bekannt_tmdb, watched_tmdb):
    """Liefert (vorschlaege, basis). bekannt_tmdb: {(media_type, tmdb_id)} aus der Mediathek."""
    plex_url, token, tmdb_key = settings.get('plex_url'), settings.get('plex_token'), settings.get('tmdb_api_key')
    if not plex_url or not token or not tmdb_key:
        raise RuntimeError("Plex-URL, Plex-Token oder TMDB-Key fehlt in den Einstellungen.")
    plex_url = plex_url.rstrip('/')
    konto = _plex_konto_id(plex_url, token, user)
    if konto is None:
        raise RuntimeError("Kein Plex-Konto für diesen Benutzer.")
    basis = _verlauf(plex_url, token, konto)
    if not basis:
        return [], []

    verlauf_ids = set()
    for b in basis:
        b['tmdb_id'] = _tmdb_id_aus_plex(plex_url, token, b['key'])
        if b['tmdb_id']:
            verlauf_ids.add((b['media_type'], b['tmdb_id']))

    punkte, info = {}, {}
    n = len(basis)
    for idx, b in enumerate(basis):
        if not b['tmdb_id']:
            continue
        gewicht = 1.0 + (n - idx) / n          # neuere Verlaufstitel zählen bis doppelt
        try:
            recs = _tmdb_empfehlungen(tmdb_key, b['media_type'], b['tmdb_id'])
        except Exception as e:
            logging.warning(f"Vorschläge: TMDB-Empfehlungen für {b['media_type']}/{b['tmdb_id']} fehlgeschlagen: {e}")
            continue
        for pos, r in enumerate(recs[:20]):
            k = (b['media_type'], r.get('id'))
            if not r.get('id') or k in verlauf_ids or k in bekannt_tmdb or k in watched_tmdb:
                continue
            if (r.get('vote_count') or 0) < MIN_STIMMEN or not _erschienen(r, b['media_type']):
                continue
            rang = 1.0 - pos / 40.0                       # weiter vorne in der TMDB-Liste = besser
            jahr = _jahr(r)
            punkte[k] = punkte.get(k, 0.0) + (gewicht * rang + (r.get('vote_average') or 0) / 20.0) * _aktualitaet(jahr)
            e = info.setdefault(k, {
                'media_type': b['media_type'], 'tmdb_id': r['id'],
                'title': r.get('title') or r.get('name'),
                'year': ((r.get('release_date') or r.get('first_air_date') or '')[:4]) or None,
                'poster': f"{_POSTER}{r['poster_path']}" if r.get('poster_path') else None,
                'rating': round(r.get('vote_average') or 0, 1),
                'overview': (r.get('overview') or '')[:220],
                'weil': [],
            })
            if b['title'] not in e['weil'] and len(e['weil']) < 2:
                e['weil'].append(b['title'])

    auswahl = _auswaehlen(punkte, info, basis)
    _radarr_status(settings, auswahl)
    return auswahl, [{'title': b['title'], 'media_type': b['media_type']} for b in basis]


def _jahr(r):
    try:
        return int((r.get('release_date') or r.get('first_air_date') or '')[:4])
    except ValueError:
        return None


def _datum(text):
    try:
        return date.fromisoformat((text or '')[:10])
    except ValueError:
        return None


def _erschienen(r, media_type):
    """Nur Titel, die es realistisch schon zu laden gibt: Filme FILM_MIN_ALTER_TAGE nach dem
    Kinostart, Serien ab Erstausstrahlung. Ohne Datum: raus."""
    d = _datum(r.get('release_date') if media_type == 'movie' else r.get('first_air_date'))
    if not d:
        return False
    frist = timedelta(days=FILM_MIN_ALTER_TAGE) if media_type == 'movie' else timedelta(0)
    return d <= date.today() - frist


def _radarr_status(settings, auswahl):
    """Setzt e['status'] = 'offen' (ladbar) oder 'unsicher' (laut Radarr noch kein Digital-/Heimkino-Release).
    Serien und Fehlerfälle: 'offen'. Höchstens ANZAHL Radarr-Aufrufe, je 8 s."""
    url, key = (settings.get('radarr_url') or '').rstrip('/'), settings.get('radarr_api_key')
    heute = date.today()
    for e in auswahl:
        e['status'] = 'offen'
        if e['media_type'] != 'movie' or not url or not key:
            continue
        try:
            r = requests.get(f"{url}/api/v3/movie/lookup/tmdb", params={'tmdbId': e['tmdb_id']},
                             headers={'X-Api-Key': key}, timeout=8)
            r.raise_for_status()
            m = r.json()
        except Exception as ex:
            logging.warning(f"Vorschläge: Radarr-Lookup für TMDB {e['tmdb_id']} fehlgeschlagen: {ex}")
            continue
        termine = [_datum(m.get(k)) for k in ('digitalRelease', 'physicalRelease')]
        if m.get('status') != 'released' and not any(t and t <= heute for t in termine):
            e['status'] = 'unsicher'


def _aktualitaet(jahr):
    """Faktor 1.0 für die letzten 10 Jahre, danach pro Jahr 3 % weniger, vor 1990 nur noch die Hälfte.
    Unbekanntes Jahr zählt wie 20 Jahre alt."""
    if not jahr:
        return 0.7
    alter = date.today().year - jahr
    if alter <= 10:
        return 1.0
    if jahr < 1990:
        return 0.5
    return max(0.5, 1.0 - (alter - 10) * 0.03)


def _stamm(titel):
    """Erstes Wort des Titels, kleingeschrieben: 'Terminator 2 - …' und 'Terminator 3 …' → 'terminator'."""
    import re
    w = re.split(r'[^0-9a-zäöüß]+', (titel or '').lower().strip())
    return next((x for x in w if x), '')


def _auswaehlen(punkte, info, basis):
    """Die ANZAHL besten Kandidaten, aber mit Vielfalt:
    - höchstens 1 Titel pro Wortstamm (keine fünf Terminator-Teile),
    - höchstens 2 Titel, die auf denselben Verlaufstitel zurückgehen,
    - höchstens MAX_KLASSIKER Titel von vor KLASSIKER_JAHR,
    - wenn der Verlauf Filme und Serien enthält, mindestens je 1 davon (sofern Kandidaten da sind)."""
    reihe = [k for k, _ in sorted(punkte.items(), key=lambda kv: kv[1], reverse=True)]
    gewaehlt, staemme, quelle_zaehler = [], set(), {}
    klassiker = [0]

    def ist_klassiker(e):
        try:
            return e['year'] and int(e['year']) < KLASSIKER_JAHR
        except ValueError:
            return False

    def passt(k):
        e = info[k]
        st = _stamm(e['title'])
        q = e['weil'][0] if e['weil'] else ''
        if ist_klassiker(e) and klassiker[0] >= MAX_KLASSIKER:
            return False
        return st not in staemme and quelle_zaehler.get(q, 0) < 2

    def nimm(k):
        e = info[k]
        gewaehlt.append(k)
        staemme.add(_stamm(e['title']))
        q = e['weil'][0] if e['weil'] else ''
        quelle_zaehler[q] = quelle_zaehler.get(q, 0) + 1
        if ist_klassiker(e):
            klassiker[0] += 1

    for k in reihe:
        if len(gewaehlt) >= ANZAHL:
            break
        if passt(k):
            nimm(k)

    # Mischung sicherstellen: fehlt ein Medientyp, den der Verlauf enthält, besten Kandidaten dafür eintauschen
    typen_basis = {b['media_type'] for b in basis}
    for typ in ('movie', 'tv'):
        if typ in typen_basis and gewaehlt and not any(info[k]['media_type'] == typ for k in gewaehlt):
            ersatz = next((k for k in reihe if info[k]['media_type'] == typ and k not in gewaehlt and passt(k)), None)
            if ersatz:
                gewaehlt.pop()          # schwächsten rauswerfen
                nimm(ersatz)
    return [info[k] for k in gewaehlt]


def vorschlaege_fuer_user(user, settings, bekannt_tmdb, watched_tmdb, force=False):
    """Cache-Hülle um _berechne(). Gibt dict mit 'vorschlaege', 'basis', 'ts' zurück."""
    with _lock:
        c = _cache.get(user.id)
        if c and not force and time.time() - c['ts'] < CACHE_SEKUNDEN:
            return c
    t0 = time.time()
    vorschlaege, basis = _berechne(user, settings, bekannt_tmdb, watched_tmdb)
    eintrag = {'vorschlaege': vorschlaege, 'basis': basis, 'ts': time.time()}
    with _lock:
        _cache[user.id] = eintrag
    logging.info(f"Vorschläge für {user.username}: {len(vorschlaege)} aus {len(basis)} Verlaufstiteln in {time.time() - t0:.1f} s.")
    return eintrag
