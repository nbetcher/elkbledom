"""Tests for the clean Home Assistant validation runner."""

import re

import pytest

from scripts import validate


def test_docker_command_uses_versioned_image_and_read_only_source() -> None:
    command = validate.docker_command("2026.12.3")

    assert command[:4] == ["docker", "run", "--rm", "--pull=always"]
    assert f"type=bind,source={validate.ROOT},target=/workspace,readonly" in command
    assert "ghcr.io/home-assistant/home-assistant:2026.12.3" in command
    assert command[-3:-1] == ["/bin/sh", "-c"]


def test_the_test_package_matches_the_home_assistant_version() -> None:
    command = validate.docker_command("2026.12.0", "never")
    assert "HOME_ASSISTANT_VERSION=2026.12.0" in command
    assert command[command.index("HOME_ASSISTANT_VERSION=2026.12.0") - 1] == "--env"
    assert '"pytest-homeassistant[bluetooth]==${HOME_ASSISTANT_VERSION}"' in command[-1]
    requirements = (validate.ROOT / "requirements_test.txt").read_text(encoding="utf-8")
    pinned = [line for line in requirements.splitlines() if line and not line.startswith("#")]
    assert all(re.fullmatch(r"[a-z-]+==[0-9.]+", line) for line in pinned)
    assert {line.split("==")[0] for line in pinned} >= {"mypy", "ruff"}


def test_the_checks_run_in_order_and_stop_at_the_first_failure() -> None:
    script = validate.docker_command("2026.12.3")[-1]
    steps = [
        "set -eu",
        "uv pip install --system --index-strategy unsafe-best-match",
        "ruff check --no-cache custom_components/elkbledomrite tests scripts",
        "ruff format --check --no-cache custom_components/elkbledomrite tests scripts",
        "mypy",
        "pytest -q -p no:cacheprovider",
        "coverage report",
    ]
    positions = [script.index(step) for step in steps]
    assert positions == sorted(positions)


@pytest.mark.parametrize("pull", ["", "sometimes"])
def test_docker_command_rejects_unknown_pull_policies(pull: str) -> None:
    with pytest.raises(ValueError, match="Invalid Docker pull policy"):
        validate.docker_command("2026.12.3", pull)


@pytest.mark.parametrize(
    "version",
    ["latest", "2026.12", "2026.12.3; echo unsafe", "ghcr.io/example/image:tag"],
)
def test_docker_command_rejects_unversioned_or_unsafe_image_tags(version: str) -> None:
    with pytest.raises(ValueError, match="Invalid Home Assistant version"):
        validate.docker_command(version)


def test_workflows_use_container_validation_without_bare_home_assistant_install() -> None:
    for workflow_name in ("hassfest.yaml", "release.yaml"):
        workflow = (validate.ROOT / ".github" / "workflows" / workflow_name).read_text(
            encoding="utf-8"
        )
        assert "scripts/validate.py --home-assistant" in " ".join(workflow.split())
        assert "pip install homeassistant" not in workflow


def test_release_keeps_identity_and_atomic_push_contract() -> None:
    workflow = (validate.ROOT / ".github" / "workflows" / "release.yaml").read_text(
        encoding="utf-8"
    )

    assert "GIT_AUTHOR_NAME: Nick Betcher" in workflow
    assert "GIT_AUTHOR_EMAIL: nick@nickbetcher.com" in workflow
    assert "GIT_COMMITTER_NAME: Nick Betcher" in workflow
    assert "GIT_COMMITTER_EMAIL: nick@nickbetcher.com" in workflow
    assert "github-actions[bot]" not in workflow
    atomic_push = (
        'git push --atomic origin HEAD:${{ github.ref_name }} "${{ steps.bump.outputs.version }}"'
    )
    assert atomic_push in workflow
