import csv
import json
import os
import re
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path

import bcrypt
import psycopg2
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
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
  """Automatically create the users table if it doesn't exist yet."""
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


def is_admin(user: dict | None) -> bool:
  """Return True only if the logged-in user matches ADMIN_USERNAME."""
  if not user or not ADMIN_USERNAME:
    return False
  return user.get("username", "").strip().lower() == ADMIN_USERNAME


def require_admin(request: Request) -> dict:
  """Block non-admins from accessing protected admin routes."""
  user = get_current_user(request)
  if not is_admin(user):
    # Return 404 instead of 403 so visitors can't confirm the page exists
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

  # Basic validation: letters, numbers, underscores only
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

  # Automatically build their site-generated login email
  site_email = f"{clean_user}@{DOMAIN}"

  # Hash the password with bcrypt before storing it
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

  # Log the user in right away with a signed, HttpOnly cookie
  token = serializer.dumps({"username": clean_user, "site_email": site_email})
  response = RedirectResponse(url="/", status_code=303)
  response.set_cookie(
      key=SESSION_COOKIE,
      value=token,
      httponly=True,  # Blocks JavaScript from reading the cookie
      secure=IS_PROD,  # HTTPS only in production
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

  # Allow users to type either "alex" or "alex@selfbuiltsoftware.com"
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
                "error": "Username must be 3–20 characters (letters, numbers, or _).",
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

    # Re-sign the session cookie with the new username and site_email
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


