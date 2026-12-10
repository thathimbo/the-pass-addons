"""Time estimates for steps, from whatever AI Home Assistant is set up with.

Every step (task) gets `estimate_min` when it is created, in this order:
  given   - the creator passed estimate_min (API, desk page)
  ai      - Home Assistant's AI answered (see below)
  default - the add-on option estimate_default_min (25), when the AI is off or fails

The model is not hardcoded: HTC asks Home Assistant, which routes to whatever is set up
there. `estimate_agent` picks how:
  ""                 AI off, every step gets the default
  "ai_task"          ai_task.generate_data with HA's preferred AI Task entity
  "ai_task.<name>"   ai_task.generate_data with that entity (structured: {"minutes": N})
  anything else      an Assist conversation agent id, e.g. "conversation.openai_conversation";
                     HTC posts to /api/conversation/process and reads the first number in the reply

Inside the add-on HA is reached through the Supervisor proxy (http://supervisor/core/api with
SUPERVISOR_TOKEN; the add-on has homeassistant_api: true). Outside, set PASS_HA_URL/PASS_HA_TOKEN.

Calls run on a background thread so no AI call ever sits inside a database transaction.
A slip that prints before its estimate lands waits a few seconds, then falls back to the default.
"""
from __future__ import annotations

import json
import logging
import queue
import re
import threading
import urllib.request

log = logging.getLogger("pass.estimate")

MIN_MIN, MAX_MIN = 5, 180


def clamp_round(minutes) -> int | None:
    """Round to the nearest 5 and keep it within 5..180. None if it isn't a number."""
    try:
        m = float(minutes)
    except (TypeError, ValueError):
        return None
    if m != m or m <= 0:  # NaN or nonsense
        return None
    m = int(round(m / 5.0) * 5)
    return max(MIN_MIN, min(MAX_MIN, m))


def first_number(text: str) -> float | None:
    """'About 20 minutes.' -> 20; '1.5 hours' -> 90; '1h 30m' -> 90."""
    t = (text or "").lower()
    h = re.search(r"(\d+(?:\.\d+)?)\s*(?:h|hr|hrs|hour|hours)\b", t)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:m|min|mins|minute|minutes)\b", t)
    if h:
        return float(h.group(1)) * 60 + (float(m.group(1)) if m else 0)
    n = re.search(r"\d+(?:\.\d+)?", t)
    return float(n.group(0)) if n else None


def build_prompt(ctx: dict) -> str:
    lines = [
        "You estimate how long one step of a personal task takes.",
        "Assume one person working focused, starting now, with what they need at hand.",
        f"Project: {ctx.get('project_title') or '-'}",
    ]
    notes = (ctx.get("project_notes") or "").strip()
    if notes:
        lines.append(f"Project notes: {notes[:300]}")
    others = [s for s in (ctx.get("other_steps") or []) if s][:10]
    if others:
        lines.append("Other steps on this project: " + "; ".join(others))
    lines.append(f"This step: {ctx.get('title') or '-'}")
    if ctx.get("first_step"):
        lines.append(f"Smallest first bit: {ctx['first_step']}")
    lines.append(f"Answer with only the number of minutes ({MIN_MIN}-{MAX_MIN}), nothing else.")
    return "\n".join(lines)


class HAClient:
    """Tiny Home Assistant REST client (stdlib only)."""

    def __init__(self, base_url: str, token: str, timeout: float = 20.0):
        self.base = (base_url or "").rstrip("/")
        self.token = token or ""
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.base and self.token)

    def post(self, path: str, body: dict, timeout: float | None = None) -> dict:
        req = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
            return json.loads(r.read().decode() or "{}")


def ask_ha(client: HAClient, agent: str, ctx: dict) -> int | None:
    """One estimate from HA's AI, in whole minutes (rounded/clamped), or None."""
    prompt = build_prompt(ctx)
    if agent == "ai_task" or agent.startswith("ai_task."):
        body = {
            "task_name": "HTC step estimate",
            "instructions": prompt,
            "structure": {"minutes": {
                "description": "Estimated minutes for this step",
                "required": True,
                "selector": {"number": {"min": MIN_MIN, "max": MAX_MIN, "step": 5}},
            }},
        }
        if agent.startswith("ai_task."):
            body["entity_id"] = agent
        res = client.post("/services/ai_task/generate_data?return_response", body)
        data = (res.get("service_response") or res).get("data")
        if isinstance(data, dict):
            return clamp_round(data.get("minutes"))
        return clamp_round(first_number(str(data)))
    res = client.post("/conversation/process", {"text": prompt, "agent_id": agent, "language": "en"})
    speech = (((res.get("response") or {}).get("speech") or {}).get("plain") or {}).get("speech", "")
    return clamp_round(first_number(speech))


BREAKDOWN_PROMPT = """Break this project into concrete next steps for one person with ADHD/autism.
Each step: one physical, unambiguous action that starts with a verb, doable in one sitting
(5-60 minutes), in the order they should be done. 3 to 8 steps. No vague steps like "plan" or "research".
Give minutes for each step.

Project: {title}
{notes}"""


def parse_steps(data) -> list[dict]:
    """Normalise an AI breakdown into [{title, estimate_min}] (titles trimmed, max 8)."""
    if isinstance(data, str):
        try:
            data = json.loads(data[data.find("{"):data.rfind("}") + 1] or data[data.find("["):data.rfind("]") + 1])
        except Exception:
            lines = [l.strip(" -*0123456789.)\t") for l in data.splitlines()]
            return [{"title": l[:120]} for l in lines if len(l) > 2][:8]
    if isinstance(data, dict):
        data = data.get("steps") or []
    out = []
    for st in data or []:
        if isinstance(st, str):
            st = {"title": st}
        if not isinstance(st, dict):
            continue
        t = str(st.get("title") or st.get("step") or "").strip()
        if t:
            item = {"title": t[:120]}
            m = clamp_round(st.get("minutes") or st.get("estimate_min"))
            if m:
                item["estimate_min"] = m
            out.append(item)
    return out[:8]


BREAKDOWN_TIMEOUT = 120.0  # local models can take a minute to write 8 steps


def ask_breakdown(client: HAClient, agent: str, title: str, notes: str = "") -> list[dict]:
    prompt = BREAKDOWN_PROMPT.format(title=title, notes=("Notes: " + notes[:800]) if notes else "")
    if agent == "ai_task" or agent.startswith("ai_task."):
        body = {"task_name": "HTC project breakdown", "instructions": prompt,
                "structure": {"steps": {"description": "Ordered steps, each an object with title and minutes",
                                        "required": True, "selector": {"object": {}}}}}
        if agent.startswith("ai_task."):
            body["entity_id"] = agent
        res = client.post("/services/ai_task/generate_data?return_response", body, timeout=BREAKDOWN_TIMEOUT)
        return parse_steps((res.get("service_response") or res).get("data"))
    res = client.post("/conversation/process", {
        "text": prompt + '\nReply with JSON only: {"steps":[{"title":"...","minutes":15}]}',
        "agent_id": agent, "language": "en"}, timeout=BREAKDOWN_TIMEOUT)
    speech = (((res.get("response") or {}).get("speech") or {}).get("plain") or {}).get("speech", "")
    return parse_steps(speech)


class _Pending:
    __slots__ = ("done", "minutes")

    def __init__(self):
        self.done = threading.Event()
        self.minutes: int | None = None


class Estimator:
    """Background estimator. `request` queues a step (call after commit); `wait` gives the
    answer to a slip that is about to print; `store` is how answers reach the database."""

    def __init__(self, agent: str, default_min: int, client: HAClient | None,
                 store, start_worker: bool = True, ask=ask_ha):
        self.agent = (agent or "").strip()
        self.default = clamp_round(default_min) or 25
        self.client = client
        self.store = store          # store(task_id, minutes, source) -> None
        self.ask = ask
        self._pending: dict[int, _Pending] = {}
        self._lock = threading.Lock()
        self._q: queue.Queue = queue.Queue()
        self.last_error = ""
        self.async_ = start_worker
        if start_worker and self.enabled:
            threading.Thread(target=self._worker, daemon=True, name="pass-estimate").start()

    @property
    def enabled(self) -> bool:
        return bool(self.agent) and bool(self.client and self.client.configured)

    def breakdown(self, title: str, notes: str = "") -> list[dict]:
        """Steps for a title-only project, or [] (AI off or failed)."""
        if not self.enabled:
            return []
        try:
            for attempt in (1, 2):   # one retry: local models sometimes stall or ramble
                try:
                    steps = ask_breakdown(self.client, self.agent, title, notes)
                    if steps:
                        return steps
                except Exception as e:  # noqa: BLE001
                    self.last_error = f"breakdown: {e}"[:200]
            return []
        except Exception as e:  # noqa: BLE001
            self.last_error = f"breakdown: {e}"[:200]
            return []

    def status(self) -> dict:
        return {"agent": self.agent or "off", "enabled": self.enabled, "default_min": self.default,
                "queued": self._q.qsize(), "last_error": self.last_error}

    def request(self, task_id: int, ctx: dict):
        """Queue an estimate. Without the AI, the default is stored right away."""
        if not self.enabled:
            self.store(task_id, self.default, "default")
            return
        with self._lock:
            if task_id in self._pending:
                return
            self._pending[task_id] = _Pending()
        if self.async_:
            self._q.put((task_id, ctx))
        else:
            self._run(task_id, ctx)

    def wait(self, task_id: int, ctx: dict, timeout: float = 5.0) -> tuple[int, str]:
        """Minutes for a slip that is printing now: the AI's answer if it lands within
        `timeout`, else the default. Never touches the database (the caller holds it)."""
        if not self.enabled:
            return self.default, "default"
        with self._lock:
            pend = self._pending.get(task_id)
        if pend is None:
            self.request(task_id, ctx)
            with self._lock:
                pend = self._pending.get(task_id)
        if pend is not None and pend.done.wait(timeout) and pend.minutes:
            return pend.minutes, "ai"
        return self.default, "default"

    def _run(self, task_id: int, ctx: dict):
        minutes = None
        try:
            minutes = self.ask(self.client, self.agent, ctx)
            self.last_error = "" if minutes else "no number in the AI's answer"
        except Exception as e:  # noqa: BLE001  HA down, agent missing, timeout...
            self.last_error = f"{type(e).__name__}: {e}"
            log.warning("estimate for task %s failed: %s", task_id, self.last_error)
        with self._lock:
            pend = self._pending.pop(task_id, None)
        if pend:
            pend.minutes = minutes
            pend.done.set()
        try:
            self.store(task_id, minutes or self.default, "ai" if minutes else "default")
        except Exception:  # noqa: BLE001
            log.exception("could not store estimate for task %s", task_id)

    def _worker(self):
        while True:
            task_id, ctx = self._q.get()
            try:
                self._run(task_id, ctx)
            finally:
                self._q.task_done()

    def drain(self, timeout: float = 10.0):
        """Wait for queued estimates (tests)."""
        import time
        end = time.time() + timeout
        while self._q.unfinished_tasks and time.time() < end:
            time.sleep(0.02)
