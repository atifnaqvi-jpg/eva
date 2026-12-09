"""Run the golden set through the real retrieval pipeline.

This is the piece CI calls. It seeds a throwaway tenant with the golden documents,
then asks every question through ``retrieval.pipeline.retrieve`` — the same
function the API calls, with the same filters — and scores the result.

The seeded corpus is synthetic (confidentiality charter): four invented policy
documents for a fictional retailer, no real customer content.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass

import psycopg

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import TENANT_SETTING
from app.retrieval import pipeline
from app.retrieval.embedding import EmbeddingProvider, HashingEmbedder
from app.db.vector_store import PgVectorStore
from app.retrieval.store import VectorRecord

from harness import GoldenSet, Metrics, score

DIM = 1024


@dataclass
class Seeded:
    tenant_id: uuid.UUID
    version_id: uuid.UUID
    chunk_slug_by_id: dict[str, uuid.UUID]


def seed(session: Session, golden: GoldenSet, *, admin_dsn: str,
         embedder: EmbeddingProvider | None = None) -> Seeded:
    """Insert the golden corpus as one published version.

    Structural rows are written on a superuser connection because RLS is FORCE-enabled
    on every tenant table and a tenant cannot bootstrap itself. Vectors go through the
    production ``PgVectorStore.upsert`` on the app session, so the path under test is
    the real one.
    """
    embedder = embedder or HashingEmbedder(dimension=DIM)
    tenant_id = uuid.uuid4()
    source_id = uuid.uuid4()
    version_id = uuid.uuid4()
    slug_to_id: dict[str, uuid.UUID] = {}
    pairs: list[tuple[uuid.UUID, str]] = []

    with psycopg.connect(admin_dsn) as admin:
        admin.execute(
            "INSERT INTO tenants (id, name) VALUES (%s, %s)",
            (tenant_id, golden.tenant_name),
        )
        admin.execute(
            "INSERT INTO knowledge_sources (id, tenant_id, type) VALUES (%s,%s,'upload')",
            (source_id, tenant_id),
        )
        for doc_index, doc in enumerate(golden.documents):
            document_id = uuid.uuid4()
            admin.execute(
                "INSERT INTO documents (id, tenant_id, source_id, title)"
                " VALUES (%s,%s,%s,%s)",
                (document_id, tenant_id, source_id, doc["title"]),
            )
            if doc_index == 0:
                # One version per corpus is enough: the golden set tests ranking,
                # not versioning (WP-09 covers that).
                admin.execute(
                    "INSERT INTO document_versions (id, tenant_id, document_id,"
                    " version_no, content_hash, status) VALUES (%s,%s,%s,1,'golden','ready')",
                    (version_id, tenant_id, document_id),
                )
            for ordinal, chunk in enumerate(doc["chunks"]):
                chunk_id = uuid.uuid4()
                slug_to_id[chunk["id"]] = chunk_id
                admin.execute(
                    "INSERT INTO chunks (id, tenant_id, document_version_id, ordinal,"
                    " text, metadata) VALUES (%s,%s,%s,%s,%s,%s::jsonb)",
                    (
                        chunk_id, tenant_id, version_id, ordinal, chunk["text"],
                        json.dumps({"section": chunk["section"], "ordinal": ordinal,
                                    "slug": chunk["id"], "document": doc["title"]}),
                    ),
                )
                pairs.append((chunk_id, chunk["text"]))
        admin.commit()

    session.info[TENANT_SETTING] = str(tenant_id)
    session.execute(
        text("SELECT set_config(:n, :t, true)"), {"n": TENANT_SETTING, "t": str(tenant_id)}
    )
    store = PgVectorStore(session, dimension=DIM)
    store.upsert(
        tenant_id,
        [VectorRecord(chunk_id=cid, document_version_id=version_id, text=body,
                      embedding=embedder.embed([body])[0]) for cid, body in pairs],
    )
    session.commit()
    return Seeded(tenant_id, version_id, slug_to_id)


def run(
    session: Session,
    golden: GoldenSet,
    seeded: Seeded,
    *,
    embedder: EmbeddingProvider | None = None,
    threshold: float = 0.16,
    reranker=None,
) -> tuple[dict[str, tuple[list[str], bool]], Metrics]:
    """Ask every golden question through the published retrieval path."""
    results, metrics, _latencies = run_timed(
        session, golden, seeded,
        embedder=embedder, threshold=threshold, reranker=reranker,
    )
    return results, metrics


def run_timed(
    session: Session,
    golden: GoldenSet,
    seeded: Seeded,
    *,
    embedder: EmbeddingProvider | None = None,
    threshold: float = 0.16,
    reranker=None,
) -> tuple[dict[str, tuple[list[str], bool]], Metrics, list[float]]:
    """Like ``run`` but also returns per-turn wall-clock milliseconds (RAG-12 §2.4).

    The latency matters only for the reranker delta, so it is measured around the
    retrieve call (the reranker is inside it) and not around the embed, which is
    identical on both sides of the comparison.
    """
    import time

    embedder = embedder or HashingEmbedder(dimension=DIM)
    session.info[TENANT_SETTING] = str(seeded.tenant_id)
    slug_by_id = {cid: slug for slug, cid in seeded.chunk_slug_by_id.items()}
    config = pipeline.BotRetrievalConfig(
        confidence_threshold=threshold, rerank_enabled=reranker is not None
    )

    results: dict[str, tuple[list[str], bool]] = {}
    latencies: list[float] = []
    for case in golden.cases:
        vector = embedder.embed([case.question])[0]
        started = time.perf_counter()
        result = pipeline.retrieve(
            session, seeded.tenant_id, vector, case.question,
            version_ids=[seeded.version_id], config=config, reranker=reranker,
        )
        latencies.append((time.perf_counter() - started) * 1000.0)
        ranked = [slug_by_id[c.chunk_id] for c in result.chunks if c.chunk_id in slug_by_id]
        results[case.id] = (ranked, result.declined)

    return results, score(golden.cases, results), latencies


def cleanup(session: Session, seeded: Seeded, *, admin_dsn: str) -> None:
    session.rollback()
    with psycopg.connect(admin_dsn) as admin:
        admin.execute("DELETE FROM tenants WHERE id = %s", (seeded.tenant_id,))
        admin.commit()


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return ordered[index]


def _measure_once(session, golden, seeded, *, embedder, reranker) -> dict:
    _results, metrics, latencies = run_timed(
        session, golden, seeded, embedder=embedder, reranker=reranker,
    )
    return {
        "recall_at_k": round(metrics.recall_at_k, 4),
        "mrr": round(metrics.mrr, 4),
        "correct_refusal_rate": round(metrics.correct_refusal_rate, 4),
        "answer_rate": round(metrics.answer_rate, 4),
        "p50_ms": round(_percentile(latencies, 0.50), 1),
        "p95_ms": round(_percentile(latencies, 0.95), 1),
    }


def main(argv: list[str] | None = None) -> int:
    """RAG-12 §2.6 measurement: the golden set with and without the reranker.

    Drives the *real* embedder and the *real* ``/rerank`` endpoint (R3 = A), not the
    HashingEmbedder the CI gate uses, because a reranker delta measured on a hashing
    stand-in says nothing about relevance. Prints both sides and the delta; enables
    nothing — R4 keeps the default off and this is the evidence a future operator would
    read before flipping a tenant's ``settings.retrieval.rerank``.
    """
    import argparse
    import os

    from sqlalchemy import create_engine
    from app.db.session import make_session_factory

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", default=os.environ.get("APP_DATABASE_URL", ""),
                        help="app-role DSN (eva_app); must point at a migrated database")
    parser.add_argument("--admin-dsn", default=os.environ.get("DATABASE_URL", ""),
                        help="superuser DSN; used only to seed and clean the tenant")
    parser.add_argument("--rerank-url", default=os.environ.get("EMBEDDING_QUERY_URL", ""),
                        help="embed service base URL, e.g. http://embed:8080")
    parser.add_argument("--rerank-timeout", type=float, default=2.0,
                        help="reranker client timeout in seconds (production default 2.0)")
    args = parser.parse_args(argv)
    if not args.dsn or not args.admin_dsn:
        print("need --dsn and --admin-dsn (or APP_DATABASE_URL / DATABASE_URL)", flush=True)
        return 2

    from app.retrieval.embedding import RemoteEmbedder
    from app.retrieval.rerank import RemoteReranker

    golden = GoldenSet.load()
    embedder = RemoteEmbedder(args.rerank_url, key="bge-m3", dimension=DIM)
    reranker = RemoteReranker(args.rerank_url, timeout=args.rerank_timeout)

    engine = create_engine(args.dsn)
    factory = make_session_factory(engine)
    with factory() as session:
        seeded = seed(session, golden, admin_dsn=args.admin_dsn, embedder=embedder)
        try:
            off = _measure_once(session, golden, seeded, embedder=embedder, reranker=None)
            on = _measure_once(session, golden, seeded, embedder=embedder, reranker=reranker)
        finally:
            cleanup(session, seeded, admin_dsn=args.admin_dsn)
    engine.dispose()

    delta = {
        "recall_at_k": round(on["recall_at_k"] - off["recall_at_k"], 4),
        "mrr": round(on["mrr"] - off["mrr"], 4),
        "p95_ms": round(on["p95_ms"] - off["p95_ms"], 1),
    }
    verdict = (
        delta["recall_at_k"] >= 0
        and delta["mrr"] >= 0
        and delta["p95_ms"] <= 150.0
    )
    print(json.dumps({"off": off, "on": on, "delta": delta, "recommended_enable": verdict},
                     indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
