"""Cloud FPGA SoC, CPU platform (MRG_PLATFORM=cpu): VexRiscv + LiteEth + a
pluggable user design. The default platform is eb_soc.py (no CPU); the CLI
below dispatches on MRG_PLATFORM.

The user design is a Verilog module named `user_design` implementing the
Wishbone B4 slave contract:

    input  clk, rst
    input  wb_cyc, wb_stb, wb_we
    input  [8:0]  wb_adr        (32-bit word address)
    input  [31:0] wb_dat_w
    input  [3:0]  wb_sel
    output [31:0] wb_dat_r
    output        wb_ack        (registered, 1 cycle after cyc & stb)

and, optionally, the user GPIO ports gpio_i / gpio_o / gpio_oe that reach
the board's free header pins (gpio.py has the contract and the pin map),
and the spiflash_* ports that read the SPI configuration flash through the
platform's read-only guard (spiflash.py, flashguard.py).

It is mapped at USER_BASE (0x90000000, 2 KB) and reached at runtime
through the generic Wishbone-bridge firmware (firmware/sw/) speaking the
wire protocol in orchestrator/.../workers/protocol.py.

CLI (the contract expected by the orchestrator's compiler/stages.py):

    python -m cloud_fpga_firmware.soc --user-design user_design.v \
        [--build-dir DIR] [--rom-init firmware_rom.bin] [--headers-only]

Opt-in: MRG_SOLVE_CYCLE_COUNTER=1 in the environment builds the SoC with the
FPSAT solve-cycle counter (solve_counter.py; FPSAT register map v1 sections
3.8 and 9), which answers words 10-11 of the user region itself. Unset (the
default), all 512 words are forwarded to user_design unchanged.

The CLI builds the platform MRG_PLATFORM names: the CPU-free platform by
default (eb_soc.py: LiteEth hardware UDP/IP + Etherbone, same user-design
contract and USER_BASE; --headers-only is then a no-op and --rom-init is
ignored), this module's SoC with MRG_PLATFORM=cpu.
"""

import argparse

from liteeth.mac import LiteEthMAC
from liteeth.phy.rmii import LiteEthPHYRMII
from litex.soc.cores.gpio import GPIOOut
from litex.soc.integration.builder import Builder
from litex.soc.integration.common import get_mem_data
from litex.soc.integration.soc import SoCRegion
from litex.soc.integration.soc_core import SoCCore
from litex.soc.interconnect import wishbone
from migen import (
    ClockDomainsRenamer,
    ClockSignal,
    Instance,
    Module,
    ResetSignal,
    Signal,
)
from migen.fhdl.specials import Tristate
from migen.genlib.cdc import MultiReg

from .crg import CRG
from .flashguard import SpiFlashGuard
from .flashreader import SpiFlashReader
from .gpio import NO_GPIO, read_gpio_spec
from .identity import load_placeholder
from .memmap import (
    CONTROL_CLK_FREQ,
    IDENTITY_BASE,
    IDENTITY_SIZE,
    MAC_BASE,
    SOLVE_CYCLE_COUNTER,
    TIMING_TARGET_MHZ,
    USER_BASE,
    USER_SIZE,
)
from .platform import ECP5EvalPlatform, gpio_io, spiflash_io
from .primitives import check_user_design
from .solve_counter import SolveCycleCounter
from .spiflash import NO_SPIFLASH, read_spiflash_spec
from .wb_cdc import WishboneCDC

DEFAULT_BUILD_DIR = "/tmp/cloud-fpga-build"


class UserDesignWrapper(Module):
    """Migen shim instantiating the user's Verilog module on the bus.

    Amaranth-generated Verilog exposes clk/rst as plain input ports; they
    are tied to cd_user, so the user design runs at SYS_CLK_FREQ while the
    rest of the SoC stays on the fixed control clock. ``self.bus`` is the
    cd_sys-facing side of the WishboneCDC bridge -- that is what the SoC
    interconnect sees.

    With ``solve_cycle_counter`` (opt-in; default from MRG_SOLVE_CYCLE_COUNTER,
    see memmap.SOLVE_CYCLE_COUNTER) a SolveCycleCounter sits between the
    CDC's cd_user side and user_design and answers words 10-11 itself (FPSAT
    register map v1, section 9). Off, the CDC drives user_design directly,
    exactly as before.

    ``gpio`` (a gpio.GpioSpec) says which GPIO ports user_design has; their
    cd_user-side signals are ``gpio_o``/``gpio_oe`` (from the design) and
    ``gpio_i`` (to it), wired to the pads by the SoC.

    ``spiflash`` (a spiflash.SpiflashSpec): with it enabled, user_design's
    spiflash_* ports go to ``self.flashguard`` (a SpiFlashGuard in cd_user),
    whose pad side the SoC wires to the flash. With ``reader``, its
    spiflash_rd_* ports go to ``self.flashreader`` (a SpiFlashReader: engine
    in cd_sys, ports in cd_user), behind ``self.flashguard`` in cd_sys. The
    design never reaches the flash pins any other way.
    """

    def __init__(self, solve_cycle_counter=None, gpio=NO_GPIO, spiflash=NO_SPIFLASH):
        if solve_cycle_counter is None:
            solve_cycle_counter = SOLVE_CYCLE_COUNTER
        self.bus = wishbone.Interface(data_width=32, adr_width=9)
        user_bus = wishbone.Interface(data_width=32, adr_width=9)
        self.submodules.cdc = WishboneCDC(self.bus, user_bus)
        if solve_cycle_counter:
            entry_bus = wishbone.Interface(data_width=32, adr_width=9)
            self.submodules.solve_counter = SolveCycleCounter(user_bus, entry_bus)
        else:
            entry_bus = user_bus
        # cd_user side of the CDC, and the bus user_design is wired to (the
        # same object when the counter is off).
        self.user_bus, self.entry_bus = user_bus, entry_bus

        self.gpio = gpio
        gpio_ports = {}
        if gpio.width:
            self.gpio_o = Signal(gpio.width)
            self.gpio_oe = Signal(gpio.width)
            self.gpio_i = Signal(gpio.width)
            if gpio.has_output:
                gpio_ports.update(o_gpio_o=self.gpio_o, o_gpio_oe=self.gpio_oe)
            if gpio.has_input:
                gpio_ports.update(i_gpio_i=self.gpio_i)

        self.spiflash = spiflash
        flash_ports = {}
        if spiflash.enabled:
            guard = ClockDomainsRenamer("user")(SpiFlashGuard())
            self.submodules.flashguard = guard
            flash_ports.update(
                o_spiflash_cs_n=guard.cs_n,
                o_spiflash_sck=guard.sck,
                o_spiflash_dq_o=guard.dq_o,
                o_spiflash_dq_oe=guard.dq_oe,
                i_spiflash_dq_i=guard.dq_i,
            )
            if spiflash.has_blocked:
                flash_ports.update(i_spiflash_blocked=guard.blocked)
        elif spiflash.reader:
            # The read engine runs in cd_sys (fixed clock: its SCK and
            # sampling point never depend on the user clock), behind its own
            # guard, also in cd_sys; only its request/stream side is cd_user.
            reader = SpiFlashReader()
            guard = SpiFlashGuard()
            self.submodules.flashreader = reader
            self.submodules.flashguard = guard
            self.comb += [
                guard.cs_n.eq(reader.cs_n),
                guard.sck.eq(reader.sck),
                guard.dq_o.eq(reader.dq_o),
                guard.dq_oe.eq(reader.dq_oe),
                reader.dq_i.eq(guard.dq_i),
            ]
            flash_ports.update(
                o_spiflash_rd_start=reader.start,
                o_spiflash_rd_addr=reader.addr,
                o_spiflash_rd_len=reader.length,
                i_spiflash_rd_ready=reader.ready,
                i_spiflash_rd_data=reader.data,
                i_spiflash_rd_valid=reader.valid,
                o_spiflash_rd_ack=reader.ack,
            )
            if spiflash.has_mode:
                flash_ports.update(i_spiflash_rd_mode=reader.mode)
            if spiflash.has_status:
                flash_ports.update(i_spiflash_rd_status=reader.status)

        self.specials += Instance(
            "user_design",
            i_clk=ClockSignal("user"),
            i_rst=ResetSignal("user"),
            i_wb_cyc=entry_bus.cyc,
            i_wb_stb=entry_bus.stb,
            i_wb_we=entry_bus.we,
            i_wb_adr=entry_bus.adr,
            i_wb_dat_w=entry_bus.dat_w,
            i_wb_sel=entry_bus.sel,
            o_wb_dat_r=entry_bus.dat_r,
            o_wb_ack=entry_bus.ack,
            **gpio_ports,
            **flash_ports,
        )


class CloudFPGASoC(SoCCore):
    def __init__(
        self,
        platform,
        rom_init=None,
        solve_cycle_counter=None,
        gpio=NO_GPIO,
        spiflash=NO_SPIFLASH,
    ):
        SoCCore.__init__(
            self,
            platform,
            clk_freq=CONTROL_CLK_FREQ,
            cpu_type="vexriscv",
            cpu_variant="standard",
            integrated_rom_size=0x10000,
            integrated_rom_init=rom_init or [],
            integrated_sram_size=0x4000,
            ident="Cloud FPGA node",
            ident_version=True,
            with_uart=False,
            with_ctrl=False,
        )

        self.submodules.crg = CRG(platform)

        # Ethernet PHY: RMII, LAN8720A. clock_pads is the pad already
        # requested by CRG; refclk_cd=None because the PHY drives REF_CLK.
        self.submodules.ethphy = LiteEthPHYRMII(
            clock_pads=self.crg.eth_clocks,
            pads=platform.request("eth"),
            refclk_cd=None,
        )

        # Ethernet MAC, CPU-driven: bus_rx/bus_tx expose RX and TX SRAM
        # slots that the firmware reads and writes directly.
        self.submodules.ethmac = LiteEthMAC(
            phy=self.ethphy,
            dw=32,
            interface="wishbone",
            endianness="little",
            with_preamble_crc=True,
        )
        self.bus.add_slave(
            "ethmac",
            self.ethmac.bus_rx,
            SoCRegion(origin=MAC_BASE, size=0x1000, cached=False),
        )
        self.bus.add_slave(
            "ethmac_tx",
            self.ethmac.bus_tx,
            SoCRegion(origin=MAC_BASE + 0x1000, size=0x1000, cached=False),
        )

        # User design region. The name "user" generates USER_BASE in
        # generated/mem.h, which the Wishbone-bridge firmware uses.
        self.submodules.user = UserDesignWrapper(solve_cycle_counter, gpio, spiflash)
        self.bus.add_slave(
            "user",
            self.user.bus,
            SoCRegion(origin=USER_BASE, size=USER_SIZE, cached=False),
        )
        self._add_user_gpio(platform, gpio)
        self._add_user_spiflash(platform, spiflash)

        # Network identity ROM (read-only, one DP16KD). Built with the fixed
        # random placeholder; the lab host swaps in the board's identity at
        # flash time (identity.patch_bitstream) and the firmware reads its
        # MAC/IP from here at boot. The name generates IDENTITY_BASE in
        # generated/mem.h.
        self.submodules.identity = wishbone.SRAM(
            IDENTITY_SIZE,
            read_only=True,
            init=load_placeholder(),
            name="identity",
        )
        self.bus.add_slave(
            "identity",
            self.identity.bus,
            SoCRegion(origin=IDENTITY_BASE, size=IDENTITY_SIZE, cached=False, mode="r"),
        )

        # Heartbeat: LED 0 blinks at ~1.5 Hz (active low).
        led = platform.request("user_led", 0)
        ctr = Signal(26)
        self.sync += ctr.eq(ctr + 1)
        self.comb += led.eq(ctr[25])

        # Debug LEDs: firmware-controlled via CSR (active low, inverted
        # in hardware so writing 1 turns the LED on). D6..D9.
        debug_sigs = Signal(4)
        self.submodules.debug_leds = GPIOOut(debug_sigs)
        for i in range(4):
            dled = platform.request("user_led", i + 1)
            self.comb += dled.eq(~debug_sigs[i])

    def _add_user_gpio(self, platform, gpio):
        """Wire user_design's GPIO ports to the free header pins.

        Only the pins the design asks for (the first gpio.width) get pads
        and buffers; the rest stay unconstrained and unused. With gpio_o /
        gpio_oe each pad is a bidirectional buffer: gpio_oe[n] enables the
        driver, the input side is always live, so a design reads back what
        it drives. An input-only design gets plain input buffers. gpio_i passes
        a two-flop synchroniser in cd_user (the pads are asynchronous to
        every clock here).
        """
        if not gpio.width:
            return
        platform.add_extension(gpio_io(gpio))
        raw_i = Signal(gpio.width)
        for n in range(gpio.width):
            pad = platform.request("user_gpio", n)
            if gpio.has_output:
                self.specials += Tristate(
                    pad, self.user.gpio_o[n], self.user.gpio_oe[n], raw_i[n]
                )
            else:
                # Input-only design: a plain input buffer, so the bitstream
                # has no output driver on the pin at all.
                self.comb += raw_i[n].eq(pad)
        self.specials += MultiReg(raw_i, self.user.gpio_i, "user")

    def _add_user_spiflash(self, platform, spiflash):
        """Wire the SpiFlashGuard's pad side to the SPI configuration flash.

        CS is a plain output; DQ0..DQ3 are bidirectional buffers whose output
        enables the guard owns; the clock goes to the dedicated MCLK pin
        through USRMCLK (USRMCLKTS = 0: always driven). The guard's pad-side
        signals are registers in its domain (cd_user for the pin-level
        ports, cd_sys behind the read engine), and dq_i is registered
        once more inside the guard (the flash's data is synchronous to the
        clock the guard sends it, so no synchroniser is needed).
        """
        if not spiflash.uses_flash:
            return
        guard = self.user.flashguard
        platform.add_extension(spiflash_io())
        pads = platform.request("user_spiflash")
        self.comb += pads.cs_n.eq(guard.pad_cs_n)
        for n in range(4):
            self.specials += Tristate(
                pads.dq[n], guard.pad_dq_o[n], guard.pad_dq_oe[n], guard.pad_dq_i[n]
            )
        self.specials += Instance("USRMCLK", i_USRMCLKI=guard.pad_sck, i_USRMCLKTS=0)


def build_soc(
    user_design_v,
    build_dir=DEFAULT_BUILD_DIR,
    rom_init_bin=None,
    compile_gateware=True,
):
    """Assemble the SoC around a user design and run the LiteX builder.

    Args:
        user_design_v: path to the user design Verilog (top: user_design).
        build_dir: LiteX build output directory.
        rom_init_bin: optional firmware_rom.bin baked into ROM.
        compile_gateware: False generates CSR headers / software only.

    Returns:
        The build directory path.
    """
    import subprocess

    rom_init = None
    if rom_init_bin is not None:
        rom_init = get_mem_data(rom_init_bin, data_width=32, endianness="little")

    # The authoritative check: this stage runs no user code, unlike the
    # export of an Amaranth design (primitives.py).
    check_user_design(user_design_v)
    platform = ECP5EvalPlatform()
    platform.add_source(user_design_v)
    soc = CloudFPGASoC(
        platform,
        rom_init=rom_init,
        gpio=read_gpio_spec(user_design_v),
        spiflash=read_spiflash_spec(user_design_v),
    )
    # LiteX's trellis flow emits no clock constraint (no LPF FREQUENCY, no
    # --freq), so nextpnr would optimize against its built-in 12 MHz default.
    # With the split domains a single global --freq would be wrong in both
    # directions (a low user target would let the router under-optimize the
    # 50 MHz control plane; a high one would over-constrain it), so emit
    # per-clock LPF FREQUENCY constraints instead: cd_sys and cd_eth at
    # their fixed 50 MHz, cd_user at the timing target (default: the user
    # clock; MRG_TIMING_TARGET_MHZ overrides -- it never changes the PLL).
    # A timing miss is reported, not fatal (--timing-allow-fail).
    freq_mhz = CONTROL_CLK_FREQ / 1e6
    platform.add_platform_command(
        f'FREQUENCY NET "{{sys_clk}}" {freq_mhz} MHZ;',
        sys_clk=soc.crg.cd_sys.clk,
    )
    platform.add_platform_command(
        f'FREQUENCY NET "{{eth_clk}}" {freq_mhz} MHZ;',
        eth_clk=soc.crg.cd_eth.clk,
    )
    platform.add_platform_command(
        f'FREQUENCY NET "{{user_clk}}" {TIMING_TARGET_MHZ} MHZ;',
        user_clk=soc.crg.cd_user.clk,
    )
    builder = Builder(
        soc,
        output_dir=build_dir,
        compile_gateware=compile_gateware,
        compile_software=not compile_gateware,
    )
    try:
        builder.build(build_name="cloud_fpga_soc", run=compile_gateware)
    except subprocess.CalledProcessError:
        if compile_gateware:
            raise
        # The LiteX BIOS fails to link with with_uart=False; that's
        # expected -- we use custom firmware. Header/library generation
        # has already happened by this point.
    return build_dir


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--user-design",
        required=True,
        help="user design Verilog (top module: user_design)",
    )
    parser.add_argument("--build-dir", default=DEFAULT_BUILD_DIR)
    parser.add_argument(
        "--rom-init", default=None, help="firmware_rom.bin to bake into ROM"
    )
    parser.add_argument(
        "--headers-only",
        action="store_true",
        help="generate CSR headers and libraries, skip gateware "
        "(a no-op with MRG_PLATFORM=etherbone)",
    )
    args = parser.parse_args()

    from .memmap import PLATFORM

    if PLATFORM == "etherbone":
        # No CPU: nothing to generate headers for, and no ROM to fill.
        if args.headers_only:
            print("MRG_PLATFORM=etherbone: no CPU, no headers to generate")
            return
        if args.rom_init:
            print("MRG_PLATFORM=etherbone: no CPU, ignoring --rom-init")
        from .eb_soc import build_eb_soc

        build_eb_soc(args.user_design, args.build_dir)
        return

    build_soc(
        args.user_design,
        build_dir=args.build_dir,
        rom_init_bin=args.rom_init,
        compile_gateware=not args.headers_only,
    )


if __name__ == "__main__":
    main()
