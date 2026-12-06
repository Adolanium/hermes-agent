"""Out-of-band container removal recovery for the Docker backend (issue #36266, PR #36631).

Recovery recreates the container and re-runs the command, so it must fire only when Docker
itself confirms the container is gone, never on the command's own output (#41378).
"""

import subprocess

import pytest

from terminal_backends import docker as docker_env
from tests.terminal_backends.test_docker_environment import _make_dummy_env, _mock_subprocess_run


def test_execute_does_not_recover_when_not_persistent(monkeypatch):
    """A non-persistent session must NOT trigger container recreation on a
    "No such container" error — recovery is only meaningful for the persistent,
    cross-process container that can be removed out-of-band.
    """
    monkeypatch.setattr(docker_env, "find_docker", lambda: "/usr/bin/docker")
    _mock_subprocess_run(monkeypatch)
    env = _make_dummy_env(
        persistent_filesystem=True,
        persist_across_processes=False,
    )

    def _fake_super_execute(self, command, cwd="", **kwargs):
        return {"output": "No such container: x", "returncode": 1}

    def _fail_recreate(self):
        pytest.fail("recreation must not run when persist_across_processes is False")

    monkeypatch.setattr(docker_env.BaseEnvironment, "execute", _fake_super_execute)
    monkeypatch.setattr(
        docker_env.DockerEnvironment, "_recreate_container", _fail_recreate
    )

    result = env.execute("echo hi")
    assert result.get("returncode") == 1, "the original error must pass through unchanged"


def test_execute_does_not_recover_on_ordinary_failure(monkeypatch):
    """A genuine non-zero exit that is NOT a container-gone error must pass
    through without triggering recovery (guards against over-eager recreation).
    """
    monkeypatch.setattr(docker_env, "find_docker", lambda: "/usr/bin/docker")
    _mock_subprocess_run(monkeypatch)
    env = _make_dummy_env(
        persistent_filesystem=True,
        persist_across_processes=True,
    )

    def _fake_super_execute(self, command, cwd="", **kwargs):
        return {"output": "bash: badcmd: command not found", "returncode": 127}

    def _fail_recreate(self):
        pytest.fail("recreation must not run for an ordinary command failure")

    monkeypatch.setattr(docker_env.BaseEnvironment, "execute", _fake_super_execute)
    monkeypatch.setattr(
        docker_env.DockerEnvironment, "_recreate_container", _fail_recreate
    )

    result = env.execute("badcmd")
    assert result.get("returncode") == 127
    assert "command not found" in result.get("output", "")


def _patch_inspect(monkeypatch, running):
    """Make ``docker inspect -f '{{.State.Running}}'`` report *running*.

    *running* may be True/False (container exists) to emit the corresponding
    ``true``/``false`` line with rc 0, the string ``"missing"`` to emulate
    a removed container (rc 1, "No such object"), or ``"daemon_error"`` for a
    non-zero inspect that says nothing about the container (daemon unreachable).
    Other docker subcommands fall back to the standard mock so container
    creation during recovery still works.
    """
    base_calls = _mock_subprocess_run(monkeypatch)
    real_run = docker_env.subprocess.run

    def _run(cmd, **kwargs):
        if isinstance(cmd, list) and len(cmd) >= 2 and cmd[1] == "inspect":
            if running == "missing":
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="Error: No such object: x"
                )
            if running == "daemon_error":
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="",
                    stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                    "Is the docker daemon running?",
                )
            return subprocess.CompletedProcess(
                cmd, 0, stdout="true\n" if running else "false\n", stderr=""
            )
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(docker_env.subprocess, "run", _run)
    return base_calls


def test_execute_does_not_recover_when_container_still_running(monkeypatch):
    """Regression: a non-zero command whose *own output* contains a
    container-gone phrase (e.g. ``systemctl status`` printing "is not running")
    must NOT tear down and re-run the command while the container is alive.

    Before the liveness probe was added, the substring scan alone fired
    recovery here, recreating the container and executing the user's command a
    second time — duplicating any side effects.
    """
    monkeypatch.setattr(docker_env, "find_docker", lambda: "/usr/bin/docker")
    _patch_inspect(monkeypatch, running=True)
    env = _make_dummy_env(
        persistent_filesystem=True,
        persist_across_processes=True,
    )

    super_calls = []

    def _fake_super_execute(self, command, cwd="", **kwargs):
        super_calls.append(command)
        # Mimics `systemctl status nginx` on a stopped unit: real, non-zero,
        # and the text trips the substring filter.
        return {"output": "Unit nginx.service is not running", "returncode": 3}

    def _fail_recreate(self):
        pytest.fail("recreation must not run while the container is alive")

    monkeypatch.setattr(docker_env.BaseEnvironment, "execute", _fake_super_execute)
    monkeypatch.setattr(
        docker_env.DockerEnvironment, "_recreate_container", _fail_recreate
    )

    result = env.execute("systemctl status nginx")

    assert super_calls == ["systemctl status nginx"], (
        "the command must run exactly once when the container is still alive"
    )
    assert result.get("returncode") == 3
    assert "is not running" in result.get("output", "")


def test_execute_recovers_only_after_liveness_probe_confirms_gone(monkeypatch):
    """The full recovery path still fires when the substring filter matches
    AND ``docker inspect`` confirms the container is genuinely gone.
    """
    monkeypatch.setattr(docker_env, "find_docker", lambda: "/usr/bin/docker")
    _patch_inspect(monkeypatch, running="missing")
    env = _make_dummy_env(
        persistent_filesystem=True,
        persist_across_processes=True,
    )

    outputs = iter([
        {"output": "Error response from daemon: No such container: hermes-x", "returncode": 1},
        {"output": "ok", "returncode": 0},
    ])

    def _fake_super_execute(self, command, cwd="", **kwargs):
        return next(outputs)

    recreate_calls = []

    def _fake_recreate(self):
        recreate_calls.append(True)
        self._container_id = "recovered-container-id"
        return True

    monkeypatch.setattr(docker_env.BaseEnvironment, "execute", _fake_super_execute)
    monkeypatch.setattr(
        docker_env.DockerEnvironment, "_recreate_container", _fake_recreate
    )

    result = env.execute("echo hi")

    assert recreate_calls == [True], "recovery should fire once the probe confirms the container is gone"
    assert result.get("returncode") == 0
    assert result.get("output") == "ok"


def test_container_confirmed_gone_reports_state(monkeypatch):
    """``_container_confirmed_gone`` reflects the real docker inspect result:
    running → False, stopped → True, missing → True, and fails safe (False)
    when the probe can't reach the daemon.
    """
    monkeypatch.setattr(docker_env, "find_docker", lambda: "/usr/bin/docker")

    _patch_inspect(monkeypatch, running=True)
    env = _make_dummy_env(persistent_filesystem=True, persist_across_processes=True)
    env._container_id = "live"
    assert env._container_confirmed_gone() is False

    _patch_inspect(monkeypatch, running=False)
    assert env._container_confirmed_gone() is True

    _patch_inspect(monkeypatch, running="missing")
    assert env._container_confirmed_gone() is True

    # Daemon unreachable / probe times out → fail safe, never recover blindly.
    def _boom(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 10)

    monkeypatch.setattr(docker_env.subprocess, "run", _boom)
    assert env._container_confirmed_gone() is False


def test_container_confirmed_gone_ignores_nonzero_probe_without_missing_diagnostic(monkeypatch):
    """A non-zero ``docker inspect`` comes back as a normal result (``check=False``),
    so a daemon or CLI failure must not read as "container gone"; only Docker's own
    missing-object diagnostic (either case, as Podman lowercases it) does."""
    monkeypatch.setattr(docker_env, "find_docker", lambda: "/usr/bin/docker")
    _patch_inspect(monkeypatch, running="daemon_error")
    env = _make_dummy_env(persistent_filesystem=True, persist_across_processes=True)
    env._container_id = "live"
    assert env._container_confirmed_gone() is False

    def _podman_missing(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 125, stdout="", stderr='Error: no such object: "live"')

    monkeypatch.setattr(docker_env.subprocess, "run", _podman_missing)
    assert env._container_confirmed_gone() is True


def test_execute_does_not_recover_when_liveness_probe_errors(monkeypatch):
    """Output that trips the substring filter plus an inconclusive (non-zero, non-missing)
    probe must leave the command's single run and its result untouched."""
    monkeypatch.setattr(docker_env, "find_docker", lambda: "/usr/bin/docker")
    _patch_inspect(monkeypatch, running="daemon_error")
    env = _make_dummy_env(persistent_filesystem=True, persist_across_processes=True)

    super_calls = []

    def _fake_super_execute(self, command, cwd="", **kwargs):
        super_calls.append(command)
        return {"output": "nginx is not running", "returncode": 3}

    def _fail_recreate(self):
        pytest.fail("recreation must not run on an inconclusive liveness probe")

    monkeypatch.setattr(docker_env.BaseEnvironment, "execute", _fake_super_execute)
    monkeypatch.setattr(docker_env.DockerEnvironment, "_recreate_container", _fail_recreate)

    result = env.execute("service nginx status")

    assert super_calls == ["service nginx status"]
    assert result == {"output": "nginx is not running", "returncode": 3}
