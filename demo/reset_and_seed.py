"""atlogs demo — reset ALL data and seed a fresh demo covering every module.

What it does:
  1. Refuses to run unless DATABASE_URL points at localhost/127.0.0.1 (it wipes
     the append-only audit and writes known demo passwords).
  2. Wipes every application table (assets, records, edges, connectors,
     documents, workflow history, review queue, maintenance logs, risk,
     recommendations, schedules, decision audit, resources, criticality).
     Kept: users (your real admin), terminology, component_defaults.
  3. Creates three LOCAL-ONLY demo users (admin / manager / engineer, see
     demo_logs.json) and logs each one in through the API.
  4. Creates the five demo connectors from demo_corpus.json and syncs each one
     through the real ingestion pipeline (resolution -> graph -> operational
     extraction -> OKF bundles), streaming per-step status.
  5. Seeds the maintenance-log modules from demo_logs.json through the normal
     API: extra terminology, 10 logs (pasted text, a .csv and a .txt upload, an
     exact duplicate -> 409 then "submit anyway"), engineer reviews for 6 of them
     (4 stay pending), asset criticality, technicians, parts (seal out of stock),
     risk + priority for 4 logs, ONE manager decision, and a schedule proposal.
     Every other recommendation stays pending for a human to decide.
  6. Optionally ingests one or more PDFs (a file or a folder) as a background
     job and waits for it, so the graph also contains document-derived assets.

Run from the REPO ROOT with the backend up on :8001:

    backend/.venv/bin/python demo/reset_and_seed.py                 (everything)
    backend/.venv/bin/python demo/reset_and_seed.py --reset-only    (wipe only)
    backend/.venv/bin/python demo/reset_and_seed.py --pdf /path/to/pdfs

Windows: demo\\reset.bat [same flags]  (wraps backend\\.venv\\Scripts\\python.exe).

Notes:
  * DATABASE_URL is read from backend/.env (an already-exported value wins).
  * Every /api call except login and health needs a bearer token; the script
    logs in as the demo users and uses the right role for each step.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, timedelta

HERE = pathlib.Path(__file__).resolve().parent
BACKEND = HERE.parent / "backend"
API = "http://127.0.0.1:8001"

# Tables cleared, in FK-safe order.
_TABLES = [
    "asset_source_records",
    "asset_identifiers",
    "edges",
    "unified_assets",
    "source_records",
    "review_queue",
    "okf_documents",
    "operational_extractions",
    "doc_extractions",
    "document_parses",
    "workflow_runs",
    "manual_decisions",
    "discovered_fields",
    "connectors",
    "source_systems",
]

# Maintenance-log tables, FK-safe order (decision_audit first; it is cleared with its trigger lifted).
_MAINT_TABLES = [
    "schedule_proposals",
    "recommendations",
    "risk_assessments",
    "maintenance_records",
    "maintenance_logs",
    "technicians",
    "parts",
    "asset_criticality",
]


def _load_env() -> str:
    env = BACKEND / ".env"
    for line in env.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return os.environ["DATABASE_URL"]


def is_local(dsn: str) -> bool:
    return urllib.parse.urlparse(dsn).hostname in ("localhost", "127.0.0.1")


async def clear_all(dsn: str) -> None:
    import asyncpg

    conn = await asyncpg.connect(dsn=dsn, timeout=15)
    try:
        # decision_audit is append-only by trigger; lift it ONLY inside this local
        # reset transaction (same as tests/test_decision.py cleanup) and re-enable it.
        async with conn.transaction():
            await conn.execute("alter table decision_audit disable trigger decision_audit_no_change")
            await conn.execute("delete from decision_audit")
            await conn.execute("alter table decision_audit enable trigger decision_audit_no_change")
            for t in _MAINT_TABLES:
                await conn.execute(f"delete from {t}")
        print("  cleared decision_audit, " + ", ".join(_MAINT_TABLES))
        for t in _TABLES:
            try:
                await conn.execute(f"delete from {t}")
                print(f"  cleared {t}")
            except Exception as exc:  # noqa: BLE001 - table may not exist
                print(f"  skip {t}: {exc}")
    finally:
        await conn.close()


async def upsert_users(dsn: str, users: list[dict]) -> None:
    """Same upsert as backend/scripts/create_admin.py, so reruns reset the demo passwords."""
    import asyncpg

    sys.path.insert(0, str(BACKEND))
    from app.services.auth import hash_password

    conn = await asyncpg.connect(dsn=dsn, timeout=15)
    try:
        for u in users:
            await conn.execute(
                """insert into users (email, password_hash, role) values ($1, $2, $3)
                   on conflict (email) do update
                   set password_hash = excluded.password_hash, role = excluded.role, active = true""",
                u["email"], hash_password(u["password"]), u["role"])
    finally:
        await conn.close()


# ── HTTP ─────────────────────────────────────────────────────────────────────

def multipart(fields: dict[str, str], filename: str, content: bytes) -> tuple[bytes, str]:
    """Encode form fields + one `file` part as multipart/form-data (stdlib has no encoder)."""
    boundary = uuid.uuid4().hex
    out = b""
    for k, v in fields.items():
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
    out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{filename}\"\r\n"
            "Content-Type: text/plain\r\n\r\n").encode() + content + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return out, f"multipart/form-data; boundary={boundary}"


def _call(method: str, path: str, token: str | None = None, json_body=None,
          form: dict | None = None, file: tuple[str, bytes] | None = None,
          timeout: int = 60, raw: bool = False):
    """One request -> (status, parsed JSON | text). HTTP errors return their status, not raise."""
    headers, data = {}, None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if file is not None:
        data, headers["Content-Type"] = multipart(form or {}, *file)
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, body = r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read().decode()
    if raw:
        return status, body
    try:
        return status, json.loads(body) if body else None
    except ValueError:
        return status, body


def _ok(method: str, path: str, token: str | None = None, **kw):
    """_call that stops the seed on any non-2xx."""
    status, body = _call(method, path, token, **kw)
    if not 200 <= status < 300:
        print(f"  ! {method} {path} -> {status}: {body}")
        sys.exit(1)
    return body


def _print_sse(text: str, prefix: str = "    ") -> None:
    for raw in text.splitlines():
        raw = raw.strip()
        if raw.startswith("data:"):
            try:
                ev = json.loads(raw[5:].strip())
            except Exception:
                continue
            if ev.get("step") == "_end":
                break
            msg = ev.get("message") or ""
            if ev.get("step") != "heartbeat" and msg:
                print(f"{prefix}{msg}")


def _check_backend() -> bool:
    try:
        status, _ = _call("GET", "/api/health", timeout=10)
        if status == 200:
            return True
    except Exception as exc:  # noqa: BLE001
        print(f"! Backend not reachable at {API} ({exc}).")
    print("  Start it:  cd backend && .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8001 --workers 1")
    return False


def login(email: str, password: str) -> str:
    return _ok("POST", "/api/auth/login", json_body={"email": email, "password": password})["token"]


# ── Seeding ──────────────────────────────────────────────────────────────────

def seed_connectors(token: str) -> None:
    corpus = json.loads((HERE / "demo_corpus.json").read_text())
    for c in corpus["connectors"]:
        print(f"\n> Connector: {c['name']}  ({len(c['records'])} records)")
        created = _ok("POST", "/api/connectors", token, json_body={
            "name": c["name"], "description": c["description"], "kind": "manual", "payload": c["records"]})
        status, text = _call("POST", f"/api/connectors/{created['id']}/sync", token,
                             json_body={}, timeout=600, raw=True)
        if status != 200:
            print(f"  ! sync failed ({status}): {text[:300]}")
            sys.exit(1)
        _print_sse(text)


def windows(days: list[int], hours: list[str], today: date | None = None) -> list[dict[str, str]]:
    """Availability windows relative to today ('YYYY-MM-DDTHH:MM'), so the 14-day horizon always has slots."""
    today = today or date.today()
    return [{"start": f"{today + timedelta(days=d)}T{hours[0]}", "end": f"{today + timedelta(days=d)}T{hours[1]}"}
            for d in days]


def seed_maintenance(tok: dict[str, str], data: dict) -> dict:
    """Steps M.2-M.12 through the normal API. Returns {key: log_id} plus a few results for the summary."""
    admin, manager, engineer = tok["admin"], tok["manager"], tok["engineer"]

    print("\n> Terminology (admin)")
    for t in data["terminology"]:
        _ok("PUT", "/api/admin/terminology", admin, json_body=t)
        print(f"  {t['term']} -> {t['canonical']}")

    print("\n> Logs (engineer)")
    ids: dict[str, int] = {}
    texts: dict[str, str] = {}
    for item in data["logs"]:
        key = item["key"]
        if "duplicate_of" in item:
            text = texts[item["duplicate_of"]]
            status, body = _call("POST", "/api/logs", engineer, form={"text": text}, timeout=120)
            assert status == 409, f"expected 409 duplicate warning, got {status}: {body}"
            existing = body["detail"]["existing_id"]
            assert existing == ids[item["duplicate_of"]], (existing, ids)
            row = _ok("POST", "/api/logs", engineer, form={"text": text, "force": "true"}, timeout=120)
            print(f"  #{row['id']:<4} {key:<14} duplicate detected (409): existing #{existing}"
                  f" -> forced resubmit #{row['id']} ({row['status']})")
        elif "file" in item:
            text = item["text"]
            row = _ok("POST", "/api/logs", engineer, file=(item["file"], text.encode()), timeout=120)
            print(f"  #{row['id']:<4} {key:<14} file upload {item['file']} ({row['status']})")
        else:
            text = item["text"]
            row = _ok("POST", "/api/logs", engineer, form={"text": text}, timeout=120)
            print(f"  #{row['id']:<4} {key:<14} pasted text ({row['status']})")
        assert row["status"] == "extracted", row
        ids[key], texts[key] = row["id"], text

    print("\n> Reviews (engineer; the first one rebuilds the graph, may take a minute)")
    for item in data["logs"]:
        if "review" in item:
            _ok("PUT", f"/api/records/{ids[item['key']]}/review", engineer,
                json_body={"fields": item["review"]}, timeout=600)
            print(f"  #{ids[item['key']]:<4} {item['key']:<14} reviewed -> pipeline")
    pending = [k for k in ids if not any(i["key"] == k and "review" in i for i in data["logs"])]
    print("  left pending for the live reviewer: " + ", ".join(f"#{ids[k]} {k}" for k in pending))

    print("\n> Asset criticality (manager)")
    assets = _ok("GET", "/api/assets", manager)
    for value, level in data["criticality"].items():
        match = [a for a in assets if any(i["value"].lower() == value.lower() for i in a["identifiers"])]
        if not match:
            print(f"  ! no asset with identifier {value}; skipped")
            continue
        _ok("PUT", f"/api/assets/{match[0]['unified_id']}/criticality", manager, json_body={"level": level})
        print(f"  {value:<11} -> {level}  ({match[0]['unified_id']})")

    print("\n> Resources (manager)")
    for t in data["technicians"]:
        _ok("POST", "/api/resources/technicians", manager, json_body={
            "name": t["name"], "skills": t["skills"], "availability": windows(t["days"], t["hours"])})
        print(f"  technician {t['name']:<11} skills {', '.join(t['skills'])}; days +{t['days']}")
    for p in data["parts"]:
        _ok("POST", "/api/resources/parts", manager, json_body=p)
        print(f"  part {p['name']:<9} stock {p['stock']}" + ("  (OUT OF STOCK)" if p["stock"] == 0 else ""))

    print("\n> Risk + priority (manager; recommendations are stored as PENDING)")
    recs: dict[str, dict] = {}
    for item in data["logs"]:
        if item.get("assess"):
            lid = ids[item["key"]]
            r = _ok("POST", f"/api/records/{lid}/risk", manager, timeout=120)
            p = _ok("POST", f"/api/records/{lid}/priority", manager, timeout=120)
            assert p["status"] == "pending", p
            recs[item["key"]] = p
            print(f"  #{lid:<4} {item['key']:<14} risk {r['score']:.2f} {r['category']}"
                  f"{' (insufficient evidence)' if r['insufficient_evidence'] else ''}"
                  f"; criticality {r['features']['criticality']} -> {p['priority']} (rec #{p['id']}, pending)")

    print("\n> Human decision (manager, the ONLY one; everything else stays pending)")
    decided = [i for i in data["logs"] if i.get("decision")]
    assert len(decided) == 1, "the demo records exactly one decision"
    d = decided[0]
    audit = _ok("POST", f"/api/recommendations/{recs[d['key']]['id']}/decision", manager, json_body=d["decision"])
    print(f"  #{ids[d['key']]:<4} {d['key']:<14} {audit['action']} by manager@demo.local (audit #{audit['id']})")

    print("\n> Schedule proposal (manager)")
    prop = _ok("POST", f"/api/schedule/propose?days={data['schedule_days']}", manager, timeout=120)
    for a in prop["assignments"]:
        print(f"  assigned  log #{a['log_id']} {a['priority']} -> {a['technician']} {a['start']} .. {a['end']}"
              f" parts {a['parts'] or '-'}")
    for c in prop["conflicts"]:
        print(f"  CONFLICT  log #{c['log_id']} {c['priority']}: {c['reason']} ({c['detail']})")

    # Self-check: one audited human decision; every other recommendation still pending; out-of-stock part conflicts.
    assert len(_ok("GET", "/api/audit", manager)) == 1, "expected exactly one audit row"
    for key, rec in recs.items():
        latest = _ok("GET", f"/api/records/{ids[key]}/priority", manager)
        assert latest["status"] == ("approved" if key == d["key"] else "pending"), (key, latest["status"])
    assert any(c["reason"] == "part" for c in prop["conflicts"]), "expected an out-of-stock conflict"
    return {"ids": ids, "recs": recs, "proposal": prop}


def seed_pdf(path: str, token: str) -> None:
    print(f"\n> Ingesting PDF(s) from: {path}")
    started = _ok("POST", "/api/documents/ingest-path", token, json_body={"path": path})
    if started.get("error"):
        print(f"  ! {started['error']}")
        return
    job_id = started.get("job_id")
    print(f"  job {job_id} started ({started.get('label')}). Tailing…")
    status, text = _call("GET", f"/api/documents/jobs/{job_id}/stream", token, timeout=3600, raw=True)
    if status != 200:
        print(f"  ! stream error {status} (job keeps running server-side)")
        return
    _print_sse(text)


def summary(tok: dict[str, str], users: list[dict]) -> None:
    o = _ok("GET", "/api/overview", tok["admin"])
    print("\n=== Seeded ===")
    print(f"  unified assets : {o.get('unified_assets')}")
    print(f"  source records : {o.get('source_records')}")
    print(f"  edges          : {o.get('edges_total')} (operational: {o.get('edges_operational')})")
    print(f"  review open    : {o.get('review_open')}")
    print(f"  log status     : {o['log_status']}")
    print(f"  pending review : {o['pending_review']}   high priority (P1/P2 pending): {o['high_priority']}"
          f"   schedule conflicts: {o['conflicts']}")
    for d in o["recent_decisions"]:
        print(f"  decision       : {d['user']} {d['action']} log #{d['log_id']} ({d['priority']})")
    for role in ("engineer", "manager", "admin"):
        n = _ok("GET", "/api/notifications", tok[role])
        kinds: dict[str, int] = {}
        for i in n["items"]:
            kinds[i["kind"]] = kinds.get(i["kind"], 0) + 1
        print(f"  notifications  : {role:<8} {n['count']}  {kinds}")
    print("\n  Demo logins (LOCAL ONLY - never reuse these passwords elsewhere):")
    for u in users:
        print(f"    {u['role']:<8} {u['email']:<22} {u['password']}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset-only", action="store_true", help="wipe data, seed nothing")
    ap.add_argument("--pdf", default=None, help="a PDF file OR folder to also ingest")
    ap.add_argument("--no-connectors", action="store_true", help="skip connector seeding")
    args = ap.parse_args()

    dsn = _load_env()
    if not is_local(dsn):
        print("! DATABASE_URL does not point at localhost/127.0.0.1. This script wipes all data,"
              " including the decision audit, and writes demo passwords. Refusing to run.")
        sys.exit(1)

    print("=== Clearing ALL data ===")
    asyncio.run(clear_all(dsn))

    if args.reset_only:
        print("\nReset complete (no seed).")
        return

    if not _check_backend():
        sys.exit(1)

    data = json.loads((HERE / "demo_logs.json").read_text())
    print("\n=== Demo users (LOCAL ONLY) ===")
    asyncio.run(upsert_users(dsn, data["users"]))
    tok = {u["role"]: login(u["email"], u["password"]) for u in data["users"]}
    for u in data["users"]:
        print(f"  {u['role']:<8} {u['email']}")

    if args.no_connectors:
        print("\n! --no-connectors: P-101 logs will not match the asset register.")
    else:
        print("\n=== Seeding demo connectors ===")
        seed_connectors(tok["admin"])

    print("\n=== Seeding maintenance logs ===")
    seed_maintenance(tok, data)

    if args.pdf:
        seed_pdf(args.pdf, tok["admin"])

    summary(tok, data["users"])
    print("\nDone. Open the app and follow demo/DEMO_SCRIPT.md.")


if __name__ == "__main__":
    main()
