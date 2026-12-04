"""Base de données SQLite : mesures brutes + agrégats par jour et par heure."""
import sqlite3
import time
from datetime import datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS mesures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    device TEXT,
    jour TEXT NOT NULL,
    heure INTEGER NOT NULL,
    pzem_ok INTEGER,
    tension REAL, courant REAL, puissance REAL,
    energie_kwh REAL, frequence REAL, fp REAL,
    sol_tension REAL, sol_courant REAL, sol_puissance REAL,
    wh_reseau REAL DEFAULT 0,
    wh_solaire REAL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mesures_ts ON mesures(ts);
CREATE INDEX IF NOT EXISTS idx_mesures_dev_ts ON mesures(device, ts);

-- Agrégats conservés indéfiniment (facture, historique)
CREATE TABLE IF NOT EXISTS jours (
    jour TEXT PRIMARY KEY,
    wh_reseau REAL DEFAULT 0,
    wh_solaire REAL DEFAULT 0,
    p_max REAL DEFAULT 0,
    sol_p_max REAL DEFAULT 0,
    coupure_s REAL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS heures (
    jour TEXT, heure INTEGER,
    wh_reseau REAL DEFAULT 0,
    wh_solaire REAL DEFAULT 0,
    p_min REAL,
    PRIMARY KEY (jour, heure)
);
CREATE TABLE IF NOT EXISTS utilisateurs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identifiant TEXT UNIQUE NOT NULL,
    nom TEXT,
    mot_de_passe TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'utilisateur',
    doit_changer INTEGER DEFAULT 0,
    cree_le REAL,
    derniere_connexion REAL
);
CREATE TABLE IF NOT EXISTS alertes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL, type TEXT, niveau TEXT, message TEXT,
    active INTEGER DEFAULT 1, ts_fin REAL
);
"""

DT_MAX_INTEGRATION_S = 300     # au-delà, trou de données : pas d'intégration
P_MAX_PLAUSIBLE_W = 20000      # filtre anti-valeurs aberrantes


def connecter(chemin):
    conn = sqlite3.connect(chemin, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def initialiser(chemin):
    conn = connecter(chemin)
    conn.executescript(SCHEMA)
    # Premier démarrage : création du compte administrateur par défaut
    if conn.execute("SELECT COUNT(*) FROM utilisateurs").fetchone()[0] == 0:
        import os
        from werkzeug.security import generate_password_hash
        mdp_admin = os.environ.get("ADMIN_PASSWORD", "admin123")
        conn.execute(
            "INSERT INTO utilisateurs (identifiant, nom, mot_de_passe, role, doit_changer, cree_le) "
            "VALUES (?,?,?,?,1,?)",
            ("admin", "Administrateur", generate_password_hash(mdp_admin), "admin", time.time()))
        print("[STEG IoT] Compte admin cree")
    conn.commit()
    conn.close()


def _f(x):
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


def inserer_mesure(conn, device, ts, m):
    """Insère une mesure, calcule l'énergie depuis la mesure précédente
    et met à jour les agrégats jour/heure. Retourne le dict de la mesure."""
    dt_local = datetime.fromtimestamp(ts)
    jour, heure = dt_local.strftime("%Y-%m-%d"), dt_local.hour

    pzem_ok = bool(m.get("pzem_ok", True))
    v, i, p = _f(m.get("v")), _f(m.get("i")), _f(m.get("p"))
    e, f, pf = _f(m.get("e")), _f(m.get("f")), _f(m.get("pf"))
    sv, si, sp = _f(m.get("sv")) or 0.0, _f(m.get("si")) or 0.0, _f(m.get("sp")) or 0.0
    if not pzem_ok:
        v = i = p = e = f = pf = None

    prec = conn.execute(
        "SELECT ts, pzem_ok, puissance, energie_kwh, sol_puissance FROM mesures "
        "WHERE device=? ORDER BY ts DESC LIMIT 1", (device,)).fetchone()

    wh_reseau = wh_solaire = coupure_s = 0.0
    if prec is not None:
        dt = ts - prec["ts"]
        if 0 < dt <= DT_MAX_INTEGRATION_S:
            # Solaire : intégration trapézoïdale de la puissance DC
            wh_solaire = (sp + (prec["sol_puissance"] or 0)) / 2 * dt / 3600
            if not pzem_ok:
                coupure_s = dt
        if pzem_ok and prec["pzem_ok"] and 0 < dt <= 86400:
            de = None
            if e is not None and prec["energie_kwh"] is not None:
                de = (e - prec["energie_kwh"]) * 1000          # Wh, compteur PZEM
            if de is not None and 0 <= de <= P_MAX_PLAUSIBLE_W * dt / 3600:
                wh_reseau = de
            elif dt <= DT_MAX_INTEGRATION_S and p is not None:
                # compteur remis à zéro ou absent : intégration de la puissance
                wh_reseau = (p + (prec["puissance"] or 0)) / 2 * dt / 3600

    conn.execute(
        """INSERT INTO mesures (ts, device, jour, heure, pzem_ok, tension, courant, puissance,
           energie_kwh, frequence, fp, sol_tension, sol_courant, sol_puissance, wh_reseau, wh_solaire)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (ts, device, jour, heure, int(pzem_ok), v, i, p, e, f, pf, sv, si, sp, wh_reseau, wh_solaire))

    conn.execute(
        """INSERT INTO jours (jour, wh_reseau, wh_solaire, p_max, sol_p_max, coupure_s)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(jour) DO UPDATE SET
             wh_reseau = wh_reseau + excluded.wh_reseau,
             wh_solaire = wh_solaire + excluded.wh_solaire,
             p_max = MAX(p_max, excluded.p_max),
             sol_p_max = MAX(sol_p_max, excluded.sol_p_max),
             coupure_s = coupure_s + excluded.coupure_s""",
        (jour, wh_reseau, wh_solaire, p or 0, sp, coupure_s))

    conn.execute(
        """INSERT INTO heures (jour, heure, wh_reseau, wh_solaire, p_min)
           VALUES (?,?,?,?,?)
           ON CONFLICT(jour, heure) DO UPDATE SET
             wh_reseau = wh_reseau + excluded.wh_reseau,
             wh_solaire = wh_solaire + excluded.wh_solaire,
             p_min = CASE WHEN excluded.p_min IS NULL THEN p_min
                          WHEN p_min IS NULL THEN excluded.p_min
                          ELSE MIN(p_min, excluded.p_min) END""",
        (jour, heure, wh_reseau, wh_solaire, p))

    return {"ts": ts, "pzem_ok": pzem_ok, "v": v, "i": i, "p": p, "e": e, "f": f, "pf": pf,
            "sv": sv, "si": si, "sp": sp}


def purger(conn, jours_retention):
    limite = time.time() - jours_retention * 86400
    conn.execute("DELETE FROM mesures WHERE ts < ?", (limite,))
    limite_jour = (datetime.now() - timedelta(days=400)).strftime("%Y-%m-%d")
    conn.execute("DELETE FROM heures WHERE jour < ?", (limite_jour,))
    conn.commit()
