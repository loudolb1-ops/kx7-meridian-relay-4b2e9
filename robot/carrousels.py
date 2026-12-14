"""Carrousels AXIOM sur Instagram @axiomscience.app (Lou, yes du 14/12/2026 ~21:40 : « tu peux lancer la prod et
automatiser le process » ; process C:\\dev\\claude-kit\\process\\PROCESS_carrousels_axiom.md § 1 et § 10).

Le PC livre chaque carrousel (C:\\dev\\claude-kit\\carrousels\\outils\\livre.py) dans OneDrive
« AXIOM acquisition/_robot Insta (ne pas toucher)/carrousels/<AAAAMMJJ-HHMM-id>/ » : 01.jpg … NN.jpg (4:5, 1080 × 1350,
10 au plus) + légende.txt (une ligne). Le nom du dossier donne l'heure de Paris du post.

À chaque passage du robot en mode slot (réveils QStash : 13:30 dans robot-insta-1530-2230, 19:00 dans robot-insta-0800),
un carrousel est publié s'il est dû : son heure est passée depuis moins de LATE_MIN minutes (ou dans EARLY_MIN minutes).
Au-delà, il est sauté et noté « RATÉ » dans le journal (jamais en rafale, jamais sur le créneau d'une vidéo).
Graph v25.0 : un conteneur par image (image_url = lien direct OneDrive, is_carousel_item), puis le conteneur
CAROUSEL (children, caption), puis /media_publish. Un carrousel = un post (clé = son id, state/published_igc.json),
même si son dossier est re-livré à une autre heure. Les vidéos du robot (published_ig.json, DAY_CAP, créneaux, plan
figé) ne changent pas : les carrousels ont leur registre à eux.

python robot/robot.py carrousel            publie les carrousels dus (comme le fait le mode slot)
python robot/robot.py carrousel --dry      essai à blanc : conteneurs créés pour le PROCHAIN carrousel, SANS /media_publish
python robot/robot.py carrousel --dry --id <id>   même chose pour ce carrousel-là (--tous : tous ceux à venir)
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

import meta
import onedrive as od
import slots

TZ = slots.TZ
STATE = Path(__file__).resolve().parents[1] / "state"
DIR = "AXIOM acquisition/_robot Insta (ne pas toucher)/carrousels"
NAME = re.compile(r"^(\d{8})-(\d{4})-(.+)$")
EARLY_MIN = 10   # QStash part à la minute pile ; GitHub met 1 à 3 min à démarrer
LATE_MIN = 25    # jamais au créneau vidéo suivant (19:30 après un carrousel de 19:00)
FILE = "published_igc.json"


def _load(name: str, default):
    p = STATE / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def _save(name: str, data):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / name).write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def published() -> list[dict]:
    return _load(FILE, [])


def folders() -> list[dict]:
    """Les dossiers livrés, avec leur heure de Paris, du plus ancien au plus récent."""
    root = od.by_path(DIR)
    if not root:
        return []
    out = []
    for it in od.children(root["id"]):
        m = NAME.match(it.get("name", ""))
        if "folder" not in it or not m:
            continue
        try:
            at = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M").replace(tzinfo=TZ)
        except ValueError:
            continue
        out.append({"name": it["name"], "item_id": it["id"], "id": m.group(3), "at": at})
    return sorted(out, key=lambda f: f["at"])


def contents(f: dict) -> tuple[list[dict], str]:
    """(images 01.jpg … dans l'ordre, légende)."""
    kids = od.children(f["item_id"])
    imgs = sorted((k for k in kids if re.fullmatch(r"\d\d\.jpe?g", k.get("name", ""), re.I)), key=lambda k: k["name"])
    leg = next((k for k in kids if k.get("name", "").lower() in ("légende.txt", "legende.txt")), None)
    cap = od.read_text(leg["id"]).replace("\ufeff", "").strip() if leg else ""
    return imgs, cap


def publish(f: dict, dry: bool, log) -> dict:
    imgs, cap = contents(f)
    if not 2 <= len(imgs) <= 10:
        raise RuntimeError(f"{len(imgs)} image(s) dans {f['name']} : Instagram veut 2 à 10 images")
    if not cap:
        raise RuntimeError(f"pas de légende.txt dans {f['name']}")
    urls = [od.download_url(k["id"]) for k in imgs]   # liens directs (~1 h) : Instagram va les chercher
    return meta.instagram_carousel(urls, cap[:2200], dry=dry)


def serve(dry: bool, log, now: datetime | None = None, only: str | None = None, tous: bool = False) -> int:
    """Publie ce qui est dû (ou, à blanc, le carrousel demandé / le prochain). Renvoie le nombre publié (ou essayé à blanc)."""
    now = now or datetime.now(TZ)
    done = {r.get("key") for r in published()}
    fs = folders()
    if dry:
        avenir = [f for f in fs if f["id"] not in done and f["at"] >= now - timedelta(minutes=LATE_MIN)]
        pick = [f for f in fs if f["id"] == only] if only else (avenir if tous else avenir[:1])
        if not pick:
            log("(à blanc) carrousels : aucun dossier à essayer" + (f" (id {only} introuvable)" if only else ""))
            return 0
        for f in pick:
            res = publish(f, True, log)
            log(f"(à blanc) Instagram accepterait le carrousel {f['id']} prévu {f['at']:%d/%m %H:%M} : {res}")
        return len(pick)
    n = 0
    for f in fs:
        if f["id"] in done:
            continue
        late = now - f["at"]
        if late < -timedelta(minutes=EARLY_MIN):
            continue                                   # pas encore l'heure
        if late > timedelta(minutes=LATE_MIN):
            missed = _load("igc_rates.json", {})
            if f["id"] not in missed:                  # signalé une fois, jamais publié en retard
                missed[f["id"]] = {"prevu": f["at"].strftime("%Y-%m-%d %H:%M"), "vu": now.strftime("%Y-%m-%d %H:%M")}
                _save("igc_rates.json", missed)
                log(f"CARROUSEL RATÉ {f['id']} (prévu {f['at']:%d/%m %H:%M}, aucun passage du robot à l'heure) : non publié")
            continue
        err = None
        for essai in range(2):
            try:
                res = publish(f, False, log)
                break
            except meta.AccountDown as ex:
                log(f"Instagram COUPÉ (carrousel {f['id']}) : {ex}")
                return n
            except Exception as ex:  # noqa: BLE001
                err = ex
                log(f"ÉCHEC carrousel {f['id']} (essai {essai + 1}/2) : {str(ex)[:300]}")
                time.sleep(20)
        else:
            continue
        recs = [r for r in published() if r.get("key") != f["id"]]
        recs.append({"key": f["id"], "kind": "carrousel", "folder": f["name"], "slot": f["at"].strftime("%Y-%m-%d %H:%M"), **res})
        _save(FILE, recs)
        log(f"PUBLIÉ Instagram carrousel {f['id']} → {res.get('permalink')}")
        n += 1
    return n
