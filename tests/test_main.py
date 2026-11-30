"""Tests del automatizador. Ejecutar: python -m unittest discover -s tests -v"""
import csv
import datetime as dt
import io
import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main as m  # noqa: E402
from PIL import Image  # noqa: E402

NOW = dt.datetime(2026, 11, 30, 11, 0, tzinfo=m.AR_TZ)


def cfg(**env):
    base = {"QUERIES": "", "MIN_DISCOUNT": "30", "MAX_DISCOUNT": "85"}
    base.update(env)
    return m.load_config(base)


def offer(i=1, price=7000.0, original=10000.0, cat="indumentaria", **kw):
    o = {"id": f"MLA{1000000 + i}", "title": f"Producto de prueba número {i}", "price": price,
         "original_price": original, "currency": "ARS", "category": cat,
         "permalink": f"https://articulo.mercadolibre.com.ar/MLA-{1000000 + i}-producto",
         "image": f"https://http2.mlstatic.com/D_{i}.jpg", "stock": 10, "status": "active", "condition": "new"}
    o.update(kw)
    return o


def ready(offers, c=None, affiliates=None):
    return m.process_offers(offers, c or cfg(), affiliates or {})


class TempRoot(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paths = m.Paths(self.root)

    def tearDown(self):
        self._tmp.cleanup()


class TestDescuentos(unittest.TestCase):
    def test_calculo(self):
        self.assertEqual(m.compute_discount(7000, 10000), 30.0)
        self.assertEqual(m.compute_discount(2500, 10000), 75.0)
        self.assertEqual(m.compute_discount(6666, 9999), 33.3)

    def test_invalidos(self):
        for p, o in [(None, 100), (100, None), (0, 100), (-1, 100), (100, 0), (100, 100), (120, 100), ("x", 100)]:
            self.assertIsNone(m.compute_discount(p, o), (p, o))

    def test_minimo(self):
        self.assertIn("menor al mínimo", m.validate_offer(offer(price=7500), cfg()))
        self.assertIsNone(m.validate_offer(offer(price=7000), cfg()))

    def test_maximo(self):
        c = cfg(MAX_DISCOUNT="60", SUSPICIOUS_DISCOUNT="75")
        self.assertIn("mayor al máximo", m.validate_offer(offer(price=3000), c))

    def test_extremo_requiere_verificacion(self):
        self.assertIn("sospechoso", m.validate_offer(offer(price=2000), cfg()))
        self.assertIsNone(m.validate_offer(offer(price=2000, extreme_ok=True), cfg()))

    def test_no_confia_en_descuento_de_la_api(self):
        o = offer(price=9000, discount=70)  # la API dice 70%, pero el real es 10%
        self.assertIn("menor al mínimo", m.validate_offer(o, cfg()))

    def test_precio_original_ausente(self):
        self.assertEqual(m.validate_offer(offer(original=None), cfg()), "precio original no verificable")

    def test_precio_actual_invalido(self):
        self.assertEqual(m.validate_offer(offer(price=0), cfg()), "precio actual inválido")
        self.assertEqual(m.validate_offer(offer(price=None), cfg()), "precio actual inválido")
        self.assertIn("no es menor", m.validate_offer(offer(price=12000), cfg()))

    def test_otras_validaciones(self):
        c = cfg()
        self.assertIn("moneda", m.validate_offer(offer(currency="USD"), c))
        self.assertIn("stock", m.validate_offer(offer(stock=0), c))
        self.assertIn("activa", m.validate_offer(offer(status="paused"), c))
        self.assertIn("ID", m.validate_offer(offer(id="MLB123456789"), c))
        self.assertIn("URL de producto", m.validate_offer(offer(permalink="http://articulo.mercadolibre.com.ar/x"), c))
        self.assertIn("URL de producto", m.validate_offer(offer(permalink="https://mercadolibre.com.ar.evil.com/x"), c))
        self.assertIn("imagen", m.validate_offer(offer(image="https://evil.com/a.jpg"), c))
        self.assertIn("título", m.validate_offer(offer(title="abc"), c))
        self.assertIn("condición", m.validate_offer(offer(condition="used"), c))
        self.assertIn("excluida", m.validate_offer(offer(title="Zapatillas usado talle 40"), c))

    def test_imagen_local(self):
        c = cfg()
        self.assertIsNone(m.validate_offer(offer(image="img/MLA1000001.webp"), c))
        self.assertIn("imagen", m.validate_offer(offer(image="img/../secreto.png"), c))
        self.assertIn("imagen", m.validate_offer(offer(image="/etc/passwd"), c))

    def test_parse_price(self):
        self.assertEqual(m.parse_price("12.999"), 12999)
        self.assertEqual(m.parse_price("$ 12.999,50"), 12999.5)
        self.assertEqual(m.parse_price("1299.5"), 1299.5)
        self.assertIsNone(m.parse_price("abc"))
        self.assertEqual(m.format_ars(12999), "$ 12.999")


class TestRankingYDeduplicacion(unittest.TestCase):
    def test_prioridad_de_categorias(self):
        res = ready([offer(1, cat="electronica"), offer(2, cat="indumentaria")])
        self.assertEqual(res[0]["category"], "moda")

    def test_electronica_excepcional_puede_aparecer(self):
        res = ready([offer(1, price=3000, cat="electronica"), offer(2, price=6900, cat="indumentaria")])
        self.assertEqual(res[0]["category"], "tecnologia")

    def test_prioridad_configurable(self):
        c = cfg(CATEGORY_PRIORITIES="electronica=1,indumentaria=0.1")
        res = ready([offer(1, cat="electronica"), offer(2, cat="indumentaria")], c)
        self.assertEqual(res[0]["category"], "tecnologia")

    def test_ranking_no_solo_descuento(self):
        sin_imagen = offer(1, price=4000, image="", cat="otros")
        buena = offer(2, price=5000, cat="indumentaria")
        res = ready([sin_imagen, buena])
        self.assertEqual(res[0]["id"], buena["id"])

    def test_link_afiliado_suma(self):
        a, b = offer(1), offer(2)
        res = ready([a, b], affiliates={b["id"]: "https://meli.la/abc"})
        self.assertEqual(res[0]["id"], b["id"])
        self.assertTrue(res[0]["is_affiliate"])

    def test_dedup_por_id_url_titulo_y_producto(self):
        a = offer(1, price=6000)
        mismo_id = offer(1, price=6500)
        misma_url = offer(2, permalink=a["permalink"] + "?tracking=1#x")
        mismo_titulo = offer(3, title=a["title"].upper() + "!!")
        mismo_producto = offer(4, title="Otro título distinto 1234", product_id="MLA999", permalink="https://www.mercadolibre.com.ar/p/1")
        mismo_producto2 = offer(5, title="Otro título distinto 5678", product_id="MLA999", permalink="https://www.mercadolibre.com.ar/p/2")
        res = ready([a, mismo_id, misma_url, mismo_titulo, mismo_producto, mismo_producto2])
        ids = [o["id"] for o in res]
        self.assertEqual(ids.count(a["id"]), 1)
        self.assertEqual(len(res), 2)
        kept = next(o for o in res if o["id"] == a["id"])
        self.assertEqual(kept["price"], 6000)  # conserva la mejor publicación

    def test_orden_por_score_y_tope_por_categoria(self):
        offers = ready([offer(i, cat="electronica", price=3000 + i) for i in range(10)] + [offer(100 + i) for i in range(10)])
        self.assertEqual(offers, sorted(offers, key=lambda o: -o["score"]))
        sel = m.select_with_caps(offers, 10, cfg())
        self.assertLessEqual(sum(o["category"] == "tecnologia" for o in sel), 2)
        self.assertEqual(len(sel), 10)


class TestAfiliados(TempRoot):
    def test_validacion(self):
        c = cfg()
        self.assertIsNone(m.validate_affiliate("MLA1234567", "https://meli.la/1AbC", c))
        self.assertIsNone(m.validate_affiliate("MLA1234567", "https://www.mercadolibre.com.ar/sec/abc", c))
        self.assertIn("HTTPS", m.validate_affiliate("MLA1234567", "http://meli.la/1", c))
        self.assertIn("dominio", m.validate_affiliate("MLA1234567", "https://bit.ly/x", c))
        self.assertIn("vacío", m.validate_affiliate("MLA1234567", "", c))
        self.assertIn("ID", m.validate_affiliate("123", "https://meli.la/1", c))
        self.assertIn("dominio", m.validate_affiliate("MLA1234567", "https://meli.la.evil.com/1", c))

    def test_json_rechaza_ids_duplicados(self):
        self.paths.affiliate_links.write_text('{"MLA1234567": "https://meli.la/a", "MLA1234567": "https://meli.la/b"}', encoding="utf-8")
        links, errors = m.load_affiliates(self.paths.affiliate_links, cfg())
        self.assertEqual(links, {})
        self.assertTrue(any("duplicado" in e for e in errors))

    def test_json_no_modifica_links(self):
        url = "https://meli.la/AbC-123?x=1&Y=2"
        self.paths.affiliate_links.write_text(json.dumps({"MLA1234567": url, "_comentario": "x"}), encoding="utf-8")
        links, errors = m.load_affiliates(self.paths.affiliate_links, cfg())
        self.assertEqual(errors, [])
        self.assertEqual(links["MLA1234567"], url)

    def test_importacion_csv(self):
        src = self.root / "import.csv"
        src.write_text("id;affiliate_url\nMLA1111111;https://meli.la/uno\nMLA2222222;\n"
                       "MLA3333333;http://meli.la/inseguro\nMLA1111111;https://meli.la/dup\nMLA4444444;https://bit.ly/x\n",
                       encoding="utf-8")
        added, errors = m.import_affiliates(src, self.paths, cfg())
        self.assertEqual(added, 1)
        self.assertEqual(len(errors), 3)  # inseguro, duplicado, dominio
        data = json.loads(self.paths.affiliate_links.read_text(encoding="utf-8"))
        self.assertEqual(data, {"MLA1111111": "https://meli.la/uno"})

    def test_importacion_csv_con_coma_y_bom(self):
        src = self.root / "import.csv"
        src.write_text("﻿id,affiliate_url\nMLA5555555,https://meli.la/cinco\n", encoding="utf-8")
        added, errors = m.import_affiliates(src, self.paths, cfg())
        self.assertEqual((added, errors), (1, []))

    def test_affiliate_params_se_ignora(self):
        c = cfg(AFFILIATE_PARAMS="tracking=123")
        self.assertTrue(any("IGNORA" in w for w in c.warnings))
        res = ready([offer(1)], c)
        self.assertEqual(res[0]["affiliate_url"], "")
        self.assertNotIn("tracking", json.dumps(m.offers_payload(res, c, NOW, "real")))

    def test_cola_de_afiliados(self):
        res = ready([offer(1), offer(2)], affiliates={"MLA1000002": "https://meli.la/x"})
        n = m.write_affiliate_queue(self.paths.affiliate_queue, res)
        self.assertEqual(n, 1)
        rows = list(csv.DictReader(io.StringIO(self.paths.affiliate_queue.read_text(encoding="utf-8-sig")), delimiter=";"))
        self.assertEqual(rows[0]["id"], "MLA1000001")
        self.assertEqual(rows[0]["affiliate_url"], "")
        self.assertEqual(list(rows[0].keys()), m.QUEUE_FIELDS)


class TestWeb(TempRoot):
    def test_json_y_html(self):
        c = cfg(SITE_TITLE="Mis Ofertas <b>")
        res = ready([offer(1), offer(2)], c, {"MLA1000001": "https://meli.la/abc"})
        self.assertTrue(m.write_web(self.paths, res, c, NOW, "real"))
        data = json.loads(self.paths.offers_json.read_text(encoding="utf-8"))
        self.assertEqual(data["total"], 2)
        for k in ["id", "title", "image", "price", "original_price", "discount", "category", "permalink",
                  "affiliate_url", "is_affiliate", "score", "last_updated"]:
            self.assertIn(k, data["offers"][0])
        html_text = self.paths.index_html.read_text(encoding="utf-8")
        self.assertIn('rel="sponsored nofollow noopener noreferrer"', html_text)
        self.assertIn("https://meli.la/abc", html_text)
        self.assertIn("Sin monetizar", html_text)
        self.assertIn("Link afiliado", html_text)
        self.assertIn("Mis Ofertas &lt;b&gt;", html_text)  # escapado
        self.assertIn("hora de Argentina", html_text)
        self.assertIn("30 de noviembre de 2026, 11:00", html_text)
        self.assertIn("1 de 2", html_text)  # aviso honesto de cuántos están monetizados
        self.assertTrue((self.paths.docs / ".nojekyll").exists())

    def test_sin_afiliados_no_afirma_que_lo_son(self):
        c = cfg()
        m.write_web(self.paths, ready([offer(1)], c), c, NOW, "real")
        self.assertIn("ningún enlace de esta página es de afiliado", self.paths.index_html.read_text(encoding="utf-8"))

    def test_maximo_40(self):
        c = cfg(MAX_WEB_OFFERS="40")
        res = m.select_with_caps(ready([offer(i) for i in range(60)], c), c.max_web_offers, c)
        self.assertEqual(len(res), 40)

    def test_no_reescribe_si_no_hay_cambios(self):
        c = cfg()
        res = ready([offer(1)], c)
        self.assertTrue(m.write_web(self.paths, res, c, NOW, "real"))
        self.assertFalse(m.write_web(self.paths, res, c, NOW + dt.timedelta(hours=3), "real"))

    def test_hora_argentina_independiente_del_navegador(self):
        utc = dt.datetime(2026, 11, 30, 14, 0, tzinfo=dt.timezone.utc).astimezone(m.AR_TZ)
        self.assertEqual(m.hora(utc), "11:00")


def make_photo(o):
    return Image.new("RGB", (500, 500), (200, 100, 50))


class TestCarrusel(TempRoot):
    CATS = ["moda", "belleza", "hogar", "supermercado", "deportes", "mascotas", "juguetes", "calzado", "decoracion", "libreria"]

    def offers(self, n):
        return ready([offer(i, cat=self.CATS[(i - 1) % len(self.CATS)]) for i in range(1, n + 1)])

    def run_carousel(self, offers, c=None, loader=make_photo):
        return m.generate_carousel(self.paths, c or cfg(), offers, NOW, self.paths.seen, photo_loader=loader)

    def pngs(self):
        return sorted(self.paths.carousel_images.glob("*.png"))

    def test_cinco_ofertas(self):
        self.assertTrue(self.run_carousel(self.offers(8)))
        files = self.pngs()
        self.assertEqual(len(files), 7)  # portada + 5 + final
        for f in files:
            with Image.open(f) as im:
                self.assertEqual(im.size, (1080, 1920))
        ig = sorted(self.paths.ig_images.glob("*.png"))
        self.assertEqual([f.name for f in ig], [f.name for f in files])  # mismas placas en las dos redes
        for f in ig:
            with Image.open(f) as im:
                self.assertEqual(im.size, (1080, 1350))
        tk = self.paths.caption.read_text(encoding="utf-8")
        self.assertIn("link está en mi Instagram", tk)
        self.assertNotIn("link en mi bio", tk)
        caption = self.paths.ig_caption.read_text(encoding="utf-8")
        self.assertIn("link en mi bio", caption)
        self.assertIn("#ofertas", caption)
        self.assertNotIn("http", caption)
        self.assertLessEqual(caption.count("#"), 8)
        self.assertEqual(len(json.loads(self.paths.seen.read_text(encoding="utf-8"))["entries"]), 5)

    def test_usuario_instagram_en_tiktok(self):
        c = m.load_config({"INSTAGRAM_USER": "zuplia.ofertas"})
        self.assertEqual(c.instagram_user, "@zuplia.ofertas")
        self.assertTrue(self.run_carousel(self.offers(5), c=c))
        self.assertIn("@zuplia.ofertas", self.paths.caption.read_text(encoding="utf-8"))
        self.assertNotIn("@zuplia.ofertas", self.paths.ig_caption.read_text(encoding="utf-8"))

    def test_tres_ofertas(self):
        self.assertTrue(self.run_carousel(self.offers(3)))
        self.assertEqual(len(self.pngs()), 5)

    def test_menos_de_tres_no_genera_ni_consume(self):
        self.assertFalse(self.run_carousel(self.offers(2)))
        self.assertEqual(self.pngs(), [])
        self.assertFalse(self.paths.seen.exists())
        status = json.loads(self.paths.carousel_status.read_text(encoding="utf-8"))
        self.assertFalse(status["generated"])

    def test_anti_repeticion(self):
        offers = self.offers(8)
        self.assertTrue(self.run_carousel(offers))
        first = set(json.loads(self.paths.carousel_status.read_text(encoding="utf-8"))["offers"])
        # Segunda corrida: solo quedan 3 nuevas -> se generan con esas 3
        self.assertTrue(self.run_carousel(offers))
        second = set(json.loads(self.paths.carousel_status.read_text(encoding="utf-8"))["offers"])
        self.assertFalse(first & second)
        self.assertEqual(len(second), 3)
        # Tercera corrida: no quedan nuevas
        self.assertFalse(self.run_carousel(offers))
        entries = json.loads(self.paths.seen.read_text(encoding="utf-8"))["entries"]
        self.assertEqual(len(entries), 8)
        e = next(iter(entries.values()))
        for k in ("id", "first_used", "last_used", "title", "discount", "price", "url", "appearances"):
            self.assertIn(k, e)

    def test_reaparicion_configurable(self):
        seen = {"version": 1, "entries": {"MLA1000001": {"id": "MLA1000001", "last_used": "2026-10-01"}}}
        o = {"id": "MLA1000001"}
        self.assertFalse(m.is_new(o, seen, cfg(), NOW.date()))
        self.assertTrue(m.is_new(o, seen, cfg(REPEAT_AFTER_DAYS="30"), NOW.date()))

    def test_no_actualiza_seen_si_falla_el_render(self):
        self.paths.seen.write_text(json.dumps({"version": 1, "entries": {}}), encoding="utf-8")
        before = self.paths.seen.read_text(encoding="utf-8")
        with mock.patch.object(m, "render_final", side_effect=RuntimeError("falla simulada")):
            with self.assertRaises(RuntimeError):
                self.run_carousel(self.offers(6))
        self.assertEqual(self.paths.seen.read_text(encoding="utf-8"), before)
        self.assertEqual(self.pngs(), [])
        self.assertEqual([p for p in self.paths.carousel.iterdir() if p.name.startswith(".tmp_")], [])

    def test_no_actualiza_seen_si_falta_una_imagen(self):
        real_save = Image.Image.save

        def save_wrong(img, fp, *a, **k):
            if str(fp).endswith("03_oferta.png"):
                img = img.resize((100, 100))
            return real_save(img, fp, *a, **k)

        with mock.patch.object(Image.Image, "save", save_wrong):
            with self.assertRaises(RuntimeError):
                self.run_carousel(self.offers(6))
        self.assertFalse(self.paths.seen.exists())

    def test_omite_ofertas_sin_foto(self):
        def loader(o):
            if o["id"] in ("MLA1000001", "MLA1000002"):
                raise OSError("sin red")
            return make_photo(o)
        self.assertTrue(self.run_carousel(self.offers(5), loader=loader))
        self.assertEqual(len(self.pngs()), 5)

    def test_mantenimiento_de_seen(self):
        c = cfg(SEEN_MAX_ENTRIES="100")
        seen = {"version": 1, "entries": {f"MLA{9000000 + i}": {"id": f"MLA{9000000 + i}", "last_used": f"2025-01-{1 + i % 28:02d}"}
                                          for i in range(150)}}
        new = m.updated_seen(seen, ready([offer(1)]), c, NOW)
        self.assertEqual(len(new["entries"]), 100)
        self.assertIn("MLA1000001", new["entries"])

    def test_sin_frases_enganosas(self):
        c = cfg()
        offers = self.offers(5)
        texts = m.build_caption(offers, c, NOW).lower()
        for bad in ("últimas unidades", "se termina", "irrepetible", "más bajo de la historia"):
            self.assertNotIn(bad, texts)


class TestDemoSinInternet(TempRoot):
    def test_demo_completo_sin_red(self):
        def no_network(*a, **k):
            raise AssertionError("el modo demo intentó usar la red")

        with mock.patch.object(socket, "socket", no_network), \
             mock.patch.object(socket, "create_connection", no_network), \
             mock.patch.dict(os.environ, {k: "" for k in ("ML_CLIENT_ID", "ML_CLIENT_SECRET", "ML_REFRESH_TOKEN", "QUERIES")}):
            rc = m.main(["--demo", "--root", str(self.root)])
        self.assertEqual(rc, 0)
        data = json.loads(self.paths.offers_json.read_text(encoding="utf-8"))
        self.assertEqual(data["mode"], "demo")
        self.assertEqual(data["total"], 49)
        self.assertEqual(len({o["id"] for o in data["offers"]}), 49)
        self.assertEqual(len(list(self.paths.carousel_images.glob("*.png"))), 7)
        self.assertTrue(self.paths.caption.exists())
        self.assertEqual(len(list(self.paths.ig_images.glob("*.png"))), 7)
        self.assertTrue(self.paths.ig_caption.exists())
        self.assertTrue(self.paths.seen_demo.exists())
        self.assertFalse(self.paths.seen.exists())  # el demo nunca toca el seen.json real
        self.assertTrue(all(o["title"].startswith("[DEMO]") for o in data["offers"]))


class TestConfiguracion(TempRoot):
    def test_valores_por_defecto(self):
        c = m.load_config({})
        self.assertEqual((c.min_discount, c.max_discount, c.site_title, c.site_url), (30, 85, "Zuplia", ""))
        self.assertTrue(c.queries)
        self.assertEqual(c.errors, [])

    def test_errores(self):
        self.assertTrue(cfg(MIN_DISCOUNT="abc").errors)
        self.assertTrue(cfg(MIN_DISCOUNT="90", MAX_DISCOUNT="50").errors)
        self.assertTrue(cfg(QUERIES="inexistente: collares").errors)
        self.assertFalse(cfg(QUERIES="mascotas: collares").errors)
        self.assertTrue(cfg(SITE_URL="http://inseguro.com").errors)

    def test_api_activada_sin_credenciales(self):
        c = cfg(ML_API_ENABLED="true")
        self.assertTrue(any("ML_CLIENT_ID" in e for e in c.errors))
        self.assertEqual(m.run_real(self.paths, c, now=NOW), 2)

    def test_queries(self):
        q = m.parse_queries("indumentaria: zapatillas, jeans; belleza: perfumes", [])
        self.assertEqual(q, [("zapatillas", "moda"), ("jeans", "moda"), ("perfumes", "belleza")])

    def test_modo_real_sin_productos_genera_web_vacia(self):
        with mock.patch.dict(os.environ, {"ML_API_ENABLED": ""}):
            self.assertEqual(m.run_real(self.paths, cfg(), now=NOW), 0)
        data = json.loads(self.paths.offers_json.read_text(encoding="utf-8"))
        self.assertEqual(data["total"], 0)
        self.assertIn("Todavía no hay ofertas", self.paths.index_html.read_text(encoding="utf-8"))

    def test_products_csv_y_precios_viejos(self):
        self.paths.products_csv.write_text(
            "id;title;price;original_price;category;permalink;image;stock;added;extreme_ok\n"
            "MLA1234567;Zapatillas de prueba para correr;12.999;25.000;indumentaria;"
            "https://articulo.mercadolibre.com.ar/MLA-1234567-x;https://http2.mlstatic.com/a.jpg;;2026-11-29;\n"
            "MLA7654321;Producto con precio viejo;5000;10000;hogar;https://articulo.mercadolibre.com.ar/MLA-7654321-x;;;2026-10-01;\n",
            encoding="utf-8")
        self.assertEqual(m.run_real(self.paths, cfg(), now=NOW), 0)
        data = json.loads(self.paths.offers_json.read_text(encoding="utf-8"))
        self.assertEqual([o["id"] for o in data["offers"]], ["MLA1234567"])
        self.assertEqual(data["offers"][0]["discount"], 48.0)
        self.assertTrue(self.paths.affiliate_queue.exists())

    def test_validate(self):
        c = cfg()
        m.write_web(self.paths, ready([offer(1)], c), c, NOW, "real")
        errors, _ = m.validate_files(self.paths, c)
        self.assertEqual(errors, [])
        self.paths.offers_json.write_text("{roto", encoding="utf-8")
        errors, _ = m.validate_files(self.paths, c)
        self.assertTrue(errors)

    def test_secretos_no_aparecen_en_logs(self):
        m.REDACT.secrets.clear()
        m.register_secret("SUPERSECRETO123")
        rec = m.logging.LogRecord("x", m.logging.INFO, "", 0, "token=%s", ("SUPERSECRETO123",), None)
        m.REDACT.filter(rec)
        self.assertNotIn("SUPERSECRETO123", rec.getMessage())


class FakeResp:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def read(self, *a):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, headers=None):
    return urllib.error.HTTPError("https://api.mercadolibre.com/x", code, "err", headers or {}, None)


class TestApi(TempRoot):
    def client(self, responses, **env):
        calls = []

        def opener(req, timeout):
            calls.append((req.get_method(), req.full_url, dict(req.header_items())))
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return FakeResp(r)

        c = cfg(ML_CLIENT_ID="123", ML_CLIENT_SECRET="secretito-xyz", ML_REFRESH_TOKEN="TG-refresh-1",
                ML_REFRESH_TOKEN_FILE=str(self.root / "rt.txt"), **env)
        cl = m.MLClient(c, self.paths, opener=opener, sleep=lambda s: None)
        return cl, calls

    def test_reintenta_429_y_5xx(self):
        cl, calls = self.client([http_error(429, {"Retry-After": "1"}), http_error(503), {"ok": True}])
        self.assertEqual(cl.get("/x"), {"ok": True})
        self.assertEqual(len(calls), 3)

    def test_no_reintenta_403(self):
        cl, calls = self.client([http_error(403), {"ok": True}])
        with self.assertRaises(m.ApiError) as ctx:
            cl.get("/sites/MLA/search?q=x")
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(len(calls), 1)

    def test_reintentos_limitados(self):
        cl, calls = self.client([http_error(500)] * 10)
        with self.assertRaises(m.ApiError):
            cl.get("/x")
        self.assertEqual(len(calls), 4)  # 1 + 3 reintentos

    def test_error_de_red_y_json_invalido(self):
        cl, _ = self.client([urllib.error.URLError("timeout")] * 4)
        with self.assertRaises(m.ApiError):
            cl.get("/x")

    def test_limite_de_requests(self):
        cl, _ = self.client([{"ok": 1}] * 20, MAX_REQUESTS="10")
        for _ in range(10):
            cl.get("/x")
        with self.assertRaises(m.ApiError):
            cl.get("/x")

    def test_refresh_token_rotado_se_guarda(self):
        cl, calls = self.client([{"access_token": "APP_USR-acceso", "refresh_token": "TG-refresh-2"}])
        cl.authenticate()
        self.assertEqual(cl.token, "APP_USR-acceso")
        self.assertEqual((self.root / "rt.txt").read_text(encoding="utf-8").strip(), "TG-refresh-2")
        method, url, _ = calls[0]
        self.assertEqual((method, url), ("POST", "https://api.mercadolibre.com/oauth/token"))
        self.assertNotIn("secretito", url)  # el secreto va en el body, nunca en la URL

    def test_api_offers_flujo(self):
        responses = [
            {"access_token": "APP_USR-acceso", "refresh_token": "TG-refresh-2"},
            [{"category_id": "MLA109027", "category_name": "Zapatillas"}],
            {"content": [{"id": "MLA1234567", "position": 1, "type": "ITEM"},
                         {"id": "MLAU999", "position": 2, "type": "USER_PRODUCT"}]},
            {"id": "MLA1234567", "title": "Zapatillas de prueba", "price": 10000, "original_price": None,
             "currency_id": "ARS", "permalink": "https://articulo.mercadolibre.com.ar/MLA-1234567-z",
             "pictures": [{"secure_url": "https://http2.mlstatic.com/z.jpg"}], "status": "active",
             "available_quantity": 50, "condition": "new"},
            {"amount": 6000, "regular_amount": 10000, "currency_id": "ARS"},
        ]
        cl, calls = self.client(responses, QUERIES="indumentaria: zapatillas")
        res = m.api_offers(cl.cfg, cl)
        self.assertEqual(len(res), 1)
        o = res[0]
        self.assertEqual((o["price"], o["original_price"], o["category"], o["popularity_rank"]), (6000, 10000, "moda", 1))
        self.assertIsNone(m.validate_offer(o, cl.cfg))
        self.assertEqual(o["discount"], 40.0)
        self.assertIn("Bearer APP_USR-acceso", calls[2][2].get("Authorization", ""))

    def test_sin_precio_regular_no_hay_oferta(self):
        responses = [
            {"id": "MLA1234567", "title": "Producto sin promoción", "price": 10000, "currency_id": "ARS",
             "permalink": "https://articulo.mercadolibre.com.ar/MLA-1234567-z", "status": "active"},
            {"amount": 10000, "regular_amount": None, "currency_id": "ARS"},
        ]
        cl, _ = self.client(responses)
        o = m.fetch_item(cl, "MLA1234567")
        self.assertEqual(m.validate_offer(o, cl.cfg), "precio original no verificable")

    def test_falla_de_api_no_rompe_la_web(self):
        c = cfg(ML_API_ENABLED="true", ML_CLIENT_ID="1", ML_CLIENT_SECRET="s3cr3t0", ML_REFRESH_TOKEN="TG-x",
                ML_REFRESH_TOKEN_FILE=str(self.root / "rt.txt"))
        with mock.patch.object(m.MLClient, "authenticate", side_effect=m.ApiError("HTTP 403", 403)):
            self.assertEqual(m.run_real(self.paths, c, now=NOW), 0)
        self.assertTrue(self.paths.offers_json.exists())


class TestZuplia(TempRoot):
    def test_categorias_configurables(self):
        self.assertGreaterEqual(len(m.CATEGORIES), 20)
        for k in ("tecnologia", "celulares", "computacion", "electrodomesticos", "hogar", "decoracion", "moda", "calzado",
                  "belleza", "perfumes", "deportes", "herramientas", "autos", "bebes", "juguetes", "mascotas",
                  "supermercado", "libreria", "cotidiano", "otros"):
            self.assertIn(k, m.CATEGORIES)
        self.assertEqual(m.canonical_category("Indumentaria"), "moda")
        self.assertEqual(m.canonical_category("consumo"), "supermercado")
        self.assertIsNone(m.canonical_category("no-existe"))

    def test_categorias_json_invalido_no_rompe(self):
        bad = self.root / "categories.json"
        bad.write_text("{roto", encoding="utf-8")
        self.assertEqual([c["key"] for c in m.load_categories(bad)], ["otros"])

    def test_tope_grupo_tecnologico(self):
        offers = ready([offer(i, cat=c, price=3000 + i) for i, c in enumerate(["tecnologia", "celulares", "computacion"] * 4)]
                       + [offer(100 + i, cat="hogar") for i in range(10)])
        sel = m.select_with_caps(offers, 10, cfg())
        tech = [o for o in sel if m.CAT_META[o["category"]].get("group") == "tecno"]
        self.assertLessEqual(len(tech), 2)

    def test_carrusel_variado(self):
        offers = ready([offer(i, cat="hogar") for i in range(1, 9)] + [offer(20 + i, cat="belleza") for i in range(3)])
        self.assertTrue(m.generate_carousel(self.paths, cfg(), offers, NOW, self.paths.seen, photo_loader=make_photo))
        picked = json.loads(self.paths.carousel_status.read_text(encoding="utf-8"))["offers"]
        cats = [o["category"] for o in offers if o["id"] in picked]
        self.assertLessEqual(cats.count("hogar"), 2)

    def test_tarjeta_vendedor_y_vendidos(self):
        c = cfg()
        res = ready([offer(1, seller="Tienda Ejemplo", sold=12000), offer(2)], c)
        m.write_web(self.paths, res, c, NOW, "real")
        text = self.paths.index_html.read_text(encoding="utf-8")
        self.assertIn("Vendido por <b>Tienda Ejemplo</b>", text)
        self.assertIn("+12 mil vendidos · según Mercado Libre", text)
        self.assertIn("Comprás en <b>Mercado Libre</b>", text)  # sin vendedor conocido no se inventa
        data = json.loads(self.paths.offers_json.read_text(encoding="utf-8"))
        self.assertEqual(data["offers"][0]["store"], "Mercado Libre")

    def test_portada_secciones_y_filtros(self):
        c = cfg()
        cats = ["moda", "belleza", "hogar", "supermercado", "mascotas", "juguetes"]
        res = ready([offer(i, cat=cats[i % 6], sold=(1000 * i if i % 2 else None)) for i in range(12)], c)
        m.write_web(self.paths, res, c, NOW, "real")
        t = self.paths.index_html.read_text(encoding="utf-8")
        for s in ('id="q"', 'id="f-cat"', 'id="f-min"', 'id="f-max"', 'id="f-sort"', "Ofertas destacadas",
                  "Mejores oportunidades", "Mayores descuentos verificados", "Selecciones por categoría",
                  "Explorar todas las ofertas", "Populares", "#09090D", "#B7FF3C", "#8057FF"):
            self.assertIn(s, t)
        self.assertEqual(t.count('data-cat="'), 12)  # la grilla de explorar tiene todas, sin duplicados

    def test_populares_solo_con_datos(self):
        c = cfg()
        m.write_web(self.paths, ready([offer(i) for i in range(8)], c), c, NOW, "real")
        self.assertNotIn("Populares", self.paths.index_html.read_text(encoding="utf-8"))

    def test_aviso_afiliado_todos(self):
        c = cfg()
        res = ready([offer(1), offer(2)], c, {"MLA1000001": "https://meli.la/a", "MLA1000002": "https://meli.la/b"})
        m.write_web(self.paths, res, c, NOW, "real")
        t = self.paths.index_html.read_text(encoding="utf-8")
        self.assertIn("Los enlaces de esta página son enlaces de afiliado", t)
        self.assertNotIn("Algunos enlaces", t)

    def test_format_sold(self):
        self.assertEqual(m.format_sold(250000), "+250 mil vendidos")
        self.assertEqual(m.format_sold(1000), "+1000 vendidos")
        self.assertEqual(m.format_sold(None), "")


if __name__ == "__main__":
    unittest.main()


class TestCampanaNavidad(TempRoot):
    DEC1 = dt.datetime(2026, 12, 1, 11, 0, tzinfo=m.AR_TZ)
    DEC2 = dt.datetime(2026, 12, 2, 11, 0, tzinfo=m.AR_TZ)

    def gifts(self):
        her = [offer(i, cat="belleza", audience="mujer", campaign="navidad") for i in range(1, 7)]
        him = [offer(20 + i, cat="perfumes", audience="hombre", campaign="navidad") for i in range(6)]
        other = [offer(50 + i, cat="hogar") for i in range(6)]
        return ready(her + him + other)

    def test_ventana_de_campana(self):
        c = cfg()
        self.assertTrue(m.campaign_active(c, dt.date(2026, 12, 1)))
        self.assertTrue(m.campaign_active(c, dt.date(2026, 12, 31)))
        self.assertFalse(m.campaign_active(c, dt.date(2026, 11, 30)))
        self.assertFalse(m.campaign_active(cfg(CAMPAIGN="ninguna"), dt.date(2026, 12, 10)))
        self.assertTrue(cfg(CAMPAIGN_FROM="2026-12-01").errors)

    def test_alterna_ella_y_el(self):
        offers = self.gifts()
        auds = set()
        for day in (self.DEC1, self.DEC2):
            self.assertTrue(m.generate_carousel(self.paths, cfg(), offers, day, self.paths.seen, photo_loader=make_photo))
            st = json.loads(self.paths.carousel_status.read_text(encoding="utf-8"))
            aud = st["theme"].split(":")[1]
            auds.add(aud)
            picked = [o for o in offers if o["id"] in st["offers"]]
            self.assertTrue(all(o.get("campaign") == "navidad" and o.get("audience") in (aud, "unisex") for o in picked))
            caption = self.paths.caption.read_text(encoding="utf-8")
            self.assertIn("#regalosdenavidad", caption)
        self.assertEqual(auds, {"mujer", "hombre"})

    def test_fuera_de_campana_carrusel_normal(self):
        self.assertTrue(m.generate_carousel(self.paths, cfg(), self.gifts(), NOW, self.paths.seen, photo_loader=make_photo))
        self.assertEqual(json.loads(self.paths.carousel_status.read_text(encoding="utf-8"))["theme"], "")

    def test_web_rieles_de_regalos(self):
        c = cfg()
        m.write_web(self.paths, self.gifts(), c, self.DEC1, "real")
        t = self.paths.index_html.read_text(encoding="utf-8")
        self.assertIn("Regalos de Navidad para ella", t)
        self.assertIn("Regalos de Navidad para él", t)
        m.write_web(self.paths, self.gifts(), c, NOW, "real")
        self.assertNotIn("Regalos de Navidad para ella", self.paths.index_html.read_text(encoding="utf-8"))


class TestDestacados(TempRoot):
    def test_tags_y_secciones(self):
        self.paths.products_csv.write_text(
            "id;title;price;original_price;category;permalink;image;stock;added;tags\n"
            + "".join(f"MLA{5000000 + i};Producto destacado numero {i};{9000 + i * 1000};{20000 + i * 2000};hogar;"
                      f"https://articulo.mercadolibre.com.ar/MLA-{5000000 + i}-x;https://http2.mlstatic.com/{i}.jpg;;"
                      f"2026-11-30;{'regalo|util' if i % 2 else 'pcgamer|regalo'}\n" for i in range(12)),
            encoding="utf-8")
        self.assertEqual(m.run_real(self.paths, cfg(), now=NOW), 0)
        t = self.paths.index_html.read_text(encoding="utf-8")
        for s in ("PC Gamer en oferta", "Útiles y a buen precio", "Regalos hasta $20.000", "hl-regalo", "hl-pcgamer"):
            self.assertIn(s, t)
        data = json.loads(self.paths.offers_json.read_text(encoding="utf-8"))
        self.assertTrue(all(o["tags"] for o in data["offers"]))
