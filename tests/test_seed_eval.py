"""Spec §10: running the eval harness on the seed set (30 answerable + 5 out-of-scope) in
mock mode produces metrics in the expected ranges, deterministically."""

from pathlib import Path

from docmind.db.models import KnowledgeBase, RunStatus
from docmind.db.session import session_scope
from docmind.eval.runner import create_run, execute_run
from docmind.seed.build import build_eval_set, ingest_files, write_docs
from docmind.seed.content import ANSWERABLE, DOCS, UNANSWERABLE
from tests.factories import World

STABLE = ("hitAtK", "correctness", "faithfulness", "refusalAccuracy", "falseRefusalRate", "items")


def test_seed_set_metrics_in_expected_ranges(world: World, tmp_path: Path) -> None:
    paths = write_docs(tmp_path)
    assert len(paths) == len(DOCS) == 16
    assert write_docs(tmp_path) == paths and paths[2].read_bytes() == write_docs(tmp_path)[2].read_bytes(), (
        "PDFs are byte-stable"
    )
    with session_scope() as db:
        kb = db.get(KnowledgeBase, world.kb_id)
        assert kb is not None
        doc_ids = ingest_files(db, kb, paths)
        eval_set = build_eval_set(db, kb, doc_ids)
        first = execute_run(db, create_run(db, eval_set).id)
        second = execute_run(db, create_run(db, eval_set).id)
        assert first.status == second.status == RunStatus.COMPLETED
        m = first.metrics
        assert (m["answerable"], m["unanswerable"]) == (len(ANSWERABLE), len(UNANSWERABLE)) == (30, 5)
        assert m["hitAtK"] >= 0.95
        assert m["refusalAccuracy"] == 1.0
        assert m["faithfulness"] >= 0.95
        assert m["falseRefusalRate"] <= 0.1
        assert 0.55 <= m["correctness"] <= 0.9
        assert m["latencyP95Ms"] < 300  # mock mode answers well under 300 ms
        assert {k: m[k] for k in STABLE} == {k: second.metrics[k] for k in STABLE}, "deterministic"
