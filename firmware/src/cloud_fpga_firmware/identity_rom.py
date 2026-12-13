"""Identity ROM with a boot loader, for the CPU-free (Etherbone) platform.

The same 512 x 32-bit read-only memory as the CPU platform's identity ROM
(``identity.py`` has the image format and the flash-time patch tool), with
the same placeholder, so the lab host's ``ecpbram`` patch is unchanged. With
no CPU to run ``sw/identity.h``, a small state machine reads words 0..6 right
after configuration and applies the same checks:

    magic == "MRGI", version == 1, check == ~(w0 ^ ... ^ w5), MAC high
    word's upper 16 bits zero

It then holds ``mac_address`` (48 bits) and ``ip_address`` (32 bits) as
signals for the UDP/IP core and raises ``ok``; or raises ``bad`` and stays
there. Nothing downstream may open the network before ``ok``: the platform
drops every received Ethernet frame until then, so an unpatched bitstream
never answers ARP or claims an address (the CPU firmware's halt, LED 0x0A).

The memory has exactly ONE read port. The loader owns it for the 9 cycles
after reset; afterwards it serves a read-only Wishbone slave so the host can
read the identity back. A second read port made yosys map the memory to two
true-dual-port DP16KD (x18 per port), splitting every word across two
blocks, which the patch tool refuses (it must find the placeholder in
exactly one BRAM). The CI test ``test_eb_bitstream.py`` patches a built
bitstream to keep it that way.

Imports only migen (no LiteX), so the unit tests simulate it without the
toolchain. ``bus`` is any object with the Wishbone B4 signals (cyc, stb, we,
adr, dat_w, sel, dat_r, ack); the SoC passes a LiteX ``wishbone.Interface``.
"""

from migen import FSM, Cat, If, Memory, Module, NextState, NextValue, Signal

from .identity import HEADER_WORDS, MAGIC, VERSION, WORDS


class _Bus:
    """Wishbone B4 slave signals (word address), without LiteX."""

    def __init__(self, adr_width):
        self.cyc = Signal()
        self.stb = Signal()
        self.we = Signal()
        self.adr = Signal(adr_width)
        self.dat_w = Signal(32)
        self.sel = Signal(4)
        self.dat_r = Signal(32)
        self.ack = Signal()


class IdentityROM(Module):
    """Single-port identity ROM, boot loader and read-only Wishbone slave.

    Args:
        init: the 512 words to build the ROM with. The platform always
            passes the pinned placeholder (``identity.load_placeholder()``);
            tests pass patched images.
        bus: the Wishbone slave interface to serve (default: a new one,
            9-bit word address).

    Outputs (all in the module's sys domain, static once ``done``):
        ok, bad, done, mac_address (48), ip_address (32), board_id (32)
    """

    def __init__(self, init, bus=None):
        if len(init) != WORDS:
            raise ValueError(f"identity image must have {WORDS} words")
        self.bus = bus if bus is not None else _Bus(9)
        self.ok = Signal()
        self.bad = Signal()
        self.done = Signal()
        self.mac_address = Signal(48)
        self.ip_address = Signal(32)
        self.board_id = Signal(32)

        # name="identity": LiteX writes the init file as
        # <build_name>_identity.init, which compiler/identity.py looks for.
        self.specials.mem = mem = Memory(32, WORDS, init=list(init), name="identity")
        self.specials.port = port = mem.get_port()  # synchronous read, 1 cycle

        words = [Signal(32, name=f"identity_w{i}") for i in range(HEADER_WORDS)]
        idx = Signal(4)  # address the loader presents this cycle
        rd = Signal(4)  # address whose data is on port.dat_r this cycle
        loading = Signal()

        # Loader first, then the bus. Keep the full 9-bit address: a narrower
        # one would let yosys shrink the memory and drop placeholder words.
        self.comb += [
            If(loading, port.adr.eq(idx)).Else(port.adr.eq(self.bus.adr[:9])),
            self.bus.dat_r.eq(port.dat_r),
        ]

        # Read-only slave: data is on dat_r one cycle after the address, which
        # is when the registered ack rises. Writes are acked and ignored. No
        # ack while the loader owns the port.
        self.sync += [
            self.bus.ack.eq(0),
            If(
                self.bus.cyc & self.bus.stb & ~self.bus.ack & ~loading,
                self.bus.ack.eq(1),
            ),
        ]

        check = Signal(32)
        self.comb += check.eq(
            ~(words[0] ^ words[1] ^ words[2] ^ words[3] ^ words[4] ^ words[5])
        )
        valid = Signal()
        self.comb += valid.eq(
            (words[0] == MAGIC)
            & (words[1] == VERSION)
            & (words[6] == check)
            & (words[4][16:] == 0)
        )

        self.submodules.fsm = fsm = FSM(reset_state="LOAD")
        fsm.act(
            "LOAD",
            loading.eq(1),
            NextValue(idx, idx + 1),
            NextValue(rd, idx),
            # Data for address rd arrives the cycle after idx == rd.
            If(
                idx != 0,
                *[
                    If(rd == i, NextValue(words[i], port.dat_r))
                    for i in range(HEADER_WORDS)
                ],
            ),
            If(idx == HEADER_WORDS, NextState("CHECK")),
        )
        fsm.act(
            "CHECK",
            If(
                valid,
                NextValue(self.mac_address, Cat(words[5], words[4][:16])),
                NextValue(self.ip_address, words[3]),
                NextValue(self.board_id, words[2]),
                NextState("OK"),
            ).Else(NextState("BAD")),
        )
        fsm.act("OK", self.ok.eq(1), self.done.eq(1))
        fsm.act("BAD", self.bad.eq(1), self.done.eq(1))
