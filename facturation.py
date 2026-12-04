"""
Calcul de la facture d'électricité STEG (basse tension résidentielle).

Principe de la grille STEG : le prix du kWh dépend de la tranche dans
laquelle tombe la consommation MENSUELLE MOYENNE, et ce prix s'applique à
toute la consommation de la période (effet de seuil : passer de 200 à
201 kWh fait passer tout le mois de 0,176 à 0,218 DT/kWh).

Toutes les valeurs (prix, taxes) viennent de config.json -> "tarif_steg"
pour pouvoir les ajuster sans toucher au code.
"""


def trouver_tranche(kwh_mois, kva, tarif):
    """Retourne (nom_tranche, prix_dt_kwh, borne_sup, liste_tranches)."""
    eco = tarif["economique"]
    if kva <= eco["kva_max"] and kwh_mois <= eco["kwh_max"]:
        tranches, prefixe = eco["tranches"], "Économique"
    else:
        tranches, prefixe = tarif["normal"]["tranches"], "Normal"

    borne_inf = 0
    for borne, prix in tranches:
        if borne is None or kwh_mois <= borne:
            if borne is None:
                nom = f"{prefixe} > {borne_inf} kWh"
            elif borne_inf == 0:
                nom = f"{prefixe} ≤ {borne} kWh"
            else:
                nom = f"{prefixe} {borne_inf + 1}-{borne} kWh"
            return nom, prix, borne, tranches
        borne_inf = borne
    borne, prix = tranches[-1]
    return f"{prefixe} > {borne_inf} kWh", prix, None, tranches


def calculer_facture(kwh, kva, tarif, nb_mois=1):
    """Facture détaillée pour `kwh` consommés sur `nb_mois` mois."""
    kwh = max(0.0, float(kwh))
    moyenne = kwh / nb_mois
    nom, prix, borne, _ = trouver_tranche(moyenne, kva, tarif)

    energie = kwh * prix
    redevance = kva * tarif["redevance_puissance_dt_par_kva_mois"] * nb_mois
    taux_tva = tarif["tva_bas"] if moyenne <= tarif["seuil_tva_kwh"] else tarif["tva_haut"]
    tva = (energie + redevance) * taux_tva
    cl = kwh * tarif["cl_dt_par_kwh"]
    fte = 0.0 if moyenne <= tarif["fte_exoneration_kwh"] else kwh * tarif["fte_dt_par_kwh"]
    fixes = tarif.get("frais_fixes_dt_mois", 0.0) * nb_mois
    total = energie + redevance + tva + cl + fte + fixes

    return {
        "kwh": round(kwh, 2),
        "tranche": nom,
        "prix_kwh_dt": prix,
        "lignes": [
            {"libelle": f"Énergie ({kwh:.1f} kWh x {prix:.3f} DT)", "montant": round(energie, 3)},
            {"libelle": f"Redevance de puissance ({kva} kVA)", "montant": round(redevance, 3)},
            {"libelle": f"TVA {int(taux_tva * 100)} %", "montant": round(tva, 3)},
            {"libelle": "Contribution collectivités locales (CL)", "montant": round(cl, 3)},
            {"libelle": "Fonds de transition énergétique (FTE)", "montant": round(fte, 3)},
        ] + ([{"libelle": "Frais fixes", "montant": round(fixes, 3)}] if fixes else []),
        "total_dt": round(total, 3),
        "cout_moyen_kwh": round(total / kwh, 3) if kwh > 0 else 0,
    }


def seuil_suivant(kwh_mois, kva, tarif):
    """Prochaine borne de tranche au-dessus de kwh_mois (ou None)."""
    _, _, borne, _ = trouver_tranche(kwh_mois, kva, tarif)
    return borne


def surcout_seuil(kwh_mois, kva, tarif):
    """Combien coûte le dépassement de la borne de la tranche actuelle :
    facture(borne + 1 kWh) - facture(borne)."""
    borne = seuil_suivant(kwh_mois, kva, tarif)
    if borne is None:
        return None, 0.0
    a = calculer_facture(borne, kva, tarif)["total_dt"]
    b = calculer_facture(borne + 1, kva, tarif)["total_dt"]
    return borne, round(b - a, 3)
