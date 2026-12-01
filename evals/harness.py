"""Loading eval cases, scoring invoice drafts and rendering the eval report."""

import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

from assistant.drafts import DraftInvoice


class DraftCase(BaseModel):
    """One invoice draft eval case.

    Attributes:
        id: Stable case identifier.
        text: Free-text request given to the model.
        expected: Draft the model should produce.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    text: str
    expected: DraftInvoice


def load_eval_cases[C: BaseModel](path: str | Path, case_type: type[C]) -> list[C]:
    """Read and validate the cases of a YAML file.

    Args:
        path: YAML file holding a list of cases.
        case_type: Model every case must validate against.

    Returns:
        The validated cases in file order.

    Raises:
        ValueError: When the top level of the file is not a list.
    """
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"{path}: the top level must be a list of cases.")
    return [case_type.model_validate(item) for item in data]


def normalize_name(name: str) -> str:
    """Reduce a customer name to a form that ignores case, punctuation and spacing.

    Args:
        name: Customer name.

    Returns:
        The normalized name.
    """
    folded = unicodedata.normalize("NFKC", name).casefold()
    return " ".join(re.sub(r"[^\w\s]", " ", folded).split())


def field_accuracy(actual: DraftInvoice, expected: DraftInvoice) -> float:
    """Score a draft as the fraction of correct fields.

    Fields are the customer name, the number of lines and, for each expected line, its
    quantity and unit price. A missing line makes both of its fields wrong.

    Args:
        actual: Draft produced by the model.
        expected: Draft the case expects.

    Returns:
        A score between 0 and 1.
    """
    correct = int(normalize_name(actual.customer_name) == normalize_name(expected.customer_name))
    correct += int(len(actual.lines) == len(expected.lines))
    # ponytail: lines compared by position; pair lines by best match if models start reordering them
    for got, want in zip(actual.lines, expected.lines, strict=False):
        correct += int(got.quantity == want.quantity)
        correct += int(got.unit_price_minor == want.unit_price_minor)
    return correct / (2 + 2 * len(expected.lines))


@dataclass
class SuiteResult:
    """Scores of one eval suite.

    Attributes:
        name: Suite name.
        threshold: Minimum accuracy to pass.
        scores: Case id to score between 0 and 1.
    """

    name: str
    threshold: float
    scores: dict[str, float] = field(default_factory=dict)

    @property
    def accuracy(self) -> float:
        """Mean score of the cases.

        Returns:
            The mean, or 0 when there are no cases.
        """
        return sum(self.scores.values()) / len(self.scores) if self.scores else 0.0

    @property
    def passed(self) -> bool:
        """Tell whether the suite reaches its threshold.

        Returns:
            True when the accuracy is at least the threshold.
        """
        return self.accuracy >= self.threshold


@dataclass
class EvalReport:
    """Results of an eval run.

    Attributes:
        model: Model under evaluation.
        suites: Suites run so far.
        calls: Number of model calls made.
        cost_micros: Cost of those calls in micro-USD.
    """

    model: str
    suites: list[SuiteResult] = field(default_factory=list)
    calls: int = 0
    cost_micros: int = 0

    def render(self) -> str:
        """Render the report as Markdown.

        Returns:
            The report text.
        """
        rows = [
            f"| {s.name} | {len(s.scores)} | {s.accuracy:.1%} | {s.threshold:.0%} "
            f"| {'pass' if s.passed else 'FAIL'} |"
            for s in self.suites
        ]
        dollars = Decimal(self.cost_micros) / 1_000_000
        lines = [
            f"### AI evals with {self.model}",
            "",
            "| Suite | Cases | Accuracy | Threshold | Result |",
            "| --- | ---: | ---: | ---: | --- |",
            *rows,
            "",
            f"Model calls: {self.calls}. Cost: {self.cost_micros} micro-USD (${dollars:.6f}).",
        ]
        below = [
            f"{s.name}: " + ", ".join(f"{cid} ({v:.2f})" for cid, v in s.scores.items() if v < 1)
            for s in self.suites
            if any(v < 1 for v in s.scores.values())
        ]
        if below:
            lines += ["", "Cases below a full score: " + "; ".join(below) + "."]
        return "\n".join(lines) + "\n"
