"""Prix des carburants : lecture de l'API publique et fichier lu par le moteur NORTH.

Le sujet (p. 23) donne l'API des prix des carburants (ressource
``RSCR_API_PRIX_CARBURANTS.py``) pour calculer le prix des transports. La VM
a un accès internet limité qui permet de joindre cette API (constaté le
08/12/2026). Règle R-PRIX-01, en deux temps pour qu'une API lente ne retarde
jamais les décisions :

1. Lecture de l'API (station de référence du sujet, puis station de secours)
   et écriture de :data:`FICHIER_PRIX` (``../donnees/prix_carburants.json``) :
   par le moteur en direct, dans un fil d'exécution à part
   (:func:`demarrer_mise_a_jour`), toutes les :data:`hypotheses.PERIODE_PRIX_MIN`
   minutes réelles (1 jour projet, conseil de la ressource) ; à la main par
   ``python3 carburants.py [--boucle]`` ; et par ``paquet_vm.sh`` avant
   d'emballer, pour que le fichier existe dès le démarrage.
2. Le moteur lit ce fichier au démarrage puis dès qu'il change
   (:func:`charger_prix`). Ce qui manque (fichier absent, illisible, carburant
   absent ou prix aberrant) garde la valeur de :data:`hypotheses.PRIX_ENERGIE` ;
   l'électricité, que l'API ne donne pas, la garde toujours. Une API
   injoignable laisse le dernier fichier en place.

Correspondance fiche camion ↔ API (ressource du sujet) : Diesel ↔ gazole,
Essence ↔ SP95 (sinon SP98, sinon E10), GPL ↔ GPLc. Prix en euros par litre
(GPLc : par litre aussi ; ``TRUCKS_CONSUMPTION`` le donne en kg, écart accepté
et noté dans ``couts.md``).
"""

import argparse
import datetime
import json
import os
import threading
import time
import urllib.request

import hypotheses
import journalisation
import robustesse

JOURNAL = journalisation.journal("carburants")

#: Fichier des prix lu par le moteur (à côté du dossier de code, comme les autres données).
FICHIER_PRIX = os.path.join(hypotheses.DOSSIER_CODE, "..", "donnees", "prix_carburants.json")

#: Requête de l'API pour une station (ressource du sujet) : ``%s`` = identifiant de la station.
URL_API = ("https://data.economie.gouv.fr/api/explore/v2.1/catalog/datasets/"
           "prix-des-carburants-en-france-flux-instantane-v2/records?where=id%%3A%%22%s%%22&limit=20")

#: Station de référence du sujet, puis station de secours (même ressource).
STATIONS = ("91170007", "78550005")

#: Champs de l'API à essayer, dans l'ordre, pour chaque valeur ``ENERGIE`` des fiches camion.
CHAMPS_API = {"Diesel": ("gazole_prix",), "Essence": ("sp95_prix", "sp98_prix", "e10_prix"), "GPL": ("gplc_prix",)}

#: Bornes d'un prix plausible, en euros par unité : au-delà, la valeur est ignorée.
PRIX_MIN, PRIX_MAX = 0.1, 10.0


def prix_valide(valeur) -> bool:
    """Dit si une valeur est un prix plausible (nombre entre :data:`PRIX_MIN` et :data:`PRIX_MAX`).

    :param valeur: Valeur lue (API ou fichier).
    :type valeur: object
    :return: ``True`` si la valeur peut servir de prix.
    """
    return isinstance(valeur, (int, float)) and not isinstance(valeur, bool) and PRIX_MIN <= valeur <= PRIX_MAX


def extraire_prix(enregistrement: dict) -> dict:
    """Prix par énergie de la fiche camion, tirés d'un enregistrement de l'API.

    Applique la règle R-PRIX-01 (correspondance de la ressource du sujet).

    :param enregistrement: Un élément de ``results`` de l'API.
    :return: ``{énergie: prix}`` pour les énergies trouvées (Diesel, Essence, GPL).
    """
    prix = {}
    for energie, champs in CHAMPS_API.items():
        for champ in champs:
            valeur = enregistrement.get(champ)
            if prix_valide(valeur):
                prix[energie] = float(valeur)
                break
    return prix


def interroger_api(station: str, delai_s: float = 15.0) -> dict:
    """Interroge l'API pour une station et renvoie ses prix.

    :param station: Identifiant de la station.
    :param delai_s: Attente maximale de la réponse, en secondes réelles.
    :return: ``{énergie: prix}`` (vide si la station ne renvoie aucun prix utilisable).
    :raises OSError: Réseau injoignable ou délai dépassé.
    :raises ValueError: Réponse illisible.
    """
    with urllib.request.urlopen(URL_API % station, timeout=delai_s) as reponse:
        donnees = json.loads(reponse.read().decode("utf-8"))
    resultats = donnees.get("results") or []
    return extraire_prix(resultats[0]) if resultats else {}


def lire_api(stations: tuple = STATIONS, delai_s: float = 15.0) -> tuple:
    """Prix de la première station qui répond avec au moins un prix.

    :param stations: Stations à essayer, dans l'ordre.
    :param delai_s: Attente maximale par station, en secondes réelles.
    :return: ``(prix, station)`` ; ``({}, None)`` si aucune ne répond.
    """
    for station in stations:
        try:
            prix = interroger_api(station, delai_s)
        except (OSError, ValueError) as erreur:
            JOURNAL.warning("API carburants, station %s : %s", station, journalisation.texte_erreur(erreur))
            continue
        if prix:
            return prix, station
        JOURNAL.warning("API carburants, station %s : aucun prix utilisable", station)
    return {}, None


def ecrire_prix(prix: dict, station: str, chemin: str, maintenant: datetime.datetime) -> None:
    """Écrit le fichier des prix d'un coup (fichier temporaire puis remplacement).

    :param prix: ``{énergie: prix}``.
    :param station: Station d'où viennent les prix.
    :param chemin: Fichier à écrire.
    :param maintenant: Heure réelle de la lecture.
    :raises OSError: Si le fichier ne peut pas être écrit.
    """
    os.makedirs(os.path.dirname(os.path.abspath(chemin)), exist_ok=True)
    contenu = {"lu_a": maintenant.isoformat(timespec="seconds"), "source": "data.economie.gouv.fr, station %s" % station,
               "prix": prix}
    with open(chemin + ".tmp", "w", encoding="utf-8") as fichier:
        json.dump(contenu, fichier, ensure_ascii=False, indent=2)
    os.replace(chemin + ".tmp", chemin)


def charger_prix(chemin: str = FICHIER_PRIX) -> dict:
    """Prix de l'énergie à utiliser par le moteur : le fichier, complété par les valeurs par défaut.

    Applique la règle R-PRIX-01. Ne lève jamais d'erreur : un fichier absent
    ou illisible donne les valeurs de :data:`hypotheses.PRIX_ENERGIE`, avec
    la raison dans ``source``.

    :param chemin: Fichier écrit par :func:`ecrire_prix`.
    :return: ``{"prix": {énergie: prix}, "source": texte, "lu_a": texte ou None, "depuis_fichier": [énergies]}``.
    """
    resultat = {"prix": dict(hypotheses.PRIX_ENERGIE), "source": None, "lu_a": None, "depuis_fichier": []}
    if not os.path.isfile(chemin):
        resultat["source"] = "valeurs par défaut (%s absent)" % os.path.basename(chemin)
        return resultat
    try:
        with open(chemin, encoding="utf-8") as fichier:
            contenu = json.load(fichier)
        prix = contenu["prix"]
        if not isinstance(prix, dict):
            raise ValueError("champ prix illisible")
    except (OSError, ValueError, KeyError, TypeError) as erreur:
        resultat["source"] = "valeurs par défaut (%s illisible : %s)" % (os.path.basename(chemin), journalisation.texte_erreur(erreur))
        return resultat
    for energie, valeur in prix.items():
        if energie in CHAMPS_API and prix_valide(valeur):
            resultat["prix"][energie] = float(valeur)
            resultat["depuis_fichier"].append(energie)
    resultat["lu_a"] = contenu.get("lu_a")
    resultat["source"] = "%s, lu le %s" % (contenu.get("source", "fichier"), contenu.get("lu_a", "?"))
    if not resultat["depuis_fichier"]:
        resultat["source"] = "valeurs par défaut (aucun prix valide dans %s)" % os.path.basename(chemin)
    return resultat


def mettre_a_jour(chemin: str = FICHIER_PRIX, sante: dict = None) -> bool:
    """Lit l'API et réécrit le fichier des prix ; garde l'ancien fichier en cas d'échec.

    Applique les règles R-PRIX-01 et R-ROB-06 (échec journalisé et compté dans ``sante``).

    :param chemin: Fichier à écrire.
    :param sante: État de santé (:func:`robustesse.nouvel_etat_bdd`), modifié sur place si donné.
    :return: ``True`` si le fichier a été réécrit.
    """
    maintenant = datetime.datetime.now()
    prix, station = lire_api()
    if not prix:
        JOURNAL.error("API carburants injoignable : %s gardé tel quel", os.path.abspath(chemin))
        if sante is not None:
            robustesse.noter_echec_bdd(sante, maintenant, "aucune station ne répond")
        return False
    try:
        ecrire_prix(prix, station, chemin, maintenant)
    except OSError as erreur:
        JOURNAL.error("prix des carburants non écrits dans %s : %s", os.path.abspath(chemin), journalisation.texte_erreur(erreur))
        if sante is not None:
            robustesse.noter_echec_bdd(sante, maintenant, erreur)
        return False
    if sante is not None:
        robustesse.noter_succes_bdd(sante, maintenant, len(prix), "API carburants")
    JOURNAL.info("prix des carburants (station %s) : %s → %s", station,
                 ", ".join("%s %.3f €" % (e, p) for e, p in sorted(prix.items())), os.path.abspath(chemin))
    return True


def boucle_mise_a_jour(arret: threading.Event, chemin: str, periode_s: float, sante: dict = None) -> None:
    """Met à jour le fichier des prix, puis recommence toutes les ``periode_s`` secondes, jusqu'à ``arret``.

    Applique la règle R-ROB-01 : aucune erreur n'arrête la boucle ; elle est
    journalisée et comptée, le fichier précédent reste en place.

    :param arret: Événement qui arrête la boucle (attente interrompue aussitôt).
    :param chemin: Fichier des prix.
    :param periode_s: Période, en secondes réelles.
    :param sante: État de santé, modifié sur place si donné.
    """
    while not arret.is_set():
        try:
            mettre_a_jour(chemin, sante)
        except Exception as erreur:  # R-ROB-01 : dernier filet, la boucle continue
            JOURNAL.error("mise à jour des prix des carburants en erreur (%r) : nouvel essai dans %.0f min", erreur, periode_s / 60)
            if sante is not None:
                robustesse.noter_echec_bdd(sante, datetime.datetime.now(), erreur)
        arret.wait(periode_s)


def demarrer_mise_a_jour(chemin: str = FICHIER_PRIX, periode_min: float = None, sante: dict = None) -> threading.Event:
    """Lance :func:`boucle_mise_a_jour` dans un fil d'exécution à part (ne bloque jamais le moteur).

    :param chemin: Fichier des prix.
    :param periode_min: Période en minutes réelles (défaut : :data:`hypotheses.PERIODE_PRIX_MIN`).
    :param sante: État de santé, modifié sur place si donné.
    :return: Événement à déclencher pour arrêter la boucle.
    """
    arret = threading.Event()
    periode_s = 60 * (periode_min if periode_min is not None else hypotheses.PERIODE_PRIX_MIN)
    threading.Thread(target=boucle_mise_a_jour, args=(arret, chemin, periode_s, sante), name="prix-carburants",
                     daemon=True).start()
    return arret


if __name__ == "__main__":
    parseur = argparse.ArgumentParser(description="Lit les prix des carburants (API data.economie.gouv.fr) pour le moteur NORTH")
    parseur.add_argument("--sortie", default=FICHIER_PRIX, help="fichier écrit (défaut : ../donnees/prix_carburants.json)")
    parseur.add_argument("--boucle", action="store_true",
                         help="recommence toutes les %d minutes réelles (1 jour projet)" % hypotheses.PERIODE_PRIX_MIN)
    parseur.add_argument("--debug", action="store_true", help="journal détaillé")
    options = parseur.parse_args()
    journalisation.configurer("carburants", options.debug)
    robustesse.arreter_sur_sigterm()
    try:
        succes = mettre_a_jour(options.sortie)
        while options.boucle:
            time.sleep(hypotheses.PERIODE_PRIX_MIN * 60)
            mettre_a_jour(options.sortie)
    except KeyboardInterrupt:
        JOURNAL.info("arrêt de la lecture des prix")
    else:
        raise SystemExit(0 if succes else 1)
