"""RPL FastAPI, PostgreSQL and Mustaqeem contract tests with disposable data."""
import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest

backend = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(backend))
if (os.getenv("RPL_BI_SYNTHETIC_TEST") != "1"
        or not os.getenv("POSTGRES_HOST", "").startswith("/tmp/rpl-bi-pgdata.")
        or os.getenv("POSTGRES_DB") != "rpl_bi_test"):
    pytest.skip("Requires the private disposable RPL BI cluster.", allow_module_level=True)

import psycopg2
from fastapi.testclient import TestClient

import api
from v2.db import connect

ROOT = "/api/v1/business-intelligence"
HEAD = {"x-boss-agent-key": "synthetic-local-reporting-key-001"}
JAN = {"from": "2025-01-01", "to": "2025-01-31"}
SINGLE = {"from": "2025-01-15", "to": "2025-01-15"}


@pytest.fixture(scope="module")
def app_fixture(tmp_path_factory):
    manifest = tmp_path_factory.mktemp("coverage") / "coverage.json"
    fixture_names = {"daily": "Fixture Bags", "weight": "Fixture KG", "monthly": "Fixture Monthly",
                     "denied": "Outside Team"}
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("RPL_BI_KEY", HEAD["x-boss-agent-key"])
        patch.setenv("RPL_BI_COVERAGE_FILE", str(manifest))
        with TestClient(api.app) as client:
            with connect() as db, db.cursor() as cur:
                teams = {}
                for key, name in fixture_names.items():
                    cur.execute("INSERT INTO teams(name) VALUES (%s) RETURNING id", (name,))
                    teams[key] = cur.fetchone()[0]
                roles = (("reporter", "Fixture Reporter", "super_user", ""),
                         ("limited", "Fixture Limited", "team_leader", fixture_names["daily"]),
                         ("person", "Fixture Khurram", "user", fixture_names["daily"]),
                         ("missing", "Fixture No History", "user", fixture_names["daily"]),
                         ("kg", "Fixture Ali", "user", fixture_names["weight"]),
                         ("legacy", "Fixture Legacy", "user", fixture_names["monthly"]),
                         ("outside", "Outside Person", "user", fixture_names["denied"]))
                users = {}
                for key, name, role, team in roles:
                    cur.execute("""INSERT INTO users(username,password,role,team)
                                VALUES (%s,'unused-test-hash',%s,%s) RETURNING id""", (name, role, team))
                    users[key] = cur.fetchone()[0]
                    if team and key != "missing":
                        cur.execute("""INSERT INTO user_team_history(user_id,username,team,start_date)
                                    VALUES (%s,%s,%s,'2024-01-01')""",
                                    (users[key], "Old label" if key == "person" else name, team))
                for name in ("Fixture Client", "Outside Client"):
                    cur.execute("INSERT INTO clients(name) VALUES (%s)", (name,))
                cur.execute("INSERT INTO products(name,category) VALUES ('Fixture Product','Synthetic')")
                for key, name, layout, occurred, quantity in (
                    ("daily", "Fixture Khurram", "date_excel", "2025-01-15", 12),
                    ("daily", "Fixture Khurram", "date_excel", "2025-01-16", 4),
                    ("weight", "Fixture Ali", "date_excel", "2025-01-15", 300.5),
                    ("monthly", "Fixture Legacy", "monthly_excel", "2025-01-01", 111),
                    ("denied", "Outside Person", "date_excel", "2025-01-15", 777),
                ):
                    team = fixture_names[key]
                    cur.execute("INSERT INTO import_batches(team, filename, layout) VALUES (%s,'synthetic.xlsx',%s) RETURNING id",
                                (team, layout))
                    import_id = cur.fetchone()[0]
                    cur.execute("""INSERT INTO sales_entries
                        (team,sales_person,client_name,product,year,month,quantity,entry_date,import_id)
                        VALUES (%s,%s,%s,'Fixture Product',2025,'Jan',%s,%s,%s)""",
                                (team, name, "Outside Client" if key == "denied" else "Fixture Client",
                                 quantity, occurred, import_id))
                for kind, created in (("In Person", "2025-01-15T09:00:00Z"),
                                      ("Future Scheduled", "2025-01-14T00:00:00Z"),
                                      ("Future Scheduled", "2025-01-15T21:00:00Z")):
                    cur.execute("""INSERT INTO visit_entries
                        (created_by,created_at,team,sales_person,client_name,product,meeting_date,
                         meeting_time,meeting_type,meeting_status,next_meeting_date)
                        VALUES ('fixture',%s,%s,'Fixture Khurram','Fixture Client','Fixture Product',
                                '2025-01-15','09:00',%s,'Open','2025-01-20')""",
                                (created, fixture_names["daily"], kind))
                cur.execute("""INSERT INTO sales_targets
                        (user_id,username,team,target_year,target_month,target_value,target_type)
                        VALUES (%s,'Fixture Khurram',%s,2025,'Jan',30,'QTY')""",
                            (users["person"], fixture_names["daily"]))
            days = [["2025-01-01", "2025-12-31"]]
            data = {"teams": {str(team_id): {
                "sales": {"closed_windows": days, "quantity_unit": "KG" if key == "weight" else "bags"},
                **{metric: {"closed_windows": days} for metric in ("visits", "activities", "followups")},
            } for key, team_id in teams.items()}}
            manifest.write_text(json.dumps(data))
            manifest.chmod(0o600)
            patch.setenv("RPL_BI_USER_ID", str(users["reporter"]))
            yield client, users, teams, manifest


def get(client, route, **params):
    response = client.get(ROOT + route, params={"company": "RESSICHEM", **params}, headers=HEAD)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def test_directory_permissions_and_literal_partial_match(app_fixture, monkeypatch):
    client, users, _, _ = app_fixture
    directory = get(client, "/salespeople")
    assert directory["complete"]
    assert {"id": str(users["person"]), "name": "Fixture Khurram"} in directory["salespeople"]
    assert get(client, "/salespeople", q="Khurr")["salespeople"] == [
        {"id": str(users["person"]), "name": "Fixture Khurram"}]
    assert get(client, "/salespeople", q="%")["salespeople"] == []
    assert client.get(ROOT + "/salespeople", params={"company": "RESSICHEM"}).status_code == 401
    assert client.get(ROOT + "/salespeople", params={"company": "HUTAIB"}, headers=HEAD).status_code == 403
    assert client.post(ROOT + "/salespeople", headers=HEAD).status_code == 405
    monkeypatch.setenv("RPL_BI_USER_ID", str(users["limited"]))
    directory = get(client, "/salespeople")
    assert {row["id"] for row in directory["salespeople"]} == {
        str(users["person"]), str(users["missing"]), str(users["limited"])}
    response = client.get(ROOT + "/salesperson-activity", headers=HEAD,
                          params={"company": "RESSICHEM", "metric": "sales",
                                  "salesperson_id": str(users["outside"]), **SINGLE})
    assert response.status_code == 404


def test_sales_uses_verified_units_and_never_midnight_monthly_placeholder(app_fixture):
    client, users, _, _ = app_fixture
    ids = f"{users['person']},{users['kg']}"
    batch = get(client, "/salesperson-activity", salesperson_ids=ids, metric="sales", **SINGLE)
    assert [row["totals"] for row in batch["reports"]] == [{"bags": "12"}, {"KG": "300.5"}]
    monthly = get(client, "/salesperson-activity", salesperson_id=users["legacy"], metric="sales", month="2025-01")
    assert monthly["totals"] == {"bags": "111"}
    day = get(client, "/salesperson-activity", salesperson_id=users["legacy"], metric="sales", **{
        "from": "2025-01-01", "to": "2025-01-01"})
    assert day["coverage"] == "unavailable" and day["coverage_reason"] == "sales_provenance_or_unit_unverified"
    assert "totals" not in day
    annual = get(client, "/salesperson-activity", salesperson_id=users["person"], metric="sales", year="2025")
    assert annual["totals"] == {"bags": "16"} and annual["to"] == "2025-12-31"


def test_history_uses_stable_id_and_missing_history_stays_unavailable(app_fixture):
    client, users, _, _ = app_fixture
    # Current team membership without dated history cannot certify a past window.
    missing = get(client, "/salesperson-activity", salesperson_id=users["missing"],
                  metric="sales", **SINGLE)
    assert missing["coverage"] == "unavailable"
    assert missing["coverage_reason"] == "membership_history_incomplete" and "totals" not in missing
    # Historical username is a mutable display label; the stable ID and full
    # effective-dated team assignment remain sufficient evidence.
    renamed = get(client, "/salesperson-activity", salesperson_id=users["person"],
                  metric="visits", **SINGLE)
    assert renamed["coverage"] == "complete" and renamed["count"] == 2


def test_undone_import_rows_do_not_enter_certified_totals(app_fixture):
    client, users, teams, _ = app_fixture
    with connect() as db, db.cursor() as cur:
        cur.execute("""INSERT INTO import_batches(team, filename, layout, undone_at)
                    VALUES ('Fixture Bags','synthetic-undone.xlsx','date_excel',now()) RETURNING id""")
        batch = cur.fetchone()[0]
        cur.execute("""INSERT INTO sales_entries
                    (team,sales_person,client_name,product,year,month,quantity,entry_date,import_id)
                    VALUES ('Fixture Bags','Fixture Khurram','Fixture Client','Fixture Product',
                            2025,'Jan',999,'2025-01-15',%s)""", (batch,))
    result = get(client, "/team-performance", team_ids=str(teams["daily"]),
                 metric="sales", **SINGLE)["reports"][0]
    assert result["coverage"] == "complete" and result["totals"] == {"bags": "12"}


def test_visits_followups_targets_and_catalog(app_fixture, monkeypatch):
    client, users, teams, manifest = app_fixture
    for metric, expected in (("visits", 2), ("activities", 3)):
        row = get(client, "/salesperson-activity", salesperson_id=users["person"], metric=metric, **SINGLE)
        assert row["count"] == expected
    followups = get(client, "/salesperson-activity", salesperson_id=users["person"], metric="followups",
                    **{"from": "2025-01-20", "to": "2025-01-20"})
    assert followups["count"] == 3
    no_visits = get(client, "/salesperson-activity", salesperson_id=users["kg"], metric="visits", **SINGLE)
    assert no_visits["coverage"] == "complete" and no_visits["count"] == 0
    team = get(client, "/monthly-targets", team_id=teams["daily"], month="2025-01")
    assert team["achievements"] == [{"unit": "bags", "target": "30", "achieved": "16", "comparison": "full_month"}]
    monkeypatch.setenv("RPL_BI_USER_ID", str(users["limited"]))
    assert [row["name"] for row in get(client, "/catalog", kind="customers")["records"]] == ["Fixture Client"]
    assert get(client, "/catalog", kind="products")["records"][0]["category"] == "Synthetic"
    assert get(client, "/team-performance", metric="sales", **SINGLE)["reports"][0]["totals"] == {"bags": "12"}
    monkeypatch.setenv("RPL_BI_COVERAGE_FILE", str(manifest.parent / "no-file"))
    missing = get(client, "/salesperson-activity", salesperson_id=users["person"], metric="visits", **SINGLE)
    assert missing["coverage"] == "unavailable" and missing["coverage_reason"] == "coverage_not_certified"
    assert "count" not in missing


def test_mustaqeem_client_through_fastapi_and_postgresql(app_fixture, monkeypatch):
    path = os.getenv("MUSTAQEEM_SYNTHETIC_PATH")
    if not path:
        pytest.fail("Set MUSTAQEEM_SYNTHETIC_PATH to the Mustaqeem development checkout")
    monkeypatch.syspath_prepend(path)
    monkeypatch.setenv("SALES_STRUCTURED_API", "1")
    import sales_client
    import sales_records

    client, users, _, manifest = app_fixture
    key_path = manifest.parent / "synthetic-reporting-key"
    key_path.write_text(HEAD["x-boss-agent-key"])
    key_path.chmod(0o600)
    monkeypatch.setenv("SALES_STRUCTURED_KEY_FILE", str(key_path))
    monkeypatch.setattr(sales_client, "BASE", "https://rpl-synthetic.invalid")
    monkeypatch.setattr(sales_client, "KEY", "")
    def transport(request, timeout):
        target = urlsplit(request.full_url)
        assert request.method == "GET" and request.data is None and timeout <= 8
        response = client.get(f"{target.path}?{target.query}", headers=dict(request.header_items()))
        if response.is_error:
            raise HTTPError(request.full_url, response.status_code, "synthetic HTTP error", {}, None)
        return response.headers["content-type"], response.content
    monkeypatch.setattr(sales_client, "read_json_response", transport)
    names = sales_records.identities(["fixture khurram", "fixture ali"])
    assert names == {"fixture khurram": str(users["person"]), "fixture ali": str(users["kg"])}
    window = ("2025-01-15", "2025-01-15")
    plan = {"people": list(names), "metrics": ["sales", "visits", "activities"], "window": window}
    text, verified = sales_records.direct(plan)
    assert verified and "12 bags" in text and "300.5 KG" in text and "Visits: 2" in text, text
    assert "Combined sales withheld" in text
    assert sales_records.activity(names["fixture ali"], "visits", window).values == (("visits", 0),)
    rows, total = sales_records.team_reports("sales", window)
    assert len(rows) < total and any(result.values == (("bags", 12),) for _, _, result in rows)
    key_path.chmod(0o644)
    with pytest.raises(sales_records.EvidenceError, match="not configured"):
        sales_records.identities(["fixture khurram"])
