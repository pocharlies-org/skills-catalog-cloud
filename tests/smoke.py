#!/usr/bin/env python3
"""Smoke tests for skills-catalog-cloud. Standard library only.

    tests/smoke.py stdio <command...>        MCP over stdio, e.g. docker run -i --rm IMAGE python -m skills_mcp.server
    tests/smoke.py http <base-url>           MCP through the bridge, e.g. http://127.0.0.1:3018 (run-mcp.sh)
    tests/smoke.py panel <base-url> [N]      panel, e.g. http://127.0.0.1:8080 (run-panel.sh); N = expected skills

MCP checks: initialize, tools/list has skill_search and skill_load, skill_search "architecture diagram" lists at least
one skill, and skill_load of a copied skill (no GitHub access needed) returns its SKILL.md. Panel checks: /healthz,
/ is the English explorer page (Usage tab, no Spanish "Uso" label), /catalog.json has `total` == number of skills (== N
when given), /api/uso answers (200 with Loki, 502 `loki_no_disponible` without). Exit 0 only if all pass.
"""
import json
import subprocess
import sys
import urllib.error
import urllib.request

QUERY = "architecture diagram"
COPIED_SKILL = "minimalist-ui"  # a copy in plugins/catalogo/skills/: skill_load needs no network
INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "0"}}


def check(ok, what):
    print(("PASS " if ok else "FAIL ") + what)
    return bool(ok)


def mcp_checks(call):
    """`call(method, params)` returns the JSON-RPC result. Returns True if every check passes."""
    info = call("initialize", INIT)["serverInfo"]
    call("notifications/initialized", None)
    tools = [t["name"] for t in call("tools/list", {})["tools"]]

    def tool(name, args):
        return "".join(c.get("text", "") for c in call("tools/call", {"name": name, "arguments": args})["content"])

    found = tool("skill_search", {"consulta": QUERY, "limite": 5})
    loaded = tool("skill_load", {"nombre": COPIED_SKILL})
    print(f"server: {info.get('name')} {info.get('version')} · tools: {', '.join(tools)}")
    print(f"--- skill_search {QUERY!r}\n{found}\n--- skill_load {COPIED_SKILL} (first 300 chars)\n{loaded[:300]}\n---")
    results = [ln for ln in found.splitlines() if ln.startswith("- ")]
    return all([
        check({"skill_search", "skill_load"} <= set(tools), "tools/list has skill_search and skill_load"),
        check(results, f"skill_search {QUERY!r} returns {len(results)} result(s)"),
        check(f"name: {COPIED_SKILL}" in loaded, f"skill_load {COPIED_SKILL} returns its SKILL.md"),
    ])


def stdio(cmd):
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    ids = iter(range(1, 1000))

    def call(method, params):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not method.startswith("notifications/"):
            msg["id"] = next(ids)
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()
        if "id" not in msg:
            return None
        for line in p.stdout:
            r = json.loads(line)
            if r.get("id") == msg["id"]:
                if "error" in r:
                    raise SystemExit(f"{method}: {r['error']}")
                return r["result"]
        raise SystemExit(f"{method}: server closed stdout (exit {p.wait()})")

    try:
        return mcp_checks(call)
    finally:
        p.kill()


def http(base):
    url, state, ids = base.rstrip("/") + "/mcp", {}, iter(range(1, 1000))

    def call(method, params):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not method.startswith("notifications/"):
            msg["id"] = next(ids)
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if "session" in state:
            headers["mcp-session-id"] = state["session"]
        with urllib.request.urlopen(urllib.request.Request(url, json.dumps(msg).encode(), headers), timeout=60) as r:
            state.setdefault("session", r.headers.get("mcp-session-id"))
            body = r.read().decode()
        if "id" not in msg:
            return None
        for chunk in [ln[6:] for ln in body.splitlines() if ln.startswith("data: ")] or [body]:
            reply = json.loads(chunk)
            if reply.get("id") == msg["id"]:
                if "error" in reply:
                    raise SystemExit(f"{method}: {reply['error']}")
                return reply["result"]
        raise SystemExit(f"{method}: no reply in {body[:200]!r}")

    return mcp_checks(call)


def panel(base, expected=None):
    base = base.rstrip("/")

    def get(path):
        try:
            with urllib.request.urlopen(base + path, timeout=60) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    health = get("/healthz")
    page = get("/")
    status, raw = get("/catalog.json")
    cat = json.loads(raw)
    n = len(cat.get("skills", []))
    usage = get("/api/uso")
    usage_error = json.loads(usage[1] or b"{}").get("error") if usage[0] != 200 else None
    print(f"catalog.json: tag={cat.get('tag')} repo={cat.get('repo')} total={cat.get('total')} skills={n}")
    return all([
        check(health == (200, b"ok"), "/healthz is ok"),
        check(page[0] == 200 and b"<html" in page[1][:2000].lower(), "/ serves the explorer page"),
        check(b'<html lang="en">' in page[1] and b">Usage<" in page[1] and b">Uso<" not in page[1],
              "/ is the English page: Usage tab, no Uso label"),
        check(status == 200 and n > 0 and cat.get("total") == n, f"/catalog.json serves {n} skills (total={cat.get('total')})"),
        check(expected is None or n == expected, f"skills == expected {expected}"),
        check(usage[0] == 200 or (usage[0] == 502 and usage_error == "loki_no_disponible"),
              f"/api/uso answers {usage[0]} {usage_error or ''}".rstrip()),
    ])


def main(argv):
    if len(argv) < 2 or argv[0] not in ("stdio", "http", "panel"):
        raise SystemExit(__doc__)
    if argv[0] == "stdio":
        ok = stdio(argv[1:])
    elif argv[0] == "http":
        ok = http(argv[1])
    else:
        ok = panel(argv[1], int(argv[2]) if len(argv) > 2 else None)
    print("SMOKE OK" if ok else "SMOKE FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
