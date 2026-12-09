"""LF-010 Phase B: process LF-005 with live HubSpot write-back, then prove HubSpot matches.

Usage (from the repo root, .venv active, HUBSPOT_SERVICE_KEY in .env, after
`python tools/hubspot_setup.py properties`):

    python tools/hubspot_sync.py --dsn "dbname=leadflow_eu_test user=postgres"
    python tools/hubspot_sync.py --dsn "..." --owner-ids .local/hubspot_owner_ids.json   # with HubSpot owners

What it does, in order:
1. Checks the key belongs to a developer test account or a sandbox; stops otherwise.
2. Works out the 76 leads (a pass without CRM writes) and creates or resets their synthetic
   contacts in HubSpot: name, company, and every leadflow_* property cleared, so each run
   starts from the same clean state. Only synthetic `.example` addresses are ever sent
   (as `…@company.example.com`, because HubSpot rejects the `.example` domain).
3. Rebuilds leadflow_eu_test and processes LF-005 with the HubSpot transport: every
   update goes to HubSpot through the same writer and log as Phase A.
4. Catches up anything still waiting (a rate limit or no answer near the end).
5. Runs the 28 reconciliation checks, then reads every contact back from HubSpot and
   compares it with what LeadFlow decided (crm_desired_contact_state).

The report is printed and saved to docs/evidence/hubspot_sync_<date>_<time>.md (no
emails, names or keys in it). Exit code 0 only when every check balances and every
HubSpot contact matches.
"""
import argparse
import json
import pathlib
import sys
import time
from datetime import datetime, timedelta

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import psycopg  # noqa: E402

from leadflow import ContactStore, batch, load_rules, reconcile  # noqa: E402
from leadflow.crm import CrmWriter  # noqa: E402
from leadflow.hubspot import (API_VERSION, HubSpotError, HubSpotTransport, hubspot_email,  # noqa: E402
                              key_from_env, leadflow_email, load_env)
from reconcile import rebuild  # noqa: E402  (tools/reconcile.py)

LEADFLOW_PROPERTIES = ["leadflow_owner", "leadflow_priority", "leadflow_sla_deadline", "leadflow_sla_status",
                       "leadflow_response_target_at", "leadflow_response_target_status", "leadflow_review_reason"]
BATCH_SIZE = 100  # HubSpot batch endpoints take up to 100 records
CATCH_UP_ROUNDS = 6


def synthetic_contacts(conn):
    """The leads' contact details, refusing anything that is not a synthetic .example address."""
    rows = conn.execute("""SELECT l.normalised_email, l.first_name, l.last_name, c.company_name
                           FROM leads l LEFT JOIN companies c ON c.company_id = l.company_id
                           ORDER BY l.normalised_email""").fetchall()
    real = [email for email, *_ in rows if not email.endswith(".example")]
    if real:
        raise HubSpotError(f"{len(real)} lead(s) without a synthetic .example address: nothing sent")
    return rows


def record_id_emails(conn):
    """{synthetic CRM record id: email} for leads already known in the CRM (LF-005: CRM-C-3001...).

    HubSpot gives its own record ids, so the test account cannot hold these; the contacts are
    created by email (reset_contacts) and the transport addresses them by email instead.
    """
    return dict(conn.execute("""SELECT crm_contact_id, normalised_email FROM leads
                                WHERE crm_contact_id IS NOT NULL""").fetchall())


def reset_contacts(hubspot, rows, owner_mapped):
    """Create or reset each contact (batch upsert by email): details set, leadflow_* cleared."""
    cleared = {name: "" for name in LEADFLOW_PROPERTIES + (["hubspot_owner_id"] if owner_mapped else [])}
    for i in range(0, len(rows), BATCH_SIZE):
        inputs = [{"idProperty": "email", "id": hubspot_email(email),
                   "properties": {"email": hubspot_email(email), "firstname": first or "", "lastname": last or "",
                                  "company": company or "", **cleared}}
                  for email, first, last, company in rows[i:i + BATCH_SIZE]]
        status, body = hubspot.call("POST", f"/crm/objects/{API_VERSION}/contacts/batch/upsert",
                                    body={"inputs": inputs})
        if status not in (200, 201, 207) or body.get("numErrors"):
            raise HubSpotError(f"contact set-up failed (HTTP {status}): {body.get('message', '')} "
                               f"{[e.get('message') for e in body.get('errors', [])][:3]}")


def read_back(hubspot, emails, names):
    """{email: {property: value in LeadFlow format}} for every contact HubSpot returns."""
    shown = {}
    for i in range(0, len(emails), BATCH_SIZE):
        status, body = hubspot.call("POST", f"/crm/objects/{API_VERSION}/contacts/batch/read", body={
            "idProperty": "email", "inputs": [{"id": hubspot_email(e)} for e in emails[i:i + BATCH_SIZE]],
            "properties": ["email"] + names, "propertiesWithHistory": []})
        if status not in (200, 207):
            raise HubSpotError(f"read-back failed (HTTP {status}): {body.get('message', '')}")
        for result in body.get("results", []):
            props = result.get("properties") or {}
            shown[leadflow_email(props.get("email"))] = HubSpotTransport.leadflow_values(props, names)
    return shown


def compare(conn, shown, names):
    """[(lead reference, property, expected, in HubSpot)] for every difference."""
    rows = conn.execute("""SELECT d.normalised_email, COALESCE(o.lead_ref, d.normalised_email), d.properties
                           FROM crm_desired_contact_state d
                           LEFT JOIN LATERAL (
                               SELECT e.source_event_id AS lead_ref FROM ingestion_events e
                               JOIN processing_decisions p ON p.ingestion_event_id = e.ingestion_event_id
                               WHERE p.lead_id = d.lead_id ORDER BY p.evaluated_at LIMIT 1) o ON TRUE
                           ORDER BY 2""").fetchall()
    differences = []
    for email, ref, desired in rows:
        contact = shown.get(email)
        if contact is None:
            differences.append((ref, "(contact)", "present", "missing"))
            continue
        for name in names:
            if str(desired.get(name, "")) != contact.get(name, ""):
                differences.append((ref, name, desired.get(name, ""), contact.get(name, "")))
    return len(rows), differences


def catch_up(conn, writer, cutoff):
    """Retry anything still waiting (rate limit, server error, no answer) until settled."""
    for _ in range(CATCH_UP_ROUNDS):
        due = conn.execute("""SELECT max(next_retry_at) FROM crm_write_log w
                              WHERE attempt_status = 'failed' AND is_retryable AND next_retry_at IS NOT NULL
                                AND NOT EXISTS (SELECT 1 FROM crm_write_log n WHERE n.logical_update_id = w.logical_update_id
                                                AND n.attempt_number > w.attempt_number)""").fetchone()[0]
        unsettled = conn.execute("""SELECT count(*) FROM crm_write_log w WHERE attempt_status IN ('unknown', 'in_progress')
                                    AND NOT (w.response_details ? 'superseded_at')
                                    AND NOT EXISTS (SELECT 1 FROM crm_write_log s WHERE s.logical_update_id = w.logical_update_id
                                                    AND s.attempt_status = 'succeeded')""").fetchone()[0]
        if due is None and not unsettled:
            return
        cutoff = max(cutoff, due or cutoff) + timedelta(minutes=1)
        writer.sync_all(conn, cutoff)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--source", default=str(ROOT / "data/synthetic/leads_100.json"))
    parser.add_argument("--owner-ids", help="JSON {staff code: HubSpot owner id} from hubspot_setup.py owners")
    args = parser.parse_args()

    rules = load_rules()
    dataset = json.loads(pathlib.Path(args.source).read_text(encoding="utf-8"))
    settings = batch.settings_from(dataset)
    until = dataset["metadata"]["sla_cutoff"]
    owner_ids = json.loads(pathlib.Path(args.owner_ids).read_text(encoding="utf-8")) if args.owner_ids else {}
    names = LEADFLOW_PROPERTIES + (["hubspot_owner_id"] if owner_ids else [])
    load_env(ROOT / ".env")
    try:
        hubspot = HubSpotTransport(key_from_env())
        account = hubspot.require_test_account()
        started = time.monotonic()
        with psycopg.connect(args.dsn, autocommit=True) as conn:
            print(f"HubSpot account {account['portalId']} ({account['accountType']}), API {API_VERSION}")
            rebuild(conn, rules, settings)  # 2. which leads? (no CRM writes)
            batch.run(conn, dataset, ContactStore(), rules, settings, until=until, crm=None)
            contacts = synthetic_contacts(conn)
            reset_contacts(hubspot, contacts, bool(owner_ids))
            hubspot.use_emails_for(record_id_emails(conn))
            print(f"{len(contacts)} synthetic contacts created or reset in HubSpot")

            rebuild(conn, rules, settings)  # 3. the real run
            for code, owner_id in owner_ids.items():
                conn.execute("UPDATE owners SET crm_owner_id = %s WHERE staff_code = %s", (str(owner_id), code))
            writer = CrmWriter(hubspot)
            batch.run(conn, dataset, ContactStore(), rules, settings, until=until, crm=writer)
            catch_up(conn, writer, datetime.fromisoformat(until))  # 4.
            seconds = time.monotonic() - started

            checks = reconcile.reconcile(conn, dataset, rules)  # 5.
            shown = read_back(hubspot, [c[0] for c in contacts], names)
            total, differences = compare(conn, shown, names)
            outcomes = conn.execute("""SELECT attempt_status, coalesce(http_status_code::text, '-'), count(*)
                                       FROM crm_write_log GROUP BY 1, 2 ORDER BY 1, 2""").fetchall()
            updates = conn.execute("SELECT count(DISTINCT logical_update_id) FROM crm_write_log").fetchone()[0]
            database = conn.execute("SELECT current_database()").fetchone()[0]
    except HubSpotError as error:
        print(f"Stopped: {error}")
        return 2

    run_at = datetime.now().astimezone()
    stamp = run_at.strftime("%Y-%m-%d_%H%M%S")
    balanced = sum(c["difference"] == 0 for c in checks)
    lines = [
        "# LF-010 Phase B: live HubSpot write-back", "",
        f"Database `{database}` · HubSpot account type `{account['accountType']}` · API `{API_VERSION}` · "
        f"rules `{rules.version}` · run {stamp.replace('_', ' ')}", "",
        "| Result | Value |", "|---|---|",
        f"| Contacts created or reset (synthetic) | {len(contacts)} |",
        f"| Intended updates | {updates} |",
        f"| HubSpot requests | {hubspot.requests} in {seconds:.0f} s |",
        f"| Owners mapped to HubSpot users | {len(owner_ids)} of 6 |",
        f"| Reconciliation checks balanced | {balanced} of {len(checks)} |",
        f"| HubSpot contacts matching LeadFlow (read back) | {total - len({d[0] for d in differences})} of {total} |",
        "", "## Attempts by outcome", "", "| Status | HTTP | Attempts |", "|---|---|---|",
        *[f"| {s} | {h} | {n} |" for s, h, n in outcomes],
    ]
    if differences:
        lines += ["", "## Differences (HubSpot vs LeadFlow)", "", "| Lead | Property | LeadFlow | HubSpot |",
                  "|---|---|---|---|", *[f"| {r} | {p} | {e} | {s} |" for r, p, e, s in differences[:50]]]
    unbalanced = [c for c in checks if c["difference"]]
    if unbalanced:
        lines += ["", "## Reconciliation checks not balanced", "",
                  *[f"- {c['id']}: {c['difference']}" for c in unbalanced]]
    text = "\n".join(lines) + "\n"
    out = ROOT / "docs/evidence" / f"hubspot_sync_{stamp}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(text)
    print(f"Saved: {out.relative_to(ROOT)}")
    return 0 if not unbalanced and not differences else 1


if __name__ == "__main__":
    sys.exit(main())
