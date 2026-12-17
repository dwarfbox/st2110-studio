#!/usr/bin/python3 -I
# Sets the kernel TAI-UTC offset (CLOCK_TAI = UTC + 37 s) so PipeWire's
# clock.id = tai matches PTP time. 37 s has been correct since 2017.
import ctypes, ctypes.util, time
ADJ_TAI = 0x0080
buf = ctypes.create_string_buffer(208)            # struct timex on x86_64
ctypes.c_uint.from_buffer(buf, 0).value = ADJ_TAI # modes
ctypes.c_long.from_buffer(buf, 48).value = 37     # constant (used as TAI offset with ADJ_TAI)
libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
if libc.adjtimex(buf) < 0:
    raise SystemExit(f"adjtimex failed: errno {ctypes.get_errno()}")
off = time.clock_gettime(time.CLOCK_TAI) - time.clock_gettime(time.CLOCK_REALTIME)
print(f"TAI-UTC offset now {off:.0f} s")
