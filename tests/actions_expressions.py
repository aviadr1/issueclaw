"""Evaluate the GitHub Actions expressions this repository's workflows rely on.

Workflow YAML cannot run locally, so tests evaluate the real conditions against the
values GitHub documents for `needs`, `steps` and `inputs` instead of matching text.
https://docs.github.com/actions/reference/workflows-and-actions/expressions
"""

import re

TOKEN = re.compile(r"\s*('(?:[^']|'')*'|\|\||&&|==|!=|[!()]|[A-Za-z_][\w.-]*)")
STATUS = ("always", "cancelled", "success", "failure")


def unwrap(text):
    """The expression inside `${{ }}`; `if:` may omit the wrapper."""
    text = str(text).strip()
    match = re.fullmatch(r"\$\{\{(.*)\}\}", text, re.S)
    return match[1] if match else text


def _equal(left, right):
    if isinstance(left, str) and isinstance(right, str):
        return left.lower() == right.lower()
    # A missing value equals an empty string; no other mixed comparison is used.
    return (left in (None, "")) and (right in (None, ""))


def evaluate(expression, context, status=None):
    """Evaluate with GitHub's truthiness: '', null and false are falsy, '0' is not."""
    text, tokens, position = unwrap(expression), [], 0
    while text[position:].strip():
        match = TOKEN.match(text, position)
        if match is None:
            raise ValueError(f"Unsupported expression: {text[position:]!r}")
        tokens.append(match[1])
        position = match.end()

    def take(*wanted):
        if tokens and tokens[0] in wanted:
            return tokens.pop(0)
        return None

    def either():
        value = both()
        while take("||"):
            other = both()
            value = value or other
        return value

    def both():
        value = comparison()
        while take("&&"):
            other = comparison()
            value = other if value else value
        return value

    def comparison():
        value = unary()
        while operator := take("==", "!="):
            value = _equal(value, unary()) == (operator == "==")
        return value

    def unary():
        if take("!"):
            return not unary()
        if take("("):
            value = either()
            assert take(")")
            return value
        token = tokens.pop(0)
        if token.startswith("'"):
            return token[1:-1].replace("''", "'")
        if take("("):
            assert take(")")
            return (status or {})[token]
        value = context
        for part in token.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        return value

    result = either()
    assert not tokens, f"Unparsed: {tokens}"
    return result


def condition(node, context, *, succeeded, cancelled=False):
    """Whether a job or step runs, adding GitHub's implicit success() check."""
    expression = unwrap(node.get("if", "success()"))
    status = {
        "always": True,
        "cancelled": cancelled,
        "success": succeeded and not cancelled,
        "failure": not succeeded and not cancelled,
    }
    if not any(re.search(rf"\b{name}\(\)", expression) for name in STATUS):
        expression = f"success() && ({expression})"
    return bool(evaluate(expression, context, status))
