"""Pauses for the free-tier reality: a render may only run so long per wake-up and only so much per day.

``RenderPaused`` is not a failure. The worker re-queues the job for later and the engine resumes at the first unfinished segment.
"""
from __future__ import annotations

import os
import time


class RenderPaused(Exception):
    def __init__(self, reason: str, resume_after_s: float, kind: str = "slice"):
        super().__init__(reason)
        self.reason, self.resume_after_s, self.kind = reason, max(1.0, float(resume_after_s)), kind


class Budget:
    """``max_run_s``: wall-clock allowance for this run (0 = unlimited). ``daily_s``: render seconds allowed per day (0 = unlimited)."""

    def __init__(self, max_run_s: float = 0, daily_s: float = 0, used_today=lambda: 0.0, add_used=lambda s: None, until_reset=lambda: 3600.0,
                 slice_resume_s: float = 60.0, clock=time.monotonic):
        self.max_run_s, self.daily_s = float(max_run_s or 0), float(daily_s or 0)
        self.used_today, self.add_used, self.until_reset = used_today, add_used, until_reset
        self.slice_resume_s, self.clock = slice_resume_s, clock
        self.t0 = clock()

    def before_segment(self):
        if self.daily_s and self.used_today() >= self.daily_s:
            raise RenderPaused(f"daily render quota of {self.daily_s / 60:.0f} min is used up; resuming after the quota resets", self.until_reset(), "quota")
        if self.max_run_s and self.clock() - self.t0 >= self.max_run_s:
            raise RenderPaused(f"render time slice of {self.max_run_s:.0f}s is used; resuming from the next unfinished segment", self.slice_resume_s, "slice")

    def after_segment(self, seconds: float):
        self.add_used(seconds)


def from_env(used_today, add_used, until_reset) -> Budget:
    return Budget(float(os.getenv("NEXORA_RENDER_RUN_BUDGET_S", "0") or 0), float(os.getenv("NEXORA_RENDER_DAILY_BUDGET_MIN", "0") or 0) * 60,
                  used_today, add_used, until_reset)
