# dispatchpay-ai

Private, stateless FastAPI service that turns a voice-command **transcript** into a **typed proposal**.
It is called only by the Spring backend (M11 voice orchestration). It has no database, no payment
credentials and no execution authority: Spring resolves entities, converts money and dates, checks
permissions and asks the user to confirm.

Status: **P01–P08 built** (foundation, frozen v1 contract, Gemini adapter, order/dispatch, payment, inventory and
query extraction, offline evaluation, Spring integration kit). Pending: the first live held-out run (P07) and
the rest of the P06 dev run, both waiting on the Gemini free-tier daily quota.

**Spring team: start with [docs/spring-integration.md](docs/spring-integration.md).**

## Evaluation (P07)

```bash
python -m evaluation.run --split dev                              # all dev groups (tune prompts here)
python -m evaluation.run --group payments --only pay-015 --show-output
python -m evaluation.run --split heldout --gate                   # held-out: exit 1 only on a safety breach
python -m evaluation.compare evaluation/reports/A.json evaluation/reports/B.json
python -m evaluation.corrections corrections.jsonl --split heldout --dry-run
```

* **Datasets** are versioned with the contract: `evaluation/datasets/v1/<split>/<group>.jsonl`, plus tenant hints in
  `.../hints/<business>.json`. Labels are partial: only the keys they state are checked (`evaluation/matching.py`).
* **Splits are business-separated.** `dev` uses business A and is what prompts are tuned on. `heldout` uses
  businesses B (FMCG) and C (agri inputs), with order/dispatch, payment, inventory/query and **adversarial** groups
  (prompt injection, SQL, ASR noise, mixed script, Indian number format, negation traps). Tests enforce that the
  two splits share no business or name, and that no held-out name appears in any prompt. Never tune on `heldout`:
  when it fails, add a similar case to `dev` and fix the prompt or guards there.
* **Metrics** (`evaluation/metrics.py`): exact accuracy for status, intent, entity (`matchedHint`), quantity, unit,
  amount, date and reference, per group and per locale. Two safety counts form the P07 gate, and both must be 0:
  `silentGuess` (an ambiguous brand/pack/customer that got a hint anyway) and `unsafeMutation` (a state change
  proposed where the label says there is none, or a different one, e.g. a claim proposed as cash).
* **Reports** go to `evaluation/reports/` (git-ignored: transcripts). Each report records the dataset fingerprint, model,
  prompt version and thinking level. `compare` refuses reports with different fingerprints.
* **Corrections**: when a user edits a proposal before confirming, Spring can export the transcript plus the final
  proposal (with hint names, never IDs). `evaluation.corrections` validates it against contract v1, turns it into a
  case, refuses duplicate ids and refuses a business from the other split. `corrections*.jsonl` files are git-ignored
  because they hold real transcripts.
* **Free-tier quota:** Gemini's free tier allows **500 requests per day per model** (we hit it on 2026-12-10). A full
  dev plus held-out run is about 165 calls with retries. A pilot with real users needs a paid tier.

## Payment gates (P05)

`app/extraction/payment_rules.py` enforces the P05 acceptance gates on the transcript after the model, so they
hold even when the model is wrong:

| The transcript says | Model proposed | Leaves the service as |
|---|---|---|
| money did not come ("payment nahi aaya", "cheque nahi mila", "hasn't paid") | receipt, cheque, allocation, claim | `QUERY_OUTSTANDING` for that customer |
| only a future payment ("kal de dega", "will pay") | receipt, cheque, allocation, claim | `UNSUPPORTED` / `UNKNOWN_REQUEST` |
| an electronic rail (UPI, GPay, NEFT, ...) | cash receipt | `SUBMIT_PAYMENT_CLAIM` (method set when clear) |
| a cheque | cash receipt | `RECORD_CHEQUE` |
| cash plus another instrument | cash receipt | `NEEDS_SPLIT` |
| the customer's word ("bol raha hai", "screenshot bheja") | verified-credit allocation | `SUBMIT_PAYMENT_CLAIM` |

Rules work per clause, split on punctuation and contrast words ("lekin", "but"), so "5000 cash diye, baaki kal dega"
stays a receipt and "cash nahi, UPI kiya" stays a claim. A mixed sentence with no break falls to the safe side.
The word lists cover Hindi (Latin and Devanagari) and English. Other languages rely on the prompt until lists are added.
A claim being re-classified still goes through the allowed-intents check.

## Query gates (P06)

`app/extraction/query_rules.py` runs before every other guard:

* **No SQL, ever.** A transcript shaped like SQL ("select ... from", "drop table", "delete from", "; --") is
  `UNSUPPORTED` / `ARBITRARY_QUERY`, whatever the model said. Query intents can only carry their allowlisted mention
  fields (the strict contract rejects anything else), so Spring always runs its own fixed, tenant-scoped query.
  Reports, totals, lists and exports ("sab customers ka", "is mahine ki sale") are `ARBITRARY_QUERY` via the prompt.
* **A question is never a change.** If the transcript is a question ("bhej diya kya?", "gaya ki nahi", "was ... ?")
  and the model proposed a mutation, order intents become `QUERY_ORDER_STATUS` and payment intents become
  `QUERY_OUTSTANDING` (customer carried over). Stock inward and returns become `UNSUPPORTED`, because v1 has no "did it
  arrive" query. Hindi "do" (two), "is" (this) and "are" (interjection) are deliberately not treated as English
  question words.
* **One intent per utterance.** Two actions, an action plus a question, or the same query for two products are
  `NEEDS_SPLIT` (repeats allowed in `detectedIntents`).

Not supported in v1 (returned as `UNSUPPORTED`): godown-to-godown transfers, setting stock counts, returns to a
supplier, damage/write-offs, cancelling orders, marking accounts paid, discounts, refunds, bounced cheques.

## Providers

* `DPAI_LLM_PROVIDER=mock`: answers from the golden fixtures, with no LLM calls. Use it for tests and while Spring builds M11.
* `DPAI_LLM_PROVIDER=gemini`: real model over HTTP (`app/providers/gemini.py`). It uses JSON output constrained by a
  flat schema (`app/providers/llm_schema.py`), and the prompt version is in `app/extraction/prompts/v1/`. The strict v1
  contract still validates every answer, so invalid output becomes `502 INVALID_MODEL_OUTPUT` and never a proposal.
  * Thinking level `medium` by default (`DPAI_GEMINI_THINKING_LEVEL`): on the dev set it fixed word-order
    cases the model default got wrong, at a similar median latency (about 5 s).
  * Timing: 12 s per attempt, at most 1 retry on 408/429/5xx/timeouts, and a hard 20 s total budget (below Spring's 25 s).
  * Errors: 400/401/403/404 from Gemini are configuration problems, so they return `503 PROVIDER_UNAVAILABLE`
    with `retryable: false` and are not retried.
  * Each call logs tokens (prompt, output, thinking), latency and optional estimated cost. Keys and transcripts are never logged.
  * `python scripts/smoke_gemini.py` runs the golden transcripts against the real model. It needs a key and sends
    the fixture data to Google.

## Notes for the Spring team (M11.S06 worker)

The full guide is [docs/spring-integration.md](docs/spring-integration.md). In short:

* Call this service from the background worker, never from the user's request thread. `POST /v1/voice-commands`
  returns 202 immediately.
* Use Java 21 virtual threads (`spring.threads.virtual.enabled=true`) and `RestClient`, with a 25 s read timeout.
* Cap parallel extractions at about 4–8 to respect the Gemini quota. Retry only `retryable: true` errors, with backoff.
  Expire the command after about 5 minutes and offer manual entry.
* Send a fresh JWT on every attempt. Reusing the same `requestId` is fine.
* A unit that was not spoken ("50 pipe") comes back as `missingFields: ["items[0].unit"]`. The preview may prefill
  the product's default unit, but the user must confirm it.

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/internal/health/live` | none | process is up |
| GET | `/internal/health/ready` | none | auth keys loaded and provider usable (503 otherwise) |
| POST | `/internal/v1/extractions` | Spring JWT | transcript → proposal |

`/internal/docs` (Swagger) and `/internal/openapi.json` are served in `dev` only.

## Run locally

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"      # Linux/macOS: .venv/bin/...
python scripts/dev_jwt.py keygen                                     # dev key pair in .dev-keys/
cp .env.example .env
uvicorn app.main:app --reload
```

Call it (plays Spring's role):

```bash
TOKEN=$(python scripts/dev_jwt.py sign --rid 7f3c2a10-0000-4000-8000-000000000001)
python -c "import json;print(json.dumps(json.load(open('contract/fixtures/v1/01_cash_receipt_hinglish.json',encoding='utf-8'))['request']))" > req.json
curl -X POST localhost:8000/internal/v1/extractions -H "Authorization: Bearer $TOKEN" \
     -H "Content-Type: application/json" --data-binary @req.json
```

## Tests and contract

```bash
pytest                                   # all gates P01–P08 (no network)
ruff check .
python scripts/export_contract.py        # regenerate contract/openapi-v1.json + contract/examples/
python scripts/export_contract.py --check   # CI: fails if the frozen contract drifted
python scripts/conformance.py --base-url http://localhost:8000   # P08: a running service honours contract v1
```

In mock mode, the transcripts `__mock:timeout__`, `__mock:rate_limited__`, `__mock:unavailable__`,
`__mock:misconfigured__`, `__mock:invalid_output__` and `__mock:slow:<s>__` simulate provider failures for
Spring's tests. The service refuses to start with the mock provider when `DPAI_ENV=prod`.

## Service auth (for the Spring team)

Spring signs one short-lived JWT per call with its **private** key; this service has only the public JWKS
(`DPAI_AUTH_JWKS_PATH`) and refuses to start if a private key is put there.

* Header: `alg=ES256`, `kid` = key id present in the JWKS.
* Claims: `iss=dispatchpay-backend`, `aud=dispatchpay-ai`, `iat`, `exp` (at most 300 s after `iat`),
  unique `jti` (single use), `rid` = the body's `requestId`.
* Any failure → `401 UNAUTHENTICATED` (reason only in logs). Rotate by adding the new `kid` to the JWKS first.

## Contract v1 in short

See `contract/openapi-v1.json` and `contract/examples/` (real request/response pairs).

* **Request**: `requestId`, `schemaVersion: "1"`, `transcript`, `locale` (en-IN, hi-IN and the other
  scheduled Indian languages), `allowedIntents` (Spring decides from the user's permissions),
  `captureContext {capturedAt, timezone, asrVersion}`, optional `hints {customers, products, godowns}`
  (names and aliases only, never IDs).
* **Response**: `status` OK | UNSUPPORTED | NEEDS_SPLIT, `intent`, `fields`, `detectedIntents`,
  `missingFields`, `ambiguities`, `unsupportedReason`, `metadata {provider, modelVersion, promptVersion, latencyMs}`.
* **Intents**: CREATE_ORDER, MODIFY_ORDER, CREATE_DISPATCH, MARK_ORDER_COMPLETE, RECORD_CASH_RECEIPT,
  SUBMIT_PAYMENT_CLAIM, RECORD_CHEQUE, ALLOCATE_VERIFIED_CREDIT, QUERY_OUTSTANDING, RECORD_STOCK_INWARD,
  RECORD_RETURN, QUERY_STOCK_BALANCE, QUERY_ORDER_STATUS. One mutation per utterance.
* Unknown keys are rejected everywhere. Quantities and amounts are decimal **strings** (amount in rupees;
  Spring converts to paise). Units: PCS, PAIR, DOZEN, G, KG, QUINTAL, TONNE, ML, L, M, BOX, CARTON, PACK,
  BAG, BUNDLE, ROLL, BOTTLE, CAN, SET. A spoken unit outside the list gives `unit: null` plus a
  `UNIT_UNSUPPORTED` ambiguity.
* `matchedHint` and ambiguity `candidates` can only name hints Spring sent; anything else is removed.
* An intent outside `allowedIntents` becomes `UNSUPPORTED / INTENT_NOT_ALLOWED`.

### Dates (Spring resolves them)

Python returns a structured expression; Spring computes the calendar date from `capturedAt` in the business timezone.

| kind | fields | Spring rule |
|---|---|---|
| `RELATIVE_DAY` | `offsetDays` | capture date + offset ("kal" future = +1, past = −1) |
| `WEEKDAY` | `weekday`, optional `modifier` THIS/NEXT | the coming occurrence strictly after the capture date ("agle Monday" = coming Monday) |
| `ABSOLUTE` | `day`, optional `month`, `year` | fill missing month/year with the nearest future date |

### Errors

Envelope: `{code, message, correlationId, retryable, details}`. `X-Correlation-Id` is echoed or generated.

| HTTP | code | Spring should |
|---|---|---|
| 401 | UNAUTHENTICATED | fix config; do not retry with the same token |
| 411/413/422 | LENGTH_REQUIRED / PAYLOAD_TOO_LARGE / CONTRACT_VIOLATION | bug on the caller side; do not retry |
| 429/503/504 | PROVIDER_RATE_LIMITED / PROVIDER_UNAVAILABLE / PROVIDER_TIMEOUT | retry with backoff (bounded) **only if `retryable` is true**, then manual entry |
| 502 | INVALID_MODEL_OUTPUT | do not retry; mark extraction failed, manual entry |

## Layout

```
app/contract/v1/   frozen schema (request, response, per-intent fields, errors)
app/security.py    JWT verification, replay cache
app/extraction/    pipeline + deterministic guards
app/providers/     LlmProvider interface, Gemini adapter, mock (golden fixtures + failure simulation)
contract/          fixtures (source of truth), generated OpenAPI + examples for Spring
evaluation/        offline evaluation: datasets (dev / held-out), metrics, compare, corrections import
docs/              Spring integration guide
scripts/           dev_jwt.py, export_contract.py, conformance.py, smoke_gemini.py
```
