"""Resume an NC job part-way through.

``resume_plan(blocks, line)`` replays every block before *line* without sending it, remembering what
those blocks did (units, distance mode, plane, work offset, feed, spindle, position, ...), then
returns a replacement program: a short preamble that restores that state, one rapid up to a safe Z
and across to the X/Y the program had reached, a controlled descent in Z, and then the original
blocks from the resume line onwards, byte for byte.

Not every line is a safe place to start. Where the replayed state says the tool is part-way through
something that can't be rejoined mid-way (cutter compensation active, a canned cycle active) the
resume point is walked back, one block at a time, to the nearest block where it can. The plan says
how far it walked and why.

Pure (no machine access). The preamble only uses words the MDX interpreter accepts: two-digit
G-codes, XYZ values with a decimal point and at most three decimals.

Not modelled, and refused when they occur before the resume point: G92 (the work origin moved
mid-program) and G50/G51 (scaling), and a missing known position. Tool changes (M06)
and stops (M00/M01) are not replayed: make sure the right tool is fitted.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Optional, Sequence

from .cutjob import NCLintError, check_nc

_WORD = re.compile(r'([A-Za-z])\s*([-+]?(?:\d+\.?\d*|\.\d+))')
_PAREN_COMMENT = re.compile(r'\([^)]*\)?')

AXES = ('X', 'Y', 'Z', 'A')


class ResumeError(ValueError):
    """The program cannot be resumed at (or near) the requested line."""


@dataclass
class _State:
    """Modal state at a point in the program (positions in program units)."""
    units: int = 21
    absolute: bool = True
    plane: int = 17
    mode: Optional[int] = None            # modal motion G: 0..3
    wcs: Optional[int] = None             # 54..59
    comp: int = 40                        # 40 off, 41 left, 42 right
    comp_d: Optional[float] = None
    tool_len: int = 49                    # 49 off, 43 on
    tool_h: Optional[float] = None
    canned: Optional[int] = None          # active canned cycle G81..G89
    feed: Optional[float] = None
    rpm: Optional[float] = None
    spindle_on: bool = False
    pos: dict = field(default_factory=lambda: {a: None for a in AXES})
    moved: bool = False                   # any axis motion yet


@dataclass
class ResumePlan:
    blocks: list                          # the replacement program, ready for CutJob
    requested: int                        # 1-based line asked for
    line: int                             # 1-based line the program resumes at (<= requested)
    preamble: list                        # the generated lines (text, no delimiter)
    walked_back: list                     # reasons the point moved back from `requested`
    start: dict                           # X/Y/Z (and A) the tool is sent to
    safe_z: Optional[float]
    plunge_feed: Optional[float]
    notes: list = field(default_factory=list)
    tail_idx: int = 0                     # 0-based original block that follows the preamble
    wcs: Optional[int] = None             # G54..G59 in force at the resume point (None: whatever is active)

    def orig_line(self, idx: int) -> Optional[int]:
        """1-based line in the original file of resumed block *idx* (0-based); None for a
        generated preamble line or an index outside the program."""
        n = len(self.preamble)
        if idx < n or idx >= len(self.blocks):
            return None
        return self.tail_idx + 1 + (idx - n)

    def summary(self) -> list:
        out = []
        if self.line == self.requested:
            out.append(f"Resuming at line {self.line}")
        else:
            out.append(f"Resuming at line {self.line} (asked for {self.requested}, "
                       f"walked back {self.requested - self.line} blocks)")
            out += [f"  because {r}" for r in self.walked_back]
        if self.start:
            xyz = '  '.join(f"{a} {_fmt(v)}" for a, v in self.start.items())
            out.append(f"  tool goes to {xyz}"
                       + (f" via machine Z0, then Z {_fmt(self.safe_z)}" if self.safe_z is not None else '')
                       + (f", descends at F{_fmt(self.plunge_feed)}" if self.plunge_feed else ''))
        out += [f"  note: {n}" for n in self.notes]
        return out


def _fmt(v: float) -> str:
    """Format a number the way the MDX wants it: a decimal point, at most 3 decimals."""
    s = f"{round(v + 0.0, 3):.3f}".rstrip('0')
    if s.endswith('.'):
        s += '0'
    return '0.0' if s in ('-0.0', '-.0') else s


def _parse(block: bytes):
    """Return (gcodes, mcodes, words) for one block; comments removed."""
    text = _PAREN_COMMENT.sub('', block.decode('ascii', errors='replace')).split(';', 1)[0].strip()
    gcodes: list = []
    words: dict = {}
    if not text or text.startswith(('%', '/')):
        return gcodes, [], words
    for letter, value in _WORD.findall(text):
        letter = letter.upper()
        if letter == 'G':
            gcodes.append(float(value))
        elif letter != 'M':
            words[letter] = float(value)
    mcodes = [int(m) for m in re.findall(r'[Mm]\s*(\d+)', text)]
    return gcodes, mcodes, words


@dataclass
class _Replay:
    pre: list                              # _State before each block
    ended_at: Optional[int]                # index of M02/M30
    unsupported: Optional[tuple]           # (index, what) of the first thing we cannot replay
    safe_z: Optional[float]                # highest Z any G00 reaches (the program's own clearance)
    plunge_feed: Optional[float]           # the program's own feed for straight-down moves
    uses_a: bool


def _replay(blocks: Sequence[bytes]) -> _Replay:
    st = _State()
    pre: list = []
    ended_at = None
    unsupported = None
    safe_z = None
    plunge_feed = None
    uses_a = False

    for i, block in enumerate(blocks):
        pre.append(replace(st, pos=dict(st.pos)))
        gcodes, mcodes, words = _parse(block)

        def bad(what: str) -> None:
            nonlocal unsupported
            if unsupported is None:
                unsupported = (i, what)

        dwell = data_setting = machine_coords = False
        for g in gcodes:
            gi = int(g)
            if g != gi:
                bad(f"G{g:g}")
                continue
            if gi in (20, 21):
                st.units = gi
            elif gi == 90:
                st.absolute = True
            elif gi == 91:
                st.absolute = False
            elif gi in (17, 18, 19):
                st.plane = gi
            elif gi in (0, 1, 2, 3):
                st.mode = gi
                st.canned = None
            elif gi == 4:
                dwell = True
            elif 54 <= gi <= 59:
                st.wcs = gi
            elif gi in (40, 41, 42):
                st.comp = gi
                if gi != 40:
                    st.comp_d = words.get('D', st.comp_d)
            elif gi == 43:
                st.tool_len, st.tool_h = 43, words.get('H', st.tool_h)
            elif gi == 49:
                st.tool_len = 49
            elif gi == 80:
                st.canned = None
            elif 81 <= gi <= 89:
                st.canned = gi
            elif gi == 10:
                data_setting = True           # offsets live on the machine; nothing to replay
            elif gi in (28, 53):
                machine_coords = True
            elif gi in (92, 50, 51):
                bad(f"G{gi}")
            # G98/G99 and others carry no state we restore

        for m in mcodes:
            if m == 3:
                st.spindle_on = True
            elif m == 5:
                st.spindle_on = False
            elif m in (2, 30) and ended_at is None:
                ended_at = i
            elif m == 6:
                pass                        # tool change: the operator's job

        if 'F' in words:
            st.feed = words['F']
        if 'S' in words:
            st.rpm = words['S']
        if 'A' in words:
            uses_a = True

        if dwell or data_setting:
            continue
        if machine_coords:
            if any(a in words for a in AXES):
                st.pos = {a: None for a in AXES}   # G53 / G28: machine position, not tracked
                st.moved = True
            continue
        if not any(a in words for a in AXES):
            continue
        if st.mode is None and st.canned is None:
            continue
        before = dict(st.pos)
        for a in AXES:
            if a not in words:
                continue
            if st.absolute:
                st.pos[a] = words[a]
            elif st.pos[a] is not None:
                st.pos[a] += words[a]
            else:
                st.pos[a] = None
        st.moved = True
        if st.mode == 0 and 'Z' in words and st.pos['Z'] is not None:
            safe_z = st.pos['Z'] if safe_z is None else max(safe_z, st.pos['Z'])
        if (plunge_feed is None and st.mode == 1 and st.feed
                and before['Z'] is not None and st.pos['Z'] is not None
                and st.pos['Z'] < before['Z']
                and all(st.pos[a] == before[a] for a in ('X', 'Y'))):
            plunge_feed = st.feed

    return _Replay(pre, ended_at, unsupported, safe_z, plunge_feed, uses_a)


def _unsafe(st: _State) -> Optional[str]:
    """Why we cannot start here, or None if we can."""
    if st.comp != 40:
        return f"cutter compensation G{st.comp} is active"
    if st.canned is not None:
        return f"canned cycle G{st.canned} is active"
    if any(st.pos[a] is None for a in 'XYZ'):
        return "the tool position is not known"
    return None


def resume_plan(
    blocks: Sequence[bytes], line: int, *,
    safe_z: Optional[float] = None, plunge_feed: Optional[float] = None,
) -> ResumePlan:
    """Plan a resume at 1-based *line* (a block index, which is the file line number).

    Raises :class:`ResumeError` if the line is out of range, the program had already ended, or
    something before the resume point cannot be replayed.
    """
    if not 1 <= line <= len(blocks):
        raise ResumeError(f"line {line} is outside the program (1..{len(blocks)})")
    rp = _replay(blocks)
    idx = line - 1
    if rp.ended_at is not None and idx > rp.ended_at:
        raise ResumeError(f"the program ends at line {rp.ended_at + 1} (M02/M30), before line {line}")

    # Walk back to a block where the state allows a restart. A program that has not moved yet
    # restarts from the top unchanged, so running out of road is not an error.
    walked: list = []
    while idx > 0 and rp.pre[idx].moved and (why := _unsafe(rp.pre[idx])) is not None:
        if why not in walked:
            walked.append(why)
        idx -= 1
    st = rp.pre[idx]
    if rp.unsupported is not None and rp.unsupported[0] < idx:
        n, what = rp.unsupported
        raise ResumeError(f"{what} at line {n + 1} cannot be replayed: resume after it is unsupported")
    if not st.moved:
        plan = ResumePlan(list(blocks), line, idx + 1, [], walked, {}, None, None, tail_idx=0)
        plan.notes.append("no motion before this line, so the whole program is sent unchanged")
        return plan

    z_clear = safe_z if safe_z is not None else rp.safe_z
    if z_clear is None:
        raise ResumeError("the program has no G00 Z move to take a clearance height from; "
                          "give one with --resume-safe-z")
    z_clear = max(z_clear, st.pos['Z'])
    descent = plunge_feed if plunge_feed is not None else (rp.plunge_feed or st.feed)
    if descent is None and st.pos['Z'] < z_clear:
        raise ResumeError("no feed rate known for the descent; give one with --resume-plunge-feed")

    notes = []
    if not st.absolute:
        notes.append("the program is in incremental mode (G91): the restart position is a sum of "
                     "earlier moves, so rounding error accumulates")
    if st.tool_len != 49:
        notes.append("tool length compensation is restored (G43): check the Z0 and tool are as before")
    if safe_z is None:
        notes.append(f"clearance Z {_fmt(z_clear)} is the highest G00 Z in the program")

    nl = _delimiter(blocks)
    pre_lines = [f"(rollingmill: resume at line {idx + 1}"
                 + (f", asked for {line}" if idx + 1 != line else '') + ")"]
    head = _program_start(blocks)
    pre_lines = head + pre_lines
    pre_lines += [f"G{st.units}", "G90", f"G{st.plane}"]
    if st.wcs is not None:
        pre_lines.append(f"G{st.wcs}")
    if st.tool_len == 43:
        pre_lines.append(f"G43 H{int(st.tool_h)}" if st.tool_h is not None else "G43")
    if st.rpm is not None:
        pre_lines.append(f"S{int(st.rpm)}" if st.rpm == int(st.rpm) else f"S{_fmt(st.rpm)}")
    if st.spindle_on:
        pre_lines.append("M03")
    pre_lines.append(f"G00 Z{_fmt(z_clear)}")
    xy = f"G00 X{_fmt(st.pos['X'])} Y{_fmt(st.pos['Y'])}"
    if st.pos['A'] is not None:
        xy += f" A{_fmt(st.pos['A'])}"
    pre_lines.append(xy)
    if st.pos['Z'] < z_clear:
        pre_lines.append(f"G01 Z{_fmt(st.pos['Z'])} F{_fmt(descent)}")
    first_g, first_words = _first_motion(blocks, idx)
    if st.feed is not None and 'F' not in first_words:
        pre_lines.append(f"F{_fmt(st.feed)}")
    if not st.absolute:
        pre_lines.append("G91")
    if st.mode is not None and not any(int(g) in (0, 1, 2, 3) for g in first_g):
        pre_lines.append(f"G{st.mode:02d}")   # the first move carries no G of its own

    new = [(ln + nl).encode('ascii') for ln in pre_lines] + list(blocks[idx:])
    warnings = check_nc(new)
    if warnings:
        raise NCLintError(new, warnings)
    start = {a: st.pos[a] for a in AXES if st.pos[a] is not None and (a != 'A' or rp.uses_a)}
    return ResumePlan(new, line, idx + 1, pre_lines, walked, start, z_clear,
                      descent if st.pos['Z'] < z_clear else None, notes, tail_idx=idx, wcs=st.wcs)


def _first_motion(blocks: Sequence[bytes], idx: int):
    """(gcodes, words) of the first block from *idx* on that moves an axis."""
    for b in blocks[idx:]:
        g, _, w = _parse(b)
        if any(a in w for a in AXES):
            return g, w
    return [], {}


def _delimiter(blocks: Sequence[bytes]) -> str:
    """The line ending the file already uses, so the preamble matches it."""
    for b in blocks:
        if b.endswith(b'\r\n'):
            return '\r\n'
        if b.endswith(b'\n'):
            return '\n'
        if b.endswith(b'\r'):
            return '\r'
    return '\n'


def _program_start(blocks: Sequence[bytes]) -> list:
    """Keep the leading ``%`` and ``Onnnn`` program-start lines if the file has them."""
    out = []
    for b in blocks[:2]:
        t = b.decode('ascii', errors='replace').strip()
        if t == '%' or re.fullmatch(r'[Oo]\d+', t):
            out.append(t)
        else:
            break
    return out


def main(argv=None) -> int:
    """``python -m rollingmill.resume FILE LINE``: show the rewritten program for a resume."""
    import argparse
    import sys

    from .cutjob import load_nc_blocks

    ap = argparse.ArgumentParser(prog='python -m rollingmill.resume',
                                 description='Rewrite an NC file to resume at a given line.')
    ap.add_argument('filename')
    ap.add_argument('line', type=int, help='1-based line to resume at')
    ap.add_argument('-o', '--out', help='write the rewritten program here (default: print the summary only)')
    ap.add_argument('--safe-z', type=float)
    ap.add_argument('--plunge-feed', type=float)
    args = ap.parse_args(argv)
    try:
        with open(args.filename, 'rb') as fh:
            blocks = load_nc_blocks(fh.read())
        plan = resume_plan(blocks, args.line, safe_z=args.safe_z, plunge_feed=args.plunge_feed)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print('\n'.join(plan.summary()))
    if plan.preamble:
        print("  preamble:\n    " + '\n    '.join(plan.preamble))
    if args.out:
        with open(args.out, 'wb') as fh:
            fh.write(b''.join(plan.blocks))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
