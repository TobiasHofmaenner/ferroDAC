"""What a driver's find means to the other drivers (core.serial_arbiter: "A found port is
left alone"), asked the way they do. For the drivers' own test files, right after a
discover() against their instrument fake: a driver that is sure of what its REAL probe
heard keeps the others away, one that only guesses does not.

Import with ``from port_looks import others_kept_away`` (pytest puts tests/ on sys.path).
"""


def others_kept_away(port: str) -> bool:
    from ferrodac.core import serial_arbiter
    looked, _ = serial_arbiter.probe_claimed(port, lambda _port: None, who="another driver",
                                             sure=bool)
    return not looked
