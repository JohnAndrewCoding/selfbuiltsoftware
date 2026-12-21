import os
import re
from contextlib import asynccontextmanager

import bcrypt
import psycopg2
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer

# ---------------------------------------------------------
# 1. CONFIGURATION (Reads secrets from Render Environment)
# ---------------------------------------------------------
DATABASE_URL = os.environ["DATABASE_URL"]
SESSION_SECRET = os.environ["SESSION_SECRET"]
DOMAIN = "selfbuiltsoftware.com"
SESSION_COOKIE = "sbs_session"

serializer = URLSafeTimedSerializer(SESSION_SECRET)


def is_cfb_host(request: Request) -> bool:
  """Return True if the visitor is on cfb.selfbuiltsoftware.com."""
  host = request.headers.get("host", "").split(":")[0].lower()
  return host.startswith("cfb.")


def get_db():
  """Open a fresh connection to Supabase PostgreSQL."""
  return psycopg2.connect(DATABASE_URL, sslmode="require")


def init_db():
  """Automatically create the users table if it doesn't exist yet."""
  with get_db() as conn:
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
    conn.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
  init_db()
  yield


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


# ---------------------------------------------------------
# 3. PAGE ROUTES (Add new pages here in the future!)
# ---------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def home(request: Request):
  user = get_current_user(request)
  if is_cfb_host(request):
    return templates.TemplateResponse(
        request=request,
        name="cfb/index.html",
        context={"user": user},
    )
  return templates.TemplateResponse(
      request=request,
      name="portfolio.html",
      context={"user": user},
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

  try:
    with get_db() as conn:
      with conn.cursor() as cur:
        cur.execute(
            """
                    INSERT INTO users (username, site_email, password_hash)
                    VALUES (%s, %s, %s)
                    """,
            (clean_user, site_email, pw_hash),
        )
      conn.commit()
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

  # Log the user in right away with a signed, HttpOnly cookie
  token = serializer.dumps({"username": clean_user, "site_email": site_email})
  response = RedirectResponse(url="/", status_code=303)
  response.set_cookie(
      key=SESSION_COOKIE,
      value=token,
      httponly=True,  # Blocks JavaScript from reading the cookie
      secure=True,  # Only sends over HTTPS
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

  with get_db() as conn:
    with conn.cursor() as cur:
      cur.execute(
          "SELECT username, site_email, password_hash FROM users WHERE"
          " site_email = %s",
          (clean_email,),
      )
      row = cur.fetchone()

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
      secure=True,
      samesite="lax",
      max_age=604800,
  )
  return response


@app.post("/logout")
def logout():
  response = RedirectResponse(url="/", status_code=303)
  response.delete_cookie(SESSION_COOKIE)
  return response
