"""Formulas in a file are written in plain characters."""

import pytest

from src.application.services.plain_math import with_plain_math


@pytest.mark.parametrize(
    ("text", "plain"),
    [
        (r"Tạo $\rightarrow$ sửa", "Tạo → sửa"),
        (r"$E = \gamma mc^2$", "E = γmc²"),
        (r"$$\gamma = \frac{1}{\sqrt{1 - \frac{v^2}{c^2}}}$$", "γ = 1/√(1 - v²/c²)"),
        (r"\(\Delta t = \gamma \Delta t_0\)", "Δt = γΔt₀"),
        (r"$3 \times 10^8$ m/s, $x_{max}$", "3 × 10⁸ m/s, xₘₐₓ"),
        (r"$\text{Lãi} = 5\%$, $90^\circ$, $e^{i\pi}$", "Lãi = 5%, 90°, e^(iπ)"),
        (r"A \rightarrow B", "A → B"),
    ],
)
def test_a_formula_becomes_plain(text, plain):
    assert with_plain_math(text) == plain


@pytest.mark.parametrize(
    "text",
    [
        "giá $5 và $10",
        "$20=$30",
        r"C:\temp\new",
        "không có công thức",
        "",
        "$ chưa đóng",
    ],
)
def test_other_texts_stay(text):
    assert with_plain_math(text) == text


def test_a_broken_formula_ends():
    assert with_plain_math("$" + r"\frac{" * 60 + "x$")


def test_an_escaped_link_is_no_formula():
    text = r"\[x\](https://example.com)"
    assert with_plain_math(text) == text
