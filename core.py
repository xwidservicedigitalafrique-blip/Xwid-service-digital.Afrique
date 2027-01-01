"""Base de données, codes de vérification, sessions et limitation des tentatives."""
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
import uuid
from pathlib import Path
from functools import wraps

from flask import current_app, g, request

CODE_TTL = 300          # un code expire après 5 minutes
MAX_ATTEMPTS = 5        # essais par code
RESEND_COOLDOWN = 60    # délai minimum entre deux envois
SESSION_TTL = 7 * 86400
COOKIE = "xwid_session"

COUNTRIES = {
    "+226": "Burkina Faso", "+225": "Côte d'Ivoire", "+221": "Sénégal", "+223": "Mali",
    "+227": "Niger", "+228": "Togo", "+229": "Bénin", "+33": "France",
}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE,
    phone TEXT UNIQUE,
    google_sub TEXT UNIQUE,
    name TEXT,
    is_admin INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS otp_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    purpose TEXT NOT NULL,
    identifier TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    consumed INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_otp ON otp_codes(purpose, identifier);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rate_events (
    key TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rate ON rate_events(key, ts);
CREATE TABLE IF NOT EXISTS payment_events (
    trans_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    received_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    details TEXT NOT NULL,
    price INTEGER NOT NULL,
    status TEXT NOT NULL,
    preview_path TEXT,
    original_path TEXT,
    payment_operator TEXT,
    payment_reference TEXT,
    payment_intent_id TEXT,
    correction_note TEXT,
    created_at INTEGER NOT NULL,
    paid_at INTEGER
);
"""


class AuthError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def now():
    return int(time.time())


def init_db(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    # Anciennes bases : ajoute les colonnes manquantes sans rien effacer
    existing = {row[1] for row in con.execute("PRAGMA table_info(orders)")}
    for column in ("payment_intent_id", "correction_note"):
        if column not in existing:
            con.execute(f"ALTER TABLE orders ADD COLUMN {column} TEXT")
    con.commit()
    con.close()


def get_db():
    if "db" not in g:
        con = sqlite3.connect(current_app.config["DB_PATH"])
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        g.db = con
    return g.db


def close_db(exc=None):
    con = g.pop("db", None)
    if con is None:
        return
    if exc is None:
        con.commit()
    else:
        con.rollback()
    con.close()


def _sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _code_hash(purpose, identifier, code):
    key = current_app.config["OTP_SECRET"].encode()
    return hmac.new(key, f"{purpose}|{identifier}|{code}".encode(), hashlib.sha256).hexdigest()


def rate_ok(key, limit, window):
    db = get_db()
    t = now()
    count = db.execute("SELECT COUNT(*) FROM rate_events WHERE key=? AND ts>?", (key, t - window)).fetchone()[0]
    if count >= limit:
        return False
    db.execute("INSERT INTO rate_events(key, ts) VALUES(?, ?)", (key, t))
    return True


def limit_ip(scope, limit=20, window=600):
    if not rate_ok(f"ip:{scope}:{request.remote_addr}", limit, window):
        raise AuthError("Trop de tentatives depuis votre connexion. Réessayez plus tard.", 429)


def issue_code(purpose, identifier):
    """Crée un code à 6 chiffres. Seule son empreinte est enregistrée."""
    db = get_db()
    t = now()
    last = db.execute(
        "SELECT MAX(created_at) FROM otp_codes WHERE purpose=? AND identifier=?", (purpose, identifier)
    ).fetchone()[0]
    if last and t - last < RESEND_COOLDOWN:
        raise AuthError("Patientez un instant avant de demander un nouveau code.", 429)
    if not rate_ok(f"otp:{purpose}:{identifier}", 5, 900):
        raise AuthError("Trop de demandes de code. Réessayez dans 15 minutes.", 429)
    code = f"{secrets.randbelow(1_000_000):06d}"
    discard_code(purpose, identifier)
    db.execute(
        "INSERT INTO otp_codes(purpose, identifier, code_hash, expires_at, attempts, consumed, created_at) "
        "VALUES(?, ?, ?, ?, 0, 0, ?)",
        (purpose, identifier, _code_hash(purpose, identifier, code), t + CODE_TTL, t),
    )
    return code


def discard_code(purpose, identifier):
    get_db().execute(
        "UPDATE otp_codes SET consumed=1 WHERE purpose=? AND identifier=? AND consumed=0", (purpose, identifier)
    )


def check_code(purpose, identifier, code):
    db = get_db()
    row = db.execute(
        "SELECT * FROM otp_codes WHERE purpose=? AND identifier=? AND consumed=0 ORDER BY id DESC LIMIT 1",
        (purpose, identifier),
    ).fetchone()
    if row is None or row["expires_at"] < now():
        raise AuthError("Ce code a expiré ou n'existe plus. Demandez un nouveau code.", 400)
    if row["attempts"] >= MAX_ATTEMPTS:
        db.execute("UPDATE otp_codes SET consumed=1 WHERE id=?", (row["id"],))
        raise AuthError("Trop de tentatives. Demandez un nouveau code.", 429)
    db.execute("UPDATE otp_codes SET attempts=attempts+1 WHERE id=?", (row["id"],))
    if not hmac.compare_digest(row["code_hash"], _code_hash(purpose, identifier, code)):
        raise AuthError("Code incorrect. Vérifiez les 6 chiffres reçus.", 400)
    db.execute("UPDATE otp_codes SET consumed=1 WHERE id=?", (row["id"],))


def normalize_email(raw):
    value = str(raw or "").strip().lower()
    if len(value) > 254 or not EMAIL_RE.match(value):
        raise AuthError("Adresse e-mail invalide.", 400)
    return value


def normalize_phone(country, raw):
    if country not in COUNTRIES:
        raise AuthError("Indicatif non pris en charge.", 400)
    digits = re.sub(r"[\s().-]", "", str(raw or ""))
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if not digits.startswith("+"):
        digits = country + digits.lstrip("0")
    if not re.fullmatch(r"\+\d{8,15}", digits):
        raise AuthError("Numéro de téléphone invalide.", 400)
    return digits


def upsert_user(email=None, phone=None, google_sub=None, name=None):
    db = get_db()
    row = None
    for column, value in (("google_sub", google_sub), ("email", email), ("phone", phone)):
        if value and row is None:
            row = db.execute(f"SELECT * FROM users WHERE {column}=?", (value,)).fetchone()
    is_admin = bool(email) and email in current_app.config["ADMIN_EMAILS"]
    if row is None:
        user_id = uuid.uuid4().hex
        db.execute(
            "INSERT INTO users(id, email, phone, google_sub, name, is_admin, created_at) VALUES(?,?,?,?,?,?,?)",
            (user_id, email, phone, google_sub, name, int(is_admin), now()),
        )
    else:
        user_id = row["id"]
        db.execute(
            "UPDATE users SET email=COALESCE(email, ?), phone=COALESCE(phone, ?), "
            "google_sub=COALESCE(google_sub, ?), name=COALESCE(name, ?), is_admin=MAX(is_admin, ?) WHERE id=?",
            (email, phone, google_sub, name, int(is_admin), user_id),
        )
    return db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()


def start_session(response, user):
    token = secrets.token_urlsafe(32)
    get_db().execute(
        "INSERT INTO sessions(token_hash, user_id, expires_at) VALUES(?, ?, ?)",
        (_sha(token), user["id"], now() + SESSION_TTL),
    )
    response.set_cookie(
        COOKIE, token, max_age=SESSION_TTL, httponly=True, samesite="Lax", path="/",
        secure=current_app.config["COOKIE_SECURE"],
    )
    return response


def end_session(response):
    token = request.cookies.get(COOKIE)
    if token:
        get_db().execute("DELETE FROM sessions WHERE token_hash=?", (_sha(token),))
    response.delete_cookie(COOKIE, path="/")
    return response


def current_user():
    if "user" not in g:
        g.user = None
        token = request.cookies.get(COOKIE)
        if token:
            g.user = get_db().execute(
                "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
                "WHERE s.token_hash=? AND s.expires_at>?",
                (_sha(token), now()),
            ).fetchone()
    return g.user


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            raise AuthError("Connexion requise.", 401)
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            raise AuthError("Connexion requise.", 401)
        if not user["is_admin"]:
            raise AuthError("Accès réservé à l'administration XWID.", 403)
        return fn(*args, **kwargs)
    return wrapper
