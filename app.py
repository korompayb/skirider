from flask import Flask, jsonify, request, send_from_directory, abort, render_template
import requests
import os
import json
import time
import math
import re
import sqlite3
import uuid
from datetime import datetime

app = Flask(__name__)

# Configuration
CACHE_DIR = os.environ.get("CACHE_DIR", "cache")
CACHE_TTL = int(os.environ.get("CACHE_TTL", 86400 * 7))  # 7 days
OVERPASS_URL = os.environ.get("OVERPASS_URL", "https://overpass-api.de/api/interpreter")
DB_FILE = "skirider.db"
SKI_AREAS_FILE = "ski_areas.json"

if not os.path.exists(CACHE_DIR):
    os.makedirs(CACHE_DIR)

# Load Local Data
SKI_AREAS = []
if os.path.exists(SKI_AREAS_FILE):
    try:
        with open(SKI_AREAS_FILE, "r", encoding="utf8") as f:
            SKI_AREAS = json.load(f)
    except Exception as e:
        print(f"Error loading {SKI_AREAS_FILE}: {e}")

# In-Memory Location Store (for performance)
# { user_id: { "lat": float, "lon": float, "speed": float, "last_seen": timestamp } }
ACTIVE_LOCATIONS = {}

# --- Database ---
def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    # Users
    c.execute('''CREATE TABLE IF NOT EXISTS users
                 (id TEXT PRIMARY KEY, username TEXT UNIQUE, created_at TEXT)''')
    # Friends
    c.execute('''CREATE TABLE IF NOT EXISTS friends
                 (user_id TEXT, friend_id TEXT, 
                  PRIMARY KEY (user_id, friend_id))''')
    conn.commit()
    conn.close()

init_db()

def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn

# --- API ---
def cache_path(name):
    safe = re.sub(r"[^a-zA-Z0-9_-]", "_", name.lower())
    return os.path.join(CACHE_DIR, safe + ".json")


def load_cache(name):
    path = cache_path(name)
    if not os.path.exists(path):
        return None

    if time.time() - os.path.getmtime(path) > CACHE_TTL:
        return None

    with open(path, "r", encoding="utf8") as f:
        return json.load(f)


def save_cache(name, data):
    path = cache_path(name)
    with open(path, "w", encoding="utf8") as f:
        json.dump(data, f)

def fetch_overpass_with_retry(query, retries=3, timeout=60):
    """Fetches data from Overpass with retries and increased timeout."""
    for attempt in range(retries):
        try:
            r = requests.get(OVERPASS_URL, params={"data": query}, timeout=timeout)
            r.raise_for_status()
            data = r.json()
            return data
        except requests.exceptions.RequestException as e:
            print(f"Overpass attempt {attempt + 1} failed: {e}")
            time.sleep(2 * (attempt + 1))  # Exponential backoff
        except ValueError:
            print(f"Overpass returned non-JSON")
            time.sleep(2)
            
    return None

@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/search")
def search_resort():
    q = request.args.get("q", "").strip()

    if not q:
        return jsonify(SKI_AREAS)

    q_lower = q.lower()
    q_tokens = q_lower.split()

    # 1. Smart Local Search (Segmented)
    local_results = []
    for area in SKI_AREAS:
        name_lower = area["name"].lower()
        if all(token in name_lower for token in q_tokens):
            local_results.append(area)
            
    if local_results:
        return jsonify(local_results)

    # 2. Geocoding Search (Nominatim)
    # Replaces Overpass for finding the location.
    # We search for the place, and if found, we return it.
    # The frontend will then call get_pistes (Overpass) when the user SELECTS it.
    try:
        nom_headers = {'User-Agent': 'SkiRiderApp/1.0'}
        # Look for the place
        nom_url = "https://nominatim.openstreetmap.org/search"
        # We can add 'ski resort' to query if user didn't specify, but often users type 'Jasna'
        # Adding featuretype or other params could help, but general search is versatile.
        nom_resp = requests.get(nom_url, params={"q": q, "format": "json", "limit": 5}, headers=nom_headers, timeout=5)
        
        results = []
        if nom_resp.ok:
            nom_data = nom_resp.json()
            for place in nom_data:
                # Filter a bit? Or just return all plausible matches?
                # Nominatim returns 'display_name', 'lat', 'lon'
                results.append({
                    "name": place.get("display_name", "").split(",")[0], # Shorten name for display
                    "full_name": place.get("display_name"),
                    "lat": float(place["lat"]),
                    "lon": float(place["lon"]),
                    "type": place.get("type", "place")
                })
        
        return jsonify(results)
                        
    except Exception as e:
        print(f"Nominatim search failed: {e}")
        return jsonify({"error": "External search unreachable"}), 502


@app.get("/api/pistes")
def get_pistes():
    """Fetches detailed pistes for a specific location using a bounding box."""
    name = request.args.get("name")
    try:
        lat = float(request.args.get("lat"))
        lon = float(request.args.get("lon"))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid coordinates"}), 400

    # 1) Check Cache
    # Use a combined name+coords key if name isn't unique, but name is usually fine for this simple app
    cache_key = f"{name}_{lat}_{lon}"
    cached = load_cache(cache_key)
    if cached:
        return jsonify({"cached": True, "data": cached})

    # 2) Overpass Query
    # Search around the center point (approx 5km radius) to capture the whole resort
    # This is often safer than a small bbox if the user clicks a specific piste
    radius = 5000 
    
    query = f"""
    [out:json][timeout:60];
    (
      // Get all pistes and lifts around the point
      way["piste:type"](around:{radius},{lat},{lon});
      way["aerialway"](around:{radius},{lat},{lon});
    );
    (._;>;);
    out geom;
    """

    data = fetch_overpass_with_retry(query)
    
    if not data:
        return jsonify({"error": "Overpass API timed out or failed"}), 503

    # 3) Save to Cache
    save_cache(cache_key, data)

    return jsonify({"cached": False, "data": data})


@app.get("/api/search_nearby")
def search_nearby():
    try:
        lat = float(request.args.get("lat"))
        lon = float(request.args.get("lon"))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid coordinates"}), 400

    # Query Overpass for named ski features nearby (20km)
    query = f"""
    [out:json][timeout:25];
    (
      // Look for landuse=winter_sports or resorts
      nwr["landuse"="winter_sports"](around:20000,{lat},{lon});
      nwr["piste:type"~"downhill"](around:20000,{lat},{lon});
    );
    // Aggregate by name to find distinct areas
    out center tags;
    """
    
    data = fetch_overpass_with_retry(query, retries=2, timeout=15)
    
    results = {}
    if data:
        for el in data.get("elements", []):
            tags = el.get("tags", {})
            name = tags.get("name")
            if not name:
                continue
                
            # Deduplicate by name
            if name not in results:
                lat_el = el.get("lat") or el.get("center", {}).get("lat")
                lon_el = el.get("lon") or el.get("center", {}).get("lon")
                if lat_el and lon_el:
                    results[name] = {
                        "name": name,
                        "lat": lat_el,
                        "lon": lon_el
                    }
    
    return jsonify(list(results.values()))


@app.post("/api/save_resort")
def save_resort():
    try:
        data = request.json
        name = data.get("name")
        lat = data.get("lat")
        lon = data.get("lon")
        
        if not name or lat is None or lon is None:
            return jsonify({"error": "Missing data"}), 400

        exists = any(r["name"] == name for r in SKI_AREAS)
        if not exists:
            new_resort = {"name": name, "lat": lat, "lon": lon}
            SKI_AREAS.append(new_resort)
            with open(SKI_AREAS_FILE, "w", encoding="utf8") as f:
                json.dump(SKI_AREAS, f, indent=4)
            return jsonify({"status": "saved", "resort": new_resort})
        
        return jsonify({"status": "exists"})

    except Exception as e:
        return jsonify({"error": str(e)}), 500

# --- Social & Location API ---

@app.post("/api/auth/register")
def register():
    data = request.json
    username = data.get("username", "").strip()
    if not username: return jsonify({"error": "Empty username"}), 400
    
    conn = get_db()
    try:
        user_id = str(uuid.uuid4())[:8] # Short ID
        conn.execute("INSERT INTO users (id, username, created_at) VALUES (?, ?, ?)", 
                     (user_id, username, datetime.now().isoformat()))
        conn.commit()
        return jsonify({"id": user_id, "username": username})
    except sqlite3.IntegrityError:
        return jsonify({"error": "Username taken"}), 409
    finally:
        conn.close()

@app.post("/api/auth/login")
def login():
    data = request.json
    username = data.get("username", "").strip()
    conn = get_db()
    row = conn.execute("SELECT id, username FROM users WHERE username = ?", (username,)).fetchone()
    conn.close()
    
    if row:
        return jsonify({"id": row["id"], "username": row["username"]})
    return jsonify({"error": "User not found"}), 404

@app.get("/api/friends")
def list_friends():
    user_id = request.args.get("user_id")
    if not user_id: return jsonify([])
    
    conn = get_db()
    rows = conn.execute("SELECT friend_id FROM friends WHERE user_id = ?", (user_id,)).fetchall()
    friend_ids = [r["friend_id"] for r in rows]
    
    if not friend_ids:
        conn.close()
        return jsonify([])
        
    placeholders = ','.join('?' * len(friend_ids))
    f_rows = conn.execute(f"SELECT id, username FROM users WHERE id IN ({placeholders})", friend_ids).fetchall()
    conn.close()
    
    result = [{"id": r["id"], "username": r["username"]} for r in f_rows]
    return jsonify(result)

@app.post("/api/friends/add")
def add_friend():
    data = request.json
    user_id = data.get("user_id")
    friend_id = data.get("friend_id")  # This is the target ID to add
    
    if user_id == friend_id: return jsonify({"error": "Cannot add self"}), 400
    
    conn = get_db()
    # Verify friend exists
    f_row = conn.execute("SELECT id FROM users WHERE id = ?", (friend_id,)).fetchone()
    if not f_row:
        conn.close()
        return jsonify({"error": "User ID not found"}), 404
        
    try:
        # User adds Friend
        conn.execute("INSERT OR IGNORE INTO friends (user_id, friend_id) VALUES (?, ?)", (user_id, friend_id))
        # Friend adds User (Bidirectional for simplicity in this MVP)
        conn.execute("INSERT OR IGNORE INTO friends (user_id, friend_id) VALUES (?, ?)", (friend_id, user_id))
        conn.commit()
    finally:
        conn.close()
        
    return jsonify({"status": "added", "message": "Friend added bidirectionally"})

@app.post("/api/location/update")
def update_location():
    data = request.json
    user_id = data.get("user_id")
    if not user_id: return jsonify({"error": "No ID"}), 400
    
    lat = data.get("lat")
    lon = data.get("lon")
    speed = data.get("speed", 0)
    
    print(f"[DEBUG] Location Update: {user_id} -> {lat}, {lon} ({speed} km/h)")
    
    ACTIVE_LOCATIONS[user_id] = {
        "lat": lat,
        "lon": lon,
        "speed": speed,
        "last_seen": time.time()
    }
    return jsonify({"status": "ok"})

@app.get("/api/location/friends")
def get_friend_locations():
    user_id = request.args.get("user_id")
    if not user_id: return jsonify([])
    
    conn = get_db()
    # Get friend IDs
    friend_rows = conn.execute("SELECT friend_id FROM friends WHERE user_id = ?", (user_id,)).fetchall()
    friend_ids = set(r["friend_id"] for r in friend_rows)
    # Also fetch friend names to return with method
    users_rows = conn.execute(f"SELECT id, username FROM users").fetchall()
    user_map = {u["id"]: u["username"] for u in users_rows}
    conn.close()
    
    locations = []
    now = time.time()
    
    for fid, details in ACTIVE_LOCATIONS.items():
        if fid in friend_ids:
            # Check if stale (> 60 seconds old - increased for testing)
            age = now - details["last_seen"]
            if age < 60:
                locations.append({
                    "id": fid,
                    "username": user_map.get(fid, "Unknown"),
                    "lat": details["lat"],
                    "lon": details["lon"],
                    "speed": details["speed"]
                })
            else:
                print(f"[DEBUG] Stale location for {fid}: {age}s old")
                
    return jsonify(locations)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, ssl_context=("cert.pem", "key.pem"))

