-- Transferencias Deuna recibidas (webhook MacroDroid) — PostgreSQL
-- Al arrancar, la app ya las crea con SQLModel.metadata.create_all(); este archivo
-- sirve como referencia o para aplicarlo a mano. Es idempotente.

CREATE TABLE IF NOT EXISTS pagos_deuna (
    id                  SERIAL PRIMARY KEY,
    sucursal_id         INTEGER REFERENCES sucursal(id),
    recibido_en         TIMESTAMP NOT NULL DEFAULT NOW(),
    pagador_nombre      VARCHAR(255),
    monto               NUMERIC(10,2),
    cuenta_ultimos4     VARCHAR(4),
    fecha_pago          DATE,
    titulo_raw          TEXT,          -- PostgreSQL guarda UTF-8 (emojis incluidos)
    texto_raw           TEXT,
    body_raw            TEXT,
    hash_dedupe         VARCHAR(64) NOT NULL,
    estado              VARCHAR(20) NOT NULL DEFAULT 'nuevo'
                        CHECK (estado IN ('nuevo','sin_parsear','conciliado','duplicado')),
    pago_id             INTEGER REFERENCES pago(id),
    historial_abono_id  INTEGER REFERENCES historialabono(id),
    sugerido_tipo       VARCHAR(10),
    sugerido_id         INTEGER,
    conciliado_por      INTEGER REFERENCES "user"(id),
    conciliado_en       TIMESTAMP,
    nota                VARCHAR(255),
    created_at          TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_pagos_deuna_sucursal_id ON pagos_deuna (sucursal_id);
CREATE INDEX IF NOT EXISTS ix_pagos_deuna_recibido_en ON pagos_deuna (recibido_en);
CREATE INDEX IF NOT EXISTS ix_pagos_deuna_fecha_pago  ON pagos_deuna (fecha_pago);
CREATE INDEX IF NOT EXISTS ix_pagos_deuna_hash_dedupe ON pagos_deuna (hash_dedupe);
CREATE INDEX IF NOT EXISTS ix_pagos_deuna_estado      ON pagos_deuna (estado);

CREATE TABLE IF NOT EXISTS deuna_heartbeat (
    sucursal_id  INTEGER PRIMARY KEY REFERENCES sucursal(id),
    ultimo       TIMESTAMP NOT NULL DEFAULT NOW(),
    bateria      VARCHAR(10)
);

-- v2: una transferencia puede conciliarse con varios pagos
CREATE TABLE IF NOT EXISTS conciliaciones_deuna (
    id          SERIAL PRIMARY KEY,
    deuna_id    INTEGER NOT NULL REFERENCES pagos_deuna(id),
    tipo        VARCHAR(10) NOT NULL,      -- PAGO | ABONO
    ref_id      INTEGER NOT NULL,          -- pago.id o historialabono.id
    monto       NUMERIC(10,2) NOT NULL DEFAULT 0,
    creado_por  INTEGER REFERENCES "user"(id),
    creado_en   TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_conciliaciones_deuna_deuna_id ON conciliaciones_deuna (deuna_id);
CREATE INDEX IF NOT EXISTS ix_conciliaciones_deuna_ref_id   ON conciliaciones_deuna (ref_id);
-- Los vínculos antiguos (pagos_deuna.pago_id / historial_abono_id) se copian al arrancar la app.
