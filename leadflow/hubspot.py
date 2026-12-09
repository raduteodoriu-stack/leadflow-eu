"""LF-010 Phase B: the HubSpot transport for the CRM writer.

The writer (leadflow/crm.py) decides WHAT to send and records every attempt; this module
only talks to HubSpot. It has the same two methods as the simulated transport:

- send(target, id_property, properties): update one contact (PATCH), return a Result
- read(target, id_property, names): read one contact back, values in LeadFlow's format

Endpoints (HubSpot's date-versioned API, version 2026-09, https://api.hubapi.com):

    PATCH /crm/objects/2026-09/contacts/{email}?idProperty=email     update one contact
    GET   /crm/objects/2026-09/contacts/{email}?idProperty=email&properties=a,b
    (a contact known by its record id is addressed without idProperty)

Authentication: a HubSpot service key, sent as `Authorization: Bearer <key>`, read from
the environment variable HUBSPOT_SERVICE_KEY (or the git-ignored `.env` file). The key is
never logged, stored or put in an error message.

Behaviour the writer relies on:
- 2xx, 4xx and 5xx answers are returned as they are: the writer retries 429 and 5xx with
  growing waits and sends other 4xx to RevOps.
- No answer (time-out, dropped connection, network down) is returned as timeout=True: the
  result is unknown, so the writer reads the contact back before sending anything again.
- Requests are spaced so a run stays under HubSpot's burst limit (100 requests per
  10 seconds per app on Free and Starter; service keys share the private-app limits).
- read() returns values in the format LeadFlow writes: empty for a missing value, date-times
  as YYYY-MM-DDTHH:MM:SSZ in UTC (HubSpot may answer with milliseconds or epoch ms).
"""
from __future__ import annotations

import json
import os
import pathlib
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from leadflow.crm import Result

BASE_URL = "https://api.hubapi.com"
API_VERSION = "2026-09"
KEY_VARIABLE = "HUBSPOT_SERVICE_KEY"
TEST_ACCOUNT_VARIABLE = "HUBSPOT_TEST_ACCOUNT_ID"
TIMEOUT_SECONDS = 20
MIN_INTERVAL_SECONDS = 0.12  # at most ~83 requests per 10 seconds, under the 100 limit
DATETIME_PROPERTIES = frozenset({"leadflow_sla_deadline", "leadflow_response_target_at"})
TEST_ACCOUNT_TYPES = frozenset({"DEVELOPER_TEST", "SANDBOX"})


class HubSpotError(Exception):
    """A set-up problem (missing key, wrong account). Never contains the key."""


def load_env(path):
    """Read KEY=VALUE lines from a .env file into os.environ (existing values win)."""
    path = pathlib.Path(path)
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        os.environ.setdefault(name.strip(), value.strip().strip('"').strip("'"))


def key_from_env():
    key = os.environ.get(KEY_VARIABLE, "").strip()
    if not key:
        raise HubSpotError(f"{KEY_VARIABLE} is not set: add it to the .env file at the repo root (never commit it)")
    return key


def to_leadflow_datetime(value):
    """HubSpot date-time (ISO 8601 with or without milliseconds, or epoch ms) -> 2026-11-10T12:00:00Z."""
    if value in (None, ""):
        return ""
    text = str(value).strip()
    if text.isdigit():
        moment = datetime.fromtimestamp(int(text) / 1000, tz=timezone.utc)
    else:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


SYNTHETIC_DOMAIN = ".example"
HUBSPOT_SUFFIX = ".com"


def hubspot_email(email):
    """The address HubSpot stores for a LeadFlow test address.

    LF-005 uses the reserved `.example` top-level domain so no address can belong to a real
    person, but HubSpot rejects it (INVALID_EMAIL). Such addresses are sent as a subdomain of
    example.com, also reserved and unable to receive mail:
    chloe.girard@donnees-delta.example -> chloe.girard@donnees-delta.example.com.
    Real addresses are unchanged.
    """
    email = str(email)
    return email + HUBSPOT_SUFFIX if email.lower().endswith(SYNTHETIC_DOMAIN) else email


def leadflow_email(email):
    """The reverse of hubspot_email: the address as LeadFlow stores it."""
    email = str(email or "").lower()
    suffix = SYNTHETIC_DOMAIN + HUBSPOT_SUFFIX
    return email[:-len(HUBSPOT_SUFFIX)] if email.endswith(suffix) else email


class HubSpotTransport:
    """Talks to HubSpot for the CRM writer. One instance per run."""

    mode = "hubspot"

    def __init__(self, key, base_url=BASE_URL, timeout=TIMEOUT_SECONDS, min_interval=MIN_INTERVAL_SECONDS):
        if not key:
            raise HubSpotError(f"{KEY_VARIABLE} is empty")
        self._key = key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.min_interval = min_interval
        self._last_request = 0.0
        self.requests = 0  # how many calls this run made (for the run report)
        # Synthetic CRM record ids (CRM-C-3001 in LF-005) do not exist in HubSpot, which gives
        # its own numeric ids. For a test account the contacts are created by email, so these
        # record ids are addressed by email instead (see use_emails_for). Empty in production,
        # where crm_contact_id holds the real HubSpot record id.
        self.emails_for_record_ids = {}
        self.last_rate_limit = {}  # HubSpot's rate-limit headers from the latest answer

    def __repr__(self):  # never show the key
        return f"HubSpotTransport(base_url={self.base_url!r})"

    # ------------------------------------------------------------------ writer interface
    def send(self, target_record_id, id_property, properties):
        status, body = self.call("PATCH", self._contact_path(target_record_id, id_property),
                                 body={"properties": properties})
        return Result(timeout=True) if status is None else Result(status=status, body=body)

    def read(self, target_record_id, id_property, names):
        """The contact's current values for `names`, or {} if HubSpot has no such contact.

        None means the answer is unknown (time-out or error): the writer then sends again.
        """
        query = {"properties": ",".join(sorted(names))}
        status, body = self.call("GET", self._contact_path(target_record_id, id_property, query))
        if status == 404:
            return {}
        if status != 200 or not isinstance(body, dict):
            return None
        return self.leadflow_values(body.get("properties") or {}, names)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def leadflow_values(properties, names):
        values = {}
        for name in names:
            value = properties.get(name)
            values[name] = to_leadflow_datetime(value) if name in DATETIME_PROPERTIES else \
                ("" if value is None else str(value))
        return values

    def use_emails_for(self, emails_for_record_ids):
        """Address contacts known by these record ids by their email: {record id: email}."""
        self.emails_for_record_ids = dict(emails_for_record_ids)

    def _contact_path(self, target, id_property, query=None):
        query = dict(query or {})
        if id_property != "email" and target in self.emails_for_record_ids:
            target, id_property = self.emails_for_record_ids[target], "email"
        if id_property == "email":
            query["idProperty"] = "email"
            target = hubspot_email(target)
        path = f"/crm/objects/{API_VERSION}/contacts/{urllib.parse.quote(str(target), safe='@')}"
        return path + ("?" + urllib.parse.urlencode(query) if query else "")

    def call(self, method, path, body=None):
        """One HTTP call. Returns (status, parsed JSON body); status None when there was no answer."""
        wait = self._last_request + self.min_interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base_url + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "leadflow-eu/LF-010",
        })
        self.requests += 1
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status, raw, headers = response.status, response.read(), response.headers
        except urllib.error.HTTPError as error:  # 4xx / 5xx: HubSpot answered
            status, raw, headers = error.code, error.read(), error.headers
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError):
            return None, {}  # no answer: the result is unknown
        finally:
            self._last_request = time.monotonic()
        self.last_rate_limit = {k: v for k, v in (headers or {}).items() if k.lower().startswith("x-hubspot-ratelimit")}
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            parsed = {}
        return status, parsed

    # ------------------------------------------------------------------ safety
    def account(self):
        """{'portalId', 'accountType'} of the account this key belongs to."""
        status, body = self.call("GET", f"/account-info/{API_VERSION}/details")
        if status != 200:
            raise HubSpotError(f"could not read the account details (HTTP {status}): check the service key")
        return {"portalId": body.get("portalId"), "accountType": body.get("accountType")}

    def require_test_account(self):
        """Refuse to touch anything but a developer test account or a sandbox.

        Some test accounts report themselves as STANDARD. For those, the account id must be
        confirmed by hand in .env (HUBSPOT_TEST_ACCOUNT_ID=<id>). When that line is set, the
        key must belong to exactly that account, whatever type HubSpot reports.
        """
        details = self.account()
        confirmed = os.environ.get(TEST_ACCOUNT_VARIABLE, "").strip()
        if confirmed:
            if str(details["portalId"]) != confirmed:
                raise HubSpotError(f"the key belongs to account {details['portalId']}, not to the test account "
                                   f"{confirmed} named in {TEST_ACCOUNT_VARIABLE}")
            details["confirmedBy"] = TEST_ACCOUNT_VARIABLE
            return details
        if details["accountType"] not in TEST_ACCOUNT_TYPES:
            raise HubSpotError(f"account {details['portalId']} is {details['accountType']}: LeadFlow only writes to a "
                               "developer test account or a sandbox. If this IS your test account, add "
                               f"{TEST_ACCOUNT_VARIABLE}={details['portalId']} to .env")
        return details
