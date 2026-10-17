"""`python -m docmind.seed` — rebuilds the demo knowledge base from scratch.

Options: `--docs-only` writes the Northwind docs to SEED_DOCS_DIR and exits;
`--no-history` skips the historical conversations."""

import argparse
import time

from docmind.core.config import get_settings
from docmind.core.logging import configure_logging
from docmind.db.session import session_scope
from docmind.eval.report import pct
from docmind.seed.base import ADMIN_EMAIL, ADMIN_PASSWORD, ensure_base
from docmind.seed.build import docs_dir, seed_all


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m docmind.seed")
    parser.add_argument("--docs-only", action="store_true")
    parser.add_argument("--no-history", action="store_true")
    args = parser.parse_args()
    configure_logging("WARNING" if get_settings().log_level == "INFO" else get_settings().log_level)

    if args.docs_only:
        print(f"Wrote Northwind docs to {docs_dir()}")
        return
    started = time.perf_counter()
    with session_scope() as db:
        _, admin, kb = ensure_base(db)
        db.commit()
        summary = seed_all(db, kb, admin.id, history=not args.no_history)
    print(
        f"Seeded '{kb.name}' (slug {kb.slug}, widget key {kb.public_key}) in {time.perf_counter() - started:.1f}s"
    )
    print(
        f"  {summary['documents']} documents, {summary['chunks']} chunks, {summary['conversations']} conversations"
    )
    for run in summary["evalRuns"]:  # type: ignore[attr-defined]
        m = run.metrics
        print(
            f"  eval '{run.label}': hit@k {pct(m.get('hitAtK'))}, correctness {pct(m.get('correctness'))}, "
            f"faithfulness {pct(m.get('faithfulness'))}, refusal accuracy {pct(m.get('refusalAccuracy'))}"
        )
    print(f"Sign in as {ADMIN_EMAIL} / {ADMIN_PASSWORD}")


if __name__ == "__main__":
    main()
