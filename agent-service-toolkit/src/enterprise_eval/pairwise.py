"""Blinded, evidence-bound pairwise reviews. Elo is exploratory and order-dependent."""
import random
from collections import defaultdict

from enterprise_agents.store import digest
from enterprise_agents.context_facts import with_department_relations
from enterprise_eval.statistics import cluster_interval


def arm(packet):
    return packet["profile"] + ":" + packet["variant"]


def canonical_facts(packet):
    facts = dict(packet["facts"] or {})
    if "department_relations" in facts:
        supplied = facts.pop("department_relations")
        calculated = with_department_relations({"facts": facts, "sources": []})["facts"].get("department_relations")
        if calculated is None or calculated != supplied:
            raise ValueError("Treatment relation fields must be verifiably redundant")
    return facts


def prepare_pairs(packets, left, right, seed=20261102):
    if left == right:
        raise ValueError("Choose two distinct arms")
    groups = {}
    for name in (left, right):
        values = [p for p in packets if arm(p) == name]
        selected = {(p["case_id"], p["repeat"]): p for p in values}
        if not selected or len(values) != len(selected):
            raise ValueError("Missing arm or duplicate case/repeat")
        groups[name] = selected
    if set(groups[left]) != set(groups[right]):
        raise ValueError("Do not silently drop unmatched answers")
    rng, blind, mapping = random.Random(seed), [], []
    for key in sorted(groups[left]):
        a, b = groups[left][key], groups[right][key]
        if (not a["context_available"] or not b["context_available"]
                or not isinstance(a["sources"], list) or not a["sources"]
                or digest(canonical_facts(a)) != digest(canonical_facts(b))
                or digest(a["sources"]) != digest(b["sources"])):
            raise ValueError("Pair needs the same complete business facts and sources")
        pair_id = digest([a["id"], b["id"]])[:20]
        if rng.getrandbits(1):
            a, b = b, a
        blind.append({"pair_id": pair_id, "case_id": key[0], "repeat": key[1],
            "facts": canonical_facts(a), "sources": a["sources"], "case_standard": a["case_standard"],
            "A": {"answer": a["answer"], "raw_output": a["raw_output"], "error": a["execution_error"]},
            "B": {"answer": b["answer"], "raw_output": b["raw_output"], "error": b["execution_error"]}})
        mapping.append({"pair_id": pair_id, "A_id": a["id"], "B_id": b["id"], "A_arm": arm(a), "B_arm": arm(b)})
    review = {"kind": "blinded_pairwise_v1", "blind_sha256": digest(blind), "map_sha256": digest(mapping),
        "reviewer": {"name": "", "kind": "human"}, "seed": seed,
        "rows": [{"pair_id": p["pair_id"], "winner": "pending", "basis": ""} for p in blind]}
    return blind, mapping, review


def summarize_pairs(blind, mapping, review):
    if review["blind_sha256"] != digest(blind) or review["map_sha256"] != digest(mapping):
        raise ValueError("Pairwise provenance mismatch")
    mapped = {p["pair_id"]: p for p in mapping}
    if len(mapped) != len(mapping) or len(blind) != len(mapping) or {p["pair_id"] for p in blind} != set(mapped):
        raise ValueError("Invalid pair map")
    rows = review["rows"]
    if len(rows) != len(mapping) or {r["pair_id"] for r in rows} != set(mapped):
        raise ValueError("Missing or duplicate pair labels")
    arms = sorted({m[k] for m in mapping for k in ("A_arm", "B_arm")})
    if len(arms) != 2:
        raise ValueError("This comparison supports exactly two arms")
    scores, decided, ties = defaultdict(list), [], 0
    by_id = {p["pair_id"]: p for p in blind}
    for row in rows:
        if row["winner"] not in ("A", "B", "tie", "unsure", "pending"):
            raise ValueError("Invalid pairwise label")
        if row["winner"] in ("pending", "unsure"):
            continue
        if (not review["reviewer"]["name"].strip() or review["reviewer"]["kind"] not in ("human", "agent")
                or not row["basis"].strip()):
            raise ValueError("Named reviewer and evidence basis required")
        m = mapped[row["pair_id"]]
        score_a = .5 if row["winner"] == "tie" else int(row["winner"] == "A")
        ties += row["winner"] == "tie"
        scores[by_id[row["pair_id"]]["case_id"]].append(score_a if m["A_arm"] == arms[0] else 1-score_a)
        decided.append((m["A_arm"], m["B_arm"], score_a))
    complete = len(decided) == len(rows)
    ratings = {name: 1000. for name in arms}
    order = list(decided)
    random.Random(review["seed"]).shuffle(order)
    for a, b, outcome in order:
        expected = 1 / (1 + 10 ** ((ratings[b]-ratings[a]) / 400))
        change = 16 * (outcome - expected)
        ratings[a] += change
        ratings[b] -= change
    return {"reviewer": review["reviewer"], "arms": arms, "total_pairs": len(rows), "decided_pairs": len(decided),
        "coverage": len(decided)/len(rows) if rows else 0, "ties": ties,
        "first_arm_score_with_half_ties": cluster_interval(scores) if complete else None,
        "elo": {"ratings": ratings, "initial": 1000, "K": 16, "seed": review["seed"]} if complete else None,
        "notice": "Pairwise quality is rubric-dependent; not inherently more reliable than absolute scores. Elo is exploratory, order-dependent, and no ability ranking from tiny samples."}
