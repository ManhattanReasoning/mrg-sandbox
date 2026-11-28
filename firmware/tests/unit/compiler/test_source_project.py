import io
import json
import stat
import zipfile

import pytest

from cloud_fpga_firmware.compiler.project import read_project, unpack_project


def bundle(files, main="design.v"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "mrg-project.json", json.dumps({"version": 1, "entrypoint": main})
        )
        for name, content in files:
            archive.writestr(name, content)
    return data.getvalue()


def test_unpack_preserves_folders_and_separates_headers(tmp_path):
    data = bundle(
        [("design.v", "main"), ("rtl/child.v", "child"), ("inc/defs.vh", "header")]
    )
    path = tmp_path / "project.zip"
    path.write_bytes(data)
    main, sources, includes = unpack_project(path, tmp_path / "project")
    assert main.read_text() == "main"
    assert [source.read_text() for source in sources] == ["child"]
    assert tmp_path / "project/inc" in includes
    assert (tmp_path / "project/inc/defs.vh").read_text() == "header"


@pytest.mark.parametrize(
    "name",
    [
        "../escape.v",
        "/abs.v",
        "a/../../b.v",
        "a\\b.v",
        "a//b.v",
        "a/./b.v",
        "x\n.v",
        "secret.env",
    ],
)
def test_reject_unsafe_names(name):
    with pytest.raises(ValueError):
        read_project(bundle([("design.v", ""), (name, "")]))


def test_reject_symlink_and_conflicting_paths():
    link = zipfile.ZipInfo("link.v")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    for entries in [
        [("design.v", ""), (link, "../outside")],
        [("design.v", ""), ("design.v/child.v", "")],
        [("design.v", ""), ("DESIGN.v", "")],
    ]:
        with pytest.raises(ValueError):
            read_project(bundle(entries))


@pytest.mark.parametrize("main", ["missing.v", "rtl/design.v", "header.vh"])
def test_invalid_entrypoint(main):
    with pytest.raises(ValueError):
        read_project(bundle([("design.v", "")], main))


def test_expanded_limit_and_file_count():
    with pytest.raises(ValueError, match="expanded"):
        read_project(bundle([("design.v", "x" * (16 * 1024 * 1024))]))
    with pytest.raises(ValueError, match="128"):
        read_project(bundle([(f"file{i}.v", "") for i in range(129)]))


def test_bad_archive_and_manifest():
    with pytest.raises(ValueError):
        read_project(b"not a zip")
    with pytest.raises(ValueError):
        read_project(bundle([("design.py", "")], "design.v"))


def test_archive_upload_limit(monkeypatch):
    from cloud_fpga_firmware.compiler import project

    monkeypatch.setattr(project, "MAX_ARCHIVE_BYTES", 10)
    with pytest.raises(ValueError, match="upload limit"):
        read_project(bundle([("design.v", "")]))


def test_export_passes_bundle_sources_to_firmware(tmp_path, monkeypatch):
    from cloud_fpga_firmware.compiler import stages
    from cloud_fpga_firmware.compiler.sandbox import SandboxResult

    archive = tmp_path / "project.zip"
    archive.write_bytes(bundle([("design.v", ""), ("rtl/child.v", "")]))
    commands = []
    monkeypatch.setattr(
        stages,
        "_run",
        lambda stage, cmd, **kw: commands.append(cmd) or SandboxResult(0, "", ""),
    )
    stages.export_design(archive, tmp_path / "build", "main")
    cmd = commands[0]
    assert cmd[cmd.index("--source") + 1].endswith("project/rtl/child.v")
    assert cmd[cmd.index("--design") + 1].endswith("project/design.v")
    assert cmd[cmd.index("--top") + 1] == "main"


def test_nested_entrypoint_and_textual_verilog_include(tmp_path):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(
            "mrg-project.json",
            json.dumps(
                {"version": 1, "entrypoint": "rtl/top.v", "verilog_sources": []}
            ),
        )
        archive.writestr("rtl/top.v", '`include "child.v"')
        archive.writestr("rtl/child.v", "module child; endmodule")
    path = tmp_path / "project.zip"
    path.write_bytes(data.getvalue())
    entry, sources, _ = unpack_project(path, tmp_path / "project")
    assert entry.relative_to(tmp_path / "project").as_posix() == "rtl/top.v"
    assert sources == []


@pytest.mark.parametrize(
    "units",
    [
        ["missing.v"],
        ["design.v"],
        ["header.vh"],
        [1],
        "child.v",
        ["child.v", "child.v"],
    ],
)
def test_invalid_compilation_units_rejected(units):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr(
            "mrg-project.json",
            json.dumps(
                {"version": 1, "entrypoint": "design.v", "verilog_sources": units}
            ),
        )
        archive.writestr("design.v", "")
        archive.writestr("child.v", "")
        archive.writestr("header.vh", "")
    with pytest.raises(ValueError, match="compilation unit"):
        read_project(data.getvalue())
