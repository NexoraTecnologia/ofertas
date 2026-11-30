# Zuplia — el radar de ofertas (Mercado Libre Argentina)

Zuplia es una **plataforma multicategoría de descubrimiento de ofertas**: moda, belleza, hogar, electrodomésticos,
herramientas, supermercado, mascotas, juguetes, tecnología y más. No es una tienda: cada oferta lleva a la
publicación de Mercado Libre, donde se hace la compra.

Sistema gratuito que selecciona ofertas con **descuento real verificado**, publica una web de ofertas en
GitHub Pages y genera un **carrusel diario para TikTok** (imágenes 1080×1920 + texto del posteo).
Todo corre en **GitHub Actions**: tu computadora puede estar apagada.

> **Importante (noviembre 2026):** Mercado Libre **cerró la búsqueda pública** de su API
> (`/sites/MLA/search?q=` responde `403`). Por eso el sistema usa **curaduría manual** (`products.csv`)
> como fuente principal y deja la **API oficial como opción** que solo se activa si tu app es aprobada
> y la verificación `--check-api` da OK. Detalle en [Limitaciones reales](#25-limitaciones-reales).

---

## Índice

1. [Qué hace](#1-qué-hace)
2. [Instalar Python en Windows](#2-instalar-python-en-windows)
3. [Descargar el proyecto](#3-descargar-el-proyecto)
4. [Abrirlo](#4-abrirlo)
5. [Instalar dependencias](#5-instalar-dependencias)
6. [Modo demo](#6-modo-demo)
7. [Actualización normal (cargar productos)](#7-actualización-normal-cargar-productos)
8. [Generar el carrusel](#8-generar-el-carrusel)
9. [Crear la aplicación en Mercado Libre Developers](#9-crear-la-aplicación-en-mercado-libre-developers)
10. [Client ID y Client Secret](#10-client-id-y-client-secret)
11. [Verificar el flujo OAuth y la API](#11-verificar-el-flujo-oauth-y-la-api)
12. [Cargar GitHub Secrets y Variables](#12-cargar-github-secrets-y-variables)
13. [Crear el repositorio](#13-crear-el-repositorio)
14. [Configuración del repositorio](#14-configuración-del-repositorio)
15. [Hacerlo público](#15-hacerlo-público)
16. [Activar GitHub Pages](#16-activar-github-pages)
17. [Habilitar GitHub Actions](#17-habilitar-github-actions)
18. [Importar links afiliados](#18-importar-links-afiliados)
19. [Descargar el carrusel (Artifact)](#19-descargar-el-carrusel-artifact)
20. [Modificar categorías, búsquedas y ranking](#20-modificar-categorías-búsquedas-y-ranking)
21. [Solución de errores](#21-solución-de-errores)
22. [Costos](#22-costos)
23. [Límites de GitHub Actions y Pages](#23-límites-de-github-actions-y-pages)
24. [Qué es automático y qué es semiautomático](#24-qué-es-automático-y-qué-es-semiautomático) 
25. [Limitaciones reales](#25-limitaciones-reales)

---

## 1. Qué hace

1. Toma productos de `products.csv` (los cargás vos) y, si está habilitada, de la API oficial de Mercado Libre.
2. **Valida el descuento** con `((precio_original − precio_actual) / precio_original) × 100`. Nunca confía en un
   porcentaje que venga ya calculado. Si el precio original no es verificable, la oferta se descarta.
3. Filtra: ARS, descuento entre `MIN_DISCOUNT` y `MAX_DISCOUNT`, activo, con stock, URL e ID válidos, producto nuevo.
   Los descuentos mayores a 75% se descartan salvo que los marques como verificados (`extreme_ok=si`).
4. Deduplica por ID, ID de producto de catálogo, URL normalizada y título normalizado.
5. Ordena con un **puntaje** (descuento, prioridad editorial de la categoría, precio, imagen, stock,
   popularidad, calidad del título y link afiliado).
6. Publica hasta **40 ofertas** en `docs/index.html` + `docs/offers.json`.
7. Genera `affiliate_queue.csv`: las ofertas que todavía no tienen link afiliado.
8. Todos los días a las 11:00 genera el **carrusel** (portada + 5 ofertas + cierre) y `caption.txt`,
   sin repetir ofertas ya usadas (`seen.json`).

Estructura:

```
main.py                     lógica completa (un solo archivo)
products.csv                productos que cargás vos (fuente principal)
affiliate_links.json        tus links afiliados oficiales (ID -> link)
affiliate_queue.csv         generado: ofertas que esperan link afiliado
seen.json                   ofertas ya usadas en carruseles
docs/index.html, offers.json  la web (GitHub Pages)
carousel/tiktok/, carousel/instagram/   los carruseles (no se suben al repo: van como Artifact)
tests/test_main.py          pruebas automáticas
.github/workflows/          automatizaciones (web cada 3 h, carrusel diario)
.env.example                todas las opciones configurables
```

## 2. Instalar Python en Windows

1. Entrá a <https://www.python.org/downloads/windows/> y descargá **Python 3.12** (o más nuevo).
2. Al instalar, **tildá "Add python.exe to PATH"** y hacé clic en *Install Now*.
3. Abrí PowerShell y verificá:

```powershell
python --version
```

## 3. Descargar el proyecto

- **Si ya tenés la carpeta** (por ejemplo `D:\Algo De TikTok`), no hace falta descargar nada.
- **Si está en GitHub:** en la página del repo, botón verde **Code → Download ZIP**, y descomprimilo.
  O con Git (<https://git-scm.com/download/win>):

```powershell
git clone https://github.com/TU_USUARIO/TU_REPO.git
```

## 4. Abrirlo

Abrí PowerShell en la carpeta del proyecto (en el Explorador: clic derecho en la carpeta →
*Abrir en Terminal*), o abrí la carpeta con VS Code (*Archivo → Abrir carpeta*).

## 5. Instalar dependencias

Solo hay dos, gratuitas: Pillow (imágenes) y tzdata (zona horaria en Windows).

```powershell
pip install -r requirements.txt
```

## 6. Modo demo

Funciona **sin internet, sin credenciales y sin API**. Usa productos ficticios marcados como DEMO.

```powershell
python main.py --demo
```

Genera `docs/index.html`, `docs/offers.json`, `carousel/tiktok/images/*.png` (7 imágenes 1080×1920),
`carousel/instagram/images/*.png` (7 imágenes 1080×1350), un `caption.txt` en cada carpeta y `seen_demo.json` (el `seen.json` real **no se toca**).

Para ver la web con imágenes, serví la carpeta `docs`:

```powershell
python -m http.server 8765 --directory docs
```

y abrí <http://localhost:8765>. Probá el buscador, los filtros por categoría y precio, el orden y el tema claro/oscuro.

> Antes de publicar, ejecutá `python main.py` (modo real): reemplaza la web demo y borra las imágenes demo.

## 7. Actualización normal (cargar productos)

### Cargar productos en `products.csv`

Abrilo con Excel, Google Sheets o el Bloc de notas (separador `;`). Una fila por producto:

| columna | qué poner |
|---|---|
| `id` | ID de la publicación, p. ej. `MLA1234567890` (está en la URL: `MLA-1234567890` → `MLA1234567890`) |
| `title` | título del producto |
| `price` | precio actual (`12999` o `12.999`) |
| `original_price` | precio anterior **tachado** que muestra la publicación |
| `category` | una clave de `categories.json`: `moda`, `calzado`, `belleza`, `perfumes`, `hogar`, `decoracion`, `electrodomesticos`, `supermercado`, `deportes`, `bebes`, `juguetes`, `mascotas`, `herramientas`, `cotidiano`, `autos`, `libreria`, `tecnologia`, `celulares`, `computacion` u `otros` |
| `permalink` | URL de la publicación (`https://articulo.mercadolibre.com.ar/...` o `https://www.mercadolibre.com.ar/...`) |
| `image` | URL de la foto (clic derecho en la foto → *Copiar dirección de la imagen*; dominio `mlstatic.com`) |
| `stock` | opcional (número) |
| `added` | **fecha en que copiaste el precio**, formato `AAAA-MM-DD` |
| `extreme_ok` | `si` solo si verificaste a mano un descuento mayor a 75% |
| `seller` | opcional: vendedor o tienda oficial tal como lo muestra Mercado Libre |
| `sold` | opcional: vendidos según Mercado Libre, como número (`+10 mil vendidos` → `10000`). Habilita la sección «Populares» |

Las filas que empiezan con `#` se ignoran. Los productos con `added` de hace más de
`MANUAL_MAX_AGE_DAYS` días (7 por defecto) se descartan para no mostrar precios viejos.

Si la API está habilitada y aprobada, podés cargar **solo el `id` y la fecha `added`**: el sistema completa
título, precios, foto y stock desde la API.

### Ejecutar

```powershell
python main.py
```

Actualiza `docs/` y `affiliate_queue.csv`. **No** genera carrusel. Si las ofertas no cambiaron,
no reescribe la web (así no hay commits vacíos).

## 8. Generar el carrusel

```powershell
python main.py --carousel
```

- Elige las 5 mejores ofertas **nuevas** con foto (prioriza las que tienen link afiliado).
- Con 3 o 4 ofertas nuevas genera un carrusel más corto ("TOP 3", "TOP 4").
- Con menos de 3: **no genera nada y no modifica `seen.json`**; el motivo queda en el log y en `carousel/status.json`.
- `seen.json` se actualiza **solo** si todas las imágenes se generaron y verificaron (1080×1920), y la escritura es atómica.
- Las imágenes no tienen URLs ni frases de falsa urgencia. Incluyen "LINK EN MI BIO" y la nota
  "Precio al momento de publicar. Puede cambiar."

## 9. Crear la aplicación en Mercado Libre Developers

> Solo hace falta si querés probar la API. El sistema funciona sin ella.

1. Entrá a <https://developers.mercadolibre.com.ar/> e iniciá sesión con tu cuenta de Mercado Libre.
2. Andá a *Crea una aplicación*. Hoy Mercado Libre pide **completar un formulario de solicitud**
   y dice que analiza el pedido en **hasta 10 días**.
3. Cuando te habiliten el DevCenter, creá la app con:
   - **Redirect URI:** la URL de tu web de GitHub Pages, por ejemplo `https://TU_USUARIO.github.io/TU_REPO/`.
   - **Scopes:** lectura (`read`) y `offline_access` (para obtener refresh token).
   - Si la app activa **PKCE**, avisame: el canje del código necesita un paso extra.

## 10. Client ID y Client Secret

En el DevCenter, abrí tu app: ahí están el **Client ID** (App ID) y el **Client Secret** (Secret Key).
Nunca los pegues en archivos que se suban a GitHub. Localmente, copiá `.env.example` como `.env`
(está en `.gitignore`) y completá:

```
ML_CLIENT_ID=...
ML_CLIENT_SECRET=...
ML_REDIRECT_URI=https://TU_USUARIO.github.io/TU_REPO/
```

## 11. Verificar el flujo OAuth y la API

Según la documentación oficial vigente, el flujo es **authorization_code + refresh_token**
(`client_credentials` no está documentado). El access token dura 6 horas; el **refresh token dura
6 meses y es de un solo uso** (cada renovación entrega uno nuevo, que el sistema guarda solo).

1. Obtené la URL de autorización:

```powershell
python main.py --ml-auth-url
```

2. Abrila, iniciá sesión y autorizá. Vas a volver a tu Redirect URI con `?code=TG-...` en la barra
   de direcciones. Copiá ese código (vence en minutos) y canjealo:

```powershell
python main.py --ml-exchange-code TG-xxxxxxxx
```

   El refresh token queda en `.secrets/ml_refresh_token.txt` (ignorado por Git).

3. Verificá qué endpoints responden **de verdad** con tu cuenta:

```powershell
python main.py --check-api
```

   Prueba: búsqueda pública (se espera 403), renovar token, categoría por término (`domain_discovery`),
   más vendidos (`/highlights`), detalle de ítem y precio (`/items`, `/sale_price`).
   **Solo si todo da OK**, poné `ML_API_ENABLED=true`. Si algo falla, dejala en `false`: la web sigue
   funcionando con `products.csv`.

> No verifiqué si iniciar sesión en Mercado Libre te pedirá un código por SMS. Puede pedir verificación
> por e-mail o por la app; eso depende de tu cuenta.

## 12. Cargar GitHub Secrets y Variables

En el repo: **Settings → Secrets and variables → Actions**.

**Secrets** (solo si usás la API):

| Secret | Valor |
|---|---|
| `ML_CLIENT_ID` | Client ID de la app |
| `ML_CLIENT_SECRET` | Client Secret |
| `ML_REFRESH_TOKEN` | contenido de `.secrets/ml_refresh_token.txt` |
| `ML_SECRETS_PAT` | token personal de GitHub para que el workflow guarde el refresh token rotado (ver abajo) |

`ML_SECRETS_PAT`: en GitHub, **Settings (de tu cuenta) → Developer settings → Personal access tokens →
Fine-grained tokens → Generate new token**. Elegí *Only select repositories* → tu repo, y en
*Repository permissions* poné **Secrets: Read and write** (nada más). Es gratis. Sin este token, el refresh
token rotado no se puede guardar y la API deja de funcionar en la ejecución siguiente: el workflow lo
marca como error.

**Variables** (pestaña *Variables*, todas opcionales):
`SITE_TITLE`, `SITE_TAGLINE`, `SITE_URL`, `MIN_DISCOUNT`, `MAX_DISCOUNT`, `QUERIES`, `CATEGORY_PRIORITIES`,
`CATEGORY_MAX_SHARE`, `AFFILIATE_ALLOWED_DOMAINS`, `MANUAL_MAX_AGE_DAYS`, `REPEAT_AFTER_DAYS`,
`ML_API_ENABLED`. Si no las cargás, se usan los valores por defecto.

`AFFILIATE_PARAMS` existe por compatibilidad pero **se ignora**: Mercado Libre no documenta parámetros
para "fabricar" links afiliados.

## 13. Crear el repositorio

1. Creá una cuenta gratis en <https://github.com> (se verifica por e-mail, sin teléfono).
2. Botón **+ → New repository**. Nombre, por ejemplo, `ofertas`. **No** marques "Add a README".
3. Subí la carpeta del proyecto, ya sea desde la web (*uploading an existing file*, arrastrando
   todo **menos** `.env` y `.secrets/`) o con Git:

```powershell
git init -b main
git add .
git commit -m "Primer commit"
git remote add origin https://github.com/TU_USUARIO/ofertas.git
git push -u origin main
```

`.gitignore` ya excluye `.env`, `.secrets/` y las salidas locales.

## 14. Configuración del repositorio

- **Settings → Actions → General → Workflow permissions:** dejá *Read repository contents* (cada
  workflow pide solo los permisos que necesita).
- **Settings → Pages:** ver el paso 16.
- La rama principal debe llamarse `main`.

## 15. Hacerlo público

**Settings → General → Danger Zone → Change visibility → Public.** En repos públicos, GitHub Actions
(runners estándar) y Pages son gratis. No hay secretos en el código: todos van en GitHub Secrets.

## 16. Activar GitHub Pages

**Settings → Pages → Build and deployment → Source: GitHub Actions.**

> Usamos "GitHub Actions" y no "Deploy from a branch /docs" porque GitHub **no dispara** la
> publicación de Pages cuando el commit lo hace un workflow con `GITHUB_TOKEN`. Por eso cada workflow
> publica `docs/` con `actions/deploy-pages`. Tu URL va a ser `https://TU_USUARIO.github.io/ofertas/`:
> cargala en la variable `SITE_URL` y ponela en tu bio de TikTok.

## 17. Habilitar GitHub Actions

1. Pestaña **Actions**. Si aparece un aviso, hacé clic en *I understand my workflows, go ahead and enable them*.
2. Ejecutá cada workflow una vez a mano: **Actualizar ofertas (web)** → *Run workflow*, y lo mismo con
   **Carrusel diario (TikTok)**.

Horarios:

| Workflow | Cuándo | Qué hace |
|---|---|---|
| `update_offers.yml` | cada 3 h (`0 */3 * * *` UTC), a mano, o cuando editás `products.csv` / links | tests → `python main.py` → valida → commit si hay cambios → publica Pages |
| `daily_carousel.yml` | 11:00 Argentina = **14:00 UTC** (`0 14 * * *`), o a mano | tests → `python main.py --carousel` → valida → Artifact → commit → publica Pages |

Los dos comparten el grupo de concurrencia `ofertas-estado`, así que nunca modifican archivos
(ni `seen.json`) al mismo tiempo. GitHub puede demorar unos minutos los horarios programados.

## 18. Importar links afiliados

Mercado Libre **no ofrece una API pública** para generar links afiliados: se generan desde tu cuenta
(Central de Afiliados, barra de afiliados en la página del producto o generador de links). El sistema
**nunca inventa ni modifica** links.

1. Abrí `affiliate_queue.csv`: son las ofertas publicadas que todavía no tienen link.
2. Para cada una, abrí el `permalink`, generá el link desde tu panel de Afiliados y pegalo en la columna
   `affiliate_url`.
3. Opción A, todo desde GitHub: editá `affiliate_queue.csv` en la web de GitHub (ícono del lápiz) y
   guardá. El workflow se ejecuta solo, importa y valida los links.
   Opción B, en tu PC:

```powershell
python main.py --import-affiliates affiliate_queue.csv
```

4. También podés editar directamente `affiliate_links.json`:

```json
{
  "MLA1234567890": "https://...link copiado de tu panel..."
}
```

Validaciones: ID con formato `MLA…`, HTTPS, dominio permitido (`AFFILIATE_ALLOWED_DOMAINS`, por defecto
`mercadolibre.com.ar, mercadolibre.com, meli.la`), sin espacios, sin IDs duplicados.
**Revisá el dominio de los links que te genera el panel** y, si es otro, agregalo a esa variable.

En la web, cada oferta dice **"Link afiliado"** o **"Sin monetizar"**, y el aviso de afiliado indica
cuántas lo son.

## 19. Descargar el carrusel (Artifact)

**Actions → Carrusel diario (TikTok) →** la ejecución del día **→ Artifacts → `carrusel-N`**. El ZIP trae
dos carpetas con los mismos productos:

- `tiktok/`: 1080×1920, dice **"LINK EN MI INSTAGRAM"** (TikTok todavía no permite link en la bio). Subí las
  imágenes en orden como "Foto" y pegá `tiktok/caption.txt`.
- `instagram/`: 1080×1350 (formato vertical del feed), dice **"LINK EN MI BIO"**. Subilo como carrusel y pegá
  `instagram/caption.txt`.

Para que el caption de TikTok nombre tu cuenta, creá la variable `INSTAGRAM_USER` (por ejemplo
`zuplia.ofertas`) en **Settings → Secrets and variables → Actions → Variables**. Los textos de los botones se
cambian con `TIKTOK_CTA` e `INSTAGRAM_CTA`. Se guarda 14 días. Si ese día no hubo suficientes ofertas nuevas, no hay Artifact y el log explica el motivo.

## 20. Modificar categorías, búsquedas y ranking

Sin tocar código, con Variables de GitHub o con `.env`:

- **Categorías:** se definen en `categories.json` (nombre, ícono, prioridad editorial, hashtag, alias y grupo).
  Para sumar una, copiá un bloque y cambiá `key`, `label` e `icon`: la web, los filtros y el carrusel la usan solos.
- `QUERIES`: búsquedas para la API, agrupadas por categoría: `calzado: zapatillas; perfumes: perfumes; mascotas: collares`
- `CATEGORY_PRIORITIES`: sobrescribe prioridades sin tocar el JSON, p. ej. `moda=1,tecnologia=0.4`
- `CATEGORY_MAX_SHARE`: tope de participación en la web por categoría o grupo (`tecno=0.2` = como máximo 20% de
  tecnología, celulares y computación juntos).
- `CAROUSEL_MAX_PER_CATEGORY`: máximo de productos de una misma categoría por carrusel (2 por defecto; tecnología, 1).
- `SCORE_WEIGHTS`: `discount=35,category=25,price=10,image=10,stock=5,popularity=5,quality=5,affiliate=5`
- `EXCLUDE_KEYWORDS`, `PRICE_SWEET_SPOT`, `MAX_WEB_OFFERS`, `CAROUSEL_SIZE`, `CAROUSEL_MIN`,
  `REPEAT_AFTER_DAYS` (0 = nunca repetir), `SEEN_RETENTION_DAYS`, `SEEN_MAX_ENTRIES`.

> **Prioridad editorial ≠ comisión.** Los porcentajes de comisión solo se ven dentro de tu panel de
> Afiliados (según Mercado Libre, hasta 15% según la categoría). El sistema no los inventa: las prioridades
> son una decisión tuya, que podés ajustar cuando veas qué categorías te rinden más.

## 21. Solución de errores

| Mensaje | Causa / solución |
|---|---|
| `products.csv: N productos vigentes` con 0 ofertas | precios con más de 7 días (`added`), descuento < `MIN_DISCOUNT` o falta `original_price` |
| `precio original no verificable` | no hay precio anterior: no es una oferta comprobable |
| `descuento ... sospechoso` | más de 75%: verificalo a mano y poné `extreme_ok=si` |
| `CARRUSEL NO GENERADO` | menos de 3 ofertas nuevas con foto: cargá más productos |
| `HTTP 403` en la API | endpoint cerrado o sin permiso para tu app: dejá `ML_API_ENABLED=false` |
| `HTTP 401` / `invalid_grant` | refresh token vencido o ya usado: repetí el paso 11 y actualizá el secret |
| `Falta el secret ML_SECRETS_PAT` | creá el token del paso 12 |
| `dominio no permitido` al importar | agregá el dominio real de tu link a `AFFILIATE_ALLOWED_DOMAINS` |
| Workflow programado desactivado | en repos públicos, GitHub los desactiva tras **60 días sin actividad** en el repo: *Actions → Enable workflow* |
| Acentos raros en la consola | usá PowerShell o Windows Terminal (el programa ya fuerza UTF-8) |

Validación manual en cualquier momento:

```powershell
python main.py --validate
```

```powershell
python -m unittest discover -s tests -v
```

## 22. Costos

| Ítem | Costo |
|---|---|
| Python, Pillow, tzdata | gratis |
| GitHub (cuenta, repo público, Actions con runners estándar, Pages) | gratis |
| API de Mercado Libre | gratis (requiere app aprobada) |
| Programa de Afiliados y Creadores | inscripción gratis; para cobrar comisiones Mercado Libre pide gestionar el monotributo |
| Token personal de GitHub | gratis |

No hay VPS, bases de datos, Telegram, WhatsApp ni servicios pagos.

## 23. Límites de GitHub Actions y Pages

- **Actions:** gratis e ilimitado en minutos para repos **públicos** con runners estándar. Los runners
  "larger" siempre se cobran (no se usan). Los minutos incluidos (2.000/mes en GitHub Free) aplican a
  repos **privados**.
- Programados: corren en la rama por defecto, pueden demorarse, y en repos públicos se desactivan tras
  60 días sin actividad (los commits automáticos cuentan como actividad).
- Artifacts: retención configurada en 14 días.
- **Pages:** sitio publicado de hasta 1 GB, ancho de banda *soft* de 100 GB/mes y deploys con timeout
  de 10 minutos. Esta web pesa menos de 100 KB más las imágenes, que se cargan desde Mercado Libre.

## 24. Qué es automático y qué es semiautomático

| Tarea | Modo |
|---|---|
| Validar descuentos, filtrar, deduplicar, ordenar | automático |
| Web y JSON cada 3 horas, publicación en Pages | automático |
| Carrusel diario + caption + anti-repetición | automático |
| Cola de ofertas sin link afiliado | automático |
| Importar y validar links afiliados que completás | automático |
| **Cargar productos en `products.csv`** | **manual** (o solo el ID si la API está aprobada) |
| **Generar links afiliados en el panel de Mercado Libre** | **manual** (no hay API pública) |
| **Publicar el carrusel en TikTok** | **manual** (descargar Artifact y subir) |

## 25. Limitaciones reales

- **Búsqueda cerrada:** `GET /sites/MLA/search?q=` devuelve 403 aun con token. Sin token, también
  devuelven 403 `/items`, `/products/search`, `/trends` y `/sites/MLA/categories`. Siguen abiertos
  `/categories/{id}` y `/sites/MLA/domain_discovery/search`.
- **API opcional no verificada:** la vía `highlights → items → sale_price` está implementada según la
  documentación, pero **no pudo probarse sin credenciales**. Por la doc oficial del error 403 ("el
  token debe ser del owner de la información"), es posible que Mercado Libre no permita leer
  publicaciones de otros vendedores. `--check-api` te lo dice en un minuto.
- **Precios manuales:** pueden cambiar después de cargarlos. Por eso se descartan a los 7 días y la web y
  el carrusel aclaran que el precio puede cambiar.
- **Términos de Afiliados:** las páginas de términos y buenas prácticas requieren iniciar sesión, así que
  no pude leerlas. Revisá en tu panel si se permiten web propia y TikTok, el aviso de afiliado obligatorio,
  el uso de acortadores y las causas de pérdida de comisión.
- **TikTok:** para poner un link clickeable en la bio, TikTok suele pedir cuenta de empresa o una
  cantidad mínima de seguidores. Revisalo en tu cuenta.
- No se usa scraping del sitio de Mercado Libre (va contra sus términos y está bloqueado por detección de bots).

## 26. Diseño de Zuplia

- **Identidad:** negro carbón `#17151F`, negro profundo `#09090D`, verde lima `#B7FF3C`, violeta `#8057FF`,
  blanco `#FFFFFF` y gris `#96939F`. Logo maestro en `assets/zuplia-logo.webp` (se copia a `docs/img/` y se usa en
  el carrusel). El "radar" es parte de la marca; los protagonistas son las fotos reales de los productos.
- **Portada:** buscador, categorías navegables, ofertas destacadas (de categorías distintas), mejores oportunidades,
  populares (solo con datos de vendidos), mayores descuentos verificados, últimos hallazgos, selecciones por
  categoría y "Explorar" con filtros por categoría y precio y orden por relevancia, precio, descuento o fecha.
- **Tarjetas:** foto contenida (sin recortes) sobre fondo blanco, categoría, precio actual, precio anterior y
  descuento verificados, vendedor cuando se conoce, vendidos según Mercado Libre y aviso de link afiliado.
- **Transparencia:** no se inventan descuentos, precios históricos, stock, vendedores ni valoraciones.

## 27. Campañas (Navidad)

- En `products.csv`, las columnas opcionales `audience` (`mujer`, `hombre` o `unisex`) y `campaign` (por ejemplo
  `navidad`) marcan productos de campaña.
- Mientras la campaña está activa (`CAMPAIGN=navidad`, del `CAMPAIGN_FROM=12-01` al `CAMPAIGN_TO=12-31`, todos los
  años), el carrusel diario usa solo esos productos y alterna **"Regalos para ella"** y **"Regalos para él"** día por
  medio, con portada "Especial Navidad", hashtags de regalos y cierre "¡Felices fiestas!". La web suma dos secciones
  de regalos. Fuera de esas fechas todo vuelve a la normalidad solo.
- Para desactivarla: variable `CAMPAIGN=ninguna`.
- Los precios cargados vencen a los 7 días (`MANUAL_MAX_AGE_DAYS`): para sostener la campaña todo el mes hay que
  refrescar precios una vez por semana.

## 28. Publicación automática en Instagram

Todos los días, cerca del mediodía, el workflow **Carrusel diario** publica el carrusel de Instagram (1080×1350)
con su texto, usando la API oficial y gratuita de Meta (`instagram.py`). TikTok sigue siendo manual.

Cómo funciona: las imágenes se convierten a JPG y se publican en la web (`docs/ig/<fecha>/`, se guardan los
últimos 3 días), porque Instagram las descarga desde una dirección pública. Después se crea el carrusel y se
publica. Si ese texto ya está publicado, no se repite. El token se renueva solo todos los días.

Configuración (una sola vez):

1. La cuenta de Instagram tiene que ser **profesional** (Creador o Empresa).
2. En [developers.facebook.com](https://developers.facebook.com) creá una app, agregá el producto **Instagram →
   API con inicio de sesión de Instagram**, conectá tu cuenta y generá el **token de acceso**.
3. En GitHub, **Settings → Secrets and variables → Actions**:
   - Secret `IG_ACCESS_TOKEN`: el token (nunca lo pegues en el código ni en un chat).
   - Secret `ML_SECRETS_PAT`: token personal de GitHub con permiso *Secrets: read and write* sobre este
     repositorio (sirve para renovar el token de Instagram).
   - Variable `IG_AUTOPUBLISH` = `true`. Sin esta variable el workflow solo hace un **ensayo**: muestra en el log
     qué publicaría, sin publicar nada.
   - Opcionales: `IG_USER_ID` (si no está, se obtiene del token) e `IG_API_VERSION` (por ejemplo `v24.0`).
4. Para probar: **Actions → Carrusel diario → Run workflow**.

Para pausarlo: borrá la variable `IG_AUTOPUBLISH` o ponela en `false`.
