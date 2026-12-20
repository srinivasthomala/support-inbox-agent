"""Serve the local demo database (from scripts/demo_data.py) on http://localhost:8000.

    venv/Scripts/python scripts/serve_demo.py                 # demo.db
    venv/Scripts/python scripts/serve_demo.py live_snapshot.db  # a copy from scripts/snapshot_live.py

The Gmail poller and scheduler stay off, so nothing reaches Gmail, Slack or
Sheets. Sign in with the password in DEMO_DASHBOARD_PASSWORD, or "demo" if
that is not set: this only ever serves local data (made up, or a scrubbed copy).
"""
import os
import sys
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
os.chdir(root)
os.environ["DATABASE_URL"] = "sqlite:///" + (sys.argv[1] if len(sys.argv) > 1 else "./demo.db")  # or a snapshot file
os.environ["POLLER_ENABLED"] = "false"
os.environ["DASHBOARD_PASSWORD"] = os.environ.get("DEMO_DASHBOARD_PASSWORD", "demo")
for secret in ("SLACK_BOT_TOKEN", "GOOGLE_REFRESH_TOKEN", "ANTHROPIC_API_KEY", "CAL_WEBHOOK_SECRET"):
    os.environ[secret] = ""  # the demo server never talks to real services

import uvicorn  # noqa: E402

if __name__ == "__main__":
    uvicorn.run("app.main:app", host="127.0.0.1", port=int(os.environ.get("PORT", "8000")))
