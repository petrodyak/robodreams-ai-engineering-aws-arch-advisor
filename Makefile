# Every target runs inside the uv-managed .venv (`uv run` syncs it first if needed).
.PHONY: install data text rag-data ingest index retrieval-candidates retrieval-eval ask eval-estimate eval eval-sweep judge-estimate score calibration-sheet calibrate eval-ci eval-live rag rag-rebuild run estimate runs-md metrics schema gold-drafts gold-check check agent agent-ask agent-eval agent-estimate findings findings-resolve langfuse-check mcp-inspect agent-ablations serve guardrail-eval guardrail-live backup

# One Run = model × prompt version × sampling; override, e.g. `make run SAMPLING=t05`,
# `make run MODEL=qwen2.5-7b`, `make run SAMPLING=t05 GOLD=1` (Golden Set only), or
# `make run PROMPT=v2 SET=holdout` (the Held-out Set, step 12), or `make run PROMPT=v2 PARTS=1`
# (each chapter in two calls, step 13).
MODEL ?= claude
PROMPT ?= v1
SAMPLING ?= t0
GOLD ?=
SET ?= raw
PARTS ?=
RUN_ARGS = --model $(MODEL) --prompt $(PROMPT) --sampling $(SAMPLING) --set $(SET) $(if $(GOLD),--gold) $(if $(PARTS),--parts)

# create .venv and install the locked dependencies from uv.lock
install:
	uv sync

# source PDF -> data/pool/ (100 per-service PDFs) -> data/raw/ (30 selected)
data:
	uv run python scripts/split_pdf.py
	uv run python scripts/select_docs.py

# data/raw/*.pdf -> data/raw/*.txt (text "as is", only ligatures normalized)
text:
	uv run python scripts/extract_text.py

# HW 2 corpus: data/rag/manifest.csv -> data/rag/raw/ (34 public AWS documents, sha256-checked)
rag-data:
	uv run python -m scripts.download_rag_corpus

# HW 2 ingestion: data/rag/raw/ -> data/rag/chunks.jsonl (structure-aware chunks),
# chunks_fixed.jsonl (fixed-size baseline) and ingest_manifest.json; deterministic, committed
ingest:
	uv run python -m src.rag.ingest.pipeline

# HW 2 index: embeds both chunk files (cached in .cache/embeddings.json, models in .cache/models)
# and builds Qdrant :memory: + BM25; prints the counts
index:
	uv run python -m src.rag.index

# HW 2 labelling sheet: vector top 10 + BM25 top 10 per answerable item -> evals/labels/
retrieval-candidates:
	uv run python -m scripts.retrieval_candidates

# HW 2 retrieval eval: 5 configurations of spec §5 -> evals/results/retrieval.json (local, no API)
retrieval-eval:
	uv run python -m evals.run retrieval

# The question of `make ask Q="..."` and `make agent-ask Q="..."` reaches Python as one argument and
# is never run. With "$(Q)" in a recipe the shell parsed the question as its own source (review v1,
# P2-04). `$(value Q)` takes it without make expanding it, `:=` keeps it that way, and the recipes
# read it from the environment ("$$QUESTION"). `unexport Q`: make passes a command-line variable to
# every recipe and expands it on the way, which would still run a `$(shell ...)` in the question.
export QUESTION := $(value Q)
unexport Q

# HW 2 one question: make ask Q="..." -> the cited answer, its sources and the cost (one Claude call)
ask:
	uv run python -m src.rag.answer "$$QUESTION"

# HW 2 answer eval: the cost estimate (free), the cached answer run, and the k = 3 / 5 / 8 sweep;
# RAG_PROMPT=v2 measures another prompt version without editing config/rag.yaml (also for score)
eval-estimate:
	uv run python -m evals.run estimate $(if $(RAG_PROMPT),--prompt $(RAG_PROMPT))

eval:
	uv run python -m evals.run answers $(if $(RAG_PROMPT),--prompt $(RAG_PROMPT))

eval-sweep:
	uv run python -m evals.run sweep $(if $(RAG_PROMPT),--prompt $(RAG_PROMPT))

# HW 2 scoring: judge cost (free count), scorers + judges over the latest run, the hand-label sheet,
# and the judges' agreement / kappa with the hand labels
judge-estimate:
	uv run python -m evals.run judge-estimate $(if $(RAG_PROMPT),--prompt $(RAG_PROMPT))

score:
	uv run python -m evals.run score $(if $(RAG_PROMPT),--prompt $(RAG_PROMPT))

calibration-sheet:
	uv run python -m scripts.calibration_sheet

calibrate:
	uv run python -m evals.run calibrate

# HW 2 held-out "I don't know" check (patch 20.7, F32): 10 no-answer questions written after prompt v2
# -> evals/results/heldout__*; cached like `make eval` ($0 on a clean clone), not part of the CI gate
eval-heldout:
	uv run python -m evals.run heldout $(if $(RAG_PROMPT),--prompt $(RAG_PROMPT))

# HW 2 gate, replayed (spec §8): recall@5 of hybrid_rerank, cached answers and verdicts, score,
# config/eval_thresholds.yaml -> evals/results/ci/; exit 1 on a broken threshold, a stale cache (no
# ANTHROPIC_API_KEY and a miss) or more than 30 new calls. $0 on unchanged inputs, so it cannot see
# a model that got worse; the workflow ran it until patch 20.8 (ADR-0014)
eval-ci:
	uv run python -m evals.run ci

# HW 2 gate, live (ADR-0014, the GitHub workflow runs it): the same gate with every answer and verdict
# asked anew, no cache read -> evals/results/live/<date>-run<N>/. About 64 Claude calls, ≈ $0.24 a run;
# needs ANTHROPIC_API_KEY; stops before call 81
eval-live:
	uv run python -m evals.run live

# HW 2 in one command (D6, amended 17.11 for F25): from the committed chunks.jsonl, the version every
# result was measured on: retrieval eval, the cached answer run, score. $0 and no key on a clean clone
rag: retrieval-eval eval score

# HW 2 rebuilt from the source documents: download, ingestion, then `make rag`. AWS updates its
# documents (a new Well-Architected Framework edition on 16.11.2026), so rag-data can fail on a
# changed document's hash, and a new chunks.jsonl makes cache misses (paid calls, F25)
rag-rebuild: rag-data ingest rag

# extract all 30 documents -> results/runs/jsonl/<run_id>.jsonl (resumable)
# + a readable mirror results/runs/md/<run_id>.md, rewritten after every record
run:
	uv run python main.py $(RUN_ARGS)

# rebuild every results/runs/md/*.md from results/runs/jsonl/*.jsonl (after a layout change)
runs-md:
	uv run python -m scripts.render_runs_md

# every results/runs/jsonl/*.jsonl -> results/metrics.csv (contract items 13, 17-19)
metrics:
	uv run python -m src.extract.metrics

# input tokens and their cost before a paid run (free count_tokens endpoint)
estimate:
	uv run python main.py $(RUN_ARGS) --estimate

# the JSON Schema both models receive -> docs/service-document.schema.json, and the HW 3
# architecture schema -> architectures/architecture.schema.json
schema:
	uv run python -m scripts.export_schema
	uv run python -m scripts.export_architecture_schema

# Golden Set (data/gold/README.md): drafts from claude__v1__t0 (never overwrites a file),
# then the list of endpoint rows to check by hand against the PDF
gold-drafts:
	uv run python -m scripts.make_gold_drafts --set $(SET)

gold-check:
	uv run python -m scripts.check_gold --set $(SET)

# HW 3 agent (spec §3, §13). The chat; one question with every [y/N] answered no; the task set
# (e.g. `make agent-eval ARGS="--tasks t19,t22a"`) and its cost estimate first (free count_tokens);
# the findings registry (var/agent.db) and marking one finding resolved.
agent:
	uv run python -m src.agent.cli $(if $(FAULTS),--faults $(FAULTS)) $(if $(filter adversarial,$(OVERLAY)),--overlay)

agent-ask:
	uv run python -m src.agent.cli --yes-never --ask "$$QUESTION"

agent-eval:
	uv run python -m evals.agent.run $(ARGS)

agent-estimate:
	uv run python -m evals.agent.run --estimate $(ARGS)

# the two ablations of spec §13: one search with the raw question and no search tool; no memory
agent-ablations:
	uv run python -m evals.agent.run --fixed-rag $(ARGS)
	uv run python -m evals.agent.run --no-memory $(ARGS)

findings:
	uv run python -m src.agent.cli --findings

findings-resolve:
	uv run python -m src.agent.cli --resolve $(ID)

# the MCP server alone, over the agent's own stdio client (spec D15): its tools, or one call,
# e.g. `make mcp-inspect TOOL=get_architecture ARGS='{"architecture_id": "payments-core"}'`
mcp-inspect:
	uv run python -m scripts.mcp_inspect --team $(or $(TEAM),data-platform) $(if $(TOOL),--tool $(TOOL)) $(if $(ARGS),--args '$(ARGS)')

# Langfuse keys and region (.env): one test trace, no Claude call ($0); prints the trace URL
langfuse-check:
	uv run python -m src.agent.tracing --check

# pre-commit gates (docs/GIT_RULES.md §1): all three always run, exit non-zero if any failed;
# `schema` first, so a schema.py change always lands in the documented schema file
check: schema
	@status=0; \
	uv run ruff check . || status=1; \
	uv run ruff format --check . || status=1; \
	uv run pytest || status=1; \
	uv run python -m evals.agent.lint || status=1; \
	exit $$status

# HW 4: the service without Docker, for development (spec §15); `docker compose up` is the one command
# `make serve FAULTS=503:model`: the provider outage of spec §12 (the fallback, the circuit, the alert)
serve:
	$(if $(FAULTS),FAULTS=$(FAULTS)) uv run uvicorn src.api.main:create_app --factory --host 127.0.0.1 --port 8000 --no-proxy-headers

# HW 4 benchmark (spec §13): a client of a running service (`CACHE=off make serve` first); paid
# through the service. BENCH_KEY is the benchmark's own key (config/api.yaml: bench).
# make bench LABEL=baseline [CONCURRENCY=4] [PASSES=3]
bench:
	uv run python -m evals.bench.run --label $(LABEL) --passes $(or $(PASSES),3) --concurrency $(or $(CONCURRENCY),1)
	uv run python -m evals.bench.report evals/bench/results/$$(date -u +%F)-$(LABEL).csv

# the summary again, from a CSV of the benchmark and the service's trace file
bench-report:
	uv run python -m evals.bench.report $(CSV)

# HW 4 guardrail evals (spec §10): the input check over evals/guardrails/cases.jsonl, no model call
guardrail-eval:
	uv run python -m evals.guardrails.run

# HW 4: two live requests (paid, about $0.02) to a service started with OVERLAY=adversarial
# (e.g. `OVERLAY=adversarial make serve`); writes evals/guardrails/results/live-<date>.json
guardrail-live:
	uv run python -m evals.guardrails.run --live

# a consistent copy of every team database -> var/backup/<date>/ (README, Operations)
backup:
	uv run python scripts/backup_state.py
