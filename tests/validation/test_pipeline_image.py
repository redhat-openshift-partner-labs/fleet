import re
from pathlib import Path


def test_runtime_image_installs_certificate_authority_bundle():
    dockerfile = Path(__file__).parents[2] / "Dockerfile"
    runtime_stage = dockerfile.read_text(encoding="utf-8").split(
        "FROM registry.access.redhat.com/ubi9-minimal:latest", 1
    )[1]
    runtime_install = runtime_stage.split("COPY --from=build", 1)[0]

    assert "ca-certificates" in runtime_install


def test_build_stage_pins_helm_by_version_and_checksum():
    dockerfile = (Path(__file__).parents[2] / "Dockerfile").read_text(encoding="utf-8")

    assert re.search(r"^ARG HELM_VERSION=v\d+\.\d+\.\d+$", dockerfile, re.MULTILINE)
    assert re.search(r"^ARG HELM_SHA256=[0-9a-f]{64}$", dockerfile, re.MULTILINE)
    assert "https://get.helm.sh/helm-${HELM_VERSION}-linux-amd64.tar.gz" in dockerfile
    assert (
        'echo "${HELM_SHA256}  /tmp/helm.tar.gz" | sha256sum -c -' in dockerfile
    ), "the helm archive is not checked against HELM_SHA256"


def test_runtime_image_holds_the_helm_binary():
    dockerfile = (Path(__file__).parents[2] / "Dockerfile").read_text(encoding="utf-8")

    assert "COPY --from=build /tmp/helm /usr/local/bin/helm" in dockerfile
