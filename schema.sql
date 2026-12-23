-- Stock Helados — esquema PostgreSQL (idempotente, corre en cada arranque)
-- 9 tablas: categorias, marcas, sabores, productos, producto_sabores,
-- ventas, venta_detalles, movimientos_stock, movimientos_caja

CREATE TABLE IF NOT EXISTS categorias (
    id SERIAL PRIMARY KEY,
    nombre VARCHAR(100) UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS marcas (
    id SERIAL PRIMARY KEY,
    nombre VARCHAR(100) UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS sabores (
    id SERIAL PRIMARY KEY,
    nombre VARCHAR(100) UNIQUE NOT NULL
);

-- Sin sabor_id: la relación producto<->sabor es N:N vía producto_sabores
CREATE TABLE IF NOT EXISTS productos (
    id SERIAL PRIMARY KEY,
    nombre VARCHAR(150) NOT NULL,
    categoria_id INT REFERENCES categorias(id) ON DELETE RESTRICT,
    marca_id INT REFERENCES marcas(id) ON DELETE RESTRICT,
    precio_costo NUMERIC(10,2) NOT NULL DEFAULT 0 CHECK (precio_costo >= 0),
    precio_venta NUMERIC(10,2) NOT NULL DEFAULT 0 CHECK (precio_venta >= 0),
    stock_actual INT NOT NULL DEFAULT 0,
    umbral_minimo INT NULL,
    activo BOOLEAN NOT NULL DEFAULT TRUE
);

-- Cada producto puede tener N sabores
CREATE TABLE IF NOT EXISTS producto_sabores (
    producto_id INT NOT NULL REFERENCES productos(id) ON DELETE CASCADE,
    sabor_id INT NOT NULL REFERENCES sabores(id) ON DELETE CASCADE,
    PRIMARY KEY (producto_id, sabor_id)
);

CREATE TABLE IF NOT EXISTS ventas (
    id SERIAL PRIMARY KEY,
    fecha TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    total NUMERIC(12,2) NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS venta_detalles (
    id SERIAL PRIMARY KEY,
    venta_id INT NOT NULL REFERENCES ventas(id) ON DELETE CASCADE,
    producto_id INT NOT NULL REFERENCES productos(id) ON DELETE RESTRICT,
    cantidad INT NOT NULL CHECK (cantidad > 0),
    precio_unitario NUMERIC(10,2) NOT NULL CHECK (precio_unitario >= 0),
    costo_unitario NUMERIC(10,2) NOT NULL CHECK (costo_unitario >= 0)
);

CREATE TABLE IF NOT EXISTS movimientos_stock (
    id SERIAL PRIMARY KEY,
    producto_id INT NOT NULL REFERENCES productos(id) ON DELETE CASCADE,
    tipo VARCHAR(10) NOT NULL CHECK (tipo IN ('INGRESO', 'AJUSTE', 'VENTA')),
    cantidad INT NOT NULL,
    precio_unitario NUMERIC(10,2) NULL,
    observacion VARCHAR(200) NULL,
    fecha TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Caja / dinero disponible: libro de movimientos con monto firmado.
-- VENTA: +total al registrar, -total al eliminar. REPOSICION: -(cant*costo).
-- AJUSTE: manual (suma, resta o corrección libre). Saldo = SUM(monto).
CREATE TABLE IF NOT EXISTS movimientos_caja (
    id SERIAL PRIMARY KEY,
    tipo VARCHAR(12) NOT NULL CHECK (tipo IN ('VENTA', 'REPOSICION', 'AJUSTE')),
    monto NUMERIC(12,2) NOT NULL,
    referencia VARCHAR(120) NULL,
    observacion VARCHAR(200) NULL,
    fecha TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Migración: bases viejas tenían productos.sabor_id (1 sabor). Se copia a la
-- tabla puente y se elimina la columna. Idempotente: solo corre si existe.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'productos' AND column_name = 'sabor_id'
    ) THEN
        INSERT INTO producto_sabores (producto_id, sabor_id)
        SELECT id, sabor_id FROM productos WHERE sabor_id IS NOT NULL
        ON CONFLICT DO NOTHING;
        ALTER TABLE productos DROP COLUMN sabor_id;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_ventas_fecha ON ventas (fecha);
CREATE INDEX IF NOT EXISTS idx_movimientos_producto_fecha ON movimientos_stock (producto_id, fecha);
CREATE INDEX IF NOT EXISTS idx_movimientos_fecha ON movimientos_stock (fecha);
CREATE INDEX IF NOT EXISTS idx_venta_detalles_venta ON venta_detalles (venta_id);
CREATE INDEX IF NOT EXISTS idx_venta_detalles_producto ON venta_detalles (producto_id);
CREATE INDEX IF NOT EXISTS idx_productos_activo ON productos (activo);
CREATE INDEX IF NOT EXISTS idx_producto_sabores_sabor ON producto_sabores (sabor_id);
CREATE INDEX IF NOT EXISTS idx_movimientos_caja_fecha ON movimientos_caja (fecha);

-- Sin datos precargados: el usuario carga sus propias categorías, marcas y
-- sabores desde la aplicación (alta rápida o pantalla de configuración).
