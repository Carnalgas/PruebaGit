#!/usr/bin/env python3
"""Bot de compra automática en Amazon (Playwright).

Compra los productos de products.json cuando están disponibles y su precio
es <= max_price. Por defecto NO compra (modo simulación); hay que pasar --live.
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import Error as PWError, Page, TimeoutError as PWTimeout, sync_playwright

HERE = Path(__file__).parent
PROFILE_DIR = HERE / ".browser_profile"   # sesión de Amazon persistente (no se commitea)
STATE_FILE = HERE / ".purchased.json"     # evita comprar dos veces lo mismo


def parse_price(text: str):
    """'1.234,56 €' / '$1,234.56' -> 1234.56"""
    m = re.search(r"\d[\d.,\s]*", text or "")
    if not m:
        return None
    s = m.group(0).strip().replace(" ", "")
    if "," in s and "." in s:
        dec = "," if s.rfind(",") > s.rfind(".") else "."
    elif "," in s:
        dec = "," if len(s.split(",")[-1]) <= 2 else ""
    elif "." in s:
        dec = "." if len(s.split(".")[-1]) <= 2 else ""
    else:
        dec = ""
    if dec:
        ent, frac = s.rsplit(dec, 1)
        ent = re.sub(r"[.,]", "", ent)
        return float(f"{ent}.{frac}")
    return float(re.sub(r"[.,]", "", s))


def load_state():
    return json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2))


def product_url(p, domain):
    return p.get("url") or f"https://{domain}/dp/{p['asin']}"


def product_key(p):
    return p.get("asin") or p["url"]


def first_text(page: Page, selectors):
    for sel in selectors:
        loc = page.locator(sel).first
        if loc.count():
            t = loc.inner_text().strip() if "offscreen" not in sel else loc.text_content().strip()
            if t:
                return t
    return None


def current_price(page: Page):
    t = first_text(page, [
        "#corePrice_feature_div .a-price .a-offscreen",
        "#corePriceDisplay_desktop_feature_div .a-price .a-offscreen",
        "#price_inside_buybox",
        "#priceblock_ourprice",
        "#priceblock_dealprice",
        ".a-price .a-offscreen",
    ])
    return parse_price(t) if t else None


def is_logged_in(page: Page) -> bool:
    return page.locator("#nav-link-accountList-nav-line-1, #nav-link-accountList").count() > 0 and \
        "Sign in" not in (page.locator("#nav-link-accountList-nav-line-1").first.text_content() or "") and \
        "identifícate" not in (page.locator("#nav-link-accountList-nav-line-1").first.text_content() or "").lower()


def safe_goto(page: Page, url: str, tries: int = 3):
    """page.goto tolerante a las redirecciones de Amazon (navegación interrumpida / ERR_ABORTED)."""
    for _ in range(tries):
        try:
            page.goto(url, wait_until="domcontentloaded")
            return
        except PWError as e:
            msg = str(e)
            if "interrupted by another navigation" not in msg and "ERR_ABORTED" not in msg:
                raise
            try:
                page.wait_for_load_state("domcontentloaded", timeout=15000)
            except (PWError, PWTimeout):
                pass
            time.sleep(2)
    page.goto(url, wait_until="domcontentloaded")


def logged_in_now(page: Page) -> bool:
    try:
        url = page.url
        return "/ap/" not in url and "/ax/" not in url and is_logged_in(page)
    except PWError:
        return False  # la página está a mitad de una navegación


def ensure_login(page: Page, domain: str, wait_seconds: int = 300):
    safe_goto(page, f"https://{domain}/")
    if logged_in_now(page):
        return
    print("\n>>> Inicia sesión en Amazon en la ventana del navegador (incluye 2FA/captcha).")
    print(f">>> No toques la consola: el bot sigue solo al detectar la sesión (espera hasta {wait_seconds // 60} min).")
    try:
        page.locator("#nav-link-accountList").first.click(timeout=10000)
    except (PWError, PWTimeout):
        pass  # pulsa tú "Hola, identifícate" en la ventana
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        time.sleep(2)
        if logged_in_now(page):
            print("Sesión detectada.")
            return
    sys.exit("No se detectó sesión iniciada a tiempo. Vuelve a ejecutar el bot.")


def product_asin(p: dict):
    if p.get("asin"):
        return p["asin"]
    m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", p.get("url", ""))
    return m.group(1) if m else None


LAST_AOD_ERROR = ""


def _wait_offers_loaded(page: Page, offers_sel: str):
    # La oferta fijada (la del precio principal) aparece primero; la lista llega después.
    try:
        page.wait_for_selector("#aod-offer-list #aod-offer", timeout=5000)
    except PWTimeout:
        pass  # puede que solo exista la oferta fijada
    # Esperar a que el número de ofertas deje de cambiar.
    prev, stable = -1, 0
    for _ in range(12):
        n = page.locator(offers_sel).count()
        stable = stable + 1 if n == prev else 0
        if stable >= 2:
            break
        prev = n
        page.wait_for_timeout(400)


def open_all_offers(page: Page, p: dict, domain: str) -> bool:
    """Abre el panel 'Ver todas las opciones de compra'. True si se ve al menos una oferta.
    Prueba: 1) clic en el enlace visible, 2) abrir la página con ?aod=1."""
    global LAST_AOD_ERROR
    offers_sel = "#aod-pinned-offer, #aod-offer-list #aod-offer"
    tried = []

    # 1) Clic en el enlace, si hay uno visible.
    links = page.locator("#buybox-see-all-buying-choices a, a#aod-ingress-link, #aod-ingress-link a, "
                         "#aod-ingress-link, a[href*='aod=1'], a[href*='/gp/offer-listing/']")
    clicked = False
    for i in range(min(links.count(), 6)):
        lk = links.nth(i)
        try:
            if not lk.is_visible():
                continue
            lk.scroll_into_view_if_needed(timeout=3000)
            lk.click(timeout=5000)
            clicked = True
            page.wait_for_selector(offers_sel, timeout=8000)
            _wait_offers_loaded(page, offers_sel)
            return True
        except (PWError, PWTimeout) as e:
            tried.append(f"clic en enlace {i}: {str(e).splitlines()[0][:80]}")
            if clicked:
                break  # se hizo clic pero el panel no apareció: pasar al plan B
    if not clicked:
        tried.append("no hay enlace 'Ver todas las opciones de compra' visible")

    # 2) Abrir la página del producto con el panel ya desplegado.
    asin = product_asin(p)
    if not asin:
        LAST_AOD_ERROR = "; ".join(tried + ["no conozco el ASIN para abrir ?aod=1"])
        return False
    try:
        safe_goto(page, f"https://{domain}/dp/{asin}?aod=1")
        page.wait_for_selector(offers_sel, timeout=12000)
        _wait_offers_loaded(page, offers_sel)
        return True
    except (PWError, PWTimeout) as e:
        tried.append(f"?aod=1: {str(e).splitlines()[0][:80]}")
    LAST_AOD_ERROR = "; ".join(tried)
    return False


VERBOSE = False

OFFER_PRICE_SELECTORS = (
    "[id^='aod-price-'] .a-price .a-offscreen",
    "[id^='aod-price-'] .aok-offscreen",
    "#aod-offer-price .a-price .a-offscreen",
    "#aod-offer-price .aok-offscreen",
    ".a-price .a-offscreen",
    ".aok-offscreen",
)


def offer_price(o):
    """Precio de una oferta del panel. Amazon lo pone en distintos elementos."""
    for sel in OFFER_PRICE_SELECTORS:
        loc = o.locator(sel)
        for i in range(min(loc.count(), 3)):
            t = (loc.nth(i).text_content() or "").strip()
            if re.search(r"\d", t):
                return parse_price(t), t
    whole = o.locator(".a-price-whole").first
    if whole.count():
        w = re.sub(r"\D", "", whole.text_content() or "")
        frac_el = o.locator(".a-price-fraction").first
        f = re.sub(r"\D", "", frac_el.text_content() or "") if frac_el.count() else ""
        if w:
            return float(f"{w}.{f or '0'}"), f"{w}.{f}"
    return None, ""


def best_offer(page: Page, p: dict):
    """Busca en el panel de ofertas la más barata que cumpla las condiciones.
    Devuelve (botón, precio, envío, vendedor) o None."""
    allow_used = p.get("allow_used", False)
    seller_filter = (p.get("seller") or "").lower()
    limit = p["max_price"] + p.get("max_extra", 0)
    best = None
    report = []
    offers = page.locator("#aod-pinned-offer, #aod-offer-list #aod-offer")
    for i in range(offers.count()):
        o = offers.nth(i)
        try:
            price, raw = offer_price(o)
            heading = (o.locator("#aod-offer-heading").first.text_content() or "").strip() \
                if o.locator("#aod-offer-heading").count() else ""
            heading = re.sub(r"\s+", " ", heading)
            seller_el = o.locator("#aod-offer-soldBy a, #aod-offer-soldBy .a-col-right").first
            seller = re.sub(r"\s+", " ", (seller_el.text_content() or "").strip()) if seller_el.count() else "?"
            ship = 0.0
            ship_el = o.locator("[data-csa-c-delivery-price]").first
            if ship_el.count():
                ship_txt = ship_el.get_attribute("data-csa-c-delivery-price") or ""
                if not re.search(r"gratis|free", ship_txt, re.I):
                    ship = parse_price(ship_txt) or 0.0
            add = o.locator("input[name='submit.addToCart']")

            if price is None:
                why = "no se pudo leer el precio"
            elif not allow_used and re.search(r"usado|used|reacondicionado|renewed", heading, re.I):
                why = f"es {heading or 'usado'} (allow_used=false)"
            elif seller_filter and seller_filter not in seller.lower():
                why = f"vendedor no contiene '{p['seller']}'"
            elif price > p["max_price"]:
                why = f"precio > máximo {p['max_price']:.2f}"
            elif price + ship > limit:
                why = f"precio + envío {price + ship:.2f} > límite {limit:.2f}"
            elif not add.count():
                why = "CUMPLE pero no se encontró su botón 'Agregar al carrito'"
            else:
                why = "CUMPLE"
                if best is None or price + ship < best[1] + best[2]:
                    best = (add.first, price, ship, seller)
            report.append(f"    {'✓' if why == 'CUMPLE' else '✗'} {raw or '¿sin precio?'} "
                          f"+ envío {ship:.2f} | {heading or '-'} | {seller} → {why}")
        except PWError as e:
            report.append(f"    ✗ oferta {i}: error leyendo ({str(e).splitlines()[0]})")
    if VERBOSE:
        print(f"  Panel de ofertas: {offers.count()} ofertas")
        print("\n".join(report))
    return best


def has_captcha(page: Page) -> bool:
    try:
        return page.locator("form[action*='validateCaptcha']").count() > 0
    except PWError:
        return False


def wait_captcha_solved(page: Page, headless: bool, wait_seconds: int = 300) -> bool:
    """Espera a que resuelvas el captcha en la ventana del navegador."""
    if headless:
        return False
    print("\a>>> Amazon pidió un captcha: resuélvelo en la ventana del navegador.")
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        time.sleep(2)
        if not has_captcha(page):
            print("Captcha resuelto, continúo.")
            return True
    return False


def cart_count(page: Page):
    try:
        t = page.locator("#nav-cart-count").first.text_content(timeout=1000)
        return int(re.sub(r"\D", "", t or "") or 0)
    except (PWError, PWTimeout, ValueError):
        return None


def dismiss_protection_offer(page: Page):
    """Cierra la ventana 'Agregar plan de protección' que Amazon muestra al agregar al carrito."""
    for sel in ("#attachSiNoCoverage input", "#attachSiNoCoverage",
                "input[aria-labelledby='attachSiNoCoverage-announce']",
                "#siNoCoverage-announce", "button:has-text('No, gracias')",
                "span.a-button:has-text('No, gracias') input"):
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                loc.click(timeout=2000)
                return
        except (PWError, PWTimeout):
            continue


def wait_added_to_cart(page: Page, before, seconds: float = 8) -> bool:
    """Espera a que suba el contador del carrito (o a la confirmación 'Agregado')."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        page.wait_for_timeout(400)
        dismiss_protection_offer(page)
        now = cart_count(page)
        if before is not None and now is not None and now > before:
            return True
        try:
            if page.locator("#NATC_SMART_WAGON_CONF_MSG_SUCCESS, #sw-atc-confirmation, "
                            "#attach-added-to-cart-message, #aod-offer-added-to-cart").count():
                return True
        except PWError:
            pass
    return False


CHECKOUT_SELECTORS = (
    "input[name='proceedToRetailCheckout']",
    "#sc-buy-box-ptc-button input",
    "#sc-buy-box-ptc-button button",
    "[data-feature-id='proceed-to-checkout-action'] input",
    "#sc-buy-box-ptc-button",
)


def go_to_checkout(page: Page, domain: str) -> str:
    """Del carrito a la pantalla de pago. Devuelve '' si lo logró o el motivo si no."""
    safe_goto(page, f"https://{domain}/gp/cart/view.html")
    try:
        page.wait_for_selector(", ".join(CHECKOUT_SELECTORS) + ", #sc-active-cart, .sc-your-amazon-cart-is-empty",
                               timeout=10000)
    except PWTimeout:
        pass
    if page.locator(".sc-your-amazon-cart-is-empty, #sc-empty-cart").count():
        return "el carrito está vacío (el producto no se agregó)"
    for sel in CHECKOUT_SELECTORS:
        loc = page.locator(sel).first
        try:
            if loc.count() and loc.is_visible():
                loc.click(timeout=5000)
                return ""
        except (PWError, PWTimeout):
            continue
    try:
        btn = page.get_by_role("button", name=re.compile(r"proceder al pago|proceed to checkout", re.I))
        if btn.count():
            btn.first.click(timeout=5000)
            return ""
    except (PWError, PWTimeout):
        pass
    # Último recurso: la dirección a la que lleva el botón "Proceder al pago".
    try:
        safe_goto(page, f"https://{domain}/gp/cart/desktop/go-to-checkout.html?proceedToCheckout=1")
        return ""
    except PWError as e:
        return f"no encontré 'Proceder al pago' en el carrito ({str(e).splitlines()[0][:60]})"


PLACE_ORDER = "input[name='placeYourOrder1'], #placeOrder, #submitOrderButtonId"


def finish_checkout(page: Page, limit: float, max_extra: float, live: bool, label: str) -> str:
    """Pantalla de revisión del pedido: verifica el total y, en modo real, confirma."""
    try:
        page.wait_for_selector(PLACE_ORDER, timeout=20000)
    except PWTimeout:
        return "skip:no se llegó a la pantalla final (¿dirección/pago pendiente o verificación?)"

    total_txt = first_text(page, [".grand-total-price", "#subtotals-marketplace-table .grand-total-price",
                                  "#bottomSubmitOrderButtonId-announce"])
    total = parse_price(total_txt) if total_txt else None
    if total is not None and total > limit * 1.0001 + max_extra:
        return f"skip:total pedido {total:.2f} > límite {limit + max_extra:.2f}"

    if not live:
        return f"dry-run:{label}, total {total}"

    page.locator(PLACE_ORDER).first.click()
    try:
        page.wait_for_url(re.compile(r"(thankyou|order-confirmation|/buy/thankyou)"), timeout=30000)
    except PWTimeout:
        return "skip:no se pudo confirmar el pedido; revisa tus pedidos en Amazon"
    return "bought"


def try_buy(page: Page, p: dict, domain: str, live: bool) -> str:
    """Devuelve: 'bought' | 'dry-run' | 'skip:<motivo>'."""
    name = p.get("name", product_key(p))
    safe_goto(page, product_url(p, domain))
    if has_captcha(page):
        return "captcha"

    qty = int(p.get("quantity", 1))
    price = current_price(page)
    buy_now = page.locator("#buy-now-button")
    add_cart = page.locator("#add-to-cart-button")
    has_buybox = bool(buy_now.count() or add_cart.count())
    source = "botón principal"

    if has_buybox and price is not None and price <= p["max_price"]:
        if qty > 1 and page.locator("#quantity").count():
            page.select_option("#quantity", str(qty))
        if buy_now.count():
            buy_now.first.click()
        else:
            before = cart_count(page)
            add_cart.first.click()
            wait_added_to_cart(page, before)
            err = go_to_checkout(page, domain)
            if err:
                return f"skip:{err}"
    else:
        # Sin botón de compra, o el precio principal es caro: revisar "Ver todas las opciones de compra".
        why = "sin botón de compra" if not has_buybox else \
            ("sin precio" if price is None else f"precio principal {price:.2f} > máximo {p['max_price']:.2f}")
        if not open_all_offers(page, p, domain):
            return f"skip:{why} y no se pudo abrir 'opciones de compra' ({LAST_AOD_ERROR})"
        offer = best_offer(page, p)
        if offer is None:
            return f"skip:{why} y ninguna oferta en 'opciones de compra' cumple las condiciones"
        if qty > 1:
            return "skip:hay oferta en 'opciones de compra' pero solo se admite quantity 1 por esa vía"
        button, price, ship, seller = offer
        source = f"opciones de compra (vendedor: {seller}, envío {ship:.2f})"
        before = cart_count(page)
        button.scroll_into_view_if_needed()
        button.click()
        if not wait_added_to_cart(page, before):
            print("  Aviso: no vi la confirmación de 'Agregado al carrito'; reviso el carrito.")
        err = go_to_checkout(page, domain)
        if err:
            return f"skip:{err}"

    return finish_checkout(page, p["max_price"] * qty, p.get("max_extra", 0), live,
                           f"{name} listo para comprar vía {source} (precio {price:.2f})")


# ---------------------------------------------------------------------------
# Modo carrito (--cart): vigila los productos que ya tienes en el carrito
# ---------------------------------------------------------------------------
CART_URL = "https://{domain}/gp/cart/view.html"
ACTIVE_ROOT, SAVED_ROOT = "#sc-active-cart", "#sc-saved-cart"


def _items_sel(root: str) -> str:
    return f"{root} div.sc-list-item[data-asin], {root} div[data-itemtype][data-asin]"


CART_ITEM_SEL = _items_sel(ACTIVE_ROOT)
SAVED_ITEM_SEL = _items_sel(SAVED_ROOT)
UNAVAILABLE_RE = re.compile(r"no disponible|agotado|no está disponible|currently unavailable|out of stock", re.I)


def read_cart(page: Page, saved: bool = False):
    """Lista los artículos del carrito (o de 'Guardado para más tarde' si saved=True)
    con su precio, cantidad y disponibilidad."""
    items, seen = [], set()
    loc = page.locator(SAVED_ITEM_SEL if saved else CART_ITEM_SEL)
    for i in range(loc.count()):
        el = loc.nth(i)
        try:
            asin = el.get_attribute("data-asin") or ""
            if not asin or asin in seen:
                continue
            seen.add(asin)
            price = None
            dp = el.get_attribute("data-price")
            if dp:
                try:
                    price = float(dp)
                except ValueError:
                    price = None
            if price is None:
                t = first_text_in(el, [".sc-product-price", ".sc-item-price-block .a-offscreen",
                                       ".a-price .a-offscreen", ".sc-price"])
                price = parse_price(t) if t else None
            qty = el.get_attribute("data-quantity")
            qty = int(qty) if qty and qty.isdigit() else 1
            text = el.inner_text()
            available = el.get_attribute("data-outofstock") != "1" and not UNAVAILABLE_RE.search(text)
            title = first_text_in(el, [".sc-product-title .a-truncate-full", ".sc-product-title",
                                       ".a-truncate-full"]) or asin
            items.append({"asin": asin, "price": price, "qty": qty, "available": available,
                          "title": re.sub(r"\s+", " ", title)[:60], "saved": saved})
        except PWError:
            continue
    return items


def first_text_in(el, selectors):
    for sel in selectors:
        loc = el.locator(sel).first
        if loc.count():
            t = (loc.text_content() or "").strip()
            if t:
                return t
    return None


def cart_item(page: Page, asin: str, saved: bool = False):
    root = "#sc-saved-cart" if saved else "#sc-active-cart"
    loc = page.locator(f"{root} div[data-asin='{asin}']")
    return loc.first if loc.count() else None


def _settle(page: Page):
    """Espera a que el carrito termine de actualizarse tras un clic."""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=10000)
    except (PWError, PWTimeout):
        pass
    page.wait_for_timeout(1200)


def load_all_saved(page: Page, max_clicks: int = 10):
    """'Guardado para más tarde' a veces muestra solo una parte: pulsa 'Ver más' hasta cargar todo."""
    for _ in range(max_clicks):
        more = page.locator(f"{SAVED_ROOT} .sc-list-item-more a, {SAVED_ROOT} a:has-text('Ver más'), "
                            f"{SAVED_ROOT} a:has-text('Mostrar más'), {SAVED_ROOT} input[value*='Ver más'], "
                            f"#sc-saved-cart-load-more, {SAVED_ROOT} a:has-text('See more')")
        try:
            if not more.count() or not more.first.is_visible():
                return
            more.first.click(timeout=3000)
            page.wait_for_timeout(1200)
        except (PWError, PWTimeout):
            return


def move_to_cart(page: Page, asin: str) -> bool:
    el = cart_item(page, asin, saved=True)
    if el is None:
        return False
    btn = el.locator("input[name^='submit.move-to-cart'], input[value*='Mover al carrito'], "
                     "input[value*='Move to cart'], [data-action='move-to-cart'] input").first
    try:
        if not btn.count():
            return False
        btn.click(timeout=5000)
        _settle(page)
    except (PWError, PWTimeout):
        return False
    return cart_item(page, asin) is not None


def save_for_later(page: Page, asin: str) -> bool:
    el = cart_item(page, asin)
    if el is None:
        return True   # ya no está en el carrito (p. ej. se compró)
    btn = el.locator("input[name^='submit.save-for-later'], input[value*='Guardar para más tarde'], "
                     "input[value*='Save for later'], [data-action='save-for-later'] input").first
    try:
        if not btn.count():
            return False
        btn.click(timeout=5000)
        _settle(page)
    except (PWError, PWTimeout):
        return False
    return cart_item(page, asin) is None


def exclude_from_order(page: Page, asin: str) -> str:
    """Saca un artículo del pedido sin borrarlo: desmarca su casilla o lo 'guarda para más tarde'.
    Devuelve 'checkbox', 'saved' o '' si no se pudo. Se busca por ASIN cada vez porque el
    carrito se vuelve a dibujar después de cada cambio."""
    el = cart_item(page, asin)
    if el is None:
        return ""
    box = el.locator("input[type='checkbox']").first
    try:
        if box.count():
            if box.is_checked():
                box.uncheck(force=True, timeout=5000)
                _settle(page)
            el = cart_item(page, asin)
            box = el.locator("input[type='checkbox']").first if el else None
            return "checkbox" if box is not None and box.count() and not box.is_checked() else ""
        btn = el.locator("input[name^='submit.save-for-later'], input[value*='Guardar para más tarde'], "
                         "input[value*='Save for later'], [data-action='save-for-later'] input").first
        if btn.count():
            btn.click(timeout=5000)
            _settle(page)
            return "saved" if cart_item(page, asin) is None else ""
    except (PWError, PWTimeout):
        pass
    return ""


def restore_cart(page: Page, domain: str, excluded):
    """Deja el carrito como estaba: vuelve a marcar casillas y regresa lo guardado para más tarde."""
    if not excluded:
        return
    try:
        safe_goto(page, CART_URL.format(domain=domain))
    except PWError:
        print("  Aviso: no pude volver al carrito para restaurarlo.")
        return
    failed = []
    for how, asin in excluded:
        try:
            if how == "checkbox":
                el = cart_item(page, asin)
                box = el.locator("input[type='checkbox']").first if el else None
                if box is not None and box.count() and not box.is_checked():
                    box.check(force=True, timeout=5000)
                    _settle(page)
            elif how == "moved":
                if not save_for_later(page, asin):
                    failed.append(asin)
            elif how == "saved":
                el = cart_item(page, asin, saved=True)
                btn = el.locator("input[name^='submit.move-to-cart'], input[value*='Mover al carrito'], "
                                 "input[value*='Move to cart']").first if el else None
                if btn is not None and btn.count():
                    btn.click(timeout=5000)
                    _settle(page)
                else:
                    failed.append(asin)
        except (PWError, PWTimeout):
            failed.append(asin)
    if failed:
        print(f"  Aviso: revisa tu carrito, no pude regresar: {', '.join(failed)}")


def cart_round(page: Page, domain: str, targets: dict, state: dict, live: bool,
               paused: dict = None, pause_seconds: int = 600):
    """Una revisión del carrito. Devuelve (resultado, resumen, asins_comprados).
    Si un producto llegó a su precio pero la compra no se completó, se pone en pausa
    `pause_seconds` segundos en `paused` (asin -> hora en que vuelve a vigilarse)."""
    if paused is None:
        paused = {}
    now = time.time()
    for a in [a for a, until in paused.items() if until <= now]:
        del paused[a]
    url = CART_URL.format(domain=domain)
    if page.url.split("?")[0].endswith("/gp/cart/view.html"):
        page.reload(wait_until="domcontentloaded")
    else:
        safe_goto(page, url)
    if has_captcha(page):
        return "captcha", "", []
    try:
        page.wait_for_selector(CART_ITEM_SEL + ", " + SAVED_ITEM_SEL + ", .sc-your-amazon-cart-is-empty",
                               timeout=10000)
    except PWTimeout:
        pass
    load_all_saved(page)

    active = read_cart(page)
    saved = read_cart(page, saved=True)
    status, ready = [], []
    for it in active + saved:
        p = targets.get(it["asin"])
        if p is None or product_key(p) in state:
            continue
        name = (p.get("name") or it["title"]) + (" [guardado]" if it["saved"] else "")
        if it["asin"] in paused:
            status.append(f"{name}: en pausa hasta {time.strftime('%H:%M', time.localtime(paused[it['asin']]))}")
        elif not it["available"]:
            status.append(f"{name}: no disponible")
        elif it["price"] is None:
            status.append(f"{name}: sin precio")
        elif it["price"] > p["max_price"]:
            status.append(f"{name}: {it['price']:.2f} > {p['max_price']:.2f}")
        else:
            status.append(f"{name}: {it['price']:.2f} ✓ PRECIO OBJETIVO")
            ready.append(it)
    found = {it["asin"] for it in active + saved}
    missing = [p.get("name") or a for a, p in targets.items()
               if product_key(p) not in state and a not in found]
    if missing:
        status.append("no están en el carrito ni en guardados: " + ", ".join(missing))
    summary = " | ".join(status) or "ningún producto configurado en el carrito ni en guardados"
    if not ready:
        return "wait", summary, []

    # Dejar en el pedido solo los productos que llegaron al precio.
    excluded = []
    ready_asins = {it["asin"] for it in ready}
    completed = False
    try:
        # 1) Pasar al carrito los que estaban en 'Guardado para más tarde'.
        for it in ready:
            if not it["saved"]:
                continue
            if not move_to_cart(page, it["asin"]):
                return f"skip:no pude mover '{it['title']}' de guardados al carrito", summary, []
            excluded.append(("moved", it["asin"]))
        if excluded:
            active = read_cart(page)
            moved_now = {it["asin"]: it for it in active}
            for it in ready:
                cur = moved_now.get(it["asin"])
                if cur is None:
                    return f"skip:'{it['title']}' no apareció en el carrito", summary, []
                p = targets[it["asin"]]
                if cur["price"] is not None and cur["price"] > p["max_price"]:
                    return (f"skip:al pasarlo al carrito el precio de '{it['title']}' es "
                            f"{cur['price']:.2f} > {p['max_price']:.2f}"), summary, []
                it["qty"] = cur["qty"]
        # 2) Sacar del pedido todo lo demás del carrito.
        for it in active:
            if it["asin"] in ready_asins:
                continue
            how = exclude_from_order(page, it["asin"])
            if not how:
                return f"skip:no pude separar '{it['title']}' del pedido; no compro para no llevármelo", summary, []
            excluded.append((how, it["asin"]))
        if excluded:
            page.reload(wait_until="domcontentloaded")

        err = go_to_checkout(page, domain)
        if err:
            return f"skip:{err}", summary, []
        limit = sum(targets[a["asin"]]["max_price"] * a["qty"] for a in ready)
        extra = sum(targets[a["asin"]].get("max_extra", 0) for a in ready)
        names = ", ".join(targets[a["asin"]].get("name") or a["title"] for a in ready)
        res = finish_checkout(page, limit, extra, live, f"carrito: {names}")
        completed = res == "bought" or res.startswith("dry-run")
        return res, summary, (list(ready_asins) if res == "bought" else [])
    finally:
        if not completed and pause_seconds > 0:
            until = time.time() + pause_seconds
            for a in ready_asins:
                paused[a] = until
            print(f"  Compra no completada: dejo de vigilar {', '.join(targets[a].get('name') or a for a in ready_asins)} "
                  f"hasta las {time.strftime('%H:%M', time.localtime(until))}.")
        restore_cart(page, domain, excluded)


RECYCLE_EVERY = 50   # rondas entre cambios de pestaña


class BrowserSession:
    """Navegador con sesión persistente que se recupera si la pestaña o Chromium se caen."""
    def __init__(self, pw, headless: bool, locale: str):
        self.pw, self.headless, self.locale = pw, headless, locale
        self.crashed = False
        self._launch()

    def _launch(self):
        self.ctx = self.pw.chromium.launch_persistent_context(
            str(PROFILE_DIR), headless=self.headless, locale=self.locale,
            viewport={"width": 1280, "height": 900})
        self._set_page(self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page())

    def _set_page(self, page: Page):
        self.page = page
        self.crashed = False
        page.on("crash", lambda _: setattr(self, "crashed", True))

    def is_broken(self, err: Exception) -> bool:
        msg = str(err).lower()
        return (self.crashed or self.page.is_closed()
                or any(k in msg for k in ("crash", "target closed", "has been closed",
                                          "browser has been closed", "connection closed")))

    def recover(self):
        """Pestaña nueva con la misma sesión; si el navegador entero se cayó, lo vuelve a abrir."""
        try:
            new = self.ctx.new_page()
        except PWError:
            try:
                self.ctx.close()
            except PWError:
                pass
            time.sleep(2)
            self._launch()
            return
        old = self.page
        self._set_page(new)
        try:
            old.close()
        except PWError:
            pass

    recycle = recover   # cambio preventivo de pestaña: mismo procedimiento

    def close(self):
        try:
            self.ctx.close()
        except PWError:
            pass


def run_cart_mode(br, domain: str, targets: dict, state: dict, args):
    """Recarga el carrito hasta que algún producto llegue a su precio y lo compra."""
    print("Modo carrito: vigilando tu carrito y 'Guardado para más tarde' "
          f"({len(targets)} productos configurados).")
    rounds = 0
    last_summary = None
    paused = {}
    pause_seconds = int(args.pausa * 60)
    while True:
        if all(product_key(p) in state for p in targets.values()):
            print("Todo comprado.")
            return
        rounds += 1
        if rounds % RECYCLE_EVERY == 0:
            br.recycle()
        t0 = time.time()
        res, summary, bought = "wait", "", []
        for intento in (1, 2):
            try:
                res, summary, bought = cart_round(br.page, domain, targets, state, args.live,
                                                  paused, pause_seconds)
                break
            except (PWError, PWTimeout) as e:
                msg = str(e).splitlines()[0][:100]
                if intento == 1 and br.is_broken(e):
                    print(f"  El navegador falló ({msg}); abro una pestaña nueva y reintento.")
                    br.recover()
                    continue
                res = f"skip:error inesperado ({msg})"
        if res == "captcha":
            if wait_captcha_solved(br.page, args.headless):
                continue
            res = "skip:captcha sin resolver"
        stamp = time.strftime('%H:%M:%S')
        if res == "wait":
            # No repetir la misma línea en cada recarga: solo cuando algo cambia (o con --verbose).
            if summary != last_summary or args.verbose:
                print(f"[{stamp}] {summary} ({time.time() - t0:.1f} s)")
            last_summary = summary
        else:
            print(f"[{stamp}] {summary}\n[{stamp}] → {res} ({time.time() - t0:.1f} s)")
            last_summary = None
        if res.startswith("dry-run"):
            print("Simulación completa: el bot llegó hasta 'Realizar pedido'. Usa --live para comprar.")
            return
        for asin in bought:
            state[product_key(targets[asin])] = time.strftime("%Y-%m-%d %H:%M:%S")
            save_state(state)
        if args.once:
            return
        if args.watch:
            time.sleep(args.watch)
        # sin --watch: recarga de inmediato hasta comprar


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=str(HERE / "products.json"))
    ap.add_argument("--live", action="store_true", help="COMPRAR de verdad (si no, simulación)")
    ap.add_argument("--watch", type=int, metavar="SEG", help="segundos entre recargas (modo carrito: 0 por defecto, recarga continua)")
    ap.add_argument("--headless", action="store_true", help="sin ventana (requiere sesión ya iniciada)")
    ap.add_argument("--cart", action="store_true",
                    help="(predeterminado) vigilar el CARRITO y 'Guardado para más tarde'")
    ap.add_argument("--pausa", type=float, default=10, metavar="MIN",
                    help="minutos sin vigilar un producto cuya compra no se completó (por defecto 10; 0 = sin pausa)")
    ap.add_argument("--once", action="store_true",
                    help="revisar una sola vez y salir (por defecto el modo carrito recarga hasta comprar)")
    ap.add_argument("--por-producto", dest="por_producto", action="store_true",
                    help="modo anterior: abrir la página de cada producto en lugar del carrito")
    ap.add_argument("--verbose", "-v", action="store_true",
                    help="mostrar cada oferta del panel 'opciones de compra' y por qué se acepta o rechaza")
    args = ap.parse_args()
    global VERBOSE
    VERBOSE = args.verbose

    cfg = json.loads(Path(args.config).read_text())
    domain = cfg.get("domain", "www.amazon.es")
    locale = "es-MX" if domain.endswith(".mx") else ("en-US" if domain.endswith(".com") else "es-ES")
    products = cfg["products"]
    for p in products:
        if "max_price" not in p or not (p.get("url") or p.get("asin")):
            sys.exit(f"Producto inválido (necesita url/asin y max_price): {p}")
    args.cart = not args.por_producto
    targets = {}
    if args.cart:
        for p in products:
            asin = product_asin(p)
            if not asin:
                sys.exit(f"En modo --cart cada producto necesita 'asin' (o una url con /dp/ASIN): {p}")
            targets[asin] = p

    state = load_state()
    if args.live:
        print("MODO REAL: se realizarán compras.")
    else:
        print("Modo simulación: no se comprará nada (usa --live).")

    with sync_playwright() as pw:
        br = BrowserSession(pw, args.headless, locale)
        ensure_login(br.page, domain)

        def attempt(p):
            """Intenta la compra; si la pestaña o el navegador se cayó, lo reabre y reintenta una vez."""
            for intento in (1, 2):
                try:
                    return try_buy(br.page, p, domain, args.live)
                except (PWError, PWTimeout) as e:
                    msg = str(e).splitlines()[0][:100]
                    if intento == 1 and br.is_broken(e):
                        print(f"  El navegador falló ({msg}); abro una pestaña nueva y reintento.")
                        br.recover()
                        continue
                    return f"skip:error inesperado ({msg})"

        if args.cart:
            run_cart_mode(br, domain, targets, state, args)
            br.close()
            return

        print("Modo por producto: abriendo la página de cada producto.")
        rounds = 0
        while True:
            pending = [p for p in products if product_key(p) not in state]
            if not pending:
                print("Todo comprado.")
                break
            rounds += 1
            if rounds % RECYCLE_EVERY == 0:
                br.recycle()       # pestaña nueva de vez en cuando para no acumular memoria
            for p in pending:
                t0 = time.time()
                res = attempt(p)
                if res == "captcha":
                    if wait_captcha_solved(br.page, args.headless):
                        res = attempt(p)
                    else:
                        res = "skip:captcha sin resolver"
                print(f"[{time.strftime('%H:%M:%S')}] {p.get('name', product_key(p))}: {res} "
                      f"({time.time() - t0:.1f} s)")
                if res == "bought":
                    state[product_key(p)] = time.strftime("%Y-%m-%d %H:%M:%S")
                    save_state(state)
            if args.watch is None:
                break
            if args.watch > 0:
                time.sleep(args.watch)
        br.close()


if __name__ == "__main__":
    main()
