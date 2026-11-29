"""SQLite-backed LLM token usage & latency audit ledger."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
import time

from . import db

_CURRENT_FEATURE = ContextVar("llm_audit_feature", default="general")
_TABLE_READY = False

FEATURE_LABELS = {
    "career_chat": "AI 生涯助手",
    "chat_memory": "助手记忆整理",
    "chat_resume_extract": "助手简历读取",
    "career_report": "多智能体规划报告",
    "job_deep_eval": "岗位深度评估",
    "resume_rewrite": "岗位简历改写",
    "greeting_edit": "打招呼语微调",
    "interview_prep": "岗位面试押题",
    "resume_grill": "考官拷打",
    "resume_grill_synth": "拷打干货回写",
    "general": "通用模型调用",
}


def feature_label(feature):
    key = str(feature or "general").strip()
    return FEATURE_LABELS.get(key, key or "通用模型调用")


def _ensure_table(conn):
    global _TABLE_READY
    if _TABLE_READY:
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS llm_usage_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model TEXT NOT NULL DEFAULT '',
            feature TEXT NOT NULL DEFAULT 'general',
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            latency_ms REAL NOT NULL DEFAULT 0,
            ok INTEGER NOT NULL DEFAULT 1,
            error_type TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_usage_created ON llm_usage_logs(created_at)")
    _TABLE_READY = True


@contextmanager
def track_feature(feature_name):
    token = _CURRENT_FEATURE.set(str(feature_name or "general")[:48])
    try:
        yield
    finally:
        _CURRENT_FEATURE.reset(token)


def record_usage(model, *, prompt_tokens=0, completion_tokens=0, total_tokens=0,
                 latency_ms=0.0, ok=True, error_type="", feature=None):
    feat = str(feature or _CURRENT_FEATURE.get() or "general")[:48]
    p_tok = max(0, int(prompt_tokens or 0))
    c_tok = max(0, int(completion_tokens or 0))
    t_tok = max(p_tok + c_tok, int(total_tokens or 0))
    try:
        conn = db._get_conn()
        _ensure_table(conn)
        with conn:
            conn.execute(
                """
                INSERT INTO llm_usage_logs
                    (model, feature, prompt_tokens, completion_tokens, total_tokens, latency_ms, ok, error_type, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (str(model or "")[:120], feat, p_tok, c_tok, t_tok, round(float(latency_ms or 0.0), 1),
                 1 if ok else 0, str(error_type or "")[:80], time.time()),
            )
    except Exception:
        # Never block main user request if audit write fails
        pass


def clear_usage():
    conn = db._get_conn()
    _ensure_table(conn)
    with conn:
        conn.execute("DELETE FROM llm_usage_logs")


def usage_summary(days=14):
    conn = db._get_conn()
    _ensure_table(conn)
    days = max(1, min(90, int(days or 14)))
    now_dt = datetime.now()
    today_dt = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    day_start = today_dt.timestamp()
    window_start_dt = today_dt - timedelta(days=days - 1)
    window_start = window_start_dt.timestamp()

    today_row = conn.execute(
        """
        SELECT COUNT(*) AS calls,
               COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
               COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
               COALESCE(SUM(total_tokens), 0) AS total_tokens,
               COALESCE(AVG(latency_ms), 0) AS avg_latency_ms,
               COALESCE(SUM(CASE WHEN ok=1 THEN 1 ELSE 0 END), 0) AS ok_calls
        FROM llm_usage_logs
        WHERE created_at >= ?
        """,
        (day_start,),
    ).fetchone()

    window_row = conn.execute(
        """
        SELECT COUNT(*) AS calls,
               COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
               COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
               COALESCE(SUM(total_tokens), 0) AS total_tokens,
               COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
        FROM llm_usage_logs
        WHERE created_at >= ?
        """,
        (window_start,),
    ).fetchone()

    # Daily zero-filled series in local time
    daily_buckets = {}
    for offset in range(days):
        d = window_start_dt + timedelta(days=offset)
        key = d.strftime("%Y-%m-%d")
        daily_buckets[key] = {
            "date": key,
            "label": d.strftime("%m/%d"),
            "calls": 0,
            "ok_calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "latency_sum": 0.0,
        }
    for row in conn.execute(
        """
        SELECT prompt_tokens, completion_tokens, total_tokens, latency_ms, ok, created_at
        FROM llm_usage_logs
        WHERE created_at >= ?
        """,
        (window_start,),
    ).fetchall():
        key = datetime.fromtimestamp(float(row["created_at"])).strftime("%Y-%m-%d")
        bucket = daily_buckets.get(key)
        if not bucket:
            continue
        bucket["calls"] += 1
        bucket["ok_calls"] += 1 if row["ok"] else 0
        bucket["prompt_tokens"] += int(row["prompt_tokens"] or 0)
        bucket["completion_tokens"] += int(row["completion_tokens"] or 0)
        bucket["total_tokens"] += int(row["total_tokens"] or 0)
        bucket["latency_sum"] += float(row["latency_ms"] or 0.0)

    daily = []
    active_days = 0
    for item in daily_buckets.values():
        calls = item["calls"]
        if calls > 0:
            active_days += 1
        daily.append({
            "date": item["date"],
            "label": item["label"],
            "calls": calls,
            "ok_calls": item["ok_calls"],
            "prompt_tokens": item["prompt_tokens"],
            "completion_tokens": item["completion_tokens"],
            "total_tokens": item["total_tokens"],
            "avg_latency_ms": round(item["latency_sum"] / calls, 1) if calls else 0.0,
        })

    window_total = int(window_row["total_tokens"] or 0)
    by_feature = []
    for row in conn.execute(
        """
        SELECT feature, COUNT(*) AS calls,
               COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
               COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
               COALESCE(SUM(total_tokens), 0) AS total_tokens,
               COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
        FROM llm_usage_logs
        WHERE created_at >= ?
        GROUP BY feature
        ORDER BY total_tokens DESC, calls DESC
        LIMIT 12
        """,
        (window_start,),
    ).fetchall():
        tot = int(row["total_tokens"] or 0)
        by_feature.append({
            "feature": row["feature"],
            "label": feature_label(row["feature"]),
            "calls": int(row["calls"]),
            "prompt_tokens": int(row["prompt_tokens"] or 0),
            "completion_tokens": int(row["completion_tokens"] or 0),
            "total_tokens": tot,
            "share_pct": round((tot / window_total) * 100, 1) if window_total else 0.0,
            "avg_latency_ms": round(float(row["avg_latency_ms"] or 0), 1),
        })

    by_model = [
        {
            "model": row["model"] or "未记录模型",
            "calls": int(row["calls"]),
            "prompt_tokens": int(row["prompt_tokens"] or 0),
            "completion_tokens": int(row["completion_tokens"] or 0),
            "total_tokens": int(row["total_tokens"] or 0),
            "avg_latency_ms": round(float(row["avg_latency_ms"] or 0), 1),
        }
        for row in conn.execute(
            """
            SELECT model, COUNT(*) AS calls,
                   COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                   COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                   COALESCE(SUM(total_tokens), 0) AS total_tokens,
                   COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
            FROM llm_usage_logs
            WHERE created_at >= ?
            GROUP BY model
            ORDER BY total_tokens DESC, calls DESC
            LIMIT 10
            """,
            (window_start,),
        ).fetchall()
    ]

    recent = [
        {
            "id": int(row["id"]),
            "model": row["model"] or "—",
            "feature": row["feature"],
            "feature_label": feature_label(row["feature"]),
            "prompt_tokens": int(row["prompt_tokens"] or 0),
            "completion_tokens": int(row["completion_tokens"] or 0),
            "total_tokens": int(row["total_tokens"] or 0),
            "latency_ms": round(float(row["latency_ms"] or 0), 1),
            "ok": bool(row["ok"]),
            "error_type": row["error_type"] or "",
            "created_at": row["created_at"],
        }
        for row in conn.execute(
            """
            SELECT id, model, feature, prompt_tokens, completion_tokens, total_tokens,
                   latency_ms, ok, error_type, created_at
            FROM llm_usage_logs
            ORDER BY id DESC
            LIMIT 30
            """
        ).fetchall()
    ]

    today_calls = int(today_row["calls"] or 0)
    ok_calls = int(today_row["ok_calls"] or 0)
    return {
        "today": {
            "calls": today_calls,
            "prompt_tokens": int(today_row["prompt_tokens"] or 0),
            "completion_tokens": int(today_row["completion_tokens"] or 0),
            "total_tokens": int(today_row["total_tokens"] or 0),
            "avg_latency_ms": round(float(today_row["avg_latency_ms"] or 0), 1),
            "success_rate": round((ok_calls / today_calls) * 100, 1) if today_calls else 100.0,
        },
        "window_days": days,
        "window": {
            "calls": int(window_row["calls"] or 0),
            "prompt_tokens": int(window_row["prompt_tokens"] or 0),
            "completion_tokens": int(window_row["completion_tokens"] or 0),
            "total_tokens": window_total,
            "avg_latency_ms": round(float(window_row["avg_latency_ms"] or 0), 1),
            "active_days": active_days,
            "daily_avg_tokens": round(window_total / days) if days else 0,
        },
        "daily": daily,
        "by_feature": by_feature,
        "by_model": by_model,
        "recent": recent,
    }
