"""Pair one read-only fleet CLI command with the in-process recall kernel.

The demo passes a local stand-in. The live client name is refused unless the
caller sets ``live``. This module does not import that client.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from eval.tool.kernel import KernelIndex
from eval.tool.sources import normalize_health_by_source

_COMMANDS = ("recall", "search")
_LIVE_NAME = "memfw-fleet"
_REASON = r"^[a-z][a-z0-9_-]{0,40}$"
_CLI_NAME = r"^[A-Za-z0-9._-]{1,40}$"


class FleetPair:
    """Kernel index plus one subprocess CLI. The CLI is never the default."""

    def __init__(
        self,
        root: str | Path,
        prefix: list[str],
        *,
        live: bool = False,
        latency_ratio: float | None = None,
    ) -> None:
        if not prefix or not all(isinstance(item, str) and item for item in prefix):
            raise ValueError("fleet_command")
        if Path(prefix[0]).name == _LIVE_NAME and not live:
            raise ValueError("fleet_live")
        if latency_ratio is not None and (
            isinstance(latency_ratio, bool)
            or not isinstance(latency_ratio, (int, float))
            or not 0 < float(latency_ratio) <= 1
        ):
            raise ValueError("latency_ratio")
        self.root = Path(root)
        self.prefix = list(prefix)
        self.live = live
        self._latency_ratio = None if latency_ratio is None else float(latency_ratio)
        self.kernel = KernelIndex(self.root)
        self.status = {doc["id"]: doc["status"] for doc in self.kernel.docs}
        self._cli_version = _cli_version(prefix[0])

    def latency_ratio(self) -> float | None:
        return self._latency_ratio

    def result_schema(self) -> str:
        return "eval-fleet-arm-v1"

    def provenance(self) -> dict[str, str]:
        return self.kernel.provenance()

    def adapters(self) -> list[dict[str, str]]:
        rows = self.kernel.adapters()
        rows.append(
            {
                "name": "fleet-cli",
                "projection_version": self._cli_version,
                "embed_fingerprint": "none",
            }
        )
        return rows

    def arm_settings(self, arm: dict[str, Any]) -> dict[str, str]:
        """A fleet CLI arm has no kernel settings. A kernel arm reports the kernel's."""

        if arm.get("fleet") in _COMMANDS:
            return {}
        return self.kernel.arm_settings(arm)

    def retrieve(self, question: dict[str, Any], arm: dict[str, Any]) -> list[dict[str, Any]]:
        command = arm.get("fleet")
        if command in _COMMANDS:
            hits, reasons, by_source = self._call(str(command), str(question["query"]))
            channel: dict[str, Any] = {"name": "memory", "hits": hits}
            if reasons:
                channel["reasons"] = reasons
            if by_source is not None:
                channel["by_source"] = by_source
            return [channel]
        return self.kernel.retrieve(question, arm)

    def _call(
        self, command: str, query: str
    ) -> tuple[list[dict[str, str]], list[str], dict[str, dict[str, Any]] | None]:
        argv = [*self.prefix, command, query]
        if command == "recall":
            argv.extend(["--limit", "20"])
        else:
            argv.extend(["--max-tokens", "2000"])
        env = os.environ.copy()
        env["EVAL_FLEET_BANK"] = str(self.root)
        try:
            completed = subprocess.run(
                argv,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired):
            return [], ["fleet_unavailable"], None
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError:
            return [], ["fleet_unavailable"], None
        if not isinstance(payload, dict) or payload.get("ok") is False:
            return [], ["fleet_unavailable"], None
        results = payload.get("results")
        if not isinstance(results, list):
            return [], ["fleet_unavailable"], None
        hits: list[dict[str, str]] = []
        unmapped = False
        known = set(self.status)
        for row in results:
            if not isinstance(row, dict):
                unmapped = True
                continue
            eval_id = _mapped_id(row, known)
            if eval_id is None:
                unmapped = True
                continue
            hits.append({"id": eval_id, "status": self.status[eval_id]})
            if len(hits) >= 20:
                break
        reasons = _degraded_reasons(payload)
        if unmapped:
            reasons.append("fleet_unmapped")
        health = payload.get("retrieval_health")
        by_source = None
        if isinstance(health, dict) and "by_source" in health:
            by_source = normalize_health_by_source(health["by_source"])
            if by_source is None:
                reasons.append("fleet_by_source_invalid")
        return hits, list(dict.fromkeys(reasons)), by_source


def pair_block(
    arms: list[dict[str, Any]],
    per_arm: dict[str, list[dict[str, Any]]],
    latency_ratio: float | None,
) -> dict[str, Any]:
    """Exclusive hit counts and the result-3 gate. Latency stays unset until a ratio is given."""

    fleet_arms = [arm for arm in arms if arm.get("fleet")]
    kernel_arms = [arm for arm in arms if not arm.get("fleet")]
    if len(fleet_arms) != 1 or len(kernel_arms) != 1:
        raise ValueError("arms")
    fleet_name = str(fleet_arms[0]["name"])
    kernel_name = str(kernel_arms[0]["name"])
    fleet_rows = per_arm[fleet_name]
    kernel_rows = per_arm[kernel_name]
    kernel_only: list[str] = []
    fleet_only: list[str] = []
    for kernel_row, fleet_row in zip(kernel_rows, fleet_rows, strict=True):
        kernel_hit = kernel_row["hit"]["overall"]
        fleet_hit = fleet_row["hit"]["overall"]
        if kernel_hit == 1 and fleet_hit == 0:
            kernel_only.append(str(kernel_row["id"]))
        elif kernel_hit == 0 and fleet_hit == 1:
            fleet_only.append(str(fleet_row["id"]))
    kernel_rate = _rate(kernel_rows)
    fleet_rate = _rate(fleet_rows)
    hit = (
        "pass"
        if kernel_rate is not None and fleet_rate is not None and kernel_rate >= fleet_rate
        else "fail"
    )
    kernel_p50 = _p50(kernel_rows)
    fleet_p50 = _p50(fleet_rows)
    if latency_ratio is None:
        latency = "target_unset"
    elif (
        kernel_p50 is not None
        and fleet_p50 is not None
        and fleet_p50 > 0
        and kernel_p50 < fleet_p50
        and kernel_p50 <= fleet_p50 * latency_ratio
    ):
        latency = "pass"
    else:
        latency = "fail"
    return {
        "exclusive": {
            "kernel_only": len(kernel_only),
            "fleet_only": len(fleet_only),
        },
        "gate": {
            "criterion": "result-3",
            "kernel": kernel_name,
            "fleet": fleet_name,
            "hit_at_10": hit,
            "kernel_hit_at_10": kernel_rate,
            "fleet_hit_at_10": fleet_rate,
            "kernel_p50_ms": kernel_p50,
            "fleet_p50_ms": fleet_p50,
            "latency": latency,
            "latency_ratio_max": latency_ratio,
            "met": hit == "pass" and latency == "pass",
        },
    }


def _mapped_id(row: dict[str, Any], known: set[str]) -> str | None:
    for key in ("eval_id", "id"):
        value = row.get(key)
        if isinstance(value, str) and value in known:
            return value
    raw_key = row.get("key")
    if isinstance(raw_key, str) and ":" in raw_key:
        rest = raw_key.split(":", 1)[1]
        if rest in known:
            return rest
    path = row.get("path")
    if isinstance(path, str) and path in known:
        return path
    return None


def _degraded_reasons(payload: dict[str, Any]) -> list[str]:
    reasons: list[str] = []
    degraded = payload.get("degraded")
    if isinstance(degraded, list):
        for item in degraded:
            if isinstance(item, str) and re.fullmatch(_REASON, item):
                reasons.append(f"fleet_{item}")
    health = payload.get("retrieval_health")
    if isinstance(health, dict) and health.get("mode") in {"degraded", "fallback"}:
        codes = health.get("reasons")
        copied = False
        if isinstance(codes, list):
            for code in codes:
                if isinstance(code, str) and re.fullmatch(r"[a-z0-9_:<>-]{1,80}", code):
                    reasons.append(f"fleet_{code}")
                    copied = True
        if not copied:
            reasons.append("fleet_degraded")
    return reasons


def _rate(rows: list[dict[str, Any]]) -> float | None:
    values = [row["hit"]["overall"] for row in rows if row["hit"]["overall"] is not None]
    if not values:
        return None
    return sum(values) / len(values)


def _p50(rows: list[dict[str, Any]]) -> float | None:
    if not rows:
        return None
    from eval.tool.stats import percentile

    return percentile([float(row["timing_ms"]["retrieve"]) for row in rows], 50)


def _cli_version(argv0: str) -> str:
    name = Path(argv0).name
    if re.fullmatch(_CLI_NAME, name) is None:
        name = "cli"
    return f"fleet-cli-{name}"


__all__ = ["FleetPair", "pair_block"]
