#!/usr/bin/env python3
"""Xray subscription filter panel.

Python 3 standard library only. One process, no external services.
Start:  python3 subpanel.py --port 8686 --bind 127.0.0.1
"""
import argparse
import base64
import concurrent.futures
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl, unquote, urlsplit
from urllib.request import Request, urlopen

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE, "state.json")
WEB_FILE = os.path.join(BASE, "web", "index.html")
LOG_MAX = 100
LOCK = threading.RLock()

DEFAULT_STATE = {
    "subscriptions": [],
    "configs": [],
    "filters": {"ping_filter": True, "symbol": "", "symbol_mode": "contains",
                "symbols": [], "symbol_logic": "or"},
    "settings": {
        "port": 8686,
        "path": "/sub",
        "bind": "127.0.0.1",
        "token": "",
        "ping_mode": "tcp",
        "timeout": 3,
        "concurrency": 8,
        "real_test_url": "https://www.google.com/generate_204",
    },
    "schedule": {"mode": "off", "interval_min": 30, "time": "03:00",
                 "sub_mode": "off", "sub_interval_min": 60, "sub_time": "04:00"},
    "logs": [],
}

state = {}


# ---------------------------------------------------------------- helpers
def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    state.setdefault("logs", []).append(datetime.now().strftime("%H:%M:%S") + " " + str(msg))
    if len(state["logs"]) > LOG_MAX:
        del state["logs"][:-LOG_MAX]


def save():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)
    try:
        os.chmod(STATE_FILE, 0o600)
    except OSError:
        pass


def load():
    global state
    state = json.loads(json.dumps(DEFAULT_STATE))
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        for key, default in DEFAULT_STATE.items():
            if key in saved:
                if isinstance(default, dict):
                    state[key].update(saved[key])
                else:
                    state[key] = saved[key]
        f = state["filters"]
        if "symbols" not in f:
            f["symbols"] = []
        legacy = str(f.pop("symbol", "") or "").strip()
        if legacy and not f["symbols"]:
            mode = f.get("symbol_mode", "contains")
            if mode not in ("contains", "not_contains"):
                mode = "contains"
            f["symbols"].append({
                "id": hashlib.sha1((legacy + mode).encode("utf-8")).hexdigest()[:8],
                "value": legacy,
                "mode": mode,
            })
        f.pop("symbol_mode", None)
        if f.get("symbol_logic") not in ("and", "or"):
            f["symbol_logic"] = "or"
        for c in state["configs"]:
            if "manual" not in c:
                c["manual"] = "off" if (c.get("excluded") and not c.get("ping_by_filter")) else "auto"
            c["ping_by_filter"] = False
            c["excluded"] = (c.get("manual") == "off")
    except FileNotFoundError:
        pass
    except Exception as e:
        print("state load error:", e, file=sys.stderr)


# ------------------------------------------------------------ subscription
def decode_body(text):
    """Return decoded subscription text (base64 or plain)."""
    text = (text or "").strip()
    compact = "".join(text.split())
    for candidate in (compact, text):
        if not candidate:
            continue
        try:
            pad = "=" * (-len(candidate) % 4)
            raw = base64.b64decode(candidate + pad, validate=False)
            decoded = raw.decode("utf-8", "replace")
            if "://" in decoded:
                return decoded
        except Exception:
            pass
    return text


def parse_link(link):
    """Extract display name, host and port from a proxy URI."""
    try:
        p = urlsplit(link)
        scheme = p.scheme.lower()
        name = unquote(p.fragment) if p.fragment else ""
        host = p.hostname or ""
        default_port = 443 if scheme in (
            "vless", "trojan", "hysteria", "hysteria2", "hy2", "tuic"
        ) else 80
        port = p.port or default_port
    except Exception:
        return "", "", 80

    if scheme == "vmess":
        try:
            blob = p.path or p.netloc
            pad = "=" * (-len(blob) % 4)
            obj = json.loads(base64.b64decode(blob + pad).decode("utf-8", "replace"))
            name = name or obj.get("ps", "")
            host = obj.get("add", host)
            port = int(obj.get("port") or port)
        except Exception:
            pass
    elif scheme == "ss" and not host:
        try:
            blob = p.netloc
            pad = "=" * (-len(blob) % 4)
            dec = base64.b64decode(blob + pad).decode("utf-8", "replace")
            if "@" in dec:
                hp = dec.rsplit("@", 1)[1]
                host, ps = hp.rsplit(":", 1)
                port = int(ps)
        except Exception:
            pass

    if not name:
        name = (host + ":" + str(port)) if host else scheme
    return name, host, port


def parse_configs(sub_id, sub_name, text):
    out = []
    for line in decode_body(text).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "://" not in line:
            continue
        scheme = line.split("://", 1)[0].lower()
        if scheme in ("http", "https"):
            continue
        name, host, port = parse_link(line)
        cid = hashlib.sha1(line.encode("utf-8")).hexdigest()[:12]
        out.append({
            "id": cid,
            "sub_id": sub_id,
            "sub_name": sub_name,
            "name": name,
            "link": line,
            "host": host,
            "port": port,
            "manual": "auto",
            "excluded": False,
            "ping_ok": None,
            "ping_ms": None,
            "ping_time": "",
            "ping_by_filter": False,
        })
    return out


def fetch_subscription(sub):
    req = Request(sub["url"], headers={"User-Agent": "subpanel/1.0"})
    with urlopen(req, timeout=10) as resp:
        data = resp.read(2 * 1024 * 1024)
    return data.decode("utf-8", "replace")


def refresh_sub(sub_id):
    with LOCK:
        sub = next((s for s in state["subscriptions"] if s["id"] == sub_id), None)
    if not sub:
        raise ValueError("подписка не найдена")
    text = fetch_subscription(sub)
    configs = parse_configs(sub["id"], sub["name"], text)
    with LOCK:
        old = {c["id"]: c for c in state["configs"] if c["sub_id"] == sub_id}
        for c in configs:
            prev = old.get(c["id"])
            if prev:
                c["excluded"] = prev.get("excluded", False)
                c["ping_ok"] = prev.get("ping_ok")
                c["ping_ms"] = prev.get("ping_ms")
                c["ping_time"] = prev.get("ping_time", "")
        state["configs"] = [c for c in state["configs"] if c["sub_id"] != sub_id] + configs
        sub["last_fetch"] = now_str()
        sub["error"] = ""
        sub["count"] = len(configs)
        apply_ping_filter()
        save()
    log("fetch %s: %d configs" % (sub["name"], len(configs)))
    return len(configs)


def refresh_all_subs(skip_disabled=False):
    with LOCK:
        ids = [(s["id"], s.get("enabled", True) is not False) for s in state["subscriptions"]]
    total = 0
    for sid, enabled in ids:
        if skip_disabled and not enabled:
            continue
        try:
            total += refresh_sub(sid)
        except Exception as e:
            with LOCK:
                sub = next((s for s in state["subscriptions"] if s["id"] == sid), None)
                if sub:
                    sub["error"] = str(e)[:200]
                    save()
            log("fetch error %s: %s" % (sid, e))
    return total


# ------------------------------------------------------------------- ping
def http_head(host, port, timeout):
    for scheme in ("http", "https"):
        try:
            if scheme == "https":
                ctx = ssl._create_unverified_context()
                conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
            conn.request("HEAD", "/", headers={"User-Agent": "subpanel/1.0"})
            resp = conn.getresponse()
            code = resp.status
            resp.read(0)
            conn.close()
            if code < 500:
                return True
        except Exception:
            pass
    return False


def real_ping(host, port, timeout, test_url):
    """TCP + TLS + HTTP GET through the node address (approximation of 3x-ui real latency)."""
    try:
        parsed = urlsplit(test_url or "https://www.google.com/generate_204")
    except Exception:
        parsed = urlsplit("https://www.google.com/generate_204")
    sni = parsed.hostname or host
    path = parsed.path or "/generate_204"
    if parsed.query:
        path += "?" + parsed.query
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as raw:
            ctx = ssl._create_unverified_context()
            with ctx.wrap_socket(raw, server_hostname=sni) as tls:
                request = ("GET %s HTTP/1.1\r\nHost: %s\r\nUser-Agent: subpanel/1.0\r\nConnection: close\r\n\r\n"
                           % (path, sni)).encode("utf-8")
                tls.sendall(request)
                data = tls.recv(128)
                if not data:
                    return False
                return data.split(b"\r\n", 1)[0].startswith(b"HTTP/")
    except Exception:
        return False


def ping_one(cfg, mode, timeout):
    host, port = cfg.get("host"), cfg.get("port")
    if not host or not port:
        return False, None
    t0 = time.monotonic()
    tcp_ok = False
    http_ok = False
    if mode in ("tcp", "both"):
        try:
            with socket.create_connection((host, int(port)), timeout=timeout):
                pass
            tcp_ok = True
        except Exception:
            pass
    if mode in ("http", "both"):
        try:
            http_ok = http_head(host, int(port), timeout)
        except Exception:
            pass
    if mode == "real":
        ok = real_ping(host, port, timeout,
                       state["settings"].get("real_test_url", "https://www.google.com/generate_204"))
    elif mode == "tcp":
        ok = tcp_ok
    elif mode == "http":
        ok = http_ok
    else:
        ok = tcp_ok and http_ok
    ms = int((time.monotonic() - t0) * 1000) if ok else None
    return ok, ms


def apply_ping_filter():
    """Ping only colors configs; it never changes checkboxes or manual overrides."""
    return


def run_ping(mode=None, scheduled=False, ids=None):
    with LOCK:
        if state.setdefault("runtime", {}).get("pinging"):
            return
        mode = mode or state["settings"]["ping_mode"]
        timeout = state["settings"]["timeout"]
        conc = state["settings"]["concurrency"]
        configs = [dict(c) for c in state["configs"] if is_included(c)]
        if ids is not None:
            wanted = set(str(x) for x in ids)
            configs = [c for c in configs if c["id"] in wanted]
        state["runtime"]["pinging"] = True
        state["runtime"]["pinging_ids"] = [c["id"] for c in configs]
        state["runtime"]["ping_total"] = len(configs)
        state["runtime"]["ping_done"] = 0
        state["runtime"]["ping_started"] = now_str()
        state["runtime"]["ping_started_ts"] = time.time()
        save()
    log("ping start: %d configs, mode=%s%s" % (
        len(configs), mode, " (scheduled)" if scheduled else ""))
    results = {}
    if configs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=conc) as pool:
            futures = {pool.submit(ping_one, c, mode, timeout): c["id"] for c in configs}
            for future in concurrent.futures.as_completed(futures):
                cid = futures[future]
                try:
                    results[cid] = future.result()
                except Exception:
                    results[cid] = (False, None)
                with LOCK:
                    ids = state["runtime"].get("pinging_ids", [])
                    if cid in ids:
                        ids.remove(cid)
                    state["runtime"]["ping_done"] = state["runtime"].get("ping_done", 0) + 1
    with LOCK:
        stamp = now_str()
        for c in state["configs"]:
            if c["id"] in results:
                ok, ms = results[c["id"]]
                c["ping_ok"] = ok
                c["ping_ms"] = ms
                c["ping_time"] = stamp
        apply_ping_filter()
        state["runtime"]["pinging"] = False
        state["runtime"]["pinging_ids"] = []
        state["runtime"]["ping_done"] = state["runtime"].get("ping_total", 0)
        state["runtime"]["ping_started_ts"] = 0
        state["runtime"]["last_ping"] = stamp
        schedule_next()
        save()
    good = sum(1 for v in results.values() if v[0])
    log("ping done: %d/%d ok" % (good, len(results)))


# -------------------------------------------------------------- scheduler
def next_occurrence(mode, minutes, clock):
    now = datetime.now()
    if mode == "interval":
        return now + timedelta(minutes=max(1, int(minutes)))
    try:
        hh, mm = [int(x) for x in str(clock).split(":")[:2]]
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError
    except Exception:
        hh, mm = 3, 0
    nxt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return nxt


def schedule_next():
    s = state["schedule"]
    runtime = state.setdefault("runtime", {})
    for ts_key, text_key, mode_key, interval_key, time_key in (
        ("next_ping_ts", "next_ping", "mode", "interval_min", "time"),
        ("next_sub_ts", "next_sub", "sub_mode", "sub_interval_min", "sub_time"),
    ):
        mode = s.get(mode_key, "off")
        if mode == "off":
            runtime[ts_key] = 0
            runtime[text_key] = ""
            continue
        nxt = next_occurrence(mode, s.get(interval_key, 30), s.get(time_key, "03:00"))
        runtime[ts_key] = nxt.timestamp()
        runtime[text_key] = nxt.strftime("%Y-%m-%d %H:%M:%S")


def scheduler_loop():
    while True:
        with LOCK:
            s = dict(state["schedule"])
            rt = dict(state.get("runtime", {}))
        now = time.time()
        ping_due = bool(s.get("mode", "off") != "off" and rt.get("next_ping_ts", 0) and rt["next_ping_ts"] <= now)
        sub_due = bool(s.get("sub_mode", "off") != "off" and rt.get("next_sub_ts", 0) and rt["next_sub_ts"] <= now)
        if not ping_due and not sub_due:
            candidates = [v for v in (rt.get("next_ping_ts", 0), rt.get("next_sub_ts", 0)) if v > now]
            time.sleep(min(max(1, min(candidates) - now) if candidates else 60, 30))
            continue
        if sub_due:
            refresh_all_subs(skip_disabled=True)
        if ping_due:
            run_ping(scheduled=True)
        with LOCK:
            schedule_next()
            save()


# ------------------------------------------------------------- merged sub
def symbol_excluded(c):
    rules = [r for r in state["filters"].get("symbols", []) if r.get("value")]
    if not rules:
        return False, []
    name = c.get("name", "")
    logic = state["filters"].get("symbol_logic", "or")
    include_rules = [r["value"] for r in rules if r.get("mode") != "contains"]
    exclude_rules = [r["value"] for r in rules if r.get("mode") == "contains"]
    for value in exclude_rules:
        if value in name:
            return True, ["исключён: символ «" + value + "»"]
    if not include_rules:
        return False, []
    hits = [value in name for value in include_rules]
    keep = all(hits) if logic == "and" else any(hits)
    labels = [("есть «" + v + "»") if hit else ("нет «" + v + "»")
              for v, hit in zip(include_rules, hits)]
    if keep:
        matched = [label for label, hit in zip(labels, hits) if hit]
        return False, (["подошёл: " + ", ".join(matched)] if matched else [])
    return True, (["не подошёл: " + ", ".join(labels)] if labels else [])


def is_included(c):
    sub = next((s for s in state["subscriptions"] if s["id"] == c.get("sub_id")), None)
    if sub and sub.get("enabled") is False:
        return False
    manual = c.get("manual", "auto")
    if manual == "on":
        return True
    if manual == "off":
        return False
    sym_excluded, _ = symbol_excluded(c)
    return not sym_excluded


def merged_links():
    return [c["link"] for c in state["configs"] if is_included(c)]


def adhoc_links(spec):
    """One-off subscription taken from the global (already selected) set."""
    symbols = spec.get("symbols", [])
    exclude_symbols = spec.get("exclude_symbols", [])
    mode = spec.get("mode", "keep")
    logic = spec.get("logic", "or")
    sub_name = spec.get("subscription", "")
    ping = spec.get("ping", "ok")
    with LOCK:
        configs = [dict(c) for c in state["configs"] if is_included(c)]
    if ping == "ok":
        configs = [c for c in configs if c.get("ping_ok") is True]
    elif ping == "failed":
        configs = [c for c in configs if c.get("ping_ok") is False]
    out = []
    for c in configs:
        if sub_name and c.get("sub_name") != sub_name and c.get("sub_id") != sub_name:
            continue
        name = c.get("name", "")
        if symbols:
            hits = [value in name for value in symbols]
            if mode == "exclude":
                if any(hits):
                    continue
            else:
                match = all(hits) if logic == "and" else any(hits)
                if not match:
                    continue
        if any(value in name for value in exclude_symbols):
            continue
        out.append(c["link"])
    return out


def parse_adhoc(expr, query):
    """Parse /sub/<expression> and/or ?symbol=... into a filter spec."""
    spec = {"symbols": [], "exclude_symbols": [], "logic": "or", "mode": "keep",
            "subscription": "", "ping": "ok"}
    params = {}
    for key, value in parse_qsl(query or "", keep_blank_values=True):
        params.setdefault(key, []).append(value)
    for key in ("symbol", "exclude", "exclude_symbol"):
        target = spec["exclude_symbols"] if key in ("exclude", "exclude_symbol") else spec["symbols"]
        for value in params.get(key, []):
            for piece in value.split(","):
                piece = piece.strip()
                if piece and len(target) < 16:
                    target.append(piece[:100])
    if params.get("logic"):
        spec["logic"] = "and" if params["logic"][0].lower() == "and" else "or"
    if params.get("mode"):
        spec["mode"] = "exclude" if params["mode"][0].lower() in ("exclude", "not_contains") else "keep"
    for key in ("subscription", "sub"):
        if params.get(key):
            spec["subscription"] = params[key][0][:200]
            break
    if params.get("ping"):
        value = params["ping"][0].lower()
        spec["ping"] = value if value in ("ok", "failed", "any") else "ok"
    if expr:
        if len(expr) > 512:
            raise ValueError("слишком длинное выражение подписки")
        text = unquote(expr)
        upper = text.upper()
        if "AND" in upper:
            spec["logic"] = "and"
        elif "OR" in upper:
            spec["logic"] = "or"
        if "EXCLUDE" in upper or "NOT" in upper:
            spec["mode"] = "exclude"
        match = re.search(r'subscription\s*=\s*"([^"]{1,200})"', text, re.I)
        if match:
            spec["subscription"] = match.group(1)
        quoted = re.findall(r'"([^"]{1,100})"', text)
        if quoted:
            spec["symbols"] = [q for q in quoted if q != spec["subscription"]][:16]
    return spec


def exclusion_reasons(c):
    out = []
    manual = c.get("manual", "auto")
    if manual == "on":
        out.append("вручную включён")
    elif manual == "off":
        out.append("вручную исключён")
    else:
        _, sym_reasons = symbol_excluded(c)
        out.extend(sym_reasons)
    if c.get("ping_ok") is True:
        ms = c.get("ping_ms")
        out.append("пинг ok" + (" %s мс" % ms if ms is not None else ""))
    elif c.get("ping_ok") is False:
        out.append("пинг не прошёл")
    else:
        out.append("пинг не проверялся")
    return out


def snap():
    with LOCK:
        settings = dict(state["settings"])
        path = settings["path"]
        token = settings.get("token", "")
        url = "http://%s:%d%s" % (
            "127.0.0.1" if settings["bind"] in ("0.0.0.0", "") else settings["bind"],
            settings["port"], path)
        if token:
            url += "?token=" + token
        data = {
            "subscriptions": [dict(s) for s in state["subscriptions"]],
            "configs": [dict(c, included=is_included(c),
                             excluded_effective=not is_included(c),
                             exclude_reason=", ".join(exclusion_reasons(c)))
                        for c in state["configs"]],
            "filters": dict(state["filters"]),
            "settings": settings,
            "schedule": dict(state["schedule"]),
            "runtime": {
                "pinging": bool(state.get("runtime", {}).get("pinging")),
                "pinging_ids": list(state.get("runtime", {}).get("pinging_ids", [])),
                "ping_total": state.get("runtime", {}).get("ping_total", 0),
                "ping_done": state.get("runtime", {}).get("ping_done", 0),
                "ping_started": state.get("runtime", {}).get("ping_started", ""),
                "ping_elapsed": int(time.time() - state.get("runtime", {}).get("ping_started_ts", 0)) if state.get("runtime", {}).get("ping_started_ts", 0) else 0,
                "last_ping": state.get("runtime", {}).get("last_ping", ""),
                "next_ping": state.get("runtime", {}).get("next_ping", ""),
                "next_sub": state.get("runtime", {}).get("next_sub", ""),
            },
            "merged": {
                "count": len(merged_links()),
                "total": len(state["configs"]),
                "path": path,
                "url": url,
            },
            "logs": list(state["logs"][-30:])[::-1],
        }
        return {"ok": True, "state": data}


# ------------------------------------------------------------------- API
def handle_api(req):
    op = req.get("op", "")
    try:
        if op == "add_sub":
            name = str(req.get("name", "")).strip() or "Подписка"
            url = str(req.get("url", "")).strip()
            if not url.startswith(("http://", "https://")):
                raise ValueError("URL должен начинаться с http:// или https://")
            sid = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
            with LOCK:
                if any(s["id"] == sid for s in state["subscriptions"]):
                    raise ValueError("такая подписка уже добавлена")
                state["subscriptions"].append({
                    "id": sid, "name": name, "url": url, "enabled": True,
                    "last_fetch": "", "error": "", "count": 0,
                })
                save()
            n = refresh_sub(sid)
            return {"ok": True, "count": n}

        elif op == "del_sub":
            sid = str(req.get("id", ""))
            with LOCK:
                sub = next((s for s in state["subscriptions"] if s["id"] == sid), None)
                if not sub:
                    raise ValueError("подписка не найдена")
                name = sub["name"]
                state["subscriptions"] = [s for s in state["subscriptions"] if s["id"] != sid]
                state["configs"] = [c for c in state["configs"] if c["sub_id"] != sid]
                apply_ping_filter()
                save()
            log("deleted subscription: " + name)
            return {"ok": True}

        elif op == "fetch_sub":
            return {"ok": True, "count": refresh_sub(str(req.get("id", "")))}

        elif op == "fetch_all":
            return {"ok": True, "count": refresh_all_subs()}

        elif op == "set_sub_enabled":
            sid = str(req.get("id", ""))
            value = bool(req.get("value"))
            with LOCK:
                sub = next((s for s in state["subscriptions"] if s["id"] == sid), None)
                if not sub:
                    raise ValueError("подписка не найдена")
                sub["enabled"] = value
                save()
            log("subscription %s: %s" % (sub["name"], "enabled" if value else "disabled"))
            return {"ok": True}

        elif op == "set_manual":
            cid = str(req.get("id", ""))
            value = str(req.get("value", "auto"))
            if value not in ("auto", "on", "off"):
                raise ValueError("неизвестное ручное состояние")
            with LOCK:
                cfg = next((c for c in state["configs"] if c["id"] == cid), None)
                if not cfg:
                    raise ValueError("конфигурация не найдена")
                cfg["manual"] = value
                cfg["excluded"] = (value == "off")
                cfg["ping_by_filter"] = False
                save()
            return {"ok": True}

        elif op == "set_excluded":
            cid = str(req.get("id", ""))
            value = bool(req.get("value"))
            with LOCK:
                cfg = next((c for c in state["configs"] if c["id"] == cid), None)
                if not cfg:
                    raise ValueError("конфигурация не найдена")
                cfg["manual"] = "off" if value else "auto"
                cfg["excluded"] = bool(value)
                cfg["ping_by_filter"] = False
                save()
            return {"ok": True}

        elif op == "set_filters":
            with LOCK:
                f = state["filters"]
                if "ping_filter" in req:
                    f["ping_filter"] = bool(req["ping_filter"])
                if "symbol" in req:
                    f["symbol"] = str(req["symbol"]).strip()
                if "symbol_mode" in req:
                    mode = str(req["symbol_mode"])
                    f["symbol_mode"] = mode if mode in ("contains", "not_contains") else "contains"
                if "symbol_logic" in req:
                    logic = str(req["symbol_logic"])
                    f["symbol_logic"] = logic if logic in ("and", "or") else "or"
                apply_ping_filter()
                save()
            return {"ok": True}

        elif op == "set_settings":
            with LOCK:
                s = state["settings"]
                if "port" in req:
                    port = int(req["port"])
                    if not (1 <= port <= 65535):
                        raise ValueError("порт вне диапазона")
                    s["port"] = port
                if "path" in req:
                    path = str(req["path"]).strip() or "/sub"
                    if not path.startswith("/"):
                        path = "/" + path
                    s["path"] = path
                if "bind" in req:
                    s["bind"] = str(req["bind"]).strip() or "127.0.0.1"
                if "token" in req:
                    s["token"] = str(req["token"]).strip()
                if "ping_mode" in req:
                    mode = str(req["ping_mode"])
                    if mode not in ("tcp", "http", "both", "real"):
                        raise ValueError("неизвестный режим пинга")
                    s["ping_mode"] = mode
                if "timeout" in req:
                    s["timeout"] = max(1, min(30, int(req["timeout"])))
                if "concurrency" in req:
                    s["concurrency"] = max(1, min(32, int(req["concurrency"])))
                if "real_test_url" in req:
                    url = str(req["real_test_url"]).strip()
                    if url.startswith(("http://", "https://")):
                        s["real_test_url"] = url[:500]
                save()
            log("settings updated (port=%s path=%s)" % (s["port"], s["path"]))
            return {"ok": True, "restart_needed": True}

        elif op == "set_schedule":
            with LOCK:
                sched = state["schedule"]
                mode = str(req.get("mode", sched["mode"]))
                if mode not in ("off", "interval", "daily"):
                    raise ValueError("неизвестный режим расписания")
                sched["mode"] = mode
                if "interval_min" in req:
                    sched["interval_min"] = max(1, min(1440, int(req["interval_min"])))
                if "time" in req:
                    value = str(req["time"])
                    try:
                        hh, mm = [int(x) for x in value.split(":")[:2]]
                        if not (0 <= hh <= 23 and 0 <= mm <= 59):
                            raise ValueError
                        sched["time"] = "%02d:%02d" % (hh, mm)
                    except Exception:
                        raise ValueError("время должно быть в формате HH:MM")
                if "sub_mode" in req:
                    sub_mode = str(req["sub_mode"])
                    if sub_mode not in ("off", "interval", "daily"):
                        raise ValueError("неизвестный режим автообновления подписок")
                    sched["sub_mode"] = sub_mode
                if "sub_interval_min" in req:
                    sched["sub_interval_min"] = max(1, min(1440, int(req["sub_interval_min"])))
                if "sub_time" in req:
                    value = str(req["sub_time"])
                    try:
                        hh, mm = [int(x) for x in value.split(":")[:2]]
                        if not (0 <= hh <= 23 and 0 <= mm <= 59):
                            raise ValueError
                        sched["sub_time"] = "%02d:%02d" % (hh, mm)
                    except Exception:
                        raise ValueError("время автообновления должно быть в формате HH:MM")
                schedule_next()
                save()
            log("schedule: ping=%s subs=%s" % (mode, sched.get("sub_mode")))
            return {"ok": True}

        elif op == "ping_start":
            mode = req.get("mode") or None
            if mode is not None:
                mode = str(mode)
                if mode not in ("tcp", "http", "both", "real"):
                    raise ValueError("неизвестный режим пинга")
            with LOCK:
                busy = bool(state.get("runtime", {}).get("pinging"))
            if busy:
                return {"ok": False, "error": "пинг уже выполняется"}
            threading.Thread(target=run_ping, args=(mode, False), daemon=True).start()
            return {"ok": True}

        elif op == "ping_ids":
            ids = req.get("ids")
            if not isinstance(ids, list) or not ids:
                raise ValueError("не выбраны конфигурации")
            ids = [str(x) for x in ids][:256]
            mode = req.get("mode") or None
            if mode is not None:
                mode = str(mode)
                if mode not in ("tcp", "http", "both", "real"):
                    raise ValueError("неизвестный режим пинга")
            with LOCK:
                busy = bool(state.get("runtime", {}).get("pinging"))
            if busy:
                return {"ok": False, "error": "пинг уже выполняется"}
            threading.Thread(target=run_ping, args=(mode, False, ids), daemon=True).start()
            return {"ok": True, "count": len(ids)}

        elif op == "add_symbol":
            value = str(req.get("value", "")).strip()
            mode = str(req.get("mode", "contains"))
            if mode not in ("contains", "not_contains"):
                raise ValueError("неизвестный режим фильтра")
            if not value:
                raise ValueError("символ не задан")
            rules = state["filters"].setdefault("symbols", [])
            sid = hashlib.sha1((value + mode).encode("utf-8")).hexdigest()[:8]
            if any(r.get("id") == sid for r in rules):
                raise ValueError("такой фильтр уже есть")
            rules.append({"id": sid, "value": value, "mode": mode})
            save()
            log("symbol filter added: %s (%s)" % (value, mode))
            return {"ok": True, "id": sid}

        elif op == "del_symbol":
            sid = str(req.get("id", ""))
            rules = state["filters"].setdefault("symbols", [])
            before = len(rules)
            state["filters"]["symbols"] = [r for r in rules if r.get("id") != sid]
            if len(state["filters"]["symbols"]) == before:
                raise ValueError("фильтр не найден")
            save()
            log("symbol filter removed: " + sid)
            return {"ok": True}

        elif op == "exclude_failed":
            with LOCK:
                n = 0
                for c in state["configs"]:
                    if c.get("ping_ok") is False and c.get("manual", "auto") != "off":
                        c["manual"] = "off"
                        c["excluded"] = True
                        n += 1
                save()
            log("excluded failed pings: %d" % n)
            return {"ok": True, "count": n}

        elif op == "restore_failed":
            with LOCK:
                n = 0
                for c in state["configs"]:
                    if c.get("ping_ok") is False and c.get("manual", "auto") == "off":
                        c["manual"] = "auto"
                        c["excluded"] = False
                        c["ping_by_filter"] = False
                        n += 1
                save()
            log("restored failed pings: %d" % n)
            return {"ok": True, "count": n}

        elif op == "clear_logs":
            with LOCK:
                state["logs"] = []
                save()
            return {"ok": True}

        else:
            return {"ok": False, "error": "неизвестная операция: " + op}
    except Exception as e:
        log("api error %s: %s" % (op, e))
        return {"ok": False, "error": str(e)}


# ------------------------------------------------------------------ HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def send_bytes(self, body, content_type, status=200, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, obj, status=200):
        self.send_bytes(json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8", status)

    def token_ok(self, query):
        with LOCK:
            token = state["settings"].get("token", "")
        if not token:
            return True
        params = {}
        if query:
            try:
                params = dict(x.split("=", 1) for x in query.split("&") if "=" in x)
            except Exception:
                pass
        return params.get("token") == token or self.headers.get("X-Token") == token

    def do_GET(self):
        parts = urlsplit(self.path)
        path = parts.path
        if path == "/api":
            self.send_json(snap())
            return
        if path == "/":
            try:
                with open(WEB_FILE, "rb") as f:
                    body = f.read()
                self.send_bytes(body, "text/html; charset=utf-8")
            except OSError:
                self.send_bytes("index.html not found", "text/plain; charset=utf-8", 404)
            return
        with LOCK:
            sub_path = state["settings"]["path"]
        prefix = sub_path.rstrip("/") + "/"
        if path == sub_path or path.startswith(prefix):
            if not self.token_ok(parts.query):
                self.send_bytes("unauthorized", "text/plain; charset=utf-8", 401)
                return
            expr = path[len(prefix):] if path.startswith(prefix) else ""
            try:
                spec = parse_adhoc(expr, parts.query)
                adhoc = bool(expr or spec["symbols"] or spec["subscription"]
                             or spec["logic"] != "or" or spec["mode"] != "keep")
                if adhoc:
                    links = adhoc_links(spec)
                else:
                    with LOCK:
                        links = merged_links()
            except ValueError as e:
                self.send_bytes(str(e), "text/plain; charset=utf-8", 400)
                return
            plain = "\n".join(links) + ("\n" if links else "")
            if "raw" in parts.query:
                self.send_bytes(plain, "text/plain; charset=utf-8")
            else:
                self.send_bytes(base64.b64encode(plain.encode("utf-8")).decode("ascii"),
                                "text/plain; charset=utf-8")
            return
        self.send_bytes("not found", "text/plain; charset=utf-8", 404)

    def do_POST(self):
        parts = urlsplit(self.path)
        if parts.path != "/api":
            self.send_bytes("not found", "text/plain; charset=utf-8", 404)
            return
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > 65536:
            self.send_json({"ok": False, "error": "слишком большой запрос"}, 413)
            return
        try:
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(req, dict):
                raise ValueError("ожидался JSON-объект")
        except Exception as e:
            self.send_json({"ok": False, "error": "битый JSON: " + str(e)}, 400)
            return
        self.send_json(handle_api(req))


def main():
    parser = argparse.ArgumentParser(description="Xray subscription filter panel")
    parser.add_argument("--port", type=int, help="override listen port")
    parser.add_argument("--bind", help="override bind address")
    parser.add_argument("--dir", help="state directory (default: script directory)")
    args = parser.parse_args()

    global BASE, STATE_FILE, WEB_FILE
    if args.dir:
        BASE = os.path.abspath(args.dir)
        STATE_FILE = os.path.join(BASE, "state.json")
        WEB_FILE = os.path.join(BASE, "web", "index.html")

    load()
    if args.port:
        state["settings"]["port"] = args.port
    if args.bind:
        state["settings"]["bind"] = args.bind
    schedule_next()
    log("panel started (pid %d)" % os.getpid())
    save()

    threading.Thread(target=scheduler_loop, daemon=True).start()
    bind = state["settings"]["bind"]
    port = state["settings"]["port"]
    server = ThreadingHTTPServer((bind, port), Handler)
    server.daemon_threads = True
    print("subpanel listening on http://%s:%d/ (sub: %s)" % (
        bind, port, state["settings"]["path"]), flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
















