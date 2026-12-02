-- TallySync SQLite schema (v3 - multi-department)
-- Every data table has a `source` column = the department / Tally PC the data came from
-- (e.g. 'accounts', 'purchase', 'store'). Each department's data is kept separate.
-- Created automatically on start. Amount signs follow Tally: negative = Debit, positive = Credit.

PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS company (
    source      TEXT PRIMARY KEY,
    name        TEXT,
    books_from  TEXT,
    from_date   TEXT,
    to_date     TEXT,
    updated_at  TEXT NOT NULL
);

-- ---------------------------------------------------------------- masters
CREATE TABLE IF NOT EXISTS account_groups (
    source     TEXT NOT NULL,
    name       TEXT NOT NULL,
    parent     TEXT,
    synced_at  TEXT NOT NULL,
    PRIMARY KEY (source, name)
);

CREATE TABLE IF NOT EXISTS ledgers (
    source           TEXT NOT NULL,
    name             TEXT NOT NULL,
    parent           TEXT,
    opening_balance  REAL NOT NULL DEFAULT 0,
    closing_balance  REAL NOT NULL DEFAULT 0,
    is_debtor        INTEGER NOT NULL DEFAULT 0,
    is_creditor      INTEGER NOT NULL DEFAULT 0,
    gstin            TEXT,
    pan              TEXT,
    state            TEXT,
    address          TEXT,
    email            TEXT,
    phone            TEXT,
    synced_at        TEXT NOT NULL,
    PRIMARY KEY (source, name)
);
CREATE INDEX IF NOT EXISTS idx_ledgers_parent ON ledgers (source, parent);

CREATE TABLE IF NOT EXISTS stock_groups (
    source     TEXT NOT NULL,
    name       TEXT NOT NULL,
    parent     TEXT,
    synced_at  TEXT NOT NULL,
    PRIMARY KEY (source, name)
);

-- opening_value / closing_value: positive = value of stock held
CREATE TABLE IF NOT EXISTS stock_items (
    source         TEXT NOT NULL,
    name           TEXT NOT NULL,
    parent         TEXT,
    category       TEXT,
    unit           TEXT,
    hsn            TEXT,
    opening_qty    REAL NOT NULL DEFAULT 0,
    opening_value  REAL NOT NULL DEFAULT 0,
    closing_qty    REAL NOT NULL DEFAULT 0,
    closing_value  REAL NOT NULL DEFAULT 0,
    closing_rate   REAL NOT NULL DEFAULT 0,
    synced_at      TEXT NOT NULL,
    PRIMARY KEY (source, name)
);

CREATE TABLE IF NOT EXISTS godowns (
    source     TEXT NOT NULL,
    name       TEXT NOT NULL,
    parent     TEXT,
    synced_at  TEXT NOT NULL,
    PRIMARY KEY (source, name)
);

-- base_type = built-in Tally type (custom "GST Sales" -> "Sales", "Local PO" -> "Purchase Order")
CREATE TABLE IF NOT EXISTS voucher_types (
    source     TEXT NOT NULL,
    name       TEXT NOT NULL,
    parent     TEXT,
    base_type  TEXT,
    synced_at  TEXT NOT NULL,
    PRIMARY KEY (source, name)
);

-- Pending bills (bill-wise outstanding). Snapshot, replaced each masters sync.
CREATE TABLE IF NOT EXISTS bills (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT NOT NULL,
    party      TEXT NOT NULL,
    bill_name  TEXT,
    bill_date  TEXT,
    amount     REAL NOT NULL DEFAULT 0,
    synced_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bills_party ON bills (source, party);

-- ---------------------------------------------------------------- vouchers
-- All voucher types. (source, Tally GUID) is the key, which prevents duplicates.
-- amount = absolute voucher value
CREATE TABLE IF NOT EXISTS vouchers (
    source          TEXT NOT NULL,
    guid            TEXT NOT NULL,
    master_id       INTEGER,
    alter_id        INTEGER NOT NULL DEFAULT 0,
    voucher_date    TEXT NOT NULL,
    voucher_type    TEXT,
    base_type       TEXT,
    voucher_number  TEXT,
    reference       TEXT,
    party_name      TEXT,
    amount          REAL NOT NULL DEFAULT 0,
    narration       TEXT,
    synced_at       TEXT NOT NULL,
    PRIMARY KEY (source, guid)
);
CREATE INDEX IF NOT EXISTS idx_vouchers_base_date ON vouchers (source, base_type, voucher_date);
CREATE INDEX IF NOT EXISTS idx_vouchers_date ON vouchers (source, voucher_date);
CREATE INDEX IF NOT EXISTS idx_vouchers_party ON vouchers (source, party_name);
CREATE INDEX IF NOT EXISTS idx_vouchers_alter ON vouchers (source, alter_id);

-- amount: Tally sign (negative = Dr)
CREATE TABLE IF NOT EXISTS voucher_ledger_entries (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    source  TEXT NOT NULL,
    guid    TEXT NOT NULL,
    ledger  TEXT NOT NULL,
    amount  REAL NOT NULL DEFAULT 0,
    FOREIGN KEY (source, guid) REFERENCES vouchers (source, guid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_vle_guid ON voucher_ledger_entries (source, guid);
CREATE INDEX IF NOT EXISTS idx_vle_ledger ON voucher_ledger_entries (source, ledger);

-- direction: 'in' (stock comes in) / 'out'; qty, rate, amount always positive
CREATE TABLE IF NOT EXISTS voucher_inventory_entries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    source     TEXT NOT NULL,
    guid       TEXT NOT NULL,
    item       TEXT NOT NULL,
    direction  TEXT,
    qty        REAL NOT NULL DEFAULT 0,
    unit       TEXT,
    rate       REAL NOT NULL DEFAULT 0,
    amount     REAL NOT NULL DEFAULT 0,
    godown     TEXT,
    FOREIGN KEY (source, guid) REFERENCES vouchers (source, guid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_vie_guid ON voucher_inventory_entries (source, guid);
CREATE INDEX IF NOT EXISTS idx_vie_item ON voucher_inventory_entries (source, item);

-- ---------------------------------------------------------------- system
-- dept: department key (NULL = general); source: 'server' or 'connector'
CREATE TABLE IF NOT EXISTS sync_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL,
    level       TEXT NOT NULL CHECK (level IN ('info', 'warning', 'error')),
    dept        TEXT,
    source      TEXT NOT NULL,
    message     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sync_logs_created ON sync_logs (created_at);

-- Every upload has a unique batch_id; a retried upload is not applied twice.
CREATE TABLE IF NOT EXISTS sync_batches (
    batch_id     TEXT PRIMARY KEY,
    received_at  TEXT NOT NULL,
    summary      TEXT
);

-- Status values, stored per department as "<key>:<department>"
CREATE TABLE IF NOT EXISTS kv (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

-- Website users. The first user is created from ADMIN_USERNAME / ADMIN_PASSWORD_HASH;
-- after that the password is changed on the "My account" page.
CREATE TABLE IF NOT EXISTS users (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    username       TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash  TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    last_login_at  TEXT
);
