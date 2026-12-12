"""Apply numeric intent thresholds without reinterpreting user semantics."""
from copy import deepcopy
from typing import Any


def assess_intents(primary: dict[str, Any], secondary: list[dict[str, Any]], threshold: float) -> dict[str, Any]:
    scores = [deepcopy(primary), *deepcopy(secondary)]
    accepted, excluded, seen = [], [], set()
    for index, item in enumerate(scores):
        name = item["name"]
        reason = "below_threshold" if item["confidence"] < threshold else "duplicate" if name in seen else ""
        if reason:
            excluded.append({**item, "position": "primary" if index == 0 else "secondary", "reason": reason})
        else:
            accepted.append(item)
            seen.add(name)
    business = [item for item in accepted if item["name"] != "greeting"]
    effective_primary = (business or accepted or [None])[0]
    return {
        "threshold": threshold,
        "primary": effective_primary,
        "secondary": [item for item in accepted if item is not effective_primary],
        "excluded": excluded,
        "raw_primary": deepcopy(primary),
        "raw_secondary": deepcopy(secondary),
        "status": "accepted" if effective_primary else "unmatched",
    }
