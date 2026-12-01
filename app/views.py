"""Presentation-layer data builders for the ported 3.6 pages.

Pure functions over the accumulated analysis state (roster records + batch
results) that reproduce the legacy app.py render_* computations with the same
columns, ordering, labels and formatting. No Streamlit, no network.
"""

import io
import json
import math
import re
from datetime import date, datetime, timedelta, timezone

import pandas as pd

from app import storage
from app.divisions import normalize_division
from app.services import extract_hackerrank_username
from app.ui_helpers import (
    apply_pair_filter,
    apply_value_filter,
    filter_text,
    format_number,
    github_profile_url,
    hackerrank_profile_url,
    linkedin_profile_url,
)

STUDENT_ID_COL = "Student_ID"

#: Indian Standard Time (UTC+5:30, no daylight saving) — every wall-clock
#: timestamp shown by the app uses IST.
IST = timezone(timedelta(hours=5, minutes=30))
DASHBOARD_COLS = [
    STUDENT_ID_COL,
    "Student Name",
    "Division",
    "Batch",
    "Academic_Year",
    "Semester",
    "GitHub_Username",
    "Submitted_GitHub_Username",
    "Username_Changed",
    "Public_Repos",
    "Repository_Count",
    "Active_Repositories",
    "Repo_Fetch_Status",
    "Pull_Requests",
    "Open_PRs",
    "Closed_PRs",
    "Issues_Opened",
    "Open_Issues",
    "External_PRs",
    "Contrib_Fetch_Status",
    "Team_Commits",
    "Team_Push_Events",
    "Team_PR_Events",
    "Team_Total_Events",
    "Team_Commits_30d",
    "Team_Commits_90d",
    "Team_Total_Events_30d",
    "Team_Active_Dates",
    "Team_Active_Repos",
    "Contributed_Repos_Count",
    "Contributed_Repos",
    "Team_Last_Active_At",
    "Team_Activity_Fetch_Status",
    "Owned_Commits",
    "Owned_Commits_30d",
    "Owned_Commits_90d",
    "Owned_Active_Dates",
    "Commit_Fetch_Status",
    "Followers",
    "Following",
    "Account_Age_Years",
    "Repos_Per_Account_Year",
    "Followers_Per_Account_Year",
    "Following_Per_Account_Year",
    "Primary_Language",
    "Avatar_URL",
    "Profile_URL",
    "LinkedIn_Username",
    "LinkedIn_URL",
    "HackerRank_Username",
    "HackerRank_URL",
]
TEAM_REPOS_COLS = [
    "Username",
    "Team_Repo",
    "Team_Repo_URL",
    "Commits",
    "Push_Events",
    "PR_Events",
    "Total_Events",
    "Last_Active_At",
    "Language",
    "Stars",
    "Forks",
    "Description",
]


def _team_int(row, column: str) -> int:
    """Safe int from a dashboard row; 0 when missing or team fetch failed."""
    try:
        value = row.get(column, 0) if isinstance(row, dict) else row[column]
    except Exception:
        return 0
    try:
        if pd.isna(value):
            return 0
    except Exception:
        pass
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _combined_repos(row) -> int:
    """Owned repos + contributed team repos — the everywhere total."""
    get = (lambda c: _team_int(row, c)) if isinstance(row, dict) else (lambda c: _num(row.get(c, 0)))
    try:
        return get("Repository_Count") + get("Contributed_Repos_Count")
    except Exception:
        return get("Repository_Count")


def _combined_active(row) -> int:
    """Owned active (180d) + active contributed repos — the everywhere total."""
    get = (lambda c: _team_int(row, c)) if isinstance(row, dict) else (lambda c: _num(row.get(c, 0)))
    try:
        return get("Active_Repositories") + get("Team_Active_Repos")
    except Exception:
        return get("Active_Repositories")


def _active_dates_set(row, column: str) -> set:
    """Parse a comma-separated YYYY-MM-DD active-dates column into dates."""
    try:
        raw = row.get(column, "") if isinstance(row, dict) else row.get(column, "")
    except Exception:
        return set()
    if raw is None or (isinstance(raw, float) and pd.isna(raw)):
        return set()
    dates = set()
    for part in str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        try:
            dates.add(pd.to_datetime(part).date())
        except Exception:
            continue
    return dates


def _as_date_set(values) -> set:
    """Coerce a mixed active-days collection to ``date`` objects.

    Harvested sets arrive as dates, but callers may hand strings (or a mix
    with the repo-Updated dates) — ``max()`` over mixed types raises, which
    used to collapse the whole streak to 0. Unparseable entries are dropped.
    """
    out = set()
    try:
        items = list(values or [])
    except Exception:
        return out
    for value in items:
        try:
            if isinstance(value, str):
                text = value.strip()
                if not text:
                    continue
                value = pd.to_datetime(text).date()
            elif isinstance(value, datetime):
                value = value.date() if value.tzinfo is None else value.date()
            elif not isinstance(value, date):
                value = pd.to_datetime(value).date()
            out.add(value)
        except Exception:
            continue
    return out


def _team_active_dates_set(row) -> set:
    """Parse the comma-separated Team_Active_Dates (YYYY-MM-DD) into dates."""
    return _active_dates_set(row, "Team_Active_Dates")


def _owned_active_dates_set(row) -> set:
    """Parse the comma-separated Owned_Active_Dates (YYYY-MM-DD) into dates.

    Per-day commit days harvested at sync time; empty for snapshots predating
    the collection (callers fall back to repo Updated dates).
    """
    return _active_dates_set(row, "Owned_Active_Dates")


def _team_repos_as_owned_rows(team_repos: pd.DataFrame, username: str) -> pd.DataFrame:
    """Map team-contributed repos to the owned-repo row shape for display.

    Uses the fetched repo metadata (language/stars/forks/description) so team
    rows render like owned rows and count toward Top Languages. Falls back to
    Unknown / 0 when metadata is missing (old runs, failed fetch).
    """
    if team_repos is None or team_repos.empty or not username:
        return pd.DataFrame(columns=REPO_COLS)
    try:
        mine = team_repos[team_repos["Username"] == username].copy()
    except Exception:
        return pd.DataFrame(columns=REPO_COLS)
    if mine.empty:
        return pd.DataFrame(columns=REPO_COLS)
    rows = []
    for _, r in mine.iterrows():
        full = str(r.get("Team_Repo") or "").strip()
        short = full.split("/", 1)[-1] if "/" in full else full
        last = str(r.get("Last_Active_At") or "")
        try:
            last_dt = pd.to_datetime(last, utc=True, errors="coerce")
            active_180 = bool(
                last_dt is not None
                and not pd.isna(last_dt)
                and last_dt >= pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=180)
            )
        except Exception:
            active_180 = False
        lang = r.get("Language", None)
        try:
            if pd.isna(lang) or not str(lang).strip():
                lang = "Unknown"
            else:
                lang = str(lang).strip()
        except Exception:
            lang = "Unknown"
        try:
            stars = int(float(r.get("Stars") or 0))
        except (TypeError, ValueError):
            stars = 0
        try:
            forks = int(float(r.get("Forks") or 0))
        except (TypeError, ValueError):
            forks = 0
        desc = r.get("Description", None)
        try:
            if desc is None or (isinstance(desc, float) and pd.isna(desc)) or not str(desc).strip():
                desc = f"Contributed to {full}" if full else "Contributed team repo"
            else:
                desc = str(desc)
        except Exception:
            desc = f"Contributed to {full}" if full else "Contributed team repo"
        try:
            team_commits = int(float(r.get("Commits") or 0))
        except (TypeError, ValueError):
            team_commits = 0
        rows.append(
            {
                "Username": username,
                "Repository": full or short,
                "Language": lang,
                "Stars": stars,
                "Forks": forks,
                "Description": desc,
                "License": None,
                "Created": last,
                "Updated": last,
                "Repository_URL": str(r.get("Team_Repo_URL") or ""),
                "Maintenance_Status": "Active" if active_180 else "Aging",
                "Repository_Quality_Score": 0,
                "Quality_Band": "Contributed",
                "Commits": team_commits,
            }
        )
    return pd.DataFrame(rows, columns=REPO_COLS)
REPO_COLS = [
    "Username",
    "Repository",
    "Language",
    "Stars",
    "Forks",
    "Description",
    "License",
    "Created",
    "Updated",
    "Repository_URL",
    "Maintenance_Status",
    "Repository_Quality_Score",
    "Quality_Band",
    "Commits",
    "Commits_30d",
    "Commits_90d",
    "Pull_Requests",
    "Issues",
    "Contributors",
    "Has_README",
    "Topics_Count",
    "Total_Commits",
]
#: REPO_COLS plus the display-only fork flag. Views carry Is_Fork through so
#: repository cards can mark forks; it is never written back to the DB (sync
#: persists it separately) and exports rebuild their own column list.
REPO_DISPLAY_COLS = REPO_COLS + ["Is_Fork"]
ISSUE_COLS = [
    STUDENT_ID_COL,
    "Student Name",
    "Division",
    "Batch",
    "Actual GitHub Account Link:",
    "GitHub_Username",
    "Issue",
]


def _frame(state, key: str, columns: list[str]) -> pd.DataFrame:
    rows = (state or {}).get(key) or []
    result = pd.DataFrame(rows)
    if result.empty:
        return pd.DataFrame(columns=columns)
    for column in columns:
        if column not in result.columns:
            result[column] = None
    return result[columns]


def _enrich_students_with_records(
    students: pd.DataFrame, records: list[dict] | None
) -> pd.DataFrame:
    """Backfill LinkedIn/HackerRank handles + URLs from roster records.

    Old completed runs (pre-Sep-2026) and Postgres rows written before the
    analysis_results migration have blank profile columns. Records (raw_json)
    always carry the form links, so merge them by Student_ID — no re-analysis
    needed. Missing values stay blank and render as "—".
    """
    if not records or students.empty:
        return students
    try:
        rec_df = pd.DataFrame(records)
    except Exception:
        return students
    if rec_df.empty or STUDENT_ID_COL not in rec_df.columns:
        return students
    wanted = ["LinkedIn_Username", "LinkedIn_URL", "HackerRank_Username", "HackerRank_URL"]
    available = [c for c in wanted if c in rec_df.columns]
    if not available:
        return students
    lookup = rec_df.drop_duplicates(subset=[STUDENT_ID_COL], keep="last").set_index(
        rec_df.drop_duplicates(subset=[STUDENT_ID_COL], keep="last")[STUDENT_ID_COL].astype(str)
    )
    result = students.copy()
    for column in wanted:
        if column not in result.columns:
            result[column] = None
        if column not in available:
            continue
        needs = result[column].isna() | (result[column].astype(str).str.strip() == "")
        if not bool(needs.any()):
            continue
        mapped = result[STUDENT_ID_COL].astype(str).map(
            {str(k): v for k, v in lookup[column].items()}
        )
        result.loc[needs, column] = result.loc[needs, column].where(
            mapped.loc[needs].isna(), mapped.loc[needs]
        )
        # If the record has a username but the dashboard URL cell is blank,
        # rebuild the canonical clickable URL.
        if column == "LinkedIn_URL":
            still_blank = result[column].isna() | (result[column].astype(str).str.strip() == "")
            user_col = result.get("LinkedIn_Username")
            if user_col is not None:
                result.loc[still_blank, column] = user_col.loc[still_blank].apply(
                    lambda u: linkedin_profile_url(u) if pd.notna(u) and str(u).strip() else ""
                )
        if column == "HackerRank_URL":
            still_blank = result[column].isna() | (result[column].astype(str).str.strip() == "")
            user_col = result.get("HackerRank_Username")
            if user_col is not None:
                result.loc[still_blank, column] = user_col.loc[still_blank].apply(
                    lambda u: hackerrank_profile_url(u) if pd.notna(u) and str(u).strip() else ""
                )
    # GitHub Profile_URL fallback: canonical URL from the username when the API
    # payload is missing (e.g. invalid accounts never reach build_github_stats).
    if "Profile_URL" in result.columns and "GitHub_Username" in result.columns:
        blank = result["Profile_URL"].isna() | (result["Profile_URL"].astype(str).str.strip() == "")
        if bool(blank.any()):
            result.loc[blank, "Profile_URL"] = result.loc[blank, "GitHub_Username"].apply(
                lambda u: github_profile_url(u) if pd.notna(u) and str(u).strip() else ""
            )
    return result


def _backfill_profile_links(students: pd.DataFrame) -> pd.DataFrame:
    """Backfill LinkedIn/HackerRank handles + URLs from the latest uploaded
    roster (BUG-132).

    These fields come from the roster form, never from GitHub — snapshots are
    rebuilt GitHub-only on every sync and blank them, so fleet and own-profile
    pages must re-derive them at render time, exactly like the roster analysis
    view does via ``_enrich_students_with_records``. No roster uploaded (or the
    SQLite fallback where rosters are cache-only) → frame unchanged."""
    try:
        from app import db

        return _enrich_students_with_records(students, db.latest_roster_records())
    except Exception:
        return students


def analysis_view(roster_store, roster_id: str):
    """Reconstruct the analysis result shape from stored roster + state.

    Returns None when the roster is gone; otherwise a dict with records, state
    and normalized frames (students/repos/team_repos/issues)."""
    records = roster_store.get(roster_id)
    if records is None:
        return None
    state = roster_store.get_analysis(roster_id)
    students = _frame(state, "students", DASHBOARD_COLS)
    students = _enrich_students_with_records(students, records)
    return {
        "roster_id": roster_id,
        "records": records,
        "state": state,
        "students": students,
        "repos": _frame(state, "repos", REPO_DISPLAY_COLS),
        "team_repos": _frame(state, "team_repos", TEAM_REPOS_COLS),
        "issues": _frame(state, "issues", ISSUE_COLS),
    }


def account_view(email: str):
    """Rebuild the ``analysis_view`` shape from a student's stored account
    snapshot (Phase 5.1 account-driven redesign).

    Returns None only when the account has no stored snapshot AND no user
    row yet; otherwise a zeroed identity fallback row keeps the page on the
    data branch (same contract ``analysis_view`` produces, sized to the
    single student) — so the existing page builders (overview / students /
    repositories / own_profile / leaderboards) run unchanged against
    account-driven pages. Owned repos and
    team-contributed repos both come from the snapshot, matching the file
    upload pipeline's two frames.
    """
    from app import accounts

    user_row = None
    snapshot = accounts.get_snapshot(email)
    if snapshot is None or snapshot.get("status") != "ok":
        from app import auth
        user_row = auth.get_user(email)
        if not user_row:
            return None
        student = {
            "Student_ID": user_row.get("prn") or user_row.get("email"),
            "Student Name": user_row.get("name"),
            "Division": user_row.get("division"),
            "Batch": user_row.get("practical_batch"),
            "Semester": user_row.get("semester") or "Semester 1",
            "GitHub_Username": user_row.get("github_username"),
            "Submitted_GitHub_Username": user_row.get("github_username"),
            "Roster_Email": user_row.get("email"),
            ROSTER_EMAIL_COL: user_row.get("email"),
            "Repository_Count": 0,
            "Active_Repositories": 0,
            "Primary_Language": "Unknown",
            "Followers": 0,
            "Following": 0,
            "Owned_Commits": 0,
            "Pull_Requests": 0,
            "Issues_Opened": 0,
            "Profile_URL": f"https://github.com/{user_row.get('github_username')}" if user_row.get("github_username") else "",
            "Avatar_URL": ""
        }
        snapshot = {"student": student, "repos": [], "team_repos": []}
    
    student = dict(snapshot.get("student") or {})
    if not student:
        return None
    if not student.get("Semester"):
        if user_row is None:
            from app import auth
            user_row = auth.get_user(email)
        student["Semester"] = (user_row or {}).get("semester") or "Semester 1"
    if user_row is None:
        from app import auth
        user_row = auth.get_account(email)
    if user_row:
        if user_row.get("profile_source") == "linkedin" and user_row.get("linked_linkedin_avatar"):
            student["Avatar_URL"] = user_row.get("linked_linkedin_avatar")
        elif not student.get("Avatar_URL"):
            gh_u = user_row.get("linked_github_username") or user_row.get("github_username") or student.get("GitHub_Username")
            student["Avatar_URL"] = user_row.get("linked_github_avatar") or (f"https://github.com/{gh_u}.png" if gh_u else "")
    student[ROSTER_EMAIL_COL] = email
    student["Roster_Email"] = email
    records = [student]
    columns = DASHBOARD_COLS + [ROSTER_EMAIL_COL]
    students = pd.DataFrame(records)
    for column in columns:
        if column not in students.columns:
            students[column] = None
    students = students[columns]
    students = _backfill_profile_links(students)
    repos = pd.DataFrame(snapshot.get("repos") or [])
    for column in REPO_DISPLAY_COLS:
        if column not in repos.columns:
            repos[column] = None
    repos = repos[REPO_DISPLAY_COLS] if not repos.empty else pd.DataFrame(columns=REPO_DISPLAY_COLS)
    team_repos = pd.DataFrame(snapshot.get("team_repos") or [])
    for column in TEAM_REPOS_COLS:
        if column not in team_repos.columns:
            team_repos[column] = None
    team_repos = team_repos[TEAM_REPOS_COLS] if not team_repos.empty else pd.DataFrame(columns=TEAM_REPOS_COLS)
    return {
        "roster_id": "",
        "records": records,
        "state": {"status": "complete", "valid": 1, "invalid": 0, "errors": 0, "elapsed": 0},
        "students": students,
        "repos": repos,
        "team_repos": team_repos,
        "issues": _frame({}, "issues", ISSUE_COLS),
    }


def fleet_view():
    """College-wide view built from every approved account's synced snapshot
    (Phase 5.2 — roster-less pages). Same ``analysis_view`` contract, sized to
    the whole fleet, so the shared page builders render without any uploaded
    roster or Excel file. Returns None when no synced accounts exist yet.

    Owned repos and team-contributed repos are both aggregated from the
    snapshots — the same two frames the upload pipeline produces — so
    leaderboards, profiles, repositories and overview totals match the file
    upload system for the same GitHub accounts. Approved accounts without an
    ok snapshot yet contribute a zeroed identity fallback row; returns None
    only when no approved accounts exist at all.
    """
    from app import accounts, auth

    all_rows: list[dict] = []
    repo_rows: list[dict] = []
    team_rows: list[dict] = []
    try:
        approved = auth.get_approved_accounts()
    except Exception:
        return None
    # One bulk read instead of one query per approved account: the old loop ran
    # ``accounts.get_snapshot(email)`` for every account (~469 round trips at
    # ~0.8 s each against the remote pooler = ~6 min per page render), which is
    # why fleet pages took minutes and worsened as the fleet grew. Same rows,
    # same fallback semantics — only the fetch shape changed.
    try:
        snapshots = accounts.list_snapshots()
    except Exception:
        snapshots = []
    snapshots_by_email: dict[str, dict] = {}
    for snap in snapshots:
        key = str((snap or {}).get("email") or "").strip().lower()
        if key:
            snapshots_by_email[key] = snap
    for user_row in approved:
        email = str((user_row or {}).get("email") or "").strip().lower()
        snapshot = snapshots_by_email.get(email) if email else None
        if snapshot is None or snapshot.get("status") != "ok":
            student = {
                "Student_ID": user_row.get("prn") or user_row.get("email"),
                "Student Name": user_row.get("name"),
                "Division": user_row.get("division"),
                "Batch": user_row.get("practical_batch"),
                "Semester": user_row.get("semester") or "Semester 1",
                "GitHub_Username": user_row.get("github_username"),
                "Submitted_GitHub_Username": user_row.get("github_username"),
                "Roster_Email": user_row.get("email"),
                ROSTER_EMAIL_COL: user_row.get("email"),
                "Repository_Count": 0,
                "Active_Repositories": 0,
                "Primary_Language": "Unknown",
                "Followers": 0,
                "Following": 0,
                "Owned_Commits": 0,
                "Pull_Requests": 0,
                "Issues_Opened": 0,
                "Profile_URL": f"https://github.com/{user_row.get('github_username')}" if user_row.get("github_username") else "",
                "Avatar_URL": ""
            }
            if user_row.get("profile_source") == "linkedin" and user_row.get("linked_linkedin_avatar"):
                student["Avatar_URL"] = user_row.get("linked_linkedin_avatar")
            elif not student.get("Avatar_URL"):
                gh_u = user_row.get("linked_github_username") or user_row.get("github_username") or student.get("GitHub_Username")
                student["Avatar_URL"] = user_row.get("linked_github_avatar") or (f"https://github.com/{gh_u}.png" if gh_u else "")
            all_rows.append(student)
            continue
        student = dict(snapshot.get("student") or {})
        if not student:
            continue
        if not student.get("Semester"):
            student["Semester"] = user_row.get("semester") or "Semester 1"
        student[ROSTER_EMAIL_COL] = email
        student["Roster_Email"] = email
        if user_row.get("profile_source") == "linkedin" and user_row.get("linked_linkedin_avatar"):
            student["Avatar_URL"] = user_row.get("linked_linkedin_avatar")
        elif not student.get("Avatar_URL"):
            gh_u = user_row.get("linked_github_username") or user_row.get("github_username") or student.get("GitHub_Username")
            student["Avatar_URL"] = user_row.get("linked_github_avatar") or (f"https://github.com/{gh_u}.png" if gh_u else "")
        all_rows.append(student)
        repo_rows.extend(snapshot.get("repos") or [])
        # Old snapshots (pre-team persistence) lack the key: default to [].
        team_rows.extend(snapshot.get("team_repos") or [])

    if not all_rows:
        return None

    # Aggregation semantics: drop duplicate usernames after merging students
    # (first approved account wins) — same rule the roster analysis enforces.
    seen: set[str] = set()
    unique: list[dict] = []
    for student in all_rows:
        username = str(student.get("GitHub_Username") or "").strip().lower()
        if not username or username not in seen:
            seen.add(username)
            unique.append(student)
    all_rows = unique

    columns = DASHBOARD_COLS + [ROSTER_EMAIL_COL]
    students = pd.DataFrame(all_rows)
    for column in columns:
        if column not in students.columns:
            students[column] = None
    students = students[columns]

    # Profile links (LinkedIn/HackerRank) come from the roster form, never
    # from GitHub — every sync rebuilds the snapshot blank (BUG-132).
    students = _backfill_profile_links(students)

    repos = pd.DataFrame(repo_rows)
    for column in REPO_DISPLAY_COLS:
        if column not in repos.columns:
            repos[column] = None
    repos = repos[REPO_DISPLAY_COLS] if not repos.empty else pd.DataFrame(columns=REPO_DISPLAY_COLS)

    team_repos = pd.DataFrame(team_rows)
    for column in TEAM_REPOS_COLS:
        if column not in team_repos.columns:
            team_repos[column] = None
    team_repos = team_repos[TEAM_REPOS_COLS] if not team_repos.empty else pd.DataFrame(columns=TEAM_REPOS_COLS)

    return {
        "roster_id": "",
        "records": all_rows,
        "state": {"status": "complete", "valid": len(all_rows), "invalid": 0, "errors": 0, "elapsed": 0},
        "students": students,
        "repos": repos,
        "team_repos": team_repos,
        "issues": _frame({}, "issues", ISSUE_COLS),
    }


def friendly_timestamp(value) -> str:
    if not value or value == "Never":
        return "No completed analysis yet"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(IST).strftime("%d %b %Y at %I:%M %p")
    except (TypeError, ValueError):
        return str(value)


def run_outcome(state: dict | None) -> str:
    if not state:
        return "Complete"
    errors = int(state.get("errors", 0))
    valid = int(state.get("valid", 0))
    if not valid and errors:
        return "Failed"
    if errors:
        return "Partial"
    return "Complete"


# ---------------------------------------------------------------------------
# Overview (3.6b)
# ---------------------------------------------------------------------------

def _known_languages(series) -> "pd.Series":
    """Repo languages minus the unclassified bucket (null/blank/Misc/Unknown).

    Unclassified repos must never headline language stats — no "Misc"
    most-used language, no Misc bubble/bar slice. Only real detected
    languages are ranked.
    """
    try:
        langs = series.dropna().astype(str).str.strip()
    except Exception:
        return pd.Series(dtype=str)
    langs = langs[langs != ""]
    try:
        langs = langs[~langs.str.lower().isin({"misc", "unknown"})]
    except Exception:
        pass
    return langs


#: Fixed Class Metrics Radar axis order. NEVER reordered — the axes stay put
#: across every cohort so comparers keep their spatial muscle memory.
RADAR_METRIC_NAMES = (
    "Avg Repos",
    "Pull Requests",
    "Collaboration Rate",
    "Quality Score",
    "Active Contributor Rate",
)


def _clean_batch_text(value) -> str:
    """Roster Batch value for display: '2026.0' -> '2026', blank/missing -> ''."""
    s = str(value).strip() if pd.notna(value) else ""
    if not s:
        return ""
    s = re.sub(r"\.0+$", "", s).strip()
    return "" if s.lower() in {"nan", "none", "n/a", "na", "unknown", "unassigned"} else s


def _clean_division_text(value) -> str:
    """Roster Division value for display: 'Div A'/'Division 1' -> 'A'/'1'."""
    return normalize_division(value)


def _batch_year_key(batch_label: str):
    """Leading integer in a batch label, for numeric rather than text sorting."""
    m = re.search(r"\d+", batch_label)
    return int(m.group(0)) if m else None


#: Statistics buckets — fixed labels shown in the pie + list. NEVER reordered.
STATISTICS_BUCKETS = ("Consistent", "Doing Good", "Need Attention")


def _stat_num(row, column: str) -> float:
    """Safe numeric from a student row (dict or Series); 0 when missing."""
    try:
        value = row.get(column, 0) if isinstance(row, dict) else row.get(column, 0)
    except Exception:
        return 0.0
    try:
        if pd.isna(value):
            return 0.0
    except Exception:
        pass
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _stat_present(row, column: str) -> bool:
    """True when a handle/username column holds a real value (not blank/NaN)."""
    try:
        value = row.get(column, "") if isinstance(row, dict) else row.get(column, "")
    except Exception:
        return False
    try:
        if pd.isna(value):
            return False
    except Exception:
        pass
    text = str(value).strip()
    return bool(text) and text.lower() not in {"nan", "none", "unknown", ""}


#: Priority weights for the Statistics consistency criteria (High=3, Med=2,
#: Low=1). Positive ticks add, negative flags subtract; the net decides.
_CONSISTENCY_W_HIGH = 3
_CONSISTENCY_W_MED = 2
_CONSISTENCY_W_LOW = 1

#: Average owned-repo quality score (0-100) that earns the quality tick.
_CONSISTENCY_QUALITY_BAR = 40

#: Net score a veto-free, sustained student needs for Consistent.
_CONSISTENCY_CONSISTENT_BAR = 10


def classify_consistency(row, avg_quality: float | None = None) -> tuple[str, str]:
    """Single place that decides a student's Statistics bucket + list reason.

    Criteria checklist (weights in brackets):

    Positive ticks:
      P1 Has ≥1 repo (owned or contributed) [High]
      P2 ≥1 commit in last 30d (owned or team) [High]
      P3 Active in last 90d [Med]
      P4 Sustained — commits in last 30d AND in days 31-90 [High]
      P5 Collaboration — contributed repo or external PR [Med]
      P6 PR raised or issue opened [Low]
      P7 Avg owned-repo quality >= bar [Med] (skipped when unknown)
      P8 ≥1 active repo [Med]
      P9 Profile complete — GitHub + LinkedIn/HackerRank [Low]

    Negative flags (vetoes marked * force Need Attention on their own):
      F* GitHub account missing
      B* Zero repositories
      A* No commits in last 90d
      C  No commits in last 30d [Med]
      D  Avg quality below bar [Low] (skipped when unknown)
      E  No collaboration and no PRs [Low]

    Judgement:
      veto hit OR net score < 0            → Need Attention
      no veto, sustained tick, net >= 10,
        and no Medium-or-worse miss        → Consistent
      otherwise (net >= 0, no veto)        → Doing Good

    Returns (bucket, reason): reason is the highest-priority failed
    criterion, or a placement note when nothing failed.
    """
    repos = _stat_num(row, "Combined_Repos")
    if repos <= 0:
        repos = _stat_num(row, "Repository_Count") + _stat_num(row, "Contributed_Repos_Count")
    o30 = _stat_num(row, "Owned_Commits_30d")
    t30 = _stat_num(row, "Team_Commits_30d")
    o90 = _stat_num(row, "Owned_Commits_90d")
    t90 = _stat_num(row, "Team_Commits_90d")
    c30 = o30 + t30
    c90 = o90 + t90
    contributed = _stat_num(row, "Contributed_Repos_Count")
    ext_prs = _stat_num(row, "External_PRs")
    prs = _stat_num(row, "Pull_Requests")
    issues = _stat_num(row, "Issues_Opened")
    active = _stat_num(row, "Combined_Active")
    if active <= 0:
        active = _stat_num(row, "Active_Repositories") + _stat_num(row, "Team_Active_Repos")
    has_github = _stat_present(row, "GitHub_Username")
    has_profile = has_github and (
        _stat_present(row, "LinkedIn_Username") or _stat_present(row, "HackerRank_Username")
    )
    collab = contributed > 0 or ext_prs > 0
    sustained = c30 > 0 and c90 > c30
    try:
        quality_known = avg_quality is not None and pd.notna(avg_quality)
    except Exception:
        quality_known = avg_quality is not None
    try:
        quality_ok = bool(quality_known and float(avg_quality) >= _CONSISTENCY_QUALITY_BAR)
    except (TypeError, ValueError):
        quality_known = False
        quality_ok = False

    ticks = 0
    misses = 0
    failed: list[tuple[int, str]] = []

    def _tick(weight: int, ok: bool):
        nonlocal ticks
        if ok:
            ticks += weight

    def _flag(weight: int, hit: bool, reason: str):
        nonlocal misses
        if hit:
            misses += weight
            failed.append((weight, reason))

    _tick(_CONSISTENCY_W_HIGH, repos > 0)  # P1
    _tick(_CONSISTENCY_W_HIGH, c30 > 0)  # P2
    _tick(_CONSISTENCY_W_MED, c90 > 0)  # P3
    _tick(_CONSISTENCY_W_HIGH, sustained)  # P4
    _tick(_CONSISTENCY_W_MED, collab)  # P5
    _tick(_CONSISTENCY_W_LOW, prs > 0 or issues > 0)  # P6
    if quality_known:
        _tick(_CONSISTENCY_W_MED, quality_ok)  # P7
    _tick(_CONSISTENCY_W_MED, active > 0)  # P8
    _tick(_CONSISTENCY_W_LOW, has_profile)  # P9

    veto = False
    if not has_github:  # F*
        veto = True
        failed.append((_CONSISTENCY_W_HIGH, "GitHub account not connected"))
    if repos <= 0:  # B*
        veto = True
        failed.append((_CONSISTENCY_W_HIGH, "No repositories yet"))
    if c90 <= 0:  # A*
        veto = True
        failed.append((_CONSISTENCY_W_HIGH, "No commits in the last 90 days"))
    _flag(_CONSISTENCY_W_MED, c30 <= 0, "No commits in the last 30 days")  # C
    if quality_known:
        _flag(_CONSISTENCY_W_LOW, not quality_ok, "Low average repo quality")  # D
    _flag(_CONSISTENCY_W_LOW, (not collab) and prs <= 0, "No collaboration yet")  # E

    score = ticks - misses
    failed.sort(key=lambda item: -item[0])

    if veto or score < 0:
        return "Need Attention", failed[0][1] if failed else "No recent activity"
    med_plus_miss = any(weight >= _CONSISTENCY_W_MED for weight, _ in failed)
    if sustained and score >= _CONSISTENCY_CONSISTENT_BAR and not med_plus_miss:
        return "Consistent", failed[0][1] if failed else "All criteria met"
    if not failed:
        # Veto-free with a non-negative score but not sustained: everything
        # happened in the last 30 days (bursty newcomer, not proven over time).
        return "Doing Good", "Active only in the last 30 days" if c30 > 0 else "On track"
    return "Doing Good", failed[0][1]


def _radar_metric_values(students: pd.DataFrame, score_repos: pd.DataFrame) -> list:
    """Return the 5 Class Metrics Radar values in fixed axis order:
    [Avg Repos, Pull Requests, Collaboration Rate, Quality Score,
    Active Contributor Rate].

    Every radar series (Overall Average, the current filtered view, and each
    selectable cohort) is measured with these exact same formulas so shapes are
    directly comparable. Avg Repos only averages students who actually own or
    contribute repos; the three percentage metrics use every student in the
    cohort as their denominator.
    """
    students = students if students is not None else pd.DataFrame()

    def _pos(frame, column) -> "pd.Series":
        if frame is None or frame.empty or column not in frame.columns:
            return pd.Series(False)
        try:
            return pd.to_numeric(frame[column], errors="coerce").fillna(0) > 0
        except Exception:
            return pd.Series(False, index=frame.index)

    total = len(students)

    avg_repos = 0.0
    if not students.empty:
        repos_col = "Combined_Repos" if "Combined_Repos" in students.columns else "Repository_Count"
        haves = students[_pos(students, repos_col)]
        if not haves.empty:
            avg_repos = float(pd.to_numeric(haves[repos_col], errors="coerce").fillna(0).mean())

    total_prs = 0.0
    if not students.empty and "Pull_Requests" in students.columns:
        total_prs = float(pd.to_numeric(students["Pull_Requests"], errors="coerce").fillna(0).sum())

    collaborators = int(_pos(students, "Contributed_Repos_Count").sum())
    active_contributors = int((_pos(students, "Owned_Commits_90d") | _pos(students, "Team_Commits_90d")).sum())

    quality = 0.0
    if score_repos is not None and not score_repos.empty and "Repository_Quality_Score" in score_repos.columns:
        quality = float(score_repos["Repository_Quality_Score"].mean())

    pct = lambda n: (100.0 * n / total) if total else 0.0
    return [
        round(avg_repos, 2),
        round(total_prs, 2),
        round(pct(collaborators), 2),
        round(quality, 2),
        round(pct(active_contributors), 2),
    ]


def _hr_summary(students, hr_snapshots: dict | None) -> dict:
    """Feature 87: fleet-level HackerRank roll-up for the platform toggle.

    ``students`` is the already-filtered roster frame, so the numbers always
    match the page's cohort filters. Tombstone snapshots (``invalid``) count
    as not-synced and contribute nothing, and students whose snapshot never
    loaded sit in ``linked`` but not ``synced`` — the same progressive-cache
    rule the HackerRank leaderboards use (row 73): unsynced students are
    omitted, never ranked as zeros.

    ``solved`` and ``practice`` are per-student averages over the synced
    profiles (not fleet totals); ``badges`` stays a total.
    """
    summary = {"linked": 0, "synced": 0, "solved": 0.0, "practice": 0.0, "badges": 0}
    try:
        columns = getattr(students, "columns", [])
    except Exception:
        columns = []
    if students is None or getattr(students, "empty", True) or "HackerRank_Username" not in columns:
        return summary
    snapshots = hr_snapshots if isinstance(hr_snapshots, dict) else {}
    try:
        handles = students["HackerRank_Username"].dropna().astype(str)
    except Exception:
        return summary
    for raw in handles:
        try:
            handle = str(extract_hackerrank_username(raw) or "").strip().lower()
        except Exception:
            handle = ""
        if not handle:
            continue
        summary["linked"] += 1
        snap = snapshots.get(handle)
        if not isinstance(snap, dict) or snap.get("invalid"):
            continue
        summary["synced"] += 1
        for key, field in (("solved", "total_solved"), ("practice", "practice_score"), ("badges", "badges")):
            try:
                summary[key] += int(snap.get(field) or 0)
            except (TypeError, ValueError):
                pass
    if summary["synced"]:
        for key in ("solved", "practice"):
            summary[key] = round(summary[key] / summary["synced"], 1)
    return summary


def _insight_number(value, default: float = 0.0) -> float:
    """NaN-safe float for the student insight cards."""
    try:
        if value is None or (isinstance(value, float) and pd.isna(value)):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _insight_int(value) -> int:
    return int(round(_insight_number(value)))


def _insight_truthy(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return _insight_number(value) > 0


def _insight_date(value):
    """Parse a single timestamp (UTC) without raising on mixed/legacy values."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    try:
        ts = pd.to_datetime(value, errors="coerce", utc=True, format="mixed")
    except Exception:
        try:
            ts = pd.to_datetime(value, errors="coerce", utc=True)
        except Exception:
            return None
    return None if pd.isna(ts) else ts


def _insight_user_frame(frame, username: str) -> pd.DataFrame:
    """Rows belonging to one GitHub login (case-insensitive, @ tolerated)."""
    user = str(username or "").strip().lstrip("@").lower()
    if frame is None or frame.empty or not user or "Username" not in frame.columns:
        return pd.DataFrame()
    try:
        mask = frame["Username"].astype(str).str.strip().str.lstrip("@").str.lower() == user
        return frame[mask].copy()
    except Exception:
        return pd.DataFrame()


def _insight_own_student_row(students, own_row) -> dict:
    """Resolve the signed-in student inside the (already class-scoped) frame."""
    if own_row is None:
        return {}
    if students is None or students.empty:
        return dict(own_row) if hasattr(own_row, "keys") else {}
    try:
        for col in (STUDENT_ID_COL, "GitHub_Username"):
            value = own_row.get(col) if hasattr(own_row, "get") else None
            if value is None or col not in students.columns:
                continue
            needle = str(value).strip().lower()
            if not needle or needle in {"nan", "none"}:
                continue
            matches = students[students[col].astype(str).str.strip().str.lower() == needle]
            if not matches.empty:
                return matches.iloc[0].to_dict()
    except Exception:
        pass
    return dict(own_row) if hasattr(own_row, "keys") else {}


def _insight_quality_map(repos) -> dict:
    """username (lowercase) -> mean owned-repo quality score."""
    if repos is None or repos.empty or not {"Username", "Repository_Quality_Score"}.issubset(repos.columns):
        return {}
    try:
        frame = repos[["Username", "Repository_Quality_Score"]].copy()
        frame["_user"] = frame["Username"].astype(str).str.strip().str.lstrip("@").str.lower()
        frame["_score"] = pd.to_numeric(frame["Repository_Quality_Score"], errors="coerce")
        frame = frame.dropna(subset=["_score"])
        return frame.groupby("_user")["_score"].mean().to_dict()
    except Exception:
        return {}


def _insight_activity(own_repos, own_team_repos) -> dict:
    """Bucket recorded repo activity into weekly and monthly student series.

    The stored per-repo timestamps are the only history available, so each
    repository contributes its recorded commits / PRs to its last-active
    bucket. The chart is labelled as activity (not a reconstructed daily log).
    """
    events: list[tuple] = []

    def _add(value, commits, prs):
        ts = _insight_date(value)
        if ts is None:
            return
        events.append((ts, 1, _insight_number(commits), _insight_number(prs)))

    if own_repos is not None and not own_repos.empty:
        for _, row in own_repos.iterrows():
            stamp = row.get("Updated")
            if _insight_date(stamp) is None:
                stamp = row.get("Created")
            _add(
                stamp,
                row.get("Commits", row.get("Total_Commits", 0)),
                row.get("Pull_Requests", 0),
            )
    if own_team_repos is not None and not own_team_repos.empty:
        for _, row in own_team_repos.iterrows():
            stamp = row.get("Last_Active_At")
            if _insight_date(stamp) is None:
                stamp = row.get("Updated")
            _add(stamp, row.get("Commits", 0), row.get("PR_Events", 0))

    def _bucket(kind: str) -> dict:
        buckets: dict[str, dict] = {}
        for ts, repos_count, commits, prs in events:
            key = _iso_week_label(ts) if kind == "weekly" else ts.strftime("%Y-%m")
            bucket = buckets.setdefault(key, {"sort": ts, "repos": 0, "commits": 0, "prs": 0})
            bucket["repos"] += repos_count
            bucket["commits"] += commits
            bucket["prs"] += prs
        ordered = sorted(buckets.items(), key=lambda item: item[1]["sort"])[-12:]
        return {
            "labels": [key for key, _ in ordered],
            "repos": [int(bucket["repos"]) for _, bucket in ordered],
            "commits": [int(round(bucket["commits"])) for _, bucket in ordered],
            "prs": [int(round(bucket["prs"])) for _, bucket in ordered],
        }

    return {"views": {"weekly": _bucket("weekly"), "monthly": _bucket("monthly")}}


def _insight_action_repo(row) -> dict:
    """One owned repo, normalized for a Next-best-actions drill-down.

    Uses the same cleaning rules as the flat repository list (_repo_card) plus
    the flags the action cards filter on. Deliberately carries no owner
    identity: this payload is student-only and must never name a classmate.
    """
    updated = _insight_date(row.get("Updated"))
    score = _repo_number(row.get("Repository_Quality_Score"), float)
    band, band_tone = _repo_band(row, score)
    url = _repo_clean(row.get("Repository_URL"))
    if not url.lower().startswith(("http://", "https://")):
        url = ""
    lang = _repo_clean(row.get("Language"))
    if lang.lower() == "unknown":
        lang = ""
    try:
        days_stale = int((pd.Timestamp.now(tz="UTC") - updated).days) if updated is not None else None
    except (TypeError, ValueError):
        days_stale = None
    return {
        "name": _repo_clean(row.get("Repository")),
        "url": url,
        "language": lang,
        "stars": int(_repo_number(row.get("Stars"), float) or 0),
        "commits": _insight_int(row.get("Commits", row.get("Total_Commits", 0))),
        "prs": _insight_int(row.get("Pull_Requests")),
        "score": round(score, 1) if score is not None else None,
        "band": band,
        "band_tone": band_tone,
        "updated": updated.strftime("%Y-%m-%d") if updated is not None else _repo_clean(row.get("Updated"))[:10],
        "days_stale": days_stale,
        "readme": _insight_truthy(row.get("Has_README")),
        "status": _repo_clean(row.get("Maintenance_Status")),
    }


def _insight_action_stats(repos: list[dict]) -> dict:
    """Aggregate statistics for the repos behind one action card."""
    scores = [repo["score"] for repo in repos if repo["score"] is not None]
    return {
        "count": len(repos),
        "stars": sum(repo["stars"] for repo in repos),
        "commits": sum(repo["commits"] for repo in repos),
        "prs": sum(repo["prs"] for repo in repos),
        "avg_score": round(sum(scores) / len(scores), 1) if scores else None,
    }


def student_overview_insights(view, own_row) -> dict:
    """Build the six student-only Overview displays from a class-scoped view.

    Every number comes from the student's own roster row / repositories, with
    class benchmarks measured from the same class-scoped view. No other
    student's name or identity is ever included in this payload.
    """
    own = _insight_own_student_row(view.get("students"), own_row)
    username = str(own.get("GitHub_Username") or "").strip().lstrip("@")
    students = _with_combined_metrics(view.get("students")) if view.get("students") is not None else pd.DataFrame()
    repos = view.get("repos") if view.get("repos") is not None else pd.DataFrame()
    team_repos = view.get("team_repos") if view.get("team_repos") is not None else pd.DataFrame()
    own_repos = _insight_user_frame(repos, username)
    own_team_repos = _insight_user_frame(team_repos, username)

    # 1 — Your activity over time.
    activity = _insight_activity(own_repos, own_team_repos)

    # 2 — Where you stand: paired bars normalised to the class best so four
    # differently-scaled metrics can share one axis. Tooltips carry raw values.
    quality_map = _insight_quality_map(repos)
    own_quality = _insight_number(quality_map.get(username.lower()), 0.0)

    def _column_values(column: str):
        if students.empty or column not in students.columns:
            return pd.Series(dtype=float)
        return pd.to_numeric(students[column], errors="coerce").dropna()

    def _benchmark(column: str, own_value: float) -> tuple[float, float, float]:
        values = _column_values(column)
        if values.empty:
            return own_value, 0.0, own_value
        avg = float(values.mean())
        best = float(values.max())
        return own_value, avg, best

    class_scores = [float(v) for v in quality_map.values() if pd.notna(v)]
    class_quality_avg = float(sum(class_scores) / len(class_scores)) if class_scores else 0.0
    class_quality_best = float(max(class_scores)) if class_scores else 0.0

    raw_metrics = [
        ("Repositories", "Combined_Repos", _insight_int(own.get("Combined_Repos")), 0),
        ("Quality score", "_quality", own_quality, 1),
        ("Pull requests", "Pull_Requests", _insight_int(own.get("Pull_Requests")), 0),
        ("Followers", "Followers", _insight_int(own.get("Followers")), 0),
    ]
    stand_metrics = []
    for name, column, own_value, decimals in raw_metrics:
        if column == "_quality":
            avg, best = class_quality_avg, class_quality_best
        else:
            _, avg, best = _benchmark(column, own_value)
        ceiling = max(best, avg, own_value, 0.0)
        stand_metrics.append({
            "name": name,
            "you": round(own_value, decimals),
            "avg": round(avg, decimals),
            "best": round(best, decimals),
            "decimals": decimals,
            "you_pct": round(100 * own_value / ceiling, 1) if ceiling > 0 else 0.0,
            "avg_pct": round(100 * avg / ceiling, 1) if ceiling > 0 else 0.0,
        })

    # 3 — Your language mix.
    language_counts = []
    if not own_repos.empty and "Language" in own_repos.columns:
        known = _known_languages(own_repos["Language"])
        if not known.empty:
            counts = known.value_counts().head(6)
            language_counts = [{"name": str(lang), "value": int(count)} for lang, count in counts.items()]

    # 4 — Contribution breakdown.
    contributed_count = _insight_int(own.get("Contributed_Repos_Count"))
    if own_team_repos.empty and contributed_count == 0:
        contributed_count = len(own_team_repos)
    contribution = [
        {"name": "Repositories", "owned": len(own_repos), "team": contributed_count},
        {"name": "Pull requests", "owned": _insight_int(own.get("Pull_Requests")), "team": 0},
        {"name": "Issues opened", "owned": _insight_int(own.get("Issues_Opened")), "team": 0},
        {"name": "Commits", "owned": _insight_int(own.get("Owned_Commits")), "team": _insight_int(own.get("Team_Commits"))},
    ]
    if not any(item["owned"] or item["team"] for item in contribution):
        contribution = []

    # 5 — Class quality-score distribution with the student's marker.
    bins = [
        {"label": "0–19", "count": 0},
        {"label": "20–39", "count": 0},
        {"label": "40–59", "count": 0},
        {"label": "60–79", "count": 0},
        {"label": "80–99", "count": 0},
        {"label": "100", "count": 0},
    ]
    for score in class_scores:
        bins[min(int(score // 20), 5)]["count"] += 1
    own_bin = min(int(own_quality // 20), 5) if username.lower() in quality_map else None
    distribution = {
        "bins": bins,
        "own_score": round(own_quality, 1),
        "own_bin": own_bin,
        "class_avg": round(class_quality_avg, 1),
        "students": len(class_scores),
    }
    if distribution["students"] == 0:
        distribution = {}

    # 6 — Next best actions: repo-quality gaps first, then account gaps.
    # Each card keeps the concrete repos behind its count so the Overview can
    # expand it in place. Only the signed-in student's own repos go into this
    # payload — teammates' repo identities are never exposed here.
    now = pd.Timestamp.now(tz="UTC")
    all_action_repos: list[dict] = []
    readme_repos: list[dict] = []
    stale_repos: list[dict] = []
    low_quality_repos: list[dict] = []
    for _, row in own_repos.iterrows():
        detail = _insight_action_repo(row)
        all_action_repos.append(detail)
        stamp = _insight_date(row.get("Updated"))
        status = str(row.get("Maintenance_Status") or "").strip().lower()
        if not detail["readme"]:
            readme_repos.append(detail)
        if status in {"aging", "stale", "inactive"} or (stamp is not None and (now - stamp).days > 180):
            stale_repos.append(detail)
        score = _insight_number(row.get("Repository_Quality_Score"), -1)
        if 0 <= score < 50 or str(row.get("Quality_Band") or "").strip().lower() == "needs attention":
            low_quality_repos.append(detail)

    readme_repos.sort(key=lambda r: (-r["stars"], r["name"]))
    stale_repos.sort(key=lambda r: r["updated"] or "9999-99-99")
    low_quality_repos.sort(key=lambda r: (r["score"] if r["score"] is not None else 999, r["name"]))
    # The collaboration/momentum card lists the student's own repos with the
    # fewest PRs — the places a contribution could start — rather than naming
    # any teammate's repo.
    pr_gap_repos = sorted(all_action_repos, key=lambda r: (r["prs"], r["name"]))[:12]

    readme_missing = len(readme_repos)
    stale = len(stale_repos)
    low_quality = len(low_quality_repos)
    hr_blank = not str(own.get("HackerRank_Username") or "").strip() or str(own.get("HackerRank_Username")).strip().lower() in {"nan", "none"}
    actions = []
    collab_note = (
        "Teammate repositories are not named for privacy — these are your own repos, "
        "ordered by fewest pull requests."
    )

    def _action(title, detail, tone, badge, repos, empty_message, note=""):
        if len(actions) < 4:
            actions.append({
                "title": title,
                "detail": detail,
                "tone": tone,
                "badge": badge,
                "repos": repos,
                "stats": _insight_action_stats(repos),
                "empty_message": empty_message,
                "note": note,
            })

    if readme_missing:
        _action("Add a README", f"{readme_missing} repo{'s' if readme_missing != 1 else ''} still need a README.", "amber", "Docs", readme_repos, "No repository is missing a README.")
    else:
        _action("Keep READMEs current", "Every owned repo already has a README.", "green", "Docs", [], "Every owned repo already has a README — nothing to fix here.")
    if stale:
        _action("Refresh stale repos", f"{stale} repo{'s' if stale != 1 else ''} have been quiet for over 180 days.", "red", "Maintenance", stale_repos, "No stale repositories found in your own work.")
    else:
        _action("Maintenance looks good", "No stale repositories found in your own work.", "green", "Maintenance", [], "No stale repositories found in your own work.")
    if low_quality:
        _action("Improve repo quality", f"{low_quality} repo{'s' if low_quality != 1 else ''} fall below the 50-point quality mark.", "amber", "Quality", low_quality_repos, "None of your owned repos are in the needs-attention band.")
    else:
        _action("Quality scores look healthy", "None of your owned repos are in the needs-attention band.", "green", "Quality", [], "None of your owned repos are in the needs-attention band.")
    if hr_blank:
        _action("Link HackerRank", "Connect your profile to bring practice scores onto your dashboard.", "blue", "Account", pr_gap_repos, "No owned repos are synced yet.")
    elif _insight_int(own.get("Pull_Requests")) == 0 or contributed_count == 0:
        _action("Open a pull request", "Collaborate on a teammate's repo to grow your contribution mix.", "purple", "Collaboration", pr_gap_repos, "No owned repos are synced yet.", collab_note)
    else:
        _action("Keep building", "No urgent gaps — a new project or PR is your next step.", "green", "Momentum", pr_gap_repos, "No owned repos are synced yet.", collab_note)

    return {
        "activity": activity,
        "stand": stand_metrics,
        "languages": language_counts,
        "contribution": contribution,
        "distribution": distribution,
        "actions": actions,
    }


def overview_payload(view, query="", division="All", batch="All", semester="All", overall_view: dict | None = None, my_classes_view: dict | None = None, pairs="All", privacy_map: dict | None = None, scoped: bool = False, hr_snapshots: dict | None = None, student_class_label: str | None = None, own_student_row: dict | None = None) -> dict:
    _orig_students = view["students"].copy() if view.get("students") is not None else view["students"]
    students = _with_combined_metrics(_orig_students) if _orig_students is not None else _orig_students
    # Unfiltered copy: the "Overall Average" benchmark and every selectable
    # cohort in the Class Metrics Radar are measured against the whole roster.
    # When My Classes scopes the page, callers pass the unscoped `overall_view`
    # so the radar baseline stays college-wide while the rest of the page
    # continues to use the scoped data.
    if overall_view is not None and overall_view.get("students") is not None:
        _overall_students = _with_combined_metrics(overall_view["students"].copy())
        _overall_score_repos = _merged_repos_frame(overall_view)
        # My Classes scopes the cards/graphs but must NOT hide other
        # divisions/batches from the compare dropdown and cohort radar.
        _all_students = _overall_students.copy()
    else:
        _overall_students = students.copy() if students is not None else students
        _overall_score_repos = None
        _all_students = students.copy() if students is not None else students
    # Unfiltered copy: the "Overall Average" benchmark and every selectable
    # cohort in the Class Metrics Radar are measured against the whole roster.
    # Same filters as the Students page: text search + pair (Division, Batch)
    # multi-select (or legacy Division/Batch/Semester when no pairs picked).
    try:
        students = filter_text(
            students,
            query or "",
            [STUDENT_ID_COL, "Student Name", "GitHub_Username", "LinkedIn_Username", "HackerRank_Username"],
        )
    except Exception:
        pass
    students = _apply_cohort_filters(students, division, batch, semester, pairs)
    # Restrict repos/team to the filtered cohort so every headline number and
    # chart below respects the same filters.
    try:
        _cohort = set(students["GitHub_Username"].dropna().astype(str)) if students is not None and not students.empty and "GitHub_Username" in students.columns else set()
    except Exception:
        _cohort = set()
    repos = view["repos"]
    team_repos = view.get("team_repos")
    try:
        if repos is not None and not repos.empty and "Username" in repos.columns and _cohort:
            repos = repos[repos["Username"].astype(str).isin(_cohort)].copy()
        elif repos is not None and students is not None and students.empty:
            repos = repos.iloc[0:0].copy()
    except Exception:
        pass
    try:
        if team_repos is not None and not team_repos.empty and "Username" in team_repos.columns and _cohort:
            team_repos = team_repos[team_repos["Username"].astype(str).isin(_cohort)].copy()
        elif team_repos is not None and students is not None and students.empty:
            team_repos = team_repos.iloc[0:0].copy()
    except Exception:
        pass
    # Average Quality Score uses the SAME merged repo list (owned +
    # contributed, scored identically) as the Repositories page, restricted to
    # the filtered cohort, so the radar card and the repositories list always
    # agree.
    # Unfiltered merged repo frame: the Overall Average radar benchmark and the
    # per-cohort series sample from this, while the filtered _score_repos below
    # still drives the "Average Quality Score" card + Repositories page.
    _all_score_repos = _merged_repos_frame(overall_view) if overall_view is not None else _merged_repos_frame(view)
    _score_repos = _all_score_repos
    try:
        if _score_repos is not None and not _score_repos.empty and "Username" in _score_repos.columns and _cohort:
            _score_repos = _score_repos[_score_repos["Username"].astype(str).isin(_cohort)].copy()
        elif _score_repos is not None and students is not None and students.empty:
            _score_repos = _score_repos.iloc[0:0].copy()
    except Exception:
        pass
    try:
        _div_opts = dist_options(_orig_students["Division"].dropna().astype(str).unique().tolist(), normalize_division) if _orig_students is not None and not _orig_students.empty and "Division" in _orig_students.columns else ["All"]
    except Exception:
        _div_opts = ["All"]
    try:
        _batch_opts = dist_options(_orig_students["Batch"].dropna().astype(str).unique().tolist()) if _orig_students is not None and not _orig_students.empty and "Batch" in _orig_students.columns else ["All"]
    except Exception:
        _batch_opts = ["All"]
    try:
        _sem_opts = dist_options(_orig_students["Semester"].dropna().astype(str).unique().tolist()) if _orig_students is not None and not _orig_students.empty and "Semester" in _orig_students.columns else ["All"]
    except Exception:
        _sem_opts = ["All"]
    records = view["records"]
    state = view["state"] or {}
    total = len(students) if students is not None else 0
    valid = int(state.get("valid", 0))
    invalid = int(state.get("invalid", 0))
    errors = int(state.get("errors", 0))
    _total_all = len(records) if records is not None else 0
    submission_rate = (valid / _total_all * 100) if _total_all else 0

    missing = sum(
        1
        for row in records
        if pd.isna(row.get("GitHub_Username")) or not str(row.get("GitHub_Username", "") or "").strip()
    )
    invalid_residual = max(total - valid - missing, 0)

    most_used_language = "Unknown"
    if not repos.empty and "Language" in repos.columns:
        _known = _known_languages(repos["Language"])
        if not _known.empty:
            most_used_language = str(_known.mode().iloc[0])

    account_status = [
        {"Status": "Connected", "Count": int(valid)},
        {"Status": "Invalid", "Count": int(invalid_residual)},
        {"Status": "Missing", "Count": int(missing)},
    ]

    if not repos.empty and "Language" in repos.columns:
        language_counts = _known_languages(repos["Language"]).value_counts().head(10).reset_index()
        language_counts.columns = ["Language", "Repositories"]
    else:
        language_counts = pd.DataFrame(columns=["Language", "Repositories"])

    weekly_trend_data = _weekly_activity_trend(repos, team_repos, students)

    heatmap_rows = (
        students.groupby(["Division", "Batch"], dropna=False)["Combined_Repos"].sum().reset_index()
        if not students.empty and "Combined_Repos" in students.columns
        else (
            students.groupby(["Division", "Batch"], dropna=False)["Repository_Count"].sum().reset_index()
            if not students.empty
            else pd.DataFrame()
        )
    )
    if not heatmap_rows.empty:
        heatmap_rows["Batch"] = heatmap_rows["Batch"].fillna("None").astype(str)
        heatmap_rows["Division"] = heatmap_rows["Division"].fillna("None").astype(str)

    prs = int(students["Pull_Requests"].sum()) if not students.empty else 0
    opened_issues = int(students["Issues_Opened"].sum()) if not students.empty else 0
    team_commits = int(students["Team_Commits"].sum()) if not students.empty and "Team_Commits" in students.columns else 0
    team_repos_count = int(students["Contributed_Repos_Count"].sum()) if not students.empty and "Contributed_Repos_Count" in students.columns else 0
    combined_repos_found = int(len(repos) + (len(team_repos) if team_repos is not None and not team_repos.empty else 0))

    # ── Overview headline metrics: active repos per window (Updated /
    # Last_Active_At within 30d / 90d / all). Same windows as leaderboards.
    def _active_total(frame, date_col: str, days: int | None) -> int:
        if frame is None or frame.empty or date_col not in frame.columns:
            return 0
        if days is None:
            try:
                return int(len(frame))
            except Exception:
                return 0
        try:
            return int(sum(_recent_counts(frame, "Username", date_col, days).values()))
        except Exception:
            return 0

    _has_team = team_repos is not None and not team_repos.empty
    _active_30d = _active_total(repos, "Updated", 30) + (_active_total(team_repos, "Last_Active_At", 30) if _has_team else 0)
    _active_90d = _active_total(repos, "Updated", 90) + (_active_total(team_repos, "Last_Active_At", 90) if _has_team else 0)
    _active_all = combined_repos_found
    active_windows = {"30d": _active_30d, "90d": _active_90d, "all": _active_all}

    def _col_sum(frame, column: str) -> int:
        try:
            if frame is None or frame.empty or column not in frame.columns:
                return 0
            return int(pd.to_numeric(frame[column], errors="coerce").fillna(0).sum())
        except Exception:
            return 0

    _owned_stars = _col_sum(repos, "Stars")
    _team_stars = _col_sum(team_repos, "Stars") if _has_team else 0
    _owned_forks = _col_sum(repos, "Forks")
    _team_forks = _col_sum(team_repos, "Forks") if _has_team else 0

    # ── Raw data for ECharts advanced charts ────────────────────────────────
    # Treemap: account validation categories
    treemap_data = [
        {"name": row["Status"], "value": row["Count"]}
        for row in account_status
        if row["Count"] > 0
    ]

    # Bubble: top 10 languages
    bubble_data = [
        {"name": str(row["Language"]), "value": int(row["Repositories"])}
        for _, row in language_counts.iterrows()
    ] if not language_counts.empty else []

    # Sankey: Division × Batch repo counts (reuse heatmap_rows, combined)
    _sankey_col = "Combined_Repos" if not heatmap_rows.empty and "Combined_Repos" in heatmap_rows.columns else "Repository_Count"
    sankey_data = [
        {"division": str(row["Division"]), "batch": str(row["Batch"]),
         "repo_count": int(row[_sankey_col])}
        for _, row in heatmap_rows.iterrows()
    ] if not heatmap_rows.empty else []

    # ── Statistics pie + category lists (same filtered cohort) ──────────────
    # Buckets come from classify_consistency() — the criteria checklist lives
    # there; this only feeds it per-student quality and collects the results.
    # Counts feed the pie; the per-category rows feed the scrollable list
    # (name + one-line reason). Buckets are exhaustive and sum to `total`.
    # Per-student average owned-repo quality. Contributed rows carry a
    # hard-coded score of 0, so they are excluded — including them would
    # punish collaborators for helping on others' repos.
    try:
        if (
            repos is not None
            and not repos.empty
            and {"Username", "Repository_Quality_Score"}.issubset(repos.columns)
        ):
            _qvals = pd.to_numeric(repos["Repository_Quality_Score"], errors="coerce")
            _qual_map = _qvals.groupby(repos["Username"].astype(str)).mean().to_dict()
        else:
            _qual_map = {}
    except Exception:
        _qual_map = {}
    _n_consistent = 0
    _n_doing_good = 0
    _n_attention = 0
    statistics_lists: dict[str, list[dict]] = {"Consistent": [], "Doing Good": [], "Need Attention": []}
    try:
        if students is not None and not students.empty:
            for _, _row in students.iterrows():
                try:
                    _name = str(_row.get("Student Name") or "").strip()
                except Exception:
                    _name = ""
                if not _name or _name.lower() in {"nan", "none"}:
                    try:
                        _name = str(_row.get("GitHub_Username") or "Unknown").strip() or "Unknown"
                    except Exception:
                        _name = "Unknown"
                try:
                    _div = str(_row.get("Division") or "").strip()
                    _bat = str(_row.get("Batch") or "").strip()
                    _user = str(_row.get("GitHub_Username") or "").strip()
                except Exception:
                    _div, _bat, _user = "", "", ""
                try:
                    _sid = str(_row.get(STUDENT_ID_COL) or "").strip()
                except Exception:
                    _sid = ""
                try:
                    _raw_q = _qual_map.get(_user)
                    _aq = float(_raw_q) if pd.notna(_raw_q) else None
                except (TypeError, ValueError):
                    _aq = None
                try:
                    _bucket, _reason = classify_consistency(_row, _aq)
                except Exception:
                    _bucket, _reason = "Need Attention", "No recent activity"
                if _bucket not in statistics_lists:
                    _bucket, _reason = "Need Attention", "No recent activity"
                if _bucket == "Consistent":
                    _n_consistent += 1
                elif _bucket == "Doing Good":
                    _n_doing_good += 1
                else:
                    _n_attention += 1
                _bits = []
                if _div and _div.lower() not in {"nan", "none", "unknown"}:
                    _bits.append(f"Div {_clean_division_text(_div) or _div}")
                if _bat and _bat.lower() not in {"nan", "none", "unknown"}:
                    _bits.append(f"Batch {_clean_batch_text(_bat) or _bat}")
                # Privacy: a student who hid GitHub keeps stats but loses the
                # @handle in other students' Need Attention style lists.
                _gh_hidden = False
                try:
                    if isinstance(privacy_map, dict) and _sid:
                        _gh_hidden = bool(int((privacy_map.get(_sid) or {}).get("hide_github") or 0))
                except Exception:
                    _gh_hidden = False
                if _user and _user.lower() not in {"nan", "none", "unknown", ""} and not _gh_hidden:
                    _bits.append(f"@{_user}")
                statistics_lists[_bucket].append({
                    "name": _name,
                    "detail": " · ".join(_bits),
                    "reason": _reason or "No recent activity",
                    "student_id": _sid,
                })
            try:
                for _lst in statistics_lists.values():
                    _lst.sort(key=lambda s: str(s.get("name") or "").lower())
            except Exception:
                pass
        else:
            _n_attention = 0
    except Exception:
        _n_consistent = 0
        _n_doing_good = 0
        _n_attention = int(total or 0)
        statistics_lists = {"Consistent": [], "Doing Good": [], "Need Attention": []}
    # Back-compat alias: the template server-renders the Need Attention list.
    need_attention_students = statistics_lists["Need Attention"]
    statistics_data = [
        {"name": "Consistent", "value": _n_consistent},
        {"name": "Doing Good", "value": _n_doing_good},
        {"name": "Need Attention", "value": _n_attention},
    ]

    # ── Class Metrics Radar: multi-cohort comparison ────────────────────────
    # Card strings keep their existing formulas (no visual change to the two
    # side cards); the radar itself becomes a comparison canvas: Overall
    # Average (whole-roster benchmark) default-on, plus selectable cohorts.
    _repos_col = "Combined_Repos" if not students.empty and "Combined_Repos" in students.columns else "Repository_Count"
    _repo_haves = students[students[_repos_col] > 0] if not students.empty and _repos_col in students.columns else pd.DataFrame()
    _avg_repos = float(_repo_haves[_repos_col].mean()) if not _repo_haves.empty else 0.0
    _avg_followers = float(students["Followers"].mean()) if not students.empty else 0.0
    # Class-health composite for the Statistics doughnut hole. It only makes
    # sense for a specific class, so it renders whenever the viewed cohort is
    # scoped: an explicit class filter (Division / Batch / Semester / Pair), or
    # the faculty "My Classes" scope (callers pass scoped=True). Only the
    # whole-college view leaves the hole empty. `_class_selected` stays the
    # filter-only flag and doubles as the radar's "filtered" flag below.
    _class_selected = bool(_pairs_list(pairs)) or _filter_active(division) or _filter_active(batch) or str(semester or "All") != "All"
    _stat_total = _n_consistent + _n_doing_good + _n_attention
    stats_headline = {}
    if (_class_selected or scoped) and _stat_total:
        _health_score = round(100 * (_n_consistent + 0.5 * _n_doing_good) / _stat_total)
        if _health_score >= 75:
            _health_band, _health_tone = "Healthy", "green"
        elif _health_score >= 50:
            _health_band, _health_tone = "Moderate", "amber"
        else:
            _health_band, _health_tone = "At Risk", "red"
        stats_headline = {
            "value": str(_health_score),
            "label": "Class Health",
            "sub": _health_band,
            "tone": _health_tone,
        }

    # Cohort picker options: distinct (Batch × Division) combos in the roster.
    # Labels are user-friendly ("Batch 2026" groups + "Division A" items) and the
    # groups sort by batch YEAR numerically, so mixed/messy roster values still
    # read in a sensible top-to-bottom order.
    _cohort_rows = []
    if _all_students is not None and not _all_students.empty and {"Batch", "Division"}.issubset(_all_students.columns):
        try:
            # Group on the canonical division so "1" and "Division 1" are one
            # cohort (BUG-126), while the raw batch value still drives labels.
            _cohort_frame = _all_students.assign(
                _div_norm=_all_students["Division"].map(normalize_division)
            )
            _grouped = _cohort_frame.groupby(["Batch", "_div_norm"], dropna=False).size().reset_index(name="_n")
        except Exception:
            _cohort_frame = None
            _grouped = pd.DataFrame()
        for _, _row in _grouped.iterrows():
            _batch_raw = str(_row["Batch"]) if pd.notna(_row["Batch"]) else "nan"
            _batch = _clean_batch_text(_row["Batch"])
            _div = str(_row["_div_norm"]) if pd.notna(_row["_div_norm"]) else ""
            _group = f"Batch {_batch}" if _batch else "No batch"
            _name = f"Division {_div}" if _div else "Division not listed"
            try:
                _slice = _cohort_frame[
                    (_cohort_frame["Batch"].astype(str) == _batch_raw)
                    & (_cohort_frame["_div_norm"] == _div)
                ]
                _users = _cohort_usernames(_slice)
            except Exception:
                _slice = pd.DataFrame()
                _users = set()
            _cohort_rows.append({
                "key": f"{_batch_raw or '?'}|{_div or '?'}",
                "group": _group,
                "name": _name,
                "label": f"{_name} · {_group}",
                "batch": _batch,
                "div": _div,
                "students": _slice,
                "users": _users,
            })
    def _div_sort_key(name: str):
        """Extract numeric part from division name for ascending numeric sort;
        fall back to lowercase text for non-numeric divisions."""
        m = re.search(r'\d+', name)
        return (0, int(m.group(0)), name.lower()) if m else (1, 0, name.lower())

    def _sem_sort_key(name: str):
        """Same numeric sort for semester labels ("Semester 3" -> 3)."""
        m = re.search(r'\d+', str(name))
        return (0, int(m.group(0)), str(name).lower()) if m else (1, 0, str(name).lower())
    _cohort_rows.sort(key=lambda c: (1 if _batch_year_key(c["batch"]) is None else 0, _batch_year_key(c["batch"]) or 0, _div_sort_key(c["name"])))

    # The radar's "My Classes" series ALWAYS reflects the faculty's taught
    # classes (my_classes_view), regardless of the page mode toggle; the
    # "All students" baseline and every compare-dropdown cohort stay
    # college-wide via _all_students/_overall_*.
    if my_classes_view is not None and my_classes_view.get("students") is not None:
        _mc_students = _with_combined_metrics(my_classes_view["students"].copy())
        radar_students = _mc_students
        try:
            radar_students = filter_text(
                radar_students,
                query or "",
                [STUDENT_ID_COL, "Student Name", "GitHub_Username", "LinkedIn_Username", "HackerRank_Username"],
            )
        except Exception:
            pass
        radar_students = _apply_cohort_filters(radar_students, division, batch, semester, pairs)
        try:
            _mc_cohort = set(radar_students["GitHub_Username"].dropna().astype(str)) if radar_students is not None and not radar_students.empty and "GitHub_Username" in radar_students.columns else set()
        except Exception:
            _mc_cohort = set()
        _mc_score = _merged_repos_frame(my_classes_view)
        radar_score_repos = _mc_score
        try:
            if radar_score_repos is not None and not radar_score_repos.empty and "Username" in radar_score_repos.columns and _mc_cohort:
                radar_score_repos = radar_score_repos[radar_score_repos["Username"].astype(str).isin(_mc_cohort)].copy()
            elif radar_score_repos is not None and radar_students is not None and radar_students.empty:
                radar_score_repos = radar_score_repos.iloc[0:0].copy()
        except Exception:
            pass
    else:
        radar_students = students
        radar_score_repos = _score_repos
    _radar_series = []
    _radar_active = []
    _has_current = False
    _current_label = ""
    _filtered = _class_selected
    if radar_students is not None and not radar_students.empty:
        # 1. "My Classes": the faculty's taught classes (page filters apply).
        # Students never get the faculty label — their single scoped cohort is
        # labelled as their own class, and no other cohort series are offered.
        _current_label = student_class_label or "My Classes"
        if _filtered:
            _pair_bits = [
                f"Div {normalize_division(d) or d} · Batch {b}"
                for d, _, b in (p.partition("|") for p in _pairs_list(pairs))
            ]
            _bits = _pair_bits or _filter_bits(division, batch)
            _bits = _bits + _filter_bits(semester)
            _current_label += " · " + " · ".join(_bits)
        _radar_series.append({"key": "current", "kind": "current", "label": _current_label, "values": _radar_metric_values(radar_students, radar_score_repos)})
        _radar_active.append("current")
        _has_current = True
    # A student gets their class baseline plus their own series and one series
    # per classmate, so the same Compare dropdown UI can add peer polygons.
    # Values use the exact class-radar formulas; only the five aggregate
    # metrics are shared — no repo names or handles leave the class frame.
    _compare_students: list[dict] = []
    if student_class_label and radar_students is not None and not radar_students.empty:
        _own_row = own_student_row or {}
        _own_user = str(_own_row.get("GitHub_Username") or "").strip().lstrip("@").lower()
        _own_name = str(_own_row.get("Student Name") or "").strip().lower()
        _peer_has_score = (
            radar_score_repos is not None
            and not radar_score_repos.empty
            and "Username" in radar_score_repos.columns
        )
        for _pos, (_idx, _row) in enumerate(radar_students.iterrows()):
            _user = str(_row.get("GitHub_Username") or "").strip().lstrip("@")
            _name = str(_row.get("Student Name") or _user or "Student").strip()
            _sid = str(_row.get(STUDENT_ID_COL) or "").strip()
            _is_own = (_user.lower() == _own_user) if _own_user else (_name.lower() == _own_name and bool(_own_name))
            _one = radar_students.iloc[[_pos]]
            _one_score = pd.DataFrame()
            if _peer_has_score and _user:
                _one_score = radar_score_repos[
                    radar_score_repos["Username"].astype(str).str.strip().str.lstrip("@").str.lower() == _user.lower()
                ].copy()
            _values = _radar_metric_values(_one, _one_score)
            if _is_own:
                _radar_series.append({"key": "you", "kind": "you", "label": "You", "values": _values})
                _radar_active.append("you")
            else:
                _key = f"peer|{_sid or _pos}"
                _radar_series.append({
                    "key": _key, "kind": "cohort", "group": "Classmates",
                    "name": _name, "label": _name, "values": _values,
                })
                _compare_students.append({"key": _key, "name": _name})
        _compare_students.sort(key=lambda s: s["name"].lower())

    _sem_cohorts: list[dict] = []
    if not student_class_label:
        # 2. "All students": the whole-roster baseline. Always pre-applied so the
        #    radar opens with a visible shape; users can clear it via the Clear
        #    Filters button.
        _overall_score = _overall_score_repos if _overall_score_repos is not None else _all_score_repos
        _radar_series.append({"key": "overall", "kind": "overall", "label": "All students", "values": _radar_metric_values(_overall_students, _overall_score)})
        _radar_active.append("overall")
        # 3. Every selectable cohort, measured with the same formulas.
        for _c in _cohort_rows:
            try:
                _c_score = _all_score_repos[_all_score_repos["Username"].astype(str).isin(_c["users"])].copy() if _all_score_repos is not None and not _all_score_repos.empty else pd.DataFrame()
                _radar_series.append({"key": _c["key"], "kind": "cohort", "group": _c["group"], "name": _c["name"], "label": _c["label"], "values": _radar_metric_values(_c["students"], _c_score)})
            except Exception:
                continue

        # Semester cohorts: one comparable series per semester present, measured
        # with the same formulas. Keys are namespaced so they never collide with
        # the batch|division cohort keys.
        if _all_students is not None and not _all_students.empty and "Semester" in _all_students.columns:
            try:
                _sem_vals = sorted(
                    {str(v).strip() for v in _all_students["Semester"].dropna().astype(str).tolist()},
                    key=_sem_sort_key,
                )
            except Exception:
                _sem_vals = []
            for _sem in _sem_vals:
                if not _sem or _sem.lower() in {"nan", "none", "unknown"}:
                    continue
                try:
                    _sem_slice = _all_students[_all_students["Semester"].astype(str).str.strip() == _sem]
                    _sem_users = _cohort_usernames(_sem_slice)
                    _sem_key = f"semester|{_sem}"
                    _sem_score = _all_score_repos[_all_score_repos["Username"].astype(str).isin(_sem_users)].copy() if _all_score_repos is not None and not _all_score_repos.empty else pd.DataFrame()
                    _radar_series.append({"key": _sem_key, "kind": "cohort", "group": "Semester", "name": _sem, "label": _sem, "values": _radar_metric_values(_sem_slice, _sem_score)})
                    _sem_cohorts.append({"key": _sem_key, "name": _sem})
                except Exception:
                    continue

    # Picker model for the custom Compare dropdown: divisions (clean values
    # only) with the batch buttons offered per division, plus the semester
    # filters. Every offered key is guaranteed a series above.
    def _batch_sort_key(label: str):
        m = re.search(r"\d+", str(label))
        return (0, int(m.group(0)), str(label).lower()) if m else (1, 0, str(label).lower())

    _compare_divisions = []
    _compare_index: dict[str, dict] = {}
    if not student_class_label:
        for _c in _cohort_rows:
            if not _c.get("div") or not _c.get("batch"):
                continue
            entry = _compare_index.get(_c["div"])
            if entry is None:
                entry = {"division": f"Division {_c['div']}", "batches": []}
                _compare_index[_c["div"]] = entry
                _compare_divisions.append(entry)
            if not any(b["batch"] == _c["batch"] for b in entry["batches"]):
                entry["batches"].append({"batch": _c["batch"], "key": _c["key"]})
        _compare_divisions.sort(key=lambda e: _div_sort_key(e["division"]))
        for entry in _compare_divisions:
            entry["batches"].sort(key=lambda b: _batch_sort_key(b["batch"]))

    # Axis normalization: percentage axes are exact 0–100; count axes scale to
    # 1.5× the largest value seen across all series (with a readable floor).
    def _series_max(axis_idx: int, floor: float) -> float:
        _vals = [float(s["values"][axis_idx]) for s in _radar_series if len(s["values"]) > axis_idx]
        _max = max([0.0] + _vals) * 1.5
        return round(max(_max, floor), 1)

    radar_data = {
        "metrics": [
            {"name": RADAR_METRIC_NAMES[0], "max": _series_max(0, 5), "unit": ""},
            {"name": RADAR_METRIC_NAMES[1], "max": _series_max(1, 10), "unit": ""},
            {"name": RADAR_METRIC_NAMES[2], "max": 100, "unit": "%"},
            {"name": RADAR_METRIC_NAMES[3], "max": 100, "unit": ""},
            {"name": RADAR_METRIC_NAMES[4], "max": 100, "unit": "%"},
        ],
        "series": _radar_series,
        "active": _radar_active,
        "compare_divisions": _compare_divisions,
        "compare_semesters": _sem_cohorts,
        "compare_students": _compare_students,
        "has_current": _has_current,
        "current_label": _current_label,
    }

    student_insights = (
        student_overview_insights(view, own_student_row)
        if own_student_row is not None and student_class_label
        else None
    )

    return {
        "total": total,
        "filtered": total,
        "divisions": _div_opts,
        "batches": _batch_opts,
        "semesters": _sem_opts,
        "selected_divisions": _division_filter_list(division),
        "selected_batches": _filter_list(batch),
        "selected_pairs": _pairs_list(pairs),
        "selected_semesters": _filter_list(semester),
        "division_groups": division_batch_groups(_orig_students),
        "valid": valid,
        "invalid": invalid,
        "errors": errors,
        "submission_rate": f"{submission_rate:.1f}",
        "repos_found": combined_repos_found,
        "team_commits": team_commits,
        "team_repos_count": team_repos_count,
        "avg_repos": f"{_repo_haves[_repos_col].mean():.1f}" if not _repo_haves.empty else "0.0",
        "avg_followers": f"{students['Followers'].mean():.1f}" if not students.empty else "0.0",
        "most_used_language": most_used_language,
        "total_stars": _owned_stars + _team_stars,
        "total_forks": _owned_forks + _team_forks,
        "active_repos_30d": _active_30d,
        "active_repos_90d": _active_90d,
        "active_repos_all": _active_all,
        "active_windows": active_windows,
        "avg_quality": f"{_score_repos['Repository_Quality_Score'].mean():.1f}" if _score_repos is not None and not _score_repos.empty else "0.0",
        "account_status": account_status,
        "weekly_trend_data": weekly_trend_data,
        # ECharts advanced chart data
        "treemap_data": treemap_data,
        "bubble_data": bubble_data,
        "sankey_data": sankey_data,
        "statistics_data": statistics_data,
        "stats_headline": stats_headline,
        "statistics_lists": statistics_lists,
        "need_attention_students": need_attention_students,
        "radar_data": radar_data,
        "student_insights": student_insights,
        "api_status": "Healthy" if not errors and not state.get("repo_unavailable") else "Issues detected",
        "status": run_outcome(state),
        "valid_users": valid,
        # Feature 87: HackerRank roll-up for the GitHub | HackerRank toggle
        # (same filtered cohort as every other card above).
        "hackerrank": _hr_summary(students, hr_snapshots),
    }


def _iso_week_label(ts) -> str:
    """ISO-8601 year-week label (matches the ``%G-W%V`` activity bucket)."""
    iso = ts.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _semester_period_label(ts):
    """Academic-semester label for an activity timestamp.

    July–December = Semester 1 of YY-(YY+1); January–June = Semester 2 of
    (YY-1)-YY — the same convention as ``add_academic_periods``."""
    if pd.isna(ts):
        return None
    start = ts.year if ts.month >= 7 else ts.year - 1
    half = 1 if ts.month >= 7 else 2
    return f"{start}-{str(start + 1)[-2:]} · Semester {half}"


def _centered_period_window(kind: str, anchor, half: int) -> list[str]:
    """A symmetric window of ``2*half+1`` period labels with ``anchor`` central.

    kind is ``"week"``, ``"month"`` or ``"semester"`` and the anchor period sits
    at index ``half`` so the chart can pin the ongoing period in the middle."""
    labels: list[str] = []
    for offset in range(-half, half + 1):
        if kind == "week":
            labels.append(_iso_week_label(anchor + pd.Timedelta(weeks=offset)))
        elif kind == "month":
            shifted = anchor.replace(day=1) + pd.DateOffset(months=offset)
            labels.append(shifted.strftime("%Y-%m"))
        else:
            labels.append(_semester_period_label(anchor + pd.DateOffset(months=6 * offset)))
    return labels


def _weekly_activity_trend(
    repos: pd.DataFrame,
    team_repos: pd.DataFrame | None,
    students: pd.DataFrame,
    division: str = "All",
    batch: str = "All",
) -> dict:
    """Build weekly, monthly and semester activity trend data for the overview chart.

    Groups repo activity (Updated timestamps) by ISO week, calendar month,
    and semester period, each across student Division and Batch pairs. Semester periods are
    derived from each activity timestamp (July–December = Semester 1 of
    YY-(YY+1); January–June = Semester 2 of (YY-1)-YY) so the semester view is
    a true time bucketing that stays populated after a batch filter. For each
    (period, division, batch) pair, computes the average number of repo updates per
    student in that cohort. Also computes a campus-wide average across all students.

    Returns a JSON-serialisable structure with the three aggregations so the
    overview can switch between Weekly, Monthly and Semester views:
        { "weeks": ["2026-W35", ...],
          "series": [ { "division": "Div 1", "batch": "B1", "values": [1.2, 0.8, ...] }, ... ],
          "months": ["2026-08", ...],
          "monthly_series": [ { "division": "Div 1", "batch": "B1", "values": [3.1, ...] }, ... ],
          "semesters": ["2026-27 · Semester 1", ...],
          "semester_series": [ { "division": "Div 1", "batch": "B1", "values": [4.2, ...] }, ... ],
          "overall": { "weeks": [...], "months": [...], "semesters": [...] } }
    """
    if students is None or students.empty:
        return {"weeks": [], "series": []}
    if "Batch" not in students.columns or "GitHub_Username" not in students.columns:
        return {"weeks": [], "series": []}

    # Filter students by division and batch if specified
    filtered_students = students.copy()
    if division != "All" and "Division" in filtered_students.columns:
        _div_key = normalize_division(division)
        if _div_key:
            filtered_students = filtered_students[
                filtered_students["Division"].map(normalize_division) == _div_key
            ]
    if batch != "All" and "Batch" in filtered_students.columns:
        filtered_students = filtered_students[filtered_students["Batch"].astype(str) == str(batch)]

    if filtered_students.empty:
        return {"weeks": [], "series": []}

    # Build username → (division, batch) mapping and (division, batch) → student count
    div_col = "Division" if "Division" in filtered_students.columns else None
    if div_col:
        stu = filtered_students[["GitHub_Username", "Division", "Batch"]].dropna(subset=["GitHub_Username"]).copy()
        stu["GitHub_Username"] = stu["GitHub_Username"].astype(str)
        stu["Division"] = stu["Division"].fillna("Unknown").astype(str)
        stu["Batch"] = stu["Batch"].fillna("Unknown").astype(str)
        user_div_batch = dict(zip(stu["GitHub_Username"], zip(stu["Division"], stu["Batch"])))
        div_batch_student_count = stu.groupby(["Division", "Batch"])["GitHub_Username"].nunique().to_dict()
    else:
        stu = filtered_students[["GitHub_Username", "Batch"]].dropna(subset=["GitHub_Username"]).copy()
        stu["GitHub_Username"] = stu["GitHub_Username"].astype(str)
        stu["Batch"] = stu["Batch"].fillna("Unknown").astype(str)
        user_div_batch = dict(zip(stu["GitHub_Username"], [("Unknown", b) for b in stu["Batch"]]))
        div_batch_student_count = stu.groupby("Batch")["GitHub_Username"].nunique().to_dict()
        # Convert to (division, batch) keys for consistency
        div_batch_student_count = {("Unknown", k): v for k, v in div_batch_student_count.items()}

    # Build username → semester label mapping. Label = Academic_Year + the
    # roster Semester (e.g. "2026-27 · Semester 1"); drops "Unknown"/blank
    # parts so a known half keeps a readable label.
    seed = students.copy()
    seed["_yr"] = (
        students["Academic_Year"].astype(str).str.strip()
        if "Academic_Year" in students.columns
        else "Unknown"
    )
    seed["_sem"] = (
        students["Semester"].astype(str).str.strip()
        if "Semester" in students.columns
        else "Unknown"
    )
    seed["_yr"] = seed["_yr"].replace({"Unknown": "", "nan": "", "None": ""})
    seed["_sem"] = seed["_sem"].replace({"Unknown": "", "nan": "", "None": ""})
    _both = (seed["_yr"] != "") & (seed["_sem"] != "")
    _label = seed["_yr"] + " · " + seed["_sem"]
    seed["Semester_Label"] = _label.where(_both, seed["_yr"] + seed["_sem"]).str.strip()
    seed["Semester_Label"] = seed["Semester_Label"].replace({"": "Unknown"})
    seed = seed.dropna(subset=["GitHub_Username"])
    seed["GitHub_Username"] = seed["GitHub_Username"].astype(str)
    # Students per (stored semester, batch) cell — the denominator for the
    # semester view. Stored labels use the same "YYYY-YY · Semester N" format
    # as the timestamp-derived period labels below, so the keys align.
    semester_batch_student_count = seed.groupby(["Semester_Label", "Batch"])["GitHub_Username"].nunique().to_dict()

    # Combine owned + team repos into a single frame with (Username, Updated)
    frames = []
    if repos is not None and not repos.empty and "Updated" in repos.columns and "Username" in repos.columns:
        frames.append(repos[["Username", "Updated"]].copy())
    if team_repos is not None and not team_repos.empty and "Last_Active_At" in team_repos.columns and "Username" in team_repos.columns:
        tr = team_repos[["Username", "Last_Active_At"]].copy()
        tr.columns = ["Username", "Updated"]
        frames.append(tr)
    if not frames:
        return {"weeks": [], "series": []}

    combined = pd.concat(frames, ignore_index=True)
    combined["Username"] = combined["Username"].astype(str)
    combined["Updated"] = pd.to_datetime(combined["Updated"], errors="coerce", utc=True, format="mixed")
    combined = combined.dropna(subset=["Updated"])
    if combined.empty:
        return {"weeks": [], "series": []}

    # Map each repo row to its owner's (division, batch)
    def _map_div_batch(username):
        return user_div_batch.get(username, ("Unknown", "Unknown"))

    combined[["Division", "Batch"]] = combined["Username"].apply(
        lambda u: pd.Series(_map_div_batch(u))
    )
    combined = combined.dropna(subset=["Division", "Batch"])
    if combined.empty:
        return {"weeks": [], "series": []}

    # Compute ISO year-week and calendar-month labels, then derive the
    # semester period from each ACTIVITY timestamp (July–December = Semester 1
    # of YY-(YY+1); January–June = Semester 2 of (YY-1)-YY — the same calendar
    # convention as add_academic_periods).
    combined["Week"] = combined["Updated"].dt.strftime("%G-W%V")
    combined["Month"] = combined["Updated"].dt.strftime("%Y-%m")
    combined["Semester"] = combined["Updated"].apply(_semester_period_label)

    # Unique (division, batch) pairs
    div_batches = sorted(combined[["Division", "Batch"]].drop_duplicates().apply(tuple, axis=1).unique())

    # Overall "all students" average shown when no cohort is selected:
    # total activity in each period divided by the whole (filtered) roster, so
    # the default graph is one clean campus-wide trend instead of every series.
    _total_students = int(stu["GitHub_Username"].nunique()) if not stu.empty else 0

    # The chart pins the ONGOING period in the centre of the x-axis: build a
    # fixed, symmetric window around today (falling back to the latest activity
    # period when the current window is empty), then mark periods AFTER the
    # centre as future (null) so the trend line stops on the ongoing period
    # instead of trailing off to zero across the right half.
    _now = pd.Timestamp.now(tz="UTC")
    _latest = combined["Updated"].max()

    def _window(kind: str, period_col: str, half: int) -> tuple[list[str], int]:
        present = set(combined[period_col].dropna().unique())
        labels = _centered_period_window(kind, _now, half)
        if not any(lab in present for lab in labels):
            labels = _centered_period_window(kind, _latest, half)
        # Anchor sits at index ``half`` -> everything after it is the future.
        return labels, half

    weeks, _w_half = _window("week", "Week", 13)
    months, _m_half = _window("month", "Month", 6)
    semesters, _s_half = _window("semester", "Semester", 3)

    def _aggregate(period: str, count_lookup, window_labels: list[str], future_after: int) -> list[dict]:
        counts = combined.groupby([period, "Division", "Batch"]).size().reset_index(name="count")
        # Average per student (division+batch, or semester+division+batch, whichever the lookup keyed on)
        counts["avg"] = counts.apply(
            lambda r: round(r["count"] / max(count_lookup(r), 1), 2),
            axis=1,
        )
        pivot = counts.pivot_table(index=period, columns=["Division", "Batch"], values="avg", fill_value=0)
        series = []
        for div, bat in div_batches:
            vals = []
            for idx, lab in enumerate(window_labels):
                if idx > future_after:
                    vals.append(None)
                elif lab in pivot.index and (div, bat) in pivot.columns:
                    vals.append(float(pivot.loc[lab, (div, bat)]))
                else:
                    vals.append(0.0)
            series.append({"division": div, "batch": bat, "values": vals})
        return series

    def _overall_values(period: str, window_labels: list[str], future_after: int) -> list[float]:
        counts = combined.groupby(period).size().to_dict()
        denom = max(_total_students, 1)
        out = []
        for idx, lab in enumerate(window_labels):
            if idx > future_after:
                out.append(None)
            else:
                out.append(round(float(counts.get(lab, 0)) / denom, 2))
        return out

    weekly_series = _aggregate(
        "Week",
        lambda r: div_batch_student_count.get((r["Division"], r["Batch"]), 1),
        weeks, _w_half,
    )
    monthly_series = _aggregate(
        "Month",
        lambda r: div_batch_student_count.get((r["Division"], r["Batch"]), 1),
        months, _m_half,
    )
    semester_series = _aggregate(
        "Semester",
        lambda r: semester_batch_student_count.get(
            (r["Semester"], r["Division"], r["Batch"]),
            div_batch_student_count.get((r["Division"], r["Batch"]), 1)
        ),
        semesters, _s_half,
    )

    overall = {
        "weeks": _overall_values("Week", weeks, _w_half),
        "months": _overall_values("Month", months, _m_half),
        "semesters": _overall_values("Semester", semesters, _s_half),
    }

    return {
        "weeks": weeks,
        "series": weekly_series,
        "months": months,
        "monthly_series": monthly_series,
        "semesters": semesters,
        "semester_series": semester_series,
        "overall": overall,
    }


# ---------------------------------------------------------------------------
# Students (3.6c)
# ---------------------------------------------------------------------------

# Students table (Sep-2026 redesign): avatar + name in one "Student" column,
# then ID / Division / Batch / Semester, then one clickable-username column per
# coding profile (GitHub, LinkedIn, HackerRank). URL helper columns travel in
# the display frame for hrefs but never render as their own <th>.
STUDENT_TABLE_COLS = [
    "Student Name",
    STUDENT_ID_COL,
    "Division",
    "Batch",
    "Semester",
    "GitHub_Username",
    "LinkedIn_Username",
    "HackerRank_Username",
]
STUDENT_URL_COLS = [
    "Avatar_URL",
    "Profile_URL",
    "LinkedIn_URL",
    "HackerRank_URL",
]
# Kept for backward-compatible imports; equals the visible table columns.
STUDENT_DISPLAY_COLS = STUDENT_TABLE_COLS
STUDENT_HEADERS = {
    "Student Name": "Student",
    STUDENT_ID_COL: "Student ID",
    "Division": "Division",
    "Batch": "Batch",
    "Semester": "Semester",
    "GitHub_Username": "GitHub",
    "LinkedIn_Username": "LinkedIn",
    "HackerRank_Username": "HackerRank",
}


def _dist_sort_key(value) -> tuple:
    """Sort numeric options (Division/Batch) numerically so "10" comes after
    "2"; non-numeric labels fall back to case-insensitive alphabetical order."""
    text = str(value).strip()
    try:
        return (0, float(text))
    except ValueError:
        return (1, text.lower())


def dist_options(values, normalizer=None) -> list[str]:
    items = [str(v).strip() for v in values if str(v).strip().lower() != "all"]
    if normalizer is not None:
        # Canonicalise + dedupe: "1" and "Division 1" become one option.
        seen: dict[str, str] = {}
        for item in items:
            display = normalizer(item)
            if display:
                seen.setdefault(display.casefold(), display)
        items = list(seen.values())
    return ["All"] + sorted(items, key=_dist_sort_key)


def _filter_list(value) -> list[str]:
    """Normalize a Division/Batch/Semester filter to a list of selected values.

    Accepts "All", a single value, a comma-joined string ("1,2") or a
    list/tuple/set (repeated query params). Empty list means "All"."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        out: list[str] = []
        for item in value:
            for part in str(item or "").split(","):
                text = part.strip()
                if text and text.lower() != "all" and text not in out:
                    out.append(text)
        return out
    text = str(value or "").strip()
    if not text or text.lower() == "all":
        return []
    return [p.strip() for p in text.split(",") if p.strip() and p.strip().lower() != "all"]


def _filter_active(value) -> bool:
    return bool(_filter_list(value))


def _filter_query_value(value) -> str:
    """Outward query value: comma-joined selections or "All"."""
    items = _filter_list(value)
    return ",".join(items) if items else "All"


def _division_filter_list(value) -> list[str]:
    """Selected Division values in canonical form (see app.divisions)."""
    out: list[str] = []
    for item in _filter_list(value):
        div = normalize_division(item)
        if div and div not in out:
            out.append(div)
    return out


def _filter_bits(*values) -> list[str]:
    bits: list[str] = []
    for value in values:
        bits.extend(_filter_list(value))
    return bits


def _pairs_list(value) -> list[str]:
    """Normalize an explicit (Division, Batch) pair selection to a list of
    ``"DIV|BATCH"`` strings. Accepts None/"All", a single string, a
    comma-joined string or a list/tuple (repeated ``?pair=`` params).
    Malformed entries (no ``|``) are dropped and the Division part is
    canonicalised (BUG-126) so legacy ``"Division 1|1"`` links keep working.
    Empty list means no pair filtering — callers fall back to the independent
    division/batch filters."""

    def pair_text(div, bat) -> str:
        div = normalize_division(div)
        bat = str(bat or "").strip()
        return f"{div}|{bat}" if div and bat else ""

    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items: list[str] = []
        for entry in value:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                text = pair_text(entry[0], entry[1])
                if text and text not in items:
                    items.append(text)
                continue
            for part in str(entry or "").split(","):
                part = part.strip()
                if not part or part.lower() == "all" or "|" not in part:
                    continue
                div, _, bat = part.partition("|")
                text = pair_text(div, bat)
                if text and text not in items:
                    items.append(text)
        return items
    text = str(value or "").strip()
    if not text or text.lower() == "all":
        return []
    items = []
    for part in text.split(","):
        part = part.strip()
        if not part or part.lower() == "all" or "|" not in part:
            continue
        div, _, bat = part.partition("|")
        pair = pair_text(div, bat)
        if pair and pair not in items:
            items.append(pair)
    return items


def _pairs_query_value(value) -> str:
    """Outward query value for pairs: comma-joined ``DIV|BATCH`` or "All"."""
    items = _pairs_list(value)
    return ",".join(items) if items else "All"


def _apply_cohort_filters(students, division="All", batch="All", semester="All", pairs="All"):
    """Apply Semester + EITHER explicit pairs (OR semantics, precedence) OR
    the independent Division/Batch filters (AND semantics, back-compat)."""
    pair_items = _pairs_list(pairs)
    if pair_items:
        try:
            students = apply_pair_filter(students, pair_items)
        except Exception:
            pass
    else:
        for _col, _val in (("Division", division), ("Batch", batch)):
            try:
                students = apply_value_filter(students, _col, _val or "All")
            except Exception:
                pass
    try:
        students = apply_value_filter(students, "Semester", semester or "All")
    except Exception:
        pass
    return students


def division_batch_groups(students) -> list[dict]:
    """Division -> taught batches structure for the compare-style class
    filter dropdown.

    Grouping is canonical (BUG-126): roster rows stored as ``"1"`` and
    ``"Division 1"`` collapse into one ``Division 1`` entry with the union of
    their batches. ``division`` stays a filterable value and comparisons
    canonicalise it, so selecting the group still matches both row styles."""
    if students is None or students.empty or not {"Division", "Batch"}.issubset(students.columns):
        return []
    try:
        pairs = students.groupby(["Division", "Batch"], dropna=False).size().reset_index()
    except Exception:
        return []
    index: dict[str, dict] = {}
    for _, row in pairs.iterrows():
        raw_div = str(row["Division"]) if pd.notna(row["Division"]) else ""
        div = normalize_division(raw_div)
        bat = str(row["Batch"]) if pd.notna(row["Batch"]) else ""
        if not div:
            continue
        entry = index.setdefault(
            div.casefold(),
            {"division": div, "label": "", "key": div, "batches": [], "batch_keys": []},
        )
        if bat and bat not in entry["batches"]:
            entry["batches"].append(bat)
            entry["batch_keys"].append(_clean_batch_text(bat))
    groups = list(index.values())
    for g in groups:
        g["label"] = f"Division {g['key']}"
        _sorted = sorted(zip(g["batches"], g["batch_keys"]), key=lambda pair: _dist_sort_key(pair[0]))
        g["batches"] = [p[0] for p in _sorted]
        g["batch_keys"] = [p[1] for p in _sorted]
    groups.sort(key=lambda g: _dist_sort_key(g["key"]))
    return groups


def _student_identity_keys(students) -> tuple[set[str], set[str]]:
    """Return the (PRN/Student_ID set, lowercased email set) for a roster frame.

    Certificate rows identify students by ``student_id`` (PRN) and
    ``student_email``. The roster stores ``Student_ID`` plus one of several
    email column names depending on the source (account fleet vs uploaded
    roster), so collect every variant. A Student_ID that is itself an email
    (the PRN-less fallback) is also added to the email set."""
    ids: set[str] = set()
    emails: set[str] = set()
    if students is None or getattr(students, "empty", True):
        return ids, emails
    if STUDENT_ID_COL in students.columns:
        for value in students[STUDENT_ID_COL].dropna().astype(str):
            text = value.strip()
            if not text or text.lower() in {"nan", "none"}:
                continue
            ids.add(text)
            if "@" in text:
                emails.add(text.lower())
    for col in ("Roster_Email", "Email address", "Email"):
        if col in students.columns:
            for value in students[col].dropna().astype(str):
                text = value.strip().lower()
                if text and text.lower() not in {"nan", "none"}:
                    emails.add(text)
    return ids, emails


def filter_certificates_for_students(items, students) -> list[dict]:
    """Keep only certificate rows that belong to a student in ``students``.

    Used by the Verification page so a faculty member only sees applications
    from the divisions/batches they teach. Matching is by PRN (``student_id``)
    or email, since certificates carry both."""
    ids, emails = _student_identity_keys(students)
    if not ids and not emails:
        return []
    kept: list[dict] = []
    for cert in items or []:
        try:
            sid = str(cert.get("student_id") or "").strip()
            sem = str(cert.get("student_email") or "").strip().lower()
        except Exception:
            sid, sem = "", ""
        if (sid and sid in ids) or (sem and sem in emails):
            kept.append(cert)
    return kept


def verification_payload(view, items, division="All", batch="All", semester="All", pairs="All") -> dict:
    """Scope certificate rows to the viewed cohort and build the class-filter
    options for the Verification page.

    ``view`` is the roster (already restricted to the faculty's taught classes
    by the caller); ``items`` are the certificates narrowed by the text search.
    Division / Batch / Semester / Pair filtering mirrors the other pages, so a
    faculty member can drill into one of their classes.
    """
    students = view.get("students") if isinstance(view, dict) else None
    filtered_students = students
    if students is not None:
        try:
            filtered_students = _apply_cohort_filters(students.copy(), division, batch, semester, pairs)
        except Exception:
            filtered_students = students
    scoped_items = filter_certificates_for_students(items, filtered_students)
    try:
        semester_opts = (
            dist_options(students["Semester"].dropna().astype(str).unique().tolist())
            if students is not None and not students.empty and "Semester" in students.columns
            else ["All"]
        )
    except Exception:
        semester_opts = ["All"]
    return {
        "items": scoped_items,
        "total": len(scoped_items),
        "semesters": semester_opts,
        "selected_divisions": _division_filter_list(division),
        "selected_batches": _filter_list(batch),
        "selected_pairs": _pairs_list(pairs),
        "selected_semesters": _filter_list(semester),
        "division_groups": division_batch_groups(students),
    }


def linkedin_display_name(slug) -> str:
    """Shorten a LinkedIn /in/ slug for display by dropping the trailing
    auto-generated ID segment (e.g. "anshuman-kulkarni-b27b0142a" becomes
    "anshuman-kulkarni"). Only the last segment is stripped, and only when it
    contains a digit — real name segments ("lisha-patil") are untouched.
    Links always keep the full slug."""
    if pd.isna(slug):
        return ""
    text = str(slug).strip()
    if not text or "-" not in text:
        return text
    head, _, tail = text.rpartition("-")
    if head and any(char.isdigit() for char in tail):
        return head
    return text


#: Rows shown on first paint; further batches of the same size reveal on scroll.
STUDENT_BATCH_SIZE = 30


def students_payload(view, query="", division="All", batch="All", year="All", semester="All", rows=None, selected_id=None, pairs="All", hr_snapshots: dict | None = None) -> dict:
    students = view["students"].copy()
    # Guarantee the 8 table columns + 4 URL helpers even for legacy runs.
    for _col in STUDENT_TABLE_COLS + STUDENT_URL_COLS:
        if _col not in students.columns:
            students[_col] = "" if "URL" in _col else None
    filtered = filter_text(
        students,
        query,
        [STUDENT_ID_COL, "Student Name", "GitHub_Username", "LinkedIn_Username", "HackerRank_Username"],
    )
    _pair_items = _pairs_list(pairs)
    if _pair_items:
        filtered = apply_pair_filter(filtered, _pair_items)
    else:
        filtered = apply_value_filter(filtered, "Division", division)
        filtered = apply_value_filter(filtered, "Batch", batch)
    filtered = apply_value_filter(filtered, "Academic_Year", year)
    filtered = apply_value_filter(filtered, "Semester", semester)

    if not filtered.empty:
        filtered = filtered.copy()
        # Clickable-username hrefs: prefer the stored form URL, fall back to the
        # canonical profile URL built from the handle.
        _gh_url = filtered.get("Profile_URL")
        _gh_user = filtered.get("GitHub_Username")
        if _gh_url is not None and _gh_user is not None:
            _blank = _gh_url.isna() | (_gh_url.astype(str).str.strip() == "")
            filtered.loc[_blank, "Profile_URL"] = _gh_user.loc[_blank].apply(
                lambda u: github_profile_url(u) if pd.notna(u) and str(u).strip() else ""
            )
        if "LinkedIn_URL" in filtered.columns and "LinkedIn_Username" in filtered.columns:
            _blank = filtered["LinkedIn_URL"].isna() | (filtered["LinkedIn_URL"].astype(str).str.strip() == "")
            filtered.loc[_blank, "LinkedIn_URL"] = filtered.loc[_blank, "LinkedIn_Username"].apply(
                lambda u: linkedin_profile_url(u) if pd.notna(u) and str(u).strip() else ""
            )
        if "HackerRank_URL" in filtered.columns and "HackerRank_Username" in filtered.columns:
            _blank = filtered["HackerRank_URL"].isna() | (filtered["HackerRank_URL"].astype(str).str.strip() == "")
            filtered.loc[_blank, "HackerRank_URL"] = filtered.loc[_blank, "HackerRank_Username"].apply(
                lambda u: hackerrank_profile_url(u) if pd.notna(u) and str(u).strip() else ""
            )

    total = len(filtered)
    # The rows dropdown is gone: first paint shows STUDENT_BATCH_SIZE rows and
    # the browser reveals further batches on scroll. `rows` survives only as an
    # initial-visible override (e.g. modal close links preserve scroll depth).
    try:
        requested = int(rows or 0)
    except (TypeError, ValueError):
        requested = 0
    page_size = max(STUDENT_BATCH_SIZE, min(requested, total)) if total else 0
    options = sorted({size for size in (15, 25, 50, 100, total) if size > 0})

    available_cols = [column for column in STUDENT_TABLE_COLS if column in filtered.columns]
    export_cols = available_cols + [c for c in STUDENT_URL_COLS if c in filtered.columns]
    headers = {column: STUDENT_HEADERS.get(column, column) for column in available_cols}
    # Display-only short LinkedIn name (full slug stays in LinkedIn_Username
    # for the link href, tooltip and export).
    if "LinkedIn_Username" in filtered.columns:
        filtered["LinkedIn_Display"] = filtered["LinkedIn_Username"].apply(linkedin_display_name)
    # Jinja `{% if row.X %}` treats NaN as truthy → normalize blanks to "" so
    # missing handles render as "—" instead of crashing string concatenation.
    for _sanitize in ("Student Name", STUDENT_ID_COL, "Division", "Batch", "Semester",
                      "GitHub_Username", "LinkedIn_Username", "LinkedIn_Display",
                      "HackerRank_Username",
                      "Profile_URL", "LinkedIn_URL", "HackerRank_URL", "Avatar_URL"):
        if _sanitize in filtered.columns:
            filtered[_sanitize] = filtered[_sanitize].where(filtered[_sanitize].notna(), "")
    if total:
        _display_cols = available_cols + [c for c in STUDENT_URL_COLS + ["LinkedIn_Display"] if c in filtered.columns]
        display = filtered[_display_cols].reset_index(drop=True)
    else:
        display = filtered

    profile = None
    if selected_id is not None and str(selected_id).strip():
        sid_str = str(selected_id).strip()
        match = students[students[STUDENT_ID_COL].astype(str).str.strip() == sid_str]
        if match.empty and "GitHub_Username" in students.columns:
            match = students[students["GitHub_Username"].astype(str).str.strip().str.lower() == sid_str.lower()]
        if match.empty and "HackerRank_Username" in students.columns:
            match = students[students["HackerRank_Username"].astype(str).str.strip().str.lower() == sid_str.lower()]
        if match.empty and "Roster_Email" in students.columns:
            match = students[students["Roster_Email"].astype(str).str.strip().str.lower() == sid_str.lower()]
        if not match.empty:
            profile = students_payload_profile(match.iloc[0], view["repos"], view.get("team_repos"))

    # Server-side pagination (Lag Fix phase 2): `display` stays the full
    # filtered frame (exports, filters, profile popup and the payload tests all
    # need it) while `page_rows` is the bounded slice actually rendered into
    # HTML. Further batches come from GET /students/rows instead of being
    # shipped hidden and revealed client-side.
    page_rows = display.head(page_size) if total else display

    # Feature 87: GitHub | HackerRank stat strip. Both summaries are measured
    # on the SAME filtered frame the table shows, so the strip always matches
    # the current search/division/batch/semester filters.
    _summary_students = _with_combined_metrics(filtered) if not filtered.empty else filtered
    try:
        _gh_linked = int(
            filtered["GitHub_Username"].fillna("").astype(str).str.strip().ne("").sum()
        ) if "GitHub_Username" in filtered.columns else 0
    except Exception:
        _gh_linked = 0

    def _combined_sum(column: str) -> int:
        if _summary_students is None or _summary_students.empty or column not in _summary_students.columns:
            return 0
        try:
            return int(pd.to_numeric(_summary_students[column], errors="coerce").fillna(0).sum())
        except Exception:
            return 0

    github_summary = {
        "students": total,
        "github_linked": _gh_linked,
        "repos": _combined_sum("Combined_Repos"),
        "active": _combined_sum("Combined_Active"),
    }

    return {
        "total": total,
        "showing": min(page_size, total),
        "initial_visible": page_size,
        "batch_size": STUDENT_BATCH_SIZE,
        "page_size": page_size,
        "page_rows": page_rows,
        "rendered": int(min(page_size, total)),
        "row_options": options,
        "display": display,
        "available_cols": available_cols,
        "export_cols": export_cols,
        "headers": headers,
        "profile": profile,
        "filtered": filtered,
        "students": students,
        "divisions": dist_options(students["Division"].dropna().astype(str).unique().tolist(), normalize_division),
        "batches": dist_options(students["Batch"].dropna().astype(str).unique().tolist()),
        "years": dist_options(students["Academic_Year"].dropna().astype(str).unique().tolist()),
        "semesters": dist_options(students["Semester"].dropna().astype(str).unique().tolist()),
        "selected_divisions": _division_filter_list(division),
        "selected_batches": _filter_list(batch),
        "selected_pairs": _pairs_list(pairs),
        "selected_semesters": _filter_list(semester),
        "division_groups": division_batch_groups(students),
        "export_query": export_query_str(view["roster_id"], query, division, batch, year, semester, pairs=pairs),
        # Feature 87: platform stat strip (GitHub | HackerRank toggle).
        "summary": {
            "github": github_summary,
            "hackerrank": _hr_summary(filtered, hr_snapshots),
        },
    }


def filter_view_by_teaching(view: dict | None, teaching: dict | None) -> dict | None:
    """Restrict a fleet-shaped view to a faculty member's taught classes.

    Keeps students whose Division is taught AND whose Batch is taught in
    that Division. When the faculty recorded a semester for that batch, the
    student's Semester must match one of the recorded semesters (a batch
    taught without a semester covers every semester of it).

    Returns a NEW dict — the input is never mutated (fleet/analysis views
    are memoised and shared across roles, and the repo/team frames are
    re-derived from the kept cohort downstream). Empty teaching, missing
    Division/Batch columns, or any error passes the view through untouched:
    fail open to the full fleet, never a blank page.
    """
    if not view or not teaching or not isinstance(teaching, dict):
        return view
    try:
        # {division: {batch: [semesters]}}; the legacy {division: [batches]}
        # shape is accepted too (no semester recorded).
        scope: dict[str, dict[str, list[str]]] = {}
        for div, batches in teaching.items():
            if isinstance(batches, dict):
                scope[str(div or "").strip()] = {
                    str(batch or "").strip(): [str(s).strip() for s in (semesters or []) if str(s).strip()]
                    for batch, semesters in batches.items()
                    if str(batch or "").strip()
                }
            elif isinstance(batches, (list, tuple)):
                scope[str(div or "").strip()] = {
                    str(batch or "").strip(): [] for batch in batches if str(batch or "").strip()
                }
        scope = {div: batches for div, batches in scope.items() if div and batches}
        if not scope:
            return view
        students = view.get("students")
        if students is None or students.empty:
            return view
        if "Division" not in students.columns or "Batch" not in students.columns:
            return view
        divisions = students["Division"].astype(str).str.strip()
        batches = students["Batch"].astype(str).str.strip()
        semesters = (
            students["Semester"].astype(str).str.strip()
            if "Semester" in students.columns
            else None
        )
        mask = pd.Series(False, index=students.index)
        for taught_div, taught_batches in scope.items():
            for taught_batch, taught_semesters in taught_batches.items():
                row_mask = divisions.eq(taught_div) & batches.eq(taught_batch)
                if taught_semesters and semesters is not None:
                    row_mask = row_mask & semesters.isin(taught_semesters)
                mask = mask | row_mask
        kept = students[mask].copy()
        records = view.get("records")

        def _record_kept(row) -> bool:
            division = str((row or {}).get("Division") or "").strip()
            batch = str((row or {}).get("Batch") or "").strip()
            taught = scope.get(division, {}).get(batch)
            if taught is None:
                return False
            if not taught:
                return True
            record_semester = str((row or {}).get("Semester") or "").strip()
            return not record_semester or record_semester in taught

        kept_records = [row for row in (records or []) if _record_kept(row)] if isinstance(records, list) else records
        state = dict(view.get("state") or {})
        state.update({"valid": len(kept), "invalid": 0, "errors": 0})
        state.setdefault("status", "complete")
        return {**view, "students": kept, "records": kept_records, "state": state}
    except Exception:
        return view


def filter_view_by_class(view: dict | None, division: str, batch: str) -> dict | None:
    """Restrict a fleet-shaped view to ONE (Division, Batch) class.

    Student-facing counterpart of :func:`filter_view_by_teaching`. Unlike the
    faculty scope this fails CLOSED: when the class cannot be resolved the
    caller gets an empty view, never the whole college. Division is compared
    canonically (``"1"`` == ``"Division 1"``) so every classmate is kept.

    Returns a NEW dict — fleet/analysis views are memoised and shared across
    roles, so the input is never mutated.
    """
    want_div = normalize_division(division)
    want_batch = str(batch or "").strip()
    empty_state = {**(view.get("state") or {}), "status": "complete",
                   "valid": 0, "invalid": 0, "errors": 0} if isinstance(view, dict) else {"status": "complete"}

    def _empty() -> dict:
        base = dict(view) if isinstance(view, dict) else {}
        students = base.get("students")
        base.update({
            "students": students.iloc[0:0].copy() if students is not None else None,
            "records": [],
            "state": dict(empty_state),
        })
        return base

    if not view or not want_div or not want_batch:
        return _empty()
    students = view.get("students")
    if students is None or students.empty or not {"Division", "Batch"}.issubset(students.columns):
        return _empty()
    try:
        divs = students["Division"].map(normalize_division)
        bats = students["Batch"].astype(str).str.strip()
        kept = students[divs.eq(want_div) & bats.eq(want_batch)].copy()
        records = view.get("records")
        kept_records = []
        if isinstance(records, list):
            for row in records:
                row = row or {}
                if (normalize_division(row.get("Division")) == want_div
                        and str(row.get("Batch") or "").strip() == want_batch):
                    kept_records.append(row)
        state = dict(view.get("state") or {})
        state.update({"valid": len(kept), "invalid": 0, "errors": 0, "status": "complete"})
        return {**view, "students": kept, "records": kept_records, "state": state}
    except Exception:
        return _empty()


def export_query_str(roster_id="", q="", division="All", batch="All", year="All", semester="All", status="", pairs="All") -> str:
    items: list[tuple[str, str]] = []
    if roster_id:
        items.append(("roster", roster_id))
    items.append(("format", "csv"))
    _pq = _pairs_query_value(pairs)
    if _pq not in (None, "", "All", "all"):
        items.append(("pair", _pq))
    for key, value in (("q", q), ("division", division), ("batch", batch), ("year", year), ("semester", semester), ("status", status)):
        if _pq not in (None, "", "All", "all") and key in ("division", "batch"):
            continue
        if key in ("division", "batch", "semester", "year"):
            qv = _filter_query_value(value) if key in ("division", "batch") else (str(value or "").strip())
            if qv not in (None, "", "All", "all"):
                items.append((key, qv))
        elif value not in (None, "", "All"):
            items.append((key, str(value)))
    from urllib.parse import urlencode

    return urlencode(items)


def _repo_commit_window(repos: pd.DataFrame, column: str) -> int | None:
    """Sum per-repo author commits for one window (``Commits_30d`` etc.).

    Returns None when no repo row carries a value, so callers can fall back to
    older signals instead of reporting a misleading zero.
    """
    if repos is None or repos.empty or column not in repos.columns:
        return None
    seen = False
    total = 0
    for value in repos[column]:
        count = _clean_repo_commits(value)
        if count is None:
            continue
        seen = True
        total += max(count, 0)
    return total if seen else None


def _recent_activity(
    student_repos: pd.DataFrame,
    team_active_dates: set | None = None,
    team_commits_30d: int = 0,
    owned_active_dates: set | None = None,
    owned_commits_30d: int | None = None,
) -> tuple[int, int]:
    """Derive 30-day activity from owned + team activity (no extra API calls).

    Owned activity comes from exact per-repo author commits when available
    (``owned_commits_30d``, summed from the repo rows), then per-day commit
    days (``Owned_Active_Dates``, harvested at sync time) with repo update
    timestamps as the last-resort fallback for snapshots predating the
    collection; team activity comes from the events-derived
    ``Team_Active_Dates`` + ``Team_Commits_30d`` so members pushing daily to a
    leader-owned repo finally count. Returns (combined contributions in last
    30 days, combined streak). Day boundaries follow IST.
    """
    ist_offset = pd.Timedelta(hours=5, minutes=30)
    today = (pd.Timestamp.now(tz="UTC") + ist_offset).normalize()
    owned_contrib = None
    if owned_commits_30d is not None:
        try:
            owned_contrib = max(int(float(owned_commits_30d)), 0)
        except (TypeError, ValueError):
            owned_contrib = None
    active_days: set = set()
    if owned_contrib is None and student_repos is not None and not student_repos.empty and "Updated" in student_repos.columns:
        updated = pd.to_datetime(student_repos["Updated"], errors="coerce", utc=True, format="mixed").dropna()
        if not updated.empty:
            updated_ist = (updated + ist_offset).dt.normalize()
            days_ago = (today - updated_ist).dt.days
            owned_contrib = int(((days_ago >= 0) & (days_ago <= 30)).sum())
            # Repo "Updated" timestamps are NOT reliable streak signals: they
            # reflect repo metadata changes (stars, pushes, etc.) and create
            # phantom streaks for inactive users. They only feed the 30-day
            # contribution count above. Streaks walk commit days instead.
    if owned_contrib is None:
        owned_contrib = 0
    # Merge per-day commit days (already YYYY-MM-DD dates, treat as IST days).
    # One repo contributes a single Updated date, so without these a student
    # pushing daily to the same repos can never streak past their repo count.
    if owned_active_dates:
        active_days |= _as_date_set(owned_active_dates)
    # Merge team active days (already YYYY-MM-DD dates, treat as IST days).
    try:
        team_commits_30d = int(float(team_commits_30d or 0))
    except (TypeError, ValueError):
        team_commits_30d = 0
    if team_active_dates:
        active_days |= _as_date_set(team_active_dates)
    contributions = int(owned_contrib + max(team_commits_30d, 0))
    if not active_days:
        return contributions, 0
    try:
        latest = max(active_days)
    except Exception:
        return contributions, 0
    if (today.date() - latest).days > 1:
        return contributions, 0
    streak, cursor = 0, latest
    while cursor in active_days:
        streak += 1
        cursor -= timedelta(days=1)
    return contributions, streak


def students_payload_profile(row, repos: pd.DataFrame, team_repos: pd.DataFrame | None = None) -> dict:
    username = row.get("GitHub_Username", "")
    try:
        owned = repos[repos["Username"] == username].copy() if repos is not None and not repos.empty else pd.DataFrame()
    except Exception:
        owned = pd.DataFrame()
    # Contributed team repos render inside the same Repositories list.
    team_rows = _team_repos_as_owned_rows(team_repos, username) if team_repos is not None else pd.DataFrame()
    if not owned.empty or not team_rows.empty:
        student_repos = pd.concat([owned, team_rows], ignore_index=True).sort_values("Updated", ascending=False)
    else:
        student_repos = owned
    if not student_repos.empty and "Language" in student_repos.columns:
        # Display "Unknown", never "nan", for repos without a detected language.
        student_repos["Language"] = student_repos["Language"].fillna("Unknown")
    if "Repository_URL" in student_repos.columns:
        # Normalized so the template can key hidden repos by URL-or-name.
        student_repos["Repository_URL"] = student_repos["Repository_URL"].fillna("")
    if "Commits" in student_repos.columns:
        # Exact per-repo author commits; None on runs predating commit history
        # (and never NaN, so the template can test `is not none`).
        student_repos["Commits"] = pd.Series(
            [_clean_repo_commits(v) for v in student_repos["Commits"]],
            dtype=object,
            index=student_repos.index,
        )
    lang_counts = (
        student_repos["Language"].value_counts()
        if not student_repos.empty and "Language" in student_repos.columns
        else pd.Series(dtype=int)
    )
    # "Unknown"/"Misc" are never shown — drop them before ranking so the
    # unclassified bucket cannot occupy a slot or skew the scale. Every
    # remaining language is shown (no cap).
    if not lang_counts.empty:
        lang_counts = lang_counts[~lang_counts.index.isin(["Unknown", "Misc"])]
    top_languages = []
    if not lang_counts.empty and int(lang_counts.max()) > 0:
        peak = int(lang_counts.max())
        for language, count in lang_counts.items():
            raw = int(count) / peak * 100
            # Ceil to a multiple of 5 so small bars keep a visible minimum
            # width instead of being cut off to a sliver.
            pct = min(100, int(-(-raw // 5) * 5))
            top_languages.append(
                {
                    "language": str(language),
                    "count": int(count),
                    "pct": pct,
                }
            )
    team_dates = _team_active_dates_set(row)
    team_commits_30d = _team_int(row, "Team_Commits_30d")
    owned_dates = _owned_active_dates_set(row)
    # Exact per-repo author commits are always available (carried forward at
    # sync time), even when the student-level Owned_Commits* columns are
    # missing on lightweight/new-account snapshots. Prefer them over repo
    # "Updated" timestamps: one Updated date per repo is not a contribution.
    owned_commit_windows = {
        "30d": _repo_commit_window(owned, "Commits_30d"),
        "90d": _repo_commit_window(owned, "Commits_90d"),
        "all": _repo_commit_window(owned, "Commits"),
    }
    # Last-resort fallback for snapshots that predate per-repo commit history.
    update_windows = {"30d": 0, "90d": 0, "all": 0}
    if owned is not None and not owned.empty and "Updated" in owned.columns:
        updated = pd.to_datetime(owned["Updated"], errors="coerce", utc=True, format="mixed").dropna()
        if not updated.empty:
            now = pd.Timestamp.now(tz="UTC")
            days_ago = (now - updated).dt.days
            update_windows["30d"] = int((days_ago <= 30).sum())
            update_windows["90d"] = int((days_ago <= 90).sum())
            update_windows["all"] = int(len(updated))
    # Exact commit totals per window for the activity tabs. Each window picks
    # the best available source independently: student-level sync totals,
    # then per-repo author commits, then repo-update counts. Missing team
    # counters mean "no team activity" (older snapshots/lightweight syncs).
    window_pairs = (
        ("30d", "Owned_Commits_30d", "Team_Commits_30d"),
        ("90d", "Owned_Commits_90d", "Team_Commits_90d"),
        ("all", "Owned_Commits", "Team_Commits"),
    )
    owned_window_values = {}
    for key, owned_col, _team_col in window_pairs:
        owned_v = _opt_int(row, owned_col)
        if owned_v is None:
            owned_v = owned_commit_windows[key]
        if owned_v is None:
            owned_v = update_windows[key]
        owned_window_values[key] = max(int(owned_v), 0)
    # Activity counts owned repos only + team commits (team repos already
    # counted via commits, so pass owned to avoid double-counting team rows
    # as both a repo-update and commits). owned_window_values already resolved
    # the 30d count to exact commits or the repo-updated fallback; the streak
    # merges owned commit days + team dates.
    contributions_30d, activity_streak = _recent_activity(
        owned,
        team_dates,
        team_commits_30d,
        owned_dates,
        owned_window_values["30d"],
    )
    activity_windows = {
        key: owned_window_values[key] + max(int(_opt_int(row, team_col) or 0), 0)
        for key, _owned_col, team_col in window_pairs
    }
    # Windows are nested periods, so a short window can never exceed a longer
    # one. Mixed old/new snapshot columns (or a partial carry-forward) could
    # otherwise render an "impossible" 30D > 90D > All sequence.
    activity_windows["90d"] = max(activity_windows["90d"], activity_windows["30d"])
    activity_windows["all"] = max(activity_windows["all"], activity_windows["90d"])
    linkedin_user = row.get("LinkedIn_Username", "")
    hackerrank_user = row.get("HackerRank_Username", "")
    return {
        "student_id": str(row.get(STUDENT_ID_COL, "")),
        "email": str(row.get(ROSTER_EMAIL_COL) or row.get("Roster_Email") or row.get("Email") or "").strip(),
        "name": row.get("Student Name", ""),
        "division": row.get("Division", ""),
        "batch": row.get("Batch", ""),
        "semester": row.get("Semester", ""),
        "username": username,
        "avatar": row.get("Avatar_URL", ""),
        "profile_url": row.get("Profile_URL", "") or github_profile_url(username),
        "linkedin_username": linkedin_user if pd.notna(linkedin_user) else "",
        "linkedin_display": linkedin_display_name(linkedin_user),
        "linkedin_url": row.get("LinkedIn_URL", "") or linkedin_profile_url(linkedin_user),
        "hackerrank_username": hackerrank_user if pd.notna(hackerrank_user) else "",
        "hackerrank_url": row.get("HackerRank_URL", "") or hackerrank_profile_url(hackerrank_user),
        "followers": _num(row.get("Followers", 0)),
        "following": _num(row.get("Following", 0)),
        "repositories": _combined_repos(row),
        "active_repos": _combined_active(row),
        "primary_language": row.get("Primary_Language", "Unknown"),
        "repos": student_repos,
        "top_languages": top_languages,
        "contributions_30d": contributions_30d,
        "activity_windows": activity_windows,
        "activity_streak": activity_streak,
        "team_commits": _team_int(row, "Team_Commits"),
        "contributed_repos": str(row.get("Contributed_Repos") or "") if not (isinstance(row.get("Contributed_Repos"), float) and pd.isna(row.get("Contributed_Repos"))) else "",
    }


def apply_profile_privacy(p: dict, prefs: dict | None) -> dict:
    """Blank the fields a student hid from OTHER students.

    ``prefs`` is {hide_prn, hide_github, hide_linkedin, hide_hackerrank}
    (0/1). Callers only pass prefs when the viewer is a student looking at
    someone else's profile — faculty/admins and the owner bypass. The
    ``student_id`` key is kept so profile links keep working; templates show
    "PRN Hidden" via the ``prn_hidden`` flag and the per-tab hidden messages
    via ``github_hidden`` / ``hackerrank_hidden``. Blanked handles also
    collapse the matching icon buttons via existing guards.
    """
    if not p or not prefs or not isinstance(prefs, dict):
        return p
    try:
        if int(prefs.get("hide_github") or 0):
            p["username"] = ""
            p["profile_url"] = ""
            p["github_hidden"] = True
        if int(prefs.get("hide_linkedin") or 0):
            p["linkedin_username"] = ""
            p["linkedin_url"] = ""
            p["linkedin_display"] = ""
        if int(prefs.get("hide_hackerrank") or 0):
            p["hackerrank_username"] = ""
            p["hackerrank_url"] = ""
            p["hackerrank_hidden"] = True
        if int(prefs.get("hide_prn") or 0):
            p["prn_hidden"] = True
    except Exception:
        pass
    return p


def _num(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _opt_int(row, column):
    """int value, or None when the column is missing/blank.

    Distinguishes "no data collected" (pre-commit-history runs) from a real
    zero so the UI can fall back instead of showing misleading zeros.
    """
    try:
        value = row.get(column, None)
    except Exception:
        return None
    try:
        if value is None or pd.isna(value):
            return None
        if isinstance(value, str) and not value.strip():
            return None
    except Exception:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _clean_repo_commits(value):
    """Per-repo author commits as int-or-None (never NaN) for the template."""
    try:
        if value is None or pd.isna(value):
            return None
    except Exception:
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


ROSTER_EMAIL_COL = "Email address"


def normalize_email(value) -> str:
    """Lowercase + strip an email for roster matching; '' for junk/NaN."""
    if value is None:
        return ""
    try:
        import math

        if isinstance(value, float) and math.isnan(value):
            return ""
    except (TypeError, ValueError):
        return ""
    text = str(value).strip().lower()
    return text if "@" in text else ""


def find_own_student_row(students: pd.DataFrame, email: str):
    """Return the roster row (as a dict) whose Email address matches the
    signed-in user, or None when there is no roster, no email column, or no
    match. Powers the sidebar avatar link (/me) and own-profile popup."""
    if students is None or email is None:
        return None
    needle = normalize_email(email)
    raw_ident = str(email).strip().lower()
    cols = getattr(students, "columns", [])

    # 1. Direct match on ROSTER_EMAIL_COL ("Email address")
    if needle and ROSTER_EMAIL_COL in cols:
        try:
            matches = students[students[ROSTER_EMAIL_COL].apply(normalize_email) == needle]
            if not matches.empty:
                return matches.iloc[0].to_dict()
        except (KeyError, TypeError, ValueError):
            pass

    # 2. Match on Roster_Email column if present
    if needle and "Roster_Email" in cols:
        try:
            matches = students[students["Roster_Email"].apply(normalize_email) == needle]
            if not matches.empty:
                return matches.iloc[0].to_dict()
        except (KeyError, TypeError, ValueError):
            pass

    # 3. Match by Student_ID (PRN digits from email, e.g. 1272261921 from 1272261921.s@mitwpu.edu.in)
    digits = "".join(ch for ch in raw_ident.split("@")[0] if ch.isdigit())
    if len(digits) >= 8 and STUDENT_ID_COL in cols:
        try:
            matches = students[students[STUDENT_ID_COL].astype(str).str.strip() == digits]
            if not matches.empty:
                return matches.iloc[0].to_dict()
        except (KeyError, TypeError, ValueError):
            pass

    # 4. Direct match on Student_ID if email itself is a PRN
    if raw_ident and STUDENT_ID_COL in cols:
        try:
            matches = students[students[STUDENT_ID_COL].astype(str).str.strip().str.lower() == raw_ident]
            if not matches.empty:
                return matches.iloc[0].to_dict()
        except (KeyError, TypeError, ValueError):
            pass

    # 5. Match by GitHub Username if raw_ident matches
    if raw_ident and "GitHub_Username" in cols:
        try:
            matches = students[students["GitHub_Username"].astype(str).str.strip().str.lower() == raw_ident]
            if not matches.empty:
                return matches.iloc[0].to_dict()
        except (KeyError, TypeError, ValueError):
            pass

    return None


def own_profile_payload(view: dict, email: str) -> dict | None:
    """Build the same profile dict the Students modal shows
    (students_payload_profile) for the signed-in user's own roster row."""
    if not view or not email:
        return None
    students = view.get("students")
    row = find_own_student_row(students, email)
    if row is None:
        return None
    repos = view.get("repos")
    if repos is None:
        repos = pd.DataFrame(columns=["Username", "Language", "Updated"])
    team_repos = view.get("team_repos")
    try:
        return students_payload_profile(row, repos, team_repos)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def mask_export_df(df, privacy: dict | None, own_sid: str | None = None) -> object:
    """Blank privacy-hidden fields in a student export frame for student viewers.

    ``df`` uses the renamed export columns ("Student ID", "GitHub Username",
    ...). Hidden PRNs become "Hidden"; hidden handles + URLs become "".
    The viewer's own row (``own_sid``) is never masked. Returns ``df``.
    """
    if df is None or getattr(df, "empty", False) or not isinstance(privacy, dict) or not privacy:
        return df
    try:
        own = str(own_sid) if own_sid is not None else None
        for idx in df.index:
            try:
                sid = str(df.at[idx, "Student ID"]) if "Student ID" in df.columns else ""
            except Exception:
                continue
            if not sid or sid == own:
                continue
            prefs = privacy.get(sid)
            if not isinstance(prefs, dict):
                continue
            try:
                if int(prefs.get("hide_prn") or 0) and "Student ID" in df.columns:
                    df.at[idx, "Student ID"] = "Hidden"
                if int(prefs.get("hide_github") or 0):
                    for col in ("GitHub Username", "GitHub URL"):
                        if col in df.columns:
                            df.at[idx, col] = ""
                if int(prefs.get("hide_linkedin") or 0):
                    for col in ("LinkedIn Username", "LinkedIn URL"):
                        if col in df.columns:
                            df.at[idx, col] = ""
                if int(prefs.get("hide_hackerrank") or 0):
                    for col in ("HackerRank Username", "HackerRank URL"):
                        if col in df.columns:
                            df.at[idx, col] = ""
            except Exception:
                continue
    except Exception:
        pass
    return df


def student_export_df(students_payload: dict, with_avatar: bool = False) -> pd.DataFrame:
    cols = students_payload["export_cols"]
    df = students_payload["filtered"][cols].rename(
        columns={
            STUDENT_ID_COL: "Student ID",
            "Student Name": "Student Name",
            "Division": "Division",
            "Batch": "Batch",
            "Semester": "Semester",
            "GitHub_Username": "GitHub Username",
            "LinkedIn_Username": "LinkedIn Username",
            "HackerRank_Username": "HackerRank Username",
            "Avatar_URL": "Avatar URL",
            "Profile_URL": "GitHub URL",
            "LinkedIn_URL": "LinkedIn URL",
            "HackerRank_URL": "HackerRank URL",
        }
    )
    return df


def _clean_export_value(value):
    """Normalize pandas/numpy/datetime scalars for JSON, CSV, and XLSX exports."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, dict):
        return {str(k): _clean_export_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean_export_value(v) for v in value]
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        try:
            return _clean_export_value(value.item())
        except Exception:
            pass
    if isinstance(value, (datetime, date)):
        try:
            if pd.isna(value):
                return None
        except Exception:
            pass
        return value.isoformat()
    try:
        if pd.isna(value):
            return None
    except Exception:
        pass
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else float(value)
    return str(value)


def _export_str(value, default: str = "") -> str:
    cleaned = _clean_export_value(value)
    if cleaned is None:
        return default
    return str(cleaned).strip()


def _export_int(value, default: int = 0) -> int:
    cleaned = _clean_export_value(value)
    if cleaned is None or cleaned == "":
        return default
    try:
        return int(float(cleaned))
    except (TypeError, ValueError):
        return default


def _filter_user_repo_records(
    df: pd.DataFrame | None,
    username: str,
    columns: list[str],
    sort_col: str = "",
) -> list[dict]:
    """Extract only records belonging to ``username`` (case-insensitive)."""
    handle = (username or "").strip().lower()
    if not handle or df is None or getattr(df, "empty", True) or "Username" not in df.columns:
        return []
    try:
        mask = df["Username"].fillna("").astype(str).str.strip().str.lower() == handle
        sub = df[mask].copy()
    except Exception:
        return []
    if sub.empty:
        return []
    if sort_col and sort_col in sub.columns:
        try:
            sub = sub.sort_values(sort_col, ascending=False, kind="mergesort")
        except Exception:
            pass
    records: list[dict] = []
    for _, row in sub.iterrows():
        rec = {}
        for col in columns:
            if col == "Username":
                continue
            if col in sub.columns:
                rec[col] = _clean_export_value(row.get(col))
        records.append(rec)
    return records


def student_personal_export_data(
    profile: dict,
    user_row: dict | None = None,
    own_row: dict | None = None,
    repos_df: pd.DataFrame | None = None,
    team_repos_df: pd.DataFrame | None = None,
    snapshot: dict | None = None,
    privacy_prefs: dict | None = None,
    hr_snapshot: dict | None = None,
    certificates: list[dict] | None = None,
    autocad_submissions: list[dict] | None = None,
    support_tickets: list[dict] | None = None,
    exported_at: str | None = None,
) -> dict:
    """Build a student's complete, self-scoped personal data export dict.

    Only non-sensitive student fields are included (never password hashes,
    OAuth subject IDs, or binary attachments), and peer-privacy masking is
    never applied because the student is exporting their own data.
    """
    prof = profile or {}
    user = user_row or {}
    row = own_row or {}
    snap = snapshot or {}
    prefs = privacy_prefs or {}

    gh_username = _export_str(
        prof.get("username") or row.get("GitHub_Username") or user.get("github_username") or user.get("linked_github_username")
    )
    li_username = _export_str(
        prof.get("linkedin_username") or row.get("LinkedIn_Username") or user.get("linkedin_username")
    )
    hr_username = _export_str(
        prof.get("hackerrank_username") or row.get("HackerRank_Username") or user.get("hackerrank_username")
    )
    student_id = _export_str(prof.get("student_id") or row.get(STUDENT_ID_COL) or user.get("prn"))
    email = _export_str(user.get("email") or prof.get("email") or row.get(ROSTER_EMAIL_COL) or row.get("Roster_Email")).lower()
    name = _export_str(prof.get("name") or row.get("Student Name") or user.get("name"))

    owned_repos = _filter_user_repo_records(repos_df, gh_username, REPO_DISPLAY_COLS, sort_col="Updated")
    if not owned_repos and isinstance(prof.get("repos"), pd.DataFrame) and not prof["repos"].empty:
        # Fallback for callers passing only a profile dict without a backing view.
        fallback_df = prof["repos"]
        if "Quality_Band" in fallback_df.columns:
            fallback_df = fallback_df[fallback_df["Quality_Band"].fillna("").astype(str) != "Contributed"]
        owned_repos = _filter_user_repo_records(fallback_df, gh_username, REPO_DISPLAY_COLS, sort_col="Updated")

    team_repos = _filter_user_repo_records(team_repos_df, gh_username, TEAM_REPOS_COLS, sort_col="Last_Active_At")

    hr_data = None
    if hr_snapshot or hr_username:
        hr_snap = hr_snapshot if isinstance(hr_snapshot, dict) else {}
        hr_data = {
            "username": _export_str(hr_snap.get("username") or hr_username),
            "display_name": _export_str(hr_snap.get("display_name")),
            "practice_score": _export_int(hr_snap.get("practice_score")) if "practice_score" in hr_snap else None,
            "total_solved": _export_int(hr_snap.get("total_solved")) if "total_solved" in hr_snap else None,
            "badges": _export_int(hr_snap.get("badges")) if "badges" in hr_snap else None,
            "synced_at": _export_str(hr_snap.get("synced_at")),
            "profile_url": _export_str(prof.get("hackerrank_url")) or (hackerrank_profile_url(hr_username) if hr_username else ""),
        }

    cert_records = [
        {
            "id": _clean_export_value(c.get("id")),
            "title": _export_str(c.get("title")),
            "issuer": _export_str(c.get("issuer")),
            "issue_date": _export_str(c.get("issue_date")),
            "skills": _export_str(c.get("skills")),
            "status": _export_str(c.get("status")),
            "admin_notes": _export_str(c.get("admin_notes")),
            "verified_by": _export_str(c.get("verified_by")),
            "verified_at": _export_str(c.get("verified_at")),
            "attachment_name": _export_str(c.get("attachment_name")),
            "created_at": _export_str(c.get("created_at")),
            "updated_at": _export_str(c.get("updated_at")),
        }
        for c in (certificates or [])
        if isinstance(c, dict)
    ]

    autocad_records = [
        {
            "id": _clean_export_value(s.get("id")),
            "filename": _export_str(s.get("filename")),
            "file_size": _export_int(s.get("file_size")),
            "created_at": _export_str(s.get("created_at")),
            "remark": _export_str(s.get("remark")),
            "remark_updated_at": _export_str(s.get("remark_updated_at")),
            "remark_updated_by": _export_str(s.get("remark_updated_by")),
        }
        for s in (autocad_submissions or [])
        if isinstance(s, dict)
    ]

    ticket_records = [
        {
            "id": _clean_export_value(t.get("id")),
            "subject": _export_str(t.get("subject")),
            "category": _export_str(t.get("category")),
            "status": _export_str(t.get("status")),
            "message": _export_str(t.get("message")),
            "admin_reply": _export_str(t.get("admin_reply")),
            "followup_question": _export_str(t.get("followup_question")),
            "student_reply": _export_str(t.get("student_reply")),
            "attachment_name": _export_str(t.get("attachment_name")),
            "student_attachment_name": _export_str(t.get("student_attachment_name")),
            "reply_attachment_name": _export_str(t.get("reply_attachment_name")),
            "created_at": _export_str(t.get("created_at")),
            "updated_at": _export_str(t.get("updated_at")),
        }
        for t in (support_tickets or [])
        if isinstance(t, dict)
    ]

    act_win = prof.get("activity_windows") or {}
    return {
        "exported_at": exported_at or datetime.now(IST).isoformat(timespec="seconds"),
        "profile": {
            "student_id": student_id,
            "name": name,
            "email": email,
            "role": "student",
            "degree_branch": _export_str(user.get("degree_branch") or row.get("degree_branch")),
            "specialisation": _export_str(user.get("specialisation") or row.get("specialisation")),
            "division": _export_str(prof.get("division") or user.get("division")),
            "main_batch": _export_str(user.get("main_batch") or row.get("main_batch")),
            "batch": _export_str(prof.get("batch") or user.get("practical_batch")),
            "semester": _export_str(prof.get("semester") or user.get("semester")),
            "academic_year": _export_str(row.get("Academic_Year")),
            "onboarding_status": _export_str(user.get("onboarding_status")),
            "onboarding_submitted_at": _export_str(user.get("onboarding_submitted_at")),
            "account_created_at": _export_str(user.get("created_at")),
            "auth_source": _export_str(user.get("auth_source")),
            "avatar_url": _export_str(prof.get("avatar")),
            "profile_picture_source": _export_str(user.get("profile_source")) or "github",
            "github_username": gh_username,
            "github_url": _export_str(prof.get("profile_url")) or (github_profile_url(gh_username) if gh_username else ""),
            "github_verified_at": _export_str(user.get("github_verified_at")),
            "linkedin_username": li_username,
            "linkedin_url": _export_str(prof.get("linkedin_url")) or (linkedin_profile_url(li_username) if li_username else ""),
            "linkedin_display_name": _export_str(user.get("linked_linkedin_name")),
            "hackerrank_username": hr_username,
            "hackerrank_url": _export_str(prof.get("hackerrank_url")) or (hackerrank_profile_url(hr_username) if hr_username else ""),
        },
        "privacy_preferences": {
            "hide_prn": bool(_export_int(prefs.get("hide_prn"))),
            "hide_github": bool(_export_int(prefs.get("hide_github"))),
            "hide_linkedin": bool(_export_int(prefs.get("hide_linkedin"))),
            "hide_hackerrank": bool(_export_int(prefs.get("hide_hackerrank"))),
        },
        "github_summary": {
            "snapshot_status": _export_str(snap.get("status")),
            "snapshot_synced_at": _export_str(snap.get("synced_at")),
            "total_repositories": _export_int(prof.get("repositories")),
            "public_repos": _export_int(row.get("Public_Repos")),
            "active_repositories": _export_int(prof.get("active_repos")),
            "primary_language": _export_str(prof.get("primary_language") or "Unknown"),
            "followers": _export_int(prof.get("followers")),
            "following": _export_int(prof.get("following")),
            "owned_commits": _export_int(row.get("Owned_Commits")),
            "owned_commits_30d": _export_int(row.get("Owned_Commits_30d")),
            "owned_commits_90d": _export_int(row.get("Owned_Commits_90d")),
            "team_commits": _export_int(prof.get("team_commits") or row.get("Team_Commits")),
            "team_commits_30d": _export_int(row.get("Team_Commits_30d")),
            "team_commits_90d": _export_int(row.get("Team_Commits_90d")),
            "contributions_30d": _export_int(prof.get("contributions_30d")),
            "activity_windows": {
                "30d": _export_int(act_win.get("30d")),
                "90d": _export_int(act_win.get("90d")),
                "all": _export_int(act_win.get("all")),
            },
            "activity_streak": _export_int(prof.get("activity_streak")),
            "pull_requests": _export_int(row.get("Pull_Requests")),
            "open_prs": _export_int(row.get("Open_PRs")),
            "closed_prs": _export_int(row.get("Closed_PRs")),
            "external_prs": _export_int(row.get("External_PRs")),
            "issues_opened": _export_int(row.get("Issues_Opened")),
            "open_issues": _export_int(row.get("Open_Issues")),
            "contributed_repos_count": _export_int(row.get("Contributed_Repos_Count")),
            "contributed_repos": _export_str(prof.get("contributed_repos")),
            "account_age_years": _clean_export_value(row.get("Account_Age_Years")),
            "top_languages": [
                {
                    "language": str(item.get("language") or ""),
                    "count": _export_int(item.get("count")),
                    "pct": _export_int(item.get("pct")),
                }
                for item in (prof.get("top_languages") or [])
                if isinstance(item, dict)
            ],
        },
        "repositories": owned_repos,
        "team_repositories": team_repos,
        "hackerrank": hr_data,
        "certificates": cert_records,
        "autocad_submissions": autocad_records,
        "support_tickets": ticket_records,
    }


def _profile_summary_rows(export_data: dict) -> list[tuple[str, str, str, str]]:
    """Shared (section, label, value, url) rows for Profile/Privacy/GitHub/HR."""
    prof = export_data.get("profile") or {}
    priv = export_data.get("privacy_preferences") or {}
    gh = export_data.get("github_summary") or {}
    act = gh.get("activity_windows") or {}
    hr = export_data.get("hackerrank")

    def _yn(val) -> str:
        return "Yes" if val else "No"

    rows: list[tuple[str, str, str, str]] = [
        ("Export", "Exported At", str(export_data.get("exported_at") or ""), ""),
        ("Profile", "Student ID (PRN)", str(prof.get("student_id") or ""), ""),
        ("Profile", "Student Name", str(prof.get("name") or ""), ""),
        ("Profile", "Email", str(prof.get("email") or ""), ""),
        ("Profile", "Degree / Branch", str(prof.get("degree_branch") or ""), ""),
        ("Profile", "Specialisation", str(prof.get("specialisation") or ""), ""),
        ("Profile", "Division", str(prof.get("division") or ""), ""),
        ("Profile", "Main Batch", str(prof.get("main_batch") or ""), ""),
        ("Profile", "Practical Batch", str(prof.get("batch") or ""), ""),
        ("Profile", "Semester", str(prof.get("semester") or ""), ""),
        ("Profile", "Academic Year", str(prof.get("academic_year") or ""), ""),
        ("Profile", "Onboarding Status", str(prof.get("onboarding_status") or ""), ""),
        ("Profile", "Onboarding Submitted At", str(prof.get("onboarding_submitted_at") or ""), ""),
        ("Profile", "Account Created At", str(prof.get("account_created_at") or ""), ""),
        ("Profile", "Auth Source", str(prof.get("auth_source") or ""), ""),
        ("Profile", "Profile Picture Source", str(prof.get("profile_picture_source") or ""), str(prof.get("avatar_url") or "")),
        ("Profile", "GitHub Username", str(prof.get("github_username") or ""), str(prof.get("github_url") or "")),
        ("Profile", "GitHub Verified At", str(prof.get("github_verified_at") or ""), ""),
        ("Profile", "LinkedIn Username", str(prof.get("linkedin_username") or ""), str(prof.get("linkedin_url") or "")),
        ("Profile", "LinkedIn Display Name", str(prof.get("linkedin_display_name") or ""), ""),
        ("Profile", "HackerRank Username", str(prof.get("hackerrank_username") or ""), str(prof.get("hackerrank_url") or "")),
        ("Privacy Preferences", "Hide PRN", _yn(priv.get("hide_prn")), ""),
        ("Privacy Preferences", "Hide GitHub Profile", _yn(priv.get("hide_github")), ""),
        ("Privacy Preferences", "Hide LinkedIn Profile", _yn(priv.get("hide_linkedin")), ""),
        ("Privacy Preferences", "Hide HackerRank Profile", _yn(priv.get("hide_hackerrank")), ""),
        ("GitHub Summary", "Snapshot Status", str(gh.get("snapshot_status") or ""), ""),
        ("GitHub Summary", "Snapshot Synced At", str(gh.get("snapshot_synced_at") or ""), ""),
        ("GitHub Summary", "Total Repositories", str(gh.get("total_repositories", 0)), ""),
        ("GitHub Summary", "Public Repositories", str(gh.get("public_repos", 0)), ""),
        ("GitHub Summary", "Active Repositories", str(gh.get("active_repositories", 0)), ""),
        ("GitHub Summary", "Primary Language", str(gh.get("primary_language") or "Unknown"), ""),
        ("GitHub Summary", "Followers", str(gh.get("followers", 0)), ""),
        ("GitHub Summary", "Following", str(gh.get("following", 0)), ""),
        ("GitHub Summary", "Owned Commits", str(gh.get("owned_commits", 0)), ""),
        ("GitHub Summary", "Owned Commits (30d)", str(gh.get("owned_commits_30d", 0)), ""),
        ("GitHub Summary", "Owned Commits (90d)", str(gh.get("owned_commits_90d", 0)), ""),
        ("GitHub Summary", "Team Commits", str(gh.get("team_commits", 0)), ""),
        ("GitHub Summary", "Team Commits (30d)", str(gh.get("team_commits_30d", 0)), ""),
        ("GitHub Summary", "Team Commits (90d)", str(gh.get("team_commits_90d", 0)), ""),
        ("GitHub Summary", "Contributions (30d)", str(act.get("30d", gh.get("contributions_30d", 0))), ""),
        ("GitHub Summary", "Contributions (90d)", str(act.get("90d", 0)), ""),
        ("GitHub Summary", "Contributions (All)", str(act.get("all", 0)), ""),
        ("GitHub Summary", "Activity Streak (Days)", str(gh.get("activity_streak", 0)), ""),
        ("GitHub Summary", "Pull Requests", str(gh.get("pull_requests", 0)), ""),
        ("GitHub Summary", "Open PRs", str(gh.get("open_prs", 0)), ""),
        ("GitHub Summary", "Closed PRs", str(gh.get("closed_prs", 0)), ""),
        ("GitHub Summary", "External PRs", str(gh.get("external_prs", 0)), ""),
        ("GitHub Summary", "Issues Opened", str(gh.get("issues_opened", 0)), ""),
        ("GitHub Summary", "Open Issues", str(gh.get("open_issues", 0)), ""),
        ("GitHub Summary", "Contributed Repos Count", str(gh.get("contributed_repos_count", 0)), ""),
        ("GitHub Summary", "Account Age (Years)", "" if gh.get("account_age_years") is None else str(gh.get("account_age_years")), ""),
    ]
    if hr:
        rows.extend([
            ("HackerRank", "Username", str(hr.get("username") or ""), str(hr.get("profile_url") or "")),
            ("HackerRank", "Display Name", str(hr.get("display_name") or ""), ""),
            ("HackerRank", "Practice Score", "" if hr.get("practice_score") is None else str(hr.get("practice_score")), ""),
            ("HackerRank", "Total Solved", "" if hr.get("total_solved") is None else str(hr.get("total_solved")), ""),
            ("HackerRank", "Badges", "" if hr.get("badges") is None else str(hr.get("badges")), ""),
            ("HackerRank", "Synced At", str(hr.get("synced_at") or ""), ""),
        ])
    return rows


def student_personal_export_csv_df(export_data: dict) -> pd.DataFrame:
    """Flatten ``student_personal_export_data`` into a tidy single-header DataFrame."""
    cols = ["Section", "Item", "Value", "Category", "Status", "Metrics", "Date", "URL", "Details"]
    records: list[dict] = []

    def _add(section="", item="", value="", category="", status="", metrics="", date_val="", url="", details=""):
        records.append({
            "Section": section,
            "Item": item,
            "Value": value,
            "Category": category,
            "Status": status,
            "Metrics": metrics,
            "Date": date_val,
            "URL": url,
            "Details": details,
        })

    for section, label, value, url in _profile_summary_rows(export_data):
        _add(section=section, item=label, value=value, url=url)

    for lang in (export_data.get("github_summary") or {}).get("top_languages") or []:
        _add(
            section="Top Language",
            item=str(lang.get("language") or ""),
            value=str(lang.get("count", 0)),
            metrics=f"{lang.get('pct', 0)}%",
        )

    for repo in export_data.get("repositories") or []:
        metrics_parts = []
        if repo.get("Stars") is not None:
            metrics_parts.append(f"Stars: {repo.get('Stars')}")
        if repo.get("Forks") is not None:
            metrics_parts.append(f"Forks: {repo.get('Forks')}")
        if repo.get("Commits") is not None:
            metrics_parts.append(f"Commits: {repo.get('Commits')}")
        if repo.get("Repository_Quality_Score") is not None:
            metrics_parts.append(f"Score: {repo.get('Repository_Quality_Score')}")
        detail_parts = []
        if repo.get("License"):
            detail_parts.append(f"License: {repo.get('License')}")
        if repo.get("Has_README") is not None:
            detail_parts.append(f"README: {'Yes' if repo.get('Has_README') else 'No'}")
        if repo.get("Is_Fork") is not None:
            detail_parts.append(f"Fork: {'Yes' if repo.get('Is_Fork') else 'No'}")
        status_parts = [s for s in (repo.get("Quality_Band"), repo.get("Maintenance_Status")) if s]
        _add(
            section="Repository",
            item=str(repo.get("Repository") or ""),
            value=str(repo.get("Description") or ""),
            category=str(repo.get("Language") or "Unknown"),
            status=" / ".join(str(s) for s in status_parts),
            metrics=", ".join(metrics_parts),
            date_val=str(repo.get("Updated") or ""),
            url=str(repo.get("Repository_URL") or ""),
            details="; ".join(detail_parts),
        )

    for trepo in export_data.get("team_repositories") or []:
        metrics_parts = []
        if trepo.get("Stars") is not None:
            metrics_parts.append(f"Stars: {trepo.get('Stars')}")
        if trepo.get("Forks") is not None:
            metrics_parts.append(f"Forks: {trepo.get('Forks')}")
        if trepo.get("Commits") is not None:
            metrics_parts.append(f"Commits: {trepo.get('Commits')}")
        if trepo.get("Total_Events") is not None:
            metrics_parts.append(f"Events: {trepo.get('Total_Events')}")
        _add(
            section="Team Repository",
            item=str(trepo.get("Team_Repo") or ""),
            value=str(trepo.get("Description") or ""),
            category=str(trepo.get("Language") or "Unknown"),
            status="Contributed",
            metrics=", ".join(metrics_parts),
            date_val=str(trepo.get("Last_Active_At") or ""),
            url=str(trepo.get("Team_Repo_URL") or ""),
        )

    for cert in export_data.get("certificates") or []:
        detail_parts = []
        if cert.get("admin_notes"):
            detail_parts.append(f"Notes: {cert.get('admin_notes')}")
        if cert.get("verified_by"):
            detail_parts.append(f"Verified by: {cert.get('verified_by')}")
        if cert.get("attachment_name"):
            detail_parts.append(f"Attachment: {cert.get('attachment_name')}")
        _add(
            section="Certificate",
            item=str(cert.get("title") or ""),
            value=str(cert.get("issuer") or ""),
            category=str(cert.get("skills") or ""),
            status=str(cert.get("status") or ""),
            date_val=str(cert.get("issue_date") or cert.get("created_at") or ""),
            details="; ".join(detail_parts),
        )

    for sub in export_data.get("autocad_submissions") or []:
        _add(
            section="AutoCAD Submission",
            item=str(sub.get("filename") or ""),
            value=f"{sub.get('file_size', 0)} bytes",
            date_val=str(sub.get("created_at") or ""),
            details=f"Remark: {sub.get('remark')}" if sub.get("remark") else "",
        )

    for ticket in export_data.get("support_tickets") or []:
        detail_parts = []
        if ticket.get("admin_reply"):
            detail_parts.append(f"Reply: {ticket.get('admin_reply')}")
        if ticket.get("followup_question"):
            detail_parts.append(f"Follow-up: {ticket.get('followup_question')}")
        if ticket.get("student_reply"):
            detail_parts.append(f"Student reply: {ticket.get('student_reply')}")
        _add(
            section="Support Ticket",
            item=str(ticket.get("subject") or ""),
            value=str(ticket.get("message") or ""),
            category=str(ticket.get("category") or ""),
            status=str(ticket.get("status") or ""),
            date_val=str(ticket.get("created_at") or ""),
            details="; ".join(detail_parts),
        )

    return pd.DataFrame(records, columns=cols)


def _records_df(records: list[dict], schema: list[tuple[str, str]]) -> pd.DataFrame:
    """Convert cleaned dict records into a DataFrame with friendly column headers."""
    headers = [label for _, label in schema]
    if not records:
        return pd.DataFrame(columns=headers)
    rows = [
        {label: ("" if rec.get(key) is None else rec.get(key)) for key, label in schema}
        for rec in records
    ]
    return pd.DataFrame(rows, columns=headers)


def student_personal_export_xlsx_bytes(export_data: dict) -> bytes:
    """Render ``student_personal_export_data`` as a multi-sheet XLSX workbook."""
    profile_rows = [
        {"Section": section, "Field": label, "Value": value, "URL": url}
        for section, label, value, url in _profile_summary_rows(export_data)
    ]
    for lang in (export_data.get("github_summary") or {}).get("top_languages") or []:
        profile_rows.append({
            "Section": "Top Languages",
            "Field": str(lang.get("language") or ""),
            "Value": f"{lang.get('count', 0)} repos ({lang.get('pct', 0)}%)",
            "URL": "",
        })
    profile_df = pd.DataFrame(profile_rows, columns=["Section", "Field", "Value", "URL"])

    repos_df = _records_df(
        export_data.get("repositories") or [],
        [
            ("Repository", "Repository"),
            ("Language", "Language"),
            ("Stars", "Stars"),
            ("Forks", "Forks"),
            ("Commits", "Commits"),
            ("Commits_30d", "Commits (30d)"),
            ("Commits_90d", "Commits (90d)"),
            ("Pull_Requests", "Pull Requests"),
            ("Issues", "Issues"),
            ("Contributors", "Contributors"),
            ("Repository_Quality_Score", "Quality Score"),
            ("Quality_Band", "Quality Band"),
            ("Maintenance_Status", "Maintenance Status"),
            ("Has_README", "Has README"),
            ("Topics_Count", "Topics Count"),
            ("Is_Fork", "Is Fork"),
            ("License", "License"),
            ("Created", "Created"),
            ("Updated", "Updated"),
            ("Repository_URL", "URL"),
            ("Description", "Description"),
        ],
    )
    team_repos_df = _records_df(
        export_data.get("team_repositories") or [],
        [
            ("Team_Repo", "Team Repository"),
            ("Language", "Language"),
            ("Stars", "Stars"),
            ("Forks", "Forks"),
            ("Commits", "Commits"),
            ("Push_Events", "Push Events"),
            ("PR_Events", "PR Events"),
            ("Total_Events", "Total Events"),
            ("Last_Active_At", "Last Active At"),
            ("Team_Repo_URL", "URL"),
            ("Description", "Description"),
        ],
    )
    certs_df = _records_df(
        export_data.get("certificates") or [],
        [
            ("id", "ID"),
            ("title", "Title"),
            ("issuer", "Issuer"),
            ("issue_date", "Issue Date"),
            ("skills", "Skills"),
            ("status", "Status"),
            ("admin_notes", "Admin Notes"),
            ("verified_by", "Verified By"),
            ("verified_at", "Verified At"),
            ("attachment_name", "Attachment"),
            ("created_at", "Created At"),
            ("updated_at", "Updated At"),
        ],
    )
    autocad_df = _records_df(
        export_data.get("autocad_submissions") or [],
        [
            ("id", "ID"),
            ("filename", "Filename"),
            ("file_size", "File Size (Bytes)"),
            ("created_at", "Submitted At"),
            ("remark", "Remark"),
            ("remark_updated_at", "Remark Updated At"),
            ("remark_updated_by", "Remark Updated By"),
        ],
    )
    tickets_df = _records_df(
        export_data.get("support_tickets") or [],
        [
            ("id", "ID"),
            ("subject", "Subject"),
            ("category", "Category"),
            ("status", "Status"),
            ("message", "Message"),
            ("admin_reply", "Admin Reply"),
            ("followup_question", "Follow-up Question"),
            ("student_reply", "Student Reply"),
            ("created_at", "Created At"),
            ("updated_at", "Updated At"),
        ],
    )

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        profile_df.to_excel(writer, sheet_name="Profile", index=False)
        repos_df.to_excel(writer, sheet_name="Repositories", index=False)
        team_repos_df.to_excel(writer, sheet_name="Team Repositories", index=False)
        certs_df.to_excel(writer, sheet_name="Certificates", index=False)
        autocad_df.to_excel(writer, sheet_name="AutoCAD Submissions", index=False)
        tickets_df.to_excel(writer, sheet_name="Support Tickets", index=False)
    return buffer.getvalue()


def student_personal_export_json(export_data: dict) -> str:
    """Serialize ``student_personal_export_data`` to strict RFC-8259 JSON."""
    return json.dumps(export_data, indent=2, ensure_ascii=False, allow_nan=False)


# ---------------------------------------------------------------------------
# Repositories (3.6d)
# ---------------------------------------------------------------------------

def _merge_student_fields(repos: pd.DataFrame, students) -> pd.DataFrame:
    """Attach each repo's owner avatar + name + Division/Batch/Semester.

    Repos are stored without student profile fields (REPO_COLS), so those are
    joined from the students frame on the GitHub username (case-insensitively).
    Missing owners stay blank so templates fall back to the initial-letter
    avatar. Returns the repos frame unchanged if the join data is unavailable.
    """
    frame = repos
    if frame.empty or students is None or students.empty:
        return frame
    wanted = [k for k in ("GitHub_Username", "Avatar_URL", "Student Name", "Division", "Batch", "Semester", "Student_ID") if k in students.columns]
    # Need at least the join key + one identity field; otherwise nothing to attach.
    if len(wanted) < 2 or "GitHub_Username" not in wanted:
        return frame
    try:
        st = students[wanted].copy()
    except (KeyError, TypeError, ValueError, AttributeError):
        return frame
    try:
        st["_owner_key"] = st["GitHub_Username"].astype(str).str.strip().str.lower()
        frame["_owner_key"] = frame["Username"].astype(str).str.strip().str.lower()
        merged = frame.merge(
            st.drop_duplicates("_owner_key"),
            on="_owner_key",
            how="left",
            suffixes=("", "_st"),
        ).drop(columns=["_owner_key", "GitHub_Username"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return frame
    for col in ("Avatar_URL", "Student Name", "Division", "Batch", "Semester"):
        if col in merged.columns and merged[col].notna().any():
            merged[col] = merged[col].where(merged[col].notna(), "").astype(str)
    return merged


_BAD_VALUES = ("nan", "none", "null", "undefined", "unknown")


def _repo_clean(value):
    """Normalize a cell so NaN/None/'nan' render as '' instead of raw junk."""
    if value is None:
        return ""
    try:
        if isinstance(value, float) and pd.isna(value):
            return ""
        s = str(value).strip()
    except (TypeError, ValueError):
        return ""
    if s.lower() in _BAD_VALUES:
        return ""
    return s


def _repo_number(value, cast):
    """Coerce a cell to int/float; returns None when not a valid number."""
    if value is None:
        return None
    try:
        if isinstance(value, float) and pd.isna(value):
            return None
        return cast(value)
    except (TypeError, ValueError):
        return None


def _dept_tokens(division, batch) -> tuple:
    """Extract div/batch tokens from free-form roster cells.

    Covers a packed Division cell ("3.1", "3 batch 1", "3B1") and the separate
    Division/Batch columns; falls back to the raw cleaned strings when nothing
    numeric is present so non-numeric labels ("A", "2026") still render.
    """
    d = _repo_clean(division)
    b = _repo_clean(batch)
    digits_d = re.findall(r"\d+", d)
    if len(digits_d) >= 2:
        return digits_d[0], digits_d[1]
    if digits_d:
        digits_b = re.findall(r"\d+", b)
        if digits_b:
            return digits_d[0], digits_b[0]
        return digits_d[0], ""
    return d, b


def _dept_label(tokens: tuple, separator: str) -> str:
    div, batch = tokens
    return f"div {div or '—'}{separator}batch {batch or '—'}"


#: Quality_Band (services.py) → short indicator label + colour tone used by
#: the small quality indicator on repository cards/rows. Contributed repos are
#: neutral: their score is a hard-coded 0 and must not read as "bad".
_REPO_BAND_TONES = {
    "exceptional / open source ready": ("Excellent", "green"),
    "strong signals": ("Strong", "green"),
    "developing": ("Developing", "amber"),
    "needs attention": ("Needs work", "red"),
    "contributed": ("Contributed", "muted"),
}


def _repo_band(row, score) -> tuple[str, str]:
    """(label, tone) for the small repo quality indicator.

    Prefers the stored ``Quality_Band``; falls back to the numeric score so
    older cached frames without a band still get a sensible indicator. Returns
    ("", "") when nothing usable is available.
    """
    band = _repo_clean(row.get("Quality_Band"))
    label, tone = _REPO_BAND_TONES.get(band.strip().lower(), ("", ""))
    if label:
        return label, tone
    if score is None:
        return "", ""
    if score >= 90:
        return "Excellent", "green"
    if score >= 70:
        return "Strong", "green"
    if score >= 40:
        return "Developing", "amber"
    if score > 0:
        return "Needs work", "red"
    return "", ""


def _repo_card(row) -> dict:
    """One repository, pre-normalized for the flat repository list. Cleaning
    rules match the previous card/table rendering exactly (NaN/None/'Unknown'
    hidden, missing stars shown as 0, missing quality score shown as '—').
    Ownership identity and the formatted div/batch labels ride along so the
    grid, the table and (optionally) future views share one data shape.
    """
    lang = _repo_clean(row.get("Language"))
    if lang.lower() == "unknown":
        lang = ""
    status = _repo_clean(row.get("Maintenance_Status"))
    if status.lower() in ("maintenance unknown",):
        status = ""
    stars = int(_repo_number(row.get("Stars"), int) or 0)
    forks = int(_repo_number(row.get("Forks"), int) or 0)
    is_fork = int(_repo_number(row.get("Is_Fork"), float) or 0) == 1
    score = _repo_number(row.get("Repository_Quality_Score"), float)
    tokens = _dept_tokens(row.get("Division"), row.get("Batch"))
    band_label, band_tone = _repo_band(row, score)
    return {
        "repository": _repo_clean(row.get("Repository")),
        "url": _repo_clean(row.get("Repository_URL")),
        "lang": lang,
        "stars": stars,
        "forks": forks,
        "is_fork": is_fork,
        "score": round(score, 1) if score is not None else None,
        "band": band_label,
        "band_tone": band_tone,
        "license": _repo_clean(row.get("License")),
        "status": status,
        "description": _repo_clean(row.get("Description")),
        "updated": _repo_clean(row.get("Updated"))[:10],
        "owner_name": _repo_clean(row.get("Student Name")),
        "owner_username": _repo_clean(row.get("Username")).lstrip("@"),
        "student_id": _repo_clean(row.get("Student_ID")),
        "avatar_url": _repo_clean(row.get("Avatar_URL")),
        "div": tokens[0],
        "batch": tokens[1],
        "semester": _repo_clean(row.get("Semester")),
        "dept_table": _dept_label(tokens, " / "),
        "dept_card": _dept_label(tokens, " "),
    }


def _repo_days_since_update(value) -> int | None:
    """Days between 'now' and the repo's last-update stamp; None when the
    date is missing or unparseable."""
    text = _repo_clean(str(value))
    if not text:
        return None
    try:
        ts = pd.to_datetime(text, utc=True, errors="coerce")
    except (TypeError, ValueError):
        return None
    if pd.isna(ts):
        return None
    try:
        return int((pd.Timestamp.now(tz="UTC") - ts).days)
    except TypeError:
        return None


def _repo_recency_bucket(value) -> str:
    """Professor-facing maintenance window for the Repositories quick chips:
    'active' → pushed within the last 30 days; 'quiet' → 31–180 days; 'stale'
    → untouched for over 180 days (or with no usable date)."""
    days = _repo_days_since_update(value)
    if days is None:
        return "stale"
    if days <= 30:
        return "active"
    if days <= 180:
        return "quiet"
    return "stale"


#: Recency quick-chip options: (key, label). Labels stay student/professor
#: friendly; the windows map to the buckets computed in _repo_recency_bucket.
REPO_RECENCY_OPTIONS = (
    ("all", "All"),
    ("active", "Active"),
    ("quiet", "Not updated 30d"),
    ("stale", "Archived"),
)


REPO_SORTS = [
    ("top", "Top Repositories (Default)"),
    ("recent", "Recently Active"),
    ("name", "Repo Name"),
    ("stars", "Most Stars"),
]


def _repo_sort(filtered: pd.DataFrame, mode: str) -> pd.DataFrame:
    """Sort a filtered repositories frame by the requested mode.

    top     → Repository_Quality_Score desc, then Stars desc (default)
    recent  → Updated desc (parseable dates newest first; broken values sink last)
    name    → Repository name, case-insensitive
    stars   → Stars desc
    Returns a fresh frame with a contiguous RangeIndex so template iteration
    order is deterministic.
    """
    if filtered.empty:
        return filtered
    frame = filtered.copy()
    if mode == "recent":
        def _ts(value):
            try:
                return pd.to_datetime(_repo_clean(value), utc=True, errors="coerce")
            except (TypeError, ValueError):
                return pd.NaT
        frame["_rg_ts"] = frame.get("Updated", pd.Series(index=frame.index, dtype=object)).apply(_ts)
        frame = frame.sort_values("_rg_ts", ascending=False, na_position="last", kind="mergesort")
    elif mode == "name":
        frame["_rg_name"] = frame["Repository"].astype(str).str.lower()
        frame = frame.sort_values("_rg_name", kind="mergesort")
    elif mode == "stars":
        frame["_rg_stars"] = frame["Stars"].apply(lambda v: int(_repo_number(v, int) or 0))
        frame = frame.sort_values("_rg_stars", ascending=False, kind="mergesort")
    else:  # top (default)
        frame["_rg_score"] = frame["Repository_Quality_Score"].apply(
            lambda v: float(_repo_number(v, float) or 0)
        )
        frame["_rg_stars"] = frame["Stars"].apply(lambda v: int(_repo_number(v, int) or 0))
        frame = frame.sort_values(["_rg_score", "_rg_stars"], ascending=False, kind="mergesort")
    drop = [c for c in ("_rg_ts", "_rg_stars", "_rg_score") if c in frame.columns]
    return frame.drop(columns=drop).reset_index(drop=True)


def _merged_repos_frame(view) -> pd.DataFrame:
    """Owned repos + contributed-into-team repos — exactly the frame the
    Repositories page renders and scores from. Contributed rows reuse the
    team-repo's last-active stamp and carry a hard-coded quality score of 0
    with the 'Contributed' band, mirroring the page's Score column. This is
    the single source of truth for "the same list" so the Overview's Average
    Quality Score card and the Repositories page are always identical.
    """
    repos = view["repos"].copy() if view.get("repos") is not None else pd.DataFrame()
    team_repos = view.get("team_repos")
    # Merge contributed repos into the same list so team members' work on a
    # leader-owned repo shows up alongside owned repos.
    if team_repos is not None and not team_repos.empty:
        mapped_rows = []
        for _, r in team_repos.iterrows():
            full = str(r.get("Team_Repo") or "").strip()
            if not full:
                continue
            last = str(r.get("Last_Active_At") or "")
            lang = r.get("Language", None)
            try:
                lang = "Unknown" if lang is None or (isinstance(lang, float) and pd.isna(lang)) or not str(lang).strip() else str(lang).strip()
            except Exception:
                lang = "Unknown"
            try:
                stars = int(float(r.get("Stars") or 0))
            except (TypeError, ValueError):
                stars = 0
            try:
                forks = int(float(r.get("Forks") or 0))
            except (TypeError, ValueError):
                forks = 0
            desc = r.get("Description", None)
            try:
                desc = f"Contributed to {full}" if desc is None or (isinstance(desc, float) and pd.isna(desc)) or not str(desc).strip() else str(desc)
            except Exception:
                desc = f"Contributed to {full}"
            mapped_rows.append(
                {
                    "Username": str(r.get("Username") or ""),
                    "Repository": full,
                    "Language": lang,
                    "Stars": stars,
                    "Forks": forks,
                    "Description": desc,
                    "License": None,
                    "Created": last,
                    "Updated": last,
                    "Repository_URL": str(r.get("Team_Repo_URL") or ""),
                    "Maintenance_Status": "Active",
                    "Repository_Quality_Score": 0,
                    "Quality_Band": "Contributed",
                }
            )
        if mapped_rows:
            mapped = pd.DataFrame(mapped_rows)
            repos = pd.concat([repos, mapped], ignore_index=True) if not repos.empty else mapped
    return repos


def repositories_payload(view, query="", language="All", rows=30, division="All", batch="All", semester="All", sort="top", recency="all", pairs="All") -> dict:
    repos = _merged_repos_frame(view)
    if not repos.empty:
        repos["Language"] = repos["Language"].fillna("Unknown")
    repos = _merge_student_fields(repos, view.get("students"))
    # Hide repos whose owner isn't in the current student scope — in My
    # Classes mode those render as "Unknown student" noise cards.
    if not repos.empty and "Student Name" in repos.columns:
        repos = repos[repos["Student Name"].fillna("").astype(str).str.strip() != ""].copy()
    # Text search spans GitHub handles, repo/language names AND the student
    # identity columns the merge attached — so professors can look a student
    # up by real name or PRN without opening their profile.
    filtered = filter_text(repos, query, ["Username", "Repository", "Language", "Student Name", "Student_ID"])
    filtered = apply_value_filter(filtered, "Language", language)
    _repo_pairs = _pairs_list(pairs)
    if _repo_pairs:
        filtered = apply_pair_filter(filtered, _repo_pairs)
    else:
        filtered = apply_value_filter(filtered, "Division", division)
        filtered = apply_value_filter(filtered, "Batch", batch)
    filtered = apply_value_filter(filtered, "Semester", semester)
    # Recency chips (E): counts reflect the current scope — every other filter
    # applied, but not this one — so each pill shows how many repos would fall
    # in that window right now.
    recency_key = recency if recency in {key for key, _ in REPO_RECENCY_OPTIONS[1:]} else "all"
    recency_counts = {"all": len(filtered)}
    if not filtered.empty and "Updated" in filtered.columns:
        buckets = filtered["Updated"].map(_repo_recency_bucket)
    else:
        buckets = pd.Series("stale", index=filtered.index)
    for key, _ in REPO_RECENCY_OPTIONS[1:]:
        recency_counts[key] = int((buckets == key).sum())
    if recency_key != "all":
        filtered = filtered[buckets == recency_key]
    if not filtered.empty:
        filtered = filtered.copy()
        filtered["Repository URL"] = filtered["Repository_URL"]
    ordered = _repo_sort(filtered, sort)
    repo_rows = [_repo_card(row) for _, row in ordered.iterrows()] if not ordered.empty else []
    total = len(repo_rows)
    # The rows dropdown is gone: first paint shows one batch and the browser
    # reveals further batches on scroll. `rows` survives only as an
    # initial-visible override (kept optional for deep links / robustness).
    try:
        requested = int(rows or 0)
    except (TypeError, ValueError):
        requested = 0
    initial_visible = max(STUDENT_BATCH_SIZE, min(requested, total)) if total else 0
    students = view.get("students")
    _opts = (
        lambda col: dist_options(
            students[col].dropna().astype(str).unique().tolist(),
            normalize_division if col == "Division" else None,
        )
        if students is not None and not students.empty and col in students.columns
        else ["All"]
    )
    return {
        "total": total,
        "showing": min(initial_visible, total),
        "initial_visible": initial_visible,
        "batch_size": STUDENT_BATCH_SIZE,
        "rows": repo_rows,
        # Server-side pagination (Lag Fix phase 2): only the first batch is
        # rendered into HTML; `rows` stays complete for exports and for
        # GET /repositories/rows to slice.
        "page_rows": repo_rows[:initial_visible],
        "sort": sort if sort in {s for s, _ in REPO_SORTS} else "top",
        "sorts": REPO_SORTS,
        "recency": recency_key,
        "recency_options": [(key, label, recency_counts.get(key, 0)) for key, label in REPO_RECENCY_OPTIONS],
        "languages": dist_options(repos["Language"].dropna().astype(str).unique().tolist()) if not repos.empty else ["All"],
        "divisions": _opts("Division"),
        "batches": _opts("Batch"),
        "semesters": _opts("Semester"),
        "selected_divisions": _division_filter_list(division),
        "selected_batches": _filter_list(batch),
        "selected_pairs": _pairs_list(pairs),
        "selected_semesters": _filter_list(semester),
        "division_groups": division_batch_groups(view.get("students")),
        "export_query": repositories_export_query(
            view.get("roster_id", ""), query, division, batch, semester, sort, recency_key, pairs=pairs
        ),
    }


def repositories_export_query(roster_id="", q="", division="All", batch="All", semester="All", sort="top", recency="all", pairs="All") -> str:
    """Filter-preserving query string for /repositories/export, mirroring the
    students page's export links (CSV/Excel toggled via format)."""
    items: list[tuple[str, str]] = []
    if roster_id:
        items.append(("roster", roster_id))
    items.append(("format", "csv"))
    _pq = _pairs_query_value(pairs)
    if _pq not in (None, "", "All", "all"):
        items.append(("pair", _pq))
    for key, value in (("q", q), ("division", division), ("batch", batch), ("semester", semester), ("sort", sort), ("recency", recency)):
        if _pq not in (None, "", "All", "all") and key in ("division", "batch"):
            continue
        if key in ("division", "batch"):
            qv = _filter_query_value(value)
            if qv not in (None, "", "All", "all"):
                items.append((key, qv))
        elif value not in (None, "", "All", "all"):
            items.append((key, str(value)))
    from urllib.parse import urlencode

    return urlencode(items)


def repository_export_df(payload: dict) -> pd.DataFrame:
    """The visible (filtered + sorted) repository list as a spreadsheet frame,
    with professor-friendly headers. Same rows/order the page shows."""
    columns = [
        "repository", "owner_name", "owner_username", "div", "batch", "semester",
        "lang", "stars", "forks", "score", "status", "updated", "url", "description",
    ]
    headers = {
        "repository": "Repository",
        "owner_name": "Owner Name",
        "owner_username": "Owner Username",
        "div": "Division",
        "batch": "Batch",
        "semester": "Semester",
        "lang": "Language",
        "stars": "Stars",
        "forks": "Forks",
        "score": "Score",
        "status": "Status",
        "updated": "Last Updated",
        "url": "URL",
        "description": "Description",
    }
    rows = payload.get("rows") or []
    df = pd.DataFrame([{c: row.get(c) for c in columns} for row in rows], columns=columns).rename(columns=headers)
    return df


def mask_repo_rows(rows, privacy: dict | None, own_sid: str | None = None):
    """Hide @handles on repository cards/rows/exports for student viewers.

    ``rows`` are the payload row dicts (each carries ``student_id`` +
    ``owner_username``). A student who hid GitHub keeps their repos listed
    (public data) but loses the @handle for other students; the owner's own
    rows (``own_sid``) are never masked. Returns ``rows``.
    """
    if not rows or not isinstance(privacy, dict) or not privacy:
        return rows
    try:
        own = str(own_sid) if own_sid is not None else None
        for row in rows:
            if not isinstance(row, dict):
                continue
            sid = str(row.get("student_id") or "")
            if not sid or sid == own:
                continue
            prefs = privacy.get(sid)
            if not isinstance(prefs, dict):
                continue
            try:
                if int(prefs.get("hide_github") or 0):
                    row["owner_username"] = ""
            except Exception:
                continue
    except Exception:
        pass
    return rows


# ---------------------------------------------------------------------------
# Leaderboards (3.6e)
# ---------------------------------------------------------------------------

def _commit_col(students: pd.DataFrame, column: str) -> pd.Series:
    """Safe numeric commit column (0 when the run predates commit history)."""
    if students.empty or column not in students.columns:
        return pd.Series(0, index=students.index, dtype=int)
    try:
        return pd.to_numeric(students[column], errors="coerce").fillna(0).astype(int)
    except Exception:
        return pd.Series(0, index=students.index, dtype=int)


def _with_combined_metrics(students: pd.DataFrame) -> pd.DataFrame:
    """Add everywhere-totals: owned + team contributions."""
    if students.empty:
        return students
    result = students.copy()
    for col in ("Repository_Count", "Contributed_Repos_Count", "Active_Repositories", "Team_Active_Repos"):
        if col not in result.columns:
            result[col] = 0
        result[col] = pd.to_numeric(result[col], errors="coerce").fillna(0)
    result["Combined_Repos"] = (result["Repository_Count"] + result["Contributed_Repos_Count"]).astype(int)
    result["Combined_Active"] = (result["Active_Repositories"] + result["Team_Active_Repos"]).astype(int)
    if "Team_Commits" not in result.columns:
        result["Team_Commits"] = 0
    result["Team_Commits"] = pd.to_numeric(result["Team_Commits"], errors="coerce").fillna(0).astype(int)
    return result


#: Time-window options for the activity/commit leaderboard dropdowns.
WINDOW_OPTIONS = (("1m", "Last month"), ("3m", "Last 3 months"), ("all", "All time"))
WINDOW_DAYS = {"1m": 30, "3m": 90}

#: Leaderboard boards an admin can blacklist a student from (key + popup label).
LEADERBOARD_BOARDS = (
    ("active", "Most Active Repositories"),
    ("commits", "Most Commits"),
    ("stars", "Most Stars"),
    ("repos", "Top Starred Repositories"),
    ("hr_solved", "Most Problems Solved"),
    ("hr_score", "Top Practice Scores"),
)
LEADERBOARD_BOARD_KEYS = frozenset(key for key, _ in LEADERBOARD_BOARDS)


def _recent_counts(frame, user_col: str, date_col: str, days: int) -> dict:
    """username -> rows whose date falls within the last `days` days."""
    if frame is None or frame.empty or user_col not in frame.columns or date_col not in frame.columns:
        return {}
    try:
        dates = pd.to_datetime(frame[date_col], errors="coerce", utc=True, format="mixed")
    except Exception:
        return {}
    now = pd.Timestamp.now(tz="UTC").normalize()
    try:
        days_ago = (now - dates.dt.normalize()).dt.days
    except Exception:
        return {}
    mask = ((days_ago >= 0) & (days_ago <= days)).fillna(False)
    try:
        return frame.loc[mask, user_col].astype(str).value_counts().to_dict()
    except Exception:
        return {}


def _totals_by_user(frame, user_col: str, value_col: str) -> dict:
    """username -> summed `value_col` (numeric, NaN-safe)."""
    if frame is None or frame.empty or user_col not in frame.columns or value_col not in frame.columns:
        return {}
    try:
        values = pd.to_numeric(frame[value_col], errors="coerce").fillna(0)
        return frame.assign(_v=values.values).groupby(user_col, dropna=False)["_v"].sum().to_dict()
    except Exception:
        return {}


def _cohort_usernames(students) -> set:
    if students is None or students.empty or "GitHub_Username" not in students.columns:
        return set()
    try:
        return set(students["GitHub_Username"].dropna().astype(str))
    except Exception:
        return set()


def _student_names(view) -> dict:
    students = view.get("students")
    if students is None or students.empty:
        return {}
    try:
        if "GitHub_Username" not in students.columns or "Student Name" not in students.columns:
            return {}
        frame = students.dropna(subset=["GitHub_Username"]).drop_duplicates(subset=["GitHub_Username"])
        return {str(user): (str(name) if pd.notna(name) else "Unknown") for user, name in zip(frame["GitHub_Username"].astype(str), frame["Student Name"])}
    except Exception:
        return {}


def _student_ids(view) -> dict:
    """GitHub username -> Student_ID (drives profile-popup links)."""
    students = view.get("students")
    if students is None or students.empty:
        return {}
    try:
        if "GitHub_Username" not in students.columns or STUDENT_ID_COL not in students.columns:
            return {}
        frame = students.dropna(subset=["GitHub_Username"]).drop_duplicates(subset=["GitHub_Username"])
        return {
            str(user): str(sid)
            for user, sid in zip(frame["GitHub_Username"].astype(str), frame[STUDENT_ID_COL].astype(str))
        }
    except Exception:
        return {}


def _ranked(scores: dict, names: dict, ids: dict | None = None, limit: int = 10) -> list[dict]:
    ids = ids or {}
    rows = [
        {
            "name": names.get(str(user), "Unknown"),
            "username": str(user),
            "student_id": ids.get(str(user), ""),
            "score": int(score),
        }
        for user, score in scores.items()
        if str(user).strip().lower() not in ("", "nan", "none") and int(score or 0) > 0
    ]
    rows.sort(key=lambda row: (-row["score"], row["name"].lower()))
    return [{"rank": rank, **row} for rank, row in enumerate(rows[:limit], start=1)]


def _blacklisted_users(view, ids: dict, blacklist, board: str) -> set:
    """GitHub usernames excluded from `board` ({student_id: [boards]})."""
    if not blacklist or not isinstance(blacklist, dict):
        return set()
    user_by_id = {sid: user for user, sid in ids.items()}
    excluded = set()
    for student_id, boards in blacklist.items():
        if board in (boards or []):
            user = user_by_id.get(str(student_id))
            if user:
                excluded.add(user)
    return excluded


def repo_key(username, repo_name, url) -> str:
    """Stable identity for one repository: its URL, else owner/name."""
    try:
        if url is not None and not (isinstance(url, float) and pd.isna(url)):
            text = str(url).strip()
            if text and text.lower() != "nan":
                return text
    except Exception:
        pass
    return f"{str(username or '').strip()}/{str(repo_name or '').strip()}"


def leaderboards_payload(
    view,
    division="All",
    batch="All",
    semester="All",
    active_window="1m",
    commits_window="1m",
    blacklist=None,
    hidden_repos=None,
    hr_snapshots=None,
    pairs="All",
) -> dict:
    if active_window not in WINDOW_DAYS and active_window != "all":
        active_window = "1m"
    if commits_window not in WINDOW_DAYS and commits_window != "all":
        commits_window = "1m"
    students = _with_combined_metrics(view["students"].copy())
    students = _apply_cohort_filters(students, division, batch, semester, pairs)
    cohort = _cohort_usernames(students)
    names = _student_names(view)
    ids = _student_ids(view)

    repos = view.get("repos")
    if repos is not None and not repos.empty and "Username" in repos.columns:
        try:
            repos = repos[repos["Username"].astype(str).isin(cohort)].copy()
        except Exception:
            pass
    team = view.get("team_repos")
    if team is not None and not team.empty and "Username" in team.columns:
        try:
            team = team[team["Username"].astype(str).isin(cohort)].copy()
        except Exception:
            pass

    # Admin-hidden repositories leave every board (exact: all downstream
    # sums/counts are computed from these frames, never from aggregates).
    hidden = hidden_repos if isinstance(hidden_repos, dict) else {}
    user_to_sid = {user: sid for user, sid in ids.items()}

    def _drop_hidden(frame, user_col: str, repo_col: str, url_col: str):
        if frame is None or frame.empty:
            return frame
        try:
            def _kept(row):
                sid = user_to_sid.get(str(row.get(user_col)))
                if not sid:
                    return True
                keys = hidden.get(sid) or []
                return repo_key(row.get(user_col), row.get(repo_col), row.get(url_col)) not in keys

            mask = frame.apply(_kept, axis=1)
            try:
                mask = mask.fillna(True).astype(bool)
            except Exception:
                pass
            return frame[mask].copy()
        except Exception:
            return frame

    repos = _drop_hidden(repos, "Username", "Repository", "Repository_URL")
    team = _drop_hidden(team, "Username", "Team_Repo", "Team_Repo_URL")

    def _combined(owned: dict, contributed: dict) -> dict:
        totals = dict(owned)
        for user, score in contributed.items():
            totals[str(user)] = totals.get(str(user), 0) + score
        return {user: score for user, score in totals.items() if str(user) in cohort}

    # 1. Most active repos (owned updates + contributed activity in the window).
    if active_window == "all":
        owned_active = repos["Username"].astype(str).value_counts().to_dict() if repos is not None and not repos.empty and "Username" in repos.columns else {}
        team_active = team["Username"].astype(str).value_counts().to_dict() if team is not None and not team.empty and "Username" in team.columns else {}
    else:
        days = WINDOW_DAYS[active_window]
        owned_active = _recent_counts(repos, "Username", "Updated", days)
        team_active = _recent_counts(team, "Username", "Last_Active_At", days)
    no_active = _blacklisted_users(view, ids, blacklist, "active")
    active_rows = _ranked(
        {user: score for user, score in _combined(owned_active, team_active).items() if user not in no_active},
        names,
        ids,
    )

    # 2. Most commits, owned + contributed combined — exact per-repo
    # author-commit counts collected at analysis time (no activity proxies).
    # Owned sums come straight from the (hidden-filtered) repo rows so hiding
    # a repo subtracts exactly its commits; team all-time likewise. Runs
    # completed before commit history existed cannot rank accurately.
    commit_cols = {
        "all": ("Owned_Commits", "Team_Commits"),
        "1m": ("Owned_Commits_30d", "Team_Commits_30d"),
        "3m": ("Owned_Commits_90d", "Team_Commits_90d"),
    }
    commit_repo_cols = {"all": "Commits", "1m": "Commits_30d", "3m": "Commits_90d"}
    owned_col, team_col = commit_cols[commits_window]
    commits_ready = (
        not students.empty
        and owned_col in students.columns
        and team_col in students.columns
        and bool(students[owned_col].notna().any())
    )
    commit_rows: list[dict] = []
    if commits_ready and "GitHub_Username" in students.columns:
        owned_scores = _totals_by_user(repos, "Username", commit_repo_cols[commits_window])
        if commits_window == "all":
            team_scores = _totals_by_user(team, "Username", "Commits")
        else:
            try:
                team_scores = dict(zip(students["GitHub_Username"].astype(str), _commit_col(students, team_col)))
            except Exception:
                team_scores = {}
        no_commits = _blacklisted_users(view, ids, blacklist, "commits")
        commit_rows = _ranked(
            {user: score for user, score in _combined(owned_scores, team_scores).items() if user not in no_commits},
            names,
            ids,
        )

    # 3. Most stars across a student's own repos.
    star_totals = _totals_by_user(repos, "Username", "Stars")
    no_stars = _blacklisted_users(view, ids, blacklist, "stars")
    star_rows = _ranked(
        {user: score for user, score in star_totals.items() if str(user) in cohort and user not in no_stars},
        names,
        ids,
    )

    # 4. Top starred repos of all time (cohort-owned, minus blacklisted owners).
    top_repos: list[dict] = []
    if repos is not None and not repos.empty:
        try:
            ranked = repos.copy()
            no_repos = _blacklisted_users(view, ids, blacklist, "repos")
            if no_repos and "Username" in ranked.columns:
                ranked = ranked[~ranked["Username"].astype(str).isin(no_repos)]
            ranked["Stars"] = pd.to_numeric(ranked.get("Stars", 0), errors="coerce").fillna(0).astype(int)
            ranked = ranked[ranked["Stars"] > 0].sort_values(["Stars", "Repository"], ascending=[False, True]).head(10)
            for rank, (_, row) in enumerate(ranked.iterrows(), start=1):
                owner = str(row.get("Username", ""))
                lang = row.get("Language", "")
                try:
                    lang = "Unknown" if pd.isna(lang) or not str(lang).strip() else str(lang).strip()
                except Exception:
                    lang = "Unknown"
                top_repos.append(
                    {
                        "rank": rank,
                        "repo": str(row.get("Repository", "Unknown")),
                        "owner": owner,
                        "owner_name": names.get(owner, owner or "Unknown"),
                        "language": lang,
                        "stars": int(row.get("Stars", 0)),
                        "url": str(row.get("Repository_URL", "") or ""),
                    }
                )
        except Exception:
            top_repos = []
    # 5+6. HackerRank boards (progressive cache): only students whose
    # profile was opened at least once have snapshots. Unsynced students sit
    # out instead of ranking as zeros; zeros from real fetches drop in
    # _ranked like every other board.
    snapshots = hr_snapshots if isinstance(hr_snapshots, dict) else {}
    hr_names: dict[str, str] = {}
    hr_ids: dict[str, str] = {}
    solved_scores: dict[str, int] = {}
    score_scores: dict[str, int] = {}
    hr_linked_handles: set[str] = set()
    hr_synced_handles: set[str] = set()
    try:
        has_hr_col = "HackerRank_Username" in students.columns
    except Exception:
        has_hr_col = False
    if has_hr_col:
        try:
            hr_frame = students.dropna(subset=["HackerRank_Username"])
        except Exception:
            hr_frame = pd.DataFrame()
        for _, srow in hr_frame.iterrows():
            try:
                raw_handle = srow.get("HackerRank_Username")
                handle = extract_hackerrank_username(raw_handle)
                handle = str(handle or "").strip().lower()
            except Exception:
                handle = ""
            if not handle:
                continue
            hr_linked_handles.add(handle)
            try:
                name = srow.get("Student Name", "")
                hr_names[handle] = str(name) if pd.notna(name) else "Unknown"
                hr_ids[handle] = str(srow.get(STUDENT_ID_COL, ""))
            except Exception:
                continue
            snap = snapshots.get(handle)
            if not isinstance(snap, dict) or snap.get("invalid"):
                continue  # tombstones never rank and never count as synced
            hr_synced_handles.add(handle)
            try:
                solved = int(snap.get("total_solved") or 0)
            except (TypeError, ValueError):
                solved = 0
            try:
                score = int(snap.get("practice_score") or 0)
            except (TypeError, ValueError):
                score = 0
            if solved > 0:
                solved_scores[handle] = solved
            if score > 0:
                score_scores[handle] = score
    no_hr_solved = _blacklisted_users(view, hr_ids, blacklist, "hr_solved")
    no_hr_score = _blacklisted_users(view, hr_ids, blacklist, "hr_score")
    hr_solved_rows = _ranked(
        {user: score for user, score in solved_scores.items() if user not in no_hr_solved},
        hr_names,
        hr_ids,
    )
    hr_score_rows = _ranked(
        {user: score for user, score in score_scores.items() if user not in no_hr_score},
        hr_names,
        hr_ids,
    )
    return {
        "total": len(students),
        "divisions": dist_options(view["students"]["Division"].dropna().astype(str).unique().tolist(), normalize_division),
        "batches": dist_options(view["students"]["Batch"].dropna().astype(str).unique().tolist()),
        "semesters": dist_options(view["students"]["Semester"].dropna().astype(str).unique().tolist()),
        "selected_divisions": _division_filter_list(division),
        "selected_batches": _filter_list(batch),
        "selected_pairs": _pairs_list(pairs),
        "selected_semesters": _filter_list(semester),
        "division_groups": division_batch_groups(view["students"]),
        "windows": [{"value": value, "label": label} for value, label in WINDOW_OPTIONS],
        "active_window": active_window,
        "commits_window": commits_window,
        "active_rows": active_rows,
        "commit_rows": commit_rows,
        "commits_ready": commits_ready,
        "star_rows": star_rows,
        "top_repos": top_repos,
        "hr_solved_rows": hr_solved_rows,
        "hr_score_rows": hr_score_rows,
        "hr_synced": len(hr_synced_handles),
        "hr_total": len(hr_linked_handles),
    }


def _section(title, students, score_col):
    top = students.sort_values(score_col, ascending=False).head(10)
    return {
        "title": title,
        "rows": [
            {
                "rank": rank,
                "name": row.get("Student Name", "Unknown"),
                "student_id": str(row.get(STUDENT_ID_COL, "")),
                "username": row.get("GitHub_Username", ""),
                "score": _num(row.get(score_col, 0)),
            }
            for rank, (_, row) in enumerate(top.iterrows(), start=1)
        ],
    }


def leaderboard_language_rows(languages) -> list[dict]:
    if languages is None:
        return []
    return [
        {"rank": rank, "name": row["Language"], "score": int(row["Repositories"])}
        for rank, (_, row) in enumerate(languages.iterrows(), start=1)
    ]
