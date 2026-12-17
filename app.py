"""Stock Helados — Flask monolítico, mobile-first, sin auth (sistema básico).

Reglas de negocio:
- Ventas, ingresos (costo promedio ponderado) y ajustes ocurren dentro de una
  transacción con SELECT ... FOR UPDATE sobre productos.
- Todos los SQL usan parámetros %s (nunca concatenación).
"""

import hashlib
import os
import socket
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from dotenv import load_dotenv
import psycopg2
from flask import (
    Flask,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

import db

load_dotenv(Path(__file__).resolve().parent / ".env")

TWO_PLACES = Decimal("0.01")
CATALOGOS = {  # tabla rápida <-> (tabla, columna de producto)
    "categorias": "categoria_id",
    "marcas": "marca_id",
    "sabores": "sabor_id",
}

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


def parse_date(raw):
    if not raw:
        return None
    try:
        from datetime import date as _date

        y, m, d = (int(x) for x in raw.split("-")[:3])
        return _date(y, m, d)
    except (ValueError, TypeError):
        return None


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
    f_sabor = to_int(request.args.get("sabor_id"))

    base = """
        SELECT p.*,
               c.nombre AS categoria, m.nombre AS marca, s.nombre AS sabor,
               (p.umbral_minimo IS NOT NULL AND p.stock_actual <= p.umbral_minimo) AS bajo_stock
        FROM productos p
        LEFT JOIN categorias c ON c.id = p.categoria_id
        LEFT JOIN marcas m ON m.id = p.marca_id
        LEFT JOIN sabores s ON s.id = p.sabor_id
    """

    # Scope "total": búsqueda + activos/inactivos (sin los filtros nuevos)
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
        where.append("p.sabor_id = %s")
        params.append(f_sabor)

    if where:
        base += " WHERE " + " AND ".join(where)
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
        1 for k in ("stock", "categoria_id", "marca_id", "sabor_id")
        if f[k] and f[k] != "todos"
    )
    return render_template(
        "productos.html",
        productos=rows, q=q, todos=todos,
        total=total, f=f, filtros_activos=filtros_activos,
        selects=load_selects(),
    )


def procesar_producto(cur, data, producto_id=None):
    """Alta/edición. Si hay nombre nuevo de catálogo, lo crea (alta rápida)."""
    nombre = (data.get("nombre") or "").strip()
    if not nombre:
        raise ValueError("El producto necesita un nombre.")
    categoria_id = resolve_or_create_catalog(
        cur, "categorias", data.get("categoria_id"), data.get("categoria_nueva")
    )
    marca_id = resolve_or_create_catalog(
        cur, "marcas", data.get("marca_id"), data.get("marca_nueva")
    )
    sabor_id = resolve_or_create_catalog(
        cur, "sabores", data.get("sabor_id"), data.get("sabor_nueva")
    )
    precio_costo = dec(data.get("precio_costo"), Decimal("0"))
    precio_venta = dec(data.get("precio_venta"), Decimal("0"))
    umbral = to_int(data.get("umbral_minimo"))
    activo = data.get("activo") == "on" if producto_id else True
    return {
        "nombre": nombre,
        "categoria_id": categoria_id,
        "marca_id": marca_id,
        "sabor_id": sabor_id,
        "precio_costo": precio_costo,
        "precio_venta": precio_venta,
        "umbral_minimo": umbral if umbral is not None and umbral >= 0 else None,
        "activo": activo,
    }


@app.route("/productos/nuevo", methods=["GET", "POST"])
def producto_nuevo():
    if request.method == "POST":
        try:
            with db.transaction() as cur:
                p = procesar_producto(cur, request.form)
                cur.execute(
                    """INSERT INTO productos
                       (nombre, categoria_id, marca_id, sabor_id,
                        precio_costo, precio_venta, stock_actual, umbral_minimo, activo)
                       VALUES (%s,%s,%s,%s,%s,%s,0,%s,TRUE) RETURNING id""",
                    (
                        p["nombre"], p["categoria_id"], p["marca_id"], p["sabor_id"],
                        p["precio_costo"], p["precio_venta"], p["umbral_minimo"],
                    ),
                )
                pid = cur.fetchone()["id"]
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
            flash("Producto creado.", "ok")
            return redirect(url_for("productos"))
        except ValueError as exc:
            flash(str(exc), "err")
    return render_template(
        "producto_form.html", producto=None, stock=None, selects=load_selects()
    )


@app.route("/productos/<int:pid>/editar", methods=["GET", "POST"])
def producto_editar(pid):
    producto = db.query_one(
        "SELECT * FROM productos WHERE id = %s", (pid,)
    )
    if not producto:
        flash("Producto no encontrado.", "err")
        return redirect(url_for("productos"))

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
                       SET nombre=%s, categoria_id=%s, marca_id=%s, sabor_id=%s,
                           precio_costo=%s, precio_venta=%s, umbral_minimo=%s, activo=%s
                       WHERE id=%s""",
                    (
                        p["nombre"], p["categoria_id"], p["marca_id"], p["sabor_id"],
                        p["precio_costo"], p["precio_venta"], p["umbral_minimo"],
                        p["activo"], pid,
                    ),
                )
            flash("Producto actualizado.", "ok")
            return redirect(url_for("productos"))
        except ValueError as exc:
            flash(str(exc), "err")

    return render_template(
        "producto_form.html", producto=producto, stock=None, selects=load_selects()
    )


@app.route("/productos/<int:pid>/toggle", methods=["POST"])
def producto_toggle(pid):
    with db.transaction() as cur:
        cur.execute(
            "UPDATE productos SET activo = NOT activo WHERE id = %s", (pid,)
        )
    flash("Estado actualizado.", "ok")
    return redirect(request.referrer or url_for("productos"))


# ----------------------------------------------------------------- configuracion
# ⚠️ Los nombres de tabla/columna NO pueden parametrizarse con %s: se resuelven
# SIEMPRE contra este whitelist y nunca contra input del usuario.

CATALOGO_CONFIG = {
    "categorias": {"tabla": "categorias", "col": "categoria_id", "etiqueta": "categoría"},
    "marcas": {"tabla": "marcas", "col": "marca_id", "etiqueta": "marca"},
    "sabores": {"tabla": "sabores", "col": "sabor_id", "etiqueta": "sabor"},
}


def _catalogo_or_404(cat):
    cfg = CATALOGO_CONFIG.get(cat or "")
    if not cfg:
        flash("Opción de configuración no válida.", "err")
        return None
    return cfg


@app.route("/configuracion")
def configuracion():
    bloques = {}
    for cat, cfg in CATALOGO_CONFIG.items():
        bloques[cat] = db.query(
            f"""
            SELECT o.id, o.nombre, COUNT(p.id) AS usos
            FROM {cfg['tabla']} o
            LEFT JOIN productos p ON p.{cfg['col']} = o.id
            GROUP BY o.id, o.nombre
            ORDER BY o.nombre
            """
        )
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
        """SELECT p.*, c.nombre AS categoria, m.nombre AS marca, s.nombre AS sabor
           FROM productos p
           LEFT JOIN categorias c ON c.id = p.categoria_id
           LEFT JOIN marcas m ON m.id = p.marca_id
           LEFT JOIN sabores s ON s.id = p.sabor_id
           WHERE p.id = %s""",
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
                "SELECT stock_actual, precio_costo FROM productos WHERE id = %s FOR UPDATE",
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
        flash(
            f"Ingreso OK: +{cantidad} unidades. Nuevo costo ponderado: {money(nuevo_costo)}.",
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
        flash(f"Ajuste registrado: {cantidad:+d} unidades.", "ok")
    except ValueError as exc:
        flash(str(exc), "err")
    return redirect(url_for("stock_form", pid=pid))


# ---------------------------------------------------------------------- ventas

PRODUCTOS_DISPONIBLES = """
    SELECT p.id, p.nombre, p.stock_actual, p.precio_venta, p.precio_costo,
           c.nombre AS categoria, s.nombre AS sabor
    FROM productos p
    LEFT JOIN categorias c ON c.id = p.categoria_id
    LEFT JOIN sabores s ON s.id = p.sabor_id
    WHERE p.activo = TRUE
    ORDER BY LOWER(p.nombre)
"""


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
        flash(f"Venta #{venta_id} registrada por {money(total)}.", "ok")
        return redirect(url_for("reportes"))
    except ValueError as exc:
        flash(str(exc), "err")
        return redirect(url_for("venta_nueva"))


@app.route("/ventas/<int:vid>/anular", methods=["POST"])
def venta_anular(vid):
    try:
        with db.transaction() as cur:
            cur.execute("SELECT id FROM ventas WHERE id = %s FOR UPDATE", (vid,))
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
                    (d["producto_id"], d["cantidad"], f"Anulación venta #{vid}"),
                )
            cur.execute("DELETE FROM ventas WHERE id = %s", (vid,))  # detalles: CASCADE
        flash(f"Venta #{vid} anulada; el stock volvió a los productos.", "ok")
    except ValueError as exc:
        flash(str(exc), "err")
    return redirect(request.referrer or url_for("reportes"))


# -------------------------------------------------------------------- reportes

@app.route("/reportes")
def reportes():
    desde = parse_date(request.args.get("desde"))
    hasta = parse_date(request.args.get("hasta"))
    f_producto = to_int(request.args.get("producto_id"))
    f_categoria = to_int(request.args.get("categoria_id"))
    f_marca = to_int(request.args.get("marca_id"))
    f_sabor = to_int(request.args.get("sabor_id"))

    where = []
    params = []
    if desde:
        where.append("v.fecha >= %s")
        params.append(desde)
    if hasta:
        from datetime import timedelta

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
        where.append("p.sabor_id = %s")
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

    movimientos = db.query(
        """
        SELECT m.tipo,
               COUNT(*) AS operaciones,
               COALESCE(SUM(ABS(m.cantidad)), 0) AS unidades
        FROM movimientos_stock m
        JOIN productos p ON p.id = m.producto_id
        WHERE m.tipo IN ('INGRESO', 'AJUSTE')
          AND (%s::date IS NULL OR m.fecha >= %s::date)
          AND (%s::date IS NULL OR m.fecha < %s::date)
          AND (%s::int IS NULL OR p.id = %s::int)
          AND (%s::int IS NULL OR p.categoria_id = %s::int)
          AND (%s::int IS NULL OR p.marca_id = %s::int)
          AND (%s::int IS NULL OR p.sabor_id = %s::int)
        GROUP BY m.tipo
        """,
        (
            desde, desde, hasta, hasta_plus1(hasta),
            f_producto, f_producto, f_categoria, f_categoria,
            f_marca, f_marca, f_sabor, f_sabor,
        ),
    )

    # Últimas ventas (para anular rápido)
    recientes = db.query(
        """
        SELECT v.id, v.fecha, v.total, COUNT(d.id) AS items,
               COALESCE(SUM(d.cantidad), 0) AS unidades
        FROM ventas v
        LEFT JOIN venta_detalles d ON d.venta_id = v.id
        GROUP BY v.id
        ORDER BY v.fecha DESC, v.id DESC
        LIMIT 12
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


def hasta_plus1(hasta):
    if not hasta:
        return None
    from datetime import timedelta

    return hasta + timedelta(days=1)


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
