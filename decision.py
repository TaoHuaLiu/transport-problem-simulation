"""Décision sur une demande de transport NORTH : table D-ACC.

Pour chaque demande reçue, :func:`traiter_demande` parcourt la table D-ACC
(première ligne qui correspond) puis, si la demande est réalisable, choisit
le meilleur plan : l'insérer dans une tournée ouverte ou ouvrir une tournée
avec un camion libre.

Un camion encore en carence de cabotage dans le pays de la demande n'est pas
candidat (R-CAB-01, table D-CAB). Règle non couverte à ce stade : R-ARB-01
(ne pas bloquer une commande plus rentable : demande de connaître les demandes futures).
"""

import datetime

import hypotheses
import planification
import regles
import tracabilite


def refuser(demande: dict, motif: str, maintenant: datetime.datetime, journal: dict) -> str:
    """Refuse une demande et écrit le refus avec son motif.

    Écrit l'événement ``REFUS`` avec le motif reçu : ``REF-DONNEES``,
    ``REF-EXPIREE``, ``REF-SPEC``, ``REF-FRIGO``, ``REF-CAMION``, ``REF-DELAI`` ou
    ``REF-CONDUCTEUR`` (table D-ACC), ``REF-RENTABILITE`` (table D-DEPART).

    :param demande: Demande préparée.
    :param motif: Motif ``REF-…``.
    :param maintenant: Heure réelle.
    :param journal: Journal de traçabilité.
    :return: ``"refuser"``.
    """
    demande.update({"etat": "REFUSEE", "motif": motif})
    tracabilite.noter(journal, maintenant, "REFUS", demande=demande, motif=motif)
    return "refuser"


def compatible(tournee: dict, demande: dict, etat: dict, ref: dict) -> bool:
    """Dit si une demande peut rejoindre une tournée ouverte (filtre rapide).

    Applique les règles R-FRA-01 (même nature, jamais frais et sec ensemble),
    R-FRA-02 (pas de sec en frigo, via :func:`regles.verifier_frigo`),
    R-SPEC-01 (le camion de la tournée respecte la SPEC de la nouvelle
    demande, seulement si :data:`hypotheses.SPEC_BLOQUANTE`), R-SPEC-03 (jamais
    un camion plus lourd que le PTAC de la SPEC), R-CAP-01 (le plancher reste ≤ 1), R-OPT-03
    (regrouper les demandes compatibles) et l'hypothèse C13 (même lieu
    de chargement seulement si :data:`hypotheses.REGROUPER_ENTRE_LIEUX_DEP` est faux).
    Les délais sont vérifiés ensuite par le plan.

    :param tournee: Tournée ouverte.
    :param demande: Nouvelle demande.
    :param etat: État du moteur.
    :param ref: Référentiel.
    :return: ``True`` si l'insertion mérite d'être évaluée.
    """
    camion = etat["flotte"][tournee["camion"]]
    spec_ko = (hypotheses.SPEC_BLOQUANTE and regles.verifier_spec(demande, camion)) or regles.ptac_depasse(demande, camion)
    if tournee["nature"] != demande["nature"] or spec_ko or not regles.verifier_frigo(demande, camion):
        return False
    a_bord = [etat["demandes"][i] for i in tournee["demandes"]]
    if not hypotheses.REGROUPER_ENTRE_LIEUX_DEP and any((d["pk_dep"], d["TYPE_DEP"]) != (demande["pk_dep"], demande["TYPE_DEP"]) for d in a_bord):
        return False
    plancher = regles.equivalent_plancher(a_bord + [demande], camion["PTAC"], ref)
    return plancher is not None and plancher <= 1 + 1e-9


def signature(camion: dict) -> tuple:
    """Clé qui regroupe les camions interchangeables pour une demande.

    Deux camions de même signature donnent le même plan : on n'en évalue qu'un.

    :param camion: Camion de la flotte.
    :return: Tuple (position, heure de disponibilité, PTAC, énergie, couleur, frigo, usine, conduite).
    """
    return (camion["position"], camion["libre_a"], camion["PTAC"], camion["ENERGIE"], camion["COULEUR"].lower(),
            camion["frigo"], camion["usine"], round(camion["conduite_jour"], 2))


def motif_sans_candidat(demande: dict, echecs: list) -> str:
    """Choisit le motif de refus quand aucun plan n'est réalisable.

    Lignes 4 à 7 de D-ACC : aucun camion libre et compatible → REF-FRIGO
    (demande fraîche) ou REF-CAMION ; des plans existent mais arrivent trop
    tard → REF-CONDUCTEUR si seules les règles de conduite les en empêchent
    (R-CON-01), sinon REF-DELAI (R-DEL-01).

    :param demande: Demande préparée.
    :param echecs: Motifs d'échec des plans évalués (``"DELAI"``, ``"CONDUCTEUR"``…).
    :return: Motif ``REF-…``.
    """
    if not echecs or all(echec == "CAPACITE" for echec in echecs):
        return "REF-FRIGO" if demande["nature"] == "frais" else "REF-CAMION"
    if "CONDUCTEUR" in echecs:
        return "REF-CONDUCTEUR"
    return "REF-DELAI"


def camions_candidats(demande: dict, flotte: dict) -> list:
    """Camions candidats pour une demande, selon la SPEC.

    Applique les règles R-SPEC-01 et R-SPEC-02 : si :data:`hypotheses.SPEC_BLOQUANTE`,
    seuls les camions qui respectent la SPEC ; sinon tous, ceux qui la
    respectent en premier. Applique R-SPEC-03 dans les deux cas : un camion
    plus lourd que le PTAC de la SPEC n'est jamais candidat, ni un camion
    retiré des fiches (R-FLO-02).

    :param demande: Demande préparée.
    :param flotte: Flotte ``{IMMAT: camion}``.
    :return: Liste de camions.
    """
    # R-FLO-02 : un camion retiré des fiches camion n'est plus candidat
    camions = [c for c in flotte.values() if not c.get("retire") and not regles.ptac_depasse(demande, c)]
    if hypotheses.SPEC_BLOQUANTE:
        return [c for c in camions if not regles.verifier_spec(demande, c)]
    return sorted(camions, key=lambda c: bool(regles.verifier_spec(demande, c)))


def chercher_plans(demande: dict, etat: dict, ref: dict, maintenant: datetime.datetime, couts: dict,
                   conformes: list, exclure: str = None) -> tuple:
    """Évalue les plans possibles d'une demande : tournées ouvertes, puis camions libres.

    Lignes 5 à 9 de D-ACC : insertion dans une tournée ouverte compatible
    (R-OPT-03), sinon un plan par groupe de camions libres interchangeables.

    :param demande: Demande préparée.
    :param etat: État du moteur.
    :param ref: Référentiel.
    :param maintenant: Heure réelle courante.
    :param couts: Taux horaires.
    :param conformes: Camions candidats (:func:`camions_candidats`).
    :param exclure: Identifiant d'une tournée à ne pas proposer (celle d'où la demande vient d'être retirée).
    :return: ``(candidats, echecs)`` : candidats ``(spec_non_tenue, cout, -remplissage, id_tournee, immat, plan)``,
        motifs d'échec des plans évalués.
    """
    flotte = etat["flotte"]
    candidats, echecs = [], []
    # a) Insertion dans une tournée ouverte (consolidation)
    for tournee in etat["tournees"].values():
        if tournee["statut"] != "ouverte" or tournee["id"] == exclure or not compatible(tournee, demande, etat, ref):
            continue
        camion = flotte[tournee["camion"]]
        if camion.get("retire"):  # R-FLO-02 : la tournée part, mais ne prend plus de demande
            continue
        # R-CAB-01 : délai de carence du cabotage, vérifié à la mise en route possible du camion
        if regles.cabotage_interdit(demande, camion, ref, max(maintenant, camion["libre_a"])):
            continue
        a_bord = [etat["demandes"][i] for i in tournee["demandes"]]
        debut = max(maintenant, camion["libre_a"])
        plan = planification.evaluer_avec_motif(ref, camion, a_bord + [demande], debut, maintenant, couts)
        if plan["ok"]:
            avant = planification.evaluer_plan(ref, camion, a_bord, debut, maintenant, couts)
            cout_avant = avant["cout"] if avant["ok"] else 0.0
            candidats.append((bool(regles.verifier_spec(demande, camion)), plan["cout"] - cout_avant,
                              -plan["remplissage"], tournee["id"], None, plan))
        else:
            echecs.append(plan["motif"])
    # b) Nouvelle tournée : un plan par groupe de camions interchangeables
    vus = set()
    for camion in conformes:
        # Le filtre du cabotage (R-CAB-01) passe avant la signature : deux camions de même
        # signature peuvent avoir des carences différentes
        if camion["tournee"] is not None or not regles.verifier_frigo(demande, camion) \
                or regles.cabotage_interdit(demande, camion, ref, max(maintenant, camion["libre_a"])) \
                or signature(camion) in vus:
            continue
        vus.add(signature(camion))
        plan = planification.evaluer_avec_motif(ref, camion, [demande], max(maintenant, camion["libre_a"]), maintenant, couts)
        if plan["ok"]:
            candidats.append((bool(regles.verifier_spec(demande, camion)), plan["cout"], -plan["remplissage"],
                              None, camion["IMMAT"], plan))
        else:
            echecs.append(plan["motif"])
    return candidats, echecs


def affecter(demande: dict, candidats: list, etat: dict, maintenant: datetime.datetime, journal: dict,
             evenement: str = "ACQUITTEMENT", detail: str = "") -> str:
    """Place une demande dans le meilleur plan et l'écrit au journal.

    Entre les lignes 8 et 9 de D-ACC : d'abord un camion qui respecte la SPEC
    (R-SPEC-02), puis le coût marginal le plus bas, puis le remplissage le plus
    haut (R-OPT-01, R-OPT-02).

    :param demande: Demande préparée.
    :param candidats: Candidats de :func:`chercher_plans` (au moins un).
    :param etat: État du moteur, modifié sur place.
    :param maintenant: Heure réelle courante.
    :param journal: Journal de traçabilité.
    :param evenement: ``ACQUITTEMENT`` (D-ACC) ou ``REAFFECTATION`` (R-DEL-02).
    :param detail: Début du texte libre du journal.
    :return: Identifiant de la tournée retenue.
    """
    flotte = etat["flotte"]
    _, _, _, id_tournee, immat, plan = min(candidats, key=lambda c: (c[0], c[1], c[2]))
    if id_tournee is None:
        etat["compteur"] += 1
        # Le préfixe (date de démarrage du moteur) rend l'identifiant unique d'un lancement à l'autre (LOG_NORTH_TRAJET)
        id_tournee = "%s%05d" % (etat.get("prefixe", "T"), etat["compteur"])
        etat["tournees"][id_tournee] = {"id": id_tournee, "camion": immat, "nature": demande["nature"],
                                        "demandes": [], "statut": "ouverte", "plan": plan}
        flotte[immat]["tournee"] = id_tournee
    tournee = etat["tournees"][id_tournee]
    tournee["demandes"].append(demande["id"])
    tournee["plan"] = plan
    demande.update({"etat": "ACCEPTEE", "tournee": id_tournee})
    tracabilite.noter(journal, maintenant, evenement, demande=demande, tournee=tournee, remplissage=plan["remplissage"],
                      detail=detail + "départ au plus tard dans %.1f h projet" % plan["marge_h"])
    return id_tournee


def reaffecter(demande: dict, etat: dict, ref: dict, maintenant: datetime.datetime, parametres: dict,
               journal: dict, depuis: dict, motif_retrait: str) -> str:
    """Replace une demande acceptée retirée de sa tournée (R-DEL-02, R-DEL-03).

    Applique les règles R-DEL-02 (plan de la tournée devenu impossible) et
    R-DEL-03 (demande en retard dans sa tournée au moment du départ).

    La demande repasse par la recherche de plans de D-ACC (lignes 5 à 9),
    sans revenir dans la tournée qu'elle quitte. Si un plan existe, elle reste
    acceptée (événement ``REAFFECTATION``). Sinon elle expire (événement
    ``EXPIRATION``) avec le motif de D-ACC qui correspond (REF-FRIGO,
    REF-CAMION, REF-DELAI ou REF-CONDUCTEUR, :func:`motif_sans_candidat`) ;
    REF-DELAI directement si ``H_DEP`` est déjà passée.

    :param demande: Demande acceptée, retirée de la tournée ``depuis``.
    :param etat: État du moteur, modifié sur place.
    :param ref: Référentiel.
    :param maintenant: Heure réelle courante.
    :param parametres: ``couts``.
    :param journal: Journal de traçabilité.
    :param depuis: Tournée quittée.
    :param motif_retrait: Échec du plan de la tournée quittée (``"GAMME"``, ``"CAPACITE"``, ``"TRAJET"``).
    :return: ``"reaffectee"`` ou ``"expiree"``.
    """
    origine = "retirée de %s (plan %s), " % (depuis["id"], motif_retrait or "impossible")
    candidats, echecs = [], []
    if not regles.echeance_depassee(demande, maintenant):
        candidats, echecs = chercher_plans(demande, etat, ref, maintenant, parametres["couts"],
                                           camions_candidats(demande, etat["flotte"]), exclure=depuis["id"])
    if candidats:
        affecter(demande, candidats, etat, maintenant, journal, evenement="REAFFECTATION", detail=origine)
        return "reaffectee"
    demande["capacite_seule"] = bool(echecs) and all(echec == "CAPACITE" for echec in echecs)
    motif = "REF-DELAI" if regles.echeance_depassee(demande, maintenant) else motif_sans_candidat(demande, echecs)
    demande.update({"etat": "EXPIREE", "motif": motif})
    tracabilite.noter(journal, maintenant, "EXPIRATION", demande=demande, tournee=depuis, motif=motif,
                      detail=origine + "aucun autre plan")
    return "expiree"


def traiter_demande(demande: dict, etat: dict, ref: dict, maintenant: datetime.datetime,
                    parametres: dict, journal: dict) -> str:
    """Décide d'une demande reçue : ignorer, refuser ou accepter.

    Implémente la table D-ACC (première ligne qui correspond) :

    - ligne 1 : hors périmètre NORTH (R-PER-01/02) → ignorer ;
    - ligne 2 : données inexploitables (R-VAL-01) → REF-DONNEES ;
    - ligne 2b : données valides mais ``H_DEP`` déjà dépassée à la lecture, par
      exemple demande reçue pendant un arrêt du moteur (R-VAL-02) → REF-EXPIREE ;
    - ligne 3 : aucun camion de la flotte ne respecte la SPEC (R-SPEC-01) →
      REF-SPEC, seulement si :data:`hypotheses.SPEC_BLOQUANTE` ; sinon la
      demande continue et sa gamme sera abaissée (R-SPEC-02) ;
    - ligne 3a : tous les camions de la flotte sont plus lourds que le PTAC de
      la SPEC (R-SPEC-03) → REF-SPEC ;
    - ligne 4 : frais sans aucun frigo compatible dans la flotte (R-FRA-01) → REF-FRIGO ;
    - lignes 5 à 7 : aucun plan réalisable → REF-CAMION / REF-FRIGO, REF-DELAI
      ou REF-CONDUCTEUR (voir :func:`motif_sans_candidat`) ;
    - ligne 8 : insertion possible dans une tournée ouverte → accepter ;
    - ligne 9 : sinon nouvelle tournée avec un camion libre → accepter.

    Entre les lignes 8 et 9, on retient d'abord un plan dont le camion respecte
    la SPEC (R-SPEC-02, pour garder la meilleure gamme), puis le coût marginal
    le plus bas, puis le remplissage le plus haut (R-OPT-01, R-OPT-02, R-OPT-03).

    :param demande: Demande préparée par :func:`regles.preparer_demande`.
    :param etat: État du moteur (``flotte``, ``tournees``, ``demandes``, ``compteur``), modifié sur place.
    :param ref: Référentiel.
    :param maintenant: Heure réelle courante.
    :param parametres: ``couts`` (taux horaires), ``seuil``, ``marge_h``.
    :param journal: Journal de traçabilité.
    :return: ``"ignorer"``, ``"refuser"`` ou ``"accepter"``.
    """
    etat["demandes"][demande["id"]] = demande
    if not regles.est_demande_north(demande):
        demande["etat"] = "IGNOREE"
        return "ignorer"
    if not regles.valider_demande(demande, maintenant):
        return refuser(demande, "REF-DONNEES", maintenant, journal)
    if regles.echeance_depassee(demande, maintenant):
        return refuser(demande, "REF-EXPIREE", maintenant, journal)
    flotte = etat["flotte"]
    conformes = camions_candidats(demande, flotte)
    if (hypotheses.SPEC_BLOQUANTE or regles.ptac_depasse_partout(demande, flotte)) and not conformes:
        return refuser(demande, "REF-SPEC", maintenant, journal)
    if demande["nature"] == "frais" and not any(c["frigo"] for c in conformes):
        return refuser(demande, "REF-FRIGO", maintenant, journal)

    candidats, echecs = chercher_plans(demande, etat, ref, maintenant, parametres["couts"], conformes)
    if not candidats:
        # Pour le code JUSTIF_REFUS (D-JUSTIF) : des camions compatibles étaient libres, mais aucun n'avait la place
        demande["capacite_seule"] = bool(echecs) and all(echec == "CAPACITE" for echec in echecs)
        return refuser(demande, motif_sans_candidat(demande, echecs), maintenant, journal)
    affecter(demande, candidats, etat, maintenant, journal)
    return "accepter"
