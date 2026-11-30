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

# Las categorías se definen en categories.json (se pueden sumar sin tocar código).
# OJO: 'priority' es una decisión EDITORIAL/comercial, no el porcentaje de comisión.
_FALLBACK_CATEGORIES = [{"key": "otros", "label": "Otras categorías", "icon": "✨", "priority": 0.4, "hashtag": ""}]


def load_categories(path: Path) -> list:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        cats = data["categories"]
        keys = [c["key"] for c in cats]
        if len(keys) != len(set(keys)) or "otros" not in keys:
            raise ValueError("claves duplicadas o falta 'otros'")
        for c in cats:
            if not re.fullmatch(r"[a-z0-9-]+", c["key"]) or not c.get("label"):
                raise ValueError(f"categoría inválida: {c}")
            c.setdefault("icon", "")
            c.setdefault("priority", 0.5)
            c.setdefault("hashtag", "")
            c.setdefault("aliases", [])
            c.setdefault("group", "")
        return cats
    except (OSError, ValueError, KeyError, TypeError) as e:
        logging.getLogger("ofertas").error("categories.json inválido (%s): se usa solo 'otros'", e)
        return list(_FALLBACK_CATEGORIES)


CATEGORY_LIST = load_categories(ROOT / "categories.json")
CAT_META = {c["key"]: c for c in CATEGORY_LIST}
# Compatibilidad: clave -> (etiqueta, prioridad)
CATEGORIES = {c["key"]: (c["label"], float(c["priority"])) for c in CATEGORY_LIST}
CATEGORY_ALIASES = {a: c["key"] for c in CATEGORY_LIST for a in c.get("aliases", [])}
CATEGORY_GROUPS = {c.get("group") for c in CATEGORY_LIST if c.get("group")}


def canonical_category(key) -> str | None:
    """Devuelve la clave oficial de una categoría (acepta alias), o None si no existe."""
    k = normalize_key(key)
    if k in CATEGORIES:
        return k
    return CATEGORY_ALIASES.get(k)


def normalize_key(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().strip().lower()
    return re.sub(r"[\s_]+", "-", s)


def category_label(key) -> str:
    return CATEGORIES.get(key, CATEGORIES["otros"])[0]


DEFAULT_QUERIES = (
    "moda: ropa deportiva, camperas, jeans, mochilas, accesorios de moda; "
    "calzado: zapatillas; "
    "belleza: maquillaje, skincare; "
    "perfumes: perfumes; "
    "hogar: organizadores, utensilios de cocina; "
    "decoracion: decoración; "
    "herramientas: herramientas de hogar; "
    "supermercado: productos de limpieza; "
    "deportes: accesorios fitness, productos para entrenamiento; "
    "tecnologia: auriculares, accesorios tecnológicos; "
    "computacion: teclados"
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
    site_title: str = "Zuplia"
    site_tagline: str = "El radar de ofertas"
    site_url: str = ""
    max_web_offers: int = 1200
    carousel_size: int = 5
    carousel_min: int = 3
    carousel_max_per_category: int = 2
    instagram_user: str = ""
    tiktok_cta: str = "LINK EN MI INSTAGRAM"
    instagram_cta: str = "LINK EN MI BIO"
    campaign: str = "navidad"          # etiqueta de campaña en products.csv ('' = sin campaña)
    campaign_label: str = "Navidad"
    campaign_from: str = "12-01"       # MM-DD, se repite todos los años
    campaign_to: str = "12-31"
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
        cat = canonical_category(cat)
        if cat is None:
            errors.append(f"QUERIES: categoría desconocida '{group.split(':')[0].strip()}'. Válidas: {', '.join(CATEGORIES)}")
            continue
        for term in terms.split(","):
            term = term.strip()
            if term and term.lower() not in seen:
                seen.add(term.lower())
                out.append((term, cat))
    return out


AUDIENCES = {"mujer": "PARA ELLA", "hombre": "PARA ÉL", "unisex": "PARA REGALAR"}
HIGHLIGHT_TAGS = {"regalo": "🎁 Ideal para regalar", "util": "✅ Útil y a buen precio", "pcgamer": "🖥️ PC Gamer"}


def campaign_active(cfg, day: dt.date) -> bool:
    """True si el día está dentro de la ventana MM-DD de la campaña (se repite cada año)."""
    if not cfg.campaign:
        return False
    md = f"{day.month:02d}-{day.day:02d}"
    a, b = cfg.campaign_from, cfg.campaign_to
    return a <= md <= b if a <= b else (md >= a or md <= b)


def _valid_cat_keys() -> set:
    return set(CATEGORIES) | set(CATEGORY_ALIASES)


def _canon_keys(d: dict, errors: list) -> dict:
    return {(canonical_category(k) or k): v for k, v in d.items()}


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
    c.category_priority.update(_canon_keys(parse_kv(env.get("CATEGORY_PRIORITIES", ""), "CATEGORY_PRIORITIES", errors,
                                                    _valid_cat_keys()), errors))
    # Tope de participación por categoría o grupo (p. ej. todo lo tecnológico como máximo 20%).
    c.category_max_share = _canon_keys(parse_kv(env.get("CATEGORY_MAX_SHARE") or "tecno=0.2,belleza=0.3,perfumes=0.25", "CATEGORY_MAX_SHARE",
                                                errors, _valid_cat_keys() | CATEGORY_GROUPS), errors)
    c.weights.update(parse_kv(env.get("SCORE_WEIGHTS", ""), "SCORE_WEIGHTS", errors, DEFAULT_WEIGHTS))
    c.exclude_keywords = [w.strip().lower() for w in (env.get("EXCLUDE_KEYWORDS") or DEFAULT_EXCLUDE).split(",") if w.strip()]
    c.site_title = (env.get("SITE_TITLE") or "Zuplia").strip()
    c.site_tagline = (env.get("SITE_TAGLINE") or "El radar de ofertas").strip()
    c.site_url = (env.get("SITE_URL") or "").strip()
    if c.site_url and not c.site_url.startswith("https://"):
        errors.append("SITE_URL debe empezar con https://")
    c.max_web_offers = _num(env, "MAX_WEB_OFFERS", 1200, errors, int, 1, 3000)
    c.carousel_size = _num(env, "CAROUSEL_SIZE", 5, errors, int, 1, 10)
    c.carousel_min = _num(env, "CAROUSEL_MIN", 3, errors, int, 1, 10)
    c.carousel_max_per_category = _num(env, "CAROUSEL_MAX_PER_CATEGORY", 2, errors, int, 1, 10)
    iu = (env.get("INSTAGRAM_USER") or "").strip()
    c.instagram_user = ("@" + iu.lstrip("@")) if iu else ""
    c.tiktok_cta = (env.get("TIKTOK_CTA") or "LINK EN MI INSTAGRAM").strip().upper()[:28]
    c.instagram_cta = (env.get("INSTAGRAM_CTA") or "LINK EN MI BIO").strip().upper()[:28]
    camp = (env.get("CAMPAIGN") if env.get("CAMPAIGN") is not None else "navidad").strip().lower()
    c.campaign = "" if camp in ("", "ninguna", "no", "off") else normalize_key(camp)
    c.campaign_label = (env.get("CAMPAIGN_LABEL") or c.campaign.capitalize() or "Campaña").strip()
    c.campaign_from = (env.get("CAMPAIGN_FROM") or "12-01").strip()
    c.campaign_to = (env.get("CAMPAIGN_TO") or "12-31").strip()
    for k, v in (("CAMPAIGN_FROM", c.campaign_from), ("CAMPAIGN_TO", c.campaign_to)):
        if not re.fullmatch(r"(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])", v):
            errors.append(f"{k}: '{v}' debe tener formato MM-DD")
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
        self.carousel_images = self.carousel / "tiktok" / "images"      # 1080x1920
        self.caption = self.carousel / "tiktok" / "caption.txt"
        self.ig_images = self.carousel / "instagram" / "images"         # 1080x1350
        self.ig_caption = self.carousel / "instagram" / "caption.txt"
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
    """Toma las n mejores respetando el tope de participación por categoría o grupo (p.ej. 'tecno')."""
    counts, out = {}, []
    for o in offers:
        cat = o.get("category")
        keys = [cat] + ([CAT_META[cat]["group"]] if cat in CAT_META and CAT_META[cat].get("group") else [])
        blocked = False
        for k in keys:
            share = cfg.category_max_share.get(k)
            if share is not None and counts.get(k, 0) >= max(1, math.floor(share * n)):
                blocked = True
        if blocked:
            continue
        for k in keys:
            counts[k] = counts.get(k, 0) + 1
        out.append(o)
        if len(out) >= n:
            break
    return out


def process_offers(raw: list, cfg: Config, affiliates: dict, demo=False) -> list:
    valid, reasons = [], {}
    for o in raw:
        o["category"] = canonical_category(o.get("category")) or "otros"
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

PRODUCT_FIELDS = ["id", "title", "price", "original_price", "category", "permalink", "image", "stock", "added", "extreme_ok", "seller", "sold", "audience", "campaign", "tags"]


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
        raw_cat = (r.get("category") or "otros").strip()
        cat = canonical_category(raw_cat)
        if cat is None:
            log.warning("products.csv fila %d (%s): categoría '%s' desconocida, se usa 'otros' "
                        "(podés agregarla en categories.json)", i, oid, raw_cat)
            cat = "otros"
        o = {
            "id": oid, "title": r.get("title") or "", "price": parse_price(r.get("price")),
            "original_price": parse_price(r.get("original_price")), "currency": "ARS", "category": cat,
            "permalink": r.get("permalink") or "", "image": r.get("image") or "",
            "stock": int(r["stock"]) if (r.get("stock") or "").strip().isdigit() else None,
            "status": "active", "source": "manual",
            "extreme_ok": (r.get("extreme_ok") or "").strip().lower() in ("si", "sí", "true", "1", "x"),
            "seller": (r.get("seller") or "").strip()[:80],
            "sold": int(r["sold"]) if (r.get("sold") or "").strip().isdigit() else None,
            "added": added.isoformat(),
            "audience": (r.get("audience") or "").strip().lower() if (r.get("audience") or "").strip().lower() in AUDIENCES else "",
            "campaign": normalize_key(r.get("campaign") or ""),
            "tags": [t for t in (r.get("tags") or "").lower().replace(",", "|").split("|") if t.strip() in HIGHLIGHT_TAGS],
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
LOGO_PATH = "img/zuplia-logo.webp"
BRAND_LOGO = ROOT / "assets" / "zuplia-logo.webp"  # logo maestro de la marca (se copia a docs/ y se usa en el carrusel)
FAVICON_PATH = "img/favicon.png"


def format_sold(n) -> str:
    if not n:
        return ""
    n = int(n)
    if n >= 5000:
        return f"+{n // 1000} mil vendidos"
    return f"+{n} vendidos"


def offers_payload(offers: list, cfg: Config, now: dt.datetime, mode: str) -> dict:
    items = []
    for o in offers:
        meta = CAT_META.get(o["category"], CAT_META.get("otros", {}))
        items.append({
            "id": o["id"], "title": o["title"], "image": o.get("image", ""), "price": o["price"],
            "original_price": o["original_price"], "discount": o["discount"], "category": o["category"],
            "category_label": category_label(o["category"]), "category_icon": meta.get("icon", ""),
            "permalink": o["permalink"], "affiliate_url": o.get("affiliate_url", ""),
            "is_affiliate": bool(o.get("is_affiliate")), "score": o["score"],
            "store": "Mercado Libre", "seller": o.get("seller") or "", "sold": o.get("sold"),
            "added": o.get("added") or "", "audience": o.get("audience") or "", "campaign": o.get("campaign") or "",
            "tags": list(o.get("tags") or []),
            "last_updated": now.isoformat(timespec="seconds"),
            "source": o.get("source", ""),
        })
    stable = [{k: v for k, v in it.items() if k != "last_updated"} for it in items]
    content_hash = hashlib.sha256(json.dumps([mode, cfg.site_title, cfg.site_tagline, WEB_VERSION, campaign_active(cfg, now.date()), stable],
                                             sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    return {
        "site_title": cfg.site_title, "mode": mode, "generated_at": now.isoformat(timespec="seconds"),
        "timezone": "America/Argentina/Buenos_Aires", "total": len(items),
        "monetized": sum(1 for i in items if i["is_affiliate"]), "content_hash": content_hash, "offers": items,
    }


WEB_VERSION = "zuplia-8"  # cambiarlo fuerza a regenerar la web aunque las ofertas no cambien

CSS = """
:root{--bg:#09090D;--surface:#17151F;--surface-2:#201D2B;--ink:#FFFFFF;--muted:#96939F;--line:#2A2638;
--lime:#B7FF3C;--violet:#8057FF;--on-lime:#09090D;--accent-text:#B7FF3C;--shadow:0 12px 32px rgba(0,0,0,.35);
--head:rgba(9,9,13,.82);color-scheme:dark}
[data-theme=light]{--bg:#F5F4F8;--surface:#FFFFFF;--surface-2:#EEEBF5;--ink:#17151F;--muted:#5E5A6B;--line:#E2DEEB;
--accent-text:#8057FF;--shadow:0 8px 24px rgba(23,21,31,.08);--head:rgba(245,244,248,.86);color-scheme:light}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%;scroll-behavior:smooth}
body{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;background:var(--bg);
color:var(--ink);line-height:1.45}
a{color:inherit}img{display:block}
.wrap{max-width:1200px;margin:0 auto;padding:0 16px}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
:focus-visible{outline:3px solid var(--violet);outline-offset:2px}
/* Encabezado */
header.top{position:sticky;top:0;z-index:20;background:var(--head);backdrop-filter:blur(12px);border-bottom:1px solid var(--line)}
.bar{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:10px 0}
.brand{display:flex;align-items:center;gap:10px;text-decoration:none;font-weight:900;font-size:1.3rem;letter-spacing:-.02em}
.brand img{width:40px;height:40px;border-radius:50%}
.brand small{display:block;font-size:.7rem;font-weight:600;color:var(--muted);letter-spacing:.02em}
.search{order:3;flex:1 1 100%;display:flex;align-items:center;gap:8px;background:var(--surface);border:1px solid var(--line);
border-radius:999px;padding:0 14px;height:44px}
.search:focus-within{border-color:var(--violet)}
.search input{flex:1;min-width:0;background:none;border:0;color:var(--ink);font:inherit;font-size:.95rem;outline:none}
.search svg{flex:none;color:var(--muted)}
.spacer{flex:1}
.theme{border:1px solid var(--line);background:var(--surface);color:var(--ink);border-radius:999px;height:40px;
padding:0 14px;font:inherit;font-size:.85rem;cursor:pointer}
@media(min-width:860px){.search{order:0;flex:0 1 460px;margin-left:12px}}
@media(max-width:859px){header.top{position:static}}
/* Categorías */
.cats{display:flex;gap:8px;overflow-x:auto;padding:10px 0 12px;scrollbar-width:none;
-webkit-mask-image:linear-gradient(90deg,#000 88%,transparent);mask-image:linear-gradient(90deg,#000 88%,transparent)}
@media(min-width:860px){.cats{flex-wrap:wrap;overflow:visible;-webkit-mask-image:none;mask-image:none}}
.cats::-webkit-scrollbar{display:none}
.chip{flex:none;display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);background:var(--surface);color:var(--ink);
border-radius:999px;padding:7px 12px;font:inherit;font-size:.85rem;cursor:pointer;white-space:nowrap}
.chip b{font-weight:600;color:var(--muted);font-size:.75rem}
.chip[aria-pressed=true]{background:var(--lime);color:var(--on-lime);border-color:var(--lime)}
.chip[aria-pressed=true] b{color:var(--on-lime)}
/* Hero */
.hero{position:relative;padding-top:28px;padding-bottom:8px;display:grid;gap:24px;align-items:center}
@media(min-width:900px){.hero{grid-template-columns:1.15fr .85fr;padding-top:40px;padding-bottom:16px}}
.kicker{display:inline-flex;align-items:center;gap:8px;font-size:.8rem;font-weight:700;color:var(--accent-text);
text-transform:uppercase;letter-spacing:.08em}
.dot{width:8px;height:8px;border-radius:50%;background:var(--lime);box-shadow:0 0 0 4px rgba(183,255,60,.18)}
.hero h1{font-size:clamp(1.9rem,5.2vw,3.2rem);line-height:1.04;letter-spacing:-.03em;margin:12px 0 12px;font-weight:900}
.hero h1 em{font-style:normal;color:var(--accent-text)}
.lead{color:var(--muted);font-size:1.02rem;max-width:56ch;margin:0}
.stats{display:flex;flex-wrap:wrap;gap:10px;margin:18px 0 0;padding:0;list-style:none}
.stats li{background:var(--surface);border:1px solid var(--line);border-radius:14px;padding:10px 14px;font-size:.85rem;color:var(--muted)}
.stats b{display:block;font-size:1.25rem;color:var(--ink);font-weight:800}
.radar{position:relative;width:min(100%,380px);aspect-ratio:1;margin:0 auto;border-radius:50%;
background:repeating-radial-gradient(circle,transparent 0 22%,rgba(128,87,255,.45) 22.3% 22.7%),
radial-gradient(circle,rgba(128,87,255,.16),transparent 70%);border:2px solid rgba(128,87,255,.6);overflow:hidden}
.radar::before,.radar::after{content:"";position:absolute;background:rgba(128,87,255,.35)}
.radar::before{left:50%;top:0;bottom:0;width:1px}.radar::after{top:50%;left:0;right:0;height:1px}
.sweep{position:absolute;inset:0;border-radius:50%;background:conic-gradient(from 0deg,rgba(183,255,60,.32),transparent 22%);
animation:spin 7s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
@media(prefers-reduced-motion:reduce){.sweep{animation:none}}
.blip{position:absolute;width:28%;aspect-ratio:1;border-radius:50%;background:#fff;border:3px solid var(--lime);
box-shadow:0 0 0 6px rgba(183,255,60,.14);overflow:hidden;transform:translate(-50%,-50%)}
.blip img{width:100%;height:100%;object-fit:contain;padding:10%}
.blip span{position:absolute;bottom:6%;left:50%;transform:translateX(-50%);background:var(--lime);color:var(--on-lime);
font-size:.7rem;font-weight:800;border-radius:6px;padding:0 5px}
/* Secciones */
section.block{padding-top:26px;padding-bottom:6px;scroll-margin-top:120px}
.head{display:flex;align-items:end;justify-content:space-between;gap:12px;margin-bottom:12px}
.head h2{margin:0;font-size:1.35rem;letter-spacing:-.02em;font-weight:800}
.head p{margin:2px 0 0;color:var(--muted);font-size:.88rem}
.more{color:var(--accent-text);font-size:.88rem;font-weight:700;text-decoration:none;white-space:nowrap}
.featured{display:grid;gap:14px;grid-template-columns:1fr}
@media(min-width:640px){.featured{grid-template-columns:repeat(3,1fr)}}
.rail{display:grid;grid-auto-flow:column;grid-auto-columns:minmax(172px,46%);gap:12px;overflow-x:auto;
scroll-snap-type:x mandatory;padding:2px 2px 12px;margin:0;list-style:none}
@media(min-width:720px){.rail{grid-auto-columns:minmax(216px,23%)}}
.rail>li{scroll-snap-align:start}
.tiles{display:grid;gap:12px;grid-template-columns:repeat(auto-fill,minmax(160px,1fr))}
.tile{display:flex;flex-direction:column;gap:8px;text-align:left;background:var(--surface);border:1px solid var(--line);
border-radius:18px;padding:12px;color:var(--ink);font:inherit;cursor:pointer}
.tile:hover{border-color:var(--violet)}
.tile strong{font-size:.95rem}.tile small{color:var(--muted)}
.thumbs{display:grid;grid-template-columns:repeat(3,1fr);gap:6px}
.thumbs img{width:100%;aspect-ratio:1;object-fit:contain;background:#fff;border-radius:10px;padding:4px}
/* Tarjeta */
.card{position:relative;background:var(--surface);border:1px solid var(--line);border-radius:18px;overflow:hidden;display:flex;
flex-direction:column;height:100%;transition:border-color .15s,transform .15s}
.card:hover{border-color:var(--violet);transform:translateY(-2px)}
.ph{position:relative;aspect-ratio:1;background:#fff;display:grid;place-items:center}
.ph img{width:100%;height:100%;object-fit:contain;padding:12px}
.noimg{color:#8a879a;font-size:.85rem}
.off{position:absolute;top:10px;left:10px;background:var(--lime);color:var(--on-lime);font-weight:900;border-radius:8px;
padding:3px 8px;font-size:.9rem}
.body{padding:12px 12px 14px;display:flex;flex-direction:column;gap:5px;flex:1}
.cat{font-size:.72rem;color:var(--muted);text-transform:uppercase;letter-spacing:.06em;font-weight:700}
.title{font-size:.95rem;margin:0;font-weight:600;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
overflow:hidden;min-height:2.75em;line-height:1.38}
.card--lg .title{font-size:1.05rem}
.was{color:var(--muted);text-decoration:line-through;font-size:.85rem}
.now{font-size:1.4rem;font-weight:900;letter-spacing:-.01em;line-height:1.1}
.card--lg .now{font-size:1.7rem}
.seller,.sold{font-size:.78rem;color:var(--muted);margin:0}
.seller b{color:var(--ink);font-weight:600}
.tag{align-self:flex-start;font-size:.7rem;font-weight:700;border-radius:999px;padding:2px 8px;border:1px solid var(--line);color:var(--muted)}
.tag.yes{border-color:rgba(128,87,255,.55);color:var(--accent-text)}
.cta{margin-top:auto;display:block;text-align:center;background:var(--lime);color:var(--on-lime);text-decoration:none;
font-weight:800;border-radius:12px;padding:11px 8px;font-size:.88rem;white-space:nowrap}
.cta:hover{filter:brightness(1.05)}
.hls{display:flex;flex-wrap:wrap;gap:4px}
.hl{font-size:.68rem;font-weight:800;border-radius:6px;padding:2px 6px;background:var(--surface-2);color:var(--ink)}
.hl-regalo{background:rgba(128,87,255,.22)}.hl-util{background:rgba(183,255,60,.16)}.hl-pcgamer{background:rgba(128,87,255,.35)}
.xmas{margin-top:14px;display:flex;align-items:center;justify-content:center;gap:10px;flex-wrap:wrap;text-align:center;
padding:12px 16px;border-radius:16px;background:linear-gradient(90deg,rgba(128,87,255,.35),rgba(183,255,60,.18));
border:1px solid rgba(183,255,60,.35);font-size:.92rem}
.xmas strong{color:var(--accent-text)}.spark{color:var(--lime);font-size:1.1rem}
.grid>li{content-visibility:auto;contain-intrinsic-size:auto 420px}
/* Explorar */
.toolbar{display:flex;flex-wrap:wrap;gap:10px;align-items:end;background:var(--surface);border:1px solid var(--line);
border-radius:18px;padding:12px;margin-bottom:14px}
.field{display:flex;flex-direction:column;gap:4px;font-size:.75rem;color:var(--muted);font-weight:600}
.field select,.field input{height:40px;border-radius:10px;border:1px solid var(--line);background:var(--bg);color:var(--ink);
font:inherit;font-size:.9rem;padding:0 10px;min-width:0}
.field.price{flex-direction:row;gap:6px;align-items:end}
.field.price input{width:110px}
.count{margin-left:auto;color:var(--muted);font-size:.85rem;align-self:center}
.reset{height:40px;border-radius:10px;border:1px solid var(--line);background:none;color:var(--ink);font:inherit;
font-size:.85rem;padding:0 12px;cursor:pointer}
.grid{list-style:none;margin:0 0 20px;padding:0;display:grid;gap:12px;grid-template-columns:repeat(2,minmax(0,1fr))}
@media(min-width:720px){.grid{grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}}
@media(min-width:1040px){.grid{grid-template-columns:repeat(4,minmax(0,1fr))}}
@media(max-width:340px){.grid{grid-template-columns:1fr}}
.empty{padding:40px 16px;text-align:center;color:var(--muted);background:var(--surface);border:1px dashed var(--line);border-radius:18px}
/* Confianza */
.trust{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));margin:0;padding:0;list-style:none}
.trust li{background:var(--surface);border:1px solid var(--line);border-radius:18px;padding:16px}
.trust b{display:block;margin-bottom:4px}
.trust p{margin:0;color:var(--muted);font-size:.88rem}
.notice{margin:14px 0 0;padding:12px 14px;border-radius:14px;border:1px solid var(--line);background:var(--surface);
font-size:.85rem;color:var(--muted)}
.notice strong{color:var(--ink)}
.demo{border-color:#B7FF3C;color:var(--ink)}
footer{border-top:1px solid var(--line);margin-top:30px;padding:24px 0 40px;color:var(--muted);font-size:.85rem}
footer p{margin:6px 0}
"""

THEME_JS = ("(function(){try{var t=localStorage.getItem('zuplia-theme')||'dark';"
            "document.documentElement.setAttribute('data-theme',t)}catch(e){}})();")

PAGE_JS = r"""
(function(){
var root=document.documentElement,tb=document.getElementById('theme');
function lbl(){var d=root.getAttribute('data-theme')!=='light';tb.textContent=d?'☀ Claro':'☾ Oscuro';
tb.setAttribute('aria-label',d?'Cambiar a tema claro':'Cambiar a tema oscuro')}
lbl();tb.addEventListener('click',function(){var t=root.getAttribute('data-theme')==='light'?'dark':'light';
root.setAttribute('data-theme',t);try{localStorage.setItem('zuplia-theme',t)}catch(e){}lbl()});
var grid=document.getElementById('grid');if(!grid)return;
var items=[].slice.call(grid.children),q=document.getElementById('q'),cat=document.getElementById('f-cat'),
mn=document.getElementById('f-min'),mx=document.getElementById('f-max'),so=document.getElementById('f-sort'),
cnt=document.getElementById('count'),none=document.getElementById('none'),ex=document.getElementById('explorar');
function norm(s){return(s||'').normalize('NFD').replace(/[̀-ͯ]/g,'').toLowerCase().replace(/[^a-z0-9]+/g,' ').trim()}
function apply(){var words=norm(q.value).split(' ').filter(Boolean),c=cat.value,a=parseFloat(mn.value),b=parseFloat(mx.value),n=0;
var vis=items.filter(function(li){var d=li.dataset,p=+d.price,ok=(!c||d.cat===c)&&(isNaN(a)||p>=a)&&(isNaN(b)||p<=b)&&
words.every(function(w){return d.t.indexOf(w)>=0});li.hidden=!ok;if(ok)n++;return ok});
var k=so.value,f={score:function(x,y){return y.dataset.score-x.dataset.score},disc:function(x,y){return y.dataset.disc-x.dataset.disc},
asc:function(x,y){return x.dataset.price-y.dataset.price},desc:function(x,y){return y.dataset.price-x.dataset.price},
recent:function(x,y){return(y.dataset.added>x.dataset.added?1:y.dataset.added<x.dataset.added?-1:y.dataset.score-x.dataset.score)}}[k];
items.slice().sort(f).forEach(function(li){grid.appendChild(li)});
cnt.textContent=n+(n===1?' oferta':' ofertas');none.hidden=n>0;
[].forEach.call(document.querySelectorAll('.chip[data-f]'),function(ch){ch.setAttribute('aria-pressed',ch.dataset.f===c?'true':'false')})}
function go(){ex.scrollIntoView({behavior:'smooth',block:'start'})}
var tmr;q.addEventListener('input',function(){clearTimeout(tmr);tmr=setTimeout(apply,120)});
document.getElementById('sform').addEventListener('submit',function(e){e.preventDefault();apply();go()});
[cat,mn,mx,so].forEach(function(el){el.addEventListener('input',apply);el.addEventListener('change',apply)});
document.getElementById('reset').addEventListener('click',function(){q.value='';cat.value='';mn.value='';mx.value='';so.value='score';apply()});
[].forEach.call(document.querySelectorAll('[data-f]'),function(el){el.addEventListener('click',function(){
cat.value=el.dataset.f;apply();go()})});
apply()})();
"""

SEARCH_SVG = ('<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" '
              'stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>')


def _e(s) -> str:
    return html.escape(str(s), quote=True)


def render_card(o: dict, size: str = "") -> str:
    url = o["affiliate_url"] if o["is_affiliate"] else o["permalink"]
    img = (f'<img src="{_e(o["image"])}" alt="{_e(o["title"])}" width="400" height="400" loading="lazy" decoding="async">'
           if o["image"] else '<span class="noimg">Sin imagen</span>')
    was = (f'<span class="was"><span class="sr">Precio anterior: </span>{_e(format_ars(o["original_price"]))}</span>'
           if o.get("original_price") else "")
    off = f'<span class="off">-{int(round(o["discount"]))}%</span>' if o.get("discount") else ""
    seller = (f'<p class="seller">Vendido por <b>{_e(o["seller"])}</b> · en {_e(o["store"])}</p>' if o.get("seller")
              else f'<p class="seller">Comprás en <b>{_e(o["store"])}</b></p>')
    sold = (f'<p class="sold">{_e(format_sold(o["sold"]))} · según {_e(o["store"])}</p>' if o.get("sold") else "")
    tag = ('<span class="tag yes" title="Zuplia puede recibir una comisión por esta compra">Link afiliado</span>'
           if o["is_affiliate"] else '<span class="tag" title="Este enlace no genera comisión">Sin monetizar</span>')
    hl = "".join(f'<span class="hl hl-{_e(t)}">{_e(HIGHLIGHT_TAGS[t])}</span>' for t in (o.get("tags") or [])
                 if t in HIGHLIGHT_TAGS)
    return (f'<article class="card{" card--lg" if size == "lg" else ""}">'
            f'<div class="ph">{img}{off}</div><div class="body">{('<div class="hls">' + hl + '</div>') if hl else ''}'
            f'<span class="cat">{_e(o.get("category_icon", ""))} {_e(o["category_label"])}</span>'
            f'<h3 class="title">{_e(o["title"])}</h3>{was}'
            f'<span class="now"><span class="sr">Precio actual: </span>{_e(format_ars(o["price"]))}</span>'
            f'{seller}{sold}{tag}'
            f'<a class="cta" href="{_e(url)}" target="_blank" rel="sponsored nofollow noopener noreferrer">'
            f'Ver oferta <span aria-hidden="true">↗</span></a></div></article>')


def plan_sections(offers: list, campaign: str = "") -> dict:
    """Arma las secciones de la portada evitando repetir productos de más."""
    limit = 1 if len(offers) >= 30 else 2  # cuántas veces puede aparecer un producto en destacados/rieles
    uses = {}

    def take(cands, n):
        out = []
        for o in cands:
            if uses.get(o["id"], 0) < limit and o not in out:
                out.append(o)
                if len(out) == n:
                    break
        for o in out:
            uses[o["id"]] = uses.get(o["id"], 0) + 1
        return out

    by_score = sorted(offers, key=lambda o: -o["score"])
    featured, cats = [], set()
    for o in by_score:  # destacadas: las mejores de categorías distintas (variedad)
        if o["category"] not in cats and o.get("image"):
            featured.append(o)
            cats.add(o["category"])
        if len(featured) == 3:
            break
    for o in featured:
        uses[o["id"]] = limit  # no se repiten en los rieles
    camp = [o for o in sorted(offers, key=lambda o: -o["score"]) if campaign and o.get("campaign") == campaign]
    gift_her = take([o for o in camp if o.get("audience") in ("mujer", "unisex")], 10)
    gift_him = take([o for o in camp if o.get("audience") in ("hombre", "unisex")], 10)
    tagged = lambda t: [o for o in by_score if t in (o.get("tags") or [])]  # noqa: E731
    pcgamer = take(tagged("pcgamer"), 12)
    gifts = tagged("regalo") + [o for o in camp if "regalo" not in (o.get("tags") or [])]
    gifts.sort(key=lambda o: -o["score"])
    gift_lo = take([o for o in gifts if o["price"] <= 20000], 12)
    gift_mid = take([o for o in gifts if 20000 < o["price"] <= 60000], 12)
    gift_hi = take([o for o in gifts if 60000 < o["price"]], 12)
    util = take(tagged("util"), 12)
    best = take(by_score, 8)
    with_sold = [o for o in offers if o.get("sold")]
    popular = take(sorted(with_sold, key=lambda o: (-o["sold"], -o["score"])), 8) if len(with_sold) >= 3 else []
    deals = take(sorted(offers, key=lambda o: (-o["discount"], -o["score"])), 8)
    dates = {o.get("added") for o in offers if o.get("added")}
    latest = take(sorted(offers, key=lambda o: (o.get("added") or "", o["score"]), reverse=True), 8) if len(dates) > 1 else []
    return {"featured": featured, "best": best, "popular": popular, "deals": deals, "latest": latest,
            "gift_her": gift_her, "gift_him": gift_him, "pcgamer": pcgamer, "util": util,
            "gift_lo": gift_lo, "gift_mid": gift_mid, "gift_hi": gift_hi}


def render_html(payload: dict, cfg: Config, now: dt.datetime) -> str:
    e = _e
    offers = payload["offers"]
    demo = payload["mode"] == "demo"
    n_aff, total = payload["monetized"], len(offers)
    title = cfg.site_title
    if n_aff == 0:
        disclosure = ("Por ahora ningún enlace de esta página es de afiliado. Cuando lo sean, vas a verlo marcado como "
                      "«Link afiliado» en cada oferta.")
    elif n_aff == total:
        disclosure = (f"Los enlaces de esta página son enlaces de afiliado. Si comprás a través de ellos, {title} puede "
                      "recibir una comisión, sin costo adicional para vos.")
    else:
        disclosure = (f"Algunos enlaces de esta página son de afiliado ({n_aff} de {total}, marcados como «Link afiliado»). "
                      f"Si comprás a través de ellos, {title} puede recibir una comisión, sin costo adicional para vos.")
    updated = f"{fecha_larga(now)}, {hora(now)} h"
    short_updated = f"{now.day}/{now.month} {hora(now)}"
    cats_present = []
    for c in CATEGORY_LIST:
        k = c["key"]
        items = [o for o in offers if o["category"] == k]
        if items:
            cats_present.append((c, items))
    in_campaign = campaign_active(cfg, now.date())
    xmas_band = (f'<div class="xmas wrap" role="note"><span class="spark" aria-hidden="true">✦</span>'
                 f'<strong>Especial {e(cfg.campaign_label)}</strong> · Regalos para todos los gustos y presupuestos, '
                 f'con descuento verificado. Comprás en Mercado Libre.<span class="spark" aria-hidden="true">✦</span></div>'
                 if in_campaign else "")
    secs = plan_sections(offers, cfg.campaign if in_campaign else "") if offers else {}

    def rail(key, heading, sub):
        lst = secs.get(key) or []
        if len(lst) < 3:
            return ""
        return (f'<section class="block wrap" aria-labelledby="h-{key}"><div class="head"><div>'
                f'<h2 id="h-{key}">{e(heading)}</h2><p>{e(sub)}</p></div>'
                f'<a class="more" href="#explorar">Ver todas →</a></div>'
                f'<ul class="rail">{"".join(f"<li>{render_card(o)}</li>" for o in lst)}</ul></section>')

    blips = ""
    for o, (x, y) in zip(secs.get("featured", []), [(32, 30), (72, 46), (40, 74)]):
        blips += (f'<div class="blip" style="left:{x}%;top:{y}%"><img src="{e(o["image"])}" alt="" loading="lazy">'
                  f'<span>-{int(round(o["discount"]))}%</span></div>')
    max_disc = max((o["discount"] for o in offers), default=0)
    hero = (f'<section class="hero wrap"><div>'
            f'<span class="kicker"><span class="dot"></span>Radar activo · {e(short_updated)} h (Argentina)</span>'
            + (f'<h1>Regalos de {e(cfg.campaign_label)} con <em>descuento real</em></h1>' if in_campaign else
               '<h1>Oportunidades reales en <em>todo tipo</em> de productos</h1>') +
            f'<p class="lead">{e(title)} rastrea ofertas de Mercado Libre Argentina y solo muestra descuentos verificados: '
            f'el precio anterior tiene que existir y ser mayor al actual. La compra se hace en Mercado Libre.</p>'
            f'<ul class="stats"><li><b>{total}</b>ofertas verificadas</li><li><b>{len(cats_present)}</b>categorías</li>'
            f'<li><b>{int(round(max_disc))}%</b>descuento máximo</li></ul></div>'
            f'<div class="radar" aria-hidden="true"><div class="sweep"></div>{blips}</div></section>')
    featured = ""
    if secs.get("featured"):
        featured = (f'<section class="block wrap" aria-labelledby="h-dest"><div class="head"><div>'
                    f'<h2 id="h-dest">Ofertas destacadas</h2><p>Lo mejor del radar, de categorías distintas.</p></div></div>'
                    f'<div class="featured">{"".join(render_card(o, "lg") for o in secs["featured"])}</div></section>')
    tiles = ""
    if cats_present:
        t = []
        for c, items in cats_present:
            thumbs = "".join(f'<img src="{e(o["image"])}" alt="" loading="lazy">' for o in items[:3] if o["image"])
            t.append(f'<button class="tile" type="button" data-f="{e(c["key"])}"><strong>{e(c["icon"])} {e(c["label"])}</strong>'
                     f'<small>{len(items)} {"oferta" if len(items) == 1 else "ofertas"}</small>'
                     f'<span class="thumbs">{thumbs}</span></button>')
        tiles = (f'<section class="block wrap" aria-labelledby="h-cat"><div class="head"><div>'
                 f'<h2 id="h-cat">Selecciones por categoría</h2><p>Elegí un rubro y te mostramos sus ofertas.</p></div></div>'
                 f'<div class="tiles">{"".join(t)}</div></section>')
    chips = "".join(f'<button class="chip" type="button" data-f="{e(c["key"])}" aria-pressed="false">{e(c["icon"])} '
                    f'{e(c["label"])} <b>{len(items)}</b></button>' for c, items in cats_present)
    chips = (f'<nav class="cats wrap" aria-label="Categorías"><button class="chip" type="button" data-f="" '
             f'aria-pressed="true">Todas <b>{total}</b></button>{chips}</nav>') if offers else ""
    options = "".join(f'<option value="{e(c["key"])}">{e(c["label"])} ({len(items)})</option>' for c, items in cats_present)
    grid_items = []
    for o in offers:
        t = normalize_text(f'{o["title"]} {o["category_label"]} {o.get("seller", "")}')
        grid_items.append(f'<li data-cat="{e(o["category"])}" data-price="{o["price"]:.2f}" data-disc="{o["discount"]}" '
                          f'data-score="{o["score"]}" data-added="{e(o.get("added", ""))}" data-t="{e(t)}">'
                          f'{render_card(o)}</li>')
    if offers:
        explore = (f'<section class="block wrap" id="explorar" aria-labelledby="h-exp"><div class="head"><div>'
                   f'<h2 id="h-exp">Explorar todas las ofertas</h2><p>Filtrá por categoría y precio, u ordená a tu gusto.</p>'
                   f'</div></div><div class="toolbar">'
                   f'<label class="field">Categoría<select id="f-cat"><option value="">Todas</option>{options}</select></label>'
                   f'<div class="field price"><label class="field">Precio desde<input id="f-min" type="number" min="0" '
                   f'inputmode="numeric" placeholder="$ mín."></label><label class="field">hasta<input id="f-max" '
                   f'type="number" min="0" inputmode="numeric" placeholder="$ máx."></label></div>'
                   f'<label class="field">Ordenar por<select id="f-sort"><option value="score">Relevancia</option>'
                   f'<option value="disc">Mayor descuento verificado</option><option value="asc">Menor precio</option>'
                   f'<option value="desc">Mayor precio</option><option value="recent">Más recientes</option></select></label>'
                   f'<button class="reset" id="reset" type="button">Limpiar</button>'
                   f'<span class="count" id="count" aria-live="polite">{total} ofertas</span></div>'
                   f'<ul class="grid" id="grid">{"".join(grid_items)}</ul>'
                   f'<p class="empty" id="none" hidden>No encontramos ofertas con esos filtros. Probá con otra búsqueda.</p>'
                   f'</section>')
    else:
        explore = ('<section class="block wrap"><div class="empty"><p><strong>Todavía no hay ofertas confirmadas.</strong></p>'
                   '<p>Solo publicamos ofertas con descuento verificable. Volvé a pasar más tarde.</p></div></section>')
    demo_box = ('<p class="notice demo"><strong>MODO DEMO:</strong> todos los productos, precios e imágenes son ficticios. '
                'No son ofertas reales.</p>' if demo else "")
    trust = (f'<section class="block wrap" aria-labelledby="h-trust"><div class="head"><div><h2 id="h-trust">Cómo funciona '
             f'{e(title)}</h2></div></div><ul class="trust">'
             f'<li><b>Descuentos verificados</b><p>Calculamos el descuento comparando el precio actual con el precio anterior '
             f'informado. Si no hay precio anterior, no es oferta para nosotros.</p></li>'
             f'<li><b>Comprás en Mercado Libre</b><p>{e(title)} no vende productos: cada botón te lleva a la publicación, '
             f'donde se hace la compra, el pago y el envío.</p></li>'
             f'<li><b>Precios que cambian</b><p>Precios, descuentos y stock pueden cambiar en cualquier momento. '
             f'Verificá siempre en la publicación antes de comprar.</p></li>'
             f'<li><b>Enlaces de afiliado</b><p>{e(disclosure)}</p></li></ul></section>')
    canonical = f'<link rel="canonical" href="{e(cfg.site_url)}">' if cfg.site_url else ""
    og_url = f'<meta property="og:url" content="{e(cfg.site_url)}">' if cfg.site_url else ""
    og_img = (f'<meta property="og:image" content="{e(cfg.site_url.rstrip("/") + "/" + LOGO_PATH)}">' if cfg.site_url else "")
    desc = (f"{title}: {cfg.site_tagline}. Ofertas de todo tipo de productos con descuento verificado. "
            f"Actualizado el {fecha_larga(now)}.")
    return f"""<!doctype html>
<html lang="es-AR" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)} — {e(cfg.site_tagline)}{' (DEMO)' if demo else ''}</title>
<meta name="description" content="{e(desc)}">
<meta property="og:title" content="{e(title)} — {e(cfg.site_tagline)}">
<meta property="og:description" content="{e(desc)}">
<meta property="og:type" content="website">
{og_url}
{og_img}
{canonical}
<meta name="theme-color" content="#09090D">
<link rel="icon" type="image/png" href="{FAVICON_PATH}">
<link rel="apple-touch-icon" href="{LOGO_PATH}">
<script>{THEME_JS}</script>
<style>{CSS}</style>
</head>
<body>
<header class="top"><div class="wrap bar">
<a class="brand" href="./"><img src="{LOGO_PATH}" alt="" width="40" height="40"><span>{e(title)}<small>{e(cfg.site_tagline)}</small></span></a>
<form class="search" id="sform" role="search"><label class="sr" for="q">Buscar ofertas</label>{SEARCH_SVG}
<input id="q" type="search" placeholder="Buscá zapatillas, perfumes, cafeteras…" autocomplete="off"></form>
<span class="spacer"></span>
<button id="theme" class="theme" type="button">☀ Claro</button>
</div></header>{chips}
<main>
{hero}
{xmas_band}
<div class="wrap">{demo_box}<p class="notice"><strong>Transparencia:</strong> {e(disclosure)}</p></div>
{featured}
{rail("gift_her", f"Regalos de {cfg.campaign_label} para ella", "Belleza, perfumes y cuidado personal con descuento verificado.")}
{rail("gift_him", f"Regalos de {cfg.campaign_label} para él", "Perfumes, afeitadoras y cuidado personal con descuento verificado.")}
{rail("gift_lo", "🎁 Regalos hasta $20.000", "Ideas para regalar sin gastar de más, con descuento verificado.")}
{rail("gift_mid", "🎁 Regalos de $20.000 a $60.000", "El rango más elegido para regalar en las fiestas.")}
{rail("gift_hi", "🎁 Regalos especiales, más de $60.000", "Para quedar muy bien: tecnología, perfumes, electro y más.")}
{rail("pcgamer", "🖥️ PC Gamer en oferta", "Equipos armados con descuento verificado. Revisá bien las especificaciones antes de comprar.")}
{rail("util", "✅ Útiles y a buen precio", "Cosas que sirven todos los días, baratas y muy vendidas.")}
{rail("best", "Mejores oportunidades", "Ordenadas por nuestro puntaje: descuento, categoría, precio y calidad de la publicación.")}
{rail("popular", "Populares", "Las más vendidas según los datos que muestra Mercado Libre.")}
{rail("deals", "Mayores descuentos verificados", "Precio anterior comprobado contra el precio actual.")}
{rail("latest", "Últimos hallazgos", "Lo más reciente que detectó el radar.")}
{tiles}
{explore}
{trust}
</main>
<footer><div class="wrap">
<p><strong>{e(title)}</strong> · {e(cfg.site_tagline)}. Selección de ofertas de Mercado Libre Argentina.</p>
<p>{e(disclosure)}</p>
<p>Las compras se realizan en Mercado Libre. Precios, descuentos y stock pueden cambiar sin aviso.</p>
<p>Sitio independiente: no está operado ni respaldado por Mercado Libre. Última actualización: {e(updated)} (hora de Argentina).</p>
</div></footer>
<script>{PAGE_JS}</script>
</body>
</html>
"""


def ensure_brand_assets(paths: Paths) -> None:
    """Genera el favicon a partir del logo (si existe) para que la web no dependa de nada externo."""
    logo = paths.docs / LOGO_PATH
    fav = paths.docs / FAVICON_PATH
    if not logo.exists():
        return
    if fav.exists() and fav.stat().st_mtime >= logo.stat().st_mtime:
        return
    from PIL import Image

    with Image.open(logo) as im:
        im = im.convert("RGBA")
        im.thumbnail((64, 64), Image.LANCZOS)
        fav.parent.mkdir(parents=True, exist_ok=True)
        im.save(fav, optimize=True)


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
    logo_dst = paths.docs / LOGO_PATH
    if BRAND_LOGO.exists() and (not logo_dst.exists() or logo_dst.read_bytes() != BRAND_LOGO.read_bytes()):
        logo_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(BRAND_LOGO, logo_dst)
    ensure_brand_assets(paths)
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


# Identidad Zuplia
BG_TOP, BG_BOTTOM = (9, 9, 13), (23, 21, 31)      # negro profundo -> negro carbón
ACCENT = (183, 255, 60)                            # verde lima
VIOLET = (128, 87, 255)                            # violeta
ON_ACCENT = (9, 9, 13)                             # texto sobre lima
WHITE, MUTED = (255, 255, 255), (150, 147, 159)    # blanco y gris secundario


# Formatos de carrusel: TikTok (9:16) e Instagram feed (4:5). Cada uno con su diagramación.
FORMATS = {"tiktok": (1080, 1920), "instagram": (1080, 1350)}
LAYOUTS = {
    1920: dict(brand=160, kicker=330, top=470, top_size=250, l1=760, l1_size=150, l2=930, l2_size=150, l2t_size=140,
               date=1130, date_size=54, thumbs=1290, thumb=150, swipe=1510, swipe_size=56, tag=1610, tag_size=40,
               chip=110, card=(80, 220, 1000, 1060), badge=(880, 300, 130), title=1110, title_size=60, title_lh=76,
               was=1290, was_size=58, price_dy=70, price_size=132, cta=1570, cta_h=120, cta_size=58,
               note1=1722, note2=1768, note_size=32,
               f_logo=(230, 300), f_title=600, f_title_size=110, f_t1=760, f_t2=840, f_t_size=60, f_cta=1000, f_cta_h=140,
               f_cta_size=66, f_handle=1165, f_share1=1250, f_share2=1320, f_share_size=54, f_brand=1470, f_aff=1600,
               glow=(-420, 1460, 380, 2260)),
    1350: dict(brand=50, kicker=170, top=262, top_size=200, l1=490, l1_size=120, l2=612, l2_size=120, l2t_size=112,
               date=760, date_size=44, thumbs=850, thumb=130, swipe=1030, swipe_size=50, tag=1110, tag_size=36,
               chip=50, card=(90, 130, 990, 770), badge=(885, 235, 100), title=790, title_size=52, title_lh=64,
               was=920, was_size=50, price_dy=52, price_size=104, cta=1112, cta_h=100, cta_size=50,
               note1=1240, note2=1278, note_size=26,
               f_logo=(220, 70), f_title=330, f_title_size=96, f_t1=465, f_t2=530, f_t_size=50, f_cta=640, f_cta_h=120,
               f_cta_size=58, f_handle=780, f_share1=860, f_share2=915, f_share_size=46, f_brand=1010, f_aff=1120,
               glow=(-420, 1000, 320, 1700)),
}


def _background(H=SLIDE_H):
    from PIL import Image, ImageDraw

    L = LAYOUTS[H]
    grad = Image.linear_gradient("L").resize((SLIDE_W, H))
    img = Image.composite(Image.new("RGB", (SLIDE_W, H), BG_BOTTOM), Image.new("RGB", (SLIDE_W, H), BG_TOP), grad)
    d = ImageDraw.Draw(img, "RGBA")
    cx, cy = 980, 140  # radar de la marca, sutil, en la esquina
    for r in (220, 380, 540, 700):
        d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(128, 87, 255, 38), width=3)
    d.line((cx - 720, cy, cx + 100, cy), fill=(128, 87, 255, 30), width=2)
    d.line((cx, cy - 100, cx, cy + 720), fill=(128, 87, 255, 30), width=2)
    d.ellipse(L["glow"], fill=(183, 255, 60, 22))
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


_LOGO_CACHE = {}


def _logo(img, d, x, y, size):
    """Pega el logo de Zuplia (assets/zuplia-logo.webp) en círculo; si no está, dibuja una Z simple."""
    from PIL import Image, ImageDraw

    x, y, size = int(x), int(y), int(size)
    if BRAND_LOGO.exists():
        if size not in _LOGO_CACHE:
            with Image.open(BRAND_LOGO) as lg:
                lg = lg.convert("RGB").resize((size, size), Image.LANCZOS)
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
            _LOGO_CACHE[size] = (lg, mask)
        lg, mask = _LOGO_CACHE[size]
        img.paste(lg, (x, y), mask)
        return
    d.ellipse((x, y, x + size, y + size), fill=BG_TOP, outline=VIOLET, width=max(3, size // 20))
    f = get_font(int(size * 0.62), True)
    tw = d.textlength("Z", font=f)
    d.text((x + (size - tw) / 2, y + size * 0.12), "Z", font=f, fill=ACCENT)


def _brand_row(img, d, y, title):
    f = get_font(50, True)
    w = 84 + 20 + d.textlength(title, font=f)
    x = (SLIDE_W - w) / 2
    _logo(img, d, x, y, 84)
    d.text((x + 104, y + 12), title, font=f, fill=WHITE)


def _demo_mark(d, H=SLIDE_H):
    f = get_font(36, True)
    label = "DEMO · CONTENIDO FICTICIO"
    w = d.textlength(label, font=f)
    x0, y0 = (SLIDE_W - w - 60) / 2, H - 100
    d.rounded_rectangle((x0, y0, x0 + w + 60, y0 + 60), 30, fill=VIOLET)
    d.text((x0 + 30, y0 + 9), label, font=f, fill=WHITE)


def _sparkles(d, H=SLIDE_H):
    """Destellos sutiles (estrellas de 4 puntas) para piezas de campaña."""
    k = H / 1920
    pts = [(110, 300, 18, ACCENT), (980, 440, 14, WHITE), (60, 1010, 12, WHITE), (1020, 1180, 18, ACCENT),
           (70, 760, 10, VIOLET), (1010, 860, 12, VIOLET), (990, 1720, 12, WHITE), (90, 1700, 14, ACCENT)]
    for x, y, r, col in pts:
        y = y * k
        d.polygon([(x, y - r * 2.2), (x + r * .45, y - r * .45), (x + r * 2.2, y), (x + r * .45, y + r * .45),
                   (x, y + r * 2.2), (x - r * .45, y + r * .45), (x - r * 2.2, y), (x - r * .45, y - r * .45)], fill=col)


def _pill(d, y, h, text, font, fill=ACCENT, ink=None, pad=60):
    w = d.textlength(text, font=font)
    x0 = (SLIDE_W - w - 2 * pad) / 2
    d.rounded_rectangle((x0, y, x0 + w + 2 * pad, y + h), h // 2, fill=fill)
    d.text((x0 + pad, y + (h - font.size) / 2 - 4), text, font=font, fill=ink or ON_ACCENT)


def render_cover(n: int, now: dt.datetime, cfg: Config, thumbs: list, demo=False, theme=None, H=SLIDE_H):
    from PIL import Image, ImageDraw

    L = LAYOUTS[H]
    img = _background(H)
    d = ImageDraw.Draw(img)
    _brand_row(img, d, L["brand"], cfg.site_title)
    if theme:
        _sparkles(d, H)
        fk = get_font(46, True)
        _pill(d, L["kicker"], 76, f"ESPECIAL {theme['label'].upper()}", fk, fill=VIOLET, ink=WHITE, pad=36)
        _center(d, L["top"], f"TOP {n}", get_font(L["top_size"], True), ACCENT)
        _center(d, L["l1"], "REGALOS", get_font(L["l1_size"], True), WHITE)
        _center(d, L["l2"], theme["for"], get_font(L["l2t_size"], True), ACCENT)
    else:
        _center(d, L["top"], f"TOP {n}", get_font(L["top_size"], True), ACCENT)
        _center(d, L["l1"], "OFERTAS", get_font(L["l1_size"], True), WHITE)
        _center(d, L["l2"], "DE HOY", get_font(L["l2_size"], True), WHITE)
    _center(d, L["date"], fecha_larga(now).capitalize(), get_font(L["date_size"]), MUTED)
    size, gap = L["thumb"], 24
    k = len(thumbs)
    x0 = (SLIDE_W - (k * size + (k - 1) * gap)) / 2
    for i, t in enumerate(thumbs):
        tile = Image.new("RGB", (size, size), WHITE)
        th = t.copy()
        th.thumbnail((size - 20, size - 20))
        tile.paste(th, ((size - th.width) // 2, (size - th.height) // 2))
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, size, size), 28, fill=255)
        img.paste(tile, (int(x0 + i * (size + gap)), L["thumbs"]), mask)
    _center(d, L["swipe"], "Deslizá para verlas  →", get_font(L["swipe_size"], True), WHITE)
    _center(d, L["tag"], cfg.site_tagline, get_font(L["tag_size"]), MUTED)
    if demo:
        _demo_mark(d, H)
    return img


def render_product(o: dict, photo, idx: int, total: int, cfg: Config, demo=False, theme=None, H=SLIDE_H,
                   cta="LINK EN MI BIO"):
    from PIL import Image, ImageDraw

    L = LAYOUTS[H]
    img = _background(H)
    d = ImageDraw.Draw(img)
    fchip = get_font(40, True)
    label = f"{idx}/{total}" + (f" · {theme['for']}" if theme else "")
    w = d.textlength(label, font=fchip)
    cy0 = L["chip"]
    d.rounded_rectangle((80, cy0, 80 + w + 56, cy0 + 70), 35, fill=ACCENT)
    d.text((108, cy0 + 8), label, font=fchip, fill=ON_ACCENT)
    cat = category_label(o["category"]).upper()
    fcat = get_font(36, True)
    cw = d.textlength(cat, font=fcat)
    if 80 + w + 56 + 30 > SLIDE_W - 80 - cw - 56:  # no entran los dos chips: categoría corta
        cat = re.split(r" Y |,", cat)[0].strip()
        cw = d.textlength(cat, font=fcat)
    d.rounded_rectangle((SLIDE_W - 80 - cw - 56, cy0, SLIDE_W - 80, cy0 + 70), 35, outline=VIOLET, width=4)
    d.text((SLIDE_W - 80 - cw - 28, cy0 + 11), cat, font=fcat, fill=WHITE)
    card = L["card"]
    d.rounded_rectangle(card, 48, fill=WHITE)
    box_w, box_h = card[2] - card[0] - 110, card[3] - card[1] - 110
    scale = min(box_w / photo.width, box_h / photo.height)  # agranda o achica para llenar la tarjeta
    ph = photo.resize((max(1, int(photo.width * scale)), max(1, int(photo.height * scale))), Image.LANCZOS)
    img.paste(ph, (card[0] + (card[2] - card[0] - ph.width) // 2, card[1] + (card[3] - card[1] - ph.height) // 2))
    bx, by, r = L["badge"]
    d.ellipse((bx - r, by - r, bx + r, by + r), fill=ACCENT, outline=VIOLET, width=10)
    pct = f"-{int(round(o['discount']))}%"
    fb = get_font(int(r * 0.65), True)
    d.text((bx - d.textlength(pct, font=fb) / 2, by - r * 0.55), pct, font=fb, fill=ON_ACCENT)
    fo = get_font(int(r * 0.31), True)
    d.text((bx - d.textlength("OFF", font=fo) / 2, by + r * 0.17), "OFF", font=fo, fill=ON_ACCENT)
    title = o["title"].replace("[DEMO] ", "")
    ft = get_font(L["title_size"], True)
    lines = _wrap(d, title, ft, 900, 2)
    shift = L["title_lh"] // 2 if len(lines) == 1 else 0
    y = L["title"] + shift
    for line in lines:
        d.text((90, y), line, font=ft, fill=WHITE)
        y += L["title_lh"]
    fw = get_font(L["was_size"])
    was = format_ars(o["original_price"])
    wy = L["was"] - shift
    d.text((90, wy), was, font=fw, fill=MUTED)
    ww = d.textlength(was, font=fw)
    d.line((86, wy + L["was_size"] * 0.62, 94 + ww, wy + L["was_size"] * 0.62), fill=MUTED, width=5)
    d.text((84, wy + L["price_dy"]), format_ars(o["price"]), font=get_font(L["price_size"], True), fill=WHITE)
    _pill(d, L["cta"], L["cta_h"], cta, get_font(L["cta_size"], True))
    fn = get_font(L["note_size"])
    _center(d, L["note1"], "Precio al momento de publicar. Puede cambiar.", fn, MUTED)
    _center(d, L["note2"], "La compra se realiza en Mercado Libre.", fn, MUTED)
    if demo:
        _demo_mark(d, H)
    return img


def render_final(cfg: Config, any_affiliate: bool, demo=False, theme=None, H=SLIDE_H, cta="VER TODAS EN MI BIO",
                 where="el link de mi bio", handle=""):
    from PIL import ImageDraw

    L = LAYOUTS[H]
    img = _background(H)
    d = ImageDraw.Draw(img)
    lx, size = L["f_logo"][1], L["f_logo"][0]
    _logo(img, d, (SLIDE_W - size) / 2, lx, size)
    ft = get_font(L["f_t_size"])
    if theme:
        _sparkles(d, H)
        _center(d, L["f_title"], "¡Felices fiestas!", get_font(L["f_title_size"], True), WHITE)
        _center(d, L["f_t1"], f"Más regalos con descuento en {cfg.site_title}:", get_font(L["f_t_size"] - 6), MUTED)
    else:
        _center(d, L["f_title"], "¿Te sirvieron?", get_font(L["f_title_size"], True), WHITE)
        _center(d, L["f_t1"], f"Todas las ofertas están en {cfg.site_title}:", ft, MUTED)
    _center(d, L["f_t2"], where, ft, MUTED)
    _pill(d, L["f_cta"], L["f_cta_h"], cta, get_font(L["f_cta_size"], True), pad=70)
    if handle:
        _center(d, L["f_handle"], handle, get_font(L["f_share_size"], True), ACCENT)
    fs = get_font(L["f_share_size"], True)
    _center(d, L["f_share1"], "Guardá este carrusel y compartilo", fs, WHITE)
    _center(d, L["f_share2"], "con quien esté buscando ofertas", fs, WHITE)
    _brand_row(img, d, L["f_brand"], cfg.site_title)
    if any_affiliate:
        _center(d, L["f_aff"], "Contiene enlaces de afiliado", get_font(36), MUTED)
    if demo:
        _demo_mark(d, H)
    return img


def variant_texts(cfg: Config, fmt: str) -> dict:
    """Textos de llamada a la acción según la red: TikTok manda a Instagram; Instagram, a la bio."""
    handle = cfg.instagram_user
    if fmt == "tiktok":
        return {"cta": cfg.tiktok_cta, "final_cta": "BUSCAME EN INSTAGRAM", "where": "el link está en mi Instagram",
                "handle": handle,
                "caption": f"en {cfg.site_title}: el link está en mi Instagram{(' ' + handle) if handle else ''} 👆"}
    return {"cta": cfg.instagram_cta, "final_cta": "VER TODAS EN MI BIO", "where": "el link de mi bio", "handle": "",
            "caption": f"en {cfg.site_title}: link en mi bio 👆"}


def build_caption(picked: list, cfg: Config, now: dt.datetime, demo=False, theme=None, fmt="instagram") -> str:
    lines = []
    if demo:
        lines.append("[DEMO — contenido ficticio de prueba]")
    if theme:
        lines.append(f"Top {len(picked)} regalos de {theme['label']} {theme['for'].lower()} con descuento verificado 🎁")
    else:
        lines.append(f"Top {len(picked)} ofertas de hoy en Mercado Libre ({now.day}/{now.month}) 🛍️")
    lines.append("")
    for i, o in enumerate(picked, 1):
        t = o["title"].replace("[DEMO] ", "")
        t = t if len(t) <= 60 else t[:57].rstrip() + "…"
        lines.append(f"{i}. {t} — {int(round(o['discount']))}% OFF")
    lines.append("")
    lines.append("Todas las ofertas, con su precio actualizado, " + variant_texts(cfg, fmt)["caption"])
    lines.append("Los precios pueden cambiar: revisalos antes de comprar.")
    if any(o.get("is_affiliate") for o in picked):
        lines.append("Contiene enlaces de afiliado: si comprás desde ahí puedo recibir una comisión, sin costo extra para vos.")
    lines.append("")
    tags = ["#ofertas", "#descuentos", "#mercadolibre", "#argentina"]
    if theme:
        extra = {"mujer": "#regalosparaella", "hombre": "#regalosparael"}.get(theme["audience"], "#regalos")
        tags = ["#regalosde" + normalize_key(theme["label"]).replace("-", ""), extra, "#ofertas", "#descuentos", "#argentina"]
    for o in picked:
        t = CAT_META.get(o["category"], {}).get("hashtag")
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
    for folder in (paths.carousel_images, paths.ig_images, paths.carousel / "images"):
        if folder.exists():
            for f in folder.glob("*.png"):
                f.unlink()
    for f in (paths.caption, paths.ig_caption, paths.carousel / "caption.txt"):
        if f.exists():
            f.unlink()


def pick_theme(candidates: list, cfg: Config, now: dt.datetime) -> dict | None:
    """En campaña, alterna 'para ella' / 'para él' según el día. None si no hay campaña o faltan productos."""
    if not campaign_active(cfg, now.date()):
        return None
    camp = [o for o in candidates if o.get("campaign") == cfg.campaign]
    order = ["mujer", "hombre"] if now.date().toordinal() % 2 == 0 else ["hombre", "mujer"]
    for aud in order + ["unisex"]:
        pool = camp if aud == "unisex" else [o for o in camp if o.get("audience") in (aud, "unisex")]
        if len(pool) >= cfg.carousel_min:
            return {"audience": aud, "label": cfg.campaign_label, "for": AUDIENCES[aud]}
    log.info("Campaña %s activa pero sin suficientes productos nuevos: carrusel normal.", cfg.campaign)
    return None


def generate_carousel(paths: Paths, cfg: Config, offers: list, now: dt.datetime, seen_path: Path,
                      demo=False, photo_loader=None) -> bool:
    """Genera el carrusel. Devuelve True si se generó. seen.json solo se actualiza al final, si todo salió bien."""
    from PIL import Image

    photo_loader = photo_loader or (lambda o: load_photo(o, paths, cfg.http_timeout))
    seen = load_seen(seen_path)
    candidates = [o for o in offers if o.get("image") and is_new(o, seen, cfg, now.date())]
    candidates.sort(key=lambda o: (not o.get("is_affiliate"), -o["score"]))
    theme = pick_theme(candidates, cfg, now)
    max_cat = cfg.carousel_max_per_category
    if theme:
        aud = theme["audience"]
        candidates = [o for o in candidates if o.get("campaign") == cfg.campaign
                      and (aud == "unisex" or o.get("audience") in (aud, "unisex"))]
        candidates.sort(key=lambda o: (o.get("audience") != aud, not o.get("is_affiliate"), -o["score"]))
        max_cat = max(max_cat, 3)
        log.info("Carrusel temático: %s %s", cfg.campaign_label, AUDIENCES[aud].lower())
    # Variedad: como máximo N productos por categoría (y 1 del grupo tecnológico) en cada carrusel.
    per_cat, tech, varied = {}, 0, []
    for o in candidates:
        c = o.get("category")
        is_tech = CAT_META.get(c, {}).get("group") == "tecno"
        if per_cat.get(c, 0) >= max_cat or (is_tech and tech >= 1 and not theme):
            continue
        per_cat[c] = per_cat.get(c, 0) + 1
        tech += is_tech
        varied.append(o)
    candidates = varied
    picked, photos = [], []
    for o in candidates:
        if len(picked) >= cfg.carousel_size:
            break
        try:
            photos.append(photo_loader(o))
            picked.append(o)
        except Exception as e:  # noqa: BLE001
            log.warning("Sin foto utilizable para %s (%s), se omite del carrusel", o["id"], e)
    status = {"generated": False, "date": now.date().isoformat(), "offers": [o["id"] for o in picked],
              "theme": (cfg.campaign + ":" + theme["audience"]) if theme else ""}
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
        any_aff = any(o.get("is_affiliate") for o in picked)
        outputs = {"tiktok": (paths.carousel_images, paths.caption), "instagram": (paths.ig_images, paths.ig_caption)}
        for fmt, (W, H) in FORMATS.items():
            vt = variant_texts(cfg, fmt)
            out = tmp / fmt
            out.mkdir()
            slides = [("01_portada.png", render_cover(total, now, cfg, photos, demo, theme, H=H))]
            for i, (o, ph) in enumerate(zip(picked, photos), 1):
                slides.append((f"{i + 1:02d}_oferta.png",
                               render_product(o, ph, i, total, cfg, demo, theme, H=H, cta=vt["cta"])))
            slides.append((f"{total + 2:02d}_final.png",
                           render_final(cfg, any_aff, demo, theme, H=H, cta=vt["final_cta"], where=vt["where"],
                                        handle=vt["handle"])))
            for name, im in slides:
                im.save(out / name, optimize=True)
            files = sorted(out.glob("*.png"))
            if len(files) != total + 2:
                raise RuntimeError(f"{fmt}: se esperaban {total + 2} imágenes y hay {len(files)}")
            for f in files:
                with Image.open(f) as im:
                    if im.size != (W, H):
                        raise RuntimeError(f"{fmt}/{f.name} mide {im.size}, se esperaba {(W, H)}")
            (out / "caption.txt").write_text(build_caption(picked, cfg, now, demo, theme, fmt), encoding="utf-8")
        # Todo verificado: publicar archivos y recién después actualizar seen.json
        _clear_carousel_output(paths)
        for fmt, (img_dir, cap) in outputs.items():
            img_dir.mkdir(parents=True, exist_ok=True)
            for f in sorted((tmp / fmt).glob("*.png")):
                os.replace(f, img_dir / f.name)
            os.replace(tmp / fmt / "caption.txt", cap)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    write_json(seen_path, updated_seen(seen, picked, cfg, now))
    status.update(generated=True, images=total + 2)
    write_json(paths.carousel_status, status)
    log.info("Carrusel generado: %d imágenes para TikTok (%s) y %d para Instagram (%s)",
             total + 2, paths.carousel_images, total + 2, paths.ig_images)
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
        generate_carousel(paths, cfg, offers, now, paths.seen)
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
