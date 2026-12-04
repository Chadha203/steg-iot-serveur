"""Analyses : consommation, estimation de facture, alertes, conseils, solaire."""
import time
from calendar import monthrange
from datetime import datetime, timedelta

from facturation import calculer_facture, trouver_tranche, surcout_seuil

NIVEAUX = {"critique": 2, "attention": 1, "info": 0}


# ===================================================================
#  CONSOMMATION
# ===================================================================
def jours_du_mois(conn, annee, mois):
    prefixe = f"{annee:04d}-{mois:02d}"
    rows = conn.execute(
        "SELECT * FROM jours WHERE jour LIKE ? ORDER BY jour", (prefixe + "-%",)).fetchall()
    par_jour = {r["jour"]: r for r in rows}
    res = []
    for d in range(1, monthrange(annee, mois)[1] + 1):
        j = f"{prefixe}-{d:02d}"
        r = par_jour.get(j)
        res.append({
            "jour": j,
            "kwh_reseau": round(r["wh_reseau"] / 1000, 3) if r else 0,
            "kwh_solaire": round(r["wh_solaire"] / 1000, 3) if r else 0,
            "p_max": round(r["p_max"], 0) if r else 0,
            "coupure_min": round(r["coupure_s"] / 60, 1) if r else 0,
        })
    return res


def moyenne_recente(conn, avant_jour, n=7):
    """Moyenne kWh réseau/jour sur les n derniers jours complets."""
    rows = conn.execute(
        "SELECT wh_reseau FROM jours WHERE jour < ? ORDER BY jour DESC LIMIT ?",
        (avant_jour, n)).fetchall()
    rows = [r["wh_reseau"] for r in rows if r["wh_reseau"] > 0]
    return (sum(rows) / len(rows) / 1000) if rows else None


def bilan_mois(conn, cfg, maintenant=None):
    maintenant = maintenant or datetime.now()
    kva, tarif = cfg["puissance_souscrite_kva"], cfg["tarif_steg"]
    a, m = maintenant.year, maintenant.month
    nb_jours = monthrange(a, m)[1]
    jours = jours_du_mois(conn, a, m)
    kwh = sum(j["kwh_reseau"] for j in jours)
    kwh_sol = sum(j["kwh_solaire"] for j in jours)

    debut = maintenant.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    ecoules = max((maintenant - debut).total_seconds() / 86400, 0.01)
    restants = nb_jours - ecoules
    aujourd_hui = maintenant.strftime("%Y-%m-%d")

    moy = moyenne_recente(conn, aujourd_hui)
    if moy is None:
        moy = kwh / ecoules
    projection = kwh + moy * restants

    return {
        "mois": f"{a:04d}-{m:02d}",
        "jours": jours,
        "kwh_a_date": round(kwh, 2),
        "kwh_solaire_a_date": round(kwh_sol, 2),
        "jours_ecoules": round(ecoules, 2),
        "nb_jours": nb_jours,
        "moyenne_jour_kwh": round(moy, 2),
        "projection_kwh": round(projection, 1),
        "facture_a_date": calculer_facture(kwh, kva, tarif),
        "facture_estimee": calculer_facture(projection, kva, tarif),
        "budget_dt": cfg.get("budget_mensuel_dt"),
    }


def historique(conn, cfg, nb_mois=12):
    rows = conn.execute(
        """SELECT substr(jour,1,7) AS mois, SUM(wh_reseau) AS wr, SUM(wh_solaire) AS ws,
                  MAX(p_max) AS pmax, SUM(coupure_s) AS cs
           FROM jours GROUP BY mois ORDER BY mois DESC LIMIT ?""", (nb_mois,)).fetchall()
    kva, tarif = cfg["puissance_souscrite_kva"], cfg["tarif_steg"]
    res = []
    for r in rows:
        kwh = r["wr"] / 1000
        fac = calculer_facture(kwh, kva, tarif)
        res.append({"mois": r["mois"], "kwh_reseau": round(kwh, 1),
                    "kwh_solaire": round(r["ws"] / 1000, 1),
                    "facture_dt": fac["total_dt"], "tranche": fac["tranche"],
                    "p_max": round(r["pmax"] or 0), "coupure_min": round((r["cs"] or 0) / 60, 1)})
    return res


def derniere_mesure(conn):
    r = conn.execute("SELECT * FROM mesures ORDER BY ts DESC LIMIT 1").fetchone()
    return dict(r) if r else None


def profil_horaire(conn, jour):
    rows = conn.execute("SELECT * FROM heures WHERE jour=? ORDER BY heure", (jour,)).fetchall()
    par_h = {r["heure"]: r for r in rows}
    return [{"heure": h,
             "wh_reseau": round(par_h[h]["wh_reseau"], 1) if h in par_h else 0,
             "wh_solaire": round(par_h[h]["wh_solaire"], 1) if h in par_h else 0}
            for h in range(24)]


# ===================================================================
#  ALERTES
# ===================================================================
def lever(conn, type_, niveau, message):
    r = conn.execute("SELECT id FROM alertes WHERE type=? AND active=1", (type_,)).fetchone()
    if r:
        conn.execute("UPDATE alertes SET message=?, niveau=? WHERE id=?", (message, niveau, r["id"]))
    else:
        conn.execute("INSERT INTO alertes (ts, type, niveau, message, active) VALUES (?,?,?,?,1)",
                     (time.time(), type_, niveau, message))


def resoudre(conn, type_):
    conn.execute("UPDATE alertes SET active=0, ts_fin=? WHERE type=? AND active=1",
                 (time.time(), type_))


def condition(conn, actif, type_, niveau, message):
    if actif:
        lever(conn, type_, niveau, message)
    else:
        resoudre(conn, type_)


def alertes_instantanees(conn, cfg, m):
    """Évaluées à chaque mesure récente."""
    s = cfg["seuils"]
    kva = cfg["puissance_souscrite_kva"]
    condition(conn, not m["pzem_ok"], "COUPURE", "critique",
              "Coupure de courant détectée : le PZEM ne répond plus (secteur absent).")
    resoudre(conn, "COMMUNICATION")            # des données arrivent à nouveau
    if not m["pzem_ok"]:
        for t in ("SOUS_TENSION", "SURTENSION", "SURCHARGE", "FREQUENCE", "FACTEUR_PUISSANCE"):
            resoudre(conn, t)
        return
    v, p, f, pf = m["v"], m["p"], m["f"], m["pf"]

    condition(conn, v is not None and v < s["tension_min_v"], "SOUS_TENSION",
              "critique" if v is not None and v < s["tension_min_v"] - 20 else "attention",
              f"Tension basse ({v} V) : risque de coupure / délestage et danger pour les moteurs "
              f"(frigo, climatiseur).")
    condition(conn, v is not None and v > s["tension_max_v"], "SURTENSION", "critique",
              f"Surtension ({v} V) : débranchez les appareils sensibles.")

    p_lim = kva * 1000 * s["surcharge_ratio"]
    condition(conn, p is not None and p > p_lim, "SURCHARGE", "critique",
              f"Surcharge : {p:.0f} W pour {kva} kVA souscrits. Risque de déclenchement du "
              f"disjoncteur (coupure). Arrêtez un gros appareil." if p else "")
    condition(conn, f is not None and not (s["frequence_min_hz"] <= f <= s["frequence_max_hz"]),
              "FREQUENCE", "attention", f"Fréquence anormale ({f} Hz) : réseau instable.")
    condition(conn, pf is not None and p is not None and p > 300 and pf < s["fp_min"],
              "FACTEUR_PUISSANCE", "info",
              f"Facteur de puissance faible ({pf}) : appareils inductifs (moteurs) peu efficaces.")


def alertes_periodiques(conn, cfg):
    """Évaluées environ chaque minute (alertes de consommation / facture)."""
    kva, tarif = cfg["puissance_souscrite_kva"], cfg["tarif_steg"]
    b = bilan_mois(conn, cfg)
    aujourd_hui = datetime.now().strftime("%Y-%m-%d")
    j = next((x for x in b["jours"] if x["jour"] == aujourd_hui), None)
    kwh_j = j["kwh_reseau"] if j else 0

    condition(conn, kwh_j > cfg["seuil_jour_kwh"], "DEPASSEMENT_JOUR", "attention",
              f"Consommation du jour ({kwh_j:.1f} kWh) au-dessus du seuil fixé "
              f"({cfg['seuil_jour_kwh']} kWh).")

    # La projection fait-elle franchir une borne de tranche par rapport
    # à la consommation déjà réalisée ? (effet de seuil = surcoût sur tout le mois)
    t_proj = trouver_tranche(b["projection_kwh"], kva, tarif)
    borne, surcout = surcout_seuil(b["kwh_a_date"], kva, tarif)
    franchit = borne is not None and b["projection_kwh"] > borne
    condition(conn, franchit, "DEPASSEMENT_TRANCHE", "attention",
              f"Au rythme actuel vous consommerez {b['projection_kwh']:.0f} kWh ce mois et dépasserez "
              f"{borne} kWh : passage en tranche « {t_proj[0]} » ({t_proj[1]:.3f} DT/kWh appliqué à "
              f"TOUTE la consommation, +{surcout:.2f} DT dès le 1er kWh de trop).")

    budget = cfg.get("budget_mensuel_dt")
    est = b["facture_estimee"]["total_dt"]
    condition(conn, bool(budget) and est > budget, "BUDGET", "attention",
              f"Facture estimée {est:.3f} DT > budget de {budget} DT.")


def watchdog(conn, cfg):
    d = conn.execute("SELECT MAX(ts) AS t FROM mesures").fetchone()["t"]
    delai = cfg["seuils"]["perte_communication_s"]
    perdu = d is not None and time.time() - d > delai
    condition(conn, perdu, "COMMUNICATION", "critique",
              f"Aucune donnée de l'ESP32 depuis plus de {delai} s "
              f"(coupure totale, Wi-Fi ou ESP32 hors service).")


def alertes_actives(conn):
    rows = conn.execute("SELECT * FROM alertes WHERE active=1 ORDER BY ts DESC").fetchall()
    return [dict(r) for r in rows]


def niveau_global(conn):
    niv = ""
    for a in alertes_actives(conn):
        if a["niveau"] in ("critique", "attention") and NIVEAUX[a["niveau"]] > NIVEAUX.get(niv, -1):
            niv = a["niveau"]
    return niv


def historique_alertes(conn, n=50):
    return [dict(r) for r in conn.execute(
        "SELECT * FROM alertes ORDER BY ts DESC LIMIT ?", (n,)).fetchall()]


# ===================================================================
#  SOLAIRE
# ===================================================================
def stats_solaire(conn, cfg):
    kva, tarif = cfg["puissance_souscrite_kva"], cfg["tarif_steg"]
    maintenant = datetime.now()
    aujourd_hui = maintenant.strftime("%Y-%m-%d")
    der = derniere_mesure(conn) or {}

    j = conn.execute("SELECT * FROM jours WHERE jour=?", (aujourd_hui,)).fetchone()
    b = bilan_mois(conn, cfg, maintenant)
    kwh_reseau, kwh_sol = b["kwh_a_date"], b["kwh_solaire_a_date"]
    conso_maison = kwh_reseau + kwh_sol

    # Économie réelle : ce qu'on aurait payé sans solaire - ce qu'on paie
    sans = calculer_facture(conso_maison, kva, tarif)["total_dt"]
    avec = calculer_facture(kwh_reseau, kva, tarif)["total_dt"]

    sept = []
    for k in range(6, -1, -1):
        d = (maintenant - timedelta(days=k)).strftime("%Y-%m-%d")
        r = conn.execute("SELECT wh_solaire, wh_reseau FROM jours WHERE jour=?", (d,)).fetchone()
        sept.append({"jour": d,
                     "kwh_solaire": round(r["wh_solaire"] / 1000, 3) if r else 0,
                     "kwh_reseau": round(r["wh_reseau"] / 1000, 3) if r else 0})

    return {
        "instantane": {"tension_v": der.get("sol_tension"), "courant_a": der.get("sol_courant"),
                       "puissance_w": der.get("sol_puissance")},
        "aujourd_hui": {
            "production_wh": round(j["wh_solaire"], 1) if j else 0,
            "conso_reseau_wh": round(j["wh_reseau"], 1) if j else 0,
            "puissance_max_w": round(j["sol_p_max"], 1) if j else 0,
        },
        "mois": {
            "production_kwh": round(kwh_sol, 2),
            "conso_reseau_kwh": round(kwh_reseau, 2),
            "conso_maison_kwh": round(conso_maison, 2),
            "taux_couverture_pct": round(100 * kwh_sol / conso_maison, 1) if conso_maison else 0,
            "economie_dt": round(sans - avec, 3),
        },
        "profil_aujourd_hui": profil_horaire(conn, aujourd_hui),
        "sept_jours": sept,
    }


# ===================================================================
#  CONSEILS
# ===================================================================
def conseils(conn, cfg):
    kva, tarif, s = cfg["puissance_souscrite_kva"], cfg["tarif_steg"], cfg["seuils"]
    b = bilan_mois(conn, cfg)
    res = []
    proj = b["projection_kwh"]
    restants = max(b["nb_jours"] - b["jours_ecoules"], 1)

    # 1) Effet de seuil des tranches
    tranches = tarif["normal"]["tranches"]
    bornes = [t[0] for t in tranches if t[0] is not None]
    inf = max([x for x in bornes if x < proj], default=None)
    if inf is not None and proj - inf < 0.25 * inf:
        reste_permis = inf - b["kwh_a_date"]
        gain = calculer_facture(proj, kva, tarif)["total_dt"] - calculer_facture(inf, kva, tarif)["total_dt"]
        if reste_permis > 0:
            res.append({"titre": f"Restez sous {inf} kWh ce mois",
                        "texte": f"Projection : {proj:.0f} kWh. En limitant votre consommation à "
                                 f"{reste_permis / restants:.1f} kWh/jour (au lieu de "
                                 f"{b['moyenne_jour_kwh']:.1f}), vous restez dans la tranche inférieure.",
                        "gain_dt": round(gain, 3)})

    # 2) Consommation de veille (nuit 1h-5h)
    d3 = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
    r = conn.execute("SELECT AVG(p_min) AS pm FROM heures WHERE jour>=? AND heure BETWEEN 1 AND 4 "
                     "AND p_min IS NOT NULL", (d3,)).fetchone()
    if r and r["pm"] and r["pm"] > s["veille_w"]:
        kwh_mois = r["pm"] * 24 * 30 / 1000
        res.append({"titre": "Consommation de veille élevée",
                    "texte": f"La nuit, la maison consomme au minimum {r['pm']:.0f} W en permanence "
                             f"(≈ {kwh_mois:.0f} kWh/mois). Débranchez box TV, chargeurs, consoles, "
                             f"ou utilisez des multiprises à interrupteur.",
                    "gain_dt": round(kwh_mois * 0.5 * calculer_facture(proj, kva, tarif)["cout_moyen_kwh"], 3)})

    # 3) Heures de pointe (18h-22h)
    d7 = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    r = conn.execute("""SELECT SUM(CASE WHEN heure BETWEEN 18 AND 21 THEN wh_reseau ELSE 0 END) AS pointe,
                               SUM(wh_reseau) AS tot FROM heures WHERE jour>=?""", (d7,)).fetchone()
    if r and r["tot"] and r["pointe"] / r["tot"] > 0.35:
        res.append({"titre": "Beaucoup de consommation entre 18h et 22h",
                    "texte": f"{100 * r['pointe'] / r['tot']:.0f} % de votre consommation a lieu aux heures "
                             f"de pointe, période où le réseau est le plus chargé (risque de délestage). "
                             f"Décalez lave-linge, chauffe-eau et fer à repasser hors de cette plage."})

    # 4) Pics de puissance
    pmax = max((j["p_max"] for j in b["jours"]), default=0)
    if pmax > 0.8 * kva * 1000:
        res.append({"titre": "Pics de puissance proches de la limite",
                    "texte": f"Pic mesuré : {pmax:.0f} W pour {kva} kVA souscrits. Évitez de faire "
                             f"fonctionner en même temps climatiseur, four et chauffe-eau électrique."})

    # 5) Facteur de puissance
    r = conn.execute("SELECT AVG(fp) AS fp FROM mesures WHERE puissance > 300 AND ts > ?",
                     (time.time() - 86400,)).fetchone()
    if r and r["fp"] and r["fp"] < s["fp_min"]:
        res.append({"titre": "Facteur de puissance faible",
                    "texte": f"FP moyen {r['fp']:.2f}. Les moteurs anciens (pompes, climatiseurs) sont en "
                             f"cause : entretien ou remplacement par des modèles inverter."})

    # 6) Solaire
    sol = conn.execute("SELECT SUM(wh_solaire) AS s FROM jours WHERE jour>=?", (d7,)).fetchone()["s"] or 0
    if sol > 0:
        r = conn.execute("""SELECT SUM(CASE WHEN heure BETWEEN 10 AND 15 THEN wh_solaire ELSE 0 END) AS midi
                            FROM heures WHERE jour>=?""", (d7,)).fetchone()
        res.append({"titre": "Profitez de votre production solaire",
                    "texte": f"Vos panneaux produisent surtout entre 10h et 16h "
                             f"({100 * (r['midi'] or 0) / sol:.0f} % de la production). Lancez lave-linge, "
                             f"lave-vaisselle, pompe et recharge des appareils à ces heures."})
        rows = conn.execute("SELECT wh_solaire FROM jours WHERE jour>=? AND jour<? ORDER BY jour",
                            (d7, datetime.now().strftime("%Y-%m-%d"))).fetchall()
        if len(rows) >= 4:
            vals = [x["wh_solaire"] for x in rows]
            moy_anc = sum(vals[:-1]) / (len(vals) - 1)
            if moy_anc > 0 and vals[-1] < 0.6 * moy_anc:
                res.append({"titre": "Baisse de production solaire",
                            "texte": "La production d'hier est inférieure de plus de 40 % à la moyenne. "
                                     "Si le temps était ensoleillé, nettoyez les panneaux et vérifiez "
                                     "l'absence d'ombre ou de connexion desserrée."})

    # 7) Saison
    mois = datetime.now().month
    if mois in (6, 7, 8, 9):
        res.append({"titre": "Climatisation (été)",
                    "texte": "Réglez le climatiseur sur 25-26 °C : chaque degré en moins augmente sa "
                             "consommation d'environ 7 %. Fermez volets et rideaux aux heures chaudes."})
    elif mois in (12, 1, 2):
        res.append({"titre": "Chauffage (hiver)",
                    "texte": "Le chauffage électrique d'appoint consomme beaucoup (1,5-2 kW). Chauffez "
                             "uniquement la pièce occupée, à 19-20 °C, et fermez les portes."})

    res.append({"titre": "Éclairage et chauffe-eau",
                "texte": "Remplacez les dernières ampoules classiques par des LED et réglez le chauffe-eau "
                         "électrique à 55 °C avec une minuterie."})
    return res
