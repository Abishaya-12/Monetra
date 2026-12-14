# Monetra

Monetra is a local transaction-monitoring demo. It parses synthetic bank alerts,
scores transaction patterns, and presents replayable scenarios in a Flask
dashboard.

## Setup

From the project directory, create and activate a virtual environment, then
install dependencies:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

The `.env` file is optional. Defaults use a local SQLite database, port `5001`,
a `0.15` second replay interval, console alert delivery, and a 20 second alert
response timeout. Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_WEBHOOK_SECRET` in
`.env` to configure Telegram delivery and authenticated callback handling.

## Run the dashboard

```powershell
python run.py
```

Open [http://127.0.0.1:5001](http://127.0.0.1:5001). The dashboard shows recent
transactions, risk scores, alerts, and a Chart.js risk timeline. Use **Normal
week**, **Slow drain**, or **Shock transfer** to replay a scenario; replay runs
in a background thread and the timeline updates while it runs.

Visit [http://127.0.0.1:5001/metrics](http://127.0.0.1:5001/metrics) to compare
the Isolation Forest with the rule baseline. The same results are available in
the terminal with:

```powershell
python evaluate.py
```

## One-command demo

```powershell
python scripts/demo.py
```

This regenerates the bundled synthetic scenario files and starts the dashboard.
The demo data is synthetic; it does not connect to a real bank account.

## Tests

```powershell
python -m unittest discover -s tests -v
```
