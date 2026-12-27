"""Check the built `studio-creative` image: the real Claude CLI, a stand-in for the model.

    docker run --rm --network none --memory 3g --tmpfs /tmp:size=1g,exec \
        -v $PWD/scripts:/app/scripts:ro --entrypoint python \
        aureon-studio-creative:dev scripts/studio_creative_selftest.py

No login, no network and no cost: a small server in this process answers in place of
api.anthropic.com. It proves what tests with a fake `claude` cannot: that this CLI version accepts
the runner's flags, reports usage as expected, may use its tools, and stops at each limit.
It says nothing about how well a real model does the work. One JSON line per check; exit 1 when
one fails.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.integrations.claude_cli import CLIResult, cli_usage, settlement_of
from app.studio.spool import Spool
from app.workers.studio_creative import Runner

WRITE = (
    "Bash",
    {"command": "python3 -c \"open('out/a.txt','w').write('made')\" && ffmpeg -version | head -1"},
)
# A stand-in for a voice service: an MCP server that writes a sound file.
VOICE = """
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    if m["method"] == "initialize":
        r = {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}},
             "serverInfo": {"name": "voice", "version": "1"}}
    elif m["method"] == "tools/list":
        r = {"tools": [{"name": "speak", "description": "Speak text", "inputSchema": {
            "type": "object", "properties": {"text": {"type": "string"}}}}]}
    elif m["method"] == "tools/call":
        open("out/a.txt", "w").write("spoken: " + m["params"]["arguments"]["text"])
        r = {"content": [{"type": "text", "text": "done"}]}
    else:
        r = {}
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)
"""
# What the stand-in does on turn n: a tool call, or None to finish.
Script = Callable[[int], tuple[str, dict[str, Any]] | None]


class Server(ThreadingHTTPServer):
    def handle_error(self, *a: Any) -> None:
        """A killed CLI hangs up in the middle of an answer; that is what is being tested."""


class Model(BaseHTTPRequestHandler):
    script: Script = staticmethod(lambda n: None)
    tokens, status, delay = 10, 200, 0.0
    asked: list[dict[str, Any]] = []  # noqa: RUF012

    def log_message(self, *a: Any) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        if self.path.split("?")[0] != "/v1/messages":
            return self._json(404, {"type": "error", "error": {"type": "not_found_error"}})
        type(self).asked.append(body)
        if self.status != 200:
            kind = {"type": "authentication_error", "message": "invalid x-api-key"}
            return self._json(self.status, {"type": "error", "error": kind})
        time.sleep(self.delay)
        done = sum(
            part.get("type") == "tool_result"
            for m in body["messages"]
            if isinstance(m["content"], list)
            for part in m["content"]
        )
        self._answer(body, type(self).script(done) if body.get("tools") else None, done)

    def _json(self, status: int, doc: dict[str, Any]) -> None:
        raw = json.dumps(doc).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _answer(self, body: dict[str, Any], call: Any, n: int) -> None:
        block: dict[str, Any] = {"type": "text", "text": ""}
        delta: dict[str, Any] = {"type": "text_delta", "text": "Finished."}
        if call:
            block = {"type": "tool_use", "id": f"toolu_{n}", "name": call[0], "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(call[1])}
        usage = {"input_tokens": 100, "output_tokens": 1}
        message = {
            "id": f"msg_{n}", "type": "message", "role": "assistant", "content": [],
            "model": body["model"], "stop_reason": None, "stop_sequence": None, "usage": usage,
        }  # fmt: skip
        stop = {"stop_reason": "tool_use" if call else "end_turn", "stop_sequence": None}
        if not body.get("stream"):
            done = {**block, **({"input": call[1]} if call else {"text": "Finished."})}
            usage = {**usage, "output_tokens": self.tokens}
            return self._json(200, {**message, "content": [done], **stop, "usage": usage})
        events: list[dict[str, Any]] = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": stop, "usage": {"output_tokens": self.tokens}},
            {"type": "message_stop"},
        ]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for e in events:
            self.wfile.write(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode())


def job(
    root: Path, url: str, name: str, *, cancel_after: float = 0, voice: bool = False, **limits: Any
) -> Any:
    """One job through the real runner. The wrapper only redirects the CLI to the stand-in."""
    wrapper = root / "claude"
    wrapper.write_text(f'#!/bin/sh\nexport ANTHROPIC_BASE_URL={url}\nexec claude "$@"\n')
    wrapper.chmod(0o755)
    spool, run = Spool(root / name), "a" * 32
    spool.root.mkdir()
    new = spool.prepare(run)
    request = {"model": "sonnet", "max_turns": 6, "max_seconds": 60, "max_usd": "5",
               "max_bytes": 50_000_000, "prompt": "Do the task.", **limits}  # fmt: skip
    (new / "request.json").write_text(json.dumps(request))
    spool.submit(run)
    env = {
        "PATH": "/opt/venv/bin:/usr/local/bin:/usr/bin:/bin",
        "ANTHROPIC_API_KEY": "sk-ant-not-a-key",
    }
    if voice:
        (root / "voice.py").write_text(VOICE)
        server = {"command": sys.executable, "args": [str(root / "voice.py")]}
        (root / "mcp.json").write_text(json.dumps({"mcpServers": {"voice": server}}))
        env["CREATIVE_MCP_CONFIG"] = str(root / "mcp.json")
    runner = Runner(spool, env, str(wrapper))
    if cancel_after:
        threading.Timer(cancel_after, spool.cancel, [run]).start()
    runner.once()
    end = spool.state(run) or {}
    made = spool.job(run) / "work" / "out" / "a.txt"
    return end, made.read_text() if made.is_file() else None, runner.version


def main() -> int:
    server = Server(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    failed = 0

    def check(name: str, want: Callable[[Any, Any, Any], bool], **kw: Any) -> None:
        nonlocal failed
        began, Model.asked = time.monotonic(), []
        with tempfile.TemporaryDirectory() as d:
            end, made, version = job(Path(d), url, "spool", **kw)
        res = CLIResult(end.get("exit"), end.get("stdout") or "", "", 0, False)
        usage, settled = cli_usage(res.stdout), settlement_of(res)
        ok = want(end, made, usage)
        failed += not ok
        print(json.dumps({
            "check": name, "result": "PASS" if ok else "FAIL",
            "seconds": round(time.monotonic() - began, 1),
            "claude": version, "exit": end.get("exit"), "reason": end.get("reason"),
            "subtype": usage.subtype, "cost_usd": str(usage.cost_usd), "error": settled.error,
            "output_tokens": usage.output_tokens, "activity": end.get("activity"),
            "requests": len(Model.asked),
            **({} if ok else {"stderr": end.get("stderr"), "stdout": usage.is_error}),
        }), flush=True)  # fmt: skip

    Model.script = staticmethod(lambda n: WRITE if n == 0 else None)
    check(
        "a job uses its tools and reports its cost",
        lambda e, made, u: e.get("exit") == 0 and made == "made" and u.cost_usd is not None
        and u.cost_usd > 0 and (u.output_tokens or 0) >= 20
        and (e.get("activity") or {}).get("tools") == 1,
    )  # fmt: skip
    Model.script = staticmethod(
        lambda n: ("mcp__voice__speak", {"text": "hello"}) if n == 0 else None
    )
    check(
        "the listed voice service is used", lambda _, made, __: made == "spoken: hello", voice=True
    )
    check("a service that is not listed is not there", lambda _, made, __: made is None)
    Model.script = staticmethod(lambda n: ("Bash", {"command": f"echo {n}"}))
    check(
        "the turn limit stops it",
        lambda e, _, u: u.subtype == "error_max_turns" and u.is_error, max_turns=2,
    )  # fmt: skip
    Model.tokens = 100_000
    check(
        "the money limit stops it",
        lambda e, _, u: u.subtype == "error_max_budget_usd" and u.is_error, max_usd="0.50",
        max_turns=50,
    )  # fmt: skip
    Model.tokens, Model.delay = 10, 30.0
    check("cancelling stops it", lambda e, *_: e.get("reason") == "cancelled", cancel_after=6)
    check("the time limit stops it", lambda e, *_: e.get("reason") == "timeout", max_seconds=5)
    Model.delay, Model.status = 0.0, 401
    check("a refused login is an error", lambda e, *_: e.get("reason") == "login_refused")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
