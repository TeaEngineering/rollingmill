import pytest

from rollingmill.cutjob import CutJob, check_nc, parse_nc_blocks
from rollingmill.resume import ResumeError, resume_plan

PROGRAM = """\
%
O00000001
G21
G90
G17
G54
S10000
M03
G00 Z5.0
G00 X10.0 Y10.0
G01 Z0.0 F150.0
G01 Z-1.0
G01 X20.0 Y10.0 F450.0
G03 X30.0 Y10.0 I5.0 J0.0
G01 X30.0 Y30.0
G00 Z5.0
M05
M30
%
"""


def blocks(text=PROGRAM):
    return parse_nc_blocks(text.encode())


def text(plan):
    return b''.join(plan.blocks).decode()


def tail_of(plan):
    return [ln for ln in text(plan).splitlines()][len(plan.preamble):]


def test_resume_replays_state_then_rapids_and_descends():
    plan = resume_plan(blocks(), 14)           # the G03 arc: tool is at X20 Y10 Z-1
    assert plan.line == 14 and not plan.walked_back
    assert plan.preamble[:2] == ['%', 'O00000001']
    pre = plan.preamble
    assert pre[pre.index('M03') + 1:] == [
        'G00 Z5.0', 'G00 X20.0 Y10.0', 'G01 Z-1.0 F150.0', 'F450.0']   # G03 line names its own mode
    assert 'S10000' in pre and 'G54' in pre and 'G21' in pre
    assert tail_of(plan)[0] == 'G03 X30.0 Y10.0 I5.0 J0.0'          # original lines, untouched
    assert check_nc(plan.blocks) == []


def test_resume_does_not_send_what_came_before():
    plan = resume_plan(blocks(), 14)
    assert 'G01 Z0.0 F150.0' not in text(plan)
    assert text(plan).count('M03') == 1


def test_modal_feed_and_mode_are_restored_when_the_line_does_not_carry_them():
    plan = resume_plan(blocks("G21\nG90\nS8000\nM03\nG00 Z5.0\nG00 X1.0 Y1.0\nG01 Z-1.0 F100.0\nX5.0\nX9.0\nM05\n"), 9)
    assert plan.preamble[-2:] == ['F100.0', 'G01']
    assert tail_of(plan)[0] == 'X9.0'


def test_no_motion_before_the_line_sends_the_program_unchanged():
    b = blocks()
    plan = resume_plan(b, 6)
    assert plan.blocks == b and plan.preamble == []


def test_incremental_mode_is_tracked_and_restored():
    prog = "G21\nG90\nS8000\nM03\nG00 Z5.0\nG00 X10.0 Y10.0\nG91\nG01 X5.0 F200.0\nX5.0\nM05\n"
    plan = resume_plan(blocks(prog), 9)
    assert 'G00 X15.0 Y10.0' in plan.preamble       # 10 + 5, the start of line 9
    assert plan.preamble[-3:] == ['F200.0', 'G91', 'G01'] or 'G91' in plan.preamble
    assert any('incremental' in n for n in plan.notes)


def test_walks_back_out_of_cutter_compensation_to_the_line_that_switched_it_on():
    prog = ("G21\nG90\nS8000\nM03\nG00 Z5.0\nG00 X0.0 Y0.0\nG01 Z-1.0 F100.0\n"
            "G41 D01 G01 X5.0 Y0.0\nG01 X5.0 Y5.0\nG01 X0.0 Y5.0\nG40 G01 X0.0 Y0.0\nM05\n")
    plan = resume_plan(blocks(prog), 10)       # inside the compensated path
    assert plan.line == 8                      # the G41 line
    assert plan.walked_back == ['cutter compensation G41 is active']
    assert 'G00 X0.0 Y0.0' in plan.preamble
    assert tail_of(plan)[0] == 'G41 D01 G01 X5.0 Y0.0'
    assert plan.requested == 10


def test_walks_back_out_of_a_canned_cycle():
    prog = "G21\nG90\nS8000\nM03\nG00 Z5.0\nG00 X0.0 Y0.0\nG81 X1.0 Y1.0 Z-2.0 R2.0 F100.0\nX2.0 Y2.0\nG80\nM05\n"
    plan = resume_plan(blocks(prog), 8)
    assert plan.line == 7 and 'canned cycle G81 is active' in plan.walked_back


def test_clearance_is_the_highest_g00_z_or_the_given_one():
    plan = resume_plan(blocks(), 14)
    assert plan.safe_z == 5.0 and any('highest G00 Z' in n for n in plan.notes)
    assert resume_plan(blocks(), 14, safe_z=8.0).safe_z == 8.0
    assert 'G00 Z8.0' in resume_plan(blocks(), 14, safe_z=8.0).preamble


def test_descent_feed_defaults_to_the_programs_own_plunge_and_can_be_overridden():
    assert resume_plan(blocks(), 14).plunge_feed == 150.0
    assert resume_plan(blocks(), 14, plunge_feed=60.0).plunge_feed == 60.0


def test_no_clearance_height_without_a_rapid_z_needs_one_given():
    prog = "G21\nG90\nS8000\nM03\nG01 X1.0 Y1.0 Z-1.0 F100.0\nX2.0\nX3.0\n"
    with pytest.raises(ResumeError, match="resume-safe-z"):
        resume_plan(blocks(prog), 6)
    assert resume_plan(blocks(prog), 6, safe_z=5.0).safe_z == 5.0


def test_refuses_what_it_cannot_replay():
    prog = "G21\nG90\nS8000\nM03\nG00 Z5.0\nG92 X0.0 Y0.0\nG00 X5.0 Y5.0\nG01 Z-1.0 F100.0\nX9.0\nM05\n"
    with pytest.raises(ResumeError, match="G92"):
        resume_plan(blocks(prog), 9)


def test_line_out_of_range_or_after_the_program_end():
    with pytest.raises(ResumeError, match="outside"):
        resume_plan(blocks(), 99)
    with pytest.raises(ResumeError, match="ends at line 18"):
        resume_plan(blocks(PROGRAM + "G00 X1.0\n"), 19)


def test_crlf_files_keep_their_line_endings_in_the_preamble():
    plan = resume_plan(blocks(PROGRAM.replace('\n', '\r\n')), 14)
    assert all(b.endswith(b'\r\n') for b in plan.blocks)


def test_a_rotary_axis_position_is_carried():
    prog = "G21\nG90\nS8000\nM03\nG00 Z5.0\nG00 X1.0 Y1.0 A90.0\nG01 Z-1.0 F100.0\nX9.0\nM05\n"
    plan = resume_plan(blocks(prog), 8)
    assert 'G00 X1.0 Y1.0 A90.0' in plan.preamble


def test_cutjob_from_bytes_resumes_and_keeps_the_plan():
    job = CutJob.from_bytes(None, PROGRAM.encode(), 'part.nc', resume_line=14)
    assert job.resume_plan.line == 14 and job.filename == 'part.nc (resume line 14)'
    assert job.total == len(job.resume_plan.blocks)
    assert CutJob.from_bytes(None, PROGRAM.encode(), 'part.nc').resume_plan is None


def test_orig_line_maps_resumed_blocks_back_to_the_original_file():
    plan = resume_plan(blocks(), 14)
    n = len(plan.preamble)
    assert n > 0
    assert [plan.orig_line(i) for i in range(n)] == [None] * n          # generated lines
    assert plan.orig_line(n) == 14                                      # first original block
    assert plan.orig_line(len(plan.blocks) - 1) == len(blocks())        # last block
    assert plan.orig_line(len(plan.blocks)) is None                     # past the end


def test_orig_line_follows_a_walk_back_and_a_no_motion_resume():
    prog = "G21\nG90\nS8000\nM03\nG00 Z5.0\nG00 X1.0 Y1.0\nG01 Z-1.0 F100.0\nG41 D1\nG01 X9.0 Y1.0\nG03 X9.0 Y5.0 I0.0 J2.0\nM05\nM30\n"
    plan = resume_plan(blocks(prog), 10)
    assert plan.line < 10                                               # walked back out of G41
    assert plan.orig_line(len(plan.preamble)) == plan.line
    same = resume_plan(blocks(), 3)
    assert same.preamble == [] and same.orig_line(2) == 3               # unchanged program


def test_cutjob_orig_line_at_is_none_unless_resumed():
    assert CutJob.from_bytes(None, PROGRAM.encode(), 'p.nc').orig_line_at(5) is None
    job = CutJob.from_bytes(None, PROGRAM.encode(), 'p.nc', resume_line=14)
    n = len(job.resume_plan.preamble)
    assert job.orig_line_at(n + 2) == 16 and job.orig_line_at(0) is None


def _nc_panel_rows(monkeypatch, job):
    import curses
    from rollingmill import tui
    monkeypatch.setattr(curses, 'color_pair', lambda n: 0)
    rows = {}
    app = object.__new__(tui.TUI)
    app._cut_job = job
    app._put = lambda win, y, x, text, attr=0: rows.__setitem__(y, text)
    app._draw_nc_panel(None, 0, 40, 100)
    return [rows[r] for r in sorted(rows) if r > 0]          # row 0 is the header


def test_nc_panel_shows_original_line_then_block_number_when_resumed(monkeypatch):
    job = CutJob.from_bytes(None, PROGRAM.encode(), 'p.nc', resume_line=14)
    n = len(job.resume_plan.preamble)
    body = _nc_panel_rows(monkeypatch, job)
    # original block 14 sits at resumed block n+1: "<orig line>  <block no>  <gcode>"
    assert body[n].split() == ['14', str(n + 1)] + job.line_at(n).split()
    # generated preamble rows carry a placeholder instead of an original line number
    assert body[0].split()[0].lstrip('▶') in ('·', '') and '·' in body[0]


def test_nc_panel_layout_is_unchanged_for_a_normal_job(monkeypatch):
    job = CutJob.from_bytes(None, PROGRAM.encode(), 'p.nc')
    body = _nc_panel_rows(monkeypatch, job)
    assert body[0] == ' ▶    1  ' + job.line_at(0)
    assert body[1] == '      2  ' + job.line_at(1)
