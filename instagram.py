"""Publicación automática del carrusel diario en Instagram (API oficial de Meta, gratuita).

Pasos:
  python instagram.py stage     copia el carrusel de Instagram a docs/ig/<fecha>/ en JPG (la API exige
                                imágenes JPG en una dirección pública: las sirve GitHub Pages).
  python instagram.py publish   crea el carrusel en Instagram con esas imágenes y el texto, y lo publica.
                                Sin IG_AUTOPUBLISH=true solo hace un ensayo (no publica nada).
  python instagram.py refresh   renueva el token (dura 60 días) y lo deja en IG_TOKEN_FILE.

Variables: IG_ACCESS_TOKEN (secret), IG_USER_ID (opcional), IG_AUTOPUBLISH, SITE_URL, IG_API_VERSION.
El token nunca se escribe en los logs.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
API = "https://graph.instagram.com"       # token de "inicio de sesión con Instagram" (IGA…)
API_FB = "https://graph.facebook.com"     # token de "inicio de sesión unificado" (EAA…)
KEEP_DAYS = 3  # carpetas docs/ig/<fecha> que se conservan
DEFAULT_SITE = "https://nexoratecnologia.github.io/ofertas/"
log = logging.getLogger("instagram")


class IgError(Exception):
    pass


def today_ar() -> dt.date:
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)).date()


def ig_dir(root: Path, day: dt.date) -> Path:
    return root / "docs" / "ig" / day.isoformat()


# ---------------------------------------------------------------------------- stage


def stage(root: Path, day: dt.date) -> list[Path]:
    """Convierte carousel/instagram/images/*.png a JPG en docs/ig/<fecha>/ y copia el caption."""
    from PIL import Image

    src = root / "carousel" / "instagram" / "images"
    cap = root / "carousel" / "instagram" / "caption.txt"
    pngs = sorted(src.glob("*.png"))
    if not pngs or not cap.exists():
        raise IgError("no hay carrusel de Instagram generado (carousel/instagram/)")
    if not 2 <= len(pngs) <= 10:
        raise IgError(f"un carrusel de Instagram lleva de 2 a 10 imágenes y hay {len(pngs)}")
    out = ig_dir(root, day)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    files = []
    for i, p in enumerate(pngs, 1):
        dest = out / f"{i:02d}.jpg"
        with Image.open(p) as im:
            im.convert("RGB").save(dest, "JPEG", quality=88, optimize=True, progressive=True)
        files.append(dest)
    shutil.copy(cap, out / "caption.txt")
    # Limpieza: solo quedan los últimos KEEP_DAYS días
    base = root / "docs" / "ig"
    days = sorted(d for d in base.iterdir() if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name))
    for d in days[:-KEEP_DAYS]:
        shutil.rmtree(d, ignore_errors=True)
    log.info("Instagram: %d imágenes listas en %s", len(files), out.relative_to(root))
    return files


# ---------------------------------------------------------------------------- API


class IgClient:
    def __init__(self, token: str, version: str = "", opener=None, user_id: str = ""):
        token = (token or "").strip().strip("'\"").strip()  # tolera espacios, saltos de línea o comillas al pegar
        if not token:
            raise IgError("falta IG_ACCESS_TOKEN")
        self.token = token
        self.unified = token.startswith("EAA")
        self.uid = (user_id or "").strip()
        if self.unified and not self.uid:
            raise IgError("con el token de inicio de sesión unificado (EAA…) falta la variable IG_USER_ID")
        self.base = (API_FB if self.unified else API) + (f"/{version.strip('/')}" if version else "")
        self.open = opener or urllib.request.urlopen

    def _call(self, method: str, path: str, params: dict | None = None) -> dict:
        params = dict(params or {})
        params["access_token"] = self.token
        data = urllib.parse.urlencode(params)
        if method == "GET":
            req = urllib.request.Request(f"{self.base}/{path}?{data}")
        else:  # el token va en el cuerpo, no en la URL
            req = urllib.request.Request(f"{self.base}/{path}", data=data.encode(), method="POST")
        try:
            with self.open(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                err = json.loads(e.read().decode("utf-8")).get("error", {})
                msg = err.get("error_user_msg") or err.get("message") or ""
            except Exception:
                msg = ""
            raise IgError(f"{method} {path.split('?')[0]}: HTTP {e.code} {msg}".strip()) from None
        except urllib.error.URLError as e:
            raise IgError(f"{method} {path}: sin conexión ({e.reason})") from None

    def me(self) -> dict:
        if self.unified:
            r = self._call("GET", self.uid, {"fields": "id,username"})
            return {"user_id": r.get("id"), "username": r.get("username")}
        return self._call("GET", "me", {"fields": "user_id,username"})

    def user_id(self) -> str:
        return self.uid or str(self.me()["user_id"])

    def recent_media(self, uid: str, n=5) -> list[dict]:
        return self._call("GET", f"{uid}/media", {"fields": "caption,timestamp", "limit": n}).get("data", [])

    def wait_ready(self, cid: str, tries=20, pause=5.0, sleep=time.sleep):
        for _ in range(tries):
            st = self._call("GET", cid, {"fields": "status_code"}).get("status_code")
            if st == "FINISHED":
                return
            if st in ("ERROR", "EXPIRED"):
                raise IgError(f"Instagram rechazó el contenido ({st})")
            sleep(pause)
        raise IgError("Instagram tardó demasiado en procesar las imágenes")

    def publish_carousel(self, uid: str, urls: list[str], caption: str, sleep=time.sleep) -> str:
        children = []
        for u in urls:
            r = self._call("POST", f"{uid}/media", {"image_url": u, "is_carousel_item": "true"})
            children.append(r["id"])
        for c in children:
            self.wait_ready(c, sleep=sleep)
        r = self._call("POST", f"{uid}/media", {"media_type": "CAROUSEL", "children": ",".join(children),
                                                "caption": caption})
        self.wait_ready(r["id"], sleep=sleep)
        return self._call("POST", f"{uid}/media_publish", {"creation_id": r["id"]})["id"]

    def refresh(self) -> dict:
        if self.unified:
            return {}  # el token unificado no se renueva por esta vía (según la configuración, no vence)
        return self._call("GET", "refresh_access_token", {"grant_type": "ig_refresh_token"})


def wait_public(urls: list[str], tries=30, pause=20.0, opener=None, sleep=time.sleep):
    """Espera a que GitHub Pages sirva las imágenes (el deploy tarda unos minutos)."""
    opener = opener or urllib.request.urlopen
    pending = list(urls)
    for _ in range(tries):
        still = []
        for u in pending:
            try:
                with opener(urllib.request.Request(u, method="HEAD"), timeout=30) as r:
                    if r.status != 200 or "image/jpeg" not in (r.headers.get("Content-Type") or ""):
                        still.append(u)
            except Exception:
                still.append(u)
        if not still:
            return
        pending = still
        sleep(pause)
    raise IgError(f"las imágenes no están publicadas en la web todavía ({len(pending)} faltan)")


def _day_ar(ts: str) -> dt.date | None:
    """'2026-12-03T15:10:00+0000' -> fecha en Argentina (UTC-3)."""
    try:
        t = dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z")
    except (TypeError, ValueError):
        return None
    return (t.astimezone(dt.timezone.utc) - dt.timedelta(hours=3)).date()


def publish(root: Path, day: dt.date, env=None, client=None, opener=None, sleep=time.sleep,
            today: dt.date | None = None) -> str:
    env = os.environ if env is None else env
    folder = ig_dir(root, day)
    jpgs = sorted(folder.glob("*.jpg"))
    cap_file = folder / "caption.txt"
    if not jpgs or not cap_file.exists():
        raise IgError(f"no hay carrusel preparado para {day.isoformat()} en docs/ig/")
    caption = cap_file.read_text(encoding="utf-8").strip()
    if len(caption) > 2200:
        raise IgError("el texto supera los 2200 caracteres que permite Instagram")
    site = (env.get("SITE_URL") or DEFAULT_SITE).rstrip("/") + "/"
    urls = [f"{site}ig/{day.isoformat()}/{f.name}" for f in jpgs]
    if (env.get("IG_AUTOPUBLISH") or "").strip().lower() != "true":
        log.info("Instagram: ensayo (IG_AUTOPUBLISH no está en true). Se publicaría un carrusel de %d imágenes:",
                 len(urls))
        for u in urls:
            log.info("  %s", u)
        if not (client or env.get("IG_ACCESS_TOKEN")):
            return "dry-run"
        # Con token: verifica la conexión y que la web sirva las imágenes, sin publicar.
        client = client or IgClient(env.get("IG_ACCESS_TOKEN", ""), env.get("IG_API_VERSION", ""), user_id=env.get("IG_USER_ID", ""))
        me = client.me()
        log.info("Instagram: token válido para @%s (id %s).", me.get("username", "?"), me.get("user_id", "?"))
        wait_public(urls, opener=opener, sleep=sleep)
        log.info("Instagram: las %d imágenes ya se ven en la web. Todo listo para publicar.", len(urls))
        return "dry-run"
    client = client or IgClient(env.get("IG_ACCESS_TOKEN", ""), env.get("IG_API_VERSION", ""), user_id=env.get("IG_USER_ID", ""))
    uid = (env.get("IG_USER_ID") or "").strip() or client.user_id()
    recent = client.recent_media(uid)
    # El tema se repite día por medio: se compara el texto completo (la lista de productos cambia cada día).
    norm = lambda t: " ".join(t.split())
    if any(norm(m.get("caption") or "") == norm(caption) for m in recent):
        log.info("Instagram: este carrusel ya estaba publicado; no se repite.")
        return "already"
    # Un carrusel de Zuplia por día: si hoy ya se publicó uno (por ejemplo, a mano), el automático espera a mañana.
    today = today or today_ar()
    forced = (env.get("IG_FORCE") or "").strip().lower() == "true"
    if not forced and any(_day_ar(m.get("timestamp")) == today and "Zuplia" in (m.get("caption") or "")
                          for m in recent):
        log.info("Instagram: hoy ya se publicó un carrusel de Zuplia; este queda para otro día.")
        return "today-done"
    wait_public(urls, opener=opener, sleep=sleep)
    media_id = client.publish_carousel(uid, urls, caption, sleep=sleep)
    log.info("Instagram: carrusel publicado (id %s).", media_id)
    return media_id


def refresh(env=None, client=None) -> int:
    env = os.environ if env is None else env
    client = client or IgClient(env.get("IG_ACCESS_TOKEN", ""), env.get("IG_API_VERSION", ""), user_id=env.get("IG_USER_ID", ""))
    data = client.refresh()
    if getattr(client, "unified", False):
        log.info("Instagram: token de inicio de sesión unificado; no usa la renovación de 60 días.")
        return -1
    token = data.get("access_token")
    if not token:
        raise IgError("Instagram no devolvió un token nuevo")
    out = env.get("IG_TOKEN_FILE")
    if out:
        Path(out).write_text(token, encoding="utf-8")
    days = int(data.get("expires_in", 0)) // 86400
    log.info("Instagram: token renovado (vence en %d días).", days)
    return days


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Carrusel diario en Instagram")
    ap.add_argument("action", choices=["stage", "publish", "refresh"])
    ap.add_argument("--date", help="AAAA-MM-DD (por defecto, hoy en Argentina)")
    ap.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    day = dt.date.fromisoformat(a.date) if a.date else today_ar()
    try:
        if a.action == "stage":
            stage(Path(a.root), day)
        elif a.action == "publish":
            publish(Path(a.root), day)
        else:
            refresh()
    except IgError as e:
        log.error("Instagram: %s", e)
        if os.environ.get("GITHUB_ACTIONS"):
            print(f"::error::Instagram: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
