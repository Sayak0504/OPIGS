# Policy retriever eval

Offline, retrieval-only evaluation of `rag.search` (the retriever behind
`POST /api/policy/ask`). Measures whether the right page comes back for
questions the policy answers, and whether the score threshold refuses
questions it doesn't cover. Never calls `ask_gemini` — no LLM answers are
generated or judged here, only retrieval.

## What it measures

- **Hit@1 / Hit@3 / Hit@5** — is a gold page among the top-k scored chunks,
  for questions the policy document actually answers.
- **MRR** — reciprocal rank of the first correct-page chunk.
- **Threshold sweep** — for a grid of score cutoffs `t`, the production-matching
  rates:
  - `serve_rate` — fraction of answerable questions where a gold-page chunk
    is in the top-5 *and* scores above `t`. This matches `ask_policy`'s real
    behaviour: it forwards every top-k hit above the cutoff to the LLM, not
    just the single best one, so "served" has to mean the same thing here.
  - `false_refusal_rate` — of the answerable questions retrieval could have
    served at all (gold page in top-5 regardless of score), the fraction the
    threshold alone suppressed. Isolates the threshold's cost from
    retrieval's own recall ceiling.
  - `false_accept_rate` (combined, and split `_easy` / `_hard`) — fraction of
    unanswerable questions that would still get an LLM call at that
    threshold.
- A **reasonable threshold range**, not a single value tuned to 3 decimals —
  see "Why a range, not a number" below.

## Question set

`policy_retrieval_questions.json` — 25 hand-written, hand-reviewed questions
against the one seeded policy doc (`Sample_Placement_Policy_2026-27.pdf`, 5
pages, 10 chunks):

| type | count | purpose |
|---|---|---|
| `answerable` | 10 | 2 per page; gold_pages is where the answer lives. Several were deliberately rewritten in short, informal phrasing so they don't just echo the chunk's own vocabulary. |
| `hard_negative` | 5 | Plausible, placement-adjacent questions this doc does not cover (off-campus offers, relocation allowance, referral bonus, recruiter withdrawal, branch transfer). The risky bucket — likely to score deceptively high on shared vocabulary. |
| `easy_negative` | 6 | Fully unrelated questions (library hours, mess menu, password reset, …). Should separate cleanly from everything else. |
| `ambiguous` | 4 | The doc only partially or indirectly covers these. Excluded from every rate by design — included for manual inspection only, not scored. |

Every gold page and every negative was checked by hand against the source
PDF, not just against the chunks.

## Running it

```
cd backend
python eval/run_eval.py
```

Run from `backend/` (the script also chdirs there itself and fixes up
`sys.path`, so it works from `backend/eval/` too). It:

1. Reads the 10 `PolicyChunk` rows straight from `opigs.db` — never
   re-embeds the PDF.
2. Makes **one** batched Gemini call —
   `embed_texts(all_25_questions, task_type="RETRIEVAL_QUERY")` — to embed
   every question at once, instead of one API call per question.
3. Caches that call's result in `.cache/query_scores.json`, keyed by a hash
   of the question text and a fingerprint of the stored chunk embeddings.
   Reruns (e.g. while tuning the threshold grid) cost zero further API
   calls unless the questions or the indexed chunks change. `.cache/` is
   gitignored.
4. Scores every question against all 10 chunks (small enough to score
   against the full corpus rather than any top-k), using the exact same
   cosine-similarity normalization as `rag.search`.
5. Prints per-question top-5 pages+scores, the Hit@k/MRR summary, the
   threshold sweep table, the reasonable-range estimate, and the ambiguous
   questions separately.

## Results (run against the current corpus and `gemini-embedding-001`)

**At the old default, 0.35**: false-accept rate is 100% — every question,
including "what's on the hostel mess menu this week", scores above 0.53.
Every refusal the chatbot ever issued came from the LLM prompt's own
instruction to refuse, not from this threshold. The threshold was not doing
anything.

Scores on this corpus sit in a compressed band, roughly 0.53–0.75 — cosine
similarity never gets close to 0 or 1 here, which is why 0.35 was already a
long way from where any real separation happens.

**Easy negatives separate cleanly**: max score 0.595. At `t = 0.60`, all 6
are refused, while 9 of the 10 answerable questions are still served.

**Hard negatives do not separate**: best hard-negative scores (0.63–0.71)
overlap the answerable questions' gold-page scores (0.59–0.73). No single
absolute threshold cleanly separates "placement-adjacent but uncovered"
from "actually answered" — see "Open problem" below.

**Retrieval itself is fine**: Hit@5 = 1.0, Hit@1 = 0.8 across the 10
answerable questions. The one Hit@1 miss is the informally-rewritten
"backing out of an offer" question — its gold chunk ranks 5th (0.591),
outranked by the nearby PPO-decline (7.3) and offer-surrender (3.3) clauses.
The "medical" collision flagged during question design (registration
deadline, page 1, vs. the medical-withdrawal clause on page 4) was real but
the correct page won anyway, by a 0.006 margin — worth remembering if the
corpus or question set changes, since this is not a safety margin that
inspires confidence.

## Decision: `POLICY_MIN_SCORE = 0.60`

Set in `rag.py` as `POLICY_MIN_SCORE` (alongside `POLICY_TOP_K = 5`, also
promoted to a named constant) and used by `ask_policy` in `main.py`.

0.60 is the low end of the reasonable range this eval found (~0.60–0.675):
going higher only adds false refusals on answerable questions — it does not
fix the hard-negative overlap, since hard negatives already score above
0.60 regardless. There's no accuracy upside to picking a higher number in
that range, so the low end is the best to minimize false refusals.

## Open problem: hard negatives

0.60 (or anything else absolute) refuses easy negatives but not hard ones.
Fixing that is a different kind of change — e.g. a reranker, an
answer-level "is this actually supported by the extract" check, or a
hard-negative-aware classifier — not a threshold adjustment. Parked, not
solved, by this change.

## Caveat: this threshold is not portable

`0.60` is a property of this embedding model (`gemini-embedding-001`) and
this specific 10-chunk corpus's score distribution, not a universal
retrieval-quality constant. If either changes — a different embedding
model, a re-chunked or larger policy document set, additional documents —
**re-run this eval before trusting the threshold still means anything.** A
score distribution shift could silently turn 0.60 back into either "refuses
everything" or "refuses nothing," exactly like 0.35 turned out to already
be doing here.
