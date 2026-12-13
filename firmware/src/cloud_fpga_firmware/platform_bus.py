"""The Etherbone platform's private Wishbone bus: one master, a few slaves.

The Etherbone core is the only master. Each access goes to the slave whose
region contains the address; nothing else on the chip is reachable. The bus
always answers, so the Etherbone master never hangs:

* An address outside every region is answered at once with 0xFFFFFFFF
  (writes are dropped) and counted in ``errors``.
* An access that gets no ack within ``timeout_cycles`` is answered with
  0xFFFFFFFF and counted in ``timeouts``. For the user region that means the
  user design did not ack: the WishboneCDC keeps waiting for it, so
  ``stalled`` stays high until the design finally acks, and every further
  user-region access in the meantime is refused at once (0xFFFFFFFF, counted
  in ``timeouts`` too) instead of waiting out another timeout. The host reads
  both from the status block, which turns a stuck design into a clear error
  rather than a stream of 0xFFFFFFFF words.

Slaves must ack no earlier than the cycle after they see cyc & stb (every
slave here registers its ack). An ack in the first cycle of an access is
therefore a late ack of an access the bus already gave up on, and is ignored;
so is any ack from a slave that is not being accessed.

Imports only migen. Buses are any objects with the Wishbone B4 signals; the
master's ``adr`` is a 30-bit word address.
"""

from migen import FSM, If, Module, NextState, NextValue, Signal


class Region:
    """A slave on the bus.

    Args:
        name: for documentation and tests.
        base: byte address (aligned to 256 MB: decoded on address bits 31:28).
        size: bytes.
        bus: the slave's Wishbone interface (word address).
        busy: optional signal, high while the slave is still working on an
            access the bus abandoned (WishboneCDC.busy).
    """

    def __init__(self, name, base, size, bus, busy=None):
        if base & 0x0FFFFFFF:
            raise ValueError(f"{name}: base {base:#x} must be 256 MB aligned")
        self.name, self.base, self.size, self.bus, self.busy = (
            name,
            base,
            size,
            bus,
            busy,
        )


class PlatformBus(Module):
    def __init__(self, master, regions, timeout_cycles=2**16):
        self.timeouts = Signal(32)
        self.errors = Signal(32)
        self.stalled = Signal()

        n = len(regions)
        hit = Signal(n)
        top = master.adr[26:30]
        offset = master.adr[:26]
        for i, r in enumerate(regions):
            self.comb += hit[i].eq((top == (r.base >> 28)) & (offset < r.size // 4))

        sel = Signal(max=max(n, 2))
        timer = Signal(max=timeout_cycles + 1)
        first = Signal()
        req = Signal()
        self.comb += req.eq(master.cyc & master.stb)

        watched = [(i, r) for i, r in enumerate(regions) if r.busy is not None]
        if len(watched) > 1:
            raise ValueError("at most one region may have a busy signal")
        refused = Signal()
        if watched:
            i, r = watched[0]
            self.comb += [self.stalled.eq(r.busy), refused.eq(hit[i] & r.busy)]

        # Address, data and strobe lanes go to every slave; cyc/stb only to
        # the selected one while the access is active.
        active = Signal()
        for i, r in enumerate(regions):
            self.comb += [
                r.bus.adr.eq(master.adr[: len(r.bus.adr)]),
                r.bus.dat_w.eq(master.dat_w),
                r.bus.sel.eq(master.sel),
                r.bus.we.eq(master.we),
                r.bus.cyc.eq(active & (sel == i)),
                r.bus.stb.eq(active & (sel == i)),
            ]
        slave_ack = Signal()
        slave_dat = Signal(32)
        for i, r in enumerate(regions):
            self.comb += If(
                sel == i, slave_ack.eq(r.bus.ack), slave_dat.eq(r.bus.dat_r)
            )

        self.submodules.fsm = fsm = FSM(reset_state="IDLE")
        sel_cases = If(hit[0], NextValue(sel, 0))
        for i in range(1, n):
            sel_cases = sel_cases.Elif(hit[i], NextValue(sel, i))

        fsm.act(
            "IDLE",
            If(
                req,
                If(
                    hit == 0,
                    NextValue(self.errors, self.errors + 1),
                    NextState("ERROR"),
                )
                .Elif(
                    refused,
                    NextValue(self.timeouts, self.timeouts + 1),
                    NextState("ERROR"),
                )
                .Else(
                    sel_cases,
                    NextValue(timer, 0),
                    NextValue(first, 1),
                    NextState("ACTIVE"),
                ),
            ),
        )
        fsm.act(
            "ACTIVE",
            active.eq(1),
            NextValue(first, 0),
            NextValue(timer, timer + 1),
            If(
                slave_ack & ~first,
                master.ack.eq(1),
                master.dat_r.eq(slave_dat),
                NextState("IDLE"),
            ).Elif(
                timer == timeout_cycles,
                master.ack.eq(1),
                master.dat_r.eq(0xFFFFFFFF),
                NextValue(self.timeouts, self.timeouts + 1),
                NextState("IDLE"),
            ),
        )
        fsm.act(
            "ERROR",
            master.ack.eq(1),
            master.dat_r.eq(0xFFFFFFFF),
            NextState("IDLE"),
        )
