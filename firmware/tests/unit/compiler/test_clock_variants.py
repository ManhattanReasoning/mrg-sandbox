import subprocess

import pytest

from cloud_fpga_firmware.compiler.clock_variants import (
    ClockVariantError,
    design_clock_hz,
    emit_clock_variants,
    patch_user_divider,
    pll_dividers,
    pll_user_clock_hz,
    pll_vco_hz,
    variant_rates,
)

# The PLL tile as nextpnr emits it for a 50 MHz user clock: VCO 600 MHz,
# CLKOP /12 (control plane), CLKOS /12 (user design). Fields store div - 1.
_PLL = """\
.tile_group MIB_R4C0:PLL0_UL MIB_R5C0:PLL1_UL
word: CLKI_DIV 0000000
word: CLKFB_DIV 0110001
word: CLKOP_DIV 0001011
word: CLKOP_CPHASE 0001011
word: CLKOP_FPHASE 000
word: CLKOS_DIV 0001011
word: CLKOS_CPHASE 0001011
word: CLKOS_FPHASE 000
word: CLKOS2_DIV 0000000
enum: MODE EHXPLLL
"""
_CONFIG = f".device LFE5UM5G-85F\n\n.tile R2C2:PLC2\narc: A0 B0\n\n{_PLL}"
_SCRIPT = (
    "set -e\n"
    'nextpnr-ecp5 --json "cloud_fpga_soc.json" --textcfg "cloud_fpga_soc.config"\n'
    "ecppack  --bootaddr 0    --compress  cloud_fpga_soc.config "
    "--svf cloud_fpga_soc.svf --bit cloud_fpga_soc.bit \n"
)


@pytest.fixture
def gateware(tmp_path):
    gw = tmp_path / "gateware"
    gw.mkdir()
    (gw / "cloud_fpga_soc.config").write_text(_CONFIG)
    (gw / "build_cloud_fpga_soc.sh").write_text(_SCRIPT)
    return gw


class _FakeEcppack:
    """Records each ecppack argv and 'packs' the config it was given."""

    def __init__(self, returncode: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.returncode = returncode

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        config = next(a for a in argv if a.endswith(".config"))
        out = argv[argv.index("--bit") + 1]
        if self.returncode == 0:
            with open(config) as src, open(out, "w") as dst:
                dst.write(src.read())
        return subprocess.CompletedProcess(argv, self.returncode, "", "boom")


class TestPllWords:
    def test_reads_control_and_user_dividers(self):
        assert pll_dividers(_CONFIG) == (12, 12)

    def test_patch_rewrites_divider_and_phase_only(self):
        patched = patch_user_divider(_CONFIG, 6)
        assert "word: CLKOS_DIV 0000101" in patched
        assert "word: CLKOS_CPHASE 0000101" in patched
        assert pll_dividers(patched) == (12, 6)
        changed = [
            (a, b)
            for a, b in zip(_CONFIG.splitlines(), patched.splitlines(), strict=True)
            if a != b
        ]
        assert len(changed) == 2

    def test_patch_leaves_the_control_plane_alone(self):
        patched = patch_user_divider(_CONFIG, 5)
        assert "word: CLKOP_DIV 0001011" in patched
        assert "word: CLKOP_CPHASE 0001011" in patched

    @pytest.mark.parametrize("divider", [0, 129])
    def test_patch_rejects_unencodable_dividers(self, divider):
        with pytest.raises(ClockVariantError):
            patch_user_divider(_CONFIG, divider)

    def test_a_second_pll_is_refused_rather_than_guessed_at(self):
        with pytest.raises(ClockVariantError, match="exactly one CLKOP_DIV"):
            pll_dividers(_CONFIG + _PLL)

    def test_a_config_without_a_pll_is_refused(self):
        with pytest.raises(ClockVariantError):
            pll_dividers(".device LFE5UM5G-85F\n")


class TestVariantRates:
    def test_rates_are_vco_over_integer_dividers_within_bounds(self):
        rates = variant_rates(600_000_000, 50_000_000, 150_000_000)
        assert rates == [
            (4, 150_000_000),
            (5, 120_000_000),
            (6, 100_000_000),
            (7, 85_714_286),
            (8, 75_000_000),
            (9, 66_666_667),
            (10, 60_000_000),
            (11, 54_545_455),
            (12, 50_000_000),
        ]


class TestEmitClockVariants:
    def test_one_bitstream_per_rate_slowest_first(self, gateware, tmp_path):
        run = _FakeEcppack()
        variants = emit_clock_variants(
            gateware,
            tmp_path / "out",
            built_hz=50_000_000,
            min_hz=50_000_000,
            max_hz=100_000_000,
            run=run,
        )
        assert [v.hz for v in variants] == [
            50_000_000,
            54_545_455,
            60_000_000,
            66_666_667,
            75_000_000,
            85_714_286,
            100_000_000,
        ]
        for v in variants:
            assert v.bitstream_path.exists()
            assert pll_dividers(v.bitstream_path.read_text()) == (12, v.divider)

    def test_reuses_litex_ecppack_flags_but_drops_the_svf(self, gateware, tmp_path):
        run = _FakeEcppack()
        emit_clock_variants(
            gateware,
            tmp_path / "out",
            built_hz=50_000_000,
            min_hz=100_000_000,
            max_hz=100_000_000,
            run=run,
        )
        (argv,) = run.calls
        assert argv[:4] == ["ecppack", "--bootaddr", "0", "--compress"]
        assert "--svf" not in argv
        assert argv[-2:] == ["--bit", str(tmp_path / "out" / "100000000.bit")]
        assert argv[4] == str(tmp_path / "out" / "variant.config")

    def test_does_not_modify_the_builds_own_config(self, gateware, tmp_path):
        emit_clock_variants(
            gateware, tmp_path / "out", built_hz=50_000_000, run=_FakeEcppack()
        )
        assert (gateware / "cloud_fpga_soc.config").read_text() == _CONFIG

    def test_a_pll_that_disagrees_with_the_build_is_not_patched(
        self, gateware, tmp_path
    ):
        run = _FakeEcppack()
        with pytest.raises(ClockVariantError, match="not patching"):
            emit_clock_variants(
                gateware, tmp_path / "out", built_hz=90_000_000, run=run
            )
        assert run.calls == []

    def test_an_ecppack_failure_is_reported(self, gateware, tmp_path):
        with pytest.raises(ClockVariantError, match="ecppack failed"):
            emit_clock_variants(
                gateware,
                tmp_path / "out",
                built_hz=50_000_000,
                run=_FakeEcppack(returncode=1),
            )

    def test_a_missing_config_is_reported(self, tmp_path):
        with pytest.raises(ClockVariantError, match="cannot read"):
            emit_clock_variants(tmp_path, tmp_path / "out", built_hz=50_000_000)


# A real PLL tile (nextpnr .config of a production SoC build): LiteX found
# VCO = 12 MHz / 1 * 54 * 1 (feedback through CLKOS2, /1) = 648 MHz, so the
# "50 MHz" control plane is 648 / 13 = 49.846 MHz and the user clock 648 / 11.
_REAL_PLL = """\
.tile_group MIB_R4C0:PLL0_UL MIB_R5C0:PLL1_UL
word: CLKI_DIV 0000000
word: CLKFB_DIV 0110101
word: CLKOP_DIV 0001100
word: CLKOP_CPHASE 0001100
word: CLKOP_FPHASE 000
word: CLKOS_DIV 0001010
word: CLKOS_CPHASE 0001010
word: CLKOS_FPHASE 000
word: CLKOS2_DIV 0000000
word: CLKOS2_CPHASE 0000000
word: CLKOS3_DIV 0000111
enum: MODE EHXPLLL
enum: FEEDBK_PATH INT_OS2
"""
_REAL_CONFIG = f".device LFE5UM5G-85F\n\n{_REAL_PLL}"


class TestAchievedClock:
    def test_vco_comes_from_the_reference_and_the_feedback_loop(self):
        assert pll_vco_hz(_REAL_CONFIG) == 648_000_000

    def test_user_clock_is_what_the_pll_produces_not_what_was_asked(self):
        assert pll_user_clock_hz(_REAL_CONFIG) == pytest.approx(648e6 / 11)

    def test_other_feedback_outputs_use_their_own_divider(self):
        cfg = _REAL_CONFIG.replace("FEEDBK_PATH INT_OS2", "FEEDBK_PATH INT_OS3")
        assert pll_vco_hz(cfg) == 648_000_000 * 8  # CLKOS3_DIV is /8

    def test_unknown_feedback_falls_back_to_the_control_clock(self):
        # The fixture above has no FEEDBK_PATH: 50 MHz * CLKOP_DIV 12.
        assert pll_vco_hz(_CONFIG) == 600_000_000
        assert pll_user_clock_hz(_CONFIG) == 50_000_000

    def test_design_clock_of_a_gateware_dir(self, tmp_path):
        assert design_clock_hz(tmp_path) is None
        (tmp_path / "cloud_fpga_soc.config").write_text(_REAL_CONFIG)
        assert design_clock_hz(tmp_path) == pytest.approx(648e6 / 11)

    def test_variants_are_named_by_their_achieved_clock(self, tmp_path):
        gw = tmp_path / "gateware"
        gw.mkdir()
        (gw / "cloud_fpga_soc.config").write_text(_REAL_CONFIG)
        (gw / "build_cloud_fpga_soc.sh").write_text(_SCRIPT)
        variants = emit_clock_variants(
            gw,
            tmp_path / "out",
            built_hz=59_000_000,  # what was asked; the PLL made 58.909 MHz
            min_hz=50_000_000,
            max_hz=60_000_000,
            run=_FakeEcppack(),
        )
        assert [v.hz for v in variants] == [
            round(648e6 / 12),  # 54 MHz
            round(648e6 / 11),  # 58.909 MHz, the build's own clock
        ]
