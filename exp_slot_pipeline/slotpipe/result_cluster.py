"""Read-only result clustering and posterior responsibility calculations."""

from __future__ import annotations

import hashlib
import math
import sqlite3
import struct
import time
from contextlib import closing
from pathlib import Path

from .gt_eval import _execution_error_status

_MODULUS = 1 << 256


def _value_bytes(value) -> bytes:
    if value is None:
        return b"N"
    if isinstance(value, bool):
        return b"Q1" if value else b"Q0"
    if isinstance(value, int):
        return b"Q" + str(value).encode("ascii")
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return b"Q" + str(int(value)).encode("ascii")
        return b"Q" + struct.pack("!d", value)
    if isinstance(value, bytes):
        return b"Y" + value
    return b"S" + str(value).encode("utf-8", errors="surrogatepass")


def _row_digest(row) -> bytes:
    digest = hashlib.sha256()
    digest.update(struct.pack("!I", len(row)))
    for value in row:
        encoded = _value_bytes(value)
        digest.update(struct.pack("!Q", len(encoded)))
        digest.update(encoded)
    return digest.digest()


def result_fingerprint(rows, column_count: int) -> tuple[str, int]:
    """Return an order-independent, duplicate-sensitive digest and row count."""
    total = total_squared = count = 0
    for row in rows:
        value = int.from_bytes(_row_digest(row), "big")
        total = (total + value) % _MODULUS
        total_squared = (total_squared + value * value) % _MODULUS
        count += 1
    digest = hashlib.sha256()
    digest.update(struct.pack("!QQ", int(column_count), count))
    digest.update(total.to_bytes(32, "big"))
    digest.update(total_squared.to_bytes(32, "big"))
    return digest.hexdigest(), count


def _preview_value(value, limit=120):
    if isinstance(value, bytes):
        text = value.hex()
        return {"bytes_hex": text[:limit], "truncated": len(text) > limit}
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "..."
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


def execute_for_cluster(path, sql: str, seconds: float, preview_rows=5) -> dict:
    """Execute one SQL read-only and return bounded preview plus a full digest."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    result = {
        "status": "runtime_error",
        "ok": False,
        "executed": False,
        "row_count": None,
        "column_count": None,
        "columns": [],
        "preview": [],
        "fingerprint": None,
        "error": None,
    }
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=seconds)) as con:
            con.execute("PRAGMA query_only = ON").close()
            end = time.monotonic() + float(seconds)
            con.set_progress_handler(lambda: int(time.monotonic() >= end), 1000)
            try:
                con.execute("EXPLAIN " + sql).close()
            except sqlite3.Error as exc:
                error = str(exc)
                result.update(status=_execution_error_status(error), error=error)
                return result
            try:
                with closing(con.execute(sql)) as cursor:
                    columns = [str(item[0]) for item in (cursor.description or [])]
                    total = total_squared = count = 0
                    preview = []
                    for row in cursor:
                        if len(preview) < int(preview_rows):
                            preview.append([_preview_value(value) for value in row])
                        value = int.from_bytes(_row_digest(row), "big")
                        total = (total + value) % _MODULUS
                        total_squared = (total_squared + value * value) % _MODULUS
                        count += 1
                    digest = hashlib.sha256()
                    digest.update(struct.pack("!QQ", len(columns), count))
                    digest.update(total.to_bytes(32, "big"))
                    digest.update(total_squared.to_bytes(32, "big"))
                    fingerprint = digest.hexdigest()
                    status = "normal_result" if count else "empty_result"
                    result.update(
                        status=status,
                        ok=status == "normal_result",
                        executed=True,
                        row_count=count,
                        column_count=len(columns),
                        columns=columns,
                        preview=preview,
                        fingerprint=fingerprint,
                    )
            except sqlite3.Error as exc:
                error = str(exc)
                result.update(status=_execution_error_status(error), error=error)
    except sqlite3.Error as exc:
        result["error"] = str(exc)
    return result


def cluster_candidates(candidates: list[dict]) -> list[dict]:
    """Group normal non-empty candidates by complete result fingerprint."""
    grouped: dict[str, list[dict]] = {}
    for candidate in candidates:
        execution = candidate.get("execution") or {}
        if execution.get("status") != "normal_result" or not execution.get("fingerprint"):
            candidate["cluster_id"] = None
            continue
        grouped.setdefault(str(execution["fingerprint"]), []).append(candidate)
    clusters = []
    for position, (fingerprint, members) in enumerate(grouped.items(), start=1):
        cluster_id = f"c{position}"
        for candidate in members:
            candidate["cluster_id"] = cluster_id
        execution = members[0]["execution"]
        clusters.append({
            "id": cluster_id,
            "fingerprint": fingerprint,
            "member_ids": [candidate["id"] for candidate in members],
            "size": len(members),
            "row_count": execution["row_count"],
            "column_count": execution["column_count"],
            "columns": execution["columns"],
            "preview": execution["preview"],
        })
    return clusters


def normalized_entropy(weights: list[float]) -> float:
    if len(weights) <= 1:
        return 0.0
    value = -sum(weight * math.log(weight) for weight in weights if weight > 0)
    return value / math.log(len(weights))


def _geometric(values: list[float], epsilon: float) -> float:
    if not values:
        return 1.0
    return math.exp(sum(math.log(max(0.0, min(1.0, value)) + epsilon)
                        for value in values) / len(values))


def calculate_responsibilities(
        candidates: list[dict],
        clusters: list[dict],
        requirements: list[dict],
        epsilon=0.01,
        temperature=0.7,
) -> dict:
    """Calculate result-class and candidate posterior responsibilities."""
    by_id = {candidate["id"]: candidate for candidate in candidates}
    for candidate in candidates:
        scores = candidate.get("jev") or {}
        requirement_scores = [
            float(scores.get("requirements", {}).get(requirement["id"], 0.0))
            for requirement in requirements
        ]
        global_fit = float(scores.get("global_fit", 0.0))
        candidate["structure_quality"] = (
            math.sqrt(global_fit + epsilon) * _geometric(requirement_scores, epsilon)
        )
        candidate["responsibility"] = 0.0

    if not clusters:
        return {
            "clusters": clusters,
            "entropy": None,
            "requirement_expectation": {
                requirement["id"]: 0.0 for requirement in requirements
            },
        }

    log_weights = []
    for cluster in clusters:
        qualities = sorted(
            (by_id[candidate_id]["structure_quality"]
             for candidate_id in cluster["member_ids"]),
            reverse=True,
        )
        top = qualities[:2]
        cluster["structure_quality"] = sum(top) / len(top)
        cluster["alignment"] = float(cluster.get("alignment", 0.0))
        cluster["absolute_quality"] = (
            cluster["alignment"] * cluster["structure_quality"]
        )
        log_weight = (
            0.5 * math.log(cluster["size"])
            + math.log(cluster["alignment"] + epsilon)
            + math.log(cluster["structure_quality"] + epsilon)
        )
        cluster["log_weight"] = log_weight
        log_weights.append(log_weight)

    scaled = [value / float(temperature) for value in log_weights]
    pivot = max(scaled)
    masses = [math.exp(value - pivot) for value in scaled]
    denominator = sum(masses)
    gammas = [mass / denominator for mass in masses]
    for cluster, gamma in zip(clusters, gammas):
        cluster["responsibility"] = gamma
        members = [by_id[candidate_id] for candidate_id in cluster["member_ids"]]
        member_mass = sum(member["structure_quality"] + epsilon for member in members)
        for member in members:
            member["responsibility"] = (
                gamma * (member["structure_quality"] + epsilon) / member_mass
            )

    expected = {}
    for requirement in requirements:
        expected[requirement["id"]] = sum(
            candidate["responsibility"]
            * float((candidate.get("jev") or {}).get("requirements", {}).get(
                requirement["id"], 0.0
            ))
            for candidate in candidates
        )
    return {
        "clusters": clusters,
        "entropy": normalized_entropy(gammas),
        "requirement_expectation": expected,
    }


def escalation_reasons(posterior: dict, cfg: dict) -> list[str]:
    clusters = posterior.get("clusters") or []
    if not clusters:
        return ["no_normal_result_cluster"]
    top = max(clusters, key=lambda item: item["responsibility"])
    reasons = []
    if top["responsibility"] < float(cfg["top_responsibility"]):
        reasons.append("low_top_responsibility")
    if float(posterior.get("entropy") or 0.0) > float(cfg["entropy"]):
        reasons.append("high_entropy")
    if top["alignment"] < float(cfg["result_alignment"]):
        reasons.append("low_result_alignment")
    if any(value < float(cfg["requirement_expectation"])
           for value in (posterior.get("requirement_expectation") or {}).values()):
        reasons.append("low_requirement_expectation")
    return reasons


def stopping_ready(
        posterior: dict,
        top_candidate: dict,
        previous_fingerprint: str | None,
        cfg: dict,
) -> bool:
    clusters = posterior.get("clusters") or []
    if not clusters:
        return False
    top = max(clusters, key=lambda item: item["responsibility"])
    return bool(
        top["fingerprint"] == previous_fingerprint
        and top["responsibility"] >= float(cfg["top_responsibility"])
        and float(posterior.get("entropy") or 0.0) <= float(cfg["entropy"])
        and top["alignment"] >= float(cfg["result_alignment"])
        and float((top_candidate.get("jev") or {}).get("global_fit", 0.0))
        >= float(cfg["sql_global_fit"])
        and all(value >= float(cfg["requirement_expectation"])
                for value in (posterior.get("requirement_expectation") or {}).values())
    )


def archive_score(cluster: dict, appearances: int) -> float:
    support = min(1.0, math.sqrt(float(cluster["size"]) / 2.0))
    stability = min(0.10, 0.05 * max(0, int(appearances) - 1))
    return float(cluster["absolute_quality"]) * support + stability
