"""Career records: independent entities, attributable evidence, and revision checks."""
import hashlib
import json
import sqlite3
from datetime import date, datetime, timezone
from typing import Annotated, Literal
from uuid import uuid4

from flask import Blueprint, jsonify, request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from . import db
from .resume.facts import facts_from_structured

Text = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, max_length=2000)]
Name = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=120)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(default=0, ge=0, strict=True)


class UserProfile(Input):
    display_name: Text = ""
    headline: Text = ""
    city: Text = ""
    stage: Literal["", "student", "graduate", "employed", "transition"] = ""
    summary: Text = ""


class ProfileEntry(Input):
    kind: Literal["education", "experience", "certificate", "interest", "preference"]
    title: Name
    description: Text = ""


class UserSkill(Input):
    name: Name
    category: Text = ""


class SkillEvidence(Input):
    skill_id: Name
    kind: Literal["self_report", "experience_support"]
    title: Name
    description: Text = ""
    url: Text = ""


class CareerGoal(Input):
    title: Name
    target_date: date | None = None
    status: Literal["active", "completed", "paused"] = "active"
    description: Text = ""


class AssessmentResult(Input):
    test: Literal["mbti", "holland", "deep", "friends", "insideout", "sbti"]
    result: Name
    completed_at: datetime


class AssessmentImport(BaseModel):
    model_config = ConfigDict(extra="forbid")
    records: list[AssessmentResult] = Field(max_length=50)


class ResumeVersion(Input):
    """Metadata references an existing upload; files remain owned by resume service."""
    document_id: Name
    name: Name


MODELS = {"profile": UserProfile, "entries": ProfileEntry, "skills": UserSkill,
          "evidence": SkillEvidence, "goals": CareerGoal, "assessments": AssessmentResult}
TABLES = {"profile": "career_profiles", "entries": "career_entries", "skills": "career_skills",
          "evidence": "career_evidence", "goals": "career_goals", "assessments": "career_assessments",
          "resumes": "career_resumes"}
LEVELS = {"self_report": "用户自述", "experience_support": "经历支持",
          "artifact_verified": "成果验证", "assessed": "实际评估"}

EVIDENCE_SOURCE_TYPES = {"resume", "interview", "growth_task", "job_jd", "application_outcome", "user_self_report"}
VERIFICATION_STATUSES = {"self_reported", "artifact_verified", "verification_failed", "expired", "withdrawn"}
CAPABILITY_STATUSES = {"supported", "partial", "evidence_missing", "confirmed_gap", "unknown"}
REVISION_STATUSES = {"proposed", "confirmed", "rejected"}


def init_schema(conn):
    # JSON is used only for an immutable per-entity audit snapshot, never the live profile.
    common = """id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
        source_type TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1"""
    columns = {
        "profile": "display_name TEXT NOT NULL, headline TEXT NOT NULL, city TEXT NOT NULL, stage TEXT NOT NULL, summary TEXT NOT NULL, UNIQUE(owner)",
        "entries": "kind TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL",
        "skills": "name TEXT NOT NULL, category TEXT NOT NULL, name_key TEXT NOT NULL, UNIQUE(owner, name_key), UNIQUE(owner, id)",
        "evidence": """skill_id TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('self_report','experience_support','artifact_verified','assessed')),
            title TEXT NOT NULL, description TEXT NOT NULL, url TEXT NOT NULL,
            FOREIGN KEY(owner,skill_id) REFERENCES career_skills(owner,id) ON DELETE CASCADE""",
        "goals": "title TEXT NOT NULL, target_date TEXT, status TEXT NOT NULL, description TEXT NOT NULL",
        "assessments": "test TEXT NOT NULL, result TEXT NOT NULL, completed_at TEXT NOT NULL",
        "resumes": "document_id TEXT NOT NULL, name TEXT NOT NULL, uploaded_at TEXT NOT NULL, status TEXT NOT NULL, UNIQUE(owner,document_id)",
    }
    for key, table in TABLES.items():
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} ({common}, {columns[key]})")
        conn.execute(f"CREATE INDEX IF NOT EXISTS {table}_owner ON {table}(owner)")
    goal_cols = {row[1] for row in conn.execute("PRAGMA table_info(career_goals)")}
    if "constraints_json" not in goal_cols:
        conn.execute("ALTER TABLE career_goals ADD COLUMN constraints_json TEXT NOT NULL DEFAULT '{}'")
    if "version" not in goal_cols:
        conn.execute("ALTER TABLE career_goals ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
    conn.execute("""CREATE TABLE IF NOT EXISTS career_revisions (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
        entity_type TEXT NOT NULL, entity_id TEXT NOT NULL, version INTEGER NOT NULL,
        action TEXT NOT NULL, snapshot TEXT NOT NULL, created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS career_revision_owner ON career_revisions(owner,entity_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS career_evidence_refs (
        id TEXT PRIMARY KEY,
        owner TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
        source_type TEXT NOT NULL CHECK(source_type IN ('resume','interview','growth_task','job_jd','application_outcome','user_self_report')),
        source_id TEXT NOT NULL DEFAULT '',
        source_version TEXT NOT NULL DEFAULT '',
        quote TEXT NOT NULL DEFAULT '',
        verification_status TEXT NOT NULL DEFAULT 'self_reported'
            CHECK(verification_status IN ('self_reported','artifact_verified','verification_failed','expired','withdrawn')),
        target TEXT NOT NULL DEFAULT '',
        requirement TEXT NOT NULL DEFAULT '',
        metadata_json TEXT NOT NULL DEFAULT '{}',
        needs_review INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS career_evidence_refs_owner ON career_evidence_refs(owner, updated_at DESC)")
    conn.execute("""CREATE TABLE IF NOT EXISTS career_findings (
        id TEXT PRIMARY KEY,
        owner TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
        target TEXT NOT NULL DEFAULT '',
        requirement TEXT NOT NULL DEFAULT '',
        capability_status TEXT NOT NULL DEFAULT 'unknown'
            CHECK(capability_status IN ('supported','partial','evidence_missing','confirmed_gap','unknown')),
        personal_evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        job_evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        rationale TEXT NOT NULL DEFAULT '',
        needs_review INTEGER NOT NULL DEFAULT 0,
        review_reason TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS career_findings_owner ON career_findings(owner, target, requirement)")
    conn.execute("""CREATE TABLE IF NOT EXISTS career_decision_revisions (
        id TEXT PRIMARY KEY,
        owner TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
        goal_id TEXT NOT NULL DEFAULT '',
        old_version INTEGER NOT NULL DEFAULT 1,
        new_version INTEGER NOT NULL DEFAULT 1,
        trigger_event TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        diff_json TEXT NOT NULL DEFAULT '{}',
        confirmation_status TEXT NOT NULL DEFAULT 'proposed'
            CHECK(confirmation_status IN ('proposed','confirmed','rejected')),
        created_at TEXT NOT NULL,
        confirmed_at TEXT NOT NULL DEFAULT '')""")
    conn.execute("CREATE INDEX IF NOT EXISTS career_decision_revisions_owner ON career_decision_revisions(owner, created_at DESC)")


class CareerError(Exception):
    def __init__(self, message, status=400):
        self.message, self.status = message, status


def now():
    return datetime.now(timezone.utc).isoformat()


def stable_id(owner, key, source):
    return hashlib.sha256(f"{owner}\0{key}\0{source}".encode()).hexdigest()[:32]


def audit(conn, key, row, action):
    conn.execute("INSERT INTO career_revisions VALUES (?,?,?,?,?,?,?,?)", (
        uuid4().hex, row["owner"], key, row["id"], row["version"], action,
        json.dumps(dict(row), ensure_ascii=False), now()))


def save_record(owner, key, payload, entity_id=None, *, source_type="manual", source_ref="", conn=None):
    conn = conn if conn is not None else db._get_conn()
    table = TABLES[key]
    old = conn.execute(f"SELECT * FROM {table} WHERE owner=? AND id=?", (owner, entity_id)).fetchone() if entity_id else None
    if entity_id and not old:
        raise CareerError("记录不存在。", 404)
    if old and old["source_type"] != "manual":
        raise CareerError("来源记录请在原模块维护。", 409)
    fields = MODELS[key].model_validate(payload).model_dump(mode="json")
    version = fields.pop("version")
    if old and old["version"] != version:
        raise CareerError("这条记录已更新，请刷新后再编辑。", 409)
    if key == "skills":
        fields["name_key"] = fields["name"].casefold()
        duplicate = conn.execute("SELECT id FROM career_skills WHERE owner=? AND name_key=?", (owner, fields["name_key"])).fetchone()
        if duplicate and (not old or duplicate["id"] != entity_id):
            raise CareerError("该技能已存在，请为已有技能补充证据。", 409)
    if key == "evidence":
        if not conn.execute("SELECT 1 FROM career_skills WHERE owner=? AND id=?", (owner, fields["skill_id"])).fetchone():
            raise CareerError("关联技能不存在。", 404)
        if fields["url"]:
            from urllib.parse import urlsplit
            try:
                parsed = urlsplit(fields["url"])
                valid = parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password
            except ValueError:
                valid = False
            if not valid:
                raise CareerError("证据链接须为有效的 HTTP 或 HTTPS 地址。")
        if fields["kind"] == "experience_support" and not fields["description"]:
            raise CareerError("请描述具体经历与本人完成的工作。")
    stamp = now()
    row = {"id": old["id"] if old else uuid4().hex, "owner": owner,
           "source_type": old["source_type"] if old else source_type,
           "source_ref": old["source_ref"] if old else source_ref,
           "created_at": old["created_at"] if old else stamp, "updated_at": stamp,
           "version": version + 1 if old else 1, **fields}
    if old:
        columns = [name for name in row if name not in {"id", "owner", "created_at"}]
        cursor = conn.execute(f"UPDATE {table} SET {','.join(name+'=?' for name in columns)} WHERE owner=? AND id=? AND version=?",
                              [row[name] for name in columns] + [owner, entity_id, version])
        if cursor.rowcount != 1:
            raise CareerError("这条记录已更新，请刷新后再编辑。", 409)
    else:
        conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", list(row.values()))
    audit(conn, key, row, "update" if old else "create")
    return row


def imported(conn, owner, key, source_ref, fields, source_type):
    stamp = now()
    row = {"id": stable_id(owner, key, source_ref), "owner": owner, "source_type": source_type,
           "source_ref": source_ref, "created_at": stamp, "updated_at": stamp, "version": 1, **fields}
    cursor = conn.execute(f"INSERT OR IGNORE INTO {TABLES[key]} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", list(row.values()))
    return row["id"] if cursor.rowcount else None


def sync_sources(owner, state):
    """Idempotent migration from existing source modules; never infer capability."""
    conn = db._get_conn()
    resume = state.get("resume_profile") if isinstance(state.get("resume_profile"), dict) else {}
    history = state.get("resume_versions") if isinstance(state.get("resume_versions"), list) else []
    versions = [*history, resume]
    with conn:
        valid_ids = []
        for item in versions:
            if not isinstance(item, dict) or not isinstance(item.get("document_id"), str) or not item["document_id"]:
                continue
            document_id = item["document_id"]
            valid_ids.append(document_id)
            imported(conn, owner, "resumes", document_id, {
                "document_id": document_id, "name": str(item.get("original_file_name") or item.get("file_name") or "简历")[:120],
                "uploaded_at": str(item.get("uploaded_at") or ""), "status": str(item.get("status") or "archived")}, "resume")
            status = str(item.get("status") or "archived")
            conn.execute("UPDATE career_resumes SET status=?,updated_at=?,version=version+1 WHERE owner=? AND document_id=? AND status<>?", (
                status, now(), owner, document_id, status))
        # Source deletion propagates to every derived record, including old versions.
        records = conn.execute("SELECT document_id FROM career_resumes WHERE owner=?", (owner,)).fetchall()
        for record in records:
            if record["document_id"] not in valid_ids:
                reference = "resume:" + record["document_id"]
                for key in ("entries", "evidence"):
                    conn.execute(f"DELETE FROM {TABLES[key]} WHERE owner=? AND source_type='resume' AND source_ref LIKE ?", (owner, reference + ":%"))
                conn.execute("DELETE FROM career_resumes WHERE owner=? AND document_id=?", (owner, record["document_id"]))
        if isinstance(resume.get("document_id"), str) and resume["document_id"]:
            doc = "resume:" + resume["document_id"]
            facts = facts_from_structured(resume.get("structured_resume") or {})
            for fact in facts:
                ref = f"{doc}:" + stable_id(owner, fact["key"], fact["subject"] + fact["value"])
                if fact["key"] == "skill":
                    name = fact["subject"]
                    imported(conn, owner, "skills", name.casefold(), {"name": name, "name_key": name.casefold(), "category": ""}, "resume")
                    skill = conn.execute("SELECT id FROM career_skills WHERE owner=? AND name_key=?", (owner, name.casefold())).fetchone()
                    imported(conn, owner, "evidence", ref, {"skill_id": skill["id"], "kind": "self_report",
                        "title": "简历中列出的技能", "description": "简历字段：" + fact["evidence"]["field"], "url": ""}, "resume")
                else:
                    kind = "experience" if fact["key"] == "experience" else "education"
                    imported(conn, owner, "entries", ref, {"kind": kind, "title": fact["subject"] if kind == "experience" else {"major": "专业", "education": "学历", "graduation": "毕业时间"}[fact["key"]],
                        "description": fact["value"]}, "resume")
        # Remove only imported skill shells whose final evidence has been forgotten.
        conn.execute("DELETE FROM career_skills WHERE owner=? AND source_type='resume' AND NOT EXISTS (SELECT 1 FROM career_evidence WHERE career_evidence.skill_id=career_skills.id)", (owner,))
        hub = state.get("assessment_hub") if isinstance(state.get("assessment_hub"), dict) else {}
        for test in ("mbti", "holland"):
            scope = hub.get(test) if isinstance(hub.get(test), dict) else {}
            runs = scope.get("historyRuns", scope.get("history_runs", []))
            for run in runs if isinstance(runs, list) else []:
                if not isinstance(run, dict):
                    continue
                result = run.get("displayType") if test == "mbti" else run.get("code")
                completed = run.get("recordedAt")
                if result and isinstance(completed, (int, float)) and 0 < completed < 253402300799000:
                    imported(conn, owner, "assessments", f"{test}:{completed}", {"test": test,
                        "result": str(result)[:120], "completed_at": datetime.fromtimestamp(completed / 1000, timezone.utc).isoformat()}, "assessment")


def snapshot(owner):
    conn = db._get_conn()
    result = {}
    for key, table in TABLES.items():
        rows = [dict(row) for row in conn.execute(f"SELECT * FROM {table} WHERE owner=? ORDER BY updated_at DESC,id", (owner,))]
        result[key] = rows[0] if key == "profile" and rows else None if key == "profile" else rows
    for skill in result["skills"]:
        evidence = [item for item in result["evidence"] if item["skill_id"] == skill["id"]]
        skill["evidence_level"] = max((item["kind"] for item in evidence), key=lambda value: list(LEVELS).index(value), default="self_report")
        skill["evidence_count"] = len(evidence)
    result["evidence_levels"] = LEVELS
    return result


def _safe_json_loads(raw, default):
    if not raw:
        return default
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, ValueError):
        return default


def _deserialize_evidence_row(row):
    item = dict(row)
    item["metadata"] = _safe_json_loads(item.get("metadata_json"), {})
    item["needs_review"] = bool(item.get("needs_review"))
    return item


def _deserialize_finding_row(row):
    item = dict(row)
    item["personal_evidence_ids"] = _safe_json_loads(item.get("personal_evidence_ids_json"), [])
    item["job_evidence_ids"] = _safe_json_loads(item.get("job_evidence_ids_json"), [])
    item["needs_review"] = bool(item.get("needs_review"))
    return item


def _deserialize_revision_row(row):
    item = dict(row)
    item["evidence_ids"] = _safe_json_loads(item.get("evidence_ids_json"), [])
    item["diff"] = _safe_json_loads(item.get("diff_json"), {})
    return item


def record_career_evidence(
    owner,
    *,
    source_type,
    source_id,
    quote,
    verification_status="self_reported",
    target="",
    requirement="",
    source_version="",
    metadata=None,
    conn=None,
):
    if source_type not in EVIDENCE_SOURCE_TYPES:
        raise CareerError("无效的证据来源类型。")
    if verification_status not in VERIFICATION_STATUSES:
        raise CareerError("无效的证据核验状态。")
    clean_quote = str(quote or "").strip()[:4000]
    clean_source_id = str(source_id or "").strip()[:200]
    if not clean_quote and not clean_source_id:
        raise CareerError("请提供证据原文或来源标识。")
    stamp = now()
    evidence_id = uuid4().hex
    meta_json = json.dumps(metadata if isinstance(metadata, dict) else {}, ensure_ascii=False)
    own_conn = conn is None
    conn = conn if conn is not None else db._get_conn()
    params = (
        evidence_id,
        owner,
        source_type,
        clean_source_id,
        str(source_version or "").strip()[:80],
        clean_quote,
        verification_status,
        str(target or "").strip()[:200],
        str(requirement or "").strip()[:300],
        meta_json,
        1 if verification_status in {"expired", "withdrawn", "verification_failed"} else 0,
        stamp,
        stamp,
    )
    if own_conn:
        with conn:
            conn.execute(
                """INSERT INTO career_evidence_refs
                   (id, owner, source_type, source_id, source_version, quote, verification_status,
                    target, requirement, metadata_json, needs_review, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                params,
            )
    else:
        conn.execute(
            """INSERT INTO career_evidence_refs
               (id, owner, source_type, source_id, source_version, quote, verification_status,
                target, requirement, metadata_json, needs_review, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            params,
        )
    row = conn.execute("SELECT * FROM career_evidence_refs WHERE owner=? AND id=?", (owner, evidence_id)).fetchone()
    return _deserialize_evidence_row(row)


def list_career_evidence(
    owner,
    *,
    target=None,
    requirement=None,
    source_type=None,
    verification_status=None,
    include_withdrawn=True,
    limit=100,
    conn=None,
):
    conn = conn if conn is not None else db._get_conn()
    clauses = ["owner=?"]
    params = [owner]
    if target:
        clauses.append("target=?")
        params.append(str(target).strip())
    if requirement:
        clauses.append("requirement=?")
        params.append(str(requirement).strip())
    if source_type:
        clauses.append("source_type=?")
        params.append(str(source_type).strip())
    if verification_status:
        clauses.append("verification_status=?")
        params.append(str(verification_status).strip())
    elif not include_withdrawn:
        clauses.append("verification_status NOT IN ('withdrawn','expired')")
    params.append(max(1, min(int(limit), 500)))
    rows = conn.execute(
        f"SELECT * FROM career_evidence_refs WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC, id DESC LIMIT ?",
        params,
    ).fetchall()
    return [_deserialize_evidence_row(row) for row in rows]


def withdraw_career_evidence(owner, evidence_id, reason="", *, status="withdrawn", conn=None, tracker_state=None):
    if status not in {"withdrawn", "expired"}:
        raise CareerError("撤回状态仅支持 withdrawn 或 expired。")
    own_conn = conn is None
    conn = conn if conn is not None else db._get_conn()
    row = conn.execute("SELECT * FROM career_evidence_refs WHERE owner=? AND id=?", (owner, evidence_id)).fetchone()
    if not row:
        raise CareerError("证据记录不存在。", 404)
    clean_reason = str(reason or "").strip()[:500]
    review_text = (
        f"关联证据 {evidence_id} 已{'过期' if status == 'expired' else '撤回'}"
        + (f"：{clean_reason}" if clean_reason else "")
    )
    meta = _safe_json_loads(row["metadata_json"], {})
    meta["withdraw_reason"] = clean_reason
    meta["withdrawn_at"] = now()
    stamp = now()
    affected_findings = []

    def _apply(active_conn):
        active_conn.execute(
            """UPDATE career_evidence_refs
               SET verification_status=?, needs_review=1, metadata_json=?, updated_at=?
               WHERE owner=? AND id=?""",
            (status, json.dumps(meta, ensure_ascii=False), stamp, owner, evidence_id),
        )
        finding_rows = active_conn.execute(
            "SELECT * FROM career_findings WHERE owner=?", (owner,)
        ).fetchall()
        for frow in finding_rows:
            p_ids = _safe_json_loads(frow["personal_evidence_ids_json"], [])
            j_ids = _safe_json_loads(frow["job_evidence_ids_json"], [])
            if evidence_id in p_ids or evidence_id in j_ids:
                active_conn.execute(
                    """UPDATE career_findings
                       SET needs_review=1, review_reason=?, updated_at=?
                       WHERE owner=? AND id=?""",
                    (review_text, stamp, owner, frow["id"]),
                )
                updated_frow = active_conn.execute(
                    "SELECT * FROM career_findings WHERE owner=? AND id=?", (owner, frow["id"])
                ).fetchone()
                affected_findings.append(_deserialize_finding_row(updated_frow))

    if own_conn:
        with conn:
            _apply(conn)
    else:
        _apply(conn)

    # Propagate needs_review to affected tracker tasks without deleting user progress.
    affected_tasks = []
    try:
        from services.user_state import _load_user_state, _save_user_state, APP_DATA_LOCK

        ev_req = str(row["requirement"] or "").strip().lower()
        with APP_DATA_LOCK:
            state = tracker_state if tracker_state is not None else _load_user_state(owner)
            report_state = state.get("career_report") if isinstance(state.get("career_report"), dict) else None
            tracker = report_state.get("tracker") if isinstance(report_state, dict) and isinstance(report_state.get("tracker"), dict) else None
            plan_items = tracker.get("plan_items") if isinstance(tracker, dict) and isinstance(tracker.get("plan_items"), list) else None
            changed = False
            if plan_items is not None:
                for item in plan_items:
                    if not isinstance(item, dict):
                        continue
                    item_ev_ids = item.get("evidence_ids") if isinstance(item.get("evidence_ids"), list) else []
                    item_req = str(item.get("requirement") or "").strip().lower()
                    linked = (
                        evidence_id in item_ev_ids
                        or str(item.get("evidence_id") or "") == evidence_id
                        or (ev_req and item_req and (ev_req == item_req or ev_req in item_req))
                    )
                    if linked:
                        item["needs_review"] = True
                        item["review_reason"] = review_text
                        changed = True
                        affected_tasks.append({
                            "id": str(item.get("id") or ""),
                            "title": str(item.get("title") or ""),
                            "status": str(item.get("status") or "pending"),
                            "needs_review": True,
                            "review_reason": review_text,
                        })
                if changed and tracker_state is None:
                    _save_user_state(owner, state)
    except Exception:
        pass

    return {
        "evidence_id": evidence_id,
        "verification_status": status,
        "reason": clean_reason,
        "affected_findings": affected_findings,
        "affected_tasks": affected_tasks,
    }


def upsert_career_finding(
    owner,
    *,
    target,
    requirement,
    capability_status="unknown",
    personal_evidence_ids=None,
    job_evidence_ids=None,
    rationale="",
    needs_review=False,
    review_reason="",
    finding_id=None,
    conn=None,
):
    if capability_status not in CAPABILITY_STATUSES:
        raise CareerError("无效的能力状态。")
    clean_target = str(target or "").strip()[:200]
    clean_req = str(requirement or "").strip()[:300]
    if not clean_req:
        raise CareerError("请提供能力或岗位要求描述。")
    p_ids = [str(x).strip() for x in (personal_evidence_ids or []) if str(x).strip()]
    j_ids = [str(x).strip() for x in (job_evidence_ids or []) if str(x).strip()]
    stamp = now()
    own_conn = conn is None
    conn = conn if conn is not None else db._get_conn()

    def _apply(active_conn):
        existing = None
        if finding_id:
            existing = active_conn.execute(
                "SELECT id FROM career_findings WHERE owner=? AND id=?", (owner, finding_id)
            ).fetchone()
        if not existing:
            existing = active_conn.execute(
                "SELECT id FROM career_findings WHERE owner=? AND target=? AND requirement=?",
                (owner, clean_target, clean_req),
            ).fetchone()
        if existing:
            fid = existing["id"]
            active_conn.execute(
                """UPDATE career_findings
                   SET target=?, requirement=?, capability_status=?,
                       personal_evidence_ids_json=?, job_evidence_ids_json=?,
                       rationale=?, needs_review=?, review_reason=?, updated_at=?
                   WHERE owner=? AND id=?""",
                (
                    clean_target,
                    clean_req,
                    capability_status,
                    json.dumps(p_ids, ensure_ascii=False),
                    json.dumps(j_ids, ensure_ascii=False),
                    str(rationale or "").strip()[:2000],
                    1 if needs_review else 0,
                    str(review_reason or "").strip()[:500],
                    stamp,
                    owner,
                    fid,
                ),
            )
            return fid
        fid = str(finding_id or uuid4().hex)
        active_conn.execute(
            """INSERT INTO career_findings
               (id, owner, target, requirement, capability_status,
                personal_evidence_ids_json, job_evidence_ids_json,
                rationale, needs_review, review_reason, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                fid,
                owner,
                clean_target,
                clean_req,
                capability_status,
                json.dumps(p_ids, ensure_ascii=False),
                json.dumps(j_ids, ensure_ascii=False),
                str(rationale or "").strip()[:2000],
                1 if needs_review else 0,
                str(review_reason or "").strip()[:500],
                stamp,
            ),
        )
        return fid

    if own_conn:
        with conn:
            fid = _apply(conn)
    else:
        fid = _apply(conn)
    row = conn.execute("SELECT * FROM career_findings WHERE owner=? AND id=?", (owner, fid)).fetchone()
    return _deserialize_finding_row(row)


def list_career_findings(owner, target=None, *, only_needs_review=False, limit=100, conn=None):
    conn = conn if conn is not None else db._get_conn()
    clauses = ["owner=?"]
    params = [owner]
    if target:
        clauses.append("target=?")
        params.append(str(target).strip())
    if only_needs_review:
        clauses.append("needs_review=1")
    params.append(max(1, min(int(limit), 500)))
    rows = conn.execute(
        f"SELECT * FROM career_findings WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC, id DESC LIMIT ?",
        params,
    ).fetchall()
    return [_deserialize_finding_row(row) for row in rows]


def record_decision_revision(
    owner,
    *,
    goal_id="",
    old_version=1,
    new_version=2,
    trigger_event="",
    reason="",
    evidence_ids=None,
    diff=None,
    confirmation_status="proposed",
    conn=None,
):
    if confirmation_status not in REVISION_STATUSES:
        raise CareerError("无效的变更确认状态。")
    stamp = now()
    revision_id = uuid4().hex
    ev_ids = [str(x).strip() for x in (evidence_ids or []) if str(x).strip()]
    diff_obj = diff if isinstance(diff, dict) else {}
    confirmed_at = stamp if confirmation_status in {"confirmed", "rejected"} else ""
    own_conn = conn is None
    conn = conn if conn is not None else db._get_conn()
    params = (
        revision_id,
        owner,
        str(goal_id or "").strip()[:120],
        int(old_version),
        int(new_version),
        str(trigger_event or "").strip()[:120],
        str(reason or "").strip()[:2000],
        json.dumps(ev_ids, ensure_ascii=False),
        json.dumps(diff_obj, ensure_ascii=False),
        confirmation_status,
        stamp,
        confirmed_at,
    )
    if own_conn:
        with conn:
            conn.execute(
                """INSERT INTO career_decision_revisions
                   (id, owner, goal_id, old_version, new_version, trigger_event, reason,
                    evidence_ids_json, diff_json, confirmation_status, created_at, confirmed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                params,
            )
    else:
        conn.execute(
            """INSERT INTO career_decision_revisions
               (id, owner, goal_id, old_version, new_version, trigger_event, reason,
                evidence_ids_json, diff_json, confirmation_status, created_at, confirmed_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            params,
        )
    row = conn.execute("SELECT * FROM career_decision_revisions WHERE owner=? AND id=?", (owner, revision_id)).fetchone()
    return _deserialize_revision_row(row)


def get_decision_revision(owner, revision_id, *, conn=None):
    conn = conn if conn is not None else db._get_conn()
    row = conn.execute(
        "SELECT * FROM career_decision_revisions WHERE owner=? AND id=?", (owner, revision_id)
    ).fetchone()
    return _deserialize_revision_row(row) if row else None


def list_decision_revisions(owner, *, goal_id=None, confirmation_status=None, limit=50, conn=None):
    conn = conn if conn is not None else db._get_conn()
    clauses = ["owner=?"]
    params = [owner]
    if goal_id:
        clauses.append("goal_id=?")
        params.append(str(goal_id).strip())
    if confirmation_status:
        clauses.append("confirmation_status=?")
        params.append(str(confirmation_status).strip())
    params.append(max(1, min(int(limit), 200)))
    rows = conn.execute(
        f"SELECT * FROM career_decision_revisions WHERE {' AND '.join(clauses)} ORDER BY created_at DESC, id DESC LIMIT ?",
        params,
    ).fetchall()
    return [_deserialize_revision_row(row) for row in rows]


def confirm_decision_revision(owner, revision_id, status="confirmed", *, conn=None):
    if status not in {"confirmed", "rejected"}:
        raise CareerError("确认状态仅支持 confirmed 或 rejected。")
    own_conn = conn is None
    conn = conn if conn is not None else db._get_conn()
    existing = conn.execute(
        "SELECT * FROM career_decision_revisions WHERE owner=? AND id=?", (owner, revision_id)
    ).fetchone()
    if not existing:
        raise CareerError("规划变更记录不存在。", 404)
    stamp = now()
    if own_conn:
        with conn:
            conn.execute(
                """UPDATE career_decision_revisions
                   SET confirmation_status=?, confirmed_at=?
                   WHERE owner=? AND id=?""",
                (status, stamp, owner, revision_id),
            )
    else:
        conn.execute(
            """UPDATE career_decision_revisions
               SET confirmation_status=?, confirmed_at=?
               WHERE owner=? AND id=?""",
            (status, stamp, owner, revision_id),
        )
    row = conn.execute(
        "SELECT * FROM career_decision_revisions WHERE owner=? AND id=?", (owner, revision_id)
    ).fetchone()
    return _deserialize_revision_row(row)


def create_blueprint(login_required, current_user, state_provider, memory_provider=None):
    blueprint = Blueprint("career", __name__)

    @blueprint.after_request
    def private(response):
        response.headers["Cache-Control"] = "no-store"
        response.vary.add("Cookie")
        return response

    @blueprint.errorhandler(CareerError)
    def handle_error(error):
        return jsonify(message=error.message), error.status

    @blueprint.errorhandler(ValidationError)
    def handle_validation(error):
        return jsonify(message="请检查必填内容、日期和字段长度。", fields=[".".join(map(str, item["loc"])) for item in error.errors()]), 400

    @blueprint.errorhandler(sqlite3.IntegrityError)
    def handle_conflict(error):
        return jsonify(message="记录已存在或关联资料已更新，请刷新后重试。"), 409

    @blueprint.route("/api/career-profile", methods=["GET"])
    @login_required
    def get_profile():
        owner = current_user()["username"]
        sync_sources(owner, state_provider(owner))
        result = snapshot(owner)
        # Read current memory live, so removal/correction is immediately respected.
        result["memories"] = memory_provider(owner) if memory_provider else []
        return jsonify(data=result)

    @blueprint.route("/api/career-profile/<key>", methods=["POST", "PUT"])
    @blueprint.route("/api/career-profile/<key>/<entity_id>", methods=["PUT", "DELETE"])
    @login_required
    def mutate(key, entity_id=None):
        if key not in MODELS:
            raise CareerError("未知的档案记录。", 404)
        owner = current_user()["username"]
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise CareerError("请求必须是 JSON 对象。")
        conn = db._get_conn()
        with conn:
            if key == "profile" and not entity_id:
                existing = conn.execute("SELECT id FROM career_profiles WHERE owner=?", (owner,)).fetchone()
                entity_id = existing["id"] if existing else None
            if request.method == "DELETE":
                if not entity_id:
                    raise CareerError("缺少记录标识。")
                row = conn.execute(f"SELECT * FROM {TABLES[key]} WHERE owner=? AND id=?", (owner, entity_id)).fetchone()
                if not row:
                    raise CareerError("记录不存在。", 404)
                if row["source_type"] != "manual":
                    raise CareerError("来源记录请在原模块维护。", 409)
                if payload.get("version") != row["version"]:
                    raise CareerError("记录已更新，请刷新后再操作。", 409)
                if key == "skills":
                    linked = conn.execute("SELECT * FROM career_evidence WHERE owner=? AND skill_id=?", (owner, entity_id)).fetchall()
                    if any(item["source_type"] != "manual" for item in linked):
                        raise CareerError("该技能仍有简历来源，请先在简历模块移除来源，或仅移除本人补充的证据。", 409)
                    for item in linked:
                        audit(conn, "evidence", item, "delete")
                audit(conn, key, row, "delete")
                conn.execute(f"DELETE FROM {TABLES[key]} WHERE owner=? AND id=?", (owner, entity_id))
                return jsonify(message="记录已移除。")
            row = save_record(owner, key, payload, entity_id, conn=conn)
        return jsonify(data=row)

    @blueprint.route("/api/career-profile/history/<entity_id>")
    @login_required
    def history(entity_id):
        rows = db._get_conn().execute("SELECT entity_type,version,action,created_at,snapshot FROM career_revisions WHERE owner=? AND entity_id=? ORDER BY created_at DESC LIMIT 50", (current_user()["username"], entity_id)).fetchall()
        return jsonify(data=[{**dict(row), "snapshot": json.loads(row["snapshot"])} for row in rows])

    @blueprint.route("/api/career-profile/assessment-import", methods=["POST"])
    @login_required
    def import_assessments():
        body = AssessmentImport.model_validate(request.get_json(silent=True))
        owner = current_user()["username"]
        conn = db._get_conn()
        with conn:
            for record in body.records:
                if record.completed_at.tzinfo is None:
                    raise CareerError("测评完成时间须包含时区。")
                completed = record.completed_at.astimezone(timezone.utc)
                fields = record.model_dump(mode="json", exclude={"version"})
                fields["completed_at"] = completed.isoformat()
                imported(conn, owner, "assessments", f"{record.test}:{int(completed.timestamp() * 1000)}", fields, "local_assessment")
        return jsonify(message="测评记录已同步。")

    @blueprint.route("/api/career/evidence", methods=["GET", "POST"])
    @login_required
    def career_evidence_collection():
        owner = current_user()["username"]
        if request.method == "GET":
            items = list_career_evidence(
                owner,
                target=request.args.get("target") or None,
                requirement=request.args.get("requirement") or None,
                source_type=request.args.get("source_type") or None,
                verification_status=request.args.get("verification_status") or None,
            )
            return jsonify(data=items)
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise CareerError("请求必须是 JSON 对象。")
        if payload.get("verification_status", "self_reported") != "self_reported":
            raise CareerError("手动录入只能登记用户自述。成果核验请通过成长任务。")
        if not str(payload.get("quote") or "").strip():
            raise CareerError("请填写自述内容。")
        record = record_career_evidence(
            owner,
            source_type="user_self_report",
            source_id="",
            quote=str(payload.get("quote") or "").strip(),
            target=str(payload.get("target") or "").strip(),
            requirement=str(payload.get("requirement") or "").strip(),
        )
        return jsonify(data=record), 201

    @blueprint.route("/api/career/evidence/<evidence_id>/withdraw", methods=["POST"])
    @login_required
    def career_evidence_withdraw(evidence_id):
        owner = current_user()["username"]
        payload = request.get_json(silent=True)
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            raise CareerError("请求必须是 JSON 对象。")
        result = withdraw_career_evidence(
            owner,
            evidence_id,
            reason=str(payload.get("reason") or "").strip(),
            status=str(payload.get("status") or "withdrawn").strip(),
        )
        return jsonify(data=result)

    @blueprint.route("/api/career/revisions", methods=["GET"])
    @login_required
    def career_revisions_list():
        owner = current_user()["username"]
        revisions = list_decision_revisions(
            owner,
            goal_id=request.args.get("goal_id") or None,
            confirmation_status=request.args.get("confirmation_status") or None,
        )
        return jsonify(data=revisions)

    return blueprint
