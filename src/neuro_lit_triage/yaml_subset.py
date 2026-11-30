"""Read indentation-based YAML mappings, lists, and scalars.

Mapping keys are bare identifiers or integers. Lists can use an inline
mapping head (such as "- name: bread"). Flow syntax is limited to [] and
{}. Scalars include finite decimal and exponent forms. Strings may be plain,
YAML single-quoted, or JSON double-quoted.
"""

import json
import math
import re


_ENTRY = re.compile(r"([\w-]+):(?: +(.*)|$)")
_COMMENT = re.compile(r"""(?:"(?:\\.|[^"\\])*"|'(?:''|[^'])*')|(?:^|\s)(#.*$)""")
_INTEGER = re.compile(r"[-+]?[0-9]+")
_FLOAT = re.compile(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?")
_NONFINITE = {".inf", "+.inf", "-.inf", ".nan"}
_SINGLE_QUOTED = re.compile(r"'(?:''|[^'])*'")
_LITERALS = {"true": True, "false": False, "null": None, "~": None}


def _without_comment(line):
    for match in _COMMENT.finditer(line):
        if match.group(1) is not None:
            return line[:match.start(1)].rstrip()
    return line.rstrip()


def _scalar(value):
    if value in _LITERALS:
        return _LITERALS[value]
    if _INTEGER.fullmatch(value):
        return int(value)
    if value.lower() in _NONFINITE:
        raise ValueError("non-finite floats are not supported")
    if _FLOAT.fullmatch(value):
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("non-finite floats are not supported")
        return number
    if value == "[]":
        return []
    if value == "{}":
        return {}
    if value.startswith('"'):
        return json.loads(value)
    if _SINGLE_QUOTED.fullmatch(value):
        return value[1:-1].replace("''", "'")
    if value[0] in "'[]{}&*!|>@`%?" or value in {"---", "..."}:
        raise ValueError("unsupported YAML syntax")
    return value


def loads(source):
    """Parse the supported YAML subset, raising ValueError on syntax errors."""
    lines = []
    for number, raw in enumerate(source.splitlines(), 1):
        if raw.lstrip(" ").startswith("\t"):
            raise ValueError(f"line {number}: use spaces for indentation")
        line = _without_comment(raw)
        content = line.lstrip(" ")
        if not content:
            continue
        indent = len(line) - len(content)
        if content.startswith("- ") and _ENTRY.fullmatch(content[2:]):
            lines.extend(((indent, "-", number), (indent + 2, content[2:], number)))
        else:
            lines.append((indent, content, number))
    if not lines:
        raise ValueError("empty YAML document")
    if lines[0][0]:
        raise ValueError(f"line {lines[0][2]}: root must be unindented")

    def block(index):
        indent, first, _ = lines[index]
        sequence = first == "-" or first.startswith("- ")
        if not sequence and not _ENTRY.fullmatch(first):
            return value_at(first, index)
        result = [] if sequence else {}
        while index < len(lines) and lines[index][0] == indent:
            _, content, number = lines[index]
            if sequence:
                if content != "-" and not content.startswith("- "):
                    raise ValueError(f"line {number}: expected a list item")
                item, index = value_at(content[1:].strip(), index)
                result.append(item)
            else:
                match = _ENTRY.fullmatch(content)
                if not match:
                    raise ValueError(f"line {number}: expected a mapping entry")
                key, raw_value = match.groups()
                if _INTEGER.fullmatch(key):
                    key = int(key)
                if key in result:
                    raise ValueError(f"line {number}: duplicate key {key!r}")
                result[key], index = value_at(raw_value, index)
        return result, index

    def value_at(value, index):
        indent, _, number = lines[index]
        index += 1
        if value:
            try:
                return _scalar(value), index
            except ValueError as exc:
                raise ValueError(f"line {number}: {exc}") from exc
        if index < len(lines) and lines[index][0] > indent:
            return block(index)
        return None, index

    result, index = block(0)
    if index != len(lines):
        raise ValueError(f"line {lines[index][2]}: unexpected indentation or content")
    return result
