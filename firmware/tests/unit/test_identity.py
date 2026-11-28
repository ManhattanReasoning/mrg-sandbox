"""Unit tests for the board identity image (cloud_fpga_firmware.identity).

Pure Python, no toolchain: the placeholder is the pinned file, the identity
image has the documented layout, and both have the property ecpbram relies
on (every bit-column unique). The firmware's C decoder (sw/identity.h) is
mirrored by parse_identity, so the round-trip here guards the format.
"""

import hashlib
import sys

import pytest

from cloud_fpga_firmware import identity as ident
from cloud_fpga_firmware.memmap import (
    IDENTITY_BASE,
    IDENTITY_SIZE,
    IDENTITY_WORDS,
    REGIONS,
)

PLACEHOLDER = ident.load_placeholder()


def _columns(words, lo=0, hi=None):
    """Bit-column patterns over words[lo:hi], one int per bit position."""
    rows = words[lo:hi]
    return [
        sum(((w >> bit) & 1) << i for i, w in enumerate(rows)) for bit in range(32)
    ]


def test_identity_region():
    assert REGIONS["identity"] == (0xA0000000, 0x800)
    assert IDENTITY_BASE == 0xA0000000
    assert IDENTITY_WORDS == IDENTITY_SIZE // 4 == ident.WORDS == 512


def test_placeholder_is_pinned():
    data = ident.PLACEHOLDER_PATH.read_bytes()
    assert hashlib.sha256(data).hexdigest() == ident.PLACEHOLDER_SHA256
    lines = data.decode().splitlines()
    assert len(lines) == 512
    assert all(len(x) == 8 and x == x.lower() for x in lines)
    assert PLACEHOLDER[0] == 0x75064692


def test_placeholder_columns_unique():
    cols = _columns(PLACEHOLDER)
    assert len(set(cols)) == 32
    assert all(234 <= bin(c).count("1") <= 287 for c in cols)


def test_placeholder_sha_mismatch_rejected(tmp_path):
    bad = tmp_path / "ph.hex"
    bad.write_text(ident.format_hex([0] + PLACEHOLDER[1:]))
    with pytest.raises(ValueError, match="sha256"):
        ident.load_placeholder(bad)
    assert len(ident.load_placeholder(bad, verify_sha256=False)) == 512


def test_placeholder_wrong_length_rejected(tmp_path):
    short = tmp_path / "ph.hex"
    short.write_text(ident.format_hex(PLACEHOLDER[:511]))
    with pytest.raises(ValueError, match="512"):
        ident.load_placeholder(short, verify_sha256=False)


def test_identity_words_id0_example():
    words = ident.identity_words(0, PLACEHOLDER)
    assert words[:7] == [
        0x4D524749, 0x00000001, 0x00000000, 0xC0A80165,
        0x00000200, 0x00000001, 0x7205BBD3,
    ]


@pytest.mark.parametrize("board_id", [0, 1, 9, 64, 153])
def test_identity_layout(board_id):
    words = ident.identity_words(board_id, PLACEHOLDER)
    assert len(words) == 512
    assert all(0 <= w <= 0xFFFFFFFF for w in words)
    assert words[0] == ident.MAGIC and words[1] == 1 and words[2] == board_id
    assert words[3] == 0xC0A80100 | (101 + board_id)
    assert words[4] == 0x00000200
    assert words[5] == 0x01 + board_id
    x = 0
    for w in words[:6]:
        x ^= w
    assert words[6] == ~x & 0xFFFFFFFF
    assert words[7:] == [~w & 0xFFFFFFFF for w in PLACEHOLDER[7:]]


@pytest.mark.parametrize("board_id", range(ident.MAX_BOARD_ID + 1))
def test_identity_columns_unique(board_id):
    # ecpbram matches 512-deep bit slices (one per bit column of a 512-word
    # image) independently in every BRAM. Every valid id's image must have 32
    # distinct slices (else "Conflicting from pattern" when verifying or
    # reverting a patch), and none of them may equal a placeholder slice
    # (else re-patching an already patched bitstream would partly match and
    # slip past the "placeholder not found" refusal).
    words = ident.identity_words(board_id, PLACEHOLDER)
    cols = _columns(words)
    assert len(set(cols)) == 32
    assert not set(cols) & set(_columns(PLACEHOLDER))


@pytest.mark.parametrize("board_id", [0, 7, 64, 153])
def test_parse_round_trip(board_id):
    got = ident.parse_identity(ident.identity_words(board_id, PLACEHOLDER))
    assert got == ident.board_network(board_id)
    assert got.ip_str == f"192.168.1.{101 + board_id}"
    assert got.mac_str == f"02:00:00:00:00:{1 + board_id:02x}"


def test_placeholder_is_not_an_identity():
    # An unpatched bitstream's ROM must fail the firmware's checks.
    with pytest.raises(ValueError):
        ident.parse_identity(PLACEHOLDER)


@pytest.mark.parametrize(
    "index, flip, match",
    [(0, 1, "magic"), (1, 2, "version"), (3, 1, "check"), (6, 1, "check")],
)
def test_parse_rejects_corruption(index, flip, match):
    words = ident.identity_words(3, PLACEHOLDER)
    words[index] ^= flip
    with pytest.raises(ValueError, match=match):
        ident.parse_identity(words)


def test_parse_rejects_mac_high_bits():
    words = ident.identity_words(3, PLACEHOLDER)
    words[4] |= 0x00010000
    words[6] ^= 0x00010000  # keep the check word consistent
    with pytest.raises(ValueError, match="MAC"):
        ident.parse_identity(words)


@pytest.mark.parametrize("board_id", [-1, 154, 255])
def test_board_id_range(board_id):
    with pytest.raises(ValueError):
        ident.identity_words(board_id, PLACEHOLDER)


@pytest.mark.parametrize("board_id", [True, 1.0, "1"])
def test_board_id_type(board_id):
    with pytest.raises(TypeError):
        ident.board_network(board_id)


def test_hex_round_trip():
    words = ident.identity_words(5, PLACEHOLDER)
    text = ident.format_hex(words)
    assert text.count("\n") == 512 and text.endswith("\n")
    assert ident.parse_hex(text) == words


def test_parse_hex_rejects_wide_words():
    with pytest.raises(ValueError):
        ident.parse_hex("123456789\n")


def test_cli_hex(tmp_path, capsys):
    out = tmp_path / "identity_2.hex"
    assert ident.main(["hex", "2", "-o", str(out)]) == 0
    assert ident.parse_hex(out.read_text()) == ident.identity_words(2, PLACEHOLDER)
    assert ident.main(["hex", "2"]) == 0
    assert capsys.readouterr().out == out.read_text()
    assert ident.main(["hex", "200"]) == 1


def test_changed_lines_and_blocks():
    lines = [".tile X", "arc: a b", ".bram_init 3", "000", "001", "",
             ".bram_init 4", "002", ".tile Y", "arc: c d"]
    patched = list(lines)
    patched[3], patched[4] = "fff", "ffe"
    idx = ident._changed(lines, patched)
    assert idx == [3, 4]
    assert ident._bram_blocks(lines, idx) == {3}
    patched[7] = "abc"
    assert ident._bram_blocks(lines, ident._changed(lines, patched)) == {3, 4}
    patched[9] = "arc: c e"
    assert None in ident._bram_blocks(lines, ident._changed(lines, patched))
    with pytest.raises(ident.IdentityPatchError):
        ident._changed(lines, lines[:-1])


def test_tool_timeout_is_a_refusal():
    # A wedged prjtrellis tool must fail the flash, not hang the host.
    with pytest.raises(ident.IdentityPatchError, match="timed out"):
        ident._run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.2)


def test_patch_refuses_in_place_before_running_tools(tmp_path):
    bit = tmp_path / "in.bit"
    bit.write_bytes(b"pristine")
    with pytest.raises(ValueError, match="differ"):
        ident.patch_bitstream(bit, 0, bit, tool_dir=tmp_path)
    assert bit.read_bytes() == b"pristine"
