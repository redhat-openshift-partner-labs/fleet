"""Checks that config-loader resolves every key of ConfigMap fleet-pipeline-config."""

import re

import pytest
import yaml

from tests.validation._markdown import ROOT

TASK = ROOT / "tekton" / "tasks" / "config-loader.yaml"
CONFIGMAP = ROOT / "tekton" / "configmap-defaults.yaml"

# resolve "<key>" "$(params.<key>)" "<default>" "$(results.<key>.path)"
RESOLVE = re.compile(
    r'resolve "([\w-]+)" "\$\(params\.([\w-]+)\)" "([^"]*)" "\$\(results\.([\w-]+)\.path\)"'
)


def configmap() -> dict[str, str]:
    return yaml.safe_load(CONFIGMAP.read_text(encoding="utf-8"))["data"]


def task() -> dict:
    return yaml.safe_load(TASK.read_text(encoding="utf-8"))["spec"]


def test_every_key_is_a_parameter_a_result_and_a_resolve_line():
    spec = task()
    params = {param["name"]: param["default"] for param in spec["params"]}
    results = {result["name"] for result in spec["results"]}
    resolved = {
        key: (param, default, result)
        for key, param, default, result in RESOLVE.findall(spec["steps"][0]["script"])
    }

    keys = set(configmap())
    assert set(params) == keys
    assert results == keys
    assert set(resolved) == keys
    for key, (param, default, result) in resolved.items():
        assert param == key and result == key, key
        # The built-in default is written twice in the Task; the values are equal.
        assert default == params[key], f"default of {key}"


@pytest.mark.parametrize(
    "key, default",
    [
        ("console-demos-pull-secret", "console-demos-pull-secret"),
        ("console-demos-version", "v1.0.0"),
    ],
)
def test_console_demos_keys_have_the_same_default_in_both_files(key, default):
    params = {param["name"]: param["default"] for param in task()["params"]}

    assert configmap()[key] == default
    assert params[key] == default


def test_console_demos_version_is_a_release_tag():
    assert re.fullmatch(r"v\d+\.\d+\.\d+", configmap()["console-demos-version"])


def test_configmap_holds_no_registry_credential():
    # The ConfigMap names the Secret; the user name and the password stay in the Secret.
    forbidden = [key for key in configmap() if "password" in key or "username" in key]
    assert not forbidden, forbidden
