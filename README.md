# 🍦 Stock Helados

Monolito **Flask + PostgreSQL + Jinja2 + Tailwind (CDN)**, mobile-first, sin login
(sistema básico de uso personal). Listo para **Docker** local y **Railway**.

## Estructura

```
app.py              # rutas + reglas de negocio (ventas, stock ponderado, reportes)
db.py               # conexión psycopg2 + transacciones + init_db idempotente
schema.sql          # 7 tablas + índices (se auto-ejecuta al arrancar, sin datos precargados)
templates/          # UI mobile-first con bottom nav (Productos · Venta · Reportes · Config)
Dockerfile          # imagen de producción (gunicorn, no-root)
docker-compose.yml  # dev local: web + postgres:16
Procfile            # fallback de arranque (Railway usa el Dockerfile)
railway.json        # builder Dockerfile + healthcheck
```

## Correr en local con Docker (recomendado)

```bash
docker compose up --build -d
```

App en **http://localhost:8000**. Las tablas se crean solas (el schema se monta
en el contenedor de Postgres y además la app lo ejecuta al arrancar de forma
idempotente). Para datos de prueba:

```bash
docker compose down -v   # borra volumen y resetea la DB
```

## Correr sin Docker (local)

1. Crear la base:
   ```sql
   CREATE USER helados WITH PASSWORD 'helados';
   CREATE DATABASE helados OWNER helados;
   ```
2. Copiar `.env.example` a `.env` y ajustar `DATABASE_URL`.
3. ```bash
   pip install -r requirements.txt
   python app.py        # http://localhost:8000
   ```

> No hace falta ejecutar `schema.sql` a mano: al arrancar, `init_db()` lo aplica
> (`CREATE TABLE IF NOT EXISTS`). También podés aplicarlo directo:
> `psql "$DATABASE_URL" -f schema.sql`

## Variables de entorno

| Variable | Dónde | Descripción |
|---|---|---|
| `DATABASE_URL` | local + Railway | `postgresql://user:pass@host:port/db` (también acepta `postgres://`) |
| `PORT` | opcional | Si está definida, el `CMD` del Dockerfile bindlea a ese puerto; si no, usa 8000 (`${PORT:-8000}`) |
| `FLASK_DEBUG` | solo dev local | `1` para autoreload; **nunca** activar en producción |

## Desplegar en Railway

1. Subí el repo a GitHub y en Railway: **New Project → Deploy from GitHub repo**.
   Railway detecta el `Dockerfile` (también está `railway.json` fijándolo).
2. Al mismo proyecto: **Provision → PostgreSQL**. Railway inyecta
   `DATABASE_URL` en la web automáticamente (se convierte `postgres://` →
   `postgresql://` sin tocar nada).
3. First deploy: la app crea todas las tablas sola al arrancar (con reintentos
   mientras Postgres termina de subir). No correr SQL manualmente.
4. Opcional: en Settings del servicio web, setear un dominio público
   (**Generate Domain**).

## Reglas de negocio clave

- **⚙️ Configuración:** alta, renombre inline y eliminación de categorías, marcas y
  sabores. Al borrar una opción en uso, los productos se desvinculan
  (`FK → NULL`) en la misma transacción y el aviso indica cuántos quedaron sueltos.
  Las rutas usan un whitelist fijo de tablas (no hay SQL dinámico desde el usuario).
- **🔍 Filtros en Productos:** estado de stock (todos / con stock / sin stock /
  bajo el umbral) + categoría, marca y sabor; todo se aplica al toque
  (auto-submit), los activos se ven como chips removibles y el listado indica
  "X de Y". Combinables con la búsqueda por nombre.

- **Venta (N ítems):** transacción con `SELECT ... FOR UPDATE` por producto;
  valida stock real en DB, guarda `precio_unitario` y `costo_unitario` vigentes,
  descuenta stock y registra `movimientos_stock` tipo `VENTA` (cantidad negativa).
- **Incorporar stock:** costo promedio ponderado
  `(stock × costo + cantidad_nueva × precio) / (stock + cantidad_nueva)`;
  si no había stock previo, el costo pasa a ser el precio unitario nuevo.
- **Ajuste:** cantidad ± con motivo obligatorio (no permite stock negativo);
  puede fijar un nuevo `precio_costo` puntual.
- **Reportes:** rango de fechas + filtros combinables por producto, categoría,
  marca y sabor; ventas totales, unidades, ganancia estimada
  `SUM(cantidad × (precio − costo))`, ranking de más vendidos, resumen de
  INGRESO/AJUSTE y anulación de ventas (devuelve stock).
- Todo el SQL es parametrizado (`%s`); sin hardcodeo de credenciales.
