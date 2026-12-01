"""Tests for student-only personal data export on /me (/me/export)."""

from __future__ import annotations

import csv
import io
import json

import openpyxl
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app import accounts, auth, autocad, certificates, storage, support, views
from app.main import app, roster_store

A_EMAIL = "export-a@college.edu"
B_EMAIL = "export-b@college.edu"
A_PRN = "5000000001"
B_PRN = "5000000002"

A_SNAPSHOT = {
    "Student_ID": A_PRN,
    "Student Name": "Alice Export",
    "Division": "3",
    "Batch": "1",
    "Academic_Year": "2026-27",
    "Semester": "Semester 3",
    "GitHub_Username": "alice-exp",
    "Roster_Email": A_EMAIL,
    "Email address": A_EMAIL,
    "Avatar_URL": "https://avatars.example/alice.png",
    "Profile_URL": "https://github.com/alice-exp",
    "LinkedIn_Username": "alice-exp-li",
    "LinkedIn_URL": "https://www.linkedin.com/in/alice-exp-li",
    "HackerRank_Username": "alice_exp_hr",
    "HackerRank_URL": "https://www.hackerrank.com/profile/alice_exp_hr",
    "Public_Repos": 1,
    "Repository_Count": 1,
    "Active_Repositories": 1,
    "Primary_Language": "Python",
    "Followers": 12,
    "Following": 4,
    "Owned_Commits": 42,
    "Owned_Commits_30d": 10,
    "Owned_Commits_90d": 25,
    "Team_Commits": 7,
    "Team_Commits_30d": 3,
    "Team_Commits_90d": 5,
    "Pull_Requests": 6,
    "Open_PRs": 1,
    "Closed_PRs": 5,
    "External_PRs": 2,
    "Issues_Opened": 3,
    "Open_Issues": 1,
    "Contributed_Repos_Count": 1,
    "Contributed_Repos": "org/shared-lab",
    "Account_Age_Years": 2.5,
}

B_SNAPSHOT = {
    "Student_ID": B_PRN,
    "Student Name": "Bob Secret",
    "Division": "4",
    "Batch": "2",
    "Academic_Year": "2026-27",
    "Semester": "Semester 3",
    "GitHub_Username": "bob-secret",
    "Roster_Email": B_EMAIL,
    "Email address": B_EMAIL,
    "Avatar_URL": "https://avatars.example/bob.png",
    "Profile_URL": "https://github.com/bob-secret",
    "LinkedIn_Username": "bob-secret-li",
    "LinkedIn_URL": "https://www.linkedin.com/in/bob-secret-li",
    "HackerRank_Username": "bob_secret_hr",
    "HackerRank_URL": "https://www.hackerrank.com/profile/bob_secret_hr",
    "Repository_Count": 1,
    "Active_Repositories": 1,
    "Primary_Language": "Go",
}

A_REPOS = [
    {
        "Username": "alice-exp",
        "Repository": "alice-ml-toolkit",
        "Language": "Python",
        "Stars": 9,
        "Forks": 2,
        "Description": "Alice personal ML project",
        "License": "MIT",
        "Created": "2024-05-01T10:00:00Z",
        "Updated": "2026-10-01T10:00:00Z",
        "Repository_URL": "https://github.com/alice-exp/alice-ml-toolkit",
        "Maintenance_Status": "Active",
        "Repository_Quality_Score": 86,
        "Quality_Band": "Strong",
        "Commits": 30,
        "Commits_30d": 8,
        "Commits_90d": 20,
        "Pull_Requests": 4,
        "Issues": 2,
        "Contributors": 1,
        "Has_README": True,
        "Topics_Count": 3,
        "Total_Commits": 30,
        "Is_Fork": False,
    }
]

A_TEAM_REPOS = [
    {
        "Username": "alice-exp",
        "Team_Repo": "org/shared-lab",
        "Team_Repo_URL": "https://github.com/org/shared-lab",
        "Commits": 7,
        "Push_Events": 5,
        "PR_Events": 2,
        "Total_Events": 7,
        "Last_Active_At": "2026-09-28T12:00:00Z",
        "Language": "TypeScript",
        "Stars": 14,
        "Forks": 3,
        "Description": "Team lab repository",
    }
]

B_REPOS = [
    {
        "Username": "bob-secret",
        "Repository": "bob-private-notes",
        "Language": "Go",
        "Stars": 1,
        "Forks": 0,
        "Description": "Bob confidential repo",
        "License": "Apache-2.0",
        "Created": "2025-01-10T10:00:00Z",
        "Updated": "2026-09-15T10:00:00Z",
        "Repository_URL": "https://github.com/bob-secret/bob-private-notes",
        "Maintenance_Status": "Active",
        "Repository_Quality_Score": 72,
        "Quality_Band": "Strong",
        "Commits": 11,
    }
]

B_TEAM_REPOS = [
    {
        "Username": "bob-secret",
        "Team_Repo": "org/bob-only-team",
        "Team_Repo_URL": "https://github.com/org/bob-only-team",
        "Commits": 4,
        "Push_Events": 4,
        "PR_Events": 0,
        "Total_Events": 4,
        "Last_Active_At": "2026-09-12T08:00:00Z",
        "Language": "Rust",
        "Stars": 2,
        "Forks": 0,
        "Description": "Bob team repo",
    }
]


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    import app.main as main

    monkeypatch.setattr(certificates, "DB_PATH", tmp_path / "certificates.db")
    monkeypatch.setattr(main, "_self_sync_on_login", lambda _user: None)
    roster_store._cache.delete("hr_snapshots")
    yield
    roster_store._cache.delete("hr_snapshots")


@pytest.fixture
def rich_fleet(isolated_env):
    """Two approved fleet students with full personal data across every subsystem."""
    accounts.init_db()
    for email, name, prn, div, batch, gh, li, hr in (
        (A_EMAIL, "Alice Export", A_PRN, "3", "1", "alice-exp", "alice-exp-li", "alice_exp_hr"),
        (B_EMAIL, "Bob Secret", B_PRN, "4", "2", "bob-secret", "bob-secret-li", "bob_secret_hr"),
    ):
        assert auth.create_user(email, "secret123", "student", name)
        ok, err = auth.submit_signup_onboarding(
            email,
            {
                "prn": prn,
                "branch": "Computer Science and Engineering",
                "specialisation": "Artificial Intelligence & Data Science",
                "division": div,
                "practical_batch": batch,
                "semester": "Semester 3",
                "hackerrank_username": hr,
            },
        )
        assert ok, err
        ok, reason = auth.set_onboarding_status(email, "approved")
        assert ok, reason
        assert auth.link_github_username(email, gh)
        assert auth.set_linkedin_username(email, li)

    accounts.save_snapshot(
        A_EMAIL,
        username="alice-exp",
        status="ok",
        student=dict(A_SNAPSHOT),
        repos=A_REPOS,
        team_repos=A_TEAM_REPOS,
        synced_at="2026-10-04 10:00:00 UTC",
    )
    accounts.save_snapshot(
        B_EMAIL,
        username="bob-secret",
        status="ok",
        student=dict(B_SNAPSHOT),
        repos=B_REPOS,
        team_repos=B_TEAM_REPOS,
        synced_at="2026-10-04 10:00:00 UTC",
    )

    # Privacy preferences for Alice: she hid everything from peers,
    # yet her own export must still contain all her unmasked data.
    assert auth.set_privacy_prefs(
        A_PRN, {"hide_prn": 1, "hide_github": 1, "hide_linkedin": 1, "hide_hackerrank": 1}
    )

    # HackerRank snapshots
    roster_store.put_hr_snapshot(
        "alice_exp_hr",
        {
            "username": "alice_exp_hr",
            "display_name": "Alice HR",
            "practice_score": 450,
            "total_solved": 38,
            "badges": 4,
            "synced_at": "2026-10-04T11:00:00Z",
        },
    )
    roster_store.put_hr_snapshot(
        "bob_secret_hr",
        {
            "username": "bob_secret_hr",
            "display_name": "Bob HR",
            "practice_score": 999,
            "total_solved": 88,
            "badges": 7,
            "synced_at": "2026-10-04T11:00:00Z",
        },
    )

    # Certificates (approved + pending + rejected for Alice; approved for Bob)
    c_app = certificates.create_certificate(
        student_email=A_EMAIL,
        student_id=A_PRN,
        student_name="Alice Export",
        title="AWS Solutions Architect",
        issuer="Amazon Web Services",
        issue_date="2026-08",
        skills="AWS, Cloud",
        attachment_name="aws.pdf",
        attachment_data=b"%PDF-1.4 alice",
    )
    assert c_app is not None
    assert certificates.update_certificate_status(c_app["id"], "approved", "admin@college.edu", "Verified")

    c_pend = certificates.create_certificate(
        student_email=A_EMAIL,
        student_id=A_PRN,
        student_name="Alice Export",
        title="Docker Deep Dive",
        issuer="Docker Inc",
        issue_date="2026-09",
        skills="Docker",
        attachment_name="docker.png",
        attachment_data=b"\x89PNG\r\n\x1a\nalice",
    )
    assert c_pend is not None

    c_bob = certificates.create_certificate(
        student_email=B_EMAIL,
        student_id=B_PRN,
        student_name="Bob Secret",
        title="Bob Private Cert",
        issuer="SecretOrg",
        issue_date="2026-07",
        skills="Go",
    )
    assert c_bob is not None
    assert certificates.update_certificate_status(c_bob["id"], "approved", "admin@college.edu")

    # AutoCAD submissions (Alice & Bob)
    sub_a = autocad.create_submission(
        A_EMAIL, A_PRN, "Alice Export", "alice-floorplan.dwg", b"AC1032alice-binary"
    )
    assert sub_a is not None
    assert autocad.update_submission_remark(sub_a["id"], "Clean CAD layers", "prof@college.edu")

    sub_b = autocad.create_submission(
        B_EMAIL, B_PRN, "Bob Secret", "bob-blueprint.dwg", b"AC1032bob-binary"
    )
    assert sub_b is not None
    assert autocad.update_submission_remark(sub_b["id"], "Bob private remark", "prof@college.edu")

    # Support tickets (Alice & Bob)
    t_a = support.create_ticket(
        A_EMAIL, "Alice Export", "Alice ticket subject", "Account", "Alice help message"
    )
    assert t_a is not None
    assert support.update_ticket(t_a["id"], status="Resolved", admin_reply="Alice issue fixed")

    t_b = support.create_ticket(
        B_EMAIL, "Bob Secret", "Bob secret ticket", "Technical", "Bob confidential message"
    )
    assert t_b is not None


def _login(email: str, password: str = "secret123") -> TestClient:
    client = TestClient(app)
    resp = client.post("/login", data={"email": email, "password": password})
    assert resp.status_code in (200, 302)
    return client


def _staff_client(role: str) -> TestClient:
    client = TestClient(app)
    if role == "faculty":
        email = "export-prof@college.edu"
        if auth.get_account(email) is None:
            assert auth.create_faculty(email, "secret123", "Prof Export")
    else:
        email = "export-admin@college.edu"
        if auth.get_account(email) is None:
            assert auth.create_user(email, "secret123", "admin", "Admin Export")
    resp = client.post("/login", data={"email": email, "password": "secret123"})
    assert resp.status_code in (200, 302)
    return client


class TestExportButtonVisibility:
    def test_student_sees_export_dropdown_only_on_me(self, rich_fleet):
        client = _login(A_EMAIL)

        me_html = client.get("/me", headers={"Accept": "text/html"}).text
        assert 'id="me-export-dropdown"' in me_html
        assert "Export My Data" in me_html
        assert 'href="/me/export?format=json"' in me_html
        assert 'href="/me/export?format=csv"' in me_html
        assert 'href="/me/export?format=xlsx"' in me_html

        # Export My Data must NOT appear on own profile modal in other pages
        for path in (f"/students?select={A_PRN}", f"/overview?select={A_PRN}", f"/leaderboards?select={A_PRN}"):
            modal_html = client.get(path, headers={"Accept": "text/html"}).text
            assert 'id="me-export-dropdown"' not in modal_html
            assert "Export My Data" not in modal_html

    def test_staff_never_sees_export_dropdown_on_me(self, rich_fleet, monkeypatch):
        import app.main as main

        for role, email in (("faculty", "export-prof@college.edu"), ("admin", "export-admin@college.edu")):
            c = _staff_client(role)
            # Even if a mocked roster contains a matching row for the staff member,
            # the export option must remain strictly hidden from non-students.
            mock_students = pd.DataFrame([
                {
                    "Student_ID": "999",
                    "Student Name": "Staff Row",
                    "Division": "1",
                    "Batch": "1",
                    "Academic_Year": "2026-27",
                    "Semester": "Semester 1",
                    "GitHub_Username": "staffgh",
                    "Avatar_URL": "",
                    "Profile_URL": "",
                    "LinkedIn_Username": "",
                    "LinkedIn_URL": "",
                    "HackerRank_Username": "",
                    "HackerRank_URL": "",
                    "Email address": email,
                }
            ])
            mock_view = {
                "roster_id": "r_staff",
                "state": {"status": "complete"},
                "students": mock_students,
                "repos": pd.DataFrame(),
                "team_repos": pd.DataFrame(),
            }
            monkeypatch.setattr(main, "_analysis_view", lambda roster_id, v=mock_view: v)
            body = c.get("/me?roster=r_staff", headers={"Accept": "text/html"}).text
            assert 'id="me-export-dropdown"' not in body
            assert "Export My Data" not in body

    def test_roster_param_preserved_in_me_export_links(self, isolated_env, monkeypatch):
        import app.main as main

        assert auth.create_user("ruser@college.edu", "secret123", "student", "Roster User")
        mock_students = pd.DataFrame([
            {
                "Student_ID": "777",
                "Student Name": "Roster User",
                "Division": "2",
                "Batch": "1",
                "Academic_Year": "2026-27",
                "Semester": "Semester 1",
                "GitHub_Username": "ruser-gh",
                "Avatar_URL": "",
                "Profile_URL": "https://github.com/ruser-gh",
                "LinkedIn_Username": "",
                "LinkedIn_URL": "",
                "HackerRank_Username": "",
                "HackerRank_URL": "",
                "Email address": "ruser@college.edu",
            }
        ])
        mock_view = {
            "roster_id": "r1",
            "state": {"status": "complete"},
            "students": mock_students,
            "repos": pd.DataFrame(),
            "team_repos": pd.DataFrame(),
        }
        monkeypatch.setattr(main, "_analysis_view", lambda roster_id, v=mock_view: v)
        c = _login("ruser@college.edu")
        body = c.get("/me?roster=r1", headers={"Accept": "text/html"}).text
        assert 'href="/me/export?format=json&amp;roster=r1"' in body or 'href="/me/export?format=json&roster=r1"' in body
        assert 'href="/me/export?format=csv&amp;roster=r1"' in body or 'href="/me/export?format=csv&roster=r1"' in body
        assert 'href="/me/export?format=xlsx&amp;roster=r1"' in body or 'href="/me/export?format=xlsx&roster=r1"' in body

    def test_empty_state_hides_export_dropdown(self, isolated_env, monkeypatch):
        import app.main as main

        assert auth.create_user("nomatch@college.edu", "secret123", "student", "No Match")
        monkeypatch.setattr(main, "_analysis_view", lambda roster_id: None)
        c = _login("nomatch@college.edu")
        body = c.get("/me?roster=missing", headers={"Accept": "text/html"}).text
        assert "No student record found" in body
        assert 'id="me-export-dropdown"' not in body


class TestExportAccessControl:
    def test_anonymous_rejected(self, rich_fleet):
        c = TestClient(app)
        api_resp = c.get("/me/export?format=json", follow_redirects=False)
        assert api_resp.status_code == 401

        html_resp = c.get(
            "/me/export?format=json",
            headers={"Accept": "text/html"},
            follow_redirects=False,
        )
        assert html_resp.status_code == 302
        assert html_resp.headers["location"].endswith("/login")

    def test_unverified_students_blocked(self, isolated_env):
        for status, email, prn in (
            ("pending", "pend-exp@college.edu", "6000000001"),
            ("rejected", "rej-exp@college.edu", "6000000002"),
        ):
            assert auth.create_user(email, "secret123", "student", "Pending Stu")
            ok, err = auth.submit_onboarding(
                email, prn, "Core", "1",
                main_batch="Batch 2026", practical_batch="1", semester="Semester 1",
                hackerrank_username=f"hr_{prn}",
            )
            assert ok, err
            if status == "rejected":
                assert auth.set_onboarding_status(email, "rejected")[0]
            c = _login(email)
            api_resp = c.get("/me/export?format=json", follow_redirects=False)
            assert api_resp.status_code == 403
            html_resp = c.get(
                "/me/export?format=json",
                headers={"Accept": "text/html"},
                follow_redirects=False,
            )
            assert html_resp.status_code == 303
            assert html_resp.headers["location"].endswith("/onboarding")

    def test_faculty_and_admin_cannot_export_student_data(self, rich_fleet):
        for role in ("faculty", "admin"):
            c = _staff_client(role)
            for fmt in ("json", "csv", "xlsx"):
                resp = c.get(f"/me/export?format={fmt}")
                assert resp.status_code == 403
                html_resp = c.get(f"/me/export?format={fmt}", headers={"Accept": "text/html"})
                assert html_resp.status_code == 403

    def test_cannot_export_other_student_via_query_params(self, rich_fleet):
        c = _login(A_EMAIL)
        # Attempt IDOR via student_id/email/username query parameters
        resp = c.get(f"/me/export?format=json&student_id={B_PRN}&email={B_EMAIL}&username=bob-secret")
        assert resp.status_code == 200
        text = resp.text
        data = json.loads(text)
        assert data["profile"]["email"] == A_EMAIL
        assert data["profile"]["student_id"] == A_PRN
        assert B_EMAIL not in text
        assert B_PRN not in text
        assert "Bob Secret" not in text
        assert "bob-private-notes" not in text


class TestStudentDataExportFormats:
    def test_json_export_contains_complete_own_data_and_no_secrets_or_peer_data(self, rich_fleet):
        c = _login(A_EMAIL)
        resp = c.get("/me/export?format=json")
        assert resp.status_code == 200
        assert "application/json" in resp.headers["content-type"]
        assert f'filename="student-data-{A_PRN}.json"' in resp.headers["content-disposition"]
        assert resp.headers["cache-control"] == "private, no-store"
        assert resp.headers["x-content-type-options"] == "nosniff"

        data = json.loads(resp.text)
        # Own profile (unmasked despite hide_prn/hide_github/hide_linkedin/hide_hackerrank = 1)
        prof = data["profile"]
        assert prof["student_id"] == A_PRN
        assert prof["name"] == "Alice Export"
        assert prof["email"] == A_EMAIL
        assert prof["degree_branch"] == "Computer Science and Engineering"
        assert prof["specialisation"] == "Artificial Intelligence & Data Science"
        assert prof["division"] == "3"
        assert prof["batch"] == "1"
        assert prof["semester"] == "Semester 3"
        assert prof["github_username"] == "alice-exp"
        assert prof["linkedin_username"] == "alice-exp-li"
        assert prof["hackerrank_username"] == "alice_exp_hr"
        assert "password_hash" not in prof
        assert "google_sub" not in prof
        assert "linkedin_sub" not in prof

        # Privacy prefs
        assert data["privacy_preferences"] == {
            "hide_prn": True,
            "hide_github": True,
            "hide_linkedin": True,
            "hide_hackerrank": True,
        }

        # GitHub summary & repos
        assert data["github_summary"]["total_repositories"] == 2
        assert data["github_summary"]["owned_commits"] == 42
        assert data["github_summary"]["pull_requests"] == 6
        assert [r["Repository"] for r in data["repositories"]] == ["alice-ml-toolkit"]
        assert [r["Team_Repo"] for r in data["team_repositories"]] == ["org/shared-lab"]

        # HackerRank
        assert data["hackerrank"]["username"] == "alice_exp_hr"
        assert data["hackerrank"]["practice_score"] == 450
        assert data["hackerrank"]["total_solved"] == 38

        # Certificates (both approved and pending for Alice, zero for Bob)
        cert_titles = {item["title"]: item["status"] for item in data["certificates"]}
        assert cert_titles == {"AWS Solutions Architect": "approved", "Docker Deep Dive": "pending"}

        # AutoCAD submissions (metadata + remark only, no binary)
        assert len(data["autocad_submissions"]) == 1
        assert data["autocad_submissions"][0]["filename"] == "alice-floorplan.dwg"
        assert data["autocad_submissions"][0]["remark"] == "Clean CAD layers"

        # Support tickets
        assert len(data["support_tickets"]) == 1
        assert data["support_tickets"][0]["subject"] == "Alice ticket subject"
        assert data["support_tickets"][0]["admin_reply"] == "Alice issue fixed"

        # Strict isolation: none of Bob's data anywhere in the export
        raw = resp.text
        for forbidden in (
            B_EMAIL,
            B_PRN,
            "Bob Secret",
            "bob-secret",
            "bob-private-notes",
            "org/bob-only-team",
            "bob_secret_hr",
            "Bob Private Cert",
            "bob-blueprint.dwg",
            "Bob private remark",
            "Bob secret ticket",
            "Bob confidential message",
            "pbkdf2",
        ):
            assert forbidden not in raw

        # Audit log recorded the export
        events = storage.load_audit_events(limit=50)
        assert any(
            row["event_type"] == "student_data_exported" and f"{A_EMAIL}:json" in str(row["detail"])
            for _, row in events.iterrows()
        )

    def test_csv_export_has_bom_tidy_rows_and_isolation(self, rich_fleet):
        c = _login(A_EMAIL)
        resp = c.get("/me/export?format=csv")
        assert resp.status_code == 200
        assert "text/csv" in resp.headers["content-type"]
        assert f'filename="student-data-{A_PRN}.csv"' in resp.headers["content-disposition"]
        assert resp.headers["cache-control"] == "private, no-store"
        assert resp.content.startswith(b"\xef\xbb\xbf")

        decoded = resp.content.decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(decoded)))
        assert rows
        sections = {r["Section"] for r in rows}
        assert {"Profile", "Privacy Preferences", "GitHub Summary", "HackerRank", "Repository", "Team Repository", "Certificate", "AutoCAD Submission", "Support Ticket"} <= sections

        items = {(r["Section"], r["Item"]): r for r in rows}
        assert items[("Profile", "Student ID (PRN)")]["Value"] == A_PRN
        assert items[("Profile", "Student Name")]["Value"] == "Alice Export"
        assert items[("Repository", "alice-ml-toolkit")]["Category"] == "Python"
        assert items[("Team Repository", "org/shared-lab")]["Status"] == "Contributed"
        assert items[("Certificate", "AWS Solutions Architect")]["Status"] == "approved"
        assert items[("Certificate", "Docker Deep Dive")]["Status"] == "pending"
        assert items[("AutoCAD Submission", "alice-floorplan.dwg")]["Details"] == "Remark: Clean CAD layers"
        assert items[("Support Ticket", "Alice ticket subject")]["Status"] == "Resolved"

        for forbidden in (B_EMAIL, B_PRN, "Bob Secret", "bob-private-notes", "Bob Private Cert", "bob-blueprint.dwg", "Bob secret ticket"):
            assert forbidden not in decoded

    def test_xlsx_export_has_multisheet_workbook_and_isolation(self, rich_fleet):
        c = _login(A_EMAIL)
        resp = c.get("/me/export?format=xlsx")
        assert resp.status_code == 200
        assert "spreadsheetml" in resp.headers["content-type"]
        assert f'filename="student-data-{A_PRN}.xlsx"' in resp.headers["content-disposition"]
        assert resp.headers["cache-control"] == "private, no-store"

        wb = openpyxl.load_workbook(io.BytesIO(resp.content))
        assert wb.sheetnames == [
            "Profile",
            "Repositories",
            "Team Repositories",
            "Certificates",
            "AutoCAD Submissions",
            "Support Tickets",
        ]

        profile_sheet = list(wb["Profile"].iter_rows(values_only=True))
        profile_map = {(r[0], r[1]): r[2] for r in profile_sheet[1:]}
        assert profile_map[("Profile", "Student ID (PRN)")] == A_PRN
        assert profile_map[("Profile", "Email")] == A_EMAIL
        assert profile_map[("GitHub Summary", "Owned Commits")] == "42"

        repos_rows = list(wb["Repositories"].iter_rows(values_only=True))
        assert len(repos_rows) == 2  # header + 1 repo
        assert repos_rows[1][0] == "alice-ml-toolkit"

        team_rows = list(wb["Team Repositories"].iter_rows(values_only=True))
        assert len(team_rows) == 2
        assert team_rows[1][0] == "org/shared-lab"

        cert_rows = list(wb["Certificates"].iter_rows(values_only=True))
        assert {r[1] for r in cert_rows[1:]} == {"AWS Solutions Architect", "Docker Deep Dive"}

        cad_rows = list(wb["AutoCAD Submissions"].iter_rows(values_only=True))
        assert cad_rows[1][1] == "alice-floorplan.dwg"
        assert cad_rows[1][4] == "Clean CAD layers"

        ticket_rows = list(wb["Support Tickets"].iter_rows(values_only=True))
        assert ticket_rows[1][1] == "Alice ticket subject"

        # Ensure Bob's data does not appear on any sheet
        all_cells = " ".join(
            str(cell)
            for name in wb.sheetnames
            for row in wb[name].iter_rows(values_only=True)
            for cell in row
            if cell is not None
        )
        for forbidden in (B_EMAIL, B_PRN, "Bob Secret", "bob-private-notes", "Bob Private Cert", "bob-blueprint.dwg", "Bob secret ticket"):
            assert forbidden not in all_cells

    def test_unsupported_format_returns_400_and_missing_roster_returns_404(self, rich_fleet, monkeypatch):
        import app.main as main

        c = _login(A_EMAIL)
        assert c.get("/me/export?format=pdf").status_code == 400
        monkeypatch.setattr(main, "_analysis_view", lambda roster_id: None)
        assert c.get("/me/export?format=json&roster=missing").status_code == 404

    def test_empty_github_username_and_nan_timestamps_do_not_leak_or_crash(self, isolated_env):
        # Student with NO GitHub username linked must not match blank-username repos of others
        assert auth.create_user("nogh@college.edu", "secret123", "student", "No GH")
        ok, err = auth.submit_onboarding(
            "nogh@college.edu", "7000000001", "Core", "1",
            main_batch="Batch 2026", practical_batch="1", semester="Semester 1",
            hackerrank_username="nogh_hr",
        )
        assert ok, err
        assert auth.set_onboarding_status("nogh@college.edu", "approved")[0]

        repos_df = pd.DataFrame([
            {
                "Username": "",
                "Repository": "orphan-other-repo",
                "Language": float("nan"),
                "Stars": float("nan"),
                "Updated": pd.Timestamp("2026-10-01T00:00:00Z"),
            }
        ])
        profile = {
            "student_id": "7000000001",
            "name": "No GH",
            "email": "nogh@college.edu",
            "division": "1",
            "batch": "1",
            "semester": "Semester 1",
            "username": "",
            "avatar": "",
            "profile_url": "",
            "linkedin_username": "",
            "linkedin_url": "",
            "hackerrank_username": "",
            "hackerrank_url": "",
            "followers": 0,
            "following": 0,
            "repositories": 0,
            "active_repos": 0,
            "primary_language": "Unknown",
            "top_languages": [],
            "contributions_30d": 0,
            "activity_windows": {"30d": 0, "90d": 0, "all": 0},
            "activity_streak": 0,
            "team_commits": 0,
            "contributed_repos": "",
        }
        export_data = views.student_personal_export_data(
            profile=profile,
            own_row={"Account_Age_Years": float("nan"), "Updated": pd.Timestamp("2026-10-01T00:00:00Z")},
            repos_df=repos_df,
            team_repos_df=repos_df,
        )
        assert export_data["repositories"] == []
        assert export_data["team_repositories"] == []
        raw_json = views.student_personal_export_json(export_data)
        assert json.loads(raw_json)["github_summary"]["account_age_years"] is None

        # Also check XLSX with tz-aware timestamp stringifies safely without openpyxl tz error
        c = _login("nogh@college.edu")
        for fmt in ("json", "csv", "xlsx"):
            r = c.get(f"/me/export?format={fmt}")
            assert r.status_code == 200
