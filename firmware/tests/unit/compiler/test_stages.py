from cloud_fpga_firmware.compiler.stages import _clk_env


class TestClkEnv:
    def test_no_overrides_returns_none(self):
        assert _clk_env(None) is None
        assert _clk_env(None, None) is None

    def test_sys_clk_only(self):
        assert _clk_env(90_000_000) == {"MRG_SYS_CLK_FREQ": "90000000"}

    def test_timing_target_only(self):
        # Timing target can be set without re-clocking the SoC.
        assert _clk_env(None, 87.3) == {"MRG_TIMING_TARGET_MHZ": "87.3"}

    def test_both_overrides(self):
        assert _clk_env(90_000_000, 87.3) == {
            "MRG_SYS_CLK_FREQ": "90000000",
            "MRG_TIMING_TARGET_MHZ": "87.3",
        }

    def test_solve_cycle_counter_is_off_unless_asked(self):
        assert _clk_env(None, None, False) is None
        assert _clk_env(None, None, True) == {"MRG_SOLVE_CYCLE_COUNTER": "1"}
        assert _clk_env(90_000_000, None, True) == {
            "MRG_SYS_CLK_FREQ": "90000000",
            "MRG_SOLVE_CYCLE_COUNTER": "1",
        }
