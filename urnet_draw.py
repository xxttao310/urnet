#!/usr/bin/env python3
"""
urnet_draw.py — URnetwork US residential auto-draw machine (gate-pipeline pattern).

One run:
  1. Read the account's current proxies (GET /network/proxies) and the kept
     state (state.json, committed to the repo like gate's data files).
  2. If a kept proxy exists, test it through its own proxy URL *immediately*:
     exit IP, country, ISP/ASN, ip-api proxy/hosting flags, 1 MB speed test.
     Pass -> republish and exit. Fail -> release it (free plan = 1 active
     proxy slot) and fall through to drawing.
  3. Draw loop (<= MAX_DRAWS): create a unique-exit proxy pinned to the US
     country location, test it immediately (a credential left idle died in
     ~70 min in the Nov 2026 manual run), keep the first that passes the
     ruler, release the rest.
  4. Publish data.json + urnet.txt next to this script's out/ dir semantics:
     the workflow commits data.json / urnet.txt / state.json at repo root,
     served by GitHub Pages, same as the gate repo.

Ruler v1 (deliberately conservative, all raw fields are published so the
ruler can be tuned from real draws, exactly like gate v1):
  HARD KICK: exit country != US; ip-api proxy == true AND hosting == true
             (the Nov 2026 fake-residential specimen had both);
             speed < MIN_MBPS on the 1 MB test; proxy dead / no exit IP.
  SOFT (kept, but flagged in data.json): ip-api hosting == true alone,
             proxy == true alone.
Never pays: an `upgrade_required` error stops the run with a clear report.
x402 headers are never sent.

Env:
  URN_JWT            account JWT (GitHub Actions secret; never logged)
  URN_LOCATION_QUERY default "United States"
  MAX_DRAWS          default 3 draws per run
  MIN_MBPS           default 1.0
  STATE_FILE         default state.json (repo root, workflow-committed)
  OUT_DATA           default data.json
  OUT_TXT            default urnet.txt
  DRY_RUN=1          offline self-test with mocked API responses
"""

import json
import os
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timezone

API = "https://api.bringyour.com"


def _clean_jwt(raw):
    """A hand-pasted secret can arrive with a leading 'URN_JWT=' prefix,
    surrounding quotes, or stray whitespace/newlines from the copy source —
    all fatal inside an HTTP header. Strip them; a real JWT is three
    base64url segments and contains no whitespace at all."""
    s = (raw or "").strip().strip('"').strip("'")
    if s.upper().startswith("URN_JWT="):
        s = s[len("URN_JWT="):]
    return "".join(s.split())


JWT = _clean_jwt(os.environ.get("URN_JWT", ""))
LOCATION_QUERY = os.environ.get("URN_LOCATION_QUERY", "United States")
MAX_DRAWS = int(os.environ.get("MAX_DRAWS", "3"))
MIN_MBPS = float(os.environ.get("MIN_MBPS", "1.0"))
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
OUT_DATA = os.environ.get("OUT_DATA", "data.json")
OUT_TXT = os.environ.get("OUT_TXT", "urnet.txt")
# Full credential file (proxy URLs) — written ONLY to the path in OUT_FULL,
# which the workflow routes to a login-gated Actions artifact, never to the
# repo / Pages. Proxy URLs are credentials: anyone holding one can spend
# the account's daily 30 GiB.
OUT_FULL = os.environ.get("OUT_FULL", "")
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"
DIAG = os.environ.get("DIAG", "") == "1"

USER_AGENT = "urnet-draw/1.0 (gate-pattern)"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def api(method, path, body=None, timeout=30):
    """One URnetwork API call. Returns parsed JSON dict ({} on empty body).
    Raises RuntimeError on HTTP errors; plan limits arrive as HTTP 200 with
    an `error` object and are the caller's job to interpret."""
    if DRY_RUN:
        return _mock_api(method, path, body)
    url = API + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + JWT)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", USER_AGENT)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300] if e.fp else ""
        raise RuntimeError(f"HTTP {e.code} on {method} {path}: {detail}")
    except Exception as e:
        raise RuntimeError(f"{method} {path} failed: {e}")
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError(f"non-JSON response on {method} {path}: {raw[:200]}")


# ---------------------------------------------------------------- mocks
_MOCK = {"draws": 0, "proxies": []}


def _mock_api(method, path, body):
    if path == "/network/proxies":
        return {"clients": list(_MOCK["proxies"]),
                "plan": {"pro_features_enforced": True}}
    if path == "/network/find-provider-locations":
        return {"locations": [
            {"location_id": "mock-us-country", "location_type": "country",
             "name": "United States"},
            {"location_id": "mock-nyc", "location_type": "city",
             "name": "New York"}]}
    if path == "/network/auth-client":
        _MOCK["draws"] += 1
        n = _MOCK["draws"]
        # first draw dirty (proxy+hosting), second draw clean
        cid = f"mock-client-{n}"
        proxy = {"client_id": cid,
                 "proxy_client": {
                     "https_proxy_url": f"https://mock{gateway(n)}",
                     "socks_proxy_url": "",
                     "auth_token": "mock-token"},
                 "_mock_exit": "dirty" if n == 1 else "clean"}
        _MOCK["proxies"] = [proxy]
        return {"proxy_config_result": proxy["proxy_client"],
                "client_id": cid, "_proxy": proxy}
    if path == "/network/remove-client":
        _MOCK["proxies"] = [p for p in _MOCK["proxies"]
                            if p.get("client_id") != (body or {}).get("client_id")]
        return {}
    raise RuntimeError(f"mock: unhandled {method} {path}")


def gateway(n):
    return f".example.invalid/{n}"


# ---------------------------------------------------------------- helpers
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def proxy_urls(proxy_row):
    """Pull (https_url, socks_url) out of a /network/proxies row or an
    auth-client result, tolerating the documented field layouts."""
    pc = proxy_row.get("proxy_client") or proxy_row.get("proxy_config_result") or {}
    https_url = pc.get("https_proxy_url") or ""
    socks_url = pc.get("socks_proxy_url") or ""
    if not socks_url and pc.get("proxy_host") and pc.get("socks_proxy_port"):
        token = pc.get("auth_token", "")
        socks_url = f"socks5h://{token}:@{pc['proxy_host']}:{pc['socks_proxy_port']}"
    return https_url, socks_url


def http_through_proxy(proxy_url, url, timeout=25, max_bytes=None):
    """GET url through an https/socks proxy URL using urllib's ProxyHandler
    (http/https proxies only; socks URLs are skipped by caller)."""
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    req = urllib.request.Request(url)
    req.add_header("User-Agent", USER_AGENT)
    started = time.time()
    with opener.open(req, timeout=timeout) as resp:
        body = resp.read(max_bytes) if max_bytes else resp.read()
    return body, time.time() - started


def curl_through_proxy(proxy_url, url, timeout=30):
    """GET url through the proxy via the curl binary. Returns
    (body_bytes, elapsed). Raises RuntimeError on failure."""
    argv = ["curl", "-sS", "--max-time", str(timeout), "-x", proxy_url, url]
    started = time.time()
    rc, out, err = _run_cmd(argv, timeout=timeout + 10)
    if rc != 0:
        raise RuntimeError(f"curl rc={rc}: {err.strip()[:160]}")
    return out.encode(), time.time() - started


def curl_speed(proxy_url, url, timeout=40):
    """Download speed in bytes/sec via curl's own meter."""
    argv = ["curl", "-sS", "--max-time", str(timeout), "-o", "/dev/null",
            "-w", "%{speed_download}", "-x", proxy_url, url]
    rc, out, err = _run_cmd(argv, timeout=timeout + 10)
    if rc != 0:
        raise RuntimeError(f"curl rc={rc}: {err.strip()[:160]}")
    return float(out.strip())


def mini_diag(https_url):
    """Runner-side transport evidence for a proxy no transport could use:
    DNS, raw TCP connect, and a redacted curl -v trace. Published inside
    data.json (public), so every line is scrubbed of the proxy credential
    (the edge host's random subdomain IS the credential -> masked)."""
    parsed = urllib.parse.urlparse(https_url)
    host = parsed.hostname or ""
    port = parsed.port or 7167
    masked = _mask_host(host)
    smap = [(https_url, f"<proxy {masked}:{port}>"), (host, masked)]
    lines = []
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        lines.append("dns: " + ",".join(sorted({i[4][0] for i in infos})))
    except Exception as e:
        lines.append(f"dns FAILED: {e}")
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=15):
            lines.append(f"tcp: OK {time.time() - t0:.2f}s")
    except Exception as e:
        lines.append(f"tcp FAILED {time.time() - t0:.2f}s: {e}")
    rc, _out, err = _run_cmd(["curl", "-sv", "--max-time", "30", "-x",
                              https_url, "https://ipinfo.io/json"],
                             timeout=45)
    trace = [ls.strip() for ls in err.splitlines()
             if ls.strip()[:1] in ("*", ">", "<")]
    lines.append(f"curl rc={rc} trace: " + " | ".join(trace[:18]))
    return _redact("\n".join(lines), smap)[:2400]


def test_proxy(https_url, label):
    """Immediate test of one proxy. Returns a verdict dict:
    {ok, exit_ip, country, isp, org, asn, ipapi_proxy, ipapi_hosting,
     mbps, latency_s, kick_reason, soft_flags}"""
    v = {"label": label, "ok": False, "kick_reason": "", "soft_flags": []}
    if DRY_RUN:
        dirty = "mock1" in https_url or "/1" in https_url
        v.update({"exit_ip": "203.0.113.9" if dirty else "198.51.100.23",
                  "country": "US", "isp": "Mock ISP", "org": "Mock",
                  "asn": "AS64500", "ipapi_proxy": dirty,
                  "ipapi_hosting": dirty, "mbps": 0.4 if dirty else 12.5,
                  "latency_s": 0.4})
        if dirty:
            v["kick_reason"] = "proxy+hosting flagged (mock dirty draw)"
        else:
            v["ok"] = True
        return v
    if not https_url:
        v["kick_reason"] = "no https_proxy_url issued"
        return v
    # 1) exit identity through the proxy. A freshly created edge client can
    # take a while to start accepting connections, and one transport form
    # may be dropped while the other works — so try the HTTPS (CONNECT)
    # target and the plain-HTTP (absolute-form) target, with retries, and
    # fall back to the curl transport when urllib cannot get through at
    # all (runs #3/#4: urllib dropped on every draw; transport unknown).
    errs = []
    for attempt in range(2):
        try:
            body, dt = http_through_proxy(https_url, "https://ipinfo.io/json",
                                          timeout=20)
            info = json.loads(body)
            v["latency_s"] = round(dt, 2)
            v["exit_ip"] = info.get("ip", "")
            v["country"] = (info.get("country") or "").upper()
            v["org"] = info.get("org", "")
            v["city"] = info.get("city", "")
            v["region"] = info.get("region", "")
            v["transport"] = "urllib"
            break
        except Exception as e:
            errs.append(f"https:{e}")
        try:
            body, dt = http_through_proxy(
                https_url, "http://ip-api.com/json/", timeout=15)
            info = json.loads(body)
            v["latency_s"] = round(dt, 2)
            v["exit_ip"] = info.get("query", "")
            v["country"] = (info.get("countryCode") or "").upper()
            v["org"] = info.get("org", "")
            v["city"] = info.get("city", "")
            v["region"] = info.get("regionName", "")
            v["transport"] = "urllib"
            break
        except Exception as e:
            errs.append(f"http:{e}")
        if attempt < 1:
            time.sleep(15)
    if not v.get("exit_ip"):
        for url, kind in (("https://ipinfo.io/json", "ipinfo"),
                          ("http://ip-api.com/json/", "ipapi")):
            try:
                body, dt = curl_through_proxy(https_url, url, timeout=30)
                info = json.loads(body)
                v["latency_s"] = round(dt, 2)
                if kind == "ipinfo":
                    v["exit_ip"] = info.get("ip", "")
                    v["country"] = (info.get("country") or "").upper()
                    v["org"] = info.get("org", "")
                    v["city"] = info.get("city", "")
                    v["region"] = info.get("region", "")
                else:
                    v["exit_ip"] = info.get("query", "")
                    v["country"] = (info.get("countryCode") or "").upper()
                    v["org"] = info.get("org", "")
                    v["city"] = info.get("city", "")
                    v["region"] = info.get("regionName", "")
                v["transport"] = "curl"
                break
            except Exception as e:
                errs.append(f"curl-{kind}:{e}")
    v["attempts"] = len(errs) + 1
    if not v.get("exit_ip"):
        v["kick_reason"] = "proxy unreachable: " + " | ".join(errs)[:280]
        v["diag"] = mini_diag(https_url)
        return v
    if not v["exit_ip"]:
        v["kick_reason"] = "no exit IP returned"
        return v
    # 2) ip-api flags for the exit IP (queried direct, not through proxy)
    try:
        req = urllib.request.Request(
            "http://ip-api.com/json/" + v["exit_ip"] +
            "?fields=status,countryCode,isp,org,as,proxy,hosting")
        req.add_header("User-Agent", USER_AGENT)
        with urllib.request.urlopen(req, timeout=15) as resp:
            ia = json.loads(resp.read())
        v["isp"] = ia.get("isp", "")
        v["asn"] = ia.get("as", "")
        v["ipapi_proxy"] = bool(ia.get("proxy"))
        v["ipapi_hosting"] = bool(ia.get("hosting"))
    except Exception:
        v["ipapi_proxy"] = None
        v["ipapi_hosting"] = None
    # 3) speed: 1 MB from Cloudflare through the proxy (urllib, curl fallback)
    try:
        body, dt = http_through_proxy(
            https_url, "https://speed.cloudflare.com/__down?bytes=1000000",
            timeout=30, max_bytes=1_100_000)
        v["mbps"] = round((len(body) * 8) / max(dt, 0.01) / 1_000_000, 2)
    except Exception as e:
        try:
            bps = curl_speed(
                https_url, "https://speed.cloudflare.com/__down?bytes=1000000",
                timeout=40)
            v["mbps"] = round(bps * 8 / 1_000_000, 2)
            v["speed_transport"] = "curl"
        except Exception:
            v["kick_reason"] = f"speed test failed: {e}"
            return v
    # ruler v1
    if v["country"] != "US":
        v["kick_reason"] = f"exit country {v['country'] or '?'} != US"
    elif v.get("ipapi_proxy") and v.get("ipapi_hosting"):
        v["kick_reason"] = "ip-api proxy+hosting both flagged"
    elif v["mbps"] < MIN_MBPS:
        v["kick_reason"] = f"speed {v['mbps']} Mbps < {MIN_MBPS}"
    else:
        v["ok"] = True
        if v.get("ipapi_proxy"):
            v["soft_flags"].append("ipapi_proxy")
        if v.get("ipapi_hosting"):
            v["soft_flags"].append("ipapi_hosting")
    return v


def find_us_location_id(state):
    if state.get("us_location_id"):
        return state["us_location_id"]
    res = api("POST", "/network/find-provider-locations",
              {"query": LOCATION_QUERY})
    for loc in res.get("locations", []):
        if loc.get("location_type") == "country":
            return loc.get("location_id")
    raise RuntimeError("US country location not found in find-provider-locations")


def create_proxy(location_id):
    # NOTE: unique_exit is a UR Pro feature — on the free plan auth-client
    # refuses it with upgrade_required (verified live 2026-12-06). A plain
    # location-pinned proxy is what the free tier issues.
    body = {"proxy_config": {
        "initial_device_state": {
            "location": {"connect_location_id": {"location_id": location_id}}}}}
    res = api("POST", "/network/auth-client", body)
    err = res.get("error") or {}
    if err:
        if err.get("upgrade_required"):
            raise RuntimeError("UPGRADE_REQUIRED: " + str(err.get("message", err)))
        raise RuntimeError("auth-client error: " + json.dumps(err)[:300])
    result = res.get("proxy_config_result") or {}
    client_id = res.get("client_id") or result.get("client_id") or ""
    https_url, socks_url = proxy_urls(res)
    if not https_url and not socks_url:
        # fall back to the proxies list to find the row we just created
        rows, _plan = list_proxies()
        for row in rows:
            h, s = proxy_urls(row)
            if h or s:
                return row.get("client_id", client_id), h, s
    return client_id, https_url, socks_url


def list_proxies():
    res = api("GET", "/network/proxies")
    return res.get("clients", []), res.get("plan", {})


def release(client_id):
    if not client_id:
        return
    try:
        api("POST", "/network/remove-client", {"client_id": client_id})
    except Exception as e:
        print(f"warn: release {client_id} failed: {e}", file=sys.stderr)


def publish(kept, stats, plan, full=None):
    """kept = exit metadata only (NO proxy URLs — this output is public).
    full = {"https_proxy_url":..., "socks_proxy_url":...} for the
    login-gated artifact file only."""
    data = {"generated_at": now_iso(), "source": "urnetwork",
            "kept": kept, "stats": stats,
            "plan": {"pro_features_enforced": plan.get("pro_features_enforced")}}
    with open(OUT_DATA, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    lines = []
    if kept:
        lines.append(f"# URnetwork US residential — kept node ({data['generated_at']})")
        lines.append(f"# exit {kept.get('exit_ip','')} {kept.get('city','')} "
                     f"{kept.get('region','')} — {kept.get('isp','')} — "
                     f"{kept.get('mbps','')} Mbps")
        lines.append("# full proxy URLs: latest Actions artifact (login required)")
    else:
        lines.append(f"# no passing node this run ({data['generated_at']})")
    with open(OUT_TXT, "w") as f:
        f.write("\n".join(lines) + "\n")
    if OUT_FULL and full:
        flines = []
        if full.get("https_proxy_url"):
            flines.append("https_proxy: " + full["https_proxy_url"])
        if full.get("socks_proxy_url"):
            flines.append("socks_proxy: " + full["socks_proxy_url"])
        with open(OUT_FULL, "w") as f:
            f.write("\n".join(flines) + "\n")


# ---------------------------------------------------------------- diag mode
def _mask_host(host):
    parts = (host or "").split(".")
    if len(parts) > 2:
        parts[0] = "***"
    return ".".join(parts)


def _redact(text, secrets_map):
    for raw, masked in secrets_map:
        if raw:
            text = text.replace(raw, masked)
    return text


def _run_cmd(argv, timeout=60):
    try:
        p = subprocess.run(argv, capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except Exception as e:
        return -1, "", f"<exec failed: {e}>"


def _curl_diag(https_url, url, secrets_map, extra=None, timeout=40):
    argv = ["curl", "-sv", "--max-time", str(timeout), "-x", https_url]
    if extra:
        argv += extra
    argv.append(url)
    rc, out, err = _run_cmd(argv, timeout=timeout + 15)
    body = out.strip()
    if len(body) > 600:
        body = body[:600] + "...<truncated>"
    print(f"$ curl -x <proxy> {url}")
    print(f"  rc={rc} body: {_redact(body, secrets_map)}")
    print("  trace:")
    shown = 0
    for line in err.splitlines():
        ls = line.strip()
        if ls[:1] in ("*", ">", "<") and shown < 45:
            print("   ", _redact(ls, secrets_map))
            shown += 1


def _urllib_diag(https_url):
    try:
        body, dt = http_through_proxy(https_url, "https://ipinfo.io/json",
                                      timeout=25)
        info = json.loads(body)
        print(f"urllib ipinfo: OK in {dt:.2f}s ip={info.get('ip')} "
              f"country={info.get('country')} org={info.get('org')}")
    except Exception as e:
        print(f"urllib ipinfo: FAILED: {e}")


def run_diag():
    print(f"=== urnet diag {now_iso()} ===")
    rc, out, _ = _run_cmd(["curl", "--version"], timeout=15)
    print("curl:", (out.splitlines() or ["?"])[0])
    state = load_state()
    rows, plan = list_proxies()
    print(f"proxies at start: {len(rows)} (strays released first)")
    for row in rows:
        release(row.get("client_id"))
    location_id = find_us_location_id(state)
    client_id, https_url, socks_url = create_proxy(location_id)
    print(f"drawn client: {client_id}")
    if not https_url:
        print("diag: no https_proxy_url issued; aborting")
        release(client_id)
        print("=== diag end ===")
        return 0
    parsed = urllib.parse.urlparse(https_url)
    host = parsed.hostname or ""
    port = parsed.port or 7167
    masked = _mask_host(host)
    secrets_map = [(https_url, f"<proxy {masked}:{port}>"),
                   (socks_url or "", "<socks-url>"), (host, masked)]
    print(f"edge endpoint: {masked}:{port}")
    # DNS
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        ips = sorted({i[4][0] for i in infos})
        print(f"DNS: resolves to {ips}")
    except Exception as e:
        print(f"DNS: FAILED: {e}")
    # raw TCP connect
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=15) as s:
            print(f"TCP connect: OK in {time.time() - t0:.2f}s "
                  f"peer={s.getpeername()}")
            # raw CONNECT probe (plain TCP first, before any TLS)
            try:
                s.sendall(b"CONNECT ipinfo.io:443 HTTP/1.1\r\n"
                          b"Host: ipinfo.io:443\r\n\r\n")
                s.settimeout(15)
                resp = s.recv(300).decode("utf-8", "replace")
                print("raw CONNECT first bytes:",
                      _redact(repr(resp[:200]), secrets_map))
            except Exception as e:
                print(f"raw CONNECT probe: FAILED: {e}")
    except Exception as e:
        print(f"TCP connect: FAILED after {time.time() - t0:.2f}s: {e}")
    if not DRY_RUN:
        print("sleeping 30s (activation wait)")
        time.sleep(30)
    print("--- round 1 ---")
    _curl_diag(https_url, "https://ipinfo.io/json", secrets_map)
    _curl_diag(https_url, "http://ip-api.com/json/", secrets_map)
    _curl_diag(https_url, "https://speed.cloudflare.com/__down?bytes=1000000",
               secrets_map,
               extra=["-o", "/dev/null",
                      "-w", "http=%{http_code} bytes=%{size_download} "
                            "speed_Bps=%{speed_download} "
                            "time=%{time_total}\n"],
               timeout=45)
    _urllib_diag(https_url)
    if not DRY_RUN:
        print("sleeping 60s before round 2")
        time.sleep(60)
    print("--- round 2 ---")
    _curl_diag(https_url, "https://ipinfo.io/json", secrets_map)
    _urllib_diag(https_url)
    release(client_id)
    print("client released")
    print("=== diag end ===")
    return 0


def main():
    if not DRY_RUN and not JWT:
        print("URN_JWT is not set", file=sys.stderr)
        return 2
    if DIAG:
        return run_diag()
    if not DRY_RUN and JWT.count(".") != 2:
        print("warn: URN_JWT does not have the 3-segment JWT shape; "
              "the API will likely refuse it", file=sys.stderr)
    state = load_state()
    stats = {"draws": 0, "kicked": 0, "kept_reused": False, "outcome": "",
             "verdicts": []}
    rows, plan = list_proxies()
    by_id = {r.get("client_id"): r for r in rows}

    def record(v, https_url):
        """Append a verdict to stats for publication in data.json, scrubbed
        of the proxy credential (public file)."""
        host = urllib.parse.urlparse(https_url).hostname or "" if https_url else ""
        smap = [(https_url or "", "<proxy>"), (host, _mask_host(host))]
        stats["verdicts"].append(
            json.loads(_redact(json.dumps(v, ensure_ascii=False), smap)))

    # 1) retest the kept proxy first
    kept_id = state.get("kept_client_id")
    if kept_id and kept_id in by_id:
        https_url, socks_url = proxy_urls(by_id[kept_id])
        v = test_proxy(https_url, "kept")
        print("kept retest:", json.dumps(v, ensure_ascii=False))
        record(v, https_url)
        if v["ok"]:
            kept = dict(state.get("kept", {}))
            kept.update({"client_id": kept_id,
                         "exit_ip": v["exit_ip"], "city": v.get("city", ""),
                         "region": v.get("region", ""), "isp": v.get("isp", ""),
                         "org": v.get("org", ""), "mbps": v["mbps"],
                         "latency_s": v.get("latency_s"),
                         "soft_flags": v["soft_flags"],
                         "last_verified_at": now_iso()})
            state["kept"] = kept
            stats["kept_reused"] = True
            stats["outcome"] = "kept node still passing"
            save_state(state)
            publish(kept, stats, plan,
                    full={"https_proxy_url": https_url,
                          "socks_proxy_url": socks_url})
            return 0
        print("kept node failed the ruler:", v["kick_reason"])
        release(kept_id)
        state.pop("kept_client_id", None)
        state.pop("kept", None)
        rows, plan = list_proxies()
    elif kept_id:
        print("kept client_id no longer in account; drawing fresh")
        state.pop("kept_client_id", None)
        state.pop("kept", None)

    # free the slot of any stray proxies (free plan: 1 active proxy)
    for row in rows:
        release(row.get("client_id"))

    # 2) draw loop
    location_id = find_us_location_id(state)
    state["us_location_id"] = location_id
    for attempt in range(1, MAX_DRAWS + 1):
        stats["draws"] += 1
        try:
            client_id, https_url, socks_url = create_proxy(location_id)
        except RuntimeError as e:
            stats["outcome"] = f"draw {attempt} failed: {e}"
            print(stats["outcome"], file=sys.stderr)
            if "UPGRADE_REQUIRED" in str(e):
                break
            time.sleep(10)
            continue
        print(f"draw {attempt}: client {client_id}")
        if not DRY_RUN:
            # a fresh edge client needs activation time before its edge
            # host accepts connections (run #3: all 3 instant tests were
            # dropped by the remote end)
            time.sleep(30)
        v = test_proxy(https_url, f"draw {attempt}")
        print("verdict:", json.dumps(v, ensure_ascii=False))
        if (not v["ok"] and not DRY_RUN
                and v.get("kick_reason", "").startswith("proxy unreachable")):
            # activation lag is still a live hypothesis: give this same
            # client one more chance after a longer settle before
            # releasing it
            print(f"draw {attempt}: unreachable — settle 60s, retest once")
            time.sleep(60)
            v = test_proxy(https_url, f"draw {attempt} retest")
            print("verdict:", json.dumps(v, ensure_ascii=False))
        record(v, https_url)
        if v["ok"]:
            kept = {"client_id": client_id, "exit_ip": v["exit_ip"],
                    "city": v.get("city", ""), "region": v.get("region", ""),
                    "isp": v.get("isp", ""), "org": v.get("org", ""),
                    "mbps": v["mbps"], "latency_s": v.get("latency_s"),
                    "soft_flags": v["soft_flags"],
                    "last_verified_at": now_iso()}
            state["kept_client_id"] = client_id
            state["kept"] = kept
            stats["outcome"] = f"draw {attempt} passed"
            save_state(state)
            publish(kept, stats, plan,
                    full={"https_proxy_url": https_url,
                          "socks_proxy_url": socks_url})
            return 0
        stats["kicked"] += 1
        release(client_id)
        time.sleep(10)  # pace like a human; create rate is capped anyway
    stats["outcome"] = stats["outcome"] or "no draw passed this run"
    save_state(state)
    publish(None, stats, plan)
    return 0


if __name__ == "__main__":
    sys.exit(main())
