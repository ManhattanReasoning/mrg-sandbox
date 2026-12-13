"""CI-style check of the Etherbone platform's flash-time identity: build a
full bitstream (yosys + nextpnr, ~2 min), patch a board identity in with the
same tool the host agent uses, and check exactly one BRAM changed.

The identity ROM must stay a single 512 x 32 block RAM holding the
placeholder (identity_rom.py has one read port for this reason); a second
read port, or yosys splitting or merging the memory, would make the patch
refuse the bitstream.

Slow, so opt-in: MRG_BITSTREAM_TESTS=1, in the toolchain image.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("liteeth")
TOOLS = ("yosys", "nextpnr-ecp5", "ecppack", "ecpunpack", "ecpbram")
pytestmark = [
    pytest.mark.skipif(
        os.environ.get("MRG_BITSTREAM_TESTS") != "1", reason="MRG_BITSTREAM_TESTS=1"
    ),
    pytest.mark.skipif(
        any(shutil.which(t) is None for t in TOOLS),
        reason="ECP5 toolchain not installed",
    ),
]

from cloud_fpga_firmware import identity as ident  # noqa: E402
from cloud_fpga_firmware.compiler.identity import FLASH_TIME, detect_identity  # noqa: E402

USER_DESIGN = """
module user_design(input clk, input rst, input wb_cyc, input wb_stb, input wb_we,
                   input [8:0] wb_adr, input [31:0] wb_dat_w, input [3:0] wb_sel,
                   output reg [31:0] wb_dat_r, output reg wb_ack);
  reg [31:0] mem [0:511];
  always @(posedge clk) begin
    wb_ack <= wb_cyc && wb_stb && !wb_ack;
    if (wb_cyc && wb_stb && wb_we) mem[wb_adr] <= wb_dat_w;
    wb_dat_r <= mem[wb_adr];
  end
endmodule
"""


@pytest.fixture(scope="module")
def build(tmp_path_factory):
    from cloud_fpga_firmware.eb_soc import build_eb_soc

    d = tmp_path_factory.mktemp("eb_bit")
    v = d / "user_design.v"
    v.write_text(USER_DESIGN)
    build_eb_soc(str(v), str(d))
    return d


def _unpack(bit, cfg):
    subprocess.run(["ecpunpack", str(bit), str(cfg)], check=True, capture_output=True)
    return cfg.read_text().splitlines()


def test_build_carries_the_placeholder(build):
    assert (build / "gateware" / "cloud_fpga_soc.bit").exists()
    assert list((build / "gateware").glob("*_identity.init"))
    assert detect_identity(build) == FLASH_TIME


def test_patch_changes_exactly_one_bram(build, tmp_path):
    src = build / "gateware" / "cloud_fpga_soc.bit"
    out = tmp_path / "board3.bit"
    res = ident.patch_bitstream(src, 3, out)
    assert res.board == ident.board_network(3)
    assert res.bram_block is not None
    assert 0 < res.changed_lines <= ident.BRAM_INIT_LINES

    # Independently of patch_bitstream's own check: diff the two configs.
    before = _unpack(src, tmp_path / "a.config")
    after = _unpack(out, tmp_path / "b.config")
    assert len(before) == len(after)
    changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
    blocks = set()
    for i in changed:
        j = i
        while not before[j].startswith("."):  # the section header above it
            j -= 1
        blocks.add(before[j])
    assert len(blocks) == 1, blocks
    assert blocks.pop().startswith(".bram_init ")

    # A patched bitstream cannot be patched again.
    with pytest.raises(ident.IdentityPatchError):
        ident.patch_bitstream(out, 4, tmp_path / "again.bit")


def test_every_board_patches(build, tmp_path):
    src = build / "gateware" / "cloud_fpga_soc.bit"
    blocks = {
        ident.patch_bitstream(src, b, tmp_path / f"{b}.bit").bram_block
        for b in (0, 1, 7)
    }
    assert len(blocks) == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([str(Path(__file__)), "-q"]))
