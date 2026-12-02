# --- Datei: forms.py ---

from flask_wtf import FlaskForm
from wtforms import StringField, PasswordField, SubmitField, IntegerField
from wtforms.validators import DataRequired, Optional, URL

class SettingsForm(FlaskForm):
    """Formular für die allgemeinen Einstellungen."""
    # Plex
    plex_url = StringField('Plex Server URL', validators=[Optional(), URL()], render_kw={"placeholder": "http://192.168.20.22:32400"})
    plex_token = StringField('Plex Token', validators=[Optional()], render_kw={"placeholder": "Dein Plex-Authentifizierungs-Token"})
    
    # Radarr
    radarr_url = StringField('Radarr URL', validators=[Optional(), URL()], render_kw={"placeholder": "http://192.168.20.22:7878"})
    radarr_api_key = StringField('Radarr API Key', validators=[Optional()], render_kw={"placeholder": "Dein Radarr API Key"})
    quality_profile_id = IntegerField('Radarr Qualitätsprofil ID', validators=[Optional()])

    # Sonarr (NEU - für Datenbank-Tab)
    sonarr_url = StringField('Sonarr URL', validators=[Optional(), URL()], render_kw={"placeholder": "http://192.168.20.22:8989"})
    sonarr_api_key = StringField('Sonarr API Key', validators=[Optional()], render_kw={"placeholder": "Dein Sonarr API Key"})

    # TMDB
    tmdb_api_key = StringField('TMDB API Key (v3)', validators=[Optional()], render_kw={"placeholder": "Dein TMDB API Key"})

    # Overseerr (NEU)
    overseerr_url = StringField('Overseerr URL', validators=[Optional(), URL()], render_kw={"placeholder": "http://overseerr.it-en.ch oder http://IP:5055"})
    overseerr_api_key = StringField('Overseerr API Key (für Anfrage-Zuordnung)', validators=[Optional()], render_kw={"placeholder": "X-Api-Key aus Overseerr/Seerr"})
    overseerr_api_url = StringField('Seerr interne URL für API-Aufrufe (optional, LAN statt Internet)', validators=[Optional(), URL()], render_kw={"placeholder": "http://192.168.20.22:5055"})

    # Pfade
    blockbuster_path = StringField('Blockbuster Ordnerpfad', validators=[Optional()], render_kw={"placeholder": "/media/pi/Seagate/filme/blockbuster"})
    
    submit = SubmitField('Einstellungen Speichern')