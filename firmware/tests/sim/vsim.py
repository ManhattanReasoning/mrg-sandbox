"""Verilator model of the Etherbone platform core, driven from Python.

Migen's own simulator runs the LiteEth stack at a few dozen cycles per
second, too slow for whole-frame traffic. Here the same DUT as
``eb_sim.EbDUT`` (the platform's ``EtherboneCore`` with a stand-in PHY,
WishboneCDC and the user-design model) is converted to Verilog, verilated,
and stepped by ``eb_harness.cpp`` (RMII-paced wire, three clocks), while the
``eb_sim.Host`` model plays the lab host in Python through ctypes.

    model = build_model(tmp_dir)            # once per DUT configuration
    sim = VSim(model, user_ps=20000)
    host = Host(window=8)
    host.add(read_req(...))
    run(sim, host)

Needs LiteX/LiteEth, verilator and g++ (the toolchain image has all three).
"""

import ctypes
import hashlib
import os
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _top(**dut_kwargs):
    from eb_sim import EbDUT
    from litex.gen import LiteXModule
    from migen import ClockDomain, Signal

    class SimTop(LiteXModule):
        def __init__(self):
            cds = [
                ClockDomain(n) for n in ("sys", "etherbone", "eth_rx", "eth_tx", "user")
            ]
            self.clock_domains += cds
            self.dut = dut = EbDUT(**dut_kwargs)
            rx, tx = dut.phy.rx, dut.phy.sink
            self.rx_valid = Signal()
            self.rx_data = Signal(8)
            self.rx_last = Signal()
            self.tx_valid = Signal()
            self.tx_data = Signal(8)
            self.tx_last = Signal()
            self.tx_ready = Signal()
            self.hang = Signal()
            self.comb += [
                rx.valid.eq(self.rx_valid),
                rx.data.eq(self.rx_data),
                rx.last.eq(self.rx_last),
                rx.last_be.eq(self.rx_last),
                self.tx_valid.eq(tx.valid),
                self.tx_data.eq(tx.data),
                self.tx_last.eq(tx.last),
                tx.ready.eq(self.tx_ready),
                dut.user.hang.eq(self.hang),
            ]
            self.ios = {
                self.rx_valid,
                self.rx_data,
                self.rx_last,
                self.tx_valid,
                self.tx_data,
                self.tx_last,
                self.tx_ready,
                self.hang,
            }
            for cd in cds:
                self.ios |= {cd.clk, cd.rst}

    return SimTop()


def build_model(build_root, trace=False, jobs=8, **dut_kwargs):
    """Convert, verilate and link the model; returns its directory.

    Cached under build_root by a hash of the Verilog, so an unchanged DUT is
    not rebuilt.
    """
    from litex.gen.fhdl.verilog import convert

    top = _top(**dut_kwargs)
    out = convert(top, ios=top.ios, name="top")
    src = str(out.main_source)
    key = hashlib.sha256(
        (src + str(trace)).encode() + (HERE / "eb_harness.cpp").read_bytes()
    ).hexdigest()[:16]
    d = Path(build_root) / f"eb_{key}"
    lib = d / "libebsim.so"
    if lib.exists():
        return d
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    cwd = os.getcwd()
    os.chdir(d)
    try:
        out.write("top.v")  # also writes the memory .init files here
    finally:
        os.chdir(cwd)
    flags = ["-O2", "-fPIC"]
    vflags = [
        "--cc",
        "top.v",
        "--top-module",
        "top",
        "-Wno-fatal",
        "-Wno-lint",
        "-Wno-style",
        "--x-initial",
        "0",
        "--x-assign",
        "0",
        "-O3",
        "-CFLAGS",
        " ".join(flags),
        "--Mdir",
        "obj",
    ]
    if trace:
        vflags += ["--trace"]
    subprocess.run(
        ["verilator", *vflags, str(HERE / "eb_harness.cpp")],
        cwd=d,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            "make",
            "-s",
            "-j",
            str(jobs),
            "-C",
            "obj",
            "-f",
            "Vtop.mk",
            "OPT_FAST=-O2",
            "OPT_SLOW=-O1",
            "OPT_GLOBAL=-O2",
        ],
        cwd=d,
        check=True,
        capture_output=True,
        text=True,
    )
    objs = sorted(str(p) for p in (d / "obj").glob("*.o"))
    res = subprocess.run(
        ["g++", "-shared", "-o", str(lib), *objs, "-lpthread", "-latomic"],
        cwd=d,
        capture_output=True,
        text=True,
    )
    if res.returncode:
        raise RuntimeError(f"link failed: {res.stderr[-2000:]}")
    return d


class VSim:
    def __init__(
        self,
        model_dir,
        sys_ps=20000,
        eth_ps=20000,
        eth_phase_ps=7000,
        user_ps=20000,
        user_phase_ps=3000,
        trace=None,
    ):
        self.dir = Path(model_dir)
        lib = ctypes.CDLL(str(self.dir / "libebsim.so"))
        lib.eb_new.restype = ctypes.c_void_p
        lib.eb_new.argtypes = [ctypes.c_uint64] * 5 + [ctypes.c_char_p]
        for name in (
            "eb_free",
            "eb_rx_pending",
            "eb_run",
            "eb_pop_tx",
            "eb_cycles",
            "eb_set_hang",
            "eb_push",
            "eb_stall_tx",
            "eb_tx_gaps",
            "eb_tx_broken",
        ):
            getattr(lib, name).argtypes = [ctypes.c_void_p]
        lib.eb_push.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.eb_run.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.eb_pop_tx.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.eb_cycles.restype = ctypes.c_uint64
        lib.eb_set_hang.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.eb_stall_tx.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        lib.eb_tx_gaps.restype = ctypes.c_uint64
        lib.eb_tx_broken.restype = ctypes.c_uint64
        self.lib = lib
        cwd = os.getcwd()
        os.chdir(self.dir)  # $readmemh paths are relative
        try:
            self.h = lib.eb_new(
                sys_ps,
                eth_ps,
                eth_phase_ps,
                user_ps,
                user_phase_ps,
                (trace or "").encode(),
            )
        finally:
            os.chdir(cwd)
        self._buf = ctypes.create_string_buffer(4096)

    def close(self):
        if self.h:
            self.lib.eb_free(self.h)
            self.h = None

    def push(self, frame):
        self.lib.eb_push(self.h, frame, len(frame))

    def rx_pending(self):
        return self.lib.eb_rx_pending(self.h)

    def run_cycles(self, n):
        return self.lib.eb_run(self.h, n)

    def pop_tx(self):
        n = self.lib.eb_pop_tx(self.h, self._buf, 4096)
        return None if n < 0 else self._buf.raw[:n]

    @property
    def cycle(self):
        return self.lib.eb_cycles(self.h)

    def set_hang(self, v):
        self.lib.eb_set_hang(self.h, int(v))

    def stall_tx(self, until_cycle):
        self.lib.eb_stall_tx(self.h, until_cycle)

    @property
    def tx_gaps(self):
        """Byte slots with tx_valid low inside a frame (a real RMII PHY drops
        TX_EN there, so the frame is cut short on the wire)."""
        return self.lib.eb_tx_gaps(self.h)

    @property
    def tx_broken(self):
        """Frames cut short by a gap: counted, never delivered to the host."""
        return self.lib.eb_tx_broken(self.h)


def run(sim, host, max_cycles=2_000_000, chunk=16, until=None, on_cycle=None):
    """Exchange frames until the host is done (or ``until(host)``), or
    ``max_cycles`` eth cycles. ``on_cycle(sim, host)`` runs every chunk."""
    while sim.cycle < max_cycles:
        host.cycle = sim.cycle
        if sim.rx_pending() == 0:
            frame = host.next_frame()
            if frame is not None:
                sim.push(frame)
                host.sent_frames += 1
        sim.run_cycles(chunk)
        host.cycle = sim.cycle
        while (f := sim.pop_tx()) is not None:
            host.on_frame(f)
        if on_cycle is not None:
            on_cycle(sim, host)
        if until is not None:
            if until(host):
                break
        elif host.all_done() and sim.rx_pending() == 0:
            break
    return host
