from unittest.mock import MagicMock, patch
import json
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.auth import _AI_CALL_TIMESTAMPS, check_ai_rate_limit, create_session_token, get_current_user
from app.core.config import _normalize_database_url, settings
from app.core.database import SessionLocal, init_db
from app.core.seed import seed_baseline_jobs
from app.main import _AUTH_IP_WINDOWS, _IP_REQUEST_WINDOWS, app
from app.models.entities import (
    AIUsageLog,
    ExperienceEntry,
    JobListing,
    ResumeDocument,
    RoadmapItem,
    SavedResource,
    User,
    UserJobAIScore,
)
from app.services.llm_matcher import rank_top_jobs_for_resume
from app.services.taxonomy_service import batch_extract_all_jobs, seed_taxonomy_if_empty
from app.services.vault_service import redact_pii


def test_postgresql_url_normalization():
    """Verify postgres:// and postgresql:// normalize to psycopg v3 dialect."""
    assert _normalize_database_url("postgres://u:p@host:5432/db") == "postgresql+psycopg://u:p@host:5432/db"
    assert _normalize_database_url("postgresql://u:p@host:5432/db") == "postgresql+psycopg://u:p@host:5432/db"
    assert _normalize_database_url("sqlite:///./data/jci.db") == "sqlite:///./data/jci.db"


def test_google_auth_enforcement_and_user_isolation():
    """
    Verify:
    1. Unauthenticated requests return 401 when AUTH_REQUIRED=True.
    2. Google Login sets HttpOnly cookie and enforces strict per-user data isolation.
    """
    init_db()
    orig_override = app.dependency_overrides.pop(get_current_user, None)
    orig_auth_req = settings.AUTH_REQUIRED
    orig_client_id = settings.GOOGLE_CLIENT_ID
    try:
        settings.AUTH_REQUIRED = True
        settings.GOOGLE_CLIENT_ID = "test-client-id.apps.googleusercontent.com"

        unauth_client = TestClient(app)
        assert unauth_client.get("/api/vault/entries").status_code == 401
        assert unauth_client.get("/api/roadmap/items").status_code == 401
        assert unauth_client.get("/api/auth/config").status_code == 200

        # Sign in as User A
        with patch("app.core.auth.google_id_token.verify_oauth2_token") as mock_verify:
            mock_verify.return_value = {
                "iss": "accounts.google.com",
                "sub": "google-user-a-sub",
                "email": "usera@example.com",
                "name": "User Alpha",
            }
            client_a = TestClient(app)
            login_resp = client_a.post("/api/auth/google", json={"credential": "valid-mock-token-string"})
            assert login_resp.status_code == 200
            assert "jci_session" in login_resp.cookies

            # User A creates a private Experience Vault entry & Roadmap item
            va_resp = client_a.post(
                "/api/vault/entries",
                json={
                    "title": "Alpha Secret Project",
                    "detailed_narrative": "Built SQL and Python pipelines for reconciliation.",
                    "skill_tags": ["SQL", "Python"],
                },
            )
            assert va_resp.status_code == 201
            va_id = va_resp.json()["id"]

        # Sign in as User B -> MUST NOT see or delete User A's data
        with patch("app.core.auth.google_id_token.verify_oauth2_token") as mock_verify:
            mock_verify.return_value = {
                "iss": "https://accounts.google.com",
                "sub": "google-user-b-sub",
                "email": "userb@example.com",
                "name": "User Beta",
            }
            client_b = TestClient(app)
            assert client_b.post("/api/auth/google", json={"credential": "valid-mock-token-b"}).status_code == 200
            b_entries = client_b.get("/api/vault/entries").json()
            assert not any(e["id"] == va_id for e in b_entries)
            assert client_b.delete(f"/api/vault/entries/{va_id}").status_code == 404

        # Clean up User A and User B test records
        db = SessionLocal()
        db.query(ExperienceEntry).filter(ExperienceEntry.id == va_id).delete()
        db.query(User).filter(User.google_sub.in_(["google-user-a-sub", "google-user-b-sub"])).delete(synchronize_session=False)
        db.commit()
        db.close()
    finally:
        settings.AUTH_REQUIRED = orig_auth_req
        settings.GOOGLE_CLIENT_ID = orig_client_id
        if orig_override is not None:
            app.dependency_overrides[get_current_user] = orig_override


def test_skill_autocomplete_and_deduplication():
    """Verify live typeahead suggestions and alias deduplication preventing duplicate wordings."""
    init_db()
    db = SessionLocal()
    seed_taxonomy_if_empty(db)
    db.close()

    client = TestClient(app)
    sugg = client.get("/api/taxonomy/suggest?q=col").json()
    assert any(item["canonical_name"] == "Collibra" for item in sugg)

    # Alternate wording 'PostgreSQL' resolves to canonical 'SQL' without creating duplicate
    res1 = client.post("/api/taxonomy/resolve-or-create", json={"raw_name": "PostgreSQL"})
    assert res1.status_code == 200
    assert res1.json()["canonical_name"] == "SQL"
    assert res1.json()["created_new"] is False

    # Strips filler prefix 'Learn '
    res2 = client.post("/api/taxonomy/resolve-or-create", json={"raw_name": "Learn Collibra"})
    assert res2.status_code == 200
    assert res2.json()["canonical_name"] == "Collibra"
    assert res2.json()["created_new"] is False


def test_dashboard_three_tier_fallback():
    """Verify Dashboard ranks from Vault -> Resume fallback -> Empty prompt."""
    init_db()
    db = SessionLocal()
    seed_baseline_jobs(db)
    seed_taxonomy_if_empty(db)
    batch_extract_all_jobs(db)
    # Clear local-dev vault & resumes cleanly for test
    local_user = db.query(User).filter(User.google_sub == "local-dev").first()
    if local_user:
        db.query(ExperienceEntry).filter(ExperienceEntry.user_id == local_user.id).delete()
        db.query(ResumeDocument).filter(ResumeDocument.user_id == local_user.id).delete()
        db.commit()
    db.close()

    client = TestClient(app)

    # Tier 3: Neither Vault nor Resume
    d3 = client.get("/api/analytics/dashboard").json()
    assert d3["ranking_source"] == "none"
    assert d3["empty_prompt"] is not None
    assert d3["top_matches"] == []

    # Tier 2: Upload text resume -> automatic fallback
    res = client.post(
        "/api/resumes/text",
        json={
            "name": "Fallback Resume",
            "raw_text": "Experienced with Python, SQL, Pandas, Power BI, and Data Quality controls.",
        },
    ).json()
    d2 = client.get("/api/analytics/dashboard").json()
    assert d2["ranking_source"] == "resume"
    assert len(d2["top_matches"]) >= 1

    # Tier 1: Add Experience Vault -> prioritizes Vault
    entry = client.post(
        "/api/vault/entries",
        json={
            "title": "Data Governance & Python Pipeline",
            "detailed_narrative": "Built Python and SQL data quality and lineage workflows for banking datasets.",
            "skill_tags": ["Python", "SQL", "Data Quality", "Data Lineage"],
        },
    ).json()
    d1 = client.get("/api/analytics/dashboard").json()
    assert d1["ranking_source"] == "experience_vault"
    assert len(d1["top_matches"]) >= 1

    # Clean up
    client.delete(f"/api/vault/entries/{entry['id']}")
    client.delete(f"/api/resumes/{res['id']}")


def test_skill_explorer_vault_compare_and_roadmap_flow():
    """Verify Skill Explorer buckets, PII redaction, Mini-RAG offline fallback, and My Roadmap CRUD."""
    assert "[EMAIL]" in redact_pii("Contact john.doe@example.com or +1 555-123-4567")
    assert "[PHONE]" in redact_pii("Call +91 98765 43210 today")

    client = TestClient(app)
    exp = client.get("/api/explorer/compare").json()
    assert exp["total_selected_jobs"] >= 1
    assert "common_core" in exp and "role_specific" in exp

    # Create Experience Vault entry & compare offline
    entry = client.post(
        "/api/vault/entries",
        json={
            "title": "Transaction Monitoring Workflow",
            "detailed_narrative": "Engineered FastAPI and SQL reconciliation pipelines with Pytest validation.",
            "skill_tags": ["FastAPI", "SQL"],
        },
    ).json()

    job_id = exp["available_jobs"][0]["job_id"]
    with patch("app.services.vault_service.settings.GEMINI_API_KEY", ""):
        comp = client.post("/api/vault/compare-ai", json={"job_ids": [job_id]}).json()
        assert comp["is_llm_powered"] is False
        assert len(comp["retrieved_context"]) >= 1

    # Create Roadmap item + Saved Resource & Review offline
    rm = client.post(
        "/api/roadmap/items",
        json={
            "skill_name": "PostgreSQL",  # resolves to 'SQL'
            "goal_note": "Window functions practice",
            "priority": "High",
            "status": "To Learn",
        },
    ).json()
    assert rm["skill_name"] == "SQL"

    # Spam-clicking same skill ('SQL' or 'T-SQL') MUST NOT create duplicate roadmap rows
    rm_dup = client.post(
        "/api/roadmap/items",
        json={"skill_name": "SQL", "priority": "High", "status": "To Learn"},
    ).json()
    assert rm_dup["id"] == rm["id"]

    sr = client.post(
        "/api/roadmap/resources",
        json={
            "roadmap_item_id": rm["id"],
            "title": "Postgres Docs",
            "url": "https://www.postgresql.org/docs/",
            "resource_type": "Docs",
            "skill_name": "SQL",
        },
    ).json()
    assert sr["roadmap_item_id"] == rm["id"]

    with patch("app.services.roadmap_service.settings.GEMINI_API_KEY", ""):
        rev = client.post("/api/roadmap/review-ai", json={"job_ids": [job_id]}).json()
        assert rev["is_llm_powered"] is False
        assert "summary" in rev

    # Clean up
    client.delete(f"/api/roadmap/resources/{sr['id']}")
    client.delete(f"/api/roadmap/items/{rm['id']}")
    client.delete(f"/api/vault/entries/{entry['id']}")


def test_quick_estimate_discriminates_skills_and_seniority():
    """
    Verify Quick Estimate scoring does not inflate 1-skill or VP 7+ yr roles to 91%
    and ranks a genuinely matching multi-skill Analyst role higher.
    """
    init_db()
    db = SessionLocal()
    try:
        analyst_py = JobListing(
            id=9101,
            company_id=1,
            title="Analyst - Python Developer",
            role_family="Family B: Analytics, Automation and AI",
            status="Available",
            responsibilities="Build FastAPI REST APIs, PostgreSQL queries, Pytest automation, ETL pipelines.",
            qualifications="0-2 years experience with Python, SQL, FastAPI, Git, REST APIs, Pandas.",
        )
        vp_quant = JobListing(
            id=9102,
            company_id=1,
            title="Quant Model Risk Vice President",
            role_family="Family B: Analytics, Automation and AI",
            status="Available",
            responsibilities="Lead quantitative model risk reviews for derivatives pricing engines.",
            qualifications="7+ years front-office quant experience, stochastic processes, PDEs, Python.",
        )
        comp_assoc = JobListing(
            id=9103,
            company_id=1,
            title="Associate - Compensation & Benefits",
            role_family="Family B: Analytics, Automation and AI",
            status="Available",
            responsibilities="Manage employee payroll, salary benchmarking, and benefits administration.",
            qualifications="3+ years HR compensation experience and Data Quality audits.",
        )
        candidate_text = (
            "Software Engineering Intern pursuing M.Sc. Data Science. "
            "Built FastAPI REST APIs, PostgreSQL reconciliation schemas, Pytest suites, "
            "Pandas/NumPy analytics, and Git CI workflows (1 year internship experience)."
        )
        ranked = rank_top_jobs_for_resume(
            candidate_text, [vp_quant, comp_assoc, analyst_py], top_n=3
        )
        scores_by_title = {r.title: r for r in ranked}
        assert scores_by_title["Analyst - Python Developer"].score > scores_by_title["Quant Model Risk Vice President"].score
        assert scores_by_title["Analyst - Python Developer"].score > scores_by_title["Associate - Compensation & Benefits"].score
        assert scores_by_title["Quant Model Risk Vice President"].score <= 55
        assert all(r.is_ai_score is False and r.score_source == "Quick Estimate" for r in ranked)
    finally:
        db.close()


def test_vault_ai_score_persists_to_dashboard_and_invalidates_on_edit():
    """
    Verify Compare with AI saves per-job fit_score to UserJobAIScore, Dashboard displays it as Green AI Score,
    and editing the Experience Vault reverts stale AI scores back to Orange Quick Estimate.
    """
    init_db()
    client = TestClient(app)

    entry = client.post(
        "/api/vault/entries",
        json={
            "title": "Python Risk Pipeline Intern",
            "detailed_narrative": "Built FastAPI and SQL reconciliation pipelines with Pytest.",
            "skill_tags": ["Python", "FastAPI", "SQL"],
        },
    ).json()

    jobs = client.get("/api/jobs").json()["jobs"]
    target_job = next(j for j in jobs if j["status"] != "JD unavailable")

    fake_ai_payload = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "text": json.dumps(
                                {
                                    "summary": "Solid backend fit for this target role.",
                                    "per_job_results": [
                                        {
                                            "job_id": target_job["id"],
                                            "job_title": target_job["title"],
                                            "fit_score": 88,
                                            "summary": "Good match on Python and SQL delivery.",
                                            "strengths_from_history": ["FastAPI and SQL pipelines"],
                                            "gaps": ["More production scale exposure"],
                                            "resume_suggestions": ["Quantify reconciliation throughput."],
                                        }
                                    ],
                                }
                            )
                        }
                    ]
                }
            }
        ]
    }
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = fake_ai_payload

    with patch("app.services.vault_service.settings.GEMINI_API_KEY", "test-fake-key"), patch(
        "app.services.vault_service.requests.post", return_value=mock_resp
    ):
        comp = client.post(
            "/api/vault/compare-ai",
            json={"job_ids": [target_job["id"]], "model_mode": "gemini-flash-lite-latest"},
        ).json()
        assert comp["is_llm_powered"] is True
        assert comp["per_job_results"][0]["fit_score"] == 88
        assert comp["per_job_results"][0]["is_ai_score"] is True

    dash = client.get("/api/analytics/dashboard").json()
    ai_match = next((m for m in dash["top_matches"] if m["job_id"] == target_job["id"]), None)
    assert ai_match is not None
    assert ai_match["score"] == 88
    assert ai_match["is_ai_score"] is True
    assert ai_match["score_source"] == "AI Score"

    # Updating Vault narrative invalidates profile hash -> reverts to Quick Estimate
    client.put(
        f"/api/vault/entries/{entry['id']}",
        json={
            "detailed_narrative": "Built FastAPI, SQL, and Docker batch jobs with unit testing."
        },
    )
    dash_after = client.get("/api/analytics/dashboard").json()
    reverted = next((m for m in dash_after["top_matches"] if m["job_id"] == target_job["id"]), None)
    if reverted is not None:
        assert reverted["is_ai_score"] is False
        assert reverted["score_source"] == "Quick Estimate"

    # Clean up
    db = SessionLocal()
    try:
        db.query(UserJobAIScore).filter(UserJobAIScore.job_id == target_job["id"]).delete()
        db.commit()
    finally:
        db.close()
    client.delete(f"/api/vault/entries/{entry['id']}")


def test_security_lockdown_privilege_boundaries_and_rate_limiting():
    """
    Verify:
    1. Unauthenticated requests return 401 across taxonomy, exports, jobs, and legacy routes when AUTH_REQUIRED=True.
    2. Signed-in standard users cannot modify/delete shared baseline jobs or call admin/legacy v2 endpoints (403).
    3. DB-backed AI rate limiter persists across restarts even when in-memory dict is cleared.
    4. Per-IP brute-force protection returns 429 + Retry-After on excessive /api/auth/google requests,
       and security headers (Cache-Control: no-store, Permissions-Policy, etc.) are present.
    """
    init_db()
    orig_override = app.dependency_overrides.pop(get_current_user, None)
    db = SessionLocal()
    u_sec = None
    try:
        u_sec = db.query(User).filter(User.google_sub == "sub-sec-audit").first()
        if not u_sec:
            u_sec = User(
                google_sub="sub-sec-audit",
                email="sec_audit@example.com",
                display_name="Sec Audit",
                is_local_dev=0,
            )
            db.add(u_sec)
            db.commit()
            db.refresh(u_sec)

        client = TestClient(app)
        with patch.object(settings, "AUTH_REQUIRED", True):
            # 1. All protected endpoints must reject unauthenticated callers
            for method, path, body in [
                ("GET", "/api/exports/jobs", None),
                ("GET", "/api/exports/coverage", None),
                ("GET", "/api/exports/roadmap", None),
                ("GET", "/api/taxonomy/skills", None),
                ("POST", "/api/taxonomy/ai-disambiguate", {"phrase": "Py"}),
                ("GET", "/api/jobs/next-code", None),
                ("POST", "/api/jobs/parse-text", {"text": "Sample job description text"}),
            ]:
                resp = client.request(method, path, json=body)
                assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"

            # Public health & auth config remain reachable and carry security headers
            health_resp = client.get("/api/health")
            assert health_resp.status_code == 200
            assert health_resp.headers.get("X-Content-Type-Options") == "nosniff"
            assert "Permissions-Policy" in health_resp.headers

            # 2. Authenticate as normal Google user
            tok = create_session_token(u_sec)
            client.cookies.set(settings.SESSION_COOKIE_NAME, tok)

            sess_resp = client.get("/api/auth/session")
            assert sess_resp.status_code == 200
            assert sess_resp.headers.get("Cache-Control") == "no-store"

            # Shared baseline job cannot be edited/deleted by regular user
            baseline_job = db.query(JobListing).filter(JobListing.user_id.is_(None)).first()
            if baseline_job:
                assert client.put(f"/api/jobs/{baseline_job.id}", json={"title": "Hacked"}).status_code == 403
                assert client.delete(f"/api/jobs/{baseline_job.id}").status_code == 403

            # Retired legacy v2 endpoints are removed (404) & global admin endpoints blocked (403)
            assert client.get("/api/profile").status_code == 404
            assert client.get("/api/learning/resources").status_code == 404
            assert client.post("/api/jobs/seed").status_code == 403
            assert client.post("/api/taxonomy/skills", json={"canonical_name": "UnauthorizedSkill"}).status_code == 403
            assert client.post("/api/taxonomy/jobs/batch-extract-skills").status_code == 403

            # Authenticated export succeeds
            exp_resp = client.get("/api/exports/jobs?format=csv")
            assert exp_resp.status_code == 200

            # Admin allowlist grants sync access; non-admin remains blocked (403)
            assert client.post("/api/jobs/sync", json={"limit": 5, "dry_run": True}).status_code == 403
            with patch.object(settings, "ADMIN_EMAILS", {"sec_audit@example.com"}), patch(
                "app.api.jobs.sync_jpmc_jobs",
                return_value={
                    "total_found": 0,
                    "added": 0,
                    "updated": 0,
                    "unchanged": 0,
                    "stale": 0,
                    "jobs": [],
                    "message": "Dry run ok",
                },
            ):
                admin_sync = client.post("/api/jobs/sync", json={"limit": 5, "dry_run": True})
                assert admin_sync.status_code == 200

            # User can toggle daily email alerts on/off
            off_resp = client.put("/api/auth/alerts", json={"email_alerts_enabled": False})
            assert off_resp.status_code == 200
            assert off_resp.json()["email_alerts_enabled"] == 0
            on_resp = client.put("/api/auth/alerts", json={"email_alerts_enabled": True})
            assert on_resp.status_code == 200
            assert on_resp.json()["email_alerts_enabled"] == 1
            assert on_resp.json()["is_admin"] is False

            # 3. DB-backed AI rate limit survives memory clear
            db.query(AIUsageLog).filter(AIUsageLog.user_id == u_sec.id).delete()
            db.commit()
            with patch.object(settings, "AI_RATE_LIMIT_PER_HOUR", 2):
                check_ai_rate_limit(u_sec.id, db=db, endpoint="test")
                check_ai_rate_limit(u_sec.id, db=db, endpoint="test")
                _AI_CALL_TIMESTAMPS.clear()  # simulate container restart
                try:
                    check_ai_rate_limit(u_sec.id, db=db, endpoint="test")
                    assert False, "Expected HTTP 429 on 3rd AI call"
                except HTTPException as exc:
                    assert exc.status_code == 429

            # 4. Per-IP /api/auth/google burst guard returns 429
            _IP_REQUEST_WINDOWS.clear()
            _AUTH_IP_WINDOWS.clear()
            with patch.object(settings, "AUTH_IP_RATE_LIMIT_PER_MIN", 5):
                for _ in range(5):
                    r = client.post(
                        "/api/auth/google",
                        json={"credential": "invalid-google-jwt-credential"},
                        headers={"X-Forwarded-For": "203.0.113.99"},
                    )
                    assert r.status_code in (401, 503)
                blocked = client.post(
                    "/api/auth/google",
                    json={"credential": "invalid-google-jwt-credential"},
                    headers={"X-Forwarded-For": "203.0.113.99"},
                )
                assert blocked.status_code == 429
                assert blocked.headers.get("Retry-After") == "60"
    finally:
        _IP_REQUEST_WINDOWS.clear()
        _AUTH_IP_WINDOWS.clear()
        if u_sec:
            db.query(AIUsageLog).filter(AIUsageLog.user_id == u_sec.id).delete()
            db.query(User).filter(User.id == u_sec.id).delete()
            db.commit()
        db.close()
        if orig_override is not None:
            app.dependency_overrides[get_current_user] = orig_override


def test_delete_job_with_extracted_skills_and_scores():
    """Deleting a job with extracted JobSkill and UserJobAIScore rows must cascade cleanly without 500."""
    from app.models.entities import Company, JobSkill, Skill, UserJobAIScore

    init_db()
    db = SessionLocal()
    try:
        company = db.query(Company).filter(Company.name == "JPMorgan Chase").first()
        if not company:
            company = Company(name="JPMorgan Chase")
            db.add(company)
            db.flush()

        skill = db.query(Skill).filter(Skill.canonical_name == "Python").first()
        if not skill:
            skill = Skill(canonical_name="Python", category="Technical")
            db.add(skill)
            db.flush()

        job = JobListing(
            company_id=company.id,
            title="Test Delete Cascade Role",
            role_family="Family B: Analytics, Automation and AI",
            status="Discovered",
            original_description="Python SQL FastAPI role for cascade delete test.",
        )
        db.add(job)
        db.flush()

        db.add(JobSkill(job_id=job.id, skill_id=skill.id))
        local_user = db.query(User).first()
        if local_user:
            db.add(
                UserJobAIScore(
                    user_id=local_user.id,
                    job_id=job.id,
                    fit_score=75,
                    profile_hash="testhash",
                    model_used="gemini-3.8-flash",
                )
            )
        db.commit()
        job_id = job.id
    finally:
        db.close()

    resp = TestClient(app).delete(f"/api/jobs/{job_id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "deleted"

    db_verify = SessionLocal()
    try:
        assert db_verify.query(JobListing).filter(JobListing.id == job_id).first() is None
        assert db_verify.query(JobSkill).filter(JobSkill.job_id == job_id).count() == 0
        assert db_verify.query(UserJobAIScore).filter(UserJobAIScore.job_id == job_id).count() == 0
    finally:
        db_verify.close()


def test_admin_can_change_any_job_status_while_normal_user_cannot_modify_shared_jobs():
    """Admin can update status of any job globally; normal user cannot update/delete shared jobs."""
    from app.core.auth import get_current_user
    from app.models.entities import Company

    init_db()
    db = SessionLocal()
    orig_override = app.dependency_overrides.get(get_current_user)
    orig_auth_req = settings.AUTH_REQUIRED
    orig_admins = set(settings.ADMIN_EMAILS)
    admin_user = None
    normal_user = None
    shared_job_id = None
    custom_job_id = None

    try:
        company = db.query(Company).filter(Company.name == "JPMorgan Chase").first()
        if not company:
            company = Company(name="JPMorgan Chase")
            db.add(company)
            db.flush()

        admin_user = User(
            google_sub="admin-status-sub",
            email="admin-status@example.com",
            display_name="Admin User",
            is_local_dev=0,
        )
        normal_user = User(
            google_sub="normal-status-sub",
            email="normal-status@example.com",
            display_name="Normal User",
            is_local_dev=0,
        )
        db.add_all([admin_user, normal_user])
        db.flush()

        shared_job = JobListing(
            user_id=None,
            company_id=company.id,
            title="Shared Baseline Test Job",
            role_family="Family B: Analytics, Automation and AI",
            status="Discovered",
            original_description="Shared baseline description.",
        )
        custom_job = JobListing(
            user_id=normal_user.id,
            company_id=company.id,
            title="Normal User Custom Test Job",
            role_family="Family B: Analytics, Automation and AI",
            status="Available",
            original_description="User custom description.",
        )
        db.add_all([shared_job, custom_job])
        db.commit()
        shared_job_id = shared_job.id
        custom_job_id = custom_job.id

        settings.AUTH_REQUIRED = True
        settings.ADMIN_EMAILS = {"admin-status@example.com"}

        # 1. Normal user CANNOT change shared job status or delete shared job
        app.dependency_overrides[get_current_user] = lambda: normal_user
        client = TestClient(app)
        assert client.put(f"/api/jobs/{shared_job_id}", json={"status": "Available"}).status_code == 403
        assert client.delete(f"/api/jobs/{shared_job_id}").status_code == 403

        # Normal user CAN change their own custom job's status
        r_own = client.put(f"/api/jobs/{custom_job_id}", json={"status": "Archived"})
        assert r_own.status_code == 200
        assert r_own.json()["status"] == "Archived"

        # 2. Admin CAN change status of any job (shared AND user-owned) to any status
        app.dependency_overrides[get_current_user] = lambda: admin_user
        r_shared = client.put(f"/api/jobs/{shared_job_id}", json={"status": "Stale"})
        assert r_shared.status_code == 200
        assert r_shared.json()["status"] == "Stale"

        r_any = client.put(f"/api/jobs/{custom_job_id}", json={"status": "Available"})
        assert r_any.status_code == 200
        assert r_any.json()["status"] == "Available"
    finally:
        settings.AUTH_REQUIRED = orig_auth_req
        settings.ADMIN_EMAILS = orig_admins
        if orig_override is not None:
            app.dependency_overrides[get_current_user] = orig_override
        else:
            app.dependency_overrides.pop(get_current_user, None)
        for jid in (shared_job_id, custom_job_id):
            if jid is not None:
                db.query(JobListing).filter(JobListing.id == jid).delete()
        if admin_user and admin_user.id:
            db.query(User).filter(User.id == admin_user.id).delete()
        if normal_user and normal_user.id:
            db.query(User).filter(User.id == normal_user.id).delete()
        db.commit()
        db.close()
