"""The stage timeline (compiler/timeline.py): record, load, render.

The render is what ends up in a job log, so its shape is pinned: every stage
with its offset and duration, nested tool spans indented under their stage,
and -- the case the whole thing exists for -- a stage that never finished
shown as still running for however long it had been going when the build
was killed.
"""

from cloud_fpga_firmware.compiler import timeline as tl


class TestRecordAndLoad:
    def test_round_trips_through_the_file(self, tmp_path):
        path = tmp_path / "t.jsonl"
        tl.record_event(path, "export_design", tl.STARTED, at=100.0)
        tl.record_event(path, "export_design", tl.FINISHED, at=112.5)
        tl.record_event(path, "build_gateware/yosys", tl.STARTED, detail="x", at=120.0)

        events = tl.load_events(path)

        assert [(e.stage, e.event, e.at) for e in events] == [
            ("export_design", "started", 100.0),
            ("export_design", "finished", 112.5),
            ("build_gateware/yosys", "started", 120.0),
        ]
        assert events[2].detail == "x"

    def test_no_path_only_returns_the_event(self):
        ev = tl.record_event(None, "s", tl.STARTED, at=1.0)
        assert ev.stage == "s" and ev.at == 1.0

    def test_missing_file_is_an_empty_timeline(self, tmp_path):
        assert tl.load_events(tmp_path / "nope.jsonl") == []

    def test_a_torn_line_is_skipped_not_fatal(self, tmp_path):
        # A process killed mid-write leaves a partial last line.
        path = tmp_path / "t.jsonl"
        tl.record_event(path, "a", tl.STARTED, at=1.0)
        with open(path, "a") as fh:
            fh.write('{"stage": "b", "ev')
        assert [e.stage for e in tl.load_events(path)] == ["a"]

    def test_an_unwritable_path_does_not_raise(self, tmp_path):
        tl.record_event(tmp_path / "no" / "such" / "dir.jsonl", "a", tl.STARTED)

    def test_timeline_path_from_env(self, monkeypatch, tmp_path):
        monkeypatch.setenv(tl.TIMELINE_PATH_ENV, str(tmp_path / "t.jsonl"))
        assert tl.timeline_path_from_env() == tmp_path / "t.jsonl"
        monkeypatch.delenv(tl.TIMELINE_PATH_ENV)
        assert tl.timeline_path_from_env() is None


def _events(*specs):
    return [tl.StageEvent(stage=s, event=e, at=at) for s, e, at in specs]


class TestRender:
    def test_each_stage_gets_offset_duration_and_outcome(self):
        text = tl.render(
            _events(
                ("export_design", tl.STARTED, 1000.0),
                ("export_design", tl.FINISHED, 1012.3),
                ("generate_headers", tl.STARTED, 1012.3),
                ("generate_headers", tl.FINISHED, 1040.1),
            ),
            now=1040.1,
        )
        lines = text.splitlines()
        assert lines[0].startswith("stage timeline")
        assert "export_design" in lines[1]
        assert "+0.0s" in lines[1] and "+12.3s" in lines[1] and "12.3s" in lines[1]
        assert lines[1].rstrip().endswith("ok")
        assert "generate_headers" in lines[2]
        assert "+12.3s" in lines[2] and "+40.1s" in lines[2] and "27.8s" in lines[2]

    def test_a_stage_still_running_is_shown_as_such(self):
        # The timed-out build: nextpnr started at +400s and was never heard
        # from again; the render at kill time says how long it had been going.
        text = tl.render(
            _events(
                ("build_gateware", tl.STARTED, 0.0),
                ("build_gateware/yosys", tl.STARTED, 0.5),
                ("build_gateware/yosys", tl.FINISHED, 330.0),
                ("build_gateware/nextpnr-ecp5", tl.STARTED, 400.0),
            ),
            now=5400.0,
        )
        nextpnr_line = next(line for line in text.splitlines() if "nextpnr" in line)
        assert "(running)" in nextpnr_line
        assert "83m20.0s" in nextpnr_line  # 5000 s
        assert "still running" in nextpnr_line

    def test_timed_out_and_failed_outcomes_are_named(self):
        text = tl.render(
            _events(
                ("build_gateware", tl.STARTED, 0.0),
                ("build_gateware", tl.TIMED_OUT, 5400.0),
                ("other", tl.STARTED, 0.0),
                ("other", tl.FAILED, 3.0),
            ),
            now=5400.0,
        )
        assert "TIMED OUT" in text
        assert "FAILED" in text

    def test_nested_tool_spans_are_indented_under_their_stage(self):
        text = tl.render(
            _events(
                ("build_gateware", tl.STARTED, 0.0),
                ("build_gateware/yosys", tl.STARTED, 1.0),
                ("build_gateware/yosys", tl.FINISHED, 2.0),
            ),
            now=2.0,
        )
        lines = text.splitlines()[1:]
        gateware = next(line for line in lines if "build_gateware" in line)
        yosys = next(line for line in lines if "yosys" in line)
        assert "build_gateware/yosys" not in yosys  # leaf name only
        assert len(yosys) - len(yosys.lstrip()) > len(gateware) - len(gateware.lstrip())

    def test_details_ride_along(self):
        events = [
            tl.StageEvent("build_gateware/nextpnr-ecp5", tl.STARTED, 0.0, "seed=7"),
            tl.StageEvent("build_gateware/nextpnr-ecp5", tl.FINISHED, 9.0, None),
        ]
        assert "[seed=7]" in tl.render(events, now=9.0)

    def test_durations_over_a_minute_are_human(self):
        text = tl.render(
            _events(("a", tl.STARTED, 0.0), ("a", tl.FINISHED, 437.0)), now=437.0
        )
        assert "7m17.0s" in text

    def test_empty_timeline_renders_a_placeholder(self):
        assert "no stages" in tl.render([])


class TestElapsed:
    def test_elapsed_is_relative_to_the_first_event(self):
        events = _events(("a", tl.STARTED, 100.0), ("a", tl.FINISHED, 160.0))
        assert tl.elapsed_since_start(events, events[1]) == 60.0
        assert tl.elapsed_since_start(events, events[0]) == 0.0
