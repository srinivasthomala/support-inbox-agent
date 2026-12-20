# Demo video: Agent 2, lead follow-up (about 1 minute)

One take of the real thing: a wholesale enquiry, the agent's reply, a booked call, a discount waiting in Slack, one click, and the dashboard. Recorded against the live accounts, not the demo database, so every screen is real.

## Script

| Time | On screen | Voiceover (or caption) |
| --- | --- | --- |
| 0:00 to 0:06 | Gmail, a café owner's mailbox. Email to `brewline.support+wholesale@gmail.com`: "We're opening a café in Denver in February, about 12 kg of espresso beans a week. What are your wholesale prices?" Click Send. | "A café asks a small roaster about wholesale coffee." |
| 0:06 to 0:16 | Same thread. Under a minute later the reply arrives. Highlight the price per kg, the weekly total, the two questions and the booking link. | "Within a minute, the agent answers in the same thread, with real prices from the catalog, two questions and a booking link." |
| 0:16 to 0:22 | Google Sheet, Leads tab: the new row, scored hot. Slack: the hot-lead summary. | "It logs the lead, scores it hot, and tells the team in Slack." |
| 0:22 to 0:30 | Click the booking link, pick a slot on Cal.com, confirm. | "The café books a call." |
| 0:30 to 0:40 | Back in Gmail, the café replies: "Any discount for a standing order?" The agent's holding reply arrives. Cut to Slack: the offer card, 5% off House Espresso, with the list and offer price and the Approve / Reject buttons. | "They ask for a discount. The agent can only ask: rules in code cap it, and the offer waits in Slack." |
| 0:40 to 0:46 | Click Approve. The Slack card updates. The offer email lands in the café's thread. | "One click, and the offer goes out." |
| 0:46 to 0:58 | Dashboard home: "2 agents are running", Waiting on you now empty. Open Agent 2, then this lead: the steps in plain words, with the Person step for the approval and the booked call. | "The store owner sees every lead and every step, in plain words." |
| 0:58 to 1:00 | End card: "Lead follow-up agent · built by Srinivas Thomala". | |

## Recording plan

**Before recording**

1. Check that Claude answers for real: `LIVE=1 venv/Scripts/python -m pytest tests/test_live.py -k claude -s` in Git Bash, or set `$env:LIVE = "1"` first in PowerShell. It costs about $0.11.
2. Set `BOOKING_URL` to the real Cal.com event, add the Cal.com webhook to `/leads/booking`, and set `CAL_WEBHOOK_SECRET`, all yourself. Without the webhook the booking still works but won't show on the dashboard.
3. Decide where the agent runs for the take:
   - Locally: `POLLER_ENABLED=true` and `uvicorn app.main:app`. Slack buttons need a public URL, so this only works if Slack's interactivity URL points at a tunnel.
   - On Fly, after this branch is deployed. This is simplest, because the Slack buttons already point there. It needs your OK to deploy.
4. Use a second Gmail account as the café, with the display name "Sam Rivera". Don't use a personal address that would appear on screen.
5. Clear the stage: an empty Slack channel or a fresh demo channel, the browser zoomed to 125%, bookmarks bar hidden, notifications off, and no other tabs that show personal email.
6. Do one dry run end to end. The poller checks every 20 seconds, so the reply takes 20 to 60 seconds. Cut the wait in editing rather than speeding up the clock.

**Capture**

- 1920x1080, 30 fps. OBS Studio or the Windows Snipping Tool's screen recording.
- Record each segment as its own clip: café Gmail, Sheet, Slack, Cal.com, dashboard. That makes cutting the waits easy.
- Keep the mouse slow. Hover on each thing the voiceover names.

**Edit**

- Cut every wait. Show a small "40 seconds later" label so the speed stays honest.
- Zoom in on the price lines, the questions, the Approve button and the Person step.
- Add captions for the voiceover. Many people watch with the sound off.
- Blur anything personal that slips in: the account avatar, other inbox rows, the Slack workspace member list.

**After**

- Export an MP4 for the website and Upwork, plus a 20-second cut (enquiry, reply, Approve) for social posts.
- Once real leads exist, retake the dashboard screenshots from the live records with `scripts/screenshots.py --base https://<app>`. Set `DEMO_DASHBOARD_PASSWORD` to the dashboard password in your own terminal, and change the three lead names the script looks for in `lead_ids`.
