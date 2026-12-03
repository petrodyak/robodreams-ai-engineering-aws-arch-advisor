---
name: validate-project
description: Coordinate a review of the AWS Quotas & Architecture Advisor with the project's security, architecture, and production reviewers. Use when asked to validate or audit this repository, a branch, a diff, or a release candidate.
---

# Validate the project

1. Determine the review scope from the request. For a whole-project review or when no narrower scope is given, review the current repository, including relevant staged, unstaged, and untracked changes. For a branch or diff review, use the requested comparison and inspect related code only as needed to verify impact. Tell each reviewer which scope to use.
2. In the main Codex chat, launch the following named project agents in parallel. Their definitions live in `.codex/agents/`. Give each the same review scope and ask for evidence tied to the implemented code.
   - `security-reviewer` checks defensive security, including credentials, dependencies, access controls, and the trust boundaries around RAG and MCP.
   - `architecture-reviewer` checks component contracts, data flow, state ownership, and architectural trade-offs.
   - `production-reviewer` checks operational reliability, CI and evaluation gates, observability, and recovery.
3. Wait for all three reviewers. If concurrency is limited, run the remaining reviewers as capacity frees up. If a named agent or delegation is unavailable, complete the relevant checks in the main chat where possible and disclose the fallback and any coverage gaps.
4. Verify the findings against the relevant files and execution paths. Merge duplicates, sort confirmed findings from P0 to P3, and give the file and line, evidence, practical impact, and a concrete fix for each. End with the scope, checks performed, and anything that remains unverified. If no findings are confirmed, say so. Use the user's language.

Review without modifying the checkout or changing external services. Use static inspection and existing local checks that can run without altering project files or calling paid model providers.
