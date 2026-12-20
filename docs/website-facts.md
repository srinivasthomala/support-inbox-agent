# Website facts: measured, not estimated

Every number below comes from the live agents' own records on Fly (read 2026-12-20, read-only) or from a live test against the real Claude API. Nothing here is an estimate. Keep the wording when you use them: the small sample sizes are part of being honest.

## Agent 2 · Lead follow-up (live since 2026-12-20, 1 real enquiry so far)

- **Reply in about half a minute.** The first live enquiry was answered 12 seconds after the agent picked it up. The inbox is checked every 20 seconds, so the reply went out within about 30 seconds of the email arriving.
- **Real prices, real questions.** The reply quoted 5 dollar amounts, all checked in code against the price list. It asked about roast, whole bean or ground, and start date, and it included the booking link.
- **About 11 cents of AI per lead.** That first lead cost $0.109 in Claude usage: 4 model calls, 19,905 input and 1,471 output tokens, 14.9 seconds of agent time. Two test runs on the same model cost $0.083 and $0.110.
- **9 steps, in order:**
  1. Read the enquiry.
  2. Read the price list.
  3. Priced House Espresso.
  4. Recorded the lead and scored it hot.
  5. Priced Colombia Huila.
  6. Replied in the same thread.
  7. Logged it in the sheet.
  8. Told the team in Slack.
  9. Planned the follow-up for 2 days later.
- **Booking handled in under a second.** When the café booked through the link, the lead was marked booked, the follow-up was cancelled and the sheet was updated, all within a second of Cal.com's webhook. When the booking was cancelled, the follow-up was planned again just as fast.
- **Every rule tested.** 103 automated tests, plus 4 live tests against the real Gmail, Slack, Google Sheets and Claude.

## Agent 1 · Support inbox (live since November 2026)

- **27 emails handled** (read 2026-12-21). 22 of them (81%) were finished with no one stepping in: 4 replied to and 18 ignored, such as spam and notifications.
- **4 refunds asked for a one-click approval in Slack.** 1 email went to a person.
- **14.1 seconds on average** to handle an email the agent read.

## Don't say

- "Average" or "typical" for Agent 2. There is one real lead so far. Say "the first live enquiry".
- "Booked calls" as a result. The one test booking was cancelled, and the dashboard counts only calls that still stand.
- Any reply time under 12 seconds, or "instantly". The 20-second inbox check is part of the real time.
