# --- Datei: logic.py ---

import os
import requests
import random
import time
import logging
import threading
from datetime import datetime, timedelta
from tmdbv3api import TMDb, Discover
from plexapi.server import PlexServer
from flask import current_app
from .models import Setting, ActiveMovie, Graylist, Blacklist, LogEntry, VideothekarFall
from . import db
from .events import record_event

# ... (radarr_api_call BLEIBT UNVERÄNDERT) ...
def sonarr_api_call(method, endpoint, api_key, url_base, params=None, json_data=None):
    """Sonarr v3-API, gleiche Retry-Logik wie Radarr."""
    return radarr_api_call(method, endpoint, api_key, url_base, params=params, json_data=json_data, dienst='Sonarr')


def radarr_api_call(method, endpoint, api_key, url_base, params=None, json_data=None, dienst='Radarr'):
    base_url = f"{url_base.rstrip('/')}/api/v3"
    headers = {'X-Api-Key': api_key}
    verify_ssl = "https://127.0.0.1" not in base_url and "https://localhost" not in base_url
    max_retries = 3
    for attempt in range(max_retries):
        try:
            if method.upper() == 'GET': response = requests.get(f"{base_url}{endpoint}", headers=headers, params=params, timeout=30, verify=verify_ssl)
            elif method.upper() == 'POST': response = requests.post(f"{base_url}{endpoint}", headers=headers, params=params, json=json_data, timeout=30, verify=verify_ssl)
            elif method.upper() == 'PUT': response = requests.put(f"{base_url}{endpoint}", headers=headers, params=params, json=json_data, timeout=30, verify=verify_ssl)
            elif method.upper() == 'DELETE': response = requests.delete(f"{base_url}{endpoint}", headers=headers, params=params, timeout=30, verify=verify_ssl)
            else: return None
            response.raise_for_status()
            if response.text: return response.json()
            return None
        except requests.RequestException as e:
            error_msg = str(e)
            response_text = ""
            if hasattr(e, 'response') and e.response is not None: response_text = e.response.text
            is_locked = "database is locked" in response_text or "database is locked" in error_msg
            if is_locked and attempt < max_retries - 1:
                time.sleep((attempt + 1) * 5)
                continue
            logging.error(f"{dienst} API Fehler bei {endpoint}: {e}")
            return None

# ... (update_plex_collection BLEIBT UNVERÄNDERT - Nimm die Version vom letzten Mal!) ...
def update_plex_collection(force_scan=False):
    """Aktualisiert die Plex-Sammlung und bereinigt Duplikate."""
    logging.info("--- Starte Plex Collection Update ---")
    settings = {s.key: s.value for s in Setting.query.all()}
    PLEX_URL = settings.get('plex_url')
    PLEX_TOKEN = settings.get('plex_token')
    if not PLEX_URL or not PLEX_TOKEN:
        logging.error("Plex URL oder Token fehlen.")
        return
    try:
        plex = PlexServer(PLEX_URL, PLEX_TOKEN)
        movie_lib = next((s for s in plex.library.sections() if s.type == 'movie'), None)
        if not movie_lib:
            logging.error("Keine Film-Bibliothek in Plex gefunden.")
            return
        
        if force_scan:
            logging.info(f"Trigger Plex Scan für Bibliothek '{movie_lib.title}'...")
            movie_lib.update()
            time.sleep(10)

        target_name = "🔥 Blockbuster Woche"
        all_cols = movie_lib.collections()
        matching_cols = [c for c in all_cols if c.title.strip() == target_name]
        matching_cols.sort(key=lambda x: int(x.ratingKey)) # Älteste zuerst

        main_collection = None
        if matching_cols:
            main_collection = matching_cols[0]
            logging.info(f"Haupt-Sammlung gefunden (ID: {main_collection.ratingKey}).")
            if len(matching_cols) > 1:
                logging.info(f"⚠️ {len(matching_cols)-1} Duplikate gefunden. Bereinige...")
                for duplicate in matching_cols[1:]:
                    try: duplicate.delete()
                    except: pass
            try:
                items = main_collection.items()
                if items: main_collection.removeItems(items)
            except: pass
        else:
            logging.info(f"Sammlung '{target_name}' nicht gefunden. Wird neu erstellt.")

        active_movies = ActiveMovie.query.all()
        plex_items_to_add = []
        missing_movies = []

        for db_movie in active_movies:
            results = movie_lib.search(title=db_movie.title)
            if results: plex_items_to_add.append(results[0])
            else: missing_movies.append(db_movie.title)

        if plex_items_to_add:
            if main_collection:
                main_collection.addItems(plex_items_to_add)
            else:
                main_collection = movie_lib.createCollection(title=target_name, items=plex_items_to_add)
            logging.info(f"✅ Sammlung aktualisiert: {len(plex_items_to_add)} Filme.")
        else:
            logging.warning("Keine Filme in Plex gefunden.")

        if missing_movies:
            logging.warning(f"Fehlende Filme in Plex: {', '.join(missing_movies)}")

    except Exception as e:
        logging.error(f"Fehler beim Plex Collection Update: {e}")

# ... (start_plex_schedule BLEIBT UNVERÄNDERT) ...
def start_plex_schedule(app_instance):
    def run_schedule():
        delays = [300, 600, 900, 1800, 3600, 7200] 
        with app_instance.app_context():
            for wait_time in delays:
                time.sleep(wait_time)
                logging.info(f"⏰ Zeitplan-Check: Aktualisiere Sammlung...")
                update_plex_collection(force_scan=True)
    thread = threading.Thread(target=run_schedule, daemon=True)
    thread.start()

def cleanup_temp_movie(movie, api_key, url_base, blockbuster_path):
    """Wochenende eines TEMP-Films: Datei und Download-Reste löschen, den Film
    selbst aber in Radarr BEHALTEN (unmonitored, keine Exclusion) — so kann er
    später jederzeit wieder über Overseerr angefragt werden und es bleiben
    keine verwaisten Downloads in der SABnzbd-/Radarr-Queue zurück."""
    r_id = movie.radarr_id

    # 1) Hängende oder fertige Downloads dieses Films aus Queue + SABnzbd entfernen
    queue = radarr_api_call('GET', '/queue', api_key, url_base,
                            params={'pageSize': 200, 'includeUnknownMovieItems': 'false'})
    for item in (queue.get('records', []) if queue else []):
        if item.get('movieId') == r_id:
            radarr_api_call('DELETE', f"/queue/{item['id']}", api_key, url_base,
                            params={'removeFromClient': 'true', 'blocklist': 'false', 'skipRedownload': 'true'})

    # 2) Filmdatei(en) löschen
    files = radarr_api_call('GET', '/moviefile', api_key, url_base, params={'movieId': r_id})
    for f in (files or []):
        radarr_api_call('DELETE', f"/moviefile/{f['id']}", api_key, url_base)

    # 3) Film auf "nicht überwacht" stellen und zurück in den normalen Film-Root
    roots = radarr_api_call('GET', '/rootfolder', api_key, url_base) or []
    normal_root = next((r['path'] for r in roots
                        if r['path'].rstrip('/') != blockbuster_path.rstrip('/')), None)
    editor_payload = {"movieIds": [r_id], "monitored": False, "moveFiles": False}
    if normal_root:
        editor_payload["rootFolderPath"] = normal_root
    radarr_api_call('PUT', '/movie/editor', api_key, url_base, json_data=editor_payload)
    logging.info(f"TEMP bereinigt: '{movie.title}' — Datei weg, bleibt unmonitored in Radarr (wieder anfragbar).")


# --- HAUPTFUNKTION (HIER IST DIE ÄNDERUNG) ---
def rotate_movies():
    app = current_app._get_current_object()
    logging.info("--- 🔄 START: BLOCKBUSTER ROTATION ---")
    record_event('rotation.start', 'Blockbuster-Rotation gestartet')

    # 1. EINSTELLUNGEN
    settings = {s.key: s.value for s in Setting.query.all()}
    RADARR_URL = settings.get('radarr_url')
    RADARR_API_KEY = settings.get('radarr_api_key')
    TMDB_API_KEY = settings.get('tmdb_api_key')
    BLOCKBUSTER_PATH = settings.get('blockbuster_path')
    QUALITY_PROFILE_ID = int(settings.get('quality_profile_id', 1))

    if not all([RADARR_URL, RADARR_API_KEY, TMDB_API_KEY, BLOCKBUSTER_PATH]):
        logging.error("ABBRUCH: Einstellungen fehlen.")
        record_event('rotation.error', 'Rotation abgebrochen: Einstellungen fehlen')
        return

    tmdb = TMDb()
    tmdb.api_key = TMDB_API_KEY
    tmdb.language = 'de'

    # Log-Tabelle klein halten (der DB-Log-Handler schreibt jede Zeile als Insert)
    try:
        grenze = LogEntry.query.order_by(LogEntry.id.desc()).offset(2000).first()
        if grenze:
            LogEntry.query.filter(LogEntry.id <= grenze.id).delete()
            db.session.commit()
    except Exception:
        db.session.rollback()

    # 2. AUFRÄUMEN
    logging.info("-> Phase 1: Aufräumen...")
    old_movies = ActiveMovie.query.all()
    for movie in old_movies:
        if not Graylist.query.get(movie.tmdb_id):
            graylisted_movie = Graylist(tmdb_id=movie.tmdb_id, title=movie.title, poster_path=movie.poster_path)
            db.session.add(graylisted_movie)
        if movie.status == "TEMP":
            cleanup_temp_movie(movie, RADARR_API_KEY, RADARR_URL, BLOCKBUSTER_PATH)
            time.sleep(1)
        elif movie.status == "OWNED":
            editor_payload = {"movieIds": [movie.radarr_id], "rootFolderPath": movie.original_path, "moveFiles": True}
            radarr_api_call('PUT', "/movie/editor", RADARR_API_KEY, RADARR_URL, json_data=editor_payload)
            time.sleep(1) # Etwas schneller

    ActiveMovie.query.delete()
    db.session.commit()
    time.sleep(3)

    # 3. ENTDECKEN (MIT GENRE-TÖPFEN)
    logging.info("-> Phase 2: Suche Kandidaten...")
    discover = Discover()

    graylist_ids = [g.tmdb_id for g in Graylist.query.filter(Graylist.rotated_on >= datetime.utcnow() - timedelta(days=90)).all()]
    blacklist_ids = [b.tmdb_id for b in Blacklist.query.all()]
    ignored_ids = set(graylist_ids + blacklist_ids)

    all_radarr_movies = radarr_api_call('GET', '/movie', RADARR_API_KEY, RADARR_URL)
    existing_tmdb_ids = {m['tmdbId'] for m in all_radarr_movies} if all_radarr_movies else set()

    # 4 Töpfe: Breiter Mix aus beliebten Genres
    categories = [
        {
            "name": "Action & Abenteuer (Action/SciFi/Fantasy/Abenteuer)",
            "genres": "28|878|14|12",
            "count": 3,
        },
        {
            "name": "Spannung (Thriller/Krimi/Mystery)",
            "genres": "53|80|9648",
            "count": 3,
        },
        {
            "name": "Horror & Western",
            "genres": "27|37",
            "count": 2,
        },
        {
            "name": "Drama & Komoedie (Drama/Komoedie/Liebesfilm)",
            "genres": "18|35|10749",
            "count": 2,
        }
    ]

    # Kein Animation, Family, Musik, Dokumentarfilm, TV-Movie
    excluded_genres = "16,10751,10402,99,10770"

    selected_movies = []

    for cat in categories:
        logging.info(f"Suche in Kategorie: {cat['name']}...")
        hits = []       # Seite 1-2: bekannte Hits
        discoveries = [] # Seite 3-6: Entdeckungen

        for page in range(1, 7):
            try:
                res = discover.discover_movies({
                    'sort_by': 'popularity.desc',
                    'vote_count.gte': 2000,
                    'vote_average.gte': 6.5,
                    'with_genres': cat['genres'],
                    'without_genres': excluded_genres,
                    'primary_release_date.gte': '1990-01-01',
                    'primary_release_date.lte': (datetime.now() - timedelta(days=90)).strftime('%Y-%m-%d'),
                    'page': page
                })
                for movie in res:
                    if movie.id not in ignored_ids and movie.id not in [m.id for m in selected_movies]:
                        if page <= 2:
                            hits.append(movie)
                        else:
                            discoveries.append(movie)
            except: break

        # 50/50 Mix: Haelfte bekannte Hits, Haelfte Entdeckungen
        cat_count = cat['count']
        hit_count = max(1, cat_count // 2)
        disc_count = cat_count - hit_count

        picks = []
        if hits:
            picks.extend(random.sample(hits, min(hit_count, len(hits))))
        if discoveries:
            picks.extend(random.sample(discoveries, min(disc_count, len(discoveries))))

        # Falls ein Topf zu wenig hatte, aus dem anderen auffuellen
        remaining = cat_count - len(picks)
        if remaining > 0 and hits:
            extra = [m for m in hits if m not in picks]
            picks.extend(random.sample(extra, min(remaining, len(extra))))
        if remaining > 0 and discoveries:
            extra = [m for m in discoveries if m not in picks]
            picks.extend(random.sample(extra, min(remaining, len(extra))))

        selected_movies.extend(picks)
        logging.info(f"-> {len(picks)} Filme aus '{cat['name']}' ({len(hits)} Hits, {len(discoveries)} Entdeckungen verfuegbar).")

    # Mischen, damit die Reihenfolge im Frontend bunt ist
    random.shuffle(selected_movies)
    
    # Auf 10 begrenzen (falls durch Rundung mehr rauskamen)
    selected_movies = selected_movies[:10]

    # 4. HINZUFÜGEN (Bleibt gleich)
    logging.info(f"-> Phase 3: Starte Verarbeitung von {len(selected_movies)} Filmen...")
    
    movies_to_move_ids = []
    count_added = 0

    for movie in selected_movies:
        if movie.id in existing_tmdb_ids:
            radarr_movie = next((m for m in all_radarr_movies if m['tmdbId'] == movie.id), None)
            if not radarr_movie or BLOCKBUSTER_PATH in radarr_movie['path']: continue

            if radarr_movie.get('hasFile'):
                logging.info(f"Existiert: '{movie.title}' -> Verschieben")
                movies_to_move_ids.append(radarr_movie['id'])
                original_root = os.path.dirname(radarr_movie['path'])
                new_active = ActiveMovie(tmdb_id=movie.id, radarr_id=radarr_movie['id'], title=movie.title, status="OWNED", original_path=original_root, poster_path=movie.poster_path)
                db.session.add(new_active)
                count_added += 1
            elif not radarr_movie.get('monitored'):
                # Früherer Wochenfilm (Stub ohne Datei): wie Neu-Download behandeln
                logging.info(f"Wieder da: '{movie.title}' -> erneuter Wochen-Download")
                radarr_api_call('PUT', '/movie/editor', RADARR_API_KEY, RADARR_URL,
                                json_data={"movieIds": [radarr_movie['id']], "monitored": True,
                                           "rootFolderPath": BLOCKBUSTER_PATH, "moveFiles": False})
                radarr_api_call('POST', '/command', RADARR_API_KEY, RADARR_URL,
                                json_data={"name": "MoviesSearch", "movieIds": [radarr_movie['id']]})
                new_active = ActiveMovie(tmdb_id=movie.id, radarr_id=radarr_movie['id'], title=movie.title, status="TEMP", original_path=None, poster_path=movie.poster_path)
                db.session.add(new_active)
                count_added += 1
            else:
                # Ohne Datei, aber überwacht = vermutlich laufende Overseerr-Anfrage -> nicht anfassen
                logging.info(f"Übersprungen (laufende Anfrage?): '{movie.title}'")
                continue
        else:
            logging.info(f"Neu: '{movie.title}' -> Download")
            add_payload = {"title": movie.title, "tmdbId": movie.id, "qualityProfileId": QUALITY_PROFILE_ID, "rootFolderPath": BLOCKBUSTER_PATH, "monitored": True, "addOptions": {"searchForMovie": True}}
            new_radarr_movie = radarr_api_call('POST', '/movie', RADARR_API_KEY, RADARR_URL, json_data=add_payload)
            if new_radarr_movie and new_radarr_movie.get('id'):
                new_active = ActiveMovie(tmdb_id=movie.id, radarr_id=new_radarr_movie['id'], title=movie.title, status="TEMP", original_path=None, poster_path=movie.poster_path)
                db.session.add(new_active)
                count_added += 1
            time.sleep(2)

    if movies_to_move_ids:
        logging.info(f"-> Phase 4: Verschiebe {len(movies_to_move_ids)} Filme...")
        editor_payload = {"movieIds": movies_to_move_ids, "rootFolderPath": BLOCKBUSTER_PATH, "moveFiles": True}
        radarr_api_call('PUT', "/movie/editor", RADARR_API_KEY, RADARR_URL, json_data=editor_payload)

    db.session.commit()
    logging.info(f"--- ✅ ROTATION ERFOLGREICH: {count_added} Filme aktiv. ---")
    record_event('rotation.done', f'Rotation abgeschlossen: {count_added} neue Filme',
                 data={'added': count_added, 'movies': [{'title': m.title, 'status': m.status, 'tmdb_id': m.tmdb_id, 'poster_path': m.poster_path} for m in ActiveMovie.query.all()]})
    
    logging.info("Warte 15s auf Sync...")
    time.sleep(15)
    update_plex_collection(force_scan=False)
    
    start_plex_schedule(app)


# ======================================================================
# 📼 DER VIDEOTHEKAR
# Prüft hängende Radarr-Imports ("Manual Import required"):
#  - Passt der Release-Titel zum verlinkten Film -> automatischer Import.
#  - Passt er nicht (Falsch-Tag beim Indexer) -> Fall anlegen + Push an Admins.
# ======================================================================

def _vt_clean(text):
    """Normalisiert einen Titel/Release-Namen zu Vergleichs-Tokens (Umlaute wie Scene-Releases)."""
    t = (text or '').lower()
    for a, b in (('ß', 'ss'), ('ä', 'ae'), ('ö', 'oe'), ('ü', 'ue')):
        t = t.replace(a, b)
    t = ''.join(c if c.isalnum() else ' ' for c in t)
    return [w for w in t.split() if w]


def _vt_title_passt(release_title, movie):
    """True, wenn irgendein bekannter Titel des Films (inkl. TMDB-Alternativtitel)
    vollständig im Release-Namen steckt. Kraven vs. 'Der Brutalist' fällt hier durch."""
    rel_tokens = set(_vt_clean(release_title))
    kandidaten = [movie.get('title', ''), movie.get('originalTitle', '')]
    kandidaten += [a.get('title', '') for a in (movie.get('alternateTitles') or [])]
    jahr = str(movie.get('year') or '')
    for k in kandidaten:
        toks = _vt_clean(k)
        if not toks or not set(toks) <= rel_tokens:
            continue
        # Ein-Wort-Titel (z.B. "Heat", "Sisu") nur mit passendem Jahr akzeptieren
        if len(toks) == 1 and jahr and jahr not in rel_tokens:
            continue
        return True
    return False


# Release-Tags, die im Namen vor der Jahreszahl stehen können und die TMDB-Suche stören
_VT_TAGS = {'unrated', 'uncut', 'extended', 'remastered', 'directors', 'director', 'cut',
            'dc', 'se', 'proper', 'repack', 'real', 'uhd', '4k', 'hdr', 'imax',
            'german', 'english', 'dl', 'ac3', 'ac3d', 'ac3md', 'eac3', 'dts', 'aac', 'md', 'mastered'}


def _vt_rate_film(release_title, api_key, url_base):
    """Rät den vermutlich richtigen Film: Titel-Tokens vor der Jahreszahl -> Radarr/TMDB-Lookup."""
    tokens = _vt_clean(release_title)
    jahr = None
    titel_tokens = []
    for t in tokens:
        if len(t) == 4 and t.isdigit() and t[:2] in ('19', '20'):
            jahr = int(t)
            break
        if t in _VT_TAGS:
            continue
        titel_tokens.append(t)
    if not titel_tokens:
        return None
    term = ' '.join(titel_tokens[:8])
    res = radarr_api_call('GET', '/movie/lookup', api_key, url_base, params={'term': term}) or []
    if not res:
        return None
    if jahr:
        res = sorted(res, key=lambda c: abs((c.get('year') or 0) - jahr))
    c = res[0]
    return {'tmdbId': c.get('tmdbId'), 'title': c.get('title'), 'year': c.get('year')}


def _vt_auto_import(record, movie, api_key, url_base):
    """Importiert einen hängenden, aber titel-verifizierten Download automatisch.
    Gibt False zurück bei 0 oder >1 Videodateien (Mehrteiler -> manuelle Prüfung)."""
    items = radarr_api_call('GET', '/manualimport', api_key, url_base,
                            params={'downloadId': record['downloadId'], 'filterExistingFiles': 'false'}) or []
    files = []
    for i in items:
        rel = (i.get('relativePath') or '')
        if 'sample' in rel.lower() or (i.get('size') or 0) < 3e8:
            continue
        files.append({'path': i['path'], 'movieId': movie['id'], 'quality': i['quality'],
                      'languages': i.get('languages') or [{'id': 4, 'name': 'German'}],
                      'downloadId': record['downloadId']})
    if not files:
        return 'keine-datei'   # z.B. RARFiX/defekter Download ohne Video
    if len(files) > 1:
        return 'mehrteiler'
    radarr_api_call('POST', '/command', api_key, url_base,
                    json_data={'name': 'ManualImport', 'files': files, 'importMode': 'move'})
    logging.info(f"📼 Videothekar: Import automatisch gelöst -> '{movie['title']}' ({record.get('title','')[:60]})")
    return 'importiert'


def _vt_rate_serie(release_title, api_key, url_base):
    """Rät die vermutlich richtige Serie: Titel-Tokens vor der Staffel-/Episodenangabe -> Sonarr-Lookup."""
    import re
    tokens = _vt_clean(release_title)
    titel_tokens = []
    for t in tokens:
        if re.fullmatch(r's\d{1,2}(e\d{1,3})?', t) or (len(t) == 4 and t.isdigit() and t[:2] in ('19', '20')):
            break
        if t in _VT_TAGS:
            continue
        titel_tokens.append(t)
    if not titel_tokens:
        return None
    term = ' '.join(titel_tokens[:8])
    res = sonarr_api_call('GET', '/series/lookup', api_key, url_base, params={'term': term}) or []
    if not res:
        return None
    c = res[0]
    return {'tvdbId': c.get('tvdbId'), 'title': c.get('title'), 'year': c.get('year')}


def _vt_serien_anzeige(series):
    """'Titel (Jahr)', ohne das Jahr zu verdoppeln, wenn Sonarr es schon im Titel führt."""
    titel, jahr = series.get('title') or '', series.get('year')
    if not jahr or titel.rstrip().endswith(f"({jahr})"):
        return titel
    return f"{titel} ({jahr})"


def _vt_episoden_text(files):
    """'S02E05' oder 'S08E01-E24' aus den ManualImport-Kandidaten."""
    paare = sorted({(e.get('seasonNumber'), e.get('episodeNumber'))
                    for f in files for e in (f.get('episodes') or [])
                    if e.get('seasonNumber') is not None})
    if not paare:
        return None
    staffeln = sorted({s for s, _ in paare})
    if len(staffeln) == 1:
        eps = [e for _, e in paare]
        if len(eps) == 1:
            return f"S{staffeln[0]:02d}E{eps[0]:02d}"
        return f"S{staffeln[0]:02d}E{min(eps):02d}-E{max(eps):02d}"
    return ', '.join(f"S{s:02d}" for s in staffeln)


def _vt_sonarr_kandidaten(download_id, api_key, url_base):
    """ManualImport-Kandidaten eines Downloads (Sonarr erkennt Serie, Staffel und Episode aus dem Dateinamen).
    Gibt (dateien, grund) zurück: grund ist None, wenn alle Dateien importierbar sind."""
    items = sonarr_api_call('GET', '/manualimport', api_key, url_base,
                            params={'downloadId': download_id, 'filterExistingFiles': 'false'}) or []
    files = []
    for i in items:
        rel = (i.get('relativePath') or '')
        if 'sample' in rel.lower() or (i.get('size') or 0) < 5e7:   # Sitcom-Folgen sind klein: 50 MB reichen
            continue
        files.append(i)
    if not files:
        return [], 'keine-datei'
    if any(not (f.get('episodes') or []) for f in files):
        return files, 'episode-unklar'   # Sonarr konnte eine Datei keiner Folge zuordnen -> Mensch gefragt
    return files, None


def _vt_auto_import_serie(record, series, api_key, url_base):
    """Importiert einen hängenden, aber titel-verifizierten Serien-Download (auch Staffelpakete)."""
    files, grund = _vt_sonarr_kandidaten(record['downloadId'], api_key, url_base)
    if grund:
        return grund, _vt_episoden_text(files)
    payload = [{'path': f['path'], 'seriesId': series['id'],
                'episodeIds': [e['id'] for e in f['episodes']],
                'quality': f['quality'],
                'languages': f.get('languages') or [{'id': 4, 'name': 'German'}],
                'releaseGroup': f.get('releaseGroup'),
                'downloadId': record['downloadId']} for f in files]
    sonarr_api_call('POST', '/command', api_key, url_base,
                    json_data={'name': 'ManualImport', 'files': payload, 'importMode': 'move'})
    eps = _vt_episoden_text(files)
    logging.info(f"📼 Videothekar: Serien-Import automatisch gelöst -> '{series['title']}' {eps} ({record.get('title','')[:60]})")
    return 'importiert', eps


# Zählt Auto-Import-Versuche pro Download (In-Memory; Reset bei Neustart ist ok).
# Verhindert, dass ein fehlschlagender Import alle 30 Min endlos neu angestossen wird.
_vt_import_versuche = {}


def _vt_fall_melden(did, rel, grund, medium, verlinkt_id, verlinkt_titel, vermutung, episoden, fall_alt):
    """Legt einen Fall an (oder öffnet einen erledigten neu) und meldet ihn einmalig an BoxIT."""
    if fall_alt:
        fall = fall_alt          # erledigter Fall, Download hängt aber wieder/noch -> neu öffnen
        fall.status = 'offen'
        fall.resolved_at = None
    else:
        fall = VideothekarFall(download_id=did, release_title=rel)
        db.session.add(fall)
    fall_neu = fall_alt is None
    fall.grund = grund
    fall.medium = medium
    fall.radarr_movie_id = verlinkt_id if medium == 'film' else None
    fall.sonarr_series_id = verlinkt_id if medium == 'serie' else None
    fall.radarr_movie_title = verlinkt_titel
    fall.episoden = episoden
    fall.suggested_tmdb_id = vermutung.get('tmdbId') or vermutung.get('tvdbId')  # bei Serien: TVDB-ID
    fall.suggested_title = vermutung.get('title')
    fall.suggested_year = vermutung.get('year')
    db.session.commit()

    was = 'Film' if medium == 'film' else 'Serie'
    falsch = fall.radarr_movie_title or f'keine {was} zugeordnet'
    richtig = f"{fall.suggested_title} ({fall.suggested_year})" if fall.suggested_title else 'unbekannt'
    if grund == 'mehrteiler':
        titel = "📼 Videothekar: Mehrteiler-Paket"
        text = f"{rel}\nEnthält mehrere Filme — bitte manuell zuordnen."
    elif grund == 'keine-datei':
        titel = "📼 Videothekar: Download ohne Videodatei"
        text = f"{rel}\nVermutlich defekt (z.B. nur Reparatur-RAR) — am besten verwerfen."
    elif grund == 'import-haenger':
        titel = "📼 Videothekar: Import hängt"
        text = f"{rel}\nAuto-Import schlug mehrfach fehl — bitte manuell prüfen."
    elif grund == 'episode-unklar':
        titel = "📼 Videothekar: Folge nicht erkannt"
        text = f"{rel}\nSonarr kann mindestens eine Datei keiner Folge zuordnen — bitte in Sonarr prüfen."
    else:
        titel = "📼 Videothekar: falsche Hülle!"
        text = f"{rel}\nVerlinkt mit: {falsch}\nVermutlich richtig: {richtig}"
    if fall_neu:
        record_event('videothekar.fall', titel.replace('📼 ', ''), text.replace('\n', ' · '),
                     data={'fall_id': fall.id, 'grund': grund, 'medium': medium, 'release': rel,
                           'falsch': falsch, 'richtig': richtig, 'episoden': episoden})
    logging.warning(f"📼 Videothekar-Fall ({medium}, {grund}): '{rel}' | verlinkt: {falsch} | Vermutung: {richtig}")


def videothekar_scan():
    """Der Rundgang des Videothekars durch die Radarr- und die Sonarr-Warteschlange."""
    settings = {s.key: s.value for s in Setting.query.all()}
    RADARR_URL, RADARR_KEY = settings.get('radarr_url'), settings.get('radarr_api_key')
    SONARR_URL, SONARR_KEY = settings.get('sonarr_url'), settings.get('sonarr_api_key')

    radarr_records = sonarr_records = None
    if RADARR_URL and RADARR_KEY:
        q = radarr_api_call('GET', '/queue', RADARR_KEY, RADARR_URL,
                            params={'pageSize': 200, 'includeUnknownMovieItems': 'true'})
        radarr_records = q.get('records', []) if q is not None else None   # None = nicht erreichbar
    if SONARR_URL and SONARR_KEY:
        q = sonarr_api_call('GET', '/queue', SONARR_KEY, SONARR_URL,
                            params={'pageSize': 200, 'includeUnknownSeriesItems': 'true'})
        sonarr_records = q.get('records', []) if q is not None else None
    if radarr_records is None and sonarr_records is None:
        return  # nichts erreichbar -> nichts schliessen, nichts melden

    # Fälle schliessen und Versuchszähler aufräumen, wenn der Download weg ist.
    # Nur für das Medium, dessen Dienst geantwortet hat (sonst würde ein Radarr-Ausfall Serien-Fälle schliessen).
    aktive = {'film': {r.get('downloadId') for r in (radarr_records or [])},
              'serie': {r.get('downloadId') for r in (sonarr_records or [])}}
    erreichbar = {'film': radarr_records is not None, 'serie': sonarr_records is not None}
    for fall in VideothekarFall.query.filter_by(status='offen').all():
        m = fall.medium or 'film'
        if erreichbar[m] and fall.download_id not in aktive[m]:
            fall.status = 'erledigt'
            fall.resolved_at = datetime.utcnow()
    alle_aktiven = aktive['film'] | aktive['serie']
    for did in list(_vt_import_versuche):
        if did not in alle_aktiven:
            _vt_import_versuche.pop(did, None)
    db.session.commit()

    # ---------------- FILME (Radarr) ----------------
    for r in (radarr_records or []):
        if r.get('trackedDownloadState') != 'importBlocked':
            continue
        did, rel = r.get('downloadId'), r.get('title', '')
        if not did:
            continue
        fall_alt = VideothekarFall.query.filter_by(download_id=did).first()
        if fall_alt and fall_alt.status == 'offen':
            continue  # bereits gemeldet, wartet auf den Admin

        movie = None
        if r.get('movieId'):
            movie = radarr_api_call('GET', f"/movie/{r['movieId']}", RADARR_KEY, RADARR_URL)
            if movie is None:
                continue  # transienter Radarr-Fehler -> nächster Rundgang

        if movie and _vt_title_passt(rel, movie):
            versuche = _vt_import_versuche.get(did, 0)
            if versuche >= 2:
                grund = 'import-haenger'  # Import ging mehrfach nicht durch -> Mensch gefragt
            else:
                ergebnis = _vt_auto_import(r, movie, RADARR_KEY, RADARR_URL)
                if ergebnis == 'importiert':
                    _vt_import_versuche[did] = versuche + 1
                    continue
                grund = ergebnis  # 'mehrteiler' oder 'keine-datei'
        elif movie:
            grund = 'falsch-tag'
        else:
            grund = 'unbekannt'

        vermutung = _vt_rate_film(rel, RADARR_KEY, RADARR_URL) or {}
        _vt_fall_melden(did, rel, grund, 'film', movie['id'] if movie else None,
                        f"{movie['title']} ({movie.get('year')})" if movie else None,
                        vermutung, None, fall_alt)

    # ---------------- SERIEN (Sonarr) ----------------
    for r in (sonarr_records or []):
        if r.get('trackedDownloadState') != 'importBlocked':
            continue
        did, rel = r.get('downloadId'), r.get('title', '')
        if not did:
            continue
        fall_alt = VideothekarFall.query.filter_by(download_id=did).first()
        if fall_alt and fall_alt.status == 'offen':
            continue

        series = None
        if r.get('seriesId'):
            series = sonarr_api_call('GET', f"/series/{r['seriesId']}", SONARR_KEY, SONARR_URL)
            if series is None:
                continue

        episoden = None
        if series and _vt_title_passt(rel, series):
            versuche = _vt_import_versuche.get(did, 0)
            if versuche >= 2:
                grund = 'import-haenger'
                files, _ = _vt_sonarr_kandidaten(did, SONARR_KEY, SONARR_URL)
                episoden = _vt_episoden_text(files)
            else:
                ergebnis, episoden = _vt_auto_import_serie(r, series, SONARR_KEY, SONARR_URL)
                if ergebnis == 'importiert':
                    _vt_import_versuche[did] = versuche + 1
                    continue
                grund = ergebnis  # 'keine-datei' oder 'episode-unklar'
        else:
            grund = 'falsch-tag' if series else 'unbekannt'
            files, _ = _vt_sonarr_kandidaten(did, SONARR_KEY, SONARR_URL)
            episoden = _vt_episoden_text(files)

        vermutung = _vt_rate_serie(rel, SONARR_KEY, SONARR_URL) or {}
        _vt_fall_melden(did, rel, grund, 'serie', series['id'] if series else None,
                        _vt_serien_anzeige(series) if series else None,
                        vermutung, episoden, fall_alt)
