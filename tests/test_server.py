"""Starts serve.py for real: WebSocket protocol, OpenAI SDK and SSE stream."""

import asyncio
import base64
import http.server
import json
import os
import socket
import subprocess
import sys
import threading

import websockets

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PASS = '```json\n{"hard_failures": [], "defects": []}\n```'


class Model(http.server.BaseHTTPRequestHandler):
  """Lead: one bash call, then an answer. Checker: passes the work."""

  requests = []

  def log_message(self, *_):
    pass

  def do_POST(self):
    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
    self.requests.append(body)
    called = any(m["role"] == "tool" for m in body["messages"])
    if "independent checking engineer" in json.dumps(body["messages"][0]):
      delta, finish = {"content": PASS}, "stop"
    elif called:
      delta, finish = {"content": "Delivered out.txt."}, "stop"
    else:
      args = json.dumps({"command": "echo 42 > $PWD/out.txt"})
      call = {"index": 0, "id": "c1", "type": "function",
              "function": {"name": "bash", "arguments": args}}
      delta, finish = {"tool_calls": [call]}, "tool_calls"
    self.send_response(200)
    self.send_header("Content-Type", "text/event-stream")
    self.end_headers()
    base = {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m"}
    for d, f in ((delta, None), ({}, finish)):
      chunk = {**base, "choices": [{"index": 0, "delta": d, "finish_reason": f}]}
      self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
    self.wfile.write(b"data: [DONE]\n\n")


def free_port():
  with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    return s.getsockname()[1]


async def evaluate(port, folder):
  for _ in range(100):
    try:
      ws = await websockets.connect(f"ws://127.0.0.1:{port}", max_size=2**24)
      break
    except OSError:
      await asyncio.sleep(0.2)
  async with ws:
    await ws.send(json.dumps({
        "type": "task", "protocol": 1, "session": "s", "workdir": folder,
        "instruction": f"Write 42 to {folder}/out.txt", "mcp_servers": [],
        "limits": {"agent_timeout_sec": 21600, "exec_timeout_sec": 600},
    }))
    async for frame in ws:
      m = json.loads(frame)
      if m["type"] in ("done", "error"):
        return m
      if m["type"] == "exec":
        p = subprocess.run(["bash", "-c", m["command"]], cwd=folder,
                           capture_output=True, text=True)
        out = {"exit_code": p.returncode, "output": p.stdout + p.stderr,
               "truncated": False, "timed_out": False}
      elif m["type"] == "write_file":
        data = base64.b64decode(m["content_b64"])
        with open(m["path"], "wb") as f:
          f.write(data)
        out = {"ok": True, "size": len(data)}
      else:
        continue
      await ws.send(json.dumps({"type": "result", "id": m["id"], **out}))


def test_end_to_end():
  folder = os.path.expanduser("~/.ple-test/server")
  os.makedirs(folder, exist_ok=True)
  model = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Model)
  threading.Thread(target=model.serve_forever, daemon=True).start()
  port = free_port()
  env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
  env |= {"PORT": str(port), "INVENTORY_ROOT": folder, "MODEL_NAME": "claude-test", "MODEL_API_KEY": "k",
          "MODEL_BASE_URL": f"http://127.0.0.1:{model.server_port}/v1"}
  server = subprocess.Popen([sys.executable, os.path.join(ROOT, "serve.py")], env=env)
  try:
    done = asyncio.run(asyncio.wait_for(evaluate(port, folder), 60))
  finally:
    server.kill()
    model.shutdown()
  assert done == {"type": "done", "final_message": "Delivered out.txt."}
  assert open(folder + "/out.txt").read() == "42\n"
  assert len(Model.requests) == 3
  assert Model.requests[0]["reasoning_effort"] == "max"
