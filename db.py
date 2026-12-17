"""Capa de acceso a PostgreSQL (psycopg2) para Stock Helados.

Todas las consultas usan parámetros %s (psycopg2) — nunca strings concatenados.
DATABASE_URL se lee del entorno (Railway la inyecta automáticamente).
"""

import os
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg2
from psycopg2.extras import RealDictCursor

BASE_DIR = Path(__file__).resolve().parent

DEFAULT_URL = "postgresql://helados:helados@localhost:5432/helados"


def dsn():
    url = os.environ.get("DATABASE_URL", "").strip() or DEFAULT_URL
    # Railway / algunos providers entregan "postgres://"; psycopg2 prefiere "postgresql://"
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    return url


def get_conn():
    return psycopg2.connect(dsn())


@contextmanager
def transaction():
    """Cursor dentro de una transacción: COMMIT al salir bien, ROLLBACK ante excepción."""
    conn = get_conn()
    try:
        with conn:  # commit/rollback automático
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                yield cur
    finally:
        conn.close()


def query(sql, params=()):
    conn = get_conn()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    finally:
        conn.close()


def query_one(sql, params=()):
    rows = query(sql, params)
    return rows[0] if rows else None


def init_db():
    """Ejecuta schema.sql (idempotente: CREATE ... IF NOT EXISTS)."""
    sql = (BASE_DIR / "schema.sql").read_text(encoding="utf-8")
    conn = get_conn()
    try:
        with conn:
            conn.cursor().execute(sql)
    finally:
        conn.close()


def bootstrap_db(retries=20, delay=2):
    """Crea las tablas al arrancar, reintentando si Postgres todavía no responde
    (útil en Railway / docker compose al primer despliegue)."""
    last_error = None
    for _ in range(retries):
        try:
            init_db()
            return True
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(delay)
    raise RuntimeError(f"No se pudo inicializar la base de datos: {last_error}")
