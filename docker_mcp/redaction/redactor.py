"""The redactor: replaces credentials in what a redacted host returns, and reads markers back.

`redact` walks a tool result - dict keys and values, lists, strings - and replaces
every stored value's forms and everything a shape rule finds with a marker.  `remember` stores a value
read directly from the daemon (the harvest, wired in by the change that redacts output).  `resolve`
turns a marker back into the text it replaced, for swapping back in writes, or says why it cannot.

Everything fails closed: an exception here propagates, and the caller returns the error rather than
the unredacted output.
"""

import enum
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from docker_mcp import _hosts
from docker_mcp.exceptions import RedactionBudgetError, RedactionResetError
from docker_mcp.redaction import forms, rules
from docker_mcp.redaction.markers import (
    MARKER_PATTERN,
    MARKER_PREFIX,
    CounterExhaustedError,
    MarkerCodec,
    MarkerFault,
)
from docker_mcp.redaction.matcher import Matcher
from docker_mcp.redaction.store import (
    BUDGET_MESSAGE,
    UNSTORED_VALUE_ID,
    Entry,
    IdentifiersExhaustedError,
    Tier,
    ValueStore,
)

_RESET_MESSAGE = (
    "redaction started a new generation partway through this call (its identifiers or marker counter ran "
    "out), so the call was refused rather than finished without the values it had stored; retry it as it is"
)


class Refusal(enum.Enum):
    """Why a marker cannot be swapped back on the host a call targets.

    Attributes:
        MALFORMED: not a marker this server could have written.
        NOT_THIS_PROCESS: altered, or issued before the server last started.
        OTHER_HOST: issued for a different host.
        UNSTORED: issued for a value that was redacted but not kept, because the store was full.
    """

    MALFORMED = "malformed"
    NOT_THIS_PROCESS = "not_this_process"
    OTHER_HOST = "other_host"
    UNSTORED = "unstored"


@dataclass(frozen=True)
class _Candidate:
    start: int
    end: int
    known: Entry | None
    form_id: int
    # What it follows leaves no doubt it is a credential, so even an ordinary word is looked for everywhere.
    certain: bool = False


class _State:
    """One generation of the redactor's state: a key, a store and the index built from it."""

    def __init__(self) -> None:
        self.codec = MarkerCodec()
        self.matcher = Matcher()
        self.store = ValueStore(on_add=lambda entry, value_forms: self.matcher.add(value_forms, entry.value_id))


class Redactor:
    """Holds the redaction state and applies it.  Thread-safe; one per process."""

    def __init__(self, host_labels: Callable[[], list[str]] = _hosts.labels) -> None:
        """Start with an empty store and a fresh key.

        Args:
            host_labels: the configured host labels in order; a host's index is its position here
        """
        self._lock = threading.Lock()
        self._state = _State()
        self._host_labels = host_labels

    # --- hosts ------------------------------------------------------------------------------------

    def _host_index(self, host: str) -> int:
        return self._host_labels().index(host)

    def _host_label(self, index: int) -> str:
        labels = self._host_labels()
        return labels[index] if index < len(labels) else str(index)

    # --- state rotation ---------------------------------------------------------------------------

    def _rotate(self, stale: _State) -> None:
        # Every identifier or counter value has been issued.  A new key and an empty store mean every
        # outstanding marker is refused rather than any identifier being reused; values are stored again
        # as they are read.  Neither limit is reachable before the overall budget in practice; this keeps
        # the rule that nothing is ever reused even so.
        with self._lock:
            if self._state is stale:
                self._state = _State()

    # --- storing ----------------------------------------------------------------------------------

    def remember(self, value: str, host: str, tier: Tier = Tier.HARVESTED) -> None:  # noqa: DOC503
        """Store a value read directly from where the daemon reports it, so it is redacted everywhere.

        Args:
            value: the value
            host: the host it was read from
            tier: how it was found; harvested unless a rule found it

        Raises:
            RedactionBudgetError: storing it would pass the overall budget, or already did
            RedactionResetError: storing it started a new generation, which forgets every value this call
                stored before it, so the call must not go on to redact
        """
        index = self._host_index(host)
        state = self._state
        try:
            state.store.add(value, index, tier, host_label=host)
        except IdentifiersExhaustedError as exc:
            self._rotate(state)
            raise RedactionResetError(_RESET_MESSAGE) from exc

    def budget_reached(self) -> bool:
        """Whether the overall budget is reached, so every call on a redacted host must be refused.

        Returns:
            bool: True once reached; only a restart clears it
        """
        return self._state.store.budget_reached

    def report(self, host: str) -> dict:
        """The store's state for one host, without any value.

        Args:
            host: the host label

        Returns:
            dict: entries and bytes for each kind, and whether the overall budget is reached
        """
        return self._state.store.report(self._host_index(host))

    # --- redacting --------------------------------------------------------------------------------

    def redact(self, value: Any, host: str) -> Any:
        """Replace every credential in a tool result with a marker.

        Strings are redacted wherever they are, dict keys included; other scalars and bytes are
        returned as they are.  Under a public field (`rules.PUBLIC_FIELDS`) the shape rules are not
        applied, but stored values still are.

        Args:
            value: the result: a string, dict, list or tuple, nested to any depth, or any other value
            host: the host the call targeted

        Returns:
            Any: the same shape with credentials replaced

        Raises:
            RedactionBudgetError: the overall budget is reached
            RedactionResetError: the redactor started a new generation partway through, so this call is
                refused rather than finished against an empty store
        """
        if self.budget_reached():
            raise RedactionBudgetError(BUDGET_MESSAGE)
        index = self._host_index(host)
        state = self._state
        try:
            return self._walk(state, value, index, shape_rules=True)
        except IdentifiersExhaustedError, CounterExhaustedError:
            self._rotate(state)
            raise RedactionResetError(_RESET_MESSAGE) from None

    def redact_lines(self, lines: list[str], host: str) -> list[tuple[int, str]]:
        """Redact lines as the one text they came from, so a credential written over several is found.

        Args:
            lines: the lines, without their line ends
            host: the host the call targeted

        Returns:
            list: each line left, with its position in `lines`; those a credential ran on into are part of the
                line it started on

        Raises:
            RedactionBudgetError: the overall budget is reached
            RedactionResetError: the redactor started a new generation partway through
        """
        text = "\n".join(lines)
        if self.budget_reached():
            raise RedactionBudgetError(BUDGET_MESSAGE)
        index = self._host_index(host)
        state = self._state
        try:
            chosen = self._candidates(state, text, shape_rules=True)
            redacted = self._replaced(state, text, index, chosen).split("\n")
        except IdentifiersExhaustedError, CounterExhaustedError:
            self._rotate(state)
            raise RedactionResetError(_RESET_MESSAGE) from None
        kept, at, spans = [], 0, iter(chosen)
        span = next(spans, None)
        for position, line in enumerate(lines):
            end_before = at - 1  # the line end that starts this line
            while span is not None and span.end <= end_before:
                span = next(spans, None)
            if position == 0 or span is None or not span.start <= end_before:
                kept.append(position)
            at += len(line) + 1
        # No lines at all join to the same text as one empty line.
        return list(zip(kept, redacted, strict=True)) if lines else []

    def _walk(self, state: _State, value: Any, index: int, *, shape_rules: bool, under: Any = None) -> Any:
        # `under` is the field a dict is the value of, which says whether its keys are names somebody chose.
        if isinstance(value, str):
            return self._redact_text(state, value, index, shape_rules=shape_rules)
        if isinstance(value, dict):
            walked_items = {}
            for key, item in value.items():
                shown = self._walk(state, key, index, shape_rules=shape_rules)
                if shape_rules and under in rules.NAMED_VALUES and rules.is_credential_entry(key, item):
                    walked_items[shown] = self._replace_whole(state, item, index)
                    continue
                # A container's log driver keeps its options under `Config`, which elsewhere is Docker's own.
                field = "Options" if (under, key) == ("LogConfig", "Config") else key
                rules_apply = shape_rules and key not in rules.PUBLIC_FIELDS
                walked_items[shown] = self._walk(state, item, index, shape_rules=rules_apply, under=field)
            return walked_items
        if isinstance(value, list | tuple):
            walked = []
            for position, item in enumerate(value):
                previous = value[position - 1] if position else None
                if (
                    shape_rules
                    and isinstance(item, str)
                    and isinstance(previous, str)
                    and rules.is_credential_flag(previous)
                    and item
                    and not item.startswith("-")
                    and not rules.is_absolute_path(item)
                ):
                    walked.append(self._replace_whole(state, item, index))
                else:
                    walked.append(self._walk(state, item, index, shape_rules=shape_rules))
            return walked if isinstance(value, list) else tuple(walked)
        return value

    def _replace_whole(self, state: _State, text: str, index: int) -> str:
        # After a credential-named flag in an exec-form command, or under a credential-named label or driver option:
        # the whole string is the value.
        known = state.store.get_for(text, index)
        return self._render(state, text, index, [_Candidate(0, len(text), known, forms.RAW, certain=True)])

    def _redact_text(self, state: _State, text: str, index: int, *, shape_rules: bool) -> str:
        return self._replaced(state, text, index, self._candidates(state, text, shape_rules=shape_rules))

    def _candidates(self, state: _State, text: str, *, shape_rules: bool) -> list[_Candidate]:
        # What is to be replaced, in order, none overlapping another or a marker this process issued.
        candidates = [
            _Candidate(hit.start, hit.end, entry, hit.form_id)
            for hit in state.matcher.find(text)
            if (entry := state.store.get(hit.value_id)) is not None
            and (hit.form_id != forms.RAW or hit.end - hit.start >= SHORT_VALUE_LENGTH or _stands_alone(text, hit))
        ]
        if shape_rules:
            candidates.extend(_Candidate(span.start, span.end, None, forms.RAW) for span in rules.find(text))
        return _outside_markers(text, _choose(candidates), _own_marker_spans(state, text)) if candidates else []

    def _render(self, state: _State, text: str, index: int, chosen: list[_Candidate]) -> str:
        # `chosen` is non-overlapping and in order.  A marker this process issued is never replaced: doing so
        # would make it unreadable, so a write could no longer swap it back.  Output should never hold one,
        # since markers are swapped back before a write reaches the daemon, but redacting text twice would.
        return self._replaced(state, text, index, _outside_markers(text, chosen, _own_marker_spans(state, text)))

    def _replaced(self, state: _State, text: str, index: int, chosen: list[_Candidate]) -> str:
        pieces: list[str] = []
        position = 0
        for candidate in chosen:
            pieces.append(text[position : candidate.start])
            pieces.append(self._marker_for(state, candidate, text[candidate.start : candidate.end], index))
            position = candidate.end
        pieces.append(text[position:])
        return "".join(pieces)

    def _marker_for(self, state: _State, candidate: _Candidate, found: str, index: int) -> str:
        if candidate.known is not None:
            # A value stored for another host, found in this host's output, is stored for this host too,
            # so the marker names an entry that can be swapped back here.
            entry = candidate.known
            if entry.host_index != index:
                entry = state.store.add(entry.secret.reveal(), index, entry.tier, host_label=self._host_label(index))
            value_id = entry.value_id if entry is not None else UNSTORED_VALUE_ID
            return state.codec.issue(value_id, candidate.form_id, index)
        label = self._host_label(index)
        if rules.is_plain_words(found) and not candidate.certain:
            entry = state.store.hold(found, index, host_label=label)
        else:
            entry = state.store.add(found, index, Tier.DISCOVERED, host_label=label)
        return state.codec.issue(entry.value_id if entry is not None else UNSTORED_VALUE_ID, forms.RAW, index)

    # --- reading markers back ---------------------------------------------------------------------

    def resolve(self, token: str, host: str) -> str | Refusal:
        """The text a marker replaced, if it can be swapped back on this host.

        Args:
            token: the marker's token, the 22 characters inside `[REDACTED:...]`
            host: the host the write targets

        Returns:
            str | Refusal: the text, in the form it was replaced in, or why it cannot be used
        """
        state = self._state
        fields = state.codec.read(token)
        if fields is MarkerFault.MALFORMED:
            return Refusal.MALFORMED
        if isinstance(fields, MarkerFault):
            return Refusal.NOT_THIS_PROCESS
        if fields.host_index != self._host_index(host):
            return Refusal.OTHER_HOST
        if fields.value_id == UNSTORED_VALUE_ID:
            return Refusal.UNSTORED
        entry = state.store.get(fields.value_id)
        if entry is None or fields.form_id not in forms.form_ids():
            return Refusal.NOT_THIS_PROCESS
        return forms.render(entry.secret.reveal(), fields.form_id)


# A stored value shorter than this is matched raw only where it stands as a whole token.  Matched inside
# other words, `pw` would be replaced in `pwd` and `admin` in `administrator`, damaging the output, and
# the text around each marker would give the short value away, which is the opposite of the point.
SHORT_VALUE_LENGTH = 8


def _stands_alone(text: str, hit: Any) -> bool:
    # A whole token is one with no word character either side, so any punctuation bounds it: `[pw]`,
    # `pw.` and `user@pw` all count, while `pwd` does not.  Naming the allowed neighbours instead missed
    # every delimiter the list left out.
    before = text[hit.start - 1] if hit.start > 0 else " "
    after = text[hit.end] if hit.end < len(text) else " "
    return not _is_word_character(before) and not _is_word_character(after)


def _is_word_character(character: str) -> bool:
    return character.isalnum() or character == "_"


def _own_marker_spans(state: _State, text: str) -> list[tuple[int, int]]:
    """Where the markers this process's current key issued sit in a piece of text.

    A marker-shaped string that does not read back - altered, from an earlier run, or planted - is not
    one of them, and is redacted like any other text if a rule or stored value finds it.

    Args:
        state: the current generation, whose key decides which markers are its own
        text: the text to search

    Returns:
        list: the (start, end) of each such marker, in order
    """
    if MARKER_PREFIX not in text:
        return []
    return [
        match.span()
        for match in MARKER_PATTERN.finditer(text)
        if not isinstance(state.codec.read(match.group(1)), MarkerFault)
    ]


def _outside_markers(text: str, chosen: list[_Candidate], spans: list[tuple[int, int]]) -> list[_Candidate]:
    """The candidates with every own marker cut out of them, so a marker is never replaced.

    A candidate that overlaps no marker is kept as it is.  One that does is cut into the parts outside the
    markers, each replaced as a discovered value in its own right: a rule that matched `KEY=<marker>tail`
    still replaces `tail`, and a stored value's form no longer describes a part of it.  A part with no
    letter or digit, such as the bracket closing a quoted marker, is left alone: it is no credential, and
    storing it would redact that punctuation wherever it stands alone.

    Args:
        text: the text the candidates were found in
        chosen: non-overlapping candidates, in order of position
        spans: the own markers' (start, end), in order

    Returns:
        list: non-overlapping candidates, in order of position, none overlapping a marker
    """
    if not spans:
        return chosen
    kept: list[_Candidate] = []
    for candidate in chosen:
        overlapping = [(start, end) for start, end in spans if start < candidate.end and end > candidate.start]
        if not overlapping:
            kept.append(candidate)
            continue
        bounds = [candidate.start]
        for start, end in overlapping:
            bounds.extend((start, end))
        bounds.append(candidate.end)
        for start, end in zip(bounds[::2], bounds[1::2], strict=True):
            if start < end and any(character.isalnum() for character in text[start:end]):
                kept.append(_Candidate(start, end, None, forms.RAW))
    return kept


def find_markers(text: str) -> list[str]:
    """The tokens of every marker in a piece of text.

    Args:
        text: the text to search

    Returns:
        list: the 22-character tokens, in order
    """
    return MARKER_PATTERN.findall(text)


def _choose(candidates: list[_Candidate]) -> list[_Candidate]:
    """Resolve overlapping candidates so every character any of them covers is replaced.

    Candidates that overlap form one cluster.  Where a single candidate covers the whole cluster it is
    kept, a known value in preference to a rule's find, since its form is exact; otherwise the cluster's
    whole span becomes one discovered value, so no part of either credential is left in the text and
    swapping back restores exactly the text that was there.

    Args:
        candidates: every known hit and rule find, overlapping or not

    Returns:
        list: non-overlapping candidates, in order of position
    """
    candidates.sort(key=lambda c: (c.start, -c.end))
    clusters: list[list[_Candidate]] = []
    end = -1
    for candidate in candidates:
        if clusters and candidate.start < end:
            clusters[-1].append(candidate)
            end = max(end, candidate.end)
        else:
            clusters.append([candidate])
            end = candidate.end
    chosen: list[_Candidate] = []
    for cluster in clusters:
        start, stop = cluster[0].start, max(c.end for c in cluster)
        covering = [c for c in cluster if c.start == start and c.end == stop]
        if covering:
            chosen.append(min(covering, key=lambda c: c.known is None))
        else:
            chosen.append(_Candidate(start, stop, None, forms.RAW))
    return chosen
