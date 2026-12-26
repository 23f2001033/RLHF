# Findings

I read the repo and reproduced the issues below on my machine. The top 3 are fixed in this fork, with tests in `tests/test_top3_regressions.py` that fail on the original code. Line numbers refer to the original commit (51727ca).

## Top 3

### 1. One rollback during a query freezes the whole server

**Where:** `apps/server.py:288` and `:303`, `apps/serving_manager.py:80` and `:104`

`/models/rollback` and `/models/promote` are `async def` but call the serving manager directly. The manager waits on a `threading.Condition` until all readers finish. A `/query` in progress is a reader, and it can only finish on the same event loop that is now blocked. Neither side can move, so even `/health` stops answering until the process is restarted.

**Reproduced:** start one slow `/query`, send `/models/rollback` while it runs. The stack trace stops at `serving_manager.py:105`. Without the rollback the same query returns 200.

This hits a normal operator too, because rollback is what you reach for while traffic is live.

**Fix:** the swap runs in a worker thread, behind an `asyncio.Lock` so many swap requests cannot use up the thread pool that queries need.

**Careful with the obvious alternative:** the read lock counts readers by thread id, and all requests share one event loop thread, so it looks like the ids should become per request. Doing only that would block the event loop again when a new query arrives during a pending swap. The remaining cost is that a swap can wait a long time under steady traffic.

### 2. `/query` can read internal pages, and it saves them for everyone (SSRF)

**Where:** `ingestion/sources/crawler.py:71-88`, `ingestion/sources/base.py:53`, `ingestion/router.py:50`

A query containing a word like `python` is routed to the crawler, which uses the query itself as a URL. `canonicalize_url` checks the scheme and file extension but never the host, and redirects are followed.

**Reproduced:** with a test page on loopback, the query `http://127.0.0.1:<port>/admin?x=python` was fetched, passed the quality filter, and came back as evidence. It was also written to `knowledge_corpus.jsonl`, so a later ordinary question from anyone returned the same private text.

**Limit:** the page needs about 50 words of normal prose to pass the filter, so short JSON replies are fetched but not returned.

**Fix:** a request hook resolves the host and refuses non-public addresses. It runs on redirects too. DNS can still change between the check and the connection, so production also needs outbound firewall rules.

### 3. The release gate approves a model that only pastes the prompt back

**Where:** `training/m3_sft/hf_worker.py:387-425`

The benchmark prompt includes the ground truth context and names the required citation. The score then rewards keywords, that citation, and word overlap with the same context. So copying the prompt is a winning strategy, and the statistics after it are measuring the wrong thing correctly.

**Reproduced:** I scored "context pasted back plus citation" against the suite's own reference answers on all 30 cases.

| Answers | Mean score |
|---|---|
| Context pasted back | 4.12 |
| Suite's reference answers | 3.34 |

With pilot settings I chose (std 0.5, minimum gain 0.3) the gate returned `PROCEED_DEPLOY`, 95% CI +0.449 to +1.120, p = 0.0001.

**Fix:** answers that reproduce more than half of the context's 8-word sequences are capped at 2.0. Pasted answers now average 2.00 and the reference answers stay at 3.34. This stops plain copying only. A held-out judge that does not share text with the prompt would be the proper solution.

## Also found, not fixed here

- **Semantic cache returns the answer to a different question.** The default embedder hashes characters, so at the 0.95 threshold "Is it safe to take ibuprofen..." and "Is it **not** safe to take ibuprofen..." match at 0.975, and the same question about 2023 and 2024 matches at 0.974. (`orchestration/semantic_cache.py:83`, `retrieval/dense.py:12`)
- **DPO trains on almost nothing at the default length.** `PreferenceCollator` cuts at 128 characters from the right. On the repo's own 5 pairs, 0 to 17 characters of each answer survive, and in 2 of the 5 the chosen and rejected inputs are identical, so they give no learning signal. (`training/m5_preference/dataset.py:67`)
- **Citation checker ignores word order.** "Germany defeated France" scores 1.0 against a source saying France defeated Germany. (`evaluation/citation_verifier.py:301`)
- **The cache is checked after live web collection**, which sits behind one global lock, so a cached answer can wait on someone else's slow crawl. (`apps/server.py:183`) By reading only.
- **Documents are marked as seen before curation**, so a rejected page is never tried again. (`ingestion/router.py:152`) By reading only.
- **A rejected candidate can still be promoted** through `/models/promote`, because `candidate_model` is not cleared after the gate rejects it. (`orchestration/loop_orchestrator.py:441`) By reading only.
- **Unsafe checkpoint loading:** `torch.load(..., weights_only=False)` in 5 places runs code from an untrusted file. By reading only.

Missing authentication is already covered in the README, so I have not counted it.

## Test run

I ran on Windows with small stand-ins for `loguru`, `mmh3` and `trafilatura`. The existing suite has 5 failures there, before and after my changes, all from Windows refusing to delete open files. I did not run a real model or Ollama.
