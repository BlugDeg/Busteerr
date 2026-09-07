# Busteerr

Blockbuster-Rotations-App fuer Plex. Waehlt jede Woche automatisch 10 Filme aus (Action, Thriller, Horror-Mix), verschiebt sie in eine Plex-Sammlung und raeumte alte Filme wieder zurueck.

## Architektur

```
/opt/busteerr/            ← Quellcode + Dockerfile (SD-Karte)
/media/pi/Seagate/
  busteerr_config/        ← busteerr.db (SQLite, persistente Daten auf SSD)
```

**Stack:** Python 3.12 / Flask / Gunicorn / SQLite
**Container:** `busteerr:latest`, host-network, Port 5000
**Proxy:** busteerr.it-en.ch via Nginx Proxy Manager + Cloudflare

## Automatische Rotation

Die App hat einen eingebauten APScheduler:
- **Jeden Sonntag um 23:00 Uhr** (Europe/Zurich) wird `rotate_movies()` automatisch ausgefuehrt
- Kein manueller Eingriff noetig
- Manuelle Rotation weiterhin moeglich ueber `/spin` im Admin-Bereich

### Was die Rotation macht:
1. Alte Filme zurueck in Originalordner verschieben (OWNED) oder loeschen (TEMP)
2. Neue Filme aus 3 Genre-Toepfen via TMDB Discover suchen
3. Existierende Filme in Blockbuster-Ordner verschieben, neue via Radarr downloaden
4. Plex-Sammlung aktualisieren

### Cooldowns:
- **Graylist:** Filme die in den letzten 90 Tagen liefen werden uebersprungen
- **Blacklist:** Filme die nie ausgewaehlt werden sollen

## Build & Deploy

### Schnell (empfohlen):
```bash
sudo bash /opt/busteerr/build.sh
```
Das Script baut das Image, startet den Container neu und raeumt alte Images automatisch auf.

### Manuell:
```bash
cd /opt/busteerr
docker build -t busteerr:latest .
docker stop busteerr && docker rm busteerr
docker run -d --name busteerr --restart unless-stopped \
  --network host \
  -v /media/pi/Seagate/busteerr_config:/config \
  -e "SECRET_KEY=${SECRET_KEY}" \
  -e "TZ=Europe/Zurich" \
  busteerr:latest
docker image prune -f    # WICHTIG: Alte Images aufraeumen!
```

### Via Portainer:
Wenn du in Portainer "Recreate" verwendest, danach auf dem Pi ausfuehren:
```bash
docker image prune -f
```
Sonst sammeln sich alte `<none>` Images an und die SD-Karte laeuft voll.

## Wichtige Dateien

| Datei | Beschreibung |
|-------|-------------|
| `app/__init__.py` | App-Factory + Scheduler-Setup |
| `app/logic.py` | Rotation-Logik (rotate_movies) |
| `app/routes.py` | Web-Routen + API-Endpunkte |
| `app/models.py` | Datenbank-Modelle |
| `app/templates/` | HTML-Templates (Jinja2) |
| `run.py` | Gunicorn Entry-Point |
| `build.sh` | Build + Deploy + Cleanup Script |

## Verbindungen

- **Radarr** (192.168.20.22:7878) - Film-Management + Download-Steuerung
- **Plex** (192.168.20.22:32400) - Sammlung "Blockbuster Woche" aktualisieren
- **TMDB API** - Film-Suche und Metadaten
- **SABnzbd** (via NordVPN) - Usenet-Downloads

## Datenbank

SQLite unter `/config/busteerr.db` (auf SSD):
- `user` - Plex-authentifizierte Benutzer
- `setting` - App-Konfiguration (API-Keys, URLs, Pfade)
- `active_movie` - Aktuell angezeigte Filme
- `graylist` - 90-Tage Pause-Liste
- `blacklist` - Permanent ausgeschlossene Filme
- `log_entry` - System-Protokoll (sichtbar im Admin-Bereich)
