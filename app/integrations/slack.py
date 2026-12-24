"""Slack: escalations and approvals with Approve / Reject buttons.

Two kinds of approval share one Slack app (Slack allows one interactivity URL
per app): refunds from the support inbox agent and discount or custom-quote
offers from the lead follow-up agent. Button clicks come back to
POST /slack/actions, which verifies Slack's request signature before doing
anything (see app/main.py).
"""
from __future__ import annotations

from slack_sdk import WebClient

from app.config import Settings

# kind: (approve action id, reject action id, approve label, confirm title, confirm text)
BUTTONS = {
    "refund": ("approve_refund", "reject_refund", "Approve refund", "Issue this refund?",
               "The customer is emailed right away."),
    "quote": ("approve_quote", "reject_quote", "Approve offer", "Send this offer?",
              "The lead is emailed the offer right away."),
}
# A third choice, for when the approver can't tell: (action id, label)
EXTRA_BUTTON = {"refund": ("ask_refund_proof", "Ask for proof")}


class SlackNotifier:
    def __init__(self, s: Settings, channel: str | None = None):
        self.client = WebClient(token=s.slack_bot_token)
        self.channel = channel or s.slack_channel_id

    def post_approval(self, approval_id: int, text: str, kind: str = "refund") -> str | None:
        approve_id, reject_id, label, title, confirm = BUTTONS[kind]
        extra = [{"type": "button", "action_id": action_id, "value": str(approval_id),
                  "text": {"type": "plain_text", "text": extra_label}}
                 for action_id, extra_label in [EXTRA_BUTTON[kind]]] if kind in EXTRA_BUTTON else []
        resp = self.client.chat_postMessage(
            channel=self.channel,
            text=text,
            blocks=[
                {"type": "section", "text": {"type": "mrkdwn", "text": text}},
                {
                    "type": "actions",
                    "elements": [
                        {
                            "type": "button", "style": "primary", "action_id": approve_id,
                            "value": str(approval_id), "text": {"type": "plain_text", "text": label},
                            "confirm": {
                                "title": {"type": "plain_text", "text": title},
                                "text": {"type": "mrkdwn", "text": confirm},
                                "confirm": {"type": "plain_text", "text": "Approve"},
                                "deny": {"type": "plain_text", "text": "Cancel"},
                            },
                        },
                        *extra,
                        {
                            "type": "button", "style": "danger", "action_id": reject_id,
                            "value": str(approval_id), "text": {"type": "plain_text", "text": "Reject"},
                        },
                    ],
                },
            ],
        )
        return resp["ts"]

    def post_escalation(self, text: str) -> None:
        self.client.chat_postMessage(channel=self.channel, text=text)

    def update_approval(self, ts: str | None, text: str) -> None:
        if ts:
            # Replace the buttons with the decision so nobody clicks twice.
            self.client.chat_update(
                channel=self.channel, ts=ts, text=text,
                blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text}}],
            )
        else:
            self.post_escalation(text)


def slack_escape(text: str) -> str:
    """Untrusted text (an email, a form) must not ping @channel or forge links in Slack."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
