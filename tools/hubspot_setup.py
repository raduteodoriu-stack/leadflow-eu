"""LF-010 Phase B: prepare the HubSpot developer test account for LeadFlow.

Usage (from the repo root, .venv active, HUBSPOT_SERVICE_KEY in .env):

    python tools/hubspot_setup.py check        # key works, account is a test account, limits
    python tools/hubspot_setup.py properties   # create the "LeadFlow" group and the 7 leadflow_* properties
    python tools/hubspot_setup.py owners --map .local/hubspot_owner_emails.json
                                               # optional: find the six salespeople's HubSpot owner ids

Every command first checks that the key belongs to a developer test account (or a sandbox)
and stops otherwise. Safe to run more than once: existing properties are left as they are
and reported if their type differs from what LeadFlow expects.

`owners` reads a local file mapping staff codes to the email addresses of the users you
invited ({"ES-01": "you+es01@example.com", ...}), finds each user's owner id, and saves
{"ES-01": "<owner id>", ...} to .local/hubspot_owner_ids.json for tools/hubspot_sync.py.
Both files stay in .local/, which git ignores.
"""
import argparse
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from leadflow.hubspot import API_VERSION, HubSpotError, HubSpotTransport, key_from_env, load_env  # noqa: E402

GROUP = {"name": "leadflow", "label": "LeadFlow", "displayOrder": -1}


def enumeration(name, label, description, values):
    return {"name": name, "label": label, "description": description, "groupName": GROUP["name"],
            "type": "enumeration", "fieldType": "select",
            "options": [{"label": v, "value": v, "displayOrder": i, "hidden": False} for i, v in enumerate(values)]}


def text(name, label, description):
    return {"name": name, "label": label, "description": description, "groupName": GROUP["name"],
            "type": "string", "fieldType": "text"}


def date_time(name, label, description):
    return {"name": name, "label": label, "description": description, "groupName": GROUP["name"],
            "type": "datetime", "fieldType": "date"}


# The leadflow_* contact properties (docs/crm_field_mapping.md). Written by LeadFlow only.
PROPERTIES = [
    text("leadflow_owner", "LeadFlow owner", "Salesperson code assigned by LeadFlow routing (e.g. ES-01)."),
    enumeration("leadflow_priority", "LeadFlow priority", "Priority set by the LeadFlow rules.", ["P1", "P2", "P3"]),
    date_time("leadflow_sla_deadline", "LeadFlow SLA deadline", "First follow-up due by (8 working hours)."),
    enumeration("leadflow_sla_status", "LeadFlow SLA status", "Response promise outcome.",
                ["pending", "met", "breached"]),
    date_time("leadflow_response_target_at", "LeadFlow response target", "Priority target: P1 1 h, P2 4 h, P3 8 h."),
    enumeration("leadflow_response_target_status", "LeadFlow response target status", "Priority target outcome.",
                ["pending", "met", "missed"]),
    text("leadflow_review_reason", "LeadFlow review reason", "Open review reasons, codes separated by ';'."),
]


def connect():
    load_env(ROOT / ".env")
    hubspot = HubSpotTransport(key_from_env())
    details = hubspot.require_test_account()
    print(f"HubSpot account {details['portalId']} ({details['accountType']}), API {API_VERSION}")
    return hubspot


def check(hubspot, _args):
    status, body = hubspot.call("GET", f"/crm/owners/{API_VERSION}?limit=100")
    owners = len(body.get("results", [])) if status == 200 else f"not readable (HTTP {status})"
    status, body = hubspot.call("GET", f"/crm/properties/{API_VERSION}/contacts/groups")
    groups = [g.get("name") for g in body.get("results", [])] if status == 200 else []
    print(f"Owners visible: {owners}")
    print(f"LeadFlow property group: {'present' if GROUP['name'] in groups else 'not created yet'}"
          + ("" if status == 200 else f" (groups not readable, HTTP {status})"))
    limits = {k.split("RateLimit-")[-1]: v for k, v in hubspot.last_rate_limit.items()}
    print(f"Rate limits from HubSpot: {limits or 'no headers returned'}")
    return 0


def properties(hubspot, _args):
    status, body = hubspot.call("GET", f"/crm/properties/{API_VERSION}/contacts/groups")
    if status != 200:
        print(f"Cannot list property groups (HTTP {status}): {body.get('message', '')}")
        return 1
    if GROUP["name"] not in {g.get("name") for g in body.get("results", [])}:
        status, body = hubspot.call("POST", f"/crm/properties/{API_VERSION}/contacts/groups", body=GROUP)
        print(f"group {GROUP['name']}: " + ("created" if status in (200, 201) else
                                             f"FAILED HTTP {status} {body.get('message', '')}"))
        if status not in (200, 201):
            return 1
    else:
        print(f"group {GROUP['name']}: already there")
    problems = 0
    for spec in PROPERTIES:
        status, body = hubspot.call("GET", f"/crm/properties/{API_VERSION}/contacts/{spec['name']}")
        if status == 200:
            same = (body.get("type"), body.get("fieldType")) == (spec["type"], spec["fieldType"])
            print(f"{spec['name']}: already there" + ("" if same else
                  f" but as {body.get('type')}/{body.get('fieldType')}, expected {spec['type']}/{spec['fieldType']}"))
            problems += not same
            continue
        status, body = hubspot.call("POST", f"/crm/properties/{API_VERSION}/contacts", body=spec)
        ok = status in (200, 201)
        print(f"{spec['name']}: " + ("created" if ok else f"FAILED HTTP {status} {body.get('message', '')}"))
        problems += not ok
    return 1 if problems else 0


def owners(hubspot, args):
    mapping = json.loads(pathlib.Path(args.map).read_text(encoding="utf-8"))
    found, after = {}, None
    while True:
        path = f"/crm/owners/{API_VERSION}?limit=100" + (f"&after={after}" if after else "")
        status, body = hubspot.call("GET", path)
        if status != 200:
            print(f"Cannot read owners (HTTP {status}): is crm.objects.owners.read on the service key?")
            return 1
        for owner in body.get("results", []):
            if owner.get("email"):
                found[owner["email"].lower()] = str(owner["id"])
        after = (body.get("paging") or {}).get("next", {}).get("after")
        if not after:
            break
    ids, missing = {}, []
    for code, email in sorted(mapping.items()):
        owner_id = found.get(email.lower())
        if owner_id:
            ids[code] = owner_id
        else:
            missing.append(code)
    out = ROOT / ".local/hubspot_owner_ids.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(ids, indent=2) + "\n", encoding="utf-8")
    print(f"Owner ids found for {len(ids)} of {len(mapping)} salespeople: {', '.join(sorted(ids)) or 'none'}")
    if missing:
        print(f"Not found (invite them as users first): {', '.join(missing)}")
    print(f"Saved: {out.relative_to(ROOT)}")
    return 0 if not missing else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    sub.add_parser("properties")
    owners_parser = sub.add_parser("owners")
    owners_parser.add_argument("--map", default=str(ROOT / ".local/hubspot_owner_emails.json"))
    args = parser.parse_args()
    try:
        hubspot = connect()
        return {"check": check, "properties": properties, "owners": owners}[args.command](hubspot, args)
    except HubSpotError as error:
        print(f"Stopped: {error}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
