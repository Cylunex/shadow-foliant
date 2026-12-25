import json
import sqlite3
from unittest.mock import patch

import pytest

from application.decision_capsule import build_capsule
from application.nomination_review import review_cached_nominations, complete_nomination
from application.research_cases import ResearchCases, _review_response
from application.results import payload_hash
from data.research_store import ResearchStore

NOW = "2030-01-01T19:00:00+08:00"
PUBLISHED = "2026-09-04T09:50:00+08:00"
DAY = PUBLISHED[:10]


@pytest.fixture
def cases(tmp_path, monkeypatch):
    monkeypatch.setenv("RESEARCH_CASE_AUTO_REVIEW_ENABLED", "true")
    store = ResearchStore(str(tmp_path / "cases.db"), connect_fn=sqlite3.connect)
    service = ResearchCases(store)
    picks = [dict(symbol=str(600000 + i), rank=i, top15_rank=i, run_id="run", manifest_id="manifest",
                  selection_date=DAY, final_score=90-i, final_reason="当期排名", valuation_as_of=DAY)
             for i in range(1, 6)]
    meta = {"manifest_id": "manifest", "policy_hash": "policy"}
    capsule = build_capsule(run_id="run", metadata=meta, top15=picks, top5=picks, published_at=PUBLISHED)
    with service.repo.transaction() as cur:
        cur.execute("""INSERT INTO selection_runs
            (run_id,selection_date,created_at,status,primary_source,universe_count,eligible_count,final_count,
             coverage,comparison,metadata,publication_status,published_at)
            VALUES ('run',?,?,'success','local',5,5,5,1,'{}','{}','published',?)""", (DAY, PUBLISHED, PUBLISHED))
        cur.execute("""INSERT INTO selection_input_manifests
            (manifest_id,run_id,decision_context,universe_snapshot_id,market_dataset_ids,valuation_dataset_ids,
             financial_revision_set_id,event_dataset_id,policy_version,policy_hash,policy_payload,code_revision,
             schema_version,created_at)
            VALUES ('manifest','run','{}','u','[]','["batch"]','f','e','v','policy','{}','r','v',?)""", (PUBLISHED,))
        for name, data in (("formal_top5", picks), ("formal_top15", picks), ("decision_capsule", capsule)):
            store._insert_selection_artifact(cur, "run", name, data, meta)
        cur.execute("""INSERT INTO research_dataset_batches VALUES
                    ('batch','valuation','fixture',?,?,'v','ok',5,'hash')""", (DAY, PUBLISHED))
        for row in picks:
            symbol = row["symbol"]
            valuation = json.dumps(dict(symbol=symbol, trade_date=DAY, pb=2))
            cur.execute("INSERT INTO research_valuation_observations VALUES (?,'batch',?,?,?,'fixture',?,?)",
                        (symbol, symbol, DAY, DAY, PUBLISHED, valuation))
    service.seed(capsule)
    return service


def test_five_daily_picks_keep_three_deep_slots_and_scoped_evidence(cases):
    repo = cases.repo
    for old in repo.list("case"):
        repo.put("case", old["symbol"], {**old, "capsule_id": "later"}, expected_revision=1)
    with patch("core.llm_router.get_router") as router:
        router.return_value.call.return_value = ("", "none")
        result = cases.review(now=NOW)
        assert result["reviewed"] == 5 and result["archive_reviews"] == 2
        assert cases.review(now=NOW)["reviewed"] == 0
        assert router.return_value.call.call_count == result["token_calls"] == 3
    assert repo.get("review_budget", NOW[:10])["cases"] == 3
    reviews = repo.list("case_investigation")
    assert len(reviews) == 5
    for review in reviews:
        assert review["evidence"]["case"]["revision"] == 1
        assert review["evidence"]["valuation_source"]["dataset_id"] == "batch"
        assert review["evidence_hash"] == payload_hash(review["evidence"])
        assert review["status"] == "draft" and not review["verified_conclusion"]
        assert "滚动市盈率" in review["missing"] and DAY in review["summary"]
        if review["model_calls"]:
            assert review["model_error_category"] == "model_unavailable"


def test_full_budget_leaves_urgent_work_for_model(cases, monkeypatch):
    cases.repo.put("review_budget", NOW[:10], {"cases": 3})
    cases.event("600001", dict(event_id="event:urgent", severity="major", source_id="s", published_at=PUBLISHED))
    assert cases.review(now=NOW, limit=0)["reviewed"] == 0
    monkeypatch.setenv("RESEARCH_CASE_AUTO_REVIEW_ENABLED", "false")
    assert cases.review(now=NOW)["reviewed"] == 0
    monkeypatch.setenv("RESEARCH_CASE_AUTO_REVIEW_ENABLED", "true")
    result = cases.review(now=NOW)
    assert result["archive_reviews"] == 5 and result["token_calls"] == 0
    assert result["queue"] == {"complete": 5, "pending": 1}
    assert cases.repo.claim("case_review", now=NOW)[0]["event_id"] == "event:urgent"


@pytest.mark.parametrize("statement", [
    "UPDATE selection_artifacts SET payload='[]' WHERE artifact_type='formal_top5'",
    "UPDATE selection_runs SET publication_status='unpublished'",
    "UPDATE research_valuation_observations SET retrieved_at='2026-09-04T02:00:00+00:00'",
    "UPDATE research_valuation_observations SET dataset_id='later'",
    "UPDATE research_reliability_records SET owner_id='private' WHERE kind='case'",
    "UPDATE research_reliability_records SET payload='{}' WHERE kind='case_event'",
])
def test_missing_archive_never_uses_current_case_or_marks_done(cases, statement):
    with cases.repo.transaction() as cur:
        cur.execute(statement)
    count, gaps = review_cached_nominations(cases.repo, NOW)
    assert count == 0 and sum(gaps.values()) == 5
    assert cases.repo.work_status("case_review") == {"pending": 5}
    assert cases.repo.list("case_investigation") == []


def test_skip_claimed_task_and_rollback_together(cases):
    repo = cases.repo
    claimed = repo.claim("case_review", now=NOW, limit=1)[0]
    with pytest.raises(RuntimeError):
        with repo.transaction() as cur:
            assert complete_nomination(cur, claimed["work_id"], NOW) is None
            cur.execute("SELECT work_id FROM research_reliability_work WHERE attempts=0 LIMIT 1")
            assert complete_nomination(cur, cur.fetchone()[0], NOW)
            raise RuntimeError
    assert repo.work_status("case_review") == {"pending": 5}
    assert not repo.list("case_investigation")
    assert review_cached_nominations(repo, NOW) == (4, {})
    assert review_cached_nominations(repo, NOW) == (0, {})


def test_strict_model_response():
    assert _review_response('```json\n{"summary":"需核实","missing":["来源"]}\n```', 'm') == ("需核实", ["来源"])
    for raw, reason in [("", "empty_response"), ("bad", "invalid_json"),
                        ('{"summary":"x","missing":"abc"}', "invalid_response_schema")]:
        with pytest.raises(ValueError, match=reason):
            _review_response(raw, "m")
