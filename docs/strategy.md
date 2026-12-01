# GTM engineering strategy: the first six months

**The goal is 2x pipeline in six months with roughly the same sales team.** Pipeline only doubles if every AE and
BDR hour lands on a better account, at a better moment, with better context. More volume through the same
channels won't get there. So the four initiatives below are ranked by three things: how much pipeline each one
unlocks inside six months, how quickly it shows value, and what it depends on. The first is the foundation the
other three run on.

```mermaid
flowchart LR
  subgraph FOUNDATION["Foundation"]
    I1["1 · Account graph<br/>every facility → its buying operator<br/>refreshes itself, deduplicated"]
  end
  subgraph ACTIVATION["Activation"]
    I2["2 · Fit + intent scoring<br/>one ranked list per rep<br/>plus push alerts"]
    I3["3 · Expansion engine<br/>whitespace inside the<br/>~20% of SNFs we serve"]
    I4["4 · Channel activation<br/>conferences and SNF outbound<br/>rebuilt on the graph"]
  end
  G(("2x pipeline<br/>in 6 months"))
  I1 --> I2
  I1 --> I3
  I1 --> I4
  I2 --> I4
  I2 -- "right account, right moment" --> G
  I3 -- "warm pipeline, larger deals" --> G
  I4 -- "more meetings per event and per send" --> G
```

## How I derived these

I started from the goal and worked backwards to the data:

- **Pipeline = accounts worked × conversion × deal size.** With headcount roughly fixed, the levers are working
  the *right* accounts (targeting), reaching them at the *right* moment (timing), growing deals with customers
  we already have (expansion), and converting better in the channels that already drive pipeline (conferences
  and outbound).
- **The market rewards knowing who owns what.** SNFs are fragmented and change hands constantly, and operators
  usually buy for many buildings at once. Deals range from $10K to $1M, and that range is mostly how many
  facilities sign. Anything that gets the facility → operator relationship wrong breaks targeting, routing and
  expansion at the same time.
- **Today's signals mostly reach people who already know us.** Website visits and LinkedIn engagement are mostly
  customers and open deals. The gap is early stage pipeline: accounts that fit and have a reason to talk now,
  but aren't in the funnel yet.
- **The prototype confirmed the data problem.** Running the sample through the pipeline in this repo:
  - 3 "independent" facilities belong to chains of 126 and 150 buildings.
  - 13 facilities are mapped to a different operator in the paid source than in CMS.
  - 21 buildings have been renamed.
  - 8 ownership changes surfaced, 3 of them before CMS published them
    ([how these are dated](design-writeup.md#assumptions)).
  - 4 operator "websites" are really LinkedIn or company registry pages, which today's innovation score would
    count as websites.
  - The sample has no tier field, so I rebuilt today's rule from the brief (facility count plus website and
    LinkedIn). Against that, the new score moves 18 of 63 accounts (29%) to a different tier.

I left out what exists and works today, and anything that isn't an engineering build.

---

## 1. Make the account graph the backbone of the CRM

**What:** One model, kept current automatically:

- **Facilities:** keyed on CMS Certification Number.
- **Operators:** a stable internal ID, cross referenced to the paid source, the CMS chain, the website domain
  and HubSpot.
- **The link between them:** dated, so ownership history is kept rather than overwritten.
- **Contacts:** attached at the right level.

It refreshes weekly from the paid source and monthly from CMS, with built in checks:

- **Deduplication:** a facility's CCN is unique, and two operators merge only on evidence. Similar names alone
  never merge.
- **Hidden parents:** "independent" facilities get matched to the chains they actually belong to.
- **Source conflicts:** every disagreement between sources goes to a review queue instead of being overwritten.

The model goes into HubSpot as parent and child companies. The prototype and [design writeup](design-writeup.md)
show it working.

**Why first:** Every other initiative reads from it.

- **Fast BDR onboarding:** a growing BDR team needs clean, non overlapping account books now.
- **Speed to operators:** this matters more as the market gets more competitive.
- **Faster campaigns:** "give me every Tier A operator in Ohio that acquired a building this year" should be one
  filter, not a project.

The paid source seems to know about ownership changes before CMS does. Matching facilities to operators
and comparing each refresh to the last is how that head start becomes a sales trigger.

**Measure:**
- At least 98% of facilities roll up to a buying entity.
- Duplicate companies in HubSpot trend to zero.
- Source data reaches HubSpot within 7 days.
- A new targeted list takes minutes, not days.

## 2. Fit + intent scoring, delivered as one ranked list per rep

**What:** Replace facility count + innovation score with two scores per operator.

- **Fit score** (who to sell to):
  - size (beds, facilities)
  - multi site buying structure
  - admissions pressure (occupancy, staff turnover)
  - whether we can reach them
- **Intent score** (when to call), from:
  - ownership changes
  - administrator and leadership turnover
  - census pressure
  - champion job changes
  - the website and LinkedIn signals already tracked

The weights and tier cutoffs are in the [scoring model](design-writeup.md#scoring-model).

Delivery runs on two tracks:
- **Push:** a Slack and HubSpot alert for the few high value events.
- **Running score on the account:** it decays over time and lifts the account to the top of the owner's list.
  Every alert carries the evidence, why it matters now, the suggested play and who owns it.

Champion and job change tracking is the signal that works best, because administrators turn over quickly in
this industry. I'd move it out of Clay's monthly run into a small scheduled script so it runs weekly or daily at
a fraction of the cost.

**Why second:** It turns the graph into prioritized daily work for AEs and BDRs. Territories are already set by
tier, so a better tier directly improves how accounts get assigned. Before it goes live, I'd test the weights
against past wins and losses so the score earns the team's trust.

**Measure:**
- Win rate and meeting rate by tier (Tier A should clearly beat Tier C).
- Share of rep activity on top ranked accounts.
- Meetings per signal type, so weak signals get dropped.
- A cap on alerts per rep per week, so they stay worth reading.

## 3. Expansion engine on the installed base

**What:** For every customer operator, the pipeline lists the whitespace:

- facilities the operator owns that aren't live yet
- buildings it has just acquired
- sister facilities found through shared ownership

Combine that with account health from the product (usage, referral volume, which modules are live). Send it to
the account owner as a short monthly brief and to HubSpot as expansion opportunities. That replaces today's ad
hoc mix of call notes and mass outreach. It starts with exporting product data to the warehouse that's being
stood up now.

**Why third:** It's the warmest and fastest pipeline there is: existing relationships, proven value and
multi facility rollouts at the top of the ACV range. More products and a larger team have made the old informal
handoff between implementation and sales harder to rely on. It ranks below scoring only because it depends on
the product data export. The facility level whitespace can ship as soon as the graph is live.

**Measure:**
- Expansion pipeline in dollars, and expansion opportunities per AE per month.
- Share of customer operators with a current whitespace list.
- Time from a customer acquiring a building to an expansion conversation.

## 4. Channel activation: conferences and SNF outbound, rebuilt on the graph

**What:** Point the channels that already create pipeline at the graph and the scores.

- **Conferences (~60 a year):**
  - Before: match attendee and exhibitor lists to operators and book meetings with Tier A accounts and
    accounts showing intent.
  - After: route follow ups within 48 hours.
  - Always: report pipeline per event, so spend shifts toward the conferences that pay.
- **Outbound:**
  - Build the in house infrastructure for SNF operator level targeting, outreach to several stakeholders at
    each operator, messages triggered by signals rather than blasts.
  - Send in a way that suits SNF inboxes: mostly Outlook and secure email gateways, so low volume per recipient
    domain, plain text, and phone plus LinkedIn alongside email.
  - Test messaging angles so the growth team can measure and own what works.

**Why fourth:** These channels drive most of the pipeline today, so small improvements in conversion add up
fast. But they only get better once the account list (1) and the timing (2) are right. Outbound to SNFs in
particular needs the right buyer and a reason to reach out now before more sending will help.

**Measure:**
- Meetings booked before each event, and pipeline per conference against its cost.
- SNF positive reply rate and inbox placement by email provider.
- Meetings per 100 accounts reached.

---

## Sequencing

```mermaid
gantt
  dateFormat YYYY-MM-DD
  axisFormat %b
  section Graph
  Model + HubSpot parent/child live     :a1, 2026-12-07, 28d
  Automatic refresh + ownership change alerts :a2, after a1, 21d
  section Scoring
  Backtest fit score on won/lost        :b1, 2027-01-04, 21d
  Ranked lists + intent alerts live     :b2, after b1, 35d
  section Expansion
  Facility whitespace for customers     :c1, 2027-01-18, 21d
  Product usage → account briefs        :c2, after c1, 45d
  section Channels
  Conference meetings booked from the graph :d1, 2027-02-01, 30d
  SNF outbound rebuilt on signals       :d2, after d1, 60d
```

Each initiative ships with its measures wired in from day one, so I'm reading results as close to deployment as
possible. If a number doesn't move, the plan changes.
