"""DUT, packet codec and host model for the Etherbone platform's end-to-end
simulation (eb_soc.py); vsim.py runs them under Verilator.

The DUT is the platform's ``EtherboneCore`` (identity ROM and RX gate, LiteEth
UDP/IP core, RX admit FIFO, Etherbone, bus, status) with a stand-in PHY: the
8-bit streams LiteEthPHYRMII would produce, paced like 100 Mbit/s RMII (one
byte every 4 cycles of the 50 MHz PHY clock). Behind the user region sits
the platform's WishboneCDC and a small user design model in cd_user.

``Host`` plays the lab host on the other end of the cable: it frames
Ethernet/IPv4/UDP/Etherbone with a real CRC, answers the board's ARP
requests, keeps a window of requests in flight and matches replies by their
base return address (the tag). Everything the board sends is decoded and
checked (CRC, lengths, checksums).

Needs LiteX and LiteEth (the toolchain image); the tests self-skip without.
"""

import struct
import zlib
from dataclasses import dataclass, field

from liteeth.common import eth_phy_description, eth_udp_user_description
from litex.gen import LiteXModule
from litex.soc.interconnect import stream, wishbone
from migen import Array, Cat, ClockDomainsRenamer, Constant, If, Mux, Signal

from cloud_fpga_firmware.eb_soc import EtherboneCore
from cloud_fpga_firmware.identity import identity_words, parse_identity
from cloud_fpga_firmware.memmap import STATUS_BASE, USER_BASE
from cloud_fpga_firmware.wb_cdc import WishboneCDC

HOST_MAC = bytes.fromhex("021122334455")
HOST_IP = bytes([198, 51, 100, 10])  # a documentation address (RFC 5737)
EB_PORT = 1234
BYTE_CYCLES = 4  # 100 Mbit/s on a 50 MHz PHY clock
IFG_CYCLES = 12 * BYTE_CYCLES

# User design model (word addresses in the 512-word region).
PAGE_REG = 0xC6  # byte 0x318, like mrw_vga_adapter's PAGE
WINDOW = 0x100  # words 0x100..0x1FF: 256-word window (byte 0x400)
RAM_WORDS = 0xC0


def window_word(page, offset):
    return 0x5A000000 | (page & 0xFF) << 16 | offset


# ---- codec -------------------------------------------------------------------


def _ip_checksum(header):
    s = sum(struct.unpack(f"!{len(header) // 2}H", header))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return ~s & 0xFFFF


def eth_frame(dst, src, ethertype, payload, *, bad_crc=False):
    body = dst + src + struct.pack("!H", ethertype) + payload
    body += bytes(max(0, 60 - len(body)))
    crc = zlib.crc32(body) ^ (0xFFFFFFFF if bad_crc else 0)
    return bytes([0x55] * 7 + [0xD5]) + body + struct.pack("<I", crc)


def ipv4_udp(src_ip, dst_ip, sport, dport, payload, proto=17):
    if proto == 17:
        payload = struct.pack("!HHHH", sport, dport, 8 + len(payload), 0) + payload
    hdr = struct.pack(
        "!BBHHHBBH4s4s", 0x45, 0, 20 + len(payload), 0, 0, 64, proto, 0, src_ip, dst_ip
    )
    hdr = hdr[:10] + struct.pack("!H", _ip_checksum(hdr)) + hdr[12:]
    return hdr + payload


def arp(op, sha, spa, tha, tpa):
    return struct.pack("!HHBBH6s4s6s4s", 1, 0x0800, 6, 4, op, sha, spa, tha, tpa)


def eb_record(writes=None, reads=None, be=0x0F, flags=0):
    """One Etherbone packet with one record. writes = (base, [words]),
    reads = (base_ret_addr, [addresses])."""
    wbase, wdata = writes if writes else (0, [])
    rbase, raddr = reads if reads else (0, [])
    out = struct.pack("!HBB", 0x4E6F, 0x10 | flags, 0x44) + bytes(4)
    out += struct.pack("!BBBB", 0, be, len(wdata), len(raddr))
    if wdata:
        out += struct.pack(f"!I{len(wdata)}I", wbase, *wdata)
    if raddr:
        out += struct.pack(f"!I{len(raddr)}I", rbase, *raddr)
    return out


def eb_probe():
    """A probe: the 8-byte header with PF, plus one padding word (LiteEth's
    probe responder answers only when a payload word follows the header)."""
    return struct.pack("!HBB", 0x4E6F, 0x10 | 0x01, 0x44) + bytes(4) + bytes(4)


@dataclass
class Frame:
    dst: bytes
    src: bytes
    ethertype: int
    payload: bytes
    crc_ok: bool
    raw: bytes


def parse_frame(raw):
    assert raw[:8] == bytes([0x55] * 7 + [0xD5]), f"bad preamble {raw[:8].hex()}"
    body, crc = raw[8:-4], raw[-4:]
    ok = struct.pack("<I", zlib.crc32(body)) == crc
    return Frame(
        body[0:6], body[6:12], struct.unpack("!H", body[12:14])[0], body[14:], ok, raw
    )


@dataclass
class EbReply:
    tag: int
    data: list
    probe: bool = False
    src_ip: bytes = b""
    sport: int = 0
    dport: int = 0
    at: int = 0


def parse_udp_eb(ip_payload):
    ihl = (ip_payload[0] & 0xF) * 4
    total = struct.unpack("!H", ip_payload[2:4])[0]
    assert _ip_checksum(ip_payload[:ihl]) == 0, "bad IPv4 header checksum"
    src_ip = ip_payload[12:16]
    udp = ip_payload[ihl:total]
    sport, dport, ulen, _ = struct.unpack("!HHHH", udp[:8])
    assert ulen == len(udp), f"UDP length {ulen} != {len(udp)}"
    eb = udp[8:]
    magic, ver_flags, _sizes = struct.unpack("!HBB", eb[:4])
    assert magic == 0x4E6F
    if ver_flags & 0x02:  # PR: probe response
        return EbReply(
            tag=-1, data=[], probe=True, src_ip=src_ip, sport=sport, dport=dport
        )
    _f, _be, wcount, rcount = struct.unpack("!BBBB", eb[8:12])
    assert rcount == 0, "replies carry writes only"
    base = struct.unpack("!I", eb[12:16])[0]
    data = list(struct.unpack(f"!{wcount}I", eb[16 : 16 + 4 * wcount]))
    assert len(eb) == 16 + 4 * wcount, f"Etherbone length {len(eb)} for {wcount} words"
    return EbReply(tag=base, data=data, src_ip=src_ip, sport=sport, dport=dport)


# ---- DUT ----------------------------------------------------------------------


class FakePHY:
    """What LiteEthPHYRMII gives the MAC: 8-bit streams, preamble included."""

    dw = 8

    def __init__(self):
        self.sink = stream.Endpoint(eth_phy_description(8))  # eth_tx: board -> wire
        self.source = stream.Endpoint(eth_phy_description(8))  # eth_rx: wire -> board
        self.rx = self.source  # keep a handle: the core swaps .source for its gate


class UserModel(LiteXModule):
    """User design in cd_user: RAM words 0..0xBF, PAGE at 0xC6, a 256-word
    read-only window at 0x100 (window_word(page, offset)); registered ack.
    ``hang`` stops all acks while set."""

    def __init__(self, bus):
        self.hang = Signal()
        self.reads = Signal(32)  # completed accesses, for tests
        ram = Array(Signal(32) for _ in range(RAM_WORDS))
        page = Signal(8)
        a = bus.adr
        self.sync.user += [
            bus.ack.eq(0),
            If(
                bus.cyc & bus.stb & ~bus.ack & ~self.hang,
                bus.ack.eq(1),
                self.reads.eq(self.reads + 1),
                If(
                    a[8],
                    bus.dat_r.eq(Cat(a[:8], Constant(0, 8), page, Constant(0x5A, 8))),
                )
                .Elif(
                    a == PAGE_REG,
                    bus.dat_r.eq(page),
                    If(bus.we, page.eq(bus.dat_w)),
                )
                .Elif(
                    a < RAM_WORDS,
                    bus.dat_r.eq(ram[a[:8]]),
                    If(bus.we, ram[a[:8]].eq(bus.dat_w)),
                )
                .Else(bus.dat_r.eq(0)),
            ),
        ]


class EbDUT(LiteXModule):
    """The platform core with the stand-in PHY and the user model.

    ``cdc=False`` puts the user model in cd_sys directly on the bus (the
    prototype's "FB_A": 2 bus cycles per word instead of ~10), which makes
    Etherbone outrun the wire by more.
    """

    def __init__(self, board_id=2, identity=None, cdc=True, **core_kwargs):
        self.phy = FakePHY()
        sys_user = wishbone.Interface(data_width=32, adr_width=9)
        words = identity if identity is not None else identity_words(board_id)
        kw = dict(mdio=None, rx_fifo_depth=2048, buffer_depth=256, etherbone_cd=False)
        kw.update(core_kwargs)
        if cdc:
            user = wishbone.Interface(data_width=32, adr_width=9)
            self.cdc = WishboneCDC(sys_user, user)
            self.user = UserModel(user)
            busy = self.cdc.busy
        else:
            self.user = ClockDomainsRenamer({"user": "sys"})(UserModel(sys_user))
            busy = None
        self.core = EtherboneCore(
            self.phy, sys_user, user_busy=busy, identity_init=words, **kw
        )


class StockEtherbone(LiteXModule):
    """Stock LiteEthEtherbone (master), optionally with the eth-hw
    prototype's RX FIFO (``proto_fifo`` words, admit-or-drop at the first
    beat, no validation), exposing the attributes EtherboneCore expects.
    For comparing against the platform's own block."""

    def __init__(
        self,
        udp,
        udp_port=EB_PORT,
        buffer_depth=256,
        cd="sys",
        rx_fifo_depth=None,
        proto_fifo=2048,
    ):
        from liteeth.frontend.etherbone import (
            LiteEthEtherbonePacketRX,
            LiteEthEtherbonePacketTX,
            LiteEthEtherboneProbe,
            LiteEthEtherboneRecord,
            LiteEthEtherboneWishboneMaster,
        )
        from litex.soc.interconnect.packet import Arbiter, Dispatcher

        port = udp.crossbar.get_port(udp_port, dw=32, cd=cd)
        self.tx = tx = LiteEthEtherbonePacketTX(udp_port)
        self.rx = rx = LiteEthEtherbonePacketRX()
        self.rxfifo = LiteXModule()
        self.rxfifo.drops = Signal(32)
        self.rxfifo.malformed = Signal(32)
        self.rxfifo.admitted = Signal(32)
        if proto_fifo:
            max_pkt = 380
            fifo = stream.SyncFIFO(
                eth_udp_user_description(32), proto_fifo, buffered=True
            )
            self.submodules += fifo
            src = port.source
            first = Signal(reset=1)
            admit = Signal()
            admit_now = Signal()
            self.comb += [
                admit_now.eq(Mux(first, fifo.level <= proto_fifo - max_pkt, admit)),
                src.connect(fifo.sink, omit={"valid", "ready"}),
                fifo.sink.valid.eq(src.valid & admit_now),
                src.ready.eq(1),
                fifo.source.connect(rx.sink),
            ]
            d = self.rxfifo.drops
            self.sync += If(
                src.valid,
                first.eq(src.last),
                If(first, admit.eq(admit_now)),
                If(first & ~admit_now, d.eq(d + 1)),
            )
        else:
            self.comb += port.source.connect(rx.sink)
        self.comb += tx.source.connect(port.sink)
        self.probe = probe = LiteEthEtherboneProbe()
        self.record = record = LiteEthEtherboneRecord(buffer_depth=buffer_depth)
        dispatcher = Dispatcher(rx.source, [probe.sink, record.sink])
        self.comb += dispatcher.sel.eq(~rx.source.pf)
        arbiter = Arbiter([probe.source, record.source], tx.sink)
        self.submodules += dispatcher, arbiter
        self.master = master = LiteEthEtherboneWishboneMaster()
        self.comb += [
            record.receiver.source.connect(master.sink),
            master.source.connect(record.sender.sink),
        ]
        self.bus = master.bus
        self.records = Signal(32)
        self.activity = Signal()


# ---- host model ------------------------------------------------------------------


@dataclass
class Request:
    tag: int
    payload: bytes  # UDP payload (Etherbone)
    expect: list | None = None  # expected read data, if known
    sent_at: list = field(default_factory=list)
    reply: EbReply | None = None
    sport: int = EB_PORT
    probe: bool = False


class Host:
    """The lab host on the other end of the cable."""

    def __init__(
        self,
        board_id=2,
        window=1,
        rto_cycles=None,
        msg_confirm=True,
        moderation_cycles=0,
    ):
        ident = parse_identity(identity_words(board_id))
        self.board_ip = bytes(ident.ip)
        self.board_mac = bytes(ident.mac)
        self.window = window
        self.rto = rto_cycles  # None: never resend
        self.msg_confirm = msg_confirm
        self.queue = []  # Requests not yet sent
        self.inflight = {}  # tag -> Request
        self.done = []
        self.retries = 0
        self.raw_out = []  # extra frames to send (ARP replies, pings, junk)
        self.frames_in = []  # every frame the board sent
        self.arp_requests_seen = 0
        self.arp_replies_seen = 0
        self.icmp_replies = []
        self.unmatched = []
        self.cycle = 0
        self.sent_frames = 0
        # NIC interrupt moderation: the host only sees received frames at
        # multiples of this many cycles (e.g. 204.8 us = 10240 cycles), so
        # it answers in bursts.
        self.moderation = moderation_cycles
        self._backlog = []
        self._tick = 0

    # -- building requests
    def udp_frame(
        self, payload, sport=EB_PORT, bad_crc=False, dst_ip=None, dst_mac=None
    ):
        ip = ipv4_udp(HOST_IP, dst_ip or self.board_ip, sport, EB_PORT, payload)
        return eth_frame(
            dst_mac or self.board_mac, HOST_MAC, 0x0800, ip, bad_crc=bad_crc
        )

    def add(self, req):
        self.queue.append(req)

    def all_done(self):
        return (
            not self.queue
            and not self.inflight
            and not self.raw_out
            and not self._backlog
        )

    # -- the wire, board -> host
    def on_frame(self, raw):
        if self.moderation:
            self._backlog.append((self.cycle, raw))
            return
        self._on_frame(raw)

    def _deliver(self):
        if self._backlog and self.cycle // self.moderation != self._tick:
            self._tick = self.cycle // self.moderation
            backlog, self._backlog = self._backlog, []
            for at, raw in backlog:
                self._on_frame(raw, at)

    def _on_frame(self, raw, at=None):
        f = parse_frame(raw)
        self.frames_in.append(f)
        assert f.crc_ok, "board sent a frame with a bad CRC"
        assert f.src == self.board_mac, f"board sent from {f.src.hex()}"
        if f.ethertype == 0x0806:
            op = struct.unpack("!H", f.payload[6:8])[0]
            spa, tpa = f.payload[14:18], f.payload[24:28]
            assert spa == self.board_ip
            if op == 1:
                self.arp_requests_seen += 1
                if tpa == HOST_IP:
                    self.raw_out.append(
                        eth_frame(
                            f.src,
                            HOST_MAC,
                            0x0806,
                            arp(2, HOST_MAC, HOST_IP, f.src, spa),
                        )
                    )
            else:
                self.arp_replies_seen += 1
            return
        assert f.ethertype == 0x0800
        assert f.dst == HOST_MAC
        proto = f.payload[9]
        if proto == 1:
            self.icmp_replies.append(f.payload)
            return
        assert proto == 17
        rep = parse_udp_eb(f.payload)
        rep.at = self.cycle if at is None else at
        assert rep.src_ip == self.board_ip
        if rep.probe:
            tags = [t for t, r in self.inflight.items() if r.probe]
            req = self.inflight.pop(tags[0]) if tags else None
        else:
            req = self.inflight.pop(rep.tag, None)
        if req is None:
            self.unmatched.append(rep)
            return
        req.reply = rep
        self.done.append(req)

    # -- the wire, host -> board: the next frame to send, if any
    def next_frame(self):
        if self.moderation:
            self._deliver()
        if self.raw_out:
            return self.raw_out.pop(0)
        if self.rto is not None:
            for req in self.inflight.values():
                if self.cycle - req.sent_at[-1] > self.rto:
                    req.sent_at.append(self.cycle)
                    self.retries += 1
                    return self.udp_frame(req.payload, req.sport)
        if self.queue and len(self.inflight) < self.window:
            req = self.queue.pop(0)
            req.sent_at.append(self.cycle)
            self.inflight[req.tag] = req
            return self.udp_frame(req.payload, req.sport)
        return None


def probe_req(tag):
    return Request(tag=tag, payload=eb_probe(), probe=True)


def read_req(tag, addrs, expect=None):
    return Request(tag=tag, payload=eb_record(reads=(tag, addrs)), expect=expect)


def write_req(tag, base, words, then_read=None):
    """Writes, then optionally reads (same record) -- the reply proves it ran."""
    reads = (tag, then_read if then_read is not None else [STATUS_BASE + 4 * 4])
    return Request(tag=tag, payload=eb_record(writes=(base, words), reads=reads))


def user(word):
    return USER_BASE + 4 * word
