from dataclasses import dataclass


@dataclass(frozen=True)
class Shock:
    growth: tuple = (0.0,) * 5
    margin: tuple = (0.0,) * 5
    elastic_cut: tuple = (0.0,) * 5
    overrun: tuple = (0.0,) * 5
    wc: tuple = (1.0,) * 5
    rate: tuple = (0.0,) * 5
    capacity: tuple = (1.0,) * 5
    multiple: float = 1.0
    tail_rate: float = 0.0
    tail_roic: float = 1.0
    tail_margin: float = 0.0


ZERO = Shock()
