"""Dependency-free descriptive statistics with case-clustered percentile bootstrap.

Repeated attempts are dependent observations of one case. Intervals describe the
observed case collection, never unseen-domain generalization or sealed-test accuracy.
"""
from collections import Counter, defaultdict
import math
import random
import statistics


def quantile(values, probability):
    ordered = sorted(values)
    position = (len(ordered) - 1) * probability
    low = math.floor(position)
    return ordered[low] + (ordered[math.ceil(position)] - ordered[low]) * (position - low)


def cluster_interval(values, *, confidence=.95, resamples=10000, seed=20261102):
    """Input maps case IDs to repeated numeric outcomes. Give every case equal weight."""
    if not .5 < confidence < 1 or not 100 <= resamples <= 50000:
        raise ValueError("Invalid confidence or resampling budget")
    if any(not rows or any(type(x) not in (int, float, bool) or not math.isfinite(x) for x in rows)
           for rows in values.values()):
        raise ValueError("Nonempty finite observations required for each case")
    means = [statistics.mean(values[key]) for key in sorted(values)]
    result = {"estimate": statistics.mean(means) if means else None, "ci": None,
        "confidence": confidence, "unique_cases": len(means),
        "observations": sum(len(x) for x in values.values()), "seed": seed,
        "resamples": resamples, "method": "case_cluster_percentile_bootstrap_equal_case_weight",
        "warnings": []}
    if len(means) < 2:
        result["warnings"].append("Fewer than two independent case clusters; no interval.")
        return result
    rng = random.Random(seed)
    draws = [sum(rng.choice(means) for _ in means) / len(means) for _ in range(resamples)]
    alpha = (1 - confidence) / 2
    result["ci"] = [quantile(draws, alpha), quantile(draws, 1-alpha)]
    if len(means) < 20:
        result["warnings"].append("Small public case collection; interval does not establish broad capability.")
    if len(set(means)) == 1:
        result["degenerate_empirical_interval"] = result["ci"]
        result["ci"] = None
        result["warnings"].append("Degenerate empirical bootstrap; a zero-width interval is not certainty.")
    if len({len(x) for x in values.values()}) > 1:
        result["warnings"].append("Unequal repeats; case-weighted estimate differs from pooled row rate.")
    return result


def paired_delta(left, right, **options):
    """Map (case_id, repeat) -> value; resample paired differences by case."""
    if set(left) != set(right):
        raise ValueError("Paired comparison requires exactly matched case/repeat keys")
    differences = defaultdict(list)
    for case_id, repeat in sorted(left):
        differences[case_id].append(float(right[case_id, repeat]) - float(left[case_id, repeat]))
    return {**cluster_interval(differences, **options), "direction": "right_minus_left",
            "matched_pairs": len(left)}


def kappa(left, right):
    if len(left) != len(right):
        raise ValueError("Unequal annotation lengths")
    n = len(left)
    if not n:
        return {"n": 0, "observed_agreement": None, "expected_agreement": None, "kappa": None,
                "reason": "No common completed labels"}
    counts_a, counts_b = Counter(left), Counter(right)
    observed = sum(a == b for a, b in zip(left, right)) / n
    expected = sum(counts_a[label] * counts_b[label] for label in set(left) | set(right)) / n**2
    return {"n": n, "observed_agreement": observed, "expected_agreement": expected,
            "kappa": (observed - expected) / (1-expected) if expected < 1 else None,
            "reason": "Undefined when expected agreement is one" if expected == 1 else None,
            "confusion": {str(a): dict(Counter(b for aa, b in zip(left, right) if aa == a)) for a in set(left)}}


def review_agreement(packets, review_a, review_b, *, calibration=False):
    from enterprise_eval.semantic_review import rubric, summarize_review
    summarize_review(packets, review_a)
    summarize_review(packets, review_b)
    if not calibration and (review_a["reviewer"]["kind"] != "human" or review_b["reviewer"]["kind"] != "human"):
        raise ValueError("Inter-annotator agreement requires two real human reviews")
    if (not review_a["reviewer"]["name"].strip() or not review_b["reviewer"]["name"].strip()
            or review_a["reviewer"]["name"].strip().casefold() == review_b["reviewer"]["name"].strip().casefold()):
        raise ValueError("Two distinct named reviewers required")
    if calibration and (review_a["reviewer"]["kind"] != "human" or review_b["reviewer"]["kind"] != "agent"):
        raise ValueError("Calibration requires human reference and model/agent suggestions")
    a = {r["id"]: r for r in review_a["rows"]}
    b = {r["id"]: r for r in review_b["rows"]}
    dimensions = {}
    for dimension in rubric()["dimensions"]:
        pairs = [(a[p["id"]]["criteria"][dimension]["status"], b[p["id"]]["criteria"][dimension]["status"])
                 for p in packets]
        complete = [(x, y) for x, y in pairs if x in ("pass", "fail") and y in ("pass", "fail")]
        dimensions[dimension] = {**kappa([x for x, _ in complete], [y for _, y in complete]),
            "total_answers": len(pairs), "unresolved_pairs": len(pairs) - len(complete)}
    result = {"kind": "judge_human_calibration" if calibration else "human_inter_annotator_agreement",
        "reviewers": [review_a["reviewer"], review_b["reviewer"]], "dimensions": dimensions,
        "notice": "Descriptive agreement; repeated answers are not independent case coverage. No adjudication performed."}
    if calibration:
        human_failed = false_pass = matched = 0
        for p in packets:
            aa = [v["status"] for v in a[p["id"]]["criteria"].values()]
            bb = [v["status"] for v in b[p["id"]]["criteria"].values()]
            if not all(v in ("pass", "fail") for v in aa + bb):
                continue
            matched += 1
            if "fail" in aa:
                human_failed += 1
                false_pass += all(v == "pass" for v in bb)
        result["false_acceptance"] = {"matched_completed_answers": matched, "human_failed": human_failed,
            "judge_passed_human_failed": false_pass,
            "rate": false_pass / human_failed if human_failed else None}
    return result
