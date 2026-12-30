"""Renders PDF pages and pictures from the task container as model images."""

from __future__ import annotations

import base64
import io
import shlex
import threading
from typing import Any

from PIL import Image
import pypdfium2
import taskbridge

MAX_BYTES = 80_000_000  # the serve container has 4 GB of memory
PART = 9_000_000  # under the evaluator's 10 MB read limit
MAX_SIDE = 1568  # pixels on the long side of the image sent
MAX_PNG = 700_000  # a larger image is sent as JPEG
PART_PATH = "/tmp/.view_part"

PDFIUM = threading.Lock()  # PDFium is not thread-safe
Image.MAX_IMAGE_PIXELS = 400_000_000


async def fetch(session: taskbridge.Session, path: str) -> bytes:
  """Reads a file of any size up to MAX_BYTES from the task container."""
  first = await session.read_result(path)
  if not first.get("ok"):
    raise taskbridge.TaskError(first.get("error"))
  if not first.get("truncated"):
    return base64.b64decode(first["content_b64"])
  size = int(first.get("size") or 0)
  if size > MAX_BYTES:
    raise taskbridge.TaskError(
        f"{path} is {size} bytes, too large to view; extract the page first"
    )
  parts = []
  for n in range(0, size, PART):
    done = await session.exec(
        f"tail -c +{n + 1} {shlex.quote(path)} | head -c {PART} > {PART_PATH}"
    )
    if done["exit_code"]:
      raise taskbridge.TaskError(done["output"])
    parts.append(await session.read_file(PART_PATH))
  await session.exec(f"rm -f {PART_PATH}")
  return b"".join(parts)


def _region(region: Any) -> tuple[float, float, float, float]:
  """Validates a zoom region given as page fractions."""
  if not region:
    return (0.0, 0.0, 1.0, 1.0)
  values = [min(1.0, max(0.0, float(v))) for v in region]
  if len(values) != 4 or values[2] - values[0] < 0.01 or values[3] - values[1] < 0.01:
    raise ValueError("region is [left, top, right, bottom] as fractions, 0 to 1")
  return tuple(values)


def render(data: bytes, page: int = 1, region: Any = None) -> tuple[str, str]:
  """Renders one page or picture.

  Args:
    data: The file's bytes.
    page: 1-based page of a PDF.
    region: Optional `[left, top, right, bottom]` fractions to zoom into.

  Returns:
    A data URL and a note on what it shows.
  """
  left, top, right, bottom = _region(region)
  if data[:1024].lstrip().startswith(b"%PDF"):
    with PDFIUM:
      doc = pypdfium2.PdfDocument(data)
      try:
        if page > len(doc):
          raise ValueError(f"the PDF has {len(doc)} pages")
        sheet = doc[page - 1]
        w, h = sheet.get_size()
        # crop is what to cut from each side: left, bottom, right, top
        image = sheet.render(
            scale=MAX_SIDE / max((right - left) * w, (bottom - top) * h),
            crop=(left * w, (1 - bottom) * h, (1 - right) * w, top * h),
        ).to_pil().convert("RGB")
        note = f"page {page} of {len(doc)}"
      finally:
        doc.close()
    out = io.BytesIO()
    image.save(out, "PNG")
    png = out.getvalue()
  else:
    with Image.open(io.BytesIO(data)) as picture:
      w, h = picture.size
      image = picture.convert("RGB").crop(
          (int(left * w), int(top * h), int(right * w), int(bottom * h))
      )
    image.thumbnail((MAX_SIDE, MAX_SIDE))
    out = io.BytesIO()
    image.save(out, "PNG")
    png, note = out.getvalue(), f"picture of {w}x{h} pixels"
  kind = "png"
  if len(png) > MAX_PNG:
    out = io.BytesIO()
    with Image.open(io.BytesIO(png)) as big:
      big.convert("RGB").save(out, "JPEG", quality=85)
    png, kind = out.getvalue(), "jpeg"
  if region:
    note += f", region {[left, top, right, bottom]}"
  return f"data:image/{kind};base64," + base64.b64encode(png).decode(), note
