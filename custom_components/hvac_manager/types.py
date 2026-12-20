"""Internal values use Fahrenheit, elapsed UTC time, kWh, therms, and USD."""

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Thermostat:
    mode: str
    action: str | None = None
    target: float | None = None
    low: float | None = None
    high: float | None = None
    fan: str | None = None
    step: float = 1.0
    minimum: float = 45.0
    maximum: float = 95.0
    modes: tuple[str, ...] = ()
    fan_modes: tuple[str, ...] = ()
    context: str | None = None
    parent: str | None = None
    user: str | None = None
    heating_stage: int | None = None


@dataclass(frozen=True)
class Peak:
    id: str
    start: datetime
    end: datetime
    protect_from: datetime
    sources: tuple[str, ...]
    declared: datetime


@dataclass(frozen=True)
class Hold:
    target: float | None
    end: datetime
    mode: str
    tag: str = "learn"
    started: datetime | None = None
    low: float | None = None
    high: float | None = None


@dataclass(frozen=True)
class Ready:
    target: float
    time: datetime
    mode: str


@dataclass(frozen=True)
class ReturnDeadline:
    time: datetime
    source: str
    occurrence: str | None = None
    adjustment: str | None = None


@dataclass(frozen=True)
class ForecastSlot:
    start: datetime
    end: datetime
    temperature: float | None = None
    humidity: float | None = None
    dew_point: float | None = None
    condition: str | None = None
    precipitation: float | None = None
    wind: float | None = None
    price: float | None = None
    da: float | None = None
    price_quality: str = "missing"
    weather_issue: datetime | None = None
    weather_retrieved: datetime | None = None
    weather_observed: datetime | None = None


@dataclass(frozen=True)
class Snapshot:
    now: datetime
    revision: int
    thermostat: Thermostat
    indoor: float | None
    humidity: float | None
    outdoor: float | None
    outdoor_rh: float | None
    doors: tuple[bool | None, ...]
    forecasts: tuple[ForecastSlot, ...] = ()
    peaks: tuple[Peak, ...] = ()
    hold: Hold | None = None
    ready: Ready | None = None
    model_version: int = 0
    config_version: int = 1
    quality: dict[str, str] = field(default_factory=dict)
    tier: str = "normal"
    intended_mode: str = "off"
    humid: bool = False


@dataclass(frozen=True)
class Demand:
    mode: str
    target: float | None = None
    low: float | None = None
    high: float | None = None
    fan: str | None = None
    reason: str = "baseline"


@dataclass(frozen=True)
class PlanStep:
    start: datetime
    end: datetime
    demand: Demand
    temperature: float | None
    humidity: float | None
    runtime: float = 0.0
    stage: str | None = None
    kwh: float | None = None
    therms: float | None = None
    cost: float | None = None
    electric_cost: float | None = None
    gas_cost: float | None = None
    stage_range: tuple[float, float] | None = None
    action: str | None = None
    fan_tail_minutes: float = 0.0
    heating_stage: int | None = None


@dataclass(frozen=True)
class Plan:
    revision: int
    created: datetime
    valid_until: datetime
    steps: tuple[PlanStep, ...] = ()
    nominal: datetime | None = None
    conservative: datetime | None = None
    violations: tuple[float, float, float] = (0.0, 0.0, 0.0)
    cost: float | None = None
    baseline: float | None = None
    quality: str = "unverified"
    readiness: str | None = None
    deadline_reached: bool = False
    ordinary_peak_exposure: float = 0.0
    readiness_error: float | None = None


@dataclass(frozen=True)
class Command:
    id: str
    demand: Demand
    deadline: datetime
    retry: int = 0


@dataclass
class ControlState:
    mode: str = "shadow"
    manual_off: bool = False
    intended_mode: str = "off"
    hold: Hold | None = None
    ready: Ready | None = None
    owned_pause: str | None = None
    peaks: tuple[Peak, ...] = ()
    released: dict[str, datetime] = field(default_factory=dict)
    acknowledged: Command | None = None
    pending: Command | None = None
    fault: str | None = None
    learned_version: int = 0
    shadow_return: dict = field(default_factory=dict)
