"""ECP5 Evaluation Board platform definition.

Board:  LFE5UM5G-85F-EVN  (device LFE5UM5G-85F-8BG381)
PHY:    LAN8720A breakout on J40
Clock:  12 MHz FTDI oscillator at A10 (present only while the mini-USB
        programming cable is connected -- keep it plugged in)

Pin assignments are hardware-verified; there is no separate .lpf
constraints file -- this _io list is the constraints source.

  J4   REF_CLK  Input  50 MHz from PHY; global-clock-capable (GR_PCLK6_0)
  L4   MDIO     Bidir  1.5 kOhm pull-up on breakout required
  K4   MDC      Output SMI clock
  G1   RXD[0]   Input
  N5   RXD[1]   Input
  L5   CRS_DV   Input
  J5   TXEN     Output
  K2   TXD[0]   Output
  M5   TXD[1]   Output
  nRST not wired; pulled high on breakout board.
"""

from litex.build.generic_platform import IOStandard, Misc, Pins, Subsignal
from litex.build.lattice import LatticePlatform

from .gpio import GPIO_PINS
from .spiflash import FLASH_IOSTANDARD, FLASH_PINS

_io = [
    # 12 MHz from FTDI U1. JP2 must be installed; JP1 must be removed.
    ("clk12", 0, Pins("A10"), IOStandard("LVCMOS33")),

    # LAN8720A RMII. REF_CLK is an INPUT: the PHY drives 50 MHz on J4.
    ("eth_clocks", 0,
        Subsignal("ref_clk", Pins("J4")),
        IOStandard("LVCMOS33"),
    ),
    ("eth", 0,
        Subsignal("tx_data", Pins("K2 M5")),
        Subsignal("tx_en", Pins("J5")),
        Subsignal("rx_data", Pins("G1 N5")),
        Subsignal("crs_dv", Pins("L5")),
        Subsignal("mdio", Pins("L4")),
        Subsignal("mdc", Pins("K4")),
        # rst_n omitted: nRST not wired; pulled high on breakout.
        IOStandard("LVCMOS33"),
    ),

    # Eight general-purpose LEDs, Bank 1, active low.
    ("user_led", 0, Pins("A13"), IOStandard("LVCMOS25")),
    ("user_led", 1, Pins("A12"), IOStandard("LVCMOS25")),
    ("user_led", 2, Pins("B19"), IOStandard("LVCMOS25")),
    ("user_led", 3, Pins("A18"), IOStandard("LVCMOS25")),
    ("user_led", 4, Pins("B18"), IOStandard("LVCMOS25")),
    ("user_led", 5, Pins("C17"), IOStandard("LVCMOS25")),
    ("user_led", 6, Pins("A17"), IOStandard("LVCMOS25")),
    ("user_led", 7, Pins("B17"), IOStandard("LVCMOS25")),
]


class ECP5EvalPlatform(LatticePlatform):
    def __init__(self):
        LatticePlatform.__init__(
            self,
            "LFE5UM5G-85F-8BG381",
            _io,
            toolchain="trellis",
        )


def gpio_io(spec):
    """Platform resources ("user_gpio", n) for the first spec.width user GPIO
    pins (gpio.GPIO_PINS), each with the pull resistor the design chose.

    Added with platform.add_extension() per build, because the pull mode is
    the user design's choice; the balls and I/O standards are fixed here.
    """
    return [
        (
            "user_gpio",
            n,
            Pins(pin.ball),
            IOStandard(pin.iostandard),
            Misc(f"PULLMODE={pull}"),
        )
        for n, (pin, pull) in enumerate(zip(GPIO_PINS, spec.pull))
    ]


def spiflash_io():
    """Platform resource ("user_spiflash", 0): the SPI configuration flash's
    chip select and four data lines (spiflash.FLASH_PINS), pulled up.

    Only soc.py's SpiFlashGuard drives these; a user design never sees the
    resource. The flash clock is the dedicated MCLK pin, reached through the
    USRMCLK primitive, so it is not a resource.
    """
    p = FLASH_PINS
    return [
        (
            "user_spiflash",
            0,
            Subsignal("cs_n", Pins(p["cs_n"])),
            Subsignal("dq", Pins(" ".join(p[f"dq{n}"] for n in range(4)))),
            IOStandard(FLASH_IOSTANDARD),
            Misc("PULLMODE=UP"),
        )
    ]
