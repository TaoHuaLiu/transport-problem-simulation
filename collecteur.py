"""Collecte des demandes de transport envoyées par l'ERP de Garden Food.

L'ERP est un serveur UDP qui émet en broadcast sur le port 40040. Il ne stocke
rien et ne renvoie pas les messages manqués : ce programme sauvegarde donc
chaque message dès sa réception (règle R-COL-01 : aucune demande reçue n'est
perdue, même illisible).

Deux fichiers sont écrits par jour *réel* dans le répertoire de sortie :

- ``demandes_AAAA-MM-JJ.jsonl`` : journal brut, une ligne par message reçu
  (copie fidèle, même si le message est illisible) ;
- ``demandes_AAAA-MM-JJ.csv`` : une ligne par demande de transport, champs
  tels qu'envoyés, plus ``H_DEP_ISO`` et ``SPEC`` découpé en colonnes
  (séparateur ``;``, comme les fiches camion).

Inspiré de ``../RSCR-20261017/RSCR_ERP_CLIENT_UDP.py``.

Utilisation :

.. code-block:: bash

    python3 collecteur.py [--port 40040] [--sortie <répertoire>] [--debug]

Journaux (:mod:`journalisation`) : console, ``../donnees/logs/collecteur.jsonl`` et
``../donnees/run/sante_collecteur.json`` (dernier message reçu, totaux, erreurs), réécrit
au plus toutes les :data:`PERIODE_SANTE_S` secondes, même sans message de l'ERP.

.. seealso:: :mod:`simulateur_erp` pour tester hors du VLAN de l'ENSIBS.
"""

import argparse
import ast
import csv
import datetime
import json
import logging
import os
import socket
import time

import journalisation
import robustesse

JOURNAL = journalisation.journal("collecteur")

#: Attente maximale de ``recvfrom`` (secondes réelles) : sans message, le collecteur se réveille quand même
#: pour mettre à jour sa santé (un ERP muet se voit sur le tableau de bord).
ATTENTE_RECEPTION_S = 5

#: Période minimale d'écriture de ``sante_collecteur.json`` (secondes réelles).
PERIODE_SANTE_S = 5

#: Port UDP sur lequel l'ERP émet les demandes de transport.
PORT_ERP = 40040

#: Taille de réception d'un datagramme, en octets. Un message peut contenir
#: plusieurs demandes : les 2048 octets du client fourni peuvent ne pas suffire.
TAILLE_MAX_DATAGRAMME = 65535

#: Répertoire de sortie par défaut, relatif à ce fichier.
REPERTOIRE_SORTIE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "donnees", "demandes")

#: Clefs connues du champ ``SPEC`` ; chacune obtient sa propre colonne,
#: les autres sont regroupées dans ``SPEC_AUTRES``.
CLEFS_SPEC = ["PTAC", "ENR", "COL"]

#: Colonnes du fichier CSV, dans l'ordre.
COLONNES_CSV = ["ID_DEMANDE", "H_RECEPTION",
                "TYPE_MVT", "LOC_DEP", "LOC_ARR", "TYPE_DEP", "TYPE_ARR",
                "TYPE_MAT", "QTE_PAL", "TYPE_PAL",
                "H_DEP", "H_DEP_ISO",
                "SPEC"] + ["SPEC_" + clef for clef in CLEFS_SPEC] + ["SPEC_AUTRES"]


def creer_client_udp(port: int) -> socket.socket:
    """Crée le client UDP qui écoute les messages broadcast de l'ERP.

    :param port: Port d'écoute.
    :return: Socket UDP liée au port, prête à recevoir.
    """
    clientUDP = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    clientUDP.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    clientUDP.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    clientUDP.bind(("", port))
    clientUDP.settimeout(ATTENTE_RECEPTION_S)
    return clientUDP


def decoder_message(texte: str) -> dict:
    """Transforme le texte reçu en dictionnaire ``{id_demande: {champs}}``.

    Applique la règle R-COL-01 (aucune demande perdue à la réception).
    Le serveur envoie des simples quotes, refusées par JSON : on les remplace
    comme dans ``RSCR_ERP_CLIENT_UDP.py``. Si une valeur contient elle-même une
    apostrophe (``L'Aquila``), ce remplacement casse le JSON : on retente alors
    avec :func:`ast.literal_eval`, qui lit directement la syntaxe d'un
    dictionnaire Python.

    :param texte: Texte du message reçu.
    :return: Dictionnaire des demandes, indexé par identifiant unique.
    :raises ValueError: Si le message est illisible ou n'est pas un dictionnaire.
    """
    try:
        message = json.loads(texte.replace("'", '"'))
    except json.JSONDecodeError:
        try:
            message = ast.literal_eval(texte)
        except (ValueError, SyntaxError) as erreur:
            raise ValueError("message illisible : %s" % erreur)
    if not isinstance(message, dict):
        raise ValueError("le message n'est pas un dictionnaire")
    return message


def decouper_spec(spec: str) -> dict:
    """Découpe le champ ``SPEC`` en dictionnaire.

    >>> decouper_spec("PTAC=12t, COL=Rouge")
    {'PTAC': '12t', 'COL': 'Rouge'}
    >>> decouper_spec("")
    {}

    :param spec: Chaîne de couples ``CLEF=valeur`` séparés par des virgules, éventuellement vide.
    :return: Dictionnaire ``{clef: valeur}``, valeurs en ``str``.
    """
    specs = {}
    for element in spec.split(","):
        element = element.strip()
        if element == "":
            continue
        clef, _, valeur = element.partition("=")
        specs[clef.strip()] = valeur.strip()
    return specs


def convertir_h_dep(h_dep: str) -> str:
    """Convertit ``H_DEP`` au format ISO, plus simple à trier et à comparer.

    >>> convertir_h_dep("18/07/26 21:19:07")
    '2026-07-18 21:19:07'

    :param h_dep: Date au format ``JJ/MM/AA hh:mm:ss`` (heure réelle).
    :return: Date au format ``AAAA-MM-JJ hh:mm:ss``, ou ``""`` si le format est inattendu.
    """
    try:
        return datetime.datetime.strptime(h_dep, "%d/%m/%y %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return ""


def demande_vers_ligne(id_demande: str, demande: dict, h_reception: str) -> dict:
    """Met une demande de transport à plat pour l'écrire dans le CSV.

    Le champ ``SPEC`` est conservé tel quel et aussi découpé : une colonne par
    clef de :data:`CLEFS_SPEC`, le reste dans ``SPEC_AUTRES``.

    :param id_demande: Identifiant unique de la demande.
    :param demande: Champs de la demande tels qu'envoyés par l'ERP.
    :param h_reception: Heure de réception (``AAAA-MM-JJ hh:mm:ss``).
    :return: Dictionnaire ``{colonne: valeur}`` conforme à :data:`COLONNES_CSV`.
    """
    ligne = {"ID_DEMANDE": id_demande, "H_RECEPTION": h_reception}
    for champ in ["TYPE_MVT", "LOC_DEP", "LOC_ARR", "TYPE_DEP", "TYPE_ARR", "TYPE_MAT", "QTE_PAL", "TYPE_PAL", "H_DEP"]:
        ligne[champ] = demande.get(champ, "")
    ligne["H_DEP_ISO"] = convertir_h_dep(ligne["H_DEP"])

    spec = demande.get("SPEC", "") or ""
    specs = decouper_spec(spec)
    ligne["SPEC"] = spec
    for clef in CLEFS_SPEC:
        ligne["SPEC_" + clef] = specs.pop(clef, "")
    ligne["SPEC_AUTRES"] = ", ".join("%s=%s" % (clef, valeur) for clef, valeur in specs.items())
    return ligne


def chemins_du_jour(repertoire: str, jour: datetime.date) -> tuple[str, str]:
    """Donne les chemins des fichiers du jour *réel*.

    :param repertoire: Répertoire de sortie.
    :param jour: Date du jour.
    :return: Couple (chemin du ``.jsonl``, chemin du ``.csv``).
    """
    base = os.path.join(repertoire, "demandes_" + jour.strftime("%Y-%m-%d"))
    return base + ".jsonl", base + ".csv"


def charger_ids_existants(chemin_csv: str) -> set[str]:
    """Relit les identifiants déjà enregistrés dans le CSV du jour.

    Évite de dupliquer une demande si le programme est relancé dans la journée.

    :param chemin_csv: Chemin du CSV du jour.
    :return: Ensemble des ``ID_DEMANDE`` déjà présents (vide si le fichier n'existe pas).
    """
    if not os.path.exists(chemin_csv):
        return set()
    with open(chemin_csv, newline="", encoding="utf-8") as fichier:
        return {ligne["ID_DEMANDE"] for ligne in csv.DictReader(fichier, delimiter=";")}


def ecrire_brut(chemin_jsonl: str, h_reception: str, adresse: tuple[str, int], texte: str) -> None:
    """Ajoute le message brut au journal ``.jsonl``.

    Applique la règle R-COL-01 : appelée avant tout décodage, rien n'est
    perdu si le message est illisible.

    :param chemin_jsonl: Chemin du journal du jour.
    :param h_reception: Heure de réception (``AAAA-MM-JJ hh:mm:ss``).
    :param adresse: Couple (IP, port) de l'émetteur.
    :param texte: Texte du message, sans modification.
    """
    entree = {"H_RECEPTION": h_reception, "EMETTEUR": "%s:%d" % adresse, "MESSAGE": texte}
    with open(chemin_jsonl, "a", encoding="utf-8") as fichier:
        fichier.write(json.dumps(entree, ensure_ascii=False) + "\n")


def ecrire_demandes(chemin_csv: str, lignes: list[dict]) -> None:
    """Ajoute des demandes au CSV du jour.

    Le fichier est créé avec son en-tête s'il n'existe pas encore.

    :param chemin_csv: Chemin du CSV du jour.
    :param lignes: Lignes produites par :func:`demande_vers_ligne`.
    """
    nouveau_fichier = not os.path.exists(chemin_csv)
    with open(chemin_csv, "a", newline="", encoding="utf-8") as fichier:
        ecrivain = csv.DictWriter(fichier, fieldnames=COLONNES_CSV, delimiter=";")
        if nouveau_fichier:
            ecrivain.writeheader()
        ecrivain.writerows(lignes)


def traiter_datagramme(data: bytes, adresse: tuple, maintenant: datetime.datetime, contexte: dict) -> int:
    """Archive, décode et structure un datagramme de l'ERP.

    Applique les règles R-COL-01 et R-ROB-04 : le message brut est écrit
    (:func:`ecrire_brut`) avant d'être décodé et avant toute lecture du CSV du jour ; une demande déjà enregistrée le même jour réel n'est
    pas réécrite. Change de fichiers quand le jour réel change.

    :param data: Contenu du datagramme.
    :param adresse: Couple (IP, port) de l'émetteur.
    :param maintenant: Heure réelle de réception.
    :param contexte: ``{"repertoire", "jour", "chemin_jsonl", "chemin_csv", "ids", "nb"}``, modifié sur place
        (``ids`` à ``None`` : identifiants du CSV du jour à relire).
    :return: Nombre de nouvelles demandes écrites dans le CSV.
    """
    h_reception = maintenant.strftime("%Y-%m-%d %H:%M:%S")
    # Changement de jour réel : on passe à de nouveaux fichiers.
    if maintenant.date() != contexte.get("jour"):
        chemin_jsonl, chemin_csv = chemins_du_jour(contexte["repertoire"], maintenant.date())
        contexte.update({"jour": maintenant.date(), "chemin_jsonl": chemin_jsonl, "chemin_csv": chemin_csv, "ids": None})

    texte = data.decode("utf-8", errors="replace")
    ecrire_brut(contexte["chemin_jsonl"], h_reception, adresse, texte)

    # Après l'écriture du brut : un CSV du jour abîmé ne doit pas empêcher d'archiver le message (R-COL-01)
    if contexte["ids"] is None:
        try:
            contexte["ids"] = charger_ids_existants(contexte["chemin_csv"])
        except (OSError, ValueError, KeyError, csv.Error) as erreur:
            JOURNAL.warning("CSV du jour illisible (%r) : doublons possibles avec un lancement précédent", erreur)
            contexte["ids"] = set()

    try:
        message = decoder_message(texte)
    except ValueError as erreur:
        JOURNAL.warning("message de %s ignoré (%s), conservé dans %s", adresse[0], erreur,
                        os.path.basename(contexte["chemin_jsonl"]))
        contexte["illisibles"] = contexte.get("illisibles", 0) + 1
        return 0

    # Une demande déjà vue n'est pas réécrite.
    lignes = []
    for id_demande, demande in message.items():
        if id_demande in contexte["ids"] or not isinstance(demande, dict):
            continue
        lignes.append(demande_vers_ligne(str(id_demande), demande, h_reception))
    if lignes:
        ecrire_demandes(contexte["chemin_csv"], lignes)
        # Ajoutés seulement une fois écrits : après une erreur d'écriture, un renvoi éventuel serait réécrit
        contexte["ids"].update(ligne["ID_DEMANDE"] for ligne in lignes)
        contexte["nb"] = contexte.get("nb", 0) + len(lignes)
    JOURNAL.info("%d demande(s) reçue(s), %d nouvelle(s) - total session : %d", len(message), len(lignes),
                 contexte.get("nb", 0))
    if JOURNAL.isEnabledFor(logging.DEBUG):
        JOURNAL.debug("message de %s:%s, %d octets, demandes %s", adresse[0], adresse[1], len(data),
                      ", ".join(ligne["ID_DEMANDE"] for ligne in lignes) or "-")
    return len(lignes)


def ecrire_sante(contexte: dict, messages: dict, statut: str, dossier_sante: str) -> None:
    """Écrit ``sante_collecteur.json`` (règle R-ROB-06) ; ne lève jamais d'erreur.

    :param contexte: Contexte de :func:`traiter_datagramme`.
    :param messages: Erreurs signalées (:func:`robustesse.signaler`).
    :param statut: ``en marche`` ou ``arrêté``.
    :param dossier_sante: Dossier du fichier de santé ; ``None`` pour ne rien écrire (tests).
    """
    if dossier_sante is None:
        return
    journalisation.ecrire_sante("collecteur", {
        "statut": statut, "debut": contexte.get("debut"), "dernier_message": contexte.get("dernier_message"),
        "messages_recus": contexte.get("messages", 0), "demandes_nouvelles": contexte.get("nb", 0),
        "messages_illisibles": contexte.get("illisibles", 0), "incidents": messages.get("nb", 0),
        "fichier_csv": contexte.get("chemin_csv"), "debug": journalisation.CONFIG["debug"]}, dossier_sante)


def collecter(port: int, repertoire: str, dossier_sante: str = None) -> None:
    """Reçoit, archive puis structure chaque message, jusqu'à ``Ctrl+C`` ou SIGTERM.

    Applique la règle R-ROB-04 : une erreur sur un message (écriture
    impossible, CSV du jour illisible…) ou sur la réception est signalée et
    la collecte continue ; seul un arrêt demandé l'interrompt, car l'ERP ne
    renvoie pas les messages perdus. Applique la règle R-ROB-06 : la santé est
    réécrite même quand l'ERP se tait (attente de réception bornée).

    :param port: Port UDP d'écoute.
    :param repertoire: Répertoire de sortie (créé s'il n'existe pas).
    :param dossier_sante: Dossier de ``sante_collecteur.json`` (``None`` : pas de fichier de santé).
    """
    os.makedirs(repertoire, exist_ok=True)
    clientUDP = creer_client_udp(port)
    contexte = {"repertoire": repertoire, "jour": None, "ids": set(), "nb": 0, "messages": 0,
                "debut": datetime.datetime.now().isoformat(timespec="seconds")}
    messages = {}
    derniere_sante = 0.0

    JOURNAL.info("collecte des demandes de transport sur le port %d -> %s ; 'Ctrl+C' pour quitter", port,
                 os.path.abspath(repertoire))
    try:
        while True:
            if time.monotonic() - derniere_sante >= PERIODE_SANTE_S:
                ecrire_sante(contexte, messages, "en marche", dossier_sante)
                derniere_sante = time.monotonic()
            try:
                data, adresse = clientUDP.recvfrom(TAILLE_MAX_DATAGRAMME)
            except socket.timeout:  # aucun message pendant ATTENTE_RECEPTION_S : on met la santé à jour
                continue
            except OSError as erreur:  # R-ROB-04 : erreur de socket passagère
                robustesse.signaler(messages, "reception", datetime.datetime.now(),
                                    "réception en erreur (%s) : la collecte continue" % erreur, logging.ERROR, "collecteur")
                time.sleep(1)
                continue
            maintenant = datetime.datetime.now()
            contexte["messages"] += 1
            contexte["dernier_message"] = maintenant.isoformat(timespec="seconds")
            try:
                traiter_datagramme(data, adresse, maintenant, contexte)
            except Exception as erreur:  # R-ROB-04 : la collecte ne s'arrête jamais sur un message
                robustesse.signaler(messages, "message", maintenant, "message de %s en erreur (%r) : la collecte continue"
                                    % (adresse[0], erreur), logging.ERROR, "collecteur")
                JOURNAL.debug("trace du message en erreur", exc_info=True)
    finally:
        ecrire_sante(contexte, messages, "arrêté", dossier_sante)


if __name__ == "__main__":
    parseur = argparse.ArgumentParser(description="Sauvegarde les demandes de transport de l'ERP (UDP) en JSONL et CSV")
    parseur.add_argument("--port", type=int, default=PORT_ERP, help="port UDP d'écoute (défaut : %d)" % PORT_ERP)
    parseur.add_argument("--sortie", default=REPERTOIRE_SORTIE, help="répertoire des fichiers produits")
    parseur.add_argument("--debug", action="store_true", help="mode débogage : détail de chaque message reçu")
    parseur.add_argument("--logs", default=None, help="dossier des journaux (défaut : ../donnees/logs)")
    arguments = parseur.parse_args()
    journalisation.configurer("collecteur", arguments.debug, arguments.logs)
    robustesse.arreter_sur_sigterm()  # R-ROB-03 : « nord.sh arreter --tout » envoie SIGTERM
    try:
        collecter(arguments.port, arguments.sortie, journalisation.REPERTOIRE_RUN)
    except KeyboardInterrupt:
        JOURNAL.info("arrêt de la collecte")
