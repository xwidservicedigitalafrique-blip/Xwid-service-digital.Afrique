"""XWID DESIGN AI – serveur : connexion, commandes, paiements YengaPay, assistant et administration."""
import hashlib
import hmac
import json
import sqlite3
import uuid

from flask import Flask, abort, g, jsonify, render_template, request, send_file
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from PIL import Image
from werkzeug.exceptions import HTTPException

import assistant
import core
import creations
import senders
import yengapay
from config import load_config
from core import (
    AuthError, CODE_TTL, admin_required, check_code, current_user, discard_code, end_session,
    get_db, issue_code, limit_ip, login_required, normalize_email, normalize_phone, now,
    start_session, upsert_user,
)

DEFAULT_PRICES = {
    "Affiche publicitaire": 2500,
    "Logo": 5000,
    "Carte de visite": 3000,
    "Identité visuelle": 30000,
    "Flyer": 3000,
    "CV professionnel": 3000,
    "Publication réseaux sociaux": 2500,
}
DEFAULT_METHODS = ["Orange Money", "Moov Money", "Wave", "Sank Money", "Coris Money"]
PAYABLE = ("en_preparation", "apercu_pret", "correction_demandee", "paiement_a_verifier")
ADMIN_STATUSES = {"en_preparation", "apercu_pret", "correction_demandee", "paye", "livree", "refuse"}
UPLOAD_EXT = {"png", "jpg", "jpeg", "webp"}

app = Flask(__name__)
load_config(app)
core.init_db(app.config["DB_PATH"])
app.teardown_appcontext(core.close_db)


# ---------- erreurs et en-têtes ----------

@app.errorhandler(AuthError)
def _auth_error(err):
    return jsonify(error=err.message), err.status


@app.errorhandler(HTTPException)
def _http_error(err):
    return jsonify(error=err.description or err.name), err.code


@app.errorhandler(Exception)
def _unexpected(err):
    app.logger.exception("Erreur interne")
    con = g.pop("db", None)
    if con is not None:
        con.rollback()
        con.close()
    return jsonify(error="Erreur interne. Réessayez ou contactez XWID."), 500


@app.after_request
def _headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


# ---------- réglages (tarifs et moyens de paiement, modifiables par l'administrateur) ----------

def get_setting(key, default):
    row = get_db().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_setting(key, value):
    get_db().execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value)),
    )


def current_prices():
    stored = get_setting("prices", {})
    return {kind: int(stored.get(kind, default)) for kind, default in DEFAULT_PRICES.items()}


def methods():
    stored = get_setting("payment_methods", {})
    return {name: bool(stored.get(name, True)) for name in DEFAULT_METHODS}


def enabled_methods():
    return [name for name, on in methods().items() if on]


# ---------- aides ----------

def user_json(u):
    return {"id": u["id"], "email": u["email"], "phone": u["phone"], "name": u["name"],
            "is_admin": bool(u["is_admin"])}


def order_json(r):
    return {
        "id": r["id"], "kind": r["kind"], "title": r["title"], "price": r["price"],
        "status": r["status"], "created_at": r["created_at"], "paid_at": r["paid_at"],
        "correction_note": r["correction_note"],
        "preview_url": f"/api/orders/{r['id']}/preview" if r["preview_path"] else None,
        "can_download": r["status"] in ("paye", "livree") and bool(r["original_path"]),
    }


def _body():
    return request.get_json(silent=True) or {}


def _code(raw):
    value = str(raw or "").strip().replace(" ", "")
    if not value.isdigit() or len(value) != 6:
        raise AuthError("Le code doit contenir 6 chiffres.", 400)
    return value


def deliver_code(channel, destination, purpose, code):
    text = (f"Votre code de connexion XWID DESIGN AI : {code}. "
            "Il expire dans 5 minutes. Ne le partagez avec personne.")
    if app.config["DEV_LOG_CODES"]:
        app.logger.warning("[TEST LOCAL SEULEMENT] code %s pour %s", code, destination)
        return
    try:
        if channel == "email":
            senders.send_email(destination, "Votre code de connexion XWID", text)
        else:
            senders.send_sms(destination, text)
    except senders.NotConfigured:
        discard_code(purpose, destination)
        raise AuthError("L'envoi du code n'est pas encore configuré sur ce serveur.", 503)
    except senders.SendFailed:
        discard_code(purpose, destination)
        raise AuthError("Le code n'a pas pu être envoyé. Réessayez dans un instant.", 502)


def _finish_login(user):
    return start_session(jsonify(ok=True, user=user_json(user)), user)


def _own_order(order_id):
    row = get_db().execute(
        "SELECT * FROM orders WHERE id=? AND user_id=?", (order_id, current_user()["id"])
    ).fetchone()
    if row is None:
        abort(404)  # ne confirme pas l'existence d'une commande d'un autre client
    return row


# ---------- pages ----------

@app.get("/")
def home():
    return render_template("app.html", google_client_id=app.config["GOOGLE_CLIENT_ID"])


@app.get("/admin")
def admin_page():
    return render_template("admin.html")


@app.get("/api/catalog")
def catalog():
    return jsonify(prices=current_prices(), payment_methods=enabled_methods())


@app.get("/api/me")
def me():
    user = current_user()
    if user is None:
        raise AuthError("Non connecté.", 401)
    return jsonify(user=user_json(user))


@app.post("/api/auth/logout")
def logout():
    return end_session(jsonify(ok=True))


# ---------- connexion par e-mail ----------

@app.post("/api/auth/email/request")
def email_request():
    limit_ip("email-request")
    email = normalize_email(_body().get("email"))
    purpose = "login:email"
    deliver_code("email", email, purpose, issue_code(purpose, email))
    return jsonify(ok=True, expires_in=CODE_TTL)


@app.post("/api/auth/email/verify")
def email_verify():
    limit_ip("verify", 30, 600)
    body = _body()
    email = normalize_email(body.get("email"))
    check_code("login:email", email, _code(body.get("code")))
    return _finish_login(upsert_user(email=email))


# ---------- connexion par téléphone ----------

@app.post("/api/auth/phone/request")
def phone_request():
    limit_ip("phone-request")
    body = _body()
    phone = normalize_phone(body.get("country_code"), body.get("phone"))
    purpose = "login:phone"
    deliver_code("sms", phone, purpose, issue_code(purpose, phone))
    return jsonify(ok=True, expires_in=CODE_TTL)


@app.post("/api/auth/phone/verify")
def phone_verify():
    limit_ip("verify", 30, 600)
    body = _body()
    phone = normalize_phone(body.get("country_code"), body.get("phone"))
    check_code("login:phone", phone, _code(body.get("code")))
    return _finish_login(upsert_user(phone=phone))


# ---------- connexion Google ----------

@app.post("/api/auth/google")
def google_login():
    limit_ip("google", 30, 600)
    client_id = app.config["GOOGLE_CLIENT_ID"]
    if not client_id:
        raise AuthError("La connexion Google n'est pas encore configurée.", 503)
    try:
        info = id_token.verify_oauth2_token(_body().get("credential", ""), google_requests.Request(), client_id)
    except Exception:
        raise AuthError("Connexion Google refusée. Réessayez.", 401)
    if info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise AuthError("Connexion Google refusée. Réessayez.", 401)
    if not info.get("email_verified"):
        raise AuthError("Votre adresse Google n'est pas vérifiée.", 403)
    email = info["email"].lower()
    return _finish_login(upsert_user(email=email, google_sub=info["sub"], name=info.get("name")))


# ---------- commandes (client) ----------

@app.get("/api/orders")
@login_required
def list_orders():
    rows = get_db().execute(
        "SELECT * FROM orders WHERE user_id=? ORDER BY created_at DESC", (current_user()["id"],)
    ).fetchall()
    return jsonify(orders=[order_json(r) for r in rows])


@app.post("/api/orders")
@login_required
def create_order():
    user = current_user()
    body = _body()
    prices = current_prices()
    kind = body.get("kind")
    if kind not in prices:
        raise AuthError("Type de création inconnu.", 400)
    title = str(body.get("title") or "").strip()[:120]
    details = str(body.get("details") or "").strip()[:2000]
    if not title or not details:
        raise AuthError("Le titre et les informations à afficher sont obligatoires.", 400)

    order_id = uuid.uuid4().hex[:12].upper()
    status, preview_path, original_path = "en_preparation", None, None
    if body.get("generate"):
        if not app.config["OPENAI_API_KEY"]:
            raise AuthError("Génération indisponible : le service d'images n'est pas encore connecté.", 503)
        try:
            png = creations.generate(kind, title, details, app.config["OPENAI_API_KEY"])
        except Exception:
            app.logger.exception("Génération échouée")
            raise AuthError("La création n'a pas pu être générée. Réessayez.", 502)
        folder = app.config["PRIVATE_DIR"] / order_id
        folder.mkdir(parents=True)
        original_path = folder / "original.png"   # jamais servi directement
        original_path.write_bytes(png)
        preview_path = folder / "preview.jpg"     # aperçu filigrané
        creations.make_preview(original_path, preview_path)
        status = "apercu_pret"

    db = get_db()
    db.execute(
        "INSERT INTO orders(id, user_id, kind, title, details, price, status, preview_path, original_path, created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (order_id, user["id"], kind, title, details, prices[kind], status,
         str(preview_path) if preview_path else None, str(original_path) if original_path else None, now()),
    )
    row = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    return jsonify(order=order_json(row)), 201


@app.get("/api/orders/<order_id>/preview")
@login_required
def preview(order_id):
    row = _own_order(order_id)
    if not row["preview_path"]:
        abort(404)
    return send_file(row["preview_path"], mimetype="image/jpeg")


@app.get("/api/orders/<order_id>/download")
@login_required
def download(order_id):
    row = _own_order(order_id)
    if row["status"] not in ("paye", "livree") or not row["original_path"]:
        raise AuthError("Le fichier sans filigrane est disponible après confirmation du paiement.", 403)
    return send_file(row["original_path"], as_attachment=True, download_name=f"XWID-{order_id}.png")


@app.post("/api/orders/<order_id>/correction")
@login_required
def request_correction(order_id):
    row = _own_order(order_id)
    if row["status"] in ("paye", "livree", "refuse"):
        raise AuthError("Cette commande ne peut plus être modifiée ici. Écrivez à XWID sur WhatsApp.", 409)
    note = str(_body().get("note") or "").strip()
    if not (3 <= len(note) <= 1000):
        raise AuthError("Décrivez la correction souhaitée (1000 caractères maximum).", 400)
    get_db().execute(
        "UPDATE orders SET status='correction_demandee', correction_note=? WHERE id=?", (note, order_id)
    )
    return jsonify(ok=True, message="Correction envoyée. XWID vous répond.")


@app.post("/api/orders/<order_id>/payment")
@login_required
def claim_payment(order_id):
    row = _own_order(order_id)
    body = _body()
    operator = body.get("operator")
    reference = str(body.get("reference") or "").strip()
    if operator not in enabled_methods():
        raise AuthError("Choisissez un moyen de paiement proposé.", 400)
    if not (4 <= len(reference) <= 60):
        raise AuthError("Saisissez le code OTP ou la référence de la transaction.", 400)
    if row["status"] not in PAYABLE:
        raise AuthError("Cette commande n'attend plus de paiement.", 409)
    get_db().execute(
        "UPDATE orders SET status='paiement_a_verifier', payment_operator=?, payment_reference=? WHERE id=?",
        (operator, reference, order_id),
    )
    return jsonify(ok=True, message="Paiement envoyé. XWID le vérifie avant la livraison.")


@app.post("/api/orders/<order_id>/pay")
@login_required
def start_checkout(order_id):
    """Crée le paiement YengaPay. Le montant vient du serveur, jamais du navigateur."""
    row = _own_order(order_id)
    if row["status"] not in PAYABLE:
        raise AuthError("Cette commande n'attend plus de paiement.", 409)
    try:
        url, intent_id = yengapay.create_checkout(app.config, order_id, row["price"])
    except yengapay.YengaPayError as exc:
        raise AuthError(str(exc), 502)
    get_db().execute("UPDATE orders SET payment_intent_id=? WHERE id=?", (intent_id, order_id))
    return jsonify(checkout_url=url)


# ---------- assistant ----------

@app.post("/api/assistant")
@login_required
def assistant_chat():
    limit_ip("assistant", 60, 600)
    messages = _body().get("messages")
    if not isinstance(messages, list) or not messages:
        raise AuthError("Message invalide.", 400)
    clean = []
    for item in messages[-12:]:
        role = item.get("role") if isinstance(item, dict) else None
        content = str((item or {}).get("content") or "").strip()[:1000]
        if role not in ("user", "assistant") or not content:
            raise AuthError("Message invalide.", 400)
        clean.append({"role": role, "content": content})
    if clean[-1]["role"] != "user":
        raise AuthError("Message invalide.", 400)
    try:
        reply = assistant.reply(app.config["OPENAI_API_KEY"], clean, current_prices(), enabled_methods())
    except assistant.AssistantUnavailable as exc:
        raise AuthError(str(exc), 503)
    return jsonify(reply=reply)


# ---------- administration ----------

@app.get("/api/admin/orders")
@admin_required
def admin_orders():
    rows = get_db().execute(
        "SELECT o.*, u.email, u.phone FROM orders o JOIN users u ON u.id=o.user_id ORDER BY o.created_at DESC"
    ).fetchall()
    return jsonify(orders=[dict(order_json(r), email=r["email"], phone=r["phone"],
                                payment_operator=r["payment_operator"], payment_reference=r["payment_reference"])
                           for r in rows])


@app.post("/api/admin/orders/<order_id>/status")
@admin_required
def admin_status(order_id):
    target = _body().get("status")
    if target not in ADMIN_STATUSES:
        raise AuthError("Statut inconnu.", 400)
    db = get_db()
    row = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if row is None:
        abort(404)
    if row["status"] == "livree" and target != "livree":
        raise AuthError("Cette création a déjà été livrée.", 409)
    if target == "livree" and (row["status"] != "paye" or not row["original_path"]):
        raise AuthError("Ajoutez le fichier final et confirmez le paiement avant la livraison.", 409)
    if target == "paye":
        db.execute("UPDATE orders SET status='paye', paid_at=? WHERE id=?", (now(), order_id))
    else:
        db.execute("UPDATE orders SET status=? WHERE id=?", (target, order_id))
    return jsonify(ok=True)


@app.post("/api/admin/orders/<order_id>/final")
@admin_required
def admin_upload_final(order_id):
    db = get_db()
    if db.execute("SELECT 1 FROM orders WHERE id=?", (order_id,)).fetchone() is None:
        abort(404)
    file = request.files.get("file")
    if not file or "." not in (file.filename or "") or file.filename.rsplit(".", 1)[1].lower() not in UPLOAD_EXT:
        raise AuthError("Fichier accepté : PNG, JPG ou WEBP.", 400)
    try:
        image = Image.open(file.stream).convert("RGBA")
    except Exception:
        raise AuthError("Ce fichier n'est pas une image valide.", 400)
    folder = app.config["PRIVATE_DIR"] / order_id
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / "original.png"
    image.save(final, "PNG")
    preview_file = folder / "preview.jpg"
    creations.make_preview(final, preview_file)
    db.execute("UPDATE orders SET original_path=?, preview_path=? WHERE id=?",
               (str(final), str(preview_file), order_id))
    return jsonify(ok=True)


@app.get("/api/admin/settings")
@admin_required
def admin_settings():
    return jsonify(prices=current_prices(), payment_methods=methods())


@app.post("/api/admin/prices")
@admin_required
def admin_prices():
    incoming = _body().get("prices") or {}
    prices = current_prices()
    for kind, value in incoming.items():
        if kind not in DEFAULT_PRICES:
            raise AuthError(f"Prestation inconnue : {kind}", 400)
        try:
            amount = int(value)
        except (TypeError, ValueError):
            raise AuthError("Prix invalide.", 400)
        if not 0 <= amount <= 10_000_000:
            raise AuthError("Prix hors limites.", 400)
        prices[kind] = amount
    set_setting("prices", prices)
    return jsonify(prices=prices)


@app.post("/api/admin/payment-methods")
@admin_required
def admin_methods():
    incoming = _body().get("payment_methods") or {}
    current = methods()
    for name, on in incoming.items():
        if name not in DEFAULT_METHODS:
            raise AuthError(f"Moyen de paiement inconnu : {name}", 400)
        current[name] = bool(on)
    set_setting("payment_methods", current)
    return jsonify(payment_methods=current)


# ---------- paiement YengaPay : notification vérifiée ----------

@app.post("/api/payments/webhook")
def payment_webhook():
    """Seule une notification signée et contrôlée marque une commande comme payée."""
    raw = request.get_data(cache=False)
    if not yengapay.verify_signature(raw, request.headers.get("x-webhook-hash", ""),
                                     app.config["YENGAPAY_WEBHOOK_SECRET"]):
        raise AuthError("Signature invalide.", 401)
    body = request.get_json(silent=True) or {}
    if request.headers.get("x-yengapay-event") != "payment.success" or body.get("paymentStatus") != "DONE":
        return jsonify(ok=True, ignored=True)
    order_id = body.get("reference")
    trans_id = str(body.get("transId") or "")
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if order is None or not trans_id:
        raise AuthError("Commande ou transaction inconnue.", 404)
    if str(body.get("currency", "XOF")).upper() != "XOF":
        raise AuthError("Devise inattendue.", 400)
    try:
        paid = int(float(body.get("paymentGrossAmount")))
    except (TypeError, ValueError):
        raise AuthError("Montant absent.", 400)
    if paid != order["price"]:
        raise AuthError("Montant différent de la commande.", 400)
    try:
        db.execute("INSERT INTO payment_events(trans_id, order_id, received_at) VALUES(?,?,?)",
                   (trans_id, order_id, now()))
    except sqlite3.IntegrityError:
        return jsonify(ok=True, duplicate=True)  # déjà traité : pas de double livraison
    if order["status"] not in ("refuse", "paye", "livree"):
        db.execute("UPDATE orders SET status='paye', paid_at=?, payment_reference=? WHERE id=?",
                   (now(), trans_id, order_id))
    return jsonify(ok=True)


@app.get("/health")
def health():
    return jsonify(status="ok")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
