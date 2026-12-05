---
status: accepted
date: 2026-12-05
---

# Personal data is masked at the model input and at the trace writer

A client may paste a phone number, a taxpayer number or an access key into a question. The HW 4
brief grades masking before the model *and* before the logs, and names "masked for the model, written
whole to the trace" as a mistake. The HW 3 tracer has two exits, the local JSONL file and the
Langfuse mirror, and both received the question as typed (F62: "Langfuse receives unredacted text").
Decided in the spec (D37, 05.12).

## Decision

- **Rules in code, written for this project**: e-mail addresses, phone numbers (the Ukrainian forms
  and a general international one), the Ukrainian taxpayer number (accepted only when its checksum
  holds), payment cards (Luhn), Ukrainian IBANs, AWS access key ids and secret-looking keys. A match
  becomes a numbered mask (`<PHONE_1>`); the mapping lives only in the memory of the request.
- **Before the model.** The question is masked before the agent sees it. The cache key and the
  cached answer are built from the masked text.
- **At the one trace writer.** The tracer takes a `redact` function from the service and applies it
  to everything it hands to either exit. A new call site cannot forget to mask, because it has no
  other way to write a trace. The log uses the same function.
- **On the way out.** The answer is unmasked for the client who sent the data, and only with the
  masks that client's request created.
- The CLI and the eval runner pass no `redact`: their traces stay as in HW 3, because the HW 3
  checks read them and they hold one user's public data.

## Considered options

- **A detection library** (a general PII detector with language models) — broader coverage of names
  and addresses, but it does not know the Ukrainian formats, adds language models to the image, and
  its misses and false matches are harder to explain than a rule.
- **A model call that finds personal data** — one more paid call on every request, and the data
  reaches a model before it is masked, which is the thing to prevent.
- **Mask at every call site that writes** — works until the next call site; the brief's named
  mistake is exactly a site that was missed.

## Consequences

- A test reads both exits of the tracer and the captured log and finds masks only; a second test
  plants each kind of data and asserts each is caught, so a rule that matches nothing cannot pass
  silently.
- Limits, stated in the README: names and street addresses are not detected; twelve-digit AWS
  account ids are not masked, because the corpus and the architectures are full of such numbers.
- Two clients who ask the same question with different phone numbers share one cache entry and each
  gets back their own number: the cache never stores what was masked.
- F62 is closed for the service and stays open for the CLI.
