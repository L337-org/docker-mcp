import inspect
from unittest.mock import MagicMock, patch

from docker_mcp.backend.networks import (
    network_connect,
    network_create,
    network_disconnect,
    network_inspect,
    network_list,
    network_prune,
    network_remove,
)


def _patch():
    return patch("docker_mcp.backend.networks._get_client")


def test_network_create():
    network = MagicMock()
    network.attrs = {"Id": "net1"}
    with _patch() as mock_client:
        mock_client.return_value.networks.create.return_value = network
        result = network_create("mynet", driver="bridge", labels={"a": "b"})
    assert result == {"Id": "net1"}
    args, kwargs = mock_client.return_value.networks.create.call_args
    assert args == ("mynet",)
    assert kwargs["driver"] == "bridge"
    # caller label preserved alongside the provenance stamp (on by default)
    assert kwargs["labels"]["a"] == "b"
    assert kwargs["labels"]["docker-mcp-server.managed"] == "true"


def test_network_create_does_not_forward_the_removed_check_duplicate_field():
    # The Engine dropped `CheckDuplicate` from NetworkCreateRequest at API v1.44 and now always
    # rejects a duplicate name, but docker-py still puts the key in the request body unconditionally.
    # Forwarding it advertised an opt-out no current daemon honors, so the parameter is gone -
    # guard both that we stop sending it and that the tool no longer accepts it.
    network = MagicMock()
    network.attrs = {"Id": "net1"}
    with _patch() as mock_client:
        mock_client.return_value.networks.create.return_value = network
        network_create("mynet")
    assert "check_duplicate" not in mock_client.return_value.networks.create.call_args.kwargs
    assert "check_duplicate" not in inspect.signature(network_create).parameters


def test_network_inspect():
    network = MagicMock()
    network.attrs = {"Id": "net1"}
    with _patch() as mock_client:
        mock_client.return_value.networks.get.return_value = network
        assert network_inspect("mynet") == {"Id": "net1"}


def test_network_inspect_omits_verbose_and_scope_unless_asked():
    # docker-py checks each of these on `is not None` (verbose was introduced at API v1.28, scope
    # at v1.31), so a non-None value is what raises InvalidVersion. Dropping the None defaults keeps
    # the plain inspect clear of both guards, and pins that `verbose` never regresses to a plain
    # `bool = False` default - that False would trip the v1.28 guard on a daemon this call has
    # always worked on.
    network = MagicMock()
    network.attrs = {"Id": "net1"}
    with _patch() as mock_client:
        mock_client.return_value.networks.get.return_value = network
        network_inspect("mynet")
    kwargs = mock_client.return_value.networks.get.call_args.kwargs
    assert "verbose" not in kwargs
    assert "scope" not in kwargs


def test_network_inspect_forwards_verbose_and_scope():
    network = MagicMock()
    network.attrs = {"Id": "net1", "Services": {"web": {"Tasks": []}}}
    with _patch() as mock_client:
        mock_client.return_value.networks.get.return_value = network
        result = network_inspect("mynet", verbose=True, scope="swarm")
    kwargs = mock_client.return_value.networks.get.call_args.kwargs
    assert kwargs["verbose"] is True
    assert kwargs["scope"] == "swarm"
    assert "Services" in result


def test_network_list():
    network = MagicMock()
    network.attrs = {"Id": "net1"}
    with _patch() as mock_client:
        mock_client.return_value.networks.list.return_value = [network]
        result = network_list(filters={"driver": "bridge"})
    assert result == [{"Id": "net1"}]
    kwargs = mock_client.return_value.networks.list.call_args.kwargs
    assert kwargs["filters"] == {"driver": "bridge"}


def test_network_list_leaves_out_the_containers_the_list_call_never_fills():
    # The Engine's list call returns `Containers` empty even with containers attached.
    network = MagicMock(attrs={"Name": "appnet", "Containers": {}})
    with _patch() as mock_client:
        mock_client.return_value.networks.list.return_value = [network]
        assert network_list() == [{"Name": "appnet"}]


def test_network_list_greedy_keeps_the_containers():
    network = MagicMock(attrs={"Name": "appnet", "Containers": {"abc": {"Name": "web"}}})
    with _patch() as mock_client:
        mock_client.return_value.networks.list.return_value = [network]
        assert network_list(greedy=True) == [{"Name": "appnet", "Containers": {"abc": {"Name": "web"}}}]


def test_list_networks_managed_only_injects_label_filter():
    with _patch() as mock_client:
        mock_client.return_value.networks.list.return_value = []
        network_list(managed_only=True, filters={"driver": "bridge"})
    kwargs = mock_client.return_value.networks.list.call_args.kwargs
    assert kwargs["filters"]["driver"] == "bridge"
    assert kwargs["filters"]["label"] == "docker-mcp-server.managed=true"


def test_network_prune():
    with _patch() as mock_client:
        mock_client.return_value.networks.prune.return_value = {"NetworksDeleted": ["net1"]}
        assert network_prune() == {"NetworksDeleted": ["net1"]}


def test_network_remove():
    network = MagicMock()
    with _patch() as mock_client:
        mock_client.return_value.networks.get.return_value = network
        assert network_remove("mynet") is True
    network.remove.assert_called_once()


def test_network_connect():
    network = MagicMock()
    with _patch() as mock_client:
        mock_client.return_value.networks.get.return_value = network
        assert network_connect("mynet", "web", aliases=["api"]) is True
    network.connect.assert_called_once_with(
        "web",
        aliases=["api"],
        links=None,
        ipv4_address=None,
        ipv6_address=None,
        link_local_ips=None,
        driver_opt=None,
        mac_address=None,
    )


def test_network_connect_forwards_mac_address():
    network = MagicMock()
    with _patch() as mock_client:
        mock_client.return_value.networks.get.return_value = network
        assert network_connect("mynet", "web", mac_address="02:42:ac:11:00:04") is True
    # assert_called_once_with, not call_args: pins the call count too, so this cannot pass if the
    # tool ever connects more than once.
    network.connect.assert_called_once_with(
        "web",
        aliases=None,
        links=None,
        ipv4_address=None,
        ipv6_address=None,
        link_local_ips=None,
        driver_opt=None,
        mac_address="02:42:ac:11:00:04",
    )


def test_network_disconnect():
    network = MagicMock()
    with _patch() as mock_client:
        mock_client.return_value.networks.get.return_value = network
        assert network_disconnect("mynet", "web", force=True) is True
    network.disconnect.assert_called_once_with("web", force=True)
