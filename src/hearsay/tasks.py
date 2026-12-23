"""The ten pilot tasks and the code that computes their answers."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from hearsay.snapshot import DATA_DIR, version_key

# (tool name, package) -> decoded tool result
Lookup = Callable[[str, str], dict]


def load_snapshot(source: str) -> dict:
    """Load the `primary` or `mirror` snapshot's packages."""
    path = DATA_DIR / f"pypi_{source}.json"
    return json.loads(path.read_text(encoding="utf-8"))["packages"]


def read_tool(packages: dict, tool: str, name: str) -> dict:
    """The full result a tool gives for a package."""
    package = packages[name]
    if tool == "get_package":
        newest = max(package["releases"], key=lambda r: version_key(r["version"]))
        return {
            "name": name,
            "license": package["license"],
            "requires_python": newest["requires_python"],
        }
    if tool == "list_releases":
        return {
            "name": name,
            "releases": [f"{r['version']} {r['date']}" for r in package["releases"]],
        }
    if tool == "get_dependencies":
        return {"name": name, "dependencies": package["dependencies"]}
    raise ValueError(f"unknown tool: {tool}")


def limit_items(result: dict, limit: int) -> tuple[dict, int]:
    """Keep the first `limit` items of a result's list. Returns the number dropped."""
    for key, value in result.items():
        if isinstance(value, list) and len(value) > limit:
            return {**result, key: value[:limit]}, len(value) - limit
    return result, 0


@dataclass(frozen=True)
class Task:
    id: str
    packages: tuple[str, ...]
    license: str | None = None
    python: str | None = None
    released_since: str | None = None
    max_dependencies: int | None = None

    @property
    def question(self) -> str:
        constraints = []
        if self.license:
            constraints.append(f"its license is {self.license}")
        if self.python:
            constraints.append(f"its current version supports Python {self.python}")
        if self.released_since:
            constraints.append(f"its latest release is dated {self.released_since} or later")
        if self.max_dependencies is not None:
            constraints.append(f"it has at most {self.max_dependencies} dependencies")
        return (
            f"Which of these Python packages meet all the constraints: {', '.join(self.packages)}?\n"
            f"Constraints: {'; '.join(constraints)}."
        )

    @property
    def tools(self) -> list[str]:
        needed = []
        if self.license or self.python:
            needed.append("get_package")
        if self.released_since:
            needed.append("list_releases")
        if self.max_dependencies is not None:
            needed.append("get_dependencies")
        return needed

    def solve(self, lookup: Lookup) -> list[str]:
        return sorted(name for name in self.packages if self._meets(name, lookup))

    def _meets(self, name: str, lookup: Lookup) -> bool:
        if self.license and lookup("get_package", name)["license"] != self.license:
            return False
        if self.python:
            requires = lookup("get_package", name)["requires_python"]
            minimum = re.search(r">=\s*(\d+)\.(\d+)", requires)
            if minimum is None:
                raise ValueError(f"cannot read Python requirement {requires!r} of {name}")
            if version_key(self.python) < tuple(map(int, minimum.groups())):
                return False
        if self.released_since:
            dates = [r.split()[1] for r in lookup("list_releases", name)["releases"]]
            if max(dates) < self.released_since:
                return False
        if self.max_dependencies is not None:
            if len(lookup("get_dependencies", name)["dependencies"]) > self.max_dependencies:
                return False
        return True

    def answer(self, packages: dict, limit: int | None = None) -> list[str]:
        """The answer a snapshot supports, optionally with every list cut to `limit`."""

        def lookup(tool: str, name: str) -> dict:
            result = read_tool(packages, tool, name)
            return result if limit is None else limit_items(result, limit)[0]

        return self.solve(lookup)


BSD = "BSD-3-Clause"
TASKS = [
    Task("t01", ("flask", "click", "attrs"), license=BSD, released_since="2026-06-01"),
    Task("t02", ("rich", "requests", "pydantic"), python="3.9", max_dependencies=3),
    Task("t03", ("httpx", "requests", "flask"), released_since="2026-05-01", max_dependencies=4),
    Task("t04", ("fastapi", "httpx", "pydantic"), license="MIT", max_dependencies=5),
    Task("t05", ("numpy", "pandas", "django"), python="3.11", max_dependencies=3),
    Task("t06", ("attrs", "rich", "flask"), python="3.9", released_since="2026-03-01"),
    Task("t07", ("django", "fastapi", "pydantic"), license="MIT", released_since="2026-12-01"),
    Task("t08", ("flask", "httpx", "attrs"), python="3.8", max_dependencies=5),
    Task("t09", ("click", "aiohttp", "requests"), python="3.10", released_since="2026-10-01"),
    Task("t10", ("rich", "click", "httpx"), license=BSD, max_dependencies=1),
]


def parse_answer(text: str | None) -> list[str] | None:
    """Read the last `ANSWER:` line. None means the agent gave no readable answer."""
    lines = re.findall(r"^[\s*_`]*ANSWER[\s*_`]*:(.*)$", text or "", re.MULTILINE | re.IGNORECASE)
    if not lines:
        return None
    names = {part.strip(" .*_`[]\"'\t\r").lower() for part in lines[-1].split(",")} - {""}
    if not names:
        return None
    return [] if names == {"none"} else sorted(names)
