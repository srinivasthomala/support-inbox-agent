from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # SQLite locally; Postgres (Neon) in production.
    database_url: str = "sqlite:///./support_agent.db"

    # Claude
    anthropic_api_key: str = ""
    agent_model: str = "claude-opus-5-5"
    agent_effort: str = "medium"
    agent_max_steps: int = 8
    agent_deadline_seconds: float = 60.0
    agent_max_output_tokens: int = 16000

    # Store identity used in replies (fictional demo business).
    store_name: str = "Brewline Coffee Co."
    support_signature: str = "Brewline Support"

    # Comma-separated real addresses you control, mapped in order onto the demo
    # customers (John, Leo, Sam, Ana), so test emails you send find their orders.
    demo_customer_emails: str = ""

    # Business rules enforced in code, not by the model.
    refund_window_days: int = 30
    max_emails_per_hour: int = 30  # circuit breaker against mail floods / loops

    # Gmail + Sheets (one Google OAuth client, refresh token from scripts/google_auth.py)
    google_client_id: str = ""
    google_client_secret: str = ""
    google_refresh_token: str = ""
    gmail_poll_seconds: int = 20
    gmail_processed_label: str = "agent-processed"
    sheet_id: str = ""  # Google Sheet that receives one row per email

    # Slack (bot token + signing secret for the interactive Approve/Reject buttons)
    slack_bot_token: str = ""
    slack_signing_secret: str = ""
    slack_channel_id: str = ""

    # Read-only client dashboard at /dashboard. Off (404) until a password is set.
    dashboard_password: str = ""

    # Turn the Gmail poller on (off in tests and local dev unless configured).
    poller_enabled: bool = False

    # --- Agent 2: lead follow-up -------------------------------------------------
    # Wholesale enquiries arrive at the same Gmail inbox through a plus alias,
    # e.g. brewline.support+wholesale@gmail.com. Gmail delivers it to the same
    # inbox; the poller routes it to the lead agent by that tag (and every later
    # message in the thread by its thread id). Empty turns the lead agent off.
    leads_inbox_tag: str = "wholesale"
    leads_signature: str = "Brewline Wholesale"
    booking_url: str = ""  # e.g. a Cal.com event for a 15-minute wholesale call
    cal_webhook_secret: str = ""  # Cal.com webhook secret; marks leads as booked
    slack_leads_channel_id: str = ""  # defaults to slack_channel_id
    leads_sheet_tab: str = "Leads"  # tab in SHEET_ID, created on first use

    # Follow-ups, counted from the agent's last message when the lead goes quiet.
    followup_1_days: float = 2.0
    followup_2_days: float = 3.0  # after the first follow-up
    close_after_days: float = 4.0  # after the second follow-up
    scheduler_poll_seconds: int = 30

    # Safety limits per lead (enforced in code before every model run).
    lead_max_runs: int = 10
    lead_max_cost_usd: float = 1.00
    lead_max_emails_per_day: int = 4
    max_leads_per_hour: int = 20
    lead_agent_max_steps: int = 8
    lead_agent_deadline_seconds: float = 90.0

    # Claude Opus 5.5 list prices, USD per million tokens, for cost per lead.
    price_input_per_mtok: float = 4.0
    price_output_per_mtok: float = 20.0

    # --- Client home ----------------------------------------------------------------
    # "Request a new agent" goes to Srinivas: Slack (this channel, else the main
    # one) and, if set, an email from the Brewline inbox to this address.
    slack_requests_channel_id: str = ""
    owner_notify_email: str = ""

    # --- Weekly digest ----------------------------------------------------------------
    # Every Monday at 9:00 (DIGEST_TIMEZONE) the owner gets last week's numbers by
    # email, from the Brewline inbox. Off until DIGEST_TO is set.
    digest_to: str = ""
    digest_timezone: str = "UTC"
    dashboard_url: str = ""  # linked from the digest, e.g. https://<app>.fly.dev/dashboard

    @property
    def sync_database_url(self) -> str:
        url = self.database_url
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        if url.startswith("postgresql://"):
            url = "postgresql+psycopg2://" + url[len("postgresql://"):]
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()
