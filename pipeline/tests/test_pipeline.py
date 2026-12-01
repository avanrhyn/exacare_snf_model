"""Unit tests for the matching helpers + golden tests on the full pipeline run (sample data + CMS snapshot)."""
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pipeline as P  # noqa: E402


# ----------------------------------------------------------------------------- unit
def test_ccn_restores_leading_zero():
    assert P.ccn("45414") == "045414"
    assert P.ccn("145312") == "145312"


@pytest.mark.parametrize("url,kind", [
    ("https://www.linkedin.com/company/acme-health", "linkedin"),
    ("https://opencorporates.com/companies/us_oh/123", "registry"),
    ("https://www.pearlhcm.com/", "website"),
    (None, "none"),
    ("", "none"),
])
def test_classify_url(url, kind):
    assert P.classify_url(url) == kind


def test_distinct_sim_ignores_generic_words():
    # why name similarity alone must never merge operators: these three Paramounts are different companies
    assert P.distinct_sim("Paramount Care Centers", "Paramount Healthcare") == 1.0


def test_classify_operator():
    assert P.classify_operator("Moishe Mayer") == "individual"
    assert P.classify_operator("Tenenbaum Family") == "family"
    assert P.classify_operator("Barbara Belew / Melisha Dilks") == "individual"
    assert P.classify_operator("Pearl Healthcare") == "company"


def test_cms_query_pages_past_api_limit(monkeypatch):
    """The CMS API caps limit at 1500; the client must keep paging with offset until a short page."""
    calls = []

    class Resp:
        def __init__(self, n):
            self.n = n

        def raise_for_status(self):
            pass

        def json(self):
            return {"results": [{"i": k} for k in range(self.n)]}

    def fake_post(url, json, timeout):
        calls.append(json["offset"])
        assert json["limit"] <= 1500
        return Resp(P.CMS_PAGE if len(calls) == 1 else 7)

    import requests
    monkeypatch.setattr(requests, "post", fake_post)
    df = P.cms_query("chain_id", ["1"], ["chain_id"])
    assert calls == [0, P.CMS_PAGE]
    assert len(df) == P.CMS_PAGE + 7


# ----------------------------------------------------------------------------- golden (one full run)
@pytest.fixture(scope="module")
def run():
    # pin to the frozen Oct-2026 snapshot and assignment date, so golden numbers survive monthly refreshes
    mp = pytest.MonkeyPatch()
    mp.setattr(P, "TODAY", date(2026, 12, 1))
    mp.setattr(P, "latest_snapshot", lambda: P.CMS_DIR / "provider_info_snapshot_2026-10.txt")
    f, ops, links, sig, inbound = P.main([])
    mp.undo()
    return dict(f=f, ops=ops, links=links, sig=sig, inbound=inbound, dq=pd.DataFrame(P.DQ))


def test_accounts(run):
    assert len(run["f"]) == 426
    assert len(run["ops"]) == 63
    assert run["ops"].operator_uid.is_unique


def test_hidden_parents(run):
    hidden = run["dq"][run["dq"].issue.str.contains("hidden parent")]
    assert len(hidden) == 3
    assert set(hidden["after"]) == {"SABER HEALTHCARE GROUP", "CREATIVE SOLUTIONS IN HEALTHCARE"}


def test_ownership_change_signal(run):
    assert run["sig"].headline.str.contains("Pearl Healthcare took over 2 facilities from Symphony Care Network",
                                            regex=False).any()


def test_paramount_not_merged(run):
    para = run["ops"][run["ops"].operator_name_src.str.startswith("Paramount")]
    assert len(para) == 3
    assert para.operator_uid.nunique() == 3


def test_every_facility_has_exactly_one_current_operator(run):
    assert run["links"].ccn.is_unique
    assert set(run["links"].ccn) == set(run["f"].ccn)


@pytest.mark.parametrize("form,operator", [
    (dict(email="demo.lead1@gmail.com", company="Heritage Manor", state="LA"), "Pathway Management"),
    (dict(email="demo.lead2@yahoo.com", company="Heritage Manor Nursing", state="MI"), "Pioneer Health Care"),
    (dict(email="demo.lead@pearlhcm.com", company="Pearl Senior Care", state="IL"), "Pearl Healthcare"),
])
def test_inbound_router(run, form, operator):
    r = P.inbound_router(form, run["f"], run["ops"], run["links"])
    assert r["operator"] == operator
