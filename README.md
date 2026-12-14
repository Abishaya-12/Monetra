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

## Setup and run

From the project directory, create a virtual environment and install dependencies:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Start the app:

```powershell
python run.py
```

Open [http://127.0.0.1:5001](http://127.0.0.1:5001). On a fresh database, complete the three-step onboarding. The email consent screen is a mock; it does not sign in or connect to Gmail. The dashboard can replay **Normal week**, **Slow drain**, and **Shock transfer** in a background thread. The `/metrics` page compares Rules, Isolation Forest, and Hybrid, and retains replay results for side-by-side comparison.

The detector's default risk threshold is `0.8`, configured in `app/config.py` and overridable with `RISK_THRESHOLD` in `.env`. Run the test suite with:

```powershell
python -m pytest
```

To regenerate the synthetic data and launch the app:

```powershell
python scripts/demo.py
```

## Optional integrations

### Telegram alerts

Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_WEBHOOK_SECRET` in `.env`, add a contact with a Telegram chat ID in onboarding, and configure Telegram to send callback updates to `/telegram/webhook` with the matching secret header. Without a bot token, Monetra uses console notifications.

### WhatsApp alerts (Meta Cloud API)

Set `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_VERIFY_TOKEN`, and `WHATSAPP_APP_SECRET` in `.env`. The optional template settings default to `WHATSAPP_TEMPLATE_NAME=monetra_alert`, `WHATSAPP_TEMPLATE_LANGUAGE=en`, and `WHATSAPP_API_VERSION=v21.0`. Create and get Meta approval for a WhatsApp message template named `monetra_alert` in the selected language. It must have five body text variables, in order: transaction direction (`{{1}}`), amount (`{{2}}`), receiver (`{{3}}`), risk score (`{{4}}`), and reason (`{{5}}`), followed by two quick-reply buttons labeled **Block** and **It's me**. The first button maps to the blocked callback and the second to confirmed.

Add a WhatsApp number with its country code (digits only after saving) to a contact during onboarding. When both channels are configured, Monetra prefers WhatsApp for contacts with a WhatsApp number, then falls back to Telegram if that contact has a Telegram chat ID. Otherwise it uses the console.

Configure the Meta webhook callback URL as `https://<public-host>/whatsapp/webhook`, using `WHATSAPP_VERIFY_TOKEN` for verification, and subscribe to the `messages` field. For local testing, run the app with `python run.py`, start a tunnel with `ngrok http 5001`, and use the HTTPS forwarding URL from ngrok plus `/whatsapp/webhook` in the Meta webhook settings. Keep the Meta app secret and access token private; webhook POST requests are verified with `X-Hub-Signature-256`.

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
| WhatsApp delivery | Real Meta Cloud API template delivery when credentials and an approved template are configured | Requires a verified webhook and WhatsApp contact number |
| Gmail ingestion | Optional real read-only Gmail API polling after OAuth setup | The onboarding email Connect step is still a mock |
| Voice escalation | Real Twilio call when configured; otherwise log-only | Default provider logs a text-to-speech message and makes no call |
| Bank emails | Synthetic scenario messages by default | No bank connection is provided |
| Login and onboarding email connection | Simulated | No real login or Gmail connection is built into onboarding |
| Bank hold | Not implemented | Future scope; Monetra cannot block or reverse a bank transaction |

## Limitations

Monetra cannot stop the money or place a bank hold; it can only help shorten the time-to-notice by flagging suspicious activity and alerting a configured contact. The model and sample data are a demonstration, not a guarantee of fraud detection.
