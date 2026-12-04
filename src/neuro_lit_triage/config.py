"""Load and validate the taxonomy, rule, and PubMed config files."""

import re
from urllib.parse import urlsplit

from . import yaml_subset


TAG_CHARACTERS = "ASCII letters, digits, underscores, or hyphens"
_TAG_COMPONENT = re.compile(r"[A-Za-z0-9_-]+")


def is_tag_component(value):
    return isinstance(value, str) and _TAG_COMPONENT.fullmatch(value) is not None


def _yaml_mapping(path, content=None):
    try:
        text = path.read_text(encoding="utf-8") if content is None else content.decode("utf-8")
        value = yaml_subset.loads(text)
        if not isinstance(value, dict):
            raise ValueError("expected a mapping at the root")
        return value
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _fields(mapping, names, *, optional=""):
    required = set(names.split())
    message = f"expected exactly these fields: {names}"
    if optional:
        message += f" (optional: {optional})"
    _require(isinstance(mapping, dict) and required <= mapping.keys() <= required.union(optional.split()),
             message)


def _known_list(value, choices):
    return isinstance(value, list) and all(isinstance(code, str) and code in choices
                                           for code in value)


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def load_pubmed_config(path):
    config = _yaml_mapping(path)
    tool = config.get("tool")
    _require(_nonempty_text(tool) and not any(char.isspace() for char in tool),
             f"{path}: tool must be a nonempty string without whitespace")
    _require(config.get("database") == "pubmed", f"{path}: database must be pubmed")
    if "query" in config:
        _require(_nonempty_text(config["query"]), f"{path}: query must be a nonempty string")

    config.setdefault("retmax", 20)
    base_url = config.setdefault("base_url", "https://eutils.ncbi.nlm.nih.gov/entrez/eutils")
    message = f"{path}: base_url must be an HTTP(S) URL without credentials, query, or fragment"
    _require(_nonempty_text(base_url) and not any(char.isspace() for char in base_url), message)
    try:
        parts = urlsplit(base_url)
    except ValueError:
        raise ValueError(message) from None
    _require(parts.scheme in ("http", "https") and parts.hostname and parts.username is None
             and "?" not in base_url and "#" not in base_url, message)
    return config


class MissingQueryError(ValueError):
    pass


def resolve_query(config, override):
    query = config.get("query") if override is None else override
    if query is None:
        raise MissingQueryError("--query is required when fetch.yaml has no query")
    if not _nonempty_text(query):
        raise ValueError("--query must be nonempty")
    return query


def load_taxonomy(path, *, content=None):
    taxonomy = _yaml_mapping(path, content)
    try:
        _fields(taxonomy, "topics scale badges tags", optional="species")
        topics, scale, badges, tags = (taxonomy[key] for key in ("topics", "scale", "badges", "tags"))
        _require(isinstance(topics, dict) and topics, "topics must be a nonempty mapping")
        for code, topic in topics.items():
            _require(is_tag_component(code), f"topic codes must contain only {TAG_CHARACTERS}")
            _fields(topic, "name definition")
            _require(all(map(_nonempty_text, topic.values())), f"{code} needs a name and definition")
        _require(isinstance(scale, dict) and scale and all(
            type(level) is int and _nonempty_text(description) for level, description in scale.items()
        ), "scale must map integers to descriptions")
        _require(isinstance(badges, dict) and all(map(_nonempty_text, badges.values())),
                 "badges must map codes to grant criteria")
        _require(all(map(is_tag_component, badges)), f"badge codes must contain only {TAG_CHARACTERS}")
        if "species" in taxonomy:
            species = taxonomy["species"]
            _require(isinstance(species, dict) and all(map(_nonempty_text, species.values())),
                     "species must map codes to nonempty display names")
            _require(all(map(is_tag_component, species)), f"species codes must contain only {TAG_CHARACTERS}")
        _fields(tags, "R use group topic src conf")
        _require(all(map(is_tag_component, tags.values())),
                 f"tag prefixes must be nonempty strings containing only {TAG_CHARACTERS}")
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return taxonomy


def load_rules(path, taxonomy, *, content=None):
    rules = _yaml_mapping(path, content)
    topics, scale, badge_codes = (taxonomy[key] for key in ("topics", "scale", "badges"))
    try:
        _fields(rules, "redirects relevance badges")
        redirects = rules["redirects"]
        _require(isinstance(redirects, dict) and all(
            topic in topics and isinstance(facts, dict) and facts and
            all(isinstance(key, str) and (value is None or type(value) in (bool, int, str))
                for key, value in facts.items())
            for topic, facts in redirects.items()
        ), "redirects must map known topics to nonempty scalar fact conditions")

        relevance = rules["relevance"]
        _fields(relevance, "lowest fallback lowest_topics promote_before_alt caps")
        lowest, fallback = relevance["lowest"], relevance["fallback"]
        _require(type(lowest) is int and type(fallback) is int and lowest == min(scale)
                 and fallback in scale and fallback > lowest, "invalid relevance lowest or fallback")
        lowest_topics = relevance["lowest_topics"]
        _require(_known_list(lowest_topics, topics), "lowest_topics must list known topics")
        promoted = relevance["promote_before_alt"]
        _require(_known_list(promoted, topics) and not set(promoted).intersection(lowest_topics),
                 "promote_before_alt must list known topics above the lowest relevance")
        caps = relevance["caps"]
        _require(isinstance(caps, dict) and all(
            topic in topics and topic not in lowest_topics and type(cap) is int and cap in scale
            and cap > lowest for topic, cap in caps.items()
        ), "caps must map known non-lowest topics to levels above the lowest relevance")

        badges = rules["badges"]
        _fields(badges, "limit priority lowest_exceptions")
        _require(type(badges["limit"]) is int and badges["limit"] >= 0,
                 "badge limit must be a nonnegative integer")
        priority = badges["priority"]
        _require(_known_list(priority, badge_codes) and len(priority) == len(badge_codes)
                 and set(priority) == set(badge_codes), "badge priority must list every badge once")
        exceptions = badges["lowest_exceptions"]
        _require(isinstance(exceptions, dict) and all(
            topic in lowest_topics and _known_list(codes, badge_codes)
            for topic, codes in exceptions.items()
        ), "badge exceptions must map lowest-relevance topics to known badge codes")
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from exc
    return rules
