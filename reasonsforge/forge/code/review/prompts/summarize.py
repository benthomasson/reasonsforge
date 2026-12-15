"""Prompt for generating a narrative summary from a completed code review."""

_SUMMARIZE_BEFORE = """You are summarizing a code review for a pull request.

## Review Report

"""

_SUMMARIZE_AFTER = """

## Instructions

Write a 1-3 sentence narrative summary of this code review. Describe the overall quality of the change and call out the most important findings, if any. Write for a human who will read only this paragraph and nothing else.

Do not use markdown formatting. Do not include headings or bullet points. Just write plain prose.
"""


def build_summarize_prompt(report: str) -> str:
    return _SUMMARIZE_BEFORE + report + _SUMMARIZE_AFTER
