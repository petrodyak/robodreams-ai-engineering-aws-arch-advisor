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
  (Amended 08.12, patch 40.3: the list grew by API tokens with a known prefix, a literal
  password after its label, IBANs of other countries in the digits-only forms by their check
  digits and two more number forms; text stored for the model's later requests, the reason of a
  rejection, carries masks with no number (`<EMAIL>`). The decision itself is unchanged.
  Patch 40.11: a Ukrainian phone needs a code of the numbering plan, and a taxpayer number is
  read with the word before it, a label or a time word.)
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

## Measured (step 34, 06.12)

- `tests/test_api_pii.py::test_each_kind_is_caught` plants every kind and asserts each is masked
  (the positive control); `test_what_is_not_personal_data_stays` keeps account ids, best-practice
  ids, dates, quotas and Regions as they are. Disabling the taxpayer checksum or the Luhn check
  fails a test.
- `tests/test_api_masking.py::test_the_model_the_trace_and_the_log_see_masks_only` sends a phone, a
  taxpayer number and an e-mail address through `/v1/ask` and finds masks only in what the model
  received, in the trace file and in the captured log;
  `test_both_exits_of_the_tracer_are_redacted` reads the JSONL file and a recording sink;
  `test_a_log_line_with_personal_data_comes_out_masked` is the positive control for the log;
  `test_two_clients_with_different_phones_share_one_entry_and_get_their_own_values` and
  `test_the_stream_never_sends_half_a_mask` cover the way out.
- The log is redacted by wrapping the record factory, not by a filter: a filter on the root logger
  is not applied to the records of child loggers. The arguments keep their shape, because uvicorn's
  access formatter unpacks them. A traceback's text is not redacted.
