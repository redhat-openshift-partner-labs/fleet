"""Checks that the dev image workflow builds on request only and pushes one dev tag."""

import yaml

from tests.validation._markdown import ROOT

WORKFLOWS = ROOT / ".github" / "workflows"
DEV_WORKFLOW = WORKFLOWS / "build-dev-image.yml"
RELEASE_WORKFLOW = WORKFLOWS / "build-image.yml"
STAGING_REPOSITORY = "redhat-openshift-partner-labs/staging-fleet"


def workflow(path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def job() -> dict:
    return workflow(DEV_WORKFLOW)["jobs"]["build-push"]


def step(path, action: str) -> dict:
    """The step of the job build-push that uses `action`."""
    steps = workflow(path)["jobs"]["build-push"]["steps"]
    return next(s for s in steps if s.get("uses", "").startswith(f"{action}@"))


def test_trigger_is_workflow_dispatch_only():
    # PyYAML reads the key `on` as the boolean True.
    assert workflow(DEV_WORKFLOW)[True] == {"workflow_dispatch": None}


def test_job_runs_in_the_staging_repository_only():
    assert job()["if"] == f"github.repository == '{STAGING_REPOSITORY}'"


def test_job_reads_the_repository_and_has_no_other_permission():
    assert job()["permissions"] == {"contents": "read"}


def test_pushed_tag_is_dev_and_seven_characters_of_the_commit():
    tag_step = next(s for s in job()["steps"] if s.get("id") == "tag")
    assert 'tag="dev-${GITHUB_SHA::7}"' in tag_step["run"]
    assert 'echo "tag=${tag}" >> "$GITHUB_OUTPUT"' in tag_step["run"]

    # One tag per line; the expression itself holds spaces.
    tags = step(DEV_WORKFLOW, "docker/build-push-action")["with"]["tags"].splitlines()
    assert tags == ["quay.io/rhopl/fleet-pipeline:${{ steps.tag.outputs.tag }}"]


def test_image_and_platform_are_those_of_the_release_workflow():
    build = step(DEV_WORKFLOW, "docker/build-push-action")["with"]
    release_image = step(RELEASE_WORKFLOW, "docker/metadata-action")["with"]["images"]
    release_build = step(RELEASE_WORKFLOW, "docker/build-push-action")["with"]

    assert build["tags"].split(":", 1)[0] == release_image
    assert build["platforms"] == release_build["platforms"]
    assert build["push"] is True


def test_image_carries_the_label_that_expires_the_tag():
    labels = step(DEV_WORKFLOW, "docker/build-push-action")["with"]["labels"]
    assert labels.startswith("quay.expires-after=")
