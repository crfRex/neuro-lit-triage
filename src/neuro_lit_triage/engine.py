"""Apply configured corrections to fixed judgments."""

def correct(record, rules):
    """Return a corrected copy, leaving the fixed judgment untouched."""
    topic, alt, level = record["topic"], record.get("alt"), record["R"]
    facts = record.get("facts", {})
    for target, conditions in rules["redirects"].items():
        if all(key in facts and type(facts[key]) is type(value) and facts[key] == value
               for key, value in conditions.items()):
            topic = target
            if topic == alt:
                alt = None
            break

    relevance = rules["relevance"]
    lowest, lowest_topics = relevance["lowest"], relevance["lowest_topics"]
    if topic in lowest_topics:
        level = lowest
    elif level == lowest:
        if topic in relevance["promote_before_alt"] or alt not in lowest_topics:
            level = relevance["fallback"]
        else:
            topic, alt = alt, topic
    level = min(level, relevance["caps"].get(topic, level))

    badges = rules["badges"]
    use = list(dict.fromkeys(record["use"]))
    if level == lowest:
        allowed = badges["lowest_exceptions"].get(topic, [])
        primary = record.get("badge_primary_results", [])
        use = [code for code in use if code in allowed and code in primary]
    limit = badges["limit"]
    if len(use) > limit:
        use = sorted(use, key=badges["priority"].index)[:limit]

    return {**record, "topic": topic, "alt": alt, "R": level, "use": use}


def rule_diff(records, old_rules, new_rules):
    """Report field-level changes for judgments affected by a rule edit."""
    changes = []
    for record in records:
        old = correct(record, old_rules)
        new = correct(record, new_rules)
        fields = {field: {"old": value, "new": new[field]}
                  for field, value in old.items() if value != new[field]}
        if fields:
            changes.append({"id": record["id"], "fields": fields})
    return changes
