# Monetra

Older adults can lose money when small, repeated scam debits go unnoticed for days; Monetra aims to shorten that time-to-notice by highlighting unusual transaction patterns and notifying a trusted contact.

## Architecture

```mermaid
flowchart LR
    E["Email source<br/>Synthetic by default<br/>Optional Gmail read-only"] --> P["Parser"]
    P --> F["Rolling transaction features"]
    F --> I["Isolation Forest"]
    F --> R["Rules guard"]
    I --> H["Hybrid decision<br/>higher risk; either may flag"]
    R --> H
    H --> D[("SQLite<br/>transactions, alerts, runs")]
    D --> A["Alerts"]
    A --> T["Telegram / Console"]
    A --> V["Voice provider<br/>Log / optional Twilio"]
    D --> W["Flask dashboard<br/>metrics and run history"]
```

## Account and onboarding flow

```mermaid
flowchart TD
    A[Sign up or sign in] --> B{Account email verified?}
    B -->|No| C[Verification page]
    C --> D{Email delivery}
    D -->|Default| E[Link printed in application console]
    D -->|SMTP configured| F[Link sent by email]
    E --> G[Open one-time link<br/>Expires after 24 hours]
    F --> G
    G --> H{Onboarding complete?}
    B -->|Yes| H
    H -->|No| I[Step 1: Connect your inbox demo]
    I --> J[Step 2: Add family contact]
    J --> K[Step 3: Protection is ON]
    K --> L[Dashboard]
    H -->|Yes| L
```

Email verification is distinct from the inbox simulation in onboarding. The
inbox step does not connect to Gmail or read email.

## Setup and run

From the project directory, create a virtual environment and install dependencies:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Set `SECRET_KEY` in `.env` to a private, persistent random value. Generate one
with:

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

Copy the output into `SECRET_KEY=`. `FLASK_DEBUG=1` enables the temporary
per-run fallback for local development; it invalidates sessions whenever the
app restarts. For deployment, use `FLASK_DEBUG=0` and a persistent secret key.

Start the app:

```powershell
python run.py
```

Open [http://127.0.0.1:5002](http://127.0.0.1:5002), create an account, and open the one-time verification link delivered by SMTP or printed in the terminal by default. Then complete the three-step onboarding. Step 1, **Connect your inbox (demo)**, is clearly a simulation and does not connect to Gmail. The dashboard can replay **Normal week**, **Slow drain**, and **Shock transfer** in a background thread. The `/metrics` page compares Rules, Isolation Forest, and Hybrid, and retains replay results for side-by-side comparison.

Emails are normalized to lowercase and passwords must be at least 10 characters. Verification links expire after 24 hours and can be used once; resending is limited to once per minute. By default, `ConsoleEmailSender` does not send email: the verification page directs you to the application terminal, where the link is printed immediately. To deliver verification links by email, configure SMTP below.

Browser POST requests require a CSRF token; the Telegram and WhatsApp webhooks instead validate their provider secrets/signatures. Session cookies are HttpOnly and SameSite=Lax, and Secure outside debug mode. Login and signup are limited to five failed attempts per email and IP in a rolling 15-minute window.

Contacts, transactions, alerts, and replay history created for an account are scoped to that user. Existing database rows are preserved but remain unassigned and are not shown in user dashboards. Optional Gmail ingestion is not yet linked to an account; parsed Gmail rows remain unassigned.

The detector's default risk threshold is `0.8`, configured in `app/config.py` and overridable with `RISK_THRESHOLD` in `.env`. Run the test suite with:

```powershell
python -m pytest
```

To regenerate the synthetic data and launch the app:

```powershell
python scripts/demo.py
```

## Optional integrations

### Verification email (Brevo or SMTP)

To send verification emails through Brevo, set `BREVO_API_KEY` and `EMAIL_FROM` in `.env`. Monetra posts messages to Brevo's transactional email API. If Brevo is not configured, Monetra uses SMTP when `SMTP_HOST` is set; configure `SMTP_PORT` and `SMTP_FROM_EMAIL`, and optionally set `SMTP_USERNAME` and `SMTP_PASSWORD` together. `SMTP_USE_TLS=1` enables STARTTLS. If neither provider is configured, verification links are printed to the application terminal. Keep provider credentials private. Email verification is required before onboarding and dashboard access.

For demos only, set `DEMO_AUTOVERIFY=1` to skip email delivery and mark new accounts verified. It is off by default; do not enable it in production.

### Admin alert contacts

Set `ADMIN_EMAILS` in `.env` to a comma-separated allowlist of verified account emails. These accounts can manage multiple WhatsApp alert contacts for their own account from **Manage alert contacts** on the dashboard. Contacts are notified in priority order: the first receives the alert immediately, each next contact is tried after the response timeout, and a response stops further escalation. Leave the setting empty to disable admin contact management.

### Telegram alerts

Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_WEBHOOK_SECRET` in `.env` to enable the optional Telegram fallback field during onboarding. Configure Telegram to send callback updates to `/telegram/webhook` with the matching secret header. The Telegram code remains available, but WhatsApp is the primary alert channel.

### WhatsApp alerts (Meta Cloud API)

Set `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_VERIFY_TOKEN`, and `WHATSAPP_APP_SECRET` in `.env`. The optional template settings default to `WHATSAPP_TEMPLATE_NAME=monetra_alert`, `WHATSAPP_TEMPLATE_LANGUAGE=en`, and `WHATSAPP_API_VERSION=v21.0`. Create and get Meta approval for a WhatsApp message template named `monetra_alert` in the selected language. It must have five body text variables, in order: transaction direction (`{{1}}`), amount (`{{2}}`), receiver (`{{3}}`), risk score (`{{4}}`), and reason (`{{5}}`), followed by two quick-reply buttons labeled **Block** and **It's me**. The first button maps to the blocked callback and the second to confirmed.

Add a WhatsApp number with its country code (digits only) to a contact during onboarding. WhatsApp is the primary channel. If the contact has messaged Monetra in the last 24 hours, alerts are sent as interactive messages with **Block** and **It's me** buttons. Otherwise, Monetra sends the approved `WHATSAPP_TEMPLATE_NAME` template. If WhatsApp is unavailable, configured Telegram contacts can be used as a fallback.

To test delivery, open **WhatsApp test** from the dashboard and send the preview to a saved WhatsApp contact who has opted in. This sends a real approved template through Meta Cloud API; it creates a clearly labelled test alert but does not make a bank transaction. The quick-reply status updates work when the signed webhook below is configured.

Configure the Meta webhook callback URL as `https://<public-host>/whatsapp/webhook`, using `WHATSAPP_VERIFY_TOKEN` for verification, and subscribe to the `messages` field. For local testing, run the app with `python run.py`, start a tunnel with `ngrok http 5002`, and use the HTTPS forwarding URL from ngrok plus `/whatsapp/webhook` in the Meta webhook settings. Keep the Meta app secret and access token private; webhook POST requests are verified with `X-Hub-Signature-256`.

### Voice calls with Twilio

Voice escalation defaults to `VOICE_PROVIDER=log`, which logs the message instead of placing a call. To enable Twilio, set `VOICE_PROVIDER=twilio` and provide `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`, and `TWILIO_TO_NUMBER`. The call uses a short spoken message; the configured `TWILIO_TO_NUMBER` is the call recipient.

### Optional read-only Gmail ingestion

Synthetic scenarios remain the default. To enable Gmail polling:

1. In Google Cloud, enable the Gmail API and create an OAuth client ID for a **Desktop app**.
2. Save the downloaded OAuth client file as `credentials.json` in the project directory (or set `GMAIL_CREDENTIALS_FILE`). Keep it out of source control.
3. Install dependencies from `requirements.txt`, then run `python -m app.gmail_ingestion` once to complete Google's local OAuth flow. This requests only `gmail.readonly` and writes the OAuth token to `token.json` (or `GMAIL_TOKEN_FILE`); the token file is git-ignored.
4. Set `GMAIL_INGESTION_ENABLED=1`. Optionally set `GMAIL_QUERY` to a Gmail search query that limits messages to your bank alerts and `GMAIL_POLL_INTERVAL_SECONDS` to adjust polling cadence. Restart Monetra.

The ingestion worker fetches plain-text message parts, passes only subject/body/timestamp to the parser, and discards the message after parsing. SQLite stores extracted transaction fields and processed Gmail message IDs only; email bodies and subjects are not logged or stored. The onboarding Connect button remains a simulation and does not start Gmail ingestion.

## Threshold experiment

Run the Isolation Forest threshold sweep over the normal-week, slow-drain, and shock-transfer scenarios:

```powershell
python experiments/threshold_sweep.py
```

It evaluates thresholds from `0.50` to `0.95` in `0.05` increments, writes precision, recall, F1, false alarms per week, and detection delay to `docs/threshold_sweep.csv`, and saves the precision-recall plot to `docs/threshold_curve.png`.

## Real vs Simulated

| Area | What works | Boundary |
| --- | --- | --- |
| Parsing, features, model, database, dashboard | Real local processing and SQLite persistence | Demo data is synthetic unless Gmail ingestion is separately enabled |
| Telegram delivery | Real when bot token, webhook secret, and contact are configured | No message is sent without those credentials |
| WhatsApp delivery | Real through Meta Cloud API or the Twilio WhatsApp sandbox when the selected provider is configured | Meta requires an approved template outside its 24-hour messaging window; Twilio sandbox replies use text (`1` / `2`) instead of buttons |
| Gmail ingestion | Optional real read-only Gmail API polling after OAuth setup | The onboarding inbox step is still a simulation |
| Voice escalation | Real Twilio call when configured; otherwise log-only | Default provider logs a text-to-speech message and makes no call |
| Bank emails | Synthetic scenario messages by default | No bank connection is provided |
| Account signup, password login, logout, and email verification | Real local accounts, password hashes, and single-use verification tokens; SMTP delivers verification emails when configured | By default, the verification link is printed to the application console; password recovery is not implemented |
| Onboarding inbox step | Simulated | “Connect your inbox (demo)” does not authenticate, connect to Gmail, or read email |
| Bank hold | Not implemented | Future scope; Monetra cannot block or reverse a bank transaction |

## Limitations

Monetra cannot stop the money or place a bank hold; it can only help shorten the time-to-notice by flagging suspicious activity and alerting a configured contact. The model and sample data are a demonstration, not a guarantee of fraud detection.
