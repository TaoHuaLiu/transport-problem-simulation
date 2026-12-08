"""Règles métier élémentaires du moteur NORTH (contraintes dures).

Fonctions pures, sans état : elles disent si une demande est à nous, si elle
est exploitable, et si un camion peut la prendre. Les identifiants de règles
renvoient au catalogue ``3 - Documentation/processus.md`` (§2.5).

Une demande préparée par :func:`preparer_demande` est un dictionnaire qui
garde les champs de l'ERP et ajoute : ``id``, ``h_reception`` et ``h_dep``
(``datetime``, heure réelle), ``qte`` (``int``), ``spec`` (``dict``),
``nature`` (``"frais"`` ou ``"sec"``), ``pk_dep``, ``pk_arr``, ``etat`` et ``motif``.
"""

import datetime

import hypotheses
import referentiels
from collecteur import decouper_spec

#: Types de palettes et de marchandises connus (sujet p. 11).
TYPES_PAL = ("EPAL", "EPALh", "ISO")
TYPES_MAT = ("MP", "MP Frais", "PF", "PF Frais")

#: Clés SPEC et champ correspondant de la fiche camion.
CHAMPS_SPEC = {"PTAC": "PTAC", "ENR": "ENERGIE", "COL": "COULEUR"}


def lire_h_dep(h_dep: str):
    """Lit ``H_DEP`` (``JJ/MM/AA hh:mm:ss``, heure réelle).

    Sert à la règle R-VAL-01 : une ``H_DEP`` illisible rend la demande inexploitable.

    :param h_dep: Valeur reçue de l'ERP.
    :type h_dep: str
    :return: Date et heure, ou ``None`` si le format est inattendu.
    :rtype: datetime.datetime or None
    """
    try:
        return datetime.datetime.strptime(str(h_dep), "%d/%m/%y %H:%M:%S")
    except ValueError:
        return None


def preparer_demande(id_demande: str, champs: dict, h_reception: datetime.datetime, ref: dict) -> dict:
    """Complète une demande de l'ERP avec les champs calculés du moteur.

    :param id_demande: Identifiant unique de la demande.
    :param champs: Champs envoyés par l'ERP.
    :param h_reception: Heure de réception (réelle).
    :param ref: Référentiel (pour retrouver les lieux).
    :return: Demande préparée.
    """
    demande = dict(champs)
    try:
        qte = int(champs.get("QTE_PAL"))
    except (TypeError, ValueError):
        qte = None
    demande.update({"id": id_demande, "h_reception": h_reception, "h_dep": lire_h_dep(champs.get("H_DEP", "")),
                    "qte": qte, "spec": decouper_spec(champs.get("SPEC", "") or ""),
                    "nature": "frais" if str(champs.get("TYPE_MAT", "")).endswith("Frais") else "sec",
                    "pk_dep": referentiels.pk_lieu(ref, champs.get("LOC_DEP", "")),
                    "pk_arr": referentiels.pk_lieu(ref, champs.get("LOC_ARR", "")),
                    "etat": "RECUE", "motif": ""})
    return demande


def est_demande_north(demande: dict) -> bool:
    """Dit si la demande relève de la structure NORTH.

    Applique les règles R-PER-01 (export depuis une usine NORTH) et R-PER-02
    (import d'un port vers une usine NORTH, si :data:`hypotheses.IMPORTS_NORTH`).
    Amsterdam est à la fois usine et port : on décide sur ``TYPE_DEP`` et
    ``TYPE_ARR``, jamais sur ``LOC_DEP`` seul.

    :param demande: Demande (champs ERP au minimum).
    :return: ``True`` si la demande est à nous.
    """
    usines = {referentiels.normaliser(nom) for nom in hypotheses.USINES_NORTH}
    if demande.get("TYPE_DEP") == "USINE" and referentiels.normaliser(demande.get("LOC_DEP", "")) in usines:
        return True
    return (hypotheses.IMPORTS_NORTH and demande.get("TYPE_MVT") == "Import" and demande.get("TYPE_DEP") == "PORT"
            and demande.get("TYPE_ARR") == "USINE" and referentiels.normaliser(demande.get("LOC_ARR", "")) in usines)


def valider_demande(demande: dict, maintenant: datetime.datetime) -> bool:
    """Dit si la demande est exploitable.

    Applique la règle R-VAL-01 : lieux connus de ``LOCATIONS_NAMES``,
    ``QTE_PAL`` entier positif, ``TYPE_PAL`` et ``TYPE_MAT`` connus,
    ``H_DEP`` lisible. Un échec donne le motif ``REF-DONNEES``. Une ``H_DEP``
    lisible mais déjà dépassée relève de la règle R-VAL-02
    (:func:`echeance_depassee`), pas d'une erreur de données.

    :param demande: Demande préparée.
    :param maintenant: Heure réelle courante (gardée pour la signature ; l'échéance est vérifiée à part).
    :return: ``True`` si la demande peut être examinée.
    """
    return (demande["pk_dep"] is not None and demande["pk_arr"] is not None
            and demande["qte"] is not None and demande["qte"] > 0
            and demande.get("TYPE_PAL") in TYPES_PAL and demande.get("TYPE_MAT") in TYPES_MAT
            and demande["h_dep"] is not None)


def echeance_depassee(demande: dict, maintenant: datetime.datetime) -> bool:
    """Dit si l'échéance d'une demande exploitable est déjà passée quand le moteur la lit.

    Applique la règle R-VAL-02 : ``H_DEP`` ≤ heure de lecture. Cas typique :
    demande reçue par le collecteur pendant un arrêt du moteur et relue dans
    le CSV du jour au redémarrage (ou envoyée par l'ERP déjà échue). Elle est
    refusée avec le motif ``REF-EXPIREE`` (code 4 DELAI du Contrôle), et non
    ``REF-DONNEES`` : ses données sont correctes, c'est le délai qui est passé.

    :param demande: Demande préparée, valide au sens de :func:`valider_demande` (``h_dep`` lisible).
    :param maintenant: Heure réelle courante.
    :return: ``True`` si ``H_DEP`` est déjà dépassée.
    """
    return demande["h_dep"] <= maintenant


def tonnes(ptac: str):
    """Convertit un PTAC (``"19t"``) en nombre de tonnes.

    :param ptac: PTAC au format des fiches et des SPEC.
    :type ptac: str
    :return: Tonnes, ou ``None`` si illisible.
    :rtype: float or None
    """
    try:
        return float(str(ptac).lower().replace("t", "").replace(",", ".").strip())
    except ValueError:
        return None


def verifier_spec(demande: dict, camion: dict) -> list:
    """Liste les exigences SPEC de la demande que le camion ne respecte pas.

    Applique les règles R-SPEC-01 et R-SPEC-02 : chaque clé de ``SPEC`` (PTAC,
    ENR, COL) est vérifiée ; selon :data:`hypotheses.SPEC_BLOQUANTE`, un écart
    donne un refus ou seulement une gamme plus basse. Les valeurs ``ENR=`` et ``COL=`` de l'ERP sont celles
    des champs ``ENERGIE`` et ``COULEUR`` des fiches : on compare sans tenir
    compte de la casse. ``PTAC`` est exact ou minimal selon
    :data:`hypotheses.PTAC_SPEC_MINIMUM` (question A5). Une liste non vide
    donne le motif ``REF-SPEC`` (SPEC bloquante) ou un déclassement de gamme.

    :param demande: Demande préparée (``demande["spec"]`` déjà découpé).
    :param camion: Camion de la flotte (champs de sa fiche).
    :return: Clés non respectées, par exemple ``["COL"]`` ; vide si le camion convient.
    """
    ecarts = []
    for cle, valeur in demande["spec"].items():
        champ = CHAMPS_SPEC.get(cle)
        if champ is None:
            if hypotheses.CLES_SPEC_INCONNUES_BLOQUANTES:
                ecarts.append(cle)
        elif cle == "PTAC" and hypotheses.PTAC_SPEC_MINIMUM:
            exige, reel = tonnes(valeur), tonnes(camion["PTAC"])
            if exige is None or reel is None or reel < exige:
                ecarts.append(cle)
        elif str(camion.get(champ, "")).strip().lower() != str(valeur).strip().lower():
            ecarts.append(cle)
    return ecarts


def ptac_depasse(demande: dict, camion: dict) -> bool:
    """Dit si le camion est plus lourd que le PTAC demandé dans la SPEC.

    Applique la règle R-SPEC-03 (contrat §4.2 : un PTAC dépassé est
    éliminatoire) quand :data:`hypotheses.PTAC_DEPASSE_INTERDIT` est vrai.
    Une SPEC sans PTAC, ou un PTAC illisible, ne fait rien écarter.

    :param demande: Demande préparée (``demande["spec"]`` déjà découpé).
    :param camion: Camion de la flotte.
    :return: ``True`` si le camion ne doit pas servir cette demande.
    """
    if not hypotheses.PTAC_DEPASSE_INTERDIT or "PTAC" not in demande["spec"]:
        return False
    exige, reel = tonnes(demande["spec"]["PTAC"]), tonnes(camion["PTAC"])
    return exige is not None and reel is not None and reel > exige + 1e-9


def ptac_depasse_partout(demande: dict, flotte: dict) -> bool:
    """Dit si la SPEC fixe un PTAC et qu'aucun camion de la flotte n'est assez léger (R-SPEC-03, D-ACC ligne 3a).

    :param demande: Demande préparée.
    :param flotte: Flotte ``{IMMAT: camion}``.
    :return: ``True`` si au moins un camion existe et que tous dépassent le PTAC demandé.
    """
    return bool(flotte) and all(ptac_depasse(demande, camion) for camion in flotte.values())


def pays(ref: dict, pk_lieu):
    """Pays d'un lieu, d'après la colonne ``COUNTRY`` de ``LOCATIONS_NAMES``.

    :param ref: Référentiel.
    :param pk_lieu: Clé ``PK_LOCATIONS`` du lieu.
    :type pk_lieu: int or str
    :return: Nom du pays, ou ``None`` si le lieu ou son pays est inconnu.
    :rtype: str or None
    """
    lieu = ref["lieux"].get(pk_lieu)
    return (lieu.get("COUNTRY") or None) if lieu else None


def pays_cabotage(demande: dict, camion: dict, ref: dict):
    """Pays où la demande serait un transport de cabotage pour ce camion.

    Applique la définition de la règle R-CAB-01 : la demande est chargée et
    livrée dans un même pays, qui n'est pas celui du camion (pays de son
    usine d'attache, hypothèse C14). Un pays inconnu ne permet pas de conclure :
    la demande n'est alors pas comptée comme cabotage.

    :param demande: Demande préparée (``pk_dep``, ``pk_arr``).
    :param camion: Camion de la flotte (``usine``).
    :param ref: Référentiel (pays des lieux).
    :return: Pays du cabotage, ou ``None`` si ce n'en est pas un.
    :rtype: str or None
    """
    depart, arrivee = pays(ref, demande["pk_dep"]), pays(ref, demande["pk_arr"])
    attache = pays(ref, camion.get("usine"))
    if depart is None or attache is None or depart != arrivee or depart == attache:
        return None
    return depart


def cabotage_interdit(demande: dict, camion: dict, ref: dict, debut: datetime.datetime) -> bool:
    """Dit si le délai de carence du cabotage empêche ce camion de prendre la demande.

    Applique la règle R-CAB-01 (table D-CAB) : si la demande est un cabotage
    pour ce camion dans un pays où il a déjà fait un cabotage, il ne peut pas
    la prendre avant :data:`hypotheses.CARENCE_CABOTAGE_H` heures projet après
    sa dernière livraison de cabotage dans ce pays (``camion["cabotage"]``,
    mis à jour au départ par :func:`noter_cabotage`). Le contrôle est fait à la
    première mise en route possible du camion : un départ réel plus tardif ne
    peut que l'assouplir.

    :param demande: Demande préparée.
    :param camion: Camion de la flotte.
    :param ref: Référentiel.
    :param debut: Heure réelle à laquelle le camion peut se mettre en route.
    :return: ``True`` si le camion ne doit pas servir cette demande.
    """
    if not hypotheses.CABOTAGE_ACTIF:
        return False
    pays_c = pays_cabotage(demande, camion, ref)
    fin = camion.get("cabotage", {}).get(pays_c) if pays_c else None
    # 1 heure projet = 1 minute réelle
    return fin is not None and debut < fin + datetime.timedelta(minutes=hypotheses.CARENCE_CABOTAGE_H)


def noter_cabotage(camion: dict, demandes: list, suivi: dict, ref: dict) -> list:
    """Note, au départ d'une tournée, les livraisons de cabotage du camion.

    Applique la règle R-CAB-01 : pour chaque pays de cabotage, garde la
    dernière heure de livraison (début du délai de carence). Les cabotages
    sont notés même si :data:`hypotheses.CABOTAGE_ACTIF` est faux.

    :param camion: Camion qui part, modifié sur place (``camion["cabotage"]`` : ``{pays: datetime}``).
    :param demandes: Demandes de la tournée.
    :param suivi: ``plan["suivi"]`` de la tournée (``arrivee`` de chaque demande, heure réelle).
    :param ref: Référentiel.
    :return: Pays où le camion a fait un cabotage pendant cette tournée.
    """
    notes = camion.setdefault("cabotage", {})
    pays_notes = []
    for demande in demandes:
        pays_c = pays_cabotage(demande, camion, ref)
        arrivee = suivi.get(demande["id"], {}).get("arrivee")
        if pays_c is None or arrivee is None:
            continue
        notes[pays_c] = max(notes.get(pays_c, arrivee), arrivee)
        if pays_c not in pays_notes:
            pays_notes.append(pays_c)
    return pays_notes


def verifier_frigo(demande: dict, camion: dict) -> bool:
    """Dit si le camion convient à la nature (frais ou sec) de la demande.

    Applique les règles R-FRA-01 (le frais exige une remorque réfrigérée) et
    R-FRA-02 (pas de sec en frigo : :data:`hypotheses.SEC_EN_FRIGO` vaut
    ``"interdit"`` depuis le 2026-10-21 ; en ``"dernier_recours"``, c'est le
    coût qui l'écarterait). Le non-mélange frais /
    sec dans un même camion est vérifié au niveau de la tournée.

    :param demande: Demande préparée.
    :param camion: Camion de la flotte.
    :return: ``True`` si le camion peut transporter cette nature de marchandise.
    """
    if demande["nature"] == "frais":
        return camion["frigo"]
    return not (camion["frigo"] and hypotheses.SEC_EN_FRIGO == "interdit")


def equivalent_plancher(demandes: list, ptac: str, ref: dict):
    """Part du plancher occupée par des demandes chargées ensemble.

    Applique la règle R-CAP-01 (``methode-contrat.md`` §1.1) : chaque demande
    occupe ``QTE_PAL / capacité(PTAC, TYPE_PAL)`` ; chaque type de palette
    supplémentaire coûte une rangée, ``ρ = 3 / capacité(PTAC, EPAL)``.
    Le chargement est admissible si le résultat ne dépasse pas 1.

    :param demandes: Demandes préparées, chargées en même temps.
    :type demandes: list
    :param ptac: PTAC du camion.
    :type ptac: str
    :param ref: Référentiel (``TRUCKS_CAPACITY``).
    :type ref: dict
    :return: Part du plancher (0 si aucune demande), ou ``None`` si une capacité est inconnue.
    :rtype: float or None
    """
    total = 0.0
    for demande in demandes:
        cap = referentiels.capacite(ref, ptac, demande["TYPE_PAL"])
        if not cap:
            return None
        total += demande["qte"] / cap
    types = {demande["TYPE_PAL"] for demande in demandes}
    if len(types) > 1:
        total += (len(types) - 1) * 3 / referentiels.capacite(ref, ptac, "EPAL")
    return total


def surface_camion(ptac: str, ref: dict):
    """Surface au sol utile d'un camion, en m².

    Applique la règle R-KPI-TR : la plus grande surface occupée par un camion
    plein d'un seul type de palette, ``max(capacité(PTAC, type) × surface(type))``
    (surfaces de :data:`hypotheses.SURFACE_PALETTE_M2`). Avec ``TRUCKS_CAPACITY``,
    c'est toujours la capacité EPAL × 0,96 m².

    :param ptac: PTAC du camion.
    :type ptac: str
    :param ref: Référentiel (``TRUCKS_CAPACITY``).
    :type ref: dict
    :return: Surface en m², ou ``None`` si aucune capacité n'est connue pour ce PTAC.
    :rtype: float or None
    """
    surfaces = [referentiels.capacite(ref, ptac, type_pal) * surface
                for type_pal, surface in hypotheses.SURFACE_PALETTE_M2.items()
                if referentiels.capacite(ref, ptac, type_pal)]
    return max(surfaces) if surfaces else None


def taux_remplissage(demandes: list, ptac: str, ref: dict):
    """Taux de remplissage d'un camion par la surface au sol des palettes.

    Applique la règle R-KPI-TR : ``Σ QTE_PAL × surface(TYPE_PAL) / surface_camion(PTAC)``.
    Ce taux sert à mesurer (KPI, seuil de départ θ, prix) ; l'admissibilité
    du chargement reste :func:`equivalent_plancher` (R-CAP-01).

    :param demandes: Demandes préparées, à bord en même temps.
    :type demandes: list
    :param ptac: PTAC du camion.
    :type ptac: str
    :param ref: Référentiel (``TRUCKS_CAPACITY``).
    :type ref: dict
    :return: Taux entre 0 et 1 (0 si aucune demande), ou ``None`` si un type de palette ou le PTAC est inconnu.
    :rtype: float or None
    """
    surface = surface_camion(ptac, ref)
    if not surface:
        return None
    total = 0.0
    for demande in demandes:
        if demande["TYPE_PAL"] not in hypotheses.SURFACE_PALETTE_M2:
            return None
        total += demande["qte"] * hypotheses.SURFACE_PALETTE_M2[demande["TYPE_PAL"]]
    return total / surface
