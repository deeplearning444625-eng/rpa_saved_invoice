"""Per-job progress: remembers which cartons are already packed, and the Packing Plan URL, so a crash on
carton 4 of 7 can continue from carton 4 instead of starting again from carton 1.

Put this file at:  core/progress.py

The worker (rpa_worker.py) sets the env var RPA_JOB_PROGRESS to the progress file of the current job.
The packing step calls  mark_carton_done(carton)  right after each carton is finished successfully.
If nothing calls mark_carton_done, the worker behaves exactly like before (full restart on retry).
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

ENV = "RPA_JOB_PROGRESS"


def carton_id(carton) -> str:
    """Stable id of a carton = fingerprint of its content in the carton file."""
    raw = json.dumps(carton, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:12]


def _env_path():
    p = os.environ.get(ENV, "")
    return Path(p) if p else None


def load(path=None) -> dict:
    path = Path(path) if path else _env_path()
    if not path or not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save(data: dict, path=None) -> None:
    path = Path(path) if path else _env_path()
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def reset(path) -> None:
    save({"hook": False, "done": [], "plan_url": "", "saved_at": time.time()}, path)


def update(path=None, **kw) -> None:
    data = load(path)
    data.update(kw)
    data["saved_at"] = time.time()
    save(data, path)


def clear(path) -> None:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
    except Exception:
        pass


def mark_carton_done(carton) -> None:
    """Call this from the packing step right after one carton was completed successfully."""
    p = _env_path()
    if not p:
        return
    data = load(p)
    done = list(data.get("done", []))
    cid = carton_id(carton)
    if cid not in done:
        done.append(cid)
    data.update(hook=True, done=done, saved_at=time.time())
    save(data, p)


def remaining(cartons: list, path=None) -> list:
    done = set(load(path).get("done", []))
    return [c for c in cartons if carton_id(c) not in done]
