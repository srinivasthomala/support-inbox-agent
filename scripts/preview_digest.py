"""Preview the weekly digest from a local database without sending anything.

    venv/Scripts/python scripts/preview_digest.py live_snapshot.db              # last full week
    venv/Scripts/python scripts/preview_digest.py demo.db 2026-12-21 out.html   # the week before that Monday

Prints the subject and plain text, and writes the HTML version to a file.
"""
import os
import sys
from datetime import date, timedelta
from pathlib import Path

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
os.chdir(root)
os.environ["DATABASE_URL"] = "sqlite:///" + (sys.argv[1] if len(sys.argv) > 1 else "./demo.db")
os.environ["POLLER_ENABLED"] = "false"

from app import digest  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import session  # noqa: E402

today = date.today()
monday = date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else today - timedelta(days=today.weekday())
out = Path(sys.argv[3] if len(sys.argv) > 3 else "digest_preview.html")

s = get_settings().model_copy(update={"dashboard_url": get_settings().dashboard_url or "https://example.com/dashboard"})
db = session()
try:
    subject, text, html = digest.build(db, s, monday)
finally:
    db.close()
print(f"Subject: {subject}\n\n{text}")
out.write_text(html, encoding="utf-8")
print(f"\nHTML written to {out}")
