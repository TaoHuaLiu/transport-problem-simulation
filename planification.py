"""Planification des tournées NORTH : calcul d'un plan, coût, gamme et départ.

Une tournée est un dictionnaire : ``id``, ``camion`` (IMMAT), ``nature``
(``"frais"`` ou ``"sec"``), ``demandes`` (identifiants), ``statut``
(``"ouverte"``, ``"partie"``, ``"annulee"``) et ``plan`` (dernier plan calculé).

Modèle de tournée (hypothèse de travail) : le camion charge d'abord toutes
les demandes, dans l'ordre des ``H_DEP``, puis livre en allant chaque fois au
lieu de livraison le plus proche. Il ne rentre à son usine d'attache que si
:data:`hypotheses.RETOUR_A_L_USINE` est vrai (hypothèse C10, faux depuis le
2026-10-21).

Heure limite (R-DEL-01) : pour un export, le camion quitte ``LOC_DEP`` chargé
au plus tard à ``H_DEP`` (il part après tous ses arrêts à ce lieu, livraison
d'un import comprise) ; pour un import depuis un port, il quitte l'usine à
vide vers le port au plus tard à ``H_DEP``.

Hypothèses (non tirées du sujet) :

- **H-PLA-01** : un camion réutilisé après une tournée part de là où il a fini ;
  pour un import, c'est ce départ-là qui est comparé à ``H_DEP``.

Unités : durées en heures projet ; dates en heure réelle (``datetime``).
1 heure projet = 1 minute réelle.
"""

import datetime
import math

import hypotheses
import referentiels
import regles
import tracabilite


def vers_delta(heures: float) -> datetime.timedelta:
    """Convertit une durée en heures projet en durée réelle.

    :param heures: Durée en heures projet.
    :return: Durée réelle (1 heure projet = 1 minute réelle).
    """
    return datetime.timedelta(minutes=heures)


def vers_heures(delta: datetime.timedelta) -> float:
    """Convertit une durée réelle en heures projet.

    :param delta: Durée réelle.
    :return: Durée en heures projet.
    """
    return delta.total_seconds() / 60


def conduire(heures: float, conduite: dict, regles_conducteur: bool = True) -> float:
    """Durée réelle d'un trajet, pauses et repos réglementaires compris.

    Applique la règle R-CON-01 (Annexe 1) : 45 min de pause après 4 h 30 de
    conduite continue, 11 h de repos après 12 h de conduite dans la journée.
    ``conduite`` (clés ``jour`` et ``continue``, en heures projet) est mis à
    jour sur place.

    :param heures: Temps de conduite pur, en heures projet.
    :param conduite: État du conducteur, modifié sur place.
    :param regles_conducteur: ``False`` ignore les pauses (sert à attribuer le motif REF-CONDUCTEUR).
    :return: Durée écoulée, en heures projet.
    """
    ecoule = 0.0
    while heures > 1e-9:
        avant_arret = min(hypotheses.CONDUITE_CONTINUE_MAX_H - conduite["continue"],
                          hypotheses.CONDUITE_JOUR_MAX_H - conduite["jour"])
        if regles_conducteur and avant_arret <= 1e-9:
            if conduite["jour"] >= hypotheses.CONDUITE_JOUR_MAX_H - 1e-9:
                ecoule += hypotheses.REPOS_QUOTIDIEN_H
                conduite["jour"] = 0.0
            else:
                ecoule += hypotheses.PAUSE_H
            conduite["continue"] = 0.0
            continue
        pas = heures if not regles_conducteur else min(heures, avant_arret)
        ecoule += pas
        heures -= pas
        conduite["jour"] += pas
        conduite["continue"] += pas
    return ecoule


def vitesse_kmh(heures: float) -> float:
    """Vitesse moyenne d'un trajet selon sa durée (Annexe 2, partie publique).

    Interpolation linéaire entre 5 h et 7 h, où le sujet ne donne rien.

    :param heures: Durée de conduite du trajet, en heures projet.
    :return: Vitesse en km/h.
    """
    court, long_ = hypotheses.VITESSE_TRAJET_COURT_KMH, hypotheses.VITESSE_TRAJET_LONG_KMH
    if heures <= 5:
        return court
    if heures >= 7:
        return long_
    return court + (long_ - court) * (heures - 5) / 2


def cout_energie(ref: dict, camion: dict, route_h: float, prix: dict = None) -> float:
    """Coût de l'énergie consommée sur un trajet (``couts.md``).

    Sert à la règle R-OPT-01 (choisir le plan le moins coûteux).
    Consommation aux 100 km (``TRUCKS_CONSUMPTION``) × distance (durée ×
    vitesse moyenne) × prix de l'énergie (R-PRIX-01 : ``couts["prix_energie"]``,
    lu par :func:`carburants.charger_prix`, sinon :data:`hypotheses.PRIX_ENERGIE`).

    :param ref: Référentiel.
    :param camion: Camion (``PTAC``, ``ENERGIE``).
    :param route_h: Temps de conduite pur, en heures projet.
    :param prix: Prix par énergie, en euros par unité ; ``None`` : :data:`hypotheses.PRIX_ENERGIE`.
    :return: Coût en euros (0 si la consommation est inconnue).
    """
    prix = prix or hypotheses.PRIX_ENERGIE
    conso = ref["consommation"].get(camion["PTAC"], {}).get(hypotheses.COLONNE_CONSOMMATION.get(camion["ENERGIE"], ""), 0) or 0
    return conso / 100 * route_h * vitesse_kmh(route_h) * prix.get(camion["ENERGIE"], hypotheses.PRIX_ENERGIE.get(camion["ENERGIE"], 0))


def prix_prestation(demande: dict, camion: dict, ref: dict, couts: dict, gamme: str):
    """Prix facturé pour une demande partie (``methode-contrat.md`` §3).

    Applique la règle R-GAM : la demande paie sa part d'un camion rempli au
    seuil de rentabilité, sur le trajet direct ``LOC_DEP → LOC_ARR``,
    multipliée par le coefficient de sa gamme
    (:data:`hypotheses.COEF_PRIX_GAMME`) ::

        prix = C_trajet(direct) × part de surface / seuil × coefficient de gamme

    La part de surface est le taux de remplissage de la demande seule
    (R-KPI-TR, :func:`regles.taux_remplissage`), comme le seuil.

    ``C_trajet`` = taux horaires × (conduite directe, pauses comprises, plus
    chargement et déchargement) + énergie du trajet direct.

    :param demande: Demande préparée.
    :param camion: Camion qui la transporte.
    :param ref: Référentiel.
    :param couts: Taux horaires et seuil (:func:`hypotheses.charger_confidentiel`).
    :param gamme: Gamme de la demande.
    :return: Prix en euros, arrondi au centime, ou ``None`` si le trajet, la capacité ou la gamme est inconnu.
    :rtype: float or None
    """
    route = referentiels.duree(ref, demande["pk_dep"], demande["pk_arr"])
    part = regles.taux_remplissage([demande], camion["PTAC"], ref)
    if route is None or not part or gamme not in hypotheses.COEF_PRIX_GAMME or not couts.get("seuil_rentabilite"):
        return None
    duree_h = conduire(route, {"jour": 0.0, "continue": 0.0}) + 2 * hypotheses.DUREE_CHARGEMENT_H
    c_trajet = duree_h * (couts["taux_conducteur_h"] + couts["taux_vehicule_h"]) + cout_energie(ref, camion, route, couts.get("prix_energie"))
    return round(c_trajet * part / couts["seuil_rentabilite"] * hypotheses.COEF_PRIX_GAMME[gamme], 2)


def grouper(demandes: list, cle_lieu: str, cle_type: str) -> dict:
    """Regroupe des demandes par arrêt (lieu et type de lieu).

    Amsterdam est à la fois usine et port : l'arrêt est le couple
    ``(PK_LOCATIONS, USINE/PORT/GMS)``.

    :param demandes: Demandes préparées.
    :param cle_lieu: ``"pk_dep"`` ou ``"pk_arr"``.
    :param cle_type: ``"TYPE_DEP"`` ou ``"TYPE_ARR"``.
    :return: ``{(lieu, type): [demandes]}``.
    """
    groupes = {}
    for demande in demandes:
        groupes.setdefault((demande[cle_lieu], demande[cle_type]), []).append(demande)
    return groupes


def ordonner_arrets(ref: dict, demandes: list) -> list:
    """Ordonne les arrêts d'une tournée : chargements puis livraisons.

    Applique la règle R-OPT-03 (regrouper les demandes compatibles dans une
    même tournée, hypothèse C13) ; le détour qui en résulte est borné par les
    gammes (R-OPT-04, :func:`attribuer_gamme`).
    Chargements dans l'ordre de la plus proche ``H_DEP`` ; livraisons au plus
    proche voisin depuis le dernier chargement.

    :param ref: Référentiel.
    :param demandes: Demandes préparées de la tournée.
    :return: Liste de ``(sens, lieu, type, demandes)`` avec ``sens`` = ``"C"`` (chargement) ou ``"L"`` (livraison).
    """
    chargements = sorted(grouper(demandes, "pk_dep", "TYPE_DEP").items(),
                         key=lambda element: min(d["h_dep"] for d in element[1]))
    arrets = [("C", lieu, type_, groupe) for (lieu, type_), groupe in chargements]
    restants = grouper(demandes, "pk_arr", "TYPE_ARR")
    position = arrets[-1][1]
    while restants:
        # Plus proche voisin ; un trajet inconnu passe en dernier
        cle = min(restants, key=lambda c: referentiels.duree(ref, position, c[0]) if referentiels.duree(ref, position, c[0]) is not None else math.inf)
        arrets.append(("L", cle[0], cle[1], restants.pop(cle)))
        position = cle[0]
    return arrets


def attribuer_gamme(arrets_intermediaires: int, allongement: float):
    """Gamme d'une demande d'après le service rendu (``methode-contrat.md`` §3).

    Applique la règle R-GAM : la gamme la plus haute dont les deux limites
    sont respectées.

    :param arrets_intermediaires: Arrêts entre le chargement et la livraison de la demande.
    :type arrets_intermediaires: int
    :param allongement: Durée réelle / durée en trajet direct.
    :type allongement: float
    :return: ``"haute"``, ``"mediane"``, ``"basse"``, ou ``None`` si hors contrat.
    :rtype: str or None
    """
    for gamme, arrets_max, allongement_max in hypotheses.GAMMES:
        if arrets_intermediaires <= arrets_max and allongement <= allongement_max + 1e-9:
            return gamme
    return None


def declasser_gamme(gamme: str, spec_non_tenue: bool) -> str:
    """Abaisse la gamme d'une demande dont la SPEC n'est pas respectée.

    Applique la règle R-SPEC-02 selon :data:`hypotheses.DECLASSEMENT_SPEC`.

    :param gamme: Gamme due au trajet (``"haute"``, ``"mediane"`` ou ``"basse"``).
    :param spec_non_tenue: Le camion ne respecte pas toute la SPEC de la demande.
    :return: Gamme finale.
    """
    if not spec_non_tenue:
        return gamme
    if hypotheses.DECLASSEMENT_SPEC == "basse":
        return "basse"
    ordre = [nom for nom, _, _ in hypotheses.GAMMES]
    return ordre[min(ordre.index(gamme) + 1, len(ordre) - 1)]


def est_import_port(demande: dict) -> bool:
    """Dit si l'heure limite de la demande porte sur le départ à vide vers le port.

    Applique la règle R-DEL-01 (précision du 2026-10-21) : pour un import qui
    part d'un port, ``H_DEP`` est l'heure à laquelle le camion quitte l'usine
    (ou le lieu où il se trouve, H-PLA-01) pour aller au port, pas l'heure à
    laquelle il quitte le port chargé.

    :param demande: Demande préparée.
    :return: ``True`` pour un import depuis un port.
    """
    return demande["TYPE_DEP"] == "PORT"


def evaluer_plan(ref: dict, camion: dict, demandes: list, debut: datetime.datetime,
                 maintenant: datetime.datetime, couts: dict, regles_conducteur: bool = True) -> dict:
    """Calcule le plan d'une tournée et vérifie qu'il est réalisable.

    Applique les règles R-DEL-01 (à ``H_DEP`` au plus tard, un export quitte
    son lieu de départ chargé — trajet, chargement — et, pour un import, le
    camion quitte l'usine à vide vers le port, voir :func:`est_import_port`), R-CON-01
    (pauses et repos, voir :func:`conduire`), R-CAP-01 (plancher ≤ 1 sur
    chaque tronçon), R-KPI-TR (remplissage par la surface au sol,
    :func:`regles.taux_remplissage`), R-GAM (une demande hors gamme basse est interdite) et
    R-SPEC-02 (une SPEC non tenue abaisse la gamme, :func:`declasser_gamme`).
    La durée totale estimée (R-DUR-01 : trajets, pauses, attentes au port,
    chargements) fixe le coût du plan, qui sert à départager les plans (R-OPT-01).
    Les durées sont en heures projet, les dates en heure réelle.

    :param ref: Référentiel.
    :param camion: Camion qui fait la tournée.
    :param demandes: Demandes préparées de la tournée.
    :param debut: Heure réelle où le camion se met en route.
    :param maintenant: Heure réelle courante (pour les attentes portuaires prévues).
    :param couts: Taux horaires (:func:`hypotheses.charger_confidentiel`).
    :param regles_conducteur: ``False`` ignore les pauses (diagnostic du motif).
    :return: Plan : ``ok``, ``motif`` (``None``, ``"DELAI"``, ``"TRAJET"``, ``"CAPACITE"``, ``"GAMME"``),
        ``marge_h``, ``debut``, ``fin``, ``troncons``, ``suivi`` (par demande : ``depart`` du
        lieu de chargement, ``depart_controle`` comparé à ``H_DEP``…), ``cout``,
        ``remplissage`` (au départ du premier lieu de chargement, R-KPI-TR), ``remplissage_max``
        (le plus haut sur la tournée), ``lieu_fin``, ``conduite_jour``.
    """
    plan = {"ok": False, "motif": None, "marge_h": math.inf, "debut": debut, "fin": debut, "troncons": [],
            "suivi": {d["id"]: {} for d in demandes}, "cout": math.inf, "remplissage": 0.0, "remplissage_max": 0.0,
            "lieu_fin": camion["position"], "conduite_jour": camion["conduite_jour"]}
    # Un camion arrêté au moins le temps du repos quotidien repart reposé
    repos = vers_heures(debut - camion["libre_a"]) >= hypotheses.REPOS_QUOTIDIEN_H
    conduite = {"jour": 0.0 if repos else camion["conduite_jour"], "continue": 0.0}

    # La flotte ne garde que le lieu du camion, pas son type : on le suppose à l'usine. Un camion
    # resté au port d'Amsterdam paie donc le trajet intra-ville vers l'usine (estimation prudente).
    t, lieu, type_lieu = debut, camion["position"], "USINE"
    a_bord, energie, arrets = [], 0.0, ordonner_arrets(ref, demandes)
    plancher_max = 0.0
    # Exports chargés ici, qui ne partent qu'avec le camion (R-DEL-01) : après les autres
    # arrêts au même lieu, comme la livraison d'un import à cette usine
    sur_place = []
    etapes = arrets + ([("R", camion["usine"], "USINE", [])] if hypotheses.RETOUR_A_L_USINE else [])
    for numero, (sens, cible, type_cible, groupe) in enumerate(etapes):
        # Instant où le camion se met en route vers cette étape (départ à vide vers le port pour un import)
        en_route = t
        # Trajet : nul si on reste sur place ; durée intra-ville (diagonale) entre usine et port d'une même ville
        if cible == lieu and type_cible == type_lieu:
            route = 0.0
        else:
            route = referentiels.duree(ref, lieu, cible)
            if route is None:
                plan["motif"] = "TRAJET"
                return plan
        if route > 0:
            # R-DEL-01 : les exports chargés au lieu quitté partent maintenant, avec le camion
            for demande in sur_place:
                plan["suivi"][demande["id"]].update({"depart": t, "depart_controle": t})
                plan["marge_h"] = min(plan["marge_h"], vers_heures(demande["h_dep"] - t))
            sur_place = []
            ecoule = conduire(route, conduite, regles_conducteur)
            remplissage = regles.taux_remplissage(a_bord, camion["PTAC"], ref) or 0.0
            plancher_max = max(plancher_max, regles.equivalent_plancher(a_bord, camion["PTAC"], ref) or 0.0)
            plan["troncons"].append({"de": lieu, "a": cible, "debut": t, "fin": t + vers_delta(ecoule),
                                     "duree_h": route, "demandes": [d["id"] for d in a_bord], "remplissage": remplissage})
            energie += cout_energie(ref, camion, route, couts.get("prix_energie"))
            t += vers_delta(ecoule)
        lieu, type_lieu = cible, type_cible
        if sens == "R":
            break
        if type_cible == "PORT":
            t += vers_delta(referentiels.attente_port_h(ref, cible, vers_heures(t - maintenant)))
        t += vers_delta(hypotheses.DUREE_CHARGEMENT_H)
        if sens == "C":
            a_bord += groupe
            for demande in groupe:
                # R-DEL-01 : l'instant comparé à H_DEP dépend du sens de la demande
                controle = en_route if est_import_port(demande) else t
                plan["suivi"][demande["id"]].update({"depart": t, "depart_controle": controle, "arret_c": numero})
                plan["marge_h"] = min(plan["marge_h"], vers_heures(demande["h_dep"] - controle))
                if not est_import_port(demande):
                    sur_place.append(demande)
        else:
            for demande in groupe:
                a_bord.remove(demande)
                plan["suivi"][demande["id"]].update({"arrivee": t, "arret_l": numero})

    # Remplissage (R-KPI-TR, surface) pour mesurer ; plancher (R-CAP-01) pour l'admissibilité
    plancher_total = regles.equivalent_plancher(demandes, camion["PTAC"], ref)
    plan.update({"fin": t, "lieu_fin": lieu, "conduite_jour": conduite["jour"],
                 # R-KPI-TR : chargement du premier lieu seulement ; le maximum suit les chargements suivants
                 "remplissage": regles.taux_remplissage(arrets[0][3], camion["PTAC"], ref) or 0.0 if arrets else 0.0,
                 "remplissage_max": max([tr["remplissage"] for tr in plan["troncons"]] + [regles.taux_remplissage(demandes, camion["PTAC"], ref) or 0.0])})
    if plancher_total is None or regles.taux_remplissage(demandes, camion["PTAC"], ref) is None \
            or max(plancher_max, plancher_total) > 1 + 1e-9:
        plan["motif"] = "CAPACITE"
        return plan
    if plan["marge_h"] < 0:
        plan["motif"] = "DELAI"
        return plan
    # Gamme de chaque demande : arrêts intermédiaires et allongement par rapport au trajet direct
    for demande in demandes:
        suivi = plan["suivi"][demande["id"]]
        direct = conduire(referentiels.duree(ref, demande["pk_dep"], demande["pk_arr"]) or 0.0, {"jour": 0.0, "continue": 0.0}) \
            + 2 * hypotheses.DUREE_CHARGEMENT_H
        reel = vers_heures(suivi["arrivee"] - suivi["depart"]) + hypotheses.DUREE_CHARGEMENT_H
        suivi["arrets"] = suivi["arret_l"] - suivi["arret_c"] - 1
        suivi["allongement"] = reel / direct if direct > 0 else 1.0
        suivi["gamme"] = attribuer_gamme(suivi["arrets"], suivi["allongement"])
        if suivi["gamme"] is None:
            plan["motif"] = "GAMME"
            return plan
        suivi["spec_non_tenue"] = bool(regles.verifier_spec(demande, camion))
        suivi["gamme"] = declasser_gamme(suivi["gamme"], suivi["spec_non_tenue"])

    # Coût : heures totales × (conducteur + véhicule) + énergie ; pénalité du sec en frigo (R-FRA-02)
    plan["cout"] = vers_heures(t - debut) * (couts["taux_conducteur_h"] + couts["taux_vehicule_h"]) + energie
    if camion["frigo"] and demandes and demandes[0]["nature"] == "sec" and hypotheses.SEC_EN_FRIGO == "dernier_recours":
        plan["cout"] += hypotheses.PENALITE_SEC_EN_FRIGO
    plan["ok"] = True
    return plan


def evaluer_avec_motif(ref: dict, camion: dict, demandes: list, debut: datetime.datetime,
                       maintenant: datetime.datetime, couts: dict) -> dict:
    """Évalue un plan et précise le motif d'échec lié aux règles conducteur.

    Si le plan échoue sur le délai mais tiendrait sans pauses ni repos, le
    motif devient ``"CONDUCTEUR"`` (refus REF-CONDUCTEUR, règle R-CON-01).

    :param ref: Référentiel.
    :param camion: Camion.
    :param demandes: Demandes de la tournée.
    :param debut: Heure réelle de mise en route.
    :param maintenant: Heure réelle courante.
    :param couts: Taux horaires.
    :return: Plan (voir :func:`evaluer_plan`).
    """
    plan = evaluer_plan(ref, camion, demandes, debut, maintenant, couts)
    if not plan["ok"] and plan["motif"] == "DELAI":
        if evaluer_plan(ref, camion, demandes, debut, maintenant, couts, regles_conducteur=False)["ok"]:
            plan["motif"] = "CONDUCTEUR"
    return plan


def decider_depart(tournee: dict, etat: dict, ref: dict, maintenant: datetime.datetime, parametres: dict) -> str:
    """Décide si une tournée ouverte part maintenant.

    Implémente la table D-DEPART (première ligne qui correspond) et applique
    la règle R-RENT-01 (ne partir qu'à partir du seuil de remplissage, sauf à
    l'heure limite) :

    0. plan devenu impossible pour une autre raison que le délai (gamme,
       capacité, trajet inconnu, par exemple après le rafraîchissement du
       référentiel) → ``"reparer"`` (R-DEL-02, :func:`retirer_bloquantes`) ;
    1. remplissage prévu ≥ seuil θ → ``"partir"`` ;
    2. sous le seuil, heure limite pas atteinte → ``"attendre"`` ;
    3. sous le seuil, heure limite atteinte → ``"partir"`` ou ``"refuser"``
       selon :data:`hypotheses.SOUS_SEUIL` (motif REF-RENTABILITE).

    L'heure limite est le départ au plus tard (marge du plan) moins la marge W.
    Le seuil vient de l'option ``--seuil`` ou de :data:`hypotheses.SEUIL_DEPART_DEFAUT` ; il est
    comparé au remplissage choisi par :data:`hypotheses.SEUIL_MESURE`.

    :param tournee: Tournée ouverte.
    :param etat: État du moteur (``flotte``, ``demandes``).
    :param ref: Référentiel.
    :param maintenant: Heure réelle courante.
    :param parametres: ``seuil`` (θ, taux entre 0 et 1), ``marge_h`` (W, heures projet), ``couts``.
    :return: ``"reparer"``, ``"partir"``, ``"attendre"`` ou ``"refuser"``.
    """
    camion = etat["flotte"][tournee["camion"]]
    demandes = [etat["demandes"][i] for i in tournee["demandes"]]
    plan = evaluer_plan(ref, camion, demandes, max(maintenant, camion["libre_a"]), maintenant, parametres["couts"])
    tournee["plan"] = plan
    # Ligne 0 (R-DEL-02) : le délai est traité au départ (R-DEL-01) ; tout autre échec se répare
    if not plan["ok"] and plan["motif"] != "DELAI":
        return "reparer"
    mesure = plan["remplissage_max"] if hypotheses.SEUIL_MESURE == "maximum" else plan["remplissage"]
    if plan["ok"] and mesure >= parametres["seuil"]:
        return "partir"
    if plan["ok"] and plan["marge_h"] > parametres["marge_h"]:
        return "attendre"
    return "refuser" if hypotheses.SOUS_SEUIL == "refuser" else "partir"


def retirer_bloquantes(tournee: dict, etat: dict, ref: dict, maintenant: datetime.datetime, couts: dict) -> list:
    """Retire d'une tournée ouverte les demandes qui rendent son plan impossible.

    Applique la règle R-DEL-02 (D-DEPART ligne 0) : un plan accepté peut
    devenir impossible sans qu'aucune demande soit en retard, par exemple
    quand le rafraîchissement des temps de trajet ou des attentes portuaires
    fait sortir une demande de la gamme basse (R-GAM). On retire alors le
    moins possible : à chaque tour, la demande dont le retrait rend le plan
    réalisable en gardant le plus de chargement (puis le coût le plus bas) ;
    si aucun retrait seul ne suffit, la demande hors gamme, sinon la dernière
    acceptée, puis on recommence. On s'arrête dès que le plan est réalisable
    ou qu'il n'échoue plus que sur le délai (traité par :func:`faire_partir`).

    Les demandes retirées gardent leur état ; l'appelant les réaffecte
    (:func:`decision.reaffecter`). La tournée vidée n'est pas annulée ici.

    :param tournee: Tournée ouverte, modifiée sur place (``demandes``, ``plan``).
    :param etat: État du moteur (``flotte``, ``demandes``).
    :param ref: Référentiel.
    :param maintenant: Heure réelle courante.
    :param couts: Taux horaires.
    :return: Identifiants des demandes retirées, dans l'ordre du retrait.
    """
    camion = etat["flotte"][tournee["camion"]]
    debut = max(maintenant, camion["libre_a"])
    retirees = []
    while tournee["demandes"]:
        demandes = [etat["demandes"][i] for i in tournee["demandes"]]
        plan = evaluer_plan(ref, camion, demandes, debut, maintenant, couts)
        tournee["plan"] = plan
        if plan["ok"] or plan["motif"] == "DELAI":
            break
        # Retrait d'une seule demande : garder le plus de chargement, puis le coût le plus bas
        meilleur = None
        for demande in demandes:
            reste = [d for d in demandes if d is not demande]
            if not reste:
                continue
            essai = evaluer_plan(ref, camion, reste, debut, maintenant, couts)
            if essai["ok"]:
                cle = (-essai["remplissage_max"], essai["cout"])
                if meilleur is None or cle < meilleur[0]:
                    meilleur = (cle, demande["id"])
        if meilleur is not None:
            victime = meilleur[1]
        else:
            hors_gamme = [i for i in tournee["demandes"] if "gamme" in plan["suivi"][i] and plan["suivi"][i]["gamme"] is None]
            victime = hors_gamme[0] if hors_gamme else tournee["demandes"][-1]
        tournee["demandes"].remove(victime)
        retirees.append(victime)
    return retirees


def demandes_en_retard(tournee: dict, etat: dict) -> list:
    """Demandes d'une tournée que son plan courant fait partir après leur ``H_DEP``.

    Sert à la règle R-DEL-03 : avant de faire partir une tournée dont le plan
    échoue sur le délai, ces demandes sont retirées et réaffectées plutôt
    qu'expirées d'office. Lit le plan calculé par :func:`decider_depart`.

    :param tournee: Tournée ouverte, avec son ``plan``.
    :param etat: État du moteur (``demandes``).
    :return: Identifiants des demandes en retard (liste vide si le plan est réalisable ou sans détail).
    """
    plan = tournee.get("plan") or {}
    if plan.get("ok") or plan.get("motif") != "DELAI":
        return []
    suivi = plan.get("suivi") or {}
    return [i for i in tournee["demandes"]
            if "depart_controle" in suivi.get(i, {}) and suivi[i]["depart_controle"] > etat["demandes"][i]["h_dep"]]


def faire_partir(tournee: dict, etat: dict, ref: dict, maintenant: datetime.datetime, couts: dict, journal: dict) -> None:
    """Fait partir une tournée et écrit son départ et ses tronçons.

    Applique la règle R-DEL-01 : les demandes qui ne peuvent plus partir à
    temps (``H_DEP`` dépassée au départ contrôlé) sont retirées et passent
    « expirées » (événement ``EXPIRATION``, motif ``REF-DELAI``) ; elles
    comptent comme refusées dans le taux d'acceptation (R-KPI-TA). Les autres
    passent « parties » (événements ``DEPART``, ``TRONCON``, ``PARTIE``).
    Le camion est ensuite libre à la fin de la tournée, à son dernier lieu
    (hypothèse C10) ; ses livraisons de cabotage ouvrent un délai de carence
    (R-CAB-01, :func:`regles.noter_cabotage`). Applique la règle R-ROB-08 :
    tout l'état (tournée, camion, demandes) est mis à jour avant d'écrire les
    événements, pour qu'un événement non écrit ne laisse pas une tournée partie
    avec des demandes encore acceptées.

    :param tournee: Tournée à faire partir.
    :param etat: État du moteur.
    :param ref: Référentiel.
    :param maintenant: Heure réelle courante.
    :param couts: Taux horaires.
    :param journal: Journal de traçabilité.
    """
    camion = etat["flotte"][tournee["camion"]]
    debut = max(maintenant, camion["libre_a"])
    while tournee["demandes"]:
        demandes = [etat["demandes"][i] for i in tournee["demandes"]]
        plan = evaluer_plan(ref, camion, demandes, debut, maintenant, couts)
        if plan["ok"]:
            break
        # Retire les demandes en retard ; toutes en dernier recours si le plan échoue pour une
        # autre raison (normalement réparé avant par D-DEPART ligne 0, R-DEL-02)
        en_retard = [d["id"] for d in demandes
                     if "depart_controle" in plan["suivi"][d["id"]] and plan["suivi"][d["id"]]["depart_controle"] > d["h_dep"]]
        for id_demande in (en_retard or list(tournee["demandes"])):
            tournee["demandes"].remove(id_demande)
            etat["demandes"][id_demande].update({"etat": "EXPIREE", "motif": "REF-DELAI"})
            tracabilite.noter(journal, maintenant, "EXPIRATION", demande=etat["demandes"][id_demande],
                              tournee=tournee, motif="REF-DELAI")
    camion["tournee"] = None
    if not tournee["demandes"]:
        tournee["statut"] = "annulee"
        return
    # Tout l'état d'abord (tournée, camion, demandes), puis le journal : un événement
    # non écrit ne peut pas laisser une tournée partie avec des demandes encore acceptées (R-ROB-08)
    tournee.update({"statut": "partie", "plan": plan})
    camion.update({"position": plan["lieu_fin"], "libre_a": plan["fin"], "conduite_jour": plan["conduite_jour"]})
    # R-CAB-01 : début du délai de carence dans chaque pays de cabotage de la tournée
    regles.noter_cabotage(camion, [etat["demandes"][i] for i in tournee["demandes"]], plan["suivi"], ref)
    for id_demande in tournee["demandes"]:
        suivi = plan["suivi"][id_demande]
        etat["demandes"][id_demande].update({"etat": "PARTIE", "gamme": suivi["gamme"], "h_depart": suivi["depart_controle"]})
    tracabilite.noter(journal, maintenant, "DEPART", tournee=tournee, remplissage=plan["remplissage"],
                      detail="fin %s, %d demande(s)" % (plan["fin"].strftime("%H:%M:%S"), len(tournee["demandes"])))
    for troncon in plan["troncons"]:
        tracabilite.noter(journal, maintenant, "TRONCON", tournee=tournee, troncon=troncon)
    for id_demande in tournee["demandes"]:
        demande = etat["demandes"][id_demande]
        suivi = plan["suivi"][id_demande]
        # Le premier horaire du détail est celui comparé à H_DEP (départ à vide de l'usine pour un import)
        if est_import_port(demande):
            detail = "départ %s (usine, à vide vers le port), chargé au port %s, arrivée %s" % (
                suivi["depart_controle"].strftime("%H:%M:%S"), suivi["depart"].strftime("%H:%M:%S"), suivi["arrivee"].strftime("%H:%M:%S"))
        else:
            detail = "départ %s, arrivée %s" % (suivi["depart"].strftime("%H:%M:%S"), suivi["arrivee"].strftime("%H:%M:%S"))
        tracabilite.noter(journal, maintenant, "PARTIE", demande=demande, tournee=tournee, gamme=suivi["gamme"], detail=detail)
