import base64
import calendar
import json
import math
import os
import sqlite3
import time
import uuid
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import quote
import requests
from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from openai import OpenAI
from PIL import Image, ImageEnhance, ImageOps
from werkzeug.security import check_password_hash, generate_password_hash

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-secret-key-change-in-prod")

DATA_DIR = os.environ.get("DATA_DIR") or os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or "."
os.makedirs(DATA_DIR, exist_ok=True)

UPLOAD_FOLDER = os.path.join(DATA_DIR, "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "platemap.db")

api_key = os.environ.get("OPENAI_API_KEY")
client = OpenAI(api_key=api_key) if api_key else None
GOOGLE_PLACES_API_KEY = os.environ.get("GOOGLE_PLACES_API_KEY", "")

NEAR_ME_MAX_MILES = 5.0
NEAR_ME_RADIUS_METERS = NEAR_ME_MAX_MILES * 1609.344

ADMIN_USERNAMES = {
    u.strip().lower()
    for u in os.environ.get("ADMIN_USERS", "demo").split(",")
    if u.strip()
}

SEO_NOINDEX_PATHS = {"/login", "/register", "/tracker", "/log", "/my-plates", "/admin-tracker"}

BOT_USER_AGENT_TOKENS = (
    "bot",
    "crawler",
    "spider",
    "slurp",
    "bingpreview",
    "googlebot",
    "bingbot",
    "yandexbot",
    "duckduckbot",
    "baiduspider",
    "facebookexternalhit",
    "twitterbot",
    "linkedinbot",
    "whatsapp",
    "telegrambot",
    "discordbot",
    "applebot",
    "semrushbot",
    "ahrefsbot",
    "mj12bot",
    "dotbot",
    "uptimerobot",
    "pingdom",
    "headlesschrome",
    "playwright",
    "puppeteer",
    "curl/",
    "python-requests",
    "python-httpx",
    "go-http-client",
)

# Simple in-memory rate tracker per session/IP for guest AI calls
GUEST_AI_USAGE = {}
GUEST_AI_LIMIT_PER_HOUR = 15


# --- SQLITE DATABASE SETUP ---
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                daily_goal INTEGER DEFAULT 2000,
                protein_goal INTEGER DEFAULT 150,
                carbs_goal INTEGER DEFAULT 200,
                fat_goal INTEGER DEFAULT 65
            )
        """)

        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            conn.execute(
                "INSERT INTO users (username, password_hash) VALUES (?, ?)",
                ("demo", generate_password_hash("demo123"))
            )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS meal_templates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER DEFAULT 1,
                name TEXT NOT NULL,
                ingredients_json TEXT NOT NULL,
                UNIQUE(user_id, name)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_metrics (
                user_id INTEGER DEFAULT 1,
                log_date TEXT NOT NULL,
                water_glasses INTEGER DEFAULT 0,
                weight REAL,
                PRIMARY KEY (user_id, log_date)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER DEFAULT 1,
                name TEXT NOT NULL,
                restaurant TEXT DEFAULT 'At Home',
                meal_slot TEXT DEFAULT 'Lunch',
                calories INTEGER DEFAULT 0,
                protein INTEGER DEFAULT 0,
                carbs INTEGER DEFAULT 0,
                fat INTEGER DEFAULT 0,
                log_date TEXT NOT NULL,
                log_time TEXT NOT NULL,
                is_favorite INTEGER DEFAULT 0
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS public_feed (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER DEFAULT 1,
                author TEXT DEFAULT 'PlateMap',
                dish TEXT NOT NULL,
                restaurant TEXT NOT NULL,
                location TEXT DEFAULT 'Nearby',
                category TEXT DEFAULT 'Food',
                rating REAL DEFAULT 4.5,
                calories INTEGER DEFAULT 0,
                protein INTEGER DEFAULT 0,
                carbs INTEGER DEFAULT 0,
                fat INTEGER DEFAULT 0,
                photo_url TEXT NOT NULL,
                website TEXT DEFAULT '',
                directions_url TEXT DEFAULT '',
                lat REAL,
                lng REAL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS post_likes (
                user_id INTEGER NOT NULL,
                post_id INTEGER NOT NULL,
                PRIMARY KEY (user_id, post_id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS saved_plates (
                user_id INTEGER NOT NULL,
                post_id INTEGER NOT NULL,
                note TEXT DEFAULT '',
                PRIMARY KEY (user_id, post_id)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS post_comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER NOT NULL,
                author TEXT DEFAULT 'You',
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS page_views (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                visitor_id TEXT NOT NULL,
                user_id INTEGER,
                username TEXT DEFAULT 'guest',
                path TEXT NOT NULL,
                referrer TEXT DEFAULT '',
                duration_sec INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS engagement_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                visitor_id TEXT NOT NULL,
                user_id INTEGER,
                username TEXT DEFAULT 'guest',
                event_name TEXT NOT NULL,
                target_label TEXT DEFAULT '',
                path TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

        for stmt in [
            "ALTER TABLE daily_log ADD COLUMN user_id INTEGER DEFAULT 1",
            "ALTER TABLE public_feed ADD COLUMN user_id INTEGER DEFAULT 1",
            "ALTER TABLE public_feed ADD COLUMN author TEXT DEFAULT 'PlateMap'",
        ]:
            try:
                conn.execute(stmt)
            except sqlite3.OperationalError:
                pass

        metrics_cols = [r["name"] for r in conn.execute("PRAGMA table_info(daily_metrics)").fetchall()]
        if metrics_cols and "user_id" not in metrics_cols:
            conn.execute("ALTER TABLE daily_metrics RENAME TO daily_metrics_old")
            conn.execute("""
                CREATE TABLE daily_metrics (
                    user_id INTEGER DEFAULT 1,
                    log_date TEXT NOT NULL,
                    water_glasses INTEGER DEFAULT 0,
                    weight REAL,
                    PRIMARY KEY (user_id, log_date)
                )
            """)
            conn.execute("""
                INSERT INTO daily_metrics (user_id, log_date, water_glasses, weight)
                SELECT 1, log_date, COALESCE(water_glasses, 0), weight FROM daily_metrics_old
            """)
            conn.execute("DROP TABLE daily_metrics_old")

        if conn.execute("SELECT COUNT(*) FROM public_feed").fetchone()[0] == 0:
            conn.executemany("""
                INSERT INTO public_feed (user_id, author, dish, restaurant, location, category, rating, calories, protein, carbs, fat, photo_url, website, directions_url, lat, lng)
                VALUES (0, 'PlateMap', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [
                (
                    "Spicy Tonkotsu Ramen", "Yume Wo Katare", "Cambridge, MA", "Ramen", 4.8,
                    780, 38, 82, 32,
                    "https://images.unsplash.com/photo-1569718212165-3a8278d5f624?w=600&q=80",
                    "https://www.google.com/maps/search/?api=1&query=Yume+Wo+Katare+Cambridge+MA",
                    "https://www.google.com/maps/dir/?api=1&destination=Yume+Wo+Katare+Cambridge+MA",
                    42.3876, -71.1195
                ),
                (
                    "Truffle Smash Burger", "Local Grill & Tap", "Portsmouth, NH", "Burgers", 4.5,
                    890, 46, 54, 52,
                    "https://images.unsplash.com/photo-1568901346375-23c9450c58cd?w=600&q=80",
                    "https://www.google.com/maps/search/?api=1&query=Local+Grill+and+Tap+Portsmouth+NH",
                    "https://www.google.com/maps/dir/?api=1&destination=Local+Grill+and+Tap+Portsmouth+NH",
                    43.0718, -70.7626
                ),
            ])
        conn.commit()


init_db()


# --- AUTH, ANALYTICS & SEO HELPERS ---
def is_bot_request() -> bool:
    ua = (request.headers.get("User-Agent") or "").strip().lower()
    if not ua:
        return True
    return any(token in ua for token in BOT_USER_AGENT_TOKENS)


def current_user_id():
    return session.get("user_id")


def is_admin_user():
    uid = current_user_id()
    uname = (session.get("username") or "").strip().lower()
    return bool(uid and uname in ADMIN_USERNAMES)


def get_or_create_visitor_ids():
    visitor_id = session.get("visitor_id")
    if not visitor_id:
        visitor_id = uuid.uuid4().hex
        session["visitor_id"] = visitor_id
    return visitor_id


def log_engagement_event(event_name: str, target_label: str = "", path: str = ""):
    if is_bot_request():
        return
    visitor_id = get_or_create_visitor_ids()
    session_id = session.get("analytics_session_id") or uuid.uuid4().hex
    uid = current_user_id()
    uname = session.get("username") or "guest"
    clean_path = path or request.path or "/"
    try:
        with get_db() as conn:
            conn.execute("""
                INSERT INTO engagement_events (session_id, visitor_id, user_id, username, event_name, target_label, path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                session_id, visitor_id, uid, uname,
                event_name[:80], target_label[:160], clean_path[:200],
                datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ))
            conn.commit()
    except Exception as e:
        print(f"Analytics event error: {e}")


def get_site_base_url():
    scheme = request.headers.get("X-Forwarded-Proto", request.scheme)
    host = request.headers.get("X-Forwarded-Host", request.host)
    return f"{scheme}://{host}"


def canonical_url_for_request():
    base_url = get_site_base_url()
    if request.path == "/":
        cat = request.args.get("category", "").strip()
        if cat:
            return f"{base_url}/?category={quote(cat)}"
        return f"{base_url}/"
    return f"{base_url}{request.path}"


def seo_meta_for_request():
    cat = request.args.get("category", "").strip()
    loc = request.args.get("location", "").strip()
    base_url = get_site_base_url()

    if request.path == "/" and cat and loc:
        title = f"{cat} in {loc.title()} — Calories, Macros & Reviews | PlateMap"
        desc = f"Find {cat.lower()} plates near {loc.title()} with calorie and macro breakdowns, 1–5 star ratings, directions, and 1-tap logging on PlateMap."
    elif request.path == "/" and cat:
        title = f"Best {cat} Plates, Calories & Macros | PlateMap"
        desc = f"Browse {cat.lower()} dishes with estimated calories, protein, carbs, fat, restaurant directions, and 1-tap meal tracking on PlateMap."
    elif request.path == "/" and loc:
        title = f"Restaurant Plates & Macros in {loc.title()} | PlateMap"
        desc = f"Discover local restaurant meals in {loc.title()} filtered to fit your remaining daily calorie and macro goals on PlateMap."
    else:
        title = "PlateMap — Discover Local Restaurant Plates, Calories & Macros"
        desc = "Discover real restaurant plates within 5 miles, filter by remaining calories and macros, rate dishes 1–5 stars, and log meals in one tap."

    return {
        "meta_title": title,
        "meta_description": desc,
        "og_url": canonical_url_for_request(),
        "og_image": f"{base_url}/static/og-platemap.png",
    }


def normalize_star_rating(raw_val, default=4.5):
    try:
        val = float(raw_val)
    except (TypeError, ValueError):
        val = float(default)
    if val > 5.0:
        val = round(val / 2.0, 1)
    return round(max(1.0, min(5.0, val)), 1)


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not current_user_id():
            if request.headers.get("HX-Request") or request.is_json:
                return jsonify({"auth_required": True, "login_url": url_for("login", next=request.path)}), 401
            return redirect(url_for("login", next=request.path))
        return f(*args, **kwargs)
    return decorated


def check_and_record_ai_quota():
    """Limits guest AI calls so unauthenticated visitors cannot run up API costs."""
    if current_user_id():
        return True, None

    vid = get_or_create_visitor_ids()
    now = time.time()
    window = 3600
    key = f"{vid}:{request.remote_addr or 'unknown'}"
    timestamps = [t for t in GUEST_AI_USAGE.get(key, []) if now - t < window]
    if len(timestamps) >= GUEST_AI_LIMIT_PER_HOUR:
        return False, "Guest AI quick-add limit reached for this hour. Log in for unlimited tracking."
    timestamps.append(now)
    GUEST_AI_USAGE[key] = timestamps
    return True, None


def get_guest_lite_entries(date_str: str):
    all_guest = session.get("guest_lite_entries") or {}
    return list(all_guest.get(date_str, []))


def add_guest_lite_entry(date_str: str, entry: dict):
    all_guest = session.get("guest_lite_entries") or {}
    day_list = list(all_guest.get(date_str, []))
    day_list.insert(0, entry)
    all_guest[date_str] = day_list[:50]
    session["guest_lite_entries"] = all_guest


def migrate_guest_entries_to_user(uid: int):
    all_guest = session.pop("guest_lite_entries", None) or {}
    if not all_guest:
        return
    with get_db() as conn:
        for d_str, items in all_guest.items():
            for item in items:
                conn.execute("""
                    INSERT INTO daily_log (user_id, name, restaurant, meal_slot, calories, protein, carbs, fat, log_date, log_time)
                    VALUES (?, ?, 'AI Quick Add', ?, ?, ?, ?, ?, ?, ?)
                """, (
                    uid,
                    item.get("name", "Quick Meal"),
                    item.get("meal_slot") or default_meal_slot(),
                    max(0, int(item.get("calories") or 0)),
                    max(0, int(item.get("protein") or 0)),
                    max(0, int(item.get("carbs") or 0)),
                    max(0, int(item.get("fat") or 0)),
                    d_str,
                    item.get("log_time") or datetime.now().strftime("%I:%M %p"),
                ))
        conn.commit()


def resume_pending_action_after_login(uid: int, username: str):
    migrate_guest_entries_to_user(uid)

    pending_meal = session.pop("pending_meal_save", None)
    if pending_meal:
        meal_data = pending_meal.get("meal") or {}
        form_data = pending_meal.get("form") or {}
        total_cal, total_pro, total_carbs, total_fat = get_totals(meal_data)
        dish_name = (form_data.get("dish_name") or "").strip() or meal_data.get("name") or "Logged Meal"
        restaurant = (form_data.get("restaurant") or "").strip() or meal_data.get("restaurant") or "At Home"
        meal_slot = form_data.get("meal_slot") or meal_data.get("meal_slot") or default_meal_slot()
        shared_public = form_data.get("share_public") == "on" and bool(meal_data.get("photo_url"))

        with get_db() as conn:
            conn.execute("""
                INSERT INTO daily_log (user_id, name, restaurant, meal_slot, calories, protein, carbs, fat, log_date, log_time)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                uid, dish_name, restaurant, meal_slot,
                total_cal, total_pro, total_carbs, total_fat,
                datetime.now().strftime("%Y-%m-%d"), datetime.now().strftime("%I:%M %p")
            ))
            if shared_public:
                location = (form_data.get("location") or "").strip() or meal_data.get("location") or "Nearby"
                q_str = quote(f"{restaurant} {location}")
                website = (form_data.get("website") or "").strip() or meal_data.get("website") or f"https://www.google.com/maps/search/?api=1&query={q_str}"
                directions_url = f"https://www.google.com/maps/dir/?api=1&destination={q_str}"
                star_rating = normalize_star_rating(form_data.get("rating"), default=4.5)
                conn.execute("""
                    INSERT INTO public_feed (user_id, author, dish, restaurant, location, category, rating, calories, protein, carbs, fat, photo_url, website, directions_url, lat, lng)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    uid, username, dish_name, restaurant, location,
                    form_data.get("category") or meal_data.get("category", "Food"),
                    star_rating,
                    total_cal, total_pro, total_carbs, total_fat,
                    meal_data["photo_url"].split("?")[0], website, directions_url,
                    meal_data.get("lat"), meal_data.get("lng")
                ))
            conn.commit()
        return url_for("tracker")

    pending_feed_post = session.pop("pending_feed_post", None)
    if pending_feed_post:
        dish_name = (pending_feed_post.get("name") or "").strip() or "Shared Plate"
        restaurant = (pending_feed_post.get("restaurant") or "").strip() or "PlateMap"
        location = (pending_feed_post.get("location") or "").strip() or "Nearby"
        q_str = quote(f"{restaurant} {location}")
        photo_url = (pending_feed_post.get("photo_url") or "").strip() or "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=600&q=80"
        star_rating = normalize_star_rating(pending_feed_post.get("rating"), default=4.5)
        with get_db() as conn:
            conn.execute("""
                INSERT INTO public_feed (user_id, author, dish, restaurant, location, category, rating, calories, protein, carbs, fat, photo_url, website, directions_url, lat, lng)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                uid, username, dish_name, restaurant, location,
                pending_feed_post.get("category") or "Food",
                star_rating,
                max(0, int(pending_feed_post.get("calories") or 0)),
                max(0, int(pending_feed_post.get("protein") or 0)),
                max(0, int(pending_feed_post.get("carbs") or 0)),
                max(0, int(pending_feed_post.get("fat") or 0)),
                photo_url.split("?")[0],
                f"https://www.google.com/maps/search/?api=1&query={q_str}",
                f"https://www.google.com/maps/dir/?api=1&destination={q_str}",
                None, None,
            ))
            conn.commit()
        return url_for("feed")

    return None


@app.before_request
def track_page_view():
    if request.method != "GET":
        return
    p = request.path
    if p.startswith("/static") or p.startswith("/media") or p.startswith("/admin-tracker") or p == "/favicon.ico":
        return
    if request.headers.get("HX-Request"):
        return
    if is_bot_request():
        session["last_view_id"] = None
        return

    visitor_id = get_or_create_visitor_ids()
    view_session_id = uuid.uuid4().hex
    session["analytics_session_id"] = view_session_id
    session["last_view_id"] = None

    uid = current_user_id()
    uname = session.get("username") or "guest"
    ref = (request.referrer or "")[:250]

    try:
        with get_db() as conn:
            cur = conn.execute("""
                INSERT INTO page_views (session_id, visitor_id, user_id, username, path, referrer, duration_sec, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            """, (
                view_session_id, visitor_id, uid, uname,
                p[:200], ref, datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ))
            conn.commit()
            session["last_view_id"] = cur.lastrowid
    except Exception as e:
        print(f"Page view tracking error: {e}")


@app.route("/robots.txt")
def robots_txt():
    base_url = get_site_base_url()
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /login",
        "Disallow: /register",
        "Disallow: /logout",
        "Disallow: /tracker",
        "Disallow: /log",
        "Disallow: /my-plates",
        "Disallow: /admin-tracker",
        "Disallow: /analytics/",
        f"Sitemap: {base_url}/sitemap.xml",
    ]
    return Response("\n".join(lines) + "\n", mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap_xml():
    base_url = get_site_base_url()
    today_iso = datetime.now().strftime("%Y-%m-%d")
    categories = ["Burgers", "Wings", "Ramen", "Breakfast", "Tacos", "Salad"]

    entries = [
        f"  <url><loc>{base_url}/</loc><lastmod>{today_iso}</lastmod><changefreq>daily</changefreq><priority>1.0</priority></url>"
    ]
    for cat in categories:
        entries.append(
            f"  <url><loc>{base_url}/?category={quote(cat)}</loc><lastmod>{today_iso}</lastmod><changefreq>daily</changefreq><priority>0.8</priority></url>"
        )

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(entries)
        + "\n</urlset>\n"
    )
    return Response(xml, mimetype="application/xml")


@app.route("/media/<filename>")
def uploaded_media(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)


@app.route("/login", methods=["GET", "POST"])
def login():
    next_url = request.args.get("next") or request.form.get("next")
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        with get_db() as conn:
            user = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            log_engagement_event("login", username, "/login")
            resumed_url = resume_pending_action_after_login(user["id"], user["username"])
            return redirect(resumed_url or next_url or url_for("feed"))
        flash("Invalid username or password.")
    return render_template("auth.html", mode="login", next_url=next_url or "")


@app.route("/register", methods=["GET", "POST"])
def register():
    next_url = request.args.get("next") or request.form.get("next")
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        if len(username) < 2 or len(password) < 4:
            flash("Username (2+ chars) and password (4+ chars) required.")
            return render_template("auth.html", mode="register", next_url=next_url or "")
        try:
            with get_db() as conn:
                cur = conn.execute(
                    "INSERT INTO users (username, password_hash) VALUES (?, ?)",
                    (username, generate_password_hash(password))
                )
                conn.commit()
                uid = cur.lastrowid
                session["user_id"] = uid
                session["username"] = username
            log_engagement_event("register", username, "/register")
            resumed_url = resume_pending_action_after_login(uid, username)
            return redirect(resumed_url or next_url or url_for("feed"))
        except sqlite3.IntegrityError:
            flash("That username is already taken.")
    return render_template("auth.html", mode="register", next_url=next_url or "")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("feed"))


# --- GENERAL HELPERS ---
def default_meal_slot():
    hour = datetime.now().hour
    if hour < 11:
        return "Breakfast"
    if hour < 15:
        return "Lunch"
    if hour < 21:
        return "Dinner"
    return "Snack"


def haversine_miles(lat1, lng1, lat2, lng2):
    r = 3958.8
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return round(2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 1)


def enrich_posts(conn, rows, uid):
    posts = [dict(r) for r in rows]
    if not posts:
        return posts

    likes_rows = conn.execute("SELECT post_id, COUNT(*) as cnt FROM post_likes GROUP BY post_id").fetchall()
    like_counts = {r["post_id"]: r["cnt"] for r in likes_rows}

    user_likes = set()
    user_saves = {}
    if uid:
        user_likes = {r["post_id"] for r in conn.execute("SELECT post_id FROM post_likes WHERE user_id = ?", (uid,)).fetchall()}
        user_saves = {r["post_id"]: r["note"] for r in conn.execute("SELECT post_id, note FROM saved_plates WHERE user_id = ?", (uid,)).fetchall()}

    comments_rows = conn.execute("SELECT * FROM post_comments ORDER BY id ASC").fetchall()
    by_post = {}
    for c in comments_rows:
        by_post.setdefault(c["post_id"], []).append(dict(c))

    for p in posts:
        pid = p["id"]
        p["rating"] = normalize_star_rating(p.get("rating"), default=4.5)
        p["likes"] = like_counts.get(pid, 0)
        p["is_liked"] = pid in user_likes
        p["is_saved"] = pid in user_saves
        p["try_note"] = user_saves.get(pid, "")
        p["comments"] = by_post.get(pid, [])
        p["is_mine"] = (uid is not None and p.get("user_id") == uid)
    return posts


def enhance_food_photo_ai(filepath: str):
    if not client:
        return False
    try:
        prompt = (
            "Enhance this restaurant food photo to look like professional natural-light food photography. "
            "Fix dim or yellow indoor lighting, balance white balance, sharpen food textures, and subtly soften "
            "the background depth of field. Do NOT add, remove, or change any food items, portions, or toppings."
        )
        with open(filepath, "rb") as img_file:
            result = client.images.edit(
                model="gpt-image-2.5-flare",
                image=img_file,
                prompt=prompt,
                quality="medium",
                size="auto",
            )
        image_bytes = base64.b64decode(result.data[0].b64_json)
        with open(filepath, "wb") as out:
            out.write(image_bytes)
        return True
    except Exception as e:
        print(f"AI photo enhancement failed: {e}")
        return False


def quick_pillow_polish(filepath: str):
    with Image.open(filepath) as img:
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
        img = ImageEnhance.Color(img).enhance(1.12)
        img = ImageEnhance.Contrast(img).enhance(1.06)
        img.save(filepath, quality=88)


def find_nearest_restaurant(lat: float, lng: float):
    if not GOOGLE_PLACES_API_KEY:
        return None
    url = "https://places.googleapis.com/v1/places:searchNearby"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
        "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.websiteUri,places.googleMapsUri,places.location",
    }
    payload = {
        "includedTypes": ["restaurant", "cafe", "bakery", "bar", "fast_food_restaurant"],
        "maxResultCount": 1,
        "rankPreference": "DISTANCE",
        "locationRestriction": {
            "circle": {"center": {"latitude": lat, "longitude": lng}, "radius": 150.0}
        },
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=5)
    if resp.ok:
        places = resp.json().get("places", [])
        if places:
            p = places[0]
            loc = p.get("location", {})
            return {
                "name": p.get("displayName", {}).get("text", "Local Restaurant"),
                "address": p.get("formattedAddress", ""),
                "website": p.get("websiteUri") or p.get("googleMapsUri", ""),
                "lat": loc.get("latitude", lat),
                "lng": loc.get("longitude", lng),
            }
    return None


def find_nearby_restaurants_places(lat: float, lng: float, radius_meters: float = NEAR_ME_RADIUS_METERS, limit: int = 8):
    if not GOOGLE_PLACES_API_KEY:
        print("Google Places skipped: GOOGLE_PLACES_API_KEY is not set.")
        return []
    url = "https://places.googleapis.com/v1/places:searchNearby"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
        "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.websiteUri,places.googleMapsUri,places.location",
    }
    payload = {
        "includedTypes": ["restaurant", "cafe", "bakery", "bar", "fast_food_restaurant"],
        "maxResultCount": max(1, min(limit, 20)),
        "rankPreference": "DISTANCE",
        "locationRestriction": {
            "circle": {
                "center": {"latitude": lat, "longitude": lng},
                "radius": min(float(radius_meters), 50000.0),
            }
        },
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=6)
    except Exception as e:
        print(f"Google Places request error: {e}")
        return []
    if not resp.ok:
        print(f"Google Places searchNearby failed ({resp.status_code}): {resp.text[:300]}")
        return []

    max_miles = radius_meters / 1609.344
    results = []
    for p in resp.json().get("places", []):
        loc = p.get("location", {})
        p_lat = loc.get("latitude")
        p_lng = loc.get("longitude")
        name = (p.get("displayName") or {}).get("text") or "Local Spot"
        address = p.get("formattedAddress") or ""
        maps_url = (
            p.get("googleMapsUri")
            or p.get("websiteUri")
            or f"https://www.google.com/maps/search/?api=1&query={quote(f'{name} {address}'.strip())}"
        )
        dist = (
            haversine_miles(lat, lng, p_lat, p_lng)
            if p_lat is not None and p_lng is not None
            else None
        )
        if dist is not None and dist > max_miles:
            continue
        results.append({
            "name": name,
            "address": address,
            "category": "Restaurant",
            "website": maps_url,
            "lat": p_lat,
            "lng": p_lng,
            "distance_mi": dist,
        })
    return results


def curate_nearby_restaurants_ai(places: list, lat: float, lng: float, category_filter: str = ""):
    if not places:
        return []
    if not client:
        return [
            {
                **p,
                "tip": f"Snap a photo of your plate at {p['name']} and post it to PlateMap.",
            }
            for p in places[:6]
        ]

    compact_places = [
        {
            "name": p["name"],
            "address": p["address"],
            "category": p["category"],
            "distance_mi": p["distance_mi"],
        }
        for p in places[:8]
    ]

    try:
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "restaurant_recommendations",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "suggestions": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "name": {"type": "string"},
                                        "category": {"type": "string"},
                                        "tip": {"type": "string"},
                                    },
                                    "required": ["name", "category", "tip"],
                                    "additionalProperties": False,
                                },
                            }
                        },
                        "required": ["suggestions"],
                        "additionalProperties": False,
                    },
                },
            },
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You help PlateMap users choose a restaurant (within 5 miles) where their plate came from. "
                        "Rank up to 6 best spots from the provided Google Places list and write a short "
                        "one-line note (under 14 words) about what they're known for."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps({
                        "user_coords": {"lat": lat, "lng": lng},
                        "max_radius_miles": NEAR_ME_MAX_MILES,
                        "category_filter": category_filter or "any",
                        "nearby_places": compact_places,
                    }),
                },
            ],
        )
        ai_picks = json.loads(response.choices[0].message.content).get("suggestions", [])
    except Exception:
        ai_picks = []

    by_name = {p["name"].lower(): p for p in places}
    enriched = []
    seen = set()

    for pick in ai_picks[:6]:
        matched = by_name.get((pick.get("name") or "").strip().lower())
        if matched and matched["name"].lower() not in seen:
            seen.add(matched["name"].lower())
            enriched.append({
                **matched,
                "category": pick.get("category") or matched["category"],
                "tip": pick.get("tip") or f"Popular spot for plates at {matched['name']}.",
            })

    for p in places:
        if len(enriched) >= 6:
            break
        if p["name"].lower() not in seen:
            seen.add(p["name"].lower())
            enriched.append({
                **p,
                "tip": f"Popular spot for plates at {p['name']}.",
            })

    return enriched


def get_nearby_restaurant_suggestions(lat: float, lng: float, category_filter: str = ""):
    places = find_nearby_restaurants_places(lat, lng, radius_meters=NEAR_ME_RADIUS_METERS)
    return curate_nearby_restaurants_ai(places, lat, lng, category_filter=category_filter)


def analyze_dish_with_vision(filepath: str, restaurant_info=None):
    if not client:
        raise RuntimeError("OPENAI_API_KEY is missing from your .env file.")

    with open(filepath, "rb") as f:
        b64_image = base64.b64encode(f.read()).decode("utf-8")

    place_context = (
        f"This photo was taken at {restaurant_info['name']} ({restaurant_info.get('address', '')}). "
        "Match it to their most likely menu item."
        if restaurant_info
        else "Restaurant location is unknown. Identify the dish from the photo."
    )

    prompt = f"""
    {place_context}
    Return ONLY a valid JSON object with this exact structure:
    {{
      "dish_name": "Name of the menu item",
      "category": "Short category like Burgers, Wings, Ramen, Tacos, Breakfast, Salad",
      "ingredients": [
        {{
          "name": "Singular item name (e.g. 'Buffalo Chicken Wing')",
          "qty": 8,
          "unit_cal": 85,
          "unit_protein": 7,
          "unit_carbs": 1,
          "unit_fat": 6
        }}
      ]
    }}
    For countable items (wings, eggs, tacos, slices), set qty to the visible count and macros PER SINGLE UNIT.
    """

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_image}"}},
            ],
        }],
    )
    return json.loads(response.choices[0].message.content)


def estimate_quick_meal_ai(description: str):
    if not client:
        raise RuntimeError("OPENAI_API_KEY is missing from your .env file.")

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        messages=[{
            "role": "user",
            "content": f"""
            Estimate calories and macros for this meal entry: "{description}".
            If exact portions aren't specified, use realistic standard portions and note your assumption briefly.
            Return ONLY valid JSON with this exact structure:
            {{
              "name": "Clean meal title",
              "calories": 450,
              "protein": 28,
              "carbs": 42,
              "fat": 16,
              "assumption": "Short note on assumed serving size"
            }}
            """
        }],
    )
    data = json.loads(response.choices[0].message.content)
    return {
        "name": (data.get("name") or description).strip()[:120],
        "calories": max(0, int(round(float(data.get("calories") or 0)))),
        "protein": max(0, int(round(float(data.get("protein") or 0)))),
        "carbs": max(0, int(round(float(data.get("carbs") or 0)))),
        "fat": max(0, int(round(float(data.get("fat") or 0)))),
        "assumption": (data.get("assumption") or "").strip()[:140],
    }


def estimate_ingredient_ai(description: str):
    if not client:
        return {"cal": 100, "protein": 4, "carbs": 12, "fat": 4}
    response = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        max_tokens=140,
        messages=[{
            "role": "user",
            "content": (
                f"Estimate realistic calories and macros for a single serving/unit of this ingredient or side: '{description}'. "
                "Return ONLY JSON: {\"cal\": 120, \"protein\": 5, \"carbs\": 14, \"fat\": 4}"
            )
        }]
    )
    data = json.loads(response.choices[0].message.content)
    return {
        "cal": max(0, int(round(float(data.get("cal") or 0)))),
        "protein": max(0, int(round(float(data.get("protein") or 0)))),
        "carbs": max(0, int(round(float(data.get("carbs") or 0)))),
        "fat": max(0, int(round(float(data.get("fat") or 0)))),
    }


def get_totals(meal):
    mult = float(meal.get("multiplier", 1.0))
    ingredients = meal.get("ingredients", [])
    cal = sum(i["unit_cal"] * i["qty"] for i in ingredients if i["checked"])
    pro = sum(i["unit_protein"] * i["qty"] for i in ingredients if i["checked"])
    carbs = sum(i["unit_carbs"] * i["qty"] for i in ingredients if i["checked"])
    fat = sum(i["unit_fat"] * i["qty"] for i in ingredients if i["checked"])
    return int(round(cal * mult)), int(round(pro * mult)), int(round(carbs * mult)), int(round(fat * mult))


def render_checklist(meal):
    cal, pro, carbs, fat = get_totals(meal)
    return render_template(
        "partials/checklist.html",
        meal=meal,
        total_cal=cal,
        total_pro=pro,
        total_carbs=carbs,
        total_fat=fat,
    )


@app.context_processor
def inject_user_and_seo_context():
    uid = current_user_id()
    base_url = get_site_base_url()
    noindex = request.path in SEO_NOINDEX_PATHS
    seo_defaults = {
        "site_base_url": base_url,
        "canonical_url": canonical_url_for_request(),
        "seo_noindex": noindex,
        **seo_meta_for_request(),
    }

    today = datetime.now().strftime("%Y-%m-%d")
    if not uid:
        guest_cal = sum(int(i.get("calories") or 0) for i in get_guest_lite_entries(today))
        return {
            **seo_defaults,
            "current_user": None,
            "is_admin": False,
            "daily_calories": guest_cal,
            "daily_goal": 2000,
            "remaining_calories": max(0, 2000 - guest_cal),
        }

    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if not user:
            session.clear()
            guest_cal = sum(int(i.get("calories") or 0) for i in get_guest_lite_entries(today))
            return {
                **seo_defaults,
                "current_user": None,
                "is_admin": False,
                "daily_calories": guest_cal,
                "daily_goal": 2000,
                "remaining_calories": max(0, 2000 - guest_cal),
            }
        cal = conn.execute(
            "SELECT COALESCE(SUM(calories), 0) FROM daily_log WHERE user_id = ? AND log_date = ?",
            (uid, today)
        ).fetchone()[0]
    goal = user["daily_goal"]
    return {
        **seo_defaults,
        "current_user": user["username"],
        "is_admin": user["username"].strip().lower() in ADMIN_USERNAMES,
        "daily_calories": cal,
        "daily_goal": goal,
        "remaining_calories": max(0, goal - cal),
    }


# --- FEED + FITS MY MACROS + MAP VIEW + HTMX SOCIAL ---
@app.route("/", methods=["GET", "HEAD"])
def feed():
    q = request.args.get("location", "").strip().lower()
    cat = request.args.get("category", "").strip()
    fits_macros = request.args.get("fits_macros") == "1"
    user_lat = request.args.get("lat", type=float)
    user_lng = request.args.get("lng", type=float)
    uid = current_user_id()
    today = datetime.now().strftime("%Y-%m-%d")

    with get_db() as conn:
        rows = conn.execute("SELECT * FROM public_feed ORDER BY id DESC").fetchall()
        posts = enrich_posts(conn, rows, uid)

        remaining_cal = 2000
        if uid:
            u = conn.execute("SELECT daily_goal FROM users WHERE id = ?", (uid,)).fetchone()
            logged = conn.execute(
                "SELECT COALESCE(SUM(calories), 0) FROM daily_log WHERE user_id = ? AND log_date = ?",
                (uid, today)
            ).fetchone()[0]
            remaining_cal = max(0, (u["daily_goal"] if u else 2000) - logged)
        else:
            guest_cal = sum(int(i.get("calories") or 0) for i in get_guest_lite_entries(today))
            remaining_cal = max(0, 2000 - guest_cal)

    if q:
        posts = [p for p in posts if q in p["location"].lower() or q in p["dish"].lower() or q in p["restaurant"].lower()]
    if cat:
        posts = [p for p in posts if p["category"].lower() == cat.lower()]
    if fits_macros:
        posts = [p for p in posts if p["calories"] <= remaining_cal]

    near_me = user_lat is not None and user_lng is not None
    if near_me:
        within_5_mi = []
        for p in posts:
            if p.get("lat") is not None and p.get("lng") is not None:
                dist = haversine_miles(user_lat, user_lng, p["lat"], p["lng"])
                if dist <= NEAR_ME_MAX_MILES:
                    p["distance_mi"] = dist
                    within_5_mi.append(p)
        within_5_mi.sort(key=lambda x: x["distance_mi"])
        posts = within_5_mi

    nearby_suggestions = []
    if near_me and not posts:
        nearby_suggestions = get_nearby_restaurant_suggestions(user_lat, user_lng, category_filter=cat)

    return render_template(
        "feed.html",
        posts=posts,
        query=q,
        active_category=cat,
        fits_macros=fits_macros,
        near_me=near_me,
        nearby_suggestions=nearby_suggestions,
    )


@app.route("/feed/post-place", methods=["POST"])
@login_required
def post_nearby_place():
    uid = current_user_id()
    restaurant = (request.form.get("restaurant") or "").strip() or "Local Restaurant"
    dish = (request.form.get("dish") or "").strip() or "Plate Check-In"
    location = (request.form.get("location") or "").strip() or "Nearby"
    category = (request.form.get("category") or "Food").strip() or "Food"
    rating = normalize_star_rating(request.form.get("rating"), default=4.5)
    calories = max(0, int(round(float(request.form.get("calories") or 0))))
    protein = max(0, int(round(float(request.form.get("protein") or 0))))
    carbs = max(0, int(round(float(request.form.get("carbs") or 0))))
    fat = max(0, int(round(float(request.form.get("fat") or 0))))
    lat = request.form.get("lat", type=float)
    lng = request.form.get("lng", type=float)
    photo_url = (request.form.get("photo_url") or "").strip() or "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=600&q=80"

    q_str = quote(f"{restaurant} {location}")
    website = f"https://www.google.com/maps/search/?api=1&query={q_str}"
    directions_url = f"https://www.google.com/maps/dir/?api=1&destination={q_str}"

    with get_db() as conn:
        conn.execute("""
            INSERT INTO public_feed (user_id, author, dish, restaurant, location, category, rating, calories, protein, carbs, fat, photo_url, website, directions_url, lat, lng)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            uid, session.get("username", "You"), dish, restaurant, location,
            category, rating, calories, protein, carbs, fat,
            photo_url, website, directions_url, lat, lng
        ))
        conn.commit()
    log_engagement_event("post_nearby_place", f"{restaurant}: {dish}", "/")
    return redirect(url_for("feed"))


def render_single_card(post_id):
    uid = current_user_id()
    with get_db() as conn:
        row = conn.execute("SELECT * FROM public_feed WHERE id = ?", (post_id,)).fetchone()
        if not row:
            return ""
        post = enrich_posts(conn, [row], uid)[0]
    return render_template("partials/post_card.html", post=post)


@app.route("/feed/like/<int:post_id>", methods=["POST"])
@login_required
def toggle_like(post_id):
    uid = current_user_id()
    with get_db() as conn:
        exists = conn.execute("SELECT 1 FROM post_likes WHERE user_id = ? AND post_id = ?", (uid, post_id)).fetchone()
        if exists:
            conn.execute("DELETE FROM post_likes WHERE user_id = ? AND post_id = ?", (uid, post_id))
            action = "unlike_post"
        else:
            conn.execute("INSERT INTO post_likes (user_id, post_id) VALUES (?, ?)", (uid, post_id))
            action = "like_post"
        conn.commit()
    log_engagement_event(action, f"post:{post_id}", "/")
    if request.headers.get("HX-Request"):
        return render_single_card(post_id)
    return redirect(request.referrer or url_for("feed"))


@app.route("/feed/save/<int:post_id>", methods=["POST"])
@login_required
def toggle_save(post_id):
    uid = current_user_id()
    with get_db() as conn:
        exists = conn.execute("SELECT 1 FROM saved_plates WHERE user_id = ? AND post_id = ?", (uid, post_id)).fetchone()
        if exists:
            conn.execute("DELETE FROM saved_plates WHERE user_id = ? AND post_id = ?", (uid, post_id))
            action = "unsave_plate"
        else:
            conn.execute("INSERT INTO saved_plates (user_id, post_id) VALUES (?, ?)", (uid, post_id))
            action = "save_want_to_try"
        conn.commit()
    log_engagement_event(action, f"post:{post_id}", "/")
    if request.headers.get("HX-Request"):
        return render_single_card(post_id)
    return redirect(request.referrer or url_for("feed"))


@app.route("/feed/comment/<int:post_id>", methods=["POST"])
@login_required
def add_comment(post_id):
    body = request.form.get("body", "").strip()
    if body:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO post_comments (post_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                (post_id, session.get("username", "You"), body, datetime.now().strftime("%b %d, %I:%M %p"))
            )
            conn.commit()
        log_engagement_event("comment_post", f"post:{post_id}", "/")
    if request.headers.get("HX-Request"):
        return render_single_card(post_id)
    return redirect(request.referrer or url_for("feed"))


@app.route("/my-plates")
@login_required
def my_plates():
    tab = request.args.get("tab", "saved")
    uid = current_user_id()
    with get_db() as conn:
        saved_rows = conn.execute("""
            SELECT p.* FROM public_feed p
            JOIN saved_plates s ON p.id = s.post_id
            WHERE s.user_id = ? ORDER BY p.id DESC
        """, (uid,)).fetchall()
        posted_rows = conn.execute("SELECT * FROM public_feed WHERE user_id = ? ORDER BY id DESC", (uid,)).fetchall()
        saved_posts = enrich_posts(conn, saved_rows, uid)
        posted_posts = enrich_posts(conn, posted_rows, uid)
    return render_template("my_plates.html", tab=tab, saved_posts=saved_posts, posted_posts=posted_posts)


@app.route("/my-plates/note/<int:post_id>", methods=["POST"])
@login_required
def update_try_note(post_id):
    note = request.form.get("note", "").strip()
    with get_db() as conn:
        conn.execute(
            "UPDATE saved_plates SET note = ? WHERE user_id = ? AND post_id = ?",
            (note, current_user_id(), post_id)
        )
        conn.commit()
    log_engagement_event("update_try_note", f"post:{post_id}", "/my-plates")
    return redirect(url_for("my_plates", tab="saved"))


@app.route("/feed/delete/<int:post_id>", methods=["POST"])
@login_required
def delete_post(post_id):
    with get_db() as conn:
        conn.execute("DELETE FROM post_comments WHERE post_id = ?", (post_id,))
        conn.execute("DELETE FROM post_likes WHERE post_id = ?", (post_id,))
        conn.execute("DELETE FROM saved_plates WHERE post_id = ?", (post_id,))
        conn.execute("DELETE FROM public_feed WHERE id = ? AND user_id = ?", (post_id, current_user_id()))
        conn.commit()
    log_engagement_event("delete_post", f"post:{post_id}", "/my-plates")
    return redirect(url_for("my_plates", tab="posted"))


@app.route("/feed/log/<int:post_id>", methods=["POST"])
def log_from_feed(post_id):
    uid = current_user_id()
    dish_label = f"post:{post_id}"
    with get_db() as conn:
        post = conn.execute("SELECT * FROM public_feed WHERE id = ?", (post_id,)).fetchone()
        if post:
            dish_label = post["dish"]
            if uid:
                conn.execute("""
                    INSERT INTO daily_log (user_id, name, restaurant, meal_slot, calories, protein, carbs, fat, log_date, log_time)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    uid, post["dish"], post["restaurant"], default_meal_slot(),
                    post["calories"], post["protein"], post["carbs"], post["fat"],
                    datetime.now().strftime("%Y-%m-%d"), datetime.now().strftime("%I:%M %p")
                ))
                conn.commit()
            else:
                today = datetime.now().strftime("%Y-%m-%d")
                add_guest_lite_entry(today, {
                    "id": uuid.uuid4().hex,
                    "name": post["dish"],
                    "restaurant": post["restaurant"],
                    "meal_slot": default_meal_slot(),
                    "calories": int(post["calories"] or 0),
                    "protein": int(post["protein"] or 0),
                    "carbs": int(post["carbs"] or 0),
                    "fat": int(post["fat"] or 0),
                    "log_time": datetime.now().strftime("%I:%M %p"),
                    "assumption": f"From {post['restaurant']}",
                })
    log_engagement_event("log_from_feed", dish_label, "/")
    return redirect(url_for("tracker"))


# --- LOG PAGE, BARCODE LOOKUP, RECENT MEALS & RECIPES (OPEN TO GUESTS) ---
@app.route("/log")
def log_page():
    uid = current_user_id()
    session["current_meal"] = {
        "name": "", "restaurant": "", "website": "", "category": "Food",
        "photo_url": "", "photo_filepath": "", "ai_enhanced": False,
        "meal_slot": default_meal_slot(), "multiplier": 1.0,
        "lat": None, "lng": None, "ingredients": [],
    }
    favorites = []
    recents = []
    if uid:
        with get_db() as conn:
            favorites = conn.execute(
                "SELECT * FROM daily_log WHERE user_id = ? AND is_favorite = 1 GROUP BY name ORDER BY id DESC LIMIT 6", (uid,)
            ).fetchall()
            recents = conn.execute(
                "SELECT * FROM daily_log WHERE user_id = ? GROUP BY name ORDER BY id DESC LIMIT 6", (uid,)
            ).fetchall()
    return render_template("log.html", favorites=favorites, recents=recents)


@app.route("/lookup-barcode", methods=["POST"])
def lookup_barcode():
    code = request.form.get("barcode", "").strip()
    if not code:
        return "<p class='text-xs text-red-500'>Enter a barcode number.</p>"
    try:
        resp = requests.get(f"https://world.openfoodfacts.org/api/v2/product/{code}.json", timeout=5)
        data = resp.json()
        if data.get("status") != 1:
            return "<p class='text-xs text-red-500'>Product not found in Open Food Facts.</p>"
        prod = data["product"]
        nutr = prod.get("nutriments", {})
        name = prod.get("product_name", "Packaged Item")
        cal = int(round(nutr.get("energy-kcal_serving") or nutr.get("energy-kcal_100g") or 0))
        pro = int(round(nutr.get("proteins_serving") or nutr.get("proteins_100g") or 0))
        carbs = int(round(nutr.get("carbohydrates_serving") or nutr.get("carbohydrates_100g") or 0))
        fat = int(round(nutr.get("fat_serving") or nutr.get("fat_100g") or 0))
        serving = prod.get("serving_size") or "1 serving"

        session["current_meal"] = {
            "name": name, "restaurant": "Packaged", "website": "", "category": "Snack",
            "photo_url": "", "photo_filepath": "", "ai_enhanced": False,
            "meal_slot": default_meal_slot(), "multiplier": 1.0,
            "lat": None, "lng": None,
            "ingredients": [{
                "name": f"{name} ({serving})", "qty": 1,
                "unit_cal": cal, "unit_protein": pro, "unit_carbs": carbs, "unit_fat": fat, "checked": True
            }],
        }
        log_engagement_event("barcode_lookup", name, "/log")
        return render_checklist(session["current_meal"])
    except Exception as e:
        return f"<p class='text-xs text-red-500'>Barcode lookup failed: {e}</p>"


@app.route("/quick-log/<int:meal_id>", methods=["POST"])
def quick_log(meal_id):
    uid = current_user_id()
    if not uid:
        return redirect(url_for("login", next=url_for("log_page")))
    scale = float(request.form.get("scale", 1.0))
    label = " (Leftovers)" if scale < 1.0 else ""
    logged_name = f"meal:{meal_id}"
    with get_db() as conn:
        m = conn.execute("SELECT * FROM daily_log WHERE id = ? AND user_id = ?", (meal_id, uid)).fetchone()
        if m:
            logged_name = f"{m['name']}{label}"
            conn.execute("""
                INSERT INTO daily_log (user_id, name, restaurant, meal_slot, calories, protein, carbs, fat, log_date, log_time, is_favorite)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                uid, logged_name, m["restaurant"], default_meal_slot(),
                int(round(m["calories"] * scale)), int(round(m["protein"] * scale)),
                int(round(m["carbs"] * scale)), int(round(m["fat"] * scale)),
                datetime.now().strftime("%Y-%m-%d"), datetime.now().strftime("%I:%M %p"), m["is_favorite"]
            ))
            conn.commit()
    log_engagement_event("quick_log_leftovers" if scale < 1.0 else "quick_log", logged_name, "/log")
    return redirect(url_for("tracker"))


@app.route("/api/nearby-restaurants")
def api_nearby_restaurants():
    lat = request.args.get("lat", type=float)
    lng = request.args.get("lng", type=float)
    if lat is None or lng is None:
        return jsonify({"places": []})
    places = find_nearby_restaurants_places(lat, lng, radius_meters=NEAR_ME_RADIUS_METERS, limit=6)
    return jsonify({"places": places})


@app.route("/api/suggest-restaurants")
def api_suggest_restaurants():
    lat = request.args.get("lat", type=float)
    lng = request.args.get("lng", type=float)
    location_q = (request.args.get("location") or "").strip()

    places = []
    center_lat, center_lng = lat, lng

    if location_q and GOOGLE_PLACES_API_KEY:
        try:
            url = "https://places.googleapis.com/v1/places:searchText"
            headers = {
                "Content-Type": "application/json",
                "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
                "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.websiteUri,places.googleMapsUri,places.location",
            }
            payload = {
                "textQuery": f"restaurants in {location_q}",
                "includedType": "restaurant",
                "maxResultCount": 8,
            }
            if lat is not None and lng is not None:
                payload["locationBias"] = {
                    "circle": {
                        "center": {"latitude": lat, "longitude": lng},
                        "radius": NEAR_ME_RADIUS_METERS,
                    }
                }
            resp = requests.post(url, headers=headers, json=payload, timeout=6)
            if resp.ok:
                for p in resp.json().get("places", []):
                    loc = p.get("location", {})
                    p_lat = loc.get("latitude")
                    p_lng = loc.get("longitude")
                    if center_lat is None and p_lat is not None:
                        center_lat, center_lng = p_lat, p_lng
                    name = (p.get("displayName") or {}).get("text") or "Local Restaurant"
                    address = p.get("formattedAddress") or location_q
                    dist = (
                        haversine_miles(center_lat, center_lng, p_lat, p_lng)
                        if center_lat is not None and center_lng is not None and p_lat is not None and p_lng is not None
                        else None
                    )
                    if dist is not None and dist > NEAR_ME_MAX_MILES:
                        continue
                    places.append({
                        "name": name,
                        "address": address,
                        "category": "Restaurant",
                        "website": p.get("googleMapsUri") or p.get("websiteUri") or "",
                        "lat": p_lat,
                        "lng": p_lng,
                        "distance_mi": dist,
                    })
        except Exception as e:
            print(f"Restaurant suggestion text search failed: {e}")
    elif lat is not None and lng is not None:
        places = find_nearby_restaurants_places(lat, lng, radius_meters=NEAR_ME_RADIUS_METERS, limit=8)

    curated = curate_nearby_restaurants_ai(
        places,
        center_lat if center_lat is not None else 0.0,
        center_lng if center_lng is not None else 0.0,
        category_filter=location_q,
    )
    return jsonify({"restaurants": curated})


@app.route("/search-restaurants")
def search_restaurants():
    q = request.args.get("rest_q", "").strip()
    if len(q) < 2:
        return ""
    results = []
    if GOOGLE_PLACES_API_KEY:
        try:
            url = "https://places.googleapis.com/v1/places:searchText"
            headers = {
                "Content-Type": "application/json",
                "X-Goog-Api-Key": GOOGLE_PLACES_API_KEY,
                "X-Goog-FieldMask": "places.displayName,places.formattedAddress,places.websiteUri,places.googleMapsUri,places.location",
            }
            resp = requests.post(url, headers=headers, json={"textQuery": q, "maxResultCount": 4}, timeout=5)
            if resp.ok:
                for p in resp.json().get("places", []):
                    loc = p.get("location", {})
                    results.append({
                        "name": p.get("displayName", {}).get("text", q),
                        "address": p.get("formattedAddress", ""),
                        "website": p.get("websiteUri") or p.get("googleMapsUri", ""),
                        "lat": loc.get("latitude", ""),
                        "lng": loc.get("longitude", ""),
                    })
        except Exception:
            pass

    html = '<div class="bg-white border border-gray-200 rounded-xl divide-y divide-gray-100 shadow-md overflow-hidden mt-1">'
    for r in results:
        payload_json = json.dumps(r).replace("'", "&#39;")
        html += f"""
        <button type="button" onclick='pickRestaurant({payload_json})'
          class="w-full text-left px-3 py-2 text-xs hover:bg-orange-50 flex flex-col">
          <span class="font-bold text-gray-900">{r['name']}</span>
          <span class="text-gray-400 truncate">{r['address']}</span>
        </button>"""
    manual_json = json.dumps({"name": q, "address": "", "website": "", "lat": "", "lng": ""}).replace("'", "&#39;")
    html += f"""
        <button type="button" onclick='pickRestaurant({manual_json})'
          class="w-full text-left px-3 py-2 text-xs bg-stone-50 hover:bg-orange-50 font-semibold text-orange-600">
          ➕ Add "{q}" manually
        </button></div>"""
    return html


@app.route("/search-meals")
def search_meals():
    q = request.args.get("q", "").strip()
    if len(q) < 2:
        return ""
    uid = current_user_id()
    local_matches = []
    if uid:
        with get_db() as conn:
            rows = conn.execute(
                "SELECT name FROM meal_templates WHERE user_id = ? AND LOWER(name) LIKE ?",
                (uid, f"%{q.lower()}%")
            ).fetchall()
        local_matches = [r["name"] for r in rows]

    ai_matches = []
    if client:
        allowed, _ = check_and_record_ai_quota()
        if allowed:
            try:
                resp = client.chat.completions.create(
                    model="gpt-4o-mini",
                    response_format={"type": "json_object"},
                    max_tokens=100,
                    messages=[{
                        "role": "user",
                        "content": (
                            f"User is typing a home meal to log calories: '{q}'. "
                            "Predict 4 common, specific meal names. "
                            "Return ONLY JSON: {\"suggestions\": [\"Meal 1\", \"Meal 2\", \"Meal 3\", \"Meal 4\"]}"
                        )
                    }]
                )
                ai_matches = json.loads(resp.choices[0].message.content).get("suggestions", [])
            except Exception:
                ai_matches = []
    combined = list(dict.fromkeys(local_matches + ai_matches))[:5]
    return render_template("partials/meal_suggestions.html", matches=combined)


@app.route("/select-meal", methods=["POST"])
def select_meal():
    meal_name = request.form.get("meal_name", "").strip()
    if not meal_name:
        return ""
    uid = current_user_id()

    cached = None
    if uid:
        with get_db() as conn:
            cached = conn.execute(
                "SELECT ingredients_json FROM meal_templates WHERE user_id = ? AND name = ?",
                (uid, meal_name)
            ).fetchone()

    if cached:
        ingredients = json.loads(cached["ingredients_json"])
    elif client:
        allowed, err = check_and_record_ai_quota()
        if not allowed:
            return f"<p class='text-sm text-red-500'>{err}</p>"
        try:
            resp = client.chat.completions.create(
                model="gpt-4o-mini",
                response_format={"type": "json_object"},
                messages=[{
                    "role": "user",
                    "content": f"""
                    Break down the home meal '{meal_name}' into 3 to 6 editable ingredients.
                    For countable items (eggs, slices of bread, strips of bacon), set qty to the count and macros PER SINGLE UNIT.
                    Return ONLY valid JSON:
                    {{"ingredients": [{{"name": "Slice of White Bread", "qty": 2, "unit_cal": 80, "unit_protein": 3, "unit_carbs": 15, "unit_fat": 1}}]}}
                    """
                }]
            )
            data = json.loads(resp.choices[0].message.content)
            ingredients = [
                {
                    "name": item["name"],
                    "qty": max(1, int(item.get("qty", 1))),
                    "unit_cal": int(item.get("unit_cal", 0)),
                    "unit_protein": int(item.get("unit_protein", 0)),
                    "unit_carbs": int(item.get("unit_carbs", 0)),
                    "unit_fat": int(item.get("unit_fat", 0)),
                    "checked": True,
                }
                for item in data.get("ingredients", [])
            ]
            if uid:
                with get_db() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO meal_templates (user_id, name, ingredients_json) VALUES (?, ?, ?)",
                        (uid, meal_name, json.dumps(ingredients))
                    )
                    conn.commit()
        except Exception as e:
            return f"<p class='text-sm text-red-500'>Could not build checklist: {e}</p>"
    else:
        return "<p class='text-sm text-red-500'>OPENAI_API_KEY is missing from .env.</p>"

    session["current_meal"] = {
        "name": meal_name, "restaurant": "At Home", "website": "", "category": "Home",
        "photo_url": "", "photo_filepath": "", "ai_enhanced": False,
        "meal_slot": default_meal_slot(), "multiplier": 1.0,
        "lat": None, "lng": None, "ingredients": ingredients,
    }
    log_engagement_event("select_home_meal", meal_name, "/log")
    return render_checklist(session["current_meal"])


@app.route("/analyze-photo", methods=["POST"])
def analyze_photo():
    allowed, err = check_and_record_ai_quota()
    if not allowed:
        return f"<p class='text-sm text-red-500'>{err}</p>"

    file = request.files.get("photo")
    if not file or not file.filename:
        return "<p class='text-sm text-red-500'>Please upload a photo first.</p>"

    ext = os.path.splitext(file.filename)[1] or ".jpg"
    filename = f"{uuid.uuid4().hex}{ext}"
    filepath = os.path.join(UPLOAD_FOLDER, filename)
    file.save(filepath)

    manual_name = request.form.get("manual_restaurant", "").strip()
    lat = request.form.get("lat")
    lng = request.form.get("lng")

    restaurant_info = None
    if manual_name:
        restaurant_info = {
            "name": manual_name,
            "address": request.form.get("manual_address", ""),
            "website": request.form.get("manual_website", ""),
            "lat": float(request.form.get("manual_lat")) if request.form.get("manual_lat") else (float(lat) if lat else None),
            "lng": float(request.form.get("manual_lng")) if request.form.get("manual_lng") else (float(lng) if lng else None),
        }
    elif lat and lng:
        try:
            restaurant_info = find_nearest_restaurant(float(lat), float(lng))
        except Exception:
            restaurant_info = None

    try:
        ai_data = analyze_dish_with_vision(filepath, restaurant_info)
        ingredients = [
            {
                "name": item["name"],
                "qty": max(1, int(item.get("qty", 1))),
                "unit_cal": int(item.get("unit_cal", 0)),
                "unit_protein": int(item.get("unit_protein", 0)),
                "unit_carbs": int(item.get("unit_carbs", 0)),
                "unit_fat": int(item.get("unit_fat", 0)),
                "checked": True,
            }
            for item in ai_data.get("ingredients", [])
        ]
        dish_name = ai_data.get("dish_name", "Identified Dish")
        category = ai_data.get("category", "Food")
    except Exception as e:
        return f"<p class='text-sm text-red-500'>AI analysis failed: {e}</p>"

    quick_pillow_polish(filepath)
    photo_url = url_for("uploaded_media", filename=filename)

    session["current_meal"] = {
        "name": dish_name,
        "restaurant": restaurant_info["name"] if restaurant_info else "Local Spot",
        "website": restaurant_info["website"] if restaurant_info else "",
        "location": restaurant_info.get("address", "") if restaurant_info else "",
        "category": category,
        "photo_url": photo_url,
        "photo_filepath": filepath,
        "ai_enhanced": False,
        "meal_slot": default_meal_slot(),
        "multiplier": 1.0,
        "lat": restaurant_info.get("lat") if restaurant_info else (float(lat) if lat else None),
        "lng": restaurant_info.get("lng") if restaurant_info else (float(lng) if lng else None),
        "ingredients": ingredients,
    }
    log_engagement_event("analyze_photo", dish_name, "/log")
    return render_checklist(session["current_meal"])


@app.route("/enhance-current-photo", methods=["POST"])
def enhance_current_photo():
    allowed, _ = check_and_record_ai_quota()
    meal = session.get("current_meal")
    if allowed and meal and meal.get("photo_filepath") and os.path.exists(meal["photo_filepath"]):
        if enhance_food_photo_ai(meal["photo_filepath"]):
            meal["ai_enhanced"] = True
            base_url = meal["photo_url"].split("?")[0]
            meal["photo_url"] = f"{base_url}?v={uuid.uuid4().hex[:6]}"
            session["current_meal"] = meal
            log_engagement_event("enhance_photo_ai", meal.get("name", ""), "/log")
    return render_checklist(meal)


@app.route("/toggle-ingredient/<int:idx>", methods=["POST"])
def toggle_ingredient(idx):
    meal = session.get("current_meal", {"ingredients": []})
    if 0 <= idx < len(meal["ingredients"]):
        meal["ingredients"][idx]["checked"] = not meal["ingredients"][idx]["checked"]
        session["current_meal"] = meal
    return render_checklist(meal)


@app.route("/step-ingredient/<int:idx>/<delta>", methods=["POST"])
def step_ingredient(idx, delta):
    meal = session.get("current_meal", {"ingredients": []})
    if 0 <= idx < len(meal["ingredients"]):
        meal["ingredients"][idx]["qty"] = max(1, meal["ingredients"][idx]["qty"] + int(delta))
        meal["ingredients"][idx]["checked"] = True
        session["current_meal"] = meal
    return render_checklist(meal)


@app.route("/set-multiplier", methods=["POST"])
def set_multiplier():
    meal = session.get("current_meal", {"ingredients": []})
    try:
        meal["multiplier"] = float(request.form.get("multiplier", 1.0))
    except ValueError:
        meal["multiplier"] = 1.0
    session["current_meal"] = meal
    return render_checklist(meal)


@app.route("/search-ingredients")
def search_ingredients():
    q = request.args.get("ing_q", "").strip()
    if len(q) < 2 or not client:
        return ""
    allowed, _ = check_and_record_ai_quota()
    if not allowed:
        return ""
    try:
        resp = client.chat.completions.create(
            model="gpt-4o-mini",
            response_format={"type": "json_object"},
            max_tokens=180,
            messages=[{
                "role": "user",
                "content": (
                    f"User wants to add a single ingredient or side to their meal: '{q}'. "
                    "Return 3 realistic portion matches with calories, protein, carbs, and fat. "
                    "Return ONLY JSON: {\"matches\": [{\"name\": \"2 tbsp Ranch Dressing\", \"cal\": 140, \"protein\": 0, \"carbs\": 2, \"fat\": 14}]}"
                )
            }]
        )
        matches = json.loads(resp.choices[0].message.content).get("matches", [])
    except Exception:
        matches = []
    return render_template("partials/ingredient_suggestions.html", matches=matches)


@app.route("/add-ingredient", methods=["POST"])
def add_ingredient():
    meal = session.get("current_meal", {
        "name": "Custom Meal", "restaurant": "At Home", "website": "", "category": "Home",
        "photo_url": "", "photo_filepath": "", "ai_enhanced": False,
        "meal_slot": default_meal_slot(), "multiplier": 1.0, "ingredients": []
    })
    ing_name = (request.form.get("name") or "").strip() or "Extra Item"
    raw_cal = request.form.get("cal")
    raw_pro = request.form.get("protein")
    raw_carbs = request.form.get("carbs")
    raw_fat = request.form.get("fat")

    if raw_cal is None or str(raw_cal).strip() == "":
        allowed, _ = check_and_record_ai_quota()
        est = estimate_ingredient_ai(ing_name) if allowed else {"cal": 100, "protein": 4, "carbs": 12, "fat": 4}
        cal_val = est["cal"]
        pro_val = int(round(float(raw_pro))) if raw_pro not in (None, "") else est["protein"]
        carbs_val = int(round(float(raw_carbs))) if raw_carbs not in (None, "") else est["carbs"]
        fat_val = int(round(float(raw_fat))) if raw_fat not in (None, "") else est["fat"]
    else:
        cal_val = max(0, int(round(float(raw_cal or 0))))
        pro_val = max(0, int(round(float(raw_pro or 0))))
        carbs_val = max(0, int(round(float(raw_carbs or 0))))
        fat_val = max(0, int(round(float(raw_fat or 0))))

    meal["ingredients"].append({
        "name": ing_name,
        "qty": 1,
        "unit_cal": cal_val,
        "unit_protein": pro_val,
        "unit_carbs": carbs_val,
        "unit_fat": fat_val,
        "checked": True,
    })
    session["current_meal"] = meal
    return render_checklist(meal)


@app.route("/save-meal", methods=["POST"])
def save_meal():
    meal = session.get("current_meal")
    if not meal:
        return redirect(url_for("log_page"))

    uid = current_user_id()
    total_cal, total_pro, total_carbs, total_fat = get_totals(meal)
    dish_name = request.form.get("dish_name", "").strip() or meal.get("name") or "Logged Meal"
    restaurant = request.form.get("restaurant", "").strip() or meal.get("restaurant", "At Home")
    meal_slot = request.form.get("meal_slot") or default_meal_slot()
    shared_public = request.form.get("share_public") == "on" and bool(meal.get("photo_url"))

    if not uid:
        session["pending_meal_save"] = {
            "meal": meal,
            "form": request.form.to_dict(),
        }
        flash("Log in or create a free account to post to the feed and save your full meal log.")
        return redirect(url_for("login", next=url_for("tracker")))

    with get_db() as conn:
        if request.form.get("save_recipe") == "on":
            active_ings = [i for i in meal.get("ingredients", []) if i["checked"]]
            conn.execute(
                "INSERT OR REPLACE INTO meal_templates (user_id, name, ingredients_json) VALUES (?, ?, ?)",
                (uid, dish_name, json.dumps(active_ings))
            )

        conn.execute("""
            INSERT INTO daily_log (user_id, name, restaurant, meal_slot, calories, protein, carbs, fat, log_date, log_time)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            uid, dish_name, restaurant, meal_slot,
            total_cal, total_pro, total_carbs, total_fat,
            datetime.now().strftime("%Y-%m-%d"), datetime.now().strftime("%I:%M %p")
        ))

        if shared_public:
            location = request.form.get("location", "").strip() or meal.get("location") or "Nearby"
            q_str = quote(f"{restaurant} {location}")
            website = request.form.get("website", "").strip() or meal.get("website") or f"https://www.google.com/maps/search/?api=1&query={q_str}"
            directions_url = f"https://www.google.com/maps/dir/?api=1&destination={q_str}"
            star_rating = normalize_star_rating(request.form.get("rating"), default=4.5)
            conn.execute("""
                INSERT INTO public_feed (user_id, author, dish, restaurant, location, category, rating, calories, protein, carbs, fat, photo_url, website, directions_url, lat, lng)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                uid, session.get("username", "You"), dish_name, restaurant, location,
                request.form.get("category") or meal.get("category", "Food"),
                star_rating,
                total_cal, total_pro, total_carbs, total_fat,
                meal["photo_url"].split("?")[0], website, directions_url,
                meal.get("lat"), meal.get("lng")
            ))
        conn.commit()

    log_engagement_event("share_public_plate" if shared_public else "save_meal", dish_name, "/log")
    return redirect(url_for("tracker"))


@app.route("/api/quick-add-ai", methods=["POST"])
def api_quick_add_ai():
    payload = request.get_json(silent=True) or request.form or {}
    query = (payload.get("query") or "").strip()
    date_str = (payload.get("log_date") or datetime.now().strftime("%Y-%m-%d")).strip()
    meal_slot = (payload.get("meal_slot") or default_meal_slot()).strip()

    if not query:
        return jsonify({"error": "Type a meal or food item first."}), 400

    allowed, err = check_and_record_ai_quota()
    if not allowed:
        return jsonify({"error": err}), 429

    try:
        est = estimate_quick_meal_ai(query)
    except Exception as e:
        return jsonify({"error": f"Could not estimate meal: {e}"}), 502

    now_time = datetime.now().strftime("%I:%M %p")
    uid = current_user_id()

    if uid:
        with get_db() as conn:
            cur = conn.execute("""
                INSERT INTO daily_log (user_id, name, restaurant, meal_slot, calories, protein, carbs, fat, log_date, log_time)
                VALUES (?, ?, 'AI Quick Add', ?, ?, ?, ?, ?, ?, ?)
            """, (
                uid, est["name"], meal_slot,
                est["calories"], est["protein"], est["carbs"], est["fat"],
                date_str, now_time
            ))
            conn.commit()
            entry_id = cur.lastrowid
    else:
        entry_id = uuid.uuid4().hex
        add_guest_lite_entry(date_str, {
            "id": entry_id,
            "name": est["name"],
            "restaurant": "AI Quick Add",
            "meal_slot": meal_slot,
            "calories": est["calories"],
            "protein": est["protein"],
            "carbs": est["carbs"],
            "fat": est["fat"],
            "log_date": date_str,
            "log_time": now_time,
            "assumption": est["assumption"],
        })

    log_engagement_event("ai_quick_add", est["name"], "/tracker")
    return jsonify({
        "entry": {
            "id": entry_id,
            "name": est["name"],
            "calories": est["calories"],
            "protein": est["protein"],
            "carbs": est["carbs"],
            "fat": est["fat"],
            "meal_slot": meal_slot,
            "log_time": now_time,
            "assumption": est["assumption"],
        },
        "is_guest": uid is None,
    })


@app.route("/api/post-to-feed", methods=["POST"])
def api_post_to_feed():
    payload = request.get_json(silent=True) or request.form.to_dict() or {}
    uid = current_user_id()
    if not uid:
        session["pending_feed_post"] = payload
        return jsonify({
            "auth_required": True,
            "login_url": url_for("login", next=url_for("feed")),
        }), 401

    dish_name = (payload.get("name") or "").strip() or "Shared Plate"
    restaurant = (payload.get("restaurant") or "").strip() or "PlateMap"
    location = (payload.get("location") or "").strip() or "Nearby"
    q_str = quote(f"{restaurant} {location}")
    photo_url = (payload.get("photo_url") or "").strip() or "https://images.unsplash.com/photo-1546069901-ba9599a7e63c?w=600&q=80"
    star_rating = normalize_star_rating(payload.get("rating"), default=4.5)

    with get_db() as conn:
        conn.execute("""
            INSERT INTO public_feed (user_id, author, dish, restaurant, location, category, rating, calories, protein, carbs, fat, photo_url, website, directions_url, lat, lng)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            uid, session.get("username", "You"), dish_name, restaurant, location,
            payload.get("category") or "Food",
            star_rating,
            max(0, int(payload.get("calories") or 0)),
            max(0, int(payload.get("protein") or 0)),
            max(0, int(payload.get("carbs") or 0)),
            max(0, int(payload.get("fat") or 0)),
            photo_url.split("?")[0],
            f"https://www.google.com/maps/search/?api=1&query={q_str}",
            f"https://www.google.com/maps/dir/?api=1&destination={q_str}",
            None, None,
        ))
        conn.commit()
    log_engagement_event("share_public_plate", dish_name, "/tracker")
    return jsonify({"status": "posted", "redirect_url": url_for("feed")})


# --- TRACKER + CALENDAR + 14-DAY TREND CHART (LITE FOR GUESTS, FULL FOR USERS) ---
@app.route("/tracker")
def tracker():
    uid = current_user_id()
    date_str = request.args.get("date") or datetime.now().strftime("%Y-%m-%d")
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError:
        dt = datetime.now()
        date_str = dt.strftime("%Y-%m-%d")

    today_dt = datetime.now()
    today_str = today_dt.strftime("%Y-%m-%d")
    prev_date = (dt - timedelta(days=1)).strftime("%Y-%m-%d")
    next_date = (dt + timedelta(days=1)).strftime("%Y-%m-%d")
    is_today = date_str == today_str

    cal_year = request.args.get("year", type=int) or dt.year
    cal_month = request.args.get("month", type=int) or dt.month
    first_of_month = datetime(cal_year, cal_month, 1)
    prev_month_dt = first_of_month - timedelta(days=1)
    next_month_dt = (first_of_month + timedelta(days=32)).replace(day=1)

    if not uid:
        daily_goal, protein_goal, carbs_goal, fat_goal = 2000, 150, 200, 65
        meals = get_guest_lite_entries(date_str)
        all_guest = session.get("guest_lite_entries") or {}
        all_totals = {
            d_k: sum(int(i.get("calories") or 0) for i in d_items)
            for d_k, d_items in all_guest.items()
        }
        month_prefix = f"{cal_year:04d}-{cal_month:02d}-"
        month_totals = {k: v for k, v in all_totals.items() if k.startswith(month_prefix)}
        all_weights = {}
        water_glasses = 0
        weight = None
    else:
        with get_db() as conn:
            user = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if not user:
                session.clear()
                return redirect(url_for("tracker", date=date_str))

            daily_goal = user["daily_goal"]
            protein_goal = user["protein_goal"]
            carbs_goal = user["carbs_goal"]
            fat_goal = user["fat_goal"]

            rows = conn.execute(
                "SELECT * FROM daily_log WHERE user_id = ? AND log_date = ? ORDER BY id DESC", (uid, date_str)
            ).fetchall()
            metric = conn.execute(
                "SELECT * FROM daily_metrics WHERE user_id = ? AND log_date = ?", (uid, date_str)
            ).fetchone()
            water_glasses = metric["water_glasses"] if metric else 0
            weight = metric["weight"] if metric else None

            month_prefix = f"{cal_year:04d}-{cal_month:02d}-%"
            month_rows = conn.execute(
                "SELECT log_date, SUM(calories) as total_cal FROM daily_log WHERE user_id = ? AND log_date LIKE ? GROUP BY log_date",
                (uid, month_prefix)
            ).fetchall()
            month_totals = {r["log_date"]: r["total_cal"] for r in month_rows}

            all_days = conn.execute(
                "SELECT log_date, SUM(calories) as total_cal FROM daily_log WHERE user_id = ? GROUP BY log_date", (uid,)
            ).fetchall()
            all_totals = {r["log_date"]: r["total_cal"] for r in all_days}

            weight_rows = conn.execute(
                "SELECT log_date, weight FROM daily_metrics WHERE user_id = ? AND weight IS NOT NULL", (uid,)
            ).fetchall()
            all_weights = {r["log_date"]: r["weight"] for r in weight_rows}

        meals = [dict(r) for r in rows]

    chart_labels, chart_cals, chart_weights = [], [], []
    for i in range(13, -1, -1):
        d = today_dt - timedelta(days=i)
        k = d.strftime("%Y-%m-%d")
        chart_labels.append(d.strftime("%b %d"))
        chart_cals.append(all_totals.get(k, 0))
        chart_weights.append(all_weights.get(k, None))

    cal_obj = calendar.Calendar(firstweekday=6)
    calendar_weeks = []
    for week in cal_obj.monthdayscalendar(cal_year, cal_month):
        week_cells = []
        for day_num in week:
            if day_num == 0:
                week_cells.append(None)
            else:
                cell_date = f"{cal_year:04d}-{cal_month:02d}-{day_num:02d}"
                cal_val = month_totals.get(cell_date)
                status = "empty" if cal_val is None else ("met" if cal_val <= daily_goal else "over")
                week_cells.append({
                    "day": day_num, "date": cell_date, "calories": cal_val,
                    "status": status, "is_selected": cell_date == date_str
                })
        calendar_weeks.append(week_cells)

    streak = 0
    check_dt = today_dt if today_str in all_totals else today_dt - timedelta(days=1)
    while True:
        k = check_dt.strftime("%Y-%m-%d")
        if k in all_totals and all_totals[k] <= daily_goal:
            streak += 1
            check_dt -= timedelta(days=1)
        else:
            break

    last_7 = [(today_dt - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]
    logged_7 = [all_totals[d] for d in last_7 if d in all_totals]
    avg_7 = int(round(sum(logged_7) / len(logged_7))) if logged_7 else 0

    grouped = {slot: [] for slot in ["Breakfast", "Lunch", "Dinner", "Snack"]}
    for m in meals:
        slot = m.get("meal_slot") or "Lunch"
        grouped.setdefault(slot, []).append(m)

    total_cal = sum(int(m.get("calories") or 0) for m in meals)
    total_pro = sum(int(m.get("protein") or 0) for m in meals)
    total_carbs = sum(int(m.get("carbs") or 0) for m in meals)
    total_fat = sum(int(m.get("fat") or 0) for m in meals)

    return render_template(
        "tracker.html",
        is_guest=uid is None,
        grouped=grouped, total_count=len(meals),
        daily_calories=total_cal, daily_protein=total_pro, daily_carbs=total_carbs, daily_fat=total_fat,
        daily_goal=daily_goal, protein_goal=protein_goal, carbs_goal=carbs_goal, fat_goal=fat_goal,
        remaining=max(0, daily_goal - total_cal), over_by=max(0, total_cal - daily_goal),
        pct=int((total_cal / daily_goal) * 100) if daily_goal > 0 else 0,
        water_glasses=water_glasses, weight=weight, streak=streak, avg_7=avg_7,
        calendar_weeks=calendar_weeks, cal_month_label=first_of_month.strftime("%B %Y"),
        prev_month_year=prev_month_dt.year, prev_month_num=prev_month_dt.month,
        next_month_year=next_month_dt.year, next_month_num=next_month_dt.month,
        date_str=date_str, display_date="Today" if is_today else dt.strftime("%b %d, %Y"),
        prev_date=prev_date, next_date=next_date, is_today=is_today,
        chart_labels=chart_labels, chart_cals=chart_cals, chart_weights=chart_weights,
    )


@app.route("/tracker/goal", methods=["POST"])
@login_required
def update_goal():
    with get_db() as conn:
        conn.execute("""
            UPDATE users SET daily_goal = ?, protein_goal = ?, carbs_goal = ?, fat_goal = ? WHERE id = ?
        """, (
            max(800, int(request.form.get("daily_goal", 2000))),
            max(20, int(request.form.get("protein_goal", 150))),
            max(20, int(request.form.get("carbs_goal", 200))),
            max(15, int(request.form.get("fat_goal", 65))),
            current_user_id()
        ))
        conn.commit()
    log_engagement_event("update_goals", "", "/tracker")
    return redirect(request.referrer or url_for("tracker"))


@app.route("/tracker/quick-add", methods=["POST"])
def tracker_quick_add():
    uid = current_user_id()
    date_str = request.form.get("log_date") or datetime.now().strftime("%Y-%m-%d")
    item_name = request.form.get("name", "").strip()
    meal_slot = request.form.get("meal_slot") or default_meal_slot()

    if request.form.get("use_ai") == "1" and item_name:
        allowed, err = check_and_record_ai_quota()
        if not allowed:
            flash(err)
            return redirect(url_for("tracker", date=date_str))
        try:
            est = estimate_quick_meal_ai(item_name)
            name_val = est["name"]
            cal_val = est["calories"]
            pro_val = est["protein"]
            carbs_val = est["carbs"]
            fat_val = est["fat"]
        except Exception:
            name_val = item_name
            cal_val = max(0, int(request.form.get("calories") or 0))
            pro_val = max(0, int(request.form.get("protein") or 0))
            carbs_val = max(0, int(request.form.get("carbs") or 0))
            fat_val = max(0, int(request.form.get("fat") or 0))
    else:
        name_val = item_name or "Quick Entry"
        cal_val = max(0, int(request.form.get("calories") or 0))
        pro_val = max(0, int(request.form.get("protein") or 0))
        carbs_val = max(0, int(request.form.get("carbs") or 0))
        fat_val = max(0, int(request.form.get("fat") or 0))

    if uid:
        with get_db() as conn:
            conn.execute("""
                INSERT INTO daily_log (user_id, name, restaurant, meal_slot, calories, protein, carbs, fat, log_date, log_time)
                VALUES (?, ?, 'Quick Add', ?, ?, ?, ?, ?, ?, ?)
            """, (
                uid, name_val, meal_slot,
                cal_val, pro_val, carbs_val, fat_val,
                date_str, datetime.now().strftime("%I:%M %p")
            ))
            conn.commit()
    else:
        add_guest_lite_entry(date_str, {
            "id": uuid.uuid4().hex,
            "name": name_val,
            "restaurant": "Quick Add",
            "meal_slot": meal_slot,
            "calories": cal_val,
            "protein": pro_val,
            "carbs": carbs_val,
            "fat": fat_val,
            "log_date": date_str,
            "log_time": datetime.now().strftime("%I:%M %p"),
            "assumption": "",
        })

    log_engagement_event("quick_add", name_val, "/tracker")
    return redirect(url_for("tracker", date=date_str))


@app.route("/tracker/water", methods=["POST"])
@login_required
def update_water():
    uid = current_user_id()
    date_str = request.form.get("log_date") or datetime.now().strftime("%Y-%m-%d")
    delta = int(request.form.get("delta", 1))
    with get_db() as conn:
        row = conn.execute("SELECT water_glasses FROM daily_metrics WHERE user_id = ? AND log_date = ?", (uid, date_str)).fetchone()
        new_val = max(0, (row["water_glasses"] if row else 0) + delta)
        conn.execute("""
            INSERT INTO daily_metrics (user_id, log_date, water_glasses) VALUES (?, ?, ?)
            ON CONFLICT(user_id, log_date) DO UPDATE SET water_glasses = excluded.water_glasses
        """, (uid, date_str, new_val))
        conn.commit()
    log_engagement_event("update_water", f"{new_val} glasses", "/tracker")
    return redirect(request.referrer or url_for("tracker", date=date_str))


@app.route("/tracker/weight", methods=["POST"])
@login_required
def update_weight():
    uid = current_user_id()
    date_str = request.form.get("log_date") or datetime.now().strftime("%Y-%m-%d")
    raw = request.form.get("weight", "").strip()
    if raw:
        try:
            w = round(float(raw), 1)
            with get_db() as conn:
                conn.execute("""
                    INSERT INTO daily_metrics (user_id, log_date, weight) VALUES (?, ?, ?)
                    ON CONFLICT(user_id, log_date) DO UPDATE SET weight = excluded.weight
                """, (uid, date_str, w))
                conn.commit()
            log_engagement_event("update_weight", f"{w}", "/tracker")
        except ValueError:
            pass
    return redirect(request.referrer or url_for("tracker", date=date_str))


@app.route("/tracker/update/<meal_id>", methods=["POST"])
def update_logged_meal(meal_id):
    uid = current_user_id()
    cal_val = max(0, int(request.form.get("calories", 0)))
    pro_val = max(0, int(request.form.get("protein", 0)))
    carbs_val = max(0, int(request.form.get("carbs", 0)))
    fat_val = max(0, int(request.form.get("fat", 0)))

    if uid:
        try:
            meal_int_id = int(meal_id)
        except (TypeError, ValueError):
            return redirect(request.referrer or url_for("tracker"))
        with get_db() as conn:
            conn.execute("""
                UPDATE daily_log SET calories = ?, protein = ?, carbs = ?, fat = ? WHERE id = ? AND user_id = ?
            """, (cal_val, pro_val, carbs_val, fat_val, meal_int_id, uid))
            conn.commit()
    else:
        date_str = request.form.get("log_date") or datetime.now().strftime("%Y-%m-%d")
        all_guest = session.get("guest_lite_entries") or {}
        if date_str in all_guest:
            for item in all_guest[date_str]:
                if str(item.get("id")) == str(meal_id):
                    item["calories"] = cal_val
                    item["protein"] = pro_val
                    item["carbs"] = carbs_val
                    item["fat"] = fat_val
            session["guest_lite_entries"] = all_guest
    return redirect(request.referrer or url_for("tracker"))


@app.route("/tracker/favorite/<int:meal_id>", methods=["POST"])
@login_required
def toggle_favorite(meal_id):
    with get_db() as conn:
        conn.execute("UPDATE daily_log SET is_favorite = 1 - is_favorite WHERE id = ? AND user_id = ?", (meal_id, current_user_id()))
        conn.commit()
    return redirect(request.referrer or url_for("tracker"))


@app.route("/tracker/delete/<meal_id>", methods=["POST"])
def delete_logged_meal(meal_id):
    uid = current_user_id()
    if uid:
        try:
            meal_int_id = int(meal_id)
        except (TypeError, ValueError):
            return redirect(request.referrer or url_for("tracker"))
        with get_db() as conn:
            conn.execute("DELETE FROM daily_log WHERE id = ? AND user_id = ?", (meal_int_id, uid))
            conn.commit()
    else:
        date_str = request.form.get("log_date") or datetime.now().strftime("%Y-%m-%d")
        all_guest = session.get("guest_lite_entries") or {}
        if date_str in all_guest:
            all_guest[date_str] = [i for i in all_guest[date_str] if str(i.get("id")) != str(meal_id)]
            session["guest_lite_entries"] = all_guest
    return redirect(request.referrer or url_for("tracker"))


# --- ANALYTICS BEACON & ADMIN DASHBOARD ---
@app.route("/analytics/ping", methods=["POST"])
def analytics_ping():
    if is_bot_request():
        return ("", 204)

    data = request.get_json(silent=True)
    if not data and request.form:
        try:
            data = json.loads(next(iter(request.form.keys())))
        except Exception:
            data = {}
    data = data or {}

    view_id = data.get("view_id") or session.get("last_view_id")
    duration_sec = max(0, min(int(data.get("duration_sec") or 0), 7200))
    events = data.get("events") or []

    visitor_id = get_or_create_visitor_ids()
    view_session_id = data.get("session_id") or session.get("analytics_session_id") or uuid.uuid4().hex
    uid = current_user_id()
    uname = session.get("username") or "guest"
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    try:
        with get_db() as conn:
            if view_id and duration_sec > 0:
                conn.execute("""
                    UPDATE page_views
                    SET duration_sec = CASE WHEN ? > duration_sec THEN ? ELSE duration_sec END
                    WHERE id = ? AND visitor_id = ?
                """, (duration_sec, duration_sec, int(view_id), visitor_id))

            for ev in events[:25]:
                if isinstance(ev, dict) and ev.get("name"):
                    conn.execute("""
                        INSERT INTO engagement_events (session_id, visitor_id, user_id, username, event_name, target_label, path, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        view_session_id, visitor_id, uid, uname,
                        str(ev.get("name"))[:80],
                        str(ev.get("label") or "")[:160],
                        str(ev.get("path") or request.path or "/")[:200],
                        now_str
                    ))
            conn.commit()
    except Exception as e:
        print(f"Analytics ping error: {e}")

    return ("", 204)


@app.route("/admin-tracker")
@login_required
def admin_tracker():
    if not is_admin_user():
        return render_template("admin_tracker.html", authorized=False)

    with get_db() as conn:
        total_views = conn.execute("SELECT COUNT(*) FROM page_views").fetchone()[0]
        unique_visitors = conn.execute("SELECT COUNT(DISTINCT visitor_id) FROM page_views").fetchone()[0]
        avg_duration = int(round(
            conn.execute("SELECT COALESCE(AVG(duration_sec), 0) FROM page_views WHERE duration_sec > 0").fetchone()[0]
        ))
        total_events = conn.execute("SELECT COUNT(*) FROM engagement_events").fetchone()[0]

        top_pages = conn.execute("""
            SELECT path,
                   COUNT(*) AS views,
                   COUNT(DISTINCT visitor_id) AS visitors,
                   CAST(ROUND(COALESCE(AVG(NULLIF(duration_sec, 0)), 0)) AS INTEGER) AS avg_sec
            FROM page_views
            GROUP BY path
            ORDER BY views DESC
            LIMIT 15
        """).fetchall()

        top_engagements = conn.execute("""
            SELECT event_name,
                   target_label,
                   COUNT(*) AS count
            FROM engagement_events
            GROUP BY event_name, target_label
            ORDER BY count DESC
            LIMIT 20
        """).fetchall()

        recent_views = conn.execute("""
            SELECT id, username, path, duration_sec, referrer, created_at
            FROM page_views
            ORDER BY id DESC
            LIMIT 25
        """).fetchall()

        recent_events = conn.execute("""
            SELECT id, username, event_name, target_label, path, created_at
            FROM engagement_events
            ORDER BY id DESC
            LIMIT 25
        """).fetchall()

    return render_template(
        "admin_tracker.html",
        authorized=True,
        total_views=total_views,
        unique_visitors=unique_visitors,
        avg_duration=avg_duration,
        total_events=total_events,
        top_pages=[dict(r) for r in top_pages],
        top_engagements=[dict(r) for r in top_engagements],
        recent_views=[dict(r) for r in recent_views],
        recent_events=[dict(r) for r in recent_events],
    )


if __name__ == "__main__":
    app.run(debug=True)