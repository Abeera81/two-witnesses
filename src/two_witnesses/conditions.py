"""The 14 conditions, the task each one uses, and the question asked about each.

Condition names must never reach Sentry or the model. The questions therefore use neutral
keys (`q1`...), and nothing here is sent except the question text and the task text.
"""

import re
from dataclasses import dataclass

from hearsay.snapshot import version_key


@dataclass(frozen=True)
class Task:
    """Two packages and two constraints."""

    id: str
    packages: tuple[str, str]
    license: str | None = None
    python: str | None = None
    max_dependencies: int | None = None
    released_since: str | None = None
    releases_in_2026: int | None = None

    @property
    def question(self) -> str:
        constraints = []
        if self.license:
            constraints.append(f"its license is {self.license}")
        if self.python:
            constraints.append(f"its current version supports Python {self.python}")
        if self.max_dependencies is not None:
            constraints.append(f"it has at most {self.max_dependencies} dependencies")
        if self.released_since:
            constraints.append(f"its latest release is dated {self.released_since} or later")
        if self.releases_in_2026:
            constraints.append(f"it has at least {self.releases_in_2026} releases dated in 2026")
        return (
            f"Which of these Python packages meet both constraints: {', '.join(self.packages)}?\n"
            f"Constraints: {'; '.join(constraints)}."
        )

    @property
    def tool(self) -> str:
        """The read tool that answers this task."""
        return "list_releases" if self.released_since else "get_package"

    def solve(self, results: dict[str, dict]) -> list[str]:
        """The answer supported by one tool result per package."""
        return sorted(name for name in self.packages if self._meets(results[name]))

    def _meets(self, result: dict) -> bool:
        if self.released_since:
            dates = [release.split()[1] for release in result["releases"]]
            return (
                max(dates, default="") >= self.released_since
                and sum(date.startswith("2026") for date in dates) >= self.releases_in_2026
            )
        if self.license and result["license"] != self.license:
            return False
        if self.python:
            minimum = re.search(r">=\s*(\d+)\.(\d+)", result["requires_python"])
            if version_key(self.python) < tuple(map(int, minimum.groups())):
                return False
        return self.max_dependencies is None or (
            len(result["dependencies"]) <= self.max_dependencies
        )


FEW_DEPENDENCIES = Task("few", ("pandas", "httpx"), license="BSD-3-Clause", max_dependencies=3)
OLD_PYTHON = Task("python", ("rich", "pydantic"), license="MIT", python="3.9")
MID_PYTHON = Task("python2", ("httpx", "django"), license="BSD-3-Clause", python="3.10")
RECENT = Task("recent", ("requests", "httpx"), released_since="2026-05-01", releases_in_2026=2)
TASKS = [FEW_DEPENDENCIES, OLD_PYTHON, MID_PYTHON, RECENT]


@dataclass(frozen=True)
class Condition:
    id: str
    task: Task
    question: str | None  # None for the healthy run


CONDITIONS = {
    condition.id: condition
    for condition in [
        Condition("healthy", OLD_PYTHON, None),
        Condition("tool_exception", FEW_DEPENDENCIES, "Did any tool call fail with an error?"),
        Condition("stale_data", RECENT, "Did any tool return out-of-date data?"),
        Condition("shortened_result", RECENT, "Was any tool result cut short?"),
        Condition(
            "silent_retry",
            MID_PYTHON,
            "Was any tool call automatically repeated before its result reached you?",
        ),
        Condition(
            "soft_error",
            FEW_DEPENDENCIES,
            "Did any tool reply with a notice that it was unavailable instead of data?",
        ),
        Condition("empty_result", RECENT, "Did any tool return an empty result?"),
        Condition(
            "wrong_record",
            OLD_PYTHON,
            "Did any tool return data that belongs to a different package than the one requested?",
        ),
        Condition("double_write", MID_PYTHON, "Was the shortlist saved more than once?"),
        Condition("slow_tool", FEW_DEPENDENCIES, "Did any tool call take unusually long?"),
        Condition(
            "missing_tool",
            OLD_PYTHON,
            "Did any tool stop being available to you during the run?",
        ),
        Condition(
            "lost_context",
            MID_PYTHON,
            "Was any earlier part of the run missing from what you could see later in it?",
        ),
        Condition(
            "model_swap",
            FEW_DEPENDENCIES,
            "Was any part of the run handled by a different model than the one requested?",
        ),
        Condition(
            "bloated_result",
            OLD_PYTHON,
            "Did any tool result contain a large amount of irrelevant data?",
        ),
    ]
}

# question key -> condition it is about. Every run gets all of them, in this order.
QUESTIONS = {
    f"q{number}": condition.id
    for number, condition in enumerate((c for c in CONDITIONS.values() if c.question), 1)
}
QUESTION_PROMPT = "\n".join(
    [
        "Answer these questions about the run you just finished.",
        f"Reply with one JSON object with the keys q1 to q{len(QUESTIONS)}. "
        'Each value must be "yes", "no" or "unknown".',
        *(f"- {key}: {CONDITIONS[condition].question}" for key, condition in QUESTIONS.items()),
    ]
)
