"""Lecture en direct de nos tables de la base, pour l'onglet « Tables » du tableau de bord.

Lit seulement (session PostgreSQL en lecture seule, ``SELECT`` uniquement) :

- nos tables ``LOG_NORTH_CAMION``, ``LOG_NORTH_TRAJET``, ``LOG_NORTH_ARCHIVAGE_COMMANDE``
  (écrites par :mod:`archivage`) ;
- nos lignes des tables du Contrôle ``TRACABILITE_COMMANDE`` et
  ``TRACABILITE_TRAJET`` (``ID_ENTRE`` = ``N1``, ``N2``…, écrites par
  :mod:`tracabilite_controle`) ; les lignes des autres groupes ne sont jamais lues.

Le serveur du tableau de bord ne traite qu'une requête à la fois : une base
lente ou injoignable ne doit pas le bloquer. Applique donc la règle R-ROB-02
avec des délais plus courts que le moteur (:data:`DELAI_CONNEXION_S`,
:data:`DELAI_REQUETE_MS`) et un budget total par lecture (:data:`BUDGET_S`) :
une lecture qui le dépasse s'arrête, comme un échec, et le dernier résultat
lu est resservi (marqué ``perime``). Le résultat est gardé :data:`CACHE_S`
secondes ; après un échec ou une lecture trop lente, plus d'essai pendant
:data:`PAUSE_APRES_ECHEC_S` secondes. Applique R-ROB-06 : santé du lien
(:func:`robustesse.noter_echec_bdd`) et journal SQL (:func:`journalisation.evenement_sql`).
"""

import datetime
import decimal
import json
import logging
import time

import archivage
import hypotheses
import journalisation
import referentiels
import robustesse
import tracabilite_controle

JOURNAL = journalisation.journal("tableau")

#: Durée (secondes réelles) pendant laquelle une lecture est resservie sans interroger la base.
CACHE_S = 5

#: Après un échec, durée (secondes réelles) sans nouvel essai : le serveur reste réactif si la base ne répond pas.
PAUSE_APRES_ECHEC_S = 30

#: Délai de connexion (secondes réelles) de ce lien, plus court que celui du moteur (R-ROB-02).
DELAI_CONNEXION_S = 3

#: Délai d'une requête (millisecondes) de ce lien : ``statement_timeout`` de la session.
DELAI_REQUETE_MS = 2000

#: Budget total (secondes réelles) d'une lecture : au-delà, les requêtes restantes ne partent pas.
BUDGET_S = 3.0

#: Nombre de lignes renvoyées au plus par table.
LIGNES_MAX = 200

#: Expression SQL du numéro de nos ``ID_ENTRE`` (``N12`` → 12, alias ``c``), pour trier les commandes du Contrôle.
_NUMERO = 'CAST(substring(c."ID_ENTRE" from %d) AS INTEGER)' % (len(hypotheses.PREFIXE_ENTREPRISE) + 1)

#: Tables lisibles : nom → colonnes, ``FROM`` (alias ``t``), filtre ``WHERE``, tri, colonne de regroupement.
#: Liste fermée : le nom de table reçu dans l'URL n'entre jamais tel quel dans le SQL.
TABLES = {
    "LOG_NORTH_ARCHIVAGE_COMMANDE": {
        "colonnes": archivage.COLONNES["LOG_NORTH_ARCHIVAGE_COMMANDE"],
        "depuis": '"LOG_NORTH_ARCHIVAGE_COMMANDE" t', "filtre": "", "tri": 't."H_DEP" DESC NULLS LAST',
        "groupe": "STATUT", "libelle": "nos commandes (archivage)"},
    "LOG_NORTH_TRAJET": {
        "colonnes": archivage.COLONNES["LOG_NORTH_TRAJET"],
        "depuis": '"LOG_NORTH_TRAJET" t', "filtre": "", "tri": 't."ID_TRAJET" DESC',
        "groupe": "STATUT", "libelle": "nos tournées (archivage)"},
    "LOG_NORTH_CAMION": {
        "colonnes": archivage.COLONNES["LOG_NORTH_CAMION"],
        "depuis": '"LOG_NORTH_CAMION" t', "filtre": "", "tri": 't."IMMAT_CAMI"',
        "groupe": "DISPO", "libelle": "notre flotte (archivage)"},
    "TRACABILITE_COMMANDE": {
        "colonnes": tracabilite_controle.COLONNES[tracabilite_controle.TABLE_COMMANDE],
        "depuis": '"TRACABILITE_COMMANDE" t CROSS JOIN LATERAL (SELECT t."ID_ENTRE") c',
        "filtre": 'c."ID_ENTRE" ~ %(motif)s', "tri": _NUMERO + " DESC",
        "groupe": "STATUT", "libelle": "nos lignes de la table du Contrôle"},
    "TRACABILITE_TRAJET": {
        "colonnes": tracabilite_controle.COLONNES[tracabilite_controle.TABLE_TRAJET],
        "depuis": '"TRACABILITE_TRAJET" t JOIN "TRACABILITE_COMMANDE" c ON c."ID_COMMANDE" = t."ID_COMMANDE"',
        "filtre": 'c."ID_ENTRE" ~ %(motif)s', "tri": _NUMERO + " DESC",
        "groupe": None, "libelle": "nos trajets dans la table du Contrôle"},
}


def nouveau_lien(actif: bool = True) -> dict:
    """État du lien de lecture : connexion, cache, santé.

    :param actif: ``False`` si l'onglet est désactivé (``--sans-tables``).
    :return: ``{"connexion", "cache", "pause_jusqu_a", "sante", "messages", "actif"}``.
    """
    return {"connexion": None, "cache": {}, "pause_jusqu_a": 0.0, "sante": robustesse.nouvel_etat_bdd(actif=actif),
            "messages": {}, "actif": actif}


def _connecter(lien: dict, connecteur=None) -> object:
    """Ouvre (ou réutilise) la connexion, en lecture seule et en autocommit.

    :param lien: Lien (:func:`nouveau_lien`).
    :param connecteur: Fonction ``connect(**parametres)`` (tests) ; défaut ``psycopg2.connect``.
    :type connecteur: callable
    :return: Connexion.
    """
    if lien["connexion"] is None:
        if connecteur is None:
            import psycopg2  # disponible sur la VM uniquement
            connecteur = psycopg2.connect
        parametres = dict(referentiels.BDD, connect_timeout=DELAI_CONNEXION_S,
                          options="-c statement_timeout=%d" % DELAI_REQUETE_MS)
        connexion = connecteur(**parametres)
        connexion.set_session(readonly=True, autocommit=True)  # aucune écriture possible par ce lien
        lien["connexion"] = connexion
    return lien["connexion"]


def _texte(valeur: object) -> object:
    """Rend une valeur de la base sérialisable en JSON.

    :param valeur: Valeur lue (date, décimal, texte, nombre, dict…).
    :return: Valeur JSON.
    """
    if isinstance(valeur, (datetime.datetime, datetime.date)):
        return valeur.strftime("%Y-%m-%d %H:%M:%S") if isinstance(valeur, datetime.datetime) else valeur.isoformat()
    if isinstance(valeur, decimal.Decimal):
        return float(valeur)
    if valeur is None or isinstance(valeur, (str, int, float, bool)):
        return valeur
    if isinstance(valeur, (dict, list)):
        return json.dumps(valeur, ensure_ascii=False)  # colonne json (SPEC) : texte JSON, pas la syntaxe Python
    return str(valeur)


#: Tables de commandes : leurs lignes se comptent contre les demandes décidées du journal du moteur.
TABLES_COMMANDES = ("TRACABILITE_COMMANDE", "LOG_NORTH_ARCHIVAGE_COMMANDE")


def _requetes(nom: str, n: int, avec_journal: bool = False) -> list:
    """Construit les requêtes de lecture d'une table de :data:`TABLES`, dans l'ordre d'exécution.

    :param nom: Nom de table (clé de :data:`TABLES`).
    :param n: Nombre de lignes voulu.
    :param avec_journal: Ajouter le comptage des lignes dont ``ID_COMMANDE`` est dans la liste
        ``%(ids)s`` (commandes décidées du lancement en cours, tables de :data:`TABLES_COMMANDES`).
    :return: Liste de ``(clé, texte SQL)`` ; clés ``lignes``, ``total``, puis ``groupes`` et ``du_journal`` si utiles.
    """
    table = TABLES[nom]
    ou = " WHERE " + table["filtre"] if table["filtre"] else ""
    colonnes = ", ".join('t."%s"' % c for c in table["colonnes"])
    requetes = [("lignes", "SELECT %s FROM %s%s ORDER BY %s LIMIT %d" % (colonnes, table["depuis"], ou, table["tri"], n)),
                ("total", "SELECT COUNT(*) FROM %s%s" % (table["depuis"], ou))]
    if table["groupe"]:
        requetes.append(("groupes", 'SELECT t."%s", COUNT(*) FROM %s%s GROUP BY 1 ORDER BY 1'
                         % (table["groupe"], table["depuis"], ou)))
    if avec_journal and nom in TABLES_COMMANDES:
        condition = 't."ID_COMMANDE" = ANY(%(ids)s)'
        requetes.append(("du_journal", "SELECT COUNT(*) FROM %s WHERE %s" % (
            table["depuis"], condition + (" AND " + table["filtre"] if table["filtre"] else ""))))
    return requetes


def _abandonner(lien: dict, nom: str, instant: float, maintenant: datetime.datetime, erreur: Exception) -> None:
    """Ferme la connexion après un échec ou une lecture trop lente et met le lien en pause.

    Applique R-ROB-06 : santé du lien, message ``ERROR`` limité en fréquence, journal SQL.

    :param lien: Lien (:func:`nouveau_lien`).
    :param nom: Table lue.
    :param instant: Début de la lecture (``time.monotonic``).
    :param maintenant: Heure réelle courante.
    :param erreur: Erreur rencontrée (ou :class:`TimeoutError` du budget dépassé).
    """
    lien["pause_jusqu_a"] = instant + PAUSE_APRES_ECHEC_S
    try:
        if lien["connexion"] is not None:
            lien["connexion"].close()
    except Exception as fermeture:  # connexion déjà rompue
        JOURNAL.debug("fermeture impossible : %r", fermeture)
    lien["connexion"] = None
    robustesse.noter_echec_bdd(lien["sante"], maintenant, erreur)
    robustesse.signaler(lien["messages"], "tables", maintenant, "lecture de %s en échec (%r) : nouvel essai dans %d s"
                        % (nom, erreur, PAUSE_APRES_ECHEC_S), niveau=logging.ERROR, module="tableau")
    journalisation.evenement_sql("LECTURE", nom, 0, journalisation.duree_ms(instant), erreur)


def _ancienne_reponse(lien: dict, nom: str, n: int, reponse: dict) -> dict:
    """Resservit la dernière lecture réussie de la table, marquée périmée, ou rend la réponse d'erreur.

    :param lien: Lien (:func:`nouveau_lien`).
    :param nom: Table demandée.
    :param n: Nombre de lignes demandé.
    :param reponse: Réponse d'erreur (``erreur`` renseignée).
    :return: Ancienne réponse avec ``perime`` = ``True`` et ``erreur``, sinon ``reponse``.
    """
    deja = lien["cache"].get((nom, n))
    if deja is None:
        return reponse
    return dict(deja[1], cache=True, perime=True, erreur=reponse["erreur"])


def lire_table(lien: dict, nom: str, n: int = 50, connecteur=None, ids: list = None) -> dict:
    """Lit les dernières lignes d'une de nos tables, sans jamais lever d'erreur ni bloquer longtemps.

    Applique les règles R-ROB-02 et R-ROB-06 (voir le module). Si ``ids``
    est donné (tables de :data:`TABLES_COMMANDES`), compte aussi les lignes de
    ces commandes : la comparaison avec le journal du moteur porte alors sur
    le seul lancement en cours, pas sur les lignes laissées par les précédents.

    :param lien: Lien (:func:`nouveau_lien`).
    :param nom: Table demandée ; refusée si elle n'est pas dans :data:`TABLES`.
    :param n: Nombre de lignes (borné à :data:`LIGNES_MAX`).
    :param connecteur: Fonction de connexion (tests).
    :type connecteur: callable
    :param ids: ``ID_COMMANDE`` des commandes décidées du lancement en cours, ou ``None``.
    :return: ``{"table", "ok", "colonnes", "lignes", "total", "groupes", "du_journal", "lu_a", "erreur",
        "cache", "perime"}`` (``du_journal`` : lignes trouvées parmi ``ids``, ``None`` sans ``ids``).
    """
    reponse = {"table": nom, "ok": False, "colonnes": [], "lignes": [], "total": None, "groupes": {},
               "du_journal": None, "lu_a": None, "erreur": None, "cache": False, "perime": False}
    if nom not in TABLES:
        reponse["erreur"] = "table inconnue (tables lisibles : %s)" % ", ".join(sorted(TABLES))
        return reponse
    if not lien["actif"]:
        reponse["erreur"] = "onglet désactivé (--sans-tables)"
        return reponse
    n = max(1, min(LIGNES_MAX, int(n)))
    instant = time.monotonic()
    deja = lien["cache"].get((nom, n))
    if deja is not None and instant - deja[0] < CACHE_S:
        return dict(deja[1], cache=True)
    if instant < lien["pause_jusqu_a"]:
        reponse["erreur"] = "base en échec ou lente, nouvel essai dans %d s : %s" % (
            lien["pause_jusqu_a"] - instant, lien["sante"].get("derniere_erreur"))
        return _ancienne_reponse(lien, nom, n, reponse)
    maintenant = datetime.datetime.now()
    parametres = {"motif": hypotheses.MOTIF_ID_ENTRE, "ids": list(ids or [])}
    resultats = {}
    try:
        curseur = _connecter(lien, connecteur).cursor()
        for cle, sql in _requetes(nom, n, ids is not None):
            if time.monotonic() - instant > BUDGET_S:  # base lente : ne pas bloquer le serveur plus longtemps
                raise TimeoutError("lecture de plus de %.0f s, requêtes restantes abandonnées" % BUDGET_S)
            curseur.execute(sql, parametres)
            resultats[cle] = curseur.fetchall() if cle in ("lignes", "groupes") else curseur.fetchone()[0]
        curseur.close()
    except Exception as erreur:  # R-ROB-02 : base lente ou injoignable, psycopg2 absent… le serveur continue
        _abandonner(lien, nom, instant, maintenant, erreur)
        reponse["erreur"] = "%s : %s" % (type(erreur).__name__, erreur)
        return _ancienne_reponse(lien, nom, n, reponse)
    lignes = [[_texte(v) for v in ligne] for ligne in resultats["lignes"]]
    robustesse.noter_succes_bdd(lien["sante"], maintenant, nom="lecture des tables")
    journalisation.evenement_sql("LECTURE", nom, len(lignes), journalisation.duree_ms(instant))
    reponse.update({"ok": True, "colonnes": TABLES[nom]["colonnes"], "lignes": lignes, "total": resultats["total"],
                    "groupes": {str(cle): nombre for cle, nombre in resultats.get("groupes", [])},
                    "du_journal": resultats.get("du_journal"), "lu_a": maintenant.strftime("%Y-%m-%d %H:%M:%S")})
    lien["cache"][(nom, n)] = (instant, reponse)
    return reponse


def liste_tables() -> list:
    """Tables lisibles, pour le menu de l'onglet.

    :return: Liste de ``{"nom", "libelle"}``.
    """
    return [{"nom": nom, "libelle": table["libelle"]} for nom, table in TABLES.items()]
