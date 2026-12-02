# --- Datei: __init__.py ---

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from flask_migrate import Migrate
from apscheduler.schedulers.background import BackgroundScheduler
import os
from datetime import datetime, timedelta
import logging
from logging import Handler

scheduler = BackgroundScheduler(daemon=True)

# Logging Grundkonfiguration
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

db = SQLAlchemy()
migrate = Migrate()
login_manager = LoginManager()
login_manager.login_view = 'main.login'
login_manager.login_message = "Bitte melde dich an, um diese Seite zu sehen."
login_manager.login_message_category = "warning"
login_manager.session_protection = "basic"

# --- EIGENER LOG HANDLER FÜR DIE DATENBANK ---
class SQLAlchemyHandler(Handler):
    """Schreibt Logs direkt in die SQLite Datenbank"""
    def emit(self, record):
        from .models import LogEntry
        # Wir brauchen einen App-Kontext, um in die DB zu schreiben
        # Da der Logger global ist, müssen wir sicherstellen, dass wir nicht abstürzen
        try:
            # Nur schreiben, wenn wir im Flask-Kontext sind
            # (Verhindert Fehler beim Starten)
            log_entry = LogEntry(
                level=record.levelname,
                message=self.format(record)
            )
            # Wir nutzen eine separate Session oder die aktuelle, 
            # aber hier greifen wir direkt auf das db-Objekt zu.
            # Um "Working outside of application context" zu vermeiden:
            if db.session:
                db.session.add(log_entry)
                db.session.commit()
                
                # Aufräumen: Behalte nur die letzten 500 Einträge, damit DB klein bleibt
                # (Einfacher Check: Wenn ID > 500, lösche alte)
                # Das machen wir hier nicht bei jedem Schreibvorgang wegen Performance,
                # sondern vertrauen auf manuelle Bereinigung oder Rotation.
        except Exception:
            pass # Wenn Logging fehlschlägt, darf die App nicht crashen

def _ergaenze_fehlende_spalten():
    """create_all() legt nur fehlende Tabellen an, keine neuen Spalten. Hier werden Spalten,
    die im Modell stehen, aber in der SQLite-Datei fehlen, per ALTER TABLE ergänzt
    (nur additiv, kein Flask-Migrate nötig)."""
    from sqlalchemy import inspect, text
    insp = inspect(db.engine)
    for table in db.metadata.sorted_tables:
        vorhanden = {c['name'] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in vorhanden:
                continue
            typ = col.type.compile(db.engine.dialect)
            db.session.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{col.name}" {typ}'))
            logging.info(f"Datenbank: Spalte {table.name}.{col.name} ({typ}) ergänzt.")
    db.session.commit()


def _migriere_watched_staffeln():
    """Einmalig (2026-12-02): Tabelle `watched` bekommt die Spalte `season` und eine neue
    Eindeutigkeits-Regel (user, media_type, tmdb_id, season). SQLite kann Constraints nicht
    ändern, darum Tabelle neu anlegen und Daten übernehmen (season = 0 = ganzer Titel)."""
    from sqlalchemy import inspect, text
    from .models import Watched
    insp = inspect(db.engine)
    if 'watched' not in insp.get_table_names():
        return
    if 'season' in {c['name'] for c in insp.get_columns('watched')}:
        return
    logging.info("Datenbank: baue Tabelle watched um (Staffel-Markierungen)…")
    with db.engine.begin() as conn:
        conn.execute(text('ALTER TABLE watched RENAME TO watched_alt'))
        Watched.__table__.create(conn)
        conn.execute(text('INSERT INTO watched (id, user_id, media_type, tmdb_id, title, poster, created_at, season) '
                          'SELECT id, user_id, media_type, tmdb_id, title, poster, created_at, 0 FROM watched_alt'))
        conn.execute(text('DROP TABLE watched_alt'))
    logging.info("Datenbank: Tabelle watched umgebaut.")


def create_app():
    app = Flask(__name__)
    
    config_dir = '/config'
    if not os.path.exists(config_dir):
        os.makedirs(config_dir)
    
    # Kein Fallback: ohne SECRET_KEY aus der Umgebung (/opt/busteerr/.env, per --env-file geladen)
    # darf die App nicht starten, sonst liefe sie mit einem öffentlich bekannten Schlüssel
    secret_key = os.environ.get('SECRET_KEY')
    if not secret_key or len(secret_key) < 16:
        raise RuntimeError('SECRET_KEY fehlt oder ist zu kurz (min. 16 Zeichen). '
                           'In /opt/busteerr/.env setzen und den Container mit --env-file starten.')
    app.config['SECRET_KEY'] = secret_key
    
    db_path = f'sqlite:///{os.path.join(config_dir, "busteerr.db")}'
    app.config['SQLALCHEMY_DATABASE_URI'] = db_path
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
    app.config['SESSION_COOKIE_SECURE'] = False 
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)

    from .models import User
    @login_manager.user_loader
    def load_user(user_id):
        return User.query.get(int(user_id))

    from .routes import main as main_blueprint
    app.register_blueprint(main_blueprint)
    # Token-API für BoxIT (Ereignisse, Protokoll, Status, Aktionen) – siehe api.py
    from .api import api as api_blueprint
    app.register_blueprint(api_blueprint)

    # --- Anfrage-Wächter (seit 21.09.2026) ---
    # BoxIT sah am 20./21.09.2026 dreimal 3-4 Minuten keine Antwort von busteerr, ohne dass im Protokoll etwas
    # stand: Der Container lief, nur alle Gunicorn-Threads waren belegt. Damit das nächste Mal nachvollziehbar
    # ist, welche Anfrage hängt, merkt sich jeder Thread seine laufende Anfrage; ein Hintergrund-Thread meldet
    # Anfragen, die länger als 30 s laufen, und beim Abschluss wird alles über 10 s protokolliert.
    import threading
    import time as _zeit
    from flask import request as _anfrage
    laufend = {}
    sperre = threading.Lock()

    @app.before_request
    def _waechter_start():
        with sperre:
            laufend[threading.get_ident()] = (_anfrage.method, _anfrage.path, _zeit.monotonic(), _anfrage.remote_addr)

    @app.teardown_request
    def _waechter_ende(exc=None):
        with sperre:
            eintrag = laufend.pop(threading.get_ident(), None)
        if eintrag:
            dauer = _zeit.monotonic() - eintrag[2]
            if dauer > 10:
                logging.warning(f"Langsame Anfrage: {eintrag[0]} {eintrag[1]} dauerte {dauer:.0f} s (von {eintrag[3]})")

    def _waechter_lauf():
        gemeldet = set()
        while True:
            _zeit.sleep(15)
            jetzt = _zeit.monotonic()
            with sperre:
                kopie = dict(laufend)
            with app.app_context():  # der Datenbank-Logger braucht den App-Kontext
                for tid, (methode, pfad, start, ip) in kopie.items():
                    if jetzt - start > 30 and (tid, start) not in gemeldet:
                        gemeldet.add((tid, start))
                        logging.warning(f"Anfrage hängt seit {jetzt - start:.0f} s: {methode} {pfad} (von {ip}) – {len(kopie)} Anfragen offen")
            gemeldet = {k for k in gemeldet if k[0] in kopie and kopie[k[0]][2] == k[1]}

    threading.Thread(target=_waechter_lauf, daemon=True, name="anfrage-waechter").start()

    # Datenbank erstellen
    with app.app_context():
        db.create_all()
        _migriere_watched_staffeln()
        _ergaenze_fehlende_spalten()
        
        # --- LOGGER AKTIVIEREN ---
        # Wir fügen unseren Handler zur App hinzu
        db_handler = SQLAlchemyHandler()
        db_handler.setLevel(logging.INFO)
        # Formatierung: Nur die Nachricht, da Timestamp extra gespeichert wird
        db_handler.setFormatter(logging.Formatter('%(message)s'))
        app.logger.addHandler(db_handler)
        # Auch den Root-Logger patchen, damit Logs aus logic.py ankommen
        logging.getLogger().addHandler(db_handler)
        
        app.logger.info("System gestartet. Protokollierung in Datenbank aktiv.")

    # --- SCHEDULER: Automatische Rotation jeden Sonntag 23:00 ---
    if not scheduler.running:
        def scheduled_rotation():
            with app.app_context():
                from .logic import rotate_movies
                logging.info("⏰ AUTOMATISCHE ROTATION gestartet (Sonntag 23:00)")
                rotate_movies()

        scheduler.add_job(
            func=scheduled_rotation,
            trigger='cron',
            day_of_week='sun',
            hour=23,
            minute=0,
            timezone='Europe/Zurich',
            id='weekly_rotation',
            replace_existing=True
        )
        # --- 📼 VIDEOTHEKAR: prüft alle 30 Min hängende Radarr-Imports ---
        def scheduled_videothekar():
            with app.app_context():
                from .logic import videothekar_scan
                try:
                    videothekar_scan()
                except Exception as e:
                    logging.error(f"Videothekar-Scan Fehler: {e}")

        scheduler.add_job(
            func=scheduled_videothekar,
            trigger='interval',
            minutes=30,
            next_run_time=datetime.now() + timedelta(minutes=2),
            id='videothekar',
            replace_existing=True
        )

        # --- MEDIATHEK-CACHE: alle 10 Min im Hintergrund erneuern, Seite wartet nie auf Radarr ---
        def scheduled_library_refresh():
            with app.app_context():
                from .routes import refresh_library_cache
                try:
                    refresh_library_cache()
                except Exception as e:
                    logging.error(f"Mediathek-Cache Fehler: {e}")

        scheduler.add_job(
            func=scheduled_library_refresh,
            trigger='interval',
            minutes=10,
            next_run_time=datetime.now() + timedelta(seconds=20),
            id='library_refresh',
            replace_existing=True
        )

        scheduler.start()
        app.logger.info("Scheduler aktiv: Rotation So 23:00, Videothekar alle 30 Min, Mediathek-Cache alle 10 Min (Europe/Zurich)")

    return app