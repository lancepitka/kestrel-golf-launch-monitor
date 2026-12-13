"""Strobe and exposure timing settings (project notes 10.4), shared by the capture
daemon's config and the simulator's."""

from .config import Section
from .messages import MODE_DOUBLE, MODE_PUTT, MODE_SINGLE, Timing


class TimingConfig(Section):
    period_us: float = 2050.0  # frame period; about 488 fps at 480 rows
    exposure_us: float = 1300.0  # camera ExposureTime
    flash1_us: float = 20.0  # flash starts, measured from the trigger edge
    flash2_us: float = 1220.0
    flash_width_us: float = 20.0

    def timing(self, mode: str) -> Timing:
        if mode == MODE_DOUBLE:
            offsets = (self.flash1_us, self.flash2_us)
        elif mode in (MODE_SINGLE, MODE_PUTT):
            offsets = (self.flash1_us,)
        else:
            raise ValueError(f"unknown shot mode {mode!r}")
        return Timing(
            period_us=self.period_us,
            exposure_us=self.exposure_us,
            flash_offsets_us=offsets,
            flash_width_us=self.flash_width_us,
        )
