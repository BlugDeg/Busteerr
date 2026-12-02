from flask_login import UserMixin
from . import db
from datetime import datetime

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(100), unique=True, nullable=False)
    plex_user_id = db.Column(db.String(100), unique=True)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    plex_token = db.Column(db.String(255), nullable=True)

    def __repr__(self):
        return f'<User {self.username}>'

class Setting(db.Model):
    key = db.Column(db.String(100), primary_key=True)
    value = db.Column(db.String(500), nullable=True)

class Graylist(db.Model):
    """Filme, die pausiert sind (90 Tage)."""
    tmdb_id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(255), nullable=False)
    poster_path = db.Column(db.String(255), nullable=True)
    rotated_on = db.Column(db.DateTime, default=datetime.utcnow)

class Blacklist(db.Model):
    """Filme, die NIEMALS ausgewählt werden dürfen."""
    tmdb_id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(255), nullable=False)
    poster_path = db.Column(db.String(255), nullable=True)
    added_on = db.Column(db.DateTime, default=datetime.utcnow)

class ActiveMovie(db.Model):
    """Die aktuellen Blockbuster."""
    id = db.Column(db.Integer, primary_key=True)
    tmdb_id = db.Column(db.Integer, unique=True, nullable=False)
    radarr_id = db.Column(db.Integer)
    title = db.Column(db.String(255), nullable=False)
    status = db.Column(db.String(10)) 
    original_path = db.Column(db.String(500)) 
    poster_path = db.Column(db.String(255))

class Watched(db.Model):
    """Persönliche 'Als gesehen'-Markierungen pro Benutzer (Datenbank-Tab)."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    media_type = db.Column(db.String(10), nullable=False)  # 'movie' oder 'tv'
    tmdb_id = db.Column(db.Integer, nullable=False)
    # Titel/Poster zum Zeitpunkt der Markierung – bleibt lesbar, auch wenn der Titel
    # später aus Radarr/Sonarr entfernt wurde (sonst nur noch „TMDB #…“)
    title = db.Column(db.String(300))
    poster = db.Column(db.String(500))
    # 0 = ganzer Titel (Film oder komplette Serie), sonst Staffelnummer (nur bei 'tv')
    season = db.Column(db.Integer, nullable=False, default=0, server_default='0')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__ = (db.UniqueConstraint('user_id', 'media_type', 'tmdb_id', 'season', name='uq_watched'),)

class LogEntry(db.Model):
    """Speichert System-Logs für das Frontend."""
    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime, default=datetime.now)
    level = db.Column(db.String(20)) # INFO, ERROR, WARNING
    message = db.Column(db.Text)

    def __repr__(self):
        return f'<Log {self.timestamp} - {self.level}>'
class VideothekarFall(db.Model):
    """Vom 📼 Videothekar erkannte Verdachtsfälle (hängende/falsch getaggte Downloads)."""
    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    download_id = db.Column(db.String(100), unique=True, nullable=False)
    release_title = db.Column(db.String(500), nullable=False)
    grund = db.Column(db.String(20), default='falsch-tag')  # falsch-tag | mehrteiler | unbekannt
    radarr_movie_id = db.Column(db.Integer)          # falsch verlinkter Film (None = unbekannt)
    radarr_movie_title = db.Column(db.String(255))
    suggested_tmdb_id = db.Column(db.Integer)        # vermutlich richtiger Film
    suggested_title = db.Column(db.String(255))
    suggested_year = db.Column(db.Integer)
    status = db.Column(db.String(12), default='offen')   # offen | erledigt | verworfen
    resolved_at = db.Column(db.DateTime)
    # Seit 2026-12-02 auch Serien (Sonarr): medium 'film' | 'serie'
    medium = db.Column(db.String(8), default='film')
    sonarr_series_id = db.Column(db.Integer)         # verlinkte Serie (bei medium='serie')
    episoden = db.Column(db.String(120))             # z. B. 'S02E05' oder 'S08E01-E24'
