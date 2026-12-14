"""Lecture des posts publics d'autres comptes Instagram (pro / créateur) par l'API « business discovery » de Meta,
avec le jeton de Page d'AXIOM (secrets IG_TOKEN, IG_USER_ID). Lancé par .github/workflows/decouverte.yml (à la main).
Entrées (variables d'environnement) : COMPTES = noms séparés par des espaces, N = posts par compte.
Sortie : decouverte/<nom>.json (profil + posts : légende, type, likes, commentaires, date, lien, images des carrousels)."""
import json, os, re
from pathlib import Path
import requests

GRAPH = "https://graph.facebook.com/v25.0"
TOK, UID = os.environ["IG_TOKEN"], os.environ["IG_USER_ID"]
N = max(1, min(int(os.environ.get("N") or 30), 100))
OUT = Path("decouverte"); OUT.mkdir(exist_ok=True)
MEDIA = "id,caption,media_type,media_product_type,media_url,thumbnail_url,permalink,timestamp,like_count,comments_count"
CHILD = "children{media_type,media_url,thumbnail_url}"

def appel(nom, champs_media, apres=None):
    lim = f".limit({min(N, 50)})" + (f".after({apres})" if apres else "")
    f = f"business_discovery.username({nom}){{username,name,biography,followers_count,media_count,media{lim}{{{champs_media}}}}}"
    r = requests.get(f"{GRAPH}/{UID}", params={"fields": f, "access_token": TOK}, timeout=60)
    d = r.json()
    if "error" in d:
        raise RuntimeError(d["error"].get("message", "erreur")[:300])
    return d["business_discovery"]

for nom in (os.environ.get("COMPTES") or "").split():
    nom = nom.lstrip("@")
    if not re.fullmatch(r"[A-Za-z0-9._]{1,30}", nom):
        print("nom refusé :", nom); continue
    try:
        try:
            bd = appel(nom, MEDIA + "," + CHILD); champs = MEDIA + "," + CHILD
        except RuntimeError:
            bd = appel(nom, MEDIA); champs = MEDIA
        posts = list(bd.get("media", {}).get("data", []))
        suivant = bd.get("media", {}).get("paging", {}).get("cursors", {}).get("after")
        while len(posts) < N and suivant:
            b2 = appel(nom, champs, suivant)
            posts += b2.get("media", {}).get("data", [])
            suivant = b2.get("media", {}).get("paging", {}).get("cursors", {}).get("after")
            if not b2.get("media", {}).get("paging", {}).get("next"):
                break
        bd["media"] = posts[:N]
        (OUT / f"{nom}.json").write_text(json.dumps(bd, ensure_ascii=False, indent=1), encoding="utf-8")
        print(nom, ":", len(bd["media"]), "posts,", bd.get("followers_count"), "abonnés")
    except Exception as e:
        (OUT / f"{nom}.json").write_text(json.dumps({"erreur": str(e)}, ensure_ascii=False), encoding="utf-8")
        print(nom, ": ERREUR", str(e)[:200])
