"""Repeatable wave-shaped traffic for the SMS spam service.

Arrivals are Poisson: each simulated user averages 2 req/s, so lambda ~= 2 x users per second.
Every request carries a deadline header (30% urgent=250 ms, 70% normal=1000 ms);
Locust counts a response slower than its deadline as a failure => failure % = deadline-miss %.

Wave sizing comes from the calibrated model (scripts/estimator.py): 3 pods serve about
18 req/s within the 1000 ms deadline, and the threshold is 6 req/s per pod. So
BASE_USERS=2 (~4 req/s -> 1 pod) and PEAK_USERS=9 (~18 req/s -> 3 pods), which makes the
scaling 1 -> 3 -> 1 visible on every cycle.
"""
import math
import os
import random
import time

from locust import HttpUser, LoadTestShape, task

CORPUS_PATH = os.getenv("CORPUS", os.path.join("data", "sms_sample.txt"))
with open(CORPUS_PATH, encoding="utf-8") as f:
    CORPUS = [l.strip() for l in f if l.strip()]


RATE_PER_USER = float(os.getenv("RATE_PER_USER", "2"))  # mean req/s per user


class SmsUser(HttpUser):
    """Poisson arrivals: gaps between a user's requests are exponential with mean
    1/RATE_PER_USER. The users' streams add up to a Poisson process, so the number of
    requests per second is Poisson(lambda) with lambda = RATE_PER_USER x active users,
    and lambda follows the wave below."""

    def wait_time(self):
        # Schedule against the previous *arrival* time (not the end of the last response),
        # so slow responses do not thin out the arrival process.
        self._next += random.expovariate(RATE_PER_USER)
        return max(0.0, self._next - time.monotonic())

    def on_start(self):
        self._next = time.monotonic()
        # New TCP connection per request so kube-proxy spreads load onto freshly started pods
        self.client.headers["Connection"] = "close"

    @task
    def classify(self):
        deadline_ms = 250 if random.random() < 0.3 else 1000
        t0 = time.perf_counter()
        with self.client.post(
            "/classify",
            json={"text": random.choice(CORPUS)},
            headers={"X-Deadline-Ms": str(deadline_ms)},
            name="/classify",
            catch_response=True,
        ) as resp:
            elapsed_ms = (time.perf_counter() - t0) * 1000
            if resp.status_code != 200:
                resp.failure(f"HTTP {resp.status_code}")
            elif elapsed_ms > deadline_ms:
                resp.failure("deadline missed")


class Wave(LoadTestShape):
    """Smooth repeating wave: BASE -> PEAK -> BASE every PERIOD seconds, CYCLES times."""

    period = int(os.getenv("WAVE_PERIOD", "150"))
    cycles = int(os.getenv("WAVE_CYCLES", "3"))
    base = int(os.getenv("BASE_USERS", "2"))
    peak = int(os.getenv("PEAK_USERS", "9"))

    def tick(self):
        t = self.get_run_time()
        if t > self.period * self.cycles:
            return None
        frac = (1 - math.cos(2 * math.pi * t / self.period)) / 2
        return round(self.base + (self.peak - self.base) * frac), 10