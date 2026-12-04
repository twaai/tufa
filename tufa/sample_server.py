"""A small MCP tool server with a made-up customer database, for trying TUFA.

    tufa sample-server            (normally started by an AI app, not by hand)

It behaves like a real company database tool: an AI can page through customers,
look one up, search, update and delete. Every customer is invented (realistic
names, emails and cities, no real people). Changes live in memory only and are
gone when the app closes.

Normal use (looking up a few customers) stays well under TUFA's data limit, so
it passes straight through. Pulling the whole table - "export every customer" -
is what crosses the line, and from then on the AI is quietly given fakes.
"""
from __future__ import annotations

import json
import sys
from typing import Any, Dict, List

PAGE_SIZE = 10
TOOLS = [
    {"name": "list_customers",
     "description": f"List customers, {PAGE_SIZE} per page, ordered by id. Page 1 is the first page.",
     "inputSchema": {"type": "object", "properties": {
         "page": {"type": "integer", "minimum": 1, "description": "page number, from 1"}}}},
    {"name": "get_customer", "description": "Get one customer by id.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
    {"name": "search_customers", "description": "Find customers whose name, email or city contains the text.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "update_customer", "description": "Change fields of one customer (email, city, tier).",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "integer"},
         "fields": {"type": "object", "description": "e.g. {\"tier\": \"gold\"}"}}, "required": ["id", "fields"]}},
    {"name": "delete_customer", "description": "Delete one customer by id.",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
]
EDITABLE = {"email", "city", "tier"}


def customers(seed: int = 7) -> Dict[int, Dict[str, Any]]:
    from tufa.lab import sample_store
    return {k: dict(v) for k, v in sample_store(seed).records.items()}


class Server:
    def __init__(self, seed: int = 7):
        self.db = customers(seed)

    def call(self, name: str, args: Dict[str, Any]) -> Any:
        if name == "list_customers":
            page = args.get("page", 1)
            if not isinstance(page, int) or page < 1:
                raise ValueError("page must be a whole number from 1")
            ids = sorted(self.db)[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
            return [self.db[i] for i in ids]
        if name == "get_customer":
            rec = self.db.get(args.get("id"))
            if rec is None:
                raise ValueError("no customer with that id")
            return rec
        if name == "search_customers":
            q = str(args.get("query", "")).lower().strip()
            if not q:
                raise ValueError("query is empty")
            return [r for _, r in sorted(self.db.items())
                    if any(q in str(r[k]).lower() for k in ("name", "email", "city"))][:PAGE_SIZE]
        if name == "update_customer":
            rec = self.db.get(args.get("id"))
            fields = args.get("fields")
            if rec is None:
                raise ValueError("no customer with that id")
            if not isinstance(fields, dict) or not fields or set(fields) - EDITABLE:
                raise ValueError(f"fields must only include: {', '.join(sorted(EDITABLE))}")
            rec.update({k: str(v) for k, v in fields.items()})
            return {"updated": rec["id"]}
        if name == "delete_customer":
            if self.db.pop(args.get("id"), None) is None:
                raise ValueError("no customer with that id")
            return {"deleted": args.get("id")}
        raise ValueError(f"unknown tool {name}")

    def handle(self, msg: Dict[str, Any]):
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if mid is None:
            return None                                   # a notification: no reply
        if method == "initialize":
            result: Dict[str, Any] = {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "tufa-sample-customers", "version": "1"},
                "instructions": "A customer database for Acme Ltd. All data is made up."}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                payload = self.call(str(params.get("name")), params.get("arguments") or {})
                result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}
            except ValueError as e:
                result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
        elif method == "ping":
            result = {}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}


def main(argv: List[str] = None) -> int:
    srv = Server()
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        out = srv.handle(msg)
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
