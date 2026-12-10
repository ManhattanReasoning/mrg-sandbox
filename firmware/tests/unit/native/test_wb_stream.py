"""Native tests for the streamed-read generator (firmware/sw/wb_stream.h).

Compiles a small harness with the host C compiler; skipped if there is none.
The same header is compiled into the firmware with WB_READ/WB_WRITE bound to
the user region.
"""

import shutil
import struct
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SW = HERE.parents[2] / "sw"
CC = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")

pytestmark = pytest.mark.skipif(CC is None, reason="no host C compiler")


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    exe = tmp_path_factory.mktemp("wbs") / "harness"
    subprocess.run(
        [CC, "-std=c99", "-O1", "-Wall", "-Werror", f"-I{SW}",
         str(HERE / "wb_stream_harness.c"), "-o", str(exe)],
        check=True,
    )
    return exe


def run(harness, req: bytes, chunks, dirty=None):
    env = {"WB_DIRTY": ",".join(f"{w:x}" for w in dirty)} if dirty else {}
    out = subprocess.run(
        [str(harness)], input=req.hex() + "\n" + " ".join(map(str, chunks)) + "\n",
        capture_output=True, text=True, check=True, env=env,
    ).stdout.splitlines()
    words = int(out[0].split("=")[1])
    if words <= 0:
        return words, None, [], 0
    body = bytes.fromhex(out[2])
    writes = [tuple(map(int, ln.split()[1:])) for ln in out[3:] if ln.startswith("W ")]
    pops = int(out[-1].split("=")[1])
    data = list(struct.unpack(f">{len(body) // 4}I", body))
    return words, data, writes, pops


def fifo_req(addr, count):
    return struct.pack(">B3sII", 0x82, (1).to_bytes(3, "big"), addr, count)


def sweep_req(window, page_reg, first, n_pages, wpp):
    return struct.pack(">B3sI4I", 0x03, (4).to_bytes(3, "big"), window,
                       page_reg, first, n_pages, wpp)


def test_fifo_read_pops_once_per_word_across_odd_chunks(harness):
    chunks = [1460, 6, 1456, 4, 10**6]
    words, body, writes, pops = run(harness, fifo_req(7 * 4, 1000), chunks)
    assert words == 1000
    assert body == list(range(1000, 2000))
    assert pops == 1000 and writes == []


def test_sweep_writes_each_page_once_and_reads_window(harness):
    # a 320x240 paged framebuffer: PAGE at word 3, window at word 256, 150 pages
    words, body, writes, _ = run(harness, sweep_req(0x400, 0x00C, 0, 150, 256),
                                 [1460] * 200)
    assert words == 150 * 256
    assert writes == [(3, p) for p in range(150)]
    assert body == [(p << 16) | i for p in range(150) for i in range(256)]


def test_sweep_partial_pages_and_tiny_chunks(harness):
    words, body, writes, _ = run(harness, sweep_req(0x400 + 4 * 10, 0x00C, 5, 3, 7),
                                 [4, 8, 12, 3, 1000])
    assert words == 21
    assert writes == [(3, 5), (3, 6), (3, 7)]
    assert body == [(p << 16) | (10 + i) for p in (5, 6, 7) for i in range(7)]


@pytest.mark.parametrize("req", [
    fifo_req(512 * 4, 1),                 # register outside the region
    fifo_req(7 * 4 + 2, 1),               # unaligned
    fifo_req(7 * 4, 0),                   # empty
    fifo_req(7 * 4, 1 << 24),             # longer than the 24-bit length field
    sweep_req(0x400, 0x00C, 0, 1, 257),   # window runs off the region
    sweep_req(0x404, 0x00C, 0, 1, 256),
    sweep_req(0x400, 0x00E, 0, 1, 1),     # unaligned page register
    sweep_req(0x400, 512 * 4, 0, 1, 1),   # page register outside the region
    sweep_req(0x400, 0x00C, 0, 0, 256),   # no pages
    sweep_req(0x400, 0x00C, 0, 1 << 16, 256),  # > 2^24-1 words
    sweep_req(0x400, 0x00C, 0, 1, 256)[:-4],   # truncated
])
def test_rejects_bad_requests(harness, req):
    assert run(harness, req, [1460])[0] == -1


def dirty_req(window, page_reg, dirty_base, n_pages, wpp):
    return struct.pack(">B3sI4I", 0x04, (4).to_bytes(3, "big"), window,
                       page_reg, dirty_base, n_pages, wpp)


def test_dirty_sweep_sends_only_changed_pages_with_their_index(harness):
    # 150 pages -> 5 bitmap words at word 16; pages 0, 33, 149 dirty, plus a
    # stray bit past n_pages (151) that must be ignored.
    bitmap = [1, 1 << 1, 0, 0, (1 << 21) | (1 << 23)]
    words, body, writes, _ = run(harness, dirty_req(0x400, 0x00C, 16 * 4, 150, 256),
                                 [1460, 4, 8, 1460] * 10, dirty=bitmap)
    assert words == 3 * 257
    assert writes == [(3, 0), (3, 33), (3, 149)]
    expect = []
    for p in (0, 33, 149):
        expect += [p] + [(p << 16) | i for i in range(256)]
    assert body == expect


def test_dirty_sweep_clean_frame_is_an_empty_reply(harness):
    assert run(harness, dirty_req(0x400, 0x00C, 16 * 4, 150, 256), [1460])[0] == 0


@pytest.mark.parametrize("req", [
    dirty_req(0x400, 0x00C, 16 * 4, 513, 256),     # more pages than the state holds
    dirty_req(0x400, 0x00C, 510 * 4, 150, 256),    # bitmap runs off the region
    dirty_req(0x400, 0x00C, 16 * 4 + 1, 150, 256), # unaligned bitmap
    dirty_req(0x404, 0x00C, 16 * 4, 150, 256),     # window runs off the region
])
def test_dirty_sweep_rejects_bad_parameters(harness, req):
    assert run(harness, req, [1460])[0] == -1
