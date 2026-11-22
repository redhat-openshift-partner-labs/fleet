# Developer Guide

This guide describes how to change the repository: setup, checks, a new Tekton task, the pipeline image, the documents and the diagrams.

## Prerequisites

- Python 3.11 or later. `mise.toml` selects 3.13; CI and the pipeline image use 3.11.
- [Poetry](https://python-poetry.org/) for dependency management
- [tox](https://tox.wiki/) for running checks
- `oc` / `kubectl` and `kustomize` on `$PATH`
- Node.js (for `npx tekton-lint`)
- [pre-commit](https://pre-commit.com/)

## Setup

```bash
git clone <repo-url> && cd fleet
poetry install
pre-commit install --hook-type pre-push
```

## Development Cycle

Every change follows **Plan -> Test -> Code -> Commit**. See `CLAUDE.md` for
the full policy. In short: write a failing test first, then the implementation,
then commit.

## Running Checks

`tox` is the entry point of every check. Run it before every commit:

```bash
tox
```

Run one environment:

```bash
tox -e test
```

### Environments

| Environment | Checks | In the default run |
|---|---|---|
| `test` | `pytest`: the unit tests in `tests/unit/` and the validation tests in `tests/validation/`, with 100% line coverage of `fleet/` | Yes |
| `yamllint` | All YAML files; lines up to 180 characters | Yes |
| `black` | Python formatting of `fleet/` and `tests/` | Yes |
| `mypy` | Python types of `fleet/` | Yes |
| `pylint` | Python lint of `fleet/`; any message fails the environment | Yes |
| `bandit` | Python security scan of `fleet/` | Yes |
| `tekton-lint` | Task, Pipeline and Trigger YAML with `npx tekton-lint` | No; run `tox -e tekton-lint` |
| `validate-kustomize` | `kustomize build` of every overlay under `workloads/` | No; run `tox -e validate-kustomize` |

The `Makefile` targets `lint`, `lint-yaml`, `lint-tekton` and `validate` call `tox`.

### CI

`.github/workflows/ci.yml` runs on a push to a branch other than `main` and on a
pull request to `main`.

| Job | Runs |
|---|---|
| Secret Detection | `gitleaks detect --source . --verbose` |
| Core Checks | `poetry run tox` |
| Extended Validation | `poetry run tox -e tekton-lint` |

No job runs `tox -e validate-kustomize`. Run it locally after a change under
`workloads/`.

## Adding a New Tekton Task

Every Tekton task is a Python CLI tool with a thin bash wrapper. Follow these
steps:

### 1. Write the test (`tests/unit/test_<name>.py`)

Mock `subprocess.run` to isolate from real binaries. Cover success, failure,
and edge cases:

```python
from unittest import mock
import subprocess
import pytest
from fleet.tasks.<name> import main


def _ok(**kw):
    return subprocess.CompletedProcess([], 0, stdout="", stderr="", **kw)

def _fail(**kw):
    return subprocess.CompletedProcess([], 1, stdout="", stderr="err", **kw)


@mock.patch("fleet.tasks.<name>.subprocess.run")
def test_success(mock_run):
    mock_run.return_value = _ok()
    with mock.patch("sys.argv", ["prog", "--cluster-name", "c1"]):
        main()
    mock_run.assert_called_once()


@mock.patch("fleet.tasks.<name>.subprocess.run")
def test_failure(mock_run):
    mock_run.return_value = _fail()
    with mock.patch("sys.argv", ["prog", "--cluster-name", "c1"]):
        with pytest.raises(SystemExit, match="1"):
            main()
```

### 2. Write the CLI tool (`fleet/tasks/<name>.py`)

Follow the standard pattern — argparse, `_log`, subprocess, `sys.exit(1)` on
failure:

```python
"""One-line description of what this task does."""

import argparse
import subprocess
import sys

from fleet.tasks._log import configure, error, info


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cluster-name", required=True)
    args = parser.parse_args()

    configure("task-name")

    info("=== Task description ===")
    info(f"  cluster-name={args.cluster_name}")

    result = subprocess.run(
        ["oc", "do-something", args.cluster_name],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        error(f"Failed: {result.stderr}")
        sys.exit(1)

    info("Done")
```

Key conventions:

- Module docstring (required by pylint).
- `configure("task-name")` once at the top of `main()`.
- `info()`, `warn()` and `error()` for log lines. All three write to stderr.
- `print()` only for a value that the Task reads from stdout into a Tekton
  result, as `read-cluster-tier` does.
- `subprocess.run()` with `capture_output=True, text=True`. For a command that
  can fail transiently, `run_with_retry()` of `fleet/_retry.py`: three
  attempts, five seconds apart.
- `sys.exit(1)` on fatal errors; `return` (exit 0) on success.
- Use `encoding="utf-8"` when calling `open()`.

### 3. Register the entry point (`pyproject.toml`)

Add a line under `[tool.poetry.scripts]`:

```toml
fleet-<name> = "fleet.tasks.<name>:main"
```

Then reinstall: `poetry install`.

### 4. Create the Tekton task YAML (`tekton/tasks/<name>.yaml`)

Thin bash stub that calls the CLI. The task should only pass params through:

```yaml
apiVersion: tekton.dev/v1
kind: Task
metadata:
  name: <name>
spec:
  params:
    - name: cluster-name
      type: string
    - name: pipeline-image
      type: string
  steps:
    - name: <step>
      image: $(params.pipeline-image)
      imagePullPolicy: IfNotPresent
      script: |
        #!/usr/bin/env bash
        set -euo pipefail
        fleet-<name> --cluster-name "$(params.cluster-name)"
```

Most task steps use `imagePullPolicy: IfNotPresent`. Some use `Always`.

For optional params, use the `EXTRA_ARGS` bash array pattern:

```yaml
script: |
  #!/usr/bin/env bash
  set -euo pipefail
  EXTRA_ARGS=()
  if [[ -n "$(params.optional-thing)" ]]; then
    EXTRA_ARGS+=(--optional-thing "$(params.optional-thing)")
  fi
  fleet-<name> --cluster-name "$(params.cluster-name)" "${EXTRA_ARGS[@]}"
```

### 5. List the task in the overlay (`tekton/tasks/kustomization.yaml`)

Add `<name>.yaml` to `resources`. `oc apply -k tekton/` installs only the
tasks that the overlay lists. `tests/validation/test_task_params.py` fails for
a task file that is not listed.

### 6. Verify

```bash
tox                    # all checks pass
tox -e tekton-lint     # Tekton YAML valid
```

`tests/validation/test_task_params.py` also fails when the Task declares a
parameter that none of its fields reads.

## vCluster Test

The pipeline `test-vcluster` runs `post-provision` against a temporary
vCluster on the hub, without cloud resources. [vcluster.md](vcluster.md)
describes what the test covers, the pipeline, the hub resources it creates and
the four CLI tools.

## Container Image

The pipeline image is a multi-stage build (`Dockerfile`):

- Build stage: UBI 9 with Python 3.11. It installs the `fleet` package with
  `pip` and downloads `oc`, `kubectl`, `kustomize`, `vcluster`,
  `privatebin` and `helm`. `privatebin` and `helm` are pinned by version and
  SHA-256 in `ARG` lines; a new version needs both values.
- Runtime stage: UBI 9 minimal with those six tools, `qemu-img`, the packages
  `openssh-clients`, `openssl-libs`, `ca-certificates`, `jq`, `httpd-tools`
  and `tzdata`, and every `fleet-*` entry point.

All Tekton tasks share this single image, referenced via the `pipeline-image`
param.

To rebuild locally:

```bash
podman build -t fleet-pipeline:dev .
```

A tag that starts with `v` runs `.github/workflows/build-image.yml`. In the
repository `redhat-openshift-partner-labs/fleet`, the workflow builds the
image for `linux/amd64`, pushes it to `quay.io/rhopl/fleet-pipeline` with the
version and `latest` as tags, and creates the GitHub release.
[Release](#release) lists the steps.

### Dev image

`.github/workflows/build-dev-image.yml` builds the image of one commit for
`linux/amd64` and pushes it to `quay.io/rhopl/fleet-pipeline` with the tag
`dev-<sha7>`: `dev-` and the first seven characters of the commit. A run on a
hub can then use a commit that has no release.

| Property | Value |
|---|---|
| Trigger | `workflow_dispatch` only; a push starts no build |
| Repository | The job runs in `redhat-openshift-partner-labs/staging-fleet` only |
| Commit | The head of the ref given with `--ref`; the commit must be pushed |
| Tag lifetime | Quay deletes the tag 14 days after the push |
| Secrets | `QUAY_USERNAME` and `QUAY_PASSWORD` of a robot account that can write to the image repository |

GitHub starts a `workflow_dispatch` workflow only when its file is on the
default branch of the repository.

1. Push the branch and start the build:

   ```bash
   gh workflow run build-dev-image.yml --ref "$(git branch --show-current)"
   ```

2. Wait for the run. Its summary holds the image reference.

   ```bash
   gh run watch "$(gh run list --workflow build-dev-image.yml --limit 1 --json databaseId --jq '.[0].databaseId')" --exit-status
   ```

3. Add the parameter to the `tkn pipeline start` command of the run:

   ```bash
   -p pipeline-image=quay.io/rhopl/fleet-pipeline:dev-$(git rev-parse HEAD | cut -c1-7)
   ```

`load-config` returns a `pipeline-image` parameter that differs from the
default in place of the ConfigMap value, so every task of that run uses the
image. `test-vcluster` passes the image to the `post-provision` run it creates.
The runs that `trigger-provision` and `trigger-post-provision` create do not
receive the parameter; they use the key `pipeline-image` of the ConfigMap
`fleet-pipeline-config`.

The image holds the `fleet` package and the tools of the `Dockerfile`. A run
reads two other parts of a commit from elsewhere:

| Part of the commit | Where a run reads it | Command or key |
|---|---|---|
| Task, Pipeline and Trigger YAML | The objects on the hub | `oc apply -n openshift-pipelines -k tekton/tasks`, and the same for `tekton/pipelines` and `tekton/triggers` |
| Overlays under `workloads/` | The clone that `post-provision` makes | Keys `git-repo-url` and `git-revision` of the ConfigMap `fleet-pipeline-config` |

`oc apply -k tekton/` also writes the defaults of the ConfigMap and the
placeholder of the pull secret; see
[hub-setup.md](hub-setup.md#3-install-the-pipelines).

### Maintenance: CentOS signing key

The runtime stage installs `qemu-img` from CentOS Stream 9 AppStream with
`gpgcheck=1`. The `Dockerfile` downloads the CentOS Official signing key file from
`CENTOS_KEY_URL`, compares the file's SHA-256 with `CENTOS_KEY_SHA256`, and imports
the key. `CENTOS_KEY_SHA256` pins the bytes of the key file; the fingerprint
identifies the key.

| Item | State on 2026-11-13 |
|------|---------------------|
| Key fingerprint | `99DB 70FA E1D7 CE22 7FB6 4882 05B5 55B3 8483 C65D` |
| Key creation date | 2019-05-03 |
| Key expiry date | none |
| Key file | `https://www.centos.org/keys/RPM-GPG-KEY-CentOS-Official-SHA256` |

The key has no expiry date, so no date announces a rotation. The image is built by
`.github/workflows/build-image.yml` on a `v*` tag push, by
`.github/workflows/build-dev-image.yml` on request, and by a local
`podman build`; `ci.yml` does not build it. A change of the key or of the key file
appears as a failed image build at the next tag push or dev image build.
Published images are unaffected.

| Build output | Cause |
|--------------|-------|
| `/etc/pki/rpm-gpg/RPM-GPG-KEY-centosofficial: FAILED` and `sha256sum: WARNING: 1 computed checksum did NOT match` | The file at `CENTOS_KEY_URL` changed: a new key, an added key, or the same key in a re-exported file. |
| `curl: (22) The requested URL returned error: 404` | The key file moved. The current URL is listed at <https://www.centos.org/keys/>. |
| `microdnf install -y qemu-img` fails on the package signature | CentOS signs the package with a key that the pinned file does not contain. |

Update the pin:

1. Download the key file. When the file moved, set `CENTOS_KEY_URL` in the
   `Dockerfile` to the new URL first.

   ```bash
   curl -fsSL https://www.centos.org/keys/RPM-GPG-KEY-CentOS-Official-SHA256 -o /tmp/centos-key.asc
   ```

2. List the fingerprints of the keys in the file.

   ```bash
   gpg --show-keys --with-fingerprint /tmp/centos-key.asc
   ```

3. Compare every fingerprint with two sources: the list at
   <https://www.centos.org/keys/> and the file `RPM-GPG-KEY-centosofficial` in
   branch `c9s` of
   <https://gitlab.com/redhat/centos-stream/rpms/centos-stream-release>. The
   GitLab file holds the same key in different bytes, so its SHA-256 differs
   from `CENTOS_KEY_SHA256`; compare fingerprints only. Stop when a fingerprint
   is absent from either source.

4. Compute the SHA-256 of the key file and set `CENTOS_KEY_SHA256` in the
   `Dockerfile` to it. `Containerfile` is a symlink to `Dockerfile`.

   ```bash
   sha256sum /tmp/centos-key.asc
   ```

5. Build the image for the platform of `build-image.yml` and run `qemu-img`.

   ```bash
   podman build --platform linux/amd64 -t fleet-pipeline:dev-amd64 .
   podman run --rm fleet-pipeline:dev-amd64 qemu-img --version
   ```

6. Update the table in this section. `.gitleaks.toml` allowlists the line
   pattern `CENTOS_KEY_SHA256=<64 hex digits>` and needs no change.

7. Commit the change with the type `chore(image)` and push a `v*` tag after the
   merge; `build-image.yml` publishes the image.

### Maintenance: CentOS Stream 9 end of life

| Item | State on 2026-11-13 |
|------|---------------------|
| CentOS Stream 9 end of life | 2027-05-31, listed at <https://www.centos.org/download/> |
| Repository in the `Dockerfile` | `https://mirror.stream.centos.org/9-stream/AppStream/$basearch/os/` |
| Precedent | CentOS Stream 8 ended on 2024-05-31. `https://mirror.stream.centos.org/8-stream/` returns 404; the content is at `https://vault.centos.org/8-stream/`. |
| Replacement | `qemu-img` from RHEL 9 AppStream, installed with a Red Hat subscription at build time |

CentOS publishes no `qemu-img` update for Stream 9 after 2027-05-31. When CentOS
removes `9-stream` from the mirror, `microdnf install -y qemu-img` fails at the
next image build. Published images are unaffected. Complete the switch to RHEL
before 2027-05-31.

The image uses CentOS Stream today because the RHEL 9 AppStream repository
requires a subscription during the build, and the GitHub runner of
`build-image.yml` and a local `podman build` have none. The UBI 9 repositories
require no subscription and do not contain `qemu-img`.

Requirements of the switch:

- An activation key and the organization ID of a Red Hat account whose terms
  permit use in GitHub Actions.
- Two GitHub Actions secrets that hold them, for example `RHSM_ORG` and
  `RHSM_ACTIVATION_KEY`.
- A private image repository. The UBI terms cover redistribution of UBI content;
  a RHEL package in the image is outside them. The pull secret of the image is
  described in [image-pull-secret-setup.md](image-pull-secret-setup.md).
- The same two values in local files for every local build.

Switch the image to RHEL:

1. Create the activation key in the Red Hat Hybrid Cloud Console and store the
   organization ID and the key as the two repository secrets.

2. Add a stage to the `Dockerfile` that registers, downloads the package and
   unregisters in one `RUN`. `ubi9` contains `subscription-manager`;
   `ubi9-minimal` does not. A build secret is mounted at `/run/secrets/<id>`
   during the `RUN` and is stored in no image layer.

   ```dockerfile
   FROM registry.access.redhat.com/ubi9:latest AS qemu
   RUN --mount=type=secret,id=rhsm_org --mount=type=secret,id=rhsm_activationkey \
       subscription-manager register \
         --org "$(cat /run/secrets/rhsm_org)" \
         --activationkey "$(cat /run/secrets/rhsm_activationkey)" && \
       { dnf install -y --downloadonly --downloaddir=/rpms qemu-img; rc=$?; \
         subscription-manager unregister; exit "$rc"; }
   ```

3. In the final stage, replace the CentOS block (`CENTOS_KEY_URL`,
   `CENTOS_KEY_SHA256` and the `RUN` that writes
   `centos-stream-appstream.repo`) with a copy of the package and its install.
   `libaio`, `liburing` and `numactl-libs` are the dependencies of the CentOS
   package that UBI provides; `rpm -qpR` on the downloaded file lists the
   dependencies of the RHEL package. `rpm -K` checks the package signature
   against the Red Hat keys in the RPM database of `ubi9-minimal` and exits 1
   for a package signed with another key.

   ```dockerfile
   COPY --from=qemu /rpms/qemu-img-*.rpm /tmp/
   RUN microdnf install -y libaio liburing numactl-libs && \
       rpm -K /tmp/qemu-img-*.rpm && rpm -i /tmp/qemu-img-*.rpm && \
       rm -f /tmp/qemu-img-*.rpm && microdnf clean all
   ```

4. Pass the secrets to the build step of `.github/workflows/build-image.yml`
   (`docker/build-push-action`):

   ```yaml
   secrets: |
     rhsm_org=${{ secrets.RHSM_ORG }}
     rhsm_activationkey=${{ secrets.RHSM_ACTIVATION_KEY }}
   ```

5. Build the image for the platform of `build-image.yml` and run `qemu-img`.
   `org.txt` holds the organization ID and `key.txt` the activation key; keep
   both files outside the repository checkout or delete them after the build.

   ```bash
   podman build --platform linux/amd64 --secret id=rhsm_org,src=org.txt --secret id=rhsm_activationkey,src=key.txt -t fleet-pipeline:dev-amd64 .
   podman run --rm fleet-pipeline:dev-amd64 qemu-img --version
   ```

6. Remove what the CentOS source needed: the section "Maintenance: CentOS
   signing key" and this section, the `CENTOS_KEY_SHA256` pattern in
   `.gitleaks.toml`, and the CentOS statements in `CLAUDE.md` and
   [coco-tier.md](coco-tier.md).

7. Commit the change with the type `chore(image)` and push a `v*` tag after the
   merge.

Checked on 2026-11-13 on a host without a subscription:

- The stage of step 2, built with placeholder secrets, mounts both secrets and
  stops at `subscription-manager register` with HTTP 401 for the unknown
  organization ID.
- `ubi9` contains `subscription-manager` 1.29.55 and `dnf install --downloadonly`.
- The UBI repositories contain `libaio`, `liburing` and `numactl-libs` and no
  `qemu-img`.
- In `ubi9-minimal`, `rpm -i` installs the CentOS `qemu-img` package after the
  `microdnf install` of step 3, and `rpm -K` exits 1 for that package.

Not run: a registration with a valid key, the package download from RHEL 9
AppStream, and `rpm -K` and `rpm -i` on the RHEL package.

Each build registers one system in the Red Hat account and unregisters it. A
build that is cancelled between the two commands leaves the system registered.

When the switch is not complete on 2027-05-31, a `baseurl` at
`https://vault.centos.org/9-stream/AppStream/$basearch/os/` is the fallback
that the Stream 8 precedent indicates. That path does not exist on 2026-11-13,
and an archived repository receives no updates.

## Documents

Every document under `docs/`, and `hub-config/README.md`, opens with one
purpose sentence below its title: `This guide describes ...` or
`This document describes ...`. The documentation index of `README.md` holds
the same text, without `This ... describes` and the full stop.

A new document needs three entries before `tox` passes: a row in the index,
its path in `PURPOSE_DOCS` of `tests/validation/test_readme.py`, and its path
in `DOCUMENTS` of `tests/validation/test_doc_links.py`.

The index has one row per document: every `docs/*.md` file and
`hub-config/README.md`. Its columns are Document, Reader and Covers. A new
document needs a row before `tox` passes.

Content that belongs to the purpose of another document is a link to that
document. The task of a pipeline is described once, in the task tables of
`docs/architecture.md`.

| Test file | Fails when |
|---|---|
| `tests/validation/test_readme.py` | A relative link in `README.md` does not resolve |
| | A task count in the pipelines table differs from the pipeline definition |
| | The index row of a document differs from the purpose sentence of that document |
| | A document has no index row or more than one, or a row lacks its reader |
| | An entry of the repository layout block does not exist |
| `tests/validation/test_doc_links.py` | A link or a heading anchor in a document does not resolve, or a document is not in `DOCUMENTS` |
| `tests/validation/test_user_guide.py` | A lifecycle pipeline has no link from the user guide to its task table |
| | A troubleshooting row of the user guide names a task that no pipeline has |
| | A command in the user guide uses a Crossplane API group that no task uses |
| `tests/validation/test_hub_setup.py` | A directory of `hub-config/kustomization.yaml` has no row in the component table of `hub-config/README.md` |
| | The channel of a `subscription.yaml` is not in its component row |
| | A `make hub-*` target named in `hub-config/README.md` is not in the `Makefile` |
| | The `Makefile`, `hub-config/README.md` or a script of `hub-config/` names a script that `hub-config/` does not hold |
| | The install table of `hub-config/README.md` differs from the numbered steps of `install-hub-config.sh` |
| | A key in the configuration table of `docs/hub-setup.md` is not in `tekton/configmap-defaults.yaml`, or its default differs |
| | A Secret that the code reads by a fixed name has no row in the Secrets table of `docs/hub-setup.md` |
| | The trigger table of `docs/fleet-clusters-setup.md` differs from the triggers of the EventListener |
| `tests/validation/test_pipeline_values.py` | The key table of `docs/per-cluster-metadata.md` differs from the results of `read-cluster-metadata`, or a default differs from the fallback in the Task |
| | A task named as reader of a key is in no pipeline |
| | An expression in the trace table of `docs/parameter-threading.md` is not in the file its row names |
| | A file named in "Add a per-cluster value" does not exist |
| `tests/validation/test_vcluster_doc.py` | The skipped tasks of `docs/vcluster.md` differ from the tasks of `post-provision` that the `openshift-cluster` condition gates |
| | Its parameter table or its task table differs from `tekton/pipelines/test-vcluster.yaml` |
| | An argument table differs from the arguments of its CLI tool |
| `tests/validation/test_ai_tier_doc.py` | The operator table of `docs/ai-tier.md` differs from what `apply-ai-workloads` requires for a version and an accelerator, or from the Subscriptions under `workloads/ai/` |
| | A failure message of the document is not in the module of its task |
| `tests/validation/test_developer_guide.py` | The environment table of this guide differs from the environments of `tox.ini` |
| | The CI table differs from the jobs of `.github/workflows/ci.yml`, or lacks one of their `tox` commands |
| | A package of the runtime stage of the `Dockerfile` is not named in "Container Image" |
| | The platforms named in this guide or in `README.md` differ from the platforms of `.github/workflows/build-image.yml` |
| | `build-image.yml` lacks the step that compares the tag with the version of `pyproject.toml`, the step runs after the build, or its script accepts a tag that differs |
| | "Release" does not name `pyproject.toml` or the release commit message |
| | The job `build-push` of `build-image.yml` is not restricted to the repository `redhat-openshift-partner-labs/fleet`, or `release` does not need it |
| `tests/validation/test_dev_image_workflow.py` | `build-dev-image.yml` has a trigger other than `workflow_dispatch`, its job is not restricted to the repository `redhat-openshift-partner-labs/staging-fleet`, or the job has a permission other than `contents: read` |
| | It pushes a tag other than `dev-<sha7>`, or its image name or platform differs from `build-image.yml` |
| | The image lacks the label `quay.expires-after` |
| `tests/validation/test_coco_tier_doc.py` | A failure message of `docs/coco-tier.md` is in none of the modules of the `coco` tier |
| | Its failure table names a task that no pipeline has |
| `tests/validation/test_triggers.py` | A trigger of the EventListener lacks the `github` interceptor with the Secret `fleet-webhook-secret` |
| | `tekton/triggers/kustomization.yaml` differs from the files of the directory |
| | A TriggerBinding or TriggerTemplate belongs to no trigger |
| `tests/validation/test_test_vcluster_pipeline.py` | `delete-test-vcluster` is not the `finally` task of `test-vcluster`, or one of its parameters reads a task result |
| `tests/validation/test_rbac.py` | The ClusterRole `fleet-pipeline` lacks `delete` on a hub resource that a task deletes |

After a change to a pipeline, check the troubleshooting tables and the
"Wait for the three pipelines" table of `docs/user-guide.md` by hand: no test
compares their messages and wait limits with the code.

## Diagrams

`docs/diagrams/` holds twelve diagrams: the architecture diagram, the
value-flow diagram, and a task flowchart and a sequence diagram for each of
the five pipelines.

| Document | Diagrams it shows |
|---|---|
| `README.md` | The architecture diagram |
| `docs/architecture.md` | The architecture diagram and the eight diagrams of `pre-provision`, `provision`, `post-provision` and `deprovision` |
| `docs/parameter-threading.md` | The value-flow diagram |
| `docs/vcluster.md` | The two diagrams of `test-vcluster` |

Each diagram is two files: a `.mermaid` file that holds the content and an
`.svg` file that a layout script writes. mermaid-cli does not produce the SVGs.
The SVGs follow `SVG-STYLE.md` of the aci-assessment repository: a 1262 px
canvas, role-colored cards, frames for subgraphs, orthogonal edges, and light
and dark palettes.

| File in `docs/diagrams/` | Role |
|---|---|
| `architecture.mermaid` | Content of the architecture diagram |
| `layout_architecture.py` | Coordinates and text of every card, frame and edge of `architecture.svg` |
| `value-flow.mermaid` | Content of the value-flow diagram of `docs/parameter-threading.md` |
| `layout_value_flow.py` | Coordinates and text of every card, frame and edge of `value-flow.svg` |
| `<pipeline>-flow.mermaid` | One node per task, one edge per `runAfter` entry, one subgraph per stage, `%%` notes |
| `layout_pipeline_flows.py` | Reads the flowchart sources. `FLOWS` holds the title, the subtitle and the grid position of each task. |
| `<pipeline>-sequence.mermaid` | Participants, one `rect` per task with the task's calls, `opt` blocks for `when` conditions, `%%` notes |
| `layout_pipeline_sequences.py` | Reads the sequence sources. `SEQUENCES` holds the title, the subtitle and the x of each lifeline. |
| `drawing.py` | Drawing helpers of the three scripts; reads the `<style>` and `<defs>` blocks from `architecture.svg` |

### After a change to a pipeline

`tox` fails until the diagrams and the task table match
`tekton/pipelines/<pipeline>.yaml`.

1. Edit `<pipeline>-flow.mermaid`:
   - A node id is the task name with underscores. The first label line is the
     task name. The other label lines are the card text.
   - Write one edge per `runAfter` entry.
   - State every `when` value in the label of an incoming edge or in the title
     of the task's subgraph. A parameter compared with `true` is stated by its
     name.

2. Set the column, the row and the number of columns of the task in `FLOWS` of
   `layout_pipeline_flows.py`.

3. Edit `<pipeline>-sequence.mermaid`. Add a `rect` whose note is the task
   name, below every task it runs after. Put it in an `opt` block that states
   every `when` value.
   Write no semicolon in a message: mermaid ends the statement there and the
   file no longer parses.

4. Write the SVGs:

   ```bash
   python docs/diagrams/layout_pipeline_flows.py
   ```

   ```bash
   python docs/diagrams/layout_pipeline_sequences.py
   ```

   A script exits with an error when a frame is too narrow for its title or
   when a sequence label needs more than three lines. Shorten the text in the
   `.mermaid` file.

5. Update the row of the task in the pipeline's section of
   `docs/architecture.md`.

6. Check the SVGs, as described in [Checking an SVG](#checking-an-svg).

### After a change to the architecture or the value-flow diagram

Both diagrams have a layout script that holds every coordinate. The steps
name the architecture diagram; `value-flow.mermaid` and `layout_value_flow.py`
follow the same steps.

1. Edit `architecture.mermaid`.

2. Make the same change in `layout_architecture.py`.

3. Write the SVG:

   ```bash
   python docs/diagrams/layout_architecture.py
   ```

4. Check the SVG, as described in [Checking an SVG](#checking-an-svg).

### Checking an SVG

1. Run the checker of the aci-assessment repository from the root of that
   repository. It prints `<name>: OK` or the issues, and it writes a light and
   a dark PNG per file to the `--out` directory.

   ```bash
   node tools/svgcheck.cjs --out /tmp/svg-renders <path-to-fleet>/docs/diagrams/*.svg
   ```

2. Open both PNGs of each changed file. Confirm that no edge crosses a card
   and no label sits on a line.

3. Run `tox`.

`tox` cannot run the checker, because the checker is in another repository.

### What the tests check

| Test file | Fails when |
|---|---|
| `tests/validation/test_diagrams.py` | An SVG differs from the output of its layout script |
| | The cards, edges, frames, messages or constraint rows of an SVG differ in number from its `.mermaid` file |
| | The nodes of a flowchart differ from the tasks of the pipeline, or its edges from the `runAfter` entries. A `finally` task counts as a task that runs after the last tasks. |
| | The tasks of a sequence diagram differ from the tasks of the pipeline, or a task is shown above a task it runs after |
| | A `when` value of a task is missing from the flowchart or from the sequence diagram |
| | A message of a sequence diagram contains a semicolon |
| | The `<style>` and `<defs>` blocks of an SVG differ from `architecture.svg` |
| `tests/validation/test_architecture_doc.py` | A relative link in `docs/architecture.md` does not resolve |
| | A diagram in the document has no link to its `.mermaid` file |
| | The task table of a pipeline differs from the tasks of its definition |

The style guide requires the `<style>` and `<defs>` blocks of every SVG to
match `sno.svg` of the aci-assessment repository byte for byte.

## Release

The tag of a release is `v` followed by the `version` of `pyproject.toml`.
`build-image.yml` compares the two after the checkout and fails on a
difference. A failed run pushes no image and creates no GitHub release.

The build job of `build-image.yml` runs in the repository
`redhat-openshift-partner-labs/fleet` only. A `v*` tag pushed to another
repository that holds the workflow builds no image and creates no release.

1. Set `version` under `[tool.poetry]` in `pyproject.toml` to the new version.

2. Commit the change with the message `chore: release vX.Y.Z`.

3. Merge the branch to `main`.

4. Tag the merge commit and push the tag:

   ```bash
   git tag -s vX.Y.Z -m "vX.Y.Z"
   git push origin vX.Y.Z
   ```

5. Check the run of "Build and Push Container Image" and the release:

   ```bash
   gh run list --workflow build-image.yml --limit 1
   gh release view vX.Y.Z
   ```

The default of `pipeline-image` is the tag `latest`, so a release needs no
change under `tekton/`.

## Commit Conventions

- [Conventional Commits](https://www.conventionalcommits.org/): `feat:`,
  `fix:`, `test:`, `refactor:`, `chore:`, `docs:`, `ci:`
- Scope encouraged: `feat(provision): add validate-inputs task`
- All commits signed (`-S`) with a `Signed-off-by` trailer (`-s`)
- No `Co-Authored-By` or AI attribution trailers
- One logical change per commit

## Branch Workflow

- Never commit directly to `main`
- Create feature branches: `feat/provision-pipeline`, `fix/cert-timeout`
- Use git worktrees for parallel work
- Never push to remote — the maintainer pushes when ready
