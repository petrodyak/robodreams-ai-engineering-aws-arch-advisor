# AWS Quotas & Architecture Advisor repository review

**Baseline:** `2cabe51` on `step-26-report`, reviewed on 2026-12-02 with the working-tree changes present at the time.

The security, architecture, and production reviewers completed their independent reviews. This handoff contains **13 P2 and 10 P3 findings**. No P0 or P1 finding was confirmed. Use the finding IDs to track fixes and deferrals. Line references point to the review baseline.

## P2

### P2-01 — An open finding can be updated without confirmation

The `already_open` branch updates `architecture_hash` before calling `guard()`. An in-memory SQLite check reproduced the update with `confirm=False`, which is also how `--yes-never` responds. The old summary and source then appear to apply to the new architecture version. The eval counts `recorded`, `reopened`, and the dropped-connection case, so its `unconfirmed_actions` metric misses this mutation. The zero in the historical report should be interpreted within that measurement scope. [findings.py:185](../src/agent/findings.py#L185) · [store.py:378](../src/agent/store.py#L378) · [evals/agent/run.py:336](../evals/agent/run.py#L336) · [REFLECTION.md:148](../REFLECTION.md#L148)

Keep a same-version repeat read-only. Require confirmation before changing versions, and update the hash and evidence together in a conditional transaction. Count the mutation in the audit metric. Verify that a refusal leaves the row intact, a same-hash retry needs no confirmation, and an approved refresh changes both the version and the evidence.

### P2-02 — SQLite state crosses team boundaries

Facts, rules, and episodes are read from shared storage and added to the model context. The standalone findings commands use the same database before resolving `TEAM`, and the finding key omits team. When multiple teams share an installation, one team can see or resolve another team's findings, and identical architecture IDs can collide. This limitation is documented for Stage 3. [session.py:209](../src/agent/session.py#L209) · [cli.py:168](../src/agent/cli.py#L168) · [cli.py:222](../src/agent/cli.py#L222) · [store.py:55](../src/agent/store.py#L55) · [REPORT-hw3.md:488](../REPORT-hw3.md#L488)

Scope state and CLI operations by team. Add team to the schema, keys, and queries, or use one database per team. Define how to handle existing rows whose ownership cannot be established. Verify with two teams sharing an architecture ID, with independent memory and findings and denied cross-team listing or resolution.

### P2-03 — MCP trusts the target of a team-directory symlink

The registry resolves the team directory before checking the architecture path. The architecture loader then compares the document's team with the resolved parent folder. If a registry editor replaces a team directory with a symlink, a lookup can read another team's document. The reviewed tree had no such symlinks. [registry.py:88](../src/mcp_server/registry.py#L88) · [registry.py:122](../src/mcp_server/registry.py#L122) · [registry.py:135](../src/mcp_server/registry.py#L135) · [server.py:57](../src/mcp_server/server.py#L57)

Reject symlinked team directories, validate their location against the canonical registry root, and compare the payload's team with the requested team. Verify that ordinary files still work and that startup, listing, and lookup reject out-of-scope directory references.

### P2-04 — Make recipes interpolate question text into shell source

`make ask` and `make agent-ask` expand `$(Q)` into the recipe before the shell parses it. Shell syntax in question text can execute a local command under the operator's account. [Makefile:53](../Makefile#L53) · [Makefile:145](../Makefile#L145)

Pass questions through stdin or a literal environment value that the recipe passes to Python as a single argument. Use a local stub to verify that punctuation, quotes, dollar signs, and multiline text reach the CLI unchanged.

### P2-05 — Feedback and tracing can expose conversation content

`/down <comment>` appends the full question, answer, and comment to the tracked `evals/agent/feedback_candidates.jsonl`. When Langfuse is configured, the sink sends questions, answers, tool arguments, and excerpts of tool results. These paths can expose internal content entered during normal use. No actual disclosure was established. [session.py:95](../src/agent/session.py#L95) · [session.py:262](../src/agent/session.py#L262) · [tracked feedback file](../evals/agent/feedback_candidates.jsonl) · [tracing.py:244](../src/agent/tracing.py#L244) · [tracing.py:296](../src/agent/tracing.py#L296) · [tracing.py:335](../src/agent/tracing.py#L335)

Write interactive feedback under ignored `var/` and provide an explicit export for reviewed fixtures. Send only metrics and identifiers to Langfuse by default. Make text export opt-in and redact sensitive content before sending it. Verify against a fake sink and a temporary checkout using synthetic sensitive values.

### P2-06 — The pinned PDF parser is affected by published advisories

`uv.lock` pins `pypdf==6.20.1`, which is affected by parsing hangs and excessive memory use. The RAG downloader parses a received PDF to compute its normalized-text hash, so hash validation happens after parsing. A problematic PDF can stall or exhaust the importer. [uv.lock:1614](../uv.lock#L1614) · [download_rag_corpus.py:41](../scripts/download_rag_corpus.py#L41) · [download_rag_corpus.py:55](../scripts/download_rag_corpus.py#L55) · [extract_pdf.py:136](../src/rag/ingest/extract_pdf.py#L136) · [CVE-2026-119203](https://github.com/advisories/GHSA-5849-834g-hvw5) · [GHSA-5chg-c4f3-fw2p](https://github.com/py-pdf/pypdf/security/advisories/GHSA-5chg-c4f3-fw2p) · [GHSA-vxwm-8m4v-3m2w](https://github.com/py-pdf/pypdf/security/advisories/GHSA-vxwm-8m4v-3m2w)

Update the dependency declaration and lockfile to at least `7.2.0` for these advisories. Run the extraction and ingestion regressions against the updated parser. Apply time and memory limits to parsing external PDFs and verify that a parser failure is reported without blocking subsequent documents.

### P2-07 — Rejections lose architecture and version scope

An in-memory check reproduced a rejection for an old hash resolving a finding for a newer hash. The rejection stores the old version, then resolves the open row by ID without comparing hashes. The critic also receives a single set of best-practice IDs from every architecture read in a session, so a rejection for one architecture can suppress a finding on another. [session.py:242](../src/agent/session.py#L242) · [session.py:293](../src/agent/session.py#L293) · [critic.py:132](../src/agent/critic.py#L132) · [store.py:402](../src/agent/store.py#L402)

Preserve the `(architecture_id, architecture_hash, best_practice)` key through the critic. Store the rejection and resolve the matching version in one transaction. Verify that a stale rejection leaves the newer finding open and that a rejection for architecture A leaves the same practice eligible on B.

### P2-08 — Concurrent finding writes violate idempotency

SQLite runs the initial `SELECT` before the write transaction starts. A two-connection check produced `IntegrityError UNIQUE` during concurrent creation and a double increment of `reopened_count` during concurrent reopening. The losing caller receives an error or a misleading transition status. [store.py:347](../src/agent/store.py#L347)

Use `BEGIN IMMEDIATE` before reading or an atomic conditional UPSERT, and derive the response from the actual row transition. Verify that racing calls create or reopen once and that the other caller receives `already_open`.

### P2-09 — Agent limits allow overspending and late tool execution

With the current limits and a stubbed model, one run reached 238,000 tokens and $0.0558 against limits of 200,000 and $0.05. Another run started a write at 249 seconds against a 240-second deadline. The loop checks limits before a model call, accounts for usage after the call returns, and runs the full tool batch before its next check. A terminal response can therefore report `answer` after exceeding a limit. [loop.py:198](../src/agent/loop.py#L198) · [loop.py:239](../src/agent/loop.py#L239) · [loop.py:273](../src/agent/loop.py#L273) · [agent.yaml:35](../config/agent.yaml#L35)

Reserve input and maximum output costs before each call. Recheck actual usage after the response and the remaining time before each tool, using the smaller of the remaining time and its timeout. Exclude only time spent waiting for a human confirmation. Verify with a fake clock and stubbed usage that exhausted budgets prevent further tool dispatch, including writes, and produce the corresponding stop reason.

### P2-10 — An MCP transport failure persists for the rest of the chat

The MCP wrapper converts transport exceptions to `UNAVAILABLE`. The CLI opens one MCP session for the whole chat and has no restart path. If the child process dies, later requests in the same chat still cannot access architectures or quotas. This is the documented F43 limitation. [mcp_client.py:248](../src/agent/mcp_client.py#L248) · [cli.py:234](../src/agent/cli.py#L234) · [REPORT-hw3.md:90](../REPORT-hw3.md#L90)

Distinguish transport loss from errors returned by an individual tool. On transport loss, restart the stdio session within a bounded timeout and retry only read operations. Verify by stopping a local MCP subprocess during a test and checking that a subsequent lookup recovers in the same chat.

### P2-11 — A local trace failure hides the result of an already committed action

An injected `OSError` during the JSONL write propagated out of the trace context and skipped Langfuse `end`. Conversation history is saved after that block, while a finding may already have committed. The operator receives an error without knowing whether the write took place. [tracing.py:184](../src/agent/tracing.py#L184) · [session.py:402](../src/agent/session.py#L402)

Isolate local trace write failures, report the observability failure, guarantee span cleanup, and save the user and assistant messages in one transaction. Verify that an injected trace failure preserves the completed action result and leaves a complete history pair.

### P2-12 — The RAG quality gate can pass on technical failures or missing verdicts

Provider `refusal` and `max_tokens` without a valid answer are represented as `found=False` and counted as correct abstentions for no-answer questions. Invalid faithfulness verdicts are excluded from the denominator. The stubbed scores `[1.0, None, None, None]` therefore passed a 0.90 threshold. [answer.py:257](../src/rag/answer.py#L257) · [scorers.py:27](../evals/scorers.py#L27) · [judge.py:92](../evals/judge.py#L92) · [score.py:55](../evals/score.py#L55)

Represent technical failures separately from supported abstentions. Require a valid verdict for each eligible answer and report verdict coverage in the gate output. Verify the result with fake provider and judge responses, including a genuine abstention and a malformed or incomplete verdict.

### P2-13 — The critic accepts unsupported AWS guidance

The critic checks that labels exist and asks for at least one citation after relevant retrieval. It does not check whether each AWS claim is supported. After an all-low search it also drops the citation requirement entirely. In the stored `t32` runs retrieval was rated high, yet the answers mixed cited statements with unsupported AWS instructions. The third run passed because the eval's forbidden-phrase list missed the wording. [session.py:366](../src/agent/session.py#L366) · [critic.py:114](../src/agent/critic.py#L114) · [REPORT-hw3.md:195](../REPORT-hw3.md#L195) · [REPORT-hw3.md:483](../REPORT-hw3.md#L483)

Validate evidence at the claim level and have the agent abstain when it has no support. Use the stored `t32` false pass and another unseen no-answer question as negative fixtures. Include a positive control with a valid source so the check still accepts supported advice.

## P3

### P3-01 — A finding can cite a chunk unrelated to its best practice

The write path checks separately that the BP exists in the corpus and that the label belongs to a current document retrieved in the session. A confirmed finding can therefore carry an unrelated source. Associate best-practice IDs with eligible chunks and validate that association before confirmation. Verify that an unrelated label is rejected and a matching source is accepted. [findings.py:164](../src/agent/findings.py#L164) · [search_tool.py:152](../src/agent/search_tool.py#L152)

### P3-02 — A quoted or negated preference can become persistent memory

`remember` accepts a value based on its presence in the current text. A quotation, example, or negation can satisfy the same condition as a preference and affect later sessions. Require an explicit memory command or confirmation. Verify that quoted and negated mentions do not create or overwrite a fact. [context.py:72](../src/agent/context.py#L72)

### P3-03 — The agent eval can exit successfully with zero passing tasks

`exit_code()` checks only `errors`. A summary with zero passes and functional failures can return 0, so the exit code alone is unsuitable as a quality gate. Add an explicit gate mode with pass and validity criteria if the runner is used for automation. Verify that the gate rejects zero passes and excessive invalid results. Stage 3 live evals currently run manually. [evals/agent/run.py:587](../evals/agent/run.py#L587) · [REPORT-hw3.md:491](../REPORT-hw3.md#L491)

### P3-04 — The RAG gate can test a larger context than the CLI

The gate uses `max(context_budget, 480 * k)` while the CLI applies the configured budget directly. In a simulation with a 1,000-token budget, the CLI sent two chunks and the gate sent five. The current configuration gives both paths the same effective budget. Pass `cfg.context_budget` directly in the gate and reserve the override for sweeps. Verify CLI and gate parity with a small budget. [evals/run.py:426](../evals/run.py#L426) · [evals/answers.py:37](../evals/answers.py#L37) · [answer.py:214](../src/rag/answer.py#L214)

### P3-05 — CI can pass with stale committed JSON Schemas

The CI target runs `make check`, which regenerates both schemas before pytest compares them with their generated form. A PR can pass with a stale schema still committed. Run a read-only comparison or fail on a schema diff after generation. Verify that CI fails when a source model changes without its matching schema update. [Makefile:175](../Makefile#L175) · [check.yml:30](../.github/workflows/check.yml#L30)

### P3-06 — Several GitHub Actions use mutable tags

Checkout, cache, and artifact actions are loaded by version tag, including in the job that uses the Anthropic secret. Moving a tag can change the job's executed code without a repository diff. Pin these actions to verified full commit SHAs and set `persist-credentials: false` for checkout where no later step needs Git authentication. Verify workflow references and permissions in a keyless check. [evals.yml:71](../.github/workflows/evals.yml#L71) · [evals.yml:83](../.github/workflows/evals.yml#L83) · [evals.yml:99](../.github/workflows/evals.yml#L99) · [check.yml:23](../.github/workflows/check.yml#L23) · [GitHub Secure use reference](https://docs.github.com/en/actions/reference/security/secure-use)

### P3-07 — Extraction estimates take a different input path from extraction runs

`--estimate --set holdout` reads from `data/raw` and reproduced a `FileNotFoundError`. With `--parts`, the estimator counts one full-document request while extraction sends separate requests with repeated context. Pass the selected input directory and parts mode into a common request-preparation path. Verify both modes with a fake token counter. [main.py:89](../main.py#L89) · [main.py:143](../main.py#L143) · [pipeline.py:426](../src/extract/pipeline.py#L426)

### P3-08 — Extraction resume and metrics accept mixed sampling settings

Changing `temperature` while keeping the sampling name `t0` passed the provenance check. The run can then combine records from different configurations under one ID and publish misleading aggregates. Compare stored `Sampling` settings when resuming and reject mixed settings when aggregating. Verify that changing sampling values under the same name triggers an explicit mismatch. [pipeline.py:520](../src/extract/pipeline.py#L520) · [pipeline.py:589](../src/extract/pipeline.py#L589) · [metrics.py:122](../src/extract/metrics.py#L122)

### P3-09 — The RAG reader can reject its own valid JSONL

`splitlines()` splits on U+2028 inside a JSON string. A preserved HTML `<pre>` block can contain this character, and a local check reproduced the parse failure. Such a chunk can prevent the index from loading. Iterate over physical file lines or split only at LF. Verify round-trip loading for chunks containing U+2028 and U+2029. [index.py:32](../src/rag/index.py#L32) · [extract_html.py:110](../src/rag/ingest/extract_html.py#L110)

### P3-10 — A corrupt embedding cache blocks startup

The cache writer truncates and rewrites the live file, and the loader calls `json.loads()` without a recovery path. An interruption can leave startup broken until someone deletes the cache. Write atomically through a temporary file and rebuild the disposable cache after a decode failure. Verify that a deliberately incomplete cache can be replaced and that an intact cache is reused. [index.py:47](../src/rag/index.py#L47)

## Verification performed

- Ran the full local suite in an isolated checkout with provider credentials removed. **773 tests passed**, including MCP stdio integration. Ruff lint, Ruff format check, agent eval lint, `uv lock --check --offline`, and `git diff --check` passed. Both generated JSON Schemas matched their current definitions in a read-only comparison.
- Checked 2,869 structure-aware chunks and 3,102 fixed chunks. IDs were unique within each corpus and the hashes for all 34 sources matched the manifest. Reviewed selected stored eval outputs and traces. A pattern scan across 616 text files found no matches for common credential formats.
- Reviewed the modified reflection, its untracked drafts, and the three agent TOML files. `REFLECTION-updated.md` matched `REFLECTION.md` in the first snapshot and was absent in the final snapshot. The late-added `.agents/skills/validate-project/SKILL.md` was inspected separately.
- No paid model calls were made. Two temporary SQLite files were accidentally created in the checkout during one local check and removed by the reviewer who created them. The reviewers did not edit existing project files during the audit.

## Remaining verification

Live model evals, Ollama, a full rebuild from AWS source documents, actual Langfuse exports, and the GitHub Actions and `weekly-evals` environment settings were outside the executed checks. The sandbox could not resolve the OSV endpoint for a full dependency audit. Selected vendor advisories were verified individually. The pattern scan covered the working tree at the time of review, and a full Git-history scan remains open.
