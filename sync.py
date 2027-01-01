#!/usr/bin/env python3
"""Reconstruye el catalogo brandeado de Euromaglia: hornea lo nuevo y reescribe el feed.

Corre solo, cada hora, por GitHub Actions. Los datos salen de la Store API de
WooCommerce, que es publica y no pide clave.

Que hace, en orden:
  1. Lee productos y variaciones de /wp-json/wc/store/v1/products.
  2. Hornea el marco que le toca a cada foto que todavia no esta en img/.
  3. Escribe feed_brandeado.csv.

Una fila por VARIACION, y una por producto SIMPLE: los combos de campania no
tienen variaciones y si se recorren solo las variaciones quedan invisibles para
el feed. En un simple el id y el item_group_id son el mismo numero.

El pixel (PixelYourSite) manda el id del producto padre
con content_type=product_group, asi que:
    id            = id de la variacion
    item_group_id = id del padre
Es la misma estructura que el catalogo "Euromaglia Home" que arma AdTribes.

Tres conjuntos de productos en Meta, filtrados por custom_label_0:
    inodoros -> marco con "Instalacion oficial en CABA y GBA"
    exterior -> marco con "Envio en el dia"   (categoria muebles)
    resto    -> marco con "Envio gratis"
    diamadre -> SIN marco horneado: lo dibuja la plantilla de imagen de Meta
La instalacion es solo de inodoros: Nacho Minuto, 14/09/2026.

El conjunto "diamadre" va por el otro camino (09/10/2026). La plantilla de
imagen de Meta arma el arte sola, en 1:1, 4:5 y 9:16, leyendo campos del
catalogo. Por eso estas fotos van CRUDAS: si ademas se hornea el marco, en el
anuncio se ve marco sobre marco. Y como no hay marco que elegir, custom_label_2
queda libre y se usa para el titular.

Los muebles de exterior salen de "resto" y arman conjunto propio (25/09/2026):
mezclados con sanitarios no se podian comunicar, y el argumento que mas tracciona
en esa linea es el plazo de entrega, no el envio gratis (Nacho Minuto).

Las tres etiquetas, y por que estan separadas asi:
    custom_label_0 = conjunto   (inodoros / exterior / resto) -> lo que filtran
                                 los conjuntos que ya existen en Meta
    custom_label_1 = categoria  (slug de la tienda: duchas, griferias, baneras...)
    custom_label_2 = marco      (diagnostico: que marco llevo la foto)
En "diamadre", donde no hay marco, los cuatro ultimos campos los lee la plantilla:
    custom_label_1 = el precio     ("$ 1.575.000")
    custom_label_2 = que compras   ("Inodoro inteligente TA06")
    custom_label_3 = que te llevas ("+ Bacha de regalo")
    custom_label_4 = el ahorro     ("Ahorras $ 380.000")

El precio grande va por custom_label porque el campo Precio de Meta se imprime
"$1.575.000,00" y los decimales no se pueden sacar: a ese cuerpo son casi cien
pixeles de mas y el numero se sale de su caja. El tachado si sale del campo
Precio, con sus decimales: es chico, va tachado, y gastar el ultimo
custom_label en el serviria para poco.

En diamadre custom_label_1 pierde la categoria. No importa: la categoria solo
sirve para abrir conjuntos nuevos, y este conjunto ya existe y filtra por
custom_label_0.
custom_label_0 NO se abre por categoria a proposito: los conjuntos de Meta que hoy
estan al aire filtran por sus tres valores y cambiarlos los vaciaria. Para abrir una
linea nueva se crea un conjunto sobre custom_label_1 y no se toca este archivo.

EXCLUIDOS del catalogo por decision de Alvaro (15/09/2026): alfombras, pasto
sintetico (categoria revestimiento) y el Operador EVO. En una foto no se ven
atractivos y ademas no tienen envio gratis. Si aparece un producto nuevo sin la
etiqueta ENVIO GRATIS, NO entra al feed y se avisa en el log: el marco promete
envio gratis y no puede mentir.

Idempotente: el nombre del archivo es el hash de URL de la foto + marco. Si
cambia la foto o el marco que le toca, se hornea de nuevo.
"""
import csv, datetime, hashlib, html, io, json, os, random, re, sys, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from PIL import Image

from PIL import ImageDraw, ImageFont

from hornear import UA, hornear, cubrir, extender, LIENZO

TIENDA   = "https://euromaglia.com.ar"
API      = TIENDA + "/wp-json/wc/store/v1/products"
BASE_IMG = "https://scalelabs-ar.github.io/euromaglia-catalogo-img/img/"
DIR      = os.path.dirname(os.path.abspath(__file__))
IMGS     = os.path.join(DIR, "img")
MARCOS   = {"inodoros": "marco_inodoros.png",
            "envio_gratis": "marco_envio_gratis.png",
            "envio_dia": "marco_envio_dia.png",
            # La clave entra en el hash del nombre de archivo. Al cambiar el
            # texto del marco ("Del 25 al 29" -> "Ultimo dia") hay que cambiarla
            # tambien, o las fotos ya horneadas se dan por buenas y nadie ve el
            # marco nuevo.
            "bf30": "marco_bf.png",
            # 01/01/2027: la promo se extendio al 06/01 y el arte cambio de
            # fecha. Clave nueva, o las fotos ya horneadas se dan por buenas.
            "nav30e": "marco_nav_30_e.png",
            "nav50e": "marco_nav_50_e.png"}
# Que conjunto arma cada categoria de la tienda. Lo que no figura cae en "resto".
# El orden manda: un producto que este en dos categorias se queda con el primer
# conjunto de esta lista, no con el primero que devuelva la tienda.
CONJUNTO_POR_SLUG = {"dia-de-la-madre": "diamadre", "inodoros": "inodoros", "muebles": "exterior"}
# Sin marco = la plantilla de imagen de Meta hace el arte.
MARCO_POR_CONJUNTO = {"inodoros": "inodoros", "exterior": "envio_dia",
                      "resto": "envio_gratis", "diamadre": ""}

# Titular de los combos, escrito a mano. Se podria partir el nombre del producto
# por " + ", pero "Combo Completo Dia de la Madre: Inodoro TA06 + Ducha de Regalo
# + Bacha" da tres pedazos y el titulo tiene dos lineas. Son tres productos de
# campania: explicito y corregible en un minuto le gana a un parseo fragil.
COMBOS = {
    32978: ("Inodoro inteligente TA06", "+ Bacha de regalo"),
    32981: ("Inodoro inteligente TA06", "+ Ducha y bacha de regalo"),
    32975: ("Inodoro inteligente TA06", "+ Ducha de regalo"),
}
EXCLUIR_CATEGORIAS = {"revestimiento"}
EXCLUIR_NOMBRE = re.compile(r"alfombra|pasto sint|operador evo", re.I)
# El feed de AdTribes manda utm_source=Google Shopping y el trafico de Meta
# aparece como Google en GA4. Este no.
UTM      = "utm_source=facebook&utm_medium=paid_social&utm_campaign=catalogo_brandeado"
HILOS, REINTENTOS = 3, 6

# --- Navidad 2026 ------------------------------------------------------------
# Del 7/12 21:00 al 6/1 23:59, hora de Buenos Aires (extendida el 01/01/2027:
# la tienda paso la promo a "Ofertas Fiestas" hasta el 06/01). Misma ventana que el
# snippet 55 del sitio, que es el que imprime "var PCT" en cada ficha.
#
# A diferencia de Black Friday, el marco NO es uno solo para todo el catalogo:
# cada producto lleva el de SU descuento. El que no esta en la lista conserva
# el marco que tiene siempre y queda fuera del anuncio.
#
# La lista sale del "var PCT = NN" de cada ficha, leido producto por producto
# sobre los 89 del product-sitemap.xml el 08/12/2026. NO sale de la landing
# /ofertas-navidad/ ni de la categoria: la landing incluye una ficha sin
# descuento (Elisya) y omite una que si lo tiene (pasto sintetico GL-30, que
# ademas esta excluido de este catalogo desde el 15/09).
#
# Pasada la ventana esto se apaga solo y cada conjunto vuelve a su marco de
# siempre. Las fotos viejas siguen en img/: no hay que volver a hornear nada.
# Es lo unico que hace que el descuento no quede horneado para siempre.
NAV_INICIO = datetime.datetime(2026, 12, 7, 21, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=-3)))
NAV_FIN    = datetime.datetime(2027, 1, 6, 23, 59, 59, tzinfo=datetime.timezone(datetime.timedelta(hours=-3)))
PCT_POR_SLUG = {
    "juego-comedor-exterior-onix-8-sillas": 50,
    "juego-comedor-exterior-tanzanita-8-sillas": 50,
    "mesa-rectangular-onix": 50,
    "set-de-4-piezas-exterior-mesa-y-sofa-linea-jade": 50,
    "set-de-4-piezas-exterior-mesa-y-sofa-linea-jade-2": 50,
    "set-de-4-piezas-exterior-mesa-y-sofa-linea-zafiro": 50,
    "set-de-4-piezas-exterior-mesa-y-sofa-linea-zafiro-2": 50,
    "silla-de-exterior-coleccion-espinela-2": 50,
    "bacha-75x45-acero-inoxidable-304-gris-grafito": 30,
    "bacha-cocina-acero-inoxidable-304-oferta-especial": 30,
    "bacha-cocina-acero-inoxidable304-nanotecnologia-inteligente": 30,
    "bacha-cocina-acero-inoxidable304-nanotecnologia-inteligente-80x45": 30,
    "bacha-cocina-acero-inoxidable304-nanotecnologia-inteligente-lluvias-regulables": 30,
    "bacha-cocina-acero-inoxidable304-nanotecnologia-inteligente-lluvias-regulables-2": 30,
    "columna-de-ducha-inteligente-alya-estilo-escocesa": 30,
    "columna-ducha-gris-metalizado-4-funciones-euromaglia-home": 30,
    "columna-ducha-inteligente-con-pantalla-digital-2": 30,
    "columna-ducha-inteligente-estilo-escocesa-modelo-1440": 30,
    "ducha-galene-cromo": 30,
    "ducha-galene-gun-grey": 30,
    "ducha-inteligente-columna-premium-estilo-escocesa": 30,
    "ducha-inteligente-con-tres-regaderas-y-botonera": 30,
    "ducha-inteligente-hyron-griferia-desmontable-luces-led": 30,
    "ducha-inteligente-imperia-luz-led-pantalla-digital": 30,
    "ducha-inteligente-luces-led-funcion-estilo-escocesa": 30,
    "ducha-inteligente-lumia-griferia-desmontable": 30,
    "ducha-inteligente-regadera-desmontable-y-estante": 30,
    "ducha-inteligente-regadera-desmontable-y-estante-2": 30,
    "ducha-serene-premium-cromo-laton": 30,
    "ducha-serene-premium-gris-oscuro-laton": 30,
    "grifera-canilla-monocomando-fra-caliente-modelo-corto": 30,
    "grifera-canilla-monocomando-fra-caliente-modelo-corto-2": 30,
    "griferia-canilla-monocomando-fria-caliente-modelo-largo": 30,
    "griferia-canilla-monocomando-fria-caliente-modelo-largo-2": 30,
    "griferia-euromaglia-home-31114-monocomando-bidet": 30,
    "griferia-euromaglia-home-31114-monocomando-bidet-2": 30,
    "griferia-inteligente-desmontable-tablero-digital-3-funciones": 30,
    "griferia-inteligente-desmontable-tablero-digital-3-funciones-2": 30,
    "griferia-inteligente-desmontable-tablero-digital-y-cascada": 30,
    "griferia-inteligente-desmontable-tablero-digital-y-cascada-2": 30,
    "griferia-inteligente-desmontable-tablero-digital-y-lluvia-2": 30,
    "griferia-inteligente-giratoria-monocomando-desmontable": 30,
    "griferia-monocomando-desmontable-con-tablero-digital": 30,
    "griferia-monocomando-desmontable-con-tablero-digital-2": 30,
    "inodoro-inteligente-bidet-incorporado-y-aromaterapia-sterion": 30,
    "inodoro-inteligente-descarga-automatica-y-bidet-incorporado-lambo-high": 30,
    "mesa-de-centro-inteligente-con-refrigerador-y-congelador-135-euromaglia": 30,
    "mesa-de-centro-inteligente-con-refrigerador-y-congelador-90-euromaglia": 30,
    "pasto-sintetico-gl-30": 30,
}


def nav_vigente():
    return NAV_INICIO <= datetime.datetime.now(datetime.timezone.utc) <= NAV_FIN


def slug_de(url):
    m = re.search(r"/product(?:o)?/([^/?#]+)", url or "")
    return m.group(1) if m else ""


# --- Black Friday 2026 -------------------------------------------------------
# Del 25/11 12:00 al 29/11 23:59, hora de Buenos Aires. Mismas fechas que el
# snippet 36 del sitio. Pasada la ventana, esto se apaga solo y cada conjunto
# vuelve a su marco de siempre: las fotos viejas siguen en img/, asi que no hay
# que volver a hornear nada.
BF_INICIO = datetime.datetime(2026, 11, 25, 12, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=-3)))
BF_FIN    = datetime.datetime(2026, 11, 30, 23, 59, 59, tzinfo=datetime.timezone(datetime.timedelta(hours=-3)))


def bf_vigente():
    return BF_INICIO <= datetime.datetime.now(datetime.timezone.utc) <= BF_FIN


# Sello de descuento. Sale de la Store API (precio regular vs precio actual), asi
# que si la tienda cambia la oferta el sello cambia solo en la corrida siguiente:
# el porcentaje es parte del nombre del archivo.
DESCUENTO_MIN = 5            # por debajo de esto no se muestra
BRONCE, CREMA = (143, 103, 57), (251, 248, 244)
FUENTE = os.path.join(DIR, "InstrumentSans.ttf")


def sello(img, pct, esc=3):
    """Pildora "-20% OFF" arriba a la izquierda, espejando "Tienda oficial".

    Se dibuja a 3x y se reduce: PIL no suaviza bordes de formas."""
    f = ImageFont.truetype(FUENTE, 40 * esc)
    f.set_variation_by_axes([100, 700])
    texto = f"-{pct}% OFF"
    x0, y0, x1, y1 = f.getbbox(texto)
    pad_x, pad_y = 26 * esc, 14 * esc
    w, h = (x1 - x0) + 2 * pad_x, (y1 - y0) + 2 * pad_y
    capa = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(capa)
    d.rounded_rectangle((0, 0, w - 1, h - 1), radius=h // 2, fill=BRONCE + (255,))
    d.text((pad_x - x0, pad_y - y0), texto, font=f, fill=CREMA + (255,))
    capa = capa.resize((w // esc, h // esc), Image.LANCZOS)
    out = img.convert("RGBA")
    out.alpha_composite(capa, (32, 176))
    return out.convert("RGB")


def bajar(url, binario=False):
    ultimo = None
    for intento in range(REINTENTOS):
        try:
            d = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=90).read()
            if binario:
                return d
            # La tienda a veces contesta 200 con HTML (mantenimiento, WAF). Eso
            # no es un caso de error: hay que reintentar, no abortar la corrida.
            return json.loads(d)
        except json.JSONDecodeError:
            # SiteGround mete un captcha (/.well-known/sgcaptcha/) cuando el
            # runner de GitHub le pega seguido. Es temporal: con esperar mas
            # vuelve solo, asi que no hay que abortar la corrida.
            captcha = b"sgcaptcha" in d
            ultimo = RuntimeError(
                ("captcha de SiteGround" if captcha else "respuesta que no es JSON")
                + f": {d[:100]!r}")
            if captcha:
                time.sleep(20 + random.uniform(0, 10))
        except urllib.error.HTTPError as e:
            ultimo = e
            if e.code == 404:
                raise
        except Exception as e:
            ultimo = e
        time.sleep((2 ** intento) + random.uniform(0, 1))
    raise ultimo


def mapa_categorias():
    """id de producto -> [(slug, nombre)], leido por categoria y no por producto.

    El campo `categories` que la Store API devuelve DENTRO de cada producto no es
    confiable: las 8 bachas lo traen vacio aunque esten en la categoria. Filtrar
    por `?category=<slug>` si las devuelve, y el total coincide con el contador
    del termino en las 9 categorias. Verificado el 25/09/2026.

    Importa mas alla de la etiqueta: de estos slugs salen tambien el conjunto, el
    marco y la exclusion de revestimiento. Con el campo del producto, una bacha
    de revestimiento se habria colado sin que nadie lo viera.
    """
    cats = [c for c in bajar(API + "/categories?per_page=100")
            if c["slug"] != "todos-los-productos"]
    m = {}
    for c in cats:
        for prod in bajar(f"{API}?category={c['slug']}&per_page=100"):
            m.setdefault(prod["id"], []).append((c["slug"], c["name"]))
    print(f"categorias: {len(cats)} | productos categorizados: {len(m)}")
    return m


def todos(extra=""):
    """Pagina hasta que una pagina venga con menos de 100."""
    items, pagina = [], 1
    while True:
        lote = bajar(f"{API}?per_page=100&page={pagina}{extra}")
        items += lote
        if len(lote) < 100:
            return items
        pagina += 1


def limpiar(t, limite):
    t = " ".join(re.sub(r"<[^>]+>", " ", html.unescape(t or "")).split())
    return t[: limite - 1] + "…" if len(t) > limite else t


def slug(url, marco, pct=0):
    clave = f"{url}|{marco}" + (f"|{pct}" if pct else "")
    return hashlib.sha1(clave.encode()).hexdigest()[:16]


def hornear_uno(trabajo, marcos):
    url, marco, pct = trabajo
    destino = os.path.join(IMGS, slug(url, marco, pct) + ".jpg")
    if os.path.exists(destino):
        return "ya estaba"
    try:
        foto = Image.open(io.BytesIO(bajar(url, binario=True)))
        # Sin marco la foto se copia al lienzo tal cual: mismo tamano que el
        # resto del catalogo, y servida desde el mismo lugar.
        img = (hornear(foto, marcos[marco]) if marco
               else extender(cubrir(foto.convert("RGB")), LIENZO, LIENZO))
        if pct:
            img = sello(img, pct)
        img.save(destino, quality=92, subsampling=0, optimize=True)
        return "generada"
    except Exception as e:
        print("  ERROR", type(e).__name__, url)
        return "error"


def main():
    os.makedirs(IMGS, exist_ok=True)
    marcos = {k: Image.open(os.path.join(DIR, v)).convert("RGBA") for k, v in MARCOS.items()}
    bf = bf_vigente()
    print("Black Friday:", "VIGENTE — marco unico para todo el catalogo" if bf
          else f"fuera de ventana ({BF_INICIO:%d/%m %H:%M} a {BF_FIN:%d/%m %H:%M})")
    nav = nav_vigente()
    print("Navidad:", f"VIGENTE — marco por producto sobre {len(PCT_POR_SLUG)} slugs" if nav
          else f"fuera de ventana ({NAV_INICIO:%d/%m %H:%M} a {NAV_FIN:%d/%m %H:%M})")
    if nav and bf:
        sys.exit("ERROR: Black Friday y Navidad vigentes a la vez — revisar las ventanas.")

    cats_por_id = mapa_categorias()
    padres = {p["id"]: p for p in todos()}
    variaciones = todos("&type=variation")
    print(f"productos: {len(padres)} | variaciones: {len(variaciones)}")
    if not padres or not variaciones:
        # Sin esto, un error transitorio de la tienda vacia el feed y Meta lo
        # levanta vacio a la hora siguiente.
        sys.exit("ERROR: la tienda no devolvio productos — no se toca el feed.")

    # Los simples (los combos de campania) no aparecen en type=variation: se
    # recorren aparte, y cada uno es su propia "variacion".
    simples = [p for p in padres.values() if p.get("type") == "simple"]
    print(f"simples: {len(simples)}")

    filas, excluidas = [], 0
    for v in variaciones + simples:
        p = v if v.get("type") == "simple" else padres.get(v["parent"])
        if not p:
            continue
        propias = cats_por_id.get(p["id"], [])
        slugs = [c for c, _ in propias]
        tags  = {t["name"].upper() for t in p.get("tags", [])}
        if EXCLUIR_CATEGORIAS & set(slugs) or EXCLUIR_NOMBRE.search(html.unescape(p["name"])):
            excluidas += 1
            continue
        conjunto = next((c for s, c in CONJUNTO_POR_SLUG.items() if s in slugs), "resto")
        # El guardia vale solo para "resto": es el unico marco que promete envio
        # gratis, y no puede mentir. El de exterior promete plazo, no precio.
        # En Black Friday el marco es uno solo para todo el catalogo y SI promete
        # envio gratis, asi que el guardia pasa a valer para los tres conjuntos.
        # Hoy eso deja afuera los dos juegos de comedor de exterior que no tienen
        # la etiqueta; los nueve inodoros la tienen todos.
        exige_envio = conjunto == "resto" or (bf and conjunto in ("inodoros", "exterior"))
        if exige_envio and "ENVÍO GRATIS" not in tags:
            print(f"  OJO: sin etiqueta ENVIO GRATIS, queda afuera — {p['id']} {p['name'][:60]}")
            excluidas += 1
            continue
        # En Black Friday los tres conjuntos comparten marco. "diamadre" sigue sin
        # marco: ahi el arte lo dibuja la plantilla de imagen de Meta.
        # Navidad pisa al marco de siempre SOLO en los productos de la lista, y
        # con el porcentaje de cada uno. Fuera de la lista no se toca nada.
        pct_nav = PCT_POR_SLUG.get(slug_de(p.get("permalink", ""))) if nav else None
        if pct_nav:
            marco = f"nav{pct_nav}e"
        else:
            marco = "bf30" if (bf and conjunto != "diamadre") else MARCO_POR_CONJUNTO[conjunto]

        # La categoria va etiquetada en todas las filas aunque hoy nadie la use:
        # abrir una linea en el futuro tiene que ser crear un conjunto, no volver
        # a tocar el feed y esperar una hora.
        categoria = slugs[0] if slugs else ""
        if not categoria:
            print(f"  SIN CATEGORIA en la tienda, queda sin etiquetar — {p['id']} {p['name'][:60]}")
            categoria = "sin-categoria"

        foto = (v.get("images") or p.get("images") or [{}])[0].get("src")
        if not foto:
            continue

        prod_combo, regalo_combo = COMBOS.get(p["id"], ("", ""))
        if conjunto == "diamadre" and not prod_combo:
            print(f"  OJO: combo sin titular en COMBOS, queda afuera — {p['id']} {p['name'][:60]}")
            excluidas += 1
            continue

        pr = v["prices"]
        esc = 10 ** pr.get("currency_minor_unit", 0)
        regular = int(pr["regular_price"] or pr["price"]) / esc
        actual  = int(pr["price"]) / esc

        cats = [n for _, n in propias]
        marca = next((t["name"] for a in p.get("attributes", []) if a.get("taxonomy") == "pa_marca"
                      for t in a["terms"]), "Euromaglia")
        nombre = html.unescape(p["name"])
        detalle = (v.get("variation") or "").split(":", 1)[-1].strip()
        if detalle and len(p.get("variations", [])) > 1:
            nombre = f"{nombre} – {detalle}"
        link = v["permalink"]
        link += ("&" if "?" in link else "?") + UTM

        filas.append({
            "id": str(v["id"]),
            "item_group_id": str(p["id"]),
            "title": limpiar(nombre, 200),
            "description": limpiar(p.get("short_description") or p.get("description") or nombre, 5000),
            "availability": "in stock" if v.get("is_in_stock") else "out of stock",
            "condition": "new",
            "price": f"{regular:.2f} ARS",
            "sale_price": f"{actual:.2f} ARS" if actual < regular else "",
            "link": link,
            "image_link": "",
            "brand": marca,
            "product_type": "Home > " + (cats[0] if cats else "Todos los productos"),
            "custom_label_0": conjunto,
            "custom_label_1": (f"$ {actual:,.0f}".replace(",", ".")
                               if conjunto == "diamadre" else categoria),
            # En diamadre no hay marco: estos campos los lee la plantilla.
            "custom_label_2": prod_combo or marco,
            "custom_label_3": regalo_combo,
            "custom_label_4": (f"Ahorr\u00e1s $ {regular - actual:,.0f}".replace(",", ".")
                               if conjunto == "diamadre" and actual < regular else ""),
            "_foto": foto,
            "_marco": marco,
            # En diamadre el ahorro lo escribe la plantilla: horneale ademas el
            # sello seria decir dos veces lo mismo, y con dos tipografias.
            # En BF el marco ya dice "25% OFF transferencia". El sello mide otra
            # cosa (lista contra precio actual), y dos porcentajes distintos en la
            # misma foto se leen como un error.
            # En Navidad el marco ya dice "30% OFF por transferencia" con el
            # numero de ESE producto. El sello mide otra cosa (precio de lista
            # contra precio actual de la tienda) y los dos numeros casi nunca
            # coinciden: dos porcentajes distintos en la misma foto se leen
            # como un error.
            "_pct": 0 if (conjunto == "diamadre" or bf or pct_nav) else
                    ((lambda d: d if d >= DESCUENTO_MIN else 0)(round((1 - actual / regular) * 100))
                     if regular else 0),
        })

    trabajos = sorted({(f["_foto"], f["_marco"], f["_pct"]) for f in filas})
    res = list(ThreadPoolExecutor(HILOS).map(lambda t: hornear_uno(t, marcos), trabajos))
    print(f"fotos: {len(trabajos)} | generadas: {res.count('generada')} | "
          f"ya estaban: {res.count('ya estaba')} | errores: {res.count('error')}")

    sin_marco = 0
    for f in filas:
        foto, marco, pct = f.pop("_foto"), f.pop("_marco"), f.pop("_pct")
        archivo = slug(foto, marco, pct) + ".jpg"
        if os.path.exists(os.path.join(IMGS, archivo)):
            f["image_link"] = BASE_IMG + archivo
        else:
            f["image_link"] = foto          # mejor sin marco que roto
            sin_marco += 1

    # Las fotos que ya no usa ningun producto se borran: el repo no crece solo.
    usadas = {os.path.basename(f["image_link"]) for f in filas
              if f["image_link"].startswith(BASE_IMG)}
    for a in os.listdir(IMGS):
        if a.endswith(".jpg") and a not in usadas:
            os.remove(os.path.join(IMGS, a))

    filas.sort(key=lambda f: (f["custom_label_0"], f["title"]))
    with open(os.path.join(DIR, "feed_brandeado.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(filas[0].keys()))
        w.writeheader()
        w.writerows(filas)

    from collections import Counter
    print(f"-> feed_brandeado.csv: {len(filas)} variaciones | "
          f"{sum(f['availability'] == 'out of stock' for f in filas)} sin stock | {sin_marco} sin marco | {excluidas} excluidas")
    print("   conjuntos:", dict(Counter(f["custom_label_0"] for f in filas)),
          "| marcos:", dict(Counter(f["custom_label_2"] for f in filas)))
    print("   categorias:", dict(Counter(f["custom_label_1"] for f in filas)))


if __name__ == "__main__":
    main()
