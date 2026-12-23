"""MDX40A.poll() decodes XYZA position from a faked state block.

Drives the machine against `MdxMockUSB` with a fake 0x0100 state response, then
checks the decoded `MachineState`.
"""
import struct

import pytest

from rollingmill.machine import FLAG_NC_READY, MDX40A
from rollingmill.usb import MdxMockUSB


def _state_block(
    flags: int,
    x_mm: float, y_mm: float, z_mm: float, a_deg: float,
    spindle_rpm: int = 0,
) -> bytes:
    """Pack a state block matching `_decode_state` (>I 4i I, big-endian)."""
    return struct.pack(
        '>I4iI',
        flags,
        round(x_mm * 1000),
        round(y_mm * 1000),
        round(z_mm * 1000),
        round(a_deg * 1000),
        spindle_rpm,
    )


def test_poll_decodes_xyza_position_from_mock():
    # NC_READY (bit 23) + STATE=2 (bits 18-16) → idle firmware
    flags = FLAG_NC_READY | (2 << 16)
    mock = MdxMockUSB(responses={
        0x0100: _state_block(flags, 12.345, -67.891, 5.000, 90.500, 4500),
    })

    m = MDX40A(mock)
    s = m.poll()

    assert s is not None
    assert s.flags == flags
    assert s.idle
    assert s.x_mm == pytest.approx(12.345)
    assert s.y_mm == pytest.approx(-67.891)
    assert s.z_mm == pytest.approx(5.000)
    assert s.a_deg == pytest.approx(90.500)
    assert s.spindle_rpm == 4500

    # Cached on the machine instance too.
    assert m.state.x_mm == pytest.approx(12.345)
    assert m.state.a_deg == pytest.approx(90.500)


# ── override % seeded from the firmware, not assumed to be 100 ───────────────

def _state_with_overrides(feed_pct: int, spindle_pct: int) -> bytes:
    b = bytearray(32)
    b[26] = feed_pct
    b[28] = spindle_pct
    return bytes(b)


def test_override_cache_is_seeded_from_the_first_state_block():
    from rollingmill.machine import MDX40A
    from rollingmill.usb import MdxMockUSB
    usb = MdxMockUSB(responses={0x0100: _state_with_overrides(200, 130)})
    m = MDX40A(usb)
    assert (m.cutting_feed_pct, m.spindle_speed_pct) == (100, 100)   # nothing read yet
    m.poll()
    assert (m.cutting_feed_pct, m.spindle_speed_pct) == (200, 130)


def test_own_override_set_is_not_overwritten_by_a_lagging_state_block():
    from rollingmill.machine import MDX40A
    from rollingmill.usb import MdxMockUSB
    usb = MdxMockUSB(responses={0x0100: _state_with_overrides(120, 130)})
    m = MDX40A(usb)
    m.poll()
    m.set_cutting_feed(110)
    m.poll()                       # the state block still reports the old 120
    assert m.cutting_feed_pct == 110


def test_zero_override_bytes_do_not_seed_the_cache():
    from rollingmill.machine import MDX40A
    from rollingmill.usb import MdxMockUSB
    m = MDX40A(MdxMockUSB())       # all-zero state block
    m.poll()
    assert (m.cutting_feed_pct, m.spindle_speed_pct) == (100, 100)


def test_cache_is_seeded_by_a_later_valid_block_after_an_all_zero_one():
    from rollingmill.machine import MDX40A
    from rollingmill.usb import MdxMockUSB
    usb = MdxMockUSB()
    m = MDX40A(usb)
    m.poll()                                                   # zeros, e.g. still homing
    usb._responses[0x0100] = _state_with_overrides(150, 90)
    m.poll()
    assert (m.cutting_feed_pct, m.spindle_speed_pct) == (150, 90)
