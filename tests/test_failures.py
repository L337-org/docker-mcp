"""Wording a failure for the client."""

import pytest
import requests.exceptions
import urllib3.exceptions
from docker.errors import APIError, DockerException, InvalidArgument, NotFound, NullResource

from docker_mcp._failures import explain
from docker_mcp.exceptions import CapabilityError, RemoteFailureError, ToolInputError, ToolRefusalError


@pytest.mark.parametrize(
    ("failure", "step"),
    [
        (NotFound("no such thing"), "LIST THEM"),
        (APIError("conflict"), "Correct the call"),
        (NullResource("Resource ID was not provided"), "Resource ID was not provided"),
        (InvalidArgument("since must be positive"), "since must be positive"),
        (DockerException("refused"), "Check that Docker is running"),
        (requests.exceptions.ConnectionError("aborted"), "Check that Docker is running"),
        (urllib3.exceptions.ProtocolError("aborted"), "Check that Docker is running"),
        (RemoteFailureError("exit 1"), "Try again if"),
        (CapabilityError("no plugin"), "will not help"),
        (ToolRefusalError("no"), "will not help"),
        (ToolInputError("`x` must be y."), "`x` must be y."),
    ],
)
def test_every_kind_of_failure_says_what_to_do_next(failure, step):
    message = explain(failure, not_found="LIST THEM.")
    assert step in message
    assert ".." not in message
    assert ("Docker is running" in message) is ("Docker is running" in step)


def test_the_request_docker_py_made_is_not_shown():
    lost = "HTTPConnectionPool(host='10.0.0.1', port=2375): Max retries exceeded with url: /v1.51/x?all=1 (refused)"
    assert "Max retries exceeded (refused)" in explain(requests.exceptions.ConnectionError(lost))
    for text in (
        '404 Client Error for http+docker://localhost/v1.51/containers/x/json: Not Found ("No such container: x")',
        '404 Client Error: Not Found for url: http://10.0.0.1:2375/v1.51/containers/x/json ("No such container: x")',
    ):
        assert explain(NotFound(text)).startswith('404 Client Error: Not Found ("No such container: x")')
