-- Order identity, revisions, item IDs and idempotency keys (PostgreSQL 13+).
-- Run BEFORE deploying the new API. Safe to re-run.

-- 0. Pre-check: must return zero rows (the API relies on one order per date + source file).
-- SELECT order_date, source_file, count(*) FROM orders GROUP BY 1, 2 HAVING count(*) > 1;

BEGIN;

-- Defaults keep the previous API version working while the new one rolls out.
ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS order_id   uuid        DEFAULT gen_random_uuid(),
    ADD COLUMN IF NOT EXISTS revision   integer     NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS deleted_at timestamptz;

UPDATE orders SET order_id = gen_random_uuid() WHERE order_id IS NULL;
ALTER TABLE orders ALTER COLUMN order_id SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_order_id ON orders (order_id);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_orders_date_source') THEN
        ALTER TABLE orders
            ADD CONSTRAINT uq_orders_date_source UNIQUE (order_date, source_file);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_orders_revision_positive') THEN
        ALTER TABLE orders
            ADD CONSTRAINT ck_orders_revision_positive CHECK (revision >= 1);
    END IF;
END $$;

ALTER TABLE order_items
    ADD COLUMN IF NOT EXISTS item_id uuid DEFAULT gen_random_uuid();

UPDATE order_items SET item_id = gen_random_uuid() WHERE item_id IS NULL;
ALTER TABLE order_items ALTER COLUMN item_id SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_order_items_item_id ON order_items (item_id);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    caller          varchar(255) NOT NULL,
    idempotency_key uuid         NOT NULL,
    request_hash    varchar(64)  NOT NULL,
    response        json,
    created_at      timestamptz  NOT NULL DEFAULT now(),
    PRIMARY KEY (caller, idempotency_key)
);

COMMIT;
