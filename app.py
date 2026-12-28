"""Stock Helados — Flask monolítico, mobile-first, sin auth (sistema básico).

Reglas de negocio:
- Ventas, ingresos (costo promedio ponderado) y ajustes ocurren dentro de una
  transacción con SELECT ... FOR UPDATE sobre productos.
- Todos los SQL usan parámetros %s (nunca concatenación).
- Un producto tiene N sabores (tabla puente producto_sabores).
- La caja es un libro de movimientos: dinero disponible = SUM(monto).
  Las ventas suman, las reposiciones restan y los ajustes manuales permiten
  corregir sin tocar la lógica de negocio. El saldo se muestra en todos los
  headers vía before_request.
"""

import hashlib
import json
import os
import socket
import textwrap
from datetime import date as _date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path

from dotenv import load_dotenv
import psycopg2
from flask import (
    Flask,
    abort,
    flash,
    g,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas as pdf_canvas

import db

load_dotenv(Path(__file__).resolve().parent / ".env")

TWO_PLACES = Decimal("0.01")
VENTAS_LIST_LIMIT = 200

app = Flask(__name__)
# Clave de sesión solo para flash messages (no hay login). Env SECRET_KEY si querés
# stable entre deploys; fallback determinista por contenedor (estable entre workers).
app.secret_key = os.environ.get("SECRET_KEY") or hashlib.sha256(
    f"stock-helados::{socket.gethostname()}".encode()
).hexdigest()


# ---------------------------------------------------------------- utilidades

def money(value):
    """$ 1.234,56 (formato es-AR)."""
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        v = 0.0
    s = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"$ {s}"


app.jinja_env.filters["money"] = money


def combo_options(rows):
    """JSON [{id, nombre}] para hidratar los combos buscables del front."""
    return json.dumps(
        [{"id": r["id"], "nombre": r["nombre"]} for r in rows], ensure_ascii=False
    )


app.jinja_env.filters["combo_options"] = combo_options


def dec(raw, default=None):
    """Parsea decimal aceptando coma decimal (teclado argentino de celular)."""
    if raw is None:
        return default
    raw = str(raw).strip().replace(",", ".", 1)
    if raw == "":
        return default
    try:
        return Decimal(raw)
    except InvalidOperation:
        return default


def rnd(value):
    return Decimal(value).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def to_int(raw, default=None):
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def ids_list(raw_list):
    """getlist() -> ids válidos, dedupe preserving order."""
    out = []
    for crudo in raw_list:
        v = to_int(crudo)
        if v and v not in out:
            out.append(v)
    return out


def parse_date(raw):
    if not raw:
        return None
    try:
        y, m, d = (int(x) for x in raw.split("-")[:3])
        return _date(y, m, d)
    except (ValueError, TypeError):
        return None


def hasta_plus1(hasta):
    if not hasta:
        return None
    return hasta + timedelta(days=1)


def load_selects():
    return {
        "categorias": db.query("SELECT id, nombre FROM categorias ORDER BY nombre"),
        "marcas": db.query("SELECT id, nombre FROM marcas ORDER BY nombre"),
        "sabores": db.query("SELECT id, nombre FROM sabores ORDER BY nombre"),
    }


def resolve_or_create_catalog(cur, tabla, select_id, nombre_nuevo):
    """Devuelve el id del catálogo; si viene vacío el nombre nuevo, lo crea
    (alta rápida) con ON CONFLICT DO NOTHING."""
    pid = to_int(select_id)
    if pid:
        return pid
    nombre = (nombre_nuevo or "").strip()
    if not nombre:
        return None
    cur.execute(
        f"INSERT INTO {tabla} (nombre) VALUES (%s) ON CONFLICT (nombre) DO NOTHING",
        (nombre,),
    )
    cur.execute(f"SELECT id FROM {tabla} WHERE nombre = %s", (nombre,))
    return cur.fetchone()["id"]


def registrar_caja(cur, tipo, monto, referencia=None, observacion=None):
    """Anota un movimiento en la caja. El saldo siempre es SUM(monto)."""
    cur.execute(
        """INSERT INTO movimientos_caja (tipo, monto, referencia, observacion)
           VALUES (%s, %s, %s, %s)""",
        (tipo, rnd(monto), referencia, (observacion or "")[:200] or None),
    )


@app.before_request
def cargar_saldo_caja():
    """Dinero disponible en g para el header de todas las pantallas."""
    g.saldo_caja = Decimal("0")
    if request.endpoint == "static":
        return
    try:
        g.saldo_caja = db.query_one(
            "SELECT COALESCE(SUM(monto), 0) AS saldo FROM movimientos_caja"
        )["saldo"]
    except Exception:  # noqa: BLE001 — primer arranque: la tabla puede no existir aún
        g.saldo_caja = Decimal("0")


# -------------------------------------------------------------------- inicio

@app.route("/")
def index():
    return redirect(url_for("productos"))


# ----------------------------------------------------------------- productos

@app.route("/productos")
def productos():
    q = (request.args.get("q") or "").strip()
    todos = request.args.get("todos") == "1"
    stock = request.args.get("stock") or "todos"
    if stock not in ("todos", "disponible", "agotado", "bajo"):
        stock = "todos"
    f_categoria = to_int(request.args.get("categoria_id"))
    f_marca = to_int(request.args.get("marca_id"))
    f_sabor = ids_list(request.args.getlist("sabor_id"))

    base = """
        SELECT p.*,
               c.nombre AS categoria, m.nombre AS marca,
               COALESCE(string_agg(s.nombre, ', ' ORDER BY s.nombre), '') AS sabores,
               (p.umbral_minimo IS NOT NULL AND p.stock_actual <= p.umbral_minimo) AS bajo_stock
        FROM productos p
        LEFT JOIN categorias c ON c.id = p.categoria_id
        LEFT JOIN marcas m ON m.id = p.marca_id
        LEFT JOIN producto_sabores ps ON ps.producto_id = p.id
        LEFT JOIN sabores s ON s.id = ps.sabor_id
    """

    # Scope "total": búsqueda + activos/inactivos (sin los filtros de faceta)
    where_total = []
    params_total = []
    if not todos:
        where_total.append("p.activo = TRUE")
    if q:
        where_total.append("p.nombre ILIKE %s")
        params_total.append(f"%{q}%")

    where = list(where_total)
    params = list(params_total)
    if stock == "disponible":
        where.append("p.stock_actual > 0")
    elif stock == "agotado":
        where.append("p.stock_actual <= 0")
    elif stock == "bajo":
        where.append("p.umbral_minimo IS NOT NULL AND p.stock_actual <= p.umbral_minimo")
    if f_categoria:
        where.append("p.categoria_id = %s")
        params.append(f_categoria)
    if f_marca:
        where.append("p.marca_id = %s")
        params.append(f_marca)
    if f_sabor:
        # OR dentro de la faceta: alcanza con que tenga AL MENOS UNO de los sabores
        where.append(
            "EXISTS (SELECT 1 FROM producto_sabores psx"
            " WHERE psx.producto_id = p.id AND psx.sabor_id = ANY(%s))"
        )
        params.append(f_sabor)

    if where:
        base += " WHERE " + " AND ".join(where)
    base += " GROUP BY p.id, c.nombre, m.nombre"
    base += " ORDER BY p.activo DESC, bajo_stock DESC, LOWER(p.nombre)"
    rows = db.query(base, tuple(params))

    total = db.query_one(
        "SELECT COUNT(*) AS n FROM productos p"
        + (" WHERE " + " AND ".join(where_total) if where_total else "")
        + " ",
        tuple(params_total),
    )["n"]

    f = {
        "q": q,
        "todos": "1" if todos else "",
        "stock": stock,
        "categoria_id": f_categoria,
        "marca_id": f_marca,
        "sabor_id": f_sabor,
    }
    filtros_activos = sum(
        1 for activo in (stock != "todos", f_categoria, f_marca, f_sabor) if activo
    )
    return render_template(
        "productos.html",
        productos=rows, q=q, todos=todos,
        total=total, f=f, filtros_activos=filtros_activos,
        selects=load_selects(),
    )


def procesar_producto(cur, data, producto_id=None):
    """Alta/edición. Si hay nombres nuevos de catálogo, los crea (alta rápida)."""
    nombre = (data.get("nombre") or "").strip()
    if not nombre:
        raise ValueError("El producto necesita un nombre.")
    categoria_id = resolve_or_create_catalog(
        cur, "categorias", data.get("categoria_id"), data.get("categoria_nueva")
    )
    marca_id = resolve_or_create_catalog(
        cur, "marcas", data.get("marca_id"), data.get("marca_nueva")
    )
    sabor_ids = ids_list(data.getlist("sabor_ids"))
    for nombre_nuevo in data.getlist("sabor_nueva"):
        sid = resolve_or_create_catalog(cur, "sabores", None, nombre_nuevo)
        if sid and sid not in sabor_ids:
            sabor_ids.append(sid)
    precio_costo = dec(data.get("precio_costo"), Decimal("0"))
    precio_venta = dec(data.get("precio_venta"), Decimal("0"))
    umbral = to_int(data.get("umbral_minimo"))
    activo = data.get("activo") == "on" if producto_id else True
    return {
        "nombre": nombre,
        "categoria_id": categoria_id,
        "marca_id": marca_id,
        "sabor_ids": sabor_ids,
        "precio_costo": precio_costo,
        "precio_venta": precio_venta,
        "umbral_minimo": umbral if umbral is not None and umbral >= 0 else None,
        "activo": activo,
    }


def reemplazar_sabores(cur, producto_id, sabor_ids):
    """Deja producto_sabores exactamente con los sabores indicados.
    Ignora ids que ya no existen (catálogo borrado entre GET y POST)."""
    validos = set()
    if sabor_ids:
        cur.execute("SELECT id FROM sabores WHERE id = ANY(%s)", (sabor_ids,))
        validos = {r["id"] for r in cur.fetchall()}
    cur.execute("DELETE FROM producto_sabores WHERE producto_id = %s", (producto_id,))
    for sid in sabor_ids:
        if sid in validos:
            cur.execute(
                "INSERT INTO producto_sabores (producto_id, sabor_id) VALUES (%s, %s)",
                (producto_id, sid),
            )


@app.route("/productos/nuevo", methods=["GET", "POST"])
def producto_nuevo():
    if request.method == "POST":
        try:
            with db.transaction() as cur:
                p = procesar_producto(cur, request.form)
                cur.execute(
                    """INSERT INTO productos
                       (nombre, categoria_id, marca_id,
                        precio_costo, precio_venta, stock_actual, umbral_minimo, activo)
                       VALUES (%s,%s,%s,%s,%s,0,%s,TRUE) RETURNING id""",
                    (
                        p["nombre"], p["categoria_id"], p["marca_id"],
                        p["precio_costo"], p["precio_venta"], p["umbral_minimo"],
                    ),
                )
                pid = cur.fetchone()["id"]
                reemplazar_sabores(cur, pid, p["sabor_ids"])
                stock_inicial = to_int(request.form.get("stock_inicial"), 0) or 0
                if stock_inicial > 0:
                    cur.execute(
                        "UPDATE productos SET stock_actual = %s WHERE id = %s",
                        (stock_inicial, pid),
                    )
                    cur.execute(
                        """INSERT INTO movimientos_stock
                           (producto_id, tipo, cantidad, precio_unitario, observacion)
                           VALUES (%s, 'INGRESO', %s, %s, 'Stock inicial')""",
                        (pid, stock_inicial, p["precio_costo"]),
                    )
                    # El stock inicial es una reposición: sale dinero de la caja
                    registrar_caja(
                        cur, "REPOSICION",
                        -(Decimal(stock_inicial) * p["precio_costo"]),
                        "Stock inicial", f"Stock inicial de {p['nombre']}",
                    )
            flash("Producto creado.", "ok")
            return redirect(url_for("productos"))
        except ValueError as exc:
            flash(str(exc), "err")
    return render_template(
        "producto_form.html", producto=None, stock=None,
        sabores_seleccionados=[], selects=load_selects(),
    )


@app.route("/productos/<int:pid>/editar", methods=["GET", "POST"])
def producto_editar(pid):
    producto = db.query_one("SELECT * FROM productos WHERE id = %s", (pid,))
    if not producto:
        flash("Producto no encontrado.", "err")
        return redirect(url_for("productos"))
    sabores_seleccionados = [
        r["sabor_id"]
        for r in db.query(
            "SELECT sabor_id FROM producto_sabores WHERE producto_id = %s"
            " ORDER BY sabor_id",
            (pid,),
        )
    ]

    if request.method == "POST":
        try:
            with db.transaction() as cur:
                p = procesar_producto(cur, request.form, producto_id=pid)
                costo_anterior = Decimal(producto["precio_costo"])
                if p["precio_costo"] != costo_anterior:
                    # trazabilidad de la corrección manual de costo
                    cur.execute(
                        """INSERT INTO movimientos_stock
                           (producto_id, tipo, cantidad, precio_unitario, observacion)
                           VALUES (%s, 'AJUSTE', 0, %s, %s)""",
                        (pid, p["precio_costo"],
                         f"Corrección de costo: {costo_anterior} -> {p['precio_costo']}"),
                    )
                cur.execute(
                    """UPDATE productos
                       SET nombre=%s, categoria_id=%s, marca_id=%s,
                           precio_costo=%s, precio_venta=%s, umbral_minimo=%s, activo=%s
                       WHERE id=%s""",
                    (
                        p["nombre"], p["categoria_id"], p["marca_id"],
                        p["precio_costo"], p["precio_venta"], p["umbral_minimo"],
                        p["activo"], pid,
                    ),
                )
                reemplazar_sabores(cur, pid, p["sabor_ids"])
            flash("Producto actualizado.", "ok")
            return redirect(url_for("productos"))
        except ValueError as exc:
            flash(str(exc), "err")

    return render_template(
        "producto_form.html", producto=producto, stock=None,
        sabores_seleccionados=sabores_seleccionados, selects=load_selects(),
    )


@app.route("/productos/<int:pid>/toggle", methods=["POST"])
def producto_toggle(pid):
    with db.transaction() as cur:
        cur.execute("UPDATE productos SET activo = NOT activo WHERE id = %s", (pid,))
    flash("Estado actualizado.", "ok")
    return redirect(request.referrer or url_for("productos"))


# ----------------------------------------------------------------- configuracion
# ⚠️ Los nombres de tabla/columna NO pueden parametrizarse con %s: se resuelven
# SIEMPRE contra este whitelist y nunca contra input del usuario.
# "sabores" ya no tiene columna directa: usa la tabla puente (junction).

CATALOGO_CONFIG = {
    "categorias": {"tabla": "categorias", "col": "categoria_id", "etiqueta": "categoría"},
    "marcas": {"tabla": "marcas", "col": "marca_id", "etiqueta": "marca"},
    "sabores": {
        "tabla": "sabores",
        "etiqueta": "sabor",
        "junction": "producto_sabores",
        "junction_col": "sabor_id",
    },
}


def _catalogo_or_404(cat):
    cfg = CATALOGO_CONFIG.get(cat or "")
    if not cfg:
        flash("Opción de configuración no válida.", "err")
        return None
    return cfg


def _usos_de_catalogo(cfg):
    if "junction" in cfg:
        return db.query(
            f"""
            SELECT o.id, o.nombre, COUNT(ps.producto_id) AS usos
            FROM {cfg['tabla']} o
            LEFT JOIN {cfg['junction']} ps ON ps.{cfg['junction_col']} = o.id
            GROUP BY o.id, o.nombre
            ORDER BY o.nombre
            """
        )
    return db.query(
        f"""
        SELECT o.id, o.nombre, COUNT(p.id) AS usos
        FROM {cfg['tabla']} o
        LEFT JOIN productos p ON p.{cfg['col']} = o.id
        GROUP BY o.id, o.nombre
        ORDER BY o.nombre
        """
    )


@app.route("/configuracion")
def configuracion():
    bloques = {cat: _usos_de_catalogo(cfg) for cat, cfg in CATALOGO_CONFIG.items()}
    return render_template("configuracion.html", bloques=bloques)


@app.route("/configuracion/<cat>/agregar", methods=["POST"])
def configuracion_agregar(cat):
    cfg = _catalogo_or_404(cat)
    nombre = (request.form.get("nombre") or "").strip()[:100]
    if cfg and nombre:
        try:
            with db.transaction() as cur:
                cur.execute(
                    f"INSERT INTO {cfg['tabla']} (nombre) VALUES (%s) "
                    f"ON CONFLICT (nombre) DO NOTHING",
                    (nombre,),
                )
                if cur.rowcount == 0:
                    flash(f"Ya existe una {cfg['etiqueta']} «{nombre}».", "err")
                else:
                    flash(f"{cfg['etiqueta'].capitalize()} «{nombre}» creada.", "ok")
        except psycopg2.IntegrityError:
            flash(f"Ya existe una {cfg['etiqueta']} con ese nombre.", "err")
    elif cfg:
        flash("Escribí un nombre para agregar.", "err")
    return redirect(url_for("configuracion"))


@app.route("/configuracion/<cat>/<int:cid>/renombrar", methods=["POST"])
def configuracion_renombrar(cat, cid):
    cfg = _catalogo_or_404(cat)
    nombre = (request.form.get("nombre") or "").strip()[:100]
    if cfg and nombre:
        try:
            with db.transaction() as cur:
                cur.execute(
                    f"UPDATE {cfg['tabla']} SET nombre = %s WHERE id = %s",
                    (nombre, cid),
                )
                if cur.rowcount == 0:
                    flash("La opción ya no existe.", "err")
                else:
                    flash(f"{cfg['etiqueta'].capitalize()} renombrada a «{nombre}».", "ok")
        except psycopg2.IntegrityError:
            flash(f"Ya existe una {cfg['etiqueta']} con ese nombre.", "err")
    elif cfg:
        flash("El nombre no puede quedar vacío.", "err")
    return redirect(url_for("configuracion"))


@app.route("/configuracion/<cat>/<int:cid>/eliminar", methods=["POST"])
def configuracion_eliminar(cat, cid):
    cfg = _catalogo_or_404(cat)
    if cfg:
        with db.transaction() as cur:
            cur.execute(
                f"SELECT nombre FROM {cfg['tabla']} WHERE id = %s FOR UPDATE", (cid,)
            )
            fila = cur.fetchone()
            if not fila:
                flash("La opción ya no existe.", "err")
                return redirect(url_for("configuracion"))
            # Desvincular productos en uso y eliminar, en la misma transacción
            if "junction" in cfg:
                cur.execute(
                    f"DELETE FROM {cfg['junction']}"
                    f" WHERE {cfg['junction_col']} = %s",
                    (cid,),
                )
            else:
                cur.execute(
                    f"UPDATE productos SET {cfg['col']} = NULL WHERE {cfg['col']} = %s",
                    (cid,),
                )
            desvinculados = cur.rowcount
            cur.execute(f"DELETE FROM {cfg['tabla']} WHERE id = %s", (cid,))
            msg = f"«{fila['nombre']}» eliminada."
            if desvinculados:
                msg += f" {desvinculados} producto(s) quedaron sin {cfg['etiqueta']}."
            flash(msg, "ok")
    return redirect(url_for("configuracion"))


# ------------------------------------------------------ stock (ingresar/ajuste)

@app.route("/productos/<int:pid>/stock")
def stock_form(pid):
    producto = db.query_one(
        """SELECT p.*, c.nombre AS categoria, m.nombre AS marca,
                  COALESCE(string_agg(s.nombre, ', ' ORDER BY s.nombre), '') AS sabores
           FROM productos p
           LEFT JOIN categorias c ON c.id = p.categoria_id
           LEFT JOIN marcas m ON m.id = p.marca_id
           LEFT JOIN producto_sabores ps ON ps.producto_id = p.id
           LEFT JOIN sabores s ON s.id = ps.sabor_id
           WHERE p.id = %s
           GROUP BY p.id, c.nombre, m.nombre""",
        (pid,),
    )
    if not producto:
        flash("Producto no encontrado.", "err")
        return redirect(url_for("productos"))
    movimientos = db.query(
        """SELECT * FROM movimientos_stock
           WHERE producto_id = %s ORDER BY fecha DESC, id DESC LIMIT 15""",
        (pid,),
    )
    return render_template(
        "stock_form.html", producto=producto, movimientos=movimientos
    )


@app.route("/productos/<int:pid>/ingresar", methods=["POST"])
def stock_ingresar(pid):
    cantidad = to_int(request.form.get("cantidad"), 0) or 0
    precio_unidad = dec(request.form.get("precio_unidad"))
    obs = (request.form.get("observacion") or "").strip()[:200] or None

    if cantidad <= 0:
        flash("La cantidad a incorporar debe ser mayor que 0.", "err")
        return redirect(url_for("stock_form", pid=pid))
    if precio_unidad is None or precio_unidad < 0:
        flash("Indicá un precio unitario válido (>= 0).", "err")
        return redirect(url_for("stock_form", pid=pid))

    try:
        with db.transaction() as cur:
            cur.execute(
                "SELECT nombre, stock_actual, precio_costo FROM productos WHERE id = %s FOR UPDATE",
                (pid,),
            )
            actual = cur.fetchone()
            if not actual:
                raise ValueError("Producto no encontrado.")
            stock = int(actual["stock_actual"])
            costo_actual = Decimal(actual["precio_costo"])

            # Costo promedio ponderado
            if stock > 0:
                nuevo_costo = rnd(
                    (Decimal(stock) * costo_actual + Decimal(cantidad) * precio_unidad)
                    / Decimal(stock + cantidad)
                )
            else:
                nuevo_costo = rnd(precio_unidad)

            cur.execute(
                "UPDATE productos SET stock_actual = stock_actual + %s, precio_costo = %s WHERE id = %s",
                (cantidad, nuevo_costo, pid),
            )
            cur.execute(
                """INSERT INTO movimientos_stock
                   (producto_id, tipo, cantidad, precio_unitario, observacion)
                   VALUES (%s, 'INGRESO', %s, %s, %s)""",
                (pid, cantidad, precio_unidad, obs),
            )
            # La reposición sale plata de la caja: -(cantidad * precio de costo)
            registrar_caja(
                cur, "REPOSICION",
                -(Decimal(cantidad) * precio_unidad),
                f"Reposición {actual['nombre']}", obs,
            )
        flash(
            f"Ingreso OK: +{cantidad} unidades. Nuevo costo ponderado: {money(nuevo_costo)}. "
            f"Se descontó {money(Decimal(cantidad) * precio_unidad)} de la caja.",
            "ok",
        )
    except ValueError as exc:
        flash(str(exc), "err")
    return redirect(url_for("stock_form", pid=pid))


@app.route("/productos/<int:pid>/ajustar", methods=["POST"])
def stock_ajustar(pid):
    cantidad = to_int(request.form.get("cantidad"), 0) or 0
    nuevo_costo = dec(request.form.get("nuevo_costo"))
    obs = (request.form.get("observacion") or "").strip()[:200] or None

    if cantidad == 0:
        flash("El ajuste debe indicar una cantidad (positiva o negativa).", "err")
        return redirect(url_for("stock_form", pid=pid))

    try:
        with db.transaction() as cur:
            cur.execute(
                "SELECT stock_actual FROM productos WHERE id = %s FOR UPDATE", (pid,)
            )
            actual = cur.fetchone()
            if not actual:
                raise ValueError("Producto no encontrado.")
            stock = int(actual["stock_actual"])
            if stock + cantidad < 0:
                raise ValueError(
                    f"Ajuste rechazado: quedaría stock negativo (actual {stock}, ajuste {cantidad})."
                )
            if nuevo_costo is not None and nuevo_costo >= 0:
                cur.execute(
                    "UPDATE productos SET stock_actual = stock_actual + %s, precio_costo = %s WHERE id = %s",
                    (cantidad, rnd(nuevo_costo), pid),
                )
            else:
                cur.execute(
                    "UPDATE productos SET stock_actual = stock_actual + %s WHERE id = %s",
                    (cantidad, pid),
                )
            cur.execute(
                """INSERT INTO movimientos_stock
                   (producto_id, tipo, cantidad, precio_unitario, observacion)
                   VALUES (%s, 'AJUSTE', %s, %s, %s)""",
                (pid, cantidad, nuevo_costo, obs),
            )
            # Nota: los ajustes de stock NO tocan la caja (la plata ya se gastó
            # al comprar la mercadería; las mermas no devuelven dinero).
        flash(f"Ajuste registrado: {cantidad:+d} unidades.", "ok")
    except ValueError as exc:
        flash(str(exc), "err")
    return redirect(url_for("stock_form", pid=pid))


# ---------------------------------------------------------------------- ventas

PRODUCTOS_DISPONIBLES = """
    SELECT p.id, p.nombre, p.stock_actual, p.precio_venta, p.precio_costo,
           c.nombre AS categoria,
           COALESCE(string_agg(s.nombre, ', ' ORDER BY s.nombre), '') AS sabores
    FROM productos p
    LEFT JOIN categorias c ON c.id = p.categoria_id
    LEFT JOIN producto_sabores ps ON ps.producto_id = p.id
    LEFT JOIN sabores s ON s.id = ps.sabor_id
    WHERE p.activo = TRUE
    GROUP BY p.id, c.nombre
    ORDER BY LOWER(p.nombre)
"""


@app.route("/ventas")
def ventas():
    """Pantalla principal: listado de ventas ordenado por fecha/hora + filtros."""
    desde = parse_date(request.args.get("desde"))
    hasta = parse_date(request.args.get("hasta"))
    f_producto = to_int(request.args.get("producto_id"))
    n_venta = to_int(request.args.get("n"))
    total_min = dec(request.args.get("total_min"))
    total_max = dec(request.args.get("total_max"))

    where = []
    params = []
    if n_venta:
        where.append("v.id = %s")
        params.append(n_venta)
    if desde:
        where.append("v.fecha >= %s")
        params.append(desde)
    if hasta:
        where.append("v.fecha < %s")  # incluye todo el día "hasta"
        params.append(hasta + timedelta(days=1))
    if f_producto:
        where.append(
            "EXISTS (SELECT 1 FROM venta_detalles dd"
            " WHERE dd.venta_id = v.id AND dd.producto_id = %s)"
        )
        params.append(f_producto)
    if total_min is not None:
        where.append("v.total >= %s")
        params.append(total_min)
    if total_max is not None:
        where.append("v.total <= %s")
        params.append(total_max)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    filas = db.query(
        f"""
        SELECT v.id, v.fecha, v.total,
               COUNT(d.id) AS items,
               COALESCE(SUM(d.cantidad), 0) AS unidades,
               COALESCE(SUM(d.cantidad * (d.precio_unitario - d.costo_unitario)), 0)
                   AS ganancia,
               COALESCE(string_agg(p.nombre || ' ×' || d.cantidad::text, ', ' ORDER BY d.id), '')
                   AS detalle
        FROM ventas v
        LEFT JOIN venta_detalles d ON d.venta_id = v.id
        LEFT JOIN productos p ON p.id = d.producto_id
        {where_sql}
        GROUP BY v.id
        ORDER BY v.fecha DESC, v.id DESC
        LIMIT {VENTAS_LIST_LIMIT}
        """,
        tuple(params),
    )
    resumen = db.query_one(
        f"SELECT COUNT(*) AS n, COALESCE(SUM(v.total), 0) AS suma FROM ventas v{where_sql}",
        tuple(params),
    )

    # Líneas de cada venta listada: la tarjeta expandible muestra por producto
    # el precio/costo unitario y la ganancia (unitaria y del total de la línea).
    ids_venta = [f["id"] for f in filas]
    lineas = (
        db.query(
            """
            SELECT d.venta_id, COALESCE(p.nombre, 'Producto') AS nombre,
                   d.cantidad, d.precio_unitario, d.costo_unitario
            FROM venta_detalles d
            LEFT JOIN productos p ON p.id = d.producto_id
            WHERE d.venta_id = ANY(%s)
            ORDER BY d.venta_id, d.id
            """,
            (ids_venta,),
        )
        if ids_venta
        else []
    )
    detalle_por_venta = {}
    for ln in lineas:
        precio = Decimal(ln["precio_unitario"])
        costo = Decimal(ln["costo_unitario"])
        cant = Decimal(ln["cantidad"])
        gan_unit = precio - costo
        detalle_por_venta.setdefault(ln["venta_id"], []).append({
            "nombre": ln["nombre"],
            "cantidad": ln["cantidad"],
            "precio_unitario": precio,
            "costo_unitario": costo,
            "ganancia_unitaria": gan_unit,
            "subtotal": cant * precio,
            "ganancia_linea": cant * gan_unit,
        })

    f = {
        "desde": request.args.get("desde", ""),
        "hasta": request.args.get("hasta", ""),
        "n": n_venta,
        "producto_id": f_producto,
        "total_min": request.args.get("total_min", ""),
        "total_max": request.args.get("total_max", ""),
    }
    filtros_activos = sum(
        bool(x) for x in (n_venta, desde, hasta, f_producto, total_min, total_max)
    )
    return render_template(
        "ventas.html",
        ventas=filas, resumen=resumen, f=f, filtros_activos=filtros_activos,
        detalle_por_venta=detalle_por_venta,
        productos=db.query("SELECT id, nombre FROM productos ORDER BY LOWER(nombre)"),
        truncado=len(filas) == VENTAS_LIST_LIMIT,
    )


@app.route("/ventas/nueva")
def venta_nueva():
    productos = db.query(PRODUCTOS_DISPONIBLES)
    return render_template("venta_nueva.html", productos=productos)


@app.route("/ventas", methods=["POST"])
def venta_crear():
    producto_ids = request.form.getlist("producto_id")
    cantidades = request.form.getlist("cantidad")
    precios = request.form.getlist("precio")

    items = []
    for i, pid_raw in enumerate(producto_ids):
        pid = to_int(pid_raw)
        if not pid:
            continue
        cant = to_int(cantidades[i] if i < len(cantidades) else "", 0) or 0
        if cant <= 0:
            continue
        precio = dec(precios[i] if i < len(precios) else "")
        if precio is None or precio < 0:
            flash("Hay un precio de venta inválido en los ítems.", "err")
            return redirect(url_for("venta_nueva"))
        # cada fila es un detalle propio (mismo producto puede tener precios distintos)
        items.append({"producto_id": pid, "cantidad": cant, "precio": precio})

    if not items:
        flash("Agregá al menos un producto con cantidad mayor que 0.", "err")
        return redirect(url_for("venta_nueva"))

    try:
        with db.transaction() as cur:
            cur.execute("INSERT INTO ventas (total) VALUES (0) RETURNING id")
            venta_id = cur.fetchone()["id"]

            total = Decimal("0")
            for item in items:
                cur.execute(
                    """SELECT nombre, stock_actual, precio_costo
                       FROM productos
                       WHERE id = %s AND activo = TRUE
                       FOR UPDATE""",
                    (item["producto_id"],),
                )
                prod = cur.fetchone()
                if not prod:
                    raise ValueError(f"El producto #{item['producto_id']} no existe o está inactivo.")
                if item["cantidad"] > int(prod["stock_actual"]):
                    raise ValueError(
                        f"Stock insuficiente para {prod['nombre']}: "
                        f"pedís {item['cantidad']} y hay {prod['stock_actual']}."
                    )
                costo = Decimal(prod["precio_costo"])
                subtotal = rnd(Decimal(item["cantidad"]) * item["precio"])
                total += subtotal

                cur.execute(
                    """INSERT INTO venta_detalles
                       (venta_id, producto_id, cantidad, precio_unitario, costo_unitario)
                       VALUES (%s, %s, %s, %s, %s)""",
                    (venta_id, item["producto_id"], item["cantidad"], item["precio"], costo),
                )
                cur.execute(
                    "UPDATE productos SET stock_actual = stock_actual - %s WHERE id = %s",
                    (item["cantidad"], item["producto_id"]),
                )
                cur.execute(
                    """INSERT INTO movimientos_stock
                       (producto_id, tipo, cantidad, precio_unitario, observacion)
                       VALUES (%s, 'VENTA', %s, %s, %s)""",
                    (item["producto_id"], -item["cantidad"], item["precio"],
                     f"Venta #{venta_id}"),
                )

            cur.execute("UPDATE ventas SET total = %s WHERE id = %s", (total, venta_id))
            # La venta ingresa plata a la caja
            registrar_caja(cur, "VENTA", total, f"Venta #{venta_id}")
        flash(f"Venta #{venta_id} registrada por {money(total)}. Sumó a la caja.", "ok")
        return redirect(url_for("ventas"))
    except ValueError as exc:
        flash(str(exc), "err")
        return redirect(url_for("venta_nueva"))


@app.route("/ventas/<int:vid>/eliminar", methods=["POST"])
def venta_eliminar(vid):
    """Elimina la venta: devuelve el stock y descuenta su total de la caja."""
    try:
        with db.transaction() as cur:
            cur.execute("SELECT id, total FROM ventas WHERE id = %s FOR UPDATE", (vid,))
            venta = cur.fetchone()
            if not venta:
                raise ValueError("La venta no existe.")
            cur.execute(
                "SELECT producto_id, cantidad FROM venta_detalles WHERE venta_id = %s",
                (vid,),
            )
            detalles = cur.fetchall()
            for d in detalles:
                cur.execute(
                    "UPDATE productos SET stock_actual = stock_actual + %s WHERE id = %s",
                    (d["cantidad"], d["producto_id"]),
                )
                cur.execute(
                    """INSERT INTO movimientos_stock
                       (producto_id, tipo, cantidad, observacion)
                       VALUES (%s, 'VENTA', %s, %s)""",
                    (d["producto_id"], d["cantidad"], f"Eliminación venta #{vid}"),
                )
            # Revés contable: el dinero de la venta sale de la caja
            registrar_caja(
                cur, "VENTA", -Decimal(venta["total"]),
                f"Eliminación venta #{vid}",
            )
            cur.execute("DELETE FROM ventas WHERE id = %s", (vid,))  # detalles: CASCADE
        flash(
            f"Venta #{vid} eliminada: el stock volvió y se descontó "
            f"{money(venta['total'])} de la caja.",
            "ok",
        )
    except ValueError as exc:
        flash(str(exc), "err")
    return redirect(request.referrer or url_for("ventas"))


# ------------------------------------------------------------- ticket (PDF)

TICKET_W = 80 * mm          # ancho de rollo de caja típico
TICKET_MARGIN = 4.5 * mm    # margen lateral del ticket
TICKET_LINE = 4.2 * mm      # alto de línea de texto (fuentes chicas)


def _ticket_line(c, y, left, right, font, size, width):
    """Una línea con texto a la izquierda y opcionalmente un importe alineado
    a la derecha unido con puntos de relleno (estilo ticket de papel)."""
    c.setFont(font, size)
    c.drawString(TICKET_MARGIN, y, left)
    if right is not None:
        right_w = stringWidth(right, font, size)
        c.drawString(TICKET_W - TICKET_MARGIN - right_w, y, right)
        dots_from = stringWidth(left, font, size) + TICKET_MARGIN + 1.5 * mm
        dots_to = TICKET_W - TICKET_MARGIN - right_w - 1.5 * mm
        if dots_to > dots_from:
            dot_w = stringWidth(". ", font, size)
            c.drawString(dots_from, y, ". " * int((dots_to - dots_from) / dot_w))


def _ticket_sep(width):
    return "-" * int(width / stringWidth("-", "Helvetica", 8))


def build_ticket_pdf(venta, items):
    """Arma el PDF del ticket (bytes): productos con cantidad, precio unitario
    y subtotal por línea; al pie, el total de la venta. No muestra costos ni
    ganancias: es el comprobante para el cliente."""
    inner_w = TICKET_W - 2 * TICKET_MARGIN
    sep = _ticket_sep(inner_w)

    nombre_chars = max(
        1, int(inner_w / stringWidth("n", "Helvetica-Bold", 9))
    )
    wrapped = []  # [(nombre, [líneas envueltas], subtotal_str, precio_str)]
    for it in items:
        cant = int(it["cantidad"])
        subtotal = money(Decimal(cant) * Decimal(it["precio_unitario"]))
        wrapped.append((
            cant,
            textwrap.wrap(it["nombre"], nombre_chars) or ["Producto"],
            subtotal,
            money(it["precio_unitario"]),
        ))

    # Alto total: márgenes + encabezado (3) + separador + items + separador + total
    n_lines = sum(len(w[1]) for w in wrapped)
    height = (
        7 * mm                                # margen superior
        + 6.5 * mm + 5 * mm + 4.5 * mm        # título, fecha, separador
        + n_lines * TICKET_LINE + len(wrapped) * 4.6 * mm  # nombres + líneas de precio
        + 4.5 * mm                            # separador
        + 8 * mm                              # TOTAL
        + 6 * mm                              # margen inferior
    )

    pdf = BytesIO()
    c = pdf_canvas.Canvas(pdf, pagesize=(TICKET_W, height))
    y = height - 5 * mm

    c.setFillColorRGB(0, 0, 0)
    c.setFont("Helvetica-Bold", 12)
    title = "STOCK HELADOS"
    c.drawString((TICKET_W - stringWidth(title, "Helvetica-Bold", 12)) / 2, y, title)
    y -= 5 * mm

    meta = f"Venta #{venta['id']} · {venta['fecha'].strftime('%d/%m/%Y %H:%M')}"
    c.setFont("Helvetica", 8)
    c.drawString(
        (TICKET_W - stringWidth(meta, "Helvetica", 8)) / 2, y, meta
    )
    y -= 4.5 * mm
    c.setFont("Helvetica", 8)
    c.drawString(TICKET_MARGIN, y, sep)
    y -= 4.5 * mm

    for cant, lineas_nombre, subtotal, precio_str in wrapped:
        for i, ln in enumerate(lineas_nombre):
            c.setFont("Helvetica-Bold", 9)
            c.drawString(TICKET_MARGIN, y, ln)
            y -= TICKET_LINE
        _ticket_line(
            c, y,
            f" {cant} x {precio_str}",
            subtotal,
            "Helvetica", 9, inner_w,
        )
        y -= 4.6 * mm

    c.setFont("Helvetica", 8)
    c.drawString(TICKET_MARGIN, y, sep)
    y -= 6.5 * mm
    _ticket_line(c, y, "TOTAL", money(venta["total"]), "Helvetica-Bold", 12, inner_w)

    c.showPage()
    c.save()
    return pdf.getvalue()


@app.route("/ventas/<int:vid>/ticket.pdf")
def venta_ticket(vid):
    """Descarga del ticket de compra en PDF (solo precios de venta)."""
    venta = db.query_one("SELECT id, fecha, total FROM ventas WHERE id = %s", (vid,))
    if not venta:
        abort(404)
    items = db.query(
        """
        SELECT COALESCE(p.nombre, 'Producto') AS nombre, d.cantidad, d.precio_unitario
        FROM venta_detalles d
        LEFT JOIN productos p ON p.id = d.producto_id
        WHERE d.venta_id = %s
        ORDER BY d.id
        """,
        (vid,),
    )
    resp = make_response(build_ticket_pdf(venta, items))
    resp.headers["Content-Type"] = "application/pdf"
    resp.headers["Content-Disposition"] = f'attachment; filename="ticket-venta-{vid}.pdf"'
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ----------------------------------------------------------------------- caja

@app.route("/caja")
def caja():
    movimientos = db.query(
        "SELECT * FROM movimientos_caja ORDER BY fecha DESC, id DESC LIMIT 50"
    )
    totales = db.query_one(
        """
        SELECT COALESCE(SUM(monto) FILTER (WHERE tipo = 'VENTA'), 0) AS ventas,
               COALESCE(SUM(monto) FILTER (WHERE tipo = 'REPOSICION'), 0) AS reposiciones,
               COALESCE(SUM(monto) FILTER (WHERE tipo = 'AJUSTE'), 0) AS ajustes,
               COUNT(*) AS operaciones
        FROM movimientos_caja
        """
    )
    return render_template("caja.html", movimientos=movimientos, totales=totales)


@app.route("/caja/ajustar", methods=["POST"])
def caja_ajustar():
    """Ajuste manual del dinero disponible, sin tocar la lógica de negocio."""
    accion = request.form.get("accion")
    monto = dec(request.form.get("monto"))
    obs = (request.form.get("observacion") or "").strip()[:200] or None

    if accion not in ("sumar", "restar") or monto is None or monto <= 0:
        flash("Indicá un monto mayor que 0 y elegí sumar o restar.", "err")
        return redirect(url_for("caja"))

    signed = monto if accion == "sumar" else -monto
    with db.transaction() as cur:
        registrar_caja(cur, "AJUSTE", signed, "Ajuste manual", obs)
    flash(
        f"Ajuste de caja: {money(signed)}."
        + (f" Motivo: {obs}." if obs else ""),
        "ok",
    )
    return redirect(url_for("caja"))


# -------------------------------------------------------------------- reportes

@app.route("/reportes")
def reportes():
    desde = parse_date(request.args.get("desde"))
    hasta = parse_date(request.args.get("hasta"))
    f_producto = to_int(request.args.get("producto_id"))
    f_categoria = to_int(request.args.get("categoria_id"))
    f_marca = to_int(request.args.get("marca_id"))
    f_sabor = ids_list(request.args.getlist("sabor_id"))

    where = []
    params = []
    if desde:
        where.append("v.fecha >= %s")
        params.append(desde)
    if hasta:
        where.append("v.fecha < %s")
        params.append(hasta + timedelta(days=1))  # incluye todo el día "hasta"
    if f_producto:
        where.append("p.id = %s")
        params.append(f_producto)
    if f_categoria:
        where.append("p.categoria_id = %s")
        params.append(f_categoria)
    if f_marca:
        where.append("p.marca_id = %s")
        params.append(f_marca)
    if f_sabor:
        where.append(
            "EXISTS (SELECT 1 FROM producto_sabores psx"
            " WHERE psx.producto_id = p.id AND psx.sabor_id = ANY(%s))"
        )
        params.append(f_sabor)
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    metricas = db.query_one(
        f"""
        SELECT COALESCE(SUM(d.cantidad * d.precio_unitario), 0) AS ventas_totales,
               COALESCE(SUM(d.cantidad), 0) AS unidades,
               COALESCE(SUM(d.cantidad * (d.precio_unitario - d.costo_unitario)), 0) AS ganancia
        FROM venta_detalles d
        JOIN ventas v ON v.id = d.venta_id
        JOIN productos p ON p.id = d.producto_id
        {where_sql}
        """,
        tuple(params),
    )

    ranking = db.query(
        f"""
        SELECT p.id, p.nombre,
               SUM(d.cantidad) AS unidades,
               SUM(d.cantidad * d.precio_unitario) AS facturado,
               SUM(d.cantidad * (d.precio_unitario - d.costo_unitario)) AS ganancia
        FROM venta_detalles d
        JOIN ventas v ON v.id = d.venta_id
        JOIN productos p ON p.id = d.producto_id
        {where_sql}
        GROUP BY p.id, p.nombre
        ORDER BY unidades DESC, facturado DESC
        LIMIT 20
        """,
        tuple(params),
    )

    mw = ["m.tipo IN ('INGRESO', 'AJUSTE')"]
    mp = []
    if desde:
        mw.append("m.fecha >= %s")
        mp.append(desde)
    if hasta:
        mw.append("m.fecha < %s")
        mp.append(hasta + timedelta(days=1))
    if f_producto:
        mw.append("p.id = %s")
        mp.append(f_producto)
    if f_categoria:
        mw.append("p.categoria_id = %s")
        mp.append(f_categoria)
    if f_marca:
        mw.append("p.marca_id = %s")
        mp.append(f_marca)
    if f_sabor:
        mw.append(
            "EXISTS (SELECT 1 FROM producto_sabores psx"
            " WHERE psx.producto_id = p.id AND psx.sabor_id = ANY(%s))"
        )
        mp.append(f_sabor)

    movimientos = db.query(
        f"""
        SELECT m.tipo,
               COUNT(*) AS operaciones,
               COALESCE(SUM(ABS(m.cantidad)), 0) AS unidades
        FROM movimientos_stock m
        JOIN productos p ON p.id = m.producto_id
        WHERE {" AND ".join(mw)}
        GROUP BY m.tipo
        """,
        tuple(mp),
    )

    # Últimas ventas (para eliminar rápido)
    recientes = db.query(
        """
        SELECT v.id, v.fecha, v.total, COUNT(d.id) AS items,
               COALESCE(SUM(d.cantidad), 0) AS unidades
        FROM ventas v
        LEFT JOIN venta_detalles d ON d.venta_id = v.id
        GROUP BY v.id
        ORDER BY v.fecha DESC, v.id DESC
        LIMIT 8
        """
    )

    return render_template(
        "reportes.html",
        metricas=metricas,
        ranking=ranking,
        movimientos=movimientos,
        recientes=recientes,
        selects=load_selects(),
        productos=db.query("SELECT id, nombre FROM productos ORDER BY LOWER(nombre)"),
        f={
            "desde": request.args.get("desde", ""),
            "hasta": request.args.get("hasta", ""),
            "producto_id": f_producto,
            "categoria_id": f_categoria,
            "marca_id": f_marca,
            "sabor_id": f_sabor,
        },
    )


# ---------------------------------------------------------------------- arranque

with app.app_context():
    try:
        db.bootstrap_db()
    except Exception as exc:  # noqa: BLE001
        app.logger.warning("No se pudo inicializar la BD al arrancar: %s", exc)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host="0.0.0.0", port=port, debug=debug)
