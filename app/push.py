# --- Datei: push.py ---
"""Web-Push (VAPID) für Admin-Benachrichtigungen — genutzt vom 📼 Videothekar.

Funktioniert wie bei Overseerr: Jeder Admin aktiviert Push einmal pro Gerät
im Browser (Service Worker + PushManager). Die Subscriptions landen in der DB,
gesendet wird direkt vom Server via pywebpush — kein externer Dienst nötig.
"""
import json
import logging

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid01, b64urlencode
from pywebpush import webpush, WebPushException

from .models import Setting, PushSubscription, User
from . import db

VAPID_SUBJECT = "mailto:ddyhearts@gmail.com"


def push_via_boxit():
    """True, wenn BoxIT die Push-Zentrale ist (Setting push_via_boxit = 1). Dann versendet
    busteerr selbst keine Web-Pushes mehr – BoxIT holt die Ereignisse über /api/v1 und meldet sie."""
    s = Setting.query.filter_by(key='push_via_boxit').first()
    return bool(s and s.value in ('1', 'true', 'ja'))


def _get_setting(key):
    s = Setting.query.get(key)
    return s.value if s else None


def _set_setting(key, value):
    s = Setting.query.get(key)
    if not s:
        s = Setting(key=key)
        db.session.add(s)
    s.value = value


def get_vapid_keys():
    """Liest das VAPID-Schlüsselpaar aus den Settings; erzeugt es beim ersten Aufruf."""
    priv = _get_setting('vapid_private_key')
    pub = _get_setting('vapid_public_key')
    if priv and pub:
        return priv, pub

    v = Vapid01()
    v.generate_keys()
    priv_raw = v.private_key.private_numbers().private_value.to_bytes(32, 'big')
    priv = b64urlencode(priv_raw)
    pub_raw = v.public_key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    pub = b64urlencode(pub_raw)

    _set_setting('vapid_private_key', priv)
    _set_setting('vapid_public_key', pub)
    db.session.commit()
    logging.info("Videothekar: neues VAPID-Schlüsselpaar erzeugt.")
    return priv, pub


def send_admin_push(title, body, url='/videothekar'):
    """Schickt eine Push an alle Geräte aller Admins. Tote Abos werden entfernt.
    Gibt die Anzahl erfolgreich versendeter Pushes zurück."""
    if push_via_boxit():
        return 0  # Ereignis liegt in api_event, BoxIT übernimmt die Benachrichtigung
    priv, _ = get_vapid_keys()
    admin_ids = [u.id for u in User.query.filter_by(is_admin=True).all()]
    subs = PushSubscription.query.filter(PushSubscription.user_id.in_(admin_ids)).all()
    payload = json.dumps({"title": title, "body": body, "url": url})

    sent = 0
    for sub in subs:
        try:
            webpush(
                subscription_info={"endpoint": sub.endpoint,
                                   "keys": {"p256dh": sub.p256dh, "auth": sub.auth}},
                data=payload,
                vapid_private_key=priv,
                vapid_claims={"sub": VAPID_SUBJECT},
                ttl=86400,  # 24h nachliefern, falls das Gerät gerade offline ist
            )
            sent += 1
        except WebPushException as e:
            code = getattr(getattr(e, 'response', None), 'status_code', None)
            if code in (404, 410):
                db.session.delete(sub)  # Gerät hat das Abo gekündigt
            else:
                logging.error(f"Videothekar-Push fehlgeschlagen (HTTP {code}): {e}")
        except Exception as e:
            logging.error(f"Videothekar-Push Fehler: {e}")
    db.session.commit()
    return sent
