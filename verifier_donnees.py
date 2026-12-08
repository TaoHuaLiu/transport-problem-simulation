"""Contrôle du contenu des tables écrites par le moteur NORTH (lecture seule).

``archivage.py --verifier`` et ``tracabilite_controle.py --verifier`` ne
regardent que le schéma (tables et colonnes présentes). Ce script vérifie
les **lignes** : valeurs autorisées, règles métier, cohérence entre tables
et, si on lui donne les fichiers du collecteur, fidélité au flux ERP.

Tables vérifiées :

- nos tables ``LOG_NORTH_CAMION``, ``LOG_NORTH_TRAJET``, ``LOG_NORTH_ARCHIVAGE_COMMANDE`` ;
- nos lignes des tables du Contrôle : ``TRACABILITE_COMMANDE`` (``ID_ENTRE`` ``N…``)
  et ``TRACABILITE_TRAJET`` (lignes dont la commande est à nous).

Chaque écart est un constat ``ERREUR`` (donnée fausse : règle violée,
tables incohérentes) ou ``ALERTE`` (à regarder : peut venir d'un décalage
entre deux synchronisations ou d'une hypothèse non confirmée). Aucune
écriture : uniquement des SELECT, sur les tables fournies comme sur les nôtres.

Utilisation, sur la VM, depuis ``1 - DEV/`` :

.. code-block:: bash

    python3 verifier_donnees.py                       # contrôle complet, code de sortie 1 s'il y a une ERREUR
    python3 verifier_donnees.py --demandes ../donnees/demandes   # + comparaison avec le flux ERP reçu
    python3 verifier_donnees.py --tout                # tous les exemples, pas seulement les 5 premiers
    python3 verifier_donnees.py --sauver ../donnees/instantane_tables.json   # copie des lignes lues

Hors VLAN, sur une copie faite avec ``--sauver`` :

.. code-block:: bash

    python3 verifier_donnees.py --depuis instantane_tables.json --referentiels ../donnees/referentiels.json
"""

import argparse
import csv
import datetime
import json
import os
import re
import sys

import archivage
import audit
import hypotheses
import referentiels
import regles
import tracabilite_controle as tc
from collecteur import decoder_message

ERREUR = "ERREUR"
ALERTE = "ALERTE"

#: Statuts d'un trajet parti et pas encore terminé (le camion roule ou charge).
STATUTS_EN_ROUTE = ("VIDE_VERS_PORT", "ATTENTE_PORT", "ENTRE_CHARGEMENTS", "EN_LIVRAISON")
#: Statuts autorisés par ``CK_TRAJET_STATUT``.
STATUTS_TRAJET = ("EN_CONSTITUTION",) + STATUTS_EN_ROUTE + ("TERMINE", "ANNULE")
#: Statuts autorisés par ``CK_ARCHI_STATUT``.
STATUTS_ARCHIVE = ("ACCEPTEE", "PARTIE", "REFUSEE", "EXPIREE")
#: Énergies des fiches camion.
ENERGIES = ("Diesel", "Essence", "GPL", "Electrique")
#: Clés ``SPEC`` connues (R-SPEC-02).
CLES_SPEC = ("PTAC", "ENR", "COL")
#: Format des identifiants de tournée (``T<aammjjhhmmss>-<n>``).
MOTIF_ID_TRAJET = re.compile(r"^T\d{12}-\d+$")

#: Tolérance sur un taux de remplissage, en points de pourcentage (arrondi à 0,1 point + colonne REAL).
TOLERANCE_TAUX = 0.15
#: Tolérance absolue sur un prix, en euros (``COUT_PREST`` est un REAL, simple précision).
TOLERANCE_PRIX = 0.02
#: Délai après ``H_DEP`` au-delà duquel une commande encore « acceptée » est signalée, en minutes réelles.
RETARD_SYNCHRO_MIN = 2.0
#: Durée après le départ d'une commande au-delà de laquelle un trajet encore EN_CONSTITUTION est signalé,
#: en minutes réelles (le chargement dure 1 h 47 projet, soit moins de 2 min réelles par lieu).
FIGE_MIN = 15.0
#: Délai laissé au moteur pour décider et écrire une demande reçue, en minutes réelles.
DELAI_DECISION_MIN = 1.0
#: Clé ajoutée aux champs d'une demande ERP pour son heure de réception.
CLE_RECEPTION = "_H_RECEPTION"
#: Nombre d'exemples affichés par contrôle, sans ``--tout``.
EXEMPLES = 5


# ---------------------------------------------------------------- Constats

def constat(constats: list, niveau: str, regle: str, table: str, cle: object, message: str) -> None:
    """Ajoute un constat à la liste.

    :param constats: Liste des constats, modifiée sur place.
    :param niveau: :data:`ERREUR` ou :data:`ALERTE`.
    :param regle: Règle ou contrôle concerné (``R-DEL-01``, ``coherence``…), sert à regrouper le rapport.
    :param table: Table où se trouve la ligne fautive.
    :param cle: Clé de la ligne (identifiant de commande, de trajet, immatriculation).
    :param message: Description lisible de l'écart.
    """
    constats.append({"niveau": niveau, "regle": regle, "table": table, "cle": str(cle), "message": message})


def frais(type_mat: object) -> bool:
    """Dit si une marchandise est fraîche (``PF Frais``, ``MP Frais``), d'après R-FRA-01.

    :param type_mat: Valeur ``TYPE_MAT``.
    :return: ``True`` pour une marchandise fraîche.
    """
    return "FRAIS" in str(type_mat or "").upper()


def proche(a: float, b: float, tolerance: float) -> bool:
    """Compare deux nombres à une tolérance près (deux ``None`` sont égaux).

    :param a: Premier nombre ou ``None``.
    :param b: Second nombre ou ``None``.
    :param tolerance: Écart absolu toléré.
    :return: ``True`` si les deux valeurs sont égales à la tolérance près.
    """
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= tolerance


def motif_ref(justification: object) -> str:
    """Extrait le motif ``REF-…`` du début d'une colonne ``JUSTI_REFUS``.

    :param justification: Texte ``"REF-DELAI : départ impossible avant H_DEP"`` ou ``None``.
    :return: ``"REF-DELAI"``, ou ``""`` si le texte ne commence pas par un motif.
    """
    trouve = re.match(r"\s*(REF-[A-Z]+)", str(justification or ""))
    return trouve.group(1) if trouve else ""


def nom_lieu(ref: dict, pk: object) -> str:
    """Nom d'un lieu d'après sa clé ``PK_LOCATIONS``.

    :param ref: Référentiel (:mod:`referentiels`).
    :param pk: Clé du lieu.
    :return: Nom, ou ``""`` si la clé est inconnue ou est la ligne fictive ``-``.
    """
    lieu = ref["lieux"].get(pk)
    return "" if lieu is None or lieu["NAME"] in ("", "-") else lieu["NAME"]


def taux_en_pourcent(valeur: object):
    """Ramène ``TAUX_REMPLI`` en pour cent, quel que soit le format choisi (:data:`hypotheses.TAUX_REMPLI_EN_POURCENT`).

    :param valeur: Valeur lue, ou ``None``.
    :return: Taux en pour cent, ou ``None``.
    :rtype: float or None
    """
    if valeur is None:
        return None
    return float(valeur) if hypotheses.TAUX_REMPLI_EN_POURCENT else 100 * float(valeur)


def remplissage_max(commandes: list, ptac: str, ref: dict):
    """Remplissage du camion avec toutes les commandes à bord, en pour cent de la surface au sol.

    Applique la formule de R-KPI-TR (Σ QTE_PAL × surface de la palette / surface
    du camion en EPAL) à toutes les commandes de la tournée : toutes sont
    chargées avant la première livraison, ce taux ne doit donc pas dépasser
    100 % (R-CAP-01) et majore le remplissage au départ du premier lieu.

    :param commandes: Lignes ``LOG_NORTH_ARCHIVAGE_COMMANDE`` de la tournée.
    :param ptac: PTAC du camion.
    :param ref: Référentiel (``TRUCKS_CAPACITY``).
    :return: Taux en pour cent, ou ``None`` si la capacité ou un type de palette est inconnu.
    :rtype: float or None
    """
    places = referentiels.capacite(ref, ptac, "EPAL")
    if not places:
        return None
    surface = 0.0
    for commande in commandes:
        if commande["TYPE_PAL"] not in hypotheses.SURFACE_PALETTE_M2:
            return None
        surface += commande["QTE_PAL"] * hypotheses.SURFACE_PALETTE_M2[commande["TYPE_PAL"]]
    return 100 * surface / (places * hypotheses.SURFACE_PALETTE_M2["EPAL"])


# ---------------------------------------------------------------- Contrôles par table

def verifier_camions(donnees: dict, ref: dict, constats: list) -> None:
    """Contrôle ``LOG_NORTH_CAMION`` : PTAC connu, énergie, usine d'attache NORTH, disponibilité.

    :param donnees: Lignes lues (:func:`lire_tables`).
    :param ref: Référentiel.
    :param constats: Liste des constats, complétée.
    """
    t = "LOG_NORTH_CAMION"
    usines = {referentiels.pk_lieu(ref, nom) for nom in hypotheses.USINES_NORTH}
    en_route = {}
    for trajet in donnees["trajets"].values():
        if trajet["STATUT"] in STATUTS_EN_ROUTE + ("EN_CONSTITUTION",):
            en_route.setdefault(trajet["IMMAT_CAMI"], []).append(trajet)
    for immat, camion in donnees["camions"].items():
        if camion["PTAC"] not in ref["capacite"]:
            constat(constats, ERREUR, "R-CAP-01", t, immat, "PTAC %r absent de TRUCKS_CAPACITY" % camion["PTAC"])
        if camion["SPEC_ENR"] not in ENERGIES:
            constat(constats, ALERTE, "valeurs", t, immat, "énergie %r inconnue" % camion["SPEC_ENR"])
        if camion["REMORQUE_REFRIGEREE"] is None:
            constat(constats, ERREUR, "R-FRA-01", t, immat, "REMORQUE_REFRIGEREE vide")
        try:
            usine = referentiels.usine_attache(ref, int(camion["REFERENCE"]))
        except (TypeError, ValueError):
            usine = None
        if usine not in usines:
            constat(constats, ERREUR, "R-FLO-01", t, immat,
                    "REFERENCE %s hors des plages NORTH de ASSIGNED_TRUCKS (usine %s)"
                    % (camion["REFERENCE"], nom_lieu(ref, usine) or "aucune"))
        trajets = en_route.get(immat, [])
        roulant = [tr["ID_TRAJET"] for tr in trajets if tr["STATUT"] in STATUTS_EN_ROUTE]
        if len(roulant) > 1:
            constat(constats, ERREUR, "R-ROB-07", t, immat, "sur %d trajets en route à la fois : %s"
                    % (len(roulant), ", ".join(sorted(roulant))))
        if camion["DISPO"] and trajets:
            constat(constats, ALERTE, "coherence", t, immat, "DISPO vrai mais trajet %s %s"
                    % (trajets[0]["ID_TRAJET"], trajets[0]["STATUT"]))


def verifier_trajets(donnees: dict, ref: dict, constats: list, maintenant: datetime.datetime = None) -> None:
    """Contrôle ``LOG_NORTH_TRAJET`` : camion connu, statut, taux, commandes rattachées, frais/sec, surcharge.

    :param donnees: Lignes lues (:func:`lire_tables`).
    :param ref: Référentiel.
    :param constats: Liste des constats, complétée.
    :param maintenant: Heure réelle du contrôle (statut figé) ; ``None`` pour ne pas regarder l'heure.
    """
    t = "LOG_NORTH_TRAJET"
    par_trajet = {}
    for commande in donnees["archives"].values():
        if commande["ID_TRAJET"] is not None:
            par_trajet.setdefault(commande["ID_TRAJET"], []).append(commande)
    for id_trajet, trajet in donnees["trajets"].items():
        statut = trajet["STATUT"]
        camion = donnees["camions"].get(trajet["IMMAT_CAMI"])
        if not MOTIF_ID_TRAJET.match(str(id_trajet)):
            constat(constats, ALERTE, "valeurs", t, id_trajet, "identifiant hors format T<aammjjhhmmss>-<n>")
        if statut not in STATUTS_TRAJET:
            constat(constats, ERREUR, "valeurs", t, id_trajet, "statut %r inconnu" % statut)
        if camion is None:
            constat(constats, ERREUR, "coherence", t, id_trajet, "camion %s absent de LOG_NORTH_CAMION" % trajet["IMMAT_CAMI"])
        taux = trajet["TAUX_REMPL"]
        if taux is not None and not 0 <= taux <= 100:
            constat(constats, ERREUR, "R-KPI-TR", t, id_trajet, "TAUX_REMPL %.1f hors de [0 ; 100]" % taux)
        commandes = par_trajet.get(id_trajet, [])
        a_bord = [c for c in commandes if c["STATUT"] in ("ACCEPTEE", "PARTIE")]
        if statut == "ANNULE":
            for c in a_bord:
                constat(constats, ERREUR, "coherence", t, id_trajet,
                        "trajet annulé mais commande %s encore %s" % (c["ID_COMMANDE"], c["STATUT"]))
            continue
        if not a_bord:
            constat(constats, ERREUR, "coherence", t, id_trajet, "trajet %s sans aucune commande acceptée ou partie" % statut)
            continue
        if statut in ("TERMINE", "EN_LIVRAISON"):
            for c in a_bord:
                if c["STATUT"] != "PARTIE":
                    constat(constats, ERREUR, "coherence", t, id_trajet,
                            "trajet %s mais commande %s encore ACCEPTEE" % (statut, c["ID_COMMANDE"]))
        if statut == "EN_CONSTITUTION":
            # Export parti mais encore au chargement à l'usine : EN_CONSTITUTION + PARTIE est voulu
            # (archivage.statut_trajet) ; signalé seulement si cet état dure bien plus que le chargement
            for c in a_bord:
                if c["STATUT"] == "PARTIE" and c["H_DEP_R"] is not None and maintenant is not None:
                    ecoule = (maintenant - c["H_DEP_R"]).total_seconds() / 60
                    if ecoule > FIGE_MIN:
                        constat(constats, ALERTE, "coherence", t, id_trajet, "encore EN_CONSTITUTION %.0f min après le "
                                "départ de la commande %s (statut du trajet figé ?)" % (ecoule, c["ID_COMMANDE"]))
                        break
        if taux is None and statut != "EN_CONSTITUTION":
            constat(constats, ALERTE, "R-KPI-TR", t, id_trajet, "trajet %s sans TAUX_REMPL" % statut)
        types = {frais(c["TYPE_MAT"]) for c in a_bord}
        if len(types) > 1:
            constat(constats, ERREUR, "R-FRA-02", t, id_trajet, "frais et sec dans le même camion")
        if camion is None:
            continue
        if True in types and not camion["REMORQUE_REFRIGEREE"]:
            constat(constats, ERREUR, "R-FRA-01", t, id_trajet, "marchandise fraîche dans le camion non frigorifique %s"
                    % camion["IMMAT_CAMI"])
        if False in types and camion["REMORQUE_REFRIGEREE"] and hypotheses.SEC_EN_FRIGO == "interdit":
            constat(constats, ERREUR, "R-FRA-02", t, id_trajet, "marchandise sèche dans le camion frigorifique %s"
                    % camion["IMMAT_CAMI"])
        maximum = remplissage_max(a_bord, camion["PTAC"], ref)
        if maximum is not None:
            if maximum > 100 + TOLERANCE_TAUX:
                constat(constats, ERREUR, "R-CAP-01", t, id_trajet, "surcharge : %.1f %% de la surface au sol (%s, %d commandes)"
                        % (maximum, camion["PTAC"], len(a_bord)))
            if taux is not None and taux > maximum + TOLERANCE_TAUX:
                constat(constats, ERREUR, "R-KPI-TR", t, id_trajet, "TAUX_REMPL %.1f %% > %.1f %% recalculé avec toutes ses commandes"
                        % (taux, maximum))


def verifier_archives(donnees: dict, ref: dict, maintenant: datetime.datetime, constats: list) -> None:
    """Contrôle ``LOG_NORTH_ARCHIVAGE_COMMANDE`` : lieux, périmètre, valeurs, délai, statut et colonnes liées.

    :param donnees: Lignes lues (:func:`lire_tables`).
    :param ref: Référentiel.
    :param maintenant: Heure réelle du contrôle (pour les acceptées dont l'échéance est passée).
    :param constats: Liste des constats, complétée.
    """
    t = "LOG_NORTH_ARCHIVAGE_COMMANDE"
    for id_commande, c in donnees["archives"].items():
        statut = c["STATUT"]
        depart, arrivee = nom_lieu(ref, c["LOC_DEP"]), nom_lieu(ref, c["LOC_ARR"])
        if not depart or not arrivee:
            constat(constats, ERREUR, "R-VAL-01", t, id_commande, "lieu inconnu de LOCATIONS_NAMES (LOC_DEP %s, LOC_ARR %s)"
                    % (c["LOC_DEP"], c["LOC_ARR"]))
        elif not regles.est_demande_north({"TYPE_MVT": c["TYPE_MV"], "TYPE_DEP": c["TYPE_DEP"], "TYPE_ARR": c["TYPE_ARR"],
                                           "LOC_DEP": depart, "LOC_ARR": arrivee}):
            constat(constats, ERREUR, "R-PER-01", t, id_commande, "hors périmètre NORTH : %s %s %s → %s %s"
                    % (c["TYPE_MV"], c["TYPE_DEP"], depart, c["TYPE_ARR"], arrivee))
        if c["TYPE_MAT"] not in regles.TYPES_MAT or c["TYPE_PAL"] not in regles.TYPES_PAL or not (c["QTE_PAL"] or 0) > 0:
            constat(constats, ERREUR, "R-VAL-01", t, id_commande, "valeur interdite : TYPE_MAT %r, TYPE_PAL %r, QTE_PAL %r"
                    % (c["TYPE_MAT"], c["TYPE_PAL"], c["QTE_PAL"]))
        if c["TYPE_MV"] == "Import" and c["TYPE_DEP"] != "PORT":
            constat(constats, ALERTE, "valeurs", t, id_commande, "Import qui ne part pas d'un port (%s)" % c["TYPE_DEP"])
        if statut not in STATUTS_ARCHIVE:
            constat(constats, ERREUR, "valeurs", t, id_commande, "statut %r inconnu" % statut)
            continue
        motif = motif_ref(c["JUSTI_REFUS"])
        if statut in ("REFUSEE", "EXPIREE"):
            if motif not in archivage.LIBELLES_MOTIFS:
                constat(constats, ERREUR, "D-JUSTIF", t, id_commande, "JUSTI_REFUS sans motif REF-… connu : %r" % c["JUSTI_REFUS"])
            if c["H_DEP_R"] is not None or c["COUT_PREST"] is not None:
                constat(constats, ERREUR, "coherence", t, id_commande, "%s mais H_DEP_R ou COUT_PREST renseigné" % statut)
        elif c["JUSTI_REFUS"]:
            constat(constats, ERREUR, "coherence", t, id_commande, "%s avec un motif de refus %r" % (statut, c["JUSTI_REFUS"]))
        if statut in ("ACCEPTEE", "PARTIE"):
            if c["ID_TRAJET"] is None or c["ID_TRAJET"] not in donnees["trajets"]:
                constat(constats, ERREUR, "coherence", t, id_commande, "%s sans trajet existant (%s)" % (statut, c["ID_TRAJET"]))
            elif statut == "PARTIE" and donnees["trajets"][c["ID_TRAJET"]]["STATUT"] == "ANNULE":
                constat(constats, ERREUR, "coherence", t, id_commande, "PARTIE mais trajet %s %s"
                        % (c["ID_TRAJET"], donnees["trajets"][c["ID_TRAJET"]]["STATUT"]))
        if statut == "PARTIE":
            if c["H_DEP_R"] is None:
                constat(constats, ERREUR, "R-DEL-01", t, id_commande, "PARTIE sans H_DEP_R")
            elif c["H_DEP_R"] > c["H_DEP"]:
                constat(constats, ERREUR, "R-DEL-01", t, id_commande, "départ réel %s après l'échéance %s (%.1f min de retard)"
                        % (c["H_DEP_R"], c["H_DEP"], (c["H_DEP_R"] - c["H_DEP"]).total_seconds() / 60))
            if c["COUT_PREST"] is None:
                constat(constats, ALERTE, "R-GAM", t, id_commande, "PARTIE sans COUT_PREST (moteur lancé sans l'Annexe 2 ?)")
            elif c["COUT_PREST"] <= 0:
                constat(constats, ERREUR, "R-GAM", t, id_commande, "COUT_PREST %.2f ≤ 0" % c["COUT_PREST"])
        if statut == "ACCEPTEE":
            if c["H_DEP_R"] is not None:
                constat(constats, ERREUR, "coherence", t, id_commande, "ACCEPTEE (pas partie) avec H_DEP_R")
            retard = (maintenant - c["H_DEP"]).total_seconds() / 60
            if retard > RETARD_SYNCHRO_MIN:
                constat(constats, ALERTE, "R-DEL-01", t, id_commande, "encore ACCEPTEE %.0f min après H_DEP "
                        "(moteur arrêté ou synchronisation en retard)" % retard)


def verifier_commandes_controle(donnees: dict, ref: dict, maintenant: datetime.datetime, constats: list) -> None:
    """Contrôle nos lignes de ``TRACABILITE_COMMANDE`` (R-CTL-01, D-JUSTIF).

    :param donnees: Lignes lues (:func:`lire_tables`).
    :param ref: Référentiel.
    :param maintenant: Heure réelle du contrôle.
    :param constats: Liste des constats, complétée.
    """
    t = tc.TABLE_COMMANDE
    vus = {}
    for id_commande, c in donnees["commandes"].items():
        vus.setdefault(c["ID_ENTRE"], []).append(id_commande)
        for nom in ("LOC_DEP", "LOC_ARR"):
            if referentiels.pk_lieu(ref, c[nom] or "") is None:
                constat(constats, ERREUR, "R-VAL-01", t, id_commande, "%s %r absent de LOCATIONS_NAMES" % (nom, c[nom]))
        if not regles.est_demande_north(c):
            constat(constats, ERREUR, "R-CTL-01", t, id_commande, "ligne N… hors périmètre NORTH : %s %s %s → %s %s"
                    % (c["TYPE_MVT"], c["TYPE_DEP"], c["LOC_DEP"], c["TYPE_ARR"], c["LOC_ARR"]))
        if (c["TYPE_MVT"] not in ("Export", "Import") or c["TYPE_MAT"] not in regles.TYPES_MAT
                or c["TYPE_PAL"] not in regles.TYPES_PAL or not (c["QTE_MAT"] or 0) > 0 or c["H_DEP"] is None):
            constat(constats, ERREUR, "R-VAL-01", t, id_commande, "valeur interdite : TYPE_MVT %r, TYPE_MAT %r, TYPE_PAL %r, "
                    "QTE_MAT %r, H_DEP %r" % (c["TYPE_MVT"], c["TYPE_MAT"], c["TYPE_PAL"], c["QTE_MAT"], c["H_DEP"]))
        spec = c["SPEC"]
        if isinstance(spec, str):
            try:
                spec = json.loads(spec)
            except ValueError:
                spec = None
        if not isinstance(spec, dict):
            constat(constats, ERREUR, "R-CTL-01", t, id_commande, "SPEC n'est pas un objet JSON : %r" % (c["SPEC"],))
        elif set(spec) - set(CLES_SPEC):
            constat(constats, ALERTE, "R-SPEC-02", t, id_commande, "clé SPEC inconnue : %s" % ", ".join(sorted(set(spec) - set(CLES_SPEC))))
        statut, code = c["STATUT"], c["JUSTIF_REFUS"]
        if statut == "REFUSEE":
            if code not in tc.CODES_REFUS:
                constat(constats, ERREUR, "D-JUSTIF", t, id_commande, "REFUSEE avec JUSTIF_REFUS %r hors des codes 1 à 8" % code)
            elif code in (1, 5):
                constat(constats, ALERTE, "D-JUSTIF", t, id_commande, "code %d %s, que le moteur ne produit jamais"
                        % (code, tc.CODES_REFUS[code][0]))
            if c["H_DEP_R"] is not None:
                constat(constats, ERREUR, "coherence", t, id_commande, "REFUSEE avec H_DEP_R")
        elif statut == "ACCEPTEE":
            if code is not None:
                constat(constats, ERREUR, "coherence", t, id_commande, "ACCEPTEE avec JUSTIF_REFUS %r" % code)
            if c["H_DEP_R"] is not None and c["H_DEP"] is not None and c["H_DEP_R"] > c["H_DEP"]:
                constat(constats, ERREUR, "R-DEL-01", t, id_commande, "départ réel %s après l'échéance %s" % (c["H_DEP_R"], c["H_DEP"]))
            if c["H_DEP_R"] is None and c["H_DEP"] is not None:
                retard = (maintenant - c["H_DEP"]).total_seconds() / 60
                if retard > RETARD_SYNCHRO_MIN:
                    constat(constats, ALERTE, "R-DEL-01", t, id_commande, "ACCEPTEE sans départ %.0f min après H_DEP" % retard)
        else:
            constat(constats, ERREUR, "R-CTL-01", t, id_commande, "STATUT %r (seuls ACCEPTEE et REFUSEE sont prévus)" % statut)
    for id_entre, ids in vus.items():
        if len(ids) > 1:
            constat(constats, ERREUR, "R-CTL-01", t, id_entre, "ID_ENTRE porté par %d commandes : %s" % (len(ids), ", ".join(sorted(ids)[:5])))
    for id_commande, id_entre in donnees["north_autres"].items():
        constat(constats, ALERTE, "R-CTL-01", t, id_commande, "commande du périmètre NORTH écrite par un autre ID_ENTRE (%s)" % id_entre)


def verifier_trajets_controle(donnees: dict, constats: list) -> None:
    """Contrôle nos lignes de ``TRACABILITE_TRAJET`` : une par commande partie, valeurs et cohérence avec nos tables.

    :param donnees: Lignes lues (:func:`lire_tables`).
    :param constats: Liste des constats, complétée.
    """
    t = tc.TABLE_TRAJET
    par_commande = {}
    for ligne in donnees["trajets_controle"]:
        par_commande.setdefault(ligne["ID_COMMANDE"], []).append(ligne)
    for id_commande, commande in donnees["commandes"].items():
        partie = commande["STATUT"] == "ACCEPTEE" and commande["H_DEP_R"] is not None
        lignes = par_commande.get(id_commande, [])
        if partie and not lignes:
            constat(constats, ERREUR, "R-CTL-01", t, id_commande, "commande partie sans ligne TRACABILITE_TRAJET")
        if not partie and lignes:
            constat(constats, ERREUR, "R-CTL-01", t, id_commande, "ligne TRACABILITE_TRAJET pour une commande %s non partie"
                    % commande["STATUT"])
        if len(lignes) > 1:
            constat(constats, ERREUR, "R-CTL-01", t, id_commande, "%d lignes pour la même commande" % len(lignes))
    for id_commande, lignes in par_commande.items():
        ligne = lignes[0]
        commande = donnees["commandes"][id_commande]
        archive = donnees["archives"].get(id_commande)
        trajet = donnees["trajets"].get(archive["ID_TRAJET"]) if archive and archive["ID_TRAJET"] else None
        camion = donnees["camions"].get(ligne["IMMAT_CAMI"])
        if ligne["TYPE_CAMI"] not in hypotheses.TYPES_CAMION.values():
            constat(constats, ERREUR, "valeurs", t, id_commande, "TYPE_CAMI %r inconnu" % ligne["TYPE_CAMI"])
        elif (ligne["TYPE_CAMI"] == hypotheses.TYPES_CAMION[True]) != frais(commande["TYPE_MAT"]):
            constat(constats, ERREUR, "R-FRA-01", t, id_commande, "%s transporté par un camion %s" % (commande["TYPE_MAT"], ligne["TYPE_CAMI"]))
        if ligne["COUT_PRESTA"] is None or ligne["COUT_PRESTA"] <= 0:
            constat(constats, ERREUR, "R-GAM", t, id_commande, "COUT_PRESTA %r (doit être > 0)" % ligne["COUT_PRESTA"])
        taux = taux_en_pourcent(ligne["TAUX_REMPLI"])
        if taux is None or not 0 <= taux <= 100:
            constat(constats, ERREUR, "R-KPI-TR", t, id_commande, "TAUX_REMPLI %r hors de [0 ; 100] %%" % ligne["TAUX_REMPLI"])
        spec = commande["SPEC"] if isinstance(commande["SPEC"], dict) else {}
        for cle, colonne in (("PTAC", "SPEC_PTAC"), ("ENR", "SPEC_ENER"), ("COL", "SPEC_COL")):
            if (ligne[colonne] is None) != (cle not in spec):
                constat(constats, ERREUR, "R-SPEC-02", t, id_commande, "%s = %r alors que la SPEC %s %s demandée"
                        % (colonne, ligne[colonne], cle, "est" if cle in spec else "n'est pas"))
        if camion is None:
            constat(constats, ERREUR, "coherence", t, id_commande, "camion %s absent de LOG_NORTH_CAMION" % ligne["IMMAT_CAMI"])
        else:
            if ligne["TYPE_CAMI"] != hypotheses.TYPES_CAMION[bool(camion["REMORQUE_REFRIGEREE"])]:
                constat(constats, ERREUR, "coherence", t, id_commande, "TYPE_CAMI %s, mais le camion %s est %s"
                        % (ligne["TYPE_CAMI"], camion["IMMAT_CAMI"], "frigorifique" if camion["REMORQUE_REFRIGEREE"] else "sec"))
            if ligne["CAPA_CAMI"] != tc.capacite_controle(camion["PTAC"]):
                constat(constats, ERREUR, "coherence", t, id_commande, "CAPA_CAMI %r, PTAC du camion %r"
                        % (ligne["CAPA_CAMI"], camion["PTAC"]))
        if archive is None:
            continue
        if trajet is not None:
            if trajet["IMMAT_CAMI"] != ligne["IMMAT_CAMI"]:
                constat(constats, ERREUR, "coherence", t, id_commande, "camion %s, mais le trajet %s est fait par %s"
                        % (ligne["IMMAT_CAMI"], trajet["ID_TRAJET"], trajet["IMMAT_CAMI"]))
            if taux is not None and not proche(taux, trajet["TAUX_REMPL"], TOLERANCE_TAUX):
                constat(constats, ERREUR, "coherence", t, id_commande, "TAUX_REMPLI %.1f %%, TAUX_REMPL du trajet %s : %s"
                        % (taux, trajet["ID_TRAJET"], trajet["TAUX_REMPL"]))
        if archive["COUT_PREST"] is not None and ligne["COUT_PRESTA"] is not None and not proche(
                archive["COUT_PREST"], ligne["COUT_PRESTA"], max(TOLERANCE_PRIX, 1e-5 * abs(ligne["COUT_PRESTA"]))):
            constat(constats, ERREUR, "coherence", t, id_commande, "COUT_PRESTA %.2f, COUT_PREST archivé %.2f"
                    % (ligne["COUT_PRESTA"], archive["COUT_PREST"]))
        for colonne_ctl, colonne_log in (("SPEC_PTAC", "SPEC_PTAC"), ("SPEC_ENER", "SPEC_ENR"), ("SPEC_COL", "SPEC_COL")):
            if ligne[colonne_ctl] != archive[colonne_log]:
                constat(constats, ERREUR, "coherence", t, id_commande, "%s = %r, %s archivé = %r"
                        % (colonne_ctl, ligne[colonne_ctl], colonne_log, archive[colonne_log]))


def verifier_coherence_commandes(donnees: dict, ref: dict, constats: list) -> None:
    """Compare chaque commande entre ``LOG_NORTH_ARCHIVAGE_COMMANDE`` et ``TRACABILITE_COMMANDE``.

    Même statut (:data:`tracabilite_controle.STATUTS_CONTROLE`), mêmes champs
    ERP, même heure de départ, et code de refus du Contrôle conforme au motif
    archivé (table D-JUSTIF). Une commande refusée REF-DONNEES peut manquer
    dans nos tables (données hors contraintes) : ce n'est pas signalé.

    :param donnees: Lignes lues (:func:`lire_tables`).
    :param ref: Référentiel.
    :param constats: Liste des constats, complétée.
    """
    t = tc.TABLE_COMMANDE
    for id_commande, archive in donnees["archives"].items():
        if id_commande not in donnees["commandes"]:
            constat(constats, ALERTE, "coherence", t, id_commande, "archivée %s mais absente de TRACABILITE_COMMANDE" % archive["STATUT"])
    for id_commande, c in donnees["commandes"].items():
        archive = donnees["archives"].get(id_commande)
        if archive is None:
            if c["JUSTIF_REFUS"] != tc.MOTIF_VERS_CODE["REF-DONNEES"]:
                constat(constats, ALERTE, "coherence", "LOG_NORTH_ARCHIVAGE_COMMANDE", id_commande,
                        "dans TRACABILITE_COMMANDE (%s) mais pas archivée" % c["STATUT"])
            continue
        attendu = tc.STATUTS_CONTROLE.get(archive["STATUT"])
        if c["STATUT"] != attendu:
            constat(constats, ERREUR, "coherence", t, id_commande, "STATUT %s, archivée %s (attendu %s)"
                    % (c["STATUT"], archive["STATUT"], attendu))
        ecarts = []
        for colonne_ctl, colonne_log in (("TYPE_MVT", "TYPE_MV"), ("TYPE_DEP", "TYPE_DEP"), ("TYPE_ARR", "TYPE_ARR"),
                                         ("TYPE_MAT", "TYPE_MAT"), ("QTE_MAT", "QTE_PAL"), ("TYPE_PAL", "TYPE_PAL"),
                                         ("H_DEP", "H_DEP"), ("H_DEP_R", "H_DEP_R")):
            if c[colonne_ctl] != archive[colonne_log]:
                ecarts.append("%s %r / %r" % (colonne_ctl, c[colonne_ctl], archive[colonne_log]))
        for colonne in ("LOC_DEP", "LOC_ARR"):
            if referentiels.pk_lieu(ref, c[colonne] or "") != archive[colonne]:
                ecarts.append("%s %r / %s" % (colonne, c[colonne], nom_lieu(ref, archive[colonne]) or archive[colonne]))
        if ecarts:
            constat(constats, ERREUR, "coherence", t, id_commande, "diffère de l'archive : " + " ; ".join(ecarts))
        if c["STATUT"] == "REFUSEE" and archive["STATUT"] in ("REFUSEE", "EXPIREE"):
            motif = motif_ref(archive["JUSTI_REFUS"])
            permis = (3, 8) if motif in tc.MOTIFS_SANS_CAMION else (tc.MOTIF_VERS_CODE.get(motif, 7),)
            if c["JUSTIF_REFUS"] not in permis:
                constat(constats, ERREUR, "D-JUSTIF", t, id_commande, "code %s pour le motif %s (attendu %s)"
                        % (c["JUSTIF_REFUS"], motif or "?", " ou ".join(str(p) for p in permis)))


# ---------------------------------------------------------------- Comparaison avec le flux ERP

def lire_demandes_erp(chemins: list) -> dict:
    """Lit les demandes reçues par le collecteur, champs bruts.

    :param chemins: Fichiers ``demandes_*.jsonl`` (messages bruts) ou ``demandes_*.csv`` (une demande par ligne).
    :return: ``{id: champs}``, avec l'heure de réception sous :data:`CLE_RECEPTION` ; la première occurrence
        d'un identifiant est gardée.
    """
    demandes = {}
    for chemin in chemins:
        with open(chemin, newline="", encoding="utf-8") as fichier:
            if chemin.endswith(".jsonl"):
                for ligne in fichier:
                    try:
                        entree = json.loads(ligne)
                        message = decoder_message(entree["MESSAGE"])
                    except (ValueError, KeyError, SyntaxError):
                        continue  # message illisible : aucune demande exploitable
                    for id_demande, champs in message.items():
                        if isinstance(champs, dict):
                            champs[CLE_RECEPTION] = audit.lire_heure(entree.get("H_RECEPTION", ""))
                            demandes.setdefault(str(id_demande), champs)
            else:
                for champs in csv.DictReader(fichier, delimiter=";"):
                    if champs.get("ID_DEMANDE"):
                        champs[CLE_RECEPTION] = audit.lire_heure(champs.get("H_RECEPTION", ""))
                        demandes.setdefault(champs["ID_DEMANDE"], champs)
    return demandes


def verifier_contre_erp(donnees: dict, demandes: dict, maintenant: datetime.datetime, constats: list) -> None:
    """Compare nos lignes ``TRACABILITE_COMMANDE`` aux demandes reçues de l'ERP.

    Applique R-CTL-01 (champs de l'ERP tels que reçus) et vérifie que
    chaque demande NORTH reçue pendant la période couverte par nos lignes
    (entre la première et la dernière ``H_DEP`` écrite) et reçue depuis plus
    de :data:`DELAI_DECISION_MIN` a bien une ligne.

    :param donnees: Lignes lues (:func:`lire_tables`).
    :param demandes: Demandes reçues (:func:`lire_demandes_erp`).
    :param maintenant: Heure réelle du contrôle.
    :param constats: Liste des constats, complétée.
    """
    t = tc.TABLE_COMMANDE
    for id_commande, c in donnees["commandes"].items():
        champs = demandes.get(id_commande)
        if champs is None:
            constat(constats, ALERTE, "R-CTL-01", t, id_commande, "absente des fichiers du collecteur lus")
            continue
        ecarts = []
        for colonne in ("TYPE_MVT", "LOC_DEP", "LOC_ARR", "TYPE_DEP", "TYPE_ARR", "TYPE_MAT", "TYPE_PAL"):
            if str(champs.get(colonne, "")).strip() != (c[colonne] or ""):
                ecarts.append("%s %r / ERP %r" % (colonne, c[colonne], champs.get(colonne)))
        try:
            qte = int(str(champs.get("QTE_PAL", "")).strip())
        except ValueError:
            qte = None
        if qte != c["QTE_MAT"]:
            ecarts.append("QTE_MAT %r / ERP %r" % (c["QTE_MAT"], champs.get("QTE_PAL")))
        h_dep = audit.lire_heure(champs.get("H_DEP_ISO") or champs.get("H_DEP", ""))
        if h_dep != c["H_DEP"]:
            ecarts.append("H_DEP %s / ERP %s" % (c["H_DEP"], h_dep))
        spec = c["SPEC"] if isinstance(c["SPEC"], dict) else None
        if spec is not None and spec != audit.lire_spec(champs.get("SPEC", "")):
            ecarts.append("SPEC %s / ERP %r" % (json.dumps(spec, ensure_ascii=False), champs.get("SPEC")))
        if ecarts:
            constat(constats, ERREUR, "R-CTL-01", t, id_commande, "diffère du flux ERP : " + " ; ".join(ecarts))
    echeances = [c["H_DEP"] for c in donnees["commandes"].values() if c["H_DEP"] is not None]
    if not echeances:
        return
    debut, fin = min(echeances), max(echeances)
    for id_demande, champs in demandes.items():
        if id_demande in donnees["commandes"] or not regles.est_demande_north(champs):
            continue
        h_dep = audit.lire_heure(champs.get("H_DEP_ISO") or champs.get("H_DEP", ""))
        recue = champs.get(CLE_RECEPTION)
        if recue is not None and (maintenant - recue).total_seconds() < 60 * DELAI_DECISION_MIN:
            continue  # reçue à l'instant : le moteur ne l'a peut-être pas encore écrite
        if h_dep is not None and debut <= h_dep <= fin:
            constat(constats, ALERTE, "R-CTL-01", t, id_demande, "demande NORTH reçue (H_DEP %s) sans ligne N… écrite" % h_dep)


# ---------------------------------------------------------------- Lecture

def lire_tables(curseur: object) -> dict:
    """Lit les lignes à contrôler (SELECT uniquement).

    :param curseur: Curseur DB-API.
    :return: ``camions``, ``trajets``, ``archives``, ``commandes`` (nos lignes, ``SPEC`` décodée) indexés par clé ;
        ``trajets_controle`` (liste, la table n'a pas de clé) ; ``north_autres`` (``{id: ID_ENTRE}`` des commandes
        du périmètre NORTH écrites par un autre groupe).
    """
    def lignes(requete: str, parametres: tuple = ()) -> list:
        """Exécute une requête et renvoie ses lignes en dictionnaires.

        :param requete: Requête SELECT.
        :param parametres: Paramètres ``%s``.
        :return: ``[{colonne: valeur}]``.
        """
        curseur.execute(requete, parametres)
        colonnes = [description[0] for description in curseur.description]
        return [dict(zip(colonnes, ligne)) for ligne in curseur.fetchall()]

    donnees = {"camions": {l["IMMAT_CAMI"]: l for l in lignes('SELECT * FROM "LOG_NORTH_CAMION"')},
               "trajets": {l["ID_TRAJET"]: l for l in lignes('SELECT * FROM "LOG_NORTH_TRAJET"')},
               "archives": {l["ID_COMMANDE"]: l for l in lignes('SELECT * FROM "LOG_NORTH_ARCHIVAGE_COMMANDE"')}}
    toutes = lignes('SELECT * FROM "%s"' % tc.TABLE_COMMANDE)
    motif = re.compile(tc.MOTIF_ID_ENTRE)
    donnees["commandes"] = {l["ID_COMMANDE"]: l for l in toutes if motif.match(str(l["ID_ENTRE"] or ""))}
    donnees["north_autres"] = {l["ID_COMMANDE"]: l["ID_ENTRE"] for l in toutes
                               if l["ID_COMMANDE"] not in donnees["commandes"] and regles.est_demande_north(l)}
    donnees["trajets_controle"] = [l for l in lignes('SELECT * FROM "%s"' % tc.TABLE_TRAJET)
                                   if l["ID_COMMANDE"] in donnees["commandes"]]
    return preparer(donnees)


def preparer(donnees: dict) -> dict:
    """Décode la colonne ``SPEC`` (JSON) de nos commandes, si le pilote l'a laissée en texte.

    :param donnees: Lignes lues, modifiées sur place.
    :return: Les mêmes données.
    """
    for commande in donnees["commandes"].values():
        if isinstance(commande["SPEC"], str):
            try:
                commande["SPEC"] = json.loads(commande["SPEC"])
            except ValueError:
                pass  # laissée telle quelle : verifier_commandes_controle la signale
    return donnees


#: Colonnes horodatées, converties en texte ISO dans un instantané JSON.
COLONNES_DATES = ("H_DEP", "H_DEP_R")


def sauver_instantane(donnees: dict, chemin: str) -> None:
    """Écrit les lignes lues dans un fichier JSON, pour les contrôler hors VLAN.

    :param donnees: Lignes lues (:func:`lire_tables`).
    :param chemin: Fichier JSON à écrire.
    """
    def texte(valeur: object) -> object:
        """Convertit une date en texte ISO, laisse les autres valeurs.

        :param valeur: Valeur lue.
        :return: Valeur sérialisable en JSON.
        """
        return valeur.isoformat(sep=" ") if isinstance(valeur, datetime.datetime) else valeur

    copie = {cle: ({k: {c: texte(v) for c, v in l.items()} for k, l in valeur.items()} if isinstance(valeur, dict)
                   and cle != "north_autres" else valeur) for cle, valeur in donnees.items()}
    copie["trajets_controle"] = [{c: texte(v) for c, v in l.items()} for l in donnees["trajets_controle"]]
    with open(chemin, "w", encoding="utf-8") as fichier:
        json.dump(copie, fichier, ensure_ascii=False, indent=1)


def charger_instantane(chemin: str) -> dict:
    """Relit un instantané écrit par :func:`sauver_instantane`.

    :param chemin: Fichier JSON.
    :return: Lignes, avec les dates reconverties.
    """
    with open(chemin, encoding="utf-8") as fichier:
        donnees = json.load(fichier)
    tables = [donnees[cle].values() for cle in ("camions", "trajets", "archives", "commandes")] + [donnees["trajets_controle"]]
    for lignes in tables:
        for ligne in lignes:
            for colonne in COLONNES_DATES:
                if ligne.get(colonne):
                    ligne[colonne] = datetime.datetime.fromisoformat(ligne[colonne])
    return preparer(donnees)


# ---------------------------------------------------------------- Rapport

def verifier(donnees: dict, ref: dict, maintenant: datetime.datetime, demandes: dict = None) -> list:
    """Lance tous les contrôles.

    :param donnees: Lignes lues (:func:`lire_tables` ou :func:`charger_instantane`).
    :param ref: Référentiel (lieux, capacités, affectations).
    :param maintenant: Heure réelle du contrôle.
    :param demandes: Demandes reçues de l'ERP (:func:`lire_demandes_erp`), ou ``None`` pour ne pas comparer.
    :return: Constats (voir :func:`constat`).
    """
    constats = []
    verifier_camions(donnees, ref, constats)
    verifier_trajets(donnees, ref, constats, maintenant)
    verifier_archives(donnees, ref, maintenant, constats)
    verifier_commandes_controle(donnees, ref, maintenant, constats)
    verifier_trajets_controle(donnees, constats)
    verifier_coherence_commandes(donnees, ref, constats)
    if demandes is not None:
        verifier_contre_erp(donnees, demandes, maintenant, constats)
    return constats


def rapport(donnees: dict, constats: list, exemples: int = EXEMPLES) -> str:
    """Met les constats en forme : volumes lus, puis écarts groupés par niveau, table et règle.

    :param donnees: Lignes lues.
    :param constats: Constats de :func:`verifier`.
    :param exemples: Exemples affichés par groupe (``0`` : tous).
    :return: Texte du rapport.
    """
    texte = ["Lignes lues : LOG_NORTH_CAMION %d, LOG_NORTH_TRAJET %d, LOG_NORTH_ARCHIVAGE_COMMANDE %d, "
             "TRACABILITE_COMMANDE (N…) %d, TRACABILITE_TRAJET (nos commandes) %d"
             % (len(donnees["camions"]), len(donnees["trajets"]), len(donnees["archives"]), len(donnees["commandes"]),
                len(donnees["trajets_controle"]))]
    groupes = {}
    for c in constats:
        groupes.setdefault((c["niveau"] != ERREUR, c["table"], c["regle"]), []).append(c)
    for (_, table, regle), liste in sorted(groupes.items()):
        texte.append("")
        texte.append("%s  %s  [%s]  %d ligne(s)" % (liste[0]["niveau"], table, regle, len(liste)))
        for c in (liste if exemples == 0 else liste[:exemples]):
            texte.append("    %s : %s" % (c["cle"], c["message"]))
        if exemples and len(liste) > exemples:
            texte.append("    … %d autre(s) (--tout pour tout voir)" % (len(liste) - exemples))
    erreurs = sum(1 for c in constats if c["niveau"] == ERREUR)
    texte.append("")
    texte.append("Bilan : %d erreur(s), %d alerte(s)%s" % (erreurs, len(constats) - erreurs,
                                                          "" if constats else " : données conformes"))
    return "\n".join(texte)


def principal(arguments: list = None) -> int:
    """Point d'entrée en ligne de commande.

    :param arguments: Arguments (défaut : ceux de la ligne de commande).
    :return: Code de sortie : 0 sans erreur, 1 s'il y a au moins une ERREUR, 2 si la base est injoignable.
    """
    parseur = argparse.ArgumentParser(description="Contrôle du contenu des tables LOG_NORTH_* et de nos lignes "
                                                  "TRACABILITE_* (lecture seule)")
    parseur.add_argument("--demandes", help="fichier ou dossier du collecteur, pour comparer au flux ERP reçu")
    parseur.add_argument("--depuis", help="contrôler un instantané JSON (--sauver) au lieu de la base")
    parseur.add_argument("--referentiels", help="référentiel JSON au lieu de la base (avec --depuis, hors VLAN)")
    parseur.add_argument("--sauver", help="écrire aussi les lignes lues dans ce fichier JSON")
    parseur.add_argument("--json", help="écrire les constats dans ce fichier JSON")
    parseur.add_argument("--maintenant", help="heure de référence AAAA-MM-JJ hh:mm:ss (défaut : maintenant)")
    parseur.add_argument("--tout", action="store_true", help="afficher tous les exemples")
    options = parseur.parse_args(arguments)

    try:
        if options.depuis:
            donnees = charger_instantane(options.depuis)
        else:
            import psycopg2  # disponible sur la VM uniquement

            connexion = psycopg2.connect(**referentiels.BDD)
            try:
                donnees = lire_tables(connexion.cursor())
                connexion.rollback()  # lecture seule : fin de la transaction
            finally:
                connexion.close()
        ref = (referentiels.charger_depuis_json(options.referentiels) if options.referentiels
               else referentiels.charger_depuis_bdd())
    except Exception as erreur:  # base injoignable, table absente, fichier illisible
        print("Lecture impossible : %s" % erreur, file=sys.stderr)
        return 2
    if options.sauver:
        sauver_instantane(donnees, options.sauver)
        print("Instantané écrit : %s" % os.path.abspath(options.sauver))

    demandes = None
    if options.demandes:
        jours = sorted({c["H_DEP"].date() for c in donnees["commandes"].values() if c["H_DEP"]})
        chemins = audit.fichiers_demandes(options.demandes, jours)
        demandes = lire_demandes_erp(chemins)
        print("Flux ERP : %d demande(s) lue(s) dans %d fichier(s)" % (len(demandes), len(chemins)))

    maintenant = (datetime.datetime.strptime(options.maintenant, "%Y-%m-%d %H:%M:%S") if options.maintenant
                  else datetime.datetime.now())
    constats = verifier(donnees, ref, maintenant, demandes)
    print(rapport(donnees, constats, 0 if options.tout else EXEMPLES))
    if options.json:
        with open(options.json, "w", encoding="utf-8") as fichier:
            json.dump(constats, fichier, ensure_ascii=False, indent=1)
    return 1 if any(c["niveau"] == ERREUR for c in constats) else 0


if __name__ == "__main__":
    sys.exit(principal())
