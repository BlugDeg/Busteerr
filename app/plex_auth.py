# --- Datei: plex_auth.py ---

import requests
import uuid
import logging # NEU
from urllib.parse import urlencode

HEADERS = {
    'X-Plex-Product': 'Busteerr',
    'X-Plex-Version': '1.0',
    'X-Plex-Client-Identifier': str(uuid.uuid4()),
    'Accept': 'application/json',
}

def get_plex_auth_pin():
    """Fordert einen neuen PIN von der Plex API an."""
    url = "https://plex.tv/api/v2/pins?strong=true"
    try:
        logging.info("Plex Auth: Fordere PIN an...")
        response = requests.post(url, headers=HEADERS)
        response.raise_for_status()
        data = response.json()
        return data['id'], data['code']
    except requests.RequestException as e:
        logging.error(f"Plex Auth: Fehler bei PIN-Anforderung: {e}")
        return None, None

def get_plex_auth_url(pin, code, callback_url):
    """Generiert die URL, zu der der Benutzer weitergeleitet werden muss."""
    client_id = HEADERS['X-Plex-Client-Identifier']
    params = {
        'clientID': client_id,
        'code': code,
        'forwardUrl': callback_url,
        'context[device][product]': 'Busteerr'
    }
    return f"https://app.plex.tv/auth#?{urlencode(params)}"

def check_plex_auth_pin(pin_id):
    """Überprüft den Status des PINs."""
    url = f"https://plex.tv/api/v2/pins/{pin_id}"
    try:
        response = requests.get(url, headers=HEADERS)
        response.raise_for_status()
        data = response.json()
        if data.get('authToken'):
            logging.info("Plex Auth: Token erfolgreich verifiziert.")
            return data.get('authToken')
        # Kein Log hier, da diese Funktion oft pollt (alle paar Sekunden)
        return None 
    except requests.RequestException as e:
        logging.error(f"Plex Auth: Fehler beim Prüfen des PINs: {e}")
        return None

def get_plex_user_info(token):
    """Holt Benutzerinformationen von Plex."""
    url = "https://plex.tv/api/v2/user"
    headers = HEADERS.copy()
    headers['X-Plex-Token'] = token
    try:
        response = requests.get(url, headers=headers)
        response.raise_for_status()
        return response.json()
    except requests.RequestException as e:
        logging.error(f"Plex Auth: Fehler beim Abrufen der User-Info: {e}")
        return None

def get_plex_servers(token):
    """Holt die Serverliste."""
    url = "https://plex.tv/api/v2/resources?includeIPv6=0&includeHttps=0&X-Plex-Token=" + token
    headers = HEADERS.copy()
    headers['Accept'] = 'application/json'

    try:
        logging.info("Plex API: Lade Serverliste...")
        response = requests.get(url, headers=headers, timeout=10)
        response.raise_for_status()
        
        data = response.json()
        servers = []
        for device in data:
            if "server" in device.get("provides", ""):
                server_name = device.get('name')
                for connection in device.get('connections', []):
                    is_local = connection.get('local', False)
                    server_info = {
                    "name": f"{server_name} ({connection.get('uri')})",
                    "url": connection.get('uri')
                    }
                    if is_local:
                        servers.insert(0, server_info)
                    else:
                        servers.append(server_info)
        return servers
    except requests.RequestException as e:
        logging.error(f"Plex API: Fehler beim Laden der Serverliste: {e}")
        return []