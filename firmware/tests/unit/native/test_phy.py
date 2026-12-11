"""Native tests for the boot-time PHY fix (firmware/sw/phy.h).

A fake LAN8720A behind the MDIO macros: out of power-up the boards' PHY has
auto-negotiation off at 10/half (BMCR 0x0000, reg 18 0x6001, reg 31
0x0044). phy_init() must switch it to auto-negotiation only then, keep the
PHY address, never touch a PHY that already negotiates, and never hang.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SW = HERE.parents[2] / "sw"
CC = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")

pytestmark = pytest.mark.skipif(CC is None, reason="no host C compiler")


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    exe = tmp_path_factory.mktemp("phy") / "harness"
    subprocess.run([CC, "-std=c99", "-O1", "-Wall", "-Werror", f"-I{SW}",
                    str(HERE / "phy_harness.c"), "-o", str(exe)], check=True)
    return exe


def run(harness, **env):
    out = subprocess.run([str(harness)], capture_output=True, text=True, check=True,
                         env={**os.environ, **{k: str(v) for k, v in env.items()}}
                         ).stdout.splitlines()
    writes = [tuple(int(x, 16 if i == 2 else 10) for i, x in enumerate(ln.split()[1:]))
              for ln in out if ln.startswith("W ")]
    state = int(out[-2].split()[1], 16)
    return state, writes, int(out[-1].split()[1])


def test_power_up_10_half_is_switched_to_autonegotiation(harness):
    state, writes, _ = run(harness)
    assert writes == [(1, 18, 0x60E1), (1, 0, 0x8000)]
    assert state & 7 == 6            # 100 full
    assert state & 0x08 and state & 0x10
    assert (state >> 8) & 0x1F == 1


def test_phy_address_is_kept_and_found_elsewhere(harness):
    state, writes, _ = run(harness, PHY_ADDR=3, MODE=0x6003)
    assert writes == [(3, 18, 0x60E3), (3, 0, 0x8000)]
    assert (state >> 8) & 0x1F == 3


def test_negotiating_phy_is_left_alone(harness):
    state, writes, _ = run(harness, BMCR=0x3100, MODE=0x60E1, SPECIAL=0x1058,
                           LINK_NOW=1)
    assert writes == []
    assert state & 7 == 6 and state & 0x08 and not state & 0x10


def test_no_phy_changes_nothing(harness):
    state, writes, _ = run(harness, PHY_ADDR=-1)
    assert writes == [] and state == 0x20


def test_no_link_gives_up_in_bounded_time(harness):
    state, writes, elapsed = run(harness, LINK_AFTER=-1)
    assert len(writes) == 2
    assert not state & 0x08
    assert elapsed < 3000 + 100      # PHY_LINK_WAIT_MS plus a few reads
