"""Report milestones for large offline preview jobs."""
from __future__ import annotations


class Progress:
    """Print coarse, flushed progress while keeping small jobs quiet."""

    def __init__(self, label: str, total: int, *, interval: int = 1000, workload_total: int = 0):
        self.label = label
        self.total = total
        self.interval = interval
        self.enabled = total > 0 and max(total, workload_total) >= 500
        self.update(0)

    def update(self, completed: int) -> None:
        if self.enabled and (completed == 0 or completed == self.total or completed % self.interval == 0):
            print(f'{self.label}: {completed}/{self.total}', flush=True)
