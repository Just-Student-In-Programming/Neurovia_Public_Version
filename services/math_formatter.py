"""Convert common LaTeX math output into readable Telegram text."""

from __future__ import annotations

import re


_SYMBOLS = {
    "cdot": "×", "times": "×", "div": "÷", "pm": "±",
    "neq": "≠", "ne": "≠", "le": "≤", "leq": "≤",
    "ge": "≥", "geq": "≥", "approx": "≈", "equiv": "≡",
    "rightarrow": "→", "to": "→", "Rightarrow": "⇒",
    "infty": "∞", "pi": "π", "Delta": "Δ", "alpha": "α",
    "beta": "β", "gamma": "γ", "theta": "θ", "lambda": "λ",
    "mu": "μ", "sigma": "σ", "omega": "ω", "sum": "∑",
    "prod": "∏", "in": "∈", "notin": "∉", "forall": "∀",
    "exists": "∃", "degree": "°", "angle": "∠",
}

_SUPERSCRIPT = str.maketrans(
    "0123456789+-=()n",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿ",
)
_SUBSCRIPT = str.maketrans(
    "0123456789+-=()",
    "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎",
)


def _read_group(text: str, index: int) -> tuple[str, int] | None:
    """Read a balanced {...} group starting at index."""
    if index >= len(text) or text[index] != "{":
        return None

    depth = 0
    start = index + 1
    cursor = index

    while cursor < len(text):
        char = text[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:cursor], cursor + 1
        cursor += 1

    return text[start:], len(text)


def _read_optional_group(
    text: str,
    index: int,
    opening: str,
    closing: str,
) -> tuple[str, int] | None:
    if index >= len(text) or text[index] != opening:
        return None

    depth = 0
    start = index + 1
    cursor = index
    while cursor < len(text):
        char = text[cursor]
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return text[start:cursor], cursor + 1
        cursor += 1

    return text[start:], len(text)


def _format_script(
    value: str,
    translation: dict[int, int],
    fallback: str,
) -> str:
    value = _format_latex(value).strip()
    if value and all(char == "," or char.isspace() or ord(char) in translation for char in value):
        return "".join(
            char.translate(translation) if ord(char) in translation else char
            for char in value
        )
    return f"{fallback}({value})"


def _needs_parentheses(value: str) -> bool:
    return bool(re.search(r"[+\-×÷/]", value))


def _strip_math_dollar_delimiters(text: str) -> str:
    """Remove paired math-dollar delimiters without consuming currency text."""
    text = re.sub(
        r"\$\$(.*?)\$\$",
        lambda match: match.group(1),
        text,
        flags=re.DOTALL,
    )

    def is_math_expression(expression: str) -> bool:
        expression = expression.strip()
        if not expression:
            return False
        words = re.findall(r"[A-Za-zА-Яа-яЁё]+", expression)
        if len(words) > 1:
            return False
        return (
            bool(re.search(r"[\\^_=+*/<>≤≥]", expression))
            or bool(re.fullmatch(r"[A-Za-zА-Яа-яЁё][\w^_{}]*", expression))
        )

    result: list[str] = []
    cursor = 0
    while cursor < len(text):
        opening = text.find("$", cursor)
        if opening < 0:
            result.append(text[cursor:])
            break
        result.append(text[cursor:opening])
        search_from = opening + 1
        matched = False
        while True:
            closing = text.find("$", search_from)
            if closing < 0:
                break
            expression = text[opening + 1:closing]
            if is_math_expression(expression):
                result.append(expression)
                cursor = closing + 1
                matched = True
                break
            search_from = closing + 1

        if not matched:
            result.append("$")
            cursor = opening + 1

    return "".join(result)

def _format_latex(text: str) -> str:
    """Translate common LaTeX commands without changing the calculation."""
    text = _strip_math_dollar_delimiters(text)
    result: list[str] = []
    index = 0
    grouped_commands = {
        "text", "mathrm", "mathbf", "mathit", "operatorname",
        "overline", "underline", "boxed", "boldsymbol", "mathsf",
        "mathtt", "textrm",
    }
    spacing_commands = {
        "displaystyle", "textstyle", "scriptstyle", "quad", "qquad",
        "enspace", "thinspace", "limits", "nonumber",
    }

    while index < len(text):
        if text.startswith((r"\[", r"\]", r"\(", r"\)"), index):
            index += 2
            continue

        char = text[index]
        if char == "$":
            result.append(char)
            index += 1
            continue

        if char in "^_":
            marker = char
            cursor = index + 1
            if cursor < len(text) and text[cursor] == "{":
                group = _read_group(text, cursor)
                if group is None:
                    result.append(marker)
                    index += 1
                    continue
                value, index = group
            elif cursor < len(text):
                value = text[cursor]
                index = cursor + 1
            else:
                result.append(marker)
                index += 1
                continue

            if marker == "^":
                result.append(_format_script(value, _SUPERSCRIPT, "^"))
            else:
                result.append(_format_script(value, _SUBSCRIPT, "_"))
            continue

        if char == "\\":
            if text.startswith("\\\\", index):
                result.append("\n")
                index += 2
                continue

            cursor = index + 1
            if cursor >= len(text):
                index += 1
                continue

            if not text[cursor].isalpha():
                escaped = text[cursor]
                if escaped in "%_{}&#$":
                    result.append(escaped)
                elif escaped in ",;:! ":
                    result.append(" ")
                index = cursor + 1
                continue

            command_start = cursor
            while cursor < len(text) and text[cursor].isalpha():
                cursor += 1
            command = text[command_start:cursor]

            if command in {
                "left", "right", "big", "Big", "bigl", "bigr",
                "Bigl", "Bigr",
            }:
                index = cursor
                continue

            if command in {"begin", "end"}:
                group_start = cursor
                while group_start < len(text) and text[group_start].isspace():
                    group_start += 1
                group = _read_group(text, group_start)
                index = group[1] if group is not None else cursor
                continue

            group_start = cursor
            while group_start < len(text) and text[group_start].isspace():
                group_start += 1

            if command in {"frac", "dfrac", "tfrac"}:
                numerator = _read_group(text, group_start)
                if numerator is not None:
                    denominator = _read_group(text, numerator[1])
                    if denominator is not None:
                        top = _format_latex(numerator[0]).strip()
                        bottom = _format_latex(denominator[0]).strip()
                        if _needs_parentheses(top):
                            top = f"({top})"
                        if _needs_parentheses(bottom):
                            bottom = f"({bottom})"
                        result.append(f"{top} / {bottom}")
                        index = denominator[1]
                        continue

            if command == "sqrt":
                root_index = ""
                if group_start < len(text) and text[group_start] == "[":
                    optional = _read_optional_group(
                        text, group_start, "[", "]"
                    )
                    if optional is not None:
                        root_index, group_start = optional
                root_group = _read_group(text, group_start)
                if root_group is not None:
                    value = _format_latex(root_group[0]).strip()
                    root_value = (
                        value
                        if re.fullmatch(r"[\w₀-₉⁰-⁹]+", value)
                        else f"({value})"
                    )
                    if root_index == "3":
                        result.append(f"∛{root_value}")
                    elif root_index == "4":
                        result.append(f"∜{root_value}")
                    elif root_index:
                        result.append(f"{root_index}√{root_value}")
                    else:
                        result.append(f"√{root_value}")
                    index = root_group[1]
                    continue

            if command in grouped_commands:
                group = _read_group(text, group_start)
                if group is not None:
                    result.append(_format_latex(group[0]))
                    index = group[1]
                    continue

            if command in spacing_commands:
                result.append(" ")
            elif command in _SYMBOLS:
                result.append(_SYMBOLS[command])
            elif command in {"ldots", "cdots"}:
                result.append("…")
            elif command == "emptyset":
                result.append("∅")
            else:
                # Never leak an unknown TeX command into Telegram as raw LaTeX.
                result.append(command)

            index = cursor
            continue

        if char == "&":
            result.append(" ")
            index += 1
            continue

        result.append(char)
        index += 1

    return "".join(result)


def _split_chained_equalities(text: str) -> str:
    """Put chained equalities with a variable on separate lines."""
    output: list[str] = []

    for line in text.splitlines():
        indentation = line[: len(line) - len(line.lstrip())]
        body = line.lstrip()
        bullet = ""

        bullet_match = re.match(r"((?:[-*•]\s+)|(?:\d+[.)]\s+))", body)
        if bullet_match:
            bullet = bullet_match.group(1)
            body = body[bullet_match.end():]

        positions: list[int] = []
        depth = 0
        for index, char in enumerate(body):
            if char == "(":
                depth += 1
            elif char == ")":
                depth = max(0, depth - 1)
            elif char == "=" and depth == 0:
                previous = body[index - 1] if index else ""
                following = body[index + 1] if index + 1 < len(body) else ""
                if previous not in "<>=!" and following != "=":
                    positions.append(index)

        if (
            len(positions) < 2
            or re.search(
                r"(?:,|;)\s*[A-Za-zА-Яа-яЁёΔα-ωΑ-Ω][\w₀-₉⁰-⁹]*\s*=",
                body,
            )
        ):
            output.append(line)
            continue

        parts: list[str] = []
        start = 0
        for position in positions:
            parts.append(body[start:position].strip())
            start = position + 1
        parts.append(body[start:].strip())

        left = re.sub(r"[*_]", "", parts[0]).strip()
        if not re.fullmatch(
            r"[A-Za-zА-Яа-яЁёΔα-ωΑ-Ω][\w₀-₉⁰-⁹,′']{0,14}",
            left,
        ):
            output.append(line)
            continue

        first_prefix = indentation + bullet
        continuation_prefix = indentation + (" " * len(bullet))
        output.append(f"{first_prefix}{left} = {parts[1]}")
        for expression in parts[2:]:
            output.append(f"{continuation_prefix}{left} = {expression}")

    return "\n".join(output)


def format_math_response(text: str) -> str:
    """Return a Telegram-friendly math answer with one equality per line."""
    formatted = _format_latex(text)
    formatted = re.sub(r"[ \t]+\n", "\n", formatted)
    formatted = re.sub(r"\n{3,}", "\n\n", formatted)
    formatted = _split_chained_equalities(formatted)
    return formatted.strip()
