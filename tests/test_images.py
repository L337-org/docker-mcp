import inspect
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import APIError
from mcp.server.mcpserver.exceptions import ToolError

from docker_mcp.exceptions import RemoteFailureError, ToolInputError
from docker_mcp.tools.images import (
    image_build,
    image_history,
    image_import,
    image_inspect,
    image_list,
    image_load,
    image_prune,
    image_pull,
    image_push,
    image_registry_data,
    image_remove,
    image_save,
    image_search,
    image_tag,
)


def _patch():
    return patch("docker_mcp.tools.images._get_client")


def test_image_build():
    image = MagicMock()
    image.attrs = {"Id": "img1"}
    with _patch() as mock_client:
        mock_client.return_value.images.build.return_value = (image, iter([]))
        result = image_build(path=".", tag="myapp:latest")
    assert result == {"Id": "img1"}
    kwargs = mock_client.return_value.images.build.call_args.kwargs
    assert kwargs["path"] == "."
    assert kwargs["tag"] == "myapp:latest"
    assert kwargs["rm"] is True


def test_image_inspect():
    image = MagicMock()
    image.attrs = {"Id": "img1"}
    with _patch() as mock_client:
        mock_client.return_value.images.get.return_value = image
        assert image_inspect("nginx") == {"Id": "img1"}


def test_image_registry_data():
    data = MagicMock()
    data.attrs = {"Descriptor": {"digest": "sha256:abc"}}
    with _patch() as mock_client:
        mock_client.return_value.images.get_registry_data.return_value = data
        result = image_registry_data("nginx")
    assert result == {"Descriptor": {"digest": "sha256:abc"}}


def test_image_list_returns_the_daemons_list_entries_without_inspecting():
    # The shape `GET /images/json` returns (Engine API `ImageSummary`), as `APIClient.images` passes it on.
    summary = {"Id": "sha256:img1", "RepoTags": ["alpine:3"], "Size": 8_000_000, "Containers": -1}
    with _patch() as mock_client:
        mock_client.return_value.api.images.return_value = [summary]
        assert image_list(repository="alpine", filters={"dangling": False}) == [summary]
    mock_client.return_value.api.images.assert_called_once_with(name="alpine", all=False, filters={"dangling": False})
    mock_client.return_value.images.list.assert_not_called()


def test_image_list_verbose_returns_full_inspect_payloads():
    image = MagicMock()
    image.attrs = {"Id": "img1", "Config": {"Env": ["PATH=/bin"]}}
    with _patch() as mock_client:
        mock_client.return_value.images.list.return_value = [image]
        assert image_list(all=True, verbose=True) == [image.attrs]
    mock_client.return_value.images.list.assert_called_once_with(name=None, all=True, filters=None)
    mock_client.return_value.api.images.assert_not_called()


def test_pull_image_single():
    image = MagicMock()
    image.attrs = {"Id": "img1"}
    with _patch() as mock_client:
        mock_client.return_value.images.pull.return_value = image
        assert image_pull("nginx", tag="latest") == {"Id": "img1"}
    # auth_config reaches docker-py even unset, where None means "use the cached credentials"
    mock_client.return_value.images.pull.assert_called_once_with(
        "nginx", tag="latest", all_tags=False, platform=None, auth_config=None
    )


def test_pull_image_forwards_auth_config():
    image = MagicMock()
    image.attrs = {"Id": "img1"}
    with _patch() as mock_client:
        mock_client.return_value.images.pull.return_value = image
        assert image_pull("private/app", auth_config={"username": "u", "password": "p"}) == {"Id": "img1"}
    # assert_called_once_with, not call_args: pins the call count too, so this cannot pass if the
    # tool ever pulls more than once.
    mock_client.return_value.images.pull.assert_called_once_with(
        "private/app", tag=None, all_tags=False, platform=None, auth_config={"username": "u", "password": "p"}
    )


def test_pull_image_all_tags():
    image1 = MagicMock()
    image1.attrs = {"Id": "1"}
    image2 = MagicMock()
    image2.attrs = {"Id": "2"}
    with _patch() as mock_client:
        mock_client.return_value.images.pull.return_value = [image1, image2]
        assert image_pull("nginx", all_tags=True) == [{"Id": "1"}, {"Id": "2"}]


def test_image_push():
    with _patch() as mock_client:
        mock_client.return_value.images.push.return_value = b"pushed\n"
        assert image_push("myrepo", tag="v1") == "pushed\n"


def test_image_push_raises_the_daemon_s_error_from_inside_the_stream(on_the_wire):
    # The shape a refused push really returns: progress records, then the error as a record.
    stream = (
        b'{"status":"The push refers to repository [docker.io/library/myrepo]"}\n'
        b'{"errorDetail":{"message":"tag does not exist: myrepo:v9"},"error":"tag does not exist: myrepo:v9"}\n'
    )
    with _patch() as mock_client:
        mock_client.return_value.images.push.return_value = stream
        with pytest.raises(ToolError, match=r"Pushing 'myrepo:v9' failed: tag does not exist: myrepo:v9"):
            on_the_wire("image_push", {"repository": "myrepo", "tag": "v9"})


def test_image_remove():
    with _patch() as mock_client:
        assert image_remove("nginx", force=True) is True
    mock_client.return_value.images.remove.assert_called_once_with(image="nginx", force=True, noprune=False)


def test_image_search():
    with _patch() as mock_client:
        mock_client.return_value.images.search.return_value = [{"name": "nginx"}]
        assert image_search("nginx", limit=10) == [{"name": "nginx"}]
    mock_client.return_value.images.search.assert_called_once_with(term="nginx", limit=10)


def test_image_prune():
    with _patch() as mock_client:
        mock_client.return_value.images.prune.return_value = {"SpaceReclaimed": 200}
        assert image_prune() == {"SpaceReclaimed": 200}


@pytest.mark.parametrize(
    "dockerfile",
    ["/etc/passwd", "../secrets/Dockerfile", "sub/../../Dockerfile", "{ctx}/../Dockerfile"],
)
def test_image_build_refuses_a_dockerfile_outside_the_context(tmp_path, dockerfile):
    # docker-py would read it from the server host and send it to the daemon.
    context = tmp_path / "ctx"
    context.mkdir()
    with _patch() as mock_client, pytest.raises(ToolInputError, match="outside the build context"):
        image_build(path=str(context), dockerfile=dockerfile.format(ctx=context))
    mock_client.return_value.images.build.assert_not_called()


@pytest.mark.parametrize(
    "dockerfile", ["Dockerfile", "docker/Dockerfile.prod", "sub/../Dockerfile", "{ctx}/Dockerfile"]
)
def test_image_build_passes_a_dockerfile_inside_the_context(tmp_path, dockerfile):
    context = tmp_path / "ctx"
    context.mkdir()
    image = MagicMock()
    image.attrs = {"Id": "img1"}
    with _patch() as mock_client:
        mock_client.return_value.images.build.return_value = (image, iter([]))
        image_build(path=str(context), dockerfile=dockerfile.format(ctx=context))
    assert mock_client.return_value.images.build.call_args.kwargs["dockerfile"] == dockerfile.format(ctx=context)


def test_image_prune_leaves_the_build_cache_alone_by_default():
    with _patch() as mock_client:
        mock_client.return_value.images.prune.return_value = {"SpaceReclaimed": 200}
        assert image_prune() == {"SpaceReclaimed": 200}
    assert not mock_client.return_value.images.prune_builds.called


def test_image_prune_with_build_cache_prunes_both_and_reports_each():
    with _patch() as mock_client:
        client = mock_client.return_value
        client.images.prune.return_value = {"ImagesDeleted": [], "SpaceReclaimed": 200}
        client.images.prune_builds.return_value = {"CachesDeleted": ["c1"], "SpaceReclaimed": 900}
        result = image_prune(filters={"until": "24h"}, build_cache=True)
    assert result == {
        "ImagesDeleted": [],
        "SpaceReclaimed": 200,
        "BuildCache": {"CachesDeleted": ["c1"], "SpaceReclaimed": 900},
    }
    client.images.prune.assert_called_once_with(filters={"until": "24h"})
    # No arguments: they are all version-gated, image filters mean nothing to the cache, and
    # `keep_storage` is the deprecated name an Engine may ignore, which would prune past a floor.
    client.images.prune_builds.assert_called_once_with()
    # The high-level collection method is the public path; the low-level APIClient one is not used.
    assert not client.api.prune_builds.called


def test_image_prune_stops_before_images_when_the_build_cache_prune_fails():
    with _patch() as mock_client:
        client = mock_client.return_value
        client.images.prune_builds.side_effect = APIError("cache prune refused")
        with pytest.raises(APIError):
            image_prune(build_cache=True)
    assert not client.images.prune.called


def test_image_prune_reports_the_cache_already_pruned_when_the_image_prune_fails():
    # The cache is gone by then, so the error has to say so rather than look like nothing happened.
    with _patch() as mock_client:
        client = mock_client.return_value
        client.images.prune_builds.return_value = {"CachesDeleted": [], "SpaceReclaimed": 900}
        client.images.prune.side_effect = APIError("image prune refused")
        with pytest.raises(RemoteFailureError, match=r"build cache was already pruned \(900 bytes"):
            image_prune(build_cache=True)


def test_image_load():
    image = MagicMock()
    image.attrs = {"Id": "img1"}
    with _patch() as mock_client:
        mock_client.return_value.images.load.return_value = [image]
        assert image_load(b"tarbytes") == [{"Id": "img1"}]


def test_image_import_from_data_forwards_repository_tag_and_changes():
    with _patch() as mock_client:
        api = mock_client.return_value.api
        api.import_image_from_data.return_value = '{"status":"sha256:abc"}'
        result = image_import(data=b"rootfs", repository="myorg/rootfs", tag="v1", changes=["CMD /bin/sh"])
    assert result == '{"status":"sha256:abc"}'
    api.import_image_from_data.assert_called_once_with(
        b"rootfs", repository="myorg/rootfs", tag="v1", changes=["CMD /bin/sh"]
    )


@pytest.mark.parametrize("repository", ["myorg/rootfs:v1", "localhost:5000/rootfs:v1"])
def test_image_import_refuses_a_tag_that_would_replace_the_one_in_repository(repository):
    # The Engine applies `tag` over a tag already in `repository`, silently.
    with _patch() as mock_client, pytest.raises(ToolInputError, match="already carries the tag 'v1'"):
        image_import(data=b"rootfs", repository=repository, tag="v2")
    mock_client.return_value.api.import_image_from_data.assert_not_called()


@pytest.mark.parametrize(
    ("repository", "tag"),
    [
        ("myorg/rootfs:v1", "v1"),
        ("localhost:5000/rootfs", "v2"),
        ("myorg/rootfs", "v2"),
        ("myorg/rootfs:v1", None),
        # A digest is not a tag: these reach the daemon, which refuses a digested reference itself.
        ("myorg/rootfs@sha256:" + "a" * 64, "v1"),
        ("myorg/rootfs:v1@sha256:" + "a" * 64, "v1"),
    ],
)
def test_image_import_passes_a_tag_that_agrees_with_repository(repository, tag):
    # A matching pair, a registry port, a bare repository and no tag at all are all unambiguous.
    with _patch() as mock_client:
        api = mock_client.return_value.api
        api.import_image_from_data.return_value = ""
        image_import(data=b"rootfs", repository=repository, tag=tag)
    api.import_image_from_data.assert_called_once()


def test_image_import_omits_unset_optionals_so_the_sdk_defaults_apply():
    with _patch() as mock_client:
        api = mock_client.return_value.api
        api.import_image_from_url.return_value = ""
        image_import(from_url="https://example.invalid/rootfs.tar")
    api.import_image_from_url.assert_called_once_with("https://example.invalid/rootfs.tar")


def test_image_import_from_image_uses_the_from_image_call():
    with _patch() as mock_client:
        api = mock_client.return_value.api
        api.import_image_from_image.return_value = '{"status":"sha256:def"}'
        image_import(from_image="scratch", repository="myorg/base")
    api.import_image_from_image.assert_called_once_with("scratch", repository="myorg/base")


def test_image_import_from_file_forwards_the_expanded_path(tmp_path):
    tarball = tmp_path / "rootfs.tar"
    tarball.write_bytes(b"rootfs")
    with _patch() as mock_client:
        api = mock_client.return_value.api
        api.import_image_from_file.return_value = '{"status":"sha256:ghi"}'
        result = image_import(from_file=str(tarball), repository="myorg/rootfs")
    assert result == '{"status":"sha256:ghi"}'
    api.import_image_from_file.assert_called_once_with(str(tarball), repository="myorg/rootfs")


@pytest.mark.parametrize("missing", ["rootfs.tar", "a-directory"])
def test_image_import_refuses_a_from_file_path_that_is_not_a_readable_file(tmp_path, missing):
    # The guard exists because `import_image_from_file` delegates to `import_image(src=...)`, which
    # sends the path as `fromSrc` whenever `is_file(src)` is false -- turning a typo, or a directory,
    # into a daemon-side HTTP fetch of that string rather than an error. Asserting that no SDK call
    # is reached is the only assertion that can catch a regression here: a test that merely checks
    # `import_image_from_url` was not called passes even when the fallback is live, because the
    # fallback happens *inside* `import_image_from_file`.
    if missing == "a-directory":
        (tmp_path / missing).mkdir()
    with _patch() as mock_client:
        api = mock_client.return_value.api
        with pytest.raises(ToolInputError, match="No such rootfs tarball"):
            image_import(from_file=str(tmp_path / missing), repository="myorg/rootfs")
    api.import_image_from_file.assert_not_called()
    api.import_image_from_url.assert_not_called()


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"data": b"rootfs", "from_url": "https://example.invalid/rootfs.tar"},
        {"from_file": "/tmp/rootfs.tar", "from_image": "scratch"},
    ],
)
def test_image_import_requires_exactly_one_source(kwargs):
    with _patch() as mock_client:
        with pytest.raises(ToolInputError, match="exactly one"):
            image_import(**kwargs)
    mock_client.return_value.api.import_image_from_data.assert_not_called()


def test_image_import_refuses_a_tag_without_a_repository():
    # The Engine returns early when `repo` is empty, so a bare tag is silently dropped and the image
    # lands untagged. Refuse instead of importing something the caller did not ask for.
    with _patch() as mock_client:
        with pytest.raises(ToolInputError, match="needs a `repository`"):
            image_import(data=b"rootfs", tag="v1")
    mock_client.return_value.api.import_image_from_data.assert_not_called()


@pytest.mark.parametrize("blank", ["", "   "])
def test_image_import_refuses_a_blank_repository(blank):
    # Verified against a live daemon: repository="" with a tag imports with RepoTags [] -- the
    # Engine's empty-repo early return drops the tag exactly as it does when repository is omitted,
    # so the None-only guard left the silent failure reachable through an empty string.
    with _patch() as mock_client:
        with pytest.raises(ToolInputError, match="cannot be blank"):
            image_import(data=b"rootfs", repository=blank, tag="v1")
        with pytest.raises(ToolInputError, match="cannot be blank"):
            image_import(data=b"rootfs", repository=blank)
    mock_client.return_value.api.import_image_from_data.assert_not_called()


@pytest.mark.parametrize("blank", ["", "   "])
def test_image_import_refuses_a_blank_tag(blank):
    # The sibling of the blank-repository hole, one step further along the same function: the Engine's
    # RepoTagReference tests `tag != ""`, so a blank tag skips the WithTag path and falls through to
    # TagNameOnly, which substitutes `latest`. The caller asked for one tag and would silently get a
    # different one, so it is refused rather than forwarded.
    with _patch() as mock_client:
        with pytest.raises(ToolInputError, match="cannot be blank"):
            image_import(data=b"rootfs", repository="myorg/rootfs", tag=blank)
    mock_client.return_value.api.import_image_from_data.assert_not_called()


def test_image_import_allows_a_repository_without_a_tag():
    with _patch() as mock_client:
        api = mock_client.return_value.api
        api.import_image_from_data.return_value = ""
        image_import(data=b"rootfs", repository="myorg/rootfs")
    api.import_image_from_data.assert_called_once_with(b"rootfs", repository="myorg/rootfs")


def test_image_import_forwards_repository_and_tag_as_given():
    # The daemon rebuilds the reference from the repository's domain+path and applies `tag`
    # (reference.WithTag); a conflicting pair is refused before this point, and an agreeing one is
    # forwarded exactly as given rather than rewritten here.
    with _patch() as mock_client:
        api = mock_client.return_value.api
        api.import_image_from_data.return_value = ""
        image_import(data=b"rootfs", repository="myorg/rootfs:v1", tag="v1")
    api.import_image_from_data.assert_called_once_with(b"rootfs", repository="myorg/rootfs:v1", tag="v1")


def test_image_save():
    image = MagicMock()
    image.save.return_value = iter([b"chunk1", b"chunk2"])
    with _patch() as mock_client:
        mock_client.return_value.images.get.return_value = image
        assert image_save("nginx") == b"chunk1chunk2"


def test_save_image_raises_when_max_bytes_exceeded():
    image = MagicMock()
    image.save.return_value = iter([b"x" * 50, b"x" * 60])
    with _patch() as mock_client:
        mock_client.return_value.images.get.return_value = image
        with pytest.raises(ToolInputError, match="exceeded max_bytes=100"):
            image_save("nginx", max_bytes=100)


def test_image_tag():
    image = MagicMock()
    image.tag.return_value = True
    with _patch() as mock_client:
        mock_client.return_value.images.get.return_value = image
        assert image_tag("nginx", "myrepo", tag="v1") is True
    image.tag.assert_called_once_with("myrepo", tag="v1")


def test_image_tag_does_not_forward_the_dead_force_parameter():
    # The Engine dropped `force` from the tag endpoint at API v1.22, below docker-py's floor of v1.24,
    # and overwrites an existing tag regardless: verified against Engine 29.7.2 (API 1.55), where
    # re-pointing a tag at a different image with force=False succeeded. docker-py still sends
    # `force=1|0` as a query parameter, so forwarding it advertised a guard no daemon applies - an
    # agent passing force=False to avoid clobbering a tag clobbered it anyway. Guard both directions:
    # that we stop sending it, and that the tool no longer accepts it.
    image = MagicMock()
    image.tag.return_value = True
    with _patch() as mock_client:
        mock_client.return_value.images.get.return_value = image
        image_tag("nginx", "myrepo", tag="v1")
    assert "force" not in image.tag.call_args.kwargs
    assert "force" not in inspect.signature(image_tag).parameters


def test_image_history():
    image = MagicMock()
    image.history.return_value = [{"Id": "layer1"}]
    with _patch() as mock_client:
        mock_client.return_value.images.get.return_value = image
        assert image_history("nginx") == [{"Id": "layer1"}]


# ---------- file-path variants ----------


def test_image_save_to_dest_path_streams_and_returns_metadata(tmp_path):
    image = MagicMock()
    image.save.return_value = iter([b"abc", b"defgh"])
    dest = tmp_path / "img.tar"
    with _patch() as mock_client:
        mock_client.return_value.images.get.return_value = image
        result = image_save("alpine", dest_path=str(dest))
    assert dest.read_bytes() == b"abcdefgh"
    assert result == {"path": str(dest), "bytes_written": 8}
    image.save.assert_called_once_with(named=False)


def test_image_save_to_dest_path_refuses_existing_without_overwrite(tmp_path):
    dest = tmp_path / "img.tar"
    dest.write_bytes(b"old")
    image = MagicMock()
    image.save.return_value = iter([b"new"])
    with _patch() as mock_client:
        mock_client.return_value.images.get.return_value = image
        with pytest.raises(ToolInputError, match="already exists"):
            image_save("alpine", dest_path=str(dest))
    assert dest.read_bytes() == b"old"  # untouched


def test_image_save_to_dest_path_overwrite_replaces(tmp_path):
    dest = tmp_path / "img.tar"
    dest.write_bytes(b"old")
    image = MagicMock()
    image.save.return_value = iter([b"new"])
    with _patch() as mock_client:
        mock_client.return_value.images.get.return_value = image
        image_save("alpine", dest_path=str(dest), overwrite=True)
    assert dest.read_bytes() == b"new"


def test_image_load_rejects_ambiguous_source(tmp_path):
    src = tmp_path / "img.tar"
    src.write_bytes(b"tarball-bytes")
    with pytest.raises(ToolInputError, match="exactly one"):
        image_load()
    with pytest.raises(ToolInputError, match="exactly one"):
        image_load(data=b"tar", from_file=str(src))


def test_image_load_from_file_streams_handle(tmp_path):
    src = tmp_path / "img.tar"
    src.write_bytes(b"tarball-bytes")
    loaded = MagicMock()
    loaded.attrs = {"Id": "img1"}
    with _patch() as mock_client:
        mock_client.return_value.images.load.return_value = [loaded]
        result = image_load(from_file=str(src))
    assert result == [{"Id": "img1"}]
    # load() is handed an open binary file object, not the raw bytes.
    passed = mock_client.return_value.images.load.call_args.args[0]
    assert hasattr(passed, "read")


def test_an_ambiguous_image_import_lists_the_sources_on_the_wire(on_the_wire):
    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

    with pytest.raises(ToolError) as excinfo:
        on_the_wire("image_import", {"from_file": "/tmp/a.tar", "from_url": "https://example/a.tar"})
    assert not isinstance(excinfo.value, UnexpectedToolError)
    assert "exactly one of" in str(excinfo.value)


def test_an_unreadable_from_file_reaches_the_caller_on_the_wire(tmp_path, on_the_wire):
    """The whole point of the conversion: `from_file` is the caller's argument, so a path they got
    wrong has to come back saying so rather than as a generic crash."""
    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

    with pytest.raises(ToolError) as excinfo:
        on_the_wire("image_load", {"from_file": str(tmp_path / "no-such-file.tar")})
    assert not isinstance(excinfo.value, UnexpectedToolError)
    assert "Cannot read" in str(excinfo.value)
