"""User GPIO: the free header pins a user design can drive and read.

Importable without LiteX: the pin map, the port contract and its checks live
here; soc.py turns a GpioSpec into pads and tristate buffers.

A user design opts in by adding any of three optional top-level ports next
to the Wishbone contract (see export.py), all the same width W, 1 <= W <=
len(GPIO_PINS) (20, header J39); port bit n is GPIO_PINS[n]:

    input  [W-1:0] gpio_i     pad level, synchronised into cd_user (2 FFs)
    output [W-1:0] gpio_o     level to drive while gpio_oe is high
    output [W-1:0] gpio_oe    1 = drive gpio_o onto the pad, 0 = release it

gpio_o and gpio_oe come as a pair; a design with only gpio_i is input-only.
Each pin's pull resistor is set at build time with a ``mrg_gpio_pull``
attribute on any of the GPIO ports: one of UP, DOWN, NONE for every pin, or
W space-separated values, bit 0 first. Without it every pin gets DOWN, the
ECP5 power-on default, so an undriven input reads 0.

The I/O standard is fixed by the board (the bank's VCCIO), not by the design:
LVCMOS25 on bank 1 pins, LVCMOS33 on bank 0 pins.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from dataclasses import dataclass


@dataclass(frozen=True)
class GpioPin:
    """One user GPIO pin: FPGA ball, where it is on the board, I/O standard."""

    ball: str
    header: str
    iostandard: str


# Port bit n is GPIO_PINS[n]: the 20 signal pins of the fitted 2x20 Versa
# header J39 of the ECP5 evaluation board, in J39 pin order. Source: Lattice
# FPGA-EB-02017-1.3, Table 5.1 and the schematic (J39 pin 29 is E7 there;
# the table leaves its ball blank). Banks from the Trellis database:
#   bank 1, VCCIO1 = 2.5 V (resistor-set default): bits 0-14 and 19
#   bank 0, VCCIO0 = 3.3 V (jumper JP10 default): bits 15-18 (A9 B10 E7 A11)
# The I/O standard follows the bank, so it is per pin and not configurable.
# These balls go to J39 only (A9, B10, A11 also reach the I2C/I3C option
# resistors R52-R54, not fitted). J39's other pins: 3/23 2.5 V, 21 5 V,
# 25/27 3.3 V, 35/37/39 3.3 V, 2 NC, the rest GND.
GPIO_PINS = (
    GpioPin("D15", "J39 pin 4", "LVCMOS25"),
    GpioPin("B15", "J39 pin 5", "LVCMOS25"),
    GpioPin("C15", "J39 pin 6", "LVCMOS25"),
    GpioPin("B13", "J39 pin 7", "LVCMOS25"),
    GpioPin("B20", "J39 pin 8", "LVCMOS25"),
    GpioPin("D11", "J39 pin 9", "LVCMOS25"),
    GpioPin("E11", "J39 pin 10", "LVCMOS25"),
    GpioPin("B12", "J39 pin 11", "LVCMOS25"),
    GpioPin("C12", "J39 pin 12", "LVCMOS25"),
    GpioPin("D12", "J39 pin 13", "LVCMOS25"),
    GpioPin("E12", "J39 pin 14", "LVCMOS25"),
    GpioPin("C13", "J39 pin 15", "LVCMOS25"),
    GpioPin("D13", "J39 pin 16", "LVCMOS25"),
    GpioPin("E13", "J39 pin 17", "LVCMOS25"),
    GpioPin("A14", "J39 pin 18", "LVCMOS25"),
    GpioPin("A9", "J39 pin 19", "LVCMOS33"),
    GpioPin("B10", "J39 pin 20", "LVCMOS33"),
    GpioPin("E7", "J39 pin 29", "LVCMOS33"),
    GpioPin("A11", "J39 pin 31", "LVCMOS33"),
    GpioPin("A19", "J39 pin 33", "LVCMOS25"),
)

GPIO_PORTS = {"gpio_i": "input", "gpio_o": "output", "gpio_oe": "output"}
PULL_ATTR = "mrg_gpio_pull"
PULL_MODES = ("UP", "DOWN", "NONE")
DEFAULT_PULL = "DOWN"


class GpioContractError(ValueError):
    """A design's GPIO ports break the contract described in this module."""


@dataclass(frozen=True)
class GpioSpec:
    """What a user design asks of the GPIO pins."""

    width: int = 0
    has_input: bool = False
    has_output: bool = False
    pull: tuple[str, ...] = ()

    @property
    def pins(self) -> tuple[GpioPin, ...]:
        return GPIO_PINS[: self.width]


NO_GPIO = GpioSpec()


def contract_str() -> str:
    n = len(GPIO_PINS)
    return (
        f"optional gpio_i (input), gpio_o and gpio_oe (outputs, together), "
        f"all the same width 1..{n}"
    )


def _parse_pull(value: object, width: int) -> tuple[str, ...]:
    if isinstance(value, int):
        raise GpioContractError(
            f"{PULL_ATTR} must be a string ({', '.join(PULL_MODES)}), got {value!r}"
        )
    modes = str(value).upper().split()
    if len(modes) == 1:
        modes = modes * width
    if len(modes) != width or any(m not in PULL_MODES for m in modes):
        raise GpioContractError(
            f"{PULL_ATTR} = {value!r}: expected one of {', '.join(PULL_MODES)} "
            f"for every pin, or {width} space-separated values (bit 0 first)"
        )
    return tuple(modes)


def gpio_spec(ports: dict, attrs: dict | None = None) -> GpioSpec:
    """Validate a top module's GPIO ports and return what it asks for.

    Args:
        ports: {name: (width, direction)} of the GPIO ports only (any of
            GPIO_PORTS); other ports are the caller's business.
        attrs: {port name: {attribute: value}}; only PULL_ATTR is read.

    Raises:
        GpioContractError: on an unknown port, a wrong direction or width,
            gpio_o without gpio_oe (or the reverse), or a bad pull value.
    """
    if not ports:
        return NO_GPIO
    unknown = set(ports) - set(GPIO_PORTS)
    if unknown:
        raise GpioContractError(f"unknown GPIO port(s): {', '.join(sorted(unknown))}")
    for name, (width, direction) in ports.items():
        if direction != GPIO_PORTS[name]:
            raise GpioContractError(
                f"{name} must be an {GPIO_PORTS[name]}, not an {direction}"
                + (
                    " (an Amaranth signal the design never drives becomes an input)"
                    if GPIO_PORTS[name] == "output"
                    else ""
                )
            )
    widths = {width for width, _ in ports.values()}
    if len(widths) != 1:
        raise GpioContractError(
            "gpio_i, gpio_o and gpio_oe must all have the same width, got "
            + ", ".join(f"{n}[{w}]" for n, (w, _) in sorted(ports.items()))
        )
    (width,) = widths
    if not 1 <= width <= len(GPIO_PINS):
        raise GpioContractError(
            f"GPIO width {width} out of range: the board has {len(GPIO_PINS)} "
            f"user GPIO pins"
        )
    if ("gpio_o" in ports) != ("gpio_oe" in ports):
        raise GpioContractError(
            "gpio_o and gpio_oe go together: gpio_oe says when gpio_o drives the pad"
        )

    pulls = {
        name: _parse_pull(a[PULL_ATTR], width)
        for name, a in (attrs or {}).items()
        if name in ports and PULL_ATTR in a
    }
    if len(set(pulls.values())) > 1:
        raise GpioContractError(
            f"conflicting {PULL_ATTR} attributes on " + ", ".join(sorted(pulls))
        )
    pull = next(iter(pulls.values()), (DEFAULT_PULL,) * width)
    return GpioSpec(
        width=width,
        has_input="gpio_i" in ports,
        has_output="gpio_o" in ports,
        pull=pull,
    )


def _attr_value(raw: str) -> object:
    """Decode a yosys JSON attribute: strings come out as-is, numbers as
    binary-digit strings (``"00000000000000000000000000000001"``)."""
    if raw and set(raw) <= {"0", "1"} and len(raw) >= 32:
        return int(raw, 2)
    return raw.rstrip() if raw.endswith(" ") else raw


def module_interface(verilog_paths, module: str = "user_design") -> tuple[dict, dict]:
    """({port: (width, direction)}, {port: {attr: value}}) of one module.

    Reads the file(s) with yosys -- interfaces only (``read_verilog -lib``),
    so it is quick even on a large netlist.
    """
    if isinstance(verilog_paths, (str, os.PathLike)):
        verilog_paths = [verilog_paths]
    with tempfile.TemporaryDirectory() as tmp:
        json_path = os.path.join(tmp, "iface.json")
        script = os.path.join(tmp, "iface.ys")
        with open(script, "w") as f:
            for path in verilog_paths:
                f.write(f'read_verilog -lib "{os.path.abspath(path)}"\n')
            f.write(f'write_json "{json_path}"\n')
        subprocess.run(["yosys", "-q", "-s", script], check=True)
        with open(json_path) as f:
            netlist = json.load(f)
    mod = netlist["modules"][module]
    ports = {name: (len(p["bits"]), p["direction"]) for name, p in mod["ports"].items()}
    attrs = {
        name: {k: _attr_value(v) for k, v in net.get("attributes", {}).items()}
        for name, net in mod.get("netnames", {}).items()
        if name in ports
    }
    return ports, attrs


def split_ports(ports: dict) -> dict:
    """The GPIO-named subset of a port dict."""
    return {name: shape for name, shape in ports.items() if name.startswith("gpio_")}


def read_gpio_spec(user_design_v, module: str = "user_design") -> GpioSpec:
    """The GpioSpec of an exported user_design.v."""
    ports, attrs = module_interface(user_design_v, module)
    return gpio_spec(split_ports(ports), attrs)
