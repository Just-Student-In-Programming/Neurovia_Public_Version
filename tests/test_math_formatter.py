from services.math_formatter import format_math_response


def test_converts_latex_without_leaving_math_delimiters():
    source = r"\[x^{2}+\frac{8+4}{4}+\sqrt{16}\]"
    result = format_math_response(source)

    assert "$" not in result
    assert r"\[" not in result
    assert r"\frac" not in result
    assert r"\sqrt" not in result
    assert "x²" in result
    assert "(8+4) / 4" in result
    assert "√16" in result


def test_converts_subscripts_and_preserves_root_pair_index():
    result = format_math_response(r"x_{1,2}= \frac{8\pm4}{4}")

    assert "x₁,₂" in result
    assert "±" in result
    assert r"\frac" not in result


def test_splits_chained_calculations_into_separate_lines():
    source = r"D=b^{2}-4ac=(-8)^{2}-4\cdot2\cdot6=64-48=16"

    assert format_math_response(source) == (
        "D = b²-4ac\n"
        "D = (-8)²-4×2×6\n"
        "D = 64-48\n"
        "D = 16"
    )


def test_does_not_split_multiple_coefficient_assignments():
    source = "Коэффициенты: a=2, b=-8, c=6."

    assert format_math_response(source) == source


def test_does_not_corrupt_overlapping_latex_commands():
    source = r"\left(x^{2}\right)\leq16"
    result = format_math_response(source)

    assert result == "(x²)≤16"
    assert r"\left" not in result
    assert r"\leq" not in result


def test_converts_fraction_with_complex_numerator_safely():
    result = format_math_response(r"\frac{8+4}{2+2}")

    assert result == "(8+4) / (2+2)"


def test_preserves_set_braces_and_currency_symbols():
    source = r"Множество A = \{1, 2, 3\}. Цена — $5."
    assert format_math_response(source) == "Множество A = {1, 2, 3}. Цена — $5."


def test_removes_inline_math_dollar_delimiters():
    assert format_math_response("$x^2$") == "x²"




def test_currency_text_before_inline_math_does_not_consume_math_delimiter():
    source = "Цена $100, а формула $x = 2$ и доход $500"
    assert format_math_response(source) == "Цена $100, а формула x = 2 и доход $500"


def test_does_not_split_independent_assignments_separated_by_semicolons():
    source = "x = 5; y = 10; z = 15"
    assert format_math_response(source) == source


def test_math_tutor_prompt_explicitly_forbids_latex_output():
    from prompts.roles import ROLE_PROMPTS

    prompt = ROLE_PROMPTS["math_tutor"]
    assert "Never output LaTeX commands or $...$ delimiters." in prompt
    assert "plain text and Unicode" in prompt
    assert "x²" in prompt
    assert "(8 + 4) / 4" in prompt
