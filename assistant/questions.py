"""Answering questions about the business from read-only tool calls, with cited invoices."""

import re
from datetime import date

from assistant.llm import LLMClient
from assistant.models import LLMCall
from assistant.tools import TOOLS

READ_TOOLS = (
    "search_invoices",
    "get_invoice",
    "list_overdue",
    "get_customer",
    "explain_match",
    "billed_totals",
    "payment_behavior",
)
"""Tools offered for questions: they only read, so a question can never change data."""

PROMPT = (
    "You answer questions about the invoicing data of one business. Today is {today}, a "
    "{weekday}. Take every fact and figure from the tools; never guess and never use figures "
    "from memory. When the tools do not give the answer, say that you cannot tell. Quarters "
    "are calendar quarters: January to March, April to June, July to September and October "
    "to December. Tool amounts are integer cents: write them in currency units with two "
    "decimals and the currency code, for example USD 1,250.00, and never add up amounts in "
    "different currencies. Cite every invoice or credit note the answer relies on by its "
    "reference in square brackets, for example [INV-2026-00042]. Answer briefly, in plain text "
    "without Markdown, in the language of the question."
)

_CITATION = re.compile(r"\[([^\[\]\n]+)\]")
_REFERENCE = re.compile(r"[^\s,;]+")


def answer_question(question: str, llm: LLMClient, *, today: date, model: str) -> str:
    """Answer a question about the business with the read tools only.

    Args:
        question: What the signed-in member asks.
        llm: Client acting for that member, whose tools run with the member's permissions.
        today: Current date in the timezone of the tenant, for questions about periods.
        model: OpenRouter model id.

    Returns:
        The answer of the model, which cites invoices by reference in square brackets.
    """
    messages = [
        {
            "role": "system",
            "content": PROMPT.format(today=today.isoformat(), weekday=today.strftime("%A")),
        },
        {"role": "user", "content": question},
    ]
    tools = [TOOLS[name] for name in READ_TOOLS]
    return llm.run_tools(messages, tools, model=model, use_case=LLMCall.UseCase.QUESTION)


def citations(answer: str) -> list[tuple[int, int]]:
    """Find where an answer cites references: each token inside square brackets.

    Args:
        answer: Text of the answer.

    Returns:
        The start and end offsets of each cited token, in order of appearance.
    """
    return [
        (group.start(1) + token.start(), group.start(1) + token.end())
        for group in _CITATION.finditer(answer)
        for token in _REFERENCE.finditer(group.group(1))
    ]


def cited_references(answer: str) -> list[str]:
    """List the references an answer cites in square brackets.

    Args:
        answer: Text of the answer.

    Returns:
        The distinct references in order of first appearance.
    """
    return list(dict.fromkeys(answer[start:end] for start, end in citations(answer)))
