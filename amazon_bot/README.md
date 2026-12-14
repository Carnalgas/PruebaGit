# Bot de compras automáticas en Amazon

Compra los productos que indiques cuando estén en stock y por debajo del precio máximo.

## Instalación
```bash
cd amazon_bot
pip install -r requirements.txt
playwright install chromium
cp products.example.json products.json   # edítalo con tus productos
```

## Uso
```bash
python bot.py                     # simulación (NO compra): llega hasta "Realizar pedido"
python bot.py --live              # compra de verdad
python bot.py --live --watch 300  # vigila cada 5 min y compra al cumplirse las condiciones
python bot.py --live --watch 0    # revisión continua, sin espera entre rondas
python bot.py --verbose           # muestra cada oferta de 'opciones de compra' y por qué se acepta/rechaza
```

### Velocidad y captchas
- `--watch` espera exactamente los segundos indicados (sin mínimo; `0` = sin espera).
  Intervalos muy cortos hacen que Amazon muestre captchas con más frecuencia.
- Si aparece un captcha, el bot suena un aviso y espera a que lo
  resuelvas (hasta 5 min).
- El idioma del navegador se ajusta al dominio (`es-MX` para amazon.com.mx).

La primera vez se abre un navegador: inicia sesión tú mismo (2FA incluido). La sesión
se guarda en `.browser_profile/` (ignorado por git); el bot **nunca ve ni guarda tu contraseña**.

## Modo carrito (predeterminado)
Agrega tú los productos a tu carrito de Amazon o a "Guardado para más tarde" y ponlos en
`products.json` con su `asin` y `max_price`. El bot recarga el carrito, revisa ambas
secciones y, cuando alguno llega a su precio:
1. Si estaba en "Guardado para más tarde", lo mueve al carrito y vuelve a verificar el precio.
   Después saca del pedido los demás artículos sin borrarlos (desmarca su casilla o los
   "guarda para más tarde").
2. Pasa al pago, verifica el total y compra solo los que llegaron al precio.
3. Deja el carrito como estaba (vuelve a marcar / "mueve al carrito" lo que separó y, si no
   compró, regresa a "Guardado para más tarde" lo que había movido).

```bash
python bot.py                         # simulación: recarga hasta que algo llegue al precio y se detiene en "Realizar pedido"
python bot.py --live                  # recarga continua hasta comprar (--watch SEG para esperar entre recargas, --once para una sola revisión)
python bot.py --por-producto --live   # modo anterior: abre la página de cada producto
```
Si no logra separar algún artículo, no compra (para no llevarse algo que no querías).
Si un producto llega a su precio pero la compra no se completa (falla el pago, el total
supera el límite, etc.), el bot deja de vigilar ese producto 10 minutos y sigue con los
demás. `--pausa MIN` cambia la duración (`--pausa 0` la desactiva).
En pantalla solo se imprime una línea cuando cambia algo (`--verbose` para ver cada recarga).

## products.json
| campo | descripción |
|---|---|
| `domain` | tienda (`www.amazon.es`, `www.amazon.com`, ...) |
| `url` o `asin` | producto |
| `max_price` | precio máximo por unidad; también se verifica el total del pedido |
| `quantity` | unidades (por defecto 1) |
| `allow_used` | `true` para aceptar ofertas usadas/reacondicionadas en "Ver todas las opciones de compra" (por defecto `false`) |
| `seller` | texto que debe contener el vendedor, p. ej. `"Amazon"` (opcional) |
| `max_extra` | margen extra permitido para envío en el total (por defecto 0) |

Si el producto no tiene botón de compra, o el precio principal supera `max_price`, el bot abre
"Ver todas las opciones de compra" y elige la oferta más barata (precio + envío) que cumpla las
condiciones. Por esa vía solo se admite `quantity` 1.

## Seguridad
- Por defecto es simulación; `--live` es explícito.
- Cada producto se compra una sola vez (`.purchased.json`).
- Usa tu dirección y método de pago predeterminados de Amazon: revísalos antes.
- Prueba primero sin `--live`. Los selectores HTML de Amazon cambian; si algo falla, el bot
  omite la compra en lugar de arriesgarse.
- Aviso: las condiciones de uso de Amazon restringen la automatización; úsalo bajo tu
  responsabilidad y con frecuencias razonables. Amazon puede mostrar captchas.
