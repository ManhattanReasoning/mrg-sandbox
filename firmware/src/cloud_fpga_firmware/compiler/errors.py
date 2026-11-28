"""Build failures, one subclass per pipeline stage."""


class BuildError(Exception):
    """Base class for all build pipeline failures.

    ``timeline`` is filled in by ``pipeline.run_pipeline`` with the rendered
    stage timeline up to the failure (see ``compiler/timeline.py``); it is
    empty for an error raised outside the pipeline.
    """

    def __init__(self, stage: str, message: str, log: str = "") -> None:
        super().__init__(message)
        self.stage = stage
        self.log = log
        self.timeline: str = ""


class DesignExportError(BuildError):
    """Raised when the user design (Amaranth or Verilog) cannot be exported
    to user_design.v."""


class SoCBuildError(BuildError):
    """Raised when LiteX fails to assemble the SoC / generate CSR headers."""


class FirmwareCompileError(BuildError):
    """Raised when the Wishbone-bridge firmware fails to cross-compile."""


class GatewareBuildError(BuildError):
    """Raised when the gateware build (synthesis, place-and-route, pack) fails."""


class BuildTimeoutError(BuildError):
    """Raised when a stage blew its wall-clock budget.

    Carries whatever the stage had printed before it was killed, so a build
    that times out in place-and-route leaves more behind than one line -- the
    partial nextpnr log says how far it got. ``timeout_seconds`` is the budget
    that was in force, which can be set per build (``gateware_timeout``), so
    the log can say which number it hit.
    """

    def __init__(
        self, stage: str, message: str, log: str = "", timeout_seconds: int = 0
    ) -> None:
        super().__init__(stage, message, log)
        self.timeout_seconds = timeout_seconds
