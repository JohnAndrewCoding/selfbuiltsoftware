import csv
import json
import os
import re
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import os
import time
import httpx
from fastapi import Query
import bcrypt
import psycopg2
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer
from psycopg2.pool import ThreadedConnectionPool

# ---------------------------------------------------------
# 1. CONFIGURATION (Reads secrets from Render Environment)
# ---------------------------------------------------------
DATABASE_URL = os.environ["DATABASE_URL"]
SESSION_SECRET = os.environ["SESSION_SECRET"]
ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "").strip().lower()
IS_PROD = os.environ.get("ENV", "production").lower() == "production"

DOMAIN = "selfbuiltsoftware.com"
ALLOWED_CFB_HOSTS = {f"cfb.{DOMAIN}", "cfb.localhost"}
SESSION_COOKIE = "sbs_session"

DATA_DIR = Path("data")
RESULTS_FILE = DATA_DIR / "results.json"
ALLOWED_PLAYERS = {"CIGARETTIE", "T", "SAM", "BLAYNEYPOO", "DAVOS"}

EASTERN_TZ = ZoneInfo("America/New_York")
ESPN_BOWL_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/football/college-football/"
    "scoreboard?seasontype=3&groups=80&limit=100"
)
_bowl_cache: dict = {"timestamp": 0.0, "games": []}
BOWL_CACHE_TTL = 120  # 2 minutes

_geo_cache: dict[str, tuple[float, float] | None] = {}
_weather_cache: dict[str, tuple[float, dict]] = {}
WEATHER_CACHE_TTL = 1800  # 30 minutes

WMO_CONDITIONS = {
    0: ("Clear", "☀️"),
    1: ("Mostly Clear", "🌤️"),
    2: ("Partly Cloudy", "⛅"),
    3: ("Cloudy", "☁️"),
    45: ("Fog", "🌫️"),
    48: ("Fog", "🌫️"),
    51: ("Light Drizzle", "🌦️"),
    53: ("Drizzle", "🌦️"),
    55: ("Heavy Drizzle", "🌧️"),
    61: ("Light Rain", "🌦️"),
    63: ("Rain", "🌧️"),
    65: ("Heavy Rain", "🌧️"),
    71: ("Light Snow", "🌨️"),
    73: ("Snow", "❄️"),
    75: ("Heavy Snow", "❄️"),
    80: ("Showers", "🌦️"),
    81: ("Showers", "🌧️"),
    82: ("Heavy Showers", "⛈️"),
    95: ("Thunderstorm", "⛈️"),
}

serializer = URLSafeTimedSerializer(SESSION_SECRET)
db_pool: ThreadedConnectionPool | None = None


def is_cfb_host(request: Request) -> bool:
  """Return True if the visitor is on cfb.selfbuiltsoftware.com."""
  host = request.headers.get("host", "").split(":")[0].lower()
  return host in ALLOWED_CFB_HOSTS or host.startswith("cfb.")


def get_db_conn():
  """Borrow a connection from the Supabase PostgreSQL pool."""
  if db_pool is None:
    return psycopg2.connect(DATABASE_URL, sslmode="require")
  return db_pool.getconn()


def release_db_conn(conn):
  """Return a connection to the pool (or close it if no pool exists)."""
  if db_pool is None:
    conn.close()
  else:
    db_pool.putconn(conn)


def init_db():
  """Create the users and bowl_picks tables if they don't exist yet."""
  conn = get_db_conn()
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute("""
                    CREATE TABLE IF NOT EXISTS users (
                        id SERIAL PRIMARY KEY,
                        username VARCHAR(32) UNIQUE NOT NULL,
                        site_email VARCHAR(120) UNIQUE NOT NULL,
                        password_hash TEXT NOT NULL,
                        created_at TIMESTAMP DEFAULT NOW()
                    );
                """)
        cur.execute("""
                    CREATE TABLE IF NOT EXISTS bowl_picks (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        espn_game_id VARCHAR(32) NOT NULL,
                        chosen_team VARCHAR(16) NOT NULL,
                        updated_at TIMESTAMPTZ DEFAULT NOW(),
                        UNIQUE (user_id, espn_game_id)
                    );
                """)
  finally:
    release_db_conn(conn)


@asynccontextmanager
async def lifespan(app: FastAPI):
  global db_pool
  db_pool = ThreadedConnectionPool(
      minconn=1,
      maxconn=10,
      dsn=DATABASE_URL,
      sslmode="require",
  )
  init_db()
  yield
  if db_pool is not None:
    db_pool.closeall()


# ---------------------------------------------------------
# 2. APP, STATIC FILES & TEMPLATES SETUP
# ---------------------------------------------------------
app = FastAPI(lifespan=lifespan)

# Mount /static for CSS, images, and JS
app.mount("/static", StaticFiles(directory="static"), name="static")

# Point Jinja2 to /templates for HTML pages
templates = Jinja2Templates(directory="templates")


def get_current_user(request: Request):
  """Check if the visitor has a valid signed login cookie."""
  token = request.cookies.get(SESSION_COOKIE)
  if not token:
    return None
  try:
    # Cookie expires after 7 days (604800 seconds)
    return serializer.loads(token, max_age=604800)
  except BadSignature:
    return None


def get_user_id(username: str) -> int | None:
  conn = get_db_conn()
  try:
    with conn.cursor() as cur:
      cur.execute("SELECT id FROM users WHERE username = %s", (username,))
      row = cur.fetchone()
      return row[0] if row else None
  finally:
    release_db_conn(conn)


def is_admin(user: dict | None) -> bool:
  """Return True only if the logged-in user matches ADMIN_USERNAME."""
  if not user or not ADMIN_USERNAME:
    return False
  return user.get("username", "").strip().lower() == ADMIN_USERNAME


def require_admin(request: Request) -> dict:
  """Block non-admins from accessing protected admin routes."""
  user = get_current_user(request)
  if not is_admin(user):
    raise HTTPException(status_code=404, detail="Not Found")
  return user


def load_game_results() -> dict[str, dict]:
  """Load static ESPN game results generated from Google Colab."""
  if not RESULTS_FILE.exists():
    return {}
  return json.loads(RESULTS_FILE.read_text(encoding="utf-8"))


def load_2026_picks():
  """Load and group picks from static CSVs and results.json for allowed players."""
  profiles_by_uid = {}
  with open(DATA_DIR / "profiles_rows.csv", newline="", encoding="utf-8") as f:
    for row in csv.DictReader(f):
      profiles_by_uid[row["device_uid"]] = row["player_name"]

  game_results = load_game_results()

  grouped = defaultdict(
      lambda: {
          "player_name": "",
          "correct": 0,
          "incorrect": 0,
          "pending": 0,
          "weeks": defaultdict(list),
      }
  )

  # Read all rows once so we can fix Week 1's 1-card circular shift
  with open(DATA_DIR / "picks_rows.csv", newline="", encoding="utf-8") as f:
    all_rows = list(csv.DictReader(f))

  # Map each Week 1 card-N to its current espn_game_id
  week1_card_to_gid = {
      row["card_id"].strip(): row["espn_game_id"].strip()
      for row in all_rows
      if int(row["week_number"]) == 1
  }

  for row in all_rows:
    uid = row["device_uid"]
    player = profiles_by_uid.get(uid, uid).strip().upper()
    if player not in ALLOWED_PLAYERS:
      continue

    week = int(row["week_number"])
    card_id = row["card_id"].strip()
    game_id = str(row["espn_game_id"]).strip()

    # Fix Week 1's 1-card shift (card-1 -> card-2, ..., card-25 -> card-1)
    if week == 1 and card_id.startswith("card-"):
      card_num = int(card_id.split("-")[1])
      next_card = f"card-{(card_num % 25) + 1}"
      game_id = week1_card_to_gid.get(next_card, game_id)

    chosen = row["chosen_team"].strip()
    game_info = game_results.get(game_id)
    winner = game_info["winner"] if game_info else None
    matchup = game_info["matchup"] if game_info else f"Game {game_id}"

    if winner is None:
      status = "pending"
      grouped[uid]["pending"] += 1
    elif chosen.upper() == winner.strip().upper():
      status = "correct"
      grouped[uid]["correct"] += 1
    else:
      status = "incorrect"
      grouped[uid]["incorrect"] += 1

    grouped[uid]["player_name"] = player
    grouped[uid]["weeks"][week].append({
        "card_id": card_id,
        "game_id": game_id,
        "matchup": matchup,
        "chosen_team": chosen,
        "winner": winner,
        "status": status,
    })

  players = []
  for uid, data in grouped.items():
    sorted_weeks = [
        {"week": w, "picks": data["weeks"][w]}
        for w in sorted(data["weeks"].keys())
    ]
    total = data["correct"] + data["incorrect"] + data["pending"]
    players.append({
        "player_name": data["player_name"],
        "correct": data["correct"],
        "incorrect": data["incorrect"],
        "pending": data["pending"],
        "total": total,
        "weeks": sorted_weeks,
    })

  players.sort(key=lambda p: (-p["correct"], -p["total"], p["player_name"]))
  return players


def geocode_venue_city(city: str, state: str) -> tuple[float, float] | None:
  """Look up (lat, lon) for a venue city/state using Open-Meteo Geocoding."""
  if not city:
    return None
  clean_city = city.strip()
  clean_state = state.strip().upper()
  key = f"{clean_city.lower()}|{clean_state.lower()}"
  if key in _geo_cache:
    return _geo_cache[key]

  # Try "City, ST" first, then fall back to just "City"
  queries = [f"{clean_city}, {clean_state}"] if clean_state else []
  queries.append(clean_city)

  for q in queries:
    url = (
        "https://geocoding-api.open-meteo.com/v1/search?"
        + urllib.parse.urlencode({"name": q, "count": 5, "format": "json"})
    )
    try:
      req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
      with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
      results = data.get("results") or []
      if results:
        # Prefer a US result if available
        pick = next(
            (r for r in results if r.get("country_code") == "US"),
            results[0],
        )
        coords = (float(pick["latitude"]), float(pick["longitude"]))
        _geo_cache[key] = coords
        return coords
    except Exception:
      continue

  _geo_cache[key] = None
  return None


def fetch_game_weather(
    city: str, state: str, kickoff_utc: datetime
) -> dict | None:
  """Fetch kickoff + 4-hour game forecast for an outdoor game (within 16 days)."""
  days_away = (kickoff_utc - datetime.now(timezone.utc)).total_seconds() / 86400
  if days_away < -0.5 or days_away > 15.5:
    return None

  coords = geocode_venue_city(city, state)
  if not coords:
    return None
  lat, lon = coords

  cache_key = f"{lat:.2f},{lon:.2f}"
  now_ts = time.time()
  cached = _weather_cache.get(cache_key)
  if cached and (now_ts - cached[0] < WEATHER_CACHE_TTL):
    forecast = cached[1]
  else:
    url = (
        "https://api.open-meteo.com/v1/forecast?"
        + urllib.parse.urlencode({
            "latitude": lat,
            "longitude": lon,
            "hourly": "temperature_2m,precipitation_probability,wind_speed_10m,weather_code",
            "temperature_unit": "fahrenheit",
            "wind_speed_unit": "mph",
            "timezone": "UTC",
            "forecast_days": 16,
        })
    )
    try:
      req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
      with urllib.request.urlopen(req, timeout=6) as resp:
        forecast = json.loads(resp.read().decode("utf-8"))
      _weather_cache[cache_key] = (now_ts, forecast)
    except Exception:
      return None

  hourly = forecast.get("hourly", {})
  times = hourly.get("time", [])
  temps = hourly.get("temperature_2m", [])
  precips = hourly.get("precipitation_probability", [])
  winds = hourly.get("wind_speed_10m", [])
  codes = hourly.get("weather_code", [])

  # Match the rounded kickoff hour in UTC
  start_hour = kickoff_utc.replace(minute=0, second=0, microsecond=0).strftime(
      "%Y-%m-%dT%H:00"
  )
  if start_hour not in times:
    return None

  idx = times.index(start_hour)
  timeline = []
  labels = ["Kickoff", "+1h", "+2h", "+3h"]

  for offset, label in enumerate(labels):
    i = idx + offset
    if i >= len(times):
      break
    code = int(codes[i]) if codes[i] is not None else 0
    cond_text, cond_icon = WMO_CONDITIONS.get(code, ("Cloudy", "☁️"))
    timeline.append({
        "label": label,
        "temp": round(temps[i]) if temps[i] is not None else None,
        "precip": int(precips[i]) if precips[i] is not None else 0,
        "wind": round(winds[i]) if winds[i] is not None else 0,
        "condition": cond_text,
        "icon": cond_icon,
    })

  if not timeline:
    return None

  return {
      "kickoff": timeline[0],
      "timeline": timeline,
      "location": f"{city}, {state}".strip(", "),
  }


def fetch_bowl_games() -> list[dict]:
  """Fetch 2026-27 bowl games from today onward, cached for 2 minutes."""
  now_ts = time.time()
  if _bowl_cache["games"] and (
      now_ts - _bowl_cache["timestamp"] < BOWL_CACHE_TTL
  ):
    return _bowl_cache["games"]

  req = urllib.request.Request(
      ESPN_BOWL_URL,
      headers={"User-Agent": "Mozilla/5.0"},
  )
  try:
    with urllib.request.urlopen(req, timeout=10) as resp:
      data = json.loads(resp.read().decode("utf-8"))
  except Exception:
    return _bowl_cache["games"]

  now_utc = datetime.now(timezone.utc)
  today_et = now_utc.astimezone(EASTERN_TZ).date()

  games = []
  for event in data.get("events", []):
    comp = event.get("competitions", [{}])[0]
    raw_date = event.get("date")
    if not raw_date:
      continue

    kickoff_utc = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
    kickoff_et = kickoff_utc.astimezone(EASTERN_TZ)

    # Only include games scheduled from today onward
    if kickoff_et.date() < today_et:
      continue

    competitors = comp.get("competitors", [])
    if len(competitors) < 2:
      continue

    away = next(
        (c for c in competitors if c.get("homeAway") == "away"), competitors[0]
    )
    home = next(
        (c for c in competitors if c.get("homeAway") == "home"), competitors[1]
    )

    def parse_team(c):
      t = c.get("team", {})
      curated_rank = c.get("curatedRank", {}).get("current")
      rank = (
          curated_rank
          if isinstance(curated_rank, int) and 1 <= curated_rank <= 25
          else None
      )
      records = c.get("records", [])
      record = records[0].get("summary", "") if records else ""
      return {
          "abbr": t.get("abbreviation", "").upper(),
          "name": t.get("shortDisplayName") or t.get("displayName", ""),
          "logo": t.get("logo", ""),
          "color": f"#{t['color']}" if t.get("color") else "#334155",
          "score": c.get("score"),
          "rank": rank,
          "record": record,
          "winner": c.get("winner", False),
      }

    notes = comp.get("notes", [])
    bowl_name = notes[0].get("headline", "") if notes else event.get("name", "")
    broadcasts = comp.get("broadcasts", [])
    tv = (
        broadcasts[0].get("names", [""])[0]
        if broadcasts and broadcasts[0].get("names")
        else ""
    )

    venue_obj = comp.get("venue", {})
    venue = venue_obj.get("fullName", "")
    is_indoor = bool(venue_obj.get("indoor", False))
    addr = venue_obj.get("address", {})
    city = addr.get("city", "")
    state = addr.get("state", "")
    weather = (
        None if is_indoor else fetch_game_weather(city, state, kickoff_utc)
    )

    odds_list = comp.get("odds") or []
    spread = ""
    over_under = ""
    favored_team = ""
    if odds_list:
      odds = odds_list[0]
      spread = (odds.get("details") or "").strip()
      if odds.get("overUnder") is not None:
        over_under = f"O/U {odds['overUnder']}"
      if spread and spread.upper() != "EVEN":
        favored_team = spread.split()[0].upper()

    status_type = comp.get("status", {}).get("type", {})

    games.append({
        "espn_game_id": str(event["id"]),
        "bowl_name": bowl_name,
        "kickoff_utc": kickoff_utc.isoformat(),
        "day_key": kickoff_et.strftime("%Y-%m-%d"),
        "day_label": kickoff_et.strftime("%A, %B %-d, %Y"),
        "time_label": kickoff_et.strftime("%-I:%M %p ET"),
        "tv": tv,
        "venue": venue,
        "indoor": is_indoor,
        "weather": weather,
        "spread": spread,
        "over_under": over_under,
        "favored_team": favored_team,
        "completed": status_type.get("completed", False),
        "status_detail": status_type.get("shortDetail", ""),
        "away": parse_team(away),
        "home": parse_team(home),
    })

  games.sort(key=lambda g: g["kickoff_utc"])
  _bowl_cache["timestamp"] = now_ts
  _bowl_cache["games"] = games
  return games


# ---------------------------------------------------------
# 3. PAGE ROUTES
# ---------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def home(request: Request):
  user = get_current_user(request)
  if is_cfb_host(request):
    return templates.TemplateResponse(
        request=request,
        name="cfb/index.html",
        context={"user": user, "is_admin": is_admin(user)},
    )
  return templates.TemplateResponse(
      request=request,
      name="portfolio.html",
      context={"user": user},
  )


@app.get("/2026-picks", response_class=HTMLResponse)
def picks_2026(request: Request):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")
  user = get_current_user(request)
  players = load_2026_picks()
  return templates.TemplateResponse(
      request=request,
      name="cfb/2026_picks.html",
      context={"user": user, "players": players},
  )


@app.get("/bowl-games", response_class=HTMLResponse)
def bowl_games_page(request: Request):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")
  user = get_current_user(request)
  if not user:
    return RedirectResponse(url="/login", status_code=303)

  user_id = get_user_id(user["username"])
  if not user_id:
    return RedirectResponse(url="/login", status_code=303)

  games = fetch_bowl_games()
  now_utc = datetime.now(timezone.utc)

  user_picks = {}
  conn = get_db_conn()
  try:
    with conn.cursor() as cur:
      cur.execute(
          "SELECT espn_game_id, chosen_team FROM bowl_picks WHERE user_id = %s",
          (user_id,),
      )
      for gid, team in cur.fetchall():
        user_picks[gid] = team
  finally:
    release_db_conn(conn)

  grouped_days = defaultdict(lambda: {"day_label": "", "games": []})
  for g in games:
    kickoff = datetime.fromisoformat(g["kickoff_utc"])
    game_view = dict(g)
    game_view["locked"] = now_utc >= kickoff or g["completed"]
    game_view["picked"] = user_picks.get(g["espn_game_id"])
    grouped_days[g["day_key"]]["day_label"] = g["day_label"]
    grouped_days[g["day_key"]]["games"].append(game_view)

  days = [grouped_days[k] for k in sorted(grouped_days.keys())]

  return templates.TemplateResponse(
      request=request,
      name="cfb/bowl_games.html",
      context={
          "user": user,
          "is_admin": is_admin(user),
          "days": days,
          "total_games": len(games),
          "total_picked": sum(
              1 for g in games if g["espn_game_id"] in user_picks
          ),
      },
  )


@app.post("/api/bowl-picks")
async def save_bowl_pick(request: Request):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")
  user = get_current_user(request)
  if not user:
    return JSONResponse(
        {"error": "Please log in to save picks."}, status_code=401
    )

  payload = await request.json()
  game_id = str(payload.get("espn_game_id", "")).strip()
  chosen_team = str(payload.get("chosen_team", "")).strip().upper()

  if not game_id or not chosen_team:
    return JSONResponse({"error": "Invalid pick data."}, status_code=400)

  games = fetch_bowl_games()
  game = next((g for g in games if g["espn_game_id"] == game_id), None)
  if not game:
    return JSONResponse({"error": "Game not found."}, status_code=404)

  valid_teams = {game["away"]["abbr"], game["home"]["abbr"]}
  if chosen_team not in valid_teams:
    return JSONResponse(
        {"error": "Invalid team for this matchup."}, status_code=400
    )

  kickoff_utc = datetime.fromisoformat(game["kickoff_utc"])
  if datetime.now(timezone.utc) >= kickoff_utc or game["completed"]:
    return JSONResponse(
        {"error": "This game has already kicked off and is locked."},
        status_code=403,
    )

  user_id = get_user_id(user["username"])
  if not user_id:
    return JSONResponse({"error": "User not found."}, status_code=401)

  conn = get_db_conn()
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO bowl_picks (user_id, espn_game_id, chosen_team, updated_at)
            VALUES (%s, %s, %s, NOW())
            ON CONFLICT (user_id, espn_game_id)
            DO UPDATE SET chosen_team = EXCLUDED.chosen_team,
                          updated_at = NOW()
            """,
            (user_id, game_id, chosen_team),
        )
  finally:
    release_db_conn(conn)

  return JSONResponse({
      "ok": True,
      "espn_game_id": game_id,
      "chosen_team": chosen_team,
  })


@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(request: Request):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")
  user = require_admin(request)

  conn = get_db_conn()
  try:
    with conn.cursor() as cur:
      cur.execute(
          "SELECT id, username, site_email, created_at "
          "FROM users ORDER BY created_at DESC"
      )
      users = cur.fetchall()
  finally:
    release_db_conn(conn)

  return templates.TemplateResponse(
      request=request,
      name="cfb/admin.html",
      context={"user": user, "users": users},
  )


@app.post("/admin/reset-password")
def admin_reset_password(
    request: Request,
    username: str = Form(...),
    new_password: str = Form(...),
):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")
  require_admin(request)

  clean_user = username.strip().lower()
  if len(new_password) < 8:
    raise HTTPException(
        status_code=400, detail="New password must be at least 8 characters."
    )

  pw_hash = bcrypt.hashpw(
      new_password.encode("utf-8"), bcrypt.gensalt()
  ).decode("utf-8")

  conn = get_db_conn()
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute(
            "UPDATE users SET password_hash = %s WHERE username = %s",
            (pw_hash, clean_user),
        )
  finally:
    release_db_conn(conn)

  return RedirectResponse(url="/admin", status_code=303)


@app.get("/account", response_class=HTMLResponse)
def account_page(request: Request):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")
  user = get_current_user(request)
  if not user:
    return RedirectResponse(url="/login", status_code=303)
  return templates.TemplateResponse(
      request=request,
      name="cfb/account.html",
      context={"user": user, "error": None, "success": None, "domain": DOMAIN},
  )


@app.post("/account/username", response_class=HTMLResponse)
def change_username(
    request: Request,
    new_username: str = Form(...),
):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")
  user = get_current_user(request)
  if not user:
    return RedirectResponse(url="/login", status_code=303)

  clean_user = new_username.strip().lower()
  if not re.match(r"^[a-z0-9_]{3,20}$", clean_user):
    return templates.TemplateResponse(
        request=request,
        name="cfb/account.html",
        context={
            "user": user,
            "error": (
                "Username must be 3–20 characters (letters, numbers, or _)."
            ),
            "success": None,
            "domain": DOMAIN,
        },
        status_code=400,
    )

  old_user = user["username"]
  if clean_user == old_user:
    return RedirectResponse(url="/account", status_code=303)

  new_email = f"{clean_user}@{DOMAIN}"

  conn = get_db_conn()
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE users
            SET username = %s, site_email = %s
            WHERE username = %s
            """,
            (clean_user, new_email, old_user),
        )
  except psycopg2.errors.UniqueViolation:
    return templates.TemplateResponse(
        request=request,
        name="cfb/account.html",
        context={
            "user": user,
            "error": f"{new_email} is already taken. Try another username.",
            "success": None,
            "domain": DOMAIN,
        },
        status_code=400,
    )
  finally:
    release_db_conn(conn)

  updated_user = {"username": clean_user, "site_email": new_email}
  token = serializer.dumps(updated_user)
  response = templates.TemplateResponse(
      request=request,
      name="cfb/account.html",
      context={
          "user": updated_user,
          "error": None,
          "success": f"Username updated! Your new login is {new_email}.",
          "domain": DOMAIN,
      },
  )
  response.set_cookie(
      key=SESSION_COOKIE,
      value=token,
      httponly=True,
      secure=IS_PROD,
      samesite="lax",
      max_age=604800,
  )
  return response


@app.get("/signup", response_class=HTMLResponse)
def signup_page(request: Request):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")
  return templates.TemplateResponse(
      request=request,
      name="cfb/signup.html",
      context={"error": None, "domain": DOMAIN},
  )


@app.post("/signup", response_class=HTMLResponse)
def signup_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")

  clean_user = username.strip().lower()

  if not re.match(r"^[a-z0-9_]{3,20}$", clean_user):
    return templates.TemplateResponse(
        request=request,
        name="cfb/signup.html",
        context={
            "error": (
                "Username must be 3–20 characters (letters, numbers, or _)."
            ),
            "domain": DOMAIN,
        },
        status_code=400,
    )

  if len(password) < 8:
    return templates.TemplateResponse(
        request=request,
        name="cfb/signup.html",
        context={
            "error": "Password must be at least 8 characters.",
            "domain": DOMAIN,
        },
        status_code=400,
    )

  site_email = f"{clean_user}@{DOMAIN}"
  pw_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode(
      "utf-8"
  )

  conn = get_db_conn()
  try:
    with conn:
      with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO users (username, site_email, password_hash)
            VALUES (%s, %s, %s)
            """,
            (clean_user, site_email, pw_hash),
        )
  except psycopg2.errors.UniqueViolation:
    return templates.TemplateResponse(
        request=request,
        name="cfb/signup.html",
        context={
            "error": f"{site_email} is already taken. Try another username.",
            "domain": DOMAIN,
        },
        status_code=400,
    )
  finally:
    release_db_conn(conn)

  token = serializer.dumps({"username": clean_user, "site_email": site_email})
  response = RedirectResponse(url="/", status_code=303)
  response.set_cookie(
      key=SESSION_COOKIE,
      value=token,
      httponly=True,
      secure=IS_PROD,
      samesite="lax",
      max_age=604800,
  )
  return response


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")
  return templates.TemplateResponse(
      request=request,
      name="cfb/login.html",
      context={"error": None, "domain": DOMAIN},
  )


@app.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    site_email: str = Form(...),
    password: str = Form(...),
):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")

  clean_email = site_email.strip().lower()
  if "@" not in clean_email:
    clean_email = f"{clean_email}@{DOMAIN}"

  conn = get_db_conn()
  try:
    with conn.cursor() as cur:
      cur.execute(
          "SELECT username, site_email, password_hash FROM users WHERE"
          " site_email = %s",
          (clean_email,),
      )
      row = cur.fetchone()
  finally:
    release_db_conn(conn)

  if not row or not bcrypt.checkpw(
      password.encode("utf-8"), row[2].encode("utf-8")
  ):
    return templates.TemplateResponse(
        request=request,
        name="cfb/login.html",
        context={"error": "Invalid login email or password.", "domain": DOMAIN},
        status_code=401,
    )

  token = serializer.dumps({"username": row[0], "site_email": row[1]})
  response = RedirectResponse(url="/", status_code=303)
  response.set_cookie(
      key=SESSION_COOKIE,
      value=token,
      httponly=True,
      secure=IS_PROD,
      samesite="lax",
      max_age=604800,
  )
  return response


@app.post("/logout")
def logout():
  response = RedirectResponse(url="/", status_code=303)
  response.delete_cookie(SESSION_COOKIE)
  return response
@app.get("/admin/bowl-picks", response_class=HTMLResponse)
def admin_bowl_picks_page(request: Request):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")
  user = require_admin(request)

  games = fetch_bowl_games()

  conn = get_db_conn()
  try:
    with conn.cursor() as cur:
      cur.execute(
          "SELECT id, username, site_email FROM users ORDER BY username ASC"
      )
      users = [{"id": r[0], "username": r[1], "site_email": r[2]} for r in cur.fetchall()]

      cur.execute("SELECT user_id, espn_game_id, chosen_team FROM bowl_picks")
      picks_map: dict[str, dict[int, str]] = defaultdict(dict)
      for uid, gid, team in cur.fetchall():
        picks_map[gid][uid] = team
  finally:
    release_db_conn(conn)

  # Attach each game's picks by user_id
  now_utc = datetime.now(timezone.utc)
  admin_games = []
  for g in games:
    kickoff = datetime.fromisoformat(g["kickoff_utc"])
    game_view = dict(g)
    game_view["locked"] = now_utc >= kickoff or g["completed"]
    game_view["picks_by_user"] = picks_map.get(g["espn_game_id"], {})
    admin_games.append(game_view)

  return templates.TemplateResponse(
      request=request,
      name="cfb/admin_bowl_picks.html",
      context={
          "user": user,
          "users": users,
          "games": admin_games,
      },
  )


@app.post("/admin/bowl-picks/update")
async def admin_update_bowl_pick(request: Request):
  if not is_cfb_host(request):
    raise HTTPException(status_code=404, detail="Not Found")
  require_admin(request)

  payload = await request.json()
  try:
    user_id = int(payload.get("user_id"))
  except (TypeError, ValueError):
    return JSONResponse({"error": "Invalid user_id."}, status_code=400)

  game_id = str(payload.get("espn_game_id", "")).strip()
  chosen_team = str(payload.get("chosen_team", "")).strip().upper()

  if not game_id:
    return JSONResponse({"error": "Missing game_id."}, status_code=400)

  conn = get_db_conn()
  try:
    with conn:
      with conn.cursor() as cur:
        if chosen_team == "":
          # Blank selection clears the pick
          cur.execute(
              "DELETE FROM bowl_picks WHERE user_id = %s AND espn_game_id = %s",
              (user_id, game_id),
          )
        else:
          cur.execute(
              """
              INSERT INTO bowl_picks (user_id, espn_game_id, chosen_team, updated_at)
              VALUES (%s, %s, %s, NOW())
              ON CONFLICT (user_id, espn_game_id)
              DO UPDATE SET chosen_team = EXCLUDED.chosen_team,
                            updated_at = NOW()
              """,
              (user_id, game_id, chosen_team),
          )
  finally:
    release_db_conn(conn)

  return JSONResponse({
      "ok": True,
      "user_id": user_id,
      "espn_game_id": game_id,
      "chosen_team": chosen_team,
  })

# Simple in-memory cache so you don't hit the API on every page load
_portal_cache = {"timestamp": 0, "year": None, "data": []}
CACHE_TTL = 600  # 10 minutes

@app.get("/transfer-portal")
def transfer_portal(
    request: Request,
    year: int = 2027,  # defaults to the current 2027 cycle
    player: str = Query(default=""),
    teams: str = Query(default=""),  # comma-separated EXACT team names, e.g. "Texas,Georgia"
    position: str = Query(default=""),
    status: str = Query(default="all"),
    sort: str = Query(default="date"),
    order: str = Query(default="desc"),
):
    user = get_current_user(request)
    api_key = os.getenv("CFBD_API_KEY", "")

    now = time.time()
    if (
        _portal_cache["year"] != year
        or (now - _portal_cache["timestamp"]) > CACHE_TTL
    ):
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        url = f"https://api.collegefootballdata.com/player/portal?year={year}"
        try:
            resp = httpx.get(url, headers=headers, timeout=15.0)
            resp.raise_for_status()
            _portal_cache["data"] = resp.json()
            _portal_cache["year"] = year
            _portal_cache["timestamp"] = now
        except Exception as e:
            print(f"CFBD Portal API error: {e}")

    raw_players = _portal_cache["data"]

    # Keep only the current 2027 portal cycle (ignore anything older than fall 2026)
    cutoff_date = "2026-08-01" if year == 2027 else ""
    players = [
        p for p in raw_players
        if not cutoff_date or (p.get("transferDate") or "")[:10] >= cutoff_date
    ]

    # Collect unique, exact team names for the autocomplete dropdown
    team_set = set()
    for p in players:
        if p.get("origin"):
            team_set.add(p["origin"].strip())
        if p.get("destination"):
            team_set.add(p["destination"].strip())
    available_teams = sorted(team_set)

    # Summary stats for this portal season
    total_players = len(players)
    committed_count = sum(1 for p in players if p.get("destination"))
    uncommitted_count = total_players - committed_count

    # Parse exact selected teams
    selected_teams = [t.strip() for t in teams.split(",") if t.strip()]
    selected_teams_lower = {t.lower() for t in selected_teams}

    # Filter players
    filtered = []
    player_q = player.strip().lower()
    pos_q = position.strip().upper()

    for p in players:
        full_name = f"{p.get('firstName', '')} {p.get('lastName', '')}".strip().lower()
        origin = (p.get("origin") or "").strip().lower()
        dest = (p.get("destination") or "").strip().lower()

        if player_q and player_q not in full_name:
            continue
        # EXACT team match (Texas only matches "texas", not "texas a&m")
        if selected_teams_lower and origin not in selected_teams_lower and dest not in selected_teams_lower:
            continue
        if pos_q and (p.get("position") or "").upper() != pos_q:
            continue
        if status == "committed" and not p.get("destination"):
            continue
        if status == "uncommitted" and p.get("destination"):
            continue

        filtered.append(p)

    # Sortable columns
    reverse = order == "desc"

    def sort_key(p):
        if sort == "player":
            return f"{p.get('lastName', '')} {p.get('firstName', '')}".lower()
        if sort == "position":
            return (p.get("position") or "").lower()
        if sort == "origin":
            return (p.get("origin") or "").lower()
        if sort == "destination":
            return (p.get("destination") or "").lower()
        if sort == "status":
            return 1 if p.get("destination") else 0
        if sort == "rating":
            return float(p.get("rating") or 0)
        if sort == "stars":
            return int(p.get("stars") or 0)
        if sort == "eligibility":
            return (p.get("eligibility") or "").lower()
        return p.get("transferDate") or ""

    filtered.sort(key=sort_key, reverse=reverse)

    return templates.TemplateResponse(
        request=request,
        name="cfb/transfer_portal.html",
        context={
            "user": user,
            "is_admin": is_admin(user),
            "year": year,
            "player": player,
            "teams": teams,
            "selected_teams": selected_teams,
            "available_teams": available_teams,
            "position": position,
            "status": status,
            "sort": sort,
            "order": order,
            "players": filtered[:300],
            "total_players": total_players,
            "committed_count": committed_count,
            "uncommitted_count": uncommitted_count,
            "filtered_count": len(filtered),
        },
    )
_recruiting_cache = {}  # key: (year, team_lower) -> (timestamp, data)
RECRUIT_CACHE_TTL = 1800  # 30 minutes

_teams_cache = {"timestamp": 0, "teams": []}
TEAMS_CACHE_TTL = 86400  # 24 hours

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}

def get_fbs_teams(api_key: str) -> list[str]:
    now = time.time()
    if _teams_cache["teams"] and (now - _teams_cache["timestamp"]) < TEAMS_CACHE_TTL:
        return _teams_cache["teams"]

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        resp = httpx.get(
            "https://api.collegefootballdata.com/teams/fbs",
            headers=headers,
            timeout=15.0,
        )
        resp.raise_for_status()
        teams = sorted({t["school"] for t in resp.json() if t.get("school")})
        _teams_cache["teams"] = teams
        _teams_cache["timestamp"] = now
        return teams
    except Exception as e:
        print(f"CFBD Teams API error: {e}")
        return _teams_cache["teams"]

@app.get("/recruiting-maps")
def recruiting_maps(
    request: Request,
    team: str = Query(default="Georgia"),
    year: int = 2026,
):
    user = get_current_user(request)
    api_key = os.getenv("CFBD_API_KEY", "")
    cache_key = (year, team.strip().lower())
    now = time.time()

    if cache_key not in _recruiting_cache or (now - _recruiting_cache[cache_key][0]) > RECRUIT_CACHE_TTL:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        url = "https://api.collegefootballdata.com/recruiting/players"
        try:
            resp = httpx.get(
                url,
                headers=headers,
                params={"year": year, "team": team.strip()},
                timeout=15.0,
            )
            resp.raise_for_status()
            _recruiting_cache[cache_key] = (now, resp.json())
        except Exception as e:
            print(f"CFBD Recruiting API error: {e}")
            _recruiting_cache[cache_key] = (now, [])

    recruits = _recruiting_cache[cache_key][1]

    # Group strictly by stateProvince (HighSchool recruits only, no transfers)
    by_state = {}
    for r in recruits:
        if r.get("recruitType") and r.get("recruitType") != "HighSchool":
            continue
        state = (r.get("stateProvince") or "").strip().upper()
        if state not in US_STATES:
            continue
        by_state.setdefault(state, []).append({
            "name": r.get("name") or "Unknown",
            "position": r.get("position") or "—",
            "stars": r.get("stars") or 0,
            "rating": r.get("rating") or 0,
            "city": r.get("city") or "",
            "school": r.get("school") or "",
        })

    # Sort each state's recruits by stars then rating (highest first)
    for st in by_state:
        by_state[st].sort(key=lambda x: (x["stars"], x["rating"]), reverse=True)

    state_counts = {st: len(lst) for st, lst in by_state.items()}
    sorted_states = sorted(state_counts.items(), key=lambda x: (-x[1], x[0]))
    available_teams = get_fbs_teams(api_key)

    return templates.TemplateResponse(
        request=request,
        name="cfb/recruiting_maps.html",
        context={
            "user": user,
            "is_admin": is_admin(user),
            "team": team,
            "year": year,
            "available_teams": available_teams,
            "total_recruits": sum(state_counts.values()),
            "state_count": len(state_counts),
            "state_counts": state_counts,
            "by_state": by_state,
            "sorted_states": sorted_states,
            "us_states": US_STATES,
        },
    )
