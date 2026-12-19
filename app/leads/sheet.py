"""The "Leads" tab in the Google Sheet: one row per lead, updated in place.

The row is found by the lead id in column A, so the sheet always shows each
lead's latest state (score, status, follow-ups) instead of a growing log.
Values are written RAW: text from an email can never become a formula.
"""
from __future__ import annotations

import json
from typing import Protocol

from app.leads.models import Lead

COLUMNS = [
    ("Lead", lambda l: f"L-{l.id}"),
    ("First contact (UTC)", lambda l: l.created_at.strftime("%Y-%m-%d %H:%M") if l.created_at else ""),
    ("Name", lambda l: l.contact_name),
    ("Email", lambda l: l.email),
    ("Business", lambda l: l.business_name or ""),
    ("Type", lambda l: l.business_type or ""),
    ("Location", lambda l: l.location or ""),
    ("kg a week", lambda l: f"{l.kg_per_week:g}" if l.kg_per_week is not None else ""),
    ("Coffees", lambda l: l.coffees or ""),
    ("Roast", lambda l: l.roast or ""),
    ("Grind", lambda l: l.grind or ""),
    ("Start", lambda l: l.start_date or ""),
    ("Score", lambda l: l.score),
    ("Why", lambda l: "; ".join(json.loads(l.score_reasons or "[]"))),
    ("Status", lambda l: STATUS_WORDS.get(l.status, l.status) if l.status != "closed"
     else CLOSED_WORDS.get(l.closed_reason or "", "Closed")),
    ("Follow-ups sent", lambda l: str(l.followups_total)),
    ("Notes", lambda l: l.notes or ""),
]

STATUS_WORDS = {
    "new": "New", "waiting_on_lead": "Waiting for their reply", "waiting_approval": "Waiting for your approval",
    "with_person": "With a person", "booked": "Call booked",
}
CLOSED_WORDS = {"no_reply": "Closed, no reply", "not_a_lead": "Not a lead"}


def row_for(lead: Lead) -> list[str]:
    return [str(fn(lead)) for _, fn in COLUMNS]


class LeadSheet(Protocol):
    def upsert(self, lead: Lead) -> None: ...


class FakeLeadSheet:
    def __init__(self):
        self.rows: dict[str, list[str]] = {}
        self.writes = 0

    def upsert(self, lead: Lead) -> None:
        row = row_for(lead)
        self.rows[row[0]] = row
        self.writes += 1


class GoogleLeadSheet:
    def __init__(self, s):
        from googleapiclient.discovery import build

        from app.integrations.google import credentials

        self.svc = build("sheets", "v4", credentials=credentials(s), cache_discovery=False)
        self.sheet_id = s.sheet_id
        self.tab = s.leads_sheet_tab
        self._ensure_tab()

    def _range(self, a1: str) -> str:
        return f"'{self.tab}'!{a1}"

    def _ensure_tab(self) -> None:
        meta = self.svc.spreadsheets().get(spreadsheetId=self.sheet_id, fields="sheets.properties.title").execute()
        titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
        if self.tab not in titles:
            # Added at the end, so the support agent's first tab stays first.
            self.svc.spreadsheets().batchUpdate(
                spreadsheetId=self.sheet_id,
                body={"requests": [{"addSheet": {"properties": {"title": self.tab}}}]},
            ).execute()
        first = self.svc.spreadsheets().values().get(spreadsheetId=self.sheet_id, range=self._range("A1:A1")).execute()
        if not first.get("values"):
            self.svc.spreadsheets().values().update(
                spreadsheetId=self.sheet_id, range=self._range("A1"), valueInputOption="RAW",
                body={"values": [[name for name, _ in COLUMNS]]},
            ).execute()

    def upsert(self, lead: Lead) -> None:
        row = row_for(lead)
        ids = self.svc.spreadsheets().values().get(
            spreadsheetId=self.sheet_id, range=self._range("A:A")).execute().get("values", [])
        for i, cell in enumerate(ids, start=1):
            if cell and cell[0] == row[0]:
                self.svc.spreadsheets().values().update(
                    spreadsheetId=self.sheet_id, range=self._range(f"A{i}"), valueInputOption="RAW",
                    body={"values": [row]},
                ).execute()
                return
        self.svc.spreadsheets().values().append(
            spreadsheetId=self.sheet_id, range=self._range("A1"), valueInputOption="RAW",
            insertDataOption="INSERT_ROWS", body={"values": [row]},
        ).execute()
