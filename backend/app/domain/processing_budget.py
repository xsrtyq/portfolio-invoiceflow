from dataclasses import dataclass
import time


@dataclass(frozen=True)
class ProcessingBudget:
    """A conservative local deadline derived from a database sample."""
    deadline: float

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())
