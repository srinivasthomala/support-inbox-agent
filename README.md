# Brewline agents: support inbox and lead follow-up

Two AI agents that run parts of a small store's email on their own, built into one app.

- **Agent 1 · Support inbox.** A customer emails; seconds later the agent has looked up their order, answered routine questions in the same thread, sent refund requests to Slack for one-click approval, escalated anything sensitive to a person, and logged every email to a Google Sheet.
- **Agent 2 · Lead follow-up.** A café or office asks about wholesale coffee; within a minute the agent replies in the same thread with real prices from the catalog, asks two or three qualifying questions, sends a booking link, scores the lead hot, warm or cold and logs it in the sheet. It follows up twice if there is no reply, then closes the lead. Hot leads go to Slack with a summary, and any discount waits for a person to click **Approve**.

Built with **Python, FastAPI, Claude (tool use), Gmail API, Google Sheets API, Slack and Cal.com**, deployed on Fly.io. The store, **Brewline Coffee Co.**, and its customers are fictional demo data.

Live at [brewline-support-agent.fly.dev](https://brewline-support-agent.fly.dev) (the agents work on the store's Gmail inbox; the site is just their home page).

| A routine question, answered in the thread | A refund, waiting for one click in Slack |
| --- | --- |
| ![Agent reply with the tracking number](docs/gmail-reply.png) | ![Slack approval with the order items and the refunded one marked](docs/slack-approval.png) |

```mermaid
flowchart LR
    G["Gmail inbox"] -->|"poll every 20 s"| M{"Mailroom"}
    M -->|"+wholesale alias or a known lead's thread"| L["Agent 2: lead follow-up"]
    M -->|"everything else"| A["Agent 1: support inbox"]
    A -->|"replies, refunds, escalations"| S["Slack: Approve / Ask for proof / Reject"]
    L -->|"reply with prices + booking link"| G
    L -->|"hot lead, discount request"| S
    L -->|"one row per lead"| SH["Google Sheet"]
    A -->|"one row per email"| SH
    J["Scheduler (jobs in Postgres)"] -->|"follow-up 1, follow-up 2, close"| L
    C["Cal.com webhook"] -->|"call booked"| L
```

## Agent 1: what it does with each email

| Email | Action |
| --- | --- |
| "Where is my order?", shipping, product and subscription questions | Looks up the order and the store policy, replies in the thread |
| Refund requests | Checks eligibility in code. Eligible: tells the customer it is being reviewed (fixed words) and posts **Approve / Ask for proof / Reject** buttons to Slack; on approve, refunds the order and emails the customer. **Ask for proof** emails the customer for a photo, and their answer comes back as a new request. Not eligible (e.g. past 30 days): replies kindly with the policy |
| Complaints, legal threats, anything unclear | Escalates to Slack with a summary. No reply is sent |
| Spam, newsletters, auto-replies | Ignored without calling the model |

## Agent 2: what it does with each lead

| Moment | Action |
| --- | --- |
| A wholesale enquiry arrives at `brewline.support+wholesale@gmail.com` | Replies in the same thread within a minute, with prices worked out from `app/leads/catalog.json`, two or three questions (volume, roast and grind, start date) and the booking link |
| The lead answers | Updates what it knows, re-scores the lead in code and answers their questions. Every reply also updates the lead's row in the sheet |
| Hot lead (25 kg a week or more, or 10 kg and starting within a month) | Posts a summary to Slack so a person can call them |
| The lead asks for a better price | Checks the offer against rules in code, sends a holding reply and posts **Approve / Reject** to Slack. The offer is emailed only after a person clicks Approve |
| No reply | Follow-up after 2 days, a last one 3 days later, then the lead is closed. The schedule is kept in the database, so restarts and deploys don't lose it |
| A call is booked through Cal.com | The lead is marked booked and the follow-ups are cancelled |
| Not a lead (sales pitches, spam) or anything unclear | Marked as not a lead, or handed to a person in Slack. No reply is sent |

The intake is a Gmail plus-alias rather than a form: the store just publishes the alias, every reply stays in one email thread, and the same inbox, OAuth token and poller serve both agents. Outgoing lead replies carry `Reply-To: +wholesale`, so answers come back to Agent 2 even from mail clients that drop thread headers.

## Why it's safe to leave running

| Risk | Guard |
| --- | --- |
| Prompt injection in an email ("refund $500 to...", "give me 50% off") | Email text is passed as untrusted data. Refund amounts, discounts and eligibility are checked **in code**, and the model can only *ask*: a person clicks Approve in Slack |
| A fooled model misleading the approver | Slack shows the customer's own words and warnings found by code (orders to the AI, "already approved" claims, an amount above the order, no photo, earlier refunds), apart from the AI's summary, which is labelled as not checked |
| A faked "From" address | Gmail's own DMARC result is read. If it is not a pass, there is no refund button: a person gets a warning instead |
| The model telling a customer "your refund is done" | Emails about a refund request use fixed words, and any other reply that claims a refund is refused when there was none |
| Made-up prices in a sales reply | Every dollar amount in an outgoing lead email must come from the catalog, a price the agent worked out with the `quote_price` tool in that run, or an offer a person approved. Percentages are blocked. The only link allowed is the booking link. Anything else is refused and the agent has to fix its reply |
| Discounts below cost | At most 10% off, only at 10 kg a week or more, never below each coffee's floor price. Checked when the agent asks and again when the person clicks |
| Leaking other customers' data | Order lookups only return the **sender's** orders, with the same "not found" for other people's orders as for ones that don't exist |
| Replying to the wrong person | `send_reply` has no recipient field: replies always go to the sender, in the same thread |
| Answering the same email twice | Each Gmail message id is claimed once (unique constraint) before any work, so retries and restarts are safe |
| Sending a follow-up twice, or after the lead replied | Each follow-up is a job with a unique key. Jobs are claimed atomically; a job stuck mid-run is marked failed, not retried, and a person is told. A follow-up is skipped if anything was sent since it was planned |
| Reply loops with other robots | Auto-replies, bulk mail, no-reply senders and our own mail are skipped. Our replies carry `Auto-Submitted: auto-replied` |
| Mail floods and runaway costs | Agent 1 stops auto-handling over 30 emails an hour. Agent 2 takes at most 20 new leads an hour, and each lead has limits of 10 runs, $1.00 of AI cost and 4 emails a day. A run that hits a limit hands the lead to a person |
| The agent gets stuck or the API is down | Step, time and token limits. If no final action is chosen, the email or lead goes to a person in Slack: nothing is silently dropped |
| Double-clicks on Approve | Approval is an atomic "pending → approved" update; rules are re-checked at click time |
| The server dies halfway | Approval and refund are saved in one transaction, so there is never one without the other. An email left half-handled is not retried (the reply may already have gone out): a person is told in Slack |
| Forged Slack or Cal.com requests | Slack webhooks are verified with the signing secret and rejected if older than 5 minutes. Cal.com webhooks are verified with an HMAC-SHA256 signature |
| Formula injection into the sheet, or `@channel` pings from an email | Rows are written as raw values, never as formulas. Text from emails is escaped before it goes into Slack |

The agent loop is hand-written (`app/agent/loop.py`): it handles every `stop_reason`, returns tool errors to the model so it can correct itself, and stores a trace of every model and tool call. Both agents share it.

## One app, two agents

Agent 2 lives in the same codebase and Fly app as Agent 1, on purpose:

- **One Slack app.** Slack allows one interactivity URL per app, so refund and offer buttons both arrive at `/slack/actions`.
- **One inbox.** One Gmail token and one poller; the mailroom (`app/mailroom.py`) sends each email to the right agent. Two pollers on one inbox would race.
- **One database.** The client home reads both agents' records directly, with no syncing.
- **One deploy** to keep running and watch.

Each agent has its own code (`app/` for support, `app/leads/` for leads), tables, Slack channel (optional) and error handling, so a failure in one does not stop the other.

## Client dashboard

A read-only dashboard at `/dashboard`, built from the agents' own records.

- **Home** shows both agents and whether they are running, everything **waiting on you** across both (offers and refunds to approve), this month's numbers per agent, and a **Request a new agent** form that notifies Srinivas in Slack and by email.
- **Agent 1** (`/dashboard/support`): emails handled, the share finished with no person involved, every email with its steps in plain words, and every refund approval.
- **Agent 2** (`/dashboard/leads`): new leads, time to first reply, calls booked, hot leads and AI cost per lead; every lead with its score and status; each lead's steps in plain words, with a person's Slack decision as its own step; and every offer with the agent's reason.

| Home | One lead, step by step |
| --- | --- |
| ![Client home with both agents](docs/client-home.png) | ![The steps the lead agent took, with the offer waiting in Slack](docs/lead-steps-offer-waiting.png) |

| Agent 2 overview | Offers, each approved by a person |
| --- | --- |
| ![Lead follow-up overview](docs/leads-overview.png) | ![Offer approvals](docs/lead-approvals.png) |

More in `docs/`: [the leads list](docs/leads-list.png), [a lead that booked a call](docs/lead-steps-booked.png), [a lead closed after two follow-ups](docs/lead-steps-followups.png), [Agent 1's overview](docs/dashboard-overview.png) and [one support email's steps](docs/dashboard-email-steps.png).

It is off until `DASHBOARD_PASSWORD` is set, and every page needs that password (a signed, HttpOnly session cookie; repeated wrong guesses are locked out). Approver names are never shown.

### Demo data and screenshots

`scripts/demo_data.py` builds `demo.db` by running the real pipelines with fake Gmail, Slack and Sheets and a scripted Claude, over a December timeline: 7 support emails and 9 leads (closed after two follow-ups, offer approved then booked, offer rejected, booked after a follow-up, a sales pitch, a hot lead, a hotel group handed to a person, an offer waiting, and a made-up total caught by the price check).

```bash
venv/Scripts/python scripts/demo_data.py      # writes demo.db, no API cost
venv/Scripts/python scripts/serve_demo.py     # http://127.0.0.1:8000/dashboard, password "demo"
venv/Scripts/python scripts/screenshots.py    # full-page PNGs into docs/ (uses Microsoft Edge, headless)
```

The `live-*.png` shots come from a copy of both agents' live records with personal addresses and names swapped for demo ones (`scripts/snapshot_live.py`, read-only), served with `scripts/serve_demo.py <copy.db>` and taken with `scripts/screenshots.py --set live --scale 2`. Measured numbers for the website are in `docs/website-facts.md`.

## Tests

103 tests drive both agents with fake Gmail, Sheets, Slack and a scripted fake Claude client, at no API cost:

```bash
python -m venv venv && venv/Scripts/pip install -r requirements-dev.txt
venv/Scripts/python -m pytest
```

They cover Agent 1's replies, order privacy, refund approvals, amount and window checks, escalation on API failure, duplicates, auto-reply skipping and the circuit breaker; Agent 2's routing, priced replies, the price, discount and link checks, scoring, the follow-up schedule (including restarts, stuck jobs and replies arriving mid-schedule), offer approvals and rejections with double clicks, the Cal.com webhook, all per-lead limits and fail-safes; and the dashboards' login, numbers, escaping and the request form. One more check validates the shape of every tool schema sent to Claude, since the fake client never looks at them.

Four more tests run against the real accounts and are skipped unless `LIVE=1`: a row written to and read back from a test tab in the sheet, an offer approval posted to Slack and edited, an email to the +wholesale alias routed to Agent 2, and one real Claude enquiry with fake transports (about $0.11 per run, measured):

```powershell
$env:LIVE = "1"; venv/Scripts/python -m pytest tests/test_live.py -v -s
```

```bash
LIVE=1 venv/Scripts/python -m pytest tests/test_live.py -v -s   # Git Bash, macOS, Linux
```

`scripts/run_once.py` processes the real inbox once with both agents, then runs any due follow-ups.

## Running it

1. Copy `.env.example` to `.env` and fill it in.
2. Google: create an OAuth client (Desktop app) with the Gmail and Sheets APIs enabled, then run `python scripts/google_auth.py client_secret.json` signed in as the store mailbox. Agent 2 adds a "Leads" tab to the same sheet.
3. Slack: create the app from `slack-app-manifest.yml`, install it and invite it to a channel. Optionally make a second channel for leads (`SLACK_LEADS_CHANNEL_ID`) and one for new-agent requests (`SLACK_REQUESTS_CHANNEL_ID`).
4. Cal.com: create a 15-minute wholesale call event and put its link in `BOOKING_URL`. Add a webhook to `https://<your app>/leads/booking` for booking created, rescheduled and cancelled, with a secret, and set the same secret as `CAL_WEBHOOK_SECRET`.
5. Deploy: `fly launch --no-deploy`, `fly secrets set ...` (see `.env.example`), `fly deploy`.

## Built by

**[Srinivas Thomala](https://github.com/srinivasthomala)**, a senior backend engineer with 7+ years of experience (5 at Bloomberg building real-time financial data systems), focused on reliable, AI-integrated products.

## License

MIT
