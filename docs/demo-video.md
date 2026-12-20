# Demo video: Agent 2, lead follow-up (about 1 minute)

The same shape as the first Brewline video (`brewline-support-agent-final.mp4`: 66 s, 1920x1080, 30 fps):

- Short title cards, each with a small uppercase label, a bold title, a one-line subtitle and a grey "Watch:" line.
- Between the cards, real screen recordings of Gmail and Slack.
- Personal details blurred.
- A closing card asking people to get in touch.

Everything shown is the real flow that ran on 2026-12-20: a café enquiry to the +wholesale address, a reply within about half a minute, a hot-lead alert in Slack, a call booked through the link, and the follow-ups cancelled.

## Shot list

**R** is a screen recording, **S** is a still (a screenshot shown for a few seconds, with a slow zoom) and **C** is a title card.

| Time | Type | On screen | On-screen text |
| --- | --- | --- | --- |
| 0:00 to 0:05 | C | Opening card | Label: BREWLINE COFFEE CO. · AGENT 2<br>Title: How a small roaster answers every wholesale enquiry in seconds<br>Subtitle: Prices, questions and a booking link, sent in the same email thread. A person decides anything that costs money. |
| 0:05 to 0:10 | C | "What you'll see" card, 4 rows | 1. A café asks about wholesale prices. The agent replies with real prices and a booking link.<br>2. It's a big order, so the team hears about it in Slack.<br>3. The café books a call. The follow-ups stop.<br>✓ Every step is on the dashboard, in plain words. |
| 0:10 to 0:13 | C | Step card | Label: STEP 1 OF 3<br>Title: "What would your wholesale prices be?"<br>Subtitle: A new café, about 30 kg a week<br>Watch: the reply comes back in the same thread. |
| 0:13 to 0:19 | R | Gmail, the café's account. Type the enquiry to `brewline.support+wholesale@gmail.com` and click Send. The sender address and avatar are blurred. | none |
| 0:19 to 0:20 | C | Small overlay on black | "<N> seconds later", using the real gap from your recording (about 20 to 35) |
| 0:20 to 0:30 | R | The reply open in the thread. Slow scroll. Highlight the 30 kg price line, the two questions and the booking link, one at a time. | Captions, one at a time: "Prices from the real price list" · "Asks what it still needs to know" · "Offers a short call" |
| 0:30 to 0:33 | C | Step card | Label: STEP 2 OF 3<br>Title: 30 kg a week is a hot lead<br>Subtitle: So a person hears about it right away |
| 0:33 to 0:38 | S | `live-slack-hot-lead.png`, the Slack hot-lead message | Caption: "Sent to the team in Slack, with a summary" |
| 0:38 to 0:41 | C | Step card | Label: STEP 3 OF 3<br>Title: The café books a call<br>Subtitle: Through the link in the email |
| 0:41 to 0:47 | R | Click the booking link in the reply, pick a slot on Cal.com and confirm. The name and email fields are blurred. | none |
| 0:47 to 0:50 | S | `live-slack-call-booked.png`, the Slack "Call booked" message | Caption: "Booked. The follow-ups stop." |
| 0:50 to 0:58 | R | Dashboard, the lead's page. Scroll from "The enquiry arrived" down to "Booked a call … so the planned follow-ups were cancelled". | Caption: "Every step, in plain words" |
| 0:58 to 1:06 | C | Closing card | Label: YOUR BUSINESS, YOUR WORKFLOW<br>Title: I can build an AI agent like this for your business<br>Subtitle: Support inboxes, lead follow-ups, order updates. Connected to the tools you already use, with you approving what matters.<br>Line: Message me to talk about your workflow. |

That is about 66 seconds, the same as the first video. If it runs long, cut the "What you'll see" card to 3 seconds before cutting any recording.

## Recording plan

**Before recording**

0. Deploy the black and white dashboard first, so the dashboard clip matches the website.
1. In the store's Gmail, add the filter from the onboarding notes so `+wholesale` mail never goes to Spam. The test enquiry on 2026-12-20 landed in Spam.
2. Use the second Gmail account as the café. Set its display name to something made up, for example "Sam Rivera". Its real address is blurred in the edit anyway.
3. Record a fresh run. Don't reuse lead 1, whose booking was cancelled.
   - Send a new enquiry with the same text: about 30 kg a week, a new café in Austin, no grind or start date.
   - The reply takes 20 to 40 seconds. Keep recording and cut the wait in the edit.
   - Book a slot you can keep, or cancel it only after recording the dashboard. A cancellation adds a "Cancelled the call" step to the lead's page.
4. Clean screen: browser at 125% zoom, bookmarks bar hidden, notifications off, no other inbox rows visible. In Slack, close the sidebar or record only the message area.

**Capture**

- 1920x1080 at 30 fps, in OBS Studio or the Windows Snipping Tool's screen recording.
- Record each piece as its own clip: the café's Gmail, the reply, Cal.com and the dashboard. That makes cutting the waits easy.
- Move the mouse slowly, and hover on each thing the caption names.

**Edit**

- Cards: use the same layout as the first video, with the label, title, subtitle and "Watch:" line in the same places, in the brand colors: black #0A0A0A background, white title, gray #A3A3A3 label and "Watch:" line, Inter only. That matches the website and the dashboard.
- Captions: plain English, no em dashes, at most 8 words each.
- Blur the café's address and avatar, the store account's avatar, any other inbox rows, and Slack member names. Brewline names and demo text can stay.
- Use the same music bed as the first video, at a low level. No voiceover is needed: the cards carry the story, as in the first video.
- Cut the wait and show the "<N> seconds later" label with the real gap, measured from the email's send time to the reply's time in Gmail. Don't speed up the footage, so the timing stays honest.

**Export**

- MP4, 1920x1080, H.264, about 3 MB like the first one. Name it `brewline-lead-followup-final.mp4`, next to the first video.
- Also export a 20-second cut for social posts: the enquiry, the "seconds later" label, the reply, then the booked message in Slack.
- Fiverr gig video (one video, at most 75 seconds): about 25 seconds of Agent 1 (an email comes in, it replies, a refund waits for a person's Approve), then about 35 seconds of Agent 2 (the enquiry, the reply, Slack, the booking), then the closing card. Cards in black and white, so the Agent 1 part needs its cards remade in the new colors.
- Upwork: one portfolio project per agent, each with its own video and 2 or 3 of the stills below.

## Stills this plan uses

- In `docs/`, from the live records with personal details swapped: `live-client-home.png`, `live-leads-list.png`, `live-lead-steps.png`, `live-support-overview.png`.
- Taken by hand from Slack (see the hand-over notes for exactly what to capture): `live-slack-hot-lead.png`, `live-slack-call-booked.png`.
- Taken by hand from Gmail: `live-gmail-reply.png`.
