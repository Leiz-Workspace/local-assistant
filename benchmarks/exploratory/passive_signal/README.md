# Exploratory analysis for ADR-216 (passive RAG inclusion signal)

**Exploratory only.** Both splits of the passive-RAG v1 and v2 sets were exposed by their
official runs. The documents are synthetic and n is small (v2: 80 answerable, 26 `near`,
34 `far`). Nothing here is acceptance evidence, and nothing here may be used to choose τ
for the v3 blind set (ADR-216 §9).

## `official_scores.py`

Re-analyses the **official** v2 scores at production `top_k = 4`. It reads only:

- the official v2 report, `data/evaluations/rag-hit5-v2-20261211/official/report.json`
  (outside git; SHA-256 `bfa0ba6007e3d70e71815dd16704954e98b209a0a539693f026a039add9ad76c`);
- the committed v2 manifest, `benchmarks/fixtures/rag_hit5_v2/manifest.json`, which supplies
  the language of each document for the cross-lingual split.

It runs no model and opens no network connection. It touches no service and writes nothing.

```bash
# from ai/
uv run --no-sync python benchmarks/exploratory/passive_signal/official_scores.py \
  --report data/evaluations/rag-hit5-v2-20261211/official/report.json \
  --manifest benchmarks/fixtures/rag_hit5_v2/manifest.json
```

It prints six sections. ADR-216 §8.1 quotes them.

| Section | What it shows |
|---|---|
| A | Best score of the expected document in the top 4, by split and language; cross-lingual and same-language top-1 medians. |
| B | Off-topic top-1 score by split, kind and language. |
| C | AUC of answerable > near and answerable > far, for seven score-shape features, plus top-1 AUC by language. |
| D | Floor sweep: hit@4, near included and far included, by split. |
| E | Relative pruning `score >= max(τ, s1 - 0.08)`: hits, chunks from other files, and mean passages. |
| F | Dev-only τ rules applied to held-out. The rules are `plateau-median-v2` counted on far only, the tolerant plateau with an H* floor, dev far max + 0.03, and `far-floor-v3` (ADR-216 §9.3). |

## What is not here

ADR-216 §8.2-§8.5 cite four other analyses as scratch work and summarise them:

- the dense re-encoding;
- the Qwen3-Reranker-0.6B pass;
- the small-LM answerability proxy;
- the lexical and identifier-veto features.

None of them is committed here because none is self-contained. They load model weights, or they read vectors that a model produced in a scratch directory.
