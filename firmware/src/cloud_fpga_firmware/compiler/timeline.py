"""The stage timeline of a build: what ran, when, and for how long.

Before this existed, a build that timed out in place-and-route left exactly
one line behind (``build timed out: ... timed out after 5400 seconds``) --
no way to tell whether yosys or nextpnr was the one stuck, or whether the
design had been hopeless since minute ten. The timeline is the answer to
that: every stage, and every toolchain tool inside the gateware stage,
records when it started and when it finished, as one JSON line each.

The format is deliberately a file of JSON lines, not an in-memory list,
because the events come from more than one process. ``run_pipeline`` records
the four pipeline-level stages itself, but ``yosys``, ``nextpnr-ecp5`` and
``ecppack`` are invoked by a shell script LiteX generates inside the gateware
stage -- two processes down -- so they are timed by the tool shims in
``toolshim.py``, which append to the same file. Each event is a single
``write`` of one line in append mode, which is atomic enough for the handful
of lines a build produces.

Timestamps are wall-clock epoch seconds (``time.time()``), not monotonic,
because there is no shared monotonic origin across processes; the renderer
turns them into offsets from the first event. Second-level precision is all a
multi-minute stage needs.

Nothing here does network I/O. A caller that wants live progress tails the
file (the cloud build service posts new events as they happen); the shims and
the pipeline only ever write the file.
"""

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Env var naming the timeline file for subprocesses (the tool shims) to append
# to. Set by ``stages.build_gateware`` on the gateware stage's environment.
TIMELINE_PATH_ENV = "MRG_STAGE_TIMELINE"

STARTED = "started"
FINISHED = "finished"
FAILED = "failed"
TIMED_OUT = "timed_out"
#: A stage the build did not need (on the Etherbone platform there is no
#: firmware, so no headers or firmware compile). Recorded on its own, with
#: no ``started``, so the timeline still lists every stage.
SKIPPED = "skipped"

_TERMINAL = frozenset({FINISHED, FAILED, TIMED_OUT, SKIPPED})


@dataclass(frozen=True)
class StageEvent:
    """One line of the timeline.

    ``stage`` is hierarchical by convention: the pipeline's own stages are
    bare names (``build_gateware``), the tools inside one are
    ``parent/tool`` (``build_gateware/nextpnr-ecp5``). The renderer indents on
    the slash; nothing else interprets it.
    """

    stage: str
    event: str
    at: float
    detail: str | None = None

    def to_json(self) -> str:
        """Serialize as one compact JSON line."""
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, line: str) -> "StageEvent":
        """Parse one timeline line."""
        raw = json.loads(line)
        return cls(
            stage=str(raw["stage"]),
            event=str(raw["event"]),
            at=float(raw["at"]),
            detail=raw.get("detail"),
        )


def record_event(
    path: Path | str | None,
    stage: str,
    event: str,
    detail: str | None = None,
    at: float | None = None,
) -> StageEvent:
    """Append one event to the timeline file at ``path`` and return it.

    ``path`` may be None (no file configured -- e.g. a direct ``run_pipeline``
    call from a test), in which case the event is only returned. Writes never
    raise: a timeline that can't be written must not fail the build it
    describes.
    """
    ev = StageEvent(
        stage=stage, event=event, at=time.time() if at is None else at, detail=detail
    )
    if path is not None:
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(ev.to_json() + "\n")
        except OSError:
            pass
    return ev


def load_events(path: Path | str | None) -> list[StageEvent]:
    """Read every well-formed event from the timeline file, in file order.

    A missing file is an empty timeline. A torn or garbled line (a process
    killed mid-write) is skipped rather than poisoning the whole render.
    """
    if path is None:
        return []
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    events: list[StageEvent] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(StageEvent.from_json(line))
        except (ValueError, KeyError, TypeError):
            continue
    return events


def timeline_path_from_env() -> Path | None:
    """The timeline file a subprocess should append to, if one is configured."""
    value = os.environ.get(TIMELINE_PATH_ENV)
    return Path(value) if value else None


@dataclass
class _Span:
    stage: str
    started_at: float | None = None
    ended_at: float | None = None
    outcome: str | None = None
    details: list[str] = field(default_factory=list)


def _spans(events: list[StageEvent]) -> list[_Span]:
    """Fold start/end events into one span per stage, in first-seen order."""
    by_stage: dict[str, _Span] = {}
    order: list[str] = []
    for ev in events:
        span = by_stage.get(ev.stage)
        if span is None:
            span = _Span(stage=ev.stage)
            by_stage[ev.stage] = span
            order.append(ev.stage)
        if ev.event == STARTED:
            span.started_at = ev.at
        elif ev.event in _TERMINAL:
            span.ended_at = ev.at
            span.outcome = ev.event
        if ev.detail:
            span.details.append(ev.detail)
    return [by_stage[name] for name in order]


def _fmt_offset(seconds: float) -> str:
    return f"+{seconds:.1f}s"


def _fmt_duration(seconds: float) -> str:
    if seconds >= 60:
        minutes, rem = divmod(seconds, 60)
        return f"{int(minutes)}m{rem:04.1f}s"
    return f"{seconds:.1f}s"


def render(events: list[StageEvent], now: float | None = None) -> str:
    """Render the timeline as a fixed-width table for the job log.

    Offsets are relative to the earliest event. A stage with a start and no
    end is "still running" as of ``now`` (default: the current time) -- which,
    in the log of a build that was killed, is exactly the stage that was
    killed, and the duration shown is how long it had been going.
    """
    if not events:
        return "stage timeline: (no stages recorded)"
    origin = min(ev.at for ev in events)
    end_time = time.time() if now is None else now
    lines = ["stage timeline (offsets from build start):"]
    name_width = max(len(_display_name(s.stage)) for s in _spans(events))
    name_width = max(name_width, 16)
    for span in _spans(events):
        name = _display_name(span.stage)
        if span.outcome == SKIPPED and span.started_at is None:
            at_s = _fmt_offset(span.ended_at - origin)  # type: ignore[operator]
            line = (
                f"  {name:<{name_width}}  {at_s:>10} -> {at_s:>10}  "
                f"{_fmt_duration(0):>9}  skipped"
            )
            if span.details:
                line += "  [" + "; ".join(span.details) + "]"
            lines.append(line)
            continue
        if span.started_at is None:
            start_s = "?"
        else:
            start_s = _fmt_offset(span.started_at - origin)
        if span.ended_at is not None:
            end_s = _fmt_offset(span.ended_at - origin)
            dur = span.ended_at - (
                span.started_at if span.started_at is not None else origin
            )
            status = {FINISHED: "ok", FAILED: "FAILED", TIMED_OUT: "TIMED OUT",
                      SKIPPED: "skipped"}[
                span.outcome
            ]  # type: ignore[index]
        elif span.started_at is not None:
            end_s = "(running)"
            dur = max(0.0, end_time - span.started_at)
            status = "still running when the build stopped"
        else:
            end_s = "?"
            dur = 0.0
            status = "?"
        line = (
            f"  {name:<{name_width}}  {start_s:>10} -> {end_s:>10}  "
            f"{_fmt_duration(dur):>9}  {status}"
        )
        if span.details:
            line += "  [" + "; ".join(span.details) + "]"
        lines.append(line)
    return "\n".join(lines)


def _display_name(stage: str) -> str:
    """Indent nested stages (``parent/tool``) under their parent."""
    depth = stage.count("/")
    leaf = stage.rsplit("/", 1)[-1]
    return "  " * depth + leaf


def elapsed_since_start(events: list[StageEvent], ev: StageEvent) -> float:
    """Seconds from the first recorded event to ``ev``, for live progress lines."""
    if not events:
        return 0.0
    return max(0.0, ev.at - min(e.at for e in events))
