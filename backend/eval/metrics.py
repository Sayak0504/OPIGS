"""Pure retrieval-quality metrics for the policy RAG eval.

No I/O, no numpy, no API calls — everything here operates on plain
(page, score) pairs already ranked for a single question, so it can be
exercised with tiny hand-built inputs in tests.
"""

ANSWERABLE = "answerable"
EASY_NEGATIVE = "easy_negative"
HARD_NEGATIVE = "hard_negative"
AMBIGUOUS = "ambiguous"


def rank_pages(chunk_pages, chunk_scores):
    """Sort (page, score) pairs by score, highest first.

    Mirrors rag.search's np.argsort(scores)[::-1]: a stable ascending
    sort followed by a reversal, so ties keep the *reverse* of their
    original order, not their original order — matching production
    exactly rather than doing the more "obvious" descending stable sort.
    """
    order = sorted(range(len(chunk_scores)), key=lambda i: chunk_scores[i])
    order.reverse()
    return [(chunk_pages[i], chunk_scores[i]) for i in order]


def hit_at_k(ranked, gold_pages, k):
    """Is any gold page present among the top-k ranked pages, ignoring score?

    None for questions with no gold page (negatives) — not applicable.
    """
    if not gold_pages:
        return None
    top_pages = {page for page, _ in ranked[:k]}
    return bool(top_pages & set(gold_pages))


def mrr(ranked, gold_pages):
    """Reciprocal rank of the first chunk whose page is a gold page."""
    if not gold_pages:
        return None
    gold = set(gold_pages)
    for i, (page, _score) in enumerate(ranked, start=1):
        if page in gold:
            return 1.0 / i
    return 0.0


def top1_correct(ranked, gold_pages):
    if not gold_pages or not ranked:
        return None
    return ranked[0][0] in set(gold_pages)


def served(ranked, gold_pages, threshold, k=5):
    """Would ask_policy actually pass a gold-page chunk to the LLM?

    True iff some chunk in the top-k is both on a gold page and scores
    above the threshold — matches production, which forwards every
    top-k hit above the cutoff, not just the single best one.
    """
    gold = set(gold_pages)
    return any(page in gold and score > threshold for page, score in ranked[:k])


def would_answer(ranked, threshold, k=5):
    """Would ask_policy answer at all (i.e. not hit the refusal path)?"""
    return any(score > threshold for _page, score in ranked[:k])


def _mean(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    return sum(values) / len(values)


def summarize_ranking(records, k_values=(1, 3, 5)):
    """Ranking-quality metrics for answerable questions, no threshold involved."""
    answerable = [r for r in records if r["type"] == ANSWERABLE]

    out = {"n": len(answerable)}
    for k in k_values:
        out[f"hit@{k}"] = _mean([hit_at_k(r["ranked"], r["gold_pages"], k) for r in answerable])
    out["mrr"] = _mean([mrr(r["ranked"], r["gold_pages"]) for r in answerable])
    return out


def threshold_sweep(records, thresholds, k=5):
    """For each candidate threshold, compute production-matching rates.

    - serve_rate: fraction of answerable questions where a gold-page chunk
      is in the top-k and above the threshold (matches ask_policy's actual
      behaviour of forwarding every hit above the cutoff, not just top-1).
    - false_refusal_rate: of the answerable questions the *ranking* could
      have served (hit@k true, ignoring score), the fraction the threshold
      alone suppressed. Isolates the threshold's cost from retrieval's
      inherent recall ceiling.
    - false_accept_rate / correct_refusal_rate: computed separately for
      easy_negative and hard_negative, and combined, so an easy/hard gap
      doesn't get averaged away.

    Returns a list of row dicts, one per threshold. Ambiguous questions
    are never included (by construction — they're neither answerable nor
    a negative type, so they're silently excluded from every rate here).
    """
    answerable = [r for r in records if r["type"] == ANSWERABLE]
    easy = [r for r in records if r["type"] == EASY_NEGATIVE]
    hard = [r for r in records if r["type"] == HARD_NEGATIVE]
    negatives = easy + hard

    rows = []
    for t in thresholds:
        served_flags = [served(r["ranked"], r["gold_pages"], t, k) for r in answerable]
        rankable_flags = [hit_at_k(r["ranked"], r["gold_pages"], k) for r in answerable]
        # Denominator is ONLY the answerable questions retrieval could have
        # served (hit@k true) — a question retrieval never finds isn't the
        # threshold's fault, and must not dilute this rate.
        false_refusals = [not sv for rk, sv in zip(rankable_flags, served_flags) if rk]

        accept_easy = [would_answer(r["ranked"], t, k) for r in easy]
        accept_hard = [would_answer(r["ranked"], t, k) for r in hard]
        accept_all = accept_easy + accept_hard

        rows.append({
            "threshold": t,
            "serve_rate": _mean(served_flags),
            "false_refusal_rate": _mean(false_refusals),
            "false_accept_rate": _mean(accept_all),
            "false_accept_rate_easy": _mean(accept_easy),
            "false_accept_rate_hard": _mean(accept_hard),
            "correct_refusal_rate": (1 - _mean(accept_all)) if accept_all and _mean(accept_all) is not None else None,
        })
    return rows


def reasonable_threshold_range(rows, tolerance=0.1):
    """A *range* of thresholds near the best serve/refuse tradeoff, not one number.

    Scores each row by Youden's J (serve_rate - false_accept_rate) and walks
    outward from the best-J threshold while J stays within `tolerance` of
    the max, stopping at the first threshold that drops below the band —
    i.e. the contiguous run around the best threshold, not every threshold
    that happens to qualify in isolation. A threshold that qualifies past a
    gap (band, then a dip, then back in band) is a different, disconnected
    regime and must not get folded into the same range.

    With ~10-11 questions per bucket, one question flipping changes a rate
    by ~9-10%, so a single "optimal" threshold to 3 decimals would be
    noise — report the plateau instead.
    """
    scored = [
        (r["threshold"], r["serve_rate"] - r["false_accept_rate"])
        for r in rows
        if r["serve_rate"] is not None and r["false_accept_rate"] is not None
    ]
    if not scored:
        return {"low": None, "high": None, "best_j": None}

    scored.sort(key=lambda pair: pair[0])
    best_j = max(j for _t, j in scored)
    band = best_j - tolerance
    best_idx = next(i for i, (_t, j) in enumerate(scored) if j == best_j)

    low_idx = best_idx
    while low_idx > 0 and scored[low_idx - 1][1] >= band:
        low_idx -= 1
    high_idx = best_idx
    while high_idx < len(scored) - 1 and scored[high_idx + 1][1] >= band:
        high_idx += 1

    return {"low": scored[low_idx][0], "high": scored[high_idx][0], "best_j": best_j}
