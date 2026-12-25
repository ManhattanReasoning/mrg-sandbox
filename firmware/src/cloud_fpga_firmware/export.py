"""Export a user Amaranth or Verilog design to the user_design.v the SoC uses.

The base SoC instantiates a Verilog module named `user_design` with a fixed
Wishbone B4 slave port list (see soc.py, UserDesignWrapper). Two input
languages turn a user's design into that Verilog:

- Amaranth (design.py): locates the top-level design, emits RTLIL, and runs
  yosys to rename the top to `user_design` (export_user_design/resolve_top).
- Plain Verilog (design.v): runs yosys directly on the user's file and
  renames the resolved top module (export_verilog_design/resolve_verilog_top).

Because the Wishbone interface is a fixed contract, the top-level design in
either language is identified by the ports it exposes rather than by any
user-declared ports() method or explicit top flag. Verilog's contract check
also validates width and direction and that no other ports exist, since
soc.py's Migen Instance() wires up exactly these ports by name and would
otherwise leave any extra port dangling.

The exceptions are the optional peripheral ports, in both languages: user
GPIO (gpio_i, gpio_o, gpio_oe: the board's free header pins, see gpio.py)
and the read-only SPI flash (spiflash_*: see spiflash.py), checked against
gpio.GPIO_PORTS and spiflash.ALL_PORTS (pin-level or read engine).

Every export also checks the primitives the design instantiates
(primitives.py): no I/O buffers, no USRMCLK, no LOC attributes -- a design
reaches pins only through those ports.

CLI:
    python -m cloud_fpga_firmware.export --design path/to/design.py --out OUT_DIR
    python -m cloud_fpga_firmware.export --design path/to/design.v --out OUT_DIR \\
        [--top NAME]
"""

import argparse
import functools
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile

from . import spiflash
from .gpio import (
    GPIO_PORTS,
    GpioContractError,
    contract_str,
    gpio_spec,
    module_interface,
    split_ports,
)
from .primitives import VERILOG_DEFAULTS, PrimitiveError, check_user_design

# The Wishbone B4 slave contract every user design exposes; soc.py binds
# these by name. clk/rst are omitted -- Amaranth adds them automatically for
# the sync domain and soc.py binds i_clk/i_rst.
WB_PORTS = (
    "wb_cyc",
    "wb_stb",
    "wb_we",
    "wb_adr",
    "wb_dat_w",
    "wb_sel",
    "wb_dat_r",
    "wb_ack",
)


# The same Wishbone B4 slave contract as WB_PORTS, but as the exact
# {name: (width, direction)} a hand-written Verilog top module's port list
# must match -- unlike Amaranth (which only adds the signals it's asked for),
# plain Verilog can declare arbitrary extra ports, and soc.py's Migen
# Instance() wires up exactly these by name, leaving anything else dangling.
# clk/rst are explicit inputs here (Amaranth's sync domain adds them for
# free; Verilog has no such convention).
VERILOG_WB_PORTS = {
    "clk": (1, "input"),
    "rst": (1, "input"),
    "wb_cyc": (1, "input"),
    "wb_stb": (1, "input"),
    "wb_we": (1, "input"),
    "wb_adr": (9, "input"),
    "wb_dat_w": (32, "input"),
    "wb_sel": (4, "input"),
    "wb_dat_r": (32, "output"),
    "wb_ack": (1, "output"),
}


# Declares the ECP5 primitives (DP16KD and the rest) so a design may
# instantiate them: `hierarchy -check` rejects any module it hasn't seen.
# -nooverwrite keeps a user module that happens to share a library name.
_READ_ECP5_CELLS = (
    "read_verilog -lib -nooverwrite +/ecp5/cells_sim.v +/ecp5/cells_bb.v\n"
)

# Memories deeper than this lose an all-zero initialiser (see
# _drop_large_zero_inits). Smaller ones export quickly and are left alone.
_ZERO_INIT_MIN_WORDS = 1024

# One memory write port or initialiser cell in RTLIL, with its attributes.
_RTLIL_MEMORY_CELL = re.compile(
    r"(?:^[ \t]*attribute [^\n]*\n)*"
    r"^[ \t]*cell \$mem(?:wr|init)_v2 [^\n]*\n"
    r"(?:^(?![ \t]*end$)[^\n]*\n)*"
    r"^[ \t]*end\n",
    re.MULTILINE,
)


def _drop_large_zero_inits(rtlil):
    """Remove the all-zero initialisers of large writable memories from RTLIL.

    Amaranth initialises every Memory, zeros included, and write_verilog
    spells that out one line per word. Yosys takes roughly quadratic time to
    read it back: a design using most of the block RAM runs out of memory.
    ECP5 block RAM powers up zeroed anyway, so the initialiser says nothing.

    Kept: initialisers with any non-zero bit, those of memories no deeper than
    _ZERO_INIT_MIN_WORDS, and those of memories that are never written.
    """

    def strip(module):
        cells = list(_RTLIL_MEMORY_CELL.finditer(module))
        written = {
            _memid(cell[0]) for cell in cells if "cell $memwr_v2 " in cell[0]
        }
        for cell in reversed(cells):
            text = cell[0]
            if "cell $meminit_v2 " not in text or _memid(text) not in written:
                continue
            words = re.search(r"parameter \\WORDS (\d+)$", text, re.MULTILINE)
            zero = re.search(r"connect \\DATA \d+'0+$", text, re.MULTILINE)
            if words and zero and int(words[1]) > _ZERO_INIT_MIN_WORDS:
                module = module[: cell.start()] + module[cell.end() :]
        return module

    # Memory names are only unique within a module.
    return "".join(map(strip, re.split(r"(?m)^(?=module )", rtlil)))


def _memid(cell):
    return re.search(r"parameter \\MEMID (.+)$", cell, re.MULTILINE)[1]


def _verilog_wb_contract_str():
    return ", ".join(
        f"{name}[{width}] ({direction})"
        for name, (width, direction) in VERILOG_WB_PORTS.items()
    ) + f"; plus {contract_str()}; plus {spiflash.contract_str()}"


# The yosys plugin that provides read_slang. oss-cad-suite bundles up to
# 2026-12-22 ship it as `slang`; from 2026-12-23 it is renamed `sv-elab` and
# there is no slang.so, so bumping OSS_CAD_DATE past that changes this name.
SLANG_PLUGIN = "slang"


@functools.cache
def _slang_ecp5_library():
    """read_slang flags that declare the ECP5 primitives as blackboxes.

    yosys-slang (sv-elab) no longer accepts --ignore-unknown-modules, so a
    SystemVerilog design that instantiates a primitive needs its definition at
    elaboration time, parameters included. yosys's own ECP5 models are given as
    library files (-v), and every module in them is marked blackboxed:
    otherwise slang would elaborate a model such as LUT4 or an I/O buffer into
    plain logic, and _check_primitives would no longer see the instance.
    """
    datdir = subprocess.run(
        ["yosys-config", "--datdir"], check=True, capture_output=True, text=True
    ).stdout.strip()
    ecp5 = os.path.join(datdir, "ecp5")
    libs = [os.path.join(ecp5, name) for name in ("cells_sim.v", "cells_bb.v")]
    if any(not re.fullmatch(r"[A-Za-z0-9_./-]+", path) for path in [ecp5, *libs]):
        raise ValueError(f"Unsupported character in the yosys data directory {ecp5!r}")
    with tempfile.TemporaryDirectory() as tmp:
        # Every port of every library module, as "MODULE/PORT" lines.
        list_path = os.path.join(tmp, "cells.txt")
        subprocess.run(
            ["yosys", "-q", "-p",
             f"read_verilog -lib {' '.join(libs)}; select -write {list_path} =*"],
            check=True,
        )
        with open(list_path) as f:
            modules = sorted({line.split("/")[0] for line in f if line.strip()})
    flags = ["-I" + ecp5]
    flags += ["-v " + path for path in libs]
    flags += [
        "--blackboxed-module " + name
        for name in modules
        if re.fullmatch(r"\w+", name)
    ]
    return " ".join(flags)


def _read_verilog(design_path, sources=(), include_dirs=(), top=None):
    # Quote every path for Yosys scripts; reject script delimiters even for
    # direct local CLI callers (cloud bundles already restrict path names).
    def quote(path):
        path = os.path.abspath(path)
        if any(c in path for c in ('"', "\\", "\n", "\r")):
            raise ValueError("Unsupported character in Verilog source path")
        return '"' + path + '"'

    paths = list(dict.fromkeys([design_path, *sources]))
    # Yosys does not unquote the suffix of -I. Cloud bundle paths use a
    # restricted alphabet; reject unsupported local paths rather than silently
    # searching a directory whose name contains literal quote characters.
    include_paths = [os.path.abspath(path) for path in include_dirs]
    if any(not re.fullmatch(r"[A-Za-z0-9_./-]+", path) for path in include_paths):
        raise ValueError(
            "Verilog include directories must not contain spaces or special characters"
        )
    includes = " ".join("-I" + path for path in include_paths)
    if any(path.endswith((".sv", ".svh")) for path in paths):
        # SystemVerilog: yosys-slang reads the whole bundle. It does not unquote
        # paths. ECP5 primitives come from its library (_slang_ecp5_library);
        # an instance of any other undefined module is an elaboration error.
        paths = [os.path.abspath(path) for path in paths]
        if any(not re.fullmatch(r"[A-Za-z0-9_./-]+", path) for path in paths):
            raise ValueError(
                "SystemVerilog paths must not contain spaces or special characters"
            )
        flags = _slang_ecp5_library() + " " + includes
        if top is not None:
            # Elaborate only the top, so extra modules (testbenches) are skipped.
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", top):
                raise ValueError(f"Invalid top module name: {top!r}")
            flags += " --top " + top
        # write_verilog can't express slang's $bwmux cells: lower them.
        read = f"read_slang {flags} {' '.join(paths)}"
        return f"plugin -i {SLANG_PLUGIN}\n{read}\nbwmuxmap\n"
    return (
        VERILOG_DEFAULTS
        + "\nread_verilog "
        + includes
        + " "
        + " ".join(map(quote, paths))
        + "\n"
    )


def _module_ports(design_path, sources=(), include_dirs=(), top=None):
    """{module: {port: (width, direction)}} for every module in a Verilog file.

    Reads the file with yosys and inspects its own JSON netlist -- ports are
    available straight from the parsed source, no elaboration needed.
    """
    with tempfile.TemporaryDirectory() as tmp:
        json_path = os.path.join(tmp, "modules.json")
        script_path = os.path.join(tmp, "inspect.ys")
        with open(script_path, "w") as f:
            f.write(_read_verilog(design_path, sources, include_dirs, top))
            # write_json's JSON backend rejects modules with unprocessed
            # always blocks ("contains processes"); proc doesn't touch ports.
            f.write("proc\n")
            f.write(f'write_json "{json_path}"\n')
        subprocess.run(["yosys", "-q", "-s", script_path], check=True)
        with open(json_path) as f:
            netlist = json.load(f)

    modules = {}
    for name, mod in netlist.get("modules", {}).items():
        modules[name] = {
            pname: (len(pdata["bits"]), pdata["direction"])
            for pname, pdata in mod.get("ports", {}).items()
        }
    return modules


def _matches_verilog_wb_contract(ports):
    """True if a module's ports are the Wishbone contract plus, optionally,
    GPIO- and spiflash-named ports. Whether those are well formed is checked
    separately (_check_gpio, _check_spiflash), so a malformed one gets its
    own error."""
    gpio = split_ports(ports)
    flash = spiflash.split_ports(ports)
    rest = {
        name: shape
        for name, shape in ports.items()
        if name not in gpio and name not in flash
    }
    return (
        rest == VERILOG_WB_PORTS
        and set(gpio) <= set(GPIO_PORTS)
        and set(flash) <= set(spiflash.ALL_PORTS)
    )


def _check_gpio(ports, attrs=None, where=""):
    """Raise SystemExit with the contract if a top's GPIO ports are malformed."""
    try:
        gpio_spec(split_ports(ports), attrs)
    except GpioContractError as exc:
        raise SystemExit(f"Bad GPIO ports{where}: {exc}. Expected {contract_str()}.")


def _check_spiflash(ports, where=""):
    """Raise SystemExit with the contract if a top's spiflash ports are malformed."""
    try:
        spiflash.spiflash_spec(spiflash.split_ports(ports))
    except spiflash.SpiflashContractError as exc:
        raise SystemExit(
            f"Bad spiflash ports{where}: {exc}. Expected {spiflash.contract_str()}."
        )


def _check_ports(ports, attrs=None, where=""):
    _check_gpio(ports, attrs, where)
    _check_spiflash(ports, where)


def _check_primitives(v_path):
    """Refuse a design that instantiates a pin-level primitive (primitives.py)."""
    try:
        check_user_design(v_path)
    except PrimitiveError as exc:
        raise SystemExit(f"Refused design: {exc}")


_GPIO_NAME = re.compile(r"\b(?:gpio_(?:i|o|oe)|spiflash_\w+)\b")


def _check_exported_gpio(v_path):
    """Check the GPIO and spiflash ports of the exported user_design,
    attributes included.

    The final word on directions: an Amaranth signal the design never drives
    is exported as an input, so a gpio_oe left undriven is caught here.
    Skipped (no second yosys pass over a large netlist) when no GPIO or
    spiflash port name appears in the file at all.
    """
    with open(v_path) as f:
        if not _GPIO_NAME.search(f.read()):
            return
    ports, attrs = module_interface(v_path)
    _check_ports(ports, attrs)


def resolve_verilog_top(design_path, top=None, sources=(), include_dirs=()):
    """Identify the top-level module in a Verilog file exposing the Wishbone contract.

    Mirrors resolve_top()'s auto-detect-with-exactly-one-match rule, at the
    module/port-list level instead of the Python-class level: with no `top`
    given, every module in the file is scanned for the fixed Wishbone
    port/width/direction contract (VERILOG_WB_PORTS), and exactly one match
    is required. `top`, if given, skips the scan and validates only that
    module -- use it to disambiguate a file where more than one module
    happens to match (plausible in Verilog, since wb_cyc/wb_stb/etc. are the
    standard signal names an internal Wishbone-connected submodule would
    also use, unlike a rare top-level Elaboratable subclass in Amaranth).

    Args:
        design_path: path to the user's Verilog (.v) file.
        top: optional explicit top-level module name.

    Returns:
        The name of the resolved top-level module.

    Raises:
        SystemExit: if the target module doesn't expose the contract, or
            (with no `top`) zero or more than one module in the file does.
    """
    modules = (
        _module_ports(design_path, sources, include_dirs, top)
        if sources or include_dirs
        else _module_ports(design_path, top=top)
    )

    if top is not None:
        if top not in modules:
            raise SystemExit(
                f"No module named {top!r} in {design_path}. "
                f"Modules found: {', '.join(modules) or 'none'}."
            )
        if not _matches_verilog_wb_contract(modules[top]):
            raise SystemExit(
                f"Module {top!r} in {design_path} does not expose the "
                f"required Wishbone slave contract: {_verilog_wb_contract_str()}."
            )
        _check_ports(modules[top], where=f" on {top!r}")
        return top

    candidates = [
        name for name, ports in modules.items() if _matches_verilog_wb_contract(ports)
    ]
    if len(candidates) == 1:
        _check_ports(modules[candidates[0]], where=f" on {candidates[0]!r}")
        return candidates[0]

    found = ", ".join(candidates) or "none"
    raise SystemExit(
        f"Could not identify a unique top-level module in {design_path}: "
        f"expected exactly one module exposing the Wishbone slave contract "
        f"({_verilog_wb_contract_str()}) (got {found}). "
        f"Pass --top to disambiguate."
    )


def export_verilog_design(design_path, out_dir, top=None, sources=(), include_dirs=()):
    """Export a plain Verilog design to user_design.v with its top renamed.

    Args:
        design_path: path to the user's Verilog (.v) file. Its top-level
            module is identified by the Wishbone-port convention (see
            resolve_verilog_top) unless `top` disambiguates it.
        out_dir: directory for the generated .ys/.v files.
        top: optional explicit top-level module name; only needed when more
            than one module in the file matches the Wishbone contract.

    Returns:
        Path to user_design.v.
    """
    resolved_top = resolve_verilog_top(design_path, top, sources, include_dirs)

    os.makedirs(out_dir, exist_ok=True)
    v_path = os.path.join(out_dir, "user_design.v")

    # Script file rather than -p so paths with spaces survive.
    ys_path = os.path.join(out_dir, "user_design.ys")
    with open(ys_path, "w") as f:
        f.write(_read_verilog(design_path, sources, include_dirs, resolved_top))
        f.write(_READ_ECP5_CELLS)
        f.write(f"hierarchy -check -top {resolved_top}\n")
        f.write("proc; opt\n")
        f.write(f"rename {resolved_top} user_design\n")
        f.write(f'write_verilog "{v_path}"\n')

    subprocess.run(["yosys", "-q", "-s", ys_path], check=True)
    _check_exported_gpio(v_path)
    _check_primitives(v_path)
    print(f"[export] {v_path}")
    return v_path


def _is_wishbone_design(obj):
    """True if obj exposes the full Wishbone B4 slave port contract."""
    from amaranth.hdl import Signal

    return all(isinstance(getattr(obj, name, None), Signal) for name in WB_PORTS)


def design_ports(dut):
    """The port list passed to Verilog generation: the fixed Wishbone ports,
    then whichever optional GPIO (gpio.GPIO_PORTS) and spiflash
    (spiflash.ALL_PORTS) ports the design has."""
    from amaranth.hdl import Signal

    optional = [
        getattr(dut, name)
        for name in (*GPIO_PORTS, *spiflash.ALL_PORTS)
        if isinstance(getattr(dut, name, None), Signal)
    ]
    return [getattr(dut, name) for name in WB_PORTS] + optional


def resolve_top(mod):
    """Instantiate the top-level user design defined in a loaded module.

    The single seam where "which thing is the top module?" is decided: the
    one Elaboratable defined in the module that exposes the Wishbone slave
    contract (WB_PORTS) is selected -- no ports() method required. A future
    SDK can mark the design with a decorator and resolve it here without
    changing any caller.

    Args:
        mod: the user's design module, already imported.

    Returns:
        An instantiated design exposing the Wishbone contract.

    Raises:
        SystemExit: if the module does not define exactly one Wishbone design.
    """
    from amaranth.hdl import Elaboratable

    candidates = []
    for obj in list(vars(mod).values()):
        if (
            isinstance(obj, type)
            and issubclass(obj, Elaboratable)
            and obj.__module__ == mod.__name__
        ):
            try:
                instance = obj()
            except Exception:
                continue
            # We instantiate every candidate just to inspect its ports; mark
            # each "used" so amaranth doesn't warn (UnusedElaboratable) about
            # the ones we discard. The chosen design is elaborated later.
            instance._MustUse__used = True
            if _is_wishbone_design(instance):
                candidates.append(instance)

    if len(candidates) == 1:
        return candidates[0]

    found = ", ".join(type(c).__name__ for c in candidates) or "none"
    raise SystemExit(
        f"Could not identify a unique top-level design in {mod.__file__}: "
        f"expected exactly one Elaboratable exposing the Wishbone slave "
        f"contract (got {found}). The module must define exactly one."
    )


def export_user_design(design_path, out_dir, project_root=None):
    """Export an Amaranth design to Verilog with top renamed to user_design.

    Args:
        design_path: path to the user's design.py file. Its top-level design
            is identified by the Wishbone-port convention (see resolve_top).
        out_dir: directory for the generated .il/.ys/.v files.

    Returns:
        Path to user_design.v.
    """
    from amaranth.back.rtlil import convert

    design_dir = os.path.dirname(os.path.abspath(design_path))
    if project_root is not None:
        sys.path.insert(0, os.path.abspath(project_root))
    sys.path.insert(0, design_dir)
    spec = importlib.util.spec_from_file_location("user_design_mod", design_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    dut = resolve_top(mod)

    os.makedirs(out_dir, exist_ok=True)
    il_path = os.path.join(out_dir, "user_design.il")
    v_path = os.path.join(out_dir, "user_design.v")

    with open(il_path, "w") as f:
        f.write(_drop_large_zero_inits(convert(dut, ports=design_ports(dut))))

    # Script file rather than -p so paths with spaces survive.
    ys_path = os.path.join(out_dir, "user_design.ys")
    with open(ys_path, "w") as f:
        f.write(f'read_rtlil "{il_path}"\n')
        f.write(_READ_ECP5_CELLS)
        f.write("hierarchy -check -top top\n")
        f.write("proc; opt\n")
        f.write("rename top user_design\n")
        f.write(f'write_verilog "{v_path}"\n')

    subprocess.run(["yosys", "-q", "-s", ys_path], check=True)
    _check_exported_gpio(v_path)
    _check_primitives(v_path)
    print(f"[export] {v_path}")
    return v_path


def _infer_lang(design_path):
    """Design language from a file extension: .py -> amaranth, .v/.sv -> verilog."""
    ext = os.path.splitext(design_path)[1].lower()
    if ext == ".py":
        return "amaranth"
    if ext in (".v", ".sv"):
        return "verilog"
    raise SystemExit(
        f"Cannot infer design language from {design_path!r} (extension "
        f"{ext!r}); pass --lang explicitly."
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--design",
        required=True,
        help="path to the user's design.py or .v file (top-level auto-detected)",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="output directory for user_design.v",
    )
    parser.add_argument(
        "--lang",
        choices=("amaranth", "verilog"),
        default=None,
        help="design language; default: inferred from --design's extension",
    )
    parser.add_argument(
        "--top",
        default=None,
        help="explicit top-level module name for a Verilog design; only "
        "needed to disambiguate a file with more than one module exposing "
        "the Wishbone contract (ignored for Amaranth designs)",
    )
    parser.add_argument(
        "--source",
        action="append",
        default=[],
        help="additional Verilog module file (repeatable)",
    )
    parser.add_argument(
        "--include-dir",
        action="append",
        default=[],
        help="Verilog include search directory (repeatable)",
    )
    parser.add_argument(
        "--project-root", default=None, help="bundle root for local Python imports"
    )
    args = parser.parse_args()
    lang = args.lang or _infer_lang(args.design)
    if lang == "verilog":
        export_verilog_design(
            args.design, args.out, args.top, args.source, args.include_dir
        )
    else:
        export_user_design(args.design, args.out, args.project_root)


if __name__ == "__main__":
    main()
