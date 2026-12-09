"""LF-010 Phase B: the HubSpot transport, tested against a local fake HubSpot (no network).

The fake is a small HTTP server on 127.0.0.1 that answers like HubSpot's contacts API
(version 2026-09): PATCH and GET one contact by email, batch upsert and batch read,
account details. It can be scripted to answer 429, 400, 500 or not at all.

Part 1 (no database): the requests HubSpot receives and how answers are interpreted.
Part 2 (PostgreSQL, leadflow_eu_test): LF-005 run end to end through the real HTTP code
with rate limits and lost answers injected; every contact must end up exactly as LeadFlow
decided, checked by reading HubSpot back, with nothing confirmed twice and no key stored.
"""
import json
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from leadflow.crm import CrmWriter, sanitise
from leadflow.hubspot import (API_VERSION, HubSpotError, HubSpotTransport, key_from_env, load_env,
                              to_leadflow_datetime)

KEY = "test-service-key-not-real"
CONTACT = "chloe.girard@donnees-delta.example"
IN_HUBSPOT = "chloe.girard@donnees-delta.example.com"  # HubSpot rejects the .example domain
CONTACTS = f"/crm/objects/{API_VERSION}/contacts"


class FakeHubSpot:
    """Answers like HubSpot's contacts API. `script` holds answers for the next PATCH calls:
    an HTTP code, 'slow' (no answer in time, not applied) or 'slow-applied' (applied, answer lost)."""

    def __init__(self, account_type="DEVELOPER_TEST", slow_seconds=0.5):
        self.contacts, self.requests, self.script = {}, [], []
        self.account_type, self.slow_seconds = account_type, slow_seconds
        self.every = {}  # {n: answer}: every n-th PATCH gets this answer (when the script is empty)
        self.patches = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-HubSpot-RateLimit-Max", "100")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _request(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                url = urllib.parse.urlsplit(self.path)
                fake.requests.append({"method": self.command, "path": url.path,
                                      "query": dict(urllib.parse.parse_qsl(url.query)),
                                      "auth": self.headers.get("Authorization"), "body": body})
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    return self._answer(401, {"status": "error", "category": "INVALID_AUTHENTICATION",
                                              "message": "Authentication credentials not found"}), None
                return url, body

            def do_GET(self):
                url, _ = self._request()
                if url is None:
                    return
                if url.path == f"/account-info/{API_VERSION}/details":
                    return self._answer(200, {"portalId": 123, "accountType": fake.account_type})
                email = urllib.parse.unquote(url.path.rsplit("/", 1)[-1])
                if email not in fake.contacts:
                    return self._answer(404, {"status": "error", "category": "OBJECT_NOT_FOUND",
                                              "message": "resource not found"})
                names = dict(urllib.parse.parse_qsl(url.query)).get("properties", "").split(",")
                return self._answer(200, {"id": "1", "properties": fake.shown(email, names)})

            def do_PATCH(self):
                url, body = self._request()
                if url is None:
                    return
                fake.patches += 1
                answer = fake.script.pop(0) if fake.script else next(
                    (a for n, a in fake.every.items() if fake.patches % n == 0), 200)
                email = urllib.parse.unquote(url.path.rsplit("/", 1)[-1])
                if answer in (200, "slow-applied"):
                    if email not in fake.contacts:
                        return self._answer(404, {"status": "error", "category": "OBJECT_NOT_FOUND",
                                                  "message": "resource not found"})
                    fake.contacts[email].update(body["properties"])
                if answer in ("slow", "slow-applied"):
                    time.sleep(fake.slow_seconds)
                    return
                if answer == 200:
                    return self._answer(200, {"id": "1", "properties": fake.shown(email, body["properties"])})
                if answer == 429:
                    return self._answer(429, {"status": "error", "message": "You have reached your ten_secondly_rolling limit.",
                                              "errorType": "RATE_LIMIT", "correlationId": "c-1",
                                              "policyName": "TEN_SECONDLY_ROLLING", "requestId": "r-1"})
                return self._answer(answer, {"status": "error", "category": "VALIDATION_ERROR",
                                             "message": "Property values were not valid", "correlationId": "c-2"})

            def do_POST(self):
                url, body = self._request()
                if url is None:
                    return
                if url.path == f"{CONTACTS}/batch/upsert":
                    invalid = [i["id"] for i in body["inputs"] if i["id"].lower().endswith(".example")]
                    if invalid:  # like HubSpot: .example is not a valid domain, the whole batch is refused
                        return self._answer(400, {"status": "error", "message": "Property values were not valid",
                                                  "errors": [{"error": "INVALID_EMAIL",
                                                              "message": f"Email address {e} is invalid"} for e in invalid]})
                    for item in body["inputs"]:
                        props = fake.contacts.setdefault(item["id"], {})
                        props.update({k: v for k, v in item["properties"].items()})
                    return self._answer(200, {"status": "COMPLETE", "results": []})
                if url.path == f"{CONTACTS}/batch/read":
                    results = [{"id": "1", "properties": {"email": i["id"], **fake.shown(i["id"], body["properties"])}}
                               for i in body["inputs"] if i["id"] in fake.contacts]
                    return self._answer(200, {"status": "COMPLETE", "results": results})
                return self._answer(404, {"status": "error", "message": "unknown path"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def shown(self, email, names):
        """What HubSpot returns: missing values as null, date-times with milliseconds."""
        stored = self.contacts.get(email, {})
        shown = {}
        for name in names:
            value = stored.get(name) or None
            if value and name in ("leadflow_sla_deadline", "leadflow_response_target_at"):
                value = value.replace("Z", ".000Z")
            shown[name] = value
        return shown

    def patches_sent(self):
        return [r for r in self.requests if r["method"] == "PATCH"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    server = FakeHubSpot()
    yield server
    server.close()


def transport(fake, **kwargs):
    return HubSpotTransport(KEY, base_url=fake.url, timeout=kwargs.pop("timeout", 0.25),
                            min_interval=kwargs.pop("min_interval", 0), **kwargs)


# ---------------------------------------------------------------------------
# Part 1: the transport on its own
# ---------------------------------------------------------------------------

def test_update_is_one_patch_by_email_with_only_the_given_values(fake):
    fake.contacts[IN_HUBSPOT] = {}
    result = transport(fake).send(CONTACT, "email", {"leadflow_priority": "P1", "leadflow_review_reason": ""})
    assert (result.status, result.timeout) == (200, False)
    [request] = fake.requests
    assert request["method"] == "PATCH"
    assert request["path"] == f"{CONTACTS}/{IN_HUBSPOT}"
    assert request["query"] == {"idProperty": "email"}
    assert request["auth"] == f"Bearer {KEY}"
    assert request["body"] == {"properties": {"leadflow_priority": "P1", "leadflow_review_reason": ""}}


def test_contact_known_by_record_id_is_addressed_without_id_property(fake):
    fake.contacts["901"] = {}
    transport(fake).send("901", "hs_object_id", {"leadflow_priority": "P2"})
    assert fake.requests[0]["path"] == f"{CONTACTS}/901" and fake.requests[0]["query"] == {}


def test_synthetic_address_is_sent_under_example_com():
    """HubSpot rejects `.example` (INVALID_EMAIL); example.com is also reserved and cannot receive mail."""
    from leadflow.hubspot import hubspot_email, leadflow_email
    assert hubspot_email(CONTACT) == IN_HUBSPOT
    assert leadflow_email(IN_HUBSPOT.upper()) == CONTACT
    assert hubspot_email("real.person@company.es") == "real.person@company.es"
    assert leadflow_email("real.person@company.es") == "real.person@company.es"


def test_fake_refuses_example_domain_like_hubspot(fake):
    status, body = transport(fake).call("POST", f"{CONTACTS}/batch/upsert",
                                        body={"inputs": [{"idProperty": "email", "id": CONTACT, "properties": {}}]})
    assert status == 400 and body["errors"][0]["error"] == "INVALID_EMAIL"


def test_synthetic_record_id_is_addressed_by_email_on_a_test_account(fake):
    """LF-005's CRM-C-3001 ids do not exist in HubSpot: such contacts are created by email."""
    fake.contacts[IN_HUBSPOT] = {}
    hubspot = transport(fake)
    hubspot.use_emails_for({"CRM-C-3001": CONTACT})
    assert hubspot.send("CRM-C-3001", "hs_object_id", {"leadflow_priority": "P2"}).status == 200
    assert hubspot.read("CRM-C-3001", "hs_object_id", ["leadflow_priority"]) == {"leadflow_priority": "P2"}
    assert {(r["path"], r["query"].get("idProperty")) for r in fake.requests} == {(f"{CONTACTS}/{IN_HUBSPOT}", "email")}


@pytest.mark.parametrize("answer", [429, 400, 500])
def test_error_answers_are_passed_to_the_writer_unchanged(fake, answer):
    fake.contacts[IN_HUBSPOT] = {}
    fake.script = [answer]
    result = transport(fake).send(CONTACT, "email", {"leadflow_priority": "P1"})
    assert (result.status, result.timeout) == (answer, False)
    kept = sanitise(result.body)
    assert "requestId" not in kept and set(kept) <= {"status", "category", "message", "correlationId",
                                                     "errorType", "policyName"}
    if answer == 429:
        assert kept["policyName"] == "TEN_SECONDLY_ROLLING"


def test_missing_contact_is_a_refusal_not_a_retry(fake):
    result = transport(fake).send("nobody@nowhere.example", "email", {"leadflow_priority": "P1"})
    assert result.status == 404  # the writer sends other 4xx to RevOps without retrying


def test_no_answer_in_time_is_unknown(fake):
    fake.contacts[IN_HUBSPOT] = {}
    fake.script = ["slow"]
    result = transport(fake, timeout=0.2).send(CONTACT, "email", {"leadflow_priority": "P1"})
    assert result.timeout and result.status is None


def test_network_down_is_unknown():
    closed = FakeHubSpot()
    url = closed.url
    closed.close()
    result = HubSpotTransport(KEY, base_url=url, timeout=0.5, min_interval=0).send(CONTACT, "email", {"a": "1"})
    assert result.timeout


def test_read_returns_values_in_leadflow_format(fake):
    fake.contacts[IN_HUBSPOT] = {"leadflow_sla_deadline": "2026-11-10T12:00:00Z", "leadflow_priority": "P1"}
    shown = transport(fake).read(CONTACT, "email",
                                 ["leadflow_sla_deadline", "leadflow_priority", "leadflow_review_reason"])
    # HubSpot answered with milliseconds and null; LeadFlow compares its own format
    assert shown == {"leadflow_sla_deadline": "2026-11-10T12:00:00Z", "leadflow_priority": "P1",
                     "leadflow_review_reason": ""}
    assert fake.requests[0]["query"] == {"idProperty": "email", "properties":
                                         "leadflow_priority,leadflow_review_reason,leadflow_sla_deadline"}


def test_read_of_missing_contact_is_empty_and_failure_is_unknown(fake):
    assert transport(fake).read(CONTACT, "email", ["leadflow_priority"]) == {}
    bad = HubSpotTransport("wrong-key", base_url=fake.url, timeout=0.5, min_interval=0)
    assert bad.read(CONTACT, "email", ["leadflow_priority"]) is None  # 401: unknown, never "matches"


def test_hubspot_date_times_in_any_format_compare_equal():
    assert to_leadflow_datetime("2026-11-10T12:00:00.000Z") == "2026-11-10T12:00:00Z"
    assert to_leadflow_datetime("1794312000000") == "2026-11-10T12:00:00Z"
    assert to_leadflow_datetime("2026-11-10T13:00:00+01:00") == "2026-11-10T12:00:00Z"
    assert to_leadflow_datetime(None) == ""


def test_requests_are_spaced_to_stay_under_the_burst_limit(fake):
    fake.contacts[IN_HUBSPOT] = {}
    hubspot = transport(fake, min_interval=0.05)
    start = time.monotonic()
    for _ in range(5):
        hubspot.send(CONTACT, "email", {"leadflow_priority": "P1"})
    assert time.monotonic() - start >= 0.2  # 4 gaps of at least 0.05 s
    assert hubspot.requests == 5


def test_only_a_test_account_is_accepted(fake, monkeypatch):
    monkeypatch.delenv("HUBSPOT_TEST_ACCOUNT_ID", raising=False)
    assert transport(fake).require_test_account()["accountType"] == "DEVELOPER_TEST"
    fake.account_type = "STANDARD"
    with pytest.raises(HubSpotError, match="only writes to a developer test account"):
        transport(fake).require_test_account()


def test_a_test_account_reported_as_standard_must_be_confirmed_by_id(fake, monkeypatch):
    fake.account_type = "STANDARD"
    monkeypatch.setenv("HUBSPOT_TEST_ACCOUNT_ID", "123")  # the fake's account id
    assert transport(fake).require_test_account()["confirmedBy"] == "HUBSPOT_TEST_ACCOUNT_ID"
    monkeypatch.setenv("HUBSPOT_TEST_ACCOUNT_ID", "999")  # a key from any other account is refused
    fake.account_type = "DEVELOPER_TEST"
    with pytest.raises(HubSpotError, match="not to the test account 999"):
        transport(fake).require_test_account()


def test_the_key_never_appears_in_messages(fake, monkeypatch, tmp_path):
    hubspot = transport(fake)
    assert KEY not in repr(hubspot)
    bad = HubSpotTransport("wrong-key", base_url=fake.url, min_interval=0)
    with pytest.raises(HubSpotError) as error:
        bad.require_test_account()
    assert "wrong-key" not in str(error.value)
    monkeypatch.delenv("HUBSPOT_SERVICE_KEY", raising=False)
    with pytest.raises(HubSpotError, match="not set"):
        key_from_env()
    env = tmp_path / ".env"
    env.write_text("# comment\nHUBSPOT_SERVICE_KEY='abc123'\n", encoding="utf-8")
    load_env(env)
    assert key_from_env() == "abc123"


# ---------------------------------------------------------------------------
# Part 2: LF-005 end to end through HTTP (PostgreSQL)
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def live_like():
    """LF-005 processed with the HubSpot transport against the fake, with trouble injected:
    every 17th update rate-limited, every 29th answer lost after being applied, every 41st
    lost before being applied."""
    pg = pytest.importorskip("pg_support")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import hubspot_sync
    from leadflow import ContactStore, batch, reconcile

    conn = pg.connect()
    cutoff = pg.DATASET["metadata"]["sla_cutoff"]
    server = FakeHubSpot(slow_seconds=0.4)
    hubspot = HubSpotTransport(KEY, base_url=server.url, timeout=0.2, min_interval=0)

    pg.rebuild(conn)
    batch.run(conn, pg.DATASET, ContactStore(), pg.RULES, pg.SETTINGS, until=cutoff, crm=None)
    contacts = hubspot_sync.synthetic_contacts(conn)
    hubspot_sync.reset_contacts(hubspot, contacts, owner_mapped=False)
    hubspot.use_emails_for(hubspot_sync.record_id_emails(conn))

    pg.rebuild(conn)
    server.every = {17: 429, 29: "slow-applied", 41: "slow"}
    writer = CrmWriter(hubspot)
    batch.run(conn, pg.DATASET, ContactStore(), pg.RULES, pg.SETTINGS, until=cutoff, crm=writer)
    server.every = {}
    from datetime import datetime
    hubspot_sync.catch_up(conn, writer, datetime.fromisoformat(cutoff))
    shown = hubspot_sync.read_back(hubspot, [c[0] for c in contacts], hubspot_sync.LEADFLOW_PROPERTIES)
    yield {"conn": conn, "server": server, "contacts": contacts, "shown": shown, "hubspot_sync": hubspot_sync,
           "checks": {c["id"]: c["difference"] for c in reconcile.reconcile(conn, pg.DATASET, pg.RULES)}}
    server.close()
    conn.close()


def test_every_hubspot_contact_shows_what_leadflow_decided(live_like):
    total, differences = live_like["hubspot_sync"].compare(live_like["conn"], live_like["shown"],
                                                           live_like["hubspot_sync"].LEADFLOW_PROPERTIES)
    assert total == 76 and len(live_like["contacts"]) == 76
    assert differences == []


def test_reconciliation_balances_after_trouble(live_like):
    assert len(live_like["checks"]) == 28
    assert {k: v for k, v in live_like["checks"].items() if v} == {}


def test_trouble_was_really_handled_and_nothing_confirmed_twice(live_like):
    conn = live_like["conn"]
    outcomes = dict(((s, h), n) for s, h, n in conn.execute(
        "SELECT attempt_status, http_status_code, count(*) FROM crm_write_log GROUP BY 1, 2").fetchall())
    assert outcomes.get(("failed", 429), 0) > 0 and outcomes.get(("unknown", None), 0) > 0
    assert ("simulated", None) not in outcomes
    twice = conn.execute("""SELECT count(*) FROM (SELECT logical_update_id FROM crm_write_log
                            WHERE attempt_status = 'succeeded' GROUP BY 1 HAVING count(*) > 1) x""").fetchone()[0]
    assert twice == 0
    verified = conn.execute("""SELECT count(*) FROM crm_write_log
                               WHERE response_details ->> 'verified_by_read' = 'true'""").fetchone()[0]
    assert verified > 0  # lost answers that HubSpot had applied were read back, not resent


def test_same_updates_as_the_simulation(live_like):
    """The transport changes nothing about WHAT is sent: 163 intended updates, as in Phase A."""
    updates = live_like["conn"].execute("SELECT count(DISTINCT logical_update_id) FROM crm_write_log").fetchone()[0]
    assert updates >= 163  # a lost-and-not-applied answer can be superseded by a newer update


def test_no_key_or_header_reaches_the_database(live_like):
    stored = live_like["conn"].execute(
        "SELECT string_agg(request_payload::text || coalesce(response_details::text, ''), ' ') FROM crm_write_log"
    ).fetchone()[0]
    assert KEY not in stored and "Bearer" not in stored and "requestId" not in stored
