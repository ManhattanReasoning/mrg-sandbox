"""SoC-owned solve-cycle counter for FPSAT entries (opt-in).

Implements section 9 of the FPSAT register map v1 (``CYCLES_LO`` /
``CYCLES_HI``, words 10-11, section 3.8): a 64-bit count of design-clock
cycles from an accepted ``START`` to the end of the solve, kept by the SoC
outside the entry so the entry cannot see or change it.

The module sits in cd_user, between the user-side bus of the WishboneCDC
bridge (``host_bus``, which it serves as a slave) and ``user_design``
(``entry_bus``, which it drives as the only master). Every access is
forwarded to the entry except words 10-11, which are answered here (writes
to them are acknowledged and ignored).

Behaviour (FPSAT register map v1, section 9):

- **Observe.** Whenever no host access is pending, the wrapper reads
  ``STATUS`` (word 1) from the entry itself. Host accesses always win: a host
  request that arrives during such a read waits for it to finish (the entry
  bus is strictly one-transaction-at-a-time, so the two can never collide).
  The register map defines a read side effect only for ``MODEL_DATA`` and
  its window (words 7 and 256-511, which advance the read position);
  ``STATUS`` is a plain read-only status word and section 9 itself has the
  wrapper read it, so the extra reads must not change what the entry does.
  The wrapper only ever reads word 1 and never writes.
- **Start.** When a ``CTRL`` write with ``START`` = 1 and ``ABORT`` = 0 is
  forwarded and acknowledged by the entry while the last ``STATUS`` the
  wrapper observed was idle (``BUSY`` = ``DONE`` = ``REJECTED`` = 0), the
  counter is cleared to 0 and starts. This mirrors the entry's own rule
  (section 3.1: ``START`` is only effective when idle, ``ABORT`` wins).
- **Stop.** The counter stops when a wrapper ``STATUS`` read shows ``DONE``
  or ``REJECTED``, and on any forwarded ``CTRL`` write with ``ABORT`` = 1.
  It then holds its value until the next accepted ``START``.
- **Read.** Words 10 and 11 return the live low and high halves. The halves
  are not snapshotted together; a reader uses the HI, LO, HI retry of
  section 3.8 while the counter runs.

Timing: the 64-bit count is two 32-bit halves. The low half increments
every running cycle; its carry-out (``lo == 0xFFFFFFFF``, taken from the
adder itself) is registered and added into the high half one cycle later, so
no 64-bit carry chain sits on one path. For exactly one cycle after a low
half wrap, ``HI:LO`` reads one 2^32 short; the section 3.8 retry already
catches that (the second ``HI`` read is always later), and the pending carry
is applied even if the counter stops in that cycle, so a stopped value is
always exact.

Imports only migen (no LiteX) so it can be simulated by the unit tests
without the full toolchain installed, like wb_cdc.
"""

from migen import Case, Cat, If, Module, Mux, Signal

#: Word addresses (FPSAT register map v1, section 2).
CTRL_WORD = 0
STATUS_WORD = 1
CYCLES_LO_WORD = 10
CYCLES_HI_WORD = 11

#: CTRL bits.
CTRL_START = 1 << 0
CTRL_ABORT = 1 << 1

#: STATUS bits.
STATUS_BUSY = 1 << 0
STATUS_DONE = 1 << 1
STATUS_REJECTED = 1 << 2

_IDLE, _FWD, _POLL = range(3)


class SolveCycleCounter(Module):
    """Wrapper between the CDC's cd_user bus and ``user_design``.

    ``host_bus`` and ``entry_bus`` are any objects with the Wishbone B4
    signal attributes (cyc, stb, we, adr, dat_w, sel, dat_r, ack), with a
    9-bit word address. All logic is in the ``user`` clock domain.

    Exposed for tests and debug: ``cycles`` (the full count), ``running``.
    ``half_width`` exists only so the tests can exercise the lo -> hi carry
    in a few cycles; the SoC always uses the register map's 32.
    """

    def __init__(self, host_bus, entry_bus, half_width=32):
        hb, eb = host_bus, entry_bus

        # ---- counter -------------------------------------------------------
        lo = Signal(half_width)
        hi = Signal(half_width)
        lo_inc = Signal(half_width)
        lo_cout = Signal()
        carry = Signal()  # registered carry from lo into hi
        self.running = running = Signal()
        self.cycles = Signal(2 * half_width)
        self.comb += [
            Cat(lo_inc, lo_cout).eq(lo + 1),
            self.cycles.eq(Cat(lo, hi)),
        ]

        start = Signal()  # one-cycle pulses from the bus FSM below
        stop = Signal()
        self.sync.user += [
            If(
                start,
                lo.eq(0),
                hi.eq(0),
                carry.eq(0),
                running.eq(1),
            ).Else(
                If(running, lo.eq(lo_inc)),
                carry.eq(running & lo_cout),
                hi.eq(hi + carry),
                If(stop, running.eq(0)),
            ),
        ]

        # ---- bus FSM -------------------------------------------------------
        state = Signal(2, reset=_IDLE)
        # Last STATUS the wrapper read from the entry (BUSY/DONE/REJECTED).
        # Reset to idle: the entry is idle out of reset (section 5/6).
        last_status = Signal(3)
        last_idle = Signal()
        self.comb += last_idle.eq(last_status == 0)

        # The ~hb.ack term blanks the cycle in which this module acks the
        # host: the CDC drops stb on the same edge it samples ack, so without
        # it the finished request would be accepted a second time.
        host_req = Signal()
        self.comb += host_req.eq(hb.cyc & hb.stb & ~hb.ack)
        own_word = Signal()
        self.comb += own_word.eq(hb.adr[1:] == (CYCLES_LO_WORD >> 1))

        # The forwarded request is held in entry_bus's registered outputs, so
        # the start/stop decode on completion reads it from there.
        ctrl_write = Signal()
        self.comb += ctrl_write.eq(eb.we & (eb.adr == CTRL_WORD))

        observed = eb.dat_r[:3]
        self.comb += [
            start.eq(
                (state == _FWD) & eb.ack & ctrl_write
                & eb.dat_w[0] & ~eb.dat_w[1] & last_idle
            ),
            stop.eq(
                ((state == _FWD) & eb.ack & ctrl_write & eb.dat_w[1])
                | ((state == _POLL) & eb.ack & (observed[1] | observed[2]))
            ),
        ]

        self.sync.user += [
            hb.ack.eq(0),
            Case(state, {
                _IDLE: [
                    If(
                        host_req,
                        If(
                            own_word,
                            # Answered here, never forwarded; writes ignored.
                            hb.dat_r.eq(Mux(hb.adr[0], hi, lo)),
                            hb.ack.eq(1),
                        ).Else(
                            eb.adr.eq(hb.adr),
                            eb.dat_w.eq(hb.dat_w),
                            eb.sel.eq(hb.sel),
                            eb.we.eq(hb.we),
                            eb.cyc.eq(1),
                            eb.stb.eq(1),
                            state.eq(_FWD),
                        ),
                    ).Else(
                        # Bus to the entry is idle: read STATUS ourselves.
                        eb.adr.eq(STATUS_WORD),
                        eb.we.eq(0),
                        eb.sel.eq(0xF),
                        eb.cyc.eq(1),
                        eb.stb.eq(1),
                        state.eq(_POLL),
                    ),
                ],
                _FWD: [
                    If(
                        eb.ack,
                        eb.cyc.eq(0),
                        eb.stb.eq(0),
                        hb.dat_r.eq(eb.dat_r),
                        hb.ack.eq(1),
                        state.eq(_IDLE),
                    ),
                ],
                _POLL: [
                    If(
                        eb.ack,
                        eb.cyc.eq(0),
                        eb.stb.eq(0),
                        last_status.eq(observed),
                        state.eq(_IDLE),
                    ),
                ],
                "default": state.eq(_IDLE),
            }),
        ]
