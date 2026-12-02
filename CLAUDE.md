# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Was ist Busteerr

Flask-PWA auf einem Raspberry Pi (arm64), die eine wöchentliche „Blockbuster-Woche" für Plex kuratiert und den Medien-Stack (Radarr/Sonarr/Overseerr/SABnzbd) verwaltet. UI-Texte, Kommentare und Log-Meldungen sind **Deutsch**.

## Entwickeln & Deployen

Es gibt keine Tests und kein Lint — Deploy ist der einzige Weg, Änderungen live zu bringen:

```bash
python3 -m py_compile app/*.py        # Syntax-Check vor jedem Build
bash /opt/busteerr/build.sh           # Docker-Build + Container-Neustart (~1 Min)
docker logs busteerr --tail 20        # Start prüfen (Scheduler-Zeile muss erscheinen)
```

Repository: https://github.com/BlugDeg/Busteerr (**öffentlich**, Branch `main`), `/opt/busteerr` ist die Arbeitskopie. Nach dem Deploy committen und pushen (`git add -A && git commit -m "…" && git push`, Deploy-Key des Benutzers `pi`). Nie Secrets committen: `SECRET_KEY` und `TZ` liegen in `/opt/busteerr/.env` (gitignored), `build.sh` lädt sie per `--env-file`. Das Wiki-Buch „Busteerr“ (wiki.it-en.ch) führt ein Änderungsprotokoll — dort Einträge nachziehen; das Wiki-Kapitel „Quellcode“ ist eingefroren (Stand 2026-10-23) und wird nicht mehr gepflegt.

App lokal: `http://127.0.0.1:5000`, öffentlich: `https://busteerr.it-en.ch` (Cloudflare-Tunnel → npm). Login läuft über Plex-OAuth — API-Routen sind daher nicht ohne Session testbar.

**Etabliertes Verifikationsmuster** (statt Unit-Tests): Templates nach dem Deploy im Container rendern und Assertions auf den HTML-String machen:

```bash
docker exec busteerr python -c "
from app import create_app
app = create_app()
with app.test_request_context():
    from flask import render_template
    from flask_login import login_user
    from app.models import User
    login_user(User.query.filter_by(is_admin=True).first())   # für Admin-Ansichten
    html = render_template('datenbank.html', movies=[...], ...)
    assert 'erwarteter-string' in html
"
```

Die Live-SQLite-DB liegt außerhalb des Repos: `/media/pi/Seagate/busteerr_config/busteerr.db` (read-only inspizierbar via `sqlite3.connect('file:...?mode=ro', uri=True)`). Die `setting`-Tabelle enthält **alle Zugangsdaten** (Radarr/Sonarr/Plex/TMDB/Overseerr-Keys) — als Geheimnisse behandeln.

## Architektur

Entrypoint ist `run.py` → `app/` Package (gunicorn, **bewusst 1 Worker** — in `create_app()` startet ein APScheduler, mehr Worker würden Jobs doppelt ausführen):

- **`app/__init__.py`** — App-Factory. Registriert zwei Scheduler-Jobs: `rotate_movies` (So 23:00 Europe/Zurich) und `videothekar_scan` (alle 30 Min). Außerdem ein Log-Handler, der **jede Logzeile in die DB schreibt** (`log_entry`-Tabelle; wird bei der Rotation auf 2000 Zeilen gestutzt — Logging in heißen Schleifen vermeiden).
- **`app/logic.py`** — Kerngeschäft:
  - `rotate_movies()`: wählt ~10 TMDB-Klassiker, legt neue als **TEMP** in Radarr an (Root aus Setting `blockbuster_path`), verschiebt vorhandene als **OWNED** hin und zurück. Wochenende: `cleanup_temp_movie()` löscht Datei + Queue-/SAB-Reste, **behält den Film aber unmonitored in Radarr** (bewusst KEIN `deleteFiles+addExclusion` — das erzeugte früher verwaiste „Zombie"-Einträge in der Radarr-Queue und blockierte erneute Overseerr-Anfragen; nie wieder einführen).
  - `videothekar_scan()`: Watchdog für hängende Radarr- **und Sonarr**-Imports („Manual Import required" / „matched to series by ID"). Titel-Match gegen Film/Serie + Alternativtitel (Umlaut-Normalisierung ä→ae wie bei Scene-Releases) → Auto-Import (Serien per `GET /manualimport?downloadId=<SAB-nzo_id>` mit Episoden-Zuordnung, Staffelpakete ok; nie mit `seriesId` abfragen, das liefert Bestandsdateien); kein Match = Falsch-Tag des Indexers → `VideothekarFall` (Spalten `medium`, `sonarr_series_id`, `episoden`) + BoxIT-Ereignis. Auto-Import-Versuche sind auf 2 gedeckelt (In-Memory-Zähler `_vt_import_versuche`). Neue Modell-Spalten werden beim Start per `_ergaenze_fehlende_spalten()` (ALTER TABLE) nachgezogen. Serien-Fälle werden in der UI per Suchfeld (`/videothekar/serien-suche` → Sonarr `/series/lookup`) zugeordnet; fehlende Serien legt `_vt_serie_anlegen()` in Sonarr an (ohne Auto-Suche). Bei Serien steht in `suggested_tmdb_id` die TVDB-ID.
- **Gesehen-Markierungen** (`Watched`, Route `POST /datenbank/watched`): Spalte `season` (0 = ganzer Titel, sonst Staffelnummer, nur `tv`), Eindeutigkeit über (user, media_type, tmdb_id, season). Serien-Kacheln haben Staffel-Chips; der Client schickt die vorhandenen Staffeln mit (`seasons`), damit eine Ganz-Markierung beim Abwählen einer Staffel in Einzelstaffeln zerfällt. Die Tabelle wurde am 02.12.2026 per `_migriere_watched_staffeln()` einmalig umgebaut (SQLite kann Constraints nicht ändern).
- **Persönliche Vorschläge** (`app/vorschlaege.py`, Route `GET /datenbank/vorschlaege.json`, asynchron in `index.html` geladen: Desktop-Box neben dem Countdown, am Handy Button + Modal mit Einzelansicht): Plex-Verlauf des Benutzers (`/status/sessions/history/all?accountID=`; Besitzer = Konto 1, sonst `plex_user_id`), letzte 20 eindeutige Titel (Folgen zählen als ihre Serie) → TMDB-IDs aus den Plex-GUIDs → TMDB `/recommendations` → Punkte (neuere Verlaufstitel zählen mehr), Ausschluss von Verlauf/Mediathek/Gesehen, Vielfalt (1 pro Wortstamm, max. 2 pro Quelle, Film und Serie gemischt; Filme liefern nur Film-, Serien nur Serien-Empfehlungen; Aktualität: letzte 10 Jahre voll, dann −3 %/Jahr, vor 1990 halb, max. 1 Titel vor 2000). Nur Erschienenes: Filme erst 60 Tage nach Kinostart, Serien ab Erstausstrahlung, ohne Datum raus. Status-Abzeichen oben rechts auf der Karte (`status`): Seerr-Medienstatus aus dem Mediathek-Cache (`lib['seerr_status']`, aus `_fetch_seerr_requesters` + `/blocklist`: verfuegbar/teilweise/angefragt/blockiert; abgelehnte Anfrage = blockiert), sonst Radarr `/movie/lookup/tmdb` (offen = Digital-/Heimkino-Release liegt zurück, unsicher = noch nicht). Seerr-Status wird bei jedem Aufruf frisch überlagert, Radarr-Status liegt im Vorschlags-Cache. 8 Treffer, Text „Passend wie <Quelle>“, 6 h In-Memory-Cache je Benutzer, `?refresh=1` erzwingt Neuberechnung. Achtung beim Testen mit `app.test_client()` in einem geteilten App-Kontext: Flask-Login hält den ersten Benutzer in `g`, je Benutzer eigenen Prozess oder Kontext nutzen.
- **Benachrichtigungen laufen über BoxIT** (seit 07.09.2026): der frühere eigene Web-Push (`push.py`, `sw.js`, `push-setup.js`, Tabelle `push_subscription`) wurde entfernt. BoxIT holt Ereignisse über `app/api.py` (`/api/v1`, Bearer-Token = Setting `boxit_api_token`); Ereignisse entstehen in `app/events.py` (`record_event`) bei Gesehen-Markierung, Rotation und neuen Videothekar-Fällen.
- **`app/routes.py`** — ein Blueprint `main`; `@admin_required`-Decorator für Admin-Seiten. `build_library()` aggregiert Radarr+Sonarr+Overseerr-Anfragen mit 10-Min-In-Memory-Cache (`?refresh=1` erzwingt Neuladen).

## Umgebungs-Fakten, die man nicht raten kann

- Radarr (`:7878`) und Sonarr (`:8989`) laufen als eigene Container mit Host-Netz auf demselben Pi. Radarr sieht die Platte als `/data` = Host `/media/pi/Seagate`; Radarr hat **keinen Recycle Bin** — Upgrades/Löschungen sind endgültig.
- Radarr v6 + SQLite melden unter Last gern „database is locked" / HTTP 500 → `radarr_api_call()` hat Retry-Logik; bei direkten API-Aufrufen ebenfalls Retries einplanen.
- Frontend: Bootstrap 5 (CDN) mit dunklem Theme. Aktive nav-pills brauchen den dunklen Verlauf `linear-gradient(135deg,#15803d,#166534)` — `var(--accent)` als Button-Hintergrund ist zu grell für weißen Text.
- Die App wird primär als **iOS-Home-Bildschirm-PWA** genutzt: Mobile-Layout (<576px) immer mitdenken, keine Hover-only-Interaktionen (`hover: none`-Media-Query ist das etablierte Muster in `datenbank.html`), und nach Deploys kann die PWA alte Seiten cachen (App komplett schließen).
- Indexer der Arr-Apps ist treasure-maps.com (deutsche Releases). Deutsche Release-Namen matchen oft nicht auf TMDB-Titel — genau dafür existiert der Videothekar; sein Titel-Matcher (`_vt_title_passt`) ist die sicherheitskritische Stelle (verhindert Importe falsch getaggter Releases in den falschen Film).
