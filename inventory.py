"""Finds the files an agent changed and tests them for mechanical faults.

`SCRIPT` runs with the task container's python3 and uses only its standard
library. It reads nothing but the task text and files the agent changed.
"""

from __future__ import annotations

import json
import os
import re
import shlex

import taskbridge

# where to look for changed files; the tests narrow it to their own folder
ROOT = os.environ.get("INVENTORY_ROOT") or "/"
MARKER = "/tmp/.harness_start"
SCRIPT_PATH = "/tmp/.harness_inventory.py"

SCRIPT = r'''
import hashlib, json, os, re, sys, zipfile
marker, wanted = os.stat(sys.argv[1]).st_mtime_ns, json.loads(sys.argv[2])
SKIP = {"/proc", "/sys", "/dev", "/run", "/tmp", "/usr", "/lib", "/bin", "/sbin", "/etc", "/var", "/boot"}
NAMES = {"__pycache__", ".git", ".cache", ".config", ".local", "node_modules"}
HOLD = re.compile(r"\b(TODO|TBD|FIXME|lorem ipsum|placeholder|insert .{1,30} here)\b", re.I)
files, faults = [], []
def text_of(path, name):
    if name.endswith((".docx", ".xlsx", ".pptx")):
        with zipfile.ZipFile(path) as z:
            xml = [n for n in z.namelist() if n.endswith(".xml") and n.startswith(("word/", "xl/", "ppt/"))]
            return " ".join(re.sub(r"<[^>]+>", " ", z.read(n)[:4000000].decode("utf-8", "replace")) for n in xml)
    if name.endswith((".md", ".txt", ".csv", ".json", ".yaml", ".yml", ".html", ".xml")):
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(4000000)
    return ""
for root, dirs, names in os.walk(sys.argv[3]):
    dirs[:] = [d for d in dirs if os.path.join(root, d) not in SKIP and d not in NAMES]
    for n in names:
        p = os.path.join(root, n)
        try:
            st = os.lstat(p)
            if st.st_ctime_ns < marker or not os.path.isfile(p):
                continue
            h = hashlib.sha256()
            with open(p, "rb") as f:
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
            files.append([p, st.st_size, h.hexdigest()[:16]])
            low = n.lower()
            if os.path.islink(p):
                faults.append(p + ": is a symbolic link; graders get regular files only")
            if st.st_size == 0:
                faults.append(p + ": is empty")
                continue
            if low.endswith((".zip", ".docx", ".xlsx", ".pptx")):
                with zipfile.ZipFile(p) as z:
                    bad = z.testzip()
                    if bad:
                        faults.append(p + ": corrupt member " + bad)
                    if low.endswith(".zip"):
                        empty = [i.filename for i in z.infolist() if not i.is_dir() and i.file_size == 0]
                        if not z.namelist() or empty:
                            faults.append(p + ": empty archive or members " + ", ".join(empty[:10]))
            if low.endswith(".json"):
                with open(p, encoding="utf-8") as f:
                    json.load(f)
            if low.endswith(".pdf"):
                with open(p, "rb") as f:
                    if b"%PDF" not in f.read(1024):
                        faults.append(p + ": is not a PDF")
            hits = sorted({m.group(0) for m in HOLD.finditer(text_of(p, low))})
            if hits:
                faults.append(p + ": may hold placeholder text: " + ", ".join(hits[:5]))
        except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as e:
            faults.append(p + ": cannot be opened: " + str(e)[:200])
missing = [p for p in wanted if not os.path.exists(p)]
print("INVENTORY" + json.dumps({"files": sorted(files), "faults": faults, "missing": missing}))
'''


def named_paths(task: str) -> list[str]:
  """Returns absolute file paths, extension included, that the task names."""
  found = re.findall(r"(?<![\w./:])(/(?:[\w.\-]+/)+[\w.\-]*\.[A-Za-z][A-Za-z0-9]{1,5})\b", task)
  return sorted(set(found))[:200]


class Inventory:
  """The state of the files an agent changed, at one moment."""

  def __init__(self, data: dict | None):
    data = data or {}
    self.known = bool(data)
    self.files = data.get("files", [])
    self.faults = data.get("faults", [])
    self.missing = data.get("missing", [])

  @property
  def digest(self) -> dict[str, str]:
    return {path: digest for path, _, digest in self.files}

  @property
  def suspect(self) -> bool:
    return self.known and bool(self.faults or self.missing or not self.files)

  def report(self) -> str:
    """Formats the inventory for a prompt."""
    if not self.known:
      return "(not available: check the files yourself)"
    lines = [f"{path} ({size} bytes)" for path, size, _ in self.files[:80]]
    if len(self.files) > 80:
      lines.append(f"... and {len(self.files) - 80} more")
    out = "Files created or changed:\n" + ("\n".join(lines) or "none")
    if self.missing:
      out += "\nNamed in the task but absent (some may be examples):\n" + "\n".join(self.missing)
    if self.faults:
      out += "\nPossible faults:\n" + "\n".join(self.faults[:40])
    return out


async def mark(session: taskbridge.Session) -> None:
  """Records the start of the work, before the agent changes anything."""
  await session.exec(f"touch {MARKER}; mkdir -p /tmp/work /tmp/audit; sleep 0.05")


async def take(session: taskbridge.Session) -> Inventory:
  """Inspects the task container; never raises for a container without python."""
  try:
    await session.write_file(SCRIPT_PATH, SCRIPT)
    wanted = shlex.quote(json.dumps(named_paths(session.instruction)))
    done = await session.exec(f"python3 -I {SCRIPT_PATH} {MARKER} {wanted} {shlex.quote(ROOT)}", 300)
    line = [x for x in done["output"].splitlines() if x.startswith("INVENTORY")]
    return Inventory(json.loads(line[-1][len("INVENTORY"):]) if line else None)
  except (taskbridge.TaskError, ValueError, KeyError) as exc:
    await session.log(f"inventory failed: {exc}")
    return Inventory(None)
