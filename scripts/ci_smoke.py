#!/usr/bin/env python3
"""
End-to-end smoke test against a running stack (`docker compose up -d --build`).

Used by .github/workflows/ci.yml on every pull request -- including the ones
Renovate opens -- so a dependency bump that breaks the real containers
(receiver won't start, portal can't talk to Postgres, an init script fails on
a new TimescaleDB image, a dashboard query errors on a new Grafana/Postgres)
fails the PR before it's merged, instead of after Portainer redeploys it.

You can also run it by hand against a local stack:

    docker compose up -d --build
    pip install msgpack
    python scripts/ci_smoke.py

It writes a throwaway device (serial CI-SMOKE-0001) into whatever database it
points at, so don't aim it at your real deployment.

Needs only the stdlib plus msgpack, and `docker` on PATH (it runs psql inside
the curb-timescaledb container rather than needing a Postgres client here).
"""

import base64
import json
import os
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone
from pathlib import Path

import msgpack

ROOT = Path(__file__).resolve().parent.parent

RECEIVER = f"http://localhost:{os.environ.get('CURB_RECEIVER_PORT', '8080')}"
PORTAL = f"http://localhost:{os.environ.get('CURB_CONFIG_PORTAL_PORT', '8082')}"
GRAFANA = f"http://localhost:{os.environ.get('GRAFANA_PORT', '3000')}"
DB_CONTAINER = os.environ.get("DB_CONTAINER", "curb-timescaledb")
POSTGRES_DB = os.environ.get("POSTGRES_DB", "curb")
POSTGRES_USER = os.environ.get("POSTGRES_USER", "curb")
PORTAL_DB_PASSWORD = os.environ["PORTAL_DB_PASSWORD"]
GRAFANA_ADMIN_PASSWORD = os.environ["GRAFANA_ADMIN_PASSWORD"]

SERIAL = "CI-SMOKE-0001"
PRICE_PER_1000KWH = 150


# --- helpers -------------------------------------------------------------------

def step(msg):
    print(f"\n== {msg}", flush=True)


def fail(msg):
    print(f"FAIL: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def http(method, url, body=None, headers=None, auth=None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    if auth:
        token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    # Don't follow redirects -- the portal's POST /save answers 302 and we
    # want to see that, not the page it points to.
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=15) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def wait_for(name, url, timeout=180):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            status, _ = http("GET", url)
            if status == 200:
                print(f"{name} is up ({url})")
                return
            last = f"HTTP {status}"
        except Exception as exc:  # connection refused while starting, etc.
            last = repr(exc)
        time.sleep(3)
    fail(f"{name} never came up at {url} (last: {last})")


def psql(sql, user=POSTGRES_USER, password=None, expect_error=False):
    """Run SQL inside the DB container; returns stdout (unaligned, tuples only)."""
    cmd = ["docker", "exec"]
    if password is not None:
        cmd += ["-e", f"PGPASSWORD={password}"]
    cmd += [DB_CONTAINER, "psql", "-v", "ON_ERROR_STOP=1", "-At", "-F", "|",
            "-U", user, "-d", POSTGRES_DB, "-c", sql]
    if password is not None:
        # Force a password-authenticated TCP connection so we're really
        # testing the restricted role's login, not local trust auth.
        cmd[cmd.index("-U"):cmd.index("-U")] = ["-h", "127.0.0.1"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if expect_error:
        if r.returncode == 0:
            fail(f"expected this to be refused, but it succeeded:\n  {sql}\n  as {user}")
        return r.stderr
    if r.returncode != 0:
        fail(f"psql failed:\n  {sql}\n{r.stderr}")
    return r.stdout.strip()


def encode_like_device(payload):
    compressed = zlib.compress(msgpack.packb(payload))
    return compressed + struct.pack(">I", zlib.crc32(compressed) & 0xFFFFFFFF)


def substitute_grafana(sql, circuit):
    """Expand the handful of Grafana macros/variables our dashboards use."""
    for col in ("cs.time", "time"):
        sql = sql.replace(f"$__timeFilter({col})", f"{col} > now() - interval '1 day'")
    return (sql.replace("${circuit:raw}", circuit)
               .replace("${price_per_1000kwh}", str(PRICE_PER_1000KWH))
               .replace("$serial", SERIAL))


# --- the test ------------------------------------------------------------------

def main():
    step("Waiting for services")
    wait_for("receiver", f"{RECEIVER}/healthz")
    wait_for("config-portal", f"{PORTAL}/")
    wait_for("grafana", f"{GRAFANA}/api/health")

    step("Posting samples the way a Curb hub does")
    now = int(time.time())
    # Three samples 5 minutes apart, so each one after the first contributes
    # a full (capped) 300-second interval to the kWh math.
    stamps = [now - 600, now - 300, now]
    samples = [{
        "t": t, "p": 300,
        "g": [{
            "t": 1.2, "f": 60.0, "tg": 1.1, "v": 121.5, "ts": 1.1,
            "c": [
                {"i": 5.0, "w": 600.0, "var": 40.0, "p": 0.98},   # G0 C0
                "none",                                           # empty clamp slot
                {"i": 0.5, "w": -50.0, "var": 0.0, "p": 0.9},     # G0 C2, clamp backwards
            ],
        }],
    } for t in stamps]
    status, body = http(
        "POST", f"{RECEIVER}/v3/samples/{SERIAL}",
        body=encode_like_device({"h": "ci-hub", "s": samples}),
        auth=(SERIAL, "ci-secret"),
    )
    if status != 200 or json.loads(body) != {"messages": 0}:
        fail(f"receiver answered {status}: {body!r}")
    print("receiver accepted samples")

    status, _ = http("POST", f"{RECEIVER}/v3/diagnostics/{SERIAL}",
                     body=encode_like_device({"uptime": 1}), auth=(SERIAL, "ci-secret"))
    if status != 200:
        fail(f"diagnostics answered {status}")

    step("Checking the database")
    n = psql(f"SELECT count(*) FROM circuit_samples WHERE serial_number = '{SERIAL}'")
    if n != "6":
        fail(f"expected 6 circuit_samples rows (3 samples x 2 populated clamps), got {n}")
    n = psql(f"SELECT count(*) FROM group_samples WHERE serial_number = '{SERIAL}'")
    if n != "3":
        fail(f"expected 3 group_samples rows, got {n}")
    discovered = psql(
        f"SELECT group_idx || '_' || circuit_idx FROM circuit_config "
        f"WHERE serial_number = '{SERIAL}' ORDER BY 1"
    ).splitlines()
    if discovered != ["0_0", "0_2"]:
        fail(f"auto-discovery trigger should have registered 0_0 and 0_2, got {discovered}")
    print("samples stored, circuits auto-discovered:", discovered)

    step("Config portal: list + save")
    status, body = http("GET", f"{PORTAL}/")
    if status != 200 or SERIAL.encode() not in body:
        fail(f"portal index didn't list {SERIAL} (HTTP {status})")

    def save(circuit_idx, **fields):
        form = {"serial_number": SERIAL, "group_idx": "0", "circuit_idx": str(circuit_idx), **fields}
        return http("POST", f"{PORTAL}/save", body=urllib.parse.urlencode(form).encode(),
                    headers={"Content-Type": "application/x-www-form-urlencoded"})

    status, _ = save(0, label="CI Water Heater", breaker_amps="20", is_240v_single_clamp="on")
    if status != 302:
        fail(f"portal save answered {status}, expected a 302 back to the list")
    status, _ = save(2, label="CI Backwards Clamp", invert_display="on")
    if status != 302:
        fail(f"portal save answered {status}")
    status, _ = save(0, breaker_amps="-5")
    if status != 400:
        fail(f"portal accepted a negative breaker size (HTTP {status})")

    row = psql(
        f"SELECT label, breaker_amps, invert_display, is_240v_single_clamp FROM circuit_config "
        f"WHERE serial_number = '{SERIAL}' AND group_idx = 0 AND circuit_idx = 0"
    )
    if row != "CI Water Heater|20|f|t":
        fail(f"portal save didn't land as expected, row is {row!r}")
    print("portal saved:", row)

    step("Restricted circuit_portal role can't reach beyond its columns")
    as_portal = {"user": "circuit_portal", "password": PORTAL_DB_PASSWORD}
    psql("SELECT count(*) FROM circuit_config", **as_portal)  # allowed
    for forbidden in (
        "SELECT count(*) FROM circuit_samples",
        "SELECT count(*) FROM devices",
        f"DELETE FROM circuit_config WHERE serial_number = '{SERIAL}'",
        f"UPDATE circuit_config SET first_seen_at = now() WHERE serial_number = '{SERIAL}'",
        f"INSERT INTO circuit_config (serial_number, group_idx, circuit_idx) VALUES ('{SERIAL}', 9, 9)",
    ):
        err = psql(forbidden, expect_error=True, **as_portal)
        if "permission denied" not in err:
            fail(f"expected 'permission denied' for {forbidden!r}, got: {err}")
    print("all out-of-scope statements refused by Postgres")

    step("Grafana provisioned the datasource and both dashboards")
    admin = ("admin", GRAFANA_ADMIN_PASSWORD)
    status, body = http("GET", f"{GRAFANA}/api/datasources/uid/timescale/health", auth=admin)
    if status != 200:
        fail(f"Timescale datasource health check answered {status}: {body[:300]!r}")
    dashboards = {}
    for uid in ("curb-overview", "curb-circuit-detail"):
        status, body = http("GET", f"{GRAFANA}/api/dashboards/uid/{uid}", auth=admin)
        if status != 200:
            fail(f"dashboard {uid} not provisioned (HTTP {status})")
        dashboards[uid] = json.loads(body)["dashboard"]
    print("datasource healthy, dashboards present:", list(dashboards))

    step("Every dashboard query runs against the real schema")
    for uid, dash in dashboards.items():
        queries = [("var " + v["name"], v["query"]) for v in dash.get("templating", {}).get("list", [])
                   if v.get("type") == "query" and isinstance(v.get("query"), str)]
        queries += [(f"panel {p['id']} ({p.get('title', '')})", t["rawSql"])
                    for p in dash.get("panels", []) for t in p.get("targets", []) if t.get("rawSql")]
        for name, sql in queries:
            out = psql(substitute_grafana(sql, circuit="0_0"))
            print(f"  ok  {uid} / {name}: {len(out.splitlines())} row(s)")

    step("Dashboard math: invert + 240V doubling + kWh + cost")
    detail = dashboards["curb-circuit-detail"]
    today_sql = next(t["rawSql"] for p in detail["panels"] if p["id"] == 8 for t in p["targets"])
    rows = {r.split("|")[0]: r.split("|")[1:] for r in
            psql(substitute_grafana(today_sql, circuit="0_0")).splitlines()}

    # Only samples since UTC midnight count toward "today", so work out what
    # should be included rather than assume (this can run just after midnight).
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    todays = [t for t in stamps if t >= midnight]
    seconds = sum(min(b - a, 300) for a, b in zip(todays, todays[1:]))

    for label, raw_watts, factor in (("CI Water Heater", 600.0, 2), ("CI Backwards Clamp", -50.0, -1)):
        expected_kwh = raw_watts * factor * seconds / 3600 / 1000
        expected_cost = expected_kwh * PRICE_PER_1000KWH / 1000
        if label not in rows:
            fail(f"'{label}' missing from today's cost table: {rows}")
        kwh, cost = (float(x) for x in rows[label])
        if abs(kwh - round(expected_kwh, 3)) > 1e-9 or abs(cost - round(expected_cost, 2)) > 1e-9:
            fail(f"{label}: expected {expected_kwh:.3f} kWh / ${expected_cost:.2f}, "
                 f"dashboard computed {kwh} kWh / ${cost}")
        print(f"  ok  {label}: {kwh} kWh, ${cost}")

    print("\nAll smoke checks passed.")


if __name__ == "__main__":
    main()
