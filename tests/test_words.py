"""How every tool writes sizes, times, ages, IDs and labels."""

from datetime import UTC, datetime, timedelta

import pytest

from docker_mcp import _words


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "Less than a second"),
        (1, "1 second"),
        (59, "59 seconds"),
        (60, "About a minute"),
        (3599, "59 minutes"),
        (3600, "About an hour"),
        (3600 * 47, "47 hours"),
        (3600 * 48, "2 days"),
        (86400 * 14, "2 weeks"),
        (86400 * 60, "2 months"),
        (86400 * 365 * 2, "2 years"),
    ],
)
def test_an_age_uses_the_words_of_dockers_own_list(seconds, text):
    assert _words.age(datetime.now(UTC) - timedelta(seconds=seconds)) == text


def test_a_time_ahead_of_this_clock_is_just_now():
    assert _words.age(datetime.now(UTC) + timedelta(hours=1)) == "Less than a second"


@pytest.mark.parametrize(
    ("size", "text"),
    [(0, "0 B"), (1023, "1023 B"), (1024, "1 KiB"), (1536 * 1024**2, "1.5 GiB"), (2**50, "1024 TiB")],
)
def test_sizes_are_readable(size, text):
    assert _words.readable_size(size) == text


@pytest.mark.parametrize(
    ("sent", "given"),
    [
        ("2026-07-02T12:00:00.123456789+01:00", "2026-07-02T11:00:00Z"),
        ("2026-01-02T03:04:05Z", "2026-01-02T03:04:05Z"),
        # Docker's way of saying never.
        ("0001-01-01T00:00:00Z", None),
        ("", None),
        (None, None),
    ],
)
def test_a_time_is_given_in_utc_to_the_second(sent, given):
    assert _words.written(_words.moment(sent)) == given


def test_no_time_has_no_age():
    assert _words.age(None) is None


def test_ids_are_as_the_cli_shortens_them_and_only_an_image_id_is_one():
    assert _words.short_id("sha256:" + "a" * 64) == _words.short_id("a" * 64) == "a" * 12
    assert _words.image_name("sha256:" + "a" * 64) == "a" * 12
    assert _words.image_name("registry.example.com/shop/service:1.2.3") == "registry.example.com/shop/service:1.2.3"


def test_what_an_object_belongs_to_is_read_from_its_labels_and_they_are_left_out_of_the_rest():
    compose = {"com.docker.compose.project": "shop", "com.docker.compose.service": "web"}
    swarm = {"com.docker.swarm.service.name": "api"}
    assert _words.belongs_to(compose | {"team": "x"}) == {"project": "shop", "service": "web"}
    assert _words.belongs_to(swarm) == {"service": "api"}
    assert _words.belongs_to({"team": "x"}) == {}
    # A label is often a name alone.
    assert _words.own_labels(compose | swarm | {"team": "x", "flag": ""}) == {"team": "x", "flag": ""}
