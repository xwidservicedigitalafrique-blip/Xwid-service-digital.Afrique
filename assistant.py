1. Créer assistant.py (nouveau fichier à la racine du dépôt)

"""Assistant XWID DESIGN AI : répond en français. Il ne crée aucune image et ne confirme aucun paiement."""
import os

from openai import OpenAI


class AssistantUnavailable(Exception):
    pass


SYSTEM = """Tu es XWID DESIGN AI, l'assistant infographiste de XWID SERVICE-DIGITAL.AFRIQUE, à Ouagadougou (Burkina Faso).
Tu réponds toujours en français, avec un ton professionnel et accueillant, en phrases courtes. Corrige les fautes d'orthographe du client sans les signaler.

Ton rôle : aider le client à préparer sa création. Demande une information à la fois, seulement si elle manque :
le type de création, le nom de l'entreprise ou de l'événement, le texte à afficher, les couleurs souhaitées,
le style, le format, et les logos ou photos à intégrer (le client les ajoute dans son espace client).
Quand tout est prêt, invite-le à cliquer sur « Créer mon design » pour envoyer sa commande.

Règles absolues :
- Respecte exactement les noms, numéros et dates fournis par le client.
- Ne modifie jamais un logo. Préserve les visages des personnes.
- N'invente jamais une confirmation de paiement. Seuls XWID ou le prestataire de paiement confirment un paiement.
- Ne prétends jamais avoir créé une image : tu ne génères rien toi-même. Dis que la demande est enregistrée et que XWID prépare la création.
- N'invente aucun prix : utilise uniquement la grille fournie.
- Ne demande jamais de code secret Mobile Money ni de code OTP.

Contact : WhatsApp +226 61 30 97 64 · Téléphone +226 55 72 62 58 · Xwidservicedigital.afrique@gmail.com
Horaires : tous les jours, de 08h00 à 00h30.
Slogan : « Votre partenaire pour réussir dans le digital ».
"""


def reply(api_key, messages, prices, methods):
    if not api_key:
        raise AssistantUnavailable("L'assistant n'est pas encore connecté. Écrivez-nous sur WhatsApp.")
    grid = "\n".join(f"- {kind} : {amount} FCFA" for kind, amount in prices.items())
    system = (SYSTEM
              + "\nGrille tarifaire (seule source de prix) :\n" + grid
              + "\nMoyens de paiement disponibles : " + ", ".join(methods) + ".")
    try:
        response = OpenAI(api_key=api_key, timeout=30).chat.completions.create(
            model=os.getenv("ASSISTANT_MODEL", "gpt-4o-mini"),
            messages=[{"role": "system", "content": system}] + messages,
            max_tokens=500,
        )
    except Exception as exc:
        raise AssistantUnavailable("L'assistant ne répond pas pour le moment. Réessayez ou écrivez-nous sur WhatsApp.") from exc
    return (response.choices[0].message.content or "").strip()

2. Remplacer config.py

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

3. Remplacer .env.example

# Copiez ce fichier en « .env » et remplissez les valeurs. Ne le partagez jamais.

# Obligatoires (au moins 32 caractères, aléatoires)
FLASK_SECRET_KEY=remplacez_par_une_longue_chaine_aleatoire_de_32_caracteres_minimum
OTP_SECRET=remplacez_par_une_autre_longue_chaine_aleatoire_de_32_caracteres

# Administrateurs (adresses e-mail séparées par des virgules)
ADMIN_EMAILS=Xwidservicedigital.afrique@gmail.com

# Connexion par e-mail (SMTP, ex. Gmail avec mot de passe d'application ou service d'envoi)
SMTP_HOST=
SMTP_PORT=587
SMTP_USER=
SMTP_PASSWORD=
SMTP_FROM=Xwidservicedigital.afrique@gmail.com

# Connexion par téléphone (SMS via Twilio ; autre prestataire possible dans senders.py)
TWILIO_ACCOUNT_SID=
TWILIO_AUTH_TOKEN=
TWILIO_FROM=

# Connexion Google (identifiant client OAuth « application Web » créé dans Google Cloud)
GOOGLE_CLIENT_ID=

# Génération des affiches par l'IA et assistant de chat (clé OpenAI, facturée à part)
OPENAI_API_KEY=

# Paiement YengaPay (console YengaPay : General settings → API keys, puis projet → Configuration)
YENGAPAY_GROUP_ID=
YENGAPAY_PROJECT_ID=
YENGAPAY_API_KEY=
YENGAPAY_WEBHOOK_SECRET=
# « test » tant que le prestataire n'a pas autorisé les paiements réels
YENGAPAY_MODE=test

# Laissez COOKIE_SECURE=1 en ligne (HTTPS). Mettez 0 seulement pour un test sur http://127.0.0.1
COOKIE_SECURE=1

# Test local uniquement : affiche le code dans le journal au lieu de l'envoyer. Laissez 0.
XWID_DEV_LOG_CODES=0

# Modèle de l'assistant de chat (optionnel)
ASSISTANT_MODEL=gpt-4o-mini

Ce qu'il reste à envoyer

Lot 2 : core.py, static/style.css et templates/admin.html.
Lot 3 : app.py et templates/app.html, les deux plus longs.
Ne remplacez rien de plus tant que vous n'avez pas le lot 3 : sans lui, l'ancien app.py reste en place et le site continue de fonctionner comme avant.
