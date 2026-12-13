"""User SPI flash: read-only access to the board's SPI configuration flash.

Importable without LiteX: the pin map, the command allowlist, the port
contract and its checks live here; flashguard.py is the gateware that
enforces the allowlist and soc.py wires it to the pads.

The flash (U4 on the ECP5 evaluation board, 16 MB, quad I/O capable) holds
nothing the platform needs -- boards are configured over JTAG, never from
flash -- but its contents survive power cycles and the board is shared, so a
user design may only ever *read* it. A design never touches the flash pins:
it opts in by adding these top-level ports next to the Wishbone contract
(see export.py), and the SoC puts a platform-owned guard (flashguard.py)
between them and the pads:

    output       spiflash_cs_n    chip select, active low
    output       spiflash_sck     serial clock (reaches the dedicated MCLK
                                  pin through the ECP5 USRMCLK primitive)
    output [3:0] spiflash_dq_o    DQ0..DQ3 levels to drive (DQ0 = MOSI/SI,
                                  DQ1 = MISO/SO, DQ2 = WP#, DQ3 = HOLD#)
    output [3:0] spiflash_dq_oe   1 = drive spiflash_dq_o[n] onto DQn
    input  [3:0] spiflash_dq_i    DQ0..DQ3 pad levels, registered once in
                                  cd_user
    input        spiflash_blocked optional: 1 while the guard holds CS high
                                  after refusing a command, until the design
                                  raises spiflash_cs_n

All five of the first ports are required (an output the design does not
need is tied off: spiflash_dq_oe = 4'b1101 for plain SPI with WP#/HOLD#
driven high); spiflash_blocked is optional. Everything is in cd_user, the
domain user_design runs in. The guard registers each output once and each
input once, so the pads lag the design's outputs by one cycle and
spiflash_dq_i lags the pads by one cycle: after the design's sck register
goes low at edge E, the flash's next bit is in spiflash_dq_i for a sample at
edge E + 3 if the flash's clock-to-output delay (8 ns max) plus I/O delays
fit in one cd_user period, and at E + 4 in any case. SCK can be at most
cd_user / 2.

What the guard enforces, per transaction (CS low):

* The first eight rising SCK edges carry the command byte on DQ0, MSB first.
  During them DQ0 is always driven (spiflash_dq_oe is ignored) and held
  stable across each rising edge, and DQ1..DQ3 are driven high, so the flash
  can only see a plain single-line SPI command: WP# and HOLD# are high (a
  HOLD# pulse would make the flash skip edges the guard counts), and if the
  flash were in QPI (4-line command) mode it would read 0xEE/0xEF/0xFE/0xFF,
  none of which writes.
* If the byte is not in ALLOWED_COMMANDS, the eighth edge never reaches the
  flash and CS goes high instead: the flash has seen seven bits and discards
  them (an incomplete command executes nothing). CS then stays high, and
  spiflash_blocked high, until the design raises spiflash_cs_n.
* SCK never changes in the same cycle as CS, so the flash and the guard
  agree on which edges belong to the transaction.

After an allowed command byte the design controls every line until it
raises CS. Nothing in a read transaction can write: program, erase and
status/configuration writes all need a write-enable (0x06) first, and 0x06
is never let through.

Not supported: QPI mode (0x35 on this Macronix part enters it, so 0x35 is
not allowed, unlike Winbond parts where it reads a status register) and
continuous-read ("performance enhance" / XIP) mode, where a transaction
starts without a command byte -- the guard forces DQ1..DQ3 high during the
mode bits, which makes the flash leave that mode.

The quad and dual-I/O reads (0x6B, 0xEB) need the flash's non-volatile QE
status bit set; writing it is a status write, which the guard refuses. On a
flash with QE = 0 use 0x03, 0x0B, 0x3B or 0xBB.

The read engine (``spiflash_rd_*``, flashreader.py)
---------------------------------------------------
Instead of the pins, a design can take a byte stream from the platform's
read engine, which issues every command itself: quad reads (0x6B) when the
flash's QE bit is set -- the platform sets it, a design never can -- and
single-line reads (0x03) when it is not. A design has either these ports or
the ones above, never both:

    output        spiflash_rd_start   request a read (taken while ready)
    output [23:0] spiflash_rd_addr    first byte, sampled with start
    output [23:0] spiflash_rd_len     bytes to read (0 = none), sampled
                                      with start
    input         spiflash_rd_ready   probed, and no read in flight
    input  [7:0]  spiflash_rd_data    next byte (valid while rd_valid)
    input         spiflash_rd_valid
    output        spiflash_rd_ack     pop the byte (only counts while
                                      rd_valid); hold it low to pause --
                                      the engine stops the flash clock, no
                                      byte is lost
    input  [1:0]  spiflash_rd_mode    optional: 0 probing the flash,
                                      1 single (0x03), 2 quad (0x6B)
    input  [7:0]  spiflash_rd_status  optional: the flash status register
                                      the engine read at start-up

All in cd_user. The engine runs in the fixed 50 MHz control clock (SCK
25 MHz whatever the user clock), so a design gets 12.5 MB/s in quad mode
and 3.1 MB/s in single mode (measured on the board, 1 MiB streams).
"""

from __future__ import annotations

from dataclasses import dataclass

# Flash pins (Lattice FPGA-EB-02017-1.3; bank 8, 3.3 V). SCK is the
# dedicated MCLK pin, which has no general-purpose I/O: it is driven through
# the USRMCLK primitive, so it is not in this map.
FLASH_PINS = {
    "cs_n": "R2",
    "dq0": "W2",  # MOSI / SI
    "dq1": "V2",  # MISO / SO
    "dq2": "Y2",  # WP#
    "dq3": "W1",  # HOLD#
}
FLASH_IOSTANDARD = "LVCMOS33"
FLASH_BALLS = frozenset(FLASH_PINS.values())

# Command bytes the guard lets through. All of them only read, or reset
# volatile state (0x66/0x99 software reset: leaves the array, status and
# configuration registers untouched).
ALLOWED_COMMANDS = {
    0x03: "READ",
    0x0B: "FAST_READ",
    0x3B: "DREAD (1-1-2)",
    0x6B: "QREAD (1-1-4, needs QE)",
    0xBB: "2READ (1-2-2)",
    0xEB: "4READ (1-4-4, needs QE)",
    0x9F: "RDID",
    0x05: "RDSR",
    0x5A: "RDSFDP",
    0xAB: "RES (read electronic id / release deep power-down)",
    0x66: "RSTEN",
    0x99: "RST",
}

# Never allowed, with the reason (documentation and tests; anything not in
# ALLOWED_COMMANDS is refused whether or not it is listed here).
NOTABLE_REFUSED = {
    0x06: "WREN: write enable, the first step of every write",
    0x02: "PP: page program",
    0x38: "4PP: quad page program",
    0x20: "SE: 4 KB sector erase",
    0x52: "BE32K: 32 KB block erase",
    0xD8: "BE: 64 KB block erase",
    0x60: "CE: chip erase",
    0xC7: "CE: chip erase",
    0x01: "WRSR: write status/configuration registers",
    0x35: "EQIO: enter QPI mode (the guard parses single-line commands only)",
    0x2F: "WRSCUR: write security register (permanent lock-down bits)",
    0xB1: "ENSO: enter secured OTP",
    0xB9: "DP: deep power-down",
    0xB0: "PGM/ERS suspend",
}

SPIFLASH_PORTS = {
    "spiflash_cs_n": (1, "output"),
    "spiflash_sck": (1, "output"),
    "spiflash_dq_o": (4, "output"),
    "spiflash_dq_oe": (4, "output"),
    "spiflash_dq_i": (4, "input"),
    "spiflash_blocked": (1, "input"),
}
REQUIRED_PORTS = frozenset(SPIFLASH_PORTS) - {"spiflash_blocked"}

# The read engine's ports (flashreader.SpiFlashReader), the alternative to
# the pin-level ones above.
READER_PORTS = {
    "spiflash_rd_start": (1, "output"),
    "spiflash_rd_addr": (24, "output"),
    "spiflash_rd_len": (24, "output"),
    "spiflash_rd_ready": (1, "input"),
    "spiflash_rd_data": (8, "input"),
    "spiflash_rd_valid": (1, "input"),
    "spiflash_rd_ack": (1, "output"),
    "spiflash_rd_mode": (2, "input"),
    "spiflash_rd_status": (8, "input"),
}
READER_OPTIONAL = frozenset({"spiflash_rd_mode", "spiflash_rd_status"})
READER_REQUIRED = frozenset(READER_PORTS) - READER_OPTIONAL
ALL_PORTS = {**SPIFLASH_PORTS, **READER_PORTS}
PREFIX = "spiflash_"
READER_PREFIX = "spiflash_rd_"


class SpiflashContractError(ValueError):
    """A design's spiflash ports break the contract described in this module."""


@dataclass(frozen=True)
class SpiflashSpec:
    """How a user design reaches the flash, if at all.

    ``enabled``: the pin-level ports (through the guard), with the optional
    blocked flag if ``has_blocked``. ``reader``: the read engine's ports,
    with the optional mode/status inputs it lists.
    """

    enabled: bool = False
    has_blocked: bool = False
    reader: bool = False
    has_mode: bool = False
    has_status: bool = False

    @property
    def uses_flash(self) -> bool:
        return self.enabled or self.reader


NO_SPIFLASH = SpiflashSpec()


def _ports_str(ports, required) -> str:
    return ", ".join(
        f"{name}[{width}] ({direction}"
        + (", optional)" if name not in required else ")")
        for name, (width, direction) in ports.items()
    )


def contract_str() -> str:
    return (
        "optional spiflash ports, all or none: "
        + _ports_str(SPIFLASH_PORTS, REQUIRED_PORTS)
        + "; or, instead, the read engine's ports: "
        + _ports_str(READER_PORTS, READER_REQUIRED)
    )


def split_ports(ports: dict) -> dict:
    """The spiflash-named subset of a port dict."""
    return {name: shape for name, shape in ports.items() if name.startswith(PREFIX)}


def spiflash_spec(ports: dict) -> SpiflashSpec:
    """Validate a top module's spiflash ports and return what it asks for.

    Args:
        ports: {name: (width, direction)} of the spiflash-named ports only.

    Raises:
        SpiflashContractError: on an unknown port, a wrong width or
            direction, or a partial set of the required ports.
    """
    if not ports:
        return NO_SPIFLASH
    unknown = set(ports) - set(ALL_PORTS)
    if unknown:
        raise SpiflashContractError(
            f"unknown spiflash port(s): {', '.join(sorted(unknown))}"
        )
    for name, shape in ports.items():
        if tuple(shape) != ALL_PORTS[name]:
            width, direction = ALL_PORTS[name]
            raise SpiflashContractError(
                f"{name} must be a {width}-bit {direction}, got "
                f"{shape[0]}-bit {shape[1]}"
                + (
                    " (an Amaranth signal the design never drives becomes an input)"
                    if direction == "output" and shape[1] == "input"
                    else ""
                )
            )
    reader = {name for name in ports if name.startswith(READER_PREFIX)}
    if reader:
        if reader != set(ports):
            raise SpiflashContractError(
                "a design has either the pin-level spiflash ports or the read "
                "engine's spiflash_rd_* ports, not both (got "
                + ", ".join(sorted(set(ports) - reader))
                + " with the spiflash_rd_* ones)"
            )
        missing = READER_REQUIRED - reader
        if missing:
            raise SpiflashContractError(
                f"missing spiflash port(s): {', '.join(sorted(missing))} "
                "(a design that uses the read engine has all of "
                + ", ".join(sorted(READER_REQUIRED))
                + ")"
            )
        return SpiflashSpec(
            reader=True,
            has_mode="spiflash_rd_mode" in ports,
            has_status="spiflash_rd_status" in ports,
        )
    missing = REQUIRED_PORTS - set(ports)
    if missing:
        raise SpiflashContractError(
            f"missing spiflash port(s): {', '.join(sorted(missing))} "
            "(a design that uses the flash has all of "
            + ", ".join(sorted(REQUIRED_PORTS))
            + ")"
        )
    return SpiflashSpec(enabled=True, has_blocked="spiflash_blocked" in ports)


def read_spiflash_spec(user_design_v, module: str = "user_design") -> SpiflashSpec:
    """The SpiflashSpec of an exported user_design.v."""
    from .gpio import module_interface

    ports, _ = module_interface(user_design_v, module)
    return spiflash_spec(split_ports(ports))
