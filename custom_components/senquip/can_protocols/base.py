"""Shared CAN protocol interfaces and datatypes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, NamedTuple, Protocol


# The kinds a protocol sorts its signals into. The signal list of the flows
# shows each kind of a port as a list of its own
SIGNAL_KIND_MEASUREMENT = "measurements"  # a number with a unit
SIGNAL_KIND_STATE = "states"  # one of a list of states, or a number without a unit
SIGNAL_KIND_FAULT = "faults"  # a field of a fault report
SIGNAL_KIND_FRAME = "frames"  # a frame as it came, from a protocol that decodes none
SIGNAL_KIND_UNRECOGNISED = "unrecognised"  # a frame the decoder cannot read


@dataclass(frozen=True)
class ProtocolDiscoveredSignal:
    """Discovered signal metadata returned by a CAN protocol."""

    key: str
    name: str
    sample_value: Any
    unit: str | None
    default_selected: bool


class PortDecode(NamedTuple):
    """What one payload's frames on a port decode to."""

    # Selected signals that the frames carry a value for
    values: dict[str, Any]
    # One for each DM1 message in the payload, in frame order: the decoded
    # fields and ``source_address``. Empty for a protocol without DM1
    dm1_reports: list[dict[str, Any]]
    # Whether any frame carried data: the port is available
    has_valid_data: bool


class ReportedFaults(NamedTuple):
    """The faults that the ECUs on a port report as active now."""

    # How many, over every ECU that is reporting
    count: int
    # What they are, in the words of the active fault sensor
    description: str


def is_all_ff_sample(sample: Any) -> bool:
    """Whether a raw frame sample (hex, maybe ending in "...") is all 0xFF.

    Every J1939 field set to 'not available': the frame carries no data. A
    truncated sample ("...") may hide data, so it never counts as all-FF.
    """
    if not isinstance(sample, str) or sample.endswith("..."):
        return False
    digits = sample.rstrip(".").upper()
    return bool(digits) and set(digits) == {"F"}


class CANProtocol(Protocol):
    """Interface implemented by all CAN protocol handlers."""

    protocol_id: str
    display_name: str

    def build_decoder(self, profiles: list[Any]) -> tuple[Any, list[str]]:
        """Build a runtime decoder from selected profiles.

        Returns (decoder, errors) where *errors* is a list of human-readable
        strings describing any profiles that failed to load.
        """

    def discover_signals(
        self, frames: list[dict[str, Any]], port_id: str, decoder: Any
    ) -> list[ProtocolDiscoveredSignal]:
        """Return discoverable signals from sample CAN frames.

        ``default_selected`` says whether a signal is one of the recommended
        set: ticked when a port is set up.
        """

    def signal_kind(self, signal_key: str, decoder: Any) -> str:
        """Return which kind of signal a key of this protocol is (SIGNAL_KIND_*)."""

    def decode_runtime(
        self,
        frames: list[dict[str, Any]],
        port_id: str,
        selected_signals: set[str],
        decoder: Any,
    ) -> PortDecode:
        """Decode one payload's frames on a port.

        Runs on every payload, so it builds nothing that only a diagnostics
        download shows: that is ``describe_frames``.
        """

    def describe_frames(
        self, frames: list[dict[str, Any]], port_id: str, decoder: Any
    ) -> list[dict[str, Any]]:
        """Describe each frame of a payload for a diagnostics download.

        Built when a download asks for it. It changes no state that the
        decoder carries between payloads.
        """

    def resolve_signal_meta(self, signal_key: str, decoder: Any) -> Any:
        """Resolve protocol-specific metadata for a signal key."""

    def is_signal_decodable(self, signal_key: str, decoder: Any) -> bool:
        """Return whether this decoder can produce values for a signal key."""

    def describe_undecoded(
        self, frames: list[dict[str, Any]], last_seen: dict[int, Any], decoder: Any
    ) -> dict[str, Any] | None:
        """Describe recorded data the decoder does not interpret (diagnostics).

        Returns None when the protocol has nothing to report.
        """

    def reset_runtime_state(self, decoder: Any) -> None:
        """Forget state carried between payloads (device offline / port unavailable)."""

    def engine_speed(self, frames: list[dict[str, Any]], decoder: Any) -> float | None:
        """Engine speed in rpm from a payload's frames.

        Returns None when the frames carry none, or the protocol cannot tell.
        """

    def reported_faults(self, decoder: Any) -> ReportedFaults | None:
        """The faults that the port's ECUs report as active now.

        Read from what the decoder carries between payloads, so it is as of
        the latest ``decode_runtime``, whatever signals are selected. None
        from a protocol that reads no fault reports.
        """

