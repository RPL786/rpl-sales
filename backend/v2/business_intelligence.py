"""Versioned, read-only reports for the Ressichem Console."""
from calendar import month_abbr, monthrange
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hmac
import json
import os
import re
import stat

import psycopg2
from fastapi import APIRouter, Header, HTTPException, Query, Response

from .db import connect
from .permissions import VIEW_REPORTS, VIEW_TEAM_VISITS, resolve_access
from .visits import _DONE_VISIT

router = APIRouter(prefix="/api/v1/business-intelligence", tags=["business-intelligence"])
COMPANY = "RESSICHEM"
ZONE = "Asia/Karachi"
PAKISTAN = timezone(timedelta(hours=5))
ROLES = ("user", "team_leader")
METRICS = {"sales", "visits", "activities", "followups"}
MONTHS = {name.lower(): month for month, name in enumerate(month_abbr) if name}
MAX_PEOPLE = 8
MAX_TEAMS = 32


def safe_response(response):
    response.headers["Cache-Control"] = "no-store"


def envelope(**values):
    return dict(schema_version=1, company=COMPANY, **values)


def private_read(path, limit):
    if not path or not os.path.isabs(path):
        return b""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o037 or info.st_nlink != 1 or info.st_size > limit:
            return b""
        raw = handle.read(limit + 1)
    return raw if len(raw) <= limit else b""


def valid_request(company, key):
    path = os.getenv("RPL_BI_KEY_FILE")
    try:
        configured = private_read(path, 4096).decode("ascii").strip() if path else os.getenv("RPL_BI_KEY", "").strip()
    except (OSError, UnicodeError):
        configured = ""
    principal = os.getenv("RPL_BI_USER_ID", "")
    if len(configured) < 24 or not re.fullmatch(r"[1-9][0-9]{0,9}", principal):
        raise HTTPException(503, "Structured reports are not configured.", headers={"Cache-Control": "no-store"})
    if not hmac.compare_digest(configured.encode(), key.encode()):
        raise HTTPException(401, "Invalid reporting credentials.", headers={"Cache-Control": "no-store"})
    if company != COMPANY:
        raise HTTPException(403, "Company outside reporting scope.", headers={"Cache-Control": "no-store"})
    return int(principal)


@contextmanager
def reporting(company, key):
    principal = valid_request(company, key)
    try:
        conn = connect()
        try:
            conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '5s'")
                cur.execute("SET LOCAL idle_in_transaction_session_timeout = '10s'")
                cur.execute("""SELECT id, username, role, COALESCE(team, ''), CURRENT_TIMESTAMP
                    FROM users WHERE id=%s AND COALESCE(is_active, TRUE)
                    AND NULLIF(TRIM(COALESCE(inactive_date, '')), '') IS NULL""", (principal,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(403, "Reporting account is not active.")
                access = resolve_access(dict(zip(("user_id", "username", "role", "team"), row[:4])))
                if not access.can(VIEW_REPORTS):
                    raise HTTPException(403, "Reporting account lacks report permission.")
                # Facts in V1 store team names. Ambiguous aliases cannot partition data safely.
                cur.execute("""SELECT id, name, COUNT(*) OVER (PARTITION BY LOWER(TRIM(name)))
                               FROM teams ORDER BY id""")
                teams = {id_: name for id_, name, matches in cur.fetchall()
                         if name and matches == 1 and access.allows_team(name)}
                yield cur, access, teams, row[4]
        finally:
            conn.close()
    except HTTPException as exc:
        if exc.status_code < 500:
            raise HTTPException(exc.status_code, exc.detail, headers={"Cache-Control": "no-store"}) from None
        raise HTTPException(503, "The reporting database is unavailable.",
                            headers={"Cache-Control": "no-store"}) from None
    except psycopg2.Error:
        raise HTTPException(503, "The reporting query could not be completed.",
                            headers={"Cache-Control": "no-store"}) from None


def coverage():
    """Read independently certified source coverage. Unconfigured periods stay unavailable."""
    try:
        data = json.loads(private_read(os.getenv("RPL_BI_COVERAGE_FILE"), 256_000))
    except (OSError, ValueError):
        return {}
    if isinstance(data, dict) and isinstance(data.get("teams"), dict):
        return data["teams"]
    return {}


def iso(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError
    return date.fromisoformat(value)


def date_window(start, end, month, year, zone, *, today):
    try:
        if zone != ZONE or sum((bool(start or end), bool(month), bool(year))) != 1:
            raise ValueError
        if month:
            if not re.fullmatch(r"\d{4}-\d{2}", month):
                raise ValueError
            first = iso(f"{month}-01")
            last = first.replace(day=monthrange(first.year, first.month)[1])
        elif year:
            if not re.fullmatch(r"\d{4}", year):
                raise ValueError
            first, last = date(int(year), 1, 1), date(int(year), 12, 31)
        else:
            first, last = iso(start), iso(end)
        if month or year:
            last = min(last, today)
        if not first <= last <= today or (last - first).days >= 366:
            raise ValueError
        return first, last
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, "Choose an exact Pakistan date range, month or year, up to 366 days.") from None


def policy(manifest, team_id, metric, window):
    team = manifest.get(str(team_id))
    states = team.get(metric) if isinstance(team, dict) else None
    if not isinstance(states, dict) or not isinstance(states.get("closed_windows"), list):
        return None
    for closed in states["closed_windows"]:
        try:
            if isinstance(closed, list) and len(closed) == 2 and iso(closed[0]) <= window[0] <= window[1] <= iso(closed[1]):
                return states
        except (TypeError, ValueError):
            continue
    return None


def directory(cur, teams, *, ids=(), term=""):
    # Do not broaden the query when a scoped caller has no visible teams.
    if not teams:
        return []
    team_names = [name.strip().lower() for name in teams.values()]
    key = term.strip().lower()
    escaped = key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    cur.execute("""SELECT u.id, u.username
        FROM users u WHERE u.role=ANY(%s)
        AND (LOWER(TRIM(u.team))=ANY(%s) OR EXISTS (
            SELECT 1 FROM user_team_history h WHERE h.user_id=u.id AND LOWER(TRIM(h.team))=ANY(%s)))
        AND (%s OR u.id=ANY(%s))
        AND LOWER(u.username) LIKE %s
        ORDER BY LOWER(u.username), u.id LIMIT 5001""",
                (list(ROLES), team_names, team_names, not ids, list(ids), f"%{escaped}%"))
    return cur.fetchall()


def source_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,9}", value) or int(value) > 2147483647:
        raise HTTPException(400, "Use stable numeric salesperson IDs.")
    return int(value)


def person_assignments(cur, person_id, teams, window):
    # user_id is the stable identity key. Historical username is a display
    # snapshot and can legitimately differ after a rename or normalization.
    # Requiring both fields to match silently discards valid history and makes
    # otherwise covered reports unavailable. Never fall back to current team:
    # complete effective-dated history remains required for historical totals.
    cur.execute("""SELECT team, start_date, end_date FROM user_team_history
                WHERE user_id = %s""", (person_id,))
    known = {name.strip().lower(): id_ for id_, name in teams.items()}
    days = {}
    for team, start, end in cur.fetchall():
        try:
            first = max(window[0], iso(start))
            last = min(window[1], iso(end)) if end else window[1]
        except ValueError:
            return {}
        for offset in range(max(0, (last - first).days + 1)):
            day = first + timedelta(days=offset)
            team_id = known.get(team.strip().lower())
            # Out-of-scope dates and overlapping assignments cannot verify a full-window total.
            if not team_id or (day in days and days[day] != team_id):
                return {}
            days[day] = team_id
    if len(days) != (window[1] - window[0]).days + 1:
        return {}
    ranges = {}
    for day, team_id in sorted(days.items()):
        pieces = ranges.setdefault(team_id, [])
        if pieces and pieces[-1][1] + timedelta(days=1) == day:
            pieces[-1] = (pieces[-1][0], day)
        else:
            pieces.append((day, day))
    return ranges


def partial(stamp, window, *, reason, **context):
    return envelope(**context, **{"from": window[0].isoformat(), "to": window[1].isoformat()},
                    timezone=ZONE, coverage="unavailable", coverage_reason=reason,
                    data_as_of=stamp.isoformat(), data_is_stale=False)


def complete(report, **values):
    return dict(report, coverage="complete", **values)


def safe_amount(value):
    return isinstance(value, Decimal) and value.is_finite() and 0 <= value <= Decimal("1e20")


def sales(cur, team, name, window, config):
    unit = config.get("quantity_unit")
    if unit not in ("bags", "KG"):
        return None
    # Date-wise imports record their granularity. Monthly and unclassified
    # imports can contribute only when their whole reporting month fits.
    cur.execute("""SELECT s.year, LOWER(LEFT(TRIM(s.month), 3)), LEFT(TRIM(s.entry_date), 10),
                    COALESCE(b.layout, ''), SUM(s.quantity::numeric),
                    SUM(s.amount::numeric), COUNT(*) FILTER (WHERE s.amount IS NULL)
                FROM sales_entries s LEFT JOIN import_batches b ON b.id=s.import_id
                WHERE LOWER(TRIM(s.team))=LOWER(TRIM(%s)) AND s.year BETWEEN %s AND %s
                  AND COALESCE(b.undone_at IS NULL, TRUE)
                  AND (%s OR LOWER(TRIM(s.sales_person))=LOWER(TRIM(%s)))
                GROUP BY 1, 2, 3, 4 LIMIT 10001""",
                (team, window[0].year, window[1].year, name is None, name))
    rows = cur.fetchall()
    if len(rows) > 10000:
        return None
    totals = {unit: Decimal(0)}
    if config.get("pkr_verified") is True:
        totals["PKR"] = Decimal(0)
    granularities = defaultdict(set)
    for year, month_name, entered, layout, qty, amount, null_amounts in rows:
        month = MONTHS.get(month_name)
        if not month:
            return None
        first = date(year, month, 1)
        last = first.replace(day=monthrange(year, month)[1])
        if last < window[0] or first > window[1]:
            continue
        daily = layout == "date_excel" or (not layout and config.get("legacy_date_verified") is True)
        if daily:
            try:
                occurred = iso(entered)
            except ValueError:
                return None
            if not first <= occurred <= last:
                return None
            if not window[0] <= occurred <= window[1]:
                continue
        elif not (window[0] <= first <= last <= window[1]):
            return None
        granularities[year, month].add("day" if daily else "month")
        if len(granularities[year, month]) > 1 and config.get("mixed_granularity_reconciled") is not True:
            return None
        if not safe_amount(qty) or (unit == "bags" and qty != qty.to_integral_value()):
            return None
        totals[unit] += qty
        if "PKR" in totals:
            if null_amounts or not safe_amount(amount) or amount != amount.quantize(Decimal("0.01")):
                return None
            totals["PKR"] += amount
    return totals if all(safe_amount(value) for value in totals.values()) else None


def visit_count(cur, metric, team, name, window):
    # Use the existing completed-visit rule. Activities count meeting-log
    # records by their activity date. Follow-ups count scheduled next dates.
    if metric == "visits":
        day_field, predicate = "v.meeting_date", _DONE_VISIT
    elif metric == "activities":
        day_field, predicate = "v.meeting_date", "TRUE"
    else:
        day_field = "v.next_meeting_date"
        predicate = "LOWER(COALESCE(v.meeting_status, '')) NOT IN ('order received','rejected','closed')"
    cur.execute(f"""SELECT COUNT(DISTINCT v.id) FROM visit_entries v
        WHERE LOWER(TRIM(v.team))=LOWER(TRIM(%s))
        AND (%s OR LOWER(TRIM(v.sales_person))=LOWER(TRIM(%s)))
        AND LEFT(TRIM({day_field}), 10) BETWEEN %s AND %s
        AND {predicate}""", (team, name is None, name, window[0].isoformat(), window[1].isoformat()))
    return cur.fetchone()[0]


def encode_amount(value):
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def metric_report(cur, metric, window, ranges, teams, manifest, stamp, *, name=None, **context):
    base = partial(stamp, window, metric=metric, reason="coverage_not_certified", **context)
    if not ranges:
        base["coverage_reason"] = "membership_history_incomplete"
        return base
    totals = defaultdict(Decimal)
    count = 0
    pkr_covered = True
    for team_id, windows in ranges.items():
        for actual in windows:
            config = policy(manifest, team_id, metric, actual)
            if not config:
                return base
            if metric == "sales":
                quantities = sales(cur, teams[team_id], name, actual, config)
                if quantities is None:
                    base["coverage_reason"] = "sales_provenance_or_unit_unverified"
                    return base
                pkr_covered = pkr_covered and "PKR" in quantities
                for unit, value in quantities.items():
                    totals[unit] += value
            else:
                count += visit_count(cur, metric, teams[team_id], name, actual)
    if metric == "sales":
        if not pkr_covered:
            totals.pop("PKR", None)
        if not all(safe_amount(value) for value in totals.values()):
            return base
        return complete(base, totals={key: encode_amount(value) for key, value in sorted(totals.items())},
                        additive_across_salespersons=False)
    aggregation = {"visits": "distinct_visit_ids", "activities": "distinct_activity_ids",
                   "followups": "distinct_followup_records"}
    return complete(base, count=count, aggregation=aggregation[metric])


@router.get("/salespeople")
def get_salespeople(response: Response, company: str = "", q: str = Query("", max_length=100),
                    x_boss_agent_key: str = Header(default="")):
    safe_response(response)
    with reporting(company, x_boss_agent_key) as (cur, _, teams, _):
        rows = directory(cur, teams, term=q)
        if len(rows) > 5000:
            raise HTTPException(413, "Directory exceeds the reporting limit.")
        return envelope(complete=not q.strip(), salespeople=[dict(id=str(id_), name=name) for id_, name in rows])


@router.get("/salesperson-activity")
def get_activity(response: Response, company: str = "", salesperson_id: str = "",
                 salesperson_ids: str = Query("", max_length=100), metric: str = "",
                 start: str = Query("", alias="from"), end: str = Query("", alias="to"),
                 month: str = "", year: str = "", timezone: str = ZONE,
                 x_boss_agent_key: str = Header(default="")):
    safe_response(response)
    with reporting(company, x_boss_agent_key) as (cur, access, teams, stamp):
        if metric not in METRICS or bool(salesperson_id) == bool(salesperson_ids):
            raise HTTPException(400, "Choose a supported metric and one salesperson selector.")
        if metric != "sales" and not access.can(VIEW_TEAM_VISITS):
            raise HTTPException(403, "Reporting account lacks activity permission.")
        supplied = salesperson_ids.split(",") if salesperson_ids else [salesperson_id]
        if len(supplied) > MAX_PEOPLE:
            raise HTTPException(400, "Too many requested salesperson IDs.")
        ids = tuple(dict.fromkeys(source_id(value) for value in supplied))
        people = dict(directory(cur, teams, ids=ids))
        if people.keys() != set(ids):
            raise HTTPException(404, "One or more salesperson IDs are unavailable.")
        window = date_window(start, end, month, year, timezone, today=stamp.astimezone(PAKISTAN).date())
        manifest = coverage()
        reports = [metric_report(
            cur, metric, window, person_assignments(cur, id_, teams, window), teams, manifest, stamp,
            name=people[id_], salesperson_id=str(id_)) for id_ in ids]
        return envelope(reports=reports) if salesperson_ids else reports[0]


def scoped_team(teams, value):
    team_id = source_id(value)
    if team_id not in teams:
        raise HTTPException(404, "Team is unavailable.")
    return team_id


@router.get("/team-performance")
def team_performance(response: Response, company: str = "", team_ids: str = Query("", max_length=350),
                     metric: str = "sales", start: str = Query("", alias="from"),
                     end: str = Query("", alias="to"), month: str = "", year: str = "",
                     timezone: str = ZONE, x_boss_agent_key: str = Header(default="")):
    safe_response(response)
    with reporting(company, x_boss_agent_key) as (cur, access, teams, stamp):
        if metric not in METRICS:
            raise HTTPException(400, "Choose a supported metric.")
        if metric != "sales" and not access.can(VIEW_TEAM_VISITS):
            raise HTTPException(403, "Reporting account lacks activity permission.")
        ids = list(dict.fromkeys(scoped_team(teams, value) for value in team_ids.split(","))) if team_ids else list(teams)
        if len(ids) > MAX_TEAMS:
            raise HTTPException(400, "Choose up to 32 teams.")
        window = date_window(start, end, month, year, timezone, today=stamp.astimezone(PAKISTAN).date())
        manifest = coverage()
        return envelope(reports=[
            metric_report(cur, metric, window, {id_: [window]}, teams, manifest, stamp,
                          team_id=str(id_), team=teams[id_]) for id_ in ids
        ])


@router.get("/monthly-targets")
def monthly_targets(response: Response, company: str = "", team_id: str = "", month: str = "",
                    x_boss_agent_key: str = Header(default="")):
    safe_response(response)
    with reporting(company, x_boss_agent_key) as (cur, _, teams, stamp):
        id_ = scoped_team(teams, team_id)
        first, end = date_window("", "", month, "", ZONE, today=stamp.astimezone(PAKISTAN).date())
        cur.execute("""SELECT u.id, u.username, UPPER(COALESCE(t.target_type, '')),
                              COALESCE(NULLIF(t.target_value, 0), t.target_kg)::numeric
                       FROM sales_targets t JOIN users u ON t.user_id=u.id
                       WHERE LOWER(TRIM(t.team))=LOWER(TRIM(%s)) AND t.target_year=%s
                       AND LOWER(LEFT(TRIM(t.target_month), 3))=%s
                       AND LOWER(TRIM(t.username))=LOWER(TRIM(u.username))
                       ORDER BY u.id LIMIT 101""", (teams[id_], first.year, month_abbr[first.month].lower()))
        goals = cur.fetchall()
        if len(goals) > 100 or len(goals) != len({row[0] for row in goals}):
            return envelope(coverage="unavailable", team_id=team_id, month=month, targets=[])
        manifest = coverage()
        window = (first, end)
        config = policy(manifest, id_, "sales", window) or {}
        targets = []
        achievements = defaultdict(Decimal)
        goals_by_unit = defaultdict(int)
        verified_by_unit = defaultdict(int)
        month_closed = end.day == monthrange(first.year, first.month)[1]
        for person_id, username, kind, value in goals:
            unit = "PKR" if kind == "AMOUNT" else config.get("quantity_unit") if kind == "QTY" else None
            if unit not in ("bags", "KG", "PKR") or not safe_amount(value):
                continue
            if unit == "bags" and value != value.to_integral_value():
                continue
            targets.append({"salesperson_id": str(person_id), "unit": unit, "target": encode_amount(value)})
            goals_by_unit[unit] += 1
            assigned = person_assignments(cur, person_id, teams, window)
            actual = metric_report(cur, "sales", window, {id_: assigned[id_]} if id_ in assigned else {},
                                   teams, manifest, stamp, name=username)
            amount = actual.get("totals", {}).get(unit)
            if amount is not None:
                achievements[unit] += Decimal(amount)
                verified_by_unit[unit] += 1
        team_targets = defaultdict(Decimal)
        for item in targets:
            team_targets[item["unit"]] += Decimal(item["target"])
        progress = [{"unit": unit, "target": encode_amount(target), "achieved": encode_amount(achievements[unit]),
                     "comparison": "full_month" if month_closed else "month_to_date_against_full_month_target"}
                    for unit, target in sorted(team_targets.items())
                    if verified_by_unit[unit] == goals_by_unit[unit]]
        status = ("complete" if goals and len(targets) == len(goals) and len(progress) == len(team_targets)
                  else "partial" if targets or progress else "unavailable")
        return envelope(team_id=team_id, month=month, targets=targets, achievements=progress,
                        covered_from=first.isoformat(), covered_to=end.isoformat(), coverage=status)



CATALOG = {
    "customers": ("clients", "client_name", "''"),
    "products": ("products", "product", "COALESCE(c.category, '')"),
}


@router.get("/catalog")
def get_catalog(response: Response, company: str = "", kind: str = "", q: str = Query("", max_length=100),
                limit: int = Query(25, ge=1, le=100), x_boss_agent_key: str = Header(default="")):
    safe_response(response)
    with reporting(company, x_boss_agent_key) as (cur, access, teams, _):
        if kind not in CATALOG:
            raise HTTPException(400, "Choose customers or products.")
        table, column, category = CATALOG[kind]
        key = q.strip().lower()
        escaped = key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        names = [name.strip().lower() for name in teams.values()]
        # Scope directory visibility through referenced records. Never expose
        # contact details, private notes, or values from unassigned teams.
        cur.execute(f"""SELECT c.id, c.name, {category} FROM {table} c
                        WHERE LOWER(c.name) LIKE %s AND (
                          EXISTS (SELECT 1 FROM sales_entries s WHERE LOWER(TRIM(s.team))=ANY(%s)
                                  AND LOWER(TRIM(s.{column}))=LOWER(TRIM(c.name)))
                          OR (%s AND EXISTS (SELECT 1 FROM visit_entries v WHERE LOWER(TRIM(v.team))=ANY(%s)
                                  AND LOWER(TRIM(v.{column}))=LOWER(TRIM(c.name)))))
                        ORDER BY LOWER(c.name), c.id LIMIT %s""",
                    (f"%{escaped}%", names, access.can(VIEW_TEAM_VISITS), names, limit + 1))
        rows = cur.fetchall()
        return envelope(kind=kind, complete=len(rows) <= limit,
                        records=[dict(id=str(id_), name=name, **({"category": value} if value else {}))
                                 for id_, name, value in rows[:limit]])
