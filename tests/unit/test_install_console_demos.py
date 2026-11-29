"""Unit tests of fleet-install-console-demos.

FakeCommands stands in for subprocess.run. It answers each oc and helm command
the task runs and records the command with its stdin and environment.
"""

import base64
import json
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from fleet.tasks import install_console_demos
from fleet.tasks.install_console_demos import main

NAME = "console-demos-ocp-virtualization"
USERNAME = "rhopl+console_demos_robot"
PASSWORD = "s3cr3t-R0bot-Passw0rd"
TOKEN = "sha256~spoke-registry-token"
ROUTE_HOST = "default-route-openshift-image-registry.apps.c1.example.com"
WORKSPACE = "/workspace/source"
KUBECONFIG = f"{WORKSPACE}/kubeconfig"
SPOKE_FLAG = f"--kubeconfig={KUBECONFIG}"

ARGV = [
    "prog",
    "--cluster-name",
    "c1",
    "--spoke-kubeconfig",
    KUBECONFIG,
    "--pull-secret",
    "console-demos-pull-secret",
    "--version",
    "v1.0.0",
]


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


class FakeCommands:  # pylint: disable=too-many-instance-attributes
    """Answers the commands of the task; `fail` names the kinds that exit 1."""

    def __init__(self, fail=(), default_route=None, management_state="Managed"):
        self.fail = set(fail)
        self.calls: list[tuple[list[str], dict]] = []
        self.secret_data = {
            "quay_username": _b64(USERNAME),
            "quay_password": _b64(PASSWORD),
        }
        spec = {"managementState": management_state}
        if default_route is not None:
            spec["defaultRoute"] = default_route
        self.registry = {"spec": spec}
        self.route_host = ROUTE_HOST
        self.plugins = ["kubevirt-plugin", NAME]
        self.auth_path = ""
        self.auth: dict = {}

    @staticmethod
    def kind(cmd: list[str]) -> str:
        if cmd[0] == "helm":
            return "helm"
        if cmd[1:3] == ["get", "secret"]:
            return "secret"
        if cmd[1:3] == ["image", "mirror"]:
            return "mirror"
        if cmd[1:3] == ["create", "token"]:
            return "token"
        if cmd[1:3] == ["get", "route"]:
            return "route"
        if "configs.imageregistry.operator.openshift.io" in cmd:
            return f"registry-{cmd[1]}"
        if "consoles.operator.openshift.io" in cmd:
            return "console"
        return cmd[1]  # apply, delete

    def kinds(self) -> list[str]:
        return [self.kind(cmd) for cmd, _ in self.calls]

    def of(self, kind: str) -> list[tuple[list[str], dict]]:
        return [call for call in self.calls if self.kind(call[0]) == kind]

    def __call__(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        kind = self.kind(cmd)
        if kind == "mirror":
            # The auth file exists only while the mirror command runs.
            self.auth_path = next(
                arg.split("=", 1)[1]
                for arg in cmd
                if arg.startswith("--registry-config=")
            )
            self.auth = json.loads(Path(self.auth_path).read_text(encoding="utf-8"))
        if kind in self.fail:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
        stdout = {
            "secret": json.dumps({"data": self.secret_data}),
            "registry-get": json.dumps(self.registry),
            "route": self.route_host,
            "token": TOKEN + "\n",
            "console": json.dumps(self.plugins),
        }.get(kind, "")
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")


@pytest.fixture(autouse=True)
def no_sleep():
    with mock.patch("time.sleep"):
        yield


def run(fake: FakeCommands, argv=None) -> None:
    with mock.patch("subprocess.run", side_effect=fake), mock.patch(
        "sys.argv", argv or ARGV
    ):
        main()


def run_failing(fake: FakeCommands, argv=None) -> None:
    with pytest.raises(SystemExit) as exit_info:
        run(fake, argv)
    assert exit_info.value.code == 1


# --- success -----------------------------------------------------------------


def test_success_runs_the_steps_in_order():
    fake = FakeCommands()
    run(fake)

    assert fake.kinds() == [
        "secret",
        "registry-get",
        "apply",
        "registry-patch",
        "route",
        "token",
        "mirror",
        "helm",
        "console",
        "delete",
        "registry-patch",
    ]


def test_hub_secret_is_read_without_the_spoke_kubeconfig():
    fake = FakeCommands()
    run(fake)

    ((cmd, _),) = fake.of("secret")
    assert cmd == ["oc", "get", "secret", "console-demos-pull-secret", "-o", "json"]


def test_every_other_oc_command_except_the_mirror_targets_the_spoke():
    fake = FakeCommands()
    run(fake)

    for cmd, _ in fake.calls:
        if fake.kind(cmd) in ("secret", "mirror", "helm"):
            assert SPOKE_FLAG not in cmd
        else:
            assert cmd[-1] == SPOKE_FLAG, cmd


def test_apply_creates_the_namespace_and_the_push_account():
    fake = FakeCommands()
    run(fake)

    ((cmd, kwargs),) = fake.of("apply")
    assert cmd[:4] == ["oc", "apply", "-f", "-"]
    manifest = kwargs["input"]
    assert f"kind: Namespace\nmetadata:\n  name: {NAME}\n" in manifest
    assert "kind: ServiceAccount\nmetadata:\n  name: image-pusher\n" in manifest
    assert "kind: RoleBinding" in manifest
    assert "name: system:image-builder" in manifest


def test_token_is_requested_for_ten_minutes():
    fake = FakeCommands()
    run(fake)

    ((cmd, _),) = fake.of("token")
    assert cmd[:6] == ["oc", "create", "token", "image-pusher", "-n", NAME]
    assert "--duration=10m" in cmd


def test_mirror_copies_the_release_tag_to_the_spoke_registry():
    fake = FakeCommands()
    run(fake)

    ((cmd, _),) = fake.of("mirror")
    assert "--filter-by-os=linux/amd64" in cmd
    assert "--insecure" not in " ".join(cmd)
    assert cmd[-1] == (f"quay.io/rhopl/{NAME}:v1.0.0={ROUTE_HOST}/{NAME}/{NAME}:v1.0.0")


def test_auth_file_holds_both_credentials_and_is_removed():
    fake = FakeCommands()
    run(fake)

    assert fake.auth == {
        "auths": {
            "quay.io": {"auth": _b64(f"{USERNAME}:{PASSWORD}")},
            ROUTE_HOST: {"auth": _b64(f"image-pusher:{TOKEN}")},
        }
    }
    assert not Path(fake.auth_path).exists()
    assert not Path(fake.auth_path).parent.exists()
    # The shared workspace is a volume that outlives the task pod.
    assert not fake.auth_path.startswith("/workspace")


def test_helm_installs_the_chart_of_the_release_with_the_internal_image():
    fake = FakeCommands()
    run(fake)

    ((cmd, kwargs),) = fake.of("helm")
    assert cmd[:5] == [
        "helm",
        "upgrade",
        "--install",
        NAME,
        "https://github.com/redhat-openshift-partner-labs/console-plugin/releases/"
        f"download/v1.0.0/{NAME}-1.0.0.tgz",
    ]
    assert cmd[cmd.index("--namespace") + 1] == NAME
    assert cmd[cmd.index("--kubeconfig") + 1] == KUBECONFIG
    sets = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--set"]
    assert sets == [
        "plugin.image=image-registry.openshift-image-registry.svc:5000/"
        f"{NAME}/{NAME}:v1.0.0",
        "plugin.imagePullPolicy=IfNotPresent",
    ]
    assert "--wait" in cmd
    assert cmd[cmd.index("--timeout") + 1] == "10m"
    # helm keeps its cache and configuration in a directory that the task removes.
    homes = {kwargs["env"][f"HELM_{part}_HOME"] for part in ("CACHE", "CONFIG", "DATA")}
    assert all(not Path(home).exists() for home in homes)
    assert all(not home.startswith("/workspace") for home in homes)


def test_cleanup_deletes_the_push_account():
    fake = FakeCommands()
    run(fake)

    ((cmd, _),) = fake.of("delete")
    assert cmd[:6] == [
        "oc",
        "delete",
        "rolebinding/image-pusher",
        "serviceaccount/image-pusher",
        "-n",
        NAME,
    ]
    assert "--ignore-not-found=true" in cmd


@pytest.mark.parametrize("default_route", [None, False])
def test_registry_route_is_enabled_and_then_disabled(default_route):
    fake = FakeCommands(default_route=default_route)
    run(fake)

    patches = [
        json.loads(cmd[cmd.index("-p") + 1]) for cmd, _ in fake.of("registry-patch")
    ]
    assert patches == [
        {"spec": {"defaultRoute": True}},
        {"spec": {"defaultRoute": False}},
    ]


def test_registry_route_that_was_enabled_is_left_enabled():
    fake = FakeCommands(default_route=True)
    run(fake)

    assert not fake.of("registry-patch")
    assert fake.kinds()[-1] == "delete"


def test_route_host_is_polled_until_it_exists():
    fake = FakeCommands()
    hosts = iter(["", "", ROUTE_HOST])
    answer = fake.__call__

    def slow_route(cmd, **kwargs):
        result = answer(cmd, **kwargs)
        if fake.kind(cmd) == "route":
            result.stdout = next(hosts)
        return result

    with mock.patch("subprocess.run", side_effect=slow_route), mock.patch(
        "sys.argv", ARGV
    ):
        main()

    assert len(fake.of("route")) == 3
    assert len(fake.of("mirror")) == 1


# --- the credential stays on the hub -------------------------------------------


def test_no_spoke_command_and_no_helm_command_receives_the_credential():
    fake = FakeCommands()
    run(fake)

    for cmd, kwargs in fake.calls:
        if fake.kind(cmd) in ("secret", "mirror"):
            continue
        text = " ".join(cmd) + (kwargs.get("input") or "")
        for secret in (USERNAME, PASSWORD, _b64(f"{USERNAME}:{PASSWORD}")):
            assert secret not in text, fake.kind(cmd)


def test_mirror_command_line_holds_no_credential():
    fake = FakeCommands()
    run(fake)

    ((cmd, kwargs),) = fake.of("mirror")
    text = " ".join(cmd) + (kwargs.get("input") or "")
    for secret in (USERNAME, PASSWORD, TOKEN):
        assert secret not in text


@pytest.mark.parametrize("fail", [(), ("mirror",), ("helm",), ("delete",)])
def test_log_holds_no_credential(capsys, fail):
    fake = FakeCommands(fail=fail)
    if fail:
        run_failing(fake)
    else:
        run(fake)

    captured = capsys.readouterr()
    log = captured.out + captured.err
    assert "console-demos-pull-secret" in log
    for secret in (USERNAME, PASSWORD, TOKEN, _b64(f"{USERNAME}:{PASSWORD}")):
        assert secret not in log


# --- failures before a change of the spoke -----------------------------------


@pytest.mark.parametrize("version", ["latest", "1.0.0", "v1.0", "v1.0.0-rc1", ""])
def test_invalid_version_exits_before_any_command(version):
    fake = FakeCommands()
    run_failing(fake, ARGV[:-1] + [version])

    assert not fake.calls


def test_missing_hub_secret_exits_before_any_spoke_command():
    fake = FakeCommands(fail=["secret"])
    run_failing(fake)

    assert fake.kinds() == ["secret", "secret", "secret"]  # three attempts


@pytest.mark.parametrize("key", ["quay_username", "quay_password"])
def test_hub_secret_without_a_key_exits_before_any_spoke_command(key, capsys):
    fake = FakeCommands()
    del fake.secret_data[key]
    run_failing(fake)

    assert fake.kinds() == ["secret"]
    assert key in capsys.readouterr().err


def test_hub_secret_with_an_empty_key_exits():
    fake = FakeCommands()
    fake.secret_data["quay_password"] = ""
    run_failing(fake)

    assert fake.kinds() == ["secret"]


def test_unreadable_registry_configuration_exits_without_cleanup():
    fake = FakeCommands(fail=["registry-get"])
    run_failing(fake)

    assert set(fake.kinds()) == {"secret", "registry-get"}


def test_registry_that_is_not_managed_exits_without_cleanup(capsys):
    fake = FakeCommands(management_state="Removed")
    run_failing(fake)

    assert fake.kinds() == ["secret", "registry-get"]
    assert "Removed" in capsys.readouterr().err


# --- failures after a change of the spoke: cleanup runs ----------------------------


@pytest.mark.parametrize(
    "fail, not_run",
    [
        ("apply", ["registry-patch-true", "route", "token", "mirror", "helm"]),
        ("token", ["mirror", "helm", "console"]),
        ("mirror", ["helm", "console"]),
        ("helm", ["console"]),
        ("console", []),
    ],
)
def test_failed_step_stops_the_install_and_runs_the_cleanup(fail, not_run):
    fake = FakeCommands(fail=[fail])
    run_failing(fake)

    kinds = fake.kinds()
    for kind in not_run:
        if kind == "registry-patch-true":
            patches = [cmd[cmd.index("-p") + 1] for cmd, _ in fake.of("registry-patch")]
            assert patches == ['{"spec": {"defaultRoute": false}}']
        else:
            assert kind not in kinds, kind
    assert kinds[-2:] == ["delete", "registry-patch"]


def test_failed_route_patch_stops_the_install_and_runs_the_cleanup():
    fake = FakeCommands(fail=["registry-patch"])
    run_failing(fake)

    assert "route" not in fake.kinds()
    assert "delete" in fake.kinds()


def test_route_that_never_appears_stops_the_install(capsys):
    fake = FakeCommands()
    fake.route_host = ""
    run_failing(fake)

    assert len(fake.of("route")) == install_console_demos.ROUTE_ATTEMPTS
    assert "mirror" not in fake.kinds()
    assert fake.kinds()[-2:] == ["delete", "registry-patch"]
    assert "default-route" in capsys.readouterr().err


def test_failed_route_read_is_polled_again():
    fake = FakeCommands(fail=["route"])
    run_failing(fake)

    assert len(fake.of("route")) == install_console_demos.ROUTE_ATTEMPTS
    assert "mirror" not in fake.kinds()


def test_empty_token_stops_the_install():
    fake = FakeCommands()
    answer = fake.__call__

    def empty_token(cmd, **kwargs):
        result = answer(cmd, **kwargs)
        if fake.kind(cmd) == "token":
            result.stdout = "\n"
        return result

    with mock.patch("subprocess.run", side_effect=empty_token), mock.patch(
        "sys.argv", ARGV
    ), pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 1
    assert "mirror" not in fake.kinds()
    assert "delete" in fake.kinds()


def test_auth_file_is_removed_after_a_failed_mirror():
    fake = FakeCommands(fail=["mirror"])
    run_failing(fake)

    assert fake.auth_path
    assert not Path(fake.auth_path).exists()


def test_plugin_that_the_console_does_not_list_fails(capsys):
    fake = FakeCommands()
    fake.plugins = ["kubevirt-plugin"]
    run_failing(fake)

    assert fake.kinds()[-2:] == ["delete", "registry-patch"]
    assert "spec.plugins" in capsys.readouterr().err


def test_console_without_plugins_fails():
    fake = FakeCommands()
    answer = fake.__call__

    def no_plugins(cmd, **kwargs):
        result = answer(cmd, **kwargs)
        if fake.kind(cmd) == "console":
            result.stdout = ""
        return result

    with mock.patch("subprocess.run", side_effect=no_plugins), mock.patch(
        "sys.argv", ARGV
    ), pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 1


def test_unexpected_error_still_runs_the_cleanup():
    fake = FakeCommands()
    answer = fake.__call__

    def broken_helm(cmd, **kwargs):
        if cmd[0] == "helm":
            fake.calls.append((cmd, kwargs))
            raise FileNotFoundError("helm")
        return answer(cmd, **kwargs)

    with mock.patch("subprocess.run", side_effect=broken_helm), mock.patch(
        "sys.argv", ARGV
    ), pytest.raises(FileNotFoundError):
        main()

    assert fake.kinds()[-2:] == ["delete", "registry-patch"]


# --- failures of the cleanup -----------------------------------------------------


def test_failed_delete_of_the_push_account_exits_1_after_a_good_install(capsys):
    fake = FakeCommands(fail=["delete"])
    run_failing(fake)

    assert "helm" in fake.kinds() and "console" in fake.kinds()
    # The route is still restored after the failed delete.
    assert fake.kinds()[-1] == "registry-patch"
    assert "image-pusher" in capsys.readouterr().err


def test_failed_restore_of_the_route_exits_1_after_a_good_install():
    fake = FakeCommands()
    answer = fake.__call__

    def failing_restore(cmd, **kwargs):
        result = answer(cmd, **kwargs)
        if fake.kind(cmd) == "registry-patch" and "false" in cmd[cmd.index("-p") + 1]:
            result.returncode = 1
        return result

    with mock.patch("subprocess.run", side_effect=failing_restore), mock.patch(
        "sys.argv", ARGV
    ), pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 1
    assert "console" in fake.kinds()
