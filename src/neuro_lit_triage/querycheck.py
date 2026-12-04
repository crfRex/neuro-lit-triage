"""Check common PubMed query syntax locally."""

import re


# Common PubMed field tags and their long forms. PubMed supports other tags.
_FIELD_TAGS = frozenset("""
tiab|title/abstract|ti|title|ab|abstract|mh|mesh|mesh terms|majr|mesh major topic|
sh|subheading|tw|text word|all|all fields|au|author|ta|jour|journal|dp|pdat|
date - publication|publication date|edat|date - entry|crdt|date - create|pt|
publication type|la|lang|language|pmid|uid|doi|aid|article identifier|mhda|
date - mesh|ad|affiliation|auid|author identifier|fau|full author name|
ot|other term|sb|subset
""".replace("\n", "").split("|"))
_OPERATORS = {"AND", "OR", "NOT"}
_TOKENS = re.compile(r'"[^"]*"?|\[[^\[\]()"]*\]?|[()\]]|[^\s()\[\]"]+')
_TERM_END = {"term", "field", ")"}
_TERM_START = {"term", "("}


def check_query(text):
    """Return (level, code, message, position) findings in character order."""
    findings = []

    def error(code, message, position):
        findings.append(("error", code, message, position))

    def warning(code, message, position):
        findings.append(("warning", code, message, position))

    tokens = []
    opens = []
    for match in _TOKENS.finditer(text):
        value, position = match.group(), match.start()
        previous = tokens[-1][0] if tokens else None
        kind = "term"
        if value == "(":
            opens.append(position)
            kind = value
        elif value == ")":
            if not opens:
                error("unbalanced-parenthesis", "Closing parenthesis has no opening parenthesis.", position)
            else:
                opening = opens.pop()
                if previous == "(":
                    error("empty-parentheses", "Parentheses must contain a term.", opening)
            kind = value
        elif value.startswith("["):
            kind = "field"
            if not value.endswith("]"):
                error("unbalanced-bracket", "Field tag has no closing bracket.", position)
            else:
                field = " ".join(value[1:-1].lower().split())
                if not field:
                    error("empty-field-tag", "Field tag must contain a name.", position)
                elif field.removesuffix(":noexp") not in _FIELD_TAGS:
                    warning("unknown-field-tag", "Unknown field tag in this check's list of common tags. "
                            "PubMed supports additional tags.", position)
                if previous not in _TERM_END:
                    error("field-without-term", "Field tag must follow a term.", position)
        elif value == "]":
            error("unbalanced-bracket", "Closing bracket has no opening bracket.", position)
            kind = "invalid"
        elif value.startswith('"'):
            if len(value) == 1 or not value.endswith('"'):
                error("unbalanced-quote", "Quoted term has no closing quote.", position)
            elif not value[1:-1].strip():
                error("empty-quotes", "Quotes must contain a term.", position)
            elif value[1:-1].rstrip().endswith("*"):
                warning("quoted-wildcard", "Check the trailing wildcard inside the quoted term.", position)
        elif value in _OPERATORS:
            kind = "operator"
        tokens.append((kind, value, position))

    if not tokens:
        error("empty-query", "Query must contain a term.", 0)
    for position in opens:
        error("unbalanced-parenthesis", "Opening parenthesis has no closing parenthesis.", position)
    for index, (kind, value, position) in enumerate(tokens):
        previous = tokens[index - 1][0] if index else None
        following = tokens[index + 1][0] if index + 1 < len(tokens) else None
        between_terms = previous in _TERM_END and following in _TERM_START
        if kind == "operator" and not between_terms:
            error("misplaced-operator", f"{value} must appear between terms.", position)
        if kind == "term" and value in {"and", "or", "not"} and between_terms:
            warning("lowercase-operator", f"Boolean operators should be uppercase: {value.upper()}.", position)
    return sorted(findings, key=lambda finding: finding[3])


def format_finding(finding):
    level, code, message, position = finding
    return f"{level.upper()} {code} {position}: {message}"
