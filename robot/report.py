"""Le rapport de JARVIS : tout ce qui est publié sur les comptes de Lou (TikTok, Instagram, Facebook), les stats de
chaque vidéo, et la santé du robot (4 posts par jour sur Instagram et sur Facebook). Lou, 9 oct. 2026 : « m'assurer
que le postage automatique fonctionne + un récap des stats de toutes les vidéos, pour ne plus aller voir sur
TikTok, Insta et Facebook ».

python robot/report.py            rapport complet (une fois par jour, vers 06:30) : TikTok + Instagram + Facebook
python robot/report.py --meta     après chaque créneau, et dans la minute où un post de Lou apparaît (mode « meta » du
                                  workflow, lancé par la veille de JARVIS) : Instagram + Facebook, vidéos TikTok / YouTube
                                  de Lou reconnues (Lou, 9 oct. : « c'est pas à moi de valider ») et rangées 00 / 01
python robot/report.py --local    écrit work/report.json sans rien envoyer (essai)

Base : state/report_db.json (toutes les vidéos connues + un relevé de stats par jour). Comptes : state/report_accounts.json.
Sortie : clé Upstash « jarvis:report » (servie par JARVIS /api/report, connexion requise) + vignettes 9:16 en clés
« jf:jarvis/… » (servies par JARVIS /api/f/…) — robot/blob_put.mjs. Jusqu'au 4 nov. 2026 : Vercel Blob (stores suspendus).
Stats d'une vidéo = [vues, likes, commentaires, partages, enregistrements] (None = la plateforme ne le donne pas).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).parent))
import fingerprint as fpr  # noqa: E402  (chemins ffmpeg)
import slots  # noqa: E402
import tiktok  # noqa: E402
import todo  # noqa: E402
import renomme  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "state"
WORK = ROOT / "work" / "report"
TZ = slots.TZ
GRAPH = "https://graph.facebook.com/v25.0"
FRESH_DAYS = 45      # stats relevées chaque jour pour les vidéos de moins de 45 jours ; les plus vieilles, le lundi
KEEP_SNAPS = 60      # jours de relevés gardés par vidéo
UA = {"User-Agent": tiktok.UA}

META_ONLY = "--meta" in sys.argv
# Relevé horaire (Lou, 10 nov. 2026 : « fais des relevés toutes les heures, pareil sur tous les réseaux ») : réveil QStash
# « robot-vues-horaire » à :12 → mode « vues » du workflow. Insta (tous les comptes), Facebook, tous les TikTok (vidéos de
# moins de 7 jours) ; rien d'autre (ni OneDrive, ni quiz, ni planning Insta). TikTok @chadsciences et YouTube ont aussi
# leurs vues exactes chaque heure dans JARVIS (api/vues.js, :02). Avant : 06:37 + après chaque créneau, TikTok de moins de
# 3 jours seulement → le 9 nov., 58 k vues TikTok @chadsciences comptées ici contre 76 k dans TikTok Studio (les « 156 k »
# lus ce jour-là dans JARVIS étaient le chiffre du 8 : série de TikTok décalée d'un jour, corrigée le 10 nov. dans api/vues.js).
VUES_ONLY = "--vues" in sys.argv
if VUES_ONLY:
    META_ONLY = True
IG_MEDIA: dict[str, str] = {}
LOCAL = "--local" in sys.argv


def jload(name: str, default):
    p = STATE / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def jsave(name: str, data):
    (STATE / name).write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")


def prevision_dests() -> list:
    """[(plateforme, compte)] de toutes les lignes de production du PC (prévision JARVIS). Illisible = liste vide."""
    url, tok = os.environ.get("KV_REST_API_URL"), os.environ.get("KV_REST_API_TOKEN")
    if not url or not tok:
        return []
    try:
        r = requests.get(f"{url}/get/jarvis:prevision", headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        prev = json.loads(r.json().get("result") or "{}")
        dests = {d for line in prev.get("lignes") or [] for d in line.get("dests") or []}
        return sorted(tuple(d.split(":", 1)) for d in dests if isinstance(d, str) and ":" in d)
    except Exception as ex:  # noqa: BLE001
        log(f"prévision JARVIS illisible, comptes de la production non vérifiés ({str(ex)[:120]})")
        return []


def ensure_targets(cfg: dict) -> dict:
    """Chaque compte TikTok / YouTube visé par un dossier OneDrive (todo_accounts.json) est relevé, sans qu'on ait à
    penser à l'ajouter ici aussi : un compte cible absent de report_accounts.json n'était jamais lu, sa vidéo restait
    « à poster » pour toujours (YouTube @octave.explique, 10 oct.). L'id de chaîne YouTube est lu sur sa page @handle.
    report_accounts.json est aussi la liste que lit la veille de JARVIS (api/posts.js) : elle suit toute seule.
    Pareil pour chaque compte où la production programme des vidéos (BuzzPirate) : les destinations de la prévision
    du PC (Upstash « jarvis:prevision », claude-kit/buzzpirate/prevision.py). 10 nov. 2026 : @ckoilaproba postait depuis
    le 7 sans être relevé (250 000 vues absentes de JARVIS), les Insta @math.kombat et @cestquoi_laproba jamais."""
    added = []
    tt, yt, order = cfg.setdefault("tiktok", []), cfg.setdefault("youtube", {}), cfg.setdefault("order", [])
    ig = cfg.setdefault("instagram", [])
    want = [(p, acc.get(p)) for acc in jload("todo_accounts.json", {}).values() for p in ("tiktok", "youtube")]
    want += prevision_dests()
    low = lambda names: {x.lower() for x in names}
    for p, h in want:
        if not h or not re.fullmatch(r"[\w.]{2,40}", h):
            continue
        if p == "tiktok" and h.lower() not in low(tt):
            tt.append(h)
            added.append(f"tiktok:{h}")
        if p == "instagram" and h.lower() not in low(ig) and h.lower() != todo.ROBOT_IG:
            ig.append(h)
            added.append(f"instagram:{h}")
        if p == "youtube" and h.lower() not in low(yt):
            try:
                page = requests.get(f"https://www.youtube.com/@{h}", headers={**UA, "Cookie": "SOCS=CAI; CONSENT=YES+"}, timeout=40).text
                cid = re.search(r'"externalId":"(UC[\w-]{22})"', page)  # sans le cookie : page de consentement
            except Exception as ex:  # noqa: BLE001
                log(f"YouTube @{h} : chaîne cible non relevée, id introuvable ({ex})")
                continue
            if not cid:
                log(f"YouTube @{h} : chaîne cible non relevée, id introuvable sur sa page")
                continue
            yt[h] = cid.group(1)
            added.append(f"youtube:{h}")
    if added:
        order += [k for k in added if k not in order]
        (STATE / "report_accounts.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        log(f"comptes cibles ajoutés au relevé : {', '.join(added)}")
    return cfg


def today() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d")


def log(msg: str):
    print(f"{datetime.now(TZ):%H:%M:%S}  {msg}", flush=True)


def clean(text: str, n: int = 140) -> str:
    """Titre lisible : sans hashtags ni mentions, sans les lignes « AXIOM lien en bio » / hashtags du robot."""
    t = (text or "").split("\n\n")[0]
    t = re.sub(r"[#@]\S+", "", t)
    t = re.sub(r"\s*AXIOM lien en bio\s*", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -–|·")
    return t[:n]


def snap(v: dict, stats: list, fresh: bool = True):
    """Relevé du jour (le dernier de la journée fait foi) et son heure (st) : daily_views répartit les vues gagnées
    entre deux relevés sur les heures qui les séparent (relevé de 06:37 = surtout la veille au soir). fresh=False :
    vues reprises d'un relevé d'avant (API muette), l'heure du relevé ne bouge pas. s0 = jour du tout 1er relevé, gardé
    quand les vieux relevés sont effacés (KEEP_SNAPS) : sans lui, le plus vieux relevé restant passerait pour le 1er.
    f0 = [heure, vues] du tout 1er relevé : le jour où une vidéo entre dans le suivi, ce qu'elle gagne APRÈS ce 1er
    relevé est mesuré (relevés horaires), seul ce qu'elle avait avant est estimé (daily_views)."""
    d = today()
    if fresh and not v.get("snaps") and stats and stats[0] is not None:
        v["f0"] = [int(time.time()), stats[0]]
    v.setdefault("snaps", {})[d] = stats
    if fresh or d not in v.get("st", {}):
        v.setdefault("st", {})[d] = int(time.time())
    v.setdefault("s0", min(v["snaps"]))
    for x in sorted(v["snaps"])[:-KEEP_SNAPS]:
        del v["snaps"][x]
        v["st"].pop(x, None)


# ------------------------------------------------------------------ TikTok

GONE_AFTER = 30 * 60  # une vidéo absente de deux relevés à 30 min d'écart = supprimée (cache de TikTok)


def tiktok_gone(db: dict, handle: str, latest: list[dict], count: int | None):
    """Une vidéo que Lou a supprimée de TikTok ne compte plus comme postée (12 oct. : le Pythagore de Théo Rème, posté
    sur @theo.reme.maths avec la légende d'une autre vidéo puis supprimé, restait « sorti » → jamais reproposé, et
    programmé sur Facebook sous la mauvaise légende). La page intégrée ne donne que les dernières vidéos (+ jusqu'à 3
    épinglées, en tête) : une vidéo absente n'est supprimée que si la liste est complète (nombre de vidéos du profil,
    lu à ce passage) ou si elle est plus récente que la 4e plus ancienne de la liste. Revue (v["miss"]) au passage
    suivant ; réapparue → plus supprimée."""
    ats = sorted((it["posted"] for it in latest), reverse=True)
    complete = count is not None and len(latest) >= count
    if not complete and len(ats) < 4:
        return
    floor = None if complete else ats[-4]
    ids, now = {it["id"] for it in latest}, time.time()
    for v in db["videos"].values():
        if v["p"] != "tiktok" or v["a"] != handle or v["id"] in ids or v.get("gone"):
            continue
        if floor is not None and v["at"] <= floor:
            v.pop("miss", None)
            continue
        v.setdefault("miss", int(now))
        if now - v["miss"] >= GONE_AFTER:
            v["gone"] = int(now)
            log(f"TikTok @{handle} {v['id']} supprimée par Lou (« {v.get('t', '')[:50]} ») : ne compte plus comme postée")


def tiktok_account(db: dict, handle: str):
    acc = db["accounts"].setdefault(f"tiktok:{handle}", {"p": "tiktok", "a": handle})
    count = None   # nombre de vidéos lu À CE passage (un ancien chiffre ferait croire la liste complète)
    try:
        r = requests.get(f"https://www.tiktok.com/@{handle}", headers={**UA, "Accept-Language": "fr-FR"}, timeout=40)
        m = re.search(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', r.text, re.S)
        info = (json.loads(m.group(1)).get("__DEFAULT_SCOPE__", {}).get("webapp.user-detail", {}).get("userInfo")
                if m else None)
        if info and info.get("user", {}).get("id"):
            u, s = info["user"], info.get("stats", {})
            acc.update(name=u.get("nickname"), url=f"https://www.tiktok.com/@{handle}", avatar_src=u.get("avatarThumb"),
                       followers=s.get("followerCount"), likes=s.get("heartCount"), count=s.get("videoCount"), found=True)
            acc.setdefault("fsnaps", {})[today()] = s.get("followerCount")
            count = s.get("videoCount")
        elif info is None and r.status_code == 200 and "statusCode" in r.text:
            acc["found"] = False
    except Exception as ex:  # noqa: BLE001
        log(f"TikTok @{handle} profil : {ex}")
    # liste illisible = compte NON lu à ce passage (read_acc) : ses vidéos ne passent pas « à poster » faute d'avoir été vues
    latest = tiktok.latest(handle)
    if latest is None:
        acc["found"] = False
        raise RuntimeError("compte introuvable")
    for it in latest:
        v = db["videos"].setdefault(f"tt:{it['id']}", {"p": "tiktok", "a": handle, "id": it["id"],
                                                        "url": f"https://www.tiktok.com/@{handle}/video/{it['id']}",
                                                        "at": it["posted"]})
        v["t"] = clean(it["desc"]) or v.get("t", "")
        if v.pop("gone", None):
            log(f"TikTok @{handle} {it['id']} de nouveau en ligne")
        v.pop("miss", None)
    tiktok_gone(db, handle, latest, count)


def tiktok_stats(db: dict, recent: bool = False, days: float = 3, gap: float = 2 * 3600):
    """Vues, likes, commentaires, partages, enregistrements de chaque vidéo (yt-dlp, une vidéo à la fois).
    recent=True (passage meta) : seulement les vidéos de moins de `days` jours pas relues depuis `gap` s — c'est là que
    se font les vues du jour ; le relevé du matin relit tout. Relevé horaire (--vues, Lou 10 nov.) : 7 jours, 45 min."""
    import yt_dlp
    monday = datetime.now(TZ).weekday() == 0
    now = time.time()
    if recent:
        todo = [v for v in db["videos"].values() if v["p"] == "tiktok" and not v.get("gone") and now - v["at"] < days * 86400
                and now - max(v.get("st", {}).values(), default=0) > gap]
    else:
        todo = [v for v in db["videos"].values() if v["p"] == "tiktok" and (not v.get("th") or (
                today() not in v.get("snaps", {})
                and (now - v["at"] < FRESH_DAYS * 86400 or monday or not v.get("snaps"))))]
    log(f"TikTok : stats de {len(todo)} vidéo(s)")

    def one(v):
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as y:
                d = y.extract_info(v["url"], download=False)
        except Exception as ex:  # noqa: BLE001
            return v, None, str(ex)[:160]
        return v, d, None

    with ThreadPoolExecutor(4) as pool:
        for v, d, err in pool.map(one, todo):
            if err:
                v["err"] = err
                continue
            v.pop("err", None)
            snap(v, [d.get("view_count"), d.get("like_count"), d.get("comment_count"), d.get("repost_count"),
                     d.get("save_count")])
            v["dur"] = d.get("duration") or v.get("dur")
            v["t"] = v.get("t") or clean(d.get("description") or d.get("title") or "")
            if not v.get("thumb_src") or not v.get("th"):
                v["thumb_src"] = d.get("thumbnail")


# ------------------------------------------------------------------ Instagram / Facebook

def _get(url: str, params: dict) -> dict:
    r = requests.get(url, params=params, timeout=40)
    if not r.ok:
        raise RuntimeError(f"{r.status_code} {r.text[:200]}")
    return r.json()


def ig_scopes(tok: str) -> list:
    """Les permissions du jeton (journal) : sans instagram_manage_insights, pas de vues Instagram."""
    try:
        return _get(f"{GRAPH}/debug_token", {"input_token": tok, "access_token": tok}).get("data", {}).get("scopes") or []
    except Exception as ex:  # noqa: BLE001
        return [f"? {str(ex)[:80]}"]


DV_FROM = "2026-10-07"   # 1er jour de l'onglet Stats de JARVIS


def ig_days(acc: dict, tok: str, uid: str):
    """Vues du compte Instagram du robot, jour par jour (heure de Paris), d'après les insights du COMPTE : ce que chaque
    journée a vraiment fait, même quand le robot n'a rien pu relever (jeton Meta mort du 25 au 30 oct. : 5 jours à la
    même valeur dans JARVIS, Lou : « les vues sont figées »). Les 3 derniers jours sont relus à chaque passage (Meta
    les corrige encore), les jours manquants depuis DV_FROM une seule fois. daily_views les prend tels quels."""
    dv = acc.setdefault("dviews", {})
    now = datetime.now(TZ)
    d = datetime.strptime(DV_FROM, "%Y-%m-%d").date()
    while d <= now.date():
        if d.isoformat() not in dv or (now.date() - d).days < 3:
            a = datetime(d.year, d.month, d.day, tzinfo=TZ)
            try:
                j = _get(f"{GRAPH}/{uid}/insights", {"metric": "views", "period": "day", "metric_type": "total_value",
                                                     "since": int(a.timestamp()), "until": int((a + timedelta(days=1)).timestamp()),
                                                     "access_token": tok})
            except Exception as ex:  # noqa: BLE001
                log(f"Instagram vues du {d} : {ex}")
                return
            n = next(((x.get("total_value") or {}).get("value") for x in j.get("data", []) if x.get("name") == "views"), None)
            if isinstance(n, (int, float)):
                dv[d.isoformat()] = int(n)
        d += timedelta(days=1)


def instagram(db: dict, robot: dict):
    tok, uid = os.environ.get("IG_TOKEN"), os.environ.get("IG_USER_ID")
    if not tok:
        return
    me = _get(f"{GRAPH}/{uid}", {"fields": "username,followers_count,media_count,profile_picture_url", "access_token": tok})
    acc = db["accounts"].setdefault(f"instagram:{me['username']}", {"p": "instagram", "a": me["username"]})
    acc.update(name=me["username"], url=f"https://www.instagram.com/{me['username']}/", followers=me.get("followers_count"),
               count=me.get("media_count"), avatar_src=me.get("profile_picture_url"), found=True)
    acc.setdefault("fsnaps", {})[today()] = me.get("followers_count")
    # les 60 derniers à chaque passage ; au relevé du matin, tous ceux de moins de FRESH_DAYS jours (6 posts / jour
    # depuis le 30 oct. : 60 = 10 jours, les vues des plus vieux n'étaient plus jamais relues)
    media, url, params = [], f"{GRAPH}/{uid}/media", {
        "fields": "id,caption,media_type,media_product_type,timestamp,like_count,comments_count,permalink,thumbnail_url,"
                  "media_url", "limit": 60 if META_ONLY else 100, "access_token": tok}
    for _ in range(1 if META_ONLY else 8):
        d = _get(url, params)
        media += d.get("data", [])
        url, params = (d.get("paging") or {}).get("next"), {}
        if not url or not media or time.time() - datetime.strptime(media[-1]["timestamp"], "%Y-%m-%dT%H:%M:%S%z").timestamp() > FRESH_DAYS * 86400:
            break
    # retentées à chaque passage (avant le 10 oct., un premier refus les coupait pour toujours, même après l'ajout
    # de la permission au jeton)
    scopes = ig_scopes(tok)
    known = scopes and not scopes[0].startswith("?")
    insights = "instagram_manage_insights" in scopes or not known
    log(f"Instagram : jeton {', '.join(scopes) or '?'}")
    if insights:
        ig_days(acc, tok, uid)
    db.setdefault("perms", {})
    for m in media:
        at = int(datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z").timestamp())
        v = db["videos"].setdefault(f"ig:{m['id']}", {"p": "instagram", "a": me["username"], "id": m["id"], "at": at})
        if m.get("media_type") == "VIDEO" and m.get("media_url"):
            IG_MEDIA[m["id"]] = m["media_url"]  # lien du fichier (signé, valable ce passage) : empreinte des « à poster »
        v.update(url=m.get("permalink"), t=clean(m.get("caption") or ""), kind=m.get("media_type"),
                 thumb_src=v.get("thumb_src") or m.get("thumbnail_url") or m.get("media_url"))
        views = shares = saves = None
        # 14/12/2026 : les carrousels AXIOM aussi (étape 0 de leur prod : vues, portée, enregistrements, partages)
        car = m.get("media_type") == "CAROUSEL_ALBUM"
        if insights and (m.get("media_type") == "VIDEO" or car) and time.time() - at < FRESH_DAYS * 86400:
            r = requests.get(f"{GRAPH}/{m['id']}/insights", timeout=30,
                             params={"metric": "views,shares,saved" + (",reach" if car else ""), "access_token": tok})
            if r.ok:
                vals = {x["name"]: (x.get("values") or [{}])[0].get("value") for x in r.json().get("data", [])}
                views, shares, saves = vals.get("views"), vals.get("shares"), vals.get("saved")
                if car and vals.get("reach") is not None:
                    v["reach"] = vals["reach"]
            elif "permission" in r.text and not car:   # un refus sur un carrousel ne coupe pas les vidéos
                insights = False  # le jeton n'a pas instagram_manage_insights : vues indisponibles
        old = v.get("snaps", {}).get(today()) or [None] * 5
        snap(v, [views if views is not None else old[0], m.get("like_count"), m.get("comments_count"),
                 shares if shares is not None else old[3], saves if saves is not None else old[4]], fresh=views is not None)
        v["r"] = robot["ig"].get(m["id"])
    db["perms"]["ig_insights"] = insights


def instagram_other(db: dict, handle: str):
    """Un Insta pro qui n'est pas celui du robot (@chadsciences, où Lou poste à la main) : lu via Business Discovery
    depuis le jeton d'@axiomscience.app. Ses posts sont reconnus comme les autres (match_posts) : plus de coche à la main
    dans JARVIS (Lou, 10 oct. : « c'est le bot qui détecte si une vidéo a été postée ou pas »)."""
    tok, uid = os.environ.get("IG_TOKEN"), os.environ.get("IG_USER_ID")
    if not tok:
        raise RuntimeError("pas de jeton IG_TOKEN")
    media_f = "id,caption,media_type,media_product_type,timestamp,like_count,comments_count,permalink,media_url"
    # TOUS les posts (100 par page) : avec les 40 derniers seulement, les vues des plus vieux Reels n'étaient plus
    # jamais relues (@chadsciences : 107 posts, 70 suivis au 30 oct.)
    media, after, bd = [], "", None
    for _ in range(6):
        page = f"media{after}.limit(100)"
        for extra in (",view_count", ""):   # view_count (Reels) pas toujours servi par Business Discovery
            r = requests.get(f"{GRAPH}/{uid}", timeout=40, params={
                "fields": f"business_discovery.username({handle}){{username,followers_count,media_count,profile_picture_url,"
                          f"{page}{{{media_f}{extra}}}}}", "access_token": tok})
            if r.ok or not extra:
                break
        if not r.ok:
            if bd:   # page suivante refusée : on garde ce qui est lu
                log(f"Instagram @{handle} : page suivante illisible ({r.status_code})")
                break
            raise RuntimeError(f"{r.status_code} {r.text[:200]}")
        bd = r.json()["business_discovery"]
        md = bd.get("media") or {}
        media += md.get("data", [])
        cur = ((md.get("paging") or {}).get("cursors") or {}).get("after")
        if not cur or not md.get("data"):
            break
        after = f".after({cur})"
    acc = db["accounts"].setdefault(f"instagram:{handle}", {"p": "instagram", "a": handle})
    acc.update(name=bd.get("username") or handle, url=f"https://www.instagram.com/{handle}/", followers=bd.get("followers_count"),
               count=bd.get("media_count"), avatar_src=bd.get("profile_picture_url"), found=True)
    acc.setdefault("fsnaps", {})[today()] = bd.get("followers_count")
    for m in media:
        at = int(datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z").timestamp())
        v = db["videos"].setdefault(f"ig:{m['id']}", {"p": "instagram", "a": handle, "id": m["id"], "at": at})
        if m.get("media_type") == "VIDEO" and m.get("media_url"):
            IG_MEDIA[m["id"]] = m["media_url"]
        v.update(url=m.get("permalink"), t=clean(m.get("caption") or ""), kind=m.get("media_type"),
                 thumb_src=v.get("thumb_src") or m.get("media_url"))
        old = v.get("snaps", {}).get(today()) or [None] * 5
        snap(v, [m.get("view_count") if m.get("view_count") is not None else old[0], m.get("like_count"),
                 m.get("comments_count"), old[3], old[4]], fresh=m.get("view_count") is not None)
    log(f"Instagram @{handle} : {len(media)} posts lus")


def facebook(db: dict, robot: dict):
    tok, pid = os.environ.get("FB_TOKEN"), os.environ.get("FB_PAGE_ID")
    if not tok:
        return
    page = _get(f"{GRAPH}/{pid}", {"fields": "name,followers_count,picture{url}", "access_token": tok})
    acc = db["accounts"].setdefault(f"facebook:{pid}", {"p": "facebook", "a": page["name"]})
    acc.update(name=page["name"], url=f"https://www.facebook.com/{pid}", followers=page.get("followers_count"),
               avatar_src=(page.get("picture") or {}).get("data", {}).get("url"), found=True)
    acc.setdefault("fsnaps", {})[today()] = page.get("followers_count")
    reels, url = [], f"{GRAPH}/{pid}/video_reels"
    params = {"fields": "id,description,created_time,permalink_url,length,views,picture,thumbnails.limit(1){uri}",
              "limit": 50, "access_token": tok}
    for _ in range(4):
        d = _get(url, params)
        reels += d.get("data", [])
        url, params = (d.get("paging") or {}).get("next"), {}
        if not url:
            break
    likes = {}
    try:  # likes et commentaires, si l'API les donne pour les reels
        d = _get(f"{GRAPH}/{pid}/video_reels", {"fields": "id,likes.summary(true).limit(0),comments.summary(true).limit(0)",
                                                 "limit": 50, "access_token": tok})
        likes = {x["id"]: ((x.get("likes") or {}).get("summary", {}).get("total_count"),
                           (x.get("comments") or {}).get("summary", {}).get("total_count")) for x in d.get("data", [])}
    except Exception:  # noqa: BLE001
        pass
    # vues des reels : le champ « views » de video_reels reste à 0 ; les vraies lectures sont dans video_insights
    # (fb_reels_total_plays / blue_reels_play_count, Lou 9 oct. : « pourquoi les quiz ont fait 0 vue »)
    # 40 derniers reels à chaque passage (8 / jour = 5 jours) ; au relevé du matin, les 200 : passé le 5e jour, les
    # vues d'un reel n'étaient plus jamais relues ni comptées
    plays, diag = {}, None
    read = reels[:40] if META_ONLY else reels
    for m in read:
        try:
            d = _get(f"{GRAPH}/{m['id']}/video_insights", {"access_token": tok})
            vals = {x["name"]: (x.get("values") or [{}])[0].get("value") for x in d.get("data", [])}
            diag = diag or vals
            n = [vals.get(k) for k in ("fb_reels_total_plays", "blue_reels_play_count", "post_video_views")]
            n = [x for x in n if isinstance(x, (int, float))]
            if n:
                plays[m["id"]] = int(max(n))
        except Exception as ex:  # noqa: BLE001
            diag = diag or {"erreur": str(ex)[:300]}
    log(f"Facebook lectures (video_insights) : {len(plays)}/{len(read)} reels lus ; ex. {str(diag)[:400]}")
    for m in reels:
        at = int(datetime.strptime(m["created_time"], "%Y-%m-%dT%H:%M:%S%z").timestamp())
        v = db["videos"].setdefault(f"fb:{m['id']}", {"p": "facebook", "a": page["name"], "id": m["id"], "at": at})
        link = m.get("permalink_url") or ""
        thumb = ((m.get("thumbnails") or {}).get("data") or [{}])[0].get("uri") or m.get("picture")
        v.update(url=("https://www.facebook.com" + link) if link.startswith("/") else link, t=clean(m.get("description") or ""),
                 dur=m.get("length"), thumb_src=v.get("thumb_src") or thumb)
        lk, cm = likes.get(m["id"], (None, None))
        # sans read_insights, Facebook renvoie views = 0 même quand le reel est vu : « inconnu » plutôt que 0
        views = plays.get(m["id"]) if plays else (m.get("views") or None)
        # reel pas relu à ce passage : ses vues du relevé d'avant restent (sinon le relevé du matin était effacé)
        old = v.get("snaps", {}).get(today()) or [None] * 5
        snap(v, [views if views is not None else old[0], lk, cm, None, None], fresh=views is not None)
        v["r"] = robot["fb"].get(m["id"])


YT_NS = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015", "m": "http://search.yahoo.com/mrss/"}


def yt_meta(vid: str, link: str) -> dict:
    """Date, durée, vues, likes d'une vidéo YouTube : sa page, sinon l'API « player » (11 oct. : depuis GitHub la page
    arrive sans date ni durée → « César » de Maths Expliqués jamais vue ; le player les donne même « UNPLAYABLE »)."""
    out: dict = {}
    try:
        page = requests.get(link, headers={**UA, "Accept-Language": "fr-FR"}, timeout=40).text
        m = re.search(r'"(?:publishDate|uploadDate)":"([^"]+)"', page)
        out["at"] = int(datetime.fromisoformat(m.group(1)).timestamp()) if m else None
        m = re.search(r'"lengthSeconds":"(\d+)"', page)
        out["dur"] = int(m.group(1)) if m else None
        m = re.search(r'"likeCount":"?(\d+)', page)
        out["likes"] = int(m.group(1)) if m else None
        m = re.search(r'"viewCount":"(\d+)"', page)
        out["views"] = int(m.group(1)) if m else None
    except Exception as ex:  # noqa: BLE001
        log(f"YouTube {vid} : page illisible ({ex})")
    if out.get("at") and out.get("dur"):
        return out
    try:
        r = requests.post("https://www.youtube.com/youtubei/v1/player?prettyPrint=false", headers=UA, timeout=40,
                          json={"videoId": vid, "context": {"client": {"clientName": "WEB", "clientVersion": "2.20251001.00.00",
                                                                       "hl": "fr", "gl": "FR"}}})
        j = r.json()
        vd = j.get("videoDetails") or {}
        mf = (j.get("microformat") or {}).get("playerMicroformatRenderer") or {}
        d = mf.get("publishDate") or mf.get("uploadDate")
        out["at"] = out.get("at") or (int(datetime.fromisoformat(d).timestamp()) if d else None)
        out["dur"] = out.get("dur") or (int(vd["lengthSeconds"]) if vd.get("lengthSeconds") else None)
        out["views"] = out.get("views") or (int(vd["viewCount"]) if vd.get("viewCount") else None)
        if not (out.get("at") and out.get("dur")):
            log(f"YouTube {vid} : player sans date/durée ({(j.get('playabilityStatus') or {}).get('status')})")
    except Exception as ex:  # noqa: BLE001
        log(f"YouTube {vid} : player illisible ({ex})")
    return out


YT_CTX = {"client": {"clientName": "WEB", "clientVersion": "2.20251001.00.00", "hl": "fr", "gl": "FR"}}
MOIS = {"janv": 1, "févr": 2, "mars": 3, "avr": 4, "mai": 5, "juin": 6, "juil": 7, "août": 8, "sept": 9, "oct": 10,
        "nov": 11, "déc": 12}


def yt_next(vid: str) -> dict:
    """Vues EXACTES et jour de mise en ligne d'une vidéo, par l'API « next » de la page de lecture. Depuis GitHub, la
    page et le player répondent LOGIN_REQUIRED et le flux RSS 404 un matin sur deux : les vues YouTube n'étaient
    relevées que certains jours, puis réparties à parts égales (Lou, 30 oct. : « figées sur les derniers jours »).
    « next » répond depuis GitHub (essai du 30 oct., branche diag-vues)."""
    try:
        s = requests.post("https://www.youtube.com/youtubei/v1/next?prettyPrint=false", headers=UA, timeout=40,
                          json={"videoId": vid, "context": YT_CTX}).text
    except Exception as ex:  # noqa: BLE001
        log(f"YouTube {vid} : vues illisibles ({ex})")
        return {}
    out = {}
    m = re.search(r'"videoViewCountRenderer":\{"viewCount":\{"simpleText":"([^"]+)"', s)
    if m:
        n = re.sub(r"\D", "", m.group(1))
        out["views"] = int(n) if n else 0   # « Aucune vue »
    m = re.search(r'"(?:publishDate|dateText)":\{"simpleText":"[^"]*?(\d{1,2}) (\w+)\.? (\d{4})"', s)
    if m and m.group(2) in MOIS:
        out["day"] = datetime(int(m.group(3)), MOIS[m.group(2)], int(m.group(1)), tzinfo=TZ)
    return out


def youtube(db: dict, handle: str, channel_id: str):
    """TOUTES les vidéos de la chaîne (liste yt-dlp, onglets Shorts + Vidéos ; avant le 30 oct. les 15 dernières
    seulement : 73 Shorts de @chadsciences jamais comptés) avec leurs vues exactes (yt_next), + le flux RSS (likes) et
    la page de chaque vidéo nouvelle (date, durée). Depuis les serveurs de GitHub, YouTube refuse le téléchargement
    (« pas un robot ») mais pas ça. Le flux RSS répond 404 par moments (11 oct. 00:54 : AXIOM Officiel et Octave
    illisibles → leurs Shorts restaient « à poster » dans JARVIS) : la liste de la chaîne est TOUJOURS lue en plus, et
    une vidéo qu'elle seule voit prend sa date et sa durée sur sa page."""
    import xml.etree.ElementTree as ET
    import yt_dlp
    acc = db["accounts"].setdefault(f"youtube:{handle}", {"p": "youtube", "a": handle})
    seen: dict[str, dict] = {}  # id → {at, t, link, views, likes} (at None = à lire sur la page)
    try:
        r = requests.get(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}", headers=UA, timeout=40)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        acc.update(name=root.findtext("a:author/a:name", namespaces=YT_NS) or handle)
        for e in root.findall("a:entry", YT_NS):
            vid = e.findtext("yt:videoId", namespaces=YT_NS)
            g = e.find("m:group", YT_NS)
            stats, star = g.find("m:community/m:statistics", YT_NS), g.find("m:community/m:starRating", YT_NS)
            link = (e.find("a:link", YT_NS).get("href") if e.find("a:link", YT_NS) is not None else None) or f"https://www.youtube.com/watch?v={vid}"
            seen[vid] = {"at": int(datetime.fromisoformat(e.findtext("a:published", namespaces=YT_NS)).timestamp()),
                         "t": g.findtext("m:title", namespaces=YT_NS) or "", "link": link,
                         "views": int(stats.get("views")) if stats is not None else None,
                         "likes": int(star.get("count")) if star is not None else None}
    except Exception as ex:  # noqa: BLE001
        log(f"YouTube @{handle} : flux RSS illisible ({ex}) — liste de la chaîne à la place")
    listed, rough = False, {}   # rough = vues arrondies de la liste (« 711 k »), en dernier recours
    for tab in ("shorts", "videos"):
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True, "playlistend": 500,
                                    "extractor_args": {"youtube": {"lang": ["fr"]}}}) as y:
                info = y.extract_info(f"https://www.youtube.com/@{handle}/{tab}", download=False)
        except Exception as ex:  # noqa: BLE001
            if tab == "shorts" or "does not have" not in str(ex):
                log(f"YouTube @{handle} {tab} : {ex}")
            continue
        listed = True
        if tab == "shorts":  # abonnés + photo de la chaîne
            acc["followers"] = info.get("channel_follower_count")
            acc.setdefault("fsnaps", {})[today()] = acc["followers"]
            av = [t for t in info.get("thumbnails") or [] if t.get("id") == "avatar_uncropped"]
            acc["avatar_src"] = acc.get("avatar_src") or (av[0]["url"] if av else None)
            acc["name"] = acc.get("name") or info.get("channel") or handle
        known = any(v["p"] == "youtube" and v["a"] == handle for v in db["videos"].values())  # chaîne déjà relevée
        # la liste va du plus récent au plus ancien : une vidéo inconnue est postée entre ses deux voisines connues
        # (avant la 1re connue = depuis le dernier passage) → date de secours si ni la page ni le player n'en donnent
        ents = [e for e in info.get("entries") or [] if e.get("id")]
        at_of = lambda vid: (seen.get(vid) or {}).get("at") or (db["videos"].get(f"yt:{vid}") or {}).get("at")
        for i, e in enumerate(ents):
            vid = e["id"]
            if e.get("view_count") is not None:
                rough[vid] = e["view_count"]
            if vid in seen:
                continue
            if f"yt:{vid}" in db["videos"]:   # déjà connue, hors du flux RSS : ses vues sont relues quand même
                seen[vid] = {"at": None, "t": "", "link": f"https://www.youtube.com/watch?v={vid}", "views": None, "likes": None}
                continue
            older = next((at_of(x["id"]) for x in ents[i + 1:] if at_of(x["id"])), None)
            newer = next((at_of(x["id"]) for x in reversed(ents[:i]) if at_of(x["id"])), None)
            guess = None
            if known:
                guess = (older + 60) if older else None
                if not newer:  # plus récente que tout ce qu'on connaît : vue au passage qui suit sa mise en ligne
                    guess = int(time.time())
            seen[vid] = {"at": None, "t": e.get("title") or "", "link": f"https://www.youtube.com/watch?v={vid}",
                         "views": e.get("view_count"), "likes": None, "guess": guess}
    if not seen and not listed:
        raise RuntimeError("ni flux RSS ni liste de la chaîne lisibles")
    acc.update(url=f"https://www.youtube.com/@{handle}", found=True)
    with ThreadPoolExecutor(4) as pool:
        exact = dict(zip(seen, pool.map(yt_next, seen)))
    log(f"YouTube @{handle} : {len(seen)} vidéos, vues exactes de {sum(1 for x in exact.values() if 'views' in x)}")
    for vid, s in seen.items():
        key = f"yt:{vid}"
        v = db["videos"].get(key)
        nx = exact.get(vid) or {}
        at = s["at"] or (v or {}).get("at")
        if at is None and nx.get("day"):   # le jour seulement : l'estimation s'il tombe ce jour-là, sinon midi
            day = nx["day"]
            g = s.get("guess")
            at = g if g and datetime.fromtimestamp(g, TZ).date() == day.date() else min(int(day.replace(hour=12).timestamp()), int(time.time()))
        views, likes, meta = s["views"], s["likes"], {}
        # la page (date, durée) : vidéo sans date, ou récente sans durée (rangement 00 / 01) ; plus pour les vues
        if at is None or (not (v or {}).get("dur") and time.time() - at < FRESH_DAYS * 86400):
            meta = yt_meta(vid, s["link"])
        if at is None:
            if meta.get("at"):
                at = meta["at"]
            elif s.get("guess"):
                at = s["guess"]
                log(f"YouTube {vid} : ni page ni player ne donnent la date → estimée {datetime.fromtimestamp(at):%d/%m %H:%M}")
            else:
                log(f"YouTube {vid} : date de mise en ligne introuvable, vue au prochain passage")
                continue
        v = db["videos"].setdefault(key, {"p": "youtube", "a": handle, "id": vid, "at": at})
        # miniature verticale des Shorts ; les vidéos classiques n'ont que la 16:9. Un Short tout juste mis en ligne n'a
        # pas encore la sienne (404) : retentée 3 jours, sinon il gardait la 16:9 à bandes noires pour toujours et sa
        # miniature ne ressemblait plus au fichier (11 oct. : Maths Expliqués « L'autre file… » restée « à poster »)
        if not v.get("thumb_src") or (not v.get("short") and time.time() - at < 3 * 86400):
            oar = f"https://i.ytimg.com/vi/{vid}/oardefault.jpg"
            ok = requests.head(oar, timeout=20).status_code == 200
            v["thumb_src"] = oar if ok else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
            v["short"] = ok
        v.update(url=s["link"], t=clean(s["t"]) or v.get("t", ""))
        v["dur"] = meta.get("dur") or v.get("dur")
        likes = meta.get("likes") if meta.get("likes") is not None else likes
        if likes is None:   # le flux RSS (seul à donner les likes depuis GitHub) muet : les derniers connus
            likes = next((x[1] for _, x in sorted(v.get("snaps", {}).items(), reverse=True) if x and x[1] is not None), None)
        # vues : exactes (next) > page > flux RSS > liste arrondie
        views = next((x for x in (nx.get("views"), meta.get("views"), views, rough.get(vid)) if x is not None), None)
        snap(v, [views, likes, None, None, None], fresh=views is not None)


def published_all(pf: str) -> list:
    """Publications du robot, historique compris : le registre Facebook d'avant le 10 oct. (posts supprimés par Lou,
    app Meta non publiée) est archivé à part pour que le robot reparte de zéro, mais JARVIS garde l'historique."""
    old = jload("published_fb_avant_10oct.json", []) if pf == "fb" else []
    return old + jload(f"published_{pf}.json", [])


def robot_marks() -> dict:
    """Ce que le robot (ou le PC avant lui) a publié : media_id / video_id → {k: repost|quiz|reel, src, key}."""
    reposts = jload("reposts.json", {}).get("videos", {})
    out = {"ig": {}, "fb": {}}
    for pf, idk in (("ig", "media_id"), ("fb", "video_id")):
        for r in published_all(pf):
            if not r.get(idk):
                continue
            src = reposts.get(r["key"][3:], {}).get("account") if r["key"].startswith("tt-") else None
            out[pf][r[idk]] = {"k": r.get("kind", "quiz"), "src": src, "by": r.get("par", "robot"), "key": r["key"]}
    return out


# ------------------------------------------------------------------ vignettes + envoi

def blob_put(files: list[tuple[Path, str, str, int]]) -> dict:
    """[(fichier, chemin dans le stockage, type, durée de cache s)] → {chemin: url publique}."""
    if not files:
        return {}
    man = WORK / "upload.json"
    man.write_text(json.dumps([[str(f), p, ct, age] for f, p, ct, age in files]), encoding="utf-8")
    out = subprocess.run(["node", str(Path(__file__).with_name("blob_put.mjs")), str(man)], capture_output=True,
                         text=True, timeout=600, cwd=ROOT)
    if out.returncode != 0:
        raise RuntimeError("envoi au stockage JARVIS impossible : " + (out.stderr or out.stdout)[-400:])
    return json.loads(out.stdout.strip().splitlines()[-1])


THUMB_TTL = 38 * 86400   # le stockage (Upstash, blob_put.mjs) les garde 40 jours : on les refait un peu avant
THUMBS_PER_RUN = 300      # 5 nov. 2026 : ~950 vignettes à refaire d'un coup (ancien Vercel Blob suspendu) → étalé


def thumb_due(obj: dict, out_key: str) -> bool:
    """À (re)faire : pas de vignette, une vignette de l'ancien Vercel Blob (suspendu le 4 nov. 2026, illisible), ou une
    vignette Upstash qui va expirer. Après 3 échecs d'affilée (source expirée), on n'insiste plus."""
    if obj.get(out_key + "_err", 0) >= 3:
        return False
    u = obj.get(out_key) or ""
    return (not u or "vercel-storage.com" in u
            or (u.startswith("/api/f/") and time.time() - obj.get(out_key + "_t", 0) > THUMB_TTL))


def thumbs(db: dict):
    """Vignette 9:16 (216x384, ~10 Ko) de chaque vidéo/compte qui n'en a pas (ou plus), gardée dans le stockage."""
    todo = []
    vids = sorted(db["videos"].values(), key=lambda v: v.get("at") or v.get("t") or 0, reverse=True)  # récentes d'abord
    items = [(f"avatar-{k.replace(':', '-')}", a, "avatar_src", "avatar") for k, a in db["accounts"].items()]
    items += [(f"{v['p']}-{v['id']}", v, "thumb_src", "th") for v in vids]
    for name, obj, src_key, out_key in items:
        if not obj.get(src_key) or not thumb_due(obj, out_key):
            continue
        if len(todo) >= THUMBS_PER_RUN:
            break
        src, dst = WORK / f"{name}.src", WORK / f"{name}.jpg"
        try:
            r = requests.get(obj[src_key], headers=UA, timeout=30)
            r.raise_for_status()
            src.write_bytes(r.content)
            vf = ("scale=216:384:force_original_aspect_ratio=increase,crop=216:384" if out_key == "th"
                  else "scale=96:96:force_original_aspect_ratio=increase,crop=96:96")
            subprocess.run([fpr.FFMPEG, "-v", "error", "-y", "-i", str(src), "-vf", vf, "-q:v", "5", "-frames:v", "1",
                            str(dst)], check=True, timeout=60)
            todo.append((dst, f"jarvis/{'thumbs' if out_key == 'th' else 'avatars'}/{name}.jpg", "image/jpeg",
                         31536000 if out_key == "th" else 86400, obj, out_key))
        except Exception as ex:  # noqa: BLE001
            obj[out_key + "_err"] = obj.get(out_key + "_err", 0) + 1
            if "vercel-storage.com" in (obj.get(out_key) or ""):
                obj.pop(out_key, None)   # lien mort de l'ancien stockage : plutôt pas d'image qu'une image cassée
            log(f"vignette {name} : {ex}")
    if not todo or LOCAL:
        return
    urls = blob_put([(f, p, ct, age) for f, p, ct, age, _, _ in todo])
    for f, p, ct, age, obj, key in todo:
        if p in urls:
            obj[key] = urls[p]
            obj[key + "_t"] = int(time.time())
            obj.pop(key + "_err", None)
    log(f"{len(urls)} vignette(s) envoyée(s)")


QUEUE_N = 12  # 3 jours de créneaux


def queue(db: dict) -> dict:
    """Ce que le robot publiera aux prochains créneaux Instagram (Facebook suit), dans l'ordre de robot.publish_ig :
    reposts TikTok prêts d'abord, puis les quiz. JARVIS l'affiche dans son Planning (Lou, 9 oct. : « les posts prévus
    insta, même si c'est le robot qui les fait, juste marqué robot »). tracked/known/track_day = de quoi y prévoir les
    reposts des TikTok postés depuis le dernier relevé (relevé = 1er créneau servi de chaque jour)."""
    import onedrive as od
    import robot as rb
    out = []
    for rec in rb.repost_queue("ig")[:QUEUE_N]:
        v = db["videos"].get(f"tt:{rec['id']}", {})
        out.append({"k": "repost", "key": rec["key"], "src": rec.get("account"), "url": rec.get("url"),
                    "t": clean(rec.get("desc", ""), 90) or v.get("t", ""), "th": v.get("th"),
                    "dur": round(rec["duration"]) if rec.get("duration") else None})
    titles = db.setdefault("quiz_titles", {})
    for q in rb.quiz_queue("ig")[:max(0, QUEUE_N - len(out))]:
        if q["key"] not in titles:
            try:
                titles[q["key"]] = clean(od.read_text(q["txt"]).splitlines()[0], 90)
            except Exception as ex:  # noqa: BLE001
                log(f"légende du quiz {q['key']} : {ex}")
        out.append({"k": "quiz", "key": q["key"], "t": titles.get(q["key"]) or "Quiz " + q["key"].split("-", 2)[-1]})
    # spoufs : 3 / jour, aux créneaux SPOUF_SLOTS (12:30 · 17:30 · 20:30), pris dans « 00 » (db = le rapport en cours)
    sp = [{"k": "spouf", "key": x["key"], "t": x.get("title", ""), "th": x.get("th"),
           "dur": round(x["dur"]) if x.get("dur") else None} for x in rb.spouf_queue("ig", db)[:QUEUE_N]]
    rp = rb.db()
    # first / track (13 oct.) : les reposts de ces comptes passent avant les spoufs à chaque créneau, relevé à chaque créneau
    return {"ig": out, "spouf": sp, "spouf_slots": list(rb.SPOUF_SLOTS), "track_day": rp.get("last_track_day"),
            "first": list(rb.IG_FIRST), "track": "slot",
            "tracked": {h: a.get("since") for h, a in rp["accounts"].items()}, "known": sorted(rp["videos"]),
            # compte suivi en partie (« only ») : seuls ses fichiers OneDrive dont le chemin contient un de ces mots
            "only": {h: a["only"] for h, a in rp["accounts"].items() if a.get("only")}}


DV_GAP = 30 * 3600   # deux relevés à plus de 30 h d'écart : la part de chaque jour entre les deux est estimée


def _age_w(h: float) -> float:
    """Primitive de (âge en heures + 6)^-1,2 : la courbe de vues d'un Short / Reel / TikTok (l'essentiel les deux
    premiers jours, presque plate au bout d'un mois)."""
    return -5 * (max(h, 0) + 6) ** -0.2


def daily_views(db: dict) -> tuple[dict, dict]:
    """Onglet Stats / Dashboard de JARVIS (Lou, 9 oct.) : vues gagnées chaque jour (heure de Paris), par compte
    (« p:a »), toutes plateformes → ({jour: {compte: vues}}, {jour: {compte: vues estimées}}).
    Vues gagnées entre deux relevés d'une vidéo = réparties sur les heures qui les séparent, selon la courbe d'âge de
    la vidéo (_age_w) : un relevé de 06:37 donne surtout la veille au soir à la veille (avant le 30 oct., tout allait au
    jour du relevé), et un trou de plusieurs jours sans relevé (flux YouTube en 404, jeton Meta mort) n'est plus un
    plat de jours tous égaux (Lou, 30 oct. : « les vues sont figées sur les derniers jours, mal comptées ») ; ce qui
    tombe dans un trou de plus de DV_GAP est rendu à part comme estimé. Seules les vues au-dessus du plus haut relevé
    déjà vu comptent (une baisse puis une remontée, d'une source à l'autre, n'est plus comptée deux fois).
    1er relevé d'une vidéo : ses vues comptent, réparties depuis sa sortie (estimées si le relevé arrive plus de
    DV_GAP après), dès qu'elle est sortie depuis le début du suivi de JARVIS (DV_FROM, la veille comprise) — même si
    SON compte n'est entré dans le relevé que plus tard. Avant le 10 nov. 2026 il fallait que le compte soit déjà suivi
    à la sortie de la vidéo : @ckoilaproba, relevé à partir du 10 nov. pour des vidéos sorties dès le 7, affichait
    4 043 vues sur 7 jours avec une vidéo à 250 600 (Lou : « plein de bugs de comptabilité des vues »). Une vidéo
    sortie avant DV_FROM reste du passé non mesuré. Ce qu'elle gagne après son tout 1er relevé (f0) est mesuré.
    Compte Instagram du robot : les vues du compte jour par jour (ig_days, insights Meta) remplacent ce calcul."""
    out: dict[str, dict[str, int]] = {}
    est: dict[str, dict[str, int]] = {}
    now = int(time.time())

    def put(t: int, key: str, x: int, gap: bool):
        d = datetime.fromtimestamp(t, TZ).strftime("%Y-%m-%d")
        for m in (out, est) if gap else (out,):
            r = m.setdefault(d, {})
            r[key] = r.get(key, 0) + x

    def alloc(t0: int, t1: int, n: int, pub: int, key: str):
        if t1 <= t0:
            put(t1, key, n, False)
            return
        cuts, d = [t0], datetime.fromtimestamp(t0, TZ).date() + timedelta(days=1)
        while (m := int(datetime(d.year, d.month, d.day, tzinfo=TZ).timestamp())) < t1:
            cuts.append(m)
            d += timedelta(days=1)
        cuts.append(t1)
        segs = list(zip(cuts, cuts[1:]))
        w = [_age_w((b - pub) / 3600) - _age_w((a - pub) / 3600) for a, b in segs]
        if sum(w) <= 0:
            w = [b - a for a, b in segs]
        tot, cum, done = sum(w), 0.0, 0
        for (a, _), wi in zip(segs, w):
            cum += wi
            x = round(n * cum / tot) - done
            done += x
            if x:
                put(a, key, x, t1 - t0 > DV_GAP)

    def at_of(v: dict, d: str) -> int:   # heure du dernier relevé du jour (relevés d'avant le 30 oct. : fin de journée)
        t = v.get("st", {}).get(d)
        if t:
            return t
        a = datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=TZ)
        return min(int((a + timedelta(days=1)).timestamp()) - 1, now)

    start = datetime.strptime(DV_FROM, "%Y-%m-%d").replace(tzinfo=TZ).timestamp() - 86400
    for v in db["videos"].values():
        key = f"{v['p']}:{v['a']}"
        sn = v.get("snaps", {})
        pts = [(at_of(v, d), s[0]) for d, s in sorted(sn.items()) if s and s[0] is not None]
        if not pts or not v.get("at"):
            continue
        pub = v["at"]
        t0, n0 = pts[0]
        if n0 > 0 and min(sn) == v.get("s0", min(sn)) and pub >= start:
            f0 = v.get("f0")   # tout 1er relevé, plus tôt le même jour : avant = réparti depuis la sortie, après = mesuré
            if f0 and pub < f0[0] < t0 and 0 < f0[1] <= n0:
                alloc(pub, f0[0], f0[1], pub, key)
                alloc(f0[0], t0, n0 - f0[1], pub, key)
            else:
                alloc(min(pub, t0), t0, n0, pub, key)
        top, tp = n0, t0
        for t, n in pts[1:]:
            if n > top:
                alloc(tp, t, n - top, pub, key)
                top = n
            tp = t
    for k, a in db["accounts"].items():
        for d, n in (a.get("dviews") or {}).items():
            out.setdefault(d, {})[k] = n
            est.get(d, {}).pop(k, None)
    return dict(sorted(out.items())), {d: r for d, r in sorted(est.items()) if r}


def build(db: dict) -> dict:
    """Le fichier lu par la page : compact, trié du plus récent au plus ancien."""
    yday = (datetime.now(TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
    order = jload("report_accounts.json", {}).get("order", [])
    accounts = []
    for k, a in db["accounts"].items():
        fs = a.get("fsnaps", {})
        accounts.append({"k": k, "p": a["p"], "a": a["a"], "name": a.get("name"), "url": a.get("url"),
                         "followers": a.get("followers"), "f1": (a.get("followers") or 0) - fs[yday]
                         if fs.get(yday) is not None and a.get("followers") is not None else None,
                         "count": a.get("count"), "avatar": a.get("avatar"), "found": a.get("found", True)})
    accounts.sort(key=lambda x: order.index(x["k"]) if x["k"] in order else 99)
    videos = []
    for v in db["videos"].values():
        if v.get("gone"):   # supprimée par Lou : plus dans JARVIS (ses vues passées restent dans daily_views)
            continue
        sn = v.get("snaps", {})
        days = sorted(sn)
        cur = sn[days[-1]] if days else [None] * 5
        prev = sn.get((datetime.strptime(days[-1], "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")) if days else None
        d1 = [c - p if c is not None and p is not None else None for c, p in zip(cur, prev)] if prev else None
        videos.append({"p": v["p"], "a": v["a"], "id": v["id"], "url": v.get("url"), "t": v.get("t", ""),
                       "at": v["at"], "dur": round(v["dur"]) if v.get("dur") else None, "th": v.get("th"),
                       "s": cur, "d1": d1, "day": days[-1] if days else None, "r": v.get("r")})
    videos.sort(key=lambda x: -x["at"])
    # Facebook garde la 1re image de la vidéo comme vignette (le quiz y est encore vide) : même publication du robot
    # sur Instagram → on reprend sa vignette.
    ig_th = {x["r"]["key"]: x["th"] for x in videos if x["p"] == "instagram" and x.get("r") and x["r"].get("key") and x["th"]}
    for x in videos:
        if x["p"] == "facebook" and x.get("r") and ig_th.get(x["r"].get("key")):
            x["th"] = ig_th[x["r"]["key"]]
    pubs = {pf: [{"at": r["at"], "k": r.get("kind"), "key": r["key"], "url": r.get("permalink"), "by": r.get("par", "robot")}
                 for r in published_all(pf) if r.get("kind") != "ancien reel" or pf == "ig"]
            for pf in ("ig", "fb")}
    try:
        plan = queue(db)
    except Exception as ex:  # noqa: BLE001 — sans OneDrive (--local) : pas de file
        log(f"file du robot : {ex}")
        plan = None
    dv, dv_est = daily_views(db)
    # estimé = plus d'un quart des vues du compte ce jour-là tombe dans un trou sans relevé (JARVIS les hachure)
    dv_est = {d: {k: x for k, x in r.items() if x * 4 > dv.get(d, {}).get(k, 0)} for d, r in dv_est.items()}
    return {"v": 1, "generated": datetime.now(TZ).isoformat(timespec="seconds"), "day": today(),
            "full": db.get("full_day"), "accounts": accounts, "videos": videos,
            "robot": {"slots": list(slots.IG), "fb_slots": list(slots.FB), "since": "2026-10-08", "ig": pubs["ig"], "fb": pubs["fb"], "queue": plan,
                      # plan Insta figé 7 jours (Lou, 30 oct.) : créneau → {kind, key, title}
                      "ig_plan": jload("ig_plan.json", {}).get("slots", {})},
            "perms": {"ig_views": bool(db.get("perms", {}).get("ig_insights"))},
            "daily_views": dv, "daily_est": {d: r for d, r in dv_est.items() if r},
            "todo": db.get("todo", []) + db.get("quiz_todo", []), "todo_hold": db.get("todo_hold", []), "detect": db.get("detect", []),
            "todo_done": [d for d in db.get("todo_done", []) if time.time() - d["moved"] < 7 * 86400]}


def read_acc(db: dict, key: str, fn):
    """Relève un compte où Lou poste à la main et note s'il a VRAIMENT été lu (ok_at) ou pas (err). Le rangement
    (todo.readable) ne compte que sur les comptes lus : 11 oct., l'Insta @octave.explique était dans la liste mais
    Meta répondait « Cannot find User » à chaque passage → le cheesecake, posté sur TikTok + YouTube, restait
    « à poster » pour toujours en attendant un post Insta que le robot ne pouvait pas voir."""
    p, a = key.split(":", 1)
    acc = db["accounts"].setdefault(key, {"p": p, "a": a})
    try:
        fn()
        acc["ok_at"] = int(time.time())
        acc.pop("err", None)
    except Exception as ex:  # noqa: BLE001
        acc["err"], acc["err_at"] = str(ex)[:300], int(time.time())
        if not acc.get("ok_at"):
            acc["found"] = False
        log(f"{key} : NON LU ({ex})")


QUIZ_TODO = {"folder": "Quiz", "label": "Quiz AXIOM", "tiktok": "axiomofficiel", "youtube": "axiomscienceapp",
             "instagram": "axiomscience.app", "ig_auto": True, "targets": ["tiktok", "youtube"]}


def quiz_todo(db: dict, put) -> None:
    """Lou, 3 nov. : « les quizz doivent être postés partout » → chaque quiz du dossier du robot entre aussi dans « à
    poster » de JARVIS pour le TikTok @axiomofficiel et le YouTube AXIOM (Lou les poste, Insta / Facebook = le robot). Même
    fichier partout. Un quiz validé sur TikTok ET YouTube sort de la liste. db["quiz_todo"] (pas db["todo"] : le robot
    lit celui-là pour ses spoufs et le rangement 00 / 01 ne touche jamais au dossier des quiz)."""
    import onedrive as od
    import robot as rb
    files = {f["name"]: f for f in rb.quiz_files()}
    mk = todo.marks(log) or {}
    ths, caps = db.setdefault("quiz_th", {}), db.setdefault("quiz_caps", {})
    out, up = [], []
    for name in sorted(files):
        m = re.match(r"^(\d{8}-\d{4}-[\w-]+)\.mp4$", name)
        if not m or f"{m.group(1)}.txt" not in files:
            continue
        key, f = m.group(1), files[name]
        posts = todo.with_marks({}, [f["id"]], mk).get(f["id"], {})
        if all(posts.get(p) for p in QUIZ_TODO["targets"]):
            continue
        if f["id"] not in caps:
            try:
                caps[f["id"]] = od.read_text(files[f"{key}.txt"]["id"]).strip()
            except Exception as ex:  # noqa: BLE001
                log(f"légende du quiz {key} : {ex}")
        jpg = files.get(f"{key}.jpg")
        if jpg and f["id"] not in ths and not LOCAL:
            try:
                got = todo.thumb({"id": f["id"], "cover_id": jpg["id"]}, WORK)
                if got:
                    up.append((got, f"jarvis/todo/quiz-{f['id'].replace('!', '_')}.jpg", "image/jpeg", 31536000, f["id"]))
            except Exception as ex:  # noqa: BLE001
                log(f"miniature du quiz {key} : {ex}")
        cap = caps.get(f["id"]) or ""
        out.append({"id": f["id"], "title": clean(cap.splitlines()[0] if cap else "", 90) or "Quiz " + key.split("-", 2)[-1],
                    "name": name, "real": rb.QUIZ_DIR, "sub": None, **QUIZ_TODO,
                    "dur": round((f.get("video") or {}).get("duration", 0) / 1000, 1) or None,
                    "added": int(datetime.fromisoformat(f["createdDateTime"].replace("Z", "+00:00")).timestamp()),
                    "web": f.get("webUrl"), "mini": (jpg or {}).get("webUrl"), "caption": cap or None,
                    "posts": posts, "blind": []})
    if up:
        urls = put([(p, path, ct, age) for p, path, ct, age, _ in up])
        for p, path, ct, age, iid in up:
            if path in urls:
                ths[iid] = urls[path]
    for it in out:
        it["th"] = ths.get(it["id"])
    keep = {it["id"] for it in out}
    for d in (ths, caps):
        for k in [k for k in d if k not in keep]:
            del d[k]
    db["quiz_todo"] = out
    log(f"quiz à poster sur TikTok / YouTube : {len(out)}")


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    renomme.applique()   # comptes renommés par Lou (11 nov. : @maths.expliques → @contre.calcul), avant toute lecture de l'état
    db = jload("report_db.json", {"accounts": {}, "videos": {}})
    db.setdefault("accounts", {})
    db.setdefault("videos", {})
    mig = STATE / "snap_times.json"   # une fois (30 oct.) : heure des relevés d'avant, tirée de l'historique git de l'état
    if mig.exists():
        times = json.loads(mig.read_text(encoding="utf-8"))
        for k, v in db["videos"].items():
            if v.get("snaps"):
                v.setdefault("s0", min(v["snaps"]))
                st = v.setdefault("st", {})
                for d, t in (times.get(k) or {}).items():
                    if d in v["snaps"]:
                        st.setdefault(d, t)
        mig.unlink()
        log(f"heures des relevés d'avant reprises ({len(times)} vidéos)")
    mig = STATE / "f0_times.json"   # une fois (10 nov.) : tout 1er relevé des vidéos entrées dans le suivi ce jour-là
    if mig.exists():
        firsts = json.loads(mig.read_text(encoding="utf-8"))
        for k, f in firsts.items():
            if k in db["videos"] and not db["videos"][k].get("f0"):
                db["videos"][k]["f0"] = f
        mig.unlink()
        log(f"1ers relevés repris ({len(firsts)} vidéos)")
    cfg = ensure_targets(jload("report_accounts.json", {"tiktok": []}))
    robot = robot_marks()
    for name, f in (("Instagram", lambda: instagram(db, robot)), ("Facebook", lambda: facebook(db, robot))):
        try:
            f()
        except Exception as ex:  # noqa: BLE001
            log(f"{name} : {ex}")
    # Comptes de Lou (TikTok, YouTube, Insta à la main) : relevés au rapport du matin seulement, pour les stats
    # (onglet Stats de JARVIS). Depuis le 12 oct. ~21:45, plus de relevé à chaque passage : « publiée » = ce que Lou
    # valide dans JARVIS (Lou : « plus de robot qui va regarder tous les comptes ») — avant, ils étaient relus après
    # chaque créneau pour reconnaître ses posts.
    if not META_ONLY:
        for h in cfg.get("instagram", []):
            read_acc(db, f"instagram:{h}", lambda h=h: instagram_other(db, h))
        for h in cfg.get("tiktok", []):
            read_acc(db, f"tiktok:{h}", lambda h=h: tiktok_account(db, h))
        for h, cid in (cfg.get("youtube") or {}).items():
            read_acc(db, f"youtube:{h}", lambda h=h, cid=cid: youtube(db, h, cid))
    else:
        # Lou, 2 nov. 2026 : « les stats indiquées ne sont pas du tout les vraies stats ». Relus le matin seulement, ses
        # comptes avaient 0 vue « aujourd'hui » et une moitié de « hier ». Depuis, l'Insta et les TikTok (vidéos de
        # moins de 3 jours) sont relus à chaque passage meta (après chaque créneau, 6 fois par jour). TikTok
        # @chadsciences et YouTube ont leurs vraies vues dans JARVIS (api/vues.js : Studios, relevé horaire) ; YouTube
        # reste relu le matin ici. Aucune reconnaissance de post : « publiée » = validé par Lou dans JARVIS.
        for h in cfg.get("instagram", []):
            read_acc(db, f"instagram:{h}", lambda h=h: instagram_other(db, h))
        for h in cfg.get("tiktok", []):
            read_acc(db, f"tiktok:{h}", lambda h=h: tiktok_account(db, h))
        if VUES_ONLY:
            tiktok_stats(db, recent=True, days=7, gap=45 * 60)
        else:
            tiktok_stats(db, recent=True)
    if not META_ONLY:
        tiktok_stats(db)
        db["full_day"] = today()
    if VUES_ONLY:
        db["vues_at"] = int(time.time())
        thumbs(db)
        rep = build(db)
        jsave("report_db.json", db)
        out = WORK / "report.json"
        out.write_text(json.dumps(rep, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        log(f"relevé horaire : {len(rep['videos'])} vidéos, {out.stat().st_size // 1024} Ko")
        if not LOCAL:
            try:  # stockage JARVIS refusé (quota Upstash dépassé le 10 nov.) : les relevés restent dans report_db.json
                blob_put([(out, "jarvis/report.json", "application/json", 60)])
            except Exception as ex:  # noqa: BLE001
                log(f"relevé horaire gardé dans l'état, pas envoyé à JARVIS : {str(ex)[-160:]}")
        return
    try:  # les vidéos finies à poster (OneDrive) ; au relevé du matin, celles vues en ligne sont rangées
        todo.run(db, WORK, full=not META_ONLY, blob_put=(lambda f: {}) if LOCAL else blob_put, log=log, ig_media=IG_MEDIA)
    except Exception as ex:  # noqa: BLE001
        log(f"à poster : {ex}")
    try:
        quiz_todo(db, (lambda f: {}) if LOCAL else blob_put)
    except Exception as ex:  # noqa: BLE001
        log(f"quiz à poster : {ex}")
    thumbs(db)
    rep = build(db)
    jsave("report_db.json", db)  # après build : il y garde les titres des quiz en file
    out = WORK / "report.json"
    out.write_text(json.dumps(rep, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"rapport : {len(rep['videos'])} vidéos, {len(rep['accounts'])} comptes, {out.stat().st_size // 1024} Ko")
    if not LOCAL:
        urls = blob_put([(out, "jarvis/report.json", "application/json", 60)])
        log(f"envoyé : {urls.get('jarvis/report.json')}")


if __name__ == "__main__":
    main()
