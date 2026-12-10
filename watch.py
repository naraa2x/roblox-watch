"""Roblox watch : poste sur Discord quand un gros jeu est supprime/restreint
et quand un nouveau jeu perce dans les tendances.

Aucune dependance : Python 3.9+ suffit.
Variables d'environnement :
  DISCORD_WEBHOOK_URL  l'URL du webhook Discord (sans elle, rien n'est envoye,
                       les messages sont juste affiches : pratique pour tester)
"""
import json
import os
import sys
import time
import uuid
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
CONFIG = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
STATE_PATH = Path(os.environ.get("STATE_PATH", HERE / "state.json"))
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
UA = "roblox-watch/1.0"

RED, GREEN, BLUE, GREY = 0xED4245, 0x57F287, 0x5865F2, 0x99AAB5


def http(url, payload=None, tries=4):
    """GET (ou POST si payload) qui renvoie le JSON decode, avec reessais."""
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if data:
        headers["Content-Type"] = "application/json"
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                wait = float(e.headers.get("Retry-After") or 0) or 10 * (attempt + 1)
                time.sleep(min(wait, 40))
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"echec apres {tries} essais : {url.split('?')[0]}")


def chunks(items, size):
    items = list(items)
    for i in range(0, len(items), size):
        yield items[i:i + size]


# ---------------------------------------------------------------- Roblox

def fetch_charts():
    """Jeux actuellement dans les classements choisis : {universeId: infos}."""
    wanted = set(CONFIG["sorts"])
    found, token, session = {}, "", str(uuid.uuid4())
    for _ in range(6):  # quelques pages suffisent pour trouver tous les classements
        url = f"https://apis.roblox.com/explore-api/v1/get-sorts?sessionId={session}"
        if token:
            url += f"&sortsPageToken={token}"
        page = http(url)
        for sort in page.get("sorts", []):
            if sort.get("sortId") not in wanted:
                continue
            wanted.discard(sort["sortId"])
            for g in sort.get("games") or []:
                uid = str(g["universeId"])
                found.setdefault(uid, {
                    "name": g.get("name", "?"),
                    "place": g.get("rootPlaceId"),
                    "ccu": g.get("playerCount", 0),
                    "up": g.get("totalUpVotes", 0),
                    "sort": sort.get("sortDisplayName") or sort["sortId"],
                })
        token = page.get("nextSortsPageToken")
        if not wanted or not token:
            break
    return found


def fetch_details(universe_ids):
    """Details des jeux encore visibles. Un id absent du resultat = supprime/restreint."""
    alive = {}
    for batch in chunks(universe_ids, 50):
        res = http("https://games.roblox.com/v1/games?universeIds=" + ",".join(batch))
        for g in res.get("data", []):
            if g.get("id"):
                alive[str(g["id"])] = g
        time.sleep(1)  # on reste doux avec la limite de requetes de Roblox
    return alive


def fetch_icons(universe_ids):
    icons = {}
    for batch in chunks(universe_ids, 50):
        try:
            res = http("https://thumbnails.roblox.com/v1/games/icons?universeIds="
                       + ",".join(batch) + "&size=150x150&format=Png&isCircular=false")
        except Exception:
            continue
        for t in res.get("data", []):
            if t.get("imageUrl"):
                icons[str(t["targetId"])] = t["imageUrl"]
    return icons


def fetch_votes(universe_ids):
    votes = {}
    for batch in chunks(universe_ids, 50):
        try:
            res = http("https://games.roblox.com/v1/games/votes?universeIds=" + ",".join(batch))
        except Exception:
            continue
        for v in res.get("data", []):
            votes[str(v["id"])] = v.get("upVotes", 0)
    return votes


def fetch_group_games(group_id):
    res = http(f"https://games.roblox.com/v2/groups/{group_id}/gamesV2"
               "?accessFilter=2&limit=50&sortOrder=Desc")
    return res.get("data", [])


# ---------------------------------------------------------------- Discord

def send(embeds):
    for batch in chunks(embeds, 10):
        if not WEBHOOK:
            for e in batch:
                fields = " | ".join(f"{f['name']}: {f['value']}" for f in e.get("fields", []))
                print(f"[TEST] {e['title']} - {e.get('description', '')} [{fields}]")
            continue
        http(WEBHOOK, {"username": "Roblox Watch", "embeds": batch})
        time.sleep(1)


def n(x):
    return f"{int(x):,}".replace(",", " ")


def game_embed(title, color, uid, game, icons, extra_fields=(), text=""):
    link = f"https://www.roblox.com/games/{game.get('place')}"
    embed = {
        "title": title,
        "description": f"**[{game['name']}]({link})** {text}".strip(),
        "color": color,
        "fields": [{"name": k, "value": str(v), "inline": True} for k, v in extra_fields],
        "footer": {"text": "Roblox Watch"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if icons.get(uid):
        embed["thumbnail"] = {"url": icons[uid]}
    return embed


# ---------------------------------------------------------------- logique

def age_days(created_iso):
    try:
        created = datetime.fromisoformat(created_iso.replace("Z", "+00:00")[:19] + "+00:00")
    except ValueError:
        return 10 ** 6
    return (datetime.now(timezone.utc) - created).days


def main():
    first_run = not STATE_PATH.exists()
    state = {"games": {}, "studios": {}}
    if not first_run:
        state.update(json.loads(STATE_PATH.read_text(encoding="utf-8")))
    games = state["games"]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    watch_min = CONFIG["delete_watch_min_ccu"]
    new_min = CONFIG["new_game_min_ccu"]
    new_age = CONFIG["new_game_max_age_days"]

    # 1. classements -> on met a jour la liste des jeux suivis
    charts = fetch_charts()
    if not charts:
        raise RuntimeError("aucun classement recu de Roblox")
    for uid, c in charts.items():
        g = games.setdefault(uid, {"peak": 0, "first": today})
        g.update(name=c["name"], place=c["place"], seen=today, sort=c["sort"])
        g["up"] = max(g.get("up", 0), c["up"])
        g["peak"] = max(g["peak"], c["ccu"])

    # 2. details de tous les jeux suivis (sert aux suppressions et aux nouveautes)
    alive = fetch_details(games.keys())
    for uid, d in alive.items():
        g = games[uid]
        g["peak"] = max(g["peak"], d.get("playing", 0))
        g["creator"] = (d.get("creator") or {}).get("name", "?")
        g["created"] = d.get("created", "")

    deleted, restored, fresh = [], [], []

    # 3. suppressions : jeu suivi, assez gros, qui n'est plus renvoye par Roblox
    # (les nouveaux disparus sont re-verifies une 2e fois avant d'alerter)
    missing = {u for u in games if u not in alive}
    recheck = [u for u in missing if not games[u].get("deleted")]
    confirmed_missing = missing - set(fetch_details(recheck)) if recheck else missing
    for uid, g in games.items():
        if uid in confirmed_missing:
            if not g.get("deleted"):
                g["deleted"] = today
                if g["peak"] >= watch_min and not first_run:
                    deleted.append(uid)
        elif uid in alive and g.pop("deleted", None):
            if g["peak"] >= watch_min:
                restored.append(uid)

    # 4. nouveautes : jeu recent qui passe le seuil de joueurs
    for uid, d in alive.items():
        g = games[uid]
        if g.get("announced"):
            continue
        if d.get("playing", 0) >= new_min and age_days(g.get("created", "")) <= new_age:
            g["announced"] = True
            if not first_run:
                fresh.append(uid)

    # 5. studios suivis (optionnel) : tout nouveau jeu public d'un groupe
    studio_news = []
    for gid in CONFIG.get("studio_group_ids", []):
        gid = str(gid)
        try:
            listing = fetch_group_games(gid)
        except Exception as e:
            print(f"studio {gid} ignore : {e}", file=sys.stderr)
            continue
        known = state["studios"].get(gid)
        ids = [str(x["id"]) for x in listing]
        if known is not None:
            for x in listing:
                if str(x["id"]) not in known:
                    studio_news.append(x)
        state["studios"][gid] = sorted(set(ids) | set(known or []))

    # 6. envoi
    need_icons = deleted + restored + fresh + [str(x["id"]) for x in studio_news]
    icons = fetch_icons(need_icons) if need_icons else {}
    votes = fetch_votes(deleted) if deleted else {}
    embeds = []
    for uid in deleted:
        g = games[uid]
        embeds.append(game_embed("Jeu supprimé", RED, uid, g, icons, [
            ("Place ID", f"`{g.get('place')}`"),
            ("Upvotes", f"`{n(votes.get(uid) or g.get('up', 0))}`"),
            ("Pic de joueurs vu", f"`{n(g['peak'])}`"),
            ("Créateur", g.get("creator", "?")),
        ], "a été détecté comme supprimé ou restreint."))
    for uid in restored:
        g = games[uid]
        embeds.append(game_embed("Jeu de retour", GREEN, uid, g, icons, [
            ("Place ID", f"`{g.get('place')}`"),
            ("Joueurs", f"`{n(alive[uid].get('playing', 0))}`"),
        ], "est de nouveau en ligne."))
    for uid in fresh:
        g, d = games[uid], alive[uid]
        embeds.append(game_embed("Nouveau jeu qui perce", BLUE, uid, g, icons, [
            ("Joueurs", f"`{n(d.get('playing', 0))}`"),
            ("Créateur", g.get("creator", "?")),
            ("Sorti il y a", f"{age_days(g.get('created', ''))} j"),
            ("Classement", g.get("sort", "?")),
        ]))
    for x in studio_news:
        uid = str(x["id"])
        place = (x.get("rootPlace") or {}).get("id")
        embeds.append(game_embed("Nouveau jeu d'un studio suivi", BLUE, uid,
                                 {"name": x.get("name", "?"), "place": place}, icons,
                                 [("Place ID", f"`{place}`")]))
    if first_run:
        big = sum(1 for g in games.values() if g["peak"] >= watch_min)
        embeds.append({
            "title": "Roblox Watch est en ligne",
            "description": f"{len(games)} jeux suivis, dont {big} gros jeux surveillés "
                           f"pour les suppressions (pic ≥ {n(watch_min)} joueurs).",
            "color": GREY,
        })
    send(embeds)

    # 7. menage + sauvegarde : on oublie les jeux sortis des classements depuis longtemps
    keep_days = CONFIG["forget_after_days"]
    for uid in [u for u, g in games.items()
                if (datetime.now(timezone.utc)
                    - datetime.strptime(g.get("seen", today), "%Y-%m-%d")
                    .replace(tzinfo=timezone.utc)).days > keep_days]:
        del games[uid]
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=0, sort_keys=True),
                          encoding="utf-8")
    print(f"ok : {len(games)} jeux suivis, {len(deleted)} supprimes, "
          f"{len(restored)} de retour, {len(fresh)} nouveaux, {len(studio_news)} studio")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, urllib.error.URLError) as e:
        # panne passagere (Roblox ou Discord) : rien n'est sauvegarde, on reessaie au prochain passage
        print(f"passage saute : {e}", file=sys.stderr)
