import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import instagram as ig  # noqa: E402
from PIL import Image  # noqa: E402

DAY = dt.date(2026, 12, 1)
CAPTION = "Top 5 regalos de Navidad para él 🎁\n\n1. Perfume — 60% OFF\n\nlink en mi bio 👆\n#ofertas\n"


def make_carousel(root: Path, n=7):
    src = root / "carousel" / "instagram" / "images"
    src.mkdir(parents=True)
    for i in range(1, n + 1):
        Image.new("RGB", (1080, 1350), (i * 20, 30, 40)).save(src / f"{i:02d}_x.png")
    (root / "carousel" / "instagram" / "caption.txt").write_text(CAPTION, encoding="utf-8")


class FakeClient:
    def __init__(self, recent=()):
        self.recent = list(recent)
        self.published = None

    def user_id(self):
        return "17841"

    def me(self):
        return {"user_id": "17841", "username": "zuplia.ofertas"}

    def recent_media(self, uid, n=5):
        return [m if isinstance(m, dict) else {"caption": m, "timestamp": "2026-11-20T15:00:00+0000"}
                for m in self.recent]

    def publish_carousel(self, uid, urls, caption, sleep=None):
        self.published = (uid, urls, caption)
        return "999"


class FakeResp:
    status = 200
    headers = {"Content-Type": "image/jpeg"}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def ok_opener(req, timeout=0):
    return FakeResp()


class TestInstagram(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def staged(self):
        make_carousel(self.root)
        return ig.stage(self.root, DAY)

    def test_stage_convierte_a_jpg(self):
        files = self.staged()
        self.assertEqual([f.name for f in files], [f"{i:02d}.jpg" for i in range(1, 8)])
        with Image.open(files[0]) as im:
            self.assertEqual((im.format, im.size), ("JPEG", (1080, 1350)))
        self.assertEqual((self.root / "docs/ig/2026-12-01/caption.txt").read_text(encoding="utf-8"), CAPTION)

    def test_stage_conserva_solo_tres_dias(self):
        make_carousel(self.root)
        for d in range(1, 6):
            ig.stage(self.root, dt.date(2026, 12, d))
        left = sorted(p.name for p in (self.root / "docs/ig").iterdir())
        self.assertEqual(left, ["2026-12-03", "2026-12-04", "2026-12-05"])

    def test_stage_sin_carrusel(self):
        with self.assertRaises(ig.IgError):
            ig.stage(self.root, DAY)

    def test_ensayo_no_publica(self):
        self.staged()
        c = FakeClient()
        r = ig.publish(self.root, DAY, env={"SITE_URL": "https://x.github.io/ofertas"}, client=c, opener=ok_opener,
                       sleep=lambda s: None)
        self.assertEqual(r, "dry-run")  # verifica token e imágenes, pero no publica
        self.assertIsNone(c.published)

    def test_ensayo_sin_token(self):
        self.staged()
        self.assertEqual(ig.publish(self.root, DAY, env={}), "dry-run")

    def test_publica_con_urls_publicas(self):
        self.staged()
        c = FakeClient()
        env = {"IG_AUTOPUBLISH": "true", "SITE_URL": "https://x.github.io/ofertas"}
        r = ig.publish(self.root, DAY, env=env, client=c, opener=ok_opener, sleep=lambda s: None)
        self.assertEqual(r, "999")
        uid, urls, caption = c.published
        self.assertEqual(uid, "17841")
        self.assertEqual(urls[0], "https://x.github.io/ofertas/ig/2026-12-01/01.jpg")
        self.assertEqual(len(urls), 7)
        self.assertEqual(caption, CAPTION.strip())

    def test_no_repite_publicacion(self):
        self.staged()
        c = FakeClient(recent=[CAPTION])
        r = ig.publish(self.root, DAY, env={"IG_AUTOPUBLISH": "true"}, client=c, opener=ok_opener)
        self.assertEqual(r, "already")
        self.assertIsNone(c.published)

    def test_mismo_tema_otro_dia_si_publica(self):
        self.staged()
        c = FakeClient(recent=["Top 5 regalos de Navidad para él 🎁\n\n1. Otro producto — 50% OFF"])
        r = ig.publish(self.root, DAY, env={"IG_AUTOPUBLISH": "true"}, client=c, opener=ok_opener,
                       sleep=lambda s: None)
        self.assertEqual(r, "999")

    def test_un_carrusel_por_dia(self):
        self.staged()
        hoy = {"caption": "Top 5 ... en Zuplia: link en mi bio", "timestamp": "2026-12-03T14:00:00+0000"}
        env = {"IG_AUTOPUBLISH": "true"}
        c = FakeClient(recent=[hoy])
        r = ig.publish(self.root, DAY, env=env, client=c, opener=ok_opener, sleep=lambda s: None,
                       today=dt.date(2026, 12, 3))
        self.assertEqual(r, "today-done")
        self.assertIsNone(c.published)
        # Publicación manual forzada (botón de GitHub con fecha): sí publica
        r = ig.publish(self.root, DAY, env={**env, "IG_FORCE": "true"}, client=c, opener=ok_opener,
                       sleep=lambda s: None, today=dt.date(2026, 12, 3))
        self.assertEqual(r, "999")
        # Un post propio sin "Zuplia" en el texto no bloquea el carrusel
        c = FakeClient(recent=[{"caption": "Foto de mi perro", "timestamp": "2026-12-03T14:00:00+0000"}])
        self.assertEqual(ig.publish(self.root, DAY, env=env, client=c, opener=ok_opener, sleep=lambda s: None,
                                    today=dt.date(2026, 12, 3)), "999")
        # Medianoche: 02:00 UTC del 4/12 es todavía 3/12 en Argentina
        self.assertEqual(ig._day_ar("2026-12-04T02:00:00+0000"), dt.date(2026, 12, 3))

    def test_espera_a_que_la_web_sirva_las_imagenes(self):
        calls = {"n": 0}

        def flaky(req, timeout=0):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise OSError("404")
            return FakeResp()

        ig.wait_public(["https://x/1.jpg", "https://x/2.jpg"], opener=flaky, sleep=lambda s: None)
        with self.assertRaises(ig.IgError):
            ig.wait_public(["https://x/1.jpg"], tries=2, opener=lambda r, timeout=0: (_ for _ in ()).throw(OSError()),
                           sleep=lambda s: None)

    def test_token_no_va_en_la_url_al_publicar(self):
        seen = []

        class R(FakeResp):
            def read(self):
                return b'{"id": "1"}'

        def opener(req, timeout=0):
            seen.append(req)
            return R()

        c = ig.IgClient("SECRETO123", opener=opener)
        c._call("POST", "17841/media", {"image_url": "https://x/1.jpg"})
        self.assertNotIn("SECRETO123", seen[0].full_url)
        self.assertIn(b"SECRETO123", seen[0].data)

    def test_token_unificado_usa_graph_facebook(self):
        seen = []

        class R(FakeResp):
            def read(self):
                return b'{"id": "17841", "username": "zuplia.ofertas"}'

        def opener(req, timeout=0):
            seen.append(req)
            return R()

        with self.assertRaises(ig.IgError):
            ig.IgClient("EAAxyz")  # sin IG_USER_ID no sabe a qué cuenta publicar
        c = ig.IgClient(" EAAxyz\n", user_id="17841", opener=opener)
        self.assertEqual(c.me(), {"user_id": "17841", "username": "zuplia.ofertas"})
        self.assertTrue(seen[0].full_url.startswith("https://graph.facebook.com/17841?"))
        self.assertEqual(c.user_id(), "17841")
        self.assertEqual(ig.refresh(env={}, client=c), -1)
        c2 = ig.IgClient("IGAxyz", opener=opener)
        c2.me()
        self.assertTrue(seen[-1].full_url.startswith("https://graph.instagram.com/me?"))

    def test_sin_token(self):
        with self.assertRaises(ig.IgError):
            ig.IgClient("")


if __name__ == "__main__":
    unittest.main()
