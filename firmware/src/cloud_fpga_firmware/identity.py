"""Flash-time board network identity: image format and bitstream patch tool.

Every SoC bitstream carries a 512 x 32-bit read-only identity memory at
IDENTITY_BASE (one DP16KD), initialised at build time with the fixed random
placeholder ``identity_placeholder.hex``. The firmware reads the board's MAC
and IP from it at boot and refuses to start the network when it does not hold
a valid identity. At flash time the lab host swaps the placeholder for the
board's identity image:

    ecpunpack in.bit in.config
    ecpbram -i in.config -o out.config -f identity_placeholder.hex -t id.hex
    ecppack --bootaddr 0 --compress out.config out.bit

``patch_bitstream`` does exactly that, refuses when the placeholder is absent
or ambiguous (ecpbram itself exits 0 and silently changes nothing when the
pattern is not found), and verifies the result. The format is documented in
firmware/HARDWARE.md ("Board identity") and mirrored by firmware/sw/identity.h.

Standard library only and importable without LiteX, so the lab host can use
it (or vendor this file plus the placeholder) without the SoC toolchain; the
patch step needs prjtrellis' ecpunpack, ecpbram and ecppack on PATH.

CLI:
    python -m cloud_fpga_firmware.identity hex <board_id> [-o identity.hex]
    python -m cloud_fpga_firmware.identity patch <in.bit> <board_id> -o out.bit

``patch`` exits 2 when it refuses to produce a bitstream.
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

WORDS = 512  # = memmap.IDENTITY_WORDS: one DP16KD in 512 x 36 mode
MAGIC = 0x4D524749  # "MRGI"
VERSION = 1
HEADER_WORDS = 7  # magic, version, board id, ip, mac hi, mac lo, check

# Highest id the formula supports: IP 192.168.1.(101 + id) must stay <= 254.
MAX_BOARD_ID = 153

# Fixed forever: generated once with
#   ecpbram -g identity_placeholder.hex -w 32 -d 512 -s 1296191305
# All 32 bit-columns are distinct, which is what lets ecpbram find the memory
# in a packed bitstream. Changing it breaks every deployed host; don't.
PLACEHOLDER_PATH = Path(__file__).with_name("identity_placeholder.hex")
PLACEHOLDER_SHA256 = (
    "e54a7cffc8d2a54a770774b89a03d968002ca0e68c7a33223a90e2660201a54d"
)

# Same packing flags LiteX's trellis flow uses (build_cloud_fpga_soc.sh).
ECPPACK_FLAGS = ("--bootaddr", "0", "--compress")

# Upper bound on each prjtrellis tool run. A full-SoC unpack/pack takes
# seconds natively; this only exists so a wedged tool fails the flash instead
# of hanging the host's flash path forever.
TOOL_TIMEOUT_S = 600

# One DP16KD's ".bram_init" block in a Trellis config is 256 text lines.
BRAM_INIT_LINES = 256

_MASK = 0xFFFFFFFF


class IdentityPatchError(RuntimeError):
    """The bitstream must not be flashed (placeholder missing, ambiguous, or
    the patched result failed verification)."""


@dataclass(frozen=True)
class BoardIdentity:
    board_id: int
    ip: tuple[int, int, int, int]
    mac: tuple[int, int, int, int, int, int]

    @property
    def ip_str(self) -> str:
        return ".".join(str(b) for b in self.ip)

    @property
    def mac_str(self) -> str:
        return ":".join(f"{b:02x}" for b in self.mac)


# ---- hex files ------------------------------------------------------------


def parse_hex(text: str) -> list[int]:
    """Words of an ecpbram/$readmemh-style hex file (one 32-bit word per line)."""
    words = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        if len(line) > 8:
            raise ValueError(f"line {n}: {line!r} is wider than 32 bits")
        words.append(int(line, 16))
    return words


def format_hex(words: list[int]) -> str:
    """Canonical hex text: one lowercase 8-digit word per line."""
    return "".join(f"{w & _MASK:08x}\n" for w in words)


def load_placeholder(path=PLACEHOLDER_PATH, verify_sha256=True) -> list[int]:
    """The placeholder words, checked against the pinned sha256."""
    data = Path(path).read_bytes()
    if verify_sha256:
        digest = hashlib.sha256(data).hexdigest()
        if digest != PLACEHOLDER_SHA256:
            raise ValueError(
                f"{path}: sha256 {digest} is not the pinned identity "
                f"placeholder {PLACEHOLDER_SHA256}"
            )
    words = parse_hex(data.decode("ascii"))
    if len(words) != WORDS:
        raise ValueError(f"{path}: expected {WORDS} words, got {len(words)}")
    return words


# ---- identity image -------------------------------------------------------


def board_network(board_id: int) -> BoardIdentity:
    """Network identity of a board: MAC 02:00:00:00:00:(01+id),
    IP 192.168.1.(101+id)."""
    if isinstance(board_id, bool) or not isinstance(board_id, int):
        raise TypeError("board id must be an int")
    if not 0 <= board_id <= MAX_BOARD_ID:
        raise ValueError(f"board id {board_id} outside 0..{MAX_BOARD_ID}")
    return BoardIdentity(
        board_id=board_id,
        ip=(192, 168, 1, 101 + board_id),
        mac=(0x02, 0x00, 0x00, 0x00, 0x00, 0x01 + board_id),
    )


def _check_word(words: list[int]) -> int:
    x = 0
    for w in words[:6]:
        x ^= w
    return ~x & _MASK


def identity_words(board_id: int, placeholder: list[int] | None = None) -> list[int]:
    """The 512-word identity image for ``board_id``.

    Words 7..511 are the bitwise NOT of the placeholder's words 7..511. That
    keeps every bit-column of the image unique (so ecpbram can locate it in a
    patched bitstream for verification) and guarantees no part of the image
    equals the placeholder. Zero padding does NOT work: ecpbram then fails
    with "Conflicting from pattern for bit slice".
    """
    if placeholder is None:
        placeholder = load_placeholder()
    if len(placeholder) != WORDS:
        raise ValueError(f"placeholder must have {WORDS} words")
    ident = board_network(board_id)
    ip, mac = ident.ip, ident.mac
    head = [
        MAGIC,
        VERSION,
        board_id,
        (ip[0] << 24) | (ip[1] << 16) | (ip[2] << 8) | ip[3],
        (mac[0] << 8) | mac[1],
        (mac[2] << 24) | (mac[3] << 16) | (mac[4] << 8) | mac[5],
    ]
    head.append(_check_word(head))
    return head + [~w & _MASK for w in placeholder[HEADER_WORDS:]]


def parse_identity(words: list[int]) -> BoardIdentity:
    """Decode an identity image the way the firmware does (identity.h).

    Raises ValueError for anything the firmware would reject, e.g. the
    unpatched placeholder.
    """
    if len(words) < HEADER_WORDS:
        raise ValueError("identity image too short")
    w = [x & _MASK for x in words[:HEADER_WORDS]]
    if w[0] != MAGIC:
        raise ValueError(f"bad magic 0x{w[0]:08x}")
    if w[1] != VERSION:
        raise ValueError(f"unsupported identity version {w[1]}")
    if w[6] != _check_word(w):
        raise ValueError("check word mismatch")
    if w[4] & 0xFFFF0000:
        raise ValueError("MAC high word has bits set above 16")
    return BoardIdentity(
        board_id=w[2],
        ip=tuple((w[3] >> s) & 0xFF for s in (24, 16, 8, 0)),
        mac=((w[4] >> 8) & 0xFF, w[4] & 0xFF)
        + tuple((w[5] >> s) & 0xFF for s in (24, 16, 8, 0)),
    )


def write_identity_hex(board_id: int, out_path, placeholder_path=PLACEHOLDER_PATH):
    words = identity_words(board_id, load_placeholder(placeholder_path))
    Path(out_path).write_text(format_hex(words))
    return words


# ---- bitstream patch ------------------------------------------------------


@dataclass(frozen=True)
class PatchResult:
    board: BoardIdentity
    changed_lines: int  # config text lines rewritten (<= BRAM_INIT_LINES)
    bram_block: int  # index of the patched ".bram_init" block


def _tool(name: str, tool_dir) -> str:
    path = shutil.which(name, path=str(tool_dir) if tool_dir else None)
    if path is None:
        raise FileNotFoundError(
            f"{name} not found{f' in {tool_dir}' if tool_dir else ' on PATH'} "
            "(install prjtrellis / oss-cad-suite)"
        )
    return path


def _run(cmd: list[str], timeout: float = TOOL_TIMEOUT_S) -> None:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise IdentityPatchError(
            f"{Path(cmd[0]).name} timed out after {timeout:g} s"
        ) from e
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip().splitlines()[-5:]
        raise IdentityPatchError(
            f"{Path(cmd[0]).name} failed (rc={proc.returncode}): " + " | ".join(tail)
        )


def _changed(a: list[str], b: list[str]) -> list[int]:
    # ecpbram rewrites .bram_init lines in place, so the line count is fixed.
    if len(a) != len(b):
        raise IdentityPatchError("ecpbram changed the config's line count")
    return [i for i, (x, y) in enumerate(zip(a, b)) if x != y]


def _bram_blocks(lines: list[str], idx: list[int]) -> set[int]:
    """Indices of the .bram_init blocks containing the given line numbers."""
    blocks, current, want, j = set(), None, sorted(idx), 0
    for i, line in enumerate(lines):
        if j == len(want):
            break
        if line.startswith(".bram_init "):
            current = int(line.split()[1])
        elif line.startswith("."):
            current = None
        if i == want[j]:
            blocks.add(current)  # None = outside any BRAM block
            j += 1
    return blocks


def patch_bitstream(
    in_bit,
    board_id: int,
    out_bit,
    *,
    placeholder_path=PLACEHOLDER_PATH,
    tool_dir=None,
) -> PatchResult:
    """Write ``out_bit``: ``in_bit`` with the identity placeholder replaced by
    ``board_id``'s identity image.

    Raises IdentityPatchError (do not flash) when the placeholder is absent
    (e.g. an already-patched bitstream, or one built without the identity
    memory), when it matches more than one BRAM, or when the repacked
    bitstream fails verification. Always patch the pristine upload: a patched
    bitstream no longer contains the placeholder. ``out_bit`` must therefore
    differ from ``in_bit``; it is written atomically (temp file + rename), so
    a crash never leaves a truncated bitstream behind.
    """
    if Path(out_bit).resolve() == Path(in_bit).resolve():
        raise ValueError(
            "out_bit must differ from in_bit: keep the pristine placeholder "
            "bitstream, a patched one cannot be patched again"
        )
    ecpunpack = _tool("ecpunpack", tool_dir)
    ecpbram = _tool("ecpbram", tool_dir)
    ecppack = _tool("ecppack", tool_dir)
    placeholder = load_placeholder(placeholder_path)
    ident_words = identity_words(board_id, placeholder)

    with tempfile.TemporaryDirectory(prefix="mrg-identity-") as tmp:
        t = Path(tmp)
        ph_hex, id_hex = t / "placeholder.hex", t / "identity.hex"
        ph_hex.write_text(format_hex(placeholder))
        id_hex.write_text(format_hex(ident_words))
        in_cfg, out_cfg = t / "in.config", t / "out.config"

        # Always unpack the bitstream itself: a LiteX-written .config next to
        # it is not byte-identical to what ecpunpack produces.
        _run([ecpunpack, str(in_bit), str(in_cfg)])
        _run([ecpbram, "-i", str(in_cfg), "-o", str(out_cfg),
              "-f", str(ph_hex), "-t", str(id_hex)])

        # ecpbram's exit code says nothing about whether it matched; compare.
        before = in_cfg.read_text().splitlines()
        after = out_cfg.read_text().splitlines()
        changed = _changed(before, after)
        if not changed:
            raise IdentityPatchError(
                "identity placeholder not found in bitstream (already patched, "
                "or built without the identity memory)"
            )
        blocks = _bram_blocks(before, changed)
        if len(blocks) != 1 or None in blocks or len(changed) > BRAM_INIT_LINES:
            raise IdentityPatchError(
                f"placeholder matched outside exactly one BRAM "
                f"({len(changed)} lines, blocks {sorted(blocks, key=str)})"
            )

        packed = t / "out.bit"
        _run([ecppack, *ECPPACK_FLAGS, str(out_cfg), str(packed)])

        # Verify: the repacked bitstream unpacks to the patched config, and
        # swapping the identity back yields the original config exactly.
        re_cfg, back_cfg = t / "re.config", t / "back.config"
        _run([ecpunpack, str(packed), str(re_cfg)])
        if re_cfg.read_text().splitlines() != after:
            raise IdentityPatchError("verify: repacked bitstream does not round-trip")
        _run([ecpbram, "-i", str(re_cfg), "-o", str(back_cfg),
              "-f", str(id_hex), "-t", str(ph_hex)])
        if back_cfg.read_text().splitlines() != before:
            raise IdentityPatchError("verify: identity not found in patched bitstream")

        out_path = Path(out_bit)
        partial = out_path.with_name(f".{out_path.name}.partial")
        shutil.copyfile(packed, partial)
        os.replace(partial, out_path)

    return PatchResult(
        board=board_network(board_id),
        changed_lines=len(changed),
        bram_block=blocks.pop(),
    )


# ---- CLI ------------------------------------------------------------------


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m cloud_fpga_firmware.identity",
        description="Board identity image and flash-time bitstream patch.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_hex = sub.add_parser("hex", help="write the identity image for a board")
    p_hex.add_argument("board_id", type=int)
    p_hex.add_argument("-o", "--out", help="output file (default: stdout)")
    p_hex.add_argument("--placeholder", default=PLACEHOLDER_PATH)

    p_patch = sub.add_parser("patch", help="patch a bitstream with a board identity")
    p_patch.add_argument("in_bit")
    p_patch.add_argument("board_id", type=int)
    p_patch.add_argument("-o", "--out", required=True, help="patched .bit")
    p_patch.add_argument("--placeholder", default=PLACEHOLDER_PATH)
    p_patch.add_argument("--tool-dir", default=None,
                         help="directory holding ecpunpack/ecpbram/ecppack")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "hex":
            words = identity_words(args.board_id, load_placeholder(args.placeholder))
            if args.out:
                Path(args.out).write_text(format_hex(words))
            else:
                sys.stdout.write(format_hex(words))
            return 0
        res = patch_bitstream(args.in_bit, args.board_id, args.out,
                              placeholder_path=args.placeholder,
                              tool_dir=args.tool_dir)
        print(f"patched board {res.board.board_id} "
              f"(ip {res.board.ip_str}, mac {res.board.mac_str}): "
              f"{res.changed_lines} config lines in BRAM {res.bram_block} "
              f"-> {args.out}")
        return 0
    except IdentityPatchError as e:
        print(f"REFUSE: {e}", file=sys.stderr)
        return 2
    except (ValueError, TypeError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
