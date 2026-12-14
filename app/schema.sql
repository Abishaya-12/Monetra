CREATE TABLE IF NOT EXISTS demo_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scenario TEXT NOT NULL,
    risk_threshold REAL NOT NULL DEFAULT 0.8
        CHECK (risk_threshold BETWEEN 0 AND 1),
    precision REAL,
    recall REAL,
    detection_delay REAL,
    status TEXT NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'completed', 'failed')),
    started_at TEXT NOT NULL,
    completed_at TEXT,
    error TEXT
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    amount REAL NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('credit', 'debit')),
    receiver TEXT NOT NULL,
    account_last4 TEXT NOT NULL CHECK (length(account_last4) = 4),
    risk_score REAL NOT NULL DEFAULT 0 CHECK (risk_score BETWEEN 0 AND 1),
    risk_reason TEXT NOT NULL DEFAULT '',
    scenario TEXT NOT NULL DEFAULT 'live',
    demo_run_id INTEGER
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_id INTEGER NOT NULL REFERENCES transactions(id),
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'confirmed', 'blocked', 'escalated'))
);

CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    telegram_chat_id TEXT UNIQUE,
    whatsapp_number TEXT,
    priority INTEGER NOT NULL DEFAULT 1 CHECK (priority > 0),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    CHECK (
        (telegram_chat_id IS NOT NULL AND length(trim(telegram_chat_id)) > 0)
        OR whatsapp_number IS NOT NULL
    ),
    CHECK (
        whatsapp_number IS NULL OR (
            length(whatsapp_number) BETWEEN 8 AND 15
            AND whatsapp_number NOT GLOB '*[^0-9]*'
        )
    )
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gmail_processed_messages (
    message_id TEXT PRIMARY KEY,
    processed_at TEXT NOT NULL
);
