"""SpiFlashGuard: the platform-owned filter between user_design and the flash.

Every user design that opts into the SPI flash (spiflash.py has the port
contract and the rules) reaches the pads only through this module, which
makes the flash read-only: it watches the command byte of each transaction
and lets only spiflash.ALLOWED_COMMANDS through.

Single clock domain (``sync``; the SoC renames it to cd_user). All pad-side
outputs are registers, so they are glitch-free and every decision is made
one cycle before the flash sees anything:

    pad_cs_n, pad_sck, pad_dq_o, pad_dq_oe   next value from the design's
                                             request and the guard state
    dq_i                                     pad_dq_i, registered once

State: ``count`` (rising SCK edges passed to the flash in this transaction,
saturating at 8: 8 = command accepted, the design has the lines),
``shift`` (command bits so far, MSB first) and ``blocked``.

The rules (with the reason each one exists):

1. SCK holds whenever CS changes, so an edge is never ambiguous about which
   transaction it belongs to.
2. A rising edge counts when CS is low before and after it (rule 1 makes
   that the only case).
3. While count < 8 (command phase, and all the time CS is high), the guard
   drives DQ0 = the design's dq_o[0] but holds it on a cycle with a rising
   edge (the bit the guard records is the bit that was stable on the pad),
   and drives DQ1..DQ3 high: no HOLD# pause, no write protect games, and no
   4-line (QPI) command can be formed.
4. On the eighth rising edge the guard knows the full byte before passing
   the edge: a refused byte never gets its eighth edge; CS goes high instead
   and stays high (``blocked``) until the design raises its cs_n.
"""

from migen import Cat, If, Module, Mux, Signal

from .spiflash import ALLOWED_COMMANDS


class SpiFlashGuard(Module):
    def __init__(self, allowed=tuple(ALLOWED_COMMANDS)):
        # Design side (driven by user_design).
        self.cs_n = Signal(reset=1)
        self.sck = Signal()
        self.dq_o = Signal(4)
        self.dq_oe = Signal(4)
        # Design side (to user_design).
        self.dq_i = Signal(4)
        self.blocked = Signal()

        # Pad side.
        self.pad_cs_n = Signal(reset=1)
        self.pad_sck = Signal()
        self.pad_dq_o = Signal(4, reset=0b1110)
        self.pad_dq_oe = Signal(4, reset=0b1111)
        self.pad_dq_i = Signal(4)

        # Guard state.
        self.count = count = Signal(4)
        shift = Signal(7)

        # --- next-state logic ------------------------------------------
        base_cs_n = Signal()  # CS the design asks for, before a refusal
        cs_change = Signal()
        want_sck = Signal()
        rise = Signal()
        cmd_byte = Signal(8)
        ok = Signal()
        refuse = Signal()
        cmd_phase = Signal()

        self.comb += [
            base_cs_n.eq(self.cs_n | self.blocked),
            cs_change.eq(base_cs_n != self.pad_cs_n),
            # Rule 1: SCK holds while CS changes.
            want_sck.eq(Mux(cs_change, self.pad_sck, self.sck)),
            # Rule 2.
            rise.eq(~self.pad_sck & want_sck & ~self.pad_cs_n & ~cs_change),
            cmd_phase.eq(count < 8),
            # The pad's DQ0 is what the flash latches on this edge (rule 3
            # holds it), so the command is built from the pad, not from the
            # design's request.
            cmd_byte.eq(Cat(self.pad_dq_o[0], shift)),
            ok.eq(_in_set(cmd_byte, allowed)),
            # Rule 4.
            refuse.eq(rise & cmd_phase & (count == 7) & ~ok),
        ]

        self.sync += [
            self.dq_i.eq(self.pad_dq_i),
            self.pad_cs_n.eq(base_cs_n | refuse),
            self.pad_sck.eq(Mux(refuse, self.pad_sck, want_sck)),
            If(
                self.cs_n,
                self.blocked.eq(0),
            ).Elif(
                refuse,
                self.blocked.eq(1),
            ),
            If(
                base_cs_n | refuse,
                count.eq(0),
                shift.eq(0),
            ).Elif(
                rise & cmd_phase,
                count.eq(count + 1),
                shift.eq(Cat(self.pad_dq_o[0], shift[:6])),
            ),
            If(
                cmd_phase,
                # Rule 3.
                self.pad_dq_o.eq(
                    Cat(Mux(rise, self.pad_dq_o[0], self.dq_o[0]), 0b111)
                ),
                self.pad_dq_oe.eq(0b1111),
            ).Else(
                self.pad_dq_o.eq(self.dq_o),
                self.pad_dq_oe.eq(self.dq_oe),
            ),
        ]


def _in_set(value, members):
    """1 when ``value`` equals any of ``members`` (a sum of comparisons)."""
    hit = 0
    for m in sorted(set(members)):
        hit = hit | (value == m)
    return hit
