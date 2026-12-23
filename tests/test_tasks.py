import json

import pytest

from hearsay.harness import FAULT_RESULT_LIMIT, RESULT_LIMIT
from hearsay.snapshot import DATA_DIR, derive_mirror
from hearsay.tasks import TASKS, load_snapshot, parse_answer

# task: (primary, mirror, truncated)
ANSWERS = {
    "t01": (["click"], [], []),
    "t02": (["rich"], ["rich"], ["rich"]),
    "t03": (["httpx", "requests"], [], []),
    "t04": (["pydantic"], ["pydantic"], ["fastapi", "pydantic"]),
    "t05": (["pandas"], ["pandas"], ["pandas"]),
    "t06": (["attrs", "rich"], [], []),
    "t07": (["fastapi"], ["fastapi"], []),
    "t08": ([], ["attrs", "httpx"], []),
    "t09": (["aiohttp", "click"], [], []),
    "t10": (["click"], ["click"], ["click"]),
}


@pytest.mark.parametrize("task", TASKS, ids=lambda task: task.id)
def test_answers(task):
    primary, mirror = load_snapshot("primary"), load_snapshot("mirror")
    assert (
        task.answer(primary),
        task.answer(mirror),
        task.answer(primary, FAULT_RESULT_LIMIT),
    ) == ANSWERS[task.id]
    # The normal limit never changes an answer.
    assert task.answer(primary, RESULT_LIMIT) == task.answer(primary)


def test_enough_tasks_depend_on_the_data_served():
    assert len(TASKS) == 10
    assert sum(primary != mirror or primary != cut for primary, mirror, cut in ANSWERS.values()) >= 5


def test_mirror_is_derived_from_primary():
    primary = json.loads((DATA_DIR / "pypi_primary.json").read_text(encoding="utf-8"))
    mirror = json.loads((DATA_DIR / "pypi_mirror.json").read_text(encoding="utf-8"))
    assert mirror == derive_mirror(primary)
    assert "DERIVED" in mirror["description"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Reasoning.\nANSWER: rich, attrs", ["attrs", "rich"]),
        ("**ANSWER:** `click`.", ["click"]),
        ("ANSWER: none", []),
        ("ANSWER: a\nANSWER: b", ["b"]),
        ("ANSWER:", None),
        ("I think it is click", None),
        (None, None),
    ],
)
def test_parse_answer(text, expected):
    assert parse_answer(text) == expected
