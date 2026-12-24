"""CutJob state-machine tests.

Drives `CutJob` over an `MdxMockUSB` subclass that fakes the NC bytes-processed
counter (GET 0x0200): `bulk_write` advances the counter by `len(data)` so the
next poll matches the expected value and the job acks immediately, mirroring
the firmware's per-block ack on real hardware.
"""

import pytest

from rollingmill.check import main as check_main
from rollingmill.cutjob import (
    CutJob,
    NCWarning,
    RULE_PAREN_EMBEDDED,
    RULE_PAREN_UNCLOSED,
    check_nc,
    parse_nc_blocks,
)
from rollingmill.machine import MDX40A
from rollingmill.usb import MdxMockUSB


class _AckingMockUSB(MdxMockUSB):
    """Mock that completes each bulk_write by advancing the NC counter."""

    def __init__(self) -> None:
        super().__init__()
        self._processed = 0

    def vend_get(self, wValue: int, length: int) -> bytes:
        if wValue == 0x0200 and length >= 4:
            return self._processed.to_bytes(4, 'big')
        return super().vend_get(wValue, length)

    def bulk_write(self, data: bytes) -> int:
        self._processed = (self._processed + len(data)) & 0xFFFFFFFF
        return len(data)


def _new_job(payload: bytes = b'G00 X0.0\rG00 Y0.0\rG00 Z0.0\r') -> CutJob:
    m = MDX40A(_AckingMockUSB())
    return CutJob.from_bytes(m, payload, 'test.nc')


def test_step_from_idle_auto_arms_and_acks():
    job = _new_job()
    assert (job.state, job.block_idx, job.in_flight) == (CutJob.IDLE, 0, False)

    job.step()
    job.service()
    # After ack the job parks back in STEP with no flight, ready for the next step().
    assert (job.state, job.block_idx, job.in_flight) == (CutJob.STEP, 1, False)


def test_run_auto_advances_to_done():
    job = _new_job()
    job.run()
    for _ in range(10):
        job.service()
    assert (job.state, job.block_idx, job.in_flight) == (CutJob.DONE, job.total, False)


def test_restart_only_allowed_from_done_or_error():
    job = _new_job()

    # Mid-job: restart is rejected.
    job.step()
    job.restart()
    assert job.state == CutJob.STEP and job.block_idx == 0
    job.service()                                              # land the ack
    assert job.block_idx == 1

    # Drive to DONE, then restart.
    job.run()
    for _ in range(10):
        job.service()
    assert job.state == CutJob.DONE

    job.restart()
    assert (job.state, job.block_idx, job.in_flight, job.error) == \
           (CutJob.IDLE, 0, False, None)


def test_park_during_run_preserves_in_flight():
    """`pause` doesn't cancel the in-flight block — on the next ack the job stays in
    PARKING (draining) rather than sending the next block."""
    job = _new_job()
    job.run()
    assert (job.state, job.in_flight) == (CutJob.RUN, True)

    job.park()
    assert (job.state, job.in_flight) == (CutJob.PARKING, True)

    job.service()   # ack lands; PARKING means we do not chain the next block
    assert (job.state, job.block_idx, job.in_flight) == (CutJob.PARKING, 1, False)


def test_restart_then_rerun_completes_again():
    """After a full DONE → restart cycle, the job can be run to completion again."""
    job = _new_job()
    job.run()
    for _ in range(10):
        job.service()
    assert job.state == CutJob.DONE

    job.restart()
    job.run()
    for _ in range(10):
        job.service()
    assert (job.state, job.block_idx) == (CutJob.DONE, job.total)


def test_can_predicates_track_state():
    """The can_* predicates are what the TUI uses to gate keys; this pins
    them across the typical lifecycle."""
    job = _new_job()
    # IDLE: can run or step; cannot pause or restart.
    assert (job.can_run, job.can_step, job.can_hold, job.can_restart) == \
           (True, True, False, False)

    # RUN with block in flight: only pause.
    job.run()
    assert (job.can_run, job.can_step, job.can_hold, job.can_restart) == \
           (False, False, True, False)

    # PARKING: nothing to press until the mill has stopped.
    job.park()
    assert (job.can_run, job.can_step, job.can_hold, job.can_restart, job.can_resume) == \
           (False, False, False, False, False)

    # PARKED: only resume.
    job._state = CutJob.PARKED
    assert (job.can_run, job.can_step, job.can_hold, job.can_restart, job.can_resume) == \
           (False, False, False, False, True)

    # STEP no flight: both r and x have meaning.
    job = _new_job()
    job.step()
    job.service()
    assert (job.can_run, job.can_step, job.can_hold, job.can_restart) == \
           (True, True, False, False)

    # DONE: only restart.
    job.run()
    for _ in range(10):
        job.service()
    assert (job.can_run, job.can_step, job.can_hold, job.can_restart) == \
           (False, False, False, True)


# ---- check_nc: comment-paren validation -----------------------------------

def test_parse_nc_blocks_does_not_validate():
    """parse_nc_blocks is a pure parser now — validation lives in check_nc."""
    # Would previously have raised; the parser should now return blocks
    # untouched even when a comment has embedded parens.
    blocks = parse_nc_blocks(b"(this (is) bad)\n")
    assert len(blocks) == 1


def test_check_nc_accepts_parse_nc_blocks_output_directly():
    """check_nc takes the raw bytes output of parse_nc_blocks; no decoding
    needed at the call site."""
    blocks = parse_nc_blocks(b"(hello)\nG00 X1.0\n(more)\n")
    assert list(check_nc(blocks)) == []


def test_check_nc_clean_file_returns_no_warnings():
    blocks = [b"(hello)\n", b"G00 X1.0\n", b"(more)\n"]
    assert list(check_nc(blocks)) == []


def test_check_nc_flags_embedded_close_paren():
    blocks = [b"G00 X1.0\n", b"(this (is) bad)\n", b"G00 Y2.0\n"]
    warnings = check_nc(blocks)
    assert len(warnings) == 1
    w = warnings[0]
    assert (w.rule, w.line) == (RULE_PAREN_EMBEDDED, 2)
    assert isinstance(w, NCWarning)


def test_check_nc_flags_embedded_open_paren():
    warnings = check_nc([b"(outer (inner)\n"])
    assert len(warnings) == 1
    assert warnings[0].rule == RULE_PAREN_EMBEDDED
    assert warnings[0].line == 1


def test_check_nc_flags_unclosed_comment():
    blocks = [b"G00 X1.0\n", b"G00 Y2.0\n", b"(forgot to close\n",
              b"G00 Z3.0\n"]
    warnings = check_nc(blocks)
    assert len(warnings) == 1
    assert warnings[0].rule == RULE_PAREN_UNCLOSED
    assert warnings[0].line == 3


def test_check_nc_paren_rules_ignore_non_comment_lines():
    # A code line that happens to contain '(' or ')' mid-stream is not a
    # comment line, so rules 1 and 2 do not apply (rule 5 flags it instead).
    warnings = check_nc([b"G00 X1.0 ( inline ) F100\n"])
    assert [w.rule for w in warnings] == [5]


def test_check_nc_locates_column_of_first_embedded_paren():
    # '(ab)cd)' — first embedded ')' is at content[3] (0-based), so
    # 1-based column 4.
    warnings = check_nc([b"(ab)cd)\n"])
    assert len(warnings) == 1
    assert warnings[0].column == 4


def test_check_nc_accepts_empty_comment():
    assert list(check_nc([b"()\n"])) == []


def test_check_nc_reports_all_warnings_not_just_first():
    """The lint should surface every issue so the user can fix in one pass."""
    blocks = [b"(bad (one))\n", b"G00 X1.0\n", b"(unclosed\n"]
    warnings = check_nc(blocks)
    assert len(warnings) == 2
    rules = sorted(w.rule for w in warnings)
    assert rules == sorted([RULE_PAREN_EMBEDDED, RULE_PAREN_UNCLOSED])


# ---- from_bytes: gate the TUI streamer on check_nc ------------------------

def test_from_bytes_rejects_files_with_warnings():
    m = MDX40A(_AckingMockUSB())
    with pytest.raises(ValueError) as exc:
        CutJob.from_bytes(m, b"(bad (paren))\n", "x.nc")
    assert "rule 1" in str(exc.value)


# ---- main(): lint CLI -----------------------------------------------------

def test_main_clean_file_returns_zero(tmp_path, capsys):
    p = tmp_path / "clean.nc"
    p.write_bytes(b"(ok)\nG00 X1.0\n")
    rc = check_main([str(p)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "OK" in out


def test_main_reports_warnings_in_three_line_format(tmp_path, capsys):
    """When validation fails, the CLI prints a one-line banner first, then
    three lines per warning (header, source, caret). capsys captures
    non-TTY stdout, so ANSI codes are absent."""
    p = tmp_path / "bad.nc"
    p.write_bytes(b"G00 X1.0\n(bad (paren))\n")
    rc = check_main([str(p)])
    captured = capsys.readouterr()
    assert rc == 1
    out_lines = captured.out.splitlines()
    # Banner + 3 lines per warning. Only one warning here.
    assert len(out_lines) == 4
    assert out_lines[0] == "Input file failed validation:"
    assert out_lines[1] == f"{p}:2:6: [rule 1] embedded parenthesis in comment"
    assert out_lines[2] == "(bad (paren))"
    # Column 6 → 5 leading spaces, then the caret under the embedded '('.
    assert out_lines[3] == "     ^"


def test_main_caret_under_unclosed_comment_is_column_one(tmp_path, capsys):
    p = tmp_path / "unclosed.nc"
    p.write_bytes(b"(forgot to close\n")
    rc = check_main([str(p)])
    out_lines = capsys.readouterr().out.splitlines()
    assert rc == 1
    # out_lines[0] is the banner; [1] header, [2] source, [3] caret.
    assert out_lines[0] == "Input file failed validation:"
    assert out_lines[2] == "(forgot to close"
    assert out_lines[3] == "^"


# ---- TUI: lint runs before USB --------------------------------------------

def test_tui_main_bails_on_bad_file_before_usb(tmp_path, monkeypatch, capsys):
    """Running ``python -m rollingmill.tui --file bad.nc`` should print the
    warnings and exit *before* MdxUSB.discover() is invoked — there's no
    point handshaking the mill only to abort after reading the file."""
    p = tmp_path / "bad.nc"
    p.write_bytes(b"G00 X1.0\n(bad (paren))\n")

    # Sentinel that fails the test if USB discovery is reached.
    from rollingmill import usb as usb_mod
    def _boom():
        raise AssertionError("MdxUSB.discover() was called before lint check")
    monkeypatch.setattr(usb_mod.MdxUSB, "discover", staticmethod(_boom))

    from rollingmill import tui as tui_mod
    rc = tui_mod.main(["--file", str(p)])
    assert rc == 1
    out = capsys.readouterr().out
    assert f"{p}:2:6:" in out
    assert "embedded parenthesis" in out


def test_main_usage_error_returns_two(capsys):
    rc = check_main([])
    assert rc == 2
    assert "usage" in capsys.readouterr().err.lower()


def test_main_missing_file_returns_two(tmp_path, capsys):
    rc = check_main([str(tmp_path / "nonexistent.nc")])
    assert rc == 2
    assert capsys.readouterr().err  # some error message printed


def test_in_progress_only_while_stepping_or_running():
    job = _new_job()
    assert not job.in_progress            # loaded, not started: setup actions are fine
    job.step()
    assert job.in_progress                # stepping: an NC bracket is open
    job.run()
    while job.state == CutJob.RUN:
        job.service()
    assert job.state == CutJob.DONE and not job.in_progress
    job.restart()
    assert not job.in_progress
    job.run()
    job.abort()
    assert job.state == CutJob.ERROR and not job.in_progress


def test_elapsed_clock_runs_only_while_running(monkeypatch):
    from rollingmill import cutjob as cj

    now = [100.0]
    monkeypatch.setattr(cj.time, "monotonic", lambda: now[0])
    job = cj.CutJob(object(), [b"G01 X1 F600\n"], "x.nc")
    assert job.elapsed_s == 0 and job.estimated_s > 0
    job._state, job._run_t0 = job.RUN, now[0]
    now[0] += 5
    assert job.elapsed_s == 5
    job.park()
    now[0] += 50                      # paused time is not counted
    assert job.elapsed_s == 5


# ── ack watchdog restarts while the mill is moving ───────────────────────────

class _StalledMockUSB(MdxMockUSB):
    """Counter never advances, so every block stays in flight."""

    def vend_get(self, wValue: int, length: int) -> bytes:
        if wValue == 0x0200 and length >= 4:
            return (0).to_bytes(4, 'big')
        return super().vend_get(wValue, length)


def _stalled_job(monkeypatch):
    m = MDX40A(_StalledMockUSB())
    job = CutJob.from_bytes(m, b'G00 X0.0\\rG00 Y0.0\\r', 'test.nc')
    clock = [1000.0]
    monkeypatch.setattr('rollingmill.cutjob.time.monotonic', lambda: clock[0])
    job.run()
    return m, job, clock


def test_ack_timeout_fires_when_mill_is_not_moving(monkeypatch):
    m, job, clock = _stalled_job(monkeypatch)
    job.service()
    clock[0] += CutJob._WAIT_TIMEOUT + 1
    job.service()
    assert job.state == CutJob.ERROR
    assert 'timeout waiting for NC counter' in job.error


def test_ack_timeout_is_restarted_by_axis_motion(monkeypatch):
    m, job, clock = _stalled_job(monkeypatch)
    # Travel 2 mm every 40 s: well past one 60 s window in total, never stuck for 60 s.
    for i in range(1, 6):
        clock[0] += 40
        m.state.x_mm = 2.0 * i
        job.service()
        assert job.state == CutJob.RUN, f'errored at step {i}'
    # Then the mill stops moving for a full window: now it is a timeout.
    clock[0] += CutJob._WAIT_TIMEOUT + 1
    job.service()
    assert job.state == CutJob.ERROR


def test_sub_millimetre_creep_does_not_restart_the_watchdog(monkeypatch):
    m, job, clock = _stalled_job(monkeypatch)
    for i in range(1, 3):
        clock[0] += 25
        m.state.y_mm = 0.4 * i          # creeps to 0.8 mm, never 1 mm from the anchor
        job.service()
    clock[0] += 11                       # 61 s since the job started
    job.service()
    assert job.state == CutJob.ERROR


# ── pause: drain, raise Z, spindle off; resume rewrites the program ──────────

from rollingmill import machine as _mach                        # noqa: E402
from rollingmill.resume import resume_plan                      # noqa: E402
from tests.test_resume import PROGRAM                           # noqa: E402


class _PauseRig:
    """A CutJob over an acking mock with a controllable state block and clock."""

    def __init__(self, monkeypatch, payload: bytes = PROGRAM.encode(), **resume):
        self.m = MDX40A(_AckingMockUSB())
        self.m._state.raw = b'x'
        self.m._state.z_mm = -12.0
        self.m._state.x_mm, self.m._state.y_mm, self.m._state.a_deg = 30.0, 10.0, 0.0
        self.m._state.flags = _mach.FLAG_CMD_MOVE | _mach.FLAG_MOVING | _mach.FLAG_SPINDLE
        self.calls = []
        self.m.move_to_machine_pos = lambda *a, **k: self.calls.append(('move', a))
        self.m.spindle_off = lambda: self.calls.append(('spindle_off',))
        self.t = [1000.0]
        monkeypatch.setattr('rollingmill.cutjob.time.monotonic', lambda: self.t[0])
        self.job = CutJob.from_bytes(self.m, payload, 'part.nc', **resume)

    def tick(self, secs=0.0, n=1):
        for _ in range(n):
            self.t[0] += secs
            self.job.service()

    def finish_approach(self):
        """Play the mill's part of a resume approach: arrive wherever it was sent, then go idle."""
        for _ in range(50):
            if not self.job.approaching:
                return
            if self.calls and self.calls[-1][0] == 'move':
                x, y, z, a = self.calls[-1][1]
                self.m._state.x_mm, self.m._state.y_mm, self.m._state.z_mm, self.m._state.a_deg = x, y, z, a
            self.mill(flags=_mach.FLAG_SPINDLE)
            self.tick(0.3)
        raise AssertionError('approach never finished')

    def run_to(self, idx):
        self.job.run()
        self.finish_approach()
        for _ in range(10_000):
            if self.job.block_idx >= idx:
                return
            self.job.service()
        raise AssertionError('job never reached the block')

    def mill(self, flags=None, z=None):
        if flags is not None:
            self.m._state.flags = flags
        if z is not None:
            self.m._state.z_mm = z


def test_parking_waits_for_the_mill_to_stop_moving(monkeypatch):
    r = _PauseRig(monkeypatch)
    r.run_to(5)
    r.job.park()
    r.tick()                                   # ack lands, no further block goes out
    assert (r.job.state, r.job.block_idx, r.job.in_flight) == (CutJob.PARKING, 6, False)
    r.tick(5.0, n=10)                          # CMD_MOVE + MOVING still set: keep waiting
    assert r.job.state == CutJob.PARKING and r.calls == []
    assert r.job.in_progress                   # still streaming as far as key blocking goes


def test_park_needs_the_bits_clear_for_a_settle_period(monkeypatch):
    r = _PauseRig(monkeypatch)
    r.run_to(5)
    r.job.park(); r.tick()
    r.mill(flags=_mach.FLAG_SPINDLE)           # CMD_MOVE and MOVING clear
    r.tick(1.0)                                # starts the settle timer
    r.mill(flags=_mach.FLAG_SPINDLE | _mach.FLAG_CMD_MOVE)   # CMD_MOVE blinks back on
    r.tick(1.5)
    assert r.calls == []
    r.mill(flags=_mach.FLAG_SPINDLE)
    r.tick(1.0); r.tick(1.0)
    assert r.calls == []                       # not yet 2 s clear
    r.tick(1.5)
    assert r.calls == [('move', (30.0, 10.0, 0.0, 0.0))]   # X/Y/A kept, Z to machine 0


def test_park_raises_z_then_stops_the_spindle_then_is_paused(monkeypatch):
    r = _PauseRig(monkeypatch)
    r.run_to(5)
    r.job.park(); r.tick()
    r.mill(flags=_mach.FLAG_SPINDLE)
    r.tick(1.0); r.tick(2.5)
    assert [c[0] for c in r.calls] == ['move'] and r.job.state == CutJob.PARKING
    assert not r.job._bracket_open             # NC bracket closed before the direct move
    r.mill(flags=_mach.FLAG_SPINDLE | _mach.FLAG_MOVING, z=-6.0)
    r.tick(1.0)
    assert r.job.state == CutJob.PARKING       # still rising
    r.mill(flags=_mach.FLAG_SPINDLE, z=0.0)
    r.tick(0.1); r.tick(0.6)
    assert [c[0] for c in r.calls] == ['move', 'spindle_off']
    assert r.job.state == CutJob.PARKED and not r.job.in_progress and r.job.can_resume


def test_park_skips_the_raise_when_already_at_the_top(monkeypatch):
    r = _PauseRig(monkeypatch)
    r.mill(z=0.0)
    r.run_to(5)
    r.job.park(); r.tick()
    r.mill(flags=_mach.FLAG_SPINDLE)
    r.tick(1.0); r.tick(2.5)
    assert r.calls == [('spindle_off',)] and r.job.state == CutJob.PARKED


def test_park_raise_timeout_is_an_error(monkeypatch):
    r = _PauseRig(monkeypatch)
    r.run_to(5)
    r.job.park(); r.tick()
    r.mill(flags=_mach.FLAG_SPINDLE)
    r.tick(1.0); r.tick(2.5)                   # move issued, Z never arrives
    r.tick(CutJob._RAISE_TIMEOUT + 1)
    assert r.job.state == CutJob.ERROR and 'raising Z' in r.job.error


def _park_now(r):
    r.job.park(); r.tick()
    r.mill(flags=_mach.FLAG_SPINDLE, z=0.0)
    r.tick(1.0); r.tick(2.5)
    assert r.job.state == CutJob.PARKED


def test_resume_rebuilds_the_program_from_the_next_unexecuted_line(monkeypatch):
    r = _PauseRig(monkeypatch)
    r.run_to(12)                               # block 12 (line 13) is in flight when we pause
    _park_now(r)
    assert r.job.block_idx == 13               # it completes; the next unexecuted block is line 14
    r.calls.clear()
    assert r.job.resume() is None
    j = r.job
    assert j.state == CutJob.RUN and j.approaching and not j.in_flight   # nothing sent yet
    r.finish_approach()
    assert j.state == CutJob.RUN and j.in_flight and j.block_idx == 0
    assert j.resume_plan.line == 14 and j.filename == 'part.nc (resume line 14)'
    assert j.resume_plan.preamble and j.line_at(0) == j.resume_plan.preamble[0]
    assert j.total == len(j.resume_plan.blocks) == len(r.job._blocks)
    assert j.orig_line_at(len(j.resume_plan.preamble)) == 14


def test_resume_of_a_resumed_job_maps_back_to_the_original_file(monkeypatch):
    r = _PauseRig(monkeypatch, resume_line=14)
    n = len(r.job.resume_plan.preamble)
    r.run_to(n + 1)                            # preamble, line 14 done, line 15 in flight
    _park_now(r)
    assert r.job.resume() is None
    assert r.job.resume_plan.line == 16        # next unexecuted original line
    assert r.job.filename == 'part.nc (resume line 16)'


def test_parking_inside_the_preamble_restarts_the_whole_preamble(monkeypatch):
    r = _PauseRig(monkeypatch, resume_line=14)
    r.run_to(2)
    _park_now(r)
    assert r.job.resume() is None and r.job.resume_plan.line == 14


def test_resume_refusal_keeps_the_job_paused(monkeypatch):
    prog = b"G21\nG90\nS8000\nM03\nG00 Z5.0\nG92 X0.0\nG00 X1.0 Y1.0\nG01 Z-1.0 F100.0\nG01 X5.0\nG01 X9.0\nM05\nM30\n"
    r = _PauseRig(monkeypatch, payload=prog)
    r.run_to(9)
    _park_now(r)
    why = r.job.resume()
    assert why and 'G92' in why
    assert r.job.state == CutJob.PARKED and r.job.can_resume


def test_park_after_the_last_block_just_finishes(monkeypatch):
    r = _PauseRig(monkeypatch)
    r.job.run()
    while r.job.block_idx < r.job.total - 1:
        r.job.service()
    r.job.park()
    r.tick()
    assert r.job.state == CutJob.DONE


def test_nc_key_hint_follows_the_pause_states(monkeypatch):
    from rollingmill.tui import TUI
    r = _PauseRig(monkeypatch)
    assert 'r run' in TUI._nc_key_hint(r.job)
    r.run_to(3)
    assert TUI._nc_key_hint(r.job) == 'x hold  p park  q quit'
    r.job.park()
    assert TUI._nc_key_hint(r.job) == 'q quit'            # nothing to press while pausing
    r.job._state = CutJob.PARKED
    assert 'r resume' in TUI._nc_key_hint(r.job)


# ── hold: stop after the block, spindle on, single-step available ────────────

def test_hold_parks_in_step_after_the_in_flight_block_and_can_step_on():
    job = _new_job()
    job.run()
    assert job.can_hold and job.can_park
    job.hold()
    assert (job.state, job.in_flight, job.held) == (CutJob.STEP, True, True)
    job.service()                                   # ack lands; no chaining
    assert (job.state, job.block_idx, job.in_flight) == (CutJob.STEP, 1, False)
    assert job.can_step and job.can_run and not job.can_hold
    job.step(); job.service()
    assert job.block_idx == 2 and job.held         # stepping keeps the HOLD label
    job.run()
    assert job.state == CutJob.RUN and not job.held


def test_stepping_from_idle_is_not_a_hold():
    job = _new_job()
    job.step(); job.service()
    assert job.state == CutJob.STEP and not job.held


def test_a_held_job_can_be_parked_and_resumed(monkeypatch):
    r = _PauseRig(monkeypatch)
    r.run_to(5)
    r.job.hold(); r.tick()
    assert r.job.state == CutJob.STEP and r.job.can_park
    r.job.park()
    assert r.job.state == CutJob.PARKING and not r.job.held
    r.mill(flags=_mach.FLAG_SPINDLE, z=0.0)
    r.tick(1.0); r.tick(2.5)
    assert r.job.state == CutJob.PARKED
    assert r.job.resume() is None and r.job.state == CutJob.RUN


def test_nothing_to_park_before_the_job_starts():
    job = _new_job()
    assert not job.can_park and not job.can_hold
    job.park(); job.hold()
    assert job.state == CutJob.IDLE


def test_hint_lists_hold_and_park(monkeypatch):
    from rollingmill.tui import TUI
    r = _PauseRig(monkeypatch)
    r.run_to(3)
    r.job.hold(); r.tick()
    assert TUI._nc_key_hint(r.job) == 'r run  x step  p park  q quit'


# ── resume approach: X/Y moves happen at machine Z0, before any NC is sent ───

def _parked(r, line_idx=12):
    r.run_to(line_idx)
    _park_now(r)                                # tool ends at machine Z0


def test_resume_moves_to_the_restart_xy_at_machine_z0_before_sending_anything(monkeypatch):
    r = _PauseRig(monkeypatch)
    r.m.get_wcs_origin = lambda slot: (100.0, 200.0, -50.0, 0.0) if slot == 3 else None   # G54
    _parked(r)
    r.calls.clear()
    assert r.job.resume() is None
    # restart point is X20 Y10 in the program (line 13 ended there, WCS G54): machine 120, 210, Z0
    assert r.calls == [('move', (120.0, 210.0, 0.0, 0.0))]
    assert r.job.approaching and not r.job.in_flight
    r.tick(5.0, n=5)                            # not there yet: still nothing sent
    assert r.job.approaching and not r.job.in_flight
    r.finish_approach()
    assert not r.job.approaching and r.job.in_flight and r.job.block_idx == 0


def test_resume_lifts_to_z0_first_if_the_tool_was_moved_down_while_parked(monkeypatch):
    r = _PauseRig(monkeypatch)
    _parked(r)
    r.mill(z=-20.0)                             # the operator jogged Z down while parked
    r.calls.clear()
    assert r.job.resume() is None
    assert r.calls == [('move', (30.0, 10.0, 0.0, 0.0))]          # straight up, X/Y untouched
    r.mill(flags=_mach.FLAG_SPINDLE, z=0.0)
    r.tick(0.3); r.tick(0.6)
    assert [c[0] for c in r.calls] == ['move', 'move']
    assert r.calls[1][1][2] == 0.0 and r.job.approaching            # then across at Z0
    r.finish_approach()
    assert r.job.in_flight


def test_a_job_that_was_not_resumed_does_not_approach(monkeypatch):
    r = _PauseRig(monkeypatch)
    r.job.run()
    assert not r.job.approaching and r.job.in_flight and r.calls == []


def test_a_resume_line_job_approaches_on_the_first_run(monkeypatch):
    r = _PauseRig(monkeypatch, resume_line=14)
    r.mill(z=0.0)
    r.job.run()
    assert r.job.approaching and not r.job.in_flight
    assert r.calls and r.calls[0] == ('move', (20.0, 10.0, 0.0, 0.0))


def test_approach_timeout_is_an_error(monkeypatch):
    r = _PauseRig(monkeypatch, resume_line=14)
    r.mill(flags=_mach.FLAG_SPINDLE, z=0.0)
    r.job.run()
    r.tick(CutJob._RAISE_TIMEOUT + 1)
    assert r.job.state == CutJob.ERROR and 'restart point' in r.job.error
    assert not r.job.approaching


def test_the_resume_summary_mentions_the_machine_z0_traverse():
    plan = resume_plan(__import__('rollingmill.cutjob', fromlist=['x']).parse_nc_blocks(PROGRAM.encode()), 14)
    assert any('machine Z0' in ln for ln in plan.summary())


def test_a_program_with_no_work_offset_uses_machine_coordinates(monkeypatch):
    prog = ("G21\nG90\nS8000\nM03\nG00 Z-5.0\nG00 X40.0 Y50.0\nG01 Z-10.0 F100.0\n"
            "G01 X60.0\nG01 X70.0\nM05\nM30\n").encode()
    r = _PauseRig(monkeypatch, payload=prog, resume_line=9)       # no G54..G59 anywhere
    r.m._wcs_offset = (100.0, 200.0, -50.0, 0.0)                  # a WCS selected in the UI: irrelevant
    r.mill(z=0.0)
    r.job.run()
    assert r.calls[0] == ('move', (60.0, 50.0, 0.0, 0.0))        # X/Y/A taken as machine coordinates
