# Authentication and onboarding flow

This document records the implemented flow. Signup, password login, logout,
email verification, per-user onboarding progress, and per-user demo data are
implemented. Verification email is printed to the terminal by default; SMTP
delivery is optional. Onboarding step 1, “Connect your inbox (demo),” is a
simulation and does not access an inbox. See [`routes.py`](../app/routes.py),
[`db.py`](../app/db.py), [`schema.sql`](../app/schema.sql), and
[`onboarding.html`](../app/templates/onboarding.html).

## Target flow

```mermaid
flowchart TD
    A[Signup or login] --> B{Account exists?}
    B -->|No| C[Signup]
    B -->|Yes| D[Login]
    C --> E[Create account and send verification email]
    E --> F[Open one-time verification link]
    D --> G{Credentials valid?}
    G -->|No| D
    G -->|Yes| H{Email verified?}
    F --> I[Mark email verified]
    I --> J[Continue to /]
    H -->|No| K[Show verification-pending page]
    K --> F
    H -->|Yes| J
    J --> L{Onboarding complete?}
    L -->|No| M[Onboarding step 1: Connect your inbox demo simulation]
    M --> N[Onboarding step 2: family contact]
    N --> O[Onboarding step 3: protection confirmation]
    O --> P[Save completion for this user]
    P --> Q[Dashboard]
    L -->|Yes| Q
```

Step 1 remains a mock consent screen unless Gmail connection is separately
implemented. Email verification is account verification and is distinct from
connecting an email inbox.

## Route access policy

The table describes current access. An unverified account can only access the
verification page, verification link, resend action, logout, and public routes.

| Route | Methods | Who can access | Redirect if not allowed |
|---|---|---|---|
| `/signup` | GET, POST | Public | If already logged in, redirect to `/` |
| `/login` | GET, POST | Public | If already logged in, redirect to `/`; unverified credentials → `/verify` |
| `/verify` | GET | Logged-in, unverified | Logged out → `/login`; verified → `/` |
| `/verify/<token>` | GET | Public, with a valid one-time token | No auth redirect; show an invalid/expired-link response if token validation fails |
| `/verify/resend` | POST | Logged-in, unverified | Logged out → `/login`; verified → `/`; resend cooldown → `429` |
| `/logout` | POST | Public | Clear the session and redirect to `/login` |
| `/` | GET | Verified | Logged out → `/login`; unverified → `/verify`; onboarding incomplete → `/onboarding/<step>` |
| `/onboarding/<int:step>` | GET, POST | Verified, onboarding incomplete | Logged out → `/login`; unverified → `/verify`; completed → `/` |
| `/api/dashboard` | GET | Onboarded | JSON `401` when logged out; unverified → `/verify`; JSON `403` before onboarding is complete |
| `/demo/<scenario>` | POST | Onboarded | JSON `401` when logged out; unverified → `/verify`; JSON `403` before onboarding is complete |
| `/metrics` | GET | Onboarded | Logged out → `/login`; unverified → `/verify`; incomplete → `/onboarding/<step>` |
| `/telegram/webhook` | POST | Public; valid Telegram secret header required | No login redirect; reject invalid or missing webhook secret |
| `/whatsapp/webhook` | GET, POST | Public; Meta verification token or valid HMAC signature required | No login redirect; reject failed verification/signature |
| `/health` | GET | Public | No redirect; return health status |

The public webhook and health routes remain reachable without a browser
session; their safeguards are described below.

## Redirect decision order for `/`

Apply these checks in order:

1. **No authenticated user:** redirect to `/login`.
2. **Authenticated, email unverified:** redirect to `/verify`.
3. **Verified, onboarding incomplete:** redirect to the user's saved
   `/onboarding/<step>`.
4. **Onboarding complete:** render that user's dashboard.

When the verification link is opened in the signup session, successful
verification continues through `/` to onboarding or the dashboard. If opened
in a different session, it verifies the account and redirects to `/login`.
Onboarding step and completion are stored on the user record; global
`app_settings` onboarding keys do not grant access.

## Proposed database changes

Use the existing SQLite schema and migration pattern in `app/db.py`; never
store raw passwords or verification tokens.

### `users`

Implemented columns:

| Column | Purpose |
|---|---|
| `id INTEGER PRIMARY KEY AUTOINCREMENT` | Internal user identifier |
| `email TEXT NOT NULL COLLATE NOCASE UNIQUE` | Account email, normalized to lowercase on signup |
| `password_hash TEXT NOT NULL` | Password hash from Werkzeug |
| `email_verified_at TEXT` | UTC timestamp; `NULL` until verified |
| `onboarding_step INTEGER NOT NULL DEFAULT 1` | Current step, constrained to 1–3 |
| `onboarding_completed_at TEXT` | UTC timestamp; `NULL` until step 3 is completed |
| `created_at TEXT NOT NULL` | Account creation time |

The `onboarding_step` and `onboarding_completed_at` fields make progress
per-user. Keep `app_settings` for genuinely application-wide settings.

`contacts`, `transactions`, and `demo_runs` now have a nullable `user_id`
foreign key. Dashboard transactions, alerts, replay operations, replay
history, and alert contact selection are filtered by the logged-in user.
Legacy rows are preserved with a `NULL` owner and are not shown to accounts;
they are not automatically assigned to the first signup. The optional Gmail
poller is not yet connected to an account and its records remain unassigned.

### `email_verification_tokens`

Implemented columns:

| Column | Purpose |
|---|---|
| `id INTEGER PRIMARY KEY` | Token record identifier |
| `user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE` | Token owner |
| `token_hash TEXT NOT NULL UNIQUE` | Hash of the one-time token sent by email |
| `created_at TEXT NOT NULL` | Issued time |
| `expires_at TEXT NOT NULL` | Expiration time |
| `used_at TEXT` | Set when successfully used or superseded; `NULL` while unused |

Tokens are generated with `secrets.token_urlsafe`, stored only as SHA-256
hashes, expire after 24 hours, and are single-use. The resend route allows one
request per user every 60 seconds and invalidates any prior unused token.
Console delivery is the default; setting `SMTP_HOST` selects the SMTP sender.

### Existing data and ownership

The current global onboarding values cannot identify which account owns the
completed setup. Existing rows remain unassigned; they are not silently
claimed by a new account.

Alerts inherit ownership through their transaction. `gmail_processed_messages`
and Gmail-created transactions are still app-level/unassigned until Gmail
authorization and ingestion are associated with an account.

## Routes that must stay public

- **`/telegram/webhook` and `/whatsapp/webhook`:** Meta and Telegram send
  server-to-server callbacks and cannot use a Monetra browser login session.
  Keep the routes internet-reachable, but require the existing Telegram
  secret header and WhatsApp verification-token/HMAC checks before processing
  callbacks.
- **`/health`:** deployment and uptime probes need to check application and
  database availability without creating or maintaining a user session. Keep
  its response minimal and do not include account or transaction data.

“Public” here means no Monetra login cookie is required; it does not mean
webhook requests are trusted without their provider-specific verification.

## Files to add or change

### Added

- `app/templates/signup.html` and `app/templates/login.html` — account screens.
- `tests/test_auth.py` — signup, login, password, session, logout, and secret
  key tests.
- `tests/conftest.py` — test-only session key configuration.

### Changed

- `app/__init__.py` — register auth routes and configure session/auth-related
  settings; requires `SECRET_KEY` outside `FLASK_DEBUG=1`.
- `app/routes.py`, `app/db.py`, and `app/schema.sql` — implement accounts,
  per-user onboarding, data ownership, and migrations.
- `app/alerts.py` and `app/replay.py` — scope contact selection, replay
  transactions, dashboard data, alerts, and run history to the user.
- Dashboard, metrics, and onboarding templates plus
  `app/static/dashboard.css` — add sign-out controls.
- `app/replay.py` and `app/alerts.py` — scope replay and alert routing by user.
- Existing app, onboarding, dashboard, and alert tests — cover session access
  and ownership isolation.
- `.env.example` and `README.md` — document session-key and account behavior.

### Remaining

- Account password-reset/recovery flow.
- Gmail account ownership and per-user processed-message tracking.

## Open questions

1. Should signup be open to anyone, invite-only, or restricted to a configured
   allowlist?
2. How should an administrator claim or migrate legacy rows whose `user_id` is
   `NULL`?
3. How should optional Gmail ingestion and processed-message state be assigned
   to an account?
4. Should `/metrics` synthetic evaluation results and demo replay be available
   to every account, or
   are they global demo/operator features?
5. What session lifetime, CSRF protection, and password recovery behavior are
   required?
