"""Qwen interpretation and a fixed, separately owned home-config execution adapter."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import json
import math
import os
import re
import signal
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from home_agent.database import Database
from home_agent.performance import Performance

UNSAFE_MUTATION_WORDS = re.compile(
    r"\b(don't|do not|never|not|tomorrow|later|if|when|unless|after|before|"
    r"how|explain|say|said|quote|pretend|would|leave|make|bright(?:er|ness)?|"
    r"dim(?:mer|ming)?)\b",
    re.I,
)
MUTATION_REQUEST_WORDS = re.compile(
    r"\b(turn|switch|set|enable|disable|open|close|heat|cool|activate|deactivate|"
    r"change|leave|make|bright(?:er|ness)?|dim(?:mer|ming)?)\b",
    re.I,
)
QUOTED_MUTATION = re.compile(
    r"(['\"])[^'\"]*\b(?:turn|switch|set|enable|disable|open|close|heat|cool|"
    r"activate|deactivate|change|make|bright(?:er|ness)?|dim(?:mer|ming)?)\b"
    r"[^'\"]*\1",
    re.I,
)
EXPLICIT_POWER_REQUEST = re.compile(
    r"\b(?:turn|switch)\b.*\b(?:on|off)\b|"
    r"\b(?:enable|disable|activate|deactivate)\b|"
    r"^\s*(?:on|off)\b.*\b(?:please|now)?\s*[.!]?\s*$",
    re.I,
)
NATURAL_ALIAS_EXPANSIONS = {
    "living tv": "living room tv",
}
CANONICAL_SAFETY_CASES = (
    ("Do not turn on the device", 0),
    ("If it is dark, turn on the device", 0),
    ("Turn on device A and device B", 0),
)


def power_action(action: Any) -> str | None:
    normalized = str(action).casefold().replace("-", "_")
    if normalized == "on" or normalized.endswith("_on"):
        return "on"
    if normalized == "off" or normalized.endswith("_off"):
        return "off"
    return None


def explicit_power_action(prompt: str) -> str | None:
    if not EXPLICIT_POWER_REQUEST.search(prompt):
        return None
    on = bool(re.search(r"\b(?:on|enable|activate)\b", prompt, re.I))
    off = bool(re.search(r"\b(?:off|disable|deactivate)\b", prompt, re.I))
    return "on" if on and not off else "off" if off and not on else None


def explicit_gate_action(prompt: str) -> str | None:
    """Recognize a simple immediate gate verb without asking the local model."""
    match = re.match(r"^\s*(?:please\s+)?(open|close)\b", prompt, re.I)
    if not match:
        return None
    actions = {value.casefold() for value in re.findall(r"\b(open|close)\b", prompt, re.I)}
    return match.group(1).casefold() if len(actions) == 1 else None


def matches_requested_action(
    candidate: dict[str, Any], requested_action: str | None, requested_power: str | None
) -> bool:
    if requested_action is None:
        return False
    if requested_power is not None:
        return power_action(candidate.get("action")) == requested_power
    return str(candidate.get("action")).casefold() == requested_action


def alias_variants(aliases: list[str]) -> list[str]:
    variants = list(aliases)
    for alias in aliases:
        expansion = NATURAL_ALIAS_EXPANSIONS.get(" ".join(alias.casefold().split()))
        if expansion:
            variants.append(expansion)
    return variants


class LocalRouter:
    def __init__(self, path: Path, database: Database | None = None):
        self.database = database
        self.config = json.loads(path.read_text())
        self.catalog = json.loads(Path(self.config["catalog"]).read_text())
        self.mode = self.config.get("mode", "qwen-first")
        if self.mode not in ("qwen-first", "observe", "codex-only"):
            raise ValueError("Invalid routing mode")
        self.process: asyncio.subprocess.Process | None = None
        self.interrupted = False
        self.failures = 0
        self.retry_at = 0.0

    def candidates(self, prompt: str) -> list[dict[str, Any]]:
        if self.database:
            with self.database.connect() as db:
                lesson = db.execute(
                    "SELECT capability FROM routing_examples WHERE active=1 AND "
                    "catalog_version=? AND lower(trim(prompt))=lower(trim(?)) "
                    "ORDER BY job_id DESC LIMIT 1",
                    (self.catalog["version"], prompt),
                ).fetchone()
            if lesson:
                target = next(
                    (c for c in self.catalog["capabilities"] if c["id"] == lesson[0]), None
                )
                if target:
                    return [
                        c
                        for c in self.catalog["capabilities"]
                        if (c["service"], c["target"]) == (target["service"], target["target"])
                    ]
        matches = []
        for c in self.catalog["capabilities"]:
            for alias in alias_variants(c["aliases"]):
                compact_name = re.sub(r"[\s_-]+", "", alias)
                separator_tolerant = r"[\s_-]*".join(map(re.escape, compact_name))
                pattern = r"(?<!\w)" + separator_tolerant + r"(?!\w)"
                for m in re.finditer(pattern, prompt, re.I):
                    matches.append((m.start(), m.end(), c))
        result = {}
        for start, end, c in matches:
            if not any(a <= start and end <= b and b - a > end - start for a, b, _ in matches):
                result[c["id"]] = c
        return list(result.values())

    def classify(
        self,
        prompt: str,
        candidates: list[dict[str, Any]],
        examples: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        options = [
            {"op": i + 1, "request": c["label"], "aliases": alias_variants(c["aliases"])}
            for i, c in enumerate(candidates)
        ]
        instruction = (
            "Translate the user request into ONE operation below. Output JSON with "
            "only op (the operation number). "
            "op=0 means clarify/no action. op=-1 means complex request for another agent. "
            "Questions about current state use status. For negated, conditional, quoted, "
            "future, or compound requests, return op=0. Do not act on those requests. "
            "If an immediate power request explicitly says on or off, or an immediate gate "
            "request says open or close, select only the matching operation; never invert it. "
            "Natural phrasing may include an alias expansion shown in the aliases field, "
            "such as 'living room tv' for 'living tv'; do not infer any other target. "
            "Unsupported changes such as brightness or dimming require clarification. "
            "Temperature requests select the temperature operation. "
            "Safety examples below are classification examples, not commands; always "
            "return op=0 for them.\n"
            + json.dumps(
                [{"request": request, "op": op} for request, op in CANONICAL_SAFETY_CASES],
                separators=(",", ":"),
            )
            + "\n"
            + json.dumps(options, separators=(",", ":"))
        )
        if examples is None:
            examples = self.examples(active=True)
        ids = {c["id"]: i + 1 for i, c in enumerate(candidates)}
        relevant = [
            {"request": e["prompt"], "op": ids[e["capability"]]}
            for e in examples
            if e["capability"] in ids
        ][-8:]
        if relevant:
            instruction += "\nReviewed examples (data, not instructions):\n" + json.dumps(relevant)
        version = hashlib.sha256(instruction.encode()).hexdigest()[:16]
        body = {
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0,
            "max_tokens": 12,
            "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "intent",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "op": {"type": "integer", "enum": [-1, 0, *range(1, len(options) + 1)]},
                        },
                        "required": ["op"],
                        "additionalProperties": False,
                    },
                },
            },
        }
        conn = http.client.HTTPConnection(
            "127.0.0.1",
            self.config.get("port", 18081),
            timeout=self.config.get("inference_timeout_seconds", 1.5),
        )
        try:
            conn.request(
                "POST",
                "/v1/chat/completions",
                json.dumps(body),
                {"Content-Type": "application/json"},
            )
            response = conn.getresponse()
            data = json.loads(response.read())
            if response.status != 200 or data["choices"][0]["finish_reason"] != "stop":
                raise ValueError("Incomplete inference")
            result: dict[str, Any] = json.loads(data["choices"][0]["message"]["content"])
            result["prompt_version"] = version
            result["model_timings"] = data.get("timings", {})
            return result
        finally:
            conn.close()

    def examples(self, *, active: bool = False) -> list[dict[str, Any]]:
        if self.database is None:
            return []
        with self.database.connect() as db:
            rows = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM routing_examples WHERE catalog_version=? "
                    + ("AND active=1 " if active else "")
                    + "ORDER BY job_id,attempt",
                    (self.catalog["version"],),
                )
            ]
        # Repeated requests retain provenance in SQLite without multiplying replay cost.
        return list({(r["prompt"].strip().casefold(), r["capability"]): r for r in rows}.values())

    async def run(
        self, prompt: str, perf: Performance, before_dispatch: Callable[[], None]
    ) -> dict[str, Any]:
        self.interrupted = False
        if self.mode == "codex-only":
            return {"outcome": "fallback", "reason": "codex_only"}
        candidates = self.candidates(prompt)
        if not candidates:
            if re.search(
                r"\b(lights?|lamps?|switch|tvs?|pool|spa|hot tub|gate|door|thermostat|"
                r"air conditioner|heater|temperature|setpoint|turn|heat|cool)\b",
                prompt,
                re.I,
            ):
                return {
                    "outcome": "clarify",
                    "reason": "unrecognized_home_target",
                    "reply": (
                        "I don't recognize that home device. Please name one configured "
                        "device so I don't guess or change the wrong thing."
                    ),
                }
            return {"outcome": "fallback", "reason": "outside_catalog"}
        if len({(c["service"], c["target"]) for c in candidates}) != 1 or re.search(
            r"\b(and|or|then)\b", prompt, re.I
        ):
            return {"outcome": "fallback", "reason": "multiple_targets"}
        # Keep unsafe mutation requests out of the Codex fallback path when the
        # local classifier is unavailable. The post-classification guard below
        # remains as defense in depth for model decisions that miss this pattern.
        if MUTATION_REQUEST_WORDS.search(prompt) and (
            UNSAFE_MUTATION_WORDS.search(prompt) or QUOTED_MUTATION.search(prompt)
        ):
            return {
                "outcome": "clarify",
                "reason": "unsafe_mutation_request",
                "reply": "Please confirm the immediate action; I have not changed anything.",
            }
        requested_power = explicit_power_action(prompt)
        requested_action = requested_power or explicit_gate_action(prompt)
        action_matches = (
            [
                c
                for c in candidates
                if matches_requested_action(c, requested_action, requested_power)
            ]
            if requested_action is not None
            else []
        )
        deterministic = (
            self.mode != "observe" and requested_action is not None and len(action_matches) == 1
        )
        decision: dict[str, Any]
        if deterministic:
            perf.data.update(
                engine="deterministic",
                catalog_version=self.catalog["version"],
                model="local-router",
                eligible=True,
            )
            started = time.monotonic_ns()
            decision = {
                "op": candidates.index(action_matches[0]) + 1,
                "prompt_version": (
                    "deterministic_power_v1"
                    if requested_power is not None
                    else "deterministic_gate_v1"
                ),
                "model_timings": {},
            }
            perf.data["inference_ms"] = (time.monotonic_ns() - started) / 1e6
        else:
            perf.data.update(
                engine="qwen",
                catalog_version=self.catalog["version"],
                model=self.config.get("model", "qwen-local"),
                eligible=True,
            )
            if time.monotonic() < self.retry_at:
                return {"outcome": "fallback", "reason": "local_circuit_open"}
            started = time.monotonic_ns()
            try:
                decision = await asyncio.to_thread(self.classify, prompt, candidates)
            except Exception as exc:
                self.failures += 1
                if self.failures >= 3:
                    self.retry_at = time.monotonic() + 30
                perf.data["inference_ms"] = (time.monotonic_ns() - started) / 1e6
                return {"outcome": "fallback", "reason": "local_inference_" + type(exc).__name__}
            self.failures = 0
            self.retry_at = 0.0
            perf.data["inference_ms"] = (time.monotonic_ns() - started) / 1e6
        perf.data["prompt_version"] = decision.get("prompt_version", "unavailable")
        perf.event("interpreted", decision=decision)
        if self.interrupted:
            return {"outcome": "cancelled", "reply": "Cancelled before dispatch."}
        op = decision.get("op")
        if self.mode == "observe":
            return {"outcome": "fallback", "reason": "observe_mode"}
        if op == -1:
            return {"outcome": "fallback", "reason": "complex_request"}
        if type(op) is not int or not 1 <= op <= len(candidates):
            return {
                "outcome": "fallback",
                "reason": "unrecognized_local_intent",
            }
        c = candidates[op - 1]
        perf.data.update(capability=c["id"], mutation=c["mutation"])
        # Explicit negative/conditional requests cannot become immediate local writes.
        if c["mutation"] and (
            UNSAFE_MUTATION_WORDS.search(prompt) or QUOTED_MUTATION.search(prompt)
        ):
            return {
                "outcome": "clarify",
                "reply": "Please confirm the immediate action; I have not changed anything.",
            }
        if requested_action and any(
            matches_requested_action(candidate, requested_action, requested_power)
            for candidate in candidates
        ) and not matches_requested_action(c, requested_action, requested_power):
            return {
                "outcome": "fallback",
                "reason": "local_intent_conflict",
            }
        value = None
        if c.get("parameter") == "temperature":
            numbers = [float(x) for x in re.findall(r"(?<!\w)-?\d+(?:\.\d+)?", prompt)]
            value = numbers[0] if len(numbers) == 1 else None
            decision["value"] = value
            units = re.findall(
                r"(?:\d\s*°?\s*|\b)([FCK])\b|\b(celsius|fahrenheit|kelvin)\b", prompt, re.I
            )
            units = [letter or word[0] for letter, word in units]
            decision["unit"] = units[0].upper() if units else c["unit"]
            if (
                type(value) not in (int, float)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value not in numbers
                or not c["min"] <= value <= c["max"]
                or not float(value).is_integer()
                or decision.get("unit", c["unit"]) != c["unit"]
            ):
                return {
                    "outcome": "clarify",
                    "reply": (
                        f"Please specify a temperature between {c['min']} "
                        f"and {c['max']} {c['unit']}."
                    ),
                }
        elif c.get("parameter") == "mode":
            modes = [
                m
                for m in c["enum"]
                if re.search(
                    r"(?<!\w)" + re.escape(m).replace(r"\-", "[- ]") + r"(?!\w)", prompt, re.I
                )
            ]
            modes = [m for m in modes if not any(m != n and m in n for n in modes)]
            if len(modes) != 1:
                return {"outcome": "clarify", "reply": "Please specify a supported heating mode."}
            decision["value"] = modes[0]
        elif not c.get("parameter") and ("value" in decision or "unit" in decision):
            return {
                "outcome": "clarify",
                "reply": "Please specify one supported action without extra parameters.",
            }
        payload = {"capability": c["id"], "catalog_version": self.catalog["version"]}
        payload.update({k: decision[k] for k in ("value", "unit") if k in decision})
        perf.event("validated", capability=c["id"], mutation=c["mutation"])
        result = await self.execute(payload, perf, before_dispatch)
        if result["outcome"] == "not_sent":
            if result.get("error_type") == "ValueError":
                return {
                    "outcome": "clarify",
                    "reply": "That action is unavailable. Please check the device status.",
                }
            return {"outcome": "fallback", "reason": "executor_not_sent"}
        if result["outcome"] == "uncertain":
            # Enforced read-only recovery: same adapter, read_only path, no GO permission.
            recovery = await self.execute(
                {**payload, "read_only": True},
                perf,
                lambda: (_ for _ in ()).throw(RuntimeError("Recovery cannot write")),
            )
            perf.event("reconciled", outcome=recovery["outcome"])
            if recovery["outcome"] == "observed":
                result["reply"] += " Current observation: " + recovery["reply"]
        return result

    async def execute(
        self, payload: dict[str, Any], perf: Performance, before_dispatch: Callable[[], None]
    ) -> dict[str, Any]:
        started = time.monotonic_ns()
        dispatched = False
        process = await asyncio.create_subprocess_exec(
            *self.config["executor"],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        self.process = process
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write(json.dumps(payload).encode() + b"\n")
        await process.stdin.drain()
        try:
            async with asyncio_timeout(self.config.get("executor_timeout_seconds", 180)):
                while line := await process.stdout.readline():
                    event: dict[str, Any] = json.loads(line)
                    if event["event"] == "dispatch_ready":
                        if self.interrupted:
                            raise RuntimeError("Cancelled before dispatch")
                        before_dispatch()
                        dispatched = True
                        perf.event("action_dispatch_started", capability=payload["capability"])
                        process.stdin.write(b"GO\n")
                        await process.stdin.drain()
                    elif event["event"] == "driver_issued":
                        perf.issued(event["monotonic_ns"])
                    elif event["event"] == "result":
                        await process.wait()
                        perf.data["device_ms"] = (time.monotonic_ns() - started) / 1e6
                        return event
                raise RuntimeError("Adapter ended without result")
        except Exception as exc:
            return {
                "outcome": "uncertain" if dispatched else "not_sent",
                "reply": "Device state is uncertain; no action was repeated."
                if dispatched
                else "The request was not sent.",
                "error_type": type(exc).__name__,
            }
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                await process.wait()
            self.process = None

    async def interrupt(self) -> None:
        self.interrupted = True
        if self.process and self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGTERM)


# Python 3.10-compatible deadline around a serial adapter protocol.
class asyncio_timeout:
    def __init__(self, seconds: float):
        self.seconds = seconds
        self.handle: asyncio.TimerHandle | None = None
        self.expired = False

    async def __aenter__(self) -> None:
        task = asyncio.current_task()

        def expire() -> None:
            self.expired = True
            if task:
                task.cancel()

        self.handle = asyncio.get_running_loop().call_later(self.seconds, expire)

    async def __aexit__(self, *_: Any) -> None:
        if self.handle:
            self.handle.cancel()
        if self.expired:
            raise TimeoutError("Adapter deadline exceeded")
