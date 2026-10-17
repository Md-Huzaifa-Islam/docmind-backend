"""CLI: `python -m docmind.eval run --kb demo --set default [--top-k 6] [--no-hybrid] [--out docs/eval-report.md]`

Runs the eval set synchronously against the live database and writes a markdown report."""

import argparse
import contextlib
import sys
import uuid
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from docmind.core.config import get_settings
from docmind.core.logging import configure_logging
from docmind.db.models import EvalSet, KnowledgeBase, RunStatus
from docmind.db.session import session_scope
from docmind.eval.report import pct, render_report
from docmind.eval.runner import create_run, execute_run


def _find_kb(db: Session, ref: str) -> KnowledgeBase | None:
    cond = [KnowledgeBase.slug == ref, KnowledgeBase.public_key == ref, KnowledgeBase.name == ref]
    with contextlib.suppress(ValueError):
        cond.append(KnowledgeBase.id == uuid.UUID(ref))
    return db.scalars(select(KnowledgeBase).where(or_(*cond))).first()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m docmind.eval")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="Run an eval set and write a markdown report")
    run.add_argument("--kb", required=True, help="Knowledge base slug, name, id or public key")
    run.add_argument("--set", default="default", help="Eval set name")
    run.add_argument("--top-k", type=int)
    run.add_argument("--threshold", type=float)
    run.add_argument("--hybrid", action=argparse.BooleanOptionalAction, default=None)
    run.add_argument("--label", default="")
    run.add_argument("--out", default="docs/eval-report.md")
    args = parser.parse_args(argv)
    configure_logging(get_settings().log_level if get_settings().log_level != "INFO" else "WARNING")

    with session_scope() as db:
        kb = _find_kb(db, args.kb)
        if kb is None:
            print(f"Knowledge base '{args.kb}' not found", file=sys.stderr)
            return 2
        eval_set = db.scalar(select(EvalSet).where(EvalSet.kb_id == kb.id, EvalSet.name == args.set))
        if eval_set is None:
            print(f"Eval set '{args.set}' not found in '{kb.name}'", file=sys.stderr)
            return 2
        overrides = {"topK": args.top_k, "hybrid": args.hybrid, "threshold": args.threshold}
        r = create_run(db, eval_set, overrides, args.label or "cli")
        db.commit()
        r = execute_run(db, r.id)
        if r.status != RunStatus.COMPLETED:
            print(f"Eval run failed: {r.error}", file=sys.stderr)
            return 1
        m = r.metrics
        print(f"Run {r.id} · {m['items']} questions")
        for key, name in (
            ("hitAtK", f"hit@{r.config_snapshot['topK']}"),
            ("correctness", "correctness"),
            ("faithfulness", "faithfulness"),
            ("refusalAccuracy", "refusal accuracy"),
        ):
            print(f"  {name:<18}{pct(m.get(key))}")
        print(f"  {'latency p50/p95':<18}{m['latencyP50Ms']:.0f} / {m['latencyP95Ms']:.0f} ms")
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(render_report(db, r))
        print(f"Report written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
