import os
import sqlite3
import requests
import random
import time
from datetime import datetime, timedelta
from flask import Flask, render_template, redirect, url_for
from apscheduler.schedulers.background import BackgroundScheduler
from tmdbv3api import TMDb, Discover, Movie

# --- CONFIG ---
RADARR_URL = os.getenv("RADARR_URL", "http://192.168.20.22:7878")
RADARR_API_KEY = os.getenv("RADARR_API_KEY", "")
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "")
BLOCKBUSTER_PATH = "/media/pi/Seagate/filme/blockbuster" 
QUALITY_PROFILE_ID = int(os.getenv("QUALITY_PROFILE_ID", 1)) 

app = Flask(__name__)
tmdb = TMDb()
tmdb.api_key = TMDB_API_KEY
tmdb.language = 'de'

DB_PATH = "/config/busteerr.db"

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS active_movies 
                 (tmdb_id INTEGER, radarr_id INTEGER, title TEXT, status TEXT, original_path TEXT, poster_path TEXT)''')
    conn.commit()
    conn.close()

def get_db_connection():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def radarr_get(endpoint, params=None):
    if params is None: params = {}
    params["apikey"] = RADARR_API_KEY
    return requests.get(f"{RADARR_URL}/api/v3{endpoint}", params=params).json()

def radarr_post(endpoint, json_data):
    return requests.post(f"{RADARR_URL}/api/v3{endpoint}", json=json_data, params={"apikey": RADARR_API_KEY})

def radarr_put(endpoint, json_data):
    return requests.put(f"{RADARR_URL}/api/v3{endpoint}", json=json_data, params={"apikey": RADARR_API_KEY})

def radarr_delete(endpoint, params=None):
    if params is None: params = {}
    params["apikey"] = RADARR_API_KEY
    return requests.delete(f"{RADARR_URL}/api/v3{endpoint}", params=params)

def rotate_movies():
    print("--- STARTE ROTATION ---")
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # 1. CLEANUP (Alte Woche aufräumen)
    cursor.execute("SELECT * FROM active_movies")
    old_movies = cursor.fetchall()
    
    for row in old_movies:
        r_id = row[1]
        status = row[3]
        orig_path = row[4]
        title = row[2]
        
        try:
            movie_data = radarr_get(f"/movie/{r_id}")
        except:
            continue

        if status == "TEMP":
            print(f"LÖSCHE TEMP: {title}")
            radarr_delete(f"/movie/{r_id}", params={"deleteFiles": "true"})
            
        elif status == "OWNED":
            print(f"VERSCHIEBE ZURÜCK: {title}")
            movie_data['rootFolderPath'] = orig_path
            radarr_put(f"/movie/{r_id}", json_data=movie_data)
            
            # Wir nutzen jetzt den Rescan-Befehl, der stabiler ist
            if movie_data.get('hasFile', False):
                time.sleep(1)
                try:
                    cmd = {"name": "RescanMovie", "movieIds": [int(r_id)]}
                    radarr_post("/command", cmd)
                except: pass

    cursor.execute("DELETE FROM active_movies")
    conn.commit()
    
    # 2. NEUE FILME SUCHEN
    discover = Discover()
    candidates = []
    try:
        for page in [1, 2]: 
            res = discover.discover_movies({
                'sort_by': 'popularity.desc', 'vote_count.gte': 1000, 'page': page,
                'primary_release_date.lte': (datetime.now() - timedelta(days=90)).strftime('%Y-%m-%d')
            })
            candidates.extend(res)
    except: pass
        
    if not candidates: return
    selected = random.sample(candidates, 10)
    
    all_radarr = radarr_get("/movie")
    radarr_map = {m['tmdbId']: m for m in all_radarr}
    
    for movie in selected:
        tmdb_id = movie['id']
        title = movie['title']
        poster = movie.get('poster_path', '')
        
        if tmdb_id in radarr_map:
            # EXISTIERT BEREITS
            existing = radarr_map[tmdb_id]
            r_id = existing['id']
            current_path = existing['path']
            root_folder = os.path.dirname(current_path)
            
            if BLOCKBUSTER_PATH not in current_path:
                print(f"EXISTIERT: {title}. Verschiebe via Rescan...")
                cursor.execute("INSERT INTO active_movies VALUES (?, ?, ?, ?, ?, ?)", (tmdb_id, r_id, title, "OWNED", root_folder, poster))
                
                existing['rootFolderPath'] = BLOCKBUSTER_PATH
                radarr_put(f"/movie/{r_id}", json_data=existing)

                if existing.get('hasFile', False):
                    time.sleep(1)
                    try:
                        cmd = {"name": "RescanMovie", "movieIds": [int(r_id)]}
                        radarr_post("/command", cmd)
                    except: pass
        else:
            # NEUER DOWNLOAD
            print(f"NEU: {title}. Download...")
            payload = {
                "title": title, "qualityProfileId": QUALITY_PROFILE_ID, "tmdbId": tmdb_id,
                "monitored": True, "rootFolderPath": BLOCKBUSTER_PATH,
                "addOptions": {"searchForMovie": True}
            }
            resp = radarr_post("/movie", payload)
            
            new_id = resp.json().get('id') if hasattr(resp, 'json') else resp.get('id')
            if new_id:
                cursor.execute("INSERT INTO active_movies VALUES (?, ?, ?, ?, ?, ?)", (tmdb_id, new_id, title, "TEMP", "NONE", poster))
    
    conn.commit()
    conn.close()

@app.route('/')
def index():
    conn = get_db_connection()
    movies = conn.execute('SELECT * FROM active_movies').fetchall()
    conn.close()
    return render_template('index.html', movies=movies)

@app.route('/spin')
def manual_spin():
    rotate_movies()
    return redirect(url_for('index'))

if __name__ == "__main__":
    init_db()
    scheduler = BackgroundScheduler()
    scheduler.add_job(func=rotate_movies, trigger="cron", day_of_week='mon', hour=4)
    scheduler.start()
    app.run(host='0.0.0.0', port=5000)