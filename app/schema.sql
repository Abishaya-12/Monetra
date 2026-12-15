CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL COLLATE NOCASE UNIQUE,
    password_hash TEXT NOT NULL,
    email_verified_at TEXT,
    onboarding_step INTEGER NOT NULL DEFAULT 1
        CHECK (onboarding_step BETWEEN 1 AND 3),
    onboarding_completed_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS email_verification_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email_hash TEXT,
    ip_hash TEXT,
    attempted_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS auth_attempts_email_time_idx
    ON auth_attempts (email_hash, attempted_at);
CREATE INDEX IF NOT EXISTS auth_attempts_ip_time_idx
    ON auth_attempts (ip_hash, attempted_at);

CREATE TABLE IF NOT EXISTS demo_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id),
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
    user_id INTEGER REFERENCES users(id),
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
    delivery_error TEXT,
    delivery_note TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (
            status IN (
                'pending', 'confirmed', 'blocked', 'escalated', 'awaiting_reply'
            )
        )
);

CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER REFERENCES users(id),
    name TEXT NOT NULL,
    telegram_chat_id TEXT,
    whatsapp_number TEXT,
    last_inbound_at TEXT,
    priority INTEGER NOT NULL DEFAULT 1 CHECK (priority > 0),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    UNIQUE (user_id, telegram_chat_id),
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

CREATE TABLE IF NOT EXISTS inbox_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    message_id TEXT NOT NULL,
    sender TEXT NOT NULL DEFAULT '',
    received_at TEXT NOT NULL,
    transaction_id INTEGER REFERENCES transactions(id),
    processed_at TEXT NOT NULL,
    parse_status TEXT NOT NULL CHECK (parse_status IN ('parsed', 'unparsed')),
    UNIQUE (user_id, message_id)
);

CREATE INDEX IF NOT EXISTS inbox_messages_user_processed_idx
    ON inbox_messages (user_id, processed_at DESC);

CREATE TABLE IF NOT EXISTS imap_sync_state (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    last_checked_at TEXT NOT NULL
);
