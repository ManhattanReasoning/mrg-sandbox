"""End-to-end simulation of the Etherbone platform: Ethernet frames in at
the PHY, the platform core (identity gate, LiteEth UDP/IP, the RX
admit/drop FIFO, Etherbone, the platform bus, the status block), the
WishboneCDC and a user-design model, frames out, with a model of the lab
host on the other end (ARP, request window, resends).

Verilated (see vsim.py); each DUT configuration takes ~20 s to build, then
runs ~1M PHY cycles per second. Needs LiteX/LiteEth, verilator and g++, as
in the toolchain image; skipped otherwise:

    docker run --rm -v $PWD:/w -w /w <toolchain image> \\
        python -m pytest firmware/tests/sim -q

MRG_LONG_SIMS=1 adds the slower comparisons against stock LiteEth.
"""

import functools
import os
import shutil

import pytest

pytest.importorskip("liteeth")
if not shutil.which("verilator"):
    pytest.skip("verilator not installed", allow_module_level=True)

from eb_sim import (  # noqa: E402
    HOST_IP,
    HOST_MAC,
    PAGE_REG,
    WINDOW,
    Host,
    StockEtherbone,
    arp,
    eb_record,
    eth_frame,
    probe_req,
    read_req,
    user,
    window_word,
    write_req,
)
from vsim import VSim, build_model, run  # noqa: E402

from cloud_fpga_firmware import status as st  # noqa: E402
from cloud_fpga_firmware.identity import load_placeholder  # noqa: E402
from cloud_fpga_firmware.memmap import STATUS_BASE  # noqa: E402

LONG = os.environ.get("MRG_LONG_SIMS") == "1"


@pytest.fixture(scope="session")
def build_root(tmp_path_factory):
    root = os.environ.get("MRG_SIM_CACHE")
    return root or str(tmp_path_factory.mktemp("vsim"))


_models = {}


def model(build_root, **kw):
    key = tuple(sorted((k, repr(v)) for k, v in kw.items()))
    if key not in _models:
        _models[key] = build_model(build_root, **kw)
    return _models[key]


@pytest.fixture
def sim(build_root):
    sims = []

    def make(**kw):
        timing = {k: kw.pop(k) for k in list(kw) if k.endswith("_ps")}
        s = VSim(model(build_root, **kw), **timing)
        sims.append(s)
        return s

    yield make
    for s in sims:
        s.close()


def _status_words(sim, words):
    """Read status words in one record from a fresh host session."""
    h = Host(window=1)
    h.add(read_req(0xEEE0, [STATUS_BASE + 4 * w for w in words]))
    run(sim, h, max_cycles=sim.cycle + 200_000)
    assert h.done, "status block did not answer"
    return dict(zip(words, h.done[0].reply.data))


def _frame_reqs(sizes, tag0=0x100000, page=0):
    """Window reads shaped like a live-view sweep: records of ``sizes``
    words, consecutive offsets through the 256-word window."""
    reqs, off = [], 0
    for i, n in enumerate(sizes):
        offs = [(off + k) % 256 for k in range(n)]
        reqs.append(
            read_req(
                tag0 + i * 0x1000,
                [user(WINDOW + o) for o in offs],
                [window_word(page, o) for o in offs],
            )
        )
        off += n
    return reqs


def _check(host, n):
    assert not host.inflight, f"no reply to {[hex(t) for t in host.inflight]}"
    assert len(host.done) == n
    for r in host.done:
        if r.expect is not None:
            assert r.reply.data == r.expect, f"tag {r.tag:#x}"


# -- basics -------------------------------------------------------------------


def test_probe_arp_and_status(sim):
    s = sim()
    h = Host(window=1)
    h.add(probe_req(1))
    h.add(read_req(0x10, [STATUS_BASE + 4 * w for w in range(16)]))
    run(s, h, max_cycles=300_000)
    _check(h, 2)
    assert h.arp_requests_seen == 1  # the board resolved the host once
    w = h.done[1].reply.data
    assert w[st.W_MAGIC] == st.STATUS_MAGIC
    assert w[st.W_VERSION] == st.PLATFORM_VERSION
    assert w[st.W_IDENTITY] == 0b101
    assert w[st.W_RX_PACKETS] == 2 and w[st.W_RX_DROPS] == 0
    assert w[st.W_RECORDS] == 0  # counted when the record completes
    assert w[st.W_BUS_ERRORS] == 0 and w[st.W_USER_TIMEOUTS] == 0
    assert w[15] == 0


def test_write_then_read_in_one_record(sim):
    """Stock LiteEth executes a record's base-return-address word as its
    first read (fixed in eb_soc.RecordReceiver): the reply here would be
    [read of 0x2000 >> 2, A, B] and the next request would be corrupted."""
    s = sim()
    h = Host(window=1)
    h.add(
        write_req(
            0x2000,
            user(3),
            [0xCAFEBABE, 0x12345678],
            then_read=[user(3), user(4), STATUS_BASE],
        )
    )
    h.add(read_req(0x3000, [user(4), user(3)]))
    run(s, h, max_cycles=300_000)
    _check(h, 2)
    assert h.done[0].reply.data == [0xCAFEBABE, 0x12345678, st.STATUS_MAGIC]
    assert h.done[1].reply.data == [0x12345678, 0xCAFEBABE]


def test_seq_register_and_record_count(sim):
    s = sim()
    h = Host(window=1)
    h.add(
        write_req(
            0x10,
            STATUS_BASE + 4 * st.W_SEQ,
            [0x00C0FFEE],
            then_read=[STATUS_BASE + 4 * st.W_SEQ],
        )
    )
    h.add(write_req(0x20, user(0), [1, 2, 3, 4], then_read=[user(2)]))
    run(s, h, max_cycles=300_000)
    _check(h, 2)
    assert h.done[0].reply.data == [0x00C0FFEE]
    assert h.done[1].reply.data == [3]
    got = _status_words(s, [st.W_SEQ, st.W_RECORDS, st.W_RX_PACKETS])
    assert got[st.W_SEQ] == 0x00C0FFEE
    assert got[st.W_RECORDS] == 2  # the status read itself is in flight
    assert got[st.W_RX_PACKETS] == 3


def test_writes_without_reply_then_read(sim):
    """Write-only records get no reply; a read after them sees them all
    (records run in order)."""
    s = sim()
    h = Host(window=4)
    for i in range(6):
        h.raw_out.append(h.udp_frame(eb_record(writes=(user(8 + 16 * i), [i] * 16))))
    h.add(read_req(0x40, [user(8 + 16 * i + 15) for i in range(6)]))
    run(s, h, max_cycles=400_000)
    _check(h, 1)
    assert h.done[0].reply.data == list(range(6))


# -- live-view traffic, and the prototype's missing-reply case --------------


@pytest.mark.parametrize("window", [1, 4, 8])
def test_sweep_shaped_traffic(sim, window):
    """Set PAGE, then read the 256-word window in full records, as the SDK's
    viewer does, over several pages."""
    s = sim()
    h = Host(window=window)
    tag = 0x100
    for page in (0, 3, 62):
        h.add(write_req(tag, user(PAGE_REG), [page], then_read=[user(PAGE_REG)]))
        tag += 0x100
        for r in _frame_reqs([255, 1], tag0=tag, page=page):
            h.add(r)
        tag += 0x10000
    # Records run in arrival order, so the reads after a PAGE write see the
    # new page even with several requests in flight.
    run(s, h, max_cycles=1_000_000)
    _check(h, 9)
    assert [r.reply.data[0] for r in h.done[::3]] == [0, 3, 62]


@pytest.mark.parametrize("cdc", [True, False])
@pytest.mark.parametrize("window,moderation", [(6, 0), (8, 0), (6, 10240), (12, 10240)])
def test_record_size_change_gets_every_reply(sim, cdc, window, moderation):
    """The eth-hw prototype lost the reply to the short last record of
    62 x 255 + 1 x 190 at 6+ in flight. Not reproduced here, with or without
    the CDC and with a host NIC's 204.8 us interrupt moderation; see
    firmware/ETHERBONE.md. Three such frames back to back."""
    s = sim(cdc=cdc)
    h = Host(window=window, moderation_cycles=moderation)
    sizes = [255] * 62 + [190]
    for f in range(3):
        for r in _frame_reqs(sizes, tag0=0x1000000 * (f + 1)):
            h.add(r)
    run(s, h, max_cycles=4_000_000)
    _check(h, 3 * 63)
    assert not h.unmatched


@pytest.mark.parametrize("window", [3, 7])
def test_fast_record_after_slow_ones_gets_its_reply(sim, window):
    """Seen on hardware (phase-3 soak, board run): with 3+ requests in flight,
    a record of fast reads (status block or identity ROM, 2 cycles a word)
    right after records of user-region reads (through the WishboneCDC, ~10
    cycles a word) ran (RECORDS counted it) but its reply never reached the
    wire, about 9 times in 10."""
    s = sim()
    h = Host(window=window)
    seq = STATUS_BASE + 4 * st.W_SEQ
    for i in range(6):
        h.add(
            write_req(
                0x100 + i, seq, [i], then_read=[user(WINDOW + k) for k in range(253)]
            )
        )
    h.add(write_req(0x200, seq, [99], then_read=[STATUS_BASE] * 253))
    h.add(write_req(0x201, seq, [98], then_read=[user(WINDOW)] * 10))
    run(s, h, max_cycles=3_000_000)
    assert s.tx_gaps == 0
    _check(h, 8)


@pytest.mark.parametrize("last", [190, 250])
def test_shorter_record_after_longer_ones_gets_its_reply(sim, last):
    """The prototype's finding 3, reproduced on hardware on this platform:
    u255 x 20 then u190 at window 7 lost the last reply 10 times in 10, and
    u250 8 in 10."""
    s = sim()
    h = Host(window=7)
    for r in _frame_reqs([255] * 20 + [last]):
        h.add(r)
    run(s, h, max_cycles=3_000_000)
    assert s.tx_gaps == 0
    _check(h, 21)


def test_mixed_record_sizes(sim):
    import random

    rng = random.Random(7)
    s = sim()
    h = Host(window=8)
    for r in _frame_reqs([rng.randint(1, 255) for _ in range(60)]):
        h.add(r)
    run(s, h, max_cycles=2_000_000)
    _check(h, 60)


# -- a user design that never acks ----------------------------------------------


def test_user_design_that_never_acks(sim):
    s = sim()
    h = Host(window=1)
    h.add(write_req(0x10, user(5), [0x55AA], then_read=[user(5)]))
    run(s, h, max_cycles=200_000)
    _check(h, 1)
    s.set_hang(1)
    h = Host(window=1)
    h.add(read_req(0x20, [user(5), user(6), STATUS_BASE]))
    run(s, h, max_cycles=s.cycle + 400_000)
    _check(h, 1)
    # The first access times out (2^16 cycles), the second is refused at
    # once, the status block still answers.
    assert h.done[0].reply.data == [0xFFFFFFFF, 0xFFFFFFFF, st.STATUS_MAGIC]
    got = _status_words(s, [st.W_USER_STALLED, st.W_USER_TIMEOUTS])
    assert got[st.W_USER_STALLED] == 1
    assert got[st.W_USER_TIMEOUTS] == 2
    s.set_hang(0)
    s.run_cycles(2000)
    h = Host(window=1)
    h.add(read_req(0x30, [user(5)]))
    run(s, h, max_cycles=s.cycle + 200_000)
    _check(h, 1)
    assert h.done[0].reply.data == [0x55AA]
    assert _status_words(s, [st.W_USER_STALLED])[st.W_USER_STALLED] == 0


# -- what the RX FIFO keeps out -------------------------------------------------


def test_malformed_packets_are_dropped_and_counted(sim):
    s = sim()
    h = Host(window=1)
    h.add(probe_req(1))
    run(s, h, max_cycles=200_000)
    good = eb_record(reads=(0x50, [STATUS_BASE]))
    junk = [
        b"\x12\x34" + good[2:],  # bad magic
        good[:-4],  # one read address short
        good + b"\0\0\0\0",  # one word too many
        eb_record(writes=(user(0), [1])) + b"\0" * 8,  # write count mismatch
        good[:8],  # header only
        eb_record(writes=(user(0), [7] * 255), reads=(0x60, [user(0)] * 255))[:-8],
    ]
    for p in junk:
        h.raw_out.append(h.udp_frame(p))
    h.raw_out.append(h.udp_frame(good, bad_crc=True))
    h.add(read_req(0x70, [user(0), STATUS_BASE]))
    run(s, h, max_cycles=s.cycle + 400_000)
    assert not h.unmatched
    assert h.done[-1].tag == 0x70
    assert h.done[-1].reply.data[1] == st.STATUS_MAGIC
    assert h.done[-1].reply.data[0] != 7  # the truncated write never ran
    got = _status_words(s, [st.W_RX_MALFORMED, st.W_RX_DROPS])
    assert got[st.W_RX_MALFORMED] == len(junk) + 1
    assert got[st.W_RX_DROPS] == 0


@pytest.mark.parametrize("stock_limit", [False, True])
def test_record_larger_than_the_record_fifo(sim, stock_limit):
    """A record whose payload (write base + writes + base-return + reads) is
    larger than Etherbone's 256-word record FIFO can never be buffered whole:
    on hardware, 1 write + 255 reads (258 words) wedged Etherbone until the
    FPGA was reloaded (257 still worked). The RX FIFO drops such a request as
    malformed. ``stock_limit`` admits up to the old 368-word limit and shows
    the wedge."""
    kw = {"rx_fifo_max_words": 368} if stock_limit else {}
    s = sim(**kw)
    h = Host(window=1)
    seq = STATUS_BASE + 4 * st.W_SEQ
    h.add(write_req(0x10, seq, [1], then_read=[STATUS_BASE] * 253))  # 256: fits
    run(s, h, max_cycles=400_000)
    _check(h, 1)
    h.raw_out.append(
        h.udp_frame(eb_record(writes=(seq, [2]), reads=(0x11, [STATUS_BASE] * 255)))
    )
    h.add(read_req(0x12, [STATUS_BASE, seq]))
    run(s, h, max_cycles=s.cycle + 600_000)
    if stock_limit:
        assert not h.all_done()  # wedged: the next request is never answered
        return
    assert h.done[-1].tag == 0x12
    assert h.done[-1].reply.data == [st.STATUS_MAGIC, 1]  # the big one never ran
    got = _status_words(s, [st.W_RX_MALFORMED])
    assert got[st.W_RX_MALFORMED] == 1


def test_overload_drops_whole_requests_never_framing(sim):
    """A slow user clock (5 MHz) makes the board slower than the wire: the
    RX FIFO fills and drops whole requests, which the host resends; every
    reply that does come is complete and correct."""
    s = sim(user_ps=200_000)
    h = Host(window=16, rto_cycles=150_000)
    for r in _frame_reqs([255] * 40):
        h.add(r)
    run(s, h, max_cycles=6_000_000)
    _check(h, 40)
    got = _status_words(s, [st.W_RX_DROPS, st.W_RX_MALFORMED])
    assert got[st.W_RX_DROPS] > 0
    assert got[st.W_RX_MALFORMED] == 0
    assert h.retries >= got[st.W_RX_DROPS]


def test_arp_request_answered_while_streaming(sim):
    s = sim()
    for at in (500, 7000, 21000):
        h = Host(window=8)
        for r in _frame_reqs([250] * 30):
            h.add(r)
        req = eth_frame(
            b"\xff" * 6,
            HOST_MAC,
            0x0806,
            arp(1, HOST_MAC, HOST_IP, bytes(6), h.board_ip),
        )
        start = s.cycle
        sent = []

        def on_cycle(sim_, host, req=req, start=start, at=at, sent=sent):
            if not sent and sim_.cycle > start + 40000 + at:
                host.raw_out.append(req)
                sent.append(1)

        run(s, h, max_cycles=s.cycle + 2_000_000, on_cycle=on_cycle)
        _check(h, 30)
        assert h.arp_replies_seen == 1


def test_placeholder_identity_keeps_the_network_shut(sim):
    s = sim(identity=load_placeholder())
    h = Host(window=1)
    h.add(probe_req(1))
    h.raw_out.append(
        eth_frame(
            b"\xff" * 6,
            HOST_MAC,
            0x0806,
            arp(1, HOST_MAC, HOST_IP, bytes(6), h.board_ip),
        )
    )
    run(s, h, max_cycles=300_000)
    assert not h.done and not h.frames_in


# -- comparisons with stock LiteEth (slow: MRG_LONG_SIMS=1) --------------------


@pytest.mark.skipif(not LONG, reason="MRG_LONG_SIMS=1")
def test_stock_etherbone_wedges_where_the_platform_does_not(sim):
    """Prototype finding 1, reproduced: stock Etherbone (no RX FIFO) behind
    a host answering in 204.8 us bursts stops answering for good; the
    platform's block keeps going."""
    stock = sim(
        cdc=False, etherbone_cls=functools.partial(StockEtherbone, proto_fifo=0)
    )
    h = Host(window=6, moderation_cycles=10240)
    for r in _frame_reqs([255] * 12):
        h.add(r)
    run(stock, h, max_cycles=1_500_000)
    assert len(h.done) < 12
    h2 = Host(window=1)
    h2.add(probe_req(1))
    run(stock, h2, max_cycles=stock.cycle + 300_000)
    assert not h2.done  # wedged

    plat = sim(cdc=False)
    h = Host(window=6, moderation_cycles=10240)
    for r in _frame_reqs([255] * 12):
        h.add(r)
    run(plat, h, max_cycles=1_500_000)
    _check(h, 12)
