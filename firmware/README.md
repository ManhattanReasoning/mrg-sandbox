# firmware

LiteX SoC definition and bare-metal firmware for each ECP5-5G FPGA node. This is synthesized and flashed to hardware — it is not deployed as a service.

## Structure

- `src/cloud_fpga_firmware/` — Python LiteX SoC definition (VexRiscv CPU, LiteEth MAC, Wishbone bus, PLL)
- `sw/` — bare-metal C firmware compiled for the VexRiscv RISC-V CPU; handles ethernet initialization and Wishbone packet routing
- `src/cloud_fpga_firmware/compiler/` — the design → bitstream pipeline (see below)
- `src/cloud_fpga_firmware/identity.py` — board network identity: the identity ROM image format and the flash-time bitstream patch tool (see HARDWARE.md, "Board identity")
- `constraints/` — ECP5 pin constraint file (.lpf) mapping signal names to physical board pins (*Note:  Claude said this is used but not sure where we did already. Remove if you end up not needing it.*)
- `tests/unit/` — Python tests asserting SoC parameters and Wishbone address map correctness
- `tests/sim/` — Amaranth simulation testbenches for the Wishbone interface contract

## Building a design into a bitstream

`cloud_fpga_firmware.compiler` is the full pipeline: export the user design,
generate the SoC headers, compile the Wishbone-bridge firmware, then
synthesize, place, route and pack the SoC (plus re-clocked copies of the
bitstream at every user clock the PLL can reach without a rebuild). It is the
same code the managed cloud builds run, and what `mrg run --local` runs inside
the `mrg-sandbox` image, so a local build and a cloud build of one design go
through identical steps.

```sh
# inside ghcr.io/manhattanreasoning/mrg-sandbox
python -m cloud_fpga_firmware.compiler --design design.py --build-dir build \
  --timeline build/timeline.jsonl --result build/result.json --built-hz 50000000
```

or from Python: `from cloud_fpga_firmware.compiler import run_pipeline`. The
package is stdlib-only (the toolchain is reached through subprocesses), and
`cloud_fpga_firmware.compiler.project` validates multi-file source bundles with
no toolchain at all.

The pipeline caps each stage's memory and time; it does not sandbox the
design. An Amaranth design is a Python program and runs with the privileges
of the process that builds it, so run untrusted designs as an unprivileged
user with nothing secret in reach (the cloud service does).

## Exporting multiple Verilog files

The exporter accepts supporting module files and include directories:

```sh
python -m cloud_fpga_firmware.export --design project/design.v \
  --source project/rtl/child.v --include-dir project/include --out build/gateware
```

Repeat `--source` for each additional `.v` compilation unit and `--include-dir`
for header search paths. Include-directory paths must use letters, digits,
underscores, hyphens, dots, and slashes (Yosys does not unquote `-I` paths).
All supplied modules participate in Wishbone top-module detection; `--top`
selects one when more than one matches. Headers should be included by the
Verilog source, not passed as separate modules. Existing single-file calls
keep working. Python helper imports already resolve beside the design file;
the cloud source-bundle feature supplies those files to the exporter.
