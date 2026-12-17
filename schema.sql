-- Stock Helados — esquema PostgreSQL (idempotente)
-- 7 tablas mínimas: categorias, marcas, sabores, productos, ventas,
-- venta_detalles, movimientos_stock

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

CREATE TABLE IF NOT EXISTS productos (
    id SERIAL PRIMARY KEY,
    nombre VARCHAR(150) NOT NULL,
    categoria_id INT REFERENCES categorias(id) ON DELETE RESTRICT,
    marca_id INT REFERENCES marcas(id) ON DELETE RESTRICT,
    sabor_id INT REFERENCES sabores(id) ON DELETE RESTRICT,
    precio_costo NUMERIC(10,2) NOT NULL DEFAULT 0 CHECK (precio_costo >= 0),
    precio_venta NUMERIC(10,2) NOT NULL DEFAULT 0 CHECK (precio_venta >= 0),
    stock_actual INT NOT NULL DEFAULT 0,
    umbral_minimo INT NULL,
    activo BOOLEAN NOT NULL DEFAULT TRUE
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

CREATE INDEX IF NOT EXISTS idx_ventas_fecha ON ventas (fecha);
CREATE INDEX IF NOT EXISTS idx_movimientos_producto_fecha ON movimientos_stock (producto_id, fecha);
CREATE INDEX IF NOT EXISTS idx_movimientos_fecha ON movimientos_stock (fecha);
CREATE INDEX IF NOT EXISTS idx_venta_detalles_venta ON venta_detalles (venta_id);
CREATE INDEX IF NOT EXISTS idx_venta_detalles_producto ON venta_detalles (producto_id);
CREATE INDEX IF NOT EXISTS idx_productos_activo ON productos (activo);

-- Datos base para arrancar rápido (idempotente)
INSERT INTO categorias (nombre) VALUES
    ('Palito de agua'), ('Palito de crema'), ('Bombón'), ('Postre'), ('Conejo'), ('Tubo')
ON CONFLICT (nombre) DO NOTHING;

INSERT INTO marcas (nombre) VALUES
    ('Arcor'), ('Frigor'), ('Grido'), ('Artesanal'), ('Trentadue'), ('Nobsa')
ON CONFLICT (nombre) DO NOTHING;

INSERT INTO sabores (nombre) VALUES
    ('Frutilla'), ('Chocolate'), ('Dulce de leche'), ('Vainilla'), ('Limón'), ('Cookies')
ON CONFLICT (nombre) DO NOTHING;
