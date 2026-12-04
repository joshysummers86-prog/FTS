#!/usr/bin/env python3
"""
F.T.S. PUBLIC DATABASE — GitHub-backed
=======================================
No server to keep running. The database IS a git repository.

HOW IT WORKS
  The app cannot hold a GitHub token safely — anyone can decompile an APK and pull a token out.
  So the app never writes to GitHub. Instead:

    1. The app POSTs sightings to a GitHub **repository_dispatch** webhook, authenticated with a
       fine-grained token that can ONLY trigger workflows on one repo, nothing else.
    2. A GitHub Action receives that dispatch and commits the sightings to `data/sightings.jsonl`.
    3. Reading is public: raw.githubusercontent.com, no token, no rate limit worth worrying about,
       and it is CDN-cached so it scales for free.

  Cost: commits are append-only JSON lines, so the repo stays small and every change is auditable
  in the git history — which is a genuine advantage over a live database.

THE HONEST TRADE-OFFS (read before deciding)
  * A GitHub token in the APK is extractable. Scope it to `contents:read` + `actions:write` on
    the ONE repo and accept that the worst case is someone spamming your dataset. They cannot
    delete it — they have no write access — and the Action can rate-limit and dedupe.
  * GitHub Actions scheduled workflows are disabled after ~60 days of repo inactivity on public
    repos. If you go weeks without a commit the automation stops. Any commit wakes it.
  * Aggregation (corroboration counts, "confirmed" sites) is computed by the Action, not on read,
    because doing it client-side over a growing file gets slow.
  * Reads are cached by the CDN for minutes, so a brand-new sighting is not instantly visible.
    That is acceptable for this data and much cheaper than a server.
"""
import base64
import re
import json
import os
import time
from datetime import datetime, timezone

import requests

GH_API = "https://api.github.com"

# set by the workflow
TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")          # owner/name
EVENT_PATH = os.environ.get("GITHUB_EVENT_PATH", "")

DATA_DIR = "data"
SIGHTINGS = f"{DATA_DIR}/sightings.jsonl"
DEVICES = f"{DATA_DIR}/devices.json"
SITES = f"{DATA_DIR}/sites.json"
STATS = f"{DATA_DIR}/stats.json"

COORD_GRID = float(os.environ.get("FTS_COORD_GRID", "0.001"))
CONFIRM_MIN = int(os.environ.get("FTS_CONFIRM_MIN", "3"))
MAX_NEW_SIGHTINGS = int(os.environ.get("FTS_MAX_PER_RUN", "5000"))
VALID_CATEGORIES = {"NAMED_UNIT", "DRONE", "OUI", "SSID_PATTERN", "PERSISTENT_HIDDEN"}


# ---------------------------------------------------------------- github plumbing

def gh_headers() -> dict:
    return {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def get_file(path: str) -> tuple[str, str | None]:
    """Return (content, sha) or ("", None) if absent."""
    r = requests.get(f"{GH_API}/repos/{REPO}/contents/{path}", headers=gh_headers(), timeout=30)
    if r.status_code == 404:
        return "", None
    r.raise_for_status()
    j = r.json()
    return base64.b64decode(j["content"]).decode(), j["sha"]


def put_file(path: str, content: str, sha: str | None, message: str) -> bool:
    body = {
        "message": message,
        "content": base64.b64encode(content.encode()).decode(),
    }
    if sha:
        body["sha"] = sha
    r = requests.put(f"{GH_API}/repos/{REPO}/contents/{path}", headers=gh_headers(), json=body, timeout=30)
    if r.status_code in (200, 201):
        return True
    print(f"  PUT {path} failed: {r.status_code} {r.text[:200]}")
    return False


# ---------------------------------------------------------------- ingest

def snap(v: float) -> int:
    return int(round(v / COORD_GRID))


def unsnap(cell: int) -> float:
    return round(cell * COORD_GRID, 6)


def load_event_submissions() -> list[dict]:
    """A repository_dispatch carries client_payload with the observations."""
    # the workflow stages the payload to a file; fall back to the raw event
    try:
        import json as _json
        staged = _json.load(open("/tmp/fts_dispatch.json"))
        if staged:
            obs = staged.get("observations") or []
            return obs if isinstance(obs, list) else []
    except (OSError, ValueError):
        pass
    if not EVENT_PATH or not os.path.exists(EVENT_PATH):
        return []
    try:
        ev = json.load(open(EVENT_PATH))
    except (OSError, ValueError):
        return []
    payload = ev.get("client_payload") or {}
    obs = payload.get("observations") or []
    return obs if isinstance(obs, list) else []


def clean(obs: list[dict]) -> tuple[list[str], list[str]]:
    """Validate and shape each observation. Returns (accepted_lines, reasons)."""
    accepted, reasons = [], []
    now = int(time.time())
    for o in obs[:MAX_NEW_SIGHTINGS]:
        try:
            dev = str(o.get("device_id", "")).lower().strip()
            cat = str(o.get("category", "")).upper().strip()
            lat, lon = float(o.get("lat")), float(o.get("lon"))
            t = int(o.get("seen_at") or now)
        except (TypeError, ValueError):
            reasons.append(f"malformed: {str(o)[:60]}")
            continue

        if cat not in VALID_CATEGORIES:
            reasons.append(f"{dev}: category {cat} not accepted")
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            reasons.append(f"{dev}: coordinates out of range")
            continue
        if t > now + 3600 or t < now - 10 * 365 * 86400:
            reasons.append(f"{dev}: timestamp implausible")
            continue
        if not dev:
            reasons.append("missing device_id")
            continue

        rec = {
            "d": dev,
            "l": str(o.get("label", ""))[:80],
            "c": cat,
            "k": str(o.get("kind", ""))[:8],
            "v": str(o.get("vendor", ""))[:60],
            "g": [snap(lat), snap(lon)],
            "t": t,
            "r": int(o.get("rssi") or 0),
            "by": str(o.get("contributor", ""))[:32],
        }
        accepted.append(json.dumps(rec, separators=(",", ":")))
    return accepted, reasons


# ---------------------------------------------------------------- aggregate

def aggregate(all_lines: list[str]) -> tuple[dict, dict, dict]:
    """Compute devices, sites and stats from the full sighting log."""
    now = int(time.time())
    window = 90 * 86400

    devices: dict[str, dict] = {}
    sites: dict[str, dict] = {}
    contributors = set()
    malformed = 0

    for line in all_lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            dev = rec["d"]
            g = rec["g"]
            t = rec["t"]
        except (ValueError, KeyError, TypeError):
            malformed += 1
            continue

        d = devices.setdefault(dev, {
            "device_id": dev, "label": rec.get("l", ""), "category": rec.get("c", ""),
            "vendor": rec.get("v", ""), "first_seen": t, "last_seen": t, "reports": 0,
        })
        d["reports"] += 1
        d["first_seen"] = min(d["first_seen"], t)
        d["last_seen"] = max(d["last_seen"], t)
        if rec.get("l"):
            d["label"] = rec["l"]

        key = f"{dev}|{g[0]}|{g[1]}"
        s = sites.setdefault(key, {
            "device_id": dev, "category": rec.get("c", ""), "lat_grid": g[0], "lon_grid": g[1],
            "reports": 0, "contributors": set(), "first_seen": t, "last_seen": t,
        })
        s["reports"] += 1
        if rec.get("by"):
            s["contributors"].add(rec["by"])
            contributors.add(rec["by"])
        s["first_seen"] = min(s["first_seen"], t)
        s["last_seen"] = max(s["last_seen"], t)

    # serialise sets and add corroboration
    site_list = []
    for s in sites.values():
        n = len(s["contributors"])
        site_list.append({
            "device_id": s["device_id"], "category": s["category"],
            "lat": unsnap(s["lat_grid"]), "lon": unsnap(s["lon_grid"]),
            "reports": s["reports"], "contributors": n,
            "confirmed": (CONFIRM_MIN == 0) or (n >= CONFIRM_MIN),
            "first_seen": datetime.fromtimestamp(s["first_seen"], timezone.utc).isoformat(),
            "last_seen": datetime.fromtimestamp(s["last_seen"], timezone.utc).isoformat(),
        })
    site_list.sort(key=lambda x: -x["reports"])

    stats = {
        "devices": len(devices),
        "sightings": len(all_lines),
        "contributors": len(contributors),
        "places": len(sites),
        "malformed_records": malformed,
        "coord_precision_m": int(COORD_GRID * 111_000),
        "confirm_threshold": CONFIRM_MIN,
        "updated": datetime.now(timezone.utc).isoformat(),
    }
    return devices, {"sites": site_list}, stats




# ---------------------------------------------------------------- issue submissions
#
# An issue carries no token, no account setup and no concept of a "contributor id" the app can
# trust. So the identity is derived from the ISSUE AUTHOR: one GitHub account, one contributor.
# That is weaker than a device-held key (a person could make several accounts) but it is the only
# thing available without asking a stranger to mint a token before they can share a sighting, and
# it still means three different people are needed to confirm a device.
#
# The body is free text pasted from the app: one "key: value" per line.

_KEY_ALIASES = {
    "mac": "device_id", "device": "device_id", "device_id": "device_id",
    "label": "label", "name": "label",
    "category": "category", "cat": "category",
    "kind": "kind", "type": "kind",
    "lat": "lat", "latitude": "lat",
    "lon": "lon", "lng": "lon", "longitude": "lon",
    "when": "seen_at", "seen": "seen_at", "time": "seen_at", "seen_at": "seen_at",
    "rssi": "rssi", "signal": "rssi",
    "place": "place", "where": "place",
}


def parse_issue_body(body: str) -> dict | None:
    """Turn a pasted sighting block into an observation, or None if it is unusable."""
    if not body:
        return None
    fields: dict[str, str] = {}
    for raw in body.splitlines():
        line = raw.strip()
        # skip markdown noise, comments, checkboxes and the template scaffolding
        if not line or line.startswith("#") or line.startswith(">") or line.startswith("<!--"):
            continue
        if line.startswith("- [") or line.startswith("```"):
            continue
        m = re.match(r"^([A-Za-z_ ]{2,20})\s*:\s*(.+?)\s*$", line)
        if not m:
            continue
        key = m.group(1).strip().lower().replace(" ", "_")
        key = _KEY_ALIASES.get(key, key)
        fields[key] = m.group(2).strip()

    dev = fields.get("device_id", "").lower()
    if not dev:
        return None
    try:
        lat = float(fields.get("lat", ""))
        lon = float(fields.get("lon", ""))
    except ValueError:
        return None

    seen_at = None
    when = fields.get("seen_at")
    if when:
        for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(when, fmt)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                seen_at = int(dt.timestamp())
                break
            except ValueError:
                continue

    obs = {
        "device_id": dev,
        "label": fields.get("label", "")[:80],
        "category": (fields.get("category") or "NAMED_UNIT").upper(),
        "kind": (fields.get("kind") or "wifi").lower()[:12],
        "lat": lat,
        "lon": lon,
        "seen_at": seen_at,
    }
    if fields.get("rssi"):
        try:
            obs["rssi"] = int(fields["rssi"])
        except ValueError:
            pass
    if fields.get("place"):
        obs["place"] = fields["place"][:80]
    return obs


def load_issue_submission() -> tuple[list[dict], str]:
    """
    Build an observation from an issue event.
    Returns (observations, verdict-line) — the verdict is posted back on the issue.
    """
    # The workflow writes the issue body to a file: a multi-line value cannot travel through an
    # env: block in GitHub Actions. Fall back to env for local testing.
    body = ""
    for path in ("/tmp/fts_issue_body.txt",):
        try:
            body = open(path).read()
            break
        except OSError:
            continue
    if not body:
        body = os.environ.get("FTS_ISSUE_BODY", "")
    author = os.environ.get("FTS_ISSUE_AUTHOR", "").strip()
    title = ""
    try:
        title = open("/tmp/fts_issue_title.txt").read()
    except OSError:
        title = os.environ.get("FTS_ISSUE_TITLE", "")

    obs = parse_issue_body(body)
    if obs is None:
        return [], ("Could not read a sighting from this issue.\n\n"
                    "The block needs at least `mac`, `lat` and `lon`, one per line, "
                    "in the form the FTS app copies from the DATA tab.")

    if not author:
        return [], "No issue author found, so this cannot be attributed. Not imported."

    # The contributor id is derived from the GitHub account, never the raw login, so the public
    # data does not publish who submitted what.
    import hashlib
    obs["contributor"] = "gh-" + hashlib.sha256(author.lower().encode()).hexdigest()[:16]
    obs["via"] = "issue"
    if title and not obs.get("label"):
        obs["label"] = title.replace("[sighting]", "").strip()[:80]

    return [obs], ""


# ---------------------------------------------------------------- main

def main():
    if not TOKEN or not REPO:
        raise SystemExit("GITHUB_TOKEN and GITHUB_REPOSITORY must be set (the Action provides both)")

    mode = os.environ.get("FTS_MODE", "").strip().lower()
    verdict = ""

    print(f"repo {REPO}  mode={mode or 'dispatch'}")

    if mode == "issue":
        obs, verdict = load_issue_submission()
        if verdict:
            # write it for the workflow to post back on the issue
            try:
                with open("/tmp/fts_issue_verdict", "w") as fh:
                    fh.write(verdict)
            except OSError:
                pass
            print("issue rejected:", verdict.splitlines()[0])
            obs = []
    elif mode == "aggregate":
        obs = []
    else:
        obs = load_event_submissions()

    print(f"observations received: {len(obs)}")

    accepted, reasons = clean(obs)
    print(f"accepted {len(accepted)}, rejected {len(reasons)}")
    for r in reasons[:10]:
        print("  -", r)

    existing, sha = get_file(SIGHTINGS)
    lines = existing.splitlines() if existing else []
    print(f"existing sightings on disk: {len(lines)}")

    if accepted:
        merged = "\n".join(lines + accepted) + "\n"
        if put_file(SIGHTINGS, merged, sha, f"data: +{len(accepted)} sightings"):
            print(f"committed {len(accepted)} new sightings")
            lines = merged.splitlines()
        else:
            print("commit failed — aggregates not updated")
            return 1

    # always recompute so the published JSON matches the log
    devices, sites, stats = aggregate(lines)

    for path, obj in ((DEVICES, {"devices": list(devices.values())}), (SITES, sites), (STATS, stats)):
        cur, csha = get_file(path)
        new = json.dumps(obj, indent=1, sort_keys=True)
        if cur.strip() != new.strip():
            put_file(path, new, csha, f"data: refresh {os.path.basename(path)}")
            print(f"updated {path}")
        else:
            print(f"{path} unchanged")

    print(f"done — {stats['devices']} devices, {stats['sightings']} sightings, "
          f"{stats['contributors']} contributors, {stats['places']} places")

    if mode == "issue" and accepted:
        try:
            with open("/tmp/fts_issue_verdict", "w") as fh:
                fh.write(
                    "Imported. Thank you.\n\n"
                    f"Database now holds **{stats['devices']}** device(s) from "
                    f"**{stats['contributors']}** contributor(s) across "
                    f"**{stats['places']}** place(s).\n\n"
                    "A device is shown as confirmed once 3 independent people report it near the "
                    "same place. One report is a claim; three is evidence."
                )
        except OSError:
            pass
    elif mode == "issue" and not accepted:
        try:
            with open("/tmp/fts_issue_verdict", "w") as fh:
                fh.write("Nothing imported from this issue. " +
                         (reasons[0] if reasons else "No usable sighting found."))
        except OSError:
            pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
