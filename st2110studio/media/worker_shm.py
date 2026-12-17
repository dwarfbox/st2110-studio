"""Layout of the shared-memory frame buffer a video receiver worker writes for the GUI.

Header (little endian): seq u64, width u32, height u32, stride u32, fps*100 u32, then BGRx pixels.
The writer bumps `seq` after copying a frame; readers copy the pixels and accept the frame only
if `seq` is unchanged afterwards."""
import struct

HEADER = struct.Struct("<QIIII")
HEADER_SIZE = HEADER.size


def read_frame(buf):
    """(seq, width, height, stride, fps, bytes) or None if no frame yet / torn read."""
    seq, w, h, stride, fps = HEADER.unpack_from(buf, 0)
    if not seq or not w or not h:
        return None
    n = stride * h
    if HEADER_SIZE + n > len(buf):
        return None
    data = bytes(buf[HEADER_SIZE:HEADER_SIZE + n])
    if HEADER.unpack_from(buf, 0)[0] != seq:
        return None
    return seq, w, h, stride, fps / 100, data
