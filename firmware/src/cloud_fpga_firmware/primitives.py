"""Which FPGA primitives a user design may instantiate.

A user design reaches the outside world only through the ports of its
contract (export.py); the SoC owns every pin. The one way around that is to
instantiate a primitive that *is* a pin, or that drives one: an I/O buffer
(TRELLIS_IO, BB, OB, ...) with a LOC attribute, the USRMCLK primitive that
drives the configuration flash's clock pin, JTAGG, the SerDes, the global
set/reset. A design that did could, for instance, write the board's SPI
flash, which every later user of the board and its power-up configuration
see. So:

* every cell in user_design whose type is not a module defined in the
  design itself (and not a yosys-internal ``$`` cell) must be one of
  ALLOWED_PRIMITIVES -- an allowlist, so a primitive this list never heard
  of (declared by the design as a ``(* blackbox *)`` module, say) is refused
  too;
* a design may not define a module named like a refused primitive (such a
  definition could shadow the real one in a later tool);
* no cell or wire in user_design may carry a ``LOC`` attribute (pin
  constraints belong to the SoC).

Checked on the exported user_design.v by export.py (both languages) and
again by soc.build_soc, which is the authoritative check: the export stage
runs user Python (an Amaranth design), the SoC stage does not.

LiteX-free; needs yosys on PATH.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile

#: First line of every Yosys script that reads a user's Verilog. Yosys 0.72
#: added a default limit of 4000 iterations per unrolled ``for`` loop, which
#: rejects an ordinary ``initial`` loop clearing a framebuffer or a block RAM
#: ("loop variable \\i exceeds unroll limit 4000"). Older Yosys had no limit;
#: 2**20 covers every memory the ECP5 holds, one word per pass. It has to be a
#: default, not a ``read_verilog`` option: any later ``read_verilog`` (the ECP5
#: cell library, synth_ecp5's own) resets the option, and ``hierarchy`` then
#: re-elaborates a parameterised module under the reset limit.
#: mrg_build/toolchain.py keeps the same line.
VERILOG_DEFAULTS = "verilog_defaults -add -unroll-limit 1048576"

# ECP5 primitives that stay inside the fabric: logic, carry, distributed and
# block RAM, DSP, clocking (PLL, dividers, clock muxes and buffers), the
# on-chip oscillator and temperature sensor.
ALLOWED_PRIMITIVES = frozenset(
    {
        "LUT2", "LUT4", "INV", "VHI", "VLO", "PFUMX", "L6MUX21", "CCU2C",
        "TRELLIS_COMB", "TRELLIS_FF", "TRELLIS_RAM16X2", "TRELLIS_DPR16X4",
        "DPR16X4C",
        "FD1P3AX", "FD1P3AY", "FD1P3BX", "FD1P3DX", "FD1P3IX", "FD1P3JX",
        "FD1S3AX", "FD1S3AY", "FD1S3BX", "FD1S3DX", "FD1S3IX", "FD1S3JX",
        "DP16KD", "PDPW16KD",
        "MULT18X18D", "ALU54B",
        "EHXPLLL", "CLKDIVF", "DCCA", "DCSC", "ECLKSYNCB", "ECLKBRIDGECS",
        "OSCG", "DTR",
    }
)  # fmt: skip

# Primitives a user design must never instantiate, named for clearer errors
# and for the shadowing check. Anything not in ALLOWED_PRIMITIVES is refused
# whether or not it is listed here.
REFUSED_PRIMITIVES = {
    "USRMCLK": "drives the configuration flash clock pin",
    "TRELLIS_IO": "an I/O pad",
    "BB": "an I/O pad", "BBPU": "an I/O pad", "BBPD": "an I/O pad",
    "IB": "an I/O pad", "IBPU": "an I/O pad", "IBPD": "an I/O pad",
    "OB": "an I/O pad", "OBZ": "an I/O pad", "OBZPU": "an I/O pad",
    "OBZPD": "an I/O pad", "OBCO": "an I/O pad",
    "ILVDS": "an I/O pad", "OLVDS": "an I/O pad",
    "IFS1P3BX": "an I/O register", "IFS1P3DX": "an I/O register",
    "IFS1P3IX": "an I/O register", "IFS1P3JX": "an I/O register",
    "OFS1P3BX": "an I/O register", "OFS1P3DX": "an I/O register",
    "OFS1P3IX": "an I/O register", "OFS1P3JX": "an I/O register",
    "IDDRX1F": "I/O logic", "IDDRX2F": "I/O logic", "IDDR71B": "I/O logic",
    "IDDRX2DQA": "I/O logic", "ODDRX1F": "I/O logic", "ODDRX2F": "I/O logic",
    "ODDR71B": "I/O logic", "ODDRX2DQA": "I/O logic", "ODDRX2DQSB": "I/O logic",
    "OSHX2A": "I/O logic", "TSHX2DQA": "I/O logic", "TSHX2DQSA": "I/O logic",
    "DELAYF": "I/O logic", "DELAYG": "I/O logic", "DQSBUFM": "I/O logic",
    "DDRDLLA": "I/O logic", "DLLDELD": "I/O logic",
    "IOLOGIC": "I/O logic", "SIOLOGIC": "I/O logic",
    "TRELLIS_ECLKBUF": "I/O clocking",
    "JTAGG": "the JTAG port",
    "DCUA": "the SerDes (its own pins)", "EXTREFB": "the SerDes reference clock pins",
    "PCSCLKDIV": "SerDes clocking",
    "GSR": "global set/reset of the whole FPGA", "SGSR": "global set/reset",
    "PUR": "power-up reset of the whole FPGA",
    "SEDGA": "configuration-memory error detection",
    "START": "configuration start-up", "TSALL": "tristates every pin",
    "BCINRD": "I/O bank control", "BCLVDSOB": "I/O bank control",
    "BCSLEWRATEA": "I/O bank control",
    "TRELLIS_SLICE": "a placed slice (nextpnr-internal)",
    "TRELLIS_RAMW": "a placed slice (nextpnr-internal)",
}  # fmt: skip

FORBIDDEN_ATTRS = ("LOC",)


class PrimitiveError(ValueError):
    """A user design instantiates something only the platform may."""


_MODULE = re.compile(r"^module \\?(\S+)$")
_CELL = re.compile(r"^\s*cell \\?(\S+) (\S+)$")
_ATTR = re.compile(r"^\s*attribute \\(\S+) ")
_WIRE = re.compile(r"^\s*wire (?:.* )?(\S+)$")
_INTERNED = re.compile(r"\$pub@\d")


def _rtlil_readable_flag() -> str:
    """``-readable`` if this yosys's write_rtlil knows it, else ``""``.

    Yosys 0.71 started writing interned ids ($pub@N) by default; older
    releases write plain names and refuse the unknown option.
    """
    try:
        out = subprocess.run(
            ["yosys", "-h", "write_rtlil"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return ""
    return "-readable" if "-readable" in out else ""


def scan_rtlil(rtlil: str) -> tuple[dict, list, list]:
    """(modules, cells, located) of an RTLIL dump.

    modules: {name: {attribute names}}; cells: [(module, type, name)];
    located: [(module, kind, name)] of cells and wires with a FORBIDDEN_ATTRS
    attribute.

    Expects plain names (``\\USRMCLK``). Yosys 0.71+ writes interned ids
    (``$pub@N``) unless asked for ``-readable``; such a dump is refused
    rather than scanned, since its cells would all look like ``$`` cells.
    """
    if _INTERNED.search(rtlil):
        raise PrimitiveError(
            "cannot check the design: yosys wrote interned names ($pub@N); "
            "write_rtlil needs -readable"
        )
    modules: dict = {}
    cells: list = []
    located: list = []
    pending: set = set()
    module = None
    for line in rtlil.splitlines():
        attr = _ATTR.match(line)
        if attr:
            pending.add(attr[1])
            continue
        m = _MODULE.match(line)
        if m:
            module = m[1]
            modules[module] = set(pending)
        else:
            cell = _CELL.match(line)
            wire = None if cell else _WIRE.match(line)
            if cell and module is not None:
                cells.append((module, cell[1], cell[2]))
            if (cell or wire) and pending & set(FORBIDDEN_ATTRS):
                located.append(
                    (module, "cell" if cell else "wire", cell[2] if cell else wire[1])
                )
        pending = set()
    return modules, cells, located


def check_rtlil(rtlil: str) -> None:
    """Raise PrimitiveError if the RTLIL breaks the rules in this module."""
    modules, cells, located = scan_rtlil(rtlil)
    problems = []
    for name in sorted(modules):
        if name in REFUSED_PRIMITIVES or "blackbox" in modules[name]:
            problems.append(
                f"module {name!r} is defined by the design but "
                + (
                    f"shares its name with the {name} primitive"
                    if name in REFUSED_PRIMITIVES
                    else "is a blackbox"
                )
            )
    defined = {n for n, attrs in modules.items() if "blackbox" not in attrs}
    for module, ctype, cname in cells:
        if ctype.startswith("$") or ctype in ALLOWED_PRIMITIVES:
            continue
        if ctype in defined and ctype not in REFUSED_PRIMITIVES:
            continue
        why = REFUSED_PRIMITIVES.get(ctype, "not an allowed fabric primitive")
        problems.append(f"{module}: cell {cname} is a {ctype} ({why})")
    for module, kind, name in located:
        problems.append(
            f"{module}: {kind} {name} has a LOC attribute (pins belong to the SoC)"
        )
    if problems:
        raise PrimitiveError(
            "the design uses what only the platform may: "
            + "; ".join(problems)
            + ". User designs reach pins only through their contract ports "
            "(Wishbone, gpio_*, spiflash_*)."
        )


def check_user_design(verilog_paths) -> None:
    """Check an exported user_design.v (or several files) with yosys.

    Reads the Verilog as-is (no ECP5 library, no elaboration), so a
    primitive stays a cell of its own type and nothing is flattened away.
    """
    if isinstance(verilog_paths, (str, os.PathLike)):
        verilog_paths = [verilog_paths]
    with tempfile.TemporaryDirectory() as tmp:
        il_path = os.path.join(tmp, "design.il")
        script = os.path.join(tmp, "prims.ys")
        with open(script, "w") as f:
            f.write(VERILOG_DEFAULTS + "\n")
            for path in verilog_paths:
                f.write(f'read_verilog "{os.path.abspath(path)}"\n')
            f.write(f'write_rtlil {_rtlil_readable_flag()} "{il_path}"\n')
        subprocess.run(["yosys", "-q", "-s", script], check=True)
        with open(il_path) as f:
            check_rtlil(f.read())
