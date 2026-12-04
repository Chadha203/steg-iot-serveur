"""
STEG IoT - Serveur privé Raspberry Pi 4 (Flask + SQLite, sans MQTT)

- L'ESP8266/ESP32 envoie ses mesures en HTTP POST sur /api/mesures (clé API).
- Le tableau de bord est protégé par identifiant / mot de passe.
  Premier démarrage : identifiant "admin", mot de passe "admin123" (à changer).
"""
import json
import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from functools import wraps

from flask import (Flask, jsonify, request, render_template, g, session,
                   redirect, url_for)
from werkzeug.security import generate_password_hash, check_password_hash

import analyse
import db
from facturation import calculer_facture

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("STEG_DB", os.path.join(BASE, "steg_iot.db"))
CONFIG_PATH = os.environ.get("STEG_CONFIG", os.path.join(BASE, "config.json"))
SECRET_PATH = os.path.join(BASE, "secret.key")

app = Flask(__name__)
verrou_ecriture = threading.Lock()
_derniere_eval = {"t": 0}
_echecs_login = {}          # ip -> [nb_echecs, bloque_jusqu_a]


# ---------------------------------------------------------------- sécurité session
def cle_secrete():
    """Clé de signature des cookies (variable SECRET_KEY sur Render)."""
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    if not os.path.exists(SECRET_PATH):
        with open(SECRET_PATH, "w") as f:
            f.write(secrets.token_hex(32))
    with open(SECRET_PATH) as f:
        return f.read().strip()


app.secret_key = cle_secrete()
app.permanent_session_lifetime = timedelta(days=7)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")


# ---------------------------------------------------------------- config / base
def charger_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)
    # Sur Render, la clé API est une variable secrète (pas dans GitHub)
    if os.environ.get("API_KEY"):
        cfg["api_key"] = os.environ["API_KEY"]
    return cfg


def sauver_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CONFIG_PATH)


def get_conn():
    if "conn" not in g:
        g.conn = db.connecter(DB_PATH)
    return g.conn


@app.teardown_appcontext
def fermer(_exc):
    c = g.pop("conn", None)
    if c is not None:
        c.close()


# ---------------------------------------------------------------- utilisateurs
def utilisateur_courant():
    uid = session.get("uid")
    if not uid:
        return None
    r = get_conn().execute(
        "SELECT id, identifiant, nom, role, doit_changer, derniere_connexion "
        "FROM utilisateurs WHERE id=?", (uid,)).fetchone()
    return dict(r) if r else None


def login_requis(f):
    @wraps(f)
    def enveloppe(*a, **k):
        u = utilisateur_courant()
        if not u:
            session.clear()
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "erreur": "Non connecté"}), 401
            return redirect(url_for("login"))
        g.user = u
        return f(*a, **k)
    return enveloppe


def admin_requis(f):
    @wraps(f)
    @login_requis
    def enveloppe(*a, **k):
        if g.user["role"] != "admin":
            return jsonify({"ok": False, "erreur": "Réservé à l'administrateur"}), 403
        return f(*a, **k)
    return enveloppe


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if utilisateur_courant():
            return redirect(url_for("index"))
        return render_template("login.html", erreur=None)

    ip = request.remote_addr or "?"
    nb, bloque = _echecs_login.get(ip, [0, 0])
    if time.time() < bloque:
        attente = int(bloque - time.time()) // 60 + 1
        return render_template("login.html",
                               erreur=f"Trop de tentatives. Réessayez dans {attente} min."), 429

    ident = request.form.get("identifiant", "").strip().lower()
    mdp = request.form.get("mot_de_passe", "")
    conn = get_conn()
    r = conn.execute("SELECT * FROM utilisateurs WHERE identifiant=?", (ident,)).fetchone()
    if r is None or not check_password_hash(r["mot_de_passe"], mdp):
        nb += 1
        # 5 échecs => blocage de 5 minutes pour cette adresse IP
        _echecs_login[ip] = [0, time.time() + 300] if nb >= 5 else [nb, 0]
        return render_template("login.html", erreur="Identifiant ou mot de passe incorrect.",
                               identifiant=ident), 401

    _echecs_login.pop(ip, None)
    session.clear()
    session["uid"] = r["id"]
    session.permanent = bool(request.form.get("se_souvenir"))
    with verrou_ecriture:
        conn.execute("UPDATE utilisateurs SET derniere_connexion=? WHERE id=?", (time.time(), r["id"]))
        conn.commit()
    return redirect(url_for("index"))


@app.get("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.get("/api/moi")
@login_requis
def api_moi():
    return jsonify(g.user)


@app.post("/api/mot-de-passe")
@login_requis
def api_mot_de_passe():
    d = request.get_json(silent=True) or {}
    conn = get_conn()
    r = conn.execute("SELECT mot_de_passe FROM utilisateurs WHERE id=?", (g.user["id"],)).fetchone()
    if not check_password_hash(r["mot_de_passe"], d.get("ancien", "")):
        return jsonify({"ok": False, "erreur": "Ancien mot de passe incorrect."}), 400
    nouveau = d.get("nouveau", "")
    if len(nouveau) < 6:
        return jsonify({"ok": False, "erreur": "Le nouveau mot de passe doit faire au moins 6 caractères."}), 400
    with verrou_ecriture:
        conn.execute("UPDATE utilisateurs SET mot_de_passe=?, doit_changer=0 WHERE id=?",
                     (generate_password_hash(nouveau), g.user["id"]))
        conn.commit()
    return jsonify({"ok": True})


@app.route("/api/utilisateurs", methods=["GET", "POST"])
@admin_requis
def api_utilisateurs():
    conn = get_conn()
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        ident = d.get("identifiant", "").strip().lower()
        mdp = d.get("mot_de_passe", "")
        role = "admin" if d.get("role") == "admin" else "utilisateur"
        if not ident or len(mdp) < 6:
            return jsonify({"ok": False, "erreur": "Identifiant requis et mot de passe ≥ 6 caractères."}), 400
        try:
            with verrou_ecriture:
                conn.execute(
                    "INSERT INTO utilisateurs (identifiant, nom, mot_de_passe, role, doit_changer, cree_le) "
                    "VALUES (?,?,?,?,1,?)",
                    (ident, d.get("nom", ident), generate_password_hash(mdp), role, time.time()))
                conn.commit()
        except Exception:
            return jsonify({"ok": False, "erreur": "Cet identifiant existe déjà."}), 400
        return jsonify({"ok": True})
    rows = conn.execute("SELECT id, identifiant, nom, role, cree_le, derniere_connexion "
                        "FROM utilisateurs ORDER BY id").fetchall()
    return jsonify([dict(r) for r in rows])


@app.delete("/api/utilisateurs/<int:uid>")
@admin_requis
def api_supprimer_utilisateur(uid):
    if uid == g.user["id"]:
        return jsonify({"ok": False, "erreur": "Vous ne pouvez pas supprimer votre propre compte."}), 400
    conn = get_conn()
    with verrou_ecriture:
        conn.execute("DELETE FROM utilisateurs WHERE id=?", (uid,))
        conn.commit()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- réception ESP
@app.post("/api/mesures")
def recevoir_mesures():
    """Appelé par l'ESP : protégé par la clé API (pas par la session)."""
    cfg = charger_config()
    if request.headers.get("X-API-Key") != cfg["api_key"]:
        return jsonify({"ok": False, "erreur": "clé API invalide"}), 401

    data = request.get_json(silent=True) or {}
    device = str(data.get("device", "esp"))[:40]
    mesures = data.get("mesures")
    if mesures is None:
        mesures = [data]
    if not isinstance(mesures, list):
        return jsonify({"ok": False, "erreur": "format"}), 400

    maintenant = time.time()
    conn = get_conn()
    derniere = None
    with verrou_ecriture:
        for m in mesures:
            if "ts" in m:
                ts = float(m["ts"])
            else:
                ts = maintenant - float(m.get("age_ms", 0)) / 1000.0
            derniere = db.inserer_mesure(conn, device, ts, m)

        if derniere and maintenant - derniere["ts"] < 120:
            analyse.alertes_instantanees(conn, cfg, derniere)
            if maintenant - _derniere_eval["t"] > 60:
                analyse.alertes_periodiques(conn, cfg)
                _derniere_eval["t"] = maintenant
        conn.commit()
        niveau = analyse.niveau_global(conn)

    return jsonify({"ok": True, "recues": len(mesures), "alerte": niveau})


# ---------------------------------------------------------------- API lecture
@app.get("/api/live")
@login_requis
def api_live():
    return jsonify(analyse.derniere_mesure(get_conn()))


@app.get("/api/jour")
@login_requis
def api_jour():
    jour = request.args.get("date", datetime.now().strftime("%Y-%m-%d"))
    conn = get_conn()
    r = conn.execute("SELECT * FROM jours WHERE jour=?", (jour,)).fetchone()
    return jsonify({"jour": jour, "totaux": dict(r) if r else None,
                    "profil": analyse.profil_horaire(conn, jour)})


@app.get("/api/mois")
@login_requis
def api_mois():
    return jsonify(analyse.bilan_mois(get_conn(), charger_config()))


@app.get("/api/historique")
@login_requis
def api_historique():
    return jsonify(analyse.historique(get_conn(), charger_config()))


@app.get("/api/facture")
@login_requis
def api_facture():
    cfg = charger_config()
    kwh = float(request.args.get("kwh", 0))
    kva = float(request.args.get("kva", cfg["puissance_souscrite_kva"]))
    nb = max(1, int(request.args.get("mois", 1)))
    return jsonify(calculer_facture(kwh, kva, cfg["tarif_steg"], nb))


@app.get("/api/alertes")
@login_requis
def api_alertes():
    conn = get_conn()
    return jsonify({"actives": analyse.alertes_actives(conn),
                    "historique": analyse.historique_alertes(conn)})


@app.get("/api/conseils")
@login_requis
def api_conseils():
    return jsonify(analyse.conseils(get_conn(), charger_config()))


@app.get("/api/solaire")
@login_requis
def api_solaire():
    return jsonify(analyse.stats_solaire(get_conn(), charger_config()))


@app.get("/api/dashboard")
@login_requis
def api_dashboard():
    conn, cfg = get_conn(), charger_config()
    return jsonify({
        "live": analyse.derniere_mesure(conn),
        "mois": analyse.bilan_mois(conn, cfg),
        "alertes": analyse.alertes_actives(conn),
        "historique_alertes": analyse.historique_alertes(conn, 15),
        "conseils": analyse.conseils(conn, cfg),
        "solaire": analyse.stats_solaire(conn, cfg),
        "historique": analyse.historique(conn, cfg),
        "config": {k: cfg[k] for k in ("puissance_souscrite_kva", "budget_mensuel_dt", "seuil_jour_kwh")},
        "utilisateur": g.user,
        "serveur_ts": time.time(),
    })


@app.route("/api/config", methods=["GET", "POST"])
@login_requis
def api_config():
    cfg = charger_config()
    if request.method == "POST":
        if g.user["role"] != "admin":
            return jsonify({"ok": False, "erreur": "Réservé à l'administrateur"}), 403
        d = request.get_json(silent=True) or {}
        for cle in ("puissance_souscrite_kva", "budget_mensuel_dt", "seuil_jour_kwh"):
            if cle in d:
                cfg[cle] = float(d[cle])
        sauver_config(cfg)
    return jsonify({k: v for k, v in cfg.items() if k != "api_key"})


@app.post("/api/alertes/<int:aid>/acquitter")
@login_requis
def acquitter(aid):
    conn = get_conn()
    with verrou_ecriture:
        conn.execute("UPDATE alertes SET active=0, ts_fin=? WHERE id=?", (time.time(), aid))
        conn.commit()
    return jsonify({"ok": True})


@app.get("/")
@login_requis
def index():
    return render_template("index.html")


# ---------------------------------------------------------------- tâche de fond
def tache_fond():
    derniere_purge = 0
    while True:
        try:
            cfg = charger_config()
            conn = db.connecter(DB_PATH)
            with verrou_ecriture:
                analyse.watchdog(conn, cfg)
                analyse.alertes_periodiques(conn, cfg)
                conn.commit()
                if time.time() - derniere_purge > 3600:
                    db.purger(conn, cfg.get("retention_mesures_jours", 30))
                    derniere_purge = time.time()
            conn.close()
        except Exception as e:
            print("[tache_fond]", e)
        time.sleep(15)


print("=" * 60)
print("[STEG IoT] VERSION 3 (avec logo) - dossier :", BASE)
print("[STEG IoT] Serveur demarre")
print("=" * 60)
db.initialiser(DB_PATH)
threading.Thread(target=tache_fond, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), threaded=True)
