#!/usr/bin/env python3
"""
GR0UT — Scout de recrutement.

Surveille une liste de clans FR (watchlist.json), détecte les joueurs qui
les quittent et deviennent SANS CLAN, calcule leur WN8 global + vérifie
qu'ils possèdent assez de chars meta, et poste une fiche candidat dans Discord.

Méthode : snapshot quotidien des rosters -> diff -> filtres -> fiche.
La détection démarre au 2e run (il faut deux snapshots pour comparer).
"""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests

APP_ID = os.environ.get("WG_APP_ID", "").strip()
WEBHOOK_URL = os.environ.get("RECRUIT_WEBHOOK_URL", "").strip()
API_BASE = os.environ.get("WG_API_BASE", "https://api.worldoftanks.eu")
PORTAL = os.environ.get("WG_PORTAL", "https://worldoftanks.eu")
# Région tomato.gg pour le lien de profil (EU / NA / ASIA).
TOMATO_REGION = os.environ.get("TOMATO_REGION", "EU")

WATCHLIST_FILE = os.environ.get("WATCHLIST_FILE", "watchlist.json")
ROSTER_FILE = os.environ.get("ROSTER_FILE", "rosters.json")
DRY_RUN = os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes")
# Mode test : pseudo exact d'un joueur dont on poste la fiche telle quelle
# (sans filtres, sans toucher au snapshot des rosters).
TEST_PLAYER = os.environ.get("TEST_PLAYER", "").strip()

# --- Critères de recrutement ------------------------------------------------
MIN_WN8 = int(os.environ.get("MIN_WN8", "1500"))
MIN_TANKS = int(os.environ.get("MIN_TANKS", "3"))
PRIORITY_TANK = 7169  # IS-7
REQUIRED_TANKS = {
    7169: "IS-7", 19009: "EBR 105", 15617: "Obj. 907", 58369: "Obj. 260",
    7281: "Dravec", 5265: "CS-63", 16897: "Obj. 140", 14609: "Leopard 1",
    58641: "VK 72.01 (K)", 9489: "E 100",
}
# --- Clan suggéré -------------------------------------------------------------
# Échelle de la famille, du plus débutant au plus fort : GR0UF < GR0VT < GR0WT < GR0UT.
# Bornes basses incluses : 1600 pile -> GR0WT, 2000 pile -> GR0UT.
CLAN_TIERS = [(2000, "GR0UT"), (1600, "GR0WT"), (1000, "GR0VT")]
CLAN_DEFAULT = "GR0UF"  # sous 1000 de WN8, ou joueur peu actif
# WN8 récent = WN8 des 30 derniers jours, lu sur la page publique wot-life.com
# (tomato.gg n'ouvre pas son API joueur aux clients externes : 403).
WOTLIFE_URL = os.environ.get(
    "WOTLIFE_URL", "https://en.wot-life.com/eu/player/{name}-{account_id}/")
RECENT_DAYS = 30  # fenêtre fournie par wot-life (24 h / 7 j / 30 j)
# Écart constaté entre le WN8 30 j de wot-life et celui de tomato.gg (fenêtres
# de mesure différentes), rappelé en italique sous le clan suggéré.
RECENT_MARGIN_PCT = 5
RECENT_NOTE = (f"*WN8 {RECENT_DAYS} j lu sur wot-life : le WN8 récent de tomato.gg "
               f"n'est pas récupérable par le bot, écart possible d'environ "
               f"{RECENT_MARGIN_PCT} %.*")
# "Pas très actif" = moins de MIN_RECENT_BATTLES batailles sur RECENT_DAYS jours.
MIN_RECENT_BATTLES = int(os.environ.get("MIN_RECENT_BATTLES", "100"))
# Secours si wot-life est indisponible : dernière bataille plus ancienne que ça.
INACTIVE_DAYS = int(os.environ.get("INACTIVE_DAYS", "30"))

# Valeurs attendues WN8 : table de tomato.gg (recalculée en continu), publiée
# seulement dans la page /wnx (données sérialisées dans le HTML). La table XVM
# n'est plus mise à jour depuis 2024 : les chars sortis depuis étaient ignorés
# et le WN8 global ne collait pas à celui affiché par tomato.gg.
WN8_EXP_URL = "https://tomato.gg/wnx/"
# Copie locale (format XVM), utilisée si tomato.gg est indisponible.
WN8_EXP_FILE = os.environ.get("WN8_EXP_FILE", "wn8exp.json")
MIN_TABLE_SIZE = 800  # garde-fou : une table plus petite = extraction ratée
WN8_KEYS = ("expDamage", "expFrag", "expSpot", "expDef", "expWinRate")
_TOMATO_TANK = re.compile(r"\{tank_id:(\d+),[^{}]*\}")
_TOMATO_NUM = re.compile(r"(\w+):(-?\d+(?:\.\d+)?(?:[eE]-?\d+)?)(?=[,}])")

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "gr0ut-recruit-scout/1.0"})
TRANSIENT = {"SOURCE_NOT_AVAILABLE", "REQUEST_LIMIT_EXCEEDED"}


def api_get(path, _retries=3, **params):
    params["application_id"] = APP_ID
    url = f"{API_BASE}/{path.strip('/')}/"
    last = None
    for attempt in range(_retries):
        try:
            r = SESSION.get(url, params=params, timeout=30)
            r.raise_for_status()
            payload = r.json()
            if payload.get("status") == "ok":
                return payload["data"]
            err = payload.get("error") or {}
            last = RuntimeError(f"API error on {path}: {err}")
            if err.get("message") not in TRANSIENT:
                raise last
        except requests.RequestException as exc:
            last = exc
        time.sleep(2 * (attempt + 1))
    raise last


# --- WN8 ---------------------------------------------------------------------

def parse_tomato_wn8(html):
    """Extrait la table WN8 de la page tomato.gg/wnx : [{IDNum, expDamage, ...}]."""
    rows = {}
    for m in _TOMATO_TANK.finditer(html):
        vals = {k: float(v) for k, v in _TOMATO_NUM.findall(m.group(0))}
        if all(vals.get(k, 0) > 0 for k in WN8_KEYS):
            rows[int(m.group(1))] = {"IDNum": int(m.group(1)),
                                     **{k: vals[k] for k in WN8_KEYS}}
    return list(rows.values())


def load_wn8_expected():
    """{tank_id: {expDamage, expDef, expFrag, expSpot, expWinRate}}.

    Depuis tomato.gg ; si indisponible ou illisible, depuis la copie locale.
    """
    try:
        r = SESSION.get(WN8_EXP_URL, timeout=30)
        r.raise_for_status()
        rows = parse_tomato_wn8(r.text)
        if len(rows) < MIN_TABLE_SIZE:
            raise ValueError(f"{len(rows)} chars extraits")
    except (requests.RequestException, ValueError) as exc:
        print(f"  warn: table WN8 tomato.gg indispo ({exc}) ; copie locale {WN8_EXP_FILE}.")
        with open(WN8_EXP_FILE, encoding="utf-8") as fh:
            rows = json.load(fh)["data"]
    return {row["IDNum"]: row for row in rows}


def compute_wn8(tank_rows, exp):
    """WN8 agrégé à partir des stats par char (all)."""
    tot = {"dmg": 0.0, "spot": 0.0, "frag": 0.0, "def": 0.0, "win": 0.0,
           "battles": 0, "exp_dmg": 0.0, "exp_spot": 0.0, "exp_frag": 0.0,
           "exp_def": 0.0, "exp_win": 0.0}
    for t in tank_rows:
        e = exp.get(t["tank_id"])
        a = t.get("all") or {}
        b = a.get("battles") or 0
        if not e or b <= 0:
            continue
        tot["battles"] += b
        tot["dmg"] += a.get("damage_dealt", 0)
        tot["spot"] += a.get("spotted", 0)
        tot["frag"] += a.get("frags", 0)
        tot["def"] += a.get("dropped_capture_points", 0)
        tot["win"] += a.get("wins", 0)
        tot["exp_dmg"] += e["expDamage"] * b
        tot["exp_spot"] += e["expSpot"] * b
        tot["exp_frag"] += e["expFrag"] * b
        tot["exp_def"] += e["expDef"] * b
        tot["exp_win"] += e["expWinRate"] * b
    if tot["battles"] == 0 or tot["exp_dmg"] == 0:
        return 0
    rDAMAGE = tot["dmg"] / tot["exp_dmg"]
    rSPOT = tot["spot"] / tot["exp_spot"]
    rFRAG = tot["frag"] / tot["exp_frag"]
    rDEF = tot["def"] / tot["exp_def"]
    rWIN = tot["win"] * 100 / tot["exp_win"]
    rWINc = max(0, (rWIN - 0.71) / (1 - 0.71))
    rDAMAGEc = max(0, (rDAMAGE - 0.22) / (1 - 0.22))
    rFRAGc = max(0, min(rDAMAGEc + 0.2, (rFRAG - 0.12) / (1 - 0.12)))
    rSPOTc = max(0, min(rDAMAGEc + 0.1, (rSPOT - 0.38) / (1 - 0.38)))
    rDEFc = max(0, min(rDAMAGEc + 0.1, (rDEF - 0.10) / (1 - 0.10)))
    wn8 = (980 * rDAMAGEc + 210 * rDAMAGEc * rFRAGc + 155 * rFRAGc * rSPOTc
           + 75 * rDEFc * rFRAGc + 145 * min(1.8, rWINc))
    return round(wn8)


# --- Rosters -----------------------------------------------------------------

def load_watchlist():
    with open(WATCHLIST_FILE, encoding="utf-8") as fh:
        return json.load(fh)


def fetch_rosters(clan_ids):
    """{clan_id(str): set(account_ids)} pour tous les clans (lots de 100)."""
    rosters = {}
    for i in range(0, len(clan_ids), 100):
        chunk = clan_ids[i:i + 100]
        data = api_get("wgn/clans/info", clan_id=",".join(map(str, chunk)),
                       game="wot", fields="members.account_id")
        for cid, c in (data or {}).items():
            members = (c or {}).get("members") or []
            rosters[str(cid)] = [m["account_id"] for m in members]
    return rosters


def load_snapshot():
    try:
        with open(ROSTER_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_snapshot(rosters):
    with open(ROSTER_FILE, "w", encoding="utf-8") as fh:
        json.dump(rosters, fh)


# --- Évaluation des candidats ------------------------------------------------

def account_infos(ids):
    """account/info par lots -> {id: {clan_id, nickname, last_battle_time, global_rating}}."""
    out = {}
    ids = list(ids)
    for i in range(0, len(ids), 100):
        chunk = ids[i:i + 100]
        data = api_get("wot/account/info", account_id=",".join(map(str, chunk)),
                       fields="nickname,clan_id,last_battle_time,global_rating")
        out.update({int(k): v for k, v in (data or {}).items() if v})
    return out


def evaluate(account_id, exp):
    """Renvoie une fiche candidat si critères OK, sinon None."""
    data = api_get(
        "wot/tanks/stats", account_id=account_id,
        fields=("tank_id,all.battles,all.damage_dealt,all.frags,all.spotted,"
                "all.dropped_capture_points,all.wins"),
    )
    tanks = (data or {}).get(str(account_id)) or []
    owned = {t["tank_id"] for t in tanks
             if (t.get("all") or {}).get("battles", 0) > 0}
    matched = [REQUIRED_TANKS[t] for t in REQUIRED_TANKS if t in owned]
    if len(matched) < MIN_TANKS:
        return None
    wn8 = compute_wn8(tanks, exp)
    if wn8 < MIN_WN8:
        return None
    return {"wn8": wn8, "tanks": matched, "has_priority": PRIORITY_TANK in owned}


# --- Clan suggéré -------------------------------------------------------------

def is_inactive(last_battle_time, now=None):
    """True si la dernière bataille date de plus de INACTIVE_DAYS jours.

    Date inconnue -> on ne présume pas l'inactivité.
    """
    if not last_battle_time:
        return False
    now = time.time() if now is None else now
    return now - last_battle_time > INACTIVE_DAYS * 86400


def suggest_clan(wn8, inactive=False):
    """Tag du clan suggéré, ou None si le WN8 est inconnu.

    Peu actif -> GR0UF quel que soit le WN8 ; sinon tranche de WN8.
    """
    if inactive:
        return CLAN_DEFAULT
    if wn8 is None:
        return None
    for floor, tag in CLAN_TIERS:
        if wn8 >= floor:
            return tag
    return CLAN_DEFAULT


_WOTLIFE_TABLE = re.compile(r'<table class="stats-table table-md">(.*?)</table>', re.S)
_WOTLIFE_ROW = re.compile(r"<tr><th>([^<]+)</th>(.*?)</tr>", re.S)
_WOTLIFE_CELL = re.compile(r"<td[^>]*>([^<]*)</td>")


def _fr_number(text):
    """'2.926,36' -> 2926.36"""
    return float(text.strip().replace(".", "").replace(",", "."))


def parse_wotlife(html):
    """(batailles, WN8) des 30 derniers jours depuis une page joueur wot-life.

    Tableau "Overall Stats" : colonnes Total / 24 h / 7 j / 30 j. None si illisible.
    """
    m = _WOTLIFE_TABLE.search(html)
    if not m:
        return None
    rows = {th.strip(): _WOTLIFE_CELL.findall(tds)
            for th, tds in _WOTLIFE_ROW.findall(m.group(1))}
    try:
        return (int(_fr_number(rows["Battles"][3])), round(_fr_number(rows["WN8"][3])))
    except (KeyError, IndexError, ValueError):
        return None


def fetch_recent(name, account_id, last_battle_time=None):
    """{"recent_battles", "recent_wn8"} sur 30 jours, ou {} si indisponible.

    Ne lève jamais : la fiche doit partir même si wot-life est en panne.
    """
    try:
        r = SESSION.get(WOTLIFE_URL.format(name=name, account_id=account_id), timeout=30)
        r.raise_for_status()
        parsed = parse_wotlife(r.text)
    except requests.RequestException as exc:
        print(f"  warn: wot-life indispo pour {name} ({exc}).")
        return {}
    if not parsed:
        print(f"  warn: page wot-life illisible pour {name}.")
        return {}
    battles, wn8 = parsed
    # 0 bataille alors que WG voit une bataille récente = joueur pas (encore)
    # suivi par wot-life : donnée inutilisable.
    if battles == 0 and last_battle_time and not is_inactive(last_battle_time):
        return {}
    return {"recent_battles": battles, "recent_wn8": wn8 if battles else None}


def clan_line(cand, info, now=None):
    """Ligne "Clan suggéré" de la fiche.

    Base : WN8 et batailles des 30 derniers jours (wot-life) ; si indisponibles,
    WN8 global et date de dernière bataille, en le disant dans la fiche.
    """
    battles = cand.get("recent_battles")
    recent = cand.get("recent_wn8")
    note = f"\n{RECENT_NOTE}" if recent is not None else ""
    if battles is not None:
        inactive = battles < MIN_RECENT_BATTLES
        if inactive:
            why = f"peu actif : {battles} batailles sur {RECENT_DAYS} j"
            if recent is not None:
                why += f", WN8 {RECENT_DAYS} j {recent}"
        else:
            why = f"WN8 {RECENT_DAYS} j : {recent} sur {battles} batailles"
        wn8 = recent
    else:
        inactive = is_inactive(info.get("last_battle_time"), now)
        wn8 = cand.get("wn8")
        if inactive:
            why = f"peu actif, pas de bataille depuis plus de {INACTIVE_DAYS} j"
        else:
            why = "d'après le WN8 global, WN8 récent indisponible"
    tag = suggest_clan(wn8, inactive)
    if tag is None:
        return "Clan suggéré : indéterminé (WN8 indisponible)"
    return f"Clan suggéré : **{tag}** ({why}){note}"


# --- Discord -----------------------------------------------------------------

def post_candidate(cand, info, former_tag, test=False):
    name = info.get("nickname") or str(cand["account_id"])
    star = "⭐ " if cand["has_priority"] else ""
    profile = f"https://tomato.gg/stats/{name}-{cand['account_id']}/{TOMATO_REGION}"
    tanks = ", ".join(("**IS-7**" if t == "IS-7" else t) for t in cand["tanks"])
    lbt = info.get("last_battle_time")
    seen = f"<t:{lbt}:R>" if lbt else "—"
    embed = {
        "title": f"{'[TEST] ' if test else ''}{star}🎯 Recrue potentielle : {name}",
        "url": profile,
        "description": (
            f"**WN8 global : {cand['wn8']}** · Cote perso : {info.get('global_rating', '?')}\n"
            f"A quitté **{former_tag}** · dernière bataille {seen}\n"
            f"Chars meta ({len(cand['tanks'])}) : {tanks}"
            f"\n{clan_line(cand, info)}"
            + ("\n\n⭐ **Possède l'IS-7 (priorité)**" if cand["has_priority"] else "")
        ),
        "color": 0x1ABC9C if cand["has_priority"] else 0x95A5A6,
        "footer": {"text": "GR0UT • Scout recrutement"},
    }
    body = {"embeds": [embed]}
    if DRY_RUN or not WEBHOOK_URL:
        print("[DRY-RUN]", json.dumps(body, ensure_ascii=False))
        return
    SESSION.post(WEBHOOK_URL, json=body, timeout=20).raise_for_status()


# --- Entrée ------------------------------------------------------------------

def run_test(nickname):
    """Poste la fiche d'un joueur donné, marquée [TEST], sans appliquer les filtres."""
    found = api_get("wot/account/list", search=nickname, type="exact")
    if not found:
        sys.exit(f"Joueur introuvable : {nickname}")
    aid = found[0]["account_id"]
    info = account_infos([aid])[aid]
    data = api_get(
        "wot/tanks/stats", account_id=aid,
        fields=("tank_id,all.battles,all.damage_dealt,all.frags,all.spotted,"
                "all.dropped_capture_points,all.wins"),
    )
    tanks = (data or {}).get(str(aid)) or []
    owned = {t["tank_id"] for t in tanks
             if (t.get("all") or {}).get("battles", 0) > 0}
    cand = {"account_id": aid, "wn8": compute_wn8(tanks, load_wn8_expected()),
            "tanks": [REQUIRED_TANKS[t] for t in REQUIRED_TANKS if t in owned],
            "has_priority": PRIORITY_TANK in owned}
    cand.update(fetch_recent(info.get("nickname") or aid, aid,
                             info.get("last_battle_time")))
    post_candidate(cand, info, "TEST", test=True)
    print(f"Fiche de test postée pour {nickname}.")


def main():
    if not APP_ID:
        sys.exit("WG_APP_ID manquant.")
    if TEST_PLAYER:
        run_test(TEST_PLAYER)
        return

    watch = load_watchlist()
    tag_by_id = {str(c["clan_id"]): c["tag"] for c in watch}
    clan_ids = [c["clan_id"] for c in watch]

    try:
        current = fetch_rosters(clan_ids)
    except RuntimeError as exc:
        print(f"[warn] API indisponible, run ignoré : {exc}")
        return

    prev = load_snapshot()
    save_snapshot(current)

    if not prev:
        print("Snapshot initial des rosters enregistré. Détection dès le prochain run.")
        return

    # Départs = présents avant, absents maintenant (par clan).
    leavers = {}
    for cid, members in prev.items():
        gone = set(members) - set(current.get(cid, []))
        for aid in gone:
            leavers.setdefault(aid, cid)  # 1er clan quitté qui compte
    print(f"{len(leavers)} départ(s) détecté(s) sur {len(watch)} clans.")
    if not leavers:
        return

    # On ne garde que ceux désormais SANS clan.
    infos = account_infos(leavers.keys())
    clanless = {aid: infos[aid] for aid in leavers
                if aid in infos and not infos[aid].get("clan_id")}
    print(f"{len(clanless)} désormais sans clan.")

    exp = load_wn8_expected()
    posted = 0
    for aid, info in clanless.items():
        try:
            cand = evaluate(aid, exp)
        except RuntimeError:
            continue
        if not cand:
            continue
        cand["account_id"] = aid
        cand.update(fetch_recent(info.get("nickname") or aid, aid,
                                 info.get("last_battle_time")))
        post_candidate(cand, info, tag_by_id.get(leavers[aid], "?"))
        posted += 1
    print(f"{posted} fiche(s) candidat postée(s).")


if __name__ == "__main__":
    main()
