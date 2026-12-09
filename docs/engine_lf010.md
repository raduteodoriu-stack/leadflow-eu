# LF-010 CRM write-back (Phase A: simulated; Phase B: live HubSpot)

LeadFlow now keeps each lead's CRM contact up to date with what it decided: owner,
priority, SLA deadline and status, response target and outcome, and open review reasons.
Phase A does everything except contact a real CRM: each update is built, compared, logged
and confirmed as `simulated`, with the exact payload that would be sent. Phase B swaps in a
HubSpot client with the same two methods (`send`, `read`); nothing else changes.

## How it works

1. **What the contact should show:** the view `crm_desired_contact_state` (migration
   `005`), with fields mapped in [`crm_field_mapping.md`](crm_field_mapping.md).
2. **What the CRM is known to show:** every confirmed update (`succeeded` or `simulated`)
   in `crm_write_log`, applied in order.
3. **The difference** becomes one *logical update* (`logical_update_id`) holding only the
   changed values. Each try is one row in `crm_write_log` (attempt 1, 2, ...).
4. **Each try in three steps:**
   - the attempt is recorded as `in_progress` before the CRM is called;
   - the CRM is called, outside any database transaction;
   - the result is recorded.

   A crash in between leaves `in_progress`, and the next run checks the contact before
   doing anything else.
5. **When:** after every event and every SLA change, for the contacts it touched, in its
   own transaction, after the business data is saved. `CrmWriter.sync_all` updates every
   contact that differs, for example after an outage.

| Situation | What the writer does |
|---|---|
| Contact unchanged | Nothing |
| Change detected | Sends only the changed values; empty value clears a field |
| 429 rate limit, 5xx server error | `failed`, retryable; waits 1, 5, 15, 60 minutes; after 5 attempts gives up and opens a `CRM_WRITE_FAILED` review case for RevOps |
| Other 4xx (validation) | `failed`, not retried, `CRM_WRITE_FAILED` case for RevOps; the same update is not sent again |
| No answer (timeout) | `unknown`; next run reads the contact back: already shows the values → recorded `succeeded` (`verified_by_read`), otherwise sent again |
| Crash mid-call | Row left `in_progress`; next run marks it `unknown` and reads back as above |
| New change while an update waits to retry | Old update stops retrying (`superseded_at`); the new one carries every value not yet confirmed |
| Responses | Only safe fields kept (`status`, `category`, `message`, `correlationId`, `errorType`, `policyName`); never headers or tokens |

The database rules from LF-003 back this up: at most one recorded success per logical
update, a retry time only on a retryable failure, an error code on every failure or
unknown result, and no HTTP code on a simulation.

## Results on LF-005

- 163 updates for the 76 contacts, all `simulated`, one attempt each.
- Every contact shows exactly what LeadFlow decided (reconciliation C19).
- Running the whole batch again after a restart writes nothing new.

## Reconciliation (28 checks)

| Check | What it proves |
|---|---|
| C19 | Every CRM contact shows what LeadFlow decided (confirmed values = intended values) |
| C20 | No intended update is confirmed more than once |
| C21 | Every update given up on has a RevOps review case |

A contact whose update is still waiting or was refused is reported by C19. That is
intended: the report shows the CRM is not yet up to date, instead of hiding it.

## Tests (`tests/test_lf010_crm.py`, 11)

| Test | What it checks |
|---|---|
| Every contact shows what LeadFlow decided | All 76 contacts updated, all simulated, one attempt per update, reconciliation balanced |
| Only changed values are sent | No value is ever sent twice in a row |
| Running again sends nothing | Restart + whole batch again: no new rows anywhere |
| Rate limit | Waits, sends nothing early, retries the same update, succeeds |
| Validation error | Not retried, RevOps case, never sent again |
| No answer, already applied | Read back, recorded as success, sent only once |
| No answer, not applied | Sent again |
| Crash mid-call | Recovered on the next run without a double write |
| Newer change | Waiting update superseded; new update carries all unconfirmed values |
| Retries exhausted | 5 attempts with growing waits, then RevOps; C19 honestly reports the contact as not up to date |
| Nothing secret stored | Tokens and headers from a CRM response never reach the database |

A fake CRM in the tests answers from a script (200, 429, 400, 500, no answer, crash).
Sensitivity: sending every field, skipping the read-back, retrying validation errors,
not superseding, no attempt limit, not sanitising, resending a refused update, or ignoring
the wait each make at least one test fail.

## Phase B: live HubSpot

Phase B replaces the simulated transport with `leadflow/hubspot.py`. The writer, the log,
the retry rules and the reconciliation are unchanged: only the two calls go to HubSpot.

| | |
|---|---|
| Account | HubSpot developer test account; every tool stops unless HubSpot reports the account as `DEVELOPER_TEST` or `SANDBOX`, or its id is confirmed by hand in `.env` (`HUBSPOT_TEST_ACCOUNT_ID`), in which case the key must belong to exactly that account |
| Credential | A HubSpot **service key** (private apps can no longer be created since 26 Oct 2026), in `.env` as `HUBSPOT_SERVICE_KEY`; `.env` is git-ignored, the key is never logged or stored |
| Scopes | `crm.objects.contacts.read`, `crm.objects.contacts.write`, `crm.schemas.contacts.read`, `crm.schemas.contacts.write`, `crm.objects.owners.read` |
| API | Date-versioned API `2026-09` on `https://api.hubapi.com` |
| Update | `PATCH /crm/objects/2026-09/contacts/{email}?idProperty=email` with only the changed properties |
| Read back | `GET /crm/objects/2026-09/contacts/{email}?idProperty=email&properties=…` |
| Test addresses | HubSpot rejects the reserved `.example` domain (`INVALID_EMAIL`), so `chloe.girard@donnees-delta.example` is sent as `chloe.girard@donnees-delta.example.com`: a subdomain of example.com, also reserved and unable to receive mail. `hubspot_email` / `leadflow_email` convert both ways; real addresses are unchanged |
| Contacts already in the CRM | 20 LF-005 leads carry a synthetic CRM record id (`CRM-C-3001`…). HubSpot assigns its own record ids, so the test account cannot hold these: the contacts are created by email and the transport addresses them by email (`use_emails_for`). In production `crm_contact_id` holds the real HubSpot record id and no translation is needed |
| Set-up | `POST /crm/properties/2026-09/contacts/groups`, `POST /crm/properties/2026-09/contacts`, `GET /crm/owners/2026-09` |
| Seeding and proof | `POST /crm/objects/2026-09/contacts/batch/upsert` and `/batch/read` (100 per call) |
| Rate limit | Service keys share the private-app limits (100 requests per 10 s on Free/Starter); requests are spaced 0.12 s apart, and a 429 still follows the writer's retry rules |

How HubSpot's answers map to the writer's rules:

| HubSpot answers | Result |
|---|---|
| 200 | `succeeded` |
| 429, 5xx | `failed`, retried after 1, 5, 15, 60 minutes (batch clock), then RevOps |
| 400, 404 (contact missing), other 4xx | `failed`, not retried, RevOps case |
| No answer (time-out, dropped connection, network down) | `unknown`; the contact is read back before anything is sent again |
| Read-back values | Converted to LeadFlow's format first: missing values empty, date-times `YYYY-MM-DDTHH:MM:SSZ` in UTC (HubSpot answers with milliseconds) |

### Running it

```bash
cp .env.example .env                         # then paste the service key into .env
python tools/hubspot_setup.py check          # key, account type, rate-limit headers
python tools/hubspot_setup.py properties     # "LeadFlow" group + 7 leadflow_* properties
python tools/hubspot_sync.py --dsn "dbname=leadflow_eu_test user=postgres"
```

`hubspot_sync.py` creates or resets the 76 synthetic contacts (only synthetic `.example`
addresses are ever sent, as `…@company.example.com`; every `leadflow_*` value cleared so each run starts clean),
processes LF-005 with live write-back, retries anything still waiting, runs the 28
reconciliation checks, then reads every contact back from HubSpot and compares it with
`crm_desired_contact_state`. The report goes to `docs/evidence/hubspot_sync_<date>_<time>.md`.

Optional, HubSpot's own **Contact owner** field: invite the six salespeople as users of the
test account, list their emails in `.local/hubspot_owner_emails.json`
(`{"ES-01": "...", ...}`), run `python tools/hubspot_setup.py owners`, then add
`--owner-ids .local/hubspot_owner_ids.json` to the sync.

Times in `crm_write_log` follow the batch's simulated clock (October–November 2026), so
retry waits are measured on that clock; the real request times are in HubSpot.

### Tests (`tests/test_lf010_hubspot.py`, 23)

A local fake HubSpot (an HTTP server on 127.0.0.1) answers like the contacts API, so the
real HTTP code is tested without network or key.

| Test | What it checks |
|---|---|
| Update request | One `PATCH` by email, Bearer key, only the given values, clearing as an empty value |
| Record id | A contact with a record id is addressed without `idProperty` |
| Test addresses | `.example` sent as `.example.com` and converted back; the fake refuses `.example` like HubSpot |
| Synthetic record id | A synthetic id (`CRM-C-3001`) mapped with `use_emails_for` is updated and read back by email |
| Error answers | 429, 400, 500 reach the writer unchanged; only safe response fields kept |
| Missing contact | 404 is a refusal (RevOps), not a retry |
| No answer / network down | Both `unknown`, so the writer reads back before resending |
| Read back | Milliseconds and nulls converted; missing contact empty; failed read unknown |
| Burst limit | Requests spaced as configured |
| Test account only | A `STANDARD` account is refused unless its id is confirmed; with a confirmed id, a key from any other account is refused |
| Key safety | The key is never in messages; `.env` loading |
| LF-005 end to end (PostgreSQL) | Every 17th update rate-limited, every 29th answer lost after being applied, every 41st lost before: all 76 contacts read back equal to LeadFlow's decisions, 28 checks balanced, nothing confirmed twice, lost answers verified by reading, no key or header in the database |
