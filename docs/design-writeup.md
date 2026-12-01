# SNF data model and enrichment pipeline design

**In one sentence:** the facility is the unit of record, the operator is the account, and the dated link between
them is the most valuable data we own. Everything below exists to keep that link correct and to act the moment
it changes. The [prototype](../README.md) runs this design end to end on the sample data plus public CMS data.

```mermaid
flowchart LR
  subgraph SRC["Sources"]
    P["Paid SNF source<br/>weekly · first to know<br/>about ownership changes"]
    C["CMS Provider Info<br/>monthly · free · chain ID,<br/>beds, census, turnover"]
    O["CMS ownership and<br/>change of ownership files<br/>monthly · owners, dates"]
    K["Clay / web<br/>on demand · domains,<br/>contacts, job changes"]
    U["Product + HubSpot<br/>customers, usage,<br/>rep overrides"]
  end
  subgraph PIPE["Pipeline: every table saved for inspection"]
    direction TB
    S1["1 Ingest<br/>raw rows + lineage"] --> S2["2 Clean<br/>keys, types, issue log"] --> S3["3 Resolve<br/>facility ↔ operator,<br/>hidden parents, conflicts"]
    S3 --> S4["4 Enrich<br/>CMS join, rollups,<br/>Clay queue"] --> S5["5 Score<br/>fit + intent"] --> S6["6 Signals<br/>diff vs last run"]
  end
  subgraph OUT["Where it lands"]
    H["HubSpot<br/>operator = parent company<br/>facility = child company"]
    SL["Slack alerts +<br/>HubSpot tasks"]
    L["Ranked list per rep"]
    R["Inbound router"]
  end
  P & C & O & K & U --> S1
  S6 --> H & SL & L
  S3 --> R
```

## 1. Data model

```mermaid
erDiagram
  OPERATOR ||--o{ FACILITY_OPERATOR : "operates (dated)"
  FACILITY ||--o{ FACILITY_OPERATOR : "is operated by"
  OPERATOR ||--o{ PERSON : "owners, contacts"
  FACILITY ||--o{ PERSON : "building staff"
  OPERATOR ||--o{ SIGNAL : "raises"
  OPERATOR {
    string operator_uid PK
    string cms_chain_id "ID in CMS"
    string paid_source_id "ID in paid source"
    string domain "website, used as an ID"
    string hubspot_id "ID in HubSpot"
    string type "company, individual, health system, self operated"
    string buying_level "operator or facility"
  }
  FACILITY {
    string ccn PK "CMS Certification Number"
    string npi
    int beds
    float occupancy
    int rating
  }
  FACILITY_OPERATOR {
    string ccn FK
    string operator_uid FK
    string role "operator, owner, manager"
    date effective_from
    date effective_to
    string source
    string cms_status "agrees, conflict, no chain"
  }
```

**Entities and keys.**

- **Facility:** keyed on the CMS Certification Number (CCN). It's public, stable and present in every regulatory
  dataset. NPI and the HubSpot ID are cross references.
- **Operator:** gets an internal `operator_uid`, because no outside ID covers every case:
  - the paid source's operator ID
  - the CMS chain ID (CMS's own grouping of facilities under one operator)
  - a website domain (individual owners usually don't have one)
  - HubSpot's company ID

  All of them are stored as cross references.
- **The facility operator link:** its own table, with `effective_from` and `effective_to` dates. A change of
  ownership closes one row and opens another, so history is never overwritten and "who owned this last year"
  is a query.
- **Person:** holds both owners and the buying personas. A person attaches to the operator (COO, VP Ops,
  Regional VP) or to the facility (Administrator, Admissions Director).
- **Signal:** an object in its own right, with evidence, a strength rating and who it's routed to.

**Edge cases the model handles:**
- **Independent facilities:** each becomes a self operated operator, unless CMS links it to a chain (3 of 15 in
  the sample), so every building has exactly one buying account.
- **Individual owners:** they're stored as people, with the operating brand CMS associates with them. In the
  sample:
  - Moishe Mayer → Key Health Management
  - Steven Tubbs → Oklahoma Nursing Homes Ltd.
  - Barbara Belew / Melisha Dilks → Crestpark

  The brand gives us a domain and contacts to look for, which the person alone can't.
- **Facilities that buy for themselves:** handled by `buying_level`, not by a separate structure.

**In HubSpot:** both are Companies, with the operator as parent and its facilities as children. I'd keep
facilities as Companies rather than a custom object.

- **Why:** when the motion shifts to selling to individual facilities, they already work with owners, lists,
  workflows, deals and HubSpot's prospecting tools, with no migration.
- **Keeping operator lists clean:** a `record_level` property (operator or facility) and saved views do that.
  Facilities stay visible on every operator record through the parent child association.

## 2. What to enrich, why and how

| Data | Why it matters for sales | Source and cadence |
|---|---|---|
| Who really operates each facility | Routing, deduplication, the right buyer | CMS chain ID cross checked against the paid source (monthly), then CMS owner records |
| True size of each operator | ACV potential, territories, unmapped buildings | CMS chain counts. The sample has 6 Meridian Management buildings; CMS lists 50 under that chain. |
| Admissions pressure | The core pain exacare solves | CMS occupancy and staff turnover (monthly), daily census from staffing files (quarterly) |
| Referral volume | A proxy for how much work exacare saves | SNF cost reports: admissions and Medicare days (annually) |
| Leadership turnover | Champions leave and new decision makers arrive | CMS administrator departures (monthly), plus a job change script (weekly) |
| Domains, LinkedIn, contacts | We can't reach an operator without them | Clay lookups, run only for gaps in the enrichment queue |

**CMS first, Clay second.** Public data answers who owns what, how big it is and how much pressure it's under,
for free. Paid lookups are only for what's missing: the prototype queues 16 domain lookups, 42 contact
searches and 10 pulls of facilities not yet in our data, not a full refresh. For the top 20% of operators, a
weekly scrape of each website's locations page can catch acquisitions before any database does.

## 3. GTM value drivers and how they reach people

In order:
1. **Who buys:** the operator plus whether it buys centrally.
2. **How big:** beds and facilities, including buildings we haven't mapped yet.
3. **How much it hurts:** occupancy gaps and staff turnover.
4. **Why now:** ownership and leadership changes.

These combine into a **fit score** (who to sell to) and an **intent score** (when to call). Intent decays over
time; fit doesn't.

| Who | What they get |
|---|---|
| AEs and BDRs | A ranked list in HubSpot (fit + intent), plus Slack alerts for the few events worth an interruption |
| GTM Ops | A review queue: conflicts between sources, reassigned facilities, possible duplicates |
| Leadership | Coverage, tier mix and how each signal converts to meetings |

The sample has no tier field, so the prototype rebuilds today's rule from the brief (facility count, plus a
website or LinkedIn for the top tier) and compares it with the new score: 18 of 63 accounts move tier once size,
structure and pain are counted. Four operators' "websites" are really LinkedIn or registry pages, which today's
rule would count as websites.

### Scoring model

**Fit score (0 to 90): who to sell to.** Size carries the most weight because it drives deal size; pain and reach
separate operators of similar size.

| Part | Max | How it's scored |
|---|---|---|
| Size | 45 | Total beds on a log scale: 50 beds scores 0, 6,000 or more scores 45 |
| Structure | 15 | Facilities: 1 scores 0, 2 scores 5, 3 to 9 score 10, 10 or more score 15. Uses the larger of the paid source count and the CMS chain count. |
| Pain | 20 | Up to 10 for low occupancy (92% scores 0, 65% or lower scores 10), plus 5 if average nursing turnover is 50% or more, plus 5 if any building lost 2 or more administrators |
| Reach | 10 | 5 for a real website, 3 for LinkedIn, 2 for a company or a known operating brand |

**Tiers** are cutoffs on fit: A is above 60, B is above 45 up to 60, C is above 30 up to 45, D is 30 or below.

**Intent score (0 to 30): when to call.** Each active signal adds points, capped at 30:

| Signal | High strength | Medium strength |
|---|---|---|
| Ownership change | 25 | 15 |
| Leadership turnover | 12 | 8 |
| Census pressure | 8 | 5 |

**Priority = fit + intent**, and that's the order of each rep's list. The weights are a starting point (see
[Assumptions](#assumptions)).

## 4. Refreshes and cleaning

| Problem | Rule |
|---|---|
| Refresh cadence | Paid source weekly, CMS monthly, Clay on demand from the queue. Each run is compared to the last; only changes write to HubSpot. |
| Ownership changes | New operator in the paid source → close the old link, open a new one dated to the change, raise a signal. CMS disagreeing → review queue. The prototype flags 13 such conflicts. |
| Which source wins | CMS wins on regulated facts (beds, rating, legal name). The paid source wins on operator and recency. Clay wins on contacts. A rep's manual override beats every refresh. |
| Deduplication | CCN is unique. Two operators merge only on shared evidence (same CMS chain or domain), never on a similar name. Paramount Care Centers, Paramount Healthcare and Paramount Healthcare Consultants are three different operators in three regions. |
| Facility operator relationships | The parent child links in HubSpot are rebuilt from the link table each run. When the pipeline finds an independent facility's real chain, it reparents the facility after GTM Ops confirms. |
| Data cleaning | Restore leading zeros dropped from CCNs (22) and ZIPs (19), move LinkedIn URLs out of the website field, flag census above licensed beds. Every fix is logged with its before and after values. |
| Inbound forms | Match on email domain first, then facility name within the stated state, then operator name, and route to the operator's owner. "Heritage Manor" in Louisiana matches 9 buildings that all roll up to Pathway Management; the same name in Michigan is a Pioneer Health Care building. |

## 5. Signals to build first

1. **Ownership change.**
   - *Why:* a new operator reevaluates software within its first 90 days, and acquirers are growing. If the
     seller is a customer, it's also a churn risk.
   - *How it's tracked:* compare each paid source refresh with the last, confirmed later by CMS.
   - *Delivery:* a high priority HubSpot task to the acquiring operator's owner and a Slack alert. The customer
     success manager gets one too if the seller is a customer.
   - *In the sample:* 8 found (see [Assumptions](#assumptions) on how they're dated). 3 are ahead of CMS, e.g. Pearl Healthcare took over two Symphony buildings in
     August. 3 more show the paid source is out of date, e.g. Adams County Nursing Center is now Trend Health
     & Rehab.
2. **Leadership turnover.**
   - *Why:* administrators turn over fast in this industry. A new administrator rebuilds intake, and a departing
     champion takes us with them to the next building.
   - *How it's tracked:* CMS counts of departed administrators plus a job change script.
   - *Delivery:* a BDR task to multithread into the building and its regional VP. It fires only on a pattern
     (3 or more departures, or 3 or more buildings affected): 8 in the sample.
3. **Census pressure.**
   - *Why:* empty beds make every referral count, and that's exactly exacare's pitch.
   - *How it's tracked:* the prototype uses CMS occupancy. In production it would use the month over month
     change in daily census.
   - *Delivery:* a weekly digest line rather than an alert, because it changes slowly.

Noise controls: alerts are grouped per operator, each signal gets a priority (account tier, signal strength and
type), and each rep gets a weekly cap.

## Assumptions

What the prototype uses as given, and the calls I made where the sample left things open:

- **Real:** the sample extract and public CMS Provider Information (October 2026 file), joined on CCN. Every
  count in this writeup comes from that run.
- **Rebuilt:** today's tier, from the brief's description. The sample has no tier field and no job title data.
- **Interpreted:** the paid source's "Operator updated" column. I read a date in the last 6 months as an operator
  change: 353 of the 411 facilities with an operator share 2023-12-01, which looks like the initial load, and later
  dates are spread thinly, 1 to 8 facilities a month, the way real changes would. CMS backs up three (Pearl, Premier, Otterbein) by still
  showing the previous operator. Two rest on the date alone (Moishe Mayer, Pacific Retirement Communities) and
  could be the vendor relabelling a record. In production this stops mattering, because the signal comes from
  comparing each weekly pull with the last.
- **Assumed:** the score weights and thresholds, and $60 per bed for ACV potential. They're a starting point to
  calibrate against won and lost deals. Intent decay is part of the design but not yet in
  the prototype.
- **Stubbed:** Clay lookups are a queue, and the HubSpot and Slack writes are the payloads the pipeline would
  send.

## Prototype vs production

The prototype is a single readable Python file with SQLite and a static explorer on Cloudflare. In production,
the same stages run on a schedule against the warehouse and write to HubSpot through its API. The CMS pulls are
already the production calls.
