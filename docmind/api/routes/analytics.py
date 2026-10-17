from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Query
from sqlalchemy import text

from docmind.api.deps import AdminUser, Db, get_kb_for

router = APIRouter(tags=["analytics"])


@router.get("/kbs/{kb_id}/analytics")
def analytics(
    kb_id: str, user: AdminUser, db: Db, days: int = Query(default=30, ge=1, le=365)
) -> dict[str, Any]:
    """Questions per day, the content-gap list (refused or low-confidence questions, grouped),
    most cited documents, feedback ratio and latency, over the last `days` days."""
    kb = get_kb_for(db, user, kb_id)
    since = datetime.now(UTC) - timedelta(days=days)
    p = {"kb": kb.id, "since": since}

    per_day = db.execute(
        text(
            """
            SELECT d::date AS day,
                   count(m.id) FILTER (WHERE m.role = 'assistant') AS questions,
                   count(m.id) FILTER (WHERE m.role = 'assistant' AND m.refused) AS refused,
                   count(m.id) FILTER (WHERE m.role = 'assistant' AND m.confidence_label = 'Low' AND NOT m.refused) AS low
            FROM generate_series(date_trunc('day', CAST(:since AS timestamptz)), date_trunc('day', now()), interval '1 day') d
            LEFT JOIN conversations c ON c.kb_id = :kb
            LEFT JOIN messages m ON m.conversation_id = c.id AND date_trunc('day', m.created_at) = d
            GROUP BY d ORDER BY d
            """
        ),
        p,
    ).all()

    totals = db.execute(
        text(
            """
            SELECT count(*) AS questions,
                   count(*) FILTER (WHERE m.refused) AS refused,
                   count(*) FILTER (WHERE m.confidence_label = 'Low' AND NOT m.refused) AS low_confidence,
                   count(*) FILTER (WHERE c.channel = 'widget') AS widget,
                   count(DISTINCT c.id) AS conversations,
                   coalesce(percentile_cont(0.5) WITHIN GROUP (ORDER BY m.latency_ms), 0) AS p50,
                   coalesce(percentile_cont(0.95) WITHIN GROUP (ORDER BY m.latency_ms), 0) AS p95
            FROM messages m JOIN conversations c ON c.id = m.conversation_id
            WHERE c.kb_id = :kb AND m.role = 'assistant' AND m.created_at >= :since
            """
        ),
        p,
    ).one()

    feedback = db.execute(
        text(
            """
            SELECT count(*) FILTER (WHERE f.rating > 0) AS up, count(*) FILTER (WHERE f.rating < 0) AS down
            FROM feedback f JOIN messages m ON m.id = f.message_id JOIN conversations c ON c.id = m.conversation_id
            WHERE c.kb_id = :kb AND f.created_at >= :since
            """
        ),
        p,
    ).one()

    # Content gaps: the user question that preceded each refused / low-confidence answer.
    gaps = db.execute(
        text(
            """
            WITH answers AS (
                SELECT m.id, m.conversation_id, m.created_at, m.refused, m.confidence,
                       m.retrieval_debug ->> 'refusalReason' AS reason,
                       (SELECT u.content FROM messages u
                         WHERE u.conversation_id = m.conversation_id AND u.role = 'user' AND u.created_at <= m.created_at
                         ORDER BY u.created_at DESC LIMIT 1) AS question
                FROM messages m JOIN conversations c ON c.id = m.conversation_id
                WHERE c.kb_id = :kb AND m.role = 'assistant' AND m.created_at >= :since
                  AND (m.refused OR m.confidence_label = 'Low')
            )
            SELECT lower(trim(question)) AS key, min(question) AS question, count(*) AS count,
                   bool_or(refused) AS refused, max(created_at) AS last_asked,
                   (array_agg(reason ORDER BY created_at DESC))[1] AS reason
            FROM answers WHERE question IS NOT NULL
            GROUP BY lower(trim(question))
            ORDER BY count(*) DESC, max(created_at) DESC
            LIMIT 25
            """
        ),
        p,
    ).all()

    top_docs = db.execute(
        text(
            """
            SELECT cit ->> 'documentId' AS document_id, max(cit ->> 'documentTitle') AS title, count(*) AS citations
            FROM messages m JOIN conversations c ON c.id = m.conversation_id,
                 jsonb_array_elements(m.citations) cit
            WHERE c.kb_id = :kb AND m.role = 'assistant' AND m.created_at >= :since
            GROUP BY cit ->> 'documentId'
            ORDER BY count(*) DESC
            LIMIT 10
            """
        ),
        p,
    ).all()

    recent_negative = db.execute(
        text(
            """
            SELECT m.id, m.content, f.comment, f.created_at,
                   (SELECT u.content FROM messages u WHERE u.conversation_id = m.conversation_id AND u.role = 'user'
                     AND u.created_at <= m.created_at ORDER BY u.created_at DESC LIMIT 1) AS question
            FROM feedback f JOIN messages m ON m.id = f.message_id JOIN conversations c ON c.id = m.conversation_id
            WHERE c.kb_id = :kb AND f.rating < 0 AND f.created_at >= :since
            ORDER BY f.created_at DESC LIMIT 10
            """
        ),
        p,
    ).all()

    rated = feedback.up + feedback.down
    q = totals.questions
    return {
        "days": days,
        "totals": {
            "questions": q,
            "conversations": totals.conversations,
            "answered": q - totals.refused,
            "refused": totals.refused,
            "lowConfidence": totals.low_confidence,
            "answerRate": round((q - totals.refused) / q, 4) if q else None,
            "widgetShare": round(totals.widget / q, 4) if q else None,
            "latencyP50Ms": round(float(totals.p50)),
            "latencyP95Ms": round(float(totals.p95)),
            "feedbackUp": feedback.up,
            "feedbackDown": feedback.down,
            "feedbackRatio": round(feedback.up / rated, 4) if rated else None,
        },
        "questionsPerDay": [
            {
                "date": r.day.isoformat(),
                "questions": r.questions,
                "refused": r.refused,
                "lowConfidence": r.low,
            }
            for r in per_day
        ],
        "contentGaps": [
            {
                "question": r.question,
                "count": r.count,
                "refused": r.refused,
                "reason": r.reason,
                "lastAsked": r.last_asked.isoformat(),
            }
            for r in gaps
        ],
        "topDocuments": [
            {"documentId": r.document_id, "title": r.title, "citations": r.citations} for r in top_docs
        ],
        "recentNegativeFeedback": [
            {
                "messageId": str(r.id),
                "question": r.question,
                "answer": r.content,
                "comment": r.comment,
                "createdAt": r.created_at.isoformat(),
            }
            for r in recent_negative
        ],
    }
