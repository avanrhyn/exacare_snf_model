"""
exacare SNF account graph: enrichment + refresh pipeline (prototype)

Stages (each writes its own tables to snf.db so every step is inspectable):
  1. ingest     raw_* tables, untouched source rows + lineage (source, pulled_at, row_hash)
  2. clean      normalized keys (CCN, ZIP, phone, domain), operator typing, dq_issue log
  3. resolve    operator / facility / facility_operator (effective-dated link) / person
                + CMS chain crosswalk, hidden-parent discovery, conflict flags
  4. enrich     CMS Provider Info joined on CCN; operator roll-ups; enrichment_queue for Clay
  5. score      fit tier (size, structure, pain, reachability) vs legacy tier
  6. signals    ownership change, leadership churn, census pressure -> routed payloads
  7. publish    CRM-ready CSVs (parent/child companies, associations, signals) + inbound router

Run:  python pipeline/pipeline.py          (paid-source sample + saved CMS snapshot)
      python pipeline/pipeline.py --live   (pulls CMS Provider Info live; needs internet)
      python pipeline/pipeline.py --live --save-snapshot   (also writes data/cms/provider_info_snapshot_YYYY-MM.txt)
"""
import argparse, hashlib, json, math, os, re, sqlite3, sys
from collections import Counter
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent          # repo root
DATA = ROOT / "data"
OUT = ROOT / "out"                                      # CRM-ready CSVs
WEB = ROOT / "web" / "data"                             # JSON the Cloudflare Pages explorer reads
DB_PATH = ROOT / "out" / "snf.db"                       # every stage's tables, for inspection
# demo is pinned to the assignment date; the monthly Action sets SNF_TODAY so "recent" moves with the calendar
TODAY = date.fromisoformat(os.environ.get("SNF_TODAY", "2026-12-01"))
BASELINE_LOAD = "2023-12-01"      # bulk-load date in the paid source; not a real change
RECENT_MONTHS = 6                 # "recent" operator change window
PRICE_PER_BED = 60                # $/bed/yr ACV assumption: 600-bed operator ~= $36K (avg ACV ~$40K)
CMS_PROVIDER_API = "https://data.cms.gov/provider-data/api/1/datastore/query/4pq5-n9py/0"
CMS_PAGE = 1500                   # the CMS datastore API rejects limit > 1500, so larger pulls page with offset
CMS_DIR = DATA / "cms"            # dated monthly snapshots: provider_info_snapshot_YYYY-MM.txt
CMS_META = {"processing_date": None}  # set by whichever CMS loader ran; flows into signals and app.json

# ----------------------------------------------------------------------------- helpers
SUFFIXES = r"\b(LLC|L L C|INC|CORP|CORPORATION|CO|LP|LLP|L L P|LLLP|THE|COMPANY)\b"
ABBREV = {"CTR": "CENTER", "CTRE": "CENTER", "CENTRE": "CENTER", "REHAB": "REHABILITATION",
          "NSG": "NURSING", "NRSG": "NURSING", "HCC": "HEALTH CARE CENTER", "NH": "NURSING HOME",
          "CO": "COUNTY", "MT": "MOUNT", "ST": "SAINT", "SNF": "SKILLED NURSING FACILITY",
          "HEALTHCARE": "HEALTH CARE", "VLY": "VALLEY", "&": "AND"}
BUSINESS_WORDS = re.compile(r"(HEALTH|CARE|MANAGEMENT|GROUP|SERVICES|COMMUNIT|LIVING|RESOURCES|LLC|CORP|"
                            r"PARTNERS|SENIOR|HOSPITAL|VENTURES|CENTERS|CONSULTANTS|PLACE|LIFE|PHOEBE|"
                            r"OSBYCORP|MERIDIAN|PREMIER|PIONEER)", re.I)


def norm_name(s):
    if not isinstance(s, str):
        return ""
    s = s.upper().replace("&", " AND ").replace("+", " AND ")
    s = re.sub(r"[^A-Z0-9 ]", " ", s)
    s = re.sub(SUFFIXES, " ", s)
    toks = [ABBREV.get(t, t) for t in s.split()]
    return " ".join(" ".join(toks).split())


def name_sim(a, b):
    """token-set similarity, robust to word order and truncation (paid source truncates at 50 chars)"""
    ta, tb = set(norm_name(a).split()), set(norm_name(b).split())
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    return max(inter / min(len(ta), len(tb)) * 0.5 + SequenceMatcher(None, norm_name(a), norm_name(b)).ratio() * 0.5,
               0.0)


GENERIC = {"HEALTH", "CARE", "MANAGEMENT", "SERVICES", "GROUP", "COMMUNITIES", "CENTERS", "LIVING", "SENIOR",
           "PARTNERS", "OPTIONS", "CONSULTANTS", "AND", "OF", "LIFE", "HEALTHCARE"}


def distinct_sim(a, b):
    """Jaccard on distinctive tokens only - 'Paramount Care Centers' vs 'Paramount Healthcare' -> 1.0"""
    ta = set(norm_name(a).split()) - GENERIC
    tb = set(norm_name(b).split()) - GENERIC
    return len(ta & tb) / len(ta | tb) if ta and tb else 0.0


def ccn(s):
    s = str(s).strip().upper()
    return s.zfill(6) if s.isdigit() else s.zfill(6)


def domain_of(url):
    if not isinstance(url, str) or not url.strip():
        return None
    m = re.match(r"https?://(www\.)?([^/]+)", url.strip().lower())
    return m.group(2) if m else None


def classify_url(url):
    d = domain_of(url)
    if d is None:
        return "none"
    if "linkedin.com" in d:
        return "linkedin"
    if "opencorporates.com" in d:
        return "registry"
    return "website"


def tc(x):
    """Title case that keeps legal suffixes readable (LLC, not Llc)"""
    if not isinstance(x, str):
        return x
    t = x.title()
    return re.sub(r"\b(Llc|Lp|Llp|Inc|Snf|Ii|Iii)\b", lambda m: {"Inc": "Inc"}.get(m.group(1), m.group(1).upper()), t)


FACILITY_GENERIC = {"REHABILITATION", "CENTER", "NURSING", "HEALTH", "CARE", "AND", "THE", "OF", "AT", "HOME",
                    "SKILLED", "FACILITY", "HEALTHCARE"}


def cms_file_label():
    """'Oct-26' style label for the CMS file in use, for human-readable signal evidence"""
    return date.fromisoformat(CMS_META["processing_date"]).strftime("%b-%y")


def months_between(d1, d2):
    return (d2.year - d1.year) * 12 + (d2.month - d1.month)


def row_hash(row):
    return hashlib.sha1(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()[:12]


DQ = []  # data-quality issue log, written to dq_issue


def dq(entity, key, field, issue, before=None, after=None, action="auto-fixed"):
    DQ.append(dict(entity=entity, entity_key=key, field=field, issue=issue,
                   before=None if before is None else str(before),
                   after=None if after is None else str(after), action=action))


# ----------------------------------------------------------------------------- 1. ingest
def ingest(live=False):
    fac = pd.read_csv(DATA / "paid_source" / "facilities.csv", dtype=str)
    ops = pd.read_csv(DATA / "paid_source" / "operators.csv", dtype=str)
    fac["_source"], ops["_source"] = "paid_snf_source", "paid_snf_source"
    fac["_pulled_at"] = ops["_pulled_at"] = str(TODAY)
    fac["_row_hash"] = fac.drop(columns=["_source", "_pulled_at"]).apply(lambda r: row_hash(r.to_dict()), axis=1)
    ops["_row_hash"] = ops.drop(columns=["_source", "_pulled_at"]).apply(lambda r: row_hash(r.to_dict()), axis=1)

    if live:
        cms_p, cms_c = pull_cms_live([ccn(c) for c in fac["CMSID"]])
    else:
        cms_p, cms_c = load_cms_snapshot()
    return {"raw_paid_facility": fac, "raw_paid_operator": ops, "raw_cms_provider": cms_p, "raw_cms_chain": cms_c}


P_COLS = ["ccn", "provider_name", "legal_business_name", "chain_id", "certified_beds", "avg_residents",
          "overall_rating", "chow_last_12mo", "nursing_turnover", "admins_left", "shortstay_qm_rating"]
C_COLS = ["chain_id", "chain_name", "cms_facility_count", "cms_beds", "cms_states", "cms_chow_12mo"]


def latest_snapshot():
    """Newest dated snapshot wins (names sort by YYYY-MM), so a monthly refresh is picked up automatically."""
    return sorted(CMS_DIR.glob("provider_info_snapshot_*.txt"))[-1]


def load_cms_snapshot(path=None):
    path = path or latest_snapshot()
    P, C = [], []
    for line in path.read_text().splitlines():
        if line.startswith("#"):
            m = re.search(r"processing_date=(\d{4}-\d{2}-\d{2})", line)
            if m:
                CMS_META["processing_date"] = m.group(1)
            continue
        parts = line.split("|")
        if parts[0] == "P":
            P.append(parts[1:])
        elif parts[0] == "C":
            C.append(parts[1:])
    p = pd.DataFrame(P, columns=P_COLS)
    c = pd.DataFrame(C, columns=C_COLS)
    p["_source"] = c["_source"] = f"cms_provider_info_{CMS_META['processing_date'][:7]}"
    return p, c


def cms_query(prop, values, props):
    """POST an 'in' query to the CMS datastore, paging with offset because the API caps limit at 1500."""
    import requests
    rows, offset = [], 0
    while True:
        body = {"conditions": [{"property": prop, "value": values, "operator": "in"}],
                "properties": props, "limit": CMS_PAGE, "offset": offset}
        r = requests.post(CMS_PROVIDER_API, json=body, timeout=120)
        r.raise_for_status()                     # fail loudly: a silent partial pull would corrupt the diff
        page = r.json()["results"]
        rows += page
        if len(page) < CMS_PAGE:
            return pd.DataFrame(rows)
        offset += CMS_PAGE


def pull_cms_live(ccns):
    """Production path: one query returns every facility; a second returns the full footprint of their chains."""
    props = ["cms_certification_number_ccn", "provider_name", "legal_business_name", "chain_id", "chain_name",
             "number_of_certified_beds", "average_number_of_residents_per_day", "overall_rating",
             "provider_changed_ownership_in_last_12_months", "total_nursing_staff_turnover",
             "number_of_administrators_who_have_left_the_nursing_home", "shortstay_qm_rating", "state",
             "processing_date"]
    p = cms_query("cms_certification_number_ccn", ccns, props).rename(columns={
        "cms_certification_number_ccn": "ccn", "number_of_certified_beds": "certified_beds",
        "average_number_of_residents_per_day": "avg_residents",
        "provider_changed_ownership_in_last_12_months": "chow_last_12mo",
        "total_nursing_staff_turnover": "nursing_turnover",
        "number_of_administrators_who_have_left_the_nursing_home": "admins_left"})
    CMS_META["processing_date"] = str(p.processing_date.max())[:10]
    ids = sorted(set(p.chain_id) - {""})
    ch = cms_query("chain_id", ids, props)
    c = (ch.groupby("chain_id").agg(chain_name=("chain_name", "first"), cms_facility_count=("chain_id", "size"),
                                    cms_beds=("number_of_certified_beds", lambda s: int(pd.to_numeric(s).sum())),
                                    cms_states=("state", lambda s: " ".join(sorted(set(s)))),
                                    cms_chow_12mo=("provider_changed_ownership_in_last_12_months",
                                                   lambda s: int((s == "Y").sum()))).reset_index())
    p["_source"] = c["_source"] = "cms_provider_info_live"
    return p[P_COLS + ["_source"]], c[C_COLS + ["_source"]]


def save_snapshot(p, c):
    """Write a live pull back as a dated snapshot (same pipe format), so month-over-month diffs are possible."""
    pd_ = CMS_META["processing_date"]
    path = CMS_DIR / f"provider_info_snapshot_{pd_[:7]}.txt"
    lines = [f"# CMS Nursing Home Provider Information (dataset 4pq5-n9py), processing_date={pd_}, "
             f"pulled {TODAY} via POST to data.cms.gov/provider-data/api/1/datastore/query",
             "# C|chain_id|chain_name|cms_facility_count|cms_beds|cms_states|facilities_chow_last_12mo",
             "# P|ccn|provider_name|legal_business_name|chain_id|certified_beds|avg_residents_per_day|overall_rating|"
             "changed_ownership_last_12mo|nursing_staff_turnover_pct|administrators_left|shortstay_qm_rating"]
    clean = lambda v: "" if v is None or v != v else str(v).replace("|", "/").replace("\n", " ")
    lines += ["C|" + "|".join(clean(v) for v in r) for r in c[C_COLS].itertuples(index=False)]
    lines += ["P|" + "|".join(clean(v) for v in r) for r in p[P_COLS].itertuples(index=False)]
    path.write_text("\n".join(lines) + "\n")
    return path


# ----------------------------------------------------------------------------- 2. clean
def clean(raw):
    f = raw["raw_paid_facility"].copy()
    f = f.rename(columns={"#": "src_facility_id", "CMSID": "ccn_raw", "Name": "name", "Address": "address",
                          "Phone Number": "phone", "City": "city", "ZIP": "zip_raw", "County": "county",
                          "No Label": "state", "Operator": "operator_name_src", "Locations website": "website_src",
                          "Operator updated": "operator_updated", "Beds": "beds", "Census": "census",
                          "Rating": "rating", "Abuse icon": "abuse_icon", "Special focus status": "sff_status",
                          "Ownership type": "ownership_type"})
    f["ccn"] = f["ccn_raw"].map(ccn)
    for _, r in f[f.ccn != f.ccn_raw].iterrows():
        dq("facility", r.ccn, "ccn", "leading zero stripped (CCN stored as number)", r.ccn_raw, r.ccn)
    for _, r in f[~f.ccn.str.isdigit()].iterrows():
        dq("facility", r.ccn, "ccn", "alphanumeric CCN (non-standard; verify CMS match)", r.ccn, r.ccn, "flagged")
    f["zip"] = f["zip_raw"].str.zfill(5)
    for _, r in f[f.zip != f.zip_raw].iterrows():
        dq("facility", r.ccn, "zip", "leading zero stripped", r.zip_raw, r.zip)
    f["phone"] = f["phone"].str.replace(r"\D", "", regex=True)
    for col in ["beds", "census", "rating"]:
        f[col] = pd.to_numeric(f[col], errors="coerce")
    for _, r in f[f.census > f.beds].iterrows():
        dq("facility", r.ccn, "census", "census exceeds licensed beds", f"{r.census}/{r.beds}", None, "flagged")
    for _, r in f[f.census.isna()].iterrows():
        dq("facility", r.ccn, "census", "missing census", None, None, "enrich from CMS")
    for _, r in f[f.rating.isna()].iterrows():
        dq("facility", r.ccn, "rating", f"no star rating ({r.sff_status if isinstance(r.sff_status, str) else 'reason not given'})", None, None, "flagged")
    dup_phone = f[f.phone.duplicated(keep=False)]
    for ph, g in dup_phone.groupby("phone"):
        dq("facility", ",".join(g.ccn), "phone", "shared phone across facilities (co-located / shared front desk)",
           ph, None, "kept separate (distinct CCNs)")
    f["website_domain"] = f["website_src"].map(domain_of)
    f["name_key"] = f["name"].map(norm_name)

    o = raw["raw_paid_operator"].copy()
    o = o.rename(columns={"#": "src_operator_id", "Operator": "operator_name_src", "Facilities": "facilities_src",
                          "Beds": "beds_src", "States": "states_src", "Last Updated": "last_updated_src",
                          "Website": "website_src"})
    o["url_type"] = o["website_src"].map(classify_url)
    o["website_domain"] = o.apply(lambda r: domain_of(r.website_src) if r.url_type == "website" else None, axis=1)
    o["linkedin_url"] = o.apply(lambda r: r.website_src if r.url_type == "linkedin" else None, axis=1)
    o["registry_url"] = o.apply(lambda r: r.website_src if r.url_type == "registry" else None, axis=1)
    for _, r in o[o.url_type.isin(["linkedin", "registry"])].iterrows():
        dq("operator", r.src_operator_id, "website", f"'website' is a {r.url_type} URL, not a company domain",
           r.website_src, "moved to " + ("linkedin_url" if r.url_type == "linkedin" else "registry_url"))
    o["operator_type"] = o["operator_name_src"].map(classify_operator)
    o["name_key"] = o["operator_name_src"].map(norm_name)

    p = raw["raw_cms_provider"].copy()
    for col in ["certified_beds", "avg_residents", "overall_rating", "nursing_turnover", "admins_left",
                "shortstay_qm_rating"]:
        p[col] = pd.to_numeric(p[col], errors="coerce")
    p["legal_business_name"] = p["legal_business_name"].replace("Legal Business Name Not Available", None)
    for col in ["provider_name", "legal_business_name"]:          # the live API keeps double spaces; snapshots do not
        p[col] = p[col].str.split().str.join(" ")
    c = raw["raw_cms_chain"].copy()
    for col in ["cms_facility_count", "cms_beds", "cms_chow_12mo"]:
        c[col] = pd.to_numeric(c[col])
    return f, o, p, c


def classify_operator(name):
    if not isinstance(name, str):
        return None
    if "/" in name:
        return "individual"           # multiple named owners, e.g. "Barbara Belew / Melisha Dilks"
    if re.search(r"\bfamily\b", name, re.I):
        return "family"
    if re.search(r"(Hospitals|Health\+|Avera|PeaceHealth|Oswego Health|Ozark Health)", name):
        return "health_system"
    if not BUSINESS_WORDS.search(name) and len(name.split()) in (2, 3):
        return "individual"
    return "company"


# ----------------------------------------------------------------------------- 3. resolve
def resolve(f, o, p, c):
    chain_name = dict(zip(c.chain_id, c.chain_name))
    f = f.merge(p.add_prefix("cms_").rename(columns={"cms_ccn": "ccn"}), on="ccn", how="left", validate="1:1")
    unmatched = f[f.cms_provider_name.isna()]
    for _, r in unmatched.iterrows():
        dq("facility", r.ccn, "ccn", "CCN not found in CMS", r.ccn, None, "flagged")

    # ---- operator table: paid-source operators + operators discovered via CMS for "independents"
    ops = o.copy()
    ops["operator_uid"] = "OPR-" + ops.src_operator_id.str.replace("OP-", "", regex=False)
    ops["origin"] = "paid_source"
    op_by_name = dict(zip(ops.operator_name_src, ops.operator_uid))
    f["operator_uid_src"] = f.operator_name_src.map(op_by_name)

    # CMS chain crosswalk: majority vote of the operator's facilities
    xw = []
    for uid, g in f[f.operator_uid_src.notna()].groupby("operator_uid_src"):
        chains = Counter(x for x in g.cms_chain_id if isinstance(x, str) and x)
        if chains:
            top, n = chains.most_common(1)[0]
            xw.append(dict(operator_uid=uid, cms_chain_id=top, cms_chain_name=chain_name.get(top),
                           chain_match_share=round(n / len(g), 2), facilities_in_sample=len(g)))
        else:
            xw.append(dict(operator_uid=uid, cms_chain_id=None, cms_chain_name=None, chain_match_share=0.0,
                           facilities_in_sample=len(g)))
    xw = pd.DataFrame(xw)
    ops = ops.merge(xw, on="operator_uid", how="left")

    # operating brand for individual/family owners = CMS chain name when CMS names a company
    def brand(r):
        if r.operator_type in ("individual", "family") and isinstance(r.cms_chain_name, str):
            if norm_name(r.cms_chain_name) != norm_name(r.operator_name_src):
                return tc(r.cms_chain_name)
        return None
    ops["operating_brand"] = ops.apply(brand, axis=1)

    # people (owners) table: individuals/families become person records linked to their operator
    persons = []
    for _, r in ops[ops.operator_type.isin(["individual", "family"])].iterrows():
        for nm in [x.strip() for x in r.operator_name_src.split("/")]:
            persons.append(dict(person_uid="PER-" + hashlib.md5(nm.encode()).hexdigest()[:6], full_name=nm,
                                operator_uid=r.operator_uid, role="owner", source="paid_snf_source"))

    # independents: if CMS says they belong to a chain, create/attach that operator (hidden parent)
    new_ops, links = [], []
    for _, r in f.iterrows():
        if isinstance(r.operator_uid_src, str):
            continue
        cid = r.cms_chain_id if isinstance(r.cms_chain_id, str) and r.cms_chain_id else None
        if cid:
            uid = "OPR-CMS" + cid
            if uid not in [x["operator_uid"] for x in new_ops]:
                cr = c[c.chain_id == cid].iloc[0]
                new_ops.append(dict(operator_uid=uid, operator_name_src=tc(cr.chain_name), origin="cms_chain",
                                    operator_type="company", cms_chain_id=cid, cms_chain_name=cr.chain_name,
                                    chain_match_share=1.0, name_key=norm_name(cr.chain_name)))
            f.loc[f.ccn == r.ccn, "operator_uid_src"] = uid
            dq("facility", r.ccn, "operator", "listed as independent but CMS links it to a chain (hidden parent)",
               None, chain_name.get(cid), "re-parented, needs GTM Ops confirm")
        else:
            uid = "OPR-SELF-" + r.ccn
            new_ops.append(dict(operator_uid=uid, operator_name_src=tc(r["name"]), origin="self_operated",
                                operator_type="self_operated", website_domain=r.website_domain,
                                name_key=r.name_key))
            f.loc[f.ccn == r.ccn, "operator_uid_src"] = uid
    ops = pd.concat([ops, pd.DataFrame(new_ops)], ignore_index=True)

    # ---- facility_operator link (effective-dated) + conflict detection vs CMS
    op_chain = dict(zip(ops.operator_uid, ops.cms_chain_id))
    for _, r in f.iterrows():
        uid = r.operator_uid_src
        upd = r.operator_updated if isinstance(r.operator_updated, str) else None
        cms_cid = r.cms_chain_id if isinstance(r.cms_chain_id, str) and r.cms_chain_id else None
        exp = op_chain.get(uid)
        exp = exp if isinstance(exp, str) and exp else None
        renamed = isinstance(r.cms_provider_name, str) and name_sim(r["name"], r.cms_provider_name) < 0.55
        if cms_cid and exp and cms_cid != exp:
            status = "conflict_cms_chain"
        elif cms_cid is None and exp:
            status = "cms_no_chain"
        else:
            status = "agrees" if cms_cid else "no_cms_chain_info"
        links.append(dict(ccn=r.ccn, operator_uid=uid, role="operator", source="paid_snf_source" if
                          r.operator_name_src == r.operator_name_src and isinstance(r.operator_name_src, str)
                          else ("cms_chain" if uid.startswith("OPR-CMS") else "self"),
                          effective_from=upd if upd and upd != BASELINE_LOAD else None,
                          effective_to=None, is_current=1,
                          cms_chain_id=cms_cid, cms_chain_name=chain_name.get(cms_cid),
                          cms_name=r.cms_provider_name, cms_legal_name=r.cms_legal_business_name,
                          renamed_in_cms=int(renamed), cms_status=status))
    links = pd.DataFrame(links)
    for _, r in links[links.cms_status == "conflict_cms_chain"].iterrows():
        dq("facility_operator", r.ccn, "operator", "paid source operator disagrees with CMS chain",
           ops.set_index("operator_uid").loc[r.operator_uid, "operator_name_src"], r.cms_chain_name,
           "review queue" if not r.effective_from else "ownership-change signal")

    # entity-resolution guard: operators with similar names but different CMS chains stay separate
    guards = []
    named = ops[ops.origin == "paid_source"]
    for i, a in named.iterrows():
        for j, b in named.iterrows():
            if j <= i:
                continue
            s = distinct_sim(a.operator_name_src, b.operator_name_src)
            if s >= 0.5:
                same = a.cms_chain_id == b.cms_chain_id and isinstance(a.cms_chain_id, str)
                guards.append(dict(a=a.operator_name_src, b=b.operator_name_src, name_similarity=round(s, 2),
                                   a_chain=a.cms_chain_name, b_chain=b.cms_chain_name,
                                   decision="merge candidate" if same else "keep separate (different CMS chain / states)"))
                if not same:
                    dq("operator", f"{a.src_operator_id},{b.src_operator_id}", "name",
                       "similar operator names - not merged", f"{a.operator_name_src} | {b.operator_name_src}",
                       None, "kept separate")
    return f, ops, links, pd.DataFrame(persons), pd.DataFrame(guards)


# ----------------------------------------------------------------------------- 4. enrich
def enrich(f, ops, links, c):
    # facility golden record: CMS wins on regulated fields, paid source kept for lineage
    f["beds_best"] = f.cms_certified_beds.fillna(f.beds)
    f["residents_best"] = f.cms_avg_residents.fillna(f.census)
    f["occupancy"] = (f.residents_best / f.beds_best).round(3)
    f.loc[f.occupancy > 1.05, "occupancy"] = None          # bad pairs (e.g. combined campuses) -> unknown
    f["rating_best"] = f.cms_overall_rating.fillna(f.rating)
    f["display_name"] = f.cms_provider_name.fillna(f["name"])
    for _, r in f[(f.cms_certified_beds.notna()) & ((f.cms_certified_beds - f.beds).abs() >= 10)].iterrows():
        dq("facility", r.ccn, "beds", "bed count differs from CMS by 10+", r.beds, r.cms_certified_beds,
           "CMS value used")
    fl = f.merge(links[["ccn", "operator_uid", "cms_status", "renamed_in_cms", "effective_from"]], on="ccn")

    roll = fl.groupby("operator_uid").agg(
        facilities=("ccn", "size"), beds=("beds_best", "sum"), residents=("residents_best", "sum"),
        states=("state", lambda s: ", ".join(sorted(set(s)))), avg_rating=("rating_best", "mean"),
        avg_nursing_turnover=("cms_nursing_turnover", "mean"),
        facilities_admin_churn=("cms_admins_left", lambda s: int((s >= 2).sum())),
        sff_or_candidate=("sff_status", lambda s: int(s.notna().sum())),
        low_occupancy_facilities=("occupancy", lambda s: int((s < 0.75).sum())),
        recent_changes=("effective_from", lambda s: int(sum(1 for x in s if isinstance(x, str) and
                                                             months_between(date.fromisoformat(x), TODAY) <= RECENT_MONTHS))),
        cms_conflicts=("cms_status", lambda s: int((s == "conflict_cms_chain").sum())),
    ).reset_index()
    roll["occupancy"] = (roll.residents / roll.beds).round(3)
    ops = ops.merge(roll, on="operator_uid", how="left")
    ops = ops.merge(c[["chain_id", "cms_facility_count", "cms_beds", "cms_states"]],
                    left_on="cms_chain_id", right_on="chain_id", how="left").drop(columns=["chain_id"])
    # true footprint = max(paid source count, CMS chain count); gap = facilities we don't have mapped yet
    ops["facilities_src"] = pd.to_numeric(ops.facilities_src, errors="coerce")
    ops["footprint_facilities"] = ops[["facilities_src", "cms_facility_count", "facilities"]].max(axis=1)
    ops["unmapped_facilities"] = (ops.footprint_facilities - ops.facilities).clip(lower=0)

    # enrichment queue: only spend Clay credits where the gap is real
    q = []
    for _, r in ops.iterrows():
        nm = r.operating_brand if isinstance(r.operating_brand, str) else r.operator_name_src
        big = (r.footprint_facilities or 0) >= 3
        if not isinstance(r.website_domain, str) and r.operator_type != "self_operated":
            q.append(dict(operator_uid=r.operator_uid, task="find_company_domain", query=nm,
                          provider="Clay: Google/Clearbit waterfall -> validate by facility-site backlinks",
                          priority="high" if big else "normal"))
        if not isinstance(r.linkedin_url, str):
            q.append(dict(operator_uid=r.operator_uid, task="find_linkedin_company", query=nm,
                          provider="Clay: LinkedIn company lookup", priority="normal"))
        if big:
            q.append(dict(operator_uid=r.operator_uid, task="find_contacts",
                          query=f"{nm}: COO/VP Ops, Admissions/Intake Director, Regional VP, VP BD, CTO/VP Strategy",
                          provider="Clay: people search -> email waterfall -> verify", priority="high"))
            q.append(dict(operator_uid=r.operator_uid, task="monitor_jobs",
                          query=f"{nm}: admissions, intake, referral, regional director postings",
                          provider="Clay job-change / postings monitor (weekly)", priority="normal"))
        if (r.unmapped_facilities or 0) > 0 and isinstance(r.cms_chain_id, str):
            q.append(dict(operator_uid=r.operator_uid, task="pull_unmapped_facilities",
                          query=f"CMS chain_id={r.cms_chain_id}: {int(r.unmapped_facilities)} facilities not in our DB",
                          provider="CMS Provider Info API (free)", priority="high"))
    return f, ops, pd.DataFrame(q)


# ----------------------------------------------------------------------------- 5. score
def score(ops):
    def fit(r):
        beds = r.beds if r.beds and r.beds > 0 else 0
        fp = r.footprint_facilities or r.facilities or 1
        size = 45 * max(0, min(1, math.log(max(beds, 50) / 50) / math.log(6000 / 50)))
        structure = 15 if fp >= 10 else 10 if fp >= 3 else 5 if fp == 2 else 0
        occ = r.occupancy if r.occupancy == r.occupancy else 0.85
        pain = 10 * max(0, min(1, (0.92 - occ) / 0.27))             # 92% occ -> 0 pts, 65% -> 10 pts
        if (r.avg_nursing_turnover or 0) >= 50:
            pain += 5
        if (r.facilities_admin_churn or 0) >= 1:
            pain += 5
        reach = (5 if isinstance(r.website_domain, str) else 0) + (3 if isinstance(r.linkedin_url, str) else 0) \
            + (2 if isinstance(r.operating_brand, str) or r.operator_type == "company" else 0)
        return pd.Series(dict(fit_size=round(size, 1), fit_structure=structure, fit_pain=round(pain, 1),
                              fit_reach=reach, fit_score=round(size + structure + pain + reach, 1)))
    ops = pd.concat([ops, ops.apply(fit, axis=1)], axis=1)
    ops["tier"] = pd.cut(ops.fit_score, [-1, 30, 45, 60, 101], labels=["D", "C", "B", "A"]).astype(str)
    ops["est_acv_potential"] = (ops.beds.fillna(0) * PRICE_PER_BED).round(-3)

    # legacy tier, reconstructed: facility count + innovation (has website, has LinkedIn, innovation title)
    def legacy(r):
        has_site = isinstance(r.website_src, str)             # LinkedIn / OpenCorporates URLs counted as "website"
        has_li = isinstance(r.linkedin_url, str)
        innov = int(has_site) + int(has_li)                    # innovation-title data not in sample
        fc = r.facilities_src if r.facilities_src == r.facilities_src else r.facilities
        return "A" if fc >= 10 and innov >= 1 else "B" if fc >= 5 else "C" if fc >= 2 else "D"
    ops["legacy_tier"] = ops.apply(legacy, axis=1)
    return ops


# ----------------------------------------------------------------------------- 6. signals
def signals(f, ops, links):
    S = []
    opi = ops.set_index("operator_uid")
    fi = f.set_index("ccn")
    L = links.merge(f[["ccn", "display_name", "name", "city", "state", "beds_best"]], on="ccn")

    # S1 ownership / operator change
    recent = L[L.effective_from.notna()].copy()
    recent["months_ago"] = recent.effective_from.map(lambda x: months_between(date.fromisoformat(x), TODAY))
    recent = recent[recent.months_ago <= RECENT_MONTHS]
    for (uid, eff), g in recent.groupby(["operator_uid", "effective_from"]):
        o = opi.loc[uid]
        prev = sorted(set(x for x in g.cms_chain_name if isinstance(x, str) and x != o.cms_chain_name))
        lagging = len(prev) > 0
        oname = o.operator_name_src + (f" ({o.operating_brand})" if isinstance(o.operating_brand, str) else "")
        fac_list = "; ".join(f"{tc(r.display_name)} ({tc(r.city)}, {r.state}, {int(r.beds_best)} beds)"
                             for _, r in g.iterrows())
        seller = (" from " + ", ".join(tc(p) for p in prev)) if prev else ""
        S.append(dict(signal_type="ownership_change", strength="high" if lagging else "medium",
                      operator_uid=uid, operator=o.operator_name_src, ccns=",".join(g.ccn), event_date=eff,
                      headline=f"{oname} took over {len(g)} facilit{'y' if len(g)==1 else 'ies'}{seller}",
                      detail=fac_list,
                      evidence=("Paid source updated " + eff + f"; CMS ({cms_file_label()} file) still shows previous chain - we are "
                                "ahead of public data") if lagging else ("Paid source updated " + eff + "; CMS agrees"),
                      why_now="New operator re-evaluates admissions workflow and software in the first 90 days; "
                              "acquirers are also growing (more referrals to process).",
                      play="AE: congratulate + 'standardize intake across new buildings' angle; "
                           "if seller is a customer, alert CSM (churn risk) and pitch the buyer.",
                      route_to="Account owner of acquiring operator (HubSpot) + #snf-signals"))
    # S1b stale mapping: CMS shows a different chain AND the building was renamed -> likely unreported change
    stale = L[(L.cms_status == "conflict_cms_chain") & (L.effective_from.isna()) & (L.renamed_in_cms == 1)]
    for _, r in stale.iterrows():
        o = opi.loc[r.operator_uid]
        S.append(dict(signal_type="ownership_change", strength="medium", operator_uid=r.operator_uid,
                      operator=o.operator_name_src, ccns=r.ccn, event_date=None,
                      headline=f"{tc(r['name'])} looks sold: CMS now lists it as '{tc(r.cms_name)}' under "
                               f"{tc(str(r.cms_chain_name))}",
                      detail=f"Paid source still maps it to {o.operator_name_src}",
                      evidence="CMS chain + facility name both changed; paid source not updated since baseline load",
                      why_now="Possible new operator not yet in our CRM; also fixes mis-routing",
                      play="GTM Ops: verify, re-parent facility; route to AE of new operator",
                      route_to="GTM Ops review queue -> AE"))
    # S2 leadership churn: administrator turnover (new decision maker at the building)
    churn = f[f.cms_admins_left >= 2]
    for uid, g in churn.merge(links[["ccn", "operator_uid"]], on="ccn").groupby("operator_uid"):
        o = opi.loc[uid]
        # fire only when it's a pattern, not noise: one building with 3+ departures, or 3+ buildings with 2+
        if not ((g.cms_admins_left >= 3).any() or len(g) >= 3):
            continue
        S.append(dict(signal_type="leadership_churn", strength="high" if len(g) >= 2 else "medium",
                      operator_uid=uid, operator=o.operator_name_src, ccns=",".join(g.ccn), event_date=CMS_META["processing_date"],
                      headline=f"{len(g)} {o.operator_name_src} building{'s' if len(g)>1 else ''} lost 2+ administrators",
                      detail="; ".join(f"{tc(r.display_name)} ({int(r.cms_admins_left)} admins left, "
                                       f"nursing turnover {r.cms_nursing_turnover if r.cms_nursing_turnover==r.cms_nursing_turnover else 'n/a'}%)"
                                       for _, r in g.iterrows()),
                      evidence="CMS Provider Info: administrators who have left (12-mo); production adds Clay job-change",
                      why_now="New administrators/intake leads rebuild processes; turnover = manual intake knowledge walks out",
                      play="BDR: multithread to new administrator + regional VP; 'make intake survive turnover' message",
                      route_to="BDR queue for operator's AE pod"))
    # S3 census pressure: multi-facility operator with several low-occupancy buildings
    # census pressure is a state in this snapshot; fire only where it is widespread across a multi-site operator
    # (production: trigger on month-over-month census decline from PBJ daily staffing/census files)
    pressured = opi[(opi.low_occupancy_facilities >= 3) & (opi.low_occupancy_facilities / opi.facilities >= 0.4)]
    for uid, o in pressured.iterrows():
        g = f.merge(links[["ccn", "operator_uid"]], on="ccn")
        g = g[(g.operator_uid == uid) & (g.occupancy < 0.75)].sort_values("occupancy")
        empty = int((g.beds_best - g.residents_best).sum())
        S.append(dict(signal_type="census_pressure", strength="high" if len(g) >= 4 else "medium",
                      operator_uid=uid, operator=o.operator_name_src, ccns=",".join(g.ccn), event_date=CMS_META["processing_date"],
                      headline=f"{o.operator_name_src}: {len(g)} buildings under 75% occupancy (~{empty} empty beds)",
                      detail="; ".join(f"{tc(r.display_name)} {r.occupancy:.0%}" for _, r in g.head(6).iterrows()),
                      evidence="CMS avg residents / certified beds; production uses month-over-month PBJ census trend",
                      why_now="Empty beds = every referral counts; faster accept/decline decisions fill beds",
                      play="AE: ROI framing - each extra admission accepted per week; target Admissions Director + COO",
                      route_to="Account owner (HubSpot task) + weekly AE digest"))
    s = pd.DataFrame(S)
    s.insert(0, "signal_id", ["SIG-%03d" % (i + 1) for i in range(len(s))])
    tier = dict(zip(ops.operator_uid, ops.tier))
    s["operator_tier"] = s.operator_uid.map(tier)
    s["priority"] = s.apply(lambda r: {"A": 3, "B": 2, "C": 1, "D": 0}.get(r.operator_tier, 0) * 10 +
                            {"high": 5, "medium": 3}.get(r.strength, 1) +
                            {"ownership_change": 4, "leadership_churn": 2, "census_pressure": 1}[r.signal_type], axis=1)
    s["slack_message"] = s.apply(slack_text, axis=1)
    s["hubspot_task"] = s.apply(lambda r: json.dumps({
        "associations": {"company": r.operator_uid}, "subject": f"[{r.signal_type}] {r.headline}",
        "body": f"{r.detail}\nWhy now: {r.why_now}\nPlay: {r.play}\nEvidence: {r.evidence}",
        "priority": "HIGH" if r.strength == "high" else "MEDIUM", "due_in_days": 2 if r.strength == "high" else 5}),
        axis=1)
    return s.sort_values("priority", ascending=False)


def intent(ops, sig):
    """Account priority = fit (who) + intent (when). Intent decays: in production each signal has a half-life."""
    pts = {("ownership_change", "high"): 25, ("ownership_change", "medium"): 15, ("leadership_churn", "high"): 12,
           ("leadership_churn", "medium"): 8, ("census_pressure", "high"): 8, ("census_pressure", "medium"): 5}
    sig = sig.copy()
    sig["pts"] = sig.apply(lambda r: pts.get((r.signal_type, r.strength), 0), axis=1)
    it = sig.groupby("operator_uid").agg(intent_score=("pts", lambda x: min(30, x.sum())),
                                         active_signals=("signal_id", lambda x: ", ".join(x))).reset_index()
    ops = ops.drop(columns=["intent_score", "active_signals"], errors="ignore").merge(it, on="operator_uid", how="left")
    ops["intent_score"] = ops.intent_score.fillna(0)
    ops["priority_score"] = ops.fit_score + ops.intent_score
    return ops


def slack_text(r):
    icon = {"ownership_change": ":house_with_garden:", "leadership_churn": ":busts_in_silhouette:",
            "census_pressure": ":bed:"}[r.signal_type]
    return (f"{icon} *{r.headline}*  (Tier {r.operator_tier}, {r.strength})\n"
            f"> {r.detail}\n*Why now:* {r.why_now}\n*Play:* {r.play}\n_{r.evidence}_")


# ----------------------------------------------------------------------------- 7. publish + inbound router
def inbound_router(form, f, ops, links):
    """Match an inbound form to facility -> operator -> owner. Order: email domain, facility name+state, operator name."""
    trace = []
    email = form.get("email", "")
    dom = email.split("@")[-1].lower() if "@" in email else None
    free = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "aol.com"}
    if dom and dom not in free:
        hit = ops[ops.website_domain == dom]
        trace.append(f"email domain '{dom}' -> {len(hit)} operator match")
        if len(hit) == 1:
            return result(hit.iloc[0], None, "email_domain", trace)
    elif dom:
        trace.append(f"free-mail domain '{dom}' ignored")
    company, st = form.get("company", ""), form.get("state")
    cand = f.copy()
    if st:
        cand = cand[cand.state == st]
    key = set(norm_name(company).split()) - FACILITY_GENERIC
    cand["sim"] = cand.display_name.map(lambda n: name_sim(company, n))
    cand["shares_key"] = cand.display_name.map(lambda n: bool(key & set(norm_name(n).split())))
    cand = cand[(cand.sim >= 0.6) & cand.shares_key].sort_values("sim", ascending=False)
    trace.append(f"facility-name match '{company}' in {st or 'any state'} -> {len(cand)} candidates")
    if len(cand):
        lk = links.set_index("ccn")
        uids = set(lk.loc[cand.ccn, "operator_uid"])
        if len(uids) == 1:
            o = ops.set_index("operator_uid").loc[uids.pop()]
            facility = cand.iloc[0] if len(cand) == 1 or cand.sim.iloc[0] - cand.sim.iloc[1] > 0.1 else None
            trace.append("all candidates roll up to one operator" if len(cand) > 1 else "unique facility")
            return result(o, facility, "facility_name+state", trace)
        trace.append(f"candidates span {len(uids)} operators -> ambiguous")
    on = ops.copy()
    on["sim"] = on.operator_name_src.map(lambda n: name_sim(company, n))
    on = on[on.sim >= 0.7].sort_values("sim", ascending=False)
    if len(on):
        trace.append(f"operator-name match -> {on.iloc[0].operator_name_src}")
        return result(on.iloc[0], None, "operator_name", trace)
    trace.append("no match -> create lead, GTM Ops review")
    return dict(match="none", trace=trace)


def result(o, fac, method, trace):
    return dict(match=method, operator_uid=o.name if o.name and str(o.name).startswith("OPR") else o.get("operator_uid"),
                operator=o.operator_name_src, tier=o.tier,
                facility=None if fac is None else f"{fac.display_name} ({fac.ccn})",
                recent_ownership_change=bool(o.recent_changes), route_to=f"Owner of {o.operator_name_src} (Tier {o.tier})",
                trace=trace)


INBOUND_TESTS = [
    dict(email="demo.lead@pearlhcm.com", company="Pearl Senior Care", state="IL"),
    dict(email="demo.lead1@gmail.com", company="Heritage Manor", state="LA"),
    dict(email="demo.lead2@yahoo.com", company="Heritage Manor Nursing", state="MI"),
    dict(email="demo.lead3@outlook.com", company="Avante Rehabilitation Center", state="TX"),
    dict(email="intake@example.org", company="The Sapphire at Northwoods", state="IL"),
]


def publish(db, f, ops, links, persons, guards, queue, sig, raw):
    OUT.mkdir(exist_ok=True)
    tables = {**raw, "facility": f, "operator": ops, "facility_operator": links, "person": persons,
              "er_guard": guards, "enrichment_queue": queue, "signal": sig, "dq_issue": pd.DataFrame(DQ)}
    for name, df in tables.items():
        df.to_sql(name, db, if_exists="replace", index=False)
    # CRM-ready files: operators = parent companies, facilities = child companies (HubSpot parent/child assoc.)
    ops_out = ops[["operator_uid", "operator_name_src", "operator_type", "operating_brand", "origin", "website_domain",
                   "linkedin_url", "cms_chain_id", "cms_chain_name", "facilities", "footprint_facilities",
                   "unmapped_facilities", "beds", "occupancy", "states", "avg_rating", "tier", "fit_score",
                   "legacy_tier", "est_acv_potential", "recent_changes", "intent_score", "priority_score",
                   "active_signals"]].sort_values("fit_score", ascending=False)
    ops_out.to_csv(OUT / "crm_operators_parent.csv", index=False)
    fac_out = f.merge(links[["ccn", "operator_uid", "cms_status"]], on="ccn")[
        ["ccn", "display_name", "address", "city", "state", "zip", "phone", "operator_uid", "beds_best",
         "residents_best", "occupancy", "rating_best", "sff_status", "abuse_icon", "ownership_type",
         "cms_chain_id", "cms_legal_business_name", "cms_status", "website_domain"]]
    fac_out.to_csv(OUT / "crm_facilities_child.csv", index=False)
    sig.drop(columns=["hubspot_task"]).to_csv(OUT / "signals.csv", index=False)
    pd.DataFrame(DQ).to_csv(OUT / "dq_issues.csv", index=False)
    queue.to_csv(OUT / "enrichment_queue.csv", index=False)
    inbound = [dict(form=t, **inbound_router(t, f, ops, links)) for t in INBOUND_TESTS]
    (OUT / "inbound_routing_tests.json").write_text(json.dumps(inbound, indent=2, default=str))
    export_web(raw, f, ops, links, persons, guards, queue, sig, inbound)
    return inbound


def _records(df, cols=None):
    df = df[cols] if cols else df
    return json.loads(df.to_json(orient="records", date_format="iso"))


def export_web(raw, f, ops, links, persons, guards, queue, sig, inbound):
    """One JSON file for the static explorer (web/). Keep it the only contract between pipeline and UI."""
    dqd = pd.DataFrame(DQ)
    fl = f.merge(links[["ccn", "operator_uid", "cms_status", "renamed_in_cms", "effective_from", "cms_chain_name"]],
                 on="ccn")
    rawf = raw["raw_paid_facility"]
    examples = []
    for want, why in [("45414", "CCN lost its leading zero; CMS join fails without padding"),
                      ("7470", "ZIP lost its leading zero (NJ)"),
                      ("395446", "Building renamed: CMS now calls it IVORY Nursing & Rehabilitation"),
                      ("145312", "Paid source moved it to Pearl in Aug-26; CMS still shows Symphony")]:
        col = "ZIP" if want == "7470" else "CMSID"
        r = rawf[rawf[col] == want].iloc[0]
        c = fl[fl.src_facility_id == r["#"]].iloc[0]
        examples.append(dict(why=why, raw={k: (None if pd.isna(v) else v) for k, v in r.items() if not k.startswith("_")},
                             clean=dict(ccn=c.ccn, zip=c.zip, display_name=c.display_name, operator_uid=c.operator_uid,
                                        cms_chain=c.cms_chain_name, cms_status=c.cms_status,
                                        beds=c.beds_best, occupancy=c.occupancy)))
    stage_counts = [
        dict(id="ingest", n=f"{len(rawf)} + {len(raw['raw_paid_operator'])} + {len(raw['raw_cms_provider'])}",
             label="rows landed (facilities, operators, CMS)"),
        dict(id="clean", n=len(dqd[dqd.entity.isin(["facility", "operator"])]), label="fixes and flags logged"),
        # count by origin, not raw independents: 3 "independents" roll up into 2 CMS-discovered parents
        dict(id="resolve", n=len(ops), label=f"buying accounts ({(ops.origin == 'paid_source').sum()} operators + "
             f"{(ops.origin == 'cms_chain').sum()} CMS-found parents + {(ops.origin == 'self_operated').sum()} "
             f"self-operated)"),
        dict(id="enrich", n=int(f.cms_provider_name.notna().sum()), label="facilities matched to CMS on CCN"),
        dict(id="score", n=int((ops.tier == "A").sum()), label="Tier A accounts"),
        dict(id="signals", n=len(sig), label="signals routed this run"),
        dict(id="publish", n=6, label="CRM files + inbound router"),
    ]
    tm = pd.crosstab(ops.legacy_tier, ops.tier).reindex(index=list("ABCD"), columns=list("ABCD"), fill_value=0)
    app = dict(
        meta=dict(generated_at=str(TODAY), cms_processing_date=CMS_META["processing_date"], price_per_bed=PRICE_PER_BED,
                  recent_months=RECENT_MONTHS, facilities=len(f), operators=len(ops),
                  hidden_parents=int((dqd.issue.str.contains("hidden parent")).sum()),
                  cms_conflicts=int((links.cms_status == "conflict_cms_chain").sum()),
                  renamed=int(links.renamed_in_cms.sum()), dq_issues=len(dqd), signals=len(sig),
                  enrichment_tasks=len(queue)),
        stages=stage_counts, examples=examples,
        tier_matrix=dict(rows=list("ABCD"), cols=list("ABCD"), values=tm.values.tolist()),
        operators=_records(ops, ["operator_uid", "operator_name_src", "operator_type", "operating_brand", "origin",
                                 "website_domain", "linkedin_url", "registry_url", "cms_chain_id", "cms_chain_name",
                                 "chain_match_share", "facilities", "facilities_src", "cms_facility_count",
                                 "footprint_facilities", "unmapped_facilities", "beds", "residents", "occupancy",
                                 "states", "avg_rating", "avg_nursing_turnover", "facilities_admin_churn",
                                 "low_occupancy_facilities", "recent_changes", "cms_conflicts", "fit_size",
                                 "fit_structure", "fit_pain", "fit_reach", "fit_score", "tier", "legacy_tier",
                                 "est_acv_potential", "intent_score", "priority_score", "active_signals"]),
        facilities=_records(fl, ["ccn", "name", "display_name", "city", "state", "zip", "operator_uid",
                                 "operator_name_src", "operator_updated", "effective_from", "beds_best",
                                 "residents_best", "occupancy", "rating_best", "sff_status", "abuse_icon",
                                 "ownership_type", "cms_chain_name", "cms_legal_business_name", "cms_status",
                                 "renamed_in_cms", "cms_admins_left", "cms_nursing_turnover", "website_domain"]),
        signals=_records(sig),
        dq=_records(dqd), queue=_records(queue), er_guard=_records(guards), persons=_records(persons),
        inbound=inbound,
    )
    (WEB / "app.json").write_text(json.dumps(app, default=str, separators=(",", ":")).replace("NaN", "null"))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="pull CMS live instead of the saved snapshot")
    ap.add_argument("--save-snapshot", action="store_true", help="with --live: write the pull to data/cms/ as a dated snapshot")
    a = ap.parse_args(argv)
    DQ.clear()                     # module-level log; reset so repeated runs (tests) do not double-count
    OUT.mkdir(exist_ok=True)
    WEB.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    raw = ingest(a.live)
    if a.live and a.save_snapshot:
        print("saved", save_snapshot(raw["raw_cms_provider"], raw["raw_cms_chain"]).relative_to(ROOT))
    f, o, p, c = clean(raw)
    f, ops, links, persons, guards = resolve(f, o, p, c)
    f, ops, queue = enrich(f, ops, links, c)
    ops = score(ops)
    sig = signals(f, ops, links)
    ops = intent(ops, sig)
    inbound = publish(db, f, ops, links, persons, guards, queue, sig, raw)
    print(f"facilities={len(f)} operators={len(ops)} links={len(links)} persons={len(persons)} "
          f"dq_issues={len(DQ)} enrichment_tasks={len(queue)} signals={len(sig)}")
    print(ops.tier.value_counts().to_dict(), "legacy:", ops.legacy_tier.value_counts().to_dict())
    return f, ops, links, sig, inbound


if __name__ == "__main__":
    main()
