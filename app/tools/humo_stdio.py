#!/usr/bin/env python3
"""humo_stdio — prueba de humo del MCP `skills` por stdio, como lo lanza Claude Code (SC-6781).

    tools/humo_stdio.py <comando…> -- <consulta> <skill>

Arranca el comando (p. ej. `python -m skills_mcp.server`, con CATALOGO_DIR en el entorno), hace initialize, lista
las herramientas, busca `consulta` y carga `skill`. Sale 0 si la búsqueda nombra la skill y la carga trae su
SKILL.md; imprime las respuestas tal cual. Sin dependencias: JSON-RPC a mano sobre stdin/stdout.
"""
import json
import subprocess
import sys


def main(argv):
    if "--" not in argv or len(argv) < argv.index("--") + 3:
        sys.exit(__doc__)
    corte = argv.index("--")
    cmd, (consulta, skill) = argv[:corte], argv[corte + 1:corte + 3]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def pide(id_, metodo, params=None):
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": id_, "method": metodo, "params": params or {}}) + "\n")
        p.stdin.flush()
        for linea in p.stdout:
            r = json.loads(linea)
            if r.get("id") == id_:
                if "error" in r:
                    sys.exit(f"{metodo}: {r['error']}")
                return r["result"]
        sys.exit(f"{metodo}: el servidor cerró stdout (exit {p.wait()})")

    def herramienta(id_, nombre, args):
        return "".join(c.get("text", "") for c in pide(id_, "tools/call", {"name": nombre, "arguments": args})["content"])

    try:
        info = pide(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "humo", "version": "0"}})["serverInfo"]
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        p.stdin.flush()
        tools = [t["name"] for t in pide(2, "tools/list")["tools"]]
        busca = herramienta(3, "skill_search", {"consulta": consulta, "limite": 3})
        carga = herramienta(4, "skill_load", {"nombre": skill})
    finally:
        p.kill()
    print(f"servidor: {info['name']} · herramientas: {', '.join(tools)}\n--- skill_search\n{busca}\n--- skill_load\n{carga[:600]}")
    ok = f"- {skill} ·" in busca and f"name: {skill}" in carga
    print("HUMO OK" if ok else "HUMO FALLA")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
