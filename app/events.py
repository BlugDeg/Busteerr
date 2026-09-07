# --- Datei: events.py ---
# Ereignisse für externe Beobachter (BoxIT): Gesehen-Markierungen, Rotationen, Videothekar-Fälle.
# Die Tabelle wird von `db.create_all()` angelegt; `record_event` darf die App nie zum Absturz bringen.

import json
import logging
from datetime import datetime, timezone

from . import db


class ApiEvent(db.Model):
    __tablename__ = 'api_event'
    id = db.Column(db.Integer, primary_key=True)
    ts = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    kind = db.Column(db.String(40), nullable=False)   # watched | unwatched | rotation.start | rotation.done | rotation.error | videothekar.fall
    user = db.Column(db.String(100))
    title = db.Column(db.String(300), nullable=False)
    message = db.Column(db.Text)
    data = db.Column(db.Text)                          # JSON

    def to_dict(self):
        daten = None
        if self.data:
            try:
                daten = json.loads(self.data)
            except ValueError:
                daten = None
        return {
            'id': self.id,
            'ts': int(self.ts.replace(tzinfo=timezone.utc).timestamp() * 1000),
            'kind': self.kind,
            'user': self.user,
            'title': self.title,
            'message': self.message,
            'data': daten,
        }


def record_event(kind, title, message=None, user=None, data=None):
    """Ereignis speichern. Fehler werden nur protokolliert – die eigentliche Aktion ist wichtiger."""
    try:
        db.session.add(ApiEvent(
            kind=kind, title=(title or '')[:300], message=message, user=user,
            data=json.dumps(data, ensure_ascii=False) if data is not None else None,
        ))
        db.session.commit()
        # Tabelle klein halten: die letzten 2000 Ereignisse reichen
        grenze = ApiEvent.query.order_by(ApiEvent.id.desc()).offset(2000).first()
        if grenze:
            ApiEvent.query.filter(ApiEvent.id <= grenze.id).delete()
            db.session.commit()
    except Exception as e:  # noqa: BLE001
        db.session.rollback()
        logging.error(f"API-Ereignis '{kind}' konnte nicht gespeichert werden: {e}")
