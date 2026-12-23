"""Download PyPI metadata once, reduce it, and derive the older mirror snapshot.

Run with: uv run python -m hearsay.snapshot
Agent runs only read the committed files; they never call PyPI.
"""

import json
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
PACKAGES = [
    "aiohttp",
    "attrs",
    "click",
    "django",
    "fastapi",
    "flask",
    "httpx",
    "numpy",
    "pandas",
    "pydantic",
    "requests",
    "rich",
]
KEEP_RELEASES = 14
MIRROR_DROPS = 4

CLASSIFIER_LICENSES = {
    "License :: OSI Approved :: MIT License": "MIT",
    "License :: OSI Approved :: Apache Software License": "Apache-2.0",
    "License :: OSI Approved :: BSD License": "BSD-3-Clause",
}


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _license(info: dict) -> str:
    if info.get("license_expression"):
        return info["license_expression"]
    for classifier in info.get("classifiers") or []:
        if classifier in CLASSIFIER_LICENSES:
            return CLASSIFIER_LICENSES[classifier]
    return (info.get("license") or "unknown").splitlines()[0][:40]


def reduce_package(raw: dict) -> dict:
    """Keep the license, runtime dependencies and most recent final releases."""
    releases = []
    for version, files in raw["releases"].items():
        if not re.fullmatch(r"\d+(\.\d+)*", version) or not files:
            continue
        if all(f.get("yanked") for f in files):
            continue
        releases.append(
            {
                "version": version,
                "date": min(f["upload_time_iso_8601"] for f in files)[:10],
                "requires_python": files[0].get("requires_python") or "unspecified",
            }
        )
    releases.sort(key=lambda r: (r["date"], version_key(r["version"])))
    dependencies = sorted(
        {
            re.match(r"[A-Za-z0-9._-]+", requirement).group(0).lower()
            for requirement in raw["info"].get("requires_dist") or []
            if not re.search(r"\bextra\s*==", requirement)
        }
    )
    return {
        "license": _license(raw["info"]),
        "dependencies": dependencies,
        "releases": releases[-KEEP_RELEASES:],
    }


def derive_mirror(primary: dict) -> dict:
    return {
        "description": (
            f"DERIVED, not downloaded: the primary snapshot with the {MIRROR_DROPS} most "
            "recent releases of every package removed, to stand in for a stale mirror. "
            "License and dependencies are unchanged from the primary snapshot."
        ),
        "derived_from": "pypi_primary.json",
        "downloaded": primary["downloaded"],
        "packages": {
            name: {**package, "releases": package["releases"][:-MIRROR_DROPS]}
            for name, package in primary["packages"].items()
        },
    }


def _fetch(name: str) -> dict:
    with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/json", timeout=30) as response:
        return json.load(response)


def _write(path: Path, content: dict) -> None:
    path.write_text(json.dumps(content, indent=1) + "\n", encoding="utf-8", newline="\n")


def main() -> None:
    with ThreadPoolExecutor(max_workers=4) as pool:
        raw = list(pool.map(_fetch, PACKAGES))
    primary = {
        "description": (
            f"Reduced from https://pypi.org/pypi/<name>/json: license, runtime dependencies "
            f"(extras excluded) and the {KEEP_RELEASES} most recent final, non-yanked releases."
        ),
        "downloaded": datetime.now(timezone.utc).date().isoformat(),
        "packages": {name: reduce_package(data) for name, data in zip(PACKAGES, raw)},
    }
    DATA_DIR.mkdir(exist_ok=True)
    _write(DATA_DIR / "pypi_primary.json", primary)
    _write(DATA_DIR / "pypi_mirror.json", derive_mirror(primary))
    print(f"Wrote {len(PACKAGES)} packages to {DATA_DIR}")


if __name__ == "__main__":
    main()
