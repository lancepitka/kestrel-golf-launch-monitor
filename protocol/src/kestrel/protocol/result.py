"""Shot result and the launch and spin conventions used inside kestrel.

Results are stored as vectors in the room frame (project notes 10.3): origin at the
ball's rest point, +X downrange along the target line, +Y to the left when facing
the target, +Z up. Each golf simulator output converts to its own units and signs.

Angles derived from the vectors, all in degrees:

    vla         elevation of the velocity above the horizontal
    hla         azimuth of the velocity from +X; positive = left of the target line
    spin_axis   tilt of the spin axis; positive = the ball curves left
                (a draw or hook for a right-handed golfer)

The spin vector follows the right-hand rule. Backspin and sidespin are measured in
the launch direction's own frame: backspin about the horizontal axis square to the
launch direction, sidespin about vertical. Spin about the direction of travel
("rifle" spin) does not change the flight and is left out of the total.
"""

import math

import msgspec

MPS_PER_MPH = 0.44704

Vec3 = tuple[float, float, float]


class BallLaunch(msgspec.Struct, kw_only=True, frozen=True):
    velocity_mps: Vec3
    spin_rpm: Vec3 | None = None  # None when spin was not measured

    @classmethod
    def from_angles(
        cls,
        *,
        speed_mps: float,
        vla_deg: float,
        hla_deg: float = 0.0,
        total_spin_rpm: float | None = None,
        spin_axis_deg: float = 0.0,
    ) -> "BallLaunch":
        vla, hla = math.radians(vla_deg), math.radians(hla_deg)
        velocity = (
            speed_mps * math.cos(vla) * math.cos(hla),
            speed_mps * math.cos(vla) * math.sin(hla),
            speed_mps * math.sin(vla),
        )
        spin = None
        if total_spin_rpm is not None:
            axis = math.radians(spin_axis_deg)
            back = total_spin_rpm * math.cos(axis)
            side = total_spin_rpm * math.sin(axis)
            # Backspin is a negative rotation about the horizontal axis pointing left of
            # the launch direction; sidespin that curves the ball left is positive about +Z.
            spin = (back * math.sin(hla), -back * math.cos(hla), side)
        return cls(velocity_mps=velocity, spin_rpm=spin)

    @property
    def speed_mps(self) -> float:
        return math.hypot(*self.velocity_mps)

    @property
    def speed_mph(self) -> float:
        return self.speed_mps / MPS_PER_MPH

    @property
    def vla_deg(self) -> float:
        vx, vy, vz = self.velocity_mps
        return math.degrees(math.atan2(vz, math.hypot(vx, vy)))

    @property
    def hla_deg(self) -> float:
        vx, vy, _ = self.velocity_mps
        return math.degrees(math.atan2(vy, vx))

    @property
    def backspin_rpm(self) -> float | None:
        if self.spin_rpm is None:
            return None
        hla = math.radians(self.hla_deg)
        wx, wy, _ = self.spin_rpm
        return wx * math.sin(hla) - wy * math.cos(hla)

    @property
    def sidespin_rpm(self) -> float | None:
        """Positive = the ball curves left."""
        return None if self.spin_rpm is None else self.spin_rpm[2]

    @property
    def total_spin_rpm(self) -> float | None:
        if self.spin_rpm is None:
            return None
        return math.hypot(self.backspin_rpm, self.sidespin_rpm)

    @property
    def spin_axis_deg(self) -> float | None:
        if self.spin_rpm is None:
            return None
        return math.degrees(math.atan2(self.sidespin_rpm, self.backspin_rpm))


class ClubDelivery(msgspec.Struct, kw_only=True, frozen=True):
    """Club data at impact. Every field is optional; None means not measured."""

    speed_mps: float | None = None
    path_deg: float | None = None  # direction of head travel; positive = to the left
    attack_deg: float | None = None  # positive = hitting up
    face_deg: float | None = None  # face to target; positive = pointing left
    # True: the face angle was not seen. It was worked out from the path and the
    # direction the ball started in.
    face_estimated: bool = False


class ShotQuality(msgspec.Struct, kw_only=True):
    ok: bool = True
    flags: list[str] = []  # reasons a shot was rejected or marked doubtful
    metrics: dict[str, float] = {}  # fit residuals, image counts, etc.


class ShotResult(msgspec.Struct, kw_only=True):
    shot_id: str
    ball: BallLaunch
    mode: str = "double"
    club: ClubDelivery | None = None
    quality: ShotQuality = msgspec.field(default_factory=ShotQuality)
