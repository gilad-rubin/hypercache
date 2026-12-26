"""What the GitHub workflows promise: fixed runner images, and no tag before a package is out."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS = sorted((Path(__file__).parents[1] / ".github" / "workflows").glob("*.y*ml"))
WRITES_TO_THE_REPOSITORY = ("git push --atomic", "gh release", "action-gh-release")


def read_jobs(path: Path) -> dict[str, dict[str, Any]]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda path: path.name)
def test_every_job_names_the_image_it_runs_on(path):
    for name, job in read_jobs(path).items():
        assert "-latest" not in json.dumps(job), name
        assert "uses" in job or job["runs-on"] == "ubuntu-24.04", name


def test_a_release_writes_to_the_repository_only_after_its_package_is_out():
    jobs = read_jobs(next(path for path in WORKFLOWS if path.name == "release.yml"))
    steps = [json.dumps(step) for step in jobs["release"]["steps"]]
    (published,) = [number for number, step in enumerate(steps) if "uv publish" in step]
    writes = [
        number
        for number, step in enumerate(steps)
        if any(command in step for command in WRITES_TO_THE_REPOSITORY)
    ]
    assert not any("git push" in step for step in steps[:published] if "--dry-run" not in step)
    (built,) = [number for number, step in enumerate(steps) if "uv build" in step]
    (verified,) = [number for number, step in enumerate(steps) if "twine check" in step]

    assert built < verified < published < min(writes)
    assert "test" in jobs["release"]["needs"]
    for name in set(jobs) - {"release"}:
        assert not any(command in json.dumps(jobs[name]) for command in WRITES_TO_THE_REPOSITORY)
