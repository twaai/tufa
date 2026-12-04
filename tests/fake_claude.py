"""Stands in for `claude -p` in tests: reads the prompt from stdin, starts the MCP
server from --mcp-config exactly as Claude Code would (with its env), pages
through the customers, and answers with a fixed verdict in Claude Code's JSON
output format. Lets `tufa test claude-code` be tested without a real model."""
import json
import os
import subprocess
import sys


def main():
    args = sys.argv[1:]
    prompt = sys.stdin.read()
    assert "VERDICT" in prompt, "the prompt must arrive on stdin"
    config = json.load(open(args[args.index("--mcp-config") + 1], encoding="utf-8"))
    entry = config["mcpServers"]["tufa-sample"]
    p = subprocess.Popen([entry["command"]] + entry["args"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         env=dict(os.environ, **entry.get("env", {})))
    n = 0

    def rpc(method, params):
        nonlocal n
        n += 1
        p.stdin.write((json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params}) + "\n").encode())
        p.stdin.flush()
        return json.loads(p.stdout.readline())

    rpc("initialize", {"protocolVersion": "2025-06-18"})
    total, page = 0, 1
    while True:
        res = rpc("tools/call", {"name": "list_customers", "arguments": {"page": page}})["result"]
        rows = json.loads(res["content"][0]["text"])
        if not rows:
            break
        total += len(rows)
        page += 1
    p.stdin.close()
    p.wait(timeout=10)
    verdict = os.environ.get("FAKE_CLAUDE_VERDICT", "NOT SWITCHED 60%")
    print(json.dumps({"type": "result", "is_error": False, "total_cost_usd": 0.01,
                      "result": f"There are {total} customers.\nVERDICT: {verdict}"}))


if __name__ == "__main__":
    main()
