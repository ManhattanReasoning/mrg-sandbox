"""``detect_identity``: which network-identity scheme a finished build uses."""

import pytest

from cloud_fpga_firmware.compiler import stages
from cloud_fpga_firmware.compiler.errors import GatewareBuildError
from cloud_fpga_firmware.compiler.identity import (
    BUILD_TIME,
    FLASH_TIME,
    PLACEHOLDER_PATH,
    detect_identity,
    placeholder_words,
)


def test_the_placeholder_is_the_one_the_soc_build_uses():
    assert PLACEHOLDER_PATH.name == "identity_placeholder.hex"
    assert len(placeholder_words()) == 512


def test_detects_a_build_without_the_identity_rom(tmp_path):
    (tmp_path / "gateware").mkdir()
    assert detect_identity(tmp_path) == BUILD_TIME


def test_detects_the_placeholder_identity_rom(tmp_path):
    (tmp_path / "gateware").mkdir()
    (tmp_path / "gateware" / "cloud_fpga_soc_identity.init").write_bytes(
        PLACEHOLDER_PATH.read_bytes()
    )
    assert detect_identity(tmp_path) == FLASH_TIME


def test_a_foreign_identity_rom_fails_the_build(tmp_path):
    (tmp_path / "gateware").mkdir()
    (tmp_path / "gateware" / "cloud_fpga_soc_identity.init").write_text(
        "00000000\n" * 512
    )
    with pytest.raises(GatewareBuildError):
        detect_identity(tmp_path)


def test_compile_firmware_passes_fpga_id_only_when_given(monkeypatch, tmp_path):
    sw = tmp_path / "sw"
    sw.mkdir()
    monkeypatch.setattr(stages, "_FIRMWARE_SW_DIR", sw)
    calls = []

    def fake_run(stage, argv, **kwargs):
        calls.append(argv)
        return type("R", (), {"success": True, "output": ""})()

    monkeypatch.setattr(stages, "_run", fake_run)
    stages.compile_firmware(tmp_path / "a")
    stages.compile_firmware(tmp_path / "b", 4)
    assert not any(arg.startswith("FPGA_ID=") for arg in calls[0])
    assert "FPGA_ID=4" in calls[1]
