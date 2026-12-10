"""Offline retrieval-only eval for the policy chatbot's retriever.

Reads chunks straight from opigs.db (no re-embedding of the PDF), makes
ONE batched Gemini embedding call for every eval question, caches that
call's result on disk, and reports ranking-quality metrics plus a
threshold sweep. Never calls ask_gemini — this measures retrieval only.

Run from anywhere; it chdirs to backend/ itself so the sqlite path in
database.py (which is relative) resolves the same way it does for the
running server.
"""

import hashlib
import json
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND_DIR = os.path.dirname(HERE)
CACHE_PATH = os.path.join(HERE, ".cache", "query_scores.json")
QUESTIONS_PATH = os.path.join(HERE, "policy_retrieval_questions.json")

os.chdir(BACKEND_DIR)        # database.py's sqlite URL is relative to cwd
sys.path.insert(0, BACKEND_DIR)  # cwd change doesn't affect the import path — this does

from ai import embed_texts  # noqa: E402  (import after sys.path fix, matches server's relative-path assumption)
import database  # noqa: E402
import models  # noqa: E402
from rag import POLICY_TOP_K  # noqa: E402

from metrics import (  # noqa: E402
    rank_pages,
    summarize_ranking,
    threshold_sweep,
    reasonable_threshold_range,
)

THRESHOLDS = [round(0.025 * i, 3) for i in range(0, 33)]  # 0.000 .. 0.800
TOP_K = POLICY_TOP_K  # stays in lockstep with ask_policy instead of drifting separately


def load_questions():
    with open(QUESTIONS_PATH, encoding="utf-8") as f:
        data = json.load(f)
    return data["questions"]


def load_chunks():
    db = database.SessionLocal()
    try:
        rows = db.query(models.PolicyChunk).order_by(models.PolicyChunk.page, models.PolicyChunk.chunk_index).all()
        return [
            {"page": r.page, "chunk_index": r.chunk_index, "embedding": json.loads(r.embedding)}
            for r in rows
        ]
    finally:
        db.close()


def cache_key(questions, chunks):
    payload = {
        "questions": [q["question"] for q in questions],
        # chunk embeddings are read fresh from the DB every run (cheap, no API
        # call) — only the hash goes in the key, so a re-index invalidates
        # the cached query embeddings without needing to store the vectors twice.
        "chunk_fingerprint": [
            [c["page"], c["chunk_index"], round(sum(c["embedding"][:8]), 6)] for c in chunks
        ],
    }
    blob = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def load_cache(key):
    if not os.path.exists(CACHE_PATH):
        return None
    with open(CACHE_PATH, encoding="utf-8") as f:
        cached = json.load(f)
    if cached.get("key") != key:
        return None
    return cached["query_embeddings"]


def save_cache(key, query_embeddings):
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump({"key": key, "query_embeddings": query_embeddings}, f)


def get_query_embeddings(questions, chunks):
    key = cache_key(questions, chunks)
    cached = load_cache(key)
    if cached is not None:
        print(f"Using cached query embeddings ({len(cached)} questions) — no Gemini call made.")
        return cached

    print(f"Cache miss — making ONE batched embedding call for {len(questions)} questions.")
    embeddings = embed_texts([q["question"] for q in questions], task_type="RETRIEVAL_QUERY")
    save_cache(key, embeddings)
    return embeddings


def build_score_matrix(chunk_embeddings, query_embeddings):
    """Exactly mirrors rag.search's normalization, vectorized over all queries at once."""
    chunk_matrix = np.array(chunk_embeddings, dtype=np.float32)
    query_matrix = np.array(query_embeddings, dtype=np.float32)

    chunk_matrix /= (np.linalg.norm(chunk_matrix, axis=1, keepdims=True) + 1e-9)
    query_matrix /= (np.linalg.norm(query_matrix, axis=1, keepdims=True) + 1e-9)

    return query_matrix @ chunk_matrix.T  # shape (n_questions, n_chunks)


def build_records(questions, chunks, score_matrix):
    chunk_pages = [c["page"] for c in chunks]
    records = []
    for i, q in enumerate(questions):
        ranked = rank_pages(chunk_pages, score_matrix[i].tolist())
        records.append({
            "question": q["question"],
            "type": q["type"],
            "gold_pages": q["gold_pages"],
            "note": q.get("note", ""),
            "ranked": ranked,
        })
    return records


def print_per_question(records):
    print("\n=== Per-question top-5 ===")
    for r in records:
        top5 = ", ".join(f"p{page}:{score:.3f}" for page, score in r["ranked"][:TOP_K])
        gold = r["gold_pages"] or "-"
        print(f"[{r['type']:14}] gold={gold!s:8} top5=[{top5}]  {r['question']}")


def print_ranking_summary(records):
    summary = summarize_ranking(records)
    print("\n=== Ranking quality (answerable only, n={}) ===".format(summary["n"]))
    for k in ("hit@1", "hit@3", "hit@5"):
        print(f"{k}: {summary[k]:.2f}")
    print(f"mrr: {summary['mrr']:.3f}")


def print_threshold_sweep(records):
    rows = threshold_sweep(records, THRESHOLDS, k=TOP_K)
    print("\n=== Threshold sweep (serve_rate matches ask_policy: any gold chunk in top-5 above t) ===")
    print(f"{'t':>6} {'serve':>7} {'false_ref':>10} {'accept_all':>11} {'accept_easy':>12} {'accept_hard':>12}")
    for row in rows:
        def fmt(v):
            return f"{v:.2f}" if v is not None else "  n/a"
        print(
            f"{row['threshold']:>6.3f} "
            f"{fmt(row['serve_rate']):>7} "
            f"{fmt(row['false_refusal_rate']):>10} "
            f"{fmt(row['false_accept_rate']):>11} "
            f"{fmt(row['false_accept_rate_easy']):>12} "
            f"{fmt(row['false_accept_rate_hard']):>12}"
        )

    rng = reasonable_threshold_range(rows, tolerance=0.1)
    print(
        f"\nReasonable range: t in [{rng['low']}, {rng['high']}] "
        f"(serve_rate - false_accept_rate within 0.1 of its max, {rng['best_j']:.2f}).\n"
        f"n={len(records)} questions total — one question flipping changes a rate by "
        f"~{100 / max(1, len([r for r in records if r['type'] == 'answerable'])):.0f}-"
        f"{100 / max(1, len([r for r in records if r['type'] in ('easy_negative', 'hard_negative')])):.0f}%. "
        f"Treat this as a plateau to pick within, not a value to tune to 3 decimals."
    )


def print_ambiguous(records):
    ambiguous = [r for r in records if r["type"] == "ambiguous"]
    if not ambiguous:
        return
    print("\n=== Ambiguous questions (excluded from all rates above, for manual inspection) ===")
    for r in ambiguous:
        top1_page, top1_score = r["ranked"][0]
        print(f"gold={r['gold_pages']} top1=p{top1_page}:{top1_score:.3f}  {r['question']}")
        print(f"    note: {r['note']}")


def main():
    questions = load_questions()
    chunks = load_chunks()
    if not chunks:
        raise SystemExit("No PolicyChunk rows in opigs.db — nothing to evaluate against.")

    query_embeddings = get_query_embeddings(questions, chunks)
    score_matrix = build_score_matrix([c["embedding"] for c in chunks], query_embeddings)
    records = build_records(questions, chunks, score_matrix)

    print_per_question(records)
    print_ranking_summary(records)
    print_threshold_sweep(records)
    print_ambiguous(records)


if __name__ == "__main__":
    main()
