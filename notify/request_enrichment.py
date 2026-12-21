#!/usr/bin/env python3
"""Ask the private side to tier-2 enrich any finding that has been alerted but
not yet enriched. Batched requests use the saved state when a private worker
is available, with repository_dispatch as fallback. No-op without PRIVATE_REPO_PAT.

`enrich_requested` is the only thing stopping the same finding being dispatched
every ten minutes forever, and it only survives if the state is pushed. So the
push result is checked, not discarded: a lost push is reported as a re-dispatch
that WILL happen, and the exit code goes non-zero.
"""
import json, os, pathlib, sys, time, urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(1, str(ROOT))
try:                              # public Actions logs: no finding ids, no counts
    from privlog import private_print
except ImportError:
    sys.path.insert(1, str(ROOT))
    from notify.privlog import private_print
STATE = ROOT / "alerts" / "state.json"
TARGET = "Agentic-Po/moca-ledger-private"


def worker_available(pat, now):
    """Trust only a valid private receipt. Never log its contents or read errors."""
    url = f"https://api.github.com/repos/{TARGET}/contents/state/enrichment-runner.json?ref=main"
    try:
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {pat}", "Accept": "application/vnd.github.raw+json",
            "Cache-Control": "no-cache",
        })
        with urllib.request.urlopen(req, timeout=10) as response:
            raw = response.read(16_385)
        if len(raw) > 16_384:
            return False
        receipt = json.loads(raw)
        if receipt["mode"] != "gcp" or receipt["phase"] not in ("idle", "running", "delivery"):
            return False
        started, completed, until, fresh_for = (
            receipt[key] for key in ("started", "completed", "until", "fresh_for")
        )
        if any(type(t) is not int or t < 0 for t in (started, completed, until, fresh_for)):
            return False
        if fresh_for == 0 or max(started, completed) > now:
            return False
        return ((completed > 0 and now - completed < fresh_for)
                or (receipt["phase"] != "idle" and 0 < started <= now < until))
    except Exception:
        return False


def dispatch(finding_id, pat, target=TARGET):
    """repository_dispatch one finding. Returns (ok, detail) — never swallows."""
    body = json.dumps({"event_type": "finding",
                       "client_payload": {"finding_id": finding_id}}).encode()
    req = urllib.request.Request(f"https://api.github.com/repos/{target}/dispatches", data=body,
                                 headers={"Authorization": f"Bearer {pat}",
                                          "Accept": "application/vnd.github+json",
                                          "Content-Type": "application/json"})
    try:
        r = urllib.request.urlopen(req, timeout=20)
        code = getattr(r, "status", None) or r.getcode()
        return (code in (200, 202, 204)), f"http {code}"
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:60]}"


def pending(state, now=None):
    if state.get("triage_version"):
        from notify.triage import stamp
        now = time.time() if now is None else now
        return [f for f in (state.get("open") or {}).values()
                if f.get("needs_triage") and (not f.get("triage_requested")
                    or now - max(stamp(f.get("triage_ts")), stamp(state.get("private_dispatch_at"))) >= 3600)
                and f.get("status") not in ("closed", "archived") and f.get("id")]
    return [f for f in (state.get("open") or {}).values()
            if f.get("tier") in ("page", "notify") and not f.get("pending_send")
            and f.get("ack_by") != "go-live-seed" and not f.get("enrich_requested") and f.get("id")]


def main():
    pat = os.environ.get("PRIVATE_REPO_PAT")
    s = json.loads(STATE.read_text()) if STATE.exists() else {}
    now = time.time()
    todo = pending(s, now)
    triage = bool(s.get("triage_version"))
    elapsed = now - float(s.get("private_dispatch_at") or 0)
    maintenance = triage and elapsed >= 3600
    urgent = any(not f.get("triage_requested") and (f.get("signal") in {"S-X", "4b", "S-C"}
                 or (f.get("tier") == "page" and not f.get("shadow_of"))) for f in todo)
    if triage and elapsed < 50 * 60 and not urgent:
        private_print("enrichment: batch cooldown", public="enrichment: ok"); return 0
    if not todo and not maintenance:
        private_print("enrichment: nothing to request", public="enrichment: ok"); return 0
    if not pat:
        private_print(f"enrichment: {len(todo)} pending, no PAT — private side will pick them up when its scheduled job runs",
                      public="enrichment: no PAT — the private side has a scheduled safety net")
        return 0
    sent, failed = 0, 0
    batch = todo if triage else todo[:10]
    state_only = triage and worker_available(pat, now)
    for f in ((batch[:1] or [{}]) if triage else batch):
        # Both paths must publish the wake timestamp and the same request flags.
        ok, detail = (True, "") if state_only else dispatch("" if triage else f["id"], pat)
        if ok:
            if triage:
                for candidate in batch:
                    candidate["triage_requested"] = True
                s["private_dispatch_at"] = now
                sent += 1
            else:
                f["enrich_requested"] = True; sent += 1
        else:
            failed += 1
            private_print(f"enrichment: dispatch failed for {f.get('id', 'maintenance')} ({detail})")
    STATE.write_text(json.dumps(s, indent=1))
    rc = 0
    if sent:
        # Persist immediately. This step runs after the state was already saved, so
        # without this push the flag is erased by the next pull() and every run
        # re-dispatches the same findings, silently, forever.
        pushed = False
        try:
            sys.path.insert(0, str(ROOT))
            from notify.state_sync import push as push_state
            pushed = bool(push_state())
        except Exception as e:
            private_print(f"enrichment: could not persist flags ({type(e).__name__})")
        if not pushed:
            private_print(f"enrichment: STATE PUSH FAILED — the enrich_requested flag for {sent} finding(s) "
                          f"is NOT persisted and the next run WILL re-dispatch them",
                          public="enrichment: STATE PUSH FAILED — flags not persisted")
            rc = 1
    if failed:
        rc = 1
    private_print(f"enrichment: requested {sent}, failed {failed}, still pending {max(0, len(todo) - sent)}",
                  public="enrichment: ok" if not rc else "enrichment: failed")
    return rc


if __name__ == "__main__": sys.exit(main())
