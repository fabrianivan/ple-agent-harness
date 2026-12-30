"""PLE harness: a lead engineer, a file gate, and an independent checker.

The lead does the task. A script then tests the files for mechanical faults. A
checker with a fresh context recomputes the result from the sources, and its
findings go back to the lead. This repeats while it finds something and time
remains. Every phase has its own deadline.
"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

import engine
import inventory
import openai
import prompts
import taskbridge

ROUNDS = int(os.environ.get("AUDIT_ROUNDS", "2"))
AUDIT_EFFORT = os.environ.get("AUDIT_EFFORT") or None
# shares of the task's time still left when each phase must have wrapped up
LEAD_RESERVE = float(os.environ.get("LEAD_RESERVE", "0.35"))
AUDIT_SHARE = 0.4  # of the time left when an audit starts
MIN_PHASE_SEC = 300
READ_ONLY = {"bash", "read_file", "view"}


def findings(text: str) -> tuple[bool, str]:
  """Reads a checker's answer.

  Returns:
    Whether the lead should revise, and what to tell it. An answer without
    valid JSON is passed on whole, unless it is empty.
  """
  blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
  try:
    data: Any = json.loads(blocks[-1]) if blocks else None
  except ValueError:
    data = None
  if not isinstance(data, dict):
    return bool(text.strip()), text.strip()
  out = []
  for key, title in (("hard_failures", "HARD FAILURES"), ("defects", "DEFECTS")):
    items = data.get(key)
    for n, item in enumerate(items if isinstance(items, list) else [], 1):
      item = item if isinstance(item, dict) else {"what": item}
      out.append(
          f"{title} {n}: {item.get('what', '')}\n  evidence:"
          f" {item.get('evidence', '')}\n  suggested fix: {item.get('fix', '')}"
      )
  goal = data.get("objective")
  if isinstance(goal, dict) and goal.get("applies") and goal.get("how"):
    out.append(
        f"OBJECTIVE: now {goal.get('current')}, the checker found or estimates"
        f" {goal.get('best_found')}. {goal['how']}"
    )
  return bool(out), "\n".join(out)


class Job:
  """One task, from the first look to the final message."""

  def __init__(self, session: taskbridge.Session):
    self.session = session
    self.lead = engine.Agent(session, prompts.LEAD)
    self.shown: set[str] = set()  # file faults the lead already answered for

  def left(self) -> float:
    left = self.session.time_left()
    return float("inf") if left is None else left

  async def phase(self, agent: engine.Agent, reserve: float) -> str:
    """Runs one phase, and keeps the job alive if the model endpoint fails."""
    try:
      return await agent.work(None if self.left() == float("inf") else reserve)
    except (openai.OpenAIError, engine.OutOfTime) as exc:
      await self.session.log(f"phase ended by the model endpoint: {exc}"[:500])
      return agent.answer

  async def tell(self, text: str) -> str:
    """Sends the lead back to work with `text`, to the end of the task."""
    self.lead.messages.append({"role": "user", "content": text})
    return await self.phase(self.lead, engine.FINISH_MARGIN_SEC)

  async def gate(self) -> inventory.Inventory:
    """Checks the files, and has the lead look at faults it has not seen."""
    files = await inventory.take(self.session)
    faults = {*files.faults, *files.missing}
    if (
        files.suspect
        and not (faults and faults <= self.shown)
        and self.left() > MIN_PHASE_SEC
    ):
      self.shown |= faults
      await self.tell(prompts.FILES_WRONG.format(files=files.report()))
      files = await inventory.take(self.session)
    return files

  async def audit(self, files: inventory.Inventory) -> str:
    """Has a checker with a fresh context examine the work."""
    left = self.left()
    reserve = 0 if left == float("inf") else left * (1 - AUDIT_SHARE)
    checker = engine.Agent(
        self.session, prompts.AUDITOR, publish=False, effort=AUDIT_EFFORT
    )
    checker.tools = [
        t for t in checker.tools if t["function"]["name"] in READ_ONLY
    ]
    await checker.start(
        prompts.AUDIT_TASK.format(
            task=self.session.instruction,
            summary=self.lead.answer,
            files=files.report(),
        ),
        reserve,
    )
    return await self.phase(checker, reserve)

  async def run(self) -> str:
    session, total = self.session, self.left()
    await inventory.mark(session)
    # a short task gets no audit, so its lead may use all the time
    short = total * LEAD_RESERVE < 2 * MIN_PHASE_SEC
    reserve = 0 if total == float("inf") else total * LEAD_RESERVE
    if short:
      reserve = min(engine.FINISH_MARGIN_SEC, total / 4)
    await self.lead.start(session.instruction, reserve)
    await self.phase(self.lead, reserve)
    files = await self.gate()
    for n in range(0 if short else ROUNDS):
      if self.left() < 2 * MIN_PHASE_SEC + engine.FINISH_MARGIN_SEC:
        break
      report = await self.audit(files)
      after = await inventory.take(session)
      revise, text = findings(report)
      changed = sorted(
          p
          for p in files.digest.keys() | after.digest.keys()
          if files.digest.get(p) != after.digest.get(p)
      )
      if files.known and after.known and changed:
        revise = True
        text += (
            "\nFILES CHANGED DURING THE CHECK (restore them if they are wrong):\n"
            + "\n".join(changed[:40])
        )
      await session.log(f"audit {n + 1}: {'revise' if revise else 'pass'}\n{text}"[:8000])
      if not revise:
        break
      await self.tell(prompts.REVISE.format(findings=text, files=after.report()))
      files = await self.gate()
    return self.lead.answer


async def solve(session: taskbridge.Session) -> str:
  """Runs one task and returns the final message."""
  print(f"task: workdir {session.workdir}, model {engine.MODEL}", file=sys.stderr)
  return await Job(session).run()


if __name__ == "__main__":
  taskbridge.run(solve)
