"""
CutJob — NC/RML file sender for the MDX desktop mills.

Parses a file into line-delimited blocks and drives transmission via
machine.bulk_write() and machine.get_nc_bytes_processed().

Single-threaded: the caller drives the state machine by calling service()
once per main-loop tick (~100 ms in the TUI). Typical use::

    job = CutJob.from_file(machine, "part.nc")
    job.step()                # send the next block (auto-arms STEP mode)
    # main loop calls job.service() each tick; it polls the NC bytes-
    # processed counter and, on ack, parks (STEP) or sends the next (RUN).
    job.run()                 # switch to continuous mode
    job.hold()                # stop after the in-flight block — park in STEP, spindle on
    job.park()                # drain, raise Z, spindle off; then job.resume() rebuilds and runs
    ...
    job.restart()             # after DONE/ERROR, rewind to block 0

UI code should not branch on `state` directly. Instead, use the
`can_run` / `can_step` / `can_hold` / `can_park` / `can_resume` / `can_restart` predicates to gate
keys and to generate hint text — that keeps the state semantics inside
this module rather than scattered across callers.

State model:
  state ∈ {IDLE, STEP, RUN, PARKING, PARKED, DONE, ERROR}
    IDLE  — constructed but not started; no bracket open
    STEP  — interactive; one block per next_block()
    RUN   — continuous; service() auto-advances after each ack
    PARKING — park asked for: the mill finishes its buffer, then Z goes up and the spindle stops
    PARKED  — bracket closed, Z up, spindle off; manual moves allowed; resume() continues
    DONE  — all blocks sent; bracket closed
    ERROR — aborted or USB/firmware failure; bracket closed

  in_flight: bool — True between a block being sent and the firmware
    acknowledging it via the NC bytes-processed counter. Orthogonal to
    state — both STEP and RUN can be in flight.

Wire model (RE'd from VP_MDX40A — see docs/sending-nc-code.md):
  - Both step and run mode send ONE block per USB bulk-OUT transfer.
  - After each block, poll GET 0x0200 until counter == before + len(block).
  - In RUN mode the next block goes out as soon as the previous one acks.
  - There is no multi-block chunking on the wire — the firmware's internal
    NC buffer would overflow.
"""

import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Optional, Sequence

from . import machine as _machine
from . import sleep_inhibit

log = logging.getLogger(__name__)


# ── NC syntax checks ─────────────────────────────────────────────────────────
#
# `check_nc` is a pure function over already-parsed blocks: it does not touch
# the machine and is exposed for use both by `CutJob.from_bytes` (which
# rejects files with any warning rather than stream them to firmware that
# will choke) and by the `python -m rollingmill.check <file>` lint CLI.

# Rule numbers — stable identifiers carried on each NCWarning.
RULE_PAREN_EMBEDDED = 1
RULE_PAREN_UNCLOSED = 2
RULE_G_ONE_DIGIT = 3
RULE_SPINDLE_OFF = 4
RULE_INLINE_COMMENT = 5
RULE_G_DECIMAL = 6
RULE_G_UNSUPPORTED = 7
RULE_M_UNSUPPORTED = 8

# Codes the MDX accepts. Source: Roland DG "NC CODE REFERENCE MANUAL"
# (manuals/MDX-NC_CODE_EN.pdf), section 2-7 "List of Words", printed pages
# 63-64 (PDF pages 65-66): "Preparatory Functions (G Functions)" and
# "Miscellaneous Functions (M Functions)". Note M04 is not in the list.
SUPPORTED_G = frozenset({
    0, 1, 2, 3, 4, 10, 17, 18, 19, 20, 21, 28, 39, 40, 41, 42, 43, 49, 50, 51,
    53, 54, 55, 56, 57, 58, 59, 80, 81, 82, 83, 85, 86, 89, 90, 91, 92, 98, 99,
})
SUPPORTED_M = frozenset({0, 1, 2, 3, 5, 6, 12, 13, 14, 15, 16, 17, 30})

_PAREN_SPAN = re.compile(r'\([^)]*\)?')
# One letter-number word. Words may be packed with no spaces (``F300.0S6000M03``).
_WORD = re.compile(r'([A-Za-z])\s*([-+]?(?:\d+\.?\d*|\.\d+))')


@dataclass(frozen=True)
class NCWarning:
    """A single problem found in an NC/RML block stream.

    ``rule`` is the integer rule id (see ``RULE_*`` constants). ``line`` is
    the 1-based block index. ``column`` is the 1-based byte offset within
    the block where the problem starts, or 0 if not applicable. ``message``
    is a human-readable description suitable for ``file:line:col: msg``
    style command-line output.
    """
    rule: int
    line: int
    column: int
    message: str


def check_nc(blocks: Sequence[bytes]) -> Sequence[NCWarning]:
    """Return all NC syntax warnings found in *blocks*. Empty if file is OK.

    *blocks* is the raw output of :func:`parse_nc_blocks` — one entry per
    source line including its trailing delimiter. Decoding from bytes to
    ASCII text happens inside this function (non-ASCII bytes are mapped
    to U+FFFD, so character indices remain 1:1 with byte indices and the
    reported column matches the file's byte offset).

    Current checks:
      * RULE_PAREN_UNCLOSED — a line that starts with ``(`` must end with
        ``)``; missing close trips strict NC parsers.
      * RULE_PAREN_EMBEDDED — a comment line must contain no other ``(``
        or ``)`` between its outer pair; the firmware treats the first
        inner ``)`` as end-of-comment and rejects the remainder.
      * RULE_G_ONE_DIGIT — G-codes must be written with two digits
        (``G01``, not ``G1``).
      * RULE_SPINDLE_OFF — a ``G01``/``G02``/``G03`` cutting move before the
        spindle has been started with ``M03`` faults the machine. Reported
        once per spindle-off stretch (start of file, or after ``M05``).
      * RULE_INLINE_COMMENT — comments must be on a line of their own; the
        MDX rejects a ``(`` that follows code on the same line.
      * RULE_G_DECIMAL — decimal G-codes (``G38.2``, ``G90.1``) are not in
        the MDX's supported list.
      * RULE_G_UNSUPPORTED / RULE_M_UNSUPPORTED — integer G or M codes not in
        ``SUPPORTED_G`` / ``SUPPORTED_M`` (the manual's list of words).

    Lines that contain ``(`` mid-stream (e.g. ``G01 X1.0 ( inline ) F100``)
    are not classified as comment lines and pass through untouched.
    """
    warnings: list[NCWarning] = []
    spindle_on = False
    spindle_reported = False
    for line_no, block in enumerate(blocks, start=1):
        content = block.decode('ascii', errors='replace').rstrip()
        if not content.startswith('('):
            # Blank out comments (keeping columns) so the word rules below
            # only see code.
            paren = content.find('(')
            if paren > 0 and content[:paren].strip():
                warnings.append(NCWarning(
                    rule=RULE_INLINE_COMMENT,
                    line=line_no,
                    column=paren + 1,
                    message="inline comment; comments must be on their own line",
                ))
            code = _PAREN_SPAN.sub(lambda m: ' ' * len(m.group()), content)
            code = code.split(';', 1)[0]
            for m in _WORD.finditer(code):
                letter, text = m.group(1).upper(), m.group(2)
                if letter == 'G' and '.' in text:
                    warnings.append(NCWarning(
                        rule=RULE_G_DECIMAL,
                        line=line_no,
                        column=m.start() + 1,
                        message=f"decimal G-code G{text} is not supported",
                    ))
                    continue
                if letter not in 'GM' or '.' in text:
                    continue
                num = int(text)
                if num not in (SUPPORTED_G if letter == 'G' else SUPPORTED_M):
                    rule = RULE_G_UNSUPPORTED if letter == 'G' else RULE_M_UNSUPPORTED
                    warnings.append(NCWarning(
                        rule=rule,
                        line=line_no,
                        column=m.start() + 1,
                        message=f"{letter}{num:02d} is not a supported MDX code",
                    ))
                    continue
                if letter == 'G' and len(text) == 1:
                    warnings.append(NCWarning(
                        rule=RULE_G_ONE_DIGIT,
                        line=line_no,
                        column=m.start() + 1,
                        message=f"G-code must have two digits: write G0{text}",
                    ))
                if letter == 'M' and num == 3:
                    spindle_on, spindle_reported = True, False
                elif letter == 'M' and num in (5, 2, 30):
                    spindle_on = False
                elif (letter == 'G' and num in (1, 2, 3)
                      and not spindle_on and not spindle_reported):
                    spindle_reported = True
                    warnings.append(NCWarning(
                        rule=RULE_SPINDLE_OFF,
                        line=line_no,
                        column=m.start() + 1,
                        message="cutting move before spindle on (M03); "
                                "the machine will fault",
                    ))
            continue
        if not content.endswith(')'):
            warnings.append(NCWarning(
                rule=RULE_PAREN_UNCLOSED,
                line=line_no,
                column=1,
                message="comment opens with '(' but does not close with ')'",
            ))
            continue
        middle = content[1:-1]
        for j, ch in enumerate(middle):
            if ch in '()':
                # +1 to skip the outer '(', +1 to convert 0-based to 1-based.
                col = j + 2
                warnings.append(NCWarning(
                    rule=RULE_PAREN_EMBEDDED,
                    line=line_no,
                    column=col,
                    message="embedded parenthesis in comment",
                ))
                break
    return warnings


def parse_nc_blocks(data: bytes) -> list:
    """Split NC/RML file bytes into delimiter-terminated blocks.

    Faithful to FUN_0040bc92 in VP_MDX40A.exe:
      - scans for CR or LF;
      - CRLF is consumed as a single delimiter (LF after CR is eaten);
      - each block is data[offsets[k]:offsets[k+1]] — i.e. includes its
        trailing delimiter byte(s) **as they appeared in the source**;
      - empty lines produce single-byte blocks (just the delimiter);
      - any trailing data after the final delimiter is the last block,
        with no synthetic delimiter appended.

    The counter at GET 0x0200 advances by exactly len(block), so any
    normalisation (e.g. promoting LF → CRLF) would break the expected-vs-
    actual counter math used by CutJob.service.

    This function only parses — it does not validate. Use ``check_nc()``
    on the decoded blocks for syntax checks.
    """
    offsets = [0]
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        if c == 0x0D:                                # CR
            if i + 1 < n and data[i + 1] == 0x0A:    # CRLF — consume both
                i += 1
            offsets.append(i + 1)
        elif c == 0x0A:                              # bare LF
            offsets.append(i + 1)
        i += 1
    blocks = [data[offsets[k]:offsets[k+1]] for k in range(len(offsets) - 1)]
    if offsets[-1] < n:                              # tail with no trailing delimiter
        blocks.append(data[offsets[-1]:])
    return blocks


class NCLintError(ValueError):
    """Raised by :func:`load_nc_blocks` when a file has lint warnings.

    Carries the parsed ``blocks`` and the full ``warnings`` list so callers
    can render rich diagnostics; ``str(exc)`` is a one-line summary of the
    first warning.
    """
    def __init__(self, blocks: Sequence[bytes], warnings: Sequence[NCWarning]):
        self.blocks = blocks
        self.warnings = warnings
        first = warnings[0]
        extra = f" (+{len(warnings) - 1} more)" if len(warnings) > 1 else ""
        super().__init__(
            f"line {first.line}:{first.column} [rule {first.rule}] "
            f"{first.message}{extra}"
        )


def load_nc_blocks(data: bytes) -> list[bytes]:
    """Parse *data* into blocks and lint them.

    Raises ``NCLintError`` (a ``ValueError``) if any rule fires, or plain
    ``ValueError`` if there are no blocks. Needs no machine, so it can run
    before USB discovery.
    """
    blocks = parse_nc_blocks(data)
    if not blocks:
        raise ValueError(f"No NC blocks found in payload ({len(data)} bytes)")
    warnings = check_nc(blocks)
    if warnings:
        raise NCLintError(blocks, warnings)
    return blocks


class CutJob:
    IDLE  = 'idle'
    STEP  = 'step'
    RUN   = 'run'
    PARKING = 'parking'   # park asked for: draining the mill's buffer, then raising Z and stopping the spindle
    PARKED  = 'parked'    # bracket closed, Z up, spindle off; manual moves allowed; r resumes
    DONE  = 'done'
    ERROR = 'error'

    _WAIT_TIMEOUT = 60.0   # seconds to wait for NC counter to advance after a block
    # The counter only advances when the mill pulls a block from its buffer, so
    # a queue of long moves legitimately stalls it for minutes. The watchdog is
    # therefore restarted whenever any axis has travelled this far (mm, or deg
    # for A) since the last restart: only a mill that is neither consuming nor
    # moving counts as stuck.
    _MOTION_RESET_MM = 1.0

    # Parking. The mill executes a buffer of already-accepted blocks, so a park is only
    # complete once CMD_MOVE and MOVING have both been clear for _PAUSE_SETTLE_S (CMD_MOVE
    # can blink off inside a healthy job, so one clear sample is not enough). Z is then
    # raised to machine Z0 (top of travel) and the spindle stopped.
    _PAUSE_SETTLE_S = 2.0
    _RAISE_SETTLE_S = 0.5
    _RAISE_TIMEOUT  = 120.0
    _Z_TOP_TOL_MM   = 0.05
    _XY_TOL_MM      = 0.05

    # Resuming. Moves at machine Z0 (top of travel) never hit the work, so the first move to the
    # restart X/Y is done by the host at machine Z0 before any NC is sent; the program's own
    # preamble then rapids down to the clearance Z and makes the slow final descent.

    # ── Construction ──────────────────────────────────────────────────────────

    def __init__(self, machine: _machine.MDX40A, blocks: list[bytes], filename: str = ''):
        self._m        = machine
        self._blocks   = blocks
        self._filename = filename
        self._idx      = 0
        self._state    = self.IDLE
        self._error: Optional[str] = None
        self._bracket_open  = False
        self._in_flight     = False
        self._wait_expected = 0
        self._wait_deadline = 0.0
        self._wait_anchor: Optional[tuple] = None   # axis position when the watchdog last restarted
        self._elapsed_acc   = 0.0            # seconds spent in RUN before the current stretch
        self._run_t0: Optional[float] = None  # monotonic start of the current RUN stretch
        self._estimate_s: Optional[float] = None
        self.resume_plan = None              # set by from_bytes when resuming part-way
        self._source_blocks = blocks         # the file as loaded: what a resume plan is built from
        self._base_name = filename
        self._resume_opts: dict = {}         # safe_z / plunge_feed given for the first resume
        self._pause_phase: Optional[str] = None
        self._held = False                   # STEP reached by hold() rather than by stepping from IDLE
        self._approach: Optional[str] = None   # None | 'lift' | 'xy': host-side move to the restart point
        self._approach_target: Optional[tuple] = None   # machine (x, y, a) of the restart point
        self._phase_t0: Optional[float] = None       # monotonic: start of the current phase
        self._clear_since: Optional[float] = None    # monotonic: when the bits we wait on last went clear

    @classmethod
    def from_bytes(cls, machine: _machine.MDX40A, data: bytes, filename: str = '',
                   resume_line: Optional[int] = None, resume_safe_z: Optional[float] = None,
                   resume_plunge_feed: Optional[float] = None) -> 'CutJob':
        """Parse *data* into blocks and return a CutJob ready to be started.

        Runs ``check_nc()`` on the parsed blocks and rejects the file with
        ``ValueError`` if any warnings fire — streaming a syntactically
        bad file would crash mid-job.

        With *resume_line*, the job starts part-way through: the blocks before that line are
        replayed to restore the machine state and replaced by a short preamble (see
        :mod:`rollingmill.resume`). The plan is kept on ``job.resume_plan``.
        """
        blocks = load_nc_blocks(data)
        source = blocks
        base_name = filename
        plan = None
        if resume_line is not None:
            from .resume import resume_plan
            plan = resume_plan(blocks, resume_line, safe_z=resume_safe_z,
                               plunge_feed=resume_plunge_feed)
            blocks = plan.blocks
            filename = f"{filename} (resume line {plan.line})"
        job = cls(machine, blocks, filename)
        job.resume_plan = plan
        job._source_blocks = source
        job._base_name = base_name
        job._resume_opts = {'safe_z': resume_safe_z, 'plunge_feed': resume_plunge_feed}
        return job

    @classmethod
    def from_file(cls, machine: _machine.MDX40A, path: str, **resume) -> 'CutJob':
        """Read *path*, parse into blocks, return a CutJob ready to be started.

        Keyword arguments (``resume_line``, ``resume_safe_z``, ``resume_plunge_feed``) are passed
        to :meth:`from_bytes`.
        """
        with open(path, 'rb') as fh:
            data = fh.read()
        return cls.from_bytes(machine, data, os.path.basename(path), **resume)

    # ── Read-only status ──────────────────────────────────────────────────────

    @property
    def filename(self) -> str:
        return self._filename

    @property
    def state(self) -> str:
        return self._state

    @property
    def block_idx(self) -> int:
        return self._idx

    @property
    def total(self) -> int:
        return len(self._blocks)

    @property
    def error(self) -> Optional[str]:
        return self._error

    @property
    def in_flight(self) -> bool:
        return self._in_flight

    @property
    def estimated_s(self) -> float:
        """Linter's estimated run time for the whole job, in seconds (computed once, lazily)."""
        if self._estimate_s is None:
            from .estimate import estimate_time
            self._estimate_s = estimate_time(self._blocks).total_s
        return self._estimate_s

    @property
    def elapsed_s(self) -> float:
        """Wall-clock seconds spent streaming (RUN state); held / parked / stepping time is not counted."""
        live = time.monotonic() - self._run_t0 if self._run_t0 is not None else 0.0
        return self._elapsed_acc + live

    def _stop_clock(self) -> None:
        if self._run_t0 is not None:
            self._elapsed_acc += time.monotonic() - self._run_t0
            self._run_t0 = None

    # Action predicates — each one corresponds to exactly one control method.
    # UI code should ask these rather than inspecting `state` directly.

    @property
    def can_run(self) -> bool:
        """True iff calling run() would do something. False while RUN or after DONE/ERROR."""
        return self._state in (self.IDLE, self.STEP)

    @property
    def can_step(self) -> bool:
        """True iff calling step() would send a block. False while RUN, after
        DONE/ERROR, or while a block is already in flight."""
        return self._state in (self.IDLE, self.STEP) and not self._in_flight

    @property
    def in_progress(self) -> bool:
        """True while the job has started streaming and not finished (STEP or RUN): an NC bracket is
        open on the machine (a park still in progress counts: the mill is still cutting). A job
        that is loaded but not started (IDLE), parked, or already finished (DONE/ERROR) is not
        in progress, so setup actions such as the Z0 probe and manual moves are fine."""
        return self._state in (self.STEP, self.RUN, self.PARKING)

    @property
    def can_hold(self) -> bool:
        """True iff calling hold() would stop a running job after its in-flight block."""
        return self._state == self.RUN

    @property
    def can_park(self) -> bool:
        """True iff calling park() would start parking the job (running, or held / stepping)."""
        return self._state in (self.RUN, self.STEP)

    @property
    def held(self) -> bool:
        """True while the job sits in STEP because the operator held it mid-run."""
        return self._held and self._state == self.STEP

    @property
    def can_resume(self) -> bool:
        """True iff calling resume() would restart a parked job."""
        return self._state == self.PARKED

    @property
    def can_restart(self) -> bool:
        """True iff calling restart() would rewind a finished or failed job."""
        return self._state in (self.DONE, self.ERROR)

    def orig_line_at(self, idx: int) -> Optional[int]:
        """For a resumed job, the 1-based line of block *idx* in the original file (None for
        preamble blocks, and for any job that was not resumed): the number to give
        --resume-line to restart from that block."""
        return self.resume_plan.orig_line(idx) if self.resume_plan else None

    def line_at(self, idx: int) -> str:
        """Return the decoded text of block *idx*, or '' if out of range."""
        if 0 <= idx < len(self._blocks):
            return self._blocks[idx].rstrip(b'\r\n').decode('ascii', errors='replace')
        return ''

    # ── Control ───────────────────────────────────────────────────────────────
    #
    # Each method is a no-op when its corresponding `can_*` predicate is False,
    # so callers can fire them unconditionally if they prefer.

    def run(self) -> None:
        """Switch to run mode. If a block is in flight, the ack auto-advances
        to the next block; otherwise the next block is sent immediately."""
        if not self.can_run:
            return
        self._state = self.RUN
        self._held = False
        if self._run_t0 is None:
            self._run_t0 = time.monotonic()
        if not self._in_flight:
            if self._idx == 0 and self._begin_approach():
                return
            self._send_next_or_finish()

    def step(self) -> None:
        """Send the next block, then park in STEP mode after the ack.
        Idempotently switches to STEP from IDLE."""
        if not self.can_step:
            return
        self._state = self.STEP
        self._send_next_or_finish()

    def hold(self) -> None:
        """Hold a running job: the in-flight block completes, then the job sits in STEP with
        the spindle still on and the tool where it is. step() sends single blocks from here and
        run() carries on; park() takes the tool out of the cut."""
        if not self.can_hold:
            return
        self._state = self.STEP
        self._held = True
        self._stop_clock()

    def park(self) -> None:
        """Park the job. No new blocks are sent; the in-flight block is acked, the mill is left
        to finish everything it has already accepted, then Z is raised to machine Z0 and the
        spindle stopped (see ``service``). The state is PARKING until that is done, then PARKED,
        from which resume() rebuilds the program."""
        if not self.can_park:
            return
        self._state = self.PARKING
        self._pause_phase = 'drain'
        self._clear_since = None
        self._held = False
        self._stop_clock()          # the mill is finishing its buffer, but the operator has stopped the job

    def _next_source_line(self) -> int:
        """1-based line of the original file holding the first block not yet executed."""
        plan = self.resume_plan
        if plan is None:
            return self._idx + 1
        line = plan.orig_line(self._idx)
        return plan.line if line is None else line     # None: parked inside the generated preamble

    def resume(self) -> Optional[str]:
        """Continue a parked job: rebuild the program to resume from the first block that was
        not executed (see :mod:`rollingmill.resume`), then run it.

        Returns None on success, or a message (the job stays PARKED) if no safe resume plan
        can be made.
        """
        if not self.can_resume:
            return None
        from .resume import ResumeError, resume_plan
        line = self._next_source_line()
        try:
            plan = resume_plan(self._source_blocks, line, **{k: v for k, v in self._resume_opts.items()
                                                              if v is not None})
        except (ResumeError, ValueError) as exc:
            return str(exc)
        self._blocks      = plan.blocks
        self.resume_plan  = plan
        self._filename    = f"{self._base_name} (resume line {plan.line})"
        self._idx         = 0
        self._estimate_s  = None
        self._error       = None
        self._in_flight   = False
        self._pause_phase = None
        self._approach    = None
        self._state       = self.STEP         # run() takes it from here
        self.run()
        return None

    def restart(self) -> None:
        """Rewind to block 0 and return to IDLE. Only allowed when DONE/ERROR
        — restarting mid-job would desync the NC counter math."""
        if not self.can_restart:
            return
        self._idx       = 0
        self._elapsed_acc = 0.0
        self._run_t0    = None
        self._error     = None
        self._in_flight = False
        self._state     = self.IDLE
        # Bracket was closed on entering DONE/ERROR; _send_next_or_finish reopens it.

    def abort(self) -> None:
        """Stop immediately and enter ERROR state. Always allowed."""
        self._error     = 'aborted'
        self._approach  = None
        self._in_flight = False
        self._state     = self.ERROR
        self._close_bracket()

    # ── Per-tick service ──────────────────────────────────────────────────────

    def service(self) -> None:
        """Advance the state machine by one step. Call once per main-loop tick.

        With no block in flight, this is a no-op — the next outgoing block
        is triggered by next_block() (STEP) or by start_run() / by the
        ack-handler chaining the next send (RUN).
        """
        if not self._in_flight:
            if self._state == self.PARKING:
                self._service_pausing()
            elif self._approach and self._state == self.RUN:
                self._service_approach()
            return
        v = self._m.get_nc_bytes_processed()
        if v >= 0 and v == self._wait_expected:
            self._in_flight = False
            self._idx += 1
            if self._idx >= len(self._blocks):
                self._state = self.DONE          # the last block went out before the pause took hold
                self._close_bracket()
            elif self._state == self.RUN:
                self._send_next_or_finish()
            elif self._state == self.PARKING:
                self._clear_since = None
            return
        # Counter not yet at expected — check if the firmware has flagged an
        # error (e.g. illegal block, wrong command-set mode). The error bit
        # (ping bit 20) stays set until power-cycled, so polling per-tick
        # surfaces the rejection at the offending block rather than after the
        # WAIT_TIMEOUT.
        if self._m.has_device_error():
            block_text = self.line_at(self._idx)
            self._set_error(
                f"firmware error bit set after block {self._idx} ({block_text!r}); "
                f"counter at {v}, expected {self._wait_expected}"
            )
            return
        self._note_motion()
        if time.monotonic() > self._wait_deadline:
            self._set_error(
                f"timeout waiting for NC counter (have {v}, expected {self._wait_expected})"
            )

    # ── Pausing ───────────────────────────────────────────────────────────────

    def _service_pausing(self) -> None:
        """drain → (close bracket, raise Z to machine 0) → spindle off → PARKED."""
        now = time.monotonic()
        st = self._m.state
        if self._pause_phase == 'drain':
            busy = (not st.ready) or bool(st.flags & (_machine.FLAG_CMD_MOVE | _machine.FLAG_MOVING))
            if busy:
                self._clear_since = None
                return
            if self._clear_since is None:
                self._clear_since = now
            if now - self._clear_since < self._PAUSE_SETTLE_S:
                return
            self._close_bracket()
            self._clear_since = None
            if st.z_mm < -self._Z_TOP_TOL_MM:
                self._m.move_to_machine_pos(st.x_mm, st.y_mm, 0.0, st.a_deg)
                self._pause_phase = 'raise'
                self._phase_t0 = now
            else:
                self._pause_phase = 'stop'
        if self._pause_phase == 'raise':
            up   = st.z_mm >= -self._Z_TOP_TOL_MM
            idle = not (st.flags & (_machine.FLAG_MOVING | _machine.FLAG_CMD_MOVE))
            if up and idle:
                if self._clear_since is None:
                    self._clear_since = now
                if now - self._clear_since >= self._RAISE_SETTLE_S:
                    self._pause_phase = 'stop'
            else:
                self._clear_since = None
                if now - (self._phase_t0 or now) > self._RAISE_TIMEOUT:
                    self._set_error("timeout raising Z while pausing")
                    return
        if self._pause_phase == 'stop':
            self._m.spindle_off()
            self._pause_phase = None
            self._state = self.PARKED
            self._stop_clock()

    # ── Approach to the restart point (resumed jobs) ──────────────────────────

    @property
    def approaching(self) -> bool:
        """True while the host is moving the tool to the restart X/Y at machine Z0."""
        return self._approach is not None

    def _restart_target(self) -> Optional[tuple]:
        """Machine (x, y, a) of the resume point, or None if it cannot be worked out."""
        plan = self.resume_plan
        if plan is None or 'X' not in plan.start or 'Y' not in plan.start:
            return None
        if plan.wcs is not None:
            origin = self._m.get_wcs_origin(3 + (plan.wcs - 54))     # G54..G59 = slots 3..8
        else:
            # No G54-G59 in force: the program's coordinates are machine coordinates. The WCS
            # selected in the UI only changes the position display and plays no part here.
            origin = (0.0, 0.0, 0.0, 0.0)
        if origin is None:
            return None
        ox, oy, _, oa = origin
        a = plan.start.get('A')
        return (ox + plan.start['X'], oy + plan.start['Y'],
                oa + a if a is not None else self._m.state.a_deg)

    def _begin_approach(self) -> bool:
        """Start the machine-Z0 move to the restart point. False if there is nothing to do
        (not a resumed job) or it cannot be computed, in which case the program's own
        preamble does the move."""
        if self.resume_plan is None or not self.resume_plan.start:
            return False
        target = self._restart_target()
        if target is None:
            log.warning("Resume: cannot work out the restart point in machine coordinates; "
                                 "the program will move there itself at the clearance Z")
            return False
        st = self._m.state
        self._approach_target = target
        self._phase_t0 = time.monotonic()
        self._clear_since = None
        if st.z_mm < -self._Z_TOP_TOL_MM:
            self._approach = 'lift'
            self._m.move_to_machine_pos(st.x_mm, st.y_mm, 0.0, st.a_deg)
        else:
            self._approach = 'xy'
            self._m.move_to_machine_pos(target[0], target[1], 0.0, target[2])
        return True

    def _settled(self, now: float, ok: bool) -> bool:
        """True once *ok* has held, with the mill's move bits clear, for _RAISE_SETTLE_S."""
        st = self._m.state
        idle = not (st.flags & (_machine.FLAG_MOVING | _machine.FLAG_CMD_MOVE))
        if ok and idle:
            if self._clear_since is None:
                self._clear_since = now
            return now - self._clear_since >= self._RAISE_SETTLE_S
        self._clear_since = None
        return False

    def _service_approach(self) -> None:
        """lift Z to machine 0 (if it is below) → move X/Y/A there at Z0 → send the program."""
        now = time.monotonic()
        st = self._m.state
        tx, ty, ta = self._approach_target
        if self._approach == 'lift':
            if self._settled(now, st.z_mm >= -self._Z_TOP_TOL_MM):
                self._approach = 'xy'
                self._phase_t0 = now
                self._clear_since = None
                self._m.move_to_machine_pos(tx, ty, 0.0, ta)
        elif self._approach == 'xy':
            there = (abs(st.x_mm - tx) <= self._XY_TOL_MM and abs(st.y_mm - ty) <= self._XY_TOL_MM
                     and abs(st.a_deg - ta) <= self._XY_TOL_MM and st.z_mm >= -self._Z_TOP_TOL_MM)
            if self._settled(now, there):
                self._approach = None
                self._send_next_or_finish()
                return
        if self._approach and now - (self._phase_t0 or now) > self._RAISE_TIMEOUT:
            self._approach = None
            self._set_error("timeout moving to the restart point at machine Z0")

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _axis_pos(self) -> tuple:
        st = self._m.state
        return (st.x_mm, st.y_mm, st.z_mm, st.a_deg)

    def _note_motion(self) -> None:
        """Restart the ack watchdog if any axis has moved >= _MOTION_RESET_MM."""
        pos = self._axis_pos()
        a = self._wait_anchor
        if a is None or any(abs(p - q) >= self._MOTION_RESET_MM for p, q in zip(pos, a)):
            self._wait_anchor   = pos
            self._wait_deadline = time.monotonic() + self._WAIT_TIMEOUT

    def _send_next_or_finish(self) -> None:
        """Send self._blocks[self._idx]; or if no more blocks, transition to DONE."""
        if self._idx >= len(self._blocks):
            self._state = self.DONE
            self._close_bracket()
            return
        block = self._blocks[self._idx]
        try:
            self._ensure_bracket()
            before = self._m.get_nc_bytes_processed()
            if before < 0:
                self._set_error("get_nc_bytes_processed failed before bulk_write")
                return
            self._m.bulk_write(block)
            self._wait_expected = (before + len(block)) & 0xFFFFFFFF
            self._wait_deadline = time.monotonic() + self._WAIT_TIMEOUT
            self._wait_anchor   = self._axis_pos()
            self._in_flight     = True
        except Exception as exc:
            self._set_error(str(exc))

    def _ensure_bracket(self) -> None:
        if not self._bracket_open:
            self._m.begin_nc_job()
            sleep_inhibit.acquire()
            self._bracket_open = True

    def _close_bracket(self) -> None:
        self._stop_clock()          # every terminal transition (DONE / ERROR / abort) closes the bracket
        if self._bracket_open:
            self._m.end_nc_job()
            sleep_inhibit.release()
            self._bracket_open = False

    def _set_error(self, msg: str) -> None:
        self._error     = msg
        self._approach  = None
        self._in_flight = False
        self._state     = self.ERROR
        self._close_bracket()
