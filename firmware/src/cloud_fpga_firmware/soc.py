"""Cloud FPGA base SoC: VexRiscv + LiteEth + a pluggable user design.

The user design is a Verilog module named `user_design` implementing the
Wishbone B4 slave contract:

    input  clk, rst
    input  wb_cyc, wb_stb, wb_we
    input  [8:0]  wb_adr        (32-bit word address)
    input  [31:0] wb_dat_w
    input  [3:0]  wb_sel
    output [31:0] wb_dat_r
    output        wb_ack        (registered, 1 cycle after cyc & stb)

It is mapped at USER_BASE (0x90000000, 2 KB) and reached at runtime
through the generic Wishbone-bridge firmware (firmware/sw/) speaking the
wire protocol in orchestrator/.../workers/protocol.py.

CLI (the contract expected by the orchestrator's compiler/stages.py):

    python -m cloud_fpga_firmware.soc --user-design user_design.v \
        [--build-dir DIR] [--rom-init firmware_rom.bin] [--headers-only]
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
from migen import ClockSignal, Instance, Module, ResetSignal, Signal

from .crg import CRG
from .identity import load_placeholder
from .memmap import (
    CONTROL_CLK_FREQ,
    IDENTITY_BASE,
    IDENTITY_SIZE,
    MAC_BASE,
    TIMING_TARGET_MHZ,
    USER_BASE,
    USER_SIZE,
)
from .platform import ECP5EvalPlatform
from .wb_cdc import WishboneCDC

DEFAULT_BUILD_DIR = "/tmp/cloud-fpga-build"


class UserDesignWrapper(Module):
    """Migen shim instantiating the user's Verilog module on the bus.

    Amaranth-generated Verilog exposes clk/rst as plain input ports; they
    are tied to cd_user, so the user design runs at SYS_CLK_FREQ while the
    rest of the SoC stays on the fixed control clock. ``self.bus`` is the
    cd_sys-facing side of the WishboneCDC bridge -- that is what the SoC
    interconnect sees.
    """

    def __init__(self):
        self.bus = wishbone.Interface(data_width=32, adr_width=9)
        user_bus = wishbone.Interface(data_width=32, adr_width=9)
        self.submodules.cdc = WishboneCDC(self.bus, user_bus)

        self.specials += Instance(
            "user_design",
            i_clk=ClockSignal("user"),
            i_rst=ResetSignal("user"),
            i_wb_cyc=user_bus.cyc,
            i_wb_stb=user_bus.stb,
            i_wb_we=user_bus.we,
            i_wb_adr=user_bus.adr,
            i_wb_dat_w=user_bus.dat_w,
            i_wb_sel=user_bus.sel,
            o_wb_dat_r=user_bus.dat_r,
            o_wb_ack=user_bus.ack,
        )


class CloudFPGASoC(SoCCore):
    def __init__(self, platform, rom_init=None):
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
        self.submodules.user = UserDesignWrapper()
        self.bus.add_slave(
            "user",
            self.user.bus,
            SoCRegion(origin=USER_BASE, size=USER_SIZE, cached=False),
        )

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

    platform = ECP5EvalPlatform()
    platform.add_source(user_design_v)
    soc = CloudFPGASoC(platform, rom_init=rom_init)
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
    parser.add_argument("--user-design", required=True,
                        help="user design Verilog (top module: user_design)")
    parser.add_argument("--build-dir", default=DEFAULT_BUILD_DIR)
    parser.add_argument("--rom-init", default=None,
                        help="firmware_rom.bin to bake into ROM")
    parser.add_argument("--headers-only", action="store_true",
                        help="generate CSR headers and libraries, skip gateware")
    args = parser.parse_args()

    build_soc(
        args.user_design,
        build_dir=args.build_dir,
        rom_init_bin=args.rom_init,
        compile_gateware=not args.headers_only,
    )


if __name__ == "__main__":
    main()
