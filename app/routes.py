from flask import Blueprint, render_template, redirect, url_for, flash, request, session, jsonify, current_app
from flask_login import login_user, logout_user, login_required, current_user
from functools import wraps
import time
import logging
import shutil
import threading # <--- HIER WAR DER FEHLENDE IMPORT
from tmdbv3api import TMDb, Movie

from . import db
from .models import User, Setting, ActiveMovie, Graylist, Blacklist, LogEntry, Watched, VideothekarFall
from .forms import SettingsForm
from .plex_auth import get_plex_auth_pin, get_plex_auth_url, check_plex_auth_pin, get_plex_user_info, get_plex_servers
import requests
from .logic import rotate_movies
from .events import record_event

main = Blueprint('main', __name__)

# --- DATENBANK-TAB: In-Memory-Cache ---
# Ein Scheduler-Job (siehe __init__.py) erneuert den Cache alle 10 Minuten im Hintergrund,
# damit kein Seitenaufruf auf Radarr/Sonarr/Seerr warten muss. Scheitert ein Abruf, bleibt
# der letzte gute Stand stehen. Nur wenn der Job länger als 30 Minuten nichts geliefert hat
# (oder beim allerersten Aufruf), wird synchron im Request aufgebaut.
_library_cache = {"data": None, "ts": 0}
_LIBRARY_TTL = 600          # Sekunden, Intervall des Hintergrund-Jobs
_LIBRARY_MAX_AGE = 1800     # Sekunden, danach synchroner Neuaufbau als Notnagel
_library_lock = threading.Lock()


def _arr_get(url_base, api_key, endpoint, timeout=15):
    """GET gegen Radarr/Sonarr v3-API. Gibt JSON oder None."""
    if not url_base or not api_key:
        return None
    base = url_base.rstrip('/')
    try:
        r = requests.get(f"{base}/api/v3{endpoint}",
                         params={"apikey": api_key}, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as e:
        logging.error(f"Datenbank: Arr-Abruf {endpoint} fehlgeschlagen: {e}")
        return None


def _fmt_size(n):
    """Bytes -> menschenlesbar (TB ab 1 TiB, sonst GB), binär wie 'df -h'."""
    tib = n / 1024**4
    if tib >= 1:
        return f"{tib:.1f} TB"
    return f"{n / 1024**3:.0f} GB"


def get_storage_info(path='/config'):
    """Belegung der Festplatte, auf der `path` liegt (Seagate via /config-Mount)."""
    try:
        du = shutil.disk_usage(path)
        return {
            'used': _fmt_size(du.used),
            'total': _fmt_size(du.total),
            'free': _fmt_size(du.free),
            'pct': round(du.used / du.total * 100) if du.total else 0,
        }
    except Exception as e:
        logging.error(f"Mediathek: Speicherinfo nicht verfügbar: {e}")
        return None


def _poster(images):
    """Sucht die Poster-URL (remoteUrl) aus einer Arr-Images-Liste."""
    for img in (images or []):
        if img.get('coverType') == 'poster' and img.get('remoteUrl'):
            # Radarr/Sonarr liefern TMDB-Poster in Originalgrösse (1 bis 2 MB pro Bild).
            # Für Kacheln reichen 342 px Breite (35 bis 50 KB), das lädt 30-mal schneller.
            return img['remoteUrl'].replace('/t/p/original/', '/t/p/w342/')
    return None


# Seerr MediaStatus → Anzeige-Status der Vorschlagskarten
_SEERR_STATUS = {2: 'angefragt', 3: 'angefragt', 4: 'teilweise', 5: 'verfuegbar', 6: 'blockiert'}
_SEERR_RANG = {'blockiert': 1, 'angefragt': 2, 'teilweise': 3, 'verfuegbar': 4}


def _fetch_seerr_requesters(overseerr_url, api_key):
    """Baut Maps {tmdbId: [Namen]} für Filme und Serien aus den Seerr-Anfragen,
    dazu {(media_type, tmdbId): status} (verfuegbar/teilweise/angefragt/blockiert) für die Vorschläge."""
    movies, series, status = {}, {}, {}
    if not overseerr_url or not api_key:
        return movies, series, status
    base = overseerr_url.rstrip('/')
    headers = {"X-Api-Key": api_key, "Accept": "application/json"}
    skip, take = 0, 100
    for _ in range(50):  # harte Obergrenze (5000 Anfragen) gegen Endlosschleife
        try:
            r = requests.get(f"{base}/api/v1/request",
                             headers=headers,
                             params={"take": take, "skip": skip, "sort": "added"},
                             timeout=15)
            r.raise_for_status()
            payload = r.json()
        except (requests.RequestException, ValueError) as e:
            logging.error(f"Datenbank: Seerr-Anfragen-Abruf fehlgeschlagen: {e}")
            break
        results = payload.get('results', [])
        if not results:
            break
        for req in results:
            media = req.get('media') or {}
            tmdb_id = media.get('tmdbId')
            if not tmdb_id:
                continue
            user = req.get('requestedBy') or {}
            name = (user.get('displayName') or user.get('plexUsername')
                    or user.get('username') or user.get('email') or 'Unbekannt')
            target = movies if req.get('type') == 'movie' else series
            target.setdefault(int(tmdb_id), [])
            if name not in target[int(tmdb_id)]:
                target[int(tmdb_id)].append(name)
            # Status: abgelehnte Anfrage (3) zählt als blockiert, sonst der Medienstatus; der höchste gewinnt
            st = 'blockiert' if req.get('status') == 3 else _SEERR_STATUS.get(media.get('status'))
            k = ('movie' if req.get('type') == 'movie' else 'tv', int(tmdb_id))
            if st and _SEERR_RANG[st] > _SEERR_RANG.get(status.get(k), 0):
                status[k] = st
        page_info = payload.get('pageInfo', {})
        if skip + take >= page_info.get('results', 0):
            break
        skip += take
    try:
        r = requests.get(f"{base}/api/v1/blocklist", headers=headers, params={"take": 500}, timeout=15)
        r.raise_for_status()
        for b in r.json().get('results', []):
            if b.get('tmdbId'):
                status[('movie' if b.get('mediaType') == 'movie' else 'tv', int(b['tmdbId']))] = 'blockiert'
    except (requests.RequestException, ValueError) as e:
        logging.warning(f"Datenbank: Seerr-Blocklist nicht lesbar: {e}")
    return movies, series, status


def build_library(force=False):
    """Liefert Filme (Radarr) + Serien (Sonarr) inkl. Anfrage-Zuordnung aus dem Cache.

    force=True baut neu auf (Hintergrund-Job, Knopf „Daten neu laden“). Bei Fehlern von
    Radarr/Sonarr bleibt der letzte gute Stand erhalten statt einer leeren Mediathek.
    """
    now = time.time()
    cached = _library_cache["data"]
    if not force and cached and (now - _library_cache["ts"] < _LIBRARY_MAX_AGE):
        return cached
    if not _library_lock.acquire(blocking=cached is None):
        # Ein anderer Thread baut gerade auf -> bisherigen Stand liefern
        return cached
    try:
        data = _build_library_uncached()
        if data is None:
            if cached:
                logging.warning("Mediathek: Neuaufbau fehlgeschlagen, alter Stand bleibt.")
                return cached
            data = {'movies': [], 'series': [], 'generated_at': '-'}
        _library_cache["data"] = data
        _library_cache["ts"] = time.time()
        return data
    finally:
        _library_lock.release()


def refresh_library_cache():
    """Vom Scheduler alle 10 Minuten aufgerufen: Cache im Hintergrund erneuern."""
    t0 = time.time()
    build_library(force=True)
    dauer = time.time() - t0
    if dauer > 10:
        logging.warning(f"Mediathek: Hintergrund-Aufbau dauerte {dauer:.1f} s")


def _build_library_uncached():
    """Holt alles frisch. Gibt None zurück, wenn Radarr oder Sonarr nicht geantwortet hat."""
    s = {st.key: st.value for st in Setting.query.all()}
    # API-Aufrufe an Seerr gehen über die interne URL (LAN), die öffentliche bleibt für Links
    seerr_api_url = (s.get('overseerr_api_url') or '').strip() or s.get('overseerr_url')
    movie_req, series_req, seerr_status = _fetch_seerr_requesters(seerr_api_url, s.get('overseerr_api_key'))

    # --- FILME (nur vorhandene) ---
    movies = []
    raw_movies = _arr_get(s.get('radarr_url'), s.get('radarr_api_key'), '/movie')
    if raw_movies is None:
        return None
    for m in raw_movies:
        if not m.get('hasFile'):
            continue
        tmdb_id = m.get('tmdbId')
        ratings = m.get('ratings') or {}
        movies.append({
            'title': m.get('title'),
            'year': m.get('year'),
            'tmdb_id': tmdb_id,
            'poster': _poster(m.get('images')),
            'genres': m.get('genres') or [],
            'requesters': movie_req.get(int(tmdb_id), []) if tmdb_id else [],
            'rating': (ratings.get('imdb') or {}).get('value') or (ratings.get('tmdb') or {}).get('value'),
            'added': m.get('added'),
            'size': m.get('sizeOnDisk') or 0,
        })
    movies.sort(key=lambda x: (x['title'] or '').lower())

    # --- SERIEN (mind. 1 Folge vorhanden) ---
    series = []
    raw_series = _arr_get(s.get('sonarr_url'), s.get('sonarr_api_key'), '/series')
    if raw_series is None:
        return None
    for sh in raw_series:
        stats = sh.get('statistics', {})
        if stats.get('episodeFileCount', 0) <= 0:
            continue
        tmdb_id = sh.get('tmdbId')
        series.append({
            'title': sh.get('title'),
            'year': sh.get('year'),
            'tmdb_id': tmdb_id,
            'poster': _poster(sh.get('images')),
            'genres': sh.get('genres') or [],
            'network': sh.get('network'),
            'have': stats.get('episodeFileCount', 0),
            'total': stats.get('totalEpisodeCount', 0),
            # Staffeln mit mindestens einer Datei (Specials/Staffel 0 ausgelassen)
            'seasons': [{'n': se.get('seasonNumber'),
                         'have': (se.get('statistics') or {}).get('episodeFileCount', 0),
                         'total': (se.get('statistics') or {}).get('totalEpisodeCount', 0)}
                        for se in (sh.get('seasons') or [])
                        if se.get('seasonNumber') and (se.get('statistics') or {}).get('episodeFileCount', 0) > 0],
            'requesters': series_req.get(int(tmdb_id), []) if tmdb_id else [],
            'rating': (sh.get('ratings') or {}).get('value'),
            'added': sh.get('added'),
            'size': stats.get('sizeOnDisk') or 0,
        })
    series.sort(key=lambda x: (x['title'] or '').lower())

    return {
        'movies': movies,
        'series': series,
        'generated_at': time.strftime('%d.%m.%Y %H:%M'),
        'seerr_status': seerr_status,
    }

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_admin:
            logging.warning(f"Zugriffsverweigerung: User '{current_user.username}' versuchte auf Admin-Bereich zuzugreifen.")
            flash("Du benötigst Admin-Rechte, um diese Seite zu sehen.", "danger")
            return redirect(url_for('main.index'))
        return f(*args, **kwargs)
    return decorated_function

# --- ANMELDUNG & BENUTZERVERWALTUNG ---

@main.route('/login')
def login():
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))
    return render_template('login.html')

@main.route('/logout')
@login_required
def logout():
    username = current_user.username
    logout_user()
    logging.info(f"Benutzer '{username}' hat sich abgemeldet.")
    flash("Du wurdest erfolgreich abgemeldet.", "success")
    return redirect(url_for('main.login'))

@main.route('/plex_login/start')
def plex_login_start():
    logging.info("Starte Plex-Authentifizierungsprozess...")
    pin_id, pin_code = get_plex_auth_pin()
    if not pin_id:
        logging.error("Fehler: Konnte keinen PIN von Plex anfordern. Verbindungsproblem?")
        flash("Konnte keine Verbindung zu Plex herstellen. Bitte später erneut versuchen.", "danger")
        return redirect(url_for('main.login'))

    session['plex_pin_id'] = pin_id
    session['plex_pin_check_start'] = time.time()
    
    callback_url = url_for('main.plex_login_callback', _external=True)
    auth_url = get_plex_auth_url(pin_id, pin_code, callback_url)
    logging.info(f"Plex Auth URL generiert. Warte auf User-Bestätigung.")
    return redirect(auth_url)

@main.route('/plex_login/callback')
def plex_login_callback():
    pin_id = session.get('plex_pin_id')
    start_time = session.get('plex_pin_check_start', 0)

    if not pin_id or time.time() - start_time > 120:
        logging.warning("Plex Login fehlgeschlagen: Zeitüberschreitung oder ungültige Session.")
        session.pop('plex_pin_id', None)
        session.pop('plex_pin_check_start', None)
        return render_template('close_popup.html')

    token = check_plex_auth_pin(pin_id)
    if not token:
        return "<meta http-equiv='refresh' content='3'><div style='font-family: sans-serif; text-align: center; padding-top: 50px;'><h2>Warte auf Autorisierung bei Plex...</h2></div>"

    user_info = get_plex_user_info(token)
    if not user_info:
        logging.error("Plex Login Fehler: Token erhalten, aber Benutzerinfos konnten nicht geladen werden.")
        return render_template('close_popup.html')

    plex_id_str = str(user_info.get('id'))
    username = user_info.get('username')
    user = User.query.filter_by(plex_user_id=plex_id_str).first()

    if not user:
        is_first_user = User.query.count() == 0
        new_user = User(
            username=username,
            plex_user_id=plex_id_str,
            is_admin=is_first_user
        )
        db.session.add(new_user)
        user = new_user
        role = "ADMIN" if is_first_user else "USER"
        logging.info(f"Neuer Benutzer registriert: '{username}' (Rolle: {role}).")
    
    user.plex_token = token
    db.session.commit()
    
    login_user(user, remember=True)
    logging.info(f"Login erfolgreich: Benutzer '{username}' hat sich eingeloggt.")
    
    session.pop('plex_pin_id', None)
    session.pop('plex_pin_check_start', None)
    
    return render_template('close_popup.html')

# --- HAUPTSEITEN ---

@main.route('/')
@login_required
def index():
    movies = ActiveMovie.query.all()
    overseerr_setting = Setting.query.filter_by(key='overseerr_url').first()
    overseerr_url = overseerr_setting.value if overseerr_setting else "#"
    if overseerr_url and overseerr_url != "#":
        overseerr_url = overseerr_url.rstrip('/')
        
    graylist_movies = Graylist.query.order_by(Graylist.rotated_on.desc()).limit(24).all()
    return render_template('index.html', movies=movies, graylist_movies=graylist_movies, overseerr_url=overseerr_url)

@main.route('/datenbank')
@login_required
def datenbank():
    force = request.args.get('refresh') == '1'
    overseerr_setting = Setting.query.filter_by(key='overseerr_url').first()
    overseerr_url = overseerr_setting.value.rstrip('/') if overseerr_setting and overseerr_setting.value else "#"
    try:
        lib = build_library(force=force)
    except Exception as e:
        logging.error(f"Mediathek: Aufbau fehlgeschlagen: {e}")
        flash("Mediathek konnte nicht geladen werden. Prüfe Radarr/Sonarr/Overseerr-Einstellungen.", "danger")
        lib = {'movies': [], 'series': [], 'generated_at': '-'}
    me = (current_user.username or '').lower()
    # (media_type, tmdb_id) -> Menge der markierten Staffeln; 0 = ganzer Titel
    watched_map = {}
    for w in Watched.query.filter_by(user_id=current_user.id).all():
        watched_map.setdefault((w.media_type, w.tmdb_id), set()).add(w.season or 0)
    return render_template('datenbank.html',
                           movies=lib['movies'], series=lib['series'],
                           generated_at=lib['generated_at'], overseerr_url=overseerr_url,
                           me=me, watched_map=watched_map, storage=get_storage_info())


@main.route('/datenbank/vorschlaege.json')
@login_required
def vorschlaege_json():
    """Persönliche Vorschläge aus dem Plex-Verlauf des angemeldeten Benutzers (6 h Cache).
    Der Seerr-Status (angefragt/verfügbar/blockiert) kommt aus dem Mediathek-Cache und wird
    bei jedem Aufruf frisch überlagert, der Radarr-Status (offen/unsicher) steckt im Vorschlags-Cache."""
    from .vorschlaege import vorschlaege_fuer_user
    force = request.args.get('refresh') == '1'
    settings = {s.key: s.value for s in Setting.query.all()}
    lib = _library_cache.get('data') or {}
    bekannt = {('movie', m['tmdb_id']) for m in lib.get('movies', []) if m.get('tmdb_id')}
    bekannt |= {('tv', sh['tmdb_id']) for sh in lib.get('series', []) if sh.get('tmdb_id')}
    watched = {(w.media_type, w.tmdb_id) for w in Watched.query.filter_by(user_id=current_user.id).all()}
    overseerr_url = (settings.get('overseerr_url') or '').rstrip('/')
    try:
        e = vorschlaege_fuer_user(current_user, settings, bekannt, watched, force=force)
    except Exception as ex:
        logging.warning(f"Vorschläge für {current_user.username} fehlgeschlagen: {ex}")
        return jsonify({'error': str(ex)}), 503
    seerr_status = lib.get('seerr_status') or {}
    out = []
    for v in e['vorschlaege']:
        v = dict(v)
        v['link'] = f"{overseerr_url}/{v['media_type']}/{v['tmdb_id']}" if overseerr_url else None
        v['status'] = seerr_status.get((v['media_type'], v['tmdb_id'])) or v.get('status') or 'offen'
        out.append(v)
    return jsonify({'vorschlaege': out, 'basis': e['basis'],
                    'stand': time.strftime('%d.%m.%Y %H:%M', time.localtime(e['ts']))})


@main.route('/datenbank/gesehen')
@login_required
@admin_required
def gesehen():
    """Admin-Übersicht: alle 'Als gesehen'-Markierungen der Benutzer, gruppiert pro Titel."""
    try:
        lib = build_library()
    except Exception:
        lib = {'movies': [], 'series': []}
    idx = {}
    for m in lib['movies']:
        idx[('movie', m['tmdb_id'])] = m
    for sh in lib['series']:
        idx[('tv', sh['tmdb_id'])] = sh

    rows = (db.session.query(Watched, User)
            .join(User, Watched.user_id == User.id)
            .order_by(Watched.created_at.desc()).all())

    groups = {}
    for w, u in rows:
        key = (w.media_type, w.tmdb_id)
        item = idx.get(key)
        g = groups.setdefault(key, {
            'media_type': w.media_type,
            'tmdb_id': w.tmdb_id,
            # Nicht mehr in der Mediathek → gespeicherter Titel der Markierung
            'title': item['title'] if item else (w.title or f"TMDB #{w.tmdb_id}"),
            'poster': item['poster'] if item else w.poster,
            'year': item.get('year') if item else None,
            'size': (item.get('size') or 0) if item else 0,
            'in_library': item is not None,
            'users': [],
        })
        if not item and w.title and g['title'].startswith('TMDB #'):
            g['title'], g['poster'] = w.title, w.poster
        # Eine Zeile pro Benutzer, Staffeln gesammelt (0 = ganzer Titel)
        eintrag = next((x for x in g['users'] if x['name'] == u.username), None)
        if not eintrag:
            eintrag = {'name': u.username, 'date': w.created_at, 'seasons': set(), 'all': False}
            g['users'].append(eintrag)
        if (w.season or 0) == 0:
            eintrag['all'] = True
        else:
            eintrag['seasons'].add(w.season)
        if w.created_at and (not eintrag['date'] or w.created_at > eintrag['date']):
            eintrag['date'] = w.created_at

    for g in groups.values():
        for x in g['users']:
            x['seasons_str'] = '' if x['all'] else ', '.join(f"S{n}" for n in sorted(x['seasons']))
    grouped = sorted(groups.values(), key=lambda g: len(g['users']), reverse=True)
    total_marks = len(rows)

    # Belegter Speicher aller gesehenen Titel = potenzieller Gewinn bei Entfernung
    total_size = sum(g['size'] for g in grouped)
    total_size_str = _fmt_size(total_size) if total_size else None
    for g in grouped:
        g['size_str'] = _fmt_size(g['size']) if g['size'] else None

    overseerr_setting = Setting.query.filter_by(key='overseerr_url').first()
    overseerr_url = overseerr_setting.value.rstrip('/') if overseerr_setting and overseerr_setting.value else "#"
    return render_template('gesehen.html', groups=grouped,
                           total_marks=total_marks, total_size=total_size_str,
                           overseerr_url=overseerr_url)


@main.route('/datenbank/watched', methods=['POST'])
@login_required
def toggle_watched():
    """Gesehen-Markierung umschalten. Ohne `season` (oder 0) gilt der ganze Titel;
    mit `season` nur diese Staffel. `seasons` = alle vorhandenen Staffeln der Serie
    (vom Client), damit beim Abwählen einer Staffel aus einer Ganz-Markierung die
    übrigen Staffeln einzeln stehen bleiben."""
    data = request.get_json(silent=True) or {}
    media_type = data.get('media_type')
    try:
        tmdb_id = int(data.get('tmdb_id'))
        season = int(data.get('season') or 0)
        verfuegbar = sorted({int(x) for x in (data.get('seasons') or []) if int(x) > 0})
    except (TypeError, ValueError):
        return jsonify({"error": "ungültige Angaben"}), 400
    if media_type not in ('movie', 'tv'):
        return jsonify({"error": "ungültiger media_type"}), 400
    if season and media_type != 'tv':
        return jsonify({"error": "Staffeln gibt es nur bei Serien"}), 400

    titel, poster = _titel_aus_cache(media_type, tmdb_id)
    titel_db = None if titel.startswith('TMDB #') else titel
    rows = Watched.query.filter_by(user_id=current_user.id, media_type=media_type, tmdb_id=tmdb_id).all()
    ganz = next((r for r in rows if (r.season or 0) == 0), None)
    einzel = {r.season: r for r in rows if (r.season or 0) > 0}

    def _neu(se):
        return Watched(user_id=current_user.id, media_type=media_type, tmdb_id=tmdb_id,
                       title=titel_db, poster=poster, season=se)

    if season == 0:
        if ganz:
            # ganzer Titel wieder ungesehen: alles weg
            for r in rows:
                db.session.delete(r)
            db.session.commit()
            record_event('unwatched', f"{current_user.username} hat «{titel}» wieder als ungesehen markiert",
                         user=current_user.username,
                         data={'media_type': media_type, 'tmdb_id': tmdb_id, 'title': titel, 'poster': poster})
            return jsonify({"watched": False, "all": False, "seasons": []})
        # ganzer Titel gesehen: Einzelstaffeln zusammenfassen
        for r in einzel.values():
            db.session.delete(r)
        db.session.add(_neu(0))
        db.session.commit()
        record_event('watched', f"{current_user.username} hat «{titel}» als gesehen markiert",
                     user=current_user.username,
                     data={'media_type': media_type, 'tmdb_id': tmdb_id, 'title': titel, 'poster': poster})
        return jsonify({"watched": True, "all": True, "seasons": verfuegbar})

    # Einzelne Staffel
    if ganz:
        # Ganz-Markierung in Einzelstaffeln auflösen, dann diese Staffel abwählen
        db.session.delete(ganz)
        for se in verfuegbar:
            if se != season and se not in einzel:
                db.session.add(_neu(se))
        for se, r in einzel.items():
            if se == season:
                db.session.delete(r)
        jetzt_gesehen = False
    elif season in einzel:
        db.session.delete(einzel[season])
        jetzt_gesehen = False
    else:
        db.session.add(_neu(season))
        jetzt_gesehen = True
    db.session.commit()
    markiert = sorted({(r.season or 0) for r in Watched.query.filter_by(
        user_id=current_user.id, media_type=media_type, tmdb_id=tmdb_id).all()} - {0})
    alle = bool(verfuegbar) and set(verfuegbar) <= set(markiert)
    daten = {'media_type': media_type, 'tmdb_id': tmdb_id, 'title': titel, 'poster': poster,
             'season': season, 'seasons': markiert}
    if jetzt_gesehen:
        record_event('watched', f"{current_user.username} hat «{titel}» Staffel {season} als gesehen markiert",
                     user=current_user.username, data=daten)
    else:
        record_event('unwatched', f"{current_user.username} hat «{titel}» Staffel {season} wieder als ungesehen markiert",
                     user=current_user.username, data=daten)
    return jsonify({"watched": alle, "all": alle, "seasons": markiert})


def _titel_aus_cache(media_type, tmdb_id):
    """Titel und Poster aus der Mediathek (10-Min-Cache); ohne Treffer nur die TMDB-Nummer."""
    lib = _library_cache.get('data') or {}
    for it in (lib.get('movies' if media_type == 'movie' else 'series') or []):
        if it.get('tmdb_id') == tmdb_id:
            return it.get('title') or f"TMDB #{tmdb_id}", it.get('poster')
    return f"TMDB #{tmdb_id}", None


@main.route('/spin')
@login_required
@admin_required
def manual_spin():
    # Wir holen die echte App, um den Kontext weiterzugeben
    app = current_app._get_current_object()
    
    def background_task():
        # Kontext im Thread öffnen, damit DB-Zugriffe klappen
        with app.app_context():
            rotate_movies()
            
    # Thread starten
    thread = threading.Thread(target=background_task)
    thread.start()
    
    logging.info(f"ADMIN AKTION: Manuelle Rotation durch '{current_user.username}' im Hintergrund gestartet.")
    flash("Filmrotation wurde im Hintergrund gestartet! Das kann 1-2 Minuten dauern. Bitte prüfe das Protokoll.", "info")
    return redirect(url_for('main.index'))

# --- ADMIN-BEREICH ---

@main.route('/settings', methods=['GET', 'POST'])
@login_required
@admin_required
def settings():
    form = SettingsForm()
    
    graylist_items = Graylist.query.order_by(Graylist.rotated_on.desc()).all()
    blacklist_items = Blacklist.query.order_by(Blacklist.added_on.desc()).all()
    log_items = LogEntry.query.order_by(LogEntry.timestamp.desc()).limit(200).all()

    if form.validate_on_submit():
        logging.info(f"Einstellungen werden von '{current_user.username}' aktualisiert...")
        changes_count = 0
        for key, value in form.data.items():
            if key not in ['csrf_token', 'submit']:
                setting = Setting.query.filter_by(key=key).first()
                if not setting:
                    setting = Setting(key=key)
                    db.session.add(setting)
                
                if setting.value != str(value):
                    setting.value = str(value)
                    changes_count += 1
                    
        db.session.commit()
        if changes_count > 0:
            logging.info(f"Einstellungen gespeichert. {changes_count} Werte wurden geändert.")
        else:
            logging.info("Einstellungen gespeichert (keine Änderungen).")
            
        flash("Einstellungen erfolgreich gespeichert.", "success")
        return redirect(url_for('main.settings'))
    
    else:
        for setting in Setting.query.all():
            if hasattr(form, setting.key):
                if setting.key == 'quality_profile_id':
                    try:
                        getattr(form, setting.key).data = int(setting.value)
                    except (ValueError, TypeError): pass
                else:
                    getattr(form, setting.key).data = setting.value
        
        if current_user.plex_token:
            form.plex_token.data = current_user.plex_token

    return render_template('settings.html', form=form, graylist=graylist_items, blacklist=blacklist_items, logs=log_items)

@main.route('/users')
@login_required
@admin_required
def user_list():
    users = User.query.all()
    return render_template('users.html', users=users)

@main.route('/users/toggle_admin/<int:user_id>')
@login_required
@admin_required
def toggle_admin(user_id):
    if current_user.id == user_id and User.query.filter_by(is_admin=True).count() == 1:
        logging.warning(f"Admin '{current_user.username}' versuchte, sich selbst die Rechte zu entziehen (verweigert).")
        flash("Du kannst dem letzten Admin nicht die Rechte entziehen.", "danger")
        return redirect(url_for('main.user_list'))
        
    user = User.query.get_or_404(user_id)
    user.is_admin = not user.is_admin
    db.session.commit()
    
    status = "ADMIN" if user.is_admin else "USER"
    logging.info(f"Rechteverwaltung: '{current_user.username}' hat '{user.username}' auf Status {status} gesetzt.")
    
    flash(f"Admin-Status für {user.username} wurde geändert.", "success")
    return redirect(url_for('main.user_list'))

# --- API-Endpunkte für Frontend ---

@main.route('/scan_plex', methods=['POST'])
@login_required
@admin_required
def scan_plex():
    logging.info(f"Scan: Plex-Server Suche gestartet durch '{current_user.username}'.")
    data = request.get_json()
    plex_token = data.get('token')
    if not plex_token:
         logging.error("Scan: Kein Plex Token übermittelt.")
         return jsonify({"error": "Kein Plex Token übermittelt."}), 400
    
    servers = get_plex_servers(plex_token)
    
    if servers:
        logging.info(f"Scan: {len(servers)} Plex-Server gefunden.")
    else:
        logging.warning("Scan: Keine Plex-Server gefunden.")
        
    return jsonify(servers)

@main.route('/test_plex', methods=['POST'])
@login_required
@admin_required
def test_plex():
    data = request.get_json()
    url = data.get('url')
    token = data.get('token')
    
    logging.info(f"Verbindungstest: Teste Plex Server '{url}'...")
    
    if not url or not token:
        logging.error("Verbindungstest: URL oder Token fehlen.")
        return jsonify({"success": False, "message": "URL und Token werden benötigt."})
    try:
        response = requests.get(url, headers={'X-Plex-Token': token, 'Accept': 'application/json'}, timeout=5)
        response.raise_for_status()
        server_info = response.json().get('MediaContainer', {})
        server_name = server_info.get('friendlyName', 'Unbekannter Server')
        
        logging.info(f"Verbindungstest: Erfolgreich verbunden mit '{server_name}'.")
        return jsonify({"success": True, "message": f"Erfolgreich mit '{server_name}' verbunden!"})
    except requests.RequestException as e:
        logging.error(f"Verbindungstest: Fehlgeschlagen. {str(e)}")
        return jsonify({"success": False, "message": f"Verbindung fehlgeschlagen: {e}"})

# --- LISTEN VERWALTUNG API ---

@main.route('/api/search_tmdb', methods=['GET'])
@login_required
@admin_required
def search_tmdb():
    query = request.args.get('q')
    if not query: return jsonify([])
    
    tmdb_key_setting = Setting.query.filter_by(key='tmdb_api_key').first()
    if not tmdb_key_setting:
        logging.error("Suche: Kein TMDB API Key konfiguriert.")
        return jsonify([])

    tmdb = TMDb()
    tmdb.api_key = tmdb_key_setting.value
    tmdb.language = 'de'
    movie_api = Movie()
    
    try:
        results = movie_api.search(query)
        data = []
        for m in results:
            year = "N/A"
            if hasattr(m, 'release_date') and m.release_date:
                year = m.release_date.split('-')[0]
            data.append({'id': m.id, 'title': m.title, 'year': year, 'poster_path': m.poster_path})
        return jsonify(data)
    except Exception as e:
        logging.error(f"Suche: TMDB Fehler: {e}")
        return jsonify([])

@main.route('/list/add/<list_type>', methods=['POST'])
@login_required
@admin_required
def add_to_list(list_type):
    tmdb_id = request.form.get('tmdb_id')
    title = request.form.get('title')
    poster_path = request.form.get('poster_path')
    
    if list_type == 'graylist':
        if not Graylist.query.get(tmdb_id):
            item = Graylist(tmdb_id=tmdb_id, title=title, poster_path=poster_path)
            db.session.add(item)
            logging.info(f"Liste: Film '{title}' manuell zur Graylist hinzugefügt.")
            flash(f"'{title}' zur Graylist hinzugefügt.", "success")
    elif list_type == 'blacklist':
        if not Blacklist.query.get(tmdb_id):
            item = Blacklist(tmdb_id=tmdb_id, title=title, poster_path=poster_path)
            db.session.add(item)
            logging.info(f"Liste: Film '{title}' zur Blacklist hinzugefügt. Er wird nie wieder ausgewählt.")
            flash(f"'{title}' zur Blacklist hinzugefügt.", "success")
            
    db.session.commit()
    return redirect(url_for('main.settings', _anchor='pills-lists'))

@main.route('/list/remove/<list_type>/<int:tmdb_id>')
@login_required
@admin_required
def remove_from_list(list_type, tmdb_id):
    if list_type == 'graylist':
        item = Graylist.query.get(tmdb_id)
        if item:
            db.session.delete(item)
            logging.info(f"Liste: Film '{item.title}' aus der Graylist entfernt.")
            flash(f"'{item.title}' aus der Graylist entfernt.", "info")
    elif list_type == 'blacklist':
        item = Blacklist.query.get(tmdb_id)
        if item:
            db.session.delete(item)
            logging.info(f"Liste: Film '{item.title}' aus der Blacklist entfernt (wieder verfügbar).")
            flash(f"'{item.title}' aus der Blacklist entfernt.", "info")
            
    db.session.commit()
    return redirect(url_for('main.settings', _anchor='pills-lists'))

@main.route('/api/logs')
@login_required
@admin_required
def get_logs():
    # Hole die neuesten 100 Logs
    logs = LogEntry.query.order_by(LogEntry.timestamp.desc()).limit(100).all()
    log_data = []
    for log in logs:
        log_data.append({
            'timestamp': log.timestamp.strftime('%d.%m.%Y %H:%M:%S'),
            'level': log.level,
            'message': log.message
        })
    return jsonify(log_data)

# ======================================================================
# 📼 VIDEOTHEKAR — Fälle ansehen, Zuordnungen korrigieren
# ======================================================================

@main.route('/videothekar')
@login_required
@admin_required
def videothekar():
    offen = VideothekarFall.query.filter_by(status='offen').order_by(VideothekarFall.created_at.desc()).all()
    historie = VideothekarFall.query.filter(VideothekarFall.status != 'offen').order_by(VideothekarFall.resolved_at.desc()).limit(20).all()
    return render_template('videothekar.html', offen=offen, historie=historie)


@main.route('/videothekar/scan', methods=['POST'])
@login_required
@admin_required
def videothekar_scan_jetzt():
    from .logic import videothekar_scan
    try:
        videothekar_scan()
        flash("Videothekar-Rundgang ausgeführt.", "success")
    except Exception as e:
        logging.error(f"Videothekar-Scan Fehler: {e}")
        flash("Videothekar-Scan fehlgeschlagen — siehe Protokoll.", "danger")
    return redirect(url_for('main.videothekar'))


@main.route('/videothekar/serien-suche')
@login_required
@admin_required
def videothekar_serien_suche():
    """Serien-Suche für die Fall-Zuordnung: fragt Sonarr (/series/lookup, TVDB) ab.
    Treffer mit sonarr_id existieren bereits in Sonarr, die anderen werden beim Zuordnen angelegt."""
    from .logic import sonarr_api_call
    q = (request.args.get('q') or '').strip()
    if len(q) < 2:
        return jsonify([])
    settings = {s.key: s.value for s in Setting.query.all()}
    URL, KEY = settings.get('sonarr_url'), settings.get('sonarr_api_key')
    if not URL or not KEY:
        return jsonify({'error': 'Sonarr nicht konfiguriert'}), 503
    treffer = sonarr_api_call('GET', '/series/lookup', KEY, URL, params={'term': q}) or []
    out = []
    for t in treffer[:8]:
        out.append({'sonarr_id': t.get('id') or 0, 'tvdb_id': t.get('tvdbId'),
                    'title': t.get('title'), 'year': t.get('year'),
                    'network': t.get('network'), 'status': t.get('status'),
                    'poster': t.get('remotePoster'),
                    'in_sonarr': bool(t.get('id'))})
    return jsonify(out)


@main.route('/videothekar/resolve/<int:fall_id>', methods=['POST'])
@login_required
@admin_required
def videothekar_resolve(fall_id):
    from datetime import datetime
    from .logic import radarr_api_call
    fall = VideothekarFall.query.get_or_404(fall_id)
    aktion = request.form.get('aktion')
    settings = {s.key: s.value for s in Setting.query.all()}
    RADARR_URL = settings.get('radarr_url')
    KEY = settings.get('radarr_api_key')

    if (fall.medium or 'film') == 'serie':
        return _videothekar_resolve_serie(fall, aktion, settings)

    if aktion == 'zuordnen':
        try:
            tmdb_id = int(request.form.get('tmdb_id') or fall.suggested_tmdb_id or 0)
        except (ValueError, TypeError):
            tmdb_id = 0
        if not tmdb_id:
            flash("Kein Zielfilm angegeben.", "danger")
            return redirect(url_for('main.videothekar'))

        # Zielfilm in Radarr sicherstellen (anlegen, falls er fehlt)
        vorhandene = radarr_api_call('GET', '/movie', KEY, RADARR_URL, params={'tmdbId': tmdb_id}) or []
        if vorhandene:
            ziel = vorhandene[0]
        else:
            roots = radarr_api_call('GET', '/rootfolder', KEY, RADARR_URL) or []
            bb = (settings.get('blockbuster_path') or '').rstrip('/')
            root = next((r['path'] for r in roots if r['path'].rstrip('/') != bb),
                        roots[0]['path'] if roots else None)
            ziel = radarr_api_call('GET', '/movie/lookup/tmdb', KEY, RADARR_URL, params={'tmdbId': tmdb_id})
            if ziel:
                ziel.update({'qualityProfileId': int(settings.get('quality_profile_id', 7)),
                             'rootFolderPath': root, 'monitored': True,
                             'minimumAvailability': 'released',
                             'addOptions': {'searchForMovie': False}})
                ziel = radarr_api_call('POST', '/movie', KEY, RADARR_URL, json_data=ziel)
        if not ziel or not ziel.get('id'):
            flash("Film konnte in Radarr nicht angelegt werden.", "danger")
            return redirect(url_for('main.videothekar'))

        items = radarr_api_call('GET', '/manualimport', KEY, RADARR_URL,
                                params={'downloadId': fall.download_id, 'filterExistingFiles': 'false'}) or []
        files = []
        for i in items:
            rel = (i.get('relativePath') or '')
            if 'sample' in rel.lower() or (i.get('size') or 0) < 3e8:
                continue
            files.append({'path': i['path'], 'movieId': ziel['id'], 'quality': i['quality'],
                          'languages': i.get('languages') or [{'id': 4, 'name': 'German'}],
                          'downloadId': fall.download_id})
        if not files:
            flash("Keine importierbare Videodatei im Download gefunden.", "warning")
            return redirect(url_for('main.videothekar'))
        radarr_api_call('POST', '/command', KEY, RADARR_URL,
                        json_data={'name': 'ManualImport', 'files': files, 'importMode': 'move'})
        fall.status = 'erledigt'
        logging.info(f"📼 Videothekar: '{fall.release_title[:60]}' von '{current_user.username}' zu '{ziel.get('title')}' zugeordnet.")
        flash(f"Import gestartet → {ziel.get('title')} ({ziel.get('year')})", "success")

    elif aktion == 'verwerfen':
        queue = radarr_api_call('GET', '/queue', KEY, RADARR_URL,
                                params={'pageSize': 200, 'includeUnknownMovieItems': 'true'}) or {}
        for r in queue.get('records', []):
            if r.get('downloadId') == fall.download_id:
                radarr_api_call('DELETE', f"/queue/{r['id']}", KEY, RADARR_URL,
                                params={'removeFromClient': 'true', 'blocklist': 'true', 'skipRedownload': 'false'})
        fall.status = 'verworfen'
        logging.info(f"📼 Videothekar: '{fall.release_title[:60]}' verworfen + blockgelistet ({current_user.username}).")
        flash("Release verworfen, blockgelistet und Ersatz-Suche angestossen.", "info")
    else:
        flash("Unbekannte Aktion.", "danger")
        return redirect(url_for('main.videothekar'))

    fall.resolved_at = datetime.utcnow()
    db.session.commit()
    return redirect(url_for('main.videothekar'))


def _vt_serie_anlegen(tvdb_id, api_key, url_base, settings):
    """Legt eine Serie per TVDB-ID in Sonarr an (Rootfolder + Qualitätsprofil wie die vorhandenen Serien,
    keine automatische Suche, Staffelordner an). Gibt das Sonarr-Serienobjekt zurück oder None."""
    from .logic import sonarr_api_call
    lookup = sonarr_api_call('GET', '/series/lookup', api_key, url_base, params={'term': f'tvdb:{tvdb_id}'}) or []
    ziel = next((t for t in lookup if t.get('tvdbId') == tvdb_id), None)
    if not ziel:
        return None
    roots = sonarr_api_call('GET', '/rootfolder', api_key, url_base) or []
    if not roots:
        logging.error("📼 Videothekar: Sonarr hat keinen Rootfolder – Serie kann nicht angelegt werden.")
        return None
    profil = int(settings.get('quality_profile_id') or 0)
    profile = sonarr_api_call('GET', '/qualityprofile', api_key, url_base) or []
    if not any(p.get('id') == profil for p in profile):
        profil = profile[0]['id'] if profile else profil
    ziel.update({'qualityProfileId': profil, 'rootFolderPath': roots[0]['path'],
                 'monitored': True, 'seasonFolder': True,
                 'addOptions': {'searchForMissingEpisodes': False, 'searchForCutoffUnmetEpisodes': False}})
    ziel.pop('id', None)
    neu = sonarr_api_call('POST', '/series', api_key, url_base, json_data=ziel)
    if neu and neu.get('id'):
        logging.info(f"📼 Videothekar: Serie '{neu.get('title')}' ({neu.get('year')}) in Sonarr angelegt (ID {neu['id']}).")
    return neu


def _videothekar_resolve_serie(fall, aktion, settings):
    """Serien-Fall: Zuordnen importiert den Download in eine bestehende Sonarr-Serie, Verwerfen blocklistet."""
    from datetime import datetime
    from .logic import sonarr_api_call, _vt_sonarr_kandidaten, _vt_episoden_text
    URL, KEY = settings.get('sonarr_url'), settings.get('sonarr_api_key')
    if not URL or not KEY:
        flash("Sonarr ist nicht konfiguriert.", "danger")
        return redirect(url_for('main.videothekar'))

    if aktion == 'zuordnen':
        def _int(v):
            try:
                return int(v or 0)
            except (ValueError, TypeError):
                return 0
        series_id = _int(request.form.get('series_id'))
        tvdb_id = _int(request.form.get('tvdb_id'))
        if not series_id and not tvdb_id:
            series_id = _int(fall.sonarr_series_id)
        if not series_id and not tvdb_id:
            flash("Keine Zielserie gewählt. Bitte über die Suche eine Serie auswählen.", "danger")
            return redirect(url_for('main.videothekar'))

        series = None
        if series_id:
            series = sonarr_api_call('GET', f"/series/{series_id}", KEY, URL)
        elif tvdb_id:
            # Gibt es die Serie schon in Sonarr (per TVDB-ID)? Sonst anlegen.
            series = next((x for x in (sonarr_api_call('GET', '/series', KEY, URL, params={'tvdbId': tvdb_id}) or [])
                           if x.get('tvdbId') == tvdb_id), None)
            if not series:
                series = _vt_serie_anlegen(tvdb_id, KEY, URL, settings)
                if series:
                    flash(f"Serie „{series.get('title')}“ neu in Sonarr angelegt.", "info")
        if not series or not series.get('id'):
            flash("Serie konnte in Sonarr nicht gefunden oder angelegt werden.", "danger")
            return redirect(url_for('main.videothekar'))
        files, grund = _vt_sonarr_kandidaten(fall.download_id, KEY, URL)
        if grund == 'keine-datei':
            flash("Keine importierbare Videodatei im Download gefunden.", "warning")
            return redirect(url_for('main.videothekar'))
        if grund == 'episode-unklar':
            flash("Sonarr erkennt für mindestens eine Datei keine Folge. Bitte in Sonarr → Aktivität → Manueller Import zuordnen.", "warning")
            return redirect(url_for('main.videothekar'))
        payload = [{'path': f['path'], 'seriesId': series['id'],
                    'episodeIds': [e['id'] for e in f['episodes']],
                    'quality': f['quality'],
                    'languages': f.get('languages') or [{'id': 4, 'name': 'German'}],
                    'releaseGroup': f.get('releaseGroup'),
                    'downloadId': fall.download_id} for f in files]
        sonarr_api_call('POST', '/command', KEY, URL,
                        json_data={'name': 'ManualImport', 'files': payload, 'importMode': 'move'})
        fall.status = 'erledigt'
        fall.episoden = _vt_episoden_text(files)
        logging.info(f"📼 Videothekar: '{fall.release_title[:60]}' von '{current_user.username}' zu Serie '{series.get('title')}' {fall.episoden} zugeordnet.")
        flash(f"Import gestartet → {series.get('title')} ({series.get('year')}) {fall.episoden or ''}", "success")

    elif aktion == 'verwerfen':
        queue = sonarr_api_call('GET', '/queue', KEY, URL,
                                params={'pageSize': 200, 'includeUnknownSeriesItems': 'true'}) or {}
        for r in queue.get('records', []):
            if r.get('downloadId') == fall.download_id:
                sonarr_api_call('DELETE', f"/queue/{r['id']}", KEY, URL,
                                params={'removeFromClient': 'true', 'blocklist': 'true', 'skipRedownload': 'false'})
        fall.status = 'verworfen'
        logging.info(f"📼 Videothekar: Serien-Release '{fall.release_title[:60]}' verworfen + blockgelistet ({current_user.username}).")
        flash("Release verworfen, blockgelistet und Ersatz-Suche angestossen.", "info")
    else:
        flash("Unbekannte Aktion.", "danger")
        return redirect(url_for('main.videothekar'))

    fall.resolved_at = datetime.utcnow()
    db.session.commit()
    return redirect(url_for('main.videothekar'))
