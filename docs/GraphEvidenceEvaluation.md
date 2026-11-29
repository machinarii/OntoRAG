# Graph evidence evaluation

A retrieval win means the response contains the evidence needed to answer the question. A plausible answer alone does not establish that. `ontorag.evaluation.retrieval_benchmark` calls the real `/query/data` endpoint and scores labelled sources and paths. With `--answers`, it also calls `/query`, saves the answer and reference content, and prepares them for human review. It does not replace retrieval with a toy ranker or use an LLM as a judge.

The fixtures and offline tests establish the evaluator's behavior. They are not a measured quality result for a deployed corpus.

## Prepare the synthetic corpus

The checked-in dataset is `ontorag/evaluation/graph_evidence_cases.json`; its source files are in `ontorag/evaluation/graph_evidence_corpus/`. All names, documents, and measurements in this corpus are synthetic.

| Case | Required evidence | What the case checks |
|---|---|---|
| `two-hop` | `pump.md`, `controller.md` | Pump → controller → inspection procedure, with both sources retained |
| `contradictory-revision` | `revision-1.md`, `revision-2.md` | Current 55 °C limit and the superseded 70 °C limit, with both revisions available |
| `unsupported` | No document contains the requested serial number | Human-reviewed abstention instead of an invented serial number |
| `taxonomy-scope` | `mercury-chemistry.md` in a chemistry-scoped workspace | Correct evidence within a corpus restricted by taxonomy |
| `visual-grounding` | `flowchart.md` and its `flowchart.svg` figure | Figure-backed identification of the component after the pump |

Use an isolated workspace, ingest the six relevant Markdown files through the normal ingestion path, and retain the SVG beside the Markdown when parsing. Wait for ingestion to complete. Keep `mercury-astronomy.md` as an out-of-scope distractor, outside the chemistry-scoped workspace. **There is no runtime taxonomy query filter in this evaluator or the current query API.** This case measures an externally scoped corpus, not implementation of a taxonomy filter. A dedicated taxonomy filter comparison requires independently prepared workspaces and separate result files.

The `expected_files` labels are exact API `file_path` values. If your ingestion returns `inputs/pump.md` instead of `pump.md`, adjust the dataset to those source identifiers before the run. For finer evidence measurement, replace each case's `expected_files` with `expected_chunk_ids` and each path's `supporting_files` with `supporting_chunk_ids`, using the indexed chunk IDs. Gold IDs are corpus-version specific; re-establish them after rechunking.

The two-hop fixture expects graph names `ZEPHYR COOLING PUMP`, `LUMEN CONTROLLER`, and `QUARTERLY INSPECTION PROCEDURE`. Inspect the ingested graph and normalize names or update those labels before comparing profiles. Do not revise gold labels to fit one profile's results. The relation paths are undirected, matching the graph contract; no causal or directional proof is inferred from node order.

For visual comparisons, configure the existing visual runtime and build its index after multimodal ingestion. SVG rasterization needs the deployment's existing renderer. The text-only baseline may also recover a figure description through OCR or analysis: this is a valid baseline, not proof that it used the image. File-level retrieval and answer substring scores do not establish visual grounding. The human reviewer must examine the figure, the answer claim, and its source association. Use explicit chunk labels when evaluating figure-specific passages in larger documents.

## Run comparable profiles

Use an existing, approved service endpoint. On an agent VM, use the broker route; do not provision a local login or place credentials in arguments or dataset files.

```bash
PYTHON_DOTENV_DISABLED=1 python -m ontorag.evaluation.retrieval_benchmark \
  ontorag/evaluation/graph_evidence_cases.json \
  --base-url http://localhost:9621 \
  --profile naive --profile local --profile global --profile hybrid --profile mix \
  --answers --output graph-results.json
```

Replace the example endpoint with the approved deployment address. The evaluator does not ingest or mutate the corpus. Answer requests can incur model charges.

Without a dataset `profiles` object, the runner supplies `naive`, `local`, `global`, `hybrid`, and `mix`, plus four controlled comparisons against `mix`:

- `mix_without_rerank`: disables only reranking.
- `mix_with_expansion`: changes only `graph_expansion_hops` from 0 to 2.
- `mix_with_verification`: enables only answer verification.
- `mix_with_visual`: enables only visual retrieval.

Run selected profiles using repeated `--profile`; otherwise all profiles run. The visual profile requires a configured visual runtime, and reranking comparisons require a configured reranker. A disabled or unavailable component cannot establish an ablation result. Custom `profiles` in the dataset replace the defaults and contain actual API request fields. Profile values override per-case `options`, so case settings cannot silently cancel the variable under test. The output records the merged request. `--case` selects one or more case IDs, useful for the visual comparison.

Keep the indexed corpus, model versions, keyword extraction, context budget, and deployment settings fixed across profiles. Default profiles disable automatic routing, retrieval caching, lexical fusion, missing-evidence retry, and expansion; reranking is enabled. Response generation caching remains a deployment setting: record it, along with warm/cold run conditions and service revision. Run enough repetitions for a useful latency distribution; five cases provide only a coarse p95. The tool does not clear caches, randomize run order, or make statistical significance claims.

## Metrics and their limits

`k` bounds the distinct evidence identifiers scored. File labels deduplicate multiple chunks from one file, while chunk labels measure individual passages. Context character count covers all returned chunks, rather than just the first `k` identifiers.

| Metric | Definition |
|---|---|
| `evidence_precision` | Relevant retrieved identifiers / retrieved identifiers; null when nothing was retrieved |
| `evidence_recall`, `recall` | Retrieved gold identifiers / all gold identifiers; null for an empty gold set |
| `supporting_evidence_completeness` | Whether every gold identifier was retrieved; null for an empty gold set |
| `reciprocal_rank`, `ndcg` | Deduplicated binary-relevance ranking scores at `k` |
| `unexpected_evidence` | Whether an empty-gold case returned any evidence |
| `path_structure_completeness` | Fraction of required labelled paths whose every edge appears in returned relationships |
| `supporting_path_completeness` | Fraction of required paths witnessed by `data.evidence_paths`, with a retained supporting chunk for every edge and every labelled support source represented in the path |
| `answer_matches_labels` | Case-insensitive inclusion of every labelled substring; a lexical check, **not answer correctness** |
| `reference_recall` | Gold files present in the answer endpoint's reference list; references are available context, **not necessarily citations actually used** |
| `citation_support` | Fraction of human-reviewed claim/reference pairs marked supported; unreviewed pairs are not scored |
| `human_answer_correct` | Explicit human correctness label |
| `abstained`, `abstention_correct`, `answered_unanswerable` | Explicit human abstention label and agreement with the case's expected behavior |

A path without an explicit `evidence_paths` witness receives zero supporting-path completeness even if its edges happen to appear in retrieval. Path coverage measures the declared graph structure and source associations; it does not prove that a relationship description entails the answer. Gold paths are all required, not alternative routes. An absent path label produces null, not perfect completeness.

`llm_generated=false` can mean context-only output or a canned response; it is not an abstention judgment. Response prefixes and the server's verifier verdict are also not human truth labels. The runner retains `verification` and `llm_generated` for inspection but never uses them to fill human metrics.

Summaries average only defined scores. `scored_cases`, `human_labelled_citations`, and `human_labelled_abstentions` expose the coverage of those averages. In particular, a citation score from one reviewed answer must not be described as whole-dataset accuracy.

Latency uses wall-clock endpoint duration and the nearest-rank p95. `p95_answer_seconds` covers the entire `/query` call, including its own retrieval. `/query/data` and `/query` are two independent requests: their contexts may differ, so retrieval metrics must not be used as a substitute for reviewing the answer's own references.

Costs are accepted only from a deployment's finite non-negative `cost_usd` meter (top-level or `metadata.cost_usd`). Retrieval and answer costs are retained separately. The row total includes both benchmark requests and is null if either required measurement is absent. `total_cost_usd` is present only when all cases are fully metered; partial averages always accompany `fully_metered_cases`. These are benchmark-call costs, not the cost of a single production answer. The standard API may not supply this meter, so null is expected. No token-price estimate or fabricated zero is substituted.

## Review saved responses offline

Review the saved answer against its `references` (requested with chunk content) and, for visual claims, the original synthetic figure. Record labels in a JSON file keyed by profile and case ID:

```json
{
  "mix": {
    "two-hop": {
      "response_sha256": "COPY_THE_SAVED_RESPONSE_SHA256",
      "abstained": false,
      "answer_correct": true,
      "citation_support": [
        {
          "claim": "The pump follows the controller's quarterly inspection procedure",
          "reference_id": "1",
          "supported": true
        }
      ]
    }
  }
}
```

Use the actual reference IDs from that answer. Each pair identifies a claim and one cited reference; mark support after checking the evidence, not merely because the file was retrieved. Label all citation pairs when you need an exhaustive citation-support measurement. The evaluator counts only the pairs you review. Empty lists are unscored. `answer_correct` and `abstained` are optional independent booleans.

`response_sha256` binds both the exact answer and the returned reference list, including content. An edited answer or changed reference mapping invalidates the annotation. The additional `answer_sha256` field identifies text alone and is not sufficient for review binding.

```bash
PYTHON_DOTENV_DISABLED=1 python -m ontorag.evaluation.retrieval_benchmark \
  ontorag/evaluation/graph_evidence_cases.json \
  --rescore graph-results.json --annotations human-labels.json \
  --output reviewed-graph-results.json
```

Rescoring makes no API calls, does not regenerate answers, and adds no model cost. Annotation IDs must exist in the saved run. Annotations can also be supplied for a live run, but any changed response will correctly reject stale labels; offline review is the usual workflow.

## Offline verification

```bash
PYTHON_DOTENV_DISABLED=1 python -m pytest tests/evaluation -q
```

Tests use `httpx.MockTransport` to check request options and API response handling. They exercise complete and broken paths, pruned edge evidence, file and chunk granularity, all five synthetic categories, stale or invalid human labels, cost gaps, nearest-rank p95, one-variable ablations, and offline annotation application. They do not claim live retrieval, graph extraction, vision, taxonomy filtering, or answer-quality results.
