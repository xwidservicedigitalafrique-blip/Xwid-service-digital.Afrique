Section 2 : contenu de config.py

"""Configuration lue depuis le fichier .env (voir .env.example)."""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
BASE = Path(__file__).resolve().parent


def _emails(name):
    return {e.strip().lower() for e in os.getenv(name, "").split(",") if e.strip()}


def load_config(app):
    secret = os.getenv("FLASK_SECRET_KEY", "")
    otp_secret = os.getenv("OTP_SECRET", "")
    if len(secret) < 32 or len(otp_secret) < 32:
        raise RuntimeError(
            "FLASK_SECRET_KEY et OTP_SECRET doivent contenir au moins 32 caractères "
            "(voir .env.example)."
        )
    private_dir = Path(os.getenv("PRIVATE_DIR", str(BASE / "private")))
    private_dir.mkdir(parents=True, exist_ok=True)
    app.config.update(
        SECRET_KEY=secret,
        OTP_SECRET=otp_secret,
        DB_PATH=os.getenv("DB_PATH", str(BASE / "data" / "xwid.db")),
        PRIVATE_DIR=private_dir,
        ADMIN_EMAILS=_emails("ADMIN_EMAILS"),
        GOOGLE_CLIENT_ID=os.getenv("GOOGLE_CLIENT_ID", ""),
        COOKIE_SECURE=os.getenv("COOKIE_SECURE", "1") == "1",
        OPENAI_API_KEY=os.getenv("OPENAI_API_KEY", ""),
        YENGAPAY_GROUP_ID=os.getenv("YENGAPAY_GROUP_ID", ""),
        YENGAPAY_PROJECT_ID=os.getenv("YENGAPAY_PROJECT_ID", ""),
        YENGAPAY_API_KEY=os.getenv("YENGAPAY_API_KEY", ""),
        YENGAPAY_WEBHOOK_SECRET=os.getenv("YENGAPAY_WEBHOOK_SECRET", ""),
        YENGAPAY_MODE=os.getenv("YENGAPAY_MODE", "test"),
        # Réservé aux tests sur votre ordinateur : affiche le code dans le journal du serveur
        # et ne l'envoie pas. Ne jamais activer en production.
        DEV_LOG_CODES=os.getenv("XWID_DEV_LOG_CODES", "0") == "1",
        MAX_CONTENT_LENGTH=12 * 1024 * 1024,
    )
