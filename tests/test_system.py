import inspect
import os
import threading
import types
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import DockerException

import docker_mcp._hosts as _hosts_mod
import docker_mcp.backend.system as system_module
import docker_mcp.tools.v2.system as system_tools
from docker_mcp._hosts import Host, parse_registry
from docker_mcp.backend.system import (
    _get_client,
    system_close,
    system_df,
    system_events,
    system_info,
    system_login,
    system_logout,
    system_ping,
    system_reconnect,
    system_version,
)
from docker_mcp.exceptions import RemoteFailureError, ToolInputError, ToolRefusalError


def _set_multi(monkeypatch, spec="local=unix:///local.sock, prod=tcp://prod:2376"):
    """Pin a deterministic 2-host registry (explicit URLs, no auto/local resolution) → multi-host mode."""
    monkeypatch.setattr(_hosts_mod, "_registry", parse_registry(spec))


class _BlockingStream:
    """A CancellableStream stand-in: __next__ blocks until close() is called from another thread."""

    def __init__(self) -> None:
        self._closed = threading.Event()
        self.close_calls = 0

    def __iter__(self) -> _BlockingStream:
        return self

    def __next__(self) -> dict:
        # Wait (with a generous safety cap so a broken test can't hang) until close() fires, then
        # end iteration the way CancellableStream does once its socket is shut down.
        self._closed.wait(timeout=5)
        raise StopIteration

    def close(self) -> None:
        self.close_calls += 1
        self._closed.set()


def test_ping():
    mock_client = MagicMock()
    mock_client.ping.return_value = True
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        assert system_ping() is True
    mock_client.ping.assert_called_once()


def test_version():
    mock_client = MagicMock()
    mock_client.version.return_value = {"Version": "24.0.0"}
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        assert system_version() == {"Version": "24.0.0"}


def test_info():
    mock_client = MagicMock()
    mock_client.info.return_value = {"ID": "abc"}
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        assert system_info() == {"ID": "abc"}


def _df(reply, **kwargs):
    mock_client = MagicMock()
    mock_client.df.return_value = reply
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        return system_df(**kwargs)


_ZERO = {"ActiveCount": 0, "TotalCount": 0, "TotalSize": 0, "Reclaimable": 0}

# A v1.52+ reply, trimmed from a real one at API v1.56: every object twice, once in the legacy
# top-level lists and once in the `*Usage` objects' `Items`, and no ActiveCount where it is zero.
_V152_REPLY = {
    "LayersSize": 300,
    "Images": [{"Id": "sha256:a", "Size": 300, "SharedSize": 0, "Containers": 1}],
    "Containers": [{"Id": "c1", "State": "exited", "SizeRw": 12}],
    "Volumes": [],
    "BuildCache": [],
    "ImageUsage": {
        "ActiveCount": 1,
        "TotalCount": 1,
        "TotalSize": 300,
        "Reclaimable": 0,
        "Items": [{"Id": "sha256:a", "Size": 300, "SharedSize": 0, "Containers": 1}],
    },
    "ContainerUsage": {
        "TotalCount": 1,
        "TotalSize": 12,
        "Reclaimable": 12,
        "Items": [{"Id": "c1", "State": "exited", "SizeRw": 12}],
    },
    "VolumeUsage": {"Items": []},
    "BuildCacheUsage": {"TotalCount": 2, "TotalSize": 900, "Reclaimable": 400, "Items": [{"ID": "r1"}, {"ID": "r2"}]},
}


def test_df_returns_the_daemons_own_totals_once_per_category():
    assert _df(_V152_REPLY) == {
        "Images": {"ActiveCount": 1, "TotalCount": 1, "TotalSize": 300, "Reclaimable": 0},
        "Containers": {"ActiveCount": 0, "TotalCount": 1, "TotalSize": 12, "Reclaimable": 12},
        "Volumes": _ZERO,
        "BuildCache": {"ActiveCount": 0, "TotalCount": 2, "TotalSize": 900, "Reclaimable": 400},
    }


def test_df_verbose_adds_each_categorys_objects_once():
    result = _df(_V152_REPLY, verbose=True)
    assert set(result) == {"Images", "Containers", "Volumes", "BuildCache"}
    assert result["Images"]["Items"] == _V152_REPLY["ImageUsage"]["Items"]
    assert result["BuildCache"]["Items"] == [{"ID": "r1"}, {"ID": "r2"}]
    # The legacy copy of the same lists is gone.
    assert "LayersSize" not in result


# The image cases below are moby's own, from TestImageDiskUsageFromLegacyAPI and TestLegacyDiskUsage in
# moby/moby client/system_disk_usage_test.go (1a45789c04f1d2948f6128c52d170945fc4f1d18); the other
# categories are derived from the conversion functions in client/system_disk_usage.go at the same commit.
@pytest.mark.parametrize(
    ("layers_size", "images", "expected"),
    [
        (4096, [], {"ActiveCount": 0, "TotalCount": 0, "TotalSize": 4096, "Reclaimable": 0}),
        (0, [], _ZERO),
        (
            8192,
            [{"Size": 4096, "SharedSize": 0, "Containers": 0}, {"Size": 4096, "SharedSize": 0, "Containers": 0}],
            {"ActiveCount": 0, "TotalCount": 2, "TotalSize": 8192, "Reclaimable": 8192},
        ),
        (
            12288,
            [
                {"Size": 4096, "SharedSize": 0, "Containers": 2},
                {"Size": 2048, "SharedSize": 0, "Containers": 0},
                {"Size": 6144, "SharedSize": 0, "Containers": 1},
            ],
            {"ActiveCount": 2, "TotalCount": 3, "TotalSize": 12288, "Reclaimable": 2048},
        ),
        (
            15360,
            [
                {"Size": 4096, "SharedSize": 1024, "Containers": 1},
                {"Size": 8192, "SharedSize": 2048, "Containers": 0},
                {"Size": 3072, "SharedSize": 1024, "Containers": 0},
            ],
            {"ActiveCount": 1, "TotalCount": 3, "TotalSize": 15360, "Reclaimable": 8192},
        ),
        # -1 means "not computed": no container count skips the image, no size keeps it out of the reclaimable sum.
        (
            100,
            [{"Size": 50, "SharedSize": 0, "Containers": -1}, {"Size": 50, "SharedSize": -1, "Containers": 0}],
            {"ActiveCount": 0, "TotalCount": 2, "TotalSize": 100, "Reclaimable": 0},
        ),
    ],
)
def test_df_derives_image_totals_from_a_pre_v152_reply_as_dockers_client_does(layers_size, images, expected):
    assert _df({"LayersSize": layers_size, "Images": images})["Images"] == expected


def test_df_derives_container_volume_and_build_cache_totals_from_a_pre_v152_reply():
    reply = {
        "LayersSize": 0,
        "Containers": [
            {"State": "running", "SizeRw": 10},
            {"State": "paused", "SizeRw": 20},
            {"State": "restarting", "SizeRw": 30},
            {"State": "exited", "SizeRw": 40},
            {"State": "created", "SizeRw": 50},
        ],
        "Volumes": [
            {"Name": "used", "UsageData": {"RefCount": 1, "Size": 100}},
            {"Name": "unused", "UsageData": {"RefCount": 0, "Size": 200}},
            {"Name": "unmeasured", "UsageData": {"RefCount": 0, "Size": -1}},
            {"Name": "no-usage-data"},
        ],
        "BuildCache": [
            {"ID": "a", "Size": 1000, "Shared": False, "InUse": True},
            {"ID": "b", "Size": 500, "Shared": False, "InUse": False},
            {"ID": "c", "Size": 700, "Shared": True, "InUse": True},
            {"ID": "d", "Size": 300, "Shared": True, "InUse": False},
        ],
    }
    result = _df(reply)
    # Running, paused and restarting count as active, and only the rest is reclaimable.
    assert result["Containers"] == {"ActiveCount": 3, "TotalCount": 5, "TotalSize": 150, "Reclaimable": 90}
    # A volume without usage data is counted but ignored; a -1 size adds nothing.
    assert result["Volumes"] == {"ActiveCount": 1, "TotalCount": 4, "TotalSize": 300, "Reclaimable": 200}
    # Shared records count towards ActiveCount but not towards any size.
    assert result["BuildCache"] == {"ActiveCount": 2, "TotalCount": 4, "TotalSize": 1500, "Reclaimable": 500}


def test_df_verbose_on_a_pre_v152_reply_returns_the_legacy_lists_as_items():
    reply = {"LayersSize": 0, "Containers": [{"State": "exited", "SizeRw": 4}]}
    result = _df(reply, verbose=True)
    assert result["Containers"]["Items"] == [{"State": "exited", "SizeRw": 4}]
    assert result["Images"] == {**_ZERO, "Items": []}


def test_login():
    mock_client = MagicMock()
    mock_client.login.return_value = {"Status": "Login Succeeded"}
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        result = system_login("user", "pass", registry="https://example.com")
    assert result == {"Status": "Login Succeeded"}
    # No `email`: the Engine removed it from AuthConfig at API v1.56 and had ignored it long
    # before that, so the parameter is gone from the tool and must not reappear in the call.
    mock_client.login.assert_called_once_with(
        username="user",
        password="pass",
        registry="https://example.com",
        reauth=False,
        dockercfg_path=None,
    )


def _client_with_auths(auths: dict) -> MagicMock:
    """A mock client whose APIClient carries a real _auth_configs dict (login's storage shape)."""
    mock_client = MagicMock()
    mock_client.api._auth_configs = {"auths": auths}
    return mock_client


def test_logout_clears_all_cached_credentials_by_default():
    mock_client = _client_with_auths({"docker.io": {"username": "u"}, "ghcr.io": {"username": "v"}})
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        result = system_logout()
    assert sorted(result["cleared"]) == ["docker.io", "ghcr.io"]
    assert mock_client.api._auth_configs["auths"] == {}


def test_logout_clears_only_the_named_registry():
    mock_client = _client_with_auths({"docker.io": {"username": "u"}, "ghcr.io": {"username": "v"}})
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        result = system_logout(registry="ghcr.io")
    assert result == {"cleared": ["ghcr.io"]}
    # The other registry's credential is left intact.
    assert set(mock_client.api._auth_configs["auths"]) == {"docker.io"}


def test_logout_named_registry_not_present_is_a_noop():
    mock_client = _client_with_auths({"docker.io": {"username": "u"}})
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        result = system_logout(registry="quay.io")
    assert result == {"cleared": []}
    assert set(mock_client.api._auth_configs["auths"]) == {"docker.io"}


def test_logout_degrades_to_noop_when_internal_shape_is_absent():
    # If a future docker-py drops/renames _auth_configs, logout must not raise.
    mock_client = MagicMock()
    mock_client.api._auth_configs = None
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        assert system_logout() == {"cleared": []}


def test_events_collects_full_stream_when_under_limit():
    mock_client = MagicMock()
    mock_client.events.return_value = iter([{"event": "a"}, {"event": "b"}])
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        result = system_events(since="2024-01-01T00:00:00Z", until="2024-01-02T00:00:00Z")
    assert result == [{"event": "a"}, {"event": "b"}]
    mock_client.events.assert_called_once_with(since=1704067200.0, until=1704153600.0, filters=None, decode=True)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1704067200, 1704067200.0),
        ("1704067200", 1704067200.0),
        ("1704067200.5", 1704067200.5),
        ("10m", 1_000_000.0 - 600),
        ("1h30m", 1_000_000.0 - 5400),
        ("0s", 1_000_000.0),
        ("1500\u03bcs", 1_000_000.0 - 0.0015),
        ("1500\u00b5s", 1_000_000.0 - 0.0015),
        ("2024-01-01T00:00:00+01:00", 1704063600.0),
    ],
)
def test_event_times_are_converted_the_way_the_cli_converts_them(monkeypatch, value, expected):
    # The Engine reads only a unix timestamp; anything else comes back as no events.
    from docker_mcp.backend import system as system_module

    monkeypatch.setattr(system_module.time, "time", lambda: 1_000_000.0)
    assert system_module._event_time(value, "since") == expected


@pytest.mark.parametrize("value", ["yesterday", "10x", "", "m", "nan", "inf", float("inf")])
def test_an_event_time_the_cli_would_not_accept_is_refused(value):
    mock_client = MagicMock()
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        with pytest.raises(ToolInputError, match="not a (finite )?unix timestamp"):
            system_events(since=value)
    mock_client.events.assert_not_called()


def test_events_stops_at_limit():
    mock_client = MagicMock()
    mock_client.events.return_value = iter([{"event": str(i)} for i in range(10)])
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        result = system_events(limit=3)
    assert result == [{"event": "0"}, {"event": "1"}, {"event": "2"}]


def test_events_returns_on_timeout_when_stream_is_quiet():
    # A quiet daemon (no events, no `until`) would block forever without the watchdog. The timer
    # closes the stream after `timeout_seconds`, unblocking iteration and returning what we have.
    stream = _BlockingStream()
    mock_client = MagicMock()
    mock_client.events.return_value = stream
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        result = system_events(timeout_seconds=0.1)
    assert result == []
    assert stream.close_calls >= 1


def test_get_client_wraps_daemon_unreachable():
    system_module._clients.clear()
    with patch("docker_mcp.backend.system._build_default_client", side_effect=DockerException("connection refused")):
        with pytest.raises(RemoteFailureError, match="Cannot reach the Docker daemon"):
            _get_client()
    system_module._clients.clear()


def test_close_drops_all_pooled_clients():
    fake_client = MagicMock()
    system_module._clients["default"] = fake_client
    assert system_close() is True
    fake_client.close.assert_called_once()
    assert system_module._clients == {}


def test_close_when_pool_empty():
    system_module._clients.clear()
    assert system_close() is True
    assert system_module._clients == {}


def test_reconnect_rebuilds_default_from_pinned_endpoint():
    old_client = MagicMock()
    new_client = MagicMock()
    new_client.version.return_value = {"Version": "26.0.0"}
    system_module._clients["default"] = old_client
    with patch("docker_mcp.backend.system._build_default_client", return_value=new_client):
        result = system_reconnect()
    assert result == {"Version": "26.0.0"}
    assert system_module._clients["default"] is new_client
    old_client.close.assert_called_once()  # previous client torn down after the swap
    system_module._clients.clear()


def test_reconnect_keeps_old_client_when_rebuild_unreachable():
    old_client = MagicMock()
    new_client = MagicMock()
    new_client.version.side_effect = DockerException("connection refused")
    system_module._clients["default"] = old_client
    with patch("docker_mcp.backend.system._build_default_client", return_value=new_client):
        with pytest.raises(RemoteFailureError, match="daemon is unreachable"):
            system_reconnect()
    # The working client must survive a failed rebuild, and the half-built one is closed.
    assert system_module._clients["default"] is old_client
    new_client.close.assert_called_once()
    old_client.close.assert_not_called()
    system_module._clients.clear()


def test_events_returns_collected_when_stream_close_raises():
    # On an ssh:// daemon CancellableStream.close() raises in the finally; the collected events must
    # still be returned rather than the close error replacing them.
    class _FiniteRaisingCloseStream:
        def __init__(self):
            self._it = iter([{"event": "a"}, {"event": "b"}])

        def __iter__(self):
            return self

        def __next__(self):
            return next(self._it)

        def close(self):
            raise DockerException("Cancellable streams not supported for the SSH protocol")

    mock_client = MagicMock()
    mock_client.events.return_value = _FiniteRaisingCloseStream()
    with patch("docker_mcp.backend.system._get_client", return_value=mock_client):
        result = system_events(limit=10)
    assert result == [{"event": "a"}, {"event": "b"}]


# ---------- self-termination guard ----------


def _fake_container(cid: str, name: str = "docker-mcp") -> Any:
    return types.SimpleNamespace(id=cid, short_id=cid[:12], name=name)


def test_guard_not_self_inert_when_identity_unknown(monkeypatch):
    monkeypatch.setattr(system_module, "_self_container_id", None)
    # No pinned identity → never raises, whatever the target.
    assert system_module.guard_not_self(_fake_container("abc123")) is None


def test_guard_not_self_allows_other_container(monkeypatch):
    monkeypatch.setattr(system_module, "_self_container_id", "self-full-id")
    assert system_module.guard_not_self(_fake_container("other-id")) is None


def test_guard_not_self_blocks_own_container(monkeypatch):
    monkeypatch.setattr(system_module, "_self_container_id", "self-full-id")
    with pytest.raises(ToolRefusalError, match="own container"):
        system_module.guard_not_self(_fake_container("self-full-id", name="docker-mcp"))


def test_guard_not_self_override_env_bypasses(monkeypatch):
    monkeypatch.setattr(system_module, "_self_container_id", "self-full-id")
    monkeypatch.setenv("DOCKER_MCP_SERVER_ALLOW_SELF_TERMINATE", "1")
    assert system_module.guard_not_self(_fake_container("self-full-id")) is None


# ---------- _detect_self_container_id ----------


def test_detect_self_container_id_from_hostname(monkeypatch):
    monkeypatch.setenv("HOSTNAME", "deadbeef1234")
    mock_client = MagicMock()
    mock_client.containers.get.return_value = types.SimpleNamespace(id="deadbeef1234fullid")
    assert system_module._detect_self_container_id(mock_client) == "deadbeef1234fullid"
    mock_client.containers.get.assert_called_once_with("deadbeef1234")


def test_detect_self_container_id_none_when_lookup_fails(monkeypatch):
    monkeypatch.setenv("HOSTNAME", "deadbeef1234")
    mock_client = MagicMock()
    mock_client.containers.get.side_effect = DockerException("not found")
    assert system_module._detect_self_container_id(mock_client) is None


def test_detect_self_container_id_reads_etc_hostname_when_env_unset(monkeypatch):
    # HOSTNAME unset (e.g. --hostname not exported): fall back to /etc/hostname.
    monkeypatch.delenv("HOSTNAME", raising=False)
    fake_path = MagicMock()
    fake_path.read_text.return_value = "cafef00d5678\n"
    mock_client = MagicMock()
    mock_client.containers.get.return_value = types.SimpleNamespace(id="cafef00d5678fullid")
    with patch.object(system_module, "Path", return_value=fake_path):
        assert system_module._detect_self_container_id(mock_client) == "cafef00d5678fullid"
    mock_client.containers.get.assert_called_once_with("cafef00d5678")


def test_detect_self_container_id_none_when_no_hostname_anywhere(monkeypatch):
    monkeypatch.delenv("HOSTNAME", raising=False)
    fake_path = MagicMock()
    fake_path.read_text.side_effect = OSError("no /etc/hostname")
    with patch.object(system_module, "Path", return_value=fake_path):
        assert system_module._detect_self_container_id(MagicMock()) is None


# ---------- _self_host / _host_tag / _close_client_quietly ----------


def test_self_host_picks_first_local_transport(monkeypatch):
    _set_multi(monkeypatch, "prod=tcp://prod:2376, local=unix:///var/run/docker.sock")
    self_host = system_module._self_host()
    assert self_host is not None and self_host.label == "local"  # skips the remote tcp:// host


def test_self_host_none_when_all_remote(monkeypatch):
    _set_multi(monkeypatch, "a=tcp://a:2376, b=ssh://b")
    assert system_module._self_host() is None


def test_host_tag_annotates_ro_and_remote():
    assert system_module._host_tag(Host(label="prod", url="tcp://prod:2376", read_only=True)) == "prod (ro, remote)"
    assert system_module._host_tag(Host(label="local", url="unix:///var/run/docker.sock")) == "local"
    assert system_module._host_tag(Host(label="def", url=None)) == "def"  # platform default counts as local


def test_host_tag_annotates_nd_when_not_also_ro():
    assert (
        system_module._host_tag(Host(label="prod", url="tcp://prod:2376", non_destructive=True)) == "prod (nd, remote)"
    )
    # (ro) wins the tag display too, since it's strictly stronger than (nd).
    assert (
        system_module._host_tag(Host(label="prod", url="tcp://prod:2376", read_only=True, non_destructive=True))
        == "prod (ro, remote)"
    )


def test_host_tag_annotates_a_redacted_host(monkeypatch):
    _set_multi(monkeypatch, "local=unix:///var/run/docker.sock, prod=tcp://prod:2376(ro,redact)")
    registry = _hosts_mod.registry()
    assert system_module._host_tag(registry["prod"]) == "prod (ro, redact, remote)"
    assert system_module._host_tag(registry["local"]) == "local"


def test_host_tag_annotates_every_host_under_the_global_redact_switch(monkeypatch):
    _set_multi(monkeypatch, "local=unix:///var/run/docker.sock, prod=tcp://prod:2376")
    monkeypatch.setattr(system_module.redaction_settings, "_global", True)
    assert system_module._host_tag(_hosts_mod.registry()["local"]) == "local (redact)"


def test_close_client_quietly_swallows_close_errors():
    client = MagicMock()
    client.close.side_effect = RuntimeError("already broken")
    system_module._close_client_quietly(client)  # must not raise
    client.close.assert_called_once()


# ---------- startup_preflight ----------


def test_startup_preflight_unreachable_prints_help_and_does_not_raise(monkeypatch, capsys):
    monkeypatch.setattr(system_module, "_self_container_id", None)
    monkeypatch.setattr(system_module, "in_container", lambda: False)
    monkeypatch.setattr(system_module, "_get_client", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no daemon")))
    system_module.startup_preflight()  # must not raise
    err = capsys.readouterr().err
    assert "cannot reach the Docker daemon" in err
    assert system_module._self_container_id is None


def test_startup_preflight_in_container_help_is_os_aware(monkeypatch, capsys):
    monkeypatch.setattr(system_module, "in_container", lambda: True)
    monkeypatch.setattr(system_module, "classify_host_kernel", lambda: "docker-desktop")
    monkeypatch.setattr(system_module, "_get_client", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no daemon")))
    system_module.startup_preflight()
    err = capsys.readouterr().err
    assert "Docker Desktop (macOS)" in err
    assert "docker.sock" in err


def test_startup_preflight_success_on_host_pins_nothing(monkeypatch, capsys):
    monkeypatch.setattr(system_module, "_self_container_id", None)
    monkeypatch.setattr(system_module, "in_container", lambda: False)
    mock_client = MagicMock()
    mock_client.ping.return_value = True
    mock_client.info.return_value = {"OperatingSystem": "Ubuntu 22.04", "SecurityOptions": []}
    monkeypatch.setattr(system_module, "_get_client", lambda *a, **k: mock_client)
    system_module.startup_preflight()
    assert system_module._self_container_id is None
    assert "connected to default host 'default' - Ubuntu 22.04" in capsys.readouterr().err


def test_startup_preflight_success_in_container_pins_self(monkeypatch, capsys):
    monkeypatch.setattr(system_module, "_self_container_id", None)
    monkeypatch.setattr(system_module, "_self_host_label", None)
    monkeypatch.setattr(system_module, "in_container", lambda: True)
    # Self-id is detected against the self host (first local-transport entry), pinned deterministically here.
    monkeypatch.setattr(system_module, "_self_host", lambda: Host("default", "unix:///var/run/docker.sock"))
    monkeypatch.setenv("HOSTNAME", "cafe1234")
    mock_client = MagicMock()
    mock_client.ping.return_value = True
    mock_client.containers.get.return_value = types.SimpleNamespace(id="cafe1234fullid")
    mock_client.info.return_value = {
        "OperatingSystem": "Docker Desktop",
        "SecurityOptions": ["name=seccomp", "name=rootless"],
    }
    monkeypatch.setattr(system_module, "_get_client", lambda *a, **k: mock_client)
    system_module.startup_preflight()
    assert system_module._self_container_id == "cafe1234fullid"
    assert system_module._self_host_label == "default"
    err = capsys.readouterr().err
    assert "(rootless)" in err
    assert "self-termination guard active" in err


def test_connection_help_ssh_endpoint_gives_ssh_specific_hints():
    help_text = system_module._connection_help(RuntimeError("boom"), Host("prod", "ssh://user@remote"))
    assert "ssh://" in help_text
    # The ssh branch must call out the paramiko-specific gotchas, not socket-mount advice.
    assert "known_hosts" in help_text
    assert "paramiko" in help_text
    # And it must not fall through to the unix-socket guidance.
    assert "docker.sock" not in help_text


def test_connection_help_non_ssh_endpoint_keeps_socket_guidance(monkeypatch):
    # Exercise the in-container branch so the socket-mount guidance is actually emitted — a non-ssh
    # endpoint must get the docker.sock hints, not the ssh-specific ones.
    monkeypatch.setattr(system_module, "in_container", lambda: True)
    monkeypatch.setattr(system_module, "classify_host_kernel", lambda: "linux")
    help_text = system_module._connection_help(RuntimeError("boom"), Host("local", "unix:///var/run/docker.sock"))
    assert "docker.sock" in help_text
    assert "known_hosts" not in help_text


def test_paramiko_is_available_for_ssh_transport():
    # The docker[ssh] extra must keep paramiko installed so ssh:// works via the pure-Python transport.
    import paramiko  # noqa: F401


def test_startup_preflight_scrubs_unresolved_docker_host(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "${user_config.docker_host}")
    monkeypatch.setattr(system_module, "in_container", lambda: False)
    mock_client = MagicMock()
    mock_client.ping.return_value = True
    mock_client.info.return_value = {"OperatingSystem": "Ubuntu 22.04", "SecurityOptions": []}
    monkeypatch.setattr(system_module, "_get_client", lambda *a, **k: mock_client)
    system_module.startup_preflight()
    assert "DOCKER_HOST" not in os.environ  # cleared before the daemon connection is attempted


def test_build_default_client_honors_docker_host(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://10.0.0.5:2375")
    sentinel = MagicMock()
    with (
        patch("docker_mcp.backend.system.docker.from_env", return_value=sentinel) as from_env,
        patch("docker_mcp.backend.system.docker.DockerClient") as ctor,
    ):
        assert system_module._build_default_client() is sentinel
    # DOCKER_HOST goes through from_env (which applies its TLS env). use_context=False keeps docker-py
    # >=7.2.0 from resolving a CLI context itself — redundant on this branch (an env-derived base_url
    # already short-circuits it) but asserted so the guarantee doesn't rest on that coincidence.
    from_env.assert_called_once_with(use_context=False)
    ctor.assert_not_called()


def test_build_default_client_uses_resolved_base_url(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    sentinel = MagicMock()
    with (
        patch("docker_mcp.backend.system.resolve_auto", return_value="unix:///x/docker.sock"),
        patch("docker_mcp.backend.system.docker.DockerClient", return_value=sentinel) as ctor,
    ):
        assert system_module._build_default_client() is sentinel
    ctor.assert_called_once_with(base_url="unix:///x/docker.sock")


def test_build_default_client_falls_back_to_from_env(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    sentinel = MagicMock()
    with (
        patch("docker_mcp.backend.system.resolve_auto", return_value=None),
        patch("docker_mcp.backend.system.docker.from_env", return_value=sentinel) as from_env,
    ):
        assert system_module._build_default_client() is sentinel
    # This is the branch that actually needed the pin: no DOCKER_HOST and nothing from resolve_auto,
    # so docker-py >=7.2.0 would otherwise resolve the active CLI context here — re-deciding the host
    # at client-build time, which is exactly what pinning resolution at load() exists to prevent.
    from_env.assert_called_once_with(use_context=False)


def test_build_default_client_keeps_the_context_pin_when_it_rewrites_the_url(monkeypatch):
    # The one branch where the pin travels alongside another kwarg: an ssh:// DOCKER_HOST rewritten by
    # the port fixup is passed via `environment=`, and use_context must survive that.
    monkeypatch.setenv("DOCKER_HOST", "ssh://bob@example.com")
    sentinel = MagicMock()
    with (
        patch("docker_mcp.backend.system._ensure_ssh_port", return_value="ssh://bob@example.com:22"),
        patch("docker_mcp.backend.system.docker.from_env", return_value=sentinel) as from_env,
    ):
        assert system_module._build_default_client() is sentinel
    kwargs = from_env.call_args.kwargs
    assert kwargs["use_context"] is False
    assert kwargs["environment"]["DOCKER_HOST"] == "ssh://bob@example.com:22"


def test_from_env_no_context_pins_the_kwarg_and_forwards_the_rest():
    # The single choke point every from_env call goes through, so the pin can't be forgotten at a new
    # call site. A caller must not be able to override it back on.
    sentinel = MagicMock()
    with patch("docker_mcp.backend.system.docker.from_env", return_value=sentinel) as from_env:
        assert system_module._from_env_no_context(timeout=7) is sentinel
    from_env.assert_called_once_with(use_context=False, timeout=7)


# ---------- multi-host: pool routing, per-host TLS, scoped close, host-aware self-guard ----------


def test_get_client_routes_to_named_host(monkeypatch):
    _set_multi(monkeypatch)
    system_module._clients.clear()
    sentinel = MagicMock()
    with patch("docker_mcp.backend.system._build_client", return_value=sentinel) as build:
        assert _get_client("prod") is sentinel
        assert _get_client("prod") is sentinel  # cached: built once
    build.assert_called_once()
    assert build.call_args.args[0].label == "prod"
    assert system_module._clients["prod"] is sentinel
    system_module._clients.clear()


def test_tls_from_dir_mutual_when_client_cert_present(tmp_path):
    for filename in ("ca.pem", "cert.pem", "key.pem"):
        (tmp_path / filename).write_text("x", encoding="utf-8")
    cfg = system_module._tls_from_dir(str(tmp_path))
    assert cfg.cert == (str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    assert cfg.ca_cert == str(tmp_path / "ca.pem")
    assert cfg.verify is True


def test_tls_from_dir_server_verify_only_without_client_cert(tmp_path):
    (tmp_path / "ca.pem").write_text("x", encoding="utf-8")  # ca only -> verify the daemon, no client cert
    cfg = system_module._tls_from_dir(str(tmp_path))
    assert cfg.cert is None
    assert cfg.ca_cert == str(tmp_path / "ca.pem")
    assert cfg.verify is True


def test_build_client_uses_per_host_cert_dir(monkeypatch):
    _set_multi(monkeypatch)
    host = Host("prod", "tcp://prod:2376", cert_dir="/certs/prod")
    sentinel, tls_obj = MagicMock(), MagicMock()
    with (
        patch("docker_mcp.backend.system._tls_from_dir", return_value=tls_obj) as tls,
        patch("docker_mcp.backend.system.docker.DockerClient", return_value=sentinel) as ctor,
    ):
        assert system_module._build_client(host) is sentinel
    tls.assert_called_once_with("/certs/prod")
    ctor.assert_called_once_with(base_url="tcp://prod:2376", tls=tls_obj)


def test_build_client_falls_back_to_global_tls_env(monkeypatch):
    _set_multi(monkeypatch)
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.setenv("DOCKER_CERT_PATH", "/global/certs")
    host = Host("prod", "tcp://prod:2376")  # no per-host cert dir
    sentinel, tls_obj = MagicMock(), MagicMock()
    with (
        patch("docker_mcp.backend.system._tls_from_dir", return_value=tls_obj) as tls,
        patch("docker_mcp.backend.system.docker.DockerClient", return_value=sentinel) as ctor,
    ):
        assert system_module._build_client(host) is sentinel
    tls.assert_called_once_with("/global/certs")
    ctor.assert_called_once_with(base_url="tcp://prod:2376", tls=tls_obj)


def test_build_client_plaintext_when_no_tls(monkeypatch):
    _set_multi(monkeypatch)
    monkeypatch.delenv("DOCKER_TLS_VERIFY", raising=False)
    host = Host("prod", "tcp://prod:2376")
    sentinel = MagicMock()
    with patch("docker_mcp.backend.system.docker.DockerClient", return_value=sentinel) as ctor:
        assert system_module._build_client(host) is sentinel
    ctor.assert_called_once_with(base_url="tcp://prod:2376")  # no tls kwarg


def test_close_one_host_leaves_others(monkeypatch):
    _set_multi(monkeypatch)
    local_client, prod_client = MagicMock(), MagicMock()
    system_module._clients.update({"local": local_client, "prod": prod_client})
    assert system_close(host="prod") is True
    prod_client.close.assert_called_once()
    local_client.close.assert_not_called()
    assert set(system_module._clients) == {"local"}
    system_module._clients.clear()


def test_guard_not_self_inert_on_a_non_self_host(monkeypatch):
    _set_multi(monkeypatch)  # self host is local; targeting prod can't be our own container
    monkeypatch.setattr(system_module, "_self_container_id", "self-full-id")
    monkeypatch.setattr(system_module, "_self_host_label", "local")
    assert system_module.guard_not_self(_fake_container("self-full-id"), host="prod") is None


def test_guard_not_self_enforced_on_the_self_host(monkeypatch):
    _set_multi(monkeypatch)
    monkeypatch.setattr(system_module, "_self_container_id", "self-full-id")
    monkeypatch.setattr(system_module, "_self_host_label", "local")
    with pytest.raises(ToolRefusalError, match="own container"):
        system_module.guard_not_self(_fake_container("self-full-id", name="mcp"), host="local")


def test_build_client_platform_default_ignores_ambient_docker_host(monkeypatch):
    # An explicit host (HOSTS set) that resolved to url=None must use the platform default, NOT read
    # the ambient DOCKER_HOST (which is ignored in multi-host mode) via from_env.
    _set_multi(monkeypatch)
    monkeypatch.setenv("DOCKER_HOST", "tcp://ambient:2375")
    monkeypatch.delenv("DOCKER_TLS_VERIFY", raising=False)
    sentinel = MagicMock()
    with (
        patch("docker_mcp.backend.system.docker.DockerClient", return_value=sentinel) as ctor,
        patch("docker_mcp.backend.system.docker.from_env") as from_env,
    ):
        assert system_module._build_client(Host("local", None)) is sentinel
    ctor.assert_called_once_with()  # no base_url -> platform socket/npipe; ambient DOCKER_HOST ignored
    from_env.assert_not_called()


# ---------- _ensure_ssh_port: work around docker-py hardcoding port 22 for a bare ssh:// URL ----------


def test_ensure_ssh_port_ignores_non_ssh_url():
    assert system_module._ensure_ssh_port("tcp://prod:2376") == "tcp://prod:2376"


def test_ensure_ssh_port_leaves_explicit_port_alone(monkeypatch):
    # An explicit port must win even if ~/.ssh/config also has one — no lookup should even be needed.
    monkeypatch.setattr(system_module, "parse_ssh_url", MagicMock(side_effect=AssertionError("should not be called")))
    assert system_module._ensure_ssh_port("ssh://bob@example.com:1234") == "ssh://bob@example.com:1234"


def test_ensure_ssh_port_leaves_malformed_port_for_docker_py_to_reject(monkeypatch):
    # A non-numeric port makes urlparse's .port property raise ValueError — must not propagate out of
    # this helper; leave the url untouched so docker-py's own validation is what surfaces the error.
    monkeypatch.setattr(system_module, "parse_ssh_url", MagicMock(side_effect=AssertionError("should not be called")))
    assert system_module._ensure_ssh_port("ssh://bob@example.com:abc") == "ssh://bob@example.com:abc"


def test_ensure_ssh_port_leaves_hostless_url_for_docker_py_to_reject(monkeypatch):
    # No hostname (e.g. "ssh://" or "ssh://@") makes the real parse_ssh_url raise ValueError — must
    # not propagate out of this helper; leave docker-py's own validation to reject the malformed url.
    monkeypatch.setattr("os.path.exists", lambda _path: False)  # no ~/.ssh/config lookup needed
    assert system_module._ensure_ssh_port("ssh://") == "ssh://"
    assert system_module._ensure_ssh_port("ssh://@") == "ssh://@"


def test_ensure_ssh_port_leaves_url_alone_when_ssh_config_port_is_malformed(tmp_path, monkeypatch):
    # A non-integer `Port` in ~/.ssh/config makes parse_ssh_url raise ValueError (int() failure) —
    # must not propagate out of this helper; leave docker-py's own validation to surface the error.
    config = tmp_path / "config"
    config.write_text("Host example.com\n    Port notanumber\n", encoding="utf-8")
    monkeypatch.setattr("os.path.expanduser", lambda p: str(config) if p == "~/.ssh/config" else p)
    assert system_module._ensure_ssh_port("ssh://bob@example.com") == "ssh://bob@example.com"


def test_ensure_ssh_port_splices_in_ssh_config_port(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.write_text("Host example.com\n    Port 1234\n", encoding="utf-8")
    monkeypatch.setattr("os.path.expanduser", lambda p: str(config) if p == "~/.ssh/config" else p)
    assert system_module._ensure_ssh_port("ssh://bob@example.com") == "ssh://bob@example.com:1234"


def test_ensure_ssh_port_unchanged_when_config_has_no_port(monkeypatch):
    monkeypatch.setattr("os.path.exists", lambda _path: False)  # no ~/.ssh/config at all
    assert system_module._ensure_ssh_port("ssh://bob@example.com") == "ssh://bob@example.com"


def test_build_default_client_splices_ssh_config_port_into_docker_host(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.write_text("Host example.com\n    Port 1234\n", encoding="utf-8")
    monkeypatch.setattr("os.path.expanduser", lambda p: str(config) if p == "~/.ssh/config" else p)
    monkeypatch.setenv("DOCKER_HOST", "ssh://bob@example.com")
    sentinel = MagicMock()
    with patch("docker_mcp.backend.system.docker.from_env", return_value=sentinel) as from_env:
        assert system_module._build_default_client() is sentinel
    assert from_env.call_args.kwargs["environment"]["DOCKER_HOST"] == "ssh://bob@example.com:1234"


def test_build_client_splices_ssh_config_port_for_multi_host_ssh_entry(tmp_path, monkeypatch):
    _set_multi(monkeypatch)
    config = tmp_path / "config"
    config.write_text("Host example.com\n    Port 1234\n", encoding="utf-8")
    monkeypatch.setattr("os.path.expanduser", lambda p: str(config) if p == "~/.ssh/config" else p)
    host = Host("remote", "ssh://bob@example.com")
    sentinel = MagicMock()
    with patch("docker_mcp.backend.system.docker.DockerClient", return_value=sentinel) as ctor:
        assert system_module._build_client(host) is sentinel
    ctor.assert_called_once_with(base_url="ssh://bob@example.com:1234")


# ---------- the SSH adapter: every address tried, the host key checked by name ----------


def _adapter_with(params: dict) -> tuple:
    """A `_FamilyFallbackSSHAdapter` that has not connected, with `ssh_params` and a mock paramiko client."""
    adapter = object.__new__(system_module._FamilyFallbackSSHAdapter)
    adapter.ssh_client = MagicMock()
    adapter.__dict__["ssh_params"] = params  # set by docker-py's own setup, which the stubs do not declare
    return adapter, adapter.ssh_client


def test_the_ssh_adapter_connects_through_the_answering_address_and_checks_the_key_by_name(monkeypatch):
    # The IPv6 address of a host can be black-holed while IPv4 answers.  The socket goes to whichever
    # answers; paramiko is still given the hostname, which is what it looks up in known_hosts, so a host
    # listed only by name (or with a stale entry for its address) is verified as ssh would verify it.
    sock = MagicMock()
    probe = MagicMock(return_value=sock)
    monkeypatch.setattr(system_module, "connect_socket_with_family_fallback", probe)
    adapter, client = _adapter_with({"hostname": "example.com", "port": 2222, "username": "bob"})
    adapter._connect()
    probe.assert_called_once_with("example.com", 2222, system_module._CONNECT_TIMEOUT_CAP_SECONDS)
    client.connect.assert_called_once_with(hostname="example.com", port=2222, username="bob", sock=sock)
    assert "sock" not in adapter.ssh_params  # a reconnect probes again rather than reusing a closed socket


def test_docker_py_still_builds_and_connects_its_ssh_adapter_the_way_the_subclass_relies_on(monkeypatch):
    # The subclass overrides docker-py's private `_connect` and reads `ssh_params`, which its constructor
    # sets and then connects through.  Built for real here, with only the network and the user's SSH files
    # kept out, so a docker-py release that renames either, or stops connecting in the constructor, fails
    # this rather than quietly bypassing the fallback.
    import paramiko

    calls = []
    monkeypatch.setattr(
        "os.path.expanduser", lambda path: "/nonexistent/ssh-config" if path == "~/.ssh/config" else path
    )
    monkeypatch.setattr(paramiko.SSHClient, "load_system_host_keys", lambda self: None)
    monkeypatch.setattr(paramiko.SSHClient, "connect", lambda self, **kwargs: calls.append(kwargs))
    sock = MagicMock()
    monkeypatch.setattr(system_module, "connect_socket_with_family_fallback", MagicMock(return_value=sock))
    adapter = system_module._FamilyFallbackSSHAdapter("ssh://bob@example.invalid:2222")
    assert calls == [{"hostname": "example.invalid", "port": 2222, "username": "bob", "sock": sock}]
    assert vars(adapter)["ssh_params"] == {"hostname": "example.invalid", "port": 2222, "username": "bob"}


def test_the_ssh_adapter_defaults_to_port_22(monkeypatch):
    probe = MagicMock(return_value=MagicMock())
    monkeypatch.setattr(system_module, "connect_socket_with_family_fallback", probe)
    adapter, _ = _adapter_with({"hostname": "example.com", "port": None, "username": "bob"})
    adapter._connect()
    probe.assert_called_once_with("example.com", 22, system_module._CONNECT_TIMEOUT_CAP_SECONDS)


def test_the_ssh_adapter_leaves_a_proxycommand_socket_alone(monkeypatch):
    probe = MagicMock(side_effect=AssertionError("must not probe when ~/.ssh/config gives a ProxyCommand"))
    monkeypatch.setattr(system_module, "connect_socket_with_family_fallback", probe)
    proxy = MagicMock()
    adapter, client = _adapter_with({"hostname": "example.com", "port": 22, "sock": proxy})
    adapter._connect()
    client.connect.assert_called_once_with(hostname="example.com", port=22, sock=proxy)


def test_the_ssh_adapter_reports_an_unreachable_host_as_the_connection_error_it_is(monkeypatch):
    monkeypatch.setattr(
        system_module, "connect_socket_with_family_fallback", MagicMock(side_effect=OSError("all failed"))
    )
    adapter, client = _adapter_with({"hostname": "example.com", "port": 22})
    with pytest.raises(OSError, match="all failed"):
        adapter._connect()
    client.connect.assert_not_called()


def _installed_adapter() -> type:
    import docker.api.client as docker_api_client

    return vars(docker_api_client)["SSHHTTPAdapter"]


def test_a_client_built_for_an_ssh_host_uses_the_adapter_and_the_url_keeps_the_hostname(monkeypatch):
    _set_multi(monkeypatch)
    monkeypatch.setattr(system_module, "_ensure_ssh_port", lambda url: url)
    seen = {}

    def fake_client(**kwargs):
        seen["adapter"] = _installed_adapter()
        seen["kwargs"] = kwargs
        return MagicMock()

    original = _installed_adapter()
    with patch("docker_mcp.backend.system.docker.DockerClient", side_effect=fake_client):
        system_module._build_client(Host("remote", "ssh://bob@example.com:2222"))
    assert seen["adapter"] is system_module._FamilyFallbackSSHAdapter
    assert seen["kwargs"] == {"base_url": "ssh://bob@example.com:2222"}
    assert _installed_adapter() is original  # restored once the client is built


def test_the_adapter_swap_is_undone_when_building_a_client_fails(monkeypatch):
    _set_multi(monkeypatch)
    original = _installed_adapter()
    with (
        patch("docker_mcp.backend.system.docker.DockerClient", side_effect=OSError("unreachable")),
        pytest.raises(OSError),
    ):
        system_module._build_client(Host("remote", "ssh://bob@example.com:2222"))
    assert _installed_adapter() is original


# ---------- system_wait ----------


def _helper_result(**extra):
    return {"until": "x", "met": True, "timed_out": False, "waited_seconds": 0.5, **extra}


@pytest.mark.parametrize(
    ("kind", "until", "module", "helper", "target_key"),
    [
        ("container", "healthy", "containers", "_wait_container", "container"),
        ("service", "running", "services", "_wait_service", "service"),
        ("node", "ready", "nodes", "_wait_node", "node"),
        ("stack", "converged", "stack", "_wait_stack", "stack"),
        ("compose", "exited", "compose", "_wait_compose", "project"),
    ],
)
def test_system_wait_dispatches_each_daemon_kind_with_the_default_poll(kind, until, module, helper, target_key):
    reading = _helper_result(**{target_key: "t"}, state="s")
    with patch(f"docker_mcp.backend.{module}.{helper}", return_value=reading) as h:
        result = system_module.system_wait(kind=kind, target="t", until=until, host="h")
    args = h.call_args
    assert args.args[:4] == ("t", until, 600.0, 2.0)
    assert args.kwargs["host"] == "h"
    assert result == {
        "kind": kind,
        "target": "t",
        "until": until,
        "met": True,
        "timed_out": False,
        "waited_seconds": 0.5,
        # The helper's own name for the target and the shared fields are not repeated in `detail`.
        "detail": {"state": "s"},
    }


def test_system_wait_passes_each_kinds_own_options_through():
    with patch("docker_mcp.backend.containers._wait_container", return_value=_helper_result()) as container:
        system_module.system_wait(kind="container", target="c", until="log-match", pattern="ready", regex=True)
    assert container.call_args.kwargs == {"pattern": "ready", "regex": True, "host": None}
    with patch("docker_mcp.backend.services._wait_service", return_value=_helper_result()) as service:
        system_module.system_wait(kind="service", target="s", until="running", replicas=3, poll_interval=0.5)
    assert service.call_args.args[3] == 0.5
    assert service.call_args.kwargs["replicas"] == 3
    with patch("docker_mcp.backend.compose._wait_compose", return_value=_helper_result()) as compose:
        system_module.system_wait(kind="compose", target="app", until="running", services=["web"])
    assert compose.call_args.kwargs["services"] == ["web"]


@pytest.mark.parametrize(
    ("target", "repository", "tag"),
    [
        ("alpine:3.20", "alpine", "3.20"),
        ("ghcr.io/org/app:1.2", "ghcr.io/org/app", "1.2"),
        # A registry port is not a tag: only a colon after the last slash is.
        ("localhost:5000/app:dev", "localhost:5000/app", "dev"),
    ],
)
def test_system_wait_registry_tag_splits_the_target_and_polls_more_slowly(target, repository, tag):
    result_value = {"repository": repository, "tag": tag, "met": True, "timed_out": False, "waited_seconds": 1.0}
    with patch("docker_mcp.backend.registry._wait_registry_tag", return_value=result_value) as h:
        result = system_module.system_wait(
            kind="registry_tag", target=target, until="present", username="u", password="p", limit=50
        )
    assert h.call_args.args == (repository, tag, 600.0, 5.0)
    assert h.call_args.kwargs == {"username": "u", "password": "p", "limit": 50}
    assert result["detail"] == {}


@pytest.mark.parametrize("target", ["alpine", "localhost:5000/app", "alpine@sha256:" + "a" * 64])
def test_system_wait_registry_tag_needs_a_tag_not_a_digest(target):
    with (
        patch("docker_mcp.backend.registry._wait_registry_tag") as h,
        pytest.raises(ToolInputError, match="repository:tag"),
    ):
        system_module.system_wait(kind="registry_tag", target=target, until="present")
    h.assert_not_called()


@pytest.mark.parametrize(
    ("call", "message"),
    [
        ({"kind": "container", "until": "running"}, "waits until one of"),
        ({"kind": "stack", "until": "healthy"}, "waits until one of"),
        ({"kind": "container", "until": "healthy", "pattern": "x"}, "does not take \\['pattern'\\]"),
        ({"kind": "container", "until": "healthy", "regex": True}, "does not take \\['regex'\\]"),
        ({"kind": "service", "until": "update-converged", "replicas": 2}, "does not take \\['replicas'\\]"),
        ({"kind": "node", "until": "ready", "services": ["web"]}, "does not take \\['services'\\]"),
        ({"kind": "stack", "until": "removed", "username": "u", "password": "p"}, "\\['username', 'password'\\]"),
        ({"kind": "compose", "until": "running", "limit": 5}, "does not take \\['limit'\\]"),
        ({"kind": "registry_tag", "until": "present", "host": "h"}, "does not take \\['host'\\]"),
        ({"kind": "container", "until": "log-match"}, "needs `pattern`"),
        ({"kind": "container", "until": "not-running", "timeout_seconds": float("nan")}, "timeout_seconds must be"),
        ({"kind": "container", "until": "not-running", "timeout_seconds": float("inf")}, "timeout_seconds must be"),
        ({"kind": "service", "until": "running", "timeout_seconds": 2**31}, "timeout_seconds must be"),
        ({"kind": "stack", "until": "converged", "poll_interval": float("nan")}, "poll_interval must be"),
    ],
)
def test_system_wait_refuses_what_does_not_belong_to_the_kind_before_waiting(call, message):
    call.setdefault("target", "alpine:1")
    helpers = [
        "docker_mcp.backend.containers._wait_container",
        "docker_mcp.backend.services._wait_service",
        "docker_mcp.backend.nodes._wait_node",
        "docker_mcp.backend.stack._wait_stack",
        "docker_mcp.backend.compose._wait_compose",
        "docker_mcp.backend.registry._wait_registry_tag",
    ]
    patches = [patch(h) for h in helpers]
    mocks = [p.start() for p in patches]
    try:
        with pytest.raises(ToolInputError, match=message):
            system_module.system_wait(**call)
    finally:
        for p in patches:
            p.stop()
    assert not any(m.called for m in mocks)


def test_system_wait_has_no_ceiling_short_of_what_a_socket_can_hold():
    # The owner chose no upper limit on the wait; only values a socket timeout cannot represent are refused.
    reading = {"met": True, "timed_out": False, "waited_seconds": 0.0}
    with patch("docker_mcp.backend.containers._wait_container", return_value=reading) as helper:
        system_module.system_wait(
            kind="container", target="web", until="not-running", timeout_seconds=system_module._MAX_WAIT_SECONDS
        )
    assert helper.call_args.args[2] == system_module._MAX_WAIT_SECONDS


def test_system_wait_refuses_a_kind_whose_domain_is_disabled(monkeypatch):
    monkeypatch.setattr(system_tools, "_WAIT_ENABLED", ("container",))
    with pytest.raises(ToolInputError, match="enabled kinds: \\['container'\\]"):
        system_tools._fit_to_enabled_kinds(system_module.system_wait)(kind="stack", target="shop", until="removed")


def test_system_wait_bad_until_is_refused_on_the_wire(on_the_wire):
    from mcp.server.mcpserver.exceptions import ToolError

    with pytest.raises(ToolError, match="waits until one of"):
        on_the_wire("system_wait", {"kind": "node", "target": "n1", "until": "healthy"})


def _fitted(monkeypatch, enabled, stub):
    monkeypatch.setattr(system_tools, "_WAIT_ENABLED", enabled)
    return system_tools._fit_to_enabled_kinds(stub)


def test_fit_to_enabled_kinds_drops_a_disabled_kinds_lines_args_and_parameters(monkeypatch):
    def stub(kind, pattern=None, regex=False, username=None, password=None, limit=1000, poll_interval=None):
        """
        Hand-tuned summary.

        Lead.

        - container: one
          continued
        - registry_tag: two
          continued
        Not a continuation: it is not indented past the bullet.

        Args:
            poll_interval: shared
            pattern: container only
                continued
            username: registry only
            limit: registry only
                continued

        Returns:
            dict: the result
        """

    fitted = _fitted(monkeypatch, ("container",), stub)
    lines = [line.strip() for line in (fitted.__doc__ or "").splitlines() if line.strip()]
    assert lines == [
        "Wait until a container exits or is healthy.",
        "Lead.",
        "- container: one",
        "continued",
        "Not a continuation: it is not indented past the bullet.",
        "Args:",
        "poll_interval: shared",
        "pattern: container only",
        "continued",
        "Returns:",
        "dict: the result",
    ]
    assert list(inspect.signature(fitted).parameters) == ["kind", "pattern", "regex", "poll_interval"]


def test_fit_to_enabled_kinds_changes_nothing_with_every_kind_enabled(monkeypatch):
    def stub(kind, username=None):
        """Hand-tuned summary.

        - registry_tag: kept
        """

    before = stub.__doc__
    fitted = _fitted(monkeypatch, tuple(system_module._WAIT_KINDS), stub)
    assert fitted.__doc__ == before
    assert list(inspect.signature(fitted).parameters) == ["kind", "username"]


def test_system_wait_description_fits_what_claude_code_shows():
    import asyncio

    from docker_mcp.server import mcp

    tool = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "system_wait")
    assert len((tool.description or "").encode("utf-16-le")) // 2 <= 2048


def test_startup_preflight_prints_each_configuration_warning_even_when_the_daemon_is_down(capsys):
    warnings = ["DOCKER_MCP_SERVER_DISABLE names 'swram', ...", "host 'prod' is redacted without ro ..."]
    with patch.object(system_module, "_get_client", side_effect=DockerException("connection refused")):
        system_module.startup_preflight(warnings)
    lines = capsys.readouterr().err.splitlines()
    assert lines[:2] == [f"docker-mcp-server: WARNING: {w}" for w in warnings]


def test_startup_preflight_prints_no_warning_for_a_sound_configuration(capsys):
    with patch.object(system_module, "_get_client", side_effect=DockerException("connection refused")):
        system_module.startup_preflight([])
    assert "WARNING" not in capsys.readouterr().err


# Tools allowed a parameter that makes them wait, each with its reason. Anything else that grows one fails.
_BLOCKING_OPTION_EXCEPTIONS: dict[str, set[str]] = {}


def test_no_registered_tool_keeps_an_option_that_makes_it_wait():
    # Waiting is system_wait's job alone: an action tool returns once its work is started. Derived from the
    # registry rather than a list, so a new tool that grows `detach=`, `wait=` or `remove=` fails here too.
    # `rm` is not checked: image_build's `rm` removes intermediate build containers and waits for nothing.
    from docker_mcp.server import _tool_registry

    offenders = {
        record.name: blocking
        for record in _tool_registry.values()
        if record.name != "system_wait"
        and (
            blocking := {"detach", "wait", "remove"}
            & set(record.params) - _BLOCKING_OPTION_EXCEPTIONS.get(record.name, set())
        )
    }
    assert offenders == {}


def test_only_the_client_builders_construct_a_docker_py_client():
    # The SSH adapter is swapped in only while `_build_client` runs, so a docker-py client built anywhere
    # else would bypass the address fallback's hostname check, and could pick up the swapped adapter.
    import ast
    from pathlib import Path

    allowed = {
        ("system.py", "_build_client"),
        ("system.py", "_build_default_client"),
        ("system.py", "_from_env_no_context"),
    }
    found = []
    for path in Path(system_module.__file__).resolve().parents[1].rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]:
            for call in [n for n in ast.walk(function) if isinstance(n, ast.Call)]:
                name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "")
                if name in {"DockerClient", "APIClient", "from_env"}:
                    found.append((path.name, function.name))
    assert found and set(found) <= allowed, sorted(set(found) - allowed)
