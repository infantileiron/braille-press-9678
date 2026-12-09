from app import releases
from app.jsoncodec import integer

SELECTED = "selected"


def _rate(numerator, denominator):
    return round(numerator / denominator, 6) if denominator else None


def _period_stats(db, generation):
    # One covering-index scan per metric. The exposures table is the normalized
    # projection of an impression's result list, so no JSON is parsed at read time.
    exposures = dict(db.execute(
        "SELECT item, COUNT(*) FROM exposures WHERE generation=? GROUP BY item",
        (generation,)))
    selections = dict(db.execute(
        "SELECT responses.item, COUNT(*) FROM responses "
        "JOIN impressions ON impressions.id = responses.impression "
        "WHERE impressions.generation=? AND responses.event=? GROUP BY responses.item",
        (generation, SELECTED)))

    vendors = []
    for item in sorted(set(exposures) | set(selections)):
        exposed = exposures.get(item, 0)
        chosen = selections.get(item, 0)
        vendors.append({"item_id": item, "exposures": exposed, "selections": chosen,
                        "selection_rate": _rate(chosen, exposed)})

    rates = [vendor["selection_rate"] for vendor in vendors
             if vendor["selection_rate"] is not None]
    total_exposures = sum(exposures.values())
    total_selections = sum(selections.values())
    return {
        "generation": generation,
        "vendors": vendors,
        "vendor_count": len(rates),
        # Every vendor with traffic casts one vote regardless of its exposure volume,
        # so a vendor with one tenth of another shop's traffic keeps an equal voice.
        "equal_weight_selection_rate": round(sum(rates) / len(rates), 6) if rates else None,
        # The volume-weighted figure is kept and labeled explicitly: it is the number
        # that can move in the opposite direction of every individual vendor.
        "pooled_selection_rate": _rate(total_selections, total_exposures),
        "total_exposures": total_exposures,
        "total_selections": total_selections,
    }


def vendor_review(db, generation):
    integer(generation, "generation", 1)
    release = releases.get_release(db, generation)
    current = _period_stats(db, generation)
    parent = release["parent"]
    previous = _period_stats(db, parent) if parent is not None else None
    if previous is not None:
        change = {}
        for key in ("equal_weight_selection_rate", "pooled_selection_rate"):
            new_value, old_value = current[key], previous[key]
            change[key] = round(new_value - old_value, 6) if new_value is not None and old_value is not None else None
    else:
        change = None
    return {"generation": generation, "parent_generation": parent,
            "current": current, "previous": previous, "rate_change": change}
