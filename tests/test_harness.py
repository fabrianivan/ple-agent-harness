"""Runs the harness against a scripted model and a local shell.

These tests cover control flow only. They say nothing about task scores.
"""

import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import types
import zipfile

os.environ.setdefault("MODEL_NAME", "claude-test")
os.environ.setdefault("MODEL_BASE_URL", "http://127.0.0.1:9/v1")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image
import engine
import inventory
import openai
import pypdfium2
import pytest
import serve
import vision


class Shell:
  """Stands in for the evaluator: runs requests on this machine."""

  def __init__(self, workdir, seconds=21600):
    self.workdir, self.seconds = str(workdir), seconds
    self.instruction = f"Write the answer to {workdir}/out.json"
    self.limits, self.mcp_servers = {"exec_timeout_sec": 600}, []
    self.final_message, self.lines = "", []

  def time_left(self):
    return self.seconds

  async def exec(self, command, timeout_sec=120):
    p = subprocess.run(
        ["bash", "-c", command], cwd=self.workdir, capture_output=True, text=True
    )
    return {"exit_code": p.returncode, "output": p.stdout + p.stderr}

  async def read_result(self, path):
    data = open(path, "rb").read()
    return {
        "ok": True,
        "content_b64": base64.b64encode(data[:10_000_000]).decode(),
        "size": len(data),
        "truncated": len(data) > 10_000_000,
    }

  async def read_file(self, path):
    return base64.b64decode((await self.read_result(path))["content_b64"])

  async def write_file(self, path, data, append=False):
    data = data.encode() if isinstance(data, str) else data
    with open(path, "ab" if append else "wb") as f:
      f.write(data)
    return os.path.getsize(path)

  async def log(self, text):
    self.lines.append(text)

  async def usage(self, *_):
    pass


def reply(text="", **call):
  r = engine.Reply()
  r.text, r.finish = text, "tool_calls" if call else "stop"
  if call:
    r.calls[0] = {
        "id": "c1", "name": call["name"], "arguments": json.dumps(call["args"]),
        "extra": {}, "function_extra": {},
    }
  return r


def script(monkeypatch, lead, checker):
  """Answers model calls from two lists, by role; records the prompts."""
  seen = []

  async def stream(self, messages, tool_choice, reserve, head=None):
    seen.append((self.publish, json.loads(json.dumps(messages)), self.tools))
    step = (lead if self.publish else checker).pop(0)
    if isinstance(step, Exception):
      raise step
    return step

  monkeypatch.setattr(engine.Agent, "stream", stream)
  return seen


@pytest.fixture(name="shell")
def _shell(tmp_path, monkeypatch):
  # the inventory skips /tmp, so the project folder must live elsewhere
  base = os.path.expanduser("~/.ple-test")
  os.makedirs(base, exist_ok=True)
  folder = os.path.join(base, tmp_path.name)
  subprocess.run(["rm", "-rf", folder], check=True)
  os.makedirs(folder)
  monkeypatch.setattr(inventory, "ROOT", folder)
  yield Shell(folder)
  subprocess.run(["rm", "-rf", folder], check=True)


def bash(command):
  return reply(name="bash", args={"command": command})


def verdict(**data):
  return reply("Checked.\n```json\n" + json.dumps(data) + "\n```")


def test_clean_pass(shell, monkeypatch):
  seen = script(
      monkeypatch,
      [bash("echo '{\"a\": 1}' > out.json"), reply("Delivered out.json.")],
      [verdict(hard_failures=[], defects=[], objective={"applies": False})],
  )
  assert asyncio.run(serve.solve(shell)) == "Delivered out.json."
  assert shell.final_message == "Delivered out.json."
  checker = [s for s in seen if not s[0]][0]
  assert {t["function"]["name"] for t in checker[2]} <= serve.READ_ONLY
  assert shell.instruction in checker[1][1]["content"]


def test_findings_go_back_to_lead(shell, monkeypatch):
  bad = {"what": "load too low", "evidence": "sheet S1", "fix": "use 50 psf"}
  seen = script(
      monkeypatch,
      [bash("echo '{}' > out.json"), reply("v1"),
       bash("echo '{\"b\": 2}' > out.json"), reply("v2")],
      [verdict(hard_failures=[bad]), verdict(hard_failures=[])],
  )
  assert asyncio.run(serve.solve(shell)) == "v2"
  assert any("use 50 psf" in json.dumps(m) for own, m, _ in seen if own)
  assert shell.final_message == "v2"  # the checker's text is never published


def test_missing_file_is_sent_back_before_audit(shell, monkeypatch):
  seen = script(
      monkeypatch,
      [reply("done!"), bash("echo '{}' > out.json"), reply("really done")],
      [verdict(hard_failures=[])],
  )
  assert asyncio.run(serve.solve(shell)) == "really done"
  assert "automatic check of the files" in json.dumps(seen[1][1])


def test_checker_edits_are_flagged(shell, monkeypatch):
  seen = script(
      monkeypatch,
      [bash("echo '{}' > out.json"), reply("v1"), reply("v1 restored")],
      [bash("echo '{\"x\": 9}' > out.json"), verdict(), verdict()],
  )
  assert asyncio.run(serve.solve(shell)) == "v1 restored"
  assert any("FILES CHANGED DURING THE CHECK" in json.dumps(m) for own, m, _ in seen if own)


def test_endpoint_failure_keeps_answer(shell, monkeypatch):
  script(
      monkeypatch,
      [bash("echo '{}' > out.json"), reply("v1")],
      [openai.OpenAIError("down")],
  )
  assert asyncio.run(serve.solve(shell)) == "v1"


def test_short_task_skips_audit(shell, monkeypatch):
  shell.seconds = 900
  script(monkeypatch, [bash("echo '{}' > out.json"), reply("quick")], [])
  assert asyncio.run(serve.solve(shell)) == "quick"


def test_inventory_faults(shell):
  async def go():
    await inventory.mark(shell)
    with open(shell.workdir + "/out.json", "w") as f:
      f.write("{broken")
    with zipfile.ZipFile(shell.workdir + "/memo.docx", "w") as z:
      z.writestr("word/document.xml", "<w:t>Load: TBD</w:t>")
    open(shell.workdir + "/empty.csv", "w").close()
    return await inventory.take(shell)

  report = asyncio.run(go()).report()
  assert "out.json: cannot be opened" in report
  assert "TBD" in report and "empty.csv: is empty" in report


def test_view_pdf_and_image_turn(shell, monkeypatch):
  doc = pypdfium2.PdfDocument.new()
  doc.new_page(400, 200)
  doc.save(shell.workdir + "/a.pdf")
  url, note = vision.render(open(shell.workdir + "/a.pdf", "rb").read(), 1, [0, 0, 0.5, 1])
  size = Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))).size
  assert abs(size[0] - size[1]) <= 2 and "page 1 of 1" in note
  seen = script(
      monkeypatch,
      [reply(name="view", args={"path": "a.pdf"}),
       bash("echo '{}' > out.json"), reply("ok")],
      [verdict()],
  )
  asyncio.run(serve.solve(shell))
  turns = seen[1][1]
  assert [m["role"] for m in turns[-2:]] == ["tool", "user"]
  assert engine.is_image_turn(turns[-1])
  assert engine.marked(turns)[-1]["content"][-1]["cache_control"]


def test_large_file_is_read_in_parts(shell):
  path = shell.workdir + "/big.bin"
  data = os.urandom(1000) * 21_000
  with open(path, "wb") as f:
    f.write(data)
  assert asyncio.run(vision.fetch(shell, path)) == data


def test_findings_without_json():
  assert serve.findings("The beam is short.") == (True, "The beam is short.")
  assert serve.findings("") == (False, "")
  goal = {"applies": True, "current": 10, "best_found": 8, "how": "swap W12"}
  assert "swap W12" in serve.findings("```json\n" + json.dumps({"objective": goal}) + "\n```")[1]
