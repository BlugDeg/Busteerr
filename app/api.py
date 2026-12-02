# --- Datei: api.py ---
# Token-geschützte Schnittstelle für BoxIT (Bearer-Token aus Setting `boxit_api_token`).
# Bewusst getrennt vom Session-Login: BoxIT ist kein Plex-Benutzer.

import hmac
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Blueprint, current_app, jsonify, request

from . import db, scheduler
from .events import ApiEvent, record_event
from .models import ActiveMovie, Blacklist, Graylist, LogEntry, Setting, User, VideothekarFall, Watched

api = Blueprint('api', __name__, url_prefix='/api/v1')

_START = time.time()
PFLICHT_EINSTELLUNGEN = ('radarr_url', 'radarr_api_key', 'tmdb_api_key', 'blockbuster_path')


def _token():
    s = Setting.query.filter_by(key='boxit_api_token').first()
    return s.value if s and s.value else None


def token_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        soll = _token()
        if not soll:
            return jsonify({'error': 'API nicht eingerichtet (Setting boxit_api_token fehlt)'}), 503
        kopf = request.headers.get('Authorization', '')
        ist = kopf[7:] if kopf.startswith('Bearer ') else ''
        if not ist or not hmac.compare_digest(ist, soll):
            return jsonify({'error': 'ungültiges Token'}), 401
        return f(*args, **kwargs)
    return wrapper


def _ms_utc(dt):
    return int(dt.replace(tzinfo=timezone.utc).timestamp() * 1000) if dt else None


def _ms_lokal(dt):
    # LogEntry.timestamp ist naive Ortszeit (TZ des Containers)
    return int(dt.timestamp() * 1000) if dt else None


def _fall_dict(f):
    return {
        'id': f.id, 'created_at': _ms_utc(f.created_at), 'download_id': f.download_id,
        'release_title': f.release_title, 'grund': f.grund, 'status': f.status,
        'radarr_movie_id': f.radarr_movie_id, 'radarr_movie_title': f.radarr_movie_title,
        'suggested_tmdb_id': f.suggested_tmdb_id, 'suggested_title': f.suggested_title,
        'suggested_year': f.suggested_year, 'resolved_at': _ms_utc(f.resolved_at),
        'medium': f.medium or 'film', 'sonarr_series_id': f.sonarr_series_id, 'episoden': f.episoden,
    }


def _rotation_info():
    """Nächster Lauf aus dem Scheduler, letzter Lauf und ob gerade eine Rotation läuft (Start ohne Ende < 30 min)."""
    naechste = None
    try:
        job = scheduler.get_job('weekly_rotation')
        if job and job.next_run_time:
            naechste = int(job.next_run_time.timestamp() * 1000)
    except Exception:  # noqa: BLE001
        pass
    letzte = ApiEvent.query.filter(ApiEvent.kind.in_(('rotation.start', 'rotation.done', 'rotation.error'))).order_by(ApiEvent.id.desc()).first()
    laeuft = bool(letzte and letzte.kind == 'rotation.start' and letzte.ts > datetime.utcnow() - timedelta(minutes=30))
    fertig = ApiEvent.query.filter_by(kind='rotation.done').order_by(ApiEvent.id.desc()).first()
    letzte_ms = _ms_utc(fertig.ts) if fertig else None
    if letzte_ms is None:
        g = Graylist.query.order_by(Graylist.rotated_on.desc()).first()
        letzte_ms = _ms_utc(g.rotated_on) if g else None
    return {'next': naechste, 'last': letzte_ms, 'running': laeuft}


@api.route('/status')
@token_required
def status():
    einstellungen = {s.key: s.value for s in Setting.query.all()}
    fehlt = [k for k in PFLICHT_EINSTELLUNGEN if not einstellungen.get(k)]
    filme = ActiveMovie.query.order_by(ActiveMovie.title).all()
    offen = VideothekarFall.query.filter_by(status='offen').order_by(VideothekarFall.created_at.desc()).all()
    letzter_fehler = LogEntry.query.filter_by(level='ERROR').order_by(LogEntry.id.desc()).first()
    return jsonify({
        'app': 'busteerr',
        'uptime': int(time.time() - _START),
        'movies': [{'tmdb_id': m.tmdb_id, 'radarr_id': m.radarr_id, 'title': m.title, 'status': m.status, 'poster_path': m.poster_path} for m in filme],
        'counts': {
            'active': len(filme),
            'temp': sum(1 for m in filme if m.status == 'TEMP'),
            'owned': sum(1 for m in filme if m.status == 'OWNED'),
            'graylist': Graylist.query.count(),
            'blacklist': Blacklist.query.count(),
            'users': User.query.count(),
            'admins': User.query.filter_by(is_admin=True).count(),
            'watched': Watched.query.count(),
            'open_cases': len(offen),
        },
        'rotation': _rotation_info(),
        'videothekar': {'open': len(offen), 'cases': [_fall_dict(f) for f in offen]},
        'settings_ok': not fehlt,
        'settings_missing': fehlt,
        'last_error': {'ts': _ms_lokal(letzter_fehler.timestamp), 'message': letzter_fehler.message} if letzter_fehler else None,
        'latest_event_id': (db.session.query(db.func.max(ApiEvent.id)).scalar() or 0),
        'latest_log_id': (db.session.query(db.func.max(LogEntry.id)).scalar() or 0),
    })


@api.route('/events')
@token_required
def events():
    """Ereignisse mit id > after, aufsteigend. Ohne `after` die letzten `limit`."""
    after = request.args.get('after', type=int)
    limit = min(max(request.args.get('limit', 100, type=int), 1), 500)
    q = ApiEvent.query
    if after is not None:
        rows = q.filter(ApiEvent.id > after).order_by(ApiEvent.id.asc()).limit(limit).all()
    else:
        rows = list(reversed(q.order_by(ApiEvent.id.desc()).limit(limit).all()))
    return jsonify({'events': [e.to_dict() for e in rows], 'latest_id': (db.session.query(db.func.max(ApiEvent.id)).scalar() or 0)})


@api.route('/logs')
@token_required
def logs():
    """Protokollzeilen mit id > after, aufsteigend. Ohne `after` die letzten `limit`."""
    after = request.args.get('after', type=int)
    limit = min(max(request.args.get('limit', 200, type=int), 1), 1000)
    level = request.args.get('level')
    q = LogEntry.query
    if level:
        q = q.filter(LogEntry.level.in_([l.strip().upper() for l in level.split(',')]))
    if after is not None:
        rows = q.filter(LogEntry.id > after).order_by(LogEntry.id.asc()).limit(limit).all()
    else:
        rows = list(reversed(q.order_by(LogEntry.id.desc()).limit(limit).all()))
    return jsonify({
        'logs': [{'id': l.id, 'ts': _ms_lokal(l.timestamp), 'level': l.level, 'message': l.message} for l in rows],
        'latest_id': (db.session.query(db.func.max(LogEntry.id)).scalar() or 0),
    })


@api.route('/videothekar')
@token_required
def videothekar():
    offen = VideothekarFall.query.filter_by(status='offen').order_by(VideothekarFall.created_at.desc()).all()
    historie = VideothekarFall.query.filter(VideothekarFall.status != 'offen').order_by(VideothekarFall.resolved_at.desc()).limit(20).all()
    return jsonify({'open': [_fall_dict(f) for f in offen], 'history': [_fall_dict(f) for f in historie]})


@api.route('/spin', methods=['POST'])
@token_required
def spin():
    """Rotation im Hintergrund starten – wie der Admin-Knopf, aber ohne Session."""
    if _rotation_info()['running']:
        return jsonify({'error': 'Eine Rotation läuft bereits'}), 409
    from .logic import rotate_movies
    app = current_app._get_current_object()

    def hintergrund():
        with app.app_context():
            try:
                rotate_movies()
            except Exception as e:  # noqa: BLE001
                logging.error(f"Rotation (über API) abgebrochen: {e}")
                record_event('rotation.error', f'Rotation abgebrochen: {e}')

    threading.Thread(target=hintergrund, daemon=True).start()
    logging.info("API: Manuelle Rotation über BoxIT gestartet.")
    return jsonify({'ok': True, 'message': 'Rotation gestartet'}), 202


@api.route('/videothekar/scan', methods=['POST'])
@token_required
def videothekar_scan():
    from .logic import videothekar_scan as scan
    app = current_app._get_current_object()

    def hintergrund():
        with app.app_context():
            try:
                scan()
            except Exception as e:  # noqa: BLE001
                logging.error(f"Videothekar-Scan (über API) fehlgeschlagen: {e}")

    threading.Thread(target=hintergrund, daemon=True).start()
    logging.info("API: Videothekar-Rundgang über BoxIT angestossen.")
    return jsonify({'ok': True, 'message': 'Videothekar prüft jetzt'}), 202
