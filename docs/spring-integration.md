# Spring integration guide (P08, M11.S02/S06)

For the Spring Boot team building the M11 voice worker. It describes how to call `dispatchpay-ai`, what to do
with every answer, and how to prove the integration is correct. The frozen contract is `contract/openapi-v1.json`.
Real request/response pairs are in `contract/examples/`.

Items marked **Proposal** are recommendations for Spring-side design. They are not decided yet: see
[Open decisions](#open-decisions) at the end.

## 1. Flow

```
Flutter ──POST /v1/voice-commands──▶ Spring API ── 202 {commandId} ──▶ Flutter polls GET /v1/voice-commands/{id}
                                         │
                                         ▼ (queue / background worker, virtual thread)
                                    Spring worker ──POST /internal/v1/extractions──▶ dispatchpay-ai ──▶ Gemini
                                         │◀──────────── proposal or classified error ─────────────┘
                                         ▼
                      validate · re-check permission · resolve entities · convert money/dates
                                         ▼
                      store PROPOSAL revision (no domain change) ──▶ user reviews ──▶ CONFIRM
                                                                                        ▼
                                                        domain command (order, receipt, ...) with authz + idempotency
```

The extraction never changes domain data. Only an authorized user's explicit confirmation does. Every failure
path ends in "proposal failed, offer manual entry".

## 2. Feature flag and environments

**Proposal:**

| Spring property | Values | Meaning |
|---|---|---|
| `dispatchpay.ai.extraction.enabled` | `true` / `false` | `false`: voice goes straight to manual entry, and Python is never called |
| `dispatchpay.ai.extraction.base-url` | URL | which dispatchpay-ai deployment to call |

| Environment | dispatchpay-ai provider | Notes |
|---|---|---|
| local / CI | `DPAI_LLM_PROVIDER=mock` (docker) | deterministic golden answers plus failure simulation (section 9) |
| staging | `mock` first, then `gemini` | switching is a Python env change, with no Spring code change |
| prod | `gemini` only | the service refuses to start with `mock` in prod |

"Replace mock with real behind a feature flag" therefore means: Spring builds and tests against the mock
deployment, then the flag (`enabled`) plus the base URL decide when real users reach the real model.

## 3. Service authentication

Spring signs one short-lived ES256 JWT per HTTP attempt. The private key stays in Spring's secret store, and
dispatchpay-ai has only the public JWKS.

| Claim / header | Value |
|---|---|
| `alg` / `kid` | `ES256` / a key id present in the service's JWKS |
| `iss` / `aud` | `dispatchpay-backend` / `dispatchpay-ai` |
| `iat`, `exp` | now, now + 60 s (the service rejects lifetimes over 300 s; clock leeway 30 s) |
| `jti` | random UUID, **single use** (a replay is rejected) |
| `rid` | the body's `requestId` (a token for another request is rejected) |

```java
// com.nimbusds:nimbus-jose-jwt. privateKey: ECPrivateKey (P-256) from the secret store.
Instant now = Instant.now();
JWTClaimsSet claims = new JWTClaimsSet.Builder()
        .issuer("dispatchpay-backend").audience("dispatchpay-ai")
        .issueTime(Date.from(now)).expirationTime(Date.from(now.plusSeconds(60)))
        .jwtID(UUID.randomUUID().toString())
        .claim("rid", requestId.toString())
        .build();
SignedJWT jwt = new SignedJWT(new JWSHeader.Builder(JWSAlgorithm.ES256).keyID(kid).build(), claims);
jwt.sign(new ECDSASigner(privateKey));
String token = jwt.serialize();
```

Key rotation: publish the new public key (new `kid`) in the service's JWKS first, then start signing with it,
then remove the old key.

## 4. Calling the service

```java
RestClient ai = RestClient.builder()
        .baseUrl(props.baseUrl())
        .requestFactory(jdkFactoryWithReadTimeout(Duration.ofSeconds(25)))   // Python gives up at 20 s
        .build();

ExtractionResponse res = ai.post().uri("/internal/v1/extractions")
        .header(HttpHeaders.AUTHORIZATION, "Bearer " + token)
        .header("X-Correlation-Id", correlationId)
        .contentType(MediaType.APPLICATION_JSON)
        .body(request)
        .retrieve()
        .onStatus(HttpStatusCode::isError, (req, resp) -> { throw ExtractionError.from(resp); })
        .body(ExtractionResponse.class);
```

* Run it on the background worker (`spring.threads.virtual.enabled=true`), never on the user's request thread.
* Cap concurrency at about 4–8 in-flight extractions (Gemini quota).
* The body must be sent with `Content-Length`: chunked uploads get `411 LENGTH_REQUIRED`. The conformance
  run (section 9) catches this.
* Map `quantity`, `amount` and `rate` as `String`, then `new BigDecimal(s)`. Never use `double`.
* Keep `FAIL_ON_UNKNOWN_PROPERTIES = true` for these DTOs. v1 is frozen, so any unknown key is a bug or a version
  mismatch, and must not be ignored silently.

## 5. Building the request

| Field | Source |
|---|---|
| `requestId` | the voice command id (UUID). **Reuse it on every retry** of the same command. A new token is still needed per attempt |
| `schemaVersion` | `"1"` |
| `transcript` | ASR text, at most 2000 characters |
| `locale` | the app language / ASR locale (`hi-IN`, `en-IN`, ...) |
| `allowedIntents` | the intents **this user** may perform now (role, module, subscription). Python turns anything else into `UNSUPPORTED / INTENT_NOT_ALLOWED` |
| `captureContext.capturedAt` | when the user spoke (ISO-8601 with offset) |
| `captureContext.timezone` | the business's IANA zone, e.g. `Asia/Kolkata` |
| `captureContext.asrVersion` | the ASR model/version string |
| `hints.customers/products/godowns` | tenant names plus aliases (products also carry their default `unit`). **Names only, never IDs.** At most 200 per type and 20 aliases each |

`X-Correlation-Id`: send the command's trace id. It is echoed back, appears in every Python log line, and is
included in error bodies.

## 6. Handling a 200 response

Validate it against your DTOs first. Then act on `status`:

| status | Spring does |
|---|---|
| `OK` | build a proposal (below) |
| `NEEDS_SPLIT` | no proposal. Tell the user that the command has several actions (`detectedIntents`) and to say them one at a time |
| `UNSUPPORTED` | no proposal. Message by `unsupportedReason`: `INTENT_NOT_ALLOWED` ("you don't have access"), `DESTRUCTIVE_REQUEST` / `ARBITRARY_QUERY` ("can't do that by voice"), `NOT_A_COMMAND`, `UNKNOWN_REQUEST`. Offer manual entry |

Building a proposal from `OK`:

1. **Re-check the permission** for `intent`. Python's filter is a convenience, not authorization.
2. **Resolve mentions.** `matchedHint` is a hint *name* you sent. Look it up by exact name within the tenant,
   and never trust it as an ID. If `matchedHint` is null, the user must pick: pre-fill a search with
   `text`/`latin`, and offer the ambiguity's `candidates` first.
3. **Convert money.** `amount` is rupees as a decimal string: paise = `new BigDecimal(amount).movePointRight(2)`.
   It must be exact (`longValueExact`). `currency` is always `INR`.
4. **Resolve dates** from `capturedAt` in `timezone`:
   * `RELATIVE_DAY`: capture date + `offsetDays`;
   * `WEEKDAY`: the next occurrence strictly after the capture date. A same-day plain or "this" weekday never
     reaches you: Python flags it `DATE_UNCLEAR`;
   * `ABSOLUTE`: `day` with optional `month`/`year`; fill the missing parts with the nearest future date.
5. **Show `missingFields` and `ambiguities`** as required inputs in the preview. A proposal is ready to
   confirm only when both are empty and every mention is resolved. A unit that was not spoken arrives as
   `items[i].unit` in `missingFields`. You may prefill the product's default unit, but the user must confirm it.
6. **Store a proposal revision** (section 8), then wait for the user.

Payment semantics that Spring must keep:

* `SUBMIT_PAYMENT_CLAIM` is a customer's *claim* (UPI/bank). It must enter the verification flow and never be
  booked as received money.
* `ALLOCATE_VERIFIED_CREDIT` may only allocate a credit that Spring has already verified (bank statement or
  webhook). Look up the credit and refuse if it is unverified.
* `QUERY_*` intents are read-only. Run Spring's own fixed, tenant-scoped query with the resolved mention, never
  anything derived from the transcript.

## 7. Errors and retries

Error envelope: `{code, message, correlationId, retryable, details}`. **Retry only when `retryable` is
`true`.** The HTTP status alone is not enough: a misconfigured provider is `503` with `retryable: false`.

| HTTP | code | retryable | Spring does |
|---|---|---|---|
| 401 | UNAUTHENTICATED | no | alert (key/JWKS/clock misconfiguration). Command fails → manual entry |
| 411 / 413 / 422 | LENGTH_REQUIRED / PAYLOAD_TOO_LARGE / CONTRACT_VIOLATION | no | Spring bug: alert. Command fails → manual entry |
| 429 | PROVIDER_RATE_LIMITED | yes | back off (e.g. 2 s, 5 s, 15 s), at most 3 attempts |
| 503 | PROVIDER_UNAVAILABLE | per flag | retry only if `retryable`, otherwise alert |
| 504 | PROVIDER_TIMEOUT | yes | retry with backoff |
| 502 | INVALID_MODEL_OUTPUT | no | command fails → manual entry |
| no answer in 25 s | (read timeout) | yes | treat like 504 |

Expire a command that is still unresolved after about 5 minutes. Every terminal failure leaves the command as
`FAILED` with the error code, never a partial proposal.

## 8. What to record (per proposal revision)

`requestId`, correlation id, `schemaVersion`, `metadata.provider`, `metadata.modelVersion`,
`metadata.promptVersion`, `metadata.latencyMs`, the raw response JSON (as received), the resolved entity IDs, and
who confirmed or edited what and when. The prompt and model versions let any proposal be traced to exactly what
produced it, and compared across prompt releases.

**Failure never changes domain data:** the worker's only writes are the voice command's status and the proposal
revision. Orders, receipts, stock movements and so on are created only by the confirm endpoint. That endpoint
re-checks authorization and uses the proposal revision id as its idempotency key, so a double confirm or a retried
request cannot create the change twice.

## 9. Testing the integration

* **Unit tests (WireMock or similar):** serve `contract/examples/*.json` responses for their requests, and the error
  bodies from section 7.
* **Integration (docker, mock provider):** run dispatchpay-ai with `DPAI_LLM_PROVIDER=mock`. Golden transcripts
  (the `request.transcript` of each example) return exactly the example's proposal. These transcripts simulate failures:

  | transcript | result |
  |---|---|
  | `__mock:timeout__` | 504 PROVIDER_TIMEOUT, retryable |
  | `__mock:rate_limited__` | 429 PROVIDER_RATE_LIMITED, retryable |
  | `__mock:unavailable__` | 503 PROVIDER_UNAVAILABLE, retryable |
  | `__mock:misconfigured__` | 503 PROVIDER_UNAVAILABLE, not retryable |
  | `__mock:invalid_output__` | 502 INVALID_MODEL_OUTPUT |
  | `__mock:slow:<seconds>__` | answers after that delay (max 60), for testing the 25 s timeout |

  For each one, assert that the command ends `FAILED` (or retried) and that **no domain row was written**.
* **Conformance (CI gate):** this checks golden proposals, correlation echo, auth rejections, the strict contract
  and failure classification against the deployed service. Run `python scripts/conformance.py --base-url <url>
  --private-key <pem> --kid <kid>`, and add `--skip-golden --skip-failures` against a Gemini deployment.
* **End-to-end (exit gate):** one spoken transcript creates only a preview, and nothing changes until an
  authorized user confirms it.

## 10. Corrections export (feeds P07 evaluation)

When a user edits a proposal before confirming it, Spring may export (with the business's consent):

```json
{"id": "corr-<uuid>", "business": "<eval business key>", "locale": "hi-IN", "transcript": "...",
 "capturedAt": "...", "timezone": "Asia/Kolkata",
 "corrected": { "status": "OK", "intent": "...", "fields": { ... }, "missingFields": [], "ambiguities": [] }}
```

`corrected` is the final v1 body as the user confirmed it, with **hint names in `matchedHint`, never IDs**.
`python -m evaluation.corrections file.jsonl --split heldout` validates and imports it.

## Open decisions

These are for the Spring side. dispatchpay-ai works with any answer.

1. **Development stub:** should Spring use only the dockerized Python mock, or also an in-process stub that reads
   `contract/examples`? Recommended: the Python mock for integration tests, WireMock for unit tests.
2. **`capturedAt` source:** the device's clock from Flutter, or server receipt time? Recommended: the device time,
   replaced by server time if it is more than 10 minutes off.
3. **Business timezone:** where it is stored (business settings, default `Asia/Kolkata`).
4. **Hint selection** when a tenant has more than 200 customers or products: e.g. most recent or most frequent,
   plus a prefix match on the transcript's words.
5. **Key custody:** which secret store holds the signing key, and the rotation cadence.
6. **Unit prefill:** whether the preview prefills a product's default unit when none was spoken.
7. **Corrections:** whether exporting corrected transcripts for evaluation is allowed, and the consent and
   retention rules.
