"""Install the console demos plugin on a virt spoke cluster.

CLI: fleet-install-console-demos --cluster-name NAME --spoke-kubeconfig PATH
         --pull-secret SECRET --version vX.Y.Z
Copies the plugin image of release vX.Y.Z from quay.io into the internal registry
of the spoke, then installs the Helm chart of the same release with that copy as
the image. The quay.io credential is read from the hub Secret SECRET (keys
quay_username and quay_password) and is used only inside the task pod; no object
on the spoke receives it.

To push the image, the task creates the ServiceAccount image-pusher on the spoke
and enables the default route of the registry. It deletes the ServiceAccount and
restores the route setting before it exits, also after a failed step.
Exits 1 when a step or the cleanup fails.
"""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from fleet._retry import run_with_retry
from fleet.tasks._log import configure, error, info

# Namespace, Helm release, ConsolePlugin and image stream share one name.
NAME = "console-demos-ocp-virtualization"
SOURCE_IMAGE = f"quay.io/rhopl/{NAME}"
INTERNAL_REGISTRY = "image-registry.openshift-image-registry.svc:5000"
CHART_URL = (
    "https://github.com/redhat-openshift-partner-labs/console-plugin/releases/"
    "download/{tag}/" + NAME + "-{version}.tgz"
)
VERSION = re.compile(r"v(\d+\.\d+\.\d+)")

REGISTRY_CONFIG = "configs.imageregistry.operator.openshift.io"
PUSHER = "image-pusher"
ROUTE_ATTEMPTS = 30
ROUTE_INTERVAL = 10

PUSH_ACCOUNT = f"""\
apiVersion: v1
kind: Namespace
metadata:
  name: {NAME}
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: {PUSHER}
  namespace: {NAME}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: {PUSHER}
  namespace: {NAME}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: system:image-builder
subjects:
  - kind: ServiceAccount
    name: {PUSHER}
    namespace: {NAME}
"""


def _oc(
    args: list[str], kubeconfig: str, **kwargs: Any
) -> subprocess.CompletedProcess[str]:
    """Run an oc command against the spoke."""
    return run_with_retry(
        ["oc", *args, f"--kubeconfig={kubeconfig}"],
        capture_output=True,
        text=True,
        **kwargs,
    )


def _basic_auth(user: str, password: str) -> dict[str, str]:
    return {"auth": base64.b64encode(f"{user}:{password}".encode()).decode()}


def read_credential(secret_name: str) -> tuple[str, str] | None:
    """Read the quay.io user name and password from the hub Secret."""
    result = run_with_retry(
        ["oc", "get", "secret", secret_name, "-o", "json"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        error(f"Failed to read hub Secret {secret_name}: {result.stderr}")
        return None

    data = json.loads(result.stdout).get("data") or {}
    values = []
    for key in ("quay_username", "quay_password"):
        value = base64.b64decode(data.get(key, "")).decode("utf-8")
        if not value:
            error(f"Hub Secret {secret_name} has no value for key {key}")
            return None
        values.append(value)
    info(f"  -> read quay_username and quay_password from Secret {secret_name}")
    return values[0], values[1]


def registry_default_route(kubeconfig: str) -> bool | None:
    """Return whether the spoke registry has its default route enabled.

    Returns None when the registry cannot store the image.
    """
    result = _oc(["get", REGISTRY_CONFIG, "cluster", "-o", "json"], kubeconfig)
    if result.returncode != 0:
        error(f"Failed to read the image registry configuration: {result.stderr}")
        return None

    spec = json.loads(result.stdout).get("spec", {})
    state = spec.get("managementState")
    if state != "Managed":
        error(
            f"Image registry of the spoke has managementState {state}; "
            "the task requires Managed"
        )
        return None
    return spec.get("defaultRoute") is True


def set_default_route(enabled: bool, kubeconfig: str) -> bool:
    """Enable or disable the default route of the spoke registry."""
    patch = json.dumps({"spec": {"defaultRoute": enabled}})
    result = _oc(
        ["patch", REGISTRY_CONFIG, "cluster", "--type=merge", "-p", patch], kubeconfig
    )
    if result.returncode != 0:
        error(f"Failed to set defaultRoute of the image registry: {result.stderr}")
        return False
    info(f"  -> defaultRoute of the image registry set to {str(enabled).lower()}")
    return True


def wait_for_route_host(kubeconfig: str) -> str | None:
    """Return the host of the registry route once the route exists."""
    cmd = [
        "oc",
        "get",
        "route",
        "default-route",
        "-n",
        "openshift-image-registry",
        "-o",
        "jsonpath={.spec.host}",
        f"--kubeconfig={kubeconfig}",
    ]
    for _ in range(ROUTE_ATTEMPTS):
        result = subprocess.run(cmd, capture_output=True, text=True)
        host = result.stdout.strip() if result.returncode == 0 else ""
        if host:
            info(f"  -> registry route: {host}")
            return host
        time.sleep(ROUTE_INTERVAL)

    error(
        "Route default-route of the image registry did not appear within "
        f"{ROUTE_ATTEMPTS * ROUTE_INTERVAL}s"
    )
    return None


def mirror_image(tag: str, credential: tuple[str, str], host: str, token: str) -> bool:
    """Copy the plugin image from quay.io to the spoke registry."""
    source = f"{SOURCE_IMAGE}:{tag}"
    destination = f"{host}/{NAME}/{NAME}:{tag}"
    auths = {"quay.io": _basic_auth(*credential), host: _basic_auth(PUSHER, token)}
    info(f"Copying {source} to {destination}")

    # The file holds both credentials. It lives in the task pod, outside the
    # shared workspace, for the duration of the copy.
    with tempfile.TemporaryDirectory() as directory:
        auth_file = Path(directory) / "auth.json"
        auth_file.touch(mode=0o600)
        auth_file.write_text(json.dumps({"auths": auths}), encoding="utf-8")
        result = run_with_retry(
            [
                "oc",
                "image",
                "mirror",
                f"--registry-config={auth_file}",
                "--filter-by-os=linux/amd64",
                f"{source}={destination}",
            ],
            max_attempts=5,
            backoff=15,
            capture_output=True,
            text=True,
        )

    if result.returncode != 0:
        error(f"Failed to copy the plugin image to the spoke: {result.stderr}")
        return False
    info("  -> image copied")
    return True


def install_chart(tag: str, kubeconfig: str) -> bool:
    """Install or upgrade the Helm release with the image of the spoke registry."""
    version = tag.removeprefix("v")
    chart = CHART_URL.format(tag=tag, version=version)
    info(f"Installing chart {chart}")

    # helm writes its cache and configuration under HOME by default; the task
    # keeps them in a directory that it removes.
    with tempfile.TemporaryDirectory() as home:
        env = {
            **os.environ,
            "HELM_CACHE_HOME": f"{home}/cache",
            "HELM_CONFIG_HOME": f"{home}/config",
            "HELM_DATA_HOME": f"{home}/data",
        }
        result = run_with_retry(
            [
                "helm",
                "upgrade",
                "--install",
                NAME,
                chart,
                "--namespace",
                NAME,
                "--kubeconfig",
                kubeconfig,
                "--set",
                f"plugin.image={INTERNAL_REGISTRY}/{NAME}/{NAME}:{tag}",
                "--set",
                "plugin.imagePullPolicy=IfNotPresent",
                "--wait",
                "--timeout",
                "10m",
            ],
            max_attempts=2,
            capture_output=True,
            text=True,
            env=env,
        )

    if result.returncode != 0:
        error(f"Failed to install the console demos chart: {result.stderr}")
        return False
    info("  -> release installed and ready")
    return True


def plugin_enabled(kubeconfig: str) -> bool:
    """Check that the console operator loads the plugin."""
    result = _oc(
        [
            "get",
            "consoles.operator.openshift.io",
            "cluster",
            "-o",
            "jsonpath={.spec.plugins}",
        ],
        kubeconfig,
    )
    if result.returncode != 0:
        error(f"Failed to read the console configuration: {result.stderr}")
        return False
    if NAME not in json.loads(result.stdout or "[]"):
        error(f"Console operator does not list {NAME} in spec.plugins")
        return False
    info(f"  -> console operator lists {NAME}")
    return True


def install(
    tag: str, credential: tuple[str, str], kubeconfig: str, route_enabled: bool
) -> bool:
    """Run the steps that change the spoke. cleanup() undoes the temporary ones."""
    info(f"Creating namespace {NAME} and ServiceAccount {PUSHER}")
    applied = _oc(["apply", "-f", "-"], kubeconfig, input=PUSH_ACCOUNT)
    if applied.returncode != 0:
        error(f"Failed to create the namespace and {PUSHER}: {applied.stderr}")
        return False

    if not route_enabled and not set_default_route(True, kubeconfig):
        return False
    host = wait_for_route_host(kubeconfig)
    if not host:
        return False

    token = _oc(["create", "token", PUSHER, "-n", NAME, "--duration=10m"], kubeconfig)
    if token.returncode != 0 or not token.stdout.strip():
        error(f"Failed to get a token for {PUSHER}: {token.stderr}")
        return False

    return (
        mirror_image(tag, credential, host, token.stdout.strip())
        and install_chart(tag, kubeconfig)
        and plugin_enabled(kubeconfig)
    )


def cleanup(kubeconfig: str, route_enabled: bool) -> bool:
    """Delete the push account and restore the route setting of the registry."""
    info(f"Deleting ServiceAccount {PUSHER} and its RoleBinding")
    deleted = _oc(
        [
            "delete",
            f"rolebinding/{PUSHER}",
            f"serviceaccount/{PUSHER}",
            "-n",
            NAME,
            "--ignore-not-found=true",
        ],
        kubeconfig,
    )
    clean = deleted.returncode == 0
    if not clean:
        error(f"Failed to delete {PUSHER} on the spoke: {deleted.stderr}")

    if not route_enabled:
        clean = set_default_route(False, kubeconfig) and clean
    return clean


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cluster-name", required=True)
    parser.add_argument("--spoke-kubeconfig", required=True)
    parser.add_argument("--pull-secret", required=True)
    parser.add_argument("--version", required=True)
    args = parser.parse_args()

    configure("install-console-demos")

    info("=== Installing the console demos plugin on the spoke cluster ===")
    info("Parameters:")
    info(f"  cluster-name={args.cluster_name}")
    info(f"  spoke-kubeconfig={args.spoke_kubeconfig}")
    info(f"  pull-secret={args.pull_secret}")
    info(f"  version={args.version}")

    if not VERSION.fullmatch(args.version):
        error(f"Version '{args.version}' is not a release tag of the form vX.Y.Z")
        sys.exit(1)

    credential = read_credential(args.pull_secret)
    if credential is None:
        sys.exit(1)

    kubeconfig = args.spoke_kubeconfig
    route_enabled = registry_default_route(kubeconfig)
    if route_enabled is None:
        sys.exit(1)

    installed = False
    try:
        installed = install(args.version, credential, kubeconfig, route_enabled)
    finally:
        clean = cleanup(kubeconfig, route_enabled)

    if not installed or not clean:
        sys.exit(1)
    info("Console demos plugin installed; no quay.io credential is on the spoke")
