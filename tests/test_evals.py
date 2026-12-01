"""The eval harness: loading cases, scoring drafts and rendering the report."""

from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from assistant.drafts import DraftInvoice, DraftLine
from evals.harness import DraftCase, EvalReport, SuiteResult, field_accuracy, load_eval_cases

TWO_CASES = """
- id: a-1
  text: Bill Acme for 2.5 hours at $90
  expected:
    customer_name: Acme
    lines:
      - {description: Consulting, quantity: 2.5, unit_price_minor: 9000}
- id: a-2
  text: Bill Beta one license
  expected:
    customer_name: Beta
    lines:
      - {description: License, quantity: 1, unit_price_minor: 4900}
"""


def draft(name: str, *lines: tuple[str, int]) -> DraftInvoice:
    """Build a draft whose lines are given as quantity and unit price in cents.

    Args:
        name: Customer name.
        *lines: Pairs of quantity (as text) and unit price in cents.

    Returns:
        The draft.
    """
    return DraftInvoice(
        customer_name=name,
        lines=[
            DraftLine(description="x", quantity=Decimal(q), unit_price_minor=p) for q, p in lines
        ],
    )


def test_load_eval_cases_parses_yaml(tmp_path: Path) -> None:
    """Two cases load with exact decimal quantities and integer cents.

    Args:
        tmp_path: Temporary directory.
    """
    path = tmp_path / "cases.yaml"
    path.write_text(TWO_CASES, encoding="utf-8")
    cases = load_eval_cases(path, DraftCase)
    assert [c.id for c in cases] == ["a-1", "a-2"]
    line = cases[0].expected.lines[0]
    assert line.quantity == Decimal("2.5")
    assert isinstance(line.unit_price_minor, int)


def test_load_eval_cases_rejects_a_bad_case(tmp_path: Path) -> None:
    """A case missing a field raises a validation error.

    Args:
        tmp_path: Temporary directory.
    """
    path = tmp_path / "cases.yaml"
    path.write_text("- id: a-1\n  text: hi\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_eval_cases(path, DraftCase)


def test_load_eval_cases_requires_a_list(tmp_path: Path) -> None:
    """A mapping at the top level raises a value error naming the file.

    Args:
        tmp_path: Temporary directory.
    """
    path = tmp_path / "cases.yaml"
    path.write_text("id: a-1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="cases.yaml"):
        load_eval_cases(path, DraftCase)


def test_field_accuracy_exact_match() -> None:
    """An identical draft scores 1."""
    one = draft("Acme", ("2", 100), ("1", 500))
    assert field_accuracy(one, one) == 1.0


def test_field_accuracy_ignores_case_punctuation_and_spacing_in_names() -> None:
    """Names that differ only by case, punctuation and spacing match."""
    actual = draft("ACME  corp.", ("1", 100))
    assert field_accuracy(actual, draft("Acme Corp", ("1", 100))) == 1.0


def test_field_accuracy_wrong_price() -> None:
    """One wrong price among six fields scores five sixths."""
    expected = draft("Acme", ("2", 100), ("1", 500))
    actual = draft("Acme", ("2", 100), ("1", 501))
    assert field_accuracy(actual, expected) == pytest.approx(5 / 6)


def test_field_accuracy_missing_line() -> None:
    """A missing line makes the count and both of its fields wrong."""
    expected = draft("Acme", ("2", 100), ("1", 500))
    assert field_accuracy(draft("Acme", ("2", 100)), expected) == pytest.approx(3 / 6)


def test_field_accuracy_extra_line() -> None:
    """An extra line only makes the line count wrong."""
    expected = draft("Acme", ("2", 100), ("1", 500))
    actual = draft("Acme", ("2", 100), ("1", 500), ("1", 1))
    assert field_accuracy(actual, expected) == pytest.approx(5 / 6)


def test_field_accuracy_compares_quantities_by_value() -> None:
    """Quantity 3 equals 3.000."""
    assert field_accuracy(draft("A", ("3.000", 1)), draft("A", ("3", 1))) == 1.0


def scores(full: int, total: int) -> dict[str, float]:
    """Build case scores with a given number of full scores and zeros for the rest.

    Args:
        full: Cases scoring 1.
        total: Total number of cases.

    Returns:
        Case id to score.
    """
    return {f"c{i}": 1.0 if i < full else 0.0 for i in range(total)}


def test_suite_passes_exactly_at_the_threshold() -> None:
    """Nine of ten full scores pass a 0.9 threshold and eight fail it."""
    assert SuiteResult("s", 0.9, scores(9, 10)).passed
    assert not SuiteResult("s", 0.9, scores(8, 10)).passed
    assert SuiteResult("s", 0.9).accuracy == 0.0


def test_report_renders_markdown() -> None:
    """The report shows the table, the cost in dollars and the imperfect cases."""
    good = SuiteResult(
        "Invoice drafts", 0.9, {"d-01": 1.0, "d-07": 2 / 3, "d-21": 0.0, "d-22": 1.0}
    )
    bad = SuiteResult("Other", 0.9, {"o-1": 0.0})
    report = EvalReport("some/model", [good, bad], calls=58, cost_micros=41230)
    out = report.render()
    assert out.startswith("### AI evals with some/model\n")
    assert "| Invoice drafts | 4 | 66.7% | 90% | FAIL |" in out
    assert "| Other | 1 | 0.0% | 90% | FAIL |" in out
    assert "Model calls: 58. Cost: 41230 micro-USD ($0.041230)." in out
    assert (
        "Cases below a full score: Invoice drafts: d-07 (0.67), d-21 (0.00); Other: o-1 (0.00)."
        in out
    )


def test_report_omits_the_imperfect_cases_line_when_all_score_one() -> None:
    """With every case at 1 there is no below-a-full-score line, and a pass is shown."""
    suite = SuiteResult("Invoice drafts", 0.9, {"d-01": 1.0})
    out = EvalReport("m", [suite]).render()
    assert "Cases below" not in out
    assert "| Invoice drafts | 1 | 100.0% | 90% | pass |" in out


def test_repository_draft_suite_is_well_formed() -> None:
    """The shipped invoice draft file loads, holds 40 cases and has unique ids."""
    path = Path(__file__).resolve().parents[1] / "evals" / "draft_invoice.yaml"
    cases = load_eval_cases(path, DraftCase)
    assert len(cases) == 40
    assert len({c.id for c in cases}) == 40
