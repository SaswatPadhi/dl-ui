"""The compose files: with example.env as their .env, they're what the README shows."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
README, OURS, BROWSER = (ROOT / f for f in ("README.md", "compose.yaml", "compose.browser.yaml"))

pytestmark = pytest.mark.skipif(
    not (README.exists() and shutil.which("docker")),
    reason="needs Docker Compose and the README, which the image is without",
)


def read(folder: Path, *files: Path) -> dict:
    """What Docker Compose makes of them, in a folder."""
    command = ["docker", "compose", "--project-directory", folder]
    command += ["--env-file", ROOT / "example.env"]
    command += [part for file in files for part in ("-f", file)]
    done = subprocess.run(
        [*command, "config", "--format", "json"],
        capture_output=True,
        text=True,
        env={k: v for k, v in os.environ.items() if k in ("PATH", "HOME")},  # (it's before .env)
    )
    assert (done.returncode, done.stderr) == (0, "")
    return json.loads(done.stdout)


def test_compose_yaml_is_the_quick_start(tmp_path: Path):
    """And it hands on each of the README's settings, as .env has it."""
    text, shown = README.read_text(), tmp_path / "shown.yaml"
    shown.write_text(re.search(r"```yaml\n(.*?)```", text, re.S)[1])
    ours = read(tmp_path, OURS)
    settings = ours["services"]["dl-ui"]["environment"]
    rows = re.findall(r"^\| (`[A-Z_]+`[^|]*)\|", text, re.M)
    assert set(settings) == {name for row in rows for name in re.findall(r"`(\w+)`", row)}
    ours["services"]["dl-ui"]["environment"] = {k: v for k, v in settings.items() if v is not None}
    assert ours == read(tmp_path, shown)


def test_the_browser_is_added_as_the_readme_has_it(tmp_path: Path):
    assert f"```yaml\n{BROWSER.read_text()}```" in README.read_text()
    assert {"dl-ui", "browser"} == set(read(tmp_path, OURS, BROWSER)["services"])
