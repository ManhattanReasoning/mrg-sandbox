"""Native tests for the bridge's protocol engine (firmware/sw/wb_engine.h).

A small C harness plays lwIP's part (feeding request bytes in chunks, sending
without copying, acknowledging late) and checks the ring rules on every
step: above all, that no byte lwIP may still retransmit changes before it is
acknowledged. The bytes it "sent" are compared with a Python model of the
wire protocol. Skipped without a host C compiler.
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

INFO_MAGIC = 0x4D524746


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    exe = tmp_path_factory.mktemp("wbe") / "harness"
    subprocess.run(
        [CC, "-std=c99", "-O2", "-Wall", "-Wextra", "-Werror", f"-I{SW}",
         str(HERE / "wb_engine_harness.c"), "-o", str(exe)],
        check=True,
    )
    return exe


def run(harness, requests: bytes, feed=1460, send=1460, lag=0, dirty=None):
    env = {"WB_DIRTY": ",".join(f"{w:x}" for w in dirty)} if dirty else {}
    proc = subprocess.run(
        [str(harness)], input=f"{requests.hex()}\n{feed} {send} {lag}\n",
        capture_output=True, text=True, env=env,
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr
    lines = proc.stdout.splitlines()
    sent = bytes.fromhex(lines[0])
    writes = [
        tuple(map(int, ln.split()[1:])) for ln in lines[1:] if ln.startswith("W ")
    ]
    pops = int(lines[-1].split("=")[1])
    return sent, writes, pops


# -- requests and the model ---------------------------------------------------


def head(op, length, addr):
    return bytes([op]) + length.to_bytes(3, "big") + struct.pack(">I", addr)


def write(addr, words, fixed=False):
    return head(0x81 if fixed else 0x01, len(words), addr) + struct.pack(
        f">{len(words)}I", *words)


def read(addr, count):
    return head(0x02, 1, addr) + struct.pack(">I", count)


def info():
    return head(0x05, 0, 0)


def fifo(addr, count):
    return head(0x82, 1, addr) + struct.pack(">I", count)


def sweep(window, page_reg, first, n_pages, wpp):
    return head(0x03, 4, window) + struct.pack(">4I", page_reg, first, n_pages, wpp)


def dirty_sweep(window, page_reg, dirty_base, n_pages, wpp):
    args = struct.pack(">4I", page_reg, dirty_base, n_pages, wpp)
    return head(0x04, 4, window) + args


def ok(words=()):
    return bytes([0]) + len(words).to_bytes(3, "big") + struct.pack(
        f">{len(words)}I", *words)


ERROR = bytes([1, 0, 0, 0])


def window_words(page, start=0, n=256):
    return [(page << 16) | (start + i) for i in range(n)]


# -- tests ----------------------------------------------------------------------

# (feed, send, lag): byte-at-a-time input; tiny sends; ACKs held back until a
# lot is in flight (lwIP's TCP_SND_BUF); everything at once.
SCHEDULES = [(1, 1460, 0), (1460, 7, 0), (1460, 1460, 4000), (1 << 20, 1 << 20, 0),
             (33, 1460, 2920)]


@pytest.mark.parametrize("feed,send,lag", SCHEDULES)
def test_pipelined_mixed_requests(harness, feed, send, lag):
    reqs = [
        (write(0x100, [1, 2, 3]), ok()),
        (read(0x100, 3), ok([1, 2, 3])),
        (info(), ok([INFO_MAGIC, 2, 0b111, (512 << 16) | 512, 0])),
        (fifo(7 * 4, 5), ok(list(range(1000, 1005)))),
        (sweep(0x400, 0x00C, 2, 3, 256),
         ok([w for p in (2, 3, 4) for w in window_words(p)])),
        (read(0x100, 512), ERROR),                   # runs off the region
        (head(0x09, 0, 0), ERROR),                   # unknown opcode
        (write(0x104, [9, 8], fixed=True), ok()),    # both land on word 65
        (read(0x104, 1), ok([8])),
        (fifo(7 * 4, 3), ok([1005, 1006, 1007])),
    ]
    sent, writes, pops = run(harness, b"".join(r for r, _ in reqs), feed, send, lag)
    assert sent == b"".join(e for _, e in reqs)
    assert pops == 8
    assert writes == [(64, 1), (65, 2), (66, 3), (3, 2), (3, 3), (3, 4),
                      (65, 9), (65, 8)]


def test_info_reply_is_five_words():
    # Documented layout, pinned: the SDK reads the first four, then the link.
    expect = ok([INFO_MAGIC, 2, 0b111, (512 << 16) | 512, 0])
    assert len(expect) == 24


@pytest.mark.parametrize("bad", [head(0x05, 1, 0) + b"\0\0\0\0", head(0x05, 0, 4)])
def test_info_with_arguments_is_refused(harness, bad):
    sent, _, _ = run(harness, bad + info())
    assert sent == ERROR + ok([INFO_MAGIC, 2, 0b111, (512 << 16) | 512, 0])


@pytest.mark.parametrize("lag", [0, 1460, 4000])
def test_long_fifo_read_pops_exactly_once_per_word(harness, lag):
    n = 38_400                                       # a 320x240 frame, 2 px/word
    sent, _, pops = run(harness, fifo(7 * 4, n) + read(0x100, 1), lag=lag)
    assert pops == n
    assert sent == ok(list(range(1000, 1000 + n))) + ok([0])


def test_full_frame_sweep_is_one_request(harness):
    sent, writes, _ = run(harness, sweep(0x400, 0x00C, 0, 150, 256), lag=2920)
    assert sent == ok([w for p in range(150) for w in window_words(p)])
    assert writes == [(3, p) for p in range(150)]


def test_dirty_sweep_sends_page_records(harness):
    bitmap = [1, 1 << 1, 0, 0, (1 << 21) | (1 << 23)]  # pages 0, 33, 149 (+ 151)
    sent, writes, _ = run(harness, dirty_sweep(0x400, 0x00C, 16 * 4, 150, 256)
                          + dirty_sweep(0x400, 0x00C, 16 * 4, 150, 256),
                          dirty=bitmap, lag=1460)
    body = [w for p in (0, 33, 149) for w in [p] + window_words(p)]
    assert sent == ok(body) + ok()                    # cleared by the first read
    assert writes == [(3, 0), (3, 33), (3, 149)]


def test_oversized_write_is_refused_and_its_payload_skipped(harness):
    big = write(0, list(range(600)))                  # 600 > 512 words
    sent, writes, _ = run(harness, big + read(0x100, 1) + info(), feed=100)
    assert sent == ERROR + ok([0]) + ok([INFO_MAGIC, 2, 0b111, (512 << 16) | 512, 0])
    assert writes == []


def test_largest_plain_requests_round_trip(harness):
    # A 224-word burst into plain storage (words 32..255), and the largest
    # plain response, a read of all 512 words, which the ring must hold whole.
    words = list(range(1, 225))
    whole = [0] * 512
    whole[3] = 0                                      # page register
    whole[7] = 1000                                   # FIFO: one pop
    whole[32:256] = words
    whole[256:] = window_words(0)
    sent, _, pops = run(harness, write(0x80, words) + read(0x80, 224) + read(0, 512),
                        lag=4000)
    assert sent == ok() + ok(words) + ok(whole)
    assert pops == 1


def test_old_meaning_of_0x82_is_gone(harness):
    # Old firmware read 0x82 as an incrementing read; now it is a FIFO read.
    sent, _, pops = run(harness, fifo(7 * 4, 2))
    assert sent == ok([1000, 1001]) and pops == 2
