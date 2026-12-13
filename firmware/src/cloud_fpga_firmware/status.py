"""Status block of the Etherbone platform (STATUS_BASE, 16 words).

Read-only except SEQ. Word offsets (byte offset = 4 * word):

  0  MAGIC          0x4D524745 ("MRGE"): an Etherbone-platform board
  1  VERSION        3 (platform version; the CPU firmware's INFO says 2)
  2  LINK           PHY link state, phy.h PHY_STATE_* layout, live
                    (bits 2:0 speed code, 3 link, 4 fixed at this boot,
                    5 no PHY, 12:8 PHY address)
  3  IDENTITY       bit 0 identity valid, bit 1 identity invalid (never
                    readable over the network: RX stays shut), bit 2 loaded
  4  SEQ            read/write: the host writes it last in every packet and
                    reads it back, so a reply proves the packet ran
  5  USER_TIMEOUTS  user-region accesses answered 0xFFFFFFFF because the
                    design did not ack in time (or was still stuck)
  6  USER_STALLED   bit 0: a user-region access is still waiting for the
                    design's ack
  7  RX_DROPS       Etherbone requests dropped whole by the RX admit FIFO
                    because it had no room for them
  8  RX_PACKETS     Etherbone requests admitted
  9  BUS_ERRORS     accesses outside every region (answered 0xFFFFFFFF)
  10 PHY_BOOT       reg 18 << 16 | BMCR as read at power-up, before any fix
  11 PHY_LIVE       reg 18 << 16 | BMCR from the latest poll (100 ms)
  12 UPTIME_MS      milliseconds since configuration (wraps after 49 days)
  13 RECORDS        Etherbone records executed (all accesses done and, for
                    reads, the reply words queued). After a lost reply the
                    host reads it to learn how many of its requests ran.
  14 RX_MALFORMED   requests dropped whole as malformed: not Etherbone, not
                    exactly one record of the length its header gives, or a
                    receive (CRC) error
  15                0

Imports only migen. ``bus`` is any Wishbone B4 slave bundle (word address).
"""

from migen import Constant, If, Module, Signal

STATUS_MAGIC = 0x4D524745  # "MRGE"
PLATFORM_VERSION = 3
STATUS_WORDS = 16

W_MAGIC, W_VERSION, W_LINK, W_IDENTITY, W_SEQ = 0, 1, 2, 3, 4
W_USER_TIMEOUTS, W_USER_STALLED, W_RX_DROPS, W_RX_PACKETS, W_BUS_ERRORS = 5, 6, 7, 8, 9
W_PHY_BOOT, W_PHY_LIVE, W_UPTIME_MS, W_RECORDS, W_RX_MALFORMED = 10, 11, 12, 13, 14


class StatusBlock(Module):
    """The status words; every input is a signal in this module's domain."""

    def __init__(
        self,
        bus,
        clk_freq,
        link_state=0,
        identity_ok=0,
        identity_bad=0,
        identity_done=0,
        user_timeouts=0,
        user_stalled=0,
        rx_drops=0,
        rx_packets=0,
        bus_errors=0,
        phy_boot=0,
        phy_live=0,
        records=0,
        rx_malformed=0,
    ):
        self.bus = bus
        self.seq = seq = Signal(32)
        self.uptime_ms = uptime = Signal(32)

        tick = Signal(max=int(clk_freq // 1000) + 1)
        self.sync += [
            tick.eq(tick + 1),
            If(tick == int(clk_freq // 1000) - 1, tick.eq(0), uptime.eq(uptime + 1)),
        ]

        identity = Signal(32)
        self.comb += identity.eq(
            identity_ok | (identity_bad << 1) | (identity_done << 2)
        )
        words = {
            W_MAGIC: Constant(STATUS_MAGIC, 32),
            W_VERSION: Constant(PLATFORM_VERSION, 32),
            W_LINK: link_state,
            W_IDENTITY: identity,
            W_SEQ: seq,
            W_USER_TIMEOUTS: user_timeouts,
            W_USER_STALLED: user_stalled,
            W_RX_DROPS: rx_drops,
            W_RX_PACKETS: rx_packets,
            W_BUS_ERRORS: bus_errors,
            W_PHY_BOOT: phy_boot,
            W_PHY_LIVE: phy_live,
            W_UPTIME_MS: uptime,
            W_RECORDS: records,
            W_RX_MALFORMED: rx_malformed,
        }
        adr = bus.adr[:4]
        self.sync += [
            bus.ack.eq(0),
            If(
                bus.cyc & bus.stb & ~bus.ack,
                bus.ack.eq(1),
                If(bus.we & (adr == W_SEQ), seq.eq(bus.dat_w)),
                bus.dat_r.eq(0),
                *[If(adr == i, bus.dat_r.eq(w)) for i, w in words.items()],
            ),
        ]
