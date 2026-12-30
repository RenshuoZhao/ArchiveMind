"""Deterministic fault injection for the A2A runtime.

The plan asks for fault injection, and the useful kind is the kind that can be replayed: a
counter that fires once, in a fixed order, so "the second read fails and then the task
recovers" is a test rather than a race. Randomness would make a failure impossible to
reproduce, which is the opposite of what an acceptance run needs.

Spec syntax (environment variable `A2A_FAULT`, or `Faults.from_spec`):

    read_fail=2            the next two business reads raise a transient error
    read_delay=45          the next read takes 45 seconds (used to trip the task timeout)
    crash_after_step=1     the process dies after step 1 has been checkpointed
    write_then_crash=1     the process dies *after* the business write succeeded

`SimulatedCrash` derives from `BaseException` on purpose: the runtime catches `Exception`
around a role, and a crash must not be swallowed by that handler — it has to leave the task
in `working` with a live lease, which is exactly the state a real process death leaves.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


class SimulatedCrash(BaseException):
    """Stands in for `os._exit`: nothing in the request path may handle it."""


@dataclass
class Faults:
    read_fail: int = 0
    read_delay: float = 0.0
    crash_after_step: int = 0
    write_then_crash: int = 0
    fired: list[str] = field(default_factory=list)

    @classmethod
    def from_spec(cls, spec: str | None) -> "Faults":
        faults = cls()
        if not spec:
            return faults
        for item in spec.split(","):
            name, _, value = item.strip().partition("=")
            name = name.strip()
            try:
                number = float(value)
            except ValueError:
                continue
            if name == "read_fail":
                faults.read_fail = max(0, int(number))
            elif name == "read_delay":
                faults.read_delay = max(0.0, number)
            elif name == "crash_after_step":
                faults.crash_after_step = max(0, int(number))
            elif name == "write_then_crash":
                faults.write_then_crash = max(0, int(number))
        return faults

    @classmethod
    def from_env(cls) -> "Faults":
        return cls.from_spec(os.getenv("A2A_FAULT", ""))

    def read_fault(self) -> str | None:
        """Consume one injected read failure, if any is left."""
        if self.read_fail > 0:
            self.read_fail -= 1
            self.fired.append("read_fail")
            return "UNAVAILABLE"
        return None

    def read_delay_seconds(self) -> float:
        if self.read_delay > 0:
            delay, self.read_delay = self.read_delay, 0.0
            self.fired.append("read_delay")
            return delay
        return 0.0

    def should_crash_after_step(self, step_index: int) -> bool:
        if self.crash_after_step and self.crash_after_step == step_index:
            self.crash_after_step = 0
            self.fired.append(f"crash_after_step:{step_index}")
            return True
        return False

    def should_crash_after_write(self) -> bool:
        if self.write_then_crash > 0:
            self.write_then_crash -= 1
            self.fired.append("write_then_crash")
            return True
        return False

    def active(self) -> bool:
        return bool(self.read_fail or self.read_delay or self.crash_after_step
                    or self.write_then_crash)
