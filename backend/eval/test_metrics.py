"""Tests for metrics.py — tiny fake inputs only, no DB, no API calls."""

from metrics import (
    rank_pages,
    hit_at_k,
    mrr,
    top1_correct,
    served,
    would_answer,
    summarize_ranking,
    threshold_sweep,
    reasonable_threshold_range,
)


def test_rank_pages_sorts_descending():
    ranked = rank_pages([1, 2, 3], [0.1, 0.9, 0.5])
    assert ranked == [(2, 0.9), (3, 0.5), (1, 0.1)]


def test_rank_pages_tie_order_matches_numpy_argsort_reverse():
    # np.argsort([0.5, 0.9, 0.5])[::-1] -> [1, 2, 0] (ascending-stable then reversed),
    # i.e. equal-scoring entries come back in the REVERSE of their original order.
    ranked = rank_pages([10, 20, 30], [0.5, 0.9, 0.5])
    assert ranked == [(20, 0.9), (30, 0.5), (10, 0.5)]


def test_hit_at_k_true_when_gold_in_window():
    ranked = [(5, 0.9), (1, 0.8), (3, 0.7), (2, 0.6), (4, 0.5)]
    assert hit_at_k(ranked, [3], 1) is False
    assert hit_at_k(ranked, [3], 3) is True
    assert hit_at_k(ranked, [3], 5) is True


def test_hit_at_k_none_without_gold_pages():
    ranked = [(1, 0.9)]
    assert hit_at_k(ranked, [], 5) is None


def test_mrr_reciprocal_of_first_gold_rank():
    ranked = [(5, 0.9), (1, 0.8), (3, 0.7)]
    assert mrr(ranked, [3]) == 1 / 3
    assert mrr(ranked, [1]) == 1 / 2
    assert mrr(ranked, [5]) == 1.0


def test_mrr_zero_when_gold_never_appears():
    ranked = [(5, 0.9), (1, 0.8)]
    assert mrr(ranked, [99]) == 0.0


def test_mrr_none_without_gold_pages():
    assert mrr([(1, 0.9)], []) is None


def test_top1_correct():
    ranked = [(5, 0.9), (1, 0.8)]
    assert top1_correct(ranked, [5]) is True
    assert top1_correct(ranked, [1]) is False
    assert top1_correct(ranked, []) is None


def test_served_requires_gold_page_in_topk_above_threshold():
    ranked = [(1, 0.9), (2, 0.5), (3, 0.2)]
    # gold page 3 is in top-3 but below threshold -> not served
    assert served(ranked, [3], threshold=0.35, k=3) is False
    # gold page 2 is in top-3 and above threshold -> served
    assert served(ranked, [2], threshold=0.35, k=3) is True
    # gold page 2 is above threshold but outside the top-1 window -> not served
    assert served(ranked, [2], threshold=0.35, k=1) is False


def test_served_matches_production_any_hit_not_just_top1():
    # Production forwards every top-k hit above threshold, not just the best one.
    ranked = [(9, 0.9), (1, 0.4), (2, 0.1)]
    assert served(ranked, [1], threshold=0.35, k=5) is True


def test_would_answer():
    ranked = [(1, 0.9), (2, 0.1)]
    assert would_answer(ranked, threshold=0.35, k=5) is True
    assert would_answer(ranked, threshold=0.95, k=5) is False


def _rec(qtype, gold_pages, chunk_pages, chunk_scores):
    return {"type": qtype, "gold_pages": gold_pages, "ranked": rank_pages(chunk_pages, chunk_scores)}


def test_summarize_ranking_only_counts_answerable():
    records = [
        _rec("answerable", [1], [1, 2, 3], [0.9, 0.5, 0.1]),   # hit@1
        _rec("answerable", [3], [1, 2, 3], [0.9, 0.5, 0.1]),   # hit@3, not hit@1
        _rec("easy_negative", [], [1, 2, 3], [0.9, 0.5, 0.1]),  # excluded
    ]
    out = summarize_ranking(records, k_values=(1, 3))
    assert out["n"] == 2
    assert out["hit@1"] == 0.5
    assert out["hit@3"] == 1.0
    assert out["mrr"] == (1.0 + 1 / 3) / 2


def test_threshold_sweep_serve_and_false_accept_rates():
    records = [
        # answerable: gold page 1 scores 0.9 -> served at low t, refused at high t
        _rec("answerable", [1], [1, 2], [0.9, 0.1]),
        # hard_negative: best score 0.4 -> accepted below 0.4, refused above
        _rec("hard_negative", [], [1, 2], [0.4, 0.2]),
        # easy_negative: best score 0.05 -> always refused in this sweep
        _rec("easy_negative", [], [1, 2], [0.05, 0.01]),
    ]
    rows = threshold_sweep(records, thresholds=[0.0, 0.35, 0.95])
    by_t = {r["threshold"]: r for r in rows}

    assert by_t[0.0]["serve_rate"] == 1.0
    assert by_t[0.0]["false_accept_rate"] == 1.0  # both negatives score > 0.0
    assert by_t[0.0]["false_accept_rate_easy"] == 1.0
    assert by_t[0.0]["false_accept_rate_hard"] == 1.0

    assert by_t[0.35]["serve_rate"] == 1.0   # 0.9 > 0.35
    assert by_t[0.35]["false_accept_rate_hard"] == 1.0  # 0.4 > 0.35
    assert by_t[0.35]["false_accept_rate_easy"] == 0.0  # 0.05 < 0.35
    assert by_t[0.35]["false_refusal_rate"] == 0.0

    assert by_t[0.95]["serve_rate"] == 0.0    # 0.9 < 0.95 now refused
    assert by_t[0.95]["false_refusal_rate"] == 1.0  # ranking had it (hit@5) but threshold killed it
    assert by_t[0.95]["false_accept_rate"] == 0.0


def test_false_refusal_rate_excludes_unretrievable_questions():
    # Q1: gold page 1 IS retrievable (hit@5 true) but scores below threshold
    # -> the threshold is what suppresses it: counts toward false_refusal_rate.
    q1 = _rec("answerable", [1], [1, 2], [0.2, 0.1])
    # Q2: gold page 99 never appears among the ranked chunks at all
    # (hit@5 false) -> retrieval itself never finds it, independent of any
    # threshold: must NOT count toward false_refusal_rate.
    q2 = _rec("answerable", [99], [2, 3], [0.9, 0.1])

    rows = threshold_sweep([q1, q2], thresholds=[0.35])
    rate = rows[0]["false_refusal_rate"]

    # Averaging over all answerable questions (the bug) would give 0.5
    # (1 false-refusal out of 2). The correct denominator is only the
    # retrievable question (Q1), giving 1.0.
    assert rate == 1.0


def test_ambiguous_questions_excluded_from_every_rate():
    records = [
        _rec("answerable", [1], [1, 2], [0.9, 0.1]),
        _rec("ambiguous", [1], [1, 2], [0.99, 0.01]),  # would skew rates if counted
    ]
    rows = threshold_sweep(records, thresholds=[0.5])
    assert rows[0]["serve_rate"] == 1.0  # only the answerable record counts
    assert rows[0]["false_accept_rate"] is None  # no negatives at all here


def test_reasonable_threshold_range_returns_a_plateau_not_one_value():
    rows = [
        {"threshold": 0.1, "serve_rate": 1.0, "false_accept_rate": 0.5},
        {"threshold": 0.3, "serve_rate": 1.0, "false_accept_rate": 0.1},  # J = 0.9, best
        {"threshold": 0.4, "serve_rate": 0.9, "false_accept_rate": 0.05},  # J = 0.85, within tol
        {"threshold": 0.8, "serve_rate": 0.2, "false_accept_rate": 0.0},  # J = 0.2, far off
    ]
    out = reasonable_threshold_range(rows, tolerance=0.1)
    assert out["best_j"] == 0.9
    assert out["low"] == 0.3
    assert out["high"] == 0.4  # 0.8 excluded: J=0.2 is outside the 0.1 tolerance band


def test_reasonable_threshold_range_requires_contiguity():
    rows = [
        {"threshold": 0.3, "serve_rate": 0.9, "false_accept_rate": 0.0},   # J=0.90, best
        {"threshold": 0.4, "serve_rate": 0.5, "false_accept_rate": 0.0},   # J=0.50, breaks the band
        {"threshold": 0.5, "serve_rate": 0.85, "false_accept_rate": 0.0},  # J=0.85, in-band but isolated
    ]
    out = reasonable_threshold_range(rows, tolerance=0.1)

    # 0.5 individually qualifies (J=0.85 >= 0.90-0.1), but 0.4 in between
    # does not (J=0.50), so 0.5 must be excluded as a disconnected regime.
    # A buggy min/max-over-qualifying-thresholds implementation would
    # return low=0.3, high=0.5.
    assert out["best_j"] == 0.9
    assert out["low"] == 0.3
    assert out["high"] == 0.3


def test_reasonable_threshold_range_empty_input():
    assert reasonable_threshold_range([])["best_j"] is None
