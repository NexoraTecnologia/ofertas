#!/usr/bin/env python3
"""
Ofertas del Día — automatizador de ofertas de Mercado Libre Argentina.

Comandos:
  python main.py                         Actualiza la web (docs/) con ofertas reales.
  python main.py --carousel              Actualiza la web y genera el carrusel diario.
  python main.py --demo                  Todo con datos ficticios, sin internet.
  python main.py --validate              Valida configuración y archivos.
  python main.py --import-affiliates F   Importa links afiliados desde un CSV.
  python main.py --check-api             Prueba si la API de Mercado Libre responde.
  python main.py --ml-auth-url           Muestra la URL para autorizar la app (OAuth).
  python main.py --ml-exchange-code C    Canjea el código OAuth por un refresh token.

Fuentes de productos (modo real):
  1. products.csv (curaduría manual) — siempre disponible.
  2. API oficial (opcional, ML_API_ENABLED=true) — top de más vendidos por categoría.
     Solo debe activarse después de que --check-api confirme que funciona.

Los links afiliados NUNCA se fabrican: solo se usan los que el usuario genera en su
panel de Afiliados y Creadores y carga en affiliate_links.json / affiliate_queue.csv.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import html
import io
import json
import logging
import math
import os
import random
import re
import shutil
import socket
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("ofertas")

ROOT = Path(__file__).resolve().parent
API_BASE = "https://api.mercadolibre.com"
AUTH_BASE = "https://auth.mercadolibre.com.ar"
SITE_ID = "MLA"
SLIDE_W, SLIDE_H = 1080, 1920
USER_AGENT = "ofertas-del-dia-bot/1.0"

# ----------------------------------------------------------------------------
# Tiempo (siempre hora de Argentina, nunca la del visitante)
# ----------------------------------------------------------------------------


def _ar_tz() -> dt.tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("America/Argentina/Buenos_Aires")
    except Exception:  # Windows sin el paquete tzdata: Argentina es UTC-3 fijo (sin horario de verano).
        return dt.timezone(dt.timedelta(hours=-3), "ART")


AR_TZ = _ar_tz()
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
         "septiembre", "octubre", "noviembre", "diciembre"]


def now_ar() -> dt.datetime:
    return dt.datetime.now(AR_TZ)


def fecha_larga(d: dt.datetime) -> str:
    return f"{DIAS[d.weekday()]} {d.day} de {MESES[d.month - 1]} de {d.year}"


def hora(d: dt.datetime) -> str:
    return f"{d.hour:02d}:{d.minute:02d}"


# ----------------------------------------------------------------------------
# Configuración (variables de entorno, opcionalmente desde .env)
# ----------------------------------------------------------------------------

# clave editorial -> (etiqueta visible, prioridad editorial por defecto 0..1)
# OJO: la prioridad es una decisión EDITORIAL/comercial, no el porcentaje de comisión.
CATEGORIES = {
    "indumentaria": ("Indumentaria", 1.00),
    "belleza": ("Belleza", 0.95),
    "hogar": ("Hogar", 0.90),
    "consumo": ("Consumo masivo", 0.85),
    "deportes": ("Deportes", 0.85),
    "accesorios": ("Accesorios", 0.75),
    "electronica": ("Electrónica", 0.50),
    "otros": ("Otros", 0.40),
}

DEFAULT_QUERIES = (
    "indumentaria: zapatillas, ropa deportiva, camperas, jeans; "
    "belleza: maquillaje, skincare, perfumes; "
    "hogar: organizadores, decoración, utensilios de cocina, herramientas de hogar; "
    "consumo: productos de limpieza; "
    "deportes: accesorios fitness, productos para entrenamiento; "
    "accesorios: mochilas, accesorios de moda; "
    "electronica: auriculares, teclados, accesorios tecnológicos"
)

DEFAULT_WEIGHTS = {"discount": 35, "category": 25, "price": 10, "image": 10,
                   "stock": 5, "popularity": 5, "quality": 5, "affiliate": 5}

DEFAULT_AFFILIATE_DOMAINS = "mercadolibre.com.ar,mercadolibre.com,meli.la"
DEFAULT_EXCLUDE = "usado,reacondicionado,repuesto,réplica,replica"


def load_dotenv(path: Path) -> None:
    """Carga KEY=VALUE de un .env local sin pisar variables ya definidas."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


@dataclass
class Config:
    min_discount: float = 30.0
    max_discount: float = 85.0
    suspicious_discount: float = 75.0
    queries: list = field(default_factory=list)          # [(término, categoría editorial)]
    category_priority: dict = field(default_factory=dict)
    category_max_share: dict = field(default_factory=dict)
    weights: dict = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    exclude_keywords: list = field(default_factory=list)
    site_title: str = "Ofertas del Día"
    site_url: str = ""
    max_web_offers: int = 40
    carousel_size: int = 5
    carousel_min: int = 3
    repeat_after_days: int = 0      # 0 = nunca repetir
    seen_retention_days: int = 0    # 0 = conservar siempre (con tope de entradas)
    seen_max_entries: int = 5000
    manual_max_age_days: int = 7
    price_sweet_spot: float = 60000.0
    affiliate_domains: list = field(default_factory=list)
    affiliate_params: str = ""
    api_enabled: bool = False
    ml_client_id: str = ""
    ml_client_secret: str = ""
    ml_refresh_token: str = ""
    ml_redirect_uri: str = ""
    refresh_token_file: str = ""
    http_timeout: float = 15.0
    http_retries: int = 3
    max_requests: int = 400
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


def _num(env, key, default, errors, cast=float, lo=None, hi=None):
    raw = env.get(key, "")
    if str(raw).strip() == "":
        return default
    try:
        val = cast(str(raw).strip())
    except ValueError:
        errors.append(f"{key}: '{raw}' no es un número válido")
        return default
    if (lo is not None and val < lo) or (hi is not None and val > hi):
        errors.append(f"{key}: {val} fuera de rango [{lo}, {hi}]")
        return default
    return val


def parse_kv(text: str, key_name: str, errors: list, valid_keys=None) -> dict:
    """'a=1, b=0.5' -> {'a': 1.0, 'b': 0.5}"""
    out = {}
    for part in (text or "").split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            errors.append(f"{key_name}: '{part}' debe tener formato clave=valor")
            continue
        k, v = (s.strip() for s in part.split("=", 1))
        if valid_keys is not None and k not in valid_keys:
            errors.append(f"{key_name}: clave desconocida '{k}'")
            continue
        try:
            out[k] = float(v)
        except ValueError:
            errors.append(f"{key_name}: valor inválido '{v}' para '{k}'")
    return out


def parse_queries(text: str, errors: list) -> list:
    """'indumentaria: zapatillas, jeans; belleza: perfumes' -> [(término, categoría)]"""
    out, seen = [], set()
    for group in (text or "").split(";"):
        group = group.strip()
        if not group:
            continue
        if ":" in group:
            cat, terms = group.split(":", 1)
            cat = cat.strip().lower()
        else:
            cat, terms = "otros", group
        if cat not in CATEGORIES:
            errors.append(f"QUERIES: categoría desconocida '{cat}'. Válidas: {', '.join(CATEGORIES)}")
            continue
        for term in terms.split(","):
            term = term.strip()
            if term and term.lower() not in seen:
                seen.add(term.lower())
                out.append((term, cat))
    return out


def load_config(env=None) -> Config:
    env = os.environ if env is None else env
    errors, warnings = [], []
    c = Config()
    c.min_discount = _num(env, "MIN_DISCOUNT", 30.0, errors, lo=1, hi=99)
    c.max_discount = _num(env, "MAX_DISCOUNT", 85.0, errors, lo=1, hi=99)
    c.suspicious_discount = _num(env, "SUSPICIOUS_DISCOUNT", 75.0, errors, lo=1, hi=99)
    if c.min_discount >= c.max_discount:
        errors.append(f"MIN_DISCOUNT ({c.min_discount}) debe ser menor que MAX_DISCOUNT ({c.max_discount})")
    c.queries = parse_queries(env.get("QUERIES") or DEFAULT_QUERIES, errors)
    c.category_priority = {k: v[1] for k, v in CATEGORIES.items()}
    c.category_priority.update(parse_kv(env.get("CATEGORY_PRIORITIES", ""), "CATEGORY_PRIORITIES", errors, CATEGORIES))
    c.category_max_share = parse_kv(env.get("CATEGORY_MAX_SHARE", "electronica=0.2"), "CATEGORY_MAX_SHARE", errors, CATEGORIES)
    c.weights.update(parse_kv(env.get("SCORE_WEIGHTS", ""), "SCORE_WEIGHTS", errors, DEFAULT_WEIGHTS))
    c.exclude_keywords = [w.strip().lower() for w in (env.get("EXCLUDE_KEYWORDS") or DEFAULT_EXCLUDE).split(",") if w.strip()]
    c.site_title = (env.get("SITE_TITLE") or "Ofertas del Día").strip()
    c.site_url = (env.get("SITE_URL") or "").strip()
    if c.site_url and not c.site_url.startswith("https://"):
        errors.append("SITE_URL debe empezar con https://")
    c.max_web_offers = _num(env, "MAX_WEB_OFFERS", 40, errors, int, 1, 200)
    c.carousel_size = _num(env, "CAROUSEL_SIZE", 5, errors, int, 1, 10)
    c.carousel_min = _num(env, "CAROUSEL_MIN", 3, errors, int, 1, 10)
    if c.carousel_min > c.carousel_size:
        errors.append("CAROUSEL_MIN no puede ser mayor que CAROUSEL_SIZE")
    c.repeat_after_days = _num(env, "REPEAT_AFTER_DAYS", 0, errors, int, 0, 3650)
    c.seen_retention_days = _num(env, "SEEN_RETENTION_DAYS", 0, errors, int, 0, 3650)
    c.seen_max_entries = _num(env, "SEEN_MAX_ENTRIES", 5000, errors, int, 100, 100000)
    c.manual_max_age_days = _num(env, "MANUAL_MAX_AGE_DAYS", 7, errors, int, 1, 365)
    c.price_sweet_spot = _num(env, "PRICE_SWEET_SPOT", 60000.0, errors, lo=1)
    c.affiliate_domains = [d.strip().lower() for d in (env.get("AFFILIATE_ALLOWED_DOMAINS") or DEFAULT_AFFILIATE_DOMAINS).split(",") if d.strip()]
    c.affiliate_params = (env.get("AFFILIATE_PARAMS") or "").strip()
    if c.affiliate_params:
        warnings.append("AFFILIATE_PARAMS está definido pero se IGNORA: Mercado Libre no documenta parámetros "
                        "oficiales para construir links afiliados. Usá affiliate_links.json.")
    c.api_enabled = (env.get("ML_API_ENABLED") or "").strip().lower() in ("1", "true", "si", "sí", "yes")
    c.ml_client_id = (env.get("ML_CLIENT_ID") or "").strip()
    c.ml_client_secret = (env.get("ML_CLIENT_SECRET") or "").strip()
    c.ml_refresh_token = (env.get("ML_REFRESH_TOKEN") or "").strip()
    c.ml_redirect_uri = (env.get("ML_REDIRECT_URI") or c.site_url).strip()
    c.refresh_token_file = (env.get("ML_REFRESH_TOKEN_FILE") or "").strip()
    c.http_timeout = _num(env, "HTTP_TIMEOUT", 15.0, errors, lo=1, hi=120)
    c.http_retries = _num(env, "HTTP_RETRIES", 3, errors, int, 0, 6)
    c.max_requests = _num(env, "MAX_REQUESTS", 400, errors, int, 10, 5000)
    if c.api_enabled:
        missing = [k for k, v in (("ML_CLIENT_ID", c.ml_client_id), ("ML_CLIENT_SECRET", c.ml_client_secret)) if not v]
        if missing:
            errors.append(f"ML_API_ENABLED=true pero faltan: {', '.join(missing)}")
    c.errors, c.warnings = errors, warnings
    return c


@dataclass
class Paths:
    root: Path

    def __post_init__(self):
        r = Path(self.root)
        self.root = r
        self.docs = r / "docs"
        self.index_html = self.docs / "index.html"
        self.offers_json = self.docs / "offers.json"
        self.demo_img = self.docs / "demo_img"
        self.carousel = r / "carousel"
        self.carousel_images = self.carousel / "images"
        self.caption = self.carousel / "caption.txt"
        self.carousel_status = self.carousel / "status.json"
        self.seen = r / "seen.json"
        self.seen_demo = r / "seen_demo.json"
        self.affiliate_links = r / "affiliate_links.json"
        self.affiliate_queue = r / "affiliate_queue.csv"
        self.products_csv = r / "products.csv"
        self.secrets_dir = r / ".secrets"


# ----------------------------------------------------------------------------
# Logs sin secretos
# ----------------------------------------------------------------------------


class RedactFilter(logging.Filter):
    secrets: set = set()

    def filter(self, record):
        msg = record.getMessage()
        for s in self.secrets:
            if s and len(s) >= 6:
                msg = msg.replace(s, "***")
        record.msg, record.args = msg, ()
        return True


REDACT = RedactFilter()


def register_secret(value: str) -> None:
    if value and len(value) >= 6:
        REDACT.secrets.add(value)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::add-mask::{value}", flush=True)


def setup_logging(verbose=False):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # consola de Windows con acentos
        except (AttributeError, ValueError):
            pass
    root = logging.getLogger()
    if not root.handlers:
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
        h.addFilter(REDACT)
        root.addHandler(h)
    root.setLevel(logging.DEBUG if verbose else logging.INFO)


def gh_annotation(kind: str, msg: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::{kind}::{msg}", flush=True)


# ----------------------------------------------------------------------------
# Utilidades
# ----------------------------------------------------------------------------

ID_RE = re.compile(r"^MLAU?\d{6,15}$")
DEMO_ID_RE = re.compile(r"^DEMO\d{3,}$")
PERMALINK_DOMAINS = ["mercadolibre.com.ar"]
IMAGE_DOMAINS = ["mlstatic.com", "mercadolibre.com.ar", "mercadolibre.com"]
DEMO_DOMAINS = ["example.com"]
# Fotos guardadas en el repo: docs/img/<archivo>. En products.csv se escribe "img/<archivo>".
LOCAL_IMG_RE = re.compile(r"^img/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)$")


def atomic_write(path: Path, data, binary=False) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb" if binary else "w", **({} if binary else {"encoding": "utf-8", "newline": ""})) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json(path: Path, obj) -> None:
    atomic_write(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def host_allowed(url: str, domains) -> bool:
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    if p.scheme != "https" or not host or any(ch.isspace() for ch in url):
        return False
    return any(host == d or host.endswith("." + d) for d in domains)


def normalize_text(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_url(url: str) -> str:
    try:
        p = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return ""
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = re.sub(r"/+$", "", p.path or "")
    path = re.sub(r"#.*$", "", path)
    return f"{host}{path}".lower()


def parse_price(v) -> float | None:
    """Acepta 12999, '12.999', '12.999,50', '$ 12999.5'. Devuelve None si no es válido."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(v) else None
    s = str(v).strip().replace("$", "").replace(" ", "").replace("\u00a0", "")
    if not s:
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        f = float(s)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def format_ars(v: float) -> str:
    if v is None:
        return ""
    entero = int(round(v)) if abs(v - round(v)) < 0.005 else None
    if entero is not None:
        return "$ " + f"{entero:,}".replace(",", ".")
    s = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return "$ " + s


def compute_discount(price, original) -> float | None:
    """descuento = ((original - actual) / original) * 100. None si no es verificable."""
    if price is None or original is None:
        return None
    try:
        price, original = float(price), float(original)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(price) and math.isfinite(original)):
        return None
    if price <= 0 or original <= 0 or price >= original:
        return None
    return round((original - price) / original * 100, 1)


# ----------------------------------------------------------------------------
# Validación, scoring, deduplicación
# ----------------------------------------------------------------------------


def validate_offer(o: dict, cfg: Config, demo=False) -> str | None:
    """Devuelve None si la oferta es válida, o el motivo de descarte."""
    oid = str(o.get("id") or "")
    if not (ID_RE.match(oid) or (demo and DEMO_ID_RE.match(oid))):
        return f"ID inválido '{oid}'"
    title = (o.get("title") or "").strip()
    if len(title) < 5 or len(title) > 250:
        return "título inválido"
    tnorm = normalize_text(title)
    for kw in cfg.exclude_keywords:
        if re.search(r"\b" + re.escape(normalize_text(kw)) + r"\b", tnorm):
            return f"palabra excluida '{kw}'"
    if o.get("condition") not in (None, "", "new"):
        return f"condición '{o.get('condition')}' (solo productos nuevos)"
    if (o.get("currency") or "ARS") != "ARS":
        return f"moneda {o.get('currency')} (solo ARS)"
    price, original = o.get("price"), o.get("original_price")
    if price is None or price <= 0:
        return "precio actual inválido"
    if original is None:
        return "precio original no verificable"
    if original <= 0:
        return "precio original inválido"
    disc = compute_discount(price, original)
    if disc is None:
        return "precio actual no es menor que el original"
    if disc < cfg.min_discount:
        return f"descuento {disc}% menor al mínimo {cfg.min_discount}%"
    if disc > cfg.max_discount:
        return f"descuento {disc}% mayor al máximo {cfg.max_discount}%"
    if disc > cfg.suspicious_discount and not o.get("extreme_ok"):
        return f"descuento {disc}% sospechoso (>{cfg.suspicious_discount}%) sin verificación manual"
    if (o.get("status") or "active") != "active":
        return f"publicación no activa ({o.get('status')})"
    stock = o.get("stock")
    if stock is not None and stock <= 0:
        return "sin stock"
    domains = PERMALINK_DOMAINS + (DEMO_DOMAINS if demo else [])
    if not host_allowed(o.get("permalink") or "", domains):
        return "URL de producto inválida"
    img = o.get("image") or ""
    if img and not (host_allowed(img, IMAGE_DOMAINS) or LOCAL_IMG_RE.match(img)
                    or (demo and img.startswith("demo_img/"))):
        return "URL de imagen inválida (usá una URL de mlstatic.com o un archivo img/ID.jpg)"
    o["discount"] = disc
    return None


def score_offer(o: dict, cfg: Config) -> float:
    w = cfg.weights
    span = max(cfg.suspicious_discount - cfg.min_discount, 1)
    d = o["discount"]
    s_disc = min(max((d - cfg.min_discount) / span, 0), 1)
    s_cat = cfg.category_priority.get(o.get("category"), cfg.category_priority.get("otros", 0.4))
    p = o["price"]
    s_price = 1.0 if p <= cfg.price_sweet_spot else max(0.0, 1 - math.log10(p / cfg.price_sweet_spot))
    s_img = 1.0 if o.get("image") else 0.0
    stock = o.get("stock")
    s_stock = 1.0 if (stock is not None and stock > 0) else 0.6
    rank = o.get("popularity_rank")
    s_pop = (21 - min(max(int(rank), 1), 20)) / 20 if rank else 0.3
    tl = len(o.get("title", ""))
    s_q = 1.0 if 20 <= tl <= 120 else 0.5
    s_aff = 1.0 if o.get("is_affiliate") else 0.0
    total = (w["discount"] * s_disc + w["category"] * s_cat + w["price"] * s_price + w["image"] * s_img
             + w["stock"] * s_stock + w["popularity"] * s_pop + w["quality"] * s_q + w["affiliate"] * s_aff)
    if d > 70:  # cerca de la zona de anomalía: penalización leve
        total -= 5
    max_total = sum(w.values()) or 1
    return round(max(total, 0) / max_total * 100, 2)


def dedupe(offers: list) -> list:
    """Conserva la mejor publicación (mayor score; a igual score, menor precio)."""
    ordered = sorted(offers, key=lambda o: (-o["score"], o["price"]))
    taken, out = set(), []
    for o in ordered:
        keys = {("id", o["id"]), ("url", normalize_url(o.get("permalink", "")))}
        if o.get("product_id"):
            keys.add(("pid", o["product_id"]))
        nt = normalize_text(o.get("title", ""))
        if nt:
            keys.add(("title", o.get("category"), nt))
        if keys & taken:
            log.debug("Duplicado descartado: %s (%s)", o["id"], o.get("title"))
            continue
        taken |= keys
        out.append(o)
    return out


def select_with_caps(offers: list, n: int, cfg: Config) -> list:
    """Toma las n mejores respetando el tope de participación por categoría (p.ej. electrónica)."""
    counts, out = {}, []
    for o in offers:
        share = cfg.category_max_share.get(o.get("category"))
        if share is not None:
            cap = max(1, math.floor(share * n))
            if counts.get(o["category"], 0) >= cap:
                continue
        counts[o["category"]] = counts.get(o["category"], 0) + 1
        out.append(o)
        if len(out) >= n:
            break
    return out


def process_offers(raw: list, cfg: Config, affiliates: dict, demo=False) -> list:
    valid, reasons = [], {}
    for o in raw:
        reason = validate_offer(o, cfg, demo=demo)
        if reason:
            key = re.sub(r"[\d.]+%", "N%", reason)
            reasons[key] = reasons.get(key, 0) + 1
            log.debug("Descartado %s: %s", o.get("id"), reason)
            continue
        aff = affiliates.get(o["id"])
        o["affiliate_url"] = aff or ""
        o["is_affiliate"] = bool(aff)
        o["score"] = score_offer(o, cfg)
        valid.append(o)
    for r, n in sorted(reasons.items(), key=lambda x: -x[1]):
        log.info("  descartados (%d): %s", n, r)
    unique = dedupe(valid)
    log.info("Ofertas: %d recibidas, %d válidas, %d únicas tras deduplicar", len(raw), len(valid), len(unique))
    return unique


# ----------------------------------------------------------------------------
# Afiliados (semiautomático, nunca se fabrican links)
# ----------------------------------------------------------------------------


def validate_affiliate(oid: str, url: str, cfg: Config, demo=False) -> str | None:
    if not (ID_RE.match(oid or "") or (demo and DEMO_ID_RE.match(oid or ""))):
        return f"ID inválido '{oid}'"
    if not url or not url.strip():
        return "link vacío"
    if url != url.strip():
        return "el link tiene espacios al inicio o al final"
    domains = cfg.affiliate_domains + (DEMO_DOMAINS if demo else [])
    if not url.startswith("https://"):
        return "el link debe usar HTTPS"
    if not host_allowed(url, domains):
        return f"dominio no permitido (permitidos: {', '.join(domains)})"
    if len(url) > 2000:
        return "link demasiado largo"
    return None


def _no_dup_pairs(pairs):
    d = {}
    for k, v in pairs:
        if k in d:
            raise ValueError(f"ID duplicado en affiliate_links.json: {k}")
        d[k] = v
    return d


def load_affiliates(path: Path, cfg: Config) -> tuple[dict, list]:
    """Devuelve (links válidos, errores). Los links se usan EXACTAMENTE como fueron cargados."""
    if not path.exists():
        return {}, []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_no_dup_pairs)
    except (ValueError, json.JSONDecodeError) as e:
        return {}, [f"{path.name}: {e}"]
    if not isinstance(data, dict):
        return {}, [f"{path.name}: debe ser un objeto {{\"MLA...\": \"link\"}}"]
    ok, errors = {}, []
    for k, v in data.items():
        if k.startswith("_"):  # claves de comentario
            continue
        err = validate_affiliate(k, v if isinstance(v, str) else "", cfg)
        if err:
            errors.append(f"{k}: {err}")
        else:
            ok[k] = v
    return ok, errors


def _read_csv_rows(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8-sig")
    first = text.splitlines()[0] if text.strip() else ""
    delim = ";" if first.count(";") >= first.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    rows = []
    for row in reader:
        rows.append({(k or "").strip().lower(): (v or "").strip() if isinstance(v, str) else v for k, v in row.items()})
    return rows


def import_affiliates(csv_path: Path, paths: Paths, cfg: Config) -> tuple[int, list]:
    """Importa columnas id + affiliate_url de un CSV y las fusiona en affiliate_links.json."""
    rows = _read_csv_rows(csv_path)
    current, load_errors = load_affiliates(paths.affiliate_links, cfg)
    if load_errors:
        return 0, [f"affiliate_links.json tiene errores, corregilos antes de importar: {e}" for e in load_errors]
    errors, seen_ids, added = [], set(), 0
    for i, row in enumerate(rows, start=2):
        oid = (row.get("id") or "").strip()
        url = row.get("affiliate_url") or ""
        url = url.strip()  # los espacios de celda no son parte del link
        if not oid and not url:
            continue
        if not url:
            continue  # fila de la cola todavía sin completar
        if oid in seen_ids:
            errors.append(f"fila {i}: ID duplicado {oid}")
            continue
        seen_ids.add(oid)
        err = validate_affiliate(oid, url, cfg)
        if err:
            errors.append(f"fila {i} ({oid}): {err}")
            continue
        if current.get(oid) == url:
            continue
        if oid in current:
            log.info("Actualizando link afiliado de %s", oid)
        current[oid] = url
        added += 1
    if added:
        notes = {}
        if paths.affiliate_links.exists():
            raw = json.loads(paths.affiliate_links.read_text(encoding="utf-8-sig"))
            notes = {k: v for k, v in raw.items() if k.startswith("_")}
        write_json(paths.affiliate_links, {**notes, **dict(sorted(current.items()))})
    return added, errors


QUEUE_FIELDS = ["id", "title", "price", "original_price", "discount", "category", "permalink", "image", "affiliate_url"]


def write_affiliate_queue(path: Path, offers: list) -> int:
    pending = [o for o in offers if not o.get("is_affiliate")]
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(QUEUE_FIELDS)
    for o in pending:
        w.writerow([o["id"], o["title"], f"{o['price']:.2f}", f"{o['original_price']:.2f}", o["discount"],
                    o["category"], o["permalink"], o.get("image", ""), ""])
    atomic_write(path, "\ufeff" + buf.getvalue())
    return len(pending)


# ----------------------------------------------------------------------------
# Fuente 1: curaduría manual (products.csv)
# ----------------------------------------------------------------------------

PRODUCT_FIELDS = ["id", "title", "price", "original_price", "category", "permalink", "image", "stock", "added", "extreme_ok"]


def manual_offers(paths: Paths, cfg: Config, today: dt.date, client=None) -> list:
    if not paths.products_csv.exists():
        log.info("No existe products.csv: sin productos manuales.")
        return []
    rows = _read_csv_rows(paths.products_csv)
    out = []
    for i, r in enumerate(rows, start=2):
        oid = (r.get("id") or "").strip().upper()
        if not oid or oid.startswith("#"):
            continue
        added_raw = r.get("added") or ""
        try:
            added = dt.date.fromisoformat(added_raw) if added_raw else None
        except ValueError:
            log.warning("products.csv fila %d (%s): fecha 'added' inválida '%s' (usar AAAA-MM-DD)", i, oid, added_raw)
            continue
        if added is None:
            log.warning("products.csv fila %d (%s): falta la fecha 'added'; se descarta para no mostrar precios viejos", i, oid)
            continue
        age = (today - added).days
        if age > cfg.manual_max_age_days:
            log.info("products.csv fila %d (%s): precio cargado hace %d días (> %d), se descarta por desactualizado",
                     i, oid, age, cfg.manual_max_age_days)
            continue
        cat = (r.get("category") or "otros").strip().lower()
        if cat not in CATEGORIES:
            log.warning("products.csv fila %d (%s): categoría '%s' desconocida, se usa 'otros'", i, oid, cat)
            cat = "otros"
        o = {
            "id": oid, "title": r.get("title") or "", "price": parse_price(r.get("price")),
            "original_price": parse_price(r.get("original_price")), "currency": "ARS", "category": cat,
            "permalink": r.get("permalink") or "", "image": r.get("image") or "",
            "stock": int(r["stock"]) if (r.get("stock") or "").strip().isdigit() else None,
            "status": "active", "source": "manual",
            "extreme_ok": (r.get("extreme_ok") or "").strip().lower() in ("si", "sí", "true", "1", "x"),
        }
        if client is not None and (o["price"] is None or not o["title"]):
            try:
                api = fetch_item(client, oid)
                if api:
                    # Precios, estado y stock: manda la API (dato vigente). Resto: solo completa vacíos.
                    for k in ("price", "original_price", "status", "stock", "condition", "currency"):
                        if api.get(k) not in (None, ""):
                            o[k] = api[k]
                    for k in ("title", "permalink", "image", "product_id"):
                        if api.get(k) and not o.get(k):
                            o[k] = api[k]
                    o["source"] = "manual+api"
            except ApiError as e:
                log.warning("No se pudo completar %s desde la API: %s", oid, e)
        out.append(o)
    log.info("products.csv: %d productos vigentes", len(out))
    return out


# ----------------------------------------------------------------------------
# Fuente 2: API oficial de Mercado Libre (opcional, validar con --check-api)
# ----------------------------------------------------------------------------


class ApiError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


class MLClient:
    RETRY_STATUS = (429, 500, 502, 503, 504)

    def __init__(self, cfg: Config, paths: Paths | None = None, opener=None, sleep=time.sleep):
        self.cfg = cfg
        self.paths = paths
        self.opener = opener or urllib.request.urlopen
        self.sleep = sleep
        self.token = ""
        self.requests = 0

    def request(self, method: str, path: str, form: dict | None = None, auth=True):
        if self.requests >= self.cfg.max_requests:
            raise ApiError(f"se alcanzó el máximo de {self.cfg.max_requests} requests por ejecución")
        url = API_BASE + path
        safe_path = path.split("?")[0]
        data = urllib.parse.urlencode(form).encode() if form else None
        last = None
        for attempt in range(self.cfg.http_retries + 1):
            self.requests += 1
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("Accept", "application/json")
            req.add_header("User-Agent", USER_AGENT)
            if form:
                req.add_header("Content-Type", "application/x-www-form-urlencoded")
            if auth and self.token:
                req.add_header("Authorization", f"Bearer {self.token}")
            try:
                with self.opener(req, timeout=self.cfg.http_timeout) as resp:
                    body = resp.read()
                try:
                    return json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise ApiError(f"respuesta no JSON en {safe_path}")
            except urllib.error.HTTPError as e:
                last = ApiError(f"HTTP {e.code} en {method} {safe_path}", e.code)
                if e.code in self.RETRY_STATUS and attempt < self.cfg.http_retries:
                    ra = (e.headers or {}).get("Retry-After") if e.headers else None
                    wait = min(float(ra) if ra and str(ra).isdigit() else 2 ** attempt, 30)
                    log.warning("%s; reintento %d en %.0fs", last, attempt + 1, wait)
                    self.sleep(wait)
                    continue
                raise last
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
                last = ApiError(f"error de red en {method} {safe_path}: {getattr(e, 'reason', e)}")
                if attempt < self.cfg.http_retries:
                    self.sleep(min(2 ** attempt, 30))
                    continue
                raise last
        raise last or ApiError("error desconocido")

    def get(self, path, auth=True):
        return self.request("GET", path, auth=auth)

    # --- OAuth (authorization_code + refresh_token, según la documentación oficial) ---
    def _token_file(self) -> Path | None:
        if self.cfg.refresh_token_file:
            return Path(self.cfg.refresh_token_file)
        if self.paths is not None and os.environ.get("GITHUB_ACTIONS") != "true":
            return self.paths.secrets_dir / "ml_refresh_token.txt"
        return None

    def current_refresh_token(self) -> str:
        f = self._token_file()
        if f and f.exists() and os.environ.get("GITHUB_ACTIONS") != "true":
            t = f.read_text(encoding="utf-8").strip()
            if t:
                return t
        return self.cfg.ml_refresh_token

    def save_refresh_token(self, token: str) -> None:
        f = self._token_file()
        if not f:
            raise ApiError("no hay dónde guardar el refresh token rotado (ML_REFRESH_TOKEN_FILE)")
        f.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(f, token + "\n")
        try:
            os.chmod(f, 0o600)
        except OSError:
            pass

    def authenticate(self) -> None:
        for s in (self.cfg.ml_client_secret,):
            register_secret(s)
        rt = self.current_refresh_token()
        if not rt:
            raise ApiError("falta ML_REFRESH_TOKEN. Ejecutá --ml-auth-url y --ml-exchange-code (ver README)")
        if os.environ.get("GITHUB_ACTIONS") == "true" and not self.cfg.refresh_token_file:
            raise ApiError("en GitHub Actions hace falta ML_REFRESH_TOKEN_FILE para guardar el token rotado")
        register_secret(rt)
        res = self.request("POST", "/oauth/token", form={
            "grant_type": "refresh_token", "client_id": self.cfg.ml_client_id,
            "client_secret": self.cfg.ml_client_secret, "refresh_token": rt}, auth=False)
        token, new_rt = res.get("access_token"), res.get("refresh_token")
        if not token:
            raise ApiError("la respuesta de /oauth/token no trajo access_token")
        register_secret(token)
        self.token = token
        if new_rt:
            register_secret(new_rt)
            self.save_refresh_token(new_rt)  # el refresh token es de uso único: hay que guardar el nuevo
        log.info("Autenticación con Mercado Libre OK (token renovado)")

    def exchange_code(self, code: str) -> None:
        register_secret(self.cfg.ml_client_secret)
        register_secret(code)
        res = self.request("POST", "/oauth/token", form={
            "grant_type": "authorization_code", "client_id": self.cfg.ml_client_id,
            "client_secret": self.cfg.ml_client_secret, "code": code,
            "redirect_uri": self.cfg.ml_redirect_uri}, auth=False)
        rt = res.get("refresh_token")
        if not rt:
            raise ApiError("la respuesta no trajo refresh_token (¿la app tiene el scope offline_access?)")
        register_secret(rt)
        register_secret(res.get("access_token", ""))
        self.save_refresh_token(rt)


def _item_to_offer(item: dict) -> dict:
    pics = item.get("pictures") or []
    image = (pics[0].get("secure_url") or pics[0].get("url")) if pics else (item.get("secure_thumbnail") or item.get("thumbnail") or "")
    if image.startswith("http://"):
        image = "https://" + image[len("http://"):]
    qty = item.get("available_quantity")
    return {
        "id": item.get("id"), "title": item.get("title") or "", "price": parse_price(item.get("price")),
        "original_price": parse_price(item.get("original_price")), "currency": item.get("currency_id") or "",
        "permalink": item.get("permalink") or "", "image": image,
        "stock": int(qty) if isinstance(qty, (int, float)) else None,
        "status": item.get("status") or "", "condition": item.get("condition") or "",
        "product_id": item.get("catalog_product_id") or "", "source": "api",
    }


def fetch_item(client: MLClient, item_id: str) -> dict | None:
    item = client.get(f"/items/{urllib.parse.quote(item_id)}")
    if not isinstance(item, dict) or not item.get("id"):
        return None
    o = _item_to_offer(item)
    # Precio de venta vigente y precio regular (de lista) según el recurso oficial sale_price.
    try:
        sp = client.get(f"/items/{urllib.parse.quote(item_id)}/sale_price?context=channel_marketplace")
        if isinstance(sp, dict) and sp.get("amount") is not None:
            o["price"] = parse_price(sp.get("amount"))
            o["original_price"] = parse_price(sp.get("regular_amount"))  # None si no hay promoción
            o["currency"] = sp.get("currency_id") or o["currency"]
    except ApiError as e:
        log.debug("sale_price no disponible para %s: %s", item_id, e)
    return o


def api_offers(cfg: Config, client: MLClient) -> list:
    client.authenticate()
    cats = {}
    for term, ed in cfg.queries:
        try:
            res = client.get(f"/sites/{SITE_ID}/domain_discovery/search?limit=1&q={urllib.parse.quote(term)}", auth=False)
        except ApiError as e:
            log.warning("domain_discovery '%s': %s", term, e)
            continue
        if isinstance(res, list) and res and res[0].get("category_id"):
            cats.setdefault(res[0]["category_id"], ed)
            log.info("  '%s' -> categoría %s (%s)", term, res[0]["category_id"], res[0].get("category_name"))
    out = []
    for cat_id, ed in cats.items():
        try:
            hl = client.get(f"/highlights/{SITE_ID}/category/{cat_id}")
        except ApiError as e:
            log.warning("highlights %s: %s", cat_id, e)
            if e.status in (401, 403):
                raise
            continue
        for entry in (hl or {}).get("content", []):
            eid, etype = entry.get("id"), entry.get("type")
            try:
                if etype == "ITEM":
                    item_id = eid
                elif etype == "PRODUCT":
                    res = client.get(f"/products/{eid}/items?limit=1")
                    results = (res or {}).get("results") or []
                    item_id = results[0].get("item_id") if results else None
                else:
                    log.debug("Tipo %s no soportado todavía (%s)", etype, eid)
                    continue
                if not item_id:
                    continue
                o = fetch_item(client, item_id)
            except ApiError as e:
                log.debug("No se pudo leer %s: %s", eid, e)
                continue
            if o:
                o["category"] = ed
                o["popularity_rank"] = entry.get("position")
                if etype == "PRODUCT":
                    o["product_id"] = eid
                out.append(o)
    log.info("API: %d publicaciones leídas (%d requests)", len(out), client.requests)
    return out


def check_api(cfg: Config, paths: Paths) -> int:
    client = MLClient(cfg, paths)
    results = []

    def step(name, fn):
        try:
            detail = fn()
            results.append((name, True, detail or "OK"))
            return True
        except Exception as e:  # noqa: BLE001 — queremos reportar cualquier fallo
            results.append((name, False, str(e)))
            return False

    state = {}
    step("Búsqueda pública /sites/MLA/search (se espera 403)", lambda: _expect_closed(client))
    if step("Renovar token (refresh_token)", client.authenticate):
        def dd():
            term = cfg.queries[0][0] if cfg.queries else "zapatillas"
            r = client.get(f"/sites/{SITE_ID}/domain_discovery/search?limit=1&q={urllib.parse.quote(term)}", auth=False)
            state["cat"] = r[0]["category_id"]
            return f"'{term}' -> {state['cat']}"
        if step("Categoría por término (domain_discovery)", dd):
            def hl():
                r = client.get(f"/highlights/{SITE_ID}/category/{state['cat']}")
                content = r.get("content") or []
                state["entry"] = next((c for c in content if c.get("type") in ("ITEM", "PRODUCT")), None)
                return f"{len(content)} elementos"
            if step("Más vendidos (/highlights)", hl) and state.get("entry"):
                def it():
                    e = state["entry"]
                    iid = e["id"]
                    if e["type"] == "PRODUCT":
                        iid = client.get(f"/products/{iid}/items?limit=1")["results"][0]["item_id"]
                    o = fetch_item(client, iid)
                    return f"{iid}: precio={o['price']} original={o['original_price']}"
                step("Detalle de ítem + precio (/items, /sale_price)", it)
    print("\nResultado de la verificación de la API de Mercado Libre:")
    for name, ok, detail in results:
        print(f"  [{'OK ' if ok else 'FALLA'}] {name}: {detail}")
    needed = [r for r in results[1:]]
    all_ok = bool(needed) and all(ok for _, ok, _ in needed) and len(needed) >= 4
    print("\n" + ("La API está lista: podés poner ML_API_ENABLED=true." if all_ok else
                  "La API NO está lista. Dejá ML_API_ENABLED=false y usá products.csv."))
    return 0 if all_ok else 1


def _expect_closed(client: MLClient):
    try:
        client.get(f"/sites/{SITE_ID}/search?q=zapatillas&limit=1", auth=False)
        return "respondió 200: la búsqueda pública parece habilitada otra vez"
    except ApiError as e:
        if e.status == 403:
            return "403 (cerrada, como se esperaba)"
        raise


# ----------------------------------------------------------------------------
# Datos DEMO (ficticios, solo para --demo)
# ----------------------------------------------------------------------------

DEMO_CATALOG = {
    "indumentaria": ["Zapatillas urbanas de lona unisex", "Campera rompeviento con capucha", "Jean recto tiro medio",
                     "Buzo de frisa con capucha", "Remera de algodón peinado pack x3", "Camisa de lino manga larga",
                     "Medias deportivas pack x6", "Zapatillas running livianas"],
    "belleza": ["Base de maquillaje líquida 30 ml", "Sérum facial con vitamina C", "Perfume floral 100 ml",
                "Paleta de sombras 12 tonos", "Protector solar FPS 50 200 ml", "Crema hidratante facial día y noche",
                "Set de brochas de maquillaje x10", "Shampoo sólido natural"],
    "hogar": ["Organizador de placard con 6 divisiones", "Set de cuchillos de acero inoxidable", "Sartén antiadherente 28 cm",
              "Lámpara de mesa nórdica", "Juego de sábanas 2 plazas algodón", "Set de frascos herméticos x6",
              "Taladro percutor 650 W con maletín", "Espejo decorativo redondo 60 cm"],
    "consumo": ["Detergente concentrado pack x3", "Jabón líquido para ropa 3 litros", "Limpiador multiuso pack x4",
                "Esponjas de cocina pack x10", "Bolsas de residuo reforzadas x60", "Suavizante para ropa 3 litros",
                "Toallas de papel pack x6"],
    "deportes": ["Mancuernas de neoprene 2 x 5 kg", "Colchoneta de yoga antideslizante", "Set de bandas elásticas x5",
                 "Soga para saltar con rulemanes", "Botella térmica deportiva 750 ml", "Guantes de gimnasio con muñequera",
                 "Pelota de fútbol número 5"],
    "accesorios": ["Mochila urbana 25 L con puerto USB", "Riñonera impermeable", "Billetera de cuero con protección RFID",
                   "Gorra de gabardina ajustable", "Lentes de sol polarizados", "Reloj analógico malla de acero"],
    "electronica": ["Auriculares inalámbricos bluetooth", "Teclado mecánico retroiluminado", "Mouse inalámbrico ergonómico",
                    "Cargador rápido 20 W USB-C", "Parlante bluetooth portátil"],
}
DEMO_PRICE_RANGE = {"indumentaria": (15000, 120000), "belleza": (6000, 60000), "hogar": (8000, 150000),
                    "consumo": (4000, 30000), "deportes": (6000, 90000), "accesorios": (8000, 70000),
                    "electronica": (15000, 160000)}
CAT_COLORS = {"indumentaria": (99, 102, 241), "belleza": (236, 72, 153), "hogar": (20, 184, 166),
              "consumo": (34, 197, 94), "deportes": (249, 115, 22), "accesorios": (168, 85, 247),
              "electronica": (59, 130, 246), "otros": (100, 116, 139)}


def demo_offers(paths: Paths, with_images=True) -> tuple[list, dict]:
    rng = random.Random(42)
    offers, affiliates, n = [], {}, 0
    for cat, names in DEMO_CATALOG.items():
        lo, hi = DEMO_PRICE_RANGE[cat]
        for name in names:
            n += 1
            oid = f"DEMO{n:03d}"
            original = round(rng.uniform(lo, hi), -2)
            disc = rng.uniform(31, 68)
            price = round(original * (1 - disc / 100), -1)
            offers.append({
                "id": oid, "title": f"[DEMO] {name}", "price": price, "original_price": original, "currency": "ARS",
                "category": cat, "permalink": f"https://example.com/demo/{oid}", "image": f"demo_img/{oid}.png",
                "stock": rng.choice([None, 5, 30, 120]), "status": "active", "condition": "new", "source": "demo",
                "popularity_rank": rng.choice([None, rng.randint(1, 20)]),
            })
            if n % 3 == 0:
                affiliates[oid] = f"https://example.com/demo-afiliado/{oid}"
    base = offers[0]
    extras = [
        # Duplicados (deben eliminarse)
        dict(base, price=base["price"] + 100, source="demo-otra-busqueda"),                          # mismo ID
        dict(offers[1], id="DEMO901", permalink=offers[1]["permalink"] + "?utm=otra#pos"),          # misma URL
        dict(offers[2], id="DEMO902", permalink="https://example.com/demo/DEMO902",
             title=offers[2]["title"].upper() + "!!"),                                                # mismo título
        # Inválidas (deben descartarse)
        dict(offers[3], id="DEMO903", original_price=None, title="[DEMO] Sin precio original verificable"),
        dict(offers[4], id="DEMO904", price=9000, original_price=10000, title="[DEMO] Descuento bajo 10%"),
        dict(offers[5], id="DEMO905", price=1900, original_price=10000, title="[DEMO] Descuento sospechoso 81%"),
        dict(offers[6], id="DEMO906", price=12000, original_price=10000, title="[DEMO] Precio mayor al original"),
        dict(offers[7], id="DEMO907", stock=0, title="[DEMO] Publicación sin stock"),
        dict(offers[8], id="DEMO908", currency="USD", title="[DEMO] Precio en dólares"),
        dict(offers[9], id="X-1", title="[DEMO] ID inválido"),
        dict(offers[10], id="DEMO909", title="[DEMO] Zapatillas usadas", condition="used"),
    ]
    offers.extend(extras)
    if with_images:
        paths.demo_img.mkdir(parents=True, exist_ok=True)
        for o in offers[:n]:
            make_demo_image(paths.demo_img / f"{o['id']}.png", o["title"].replace("[DEMO] ", ""), o["category"])
    return offers, affiliates


def make_demo_image(path: Path, name: str, cat: str) -> None:
    from PIL import Image, ImageDraw

    col = CAT_COLORS.get(cat, CAT_COLORS["otros"])
    img = Image.new("RGB", (600, 600), (248, 250, 252))
    d = ImageDraw.Draw(img)
    light = tuple(int(c + (255 - c) * 0.75) for c in col)
    d.ellipse((90, 70, 510, 490), fill=light)
    shape = sum(map(ord, name)) % 3
    if shape == 0:
        d.rounded_rectangle((180, 160, 420, 400), 40, fill=col)
    elif shape == 1:
        d.ellipse((170, 150, 430, 410), fill=col)
    else:
        d.polygon([(300, 140), (440, 400), (160, 400)], fill=col)
    initials = "".join(w[0] for w in name.split()[:2]).upper()
    f = get_font(110, True)
    tw = d.textlength(initials, font=f)
    d.text((300 - tw / 2, 215), initials, font=f, fill=(255, 255, 255))
    fs = get_font(34, True)
    d.rounded_rectangle((220, 520, 380, 572), 26, fill=(15, 23, 42))
    tw = d.textlength("DEMO", font=fs)
    d.text((300 - tw / 2, 528), "DEMO", font=fs, fill=(255, 255, 255))
    img.save(path, optimize=True)


# ----------------------------------------------------------------------------
# Web estática (docs/index.html + docs/offers.json)
# ----------------------------------------------------------------------------

OFFER_FIELDS = ["id", "title", "image", "price", "original_price", "discount", "category", "category_label",
                "permalink", "affiliate_url", "is_affiliate", "score", "last_updated", "source"]


def offers_payload(offers: list, cfg: Config, now: dt.datetime, mode: str) -> dict:
    items = []
    for o in offers:
        items.append({
            "id": o["id"], "title": o["title"], "image": o.get("image", ""), "price": o["price"],
            "original_price": o["original_price"], "discount": o["discount"], "category": o["category"],
            "category_label": CATEGORIES.get(o["category"], CATEGORIES["otros"])[0], "permalink": o["permalink"],
            "affiliate_url": o.get("affiliate_url", ""), "is_affiliate": bool(o.get("is_affiliate")),
            "score": o["score"], "last_updated": now.isoformat(timespec="seconds"), "source": o.get("source", ""),
        })
    stable = [{k: v for k, v in it.items() if k != "last_updated"} for it in items]
    content_hash = hashlib.sha256(json.dumps([mode, cfg.site_title, stable], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    return {
        "site_title": cfg.site_title, "mode": mode, "generated_at": now.isoformat(timespec="seconds"),
        "timezone": "America/Argentina/Buenos_Aires", "total": len(items),
        "monetized": sum(1 for i in items if i["is_affiliate"]), "content_hash": content_hash, "offers": items,
    }


LOGO_SVG = ('<svg viewBox="0 0 40 40" width="36" height="36" aria-hidden="true"><rect x="2" y="2" width="36" height="36" '
            'rx="10" fill="var(--accent)"/><circle cx="14" cy="14" r="4" fill="#fff"/><circle cx="26" cy="26" r="4" '
            'fill="#fff"/><path d="M27 11 13 29" stroke="#fff" stroke-width="3.4" stroke-linecap="round"/></svg>')

CSS = """
:root{--accent:#ff5a36;--accent-ink:#fff;--bg:#f6f7fb;--surface:#fff;--ink:#0f172a;--muted:#5b6478;--line:#e3e6ee;
--ok:#0f9d6b;--ok-bg:#e3f7ee;--off-bg:#eef0f5;--shadow:0 1px 2px rgba(15,23,42,.06),0 4px 14px rgba(15,23,42,.06);
--price:#0f172a;color-scheme:light}
[data-theme=dark]{--bg:#0b1020;--surface:#141a2e;--ink:#eef1f8;--muted:#9aa4bd;--line:#252d47;--ok:#34d399;
--ok-bg:#10322a;--off-bg:#1e2540;--shadow:0 1px 2px rgba(0,0,0,.4);--price:#fff;color-scheme:dark}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;background:var(--bg);
color:var(--ink);line-height:1.45}
a{color:inherit}
.wrap{max-width:1180px;margin:0 auto;padding:0 16px}
header{position:sticky;top:0;z-index:5;background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(10px);
border-bottom:1px solid var(--line)}
.bar{display:flex;align-items:center;gap:12px;height:64px}
.brand{display:flex;align-items:center;gap:10px;font-weight:800;font-size:1.15rem;letter-spacing:-.01em;text-decoration:none}
.spacer{flex:1}
.theme{border:1px solid var(--line);background:var(--surface);color:var(--ink);border-radius:999px;height:40px;
padding:0 14px;font:inherit;font-size:.9rem;cursor:pointer;display:flex;align-items:center;gap:6px}
.theme:focus-visible,.cta:focus-visible,.chip:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
.hero{padding:28px 0 8px}
.hero h1{font-size:clamp(1.6rem,4.6vw,2.5rem);line-height:1.1;margin:0 0 8px;letter-spacing:-.02em}
.meta{color:var(--muted);font-size:.95rem;margin:0}
.meta b{color:var(--ink)}
.notice{margin:16px 0 0;padding:12px 14px;border-radius:12px;background:var(--surface);border:1px solid var(--line);
font-size:.9rem;color:var(--muted)}
.notice strong{color:var(--ink)}
.demo{background:#fff4d6;border-color:#f3d27a;color:#6b4e00}
[data-theme=dark] .demo{background:#3a2f0b;border-color:#6b5512;color:#f7e3a1}
.chips{display:flex;gap:8px;overflow-x:auto;padding:18px 0 6px;scrollbar-width:none}
.chip{flex:none;border:1px solid var(--line);background:var(--surface);color:var(--ink);border-radius:999px;
padding:8px 14px;font:inherit;font-size:.88rem;cursor:pointer}
.chip[aria-pressed=true]{background:var(--ink);color:var(--bg);border-color:var(--ink)}
.grid{list-style:none;margin:12px 0 40px;padding:0;display:grid;gap:12px;grid-template-columns:repeat(2,minmax(0,1fr))}
@media(min-width:720px){.grid{grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}}
@media(min-width:1040px){.grid{grid-template-columns:repeat(4,minmax(0,1fr))}}
@media(max-width:350px){.grid{grid-template-columns:1fr}}
.card{background:var(--surface);border:1px solid var(--line);border-radius:16px;overflow:hidden;display:flex;
flex-direction:column;box-shadow:var(--shadow)}
.ph{position:relative;aspect-ratio:1;background:#fff;display:flex;align-items:center;justify-content:center}
.ph img{width:100%;height:100%;object-fit:contain;padding:10px}
.noimg{color:#8a93a8;font-size:.85rem}
.off{position:absolute;top:10px;left:10px;background:var(--accent);color:var(--accent-ink);font-weight:800;
border-radius:8px;padding:4px 8px;font-size:.9rem}
.body{padding:12px;display:flex;flex-direction:column;gap:6px;flex:1}
.cat{font-size:.75rem;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);font-weight:600}
.title{font-size:.95rem;margin:0;font-weight:500;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
overflow:hidden;min-height:2.8em}
.was{color:var(--muted);text-decoration:line-through;font-size:.85rem}
.now{font-size:1.35rem;font-weight:800;color:var(--price);letter-spacing:-.01em;line-height:1.1}
.tag{align-self:flex-start;font-size:.72rem;font-weight:700;border-radius:999px;padding:3px 8px}
.tag.yes{background:var(--ok-bg);color:var(--ok)}
.tag.no{background:var(--off-bg);color:var(--muted)}
.cta{margin-top:auto;display:block;text-align:center;background:var(--accent);color:var(--accent-ink);
text-decoration:none;font-weight:700;border-radius:10px;padding:11px 10px}
.cta:hover{filter:brightness(1.06)}
.empty{padding:48px 16px;text-align:center;color:var(--muted);background:var(--surface);border:1px dashed var(--line);
border-radius:16px;margin:16px 0 40px}
footer{border-top:1px solid var(--line);padding:24px 0 40px;color:var(--muted);font-size:.85rem}
footer p{margin:6px 0}
"""

THEME_JS = ("(function(){try{var t=localStorage.getItem('theme');if(!t){t=matchMedia('(prefers-color-scheme: dark)')"
            ".matches?'dark':'light'}document.documentElement.setAttribute('data-theme',t)}catch(e){}})();")

PAGE_JS = """
(function(){var b=document.getElementById('theme');function lbl(){var d=document.documentElement.getAttribute('data-theme')==='dark';
b.textContent=d?'☀ Claro':'☾ Oscuro';b.setAttribute('aria-label',d?'Cambiar a tema claro':'Cambiar a tema oscuro')}
lbl();b.addEventListener('click',function(){var d=document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark';
document.documentElement.setAttribute('data-theme',d);try{localStorage.setItem('theme',d)}catch(e){}lbl()});
var chips=document.querySelectorAll('.chip'),cards=document.querySelectorAll('.grid>li');
chips.forEach(function(c){c.addEventListener('click',function(){var f=c.getAttribute('data-f');
chips.forEach(function(x){x.setAttribute('aria-pressed',x===c?'true':'false')});
cards.forEach(function(li){li.hidden=!(f==='all'||li.getAttribute('data-cat')===f)})})})})();
"""


def render_html(payload: dict, cfg: Config, now: dt.datetime) -> str:
    e = lambda s: html.escape(str(s), quote=True)  # noqa: E731
    offers = payload["offers"]
    demo = payload["mode"] == "demo"
    n_aff = payload["monetized"]
    cards = []
    for o in offers:
        url = o["affiliate_url"] if o["is_affiliate"] else o["permalink"]
        img = (f'<img src="{e(o["image"])}" alt="{e(o["title"])}" width="400" height="400" loading="lazy" decoding="async">'
               if o["image"] else '<span class="noimg">Sin imagen</span>')
        tag = ('<span class="tag yes" title="Este enlace es de afiliado">Link afiliado</span>' if o["is_affiliate"]
               else '<span class="tag no" title="Este enlace todavía no es de afiliado">Sin monetizar</span>')
        cards.append(
            f'<li data-cat="{e(o["category"])}"><article class="card">'
            f'<div class="ph">{img}<span class="off">-{int(round(o["discount"]))}%</span></div>'
            f'<div class="body"><span class="cat">{e(o["category_label"])}</span>'
            f'<h2 class="title">{e(o["title"])}</h2>'
            f'<span class="was"><span class="sr">Antes </span>{e(format_ars(o["original_price"]))}</span>'
            f'<span class="now">{e(format_ars(o["price"]))}</span>{tag}'
            f'<a class="cta" href="{e(url)}" target="_blank" rel="sponsored nofollow noopener noreferrer">Ver oferta</a>'
            f'</div></article></li>')
    cats_present = []
    for o in offers:
        if o["category"] not in cats_present:
            cats_present.append(o["category"])
    chips = ['<button class="chip" data-f="all" aria-pressed="true">Todas</button>'] + [
        f'<button class="chip" data-f="{e(c)}" aria-pressed="false">{e(CATEGORIES[c][0])}</button>'
        for c in sorted(cats_present, key=lambda c: list(CATEGORIES).index(c))]
    if n_aff == 0:
        disclosure = ("<strong>Transparencia:</strong> por ahora ningún enlace de esta página es de afiliado. "
                      "Cuando lo sean, lo vas a ver marcado como «Link afiliado» en cada oferta.")
    else:
        disclosure = ("<strong>Aviso de afiliado:</strong> algunos enlaces de esta página son enlaces de afiliado "
                      f"({n_aff} de {len(offers)}, marcados como «Link afiliado»). Si comprás a través de ellos, "
                      "podemos recibir una comisión sin costo adicional para vos.")
    updated = f"{fecha_larga(now)}, {hora(now)} h (hora de Argentina)"
    demo_box = ('<p class="notice demo"><strong>MODO DEMO:</strong> todos los productos, precios e imágenes son '
                'ficticios. No son ofertas reales.</p>' if demo else "")
    body = (f'<ul class="grid">{"".join(cards)}</ul>' if offers else
            '<div class="empty"><p><strong>Todavía no hay ofertas confirmadas.</strong></p>'
            '<p>Solo publicamos ofertas con descuento verificable. Volvé a pasar más tarde.</p></div>')
    canonical = f'<link rel="canonical" href="{e(cfg.site_url)}">' if cfg.site_url else ""
    og_url = f'<meta property="og:url" content="{e(cfg.site_url)}">' if cfg.site_url else ""
    desc = f"Las mejores ofertas del día con descuento real verificado. Actualizado el {fecha_larga(now)}."
    return f"""<!doctype html>
<html lang="es-AR" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(cfg.site_title)}{' — DEMO' if demo else ''}</title>
<meta name="description" content="{e(desc)}">
<meta property="og:title" content="{e(cfg.site_title)}">
<meta property="og:description" content="{e(desc)}">
<meta property="og:type" content="website">
{og_url}
{canonical}
<meta name="theme-color" content="#ff5a36">
<link rel="icon" href="data:image/svg+xml,{urllib.parse.quote(LOGO_SVG.replace('var(--accent)', '#ff5a36'))}">
<script>{THEME_JS}</script>
<style>{CSS}.sr{{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}}</style>
</head>
<body>
<header><div class="wrap bar">
<a class="brand" href="./">{LOGO_SVG}<span>{e(cfg.site_title)}</span></a>
<span class="spacer"></span>
<button id="theme" class="theme" type="button">☾ Oscuro</button>
</div></header>
<main class="wrap">
<section class="hero">
<h1>Ofertas de hoy con descuento real</h1>
<p class="meta">Actualizado: <b>{e(updated)}</b> · {len(offers)} ofertas · descuentos verificados de {int(cfg.min_discount)}% o más</p>
{demo_box}
<p class="notice">{disclosure}</p>
</section>
{'<nav class="chips" aria-label="Filtrar por categoría">' + ''.join(chips) + '</nav>' if offers else ''}
{body}
</main>
<footer><div class="wrap">
<p><strong>{e(cfg.site_title)}</strong> · Selección de ofertas de Mercado Libre Argentina.</p>
<p>{disclosure}</p>
<p>Precios, descuentos y stock pueden cambiar en cualquier momento: verificá siempre en la publicación antes de comprar.
El descuento se calcula comparando el precio actual con el precio anterior informado.</p>
<p>Sitio independiente: no está operado ni respaldado por Mercado Libre.</p>
</div></footer>
<script>{PAGE_JS}</script>
</body>
</html>
"""


def write_web(paths: Paths, offers: list, cfg: Config, now: dt.datetime, mode: str) -> bool:
    payload = offers_payload(offers, cfg, now, mode)
    if paths.offers_json.exists() and paths.index_html.exists():
        try:
            old = json.loads(paths.offers_json.read_text(encoding="utf-8"))
            if old.get("content_hash") == payload["content_hash"]:
                log.info("Web sin cambios en las ofertas: no se reescribe (evita commits vacíos).")
                return False
        except (ValueError, OSError):
            pass
    paths.docs.mkdir(parents=True, exist_ok=True)
    write_json(paths.offers_json, payload)
    atomic_write(paths.index_html, render_html(payload, cfg, now))
    nojekyll = paths.docs / ".nojekyll"
    if not nojekyll.exists():
        nojekyll.write_text("", encoding="utf-8")
    if mode != "demo" and paths.demo_img.exists():
        shutil.rmtree(paths.demo_img, ignore_errors=True)
    log.info("Web generada: %s (%d ofertas, %d con link afiliado)", paths.index_html, payload["total"], payload["monetized"])
    return True


# ----------------------------------------------------------------------------
# Carrusel TikTok (PNG 1080x1920)
# ----------------------------------------------------------------------------

FONT_CANDIDATES = {
    True: ["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf",
           "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
           "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf", "/Library/Fonts/Arial Bold.ttf"],
    False: ["C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", "/Library/Fonts/Arial.ttf"],
}
_FONT_CACHE = {}


def get_font(size: int, bold=False):
    from PIL import ImageFont

    key = (size, bold)
    if key not in _FONT_CACHE:
        font = None
        for p in FONT_CANDIDATES[bold]:
            if os.path.exists(p):
                try:
                    font = ImageFont.truetype(p, size)
                    break
                except OSError:
                    continue
        if font is None:
            font = ImageFont.load_default(size=size)
        _FONT_CACHE[key] = font
    return _FONT_CACHE[key]


BG_TOP, BG_BOTTOM = (11, 16, 32), (36, 22, 64)
ACCENT = (255, 90, 54)
WHITE, MUTED, MINT = (255, 255, 255), (170, 178, 200), (52, 211, 153)


def _background():
    from PIL import Image

    grad = Image.linear_gradient("L").resize((SLIDE_W, SLIDE_H))
    top = Image.new("RGB", (SLIDE_W, SLIDE_H), BG_TOP)
    bottom = Image.new("RGB", (SLIDE_W, SLIDE_H), BG_BOTTOM)
    img = Image.composite(bottom, top, grad)
    from PIL import ImageDraw

    d = ImageDraw.Draw(img, "RGBA")
    d.ellipse((620, -260, 1400, 520), fill=(255, 90, 54, 38))
    d.ellipse((-380, 1420, 420, 2220), fill=(124, 58, 237, 40))
    return img


def _center(d, y, text, font, fill):
    w = d.textlength(text, font=font)
    d.text(((SLIDE_W - w) / 2, y), text, font=font, fill=fill)


def _wrap(d, text, font, max_w, max_lines):
    words, lines, cur = text.split(), [], ""
    for w in words:
        test = (cur + " " + w).strip()
        if d.textlength(test, font=font) <= max_w:
            cur = test
        else:
            if cur:
                lines.append(cur)
            cur = w
        if len(lines) == max_lines:
            break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if len(lines) == max_lines and " ".join(lines) != " ".join(words):
        last = lines[-1]
        while last and d.textlength(last + "…", font=font) > max_w:
            last = last[:-1].rstrip()
        lines[-1] = last + "…"
    return lines


def _logo(d, x, y, size):
    d.rounded_rectangle((x, y, x + size, y + size), int(size * 0.26), fill=ACCENT)
    r = size * 0.1
    d.ellipse((x + size * .35 - r, y + size * .35 - r, x + size * .35 + r, y + size * .35 + r), fill=WHITE)
    d.ellipse((x + size * .65 - r, y + size * .65 - r, x + size * .65 + r, y + size * .65 + r), fill=WHITE)
    d.line((x + size * .68, y + size * .28, x + size * .32, y + size * .72), fill=WHITE, width=max(3, int(size * .085)))


def _brand_row(d, y, title):
    f = get_font(46, True)
    w = 70 + 20 + d.textlength(title, font=f)
    x = (SLIDE_W - w) / 2
    _logo(d, x, y, 70)
    d.text((x + 90, y + 8), title, font=f, fill=WHITE)


def _demo_mark(d):
    f = get_font(36, True)
    label = "DEMO · CONTENIDO FICTICIO"
    w = d.textlength(label, font=f)
    x0, y0 = (SLIDE_W - w - 60) / 2, 1820
    d.rounded_rectangle((x0, y0, x0 + w + 60, y0 + 60), 30, fill=(250, 204, 21))
    d.text((x0 + 30, y0 + 9), label, font=f, fill=(15, 23, 42))


def render_cover(n: int, now: dt.datetime, cfg: Config, thumbs: list, demo=False):
    from PIL import Image, ImageDraw

    img = _background()
    d = ImageDraw.Draw(img)
    _brand_row(d, 170, cfg.site_title)
    _center(d, 470, f"TOP {n}", get_font(250, True), ACCENT)
    _center(d, 760, "OFERTAS", get_font(150, True), WHITE)
    _center(d, 930, "DE HOY", get_font(150, True), WHITE)
    _center(d, 1130, fecha_larga(now).capitalize(), get_font(54), MUTED)
    size, gap = 150, 24
    k = len(thumbs)
    x0 = (SLIDE_W - (k * size + (k - 1) * gap)) / 2
    for i, t in enumerate(thumbs):
        tile = Image.new("RGB", (size, size), WHITE)
        th = t.copy()
        th.thumbnail((size - 20, size - 20))
        tile.paste(th, ((size - th.width) // 2, (size - th.height) // 2))
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, size, size), 28, fill=255)
        img.paste(tile, (int(x0 + i * (size + gap)), 1290), mask)
    _center(d, 1510, "Deslizá para verlas  →", get_font(56, True), WHITE)
    if demo:
        _demo_mark(d)
    return img


def render_product(o: dict, photo, idx: int, total: int, cfg: Config, demo=False):
    from PIL import Image, ImageDraw

    img = _background()
    d = ImageDraw.Draw(img)
    fchip = get_font(40, True)
    label = f"{idx}/{total}"
    w = d.textlength(label, font=fchip)
    d.rounded_rectangle((80, 110, 80 + w + 56, 180), 35, fill=(255, 255, 255))
    d.text((108, 118), label, font=fchip, fill=(15, 23, 42))
    cat = CATEGORIES.get(o["category"], CATEGORIES["otros"])[0].upper()
    fcat = get_font(36, True)
    cw = d.textlength(cat, font=fcat)
    d.rounded_rectangle((SLIDE_W - 80 - cw - 56, 110, SLIDE_W - 80, 180), 35, outline=(255, 255, 255), width=3)
    d.text((SLIDE_W - 80 - cw - 28, 121), cat, font=fcat, fill=WHITE)
    card = (80, 220, 1000, 1060)
    d.rounded_rectangle(card, 48, fill=WHITE)
    box_w, box_h = card[2] - card[0] - 110, card[3] - card[1] - 110
    scale = min(box_w / photo.width, box_h / photo.height)  # agranda o achica para llenar la tarjeta
    ph = photo.resize((max(1, int(photo.width * scale)), max(1, int(photo.height * scale))), Image.LANCZOS)
    img.paste(ph, (card[0] + (card[2] - card[0] - ph.width) // 2, card[1] + (card[3] - card[1] - ph.height) // 2))
    cx, cy, r = 880, 300, 130
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=ACCENT, outline=WHITE, width=8)
    pct = f"-{int(round(o['discount']))}%"
    fb = get_font(84, True)
    d.text((cx - d.textlength(pct, font=fb) / 2, cy - 72), pct, font=fb, fill=WHITE)
    fo = get_font(40, True)
    d.text((cx - d.textlength("OFF", font=fo) / 2, cy + 22), "OFF", font=fo, fill=WHITE)
    title = o["title"].replace("[DEMO] ", "")
    ft = get_font(60, True)
    lines = _wrap(d, title, ft, 900, 2)
    y = 1110 + (38 if len(lines) == 1 else 0)
    for line in lines:
        d.text((90, y), line, font=ft, fill=WHITE)
        y += 76
    fw = get_font(58)
    was = format_ars(o["original_price"])
    wy = 1290 - (38 if len(lines) == 1 else 0)
    d.text((90, wy), was, font=fw, fill=MUTED)
    ww = d.textlength(was, font=fw)
    d.line((86, wy + 36, 94 + ww, wy + 36), fill=MUTED, width=5)
    fp = get_font(132, True)
    d.text((84, wy + 70), format_ars(o["price"]), font=fp, fill=WHITE)
    fc = get_font(58, True)
    cta = "LINK EN MI BIO"
    cw = d.textlength(cta, font=fc)
    bx0, by0 = (SLIDE_W - cw - 120) / 2, 1570
    d.rounded_rectangle((bx0, by0, bx0 + cw + 120, by0 + 120), 60, fill=ACCENT)
    d.text((bx0 + 60, by0 + 26), cta, font=fc, fill=WHITE)
    _center(d, 1730, "Precio al momento de publicar. Puede cambiar.", get_font(34), MUTED)
    if demo:
        _demo_mark(d)
    return img


def render_final(cfg: Config, any_affiliate: bool, demo=False):
    from PIL import ImageDraw

    img = _background()
    d = ImageDraw.Draw(img)
    _logo(d, (SLIDE_W - 200) / 2, 300, 200)
    _center(d, 600, "¿Te sirvieron?", get_font(110, True), WHITE)
    _center(d, 760, "Todas las ofertas están", get_font(64), MUTED)
    _center(d, 840, "en el link de mi bio", get_font(64), MUTED)
    fc = get_font(66, True)
    cta = "VER TODAS EN MI BIO"
    cw = d.textlength(cta, font=fc)
    bx0 = (SLIDE_W - cw - 140) / 2
    d.rounded_rectangle((bx0, 1000, bx0 + cw + 140, 1140), 70, fill=ACCENT)
    d.text((bx0 + 70, 1030), cta, font=fc, fill=WHITE)
    _center(d, 1250, "Guardá este carrusel y compartilo", get_font(54, True), WHITE)
    _center(d, 1320, "con quien esté buscando ofertas", get_font(54, True), WHITE)
    _brand_row(d, 1480, cfg.site_title)
    if any_affiliate:
        _center(d, 1600, "Contiene enlaces de afiliado", get_font(36), MUTED)
    if demo:
        _demo_mark(d)
    return img


def build_caption(picked: list, cfg: Config, now: dt.datetime, demo=False) -> str:
    lines = []
    if demo:
        lines.append("[DEMO — contenido ficticio de prueba]")
    lines.append(f"Top {len(picked)} ofertas de hoy en Mercado Libre ({now.day}/{now.month}) 🛍️")
    lines.append("")
    for i, o in enumerate(picked, 1):
        t = o["title"].replace("[DEMO] ", "")
        t = t if len(t) <= 60 else t[:57].rstrip() + "…"
        lines.append(f"{i}. {t} — {int(round(o['discount']))}% OFF")
    lines.append("")
    lines.append("Todas las ofertas, con su precio actualizado, en el link de mi bio 👆")
    lines.append("Los precios pueden cambiar: revisalos antes de comprar.")
    if any(o.get("is_affiliate") for o in picked):
        lines.append("Contiene enlaces de afiliado: si comprás desde ahí puedo recibir una comisión, sin costo extra para vos.")
    lines.append("")
    tags = ["#ofertas", "#descuentos", "#mercadolibre", "#argentina"]
    cat_tags = {"indumentaria": "#moda", "belleza": "#belleza", "hogar": "#hogar", "consumo": "#ahorro",
                "deportes": "#fitness", "accesorios": "#accesorios", "electronica": "#tecnologia"}
    for o in picked:
        t = cat_tags.get(o["category"])
        if t and t not in tags and len(tags) < 6:
            tags.append(t)
    if any(o.get("is_affiliate") for o in picked):
        tags.insert(0, "#publicidad")
    lines.append(" ".join(tags))
    return "\n".join(lines) + "\n"


def load_photo(o: dict, paths: Paths, timeout=15.0):
    from PIL import Image

    src = o.get("image") or ""
    if src.startswith("demo_img/") or LOCAL_IMG_RE.match(src):
        p = paths.docs / src
        return Image.open(p).convert("RGB")
    if not host_allowed(src, IMAGE_DOMAINS):
        raise ValueError("imagen fuera de los dominios permitidos")
    req = urllib.request.Request(src, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("imagen demasiado grande")
    im = Image.open(io.BytesIO(data))
    im.load()
    return im.convert("RGB")


# --- seen.json (anti-repetición) ---


def load_seen(path: Path) -> dict:
    if not path.exists():
        return {"version": 1, "entries": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise ValueError(f"{path.name} tiene un formato inválido")
    return data


def is_new(o: dict, seen: dict, cfg: Config, today: dt.date) -> bool:
    e = seen["entries"].get(o["id"])
    if not e:
        return True
    if cfg.repeat_after_days <= 0:
        return False
    try:
        last = dt.date.fromisoformat(e.get("last_used", "")[:10])
    except ValueError:
        return False
    return (today - last).days >= cfg.repeat_after_days


def updated_seen(seen: dict, picked: list, cfg: Config, now: dt.datetime) -> dict:
    entries = dict(seen["entries"])
    stamp = now.date().isoformat()
    for o in picked:
        e = dict(entries.get(o["id"]) or {"id": o["id"], "first_used": stamp, "appearances": []})
        e.update({"title": o["title"], "last_used": stamp, "discount": o["discount"], "price": o["price"],
                  "url": o.get("affiliate_url") or o["permalink"]})
        e["appearances"] = (list(e.get("appearances", [])) + [{"date": stamp, "discount": o["discount"], "price": o["price"]}])[-10:]
        entries[o["id"]] = e
    if cfg.seen_retention_days > 0:
        cutoff = (now.date() - dt.timedelta(days=cfg.seen_retention_days)).isoformat()
        entries = {k: v for k, v in entries.items() if v.get("last_used", "") >= cutoff}
    if len(entries) > cfg.seen_max_entries:
        keep = sorted(entries.values(), key=lambda v: v.get("last_used", ""), reverse=True)[:cfg.seen_max_entries]
        entries = {v["id"]: v for v in keep}
    return {"version": 1, "updated_at": now.isoformat(timespec="seconds"), "entries": dict(sorted(entries.items()))}


def _clear_carousel_output(paths: Paths):
    if paths.carousel_images.exists():
        for f in paths.carousel_images.glob("*.png"):
            f.unlink()
    if paths.caption.exists():
        paths.caption.unlink()


def generate_carousel(paths: Paths, cfg: Config, offers: list, now: dt.datetime, seen_path: Path,
                      demo=False, photo_loader=None) -> bool:
    """Genera el carrusel. Devuelve True si se generó. seen.json solo se actualiza al final, si todo salió bien."""
    from PIL import Image

    photo_loader = photo_loader or (lambda o: load_photo(o, paths, cfg.http_timeout))
    seen = load_seen(seen_path)
    candidates = [o for o in offers if o.get("image") and is_new(o, seen, cfg, now.date())]
    candidates.sort(key=lambda o: (not o.get("is_affiliate"), -o["score"]))
    candidates = select_with_caps(candidates, len(candidates), Config(category_max_share={"electronica": 1 / max(cfg.carousel_size, 1)}))
    picked, photos = [], []
    for o in candidates:
        if len(picked) >= cfg.carousel_size:
            break
        try:
            photos.append(photo_loader(o))
            picked.append(o)
        except Exception as e:  # noqa: BLE001
            log.warning("Sin foto utilizable para %s (%s), se omite del carrusel", o["id"], e)
    status = {"generated": False, "date": now.date().isoformat(), "offers": [o["id"] for o in picked]}
    paths.carousel.mkdir(parents=True, exist_ok=True)
    if len(picked) < cfg.carousel_min:
        status["reason"] = (f"Solo hay {len(picked)} ofertas nuevas con foto utilizable (mínimo {cfg.carousel_min}). "
                            "No se genera carrusel y no se modifica seen.json.")
        log.warning("CARRUSEL NO GENERADO: %s", status["reason"])
        gh_annotation("warning", status["reason"])
        _clear_carousel_output(paths)
        write_json(paths.carousel_status, status)
        return False
    tmp = Path(tempfile.mkdtemp(dir=paths.carousel, prefix=".tmp_"))
    try:
        total = len(picked)
        slides = [("01_portada.png", render_cover(total, now, cfg, photos, demo))]
        for i, (o, ph) in enumerate(zip(picked, photos), 1):
            slides.append((f"{i + 1:02d}_oferta.png", render_product(o, ph, i, total, cfg, demo)))
        slides.append((f"{total + 2:02d}_final.png", render_final(cfg, any(o.get("is_affiliate") for o in picked), demo)))
        for name, im in slides:
            im.save(tmp / name, optimize=True)
        files = sorted(tmp.glob("*.png"))
        if len(files) != total + 2:
            raise RuntimeError(f"se esperaban {total + 2} imágenes y hay {len(files)}")
        for f in files:
            with Image.open(f) as im:
                if im.size != (SLIDE_W, SLIDE_H):
                    raise RuntimeError(f"{f.name} mide {im.size}, se esperaba {(SLIDE_W, SLIDE_H)}")
        (tmp / "caption.txt").write_text(build_caption(picked, cfg, now, demo), encoding="utf-8")
        # Todo verificado: publicar archivos y recién después actualizar seen.json
        _clear_carousel_output(paths)
        paths.carousel_images.mkdir(parents=True, exist_ok=True)
        for f in files:
            os.replace(f, paths.carousel_images / f.name)
        os.replace(tmp / "caption.txt", paths.caption)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    write_json(seen_path, updated_seen(seen, picked, cfg, now))
    status.update(generated=True, images=total + 2)
    write_json(paths.carousel_status, status)
    log.info("Carrusel generado: %d imágenes en %s", total + 2, paths.carousel_images)
    return True


# ----------------------------------------------------------------------------
# Validación de archivos (--validate)
# ----------------------------------------------------------------------------


def validate_files(paths: Paths, cfg: Config) -> tuple[list, list]:
    errors, warnings = list(cfg.errors), list(cfg.warnings)
    _, aff_err = load_affiliates(paths.affiliate_links, cfg)
    errors += [f"affiliate_links.json: {e}" for e in aff_err]
    try:
        load_seen(paths.seen)
    except (ValueError, json.JSONDecodeError) as e:
        errors.append(f"seen.json: {e}")
    if paths.products_csv.exists():
        try:
            rows = _read_csv_rows(paths.products_csv)
            missing = [f for f in ("id", "title", "price", "original_price", "category", "permalink", "added")
                       if rows and f not in rows[0]]
            if missing:
                errors.append(f"products.csv: faltan columnas {missing}")
        except (OSError, csv.Error) as e:
            errors.append(f"products.csv: {e}")
    if paths.offers_json.exists():
        try:
            data = json.loads(paths.offers_json.read_text(encoding="utf-8"))
            if data.get("mode") == "demo":
                warnings.append("docs/offers.json está en modo DEMO: no lo publiques así.")
            for o in data.get("offers", []):
                miss = [k for k in OFFER_FIELDS if k not in o]
                if miss:
                    errors.append(f"offers.json {o.get('id')}: faltan campos {miss}")
                    break
                if o["is_affiliate"] and not o["affiliate_url"]:
                    errors.append(f"offers.json {o['id']}: is_affiliate sin affiliate_url")
                if not (cfg.min_discount <= o["discount"] <= cfg.max_discount):
                    errors.append(f"offers.json {o['id']}: descuento {o['discount']} fuera de rango")
            if len(data.get("offers", [])) > cfg.max_web_offers:
                errors.append("offers.json supera el máximo de ofertas")
        except (ValueError, OSError) as e:
            errors.append(f"docs/offers.json inválido: {e}")
        html_text = paths.index_html.read_text(encoding="utf-8") if paths.index_html.exists() else ""
        if not html_text:
            errors.append("falta docs/index.html")
    for f in (paths.index_html, paths.offers_json):
        if f.exists():
            text = f.read_text(encoding="utf-8")
            for secret in (cfg.ml_client_secret, cfg.ml_refresh_token):
                if secret and len(secret) >= 6 and secret in text:
                    errors.append(f"{f.name} contiene un secreto: NO publicar")
    return errors, warnings


# ----------------------------------------------------------------------------
# Orquestación
# ----------------------------------------------------------------------------


def run_demo(paths: Paths, cfg: Config, now: dt.datetime | None = None) -> int:
    now = now or now_ar()
    log.info("== MODO DEMO: datos ficticios, sin internet ni credenciales ==")
    raw, affiliates = demo_offers(paths)
    log.info("Productos demo generados: %d (incluye duplicados e inválidos a propósito)", len(raw))
    offers = process_offers(raw, cfg, affiliates, demo=True)
    web = select_with_caps(offers, cfg.max_web_offers, cfg)
    write_web(paths, web, cfg, now, "demo")
    if paths.seen_demo.exists():
        paths.seen_demo.unlink()  # el demo siempre arranca de cero
    generate_carousel(paths, cfg, web, now, paths.seen_demo, demo=True)
    log.info("Demo terminado. Abrí docs/index.html en el navegador y mirá carousel/images/.")
    return 0


def run_real(paths: Paths, cfg: Config, carousel=False, now: dt.datetime | None = None) -> int:
    now = now or now_ar()
    for w in cfg.warnings:
        log.warning(w)
    if cfg.errors:
        for e in cfg.errors:
            log.error("Configuración: %s", e)
        return 2
    # 1) Importar links que el usuario haya completado en affiliate_queue.csv
    if paths.affiliate_queue.exists():
        added, errs = import_affiliates(paths.affiliate_queue, paths, cfg)
        for e in errs:
            log.warning("affiliate_queue.csv: %s", e)
        if added:
            log.info("Importados %d links afiliados desde affiliate_queue.csv", added)
    affiliates, aff_errors = load_affiliates(paths.affiliate_links, cfg)
    for e in aff_errors:
        log.warning("affiliate_links.json: %s (se ignora ese link)", e)
    # 2) Fuentes
    client = MLClient(cfg, paths) if cfg.api_enabled else None
    raw = []
    if client:
        try:
            raw += api_offers(cfg, client)
        except ApiError as e:
            msg = f"API de Mercado Libre no disponible: {e}. Se continúa solo con products.csv."
            log.error(msg)
            gh_annotation("warning", msg)
    raw += manual_offers(paths, cfg, now.date(), client if (client and client.token) else None)
    offers = process_offers(raw, cfg, affiliates)
    web = select_with_caps(offers, cfg.max_web_offers, cfg)
    write_web(paths, web, cfg, now, "real")
    pending = write_affiliate_queue(paths.affiliate_queue, web)
    log.info("affiliate_queue.csv: %d ofertas esperan link afiliado", pending)
    if carousel:
        generate_carousel(paths, cfg, web, now, paths.seen)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Automatizador de ofertas de Mercado Libre Argentina")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--demo", action="store_true", help="genera todo con datos ficticios, sin internet")
    g.add_argument("--carousel", action="store_true", help="actualiza la web y genera el carrusel diario")
    g.add_argument("--validate", action="store_true", help="valida configuración y archivos")
    g.add_argument("--import-affiliates", metavar="CSV", help="importa links afiliados desde un CSV (id;affiliate_url)")
    g.add_argument("--check-api", action="store_true", help="verifica qué endpoints de la API responden")
    g.add_argument("--ml-auth-url", action="store_true", help="muestra la URL para autorizar la app")
    g.add_argument("--ml-exchange-code", metavar="CODE", help="canjea el código de autorización por un refresh token")
    ap.add_argument("--root", default=str(ROOT), help=argparse.SUPPRESS)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    setup_logging(args.verbose)
    paths = Paths(Path(args.root))
    load_dotenv(paths.root / ".env")
    cfg = load_config()
    for s in (cfg.ml_client_secret, cfg.ml_refresh_token):
        register_secret(s)

    if args.demo:
        if cfg.errors:
            for e in cfg.errors:
                log.error("Configuración: %s", e)
            return 2
        return run_demo(paths, cfg)
    if args.validate:
        errors, warnings = validate_files(paths, cfg)
        for w in warnings:
            log.warning(w)
        for e in errors:
            log.error(e)
        log.info("Validación: %s", "OK" if not errors else f"{len(errors)} error(es)")
        return 1 if errors else 0
    if args.import_affiliates:
        added, errors = import_affiliates(Path(args.import_affiliates), paths, cfg)
        for e in errors:
            log.error(e)
        log.info("Links afiliados importados/actualizados: %d. Rechazados: %d", added, len(errors))
        return 1 if errors else 0
    if args.check_api:
        if not (cfg.ml_client_id and cfg.ml_client_secret):
            log.error("Faltan ML_CLIENT_ID y ML_CLIENT_SECRET (ver README).")
            return 2
        return check_api(cfg, paths)
    if args.ml_auth_url:
        if not (cfg.ml_client_id and cfg.ml_redirect_uri):
            log.error("Faltan ML_CLIENT_ID y ML_REDIRECT_URI (o SITE_URL).")
            return 2
        q = urllib.parse.urlencode({"response_type": "code", "client_id": cfg.ml_client_id, "redirect_uri": cfg.ml_redirect_uri})
        print(f"\nAbrí esta URL, iniciá sesión y autorizá la app:\n\n  {AUTH_BASE}/authorization?{q}\n\n"
              "Después copiá el valor 'code=TG-...' de la barra de direcciones y ejecutá:\n"
              "  python main.py --ml-exchange-code TG-...\n")
        return 0
    if args.ml_exchange_code:
        client = MLClient(cfg, paths)
        try:
            client.exchange_code(args.ml_exchange_code.strip())
        except ApiError as e:
            log.error("No se pudo canjear el código: %s", e)
            return 1
        log.info("Refresh token guardado en %s. Copialo al secret ML_REFRESH_TOKEN de GitHub (ver README).",
                 client._token_file())
        return 0
    return run_real(paths, cfg, carousel=args.carousel)


if __name__ == "__main__":
    sys.exit(main())
