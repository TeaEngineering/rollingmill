"""Minimal repro: open MDX-40A and stream a short NC payload via CutJob.

CutJob splits the payload into CR/LF-delimited blocks and sends one block per
service() tick, gated on the NC bytes-processed counter — mirroring VPanel's
nc_send_one_slice loop (see docs/sending-nc-code.md).

Run with: python -m rollingmill.simplesend
"""

import logging
import time

from . import trace as _trace
from .cutjob import CutJob
from .machine import CMDSET_AUTO, MDX40A
from .usb import MdxUSB

TICK = 0.05  # seconds between service() calls — matches TUI cadence


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    with _trace.open_trace() as tr, tr.wrap_link(MdxUSB.discover()) as link:
        _trace.set_active(tr)
        m = MDX40A(link)
        try:
            while True:
                s = m.poll()
                if s:
                    print(
                        f"State before: flags=0x{s.flags:08x}  X={s.x_mm:.3f} Y={s.y_mm:.3f} Z={s.z_mm:.3f} A={s.a_deg:.3f}  idle={s.idle}"
                    )
                    break
                time.sleep(1.0)

            cs = m.query_command_set()
            cs_label = {0: "RML-1 only", 1: "NC Code only", 2: "Auto-detect (RML-1 / NC)"}.get(
                cs, f"unknown ({cs})"
            )
            print(f"Command set (query 0x3106 byte[1]): {cs}  → {cs_label}")
            target = CMDSET_AUTO  # safest — firmware picks based on first byte
            if cs != target:
                print(f"Switching firmware to auto-detect mode (SET 0x3107 byte[1]={target}) ...")
                ok = m.set_command_set(target)
                print(f"  set_command_set({target}) → {ok}")
                cs = m.query_command_set()
                print(f"  command set now: {cs}")

            payload = b"%\r\nO00000001\r\nG91\r\nG21\r\nG92X0Y0Z0\rG54\rG00Z5.0\rF300.0S6000M03\rG01Z-7.0\rM05\rM02\r%\r"

            job = CutJob.from_bytes(m, payload, "probe.nc")
            print(f"Streaming {len(payload)}b in {job.total} blocks ...")
            t0 = time.monotonic()
            job.run()
            last_idx = -1
            while job.state not in (CutJob.DONE, CutJob.ERROR):
                job.service()
                if job.block_idx != last_idx:
                    print(
                        f"  +{time.monotonic() - t0:5.3f}s  state={job.state}  idx={job.block_idx}/{job.total}"
                    )
                    last_idx = job.block_idx
                time.sleep(TICK)
            print(f"Finished: state={job.state}  idx={job.block_idx}/{job.total}  err={job.error}")

            for i in range(5):
                time.sleep(1.0)
                s = m.poll()
                if s:
                    print(
                        f"State after:  flags=0x{s.flags:08x}  X={s.x_mm:.3f} Y={s.y_mm:.3f} Z={s.z_mm:.3f} A={s.a_deg:.3f}  idle={s.idle}"
                    )
                else:
                    print("No state this time")

        finally:
            _trace.set_active(None)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
