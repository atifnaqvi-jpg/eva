"""OPS-17: pin torch's inference threads to the container's CPU cap.

The defect: compose caps ``embed`` at 2.0 CPUs, but torch defaults its intra-op pool to
the *host* core count (8 on this VM). Every inference then runs 8 OpenMP threads over 2
cores and thrashes — measured ~12x slower for a single query (PLAN 8.52). The fix pins
the pool to the cgroup quota, not ``os.cpu_count()``.

torch is not installed in the API test image, so the pure logic is exercised against a
stand-in torch module (it records ``set_num_threads``/``set_num_interop_threads``) and a
real temp directory standing in for the cgroup. The real process-wide count is asserted
by a live container probe recorded in the registry row — a unit test cannot import the
2 GiB model.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

SERVICE_PATH = Path(__file__).resolve().parents[1] / "backend" / "embed" / "service.py"


@pytest.fixture(scope="module")
def service():
    """Import ``backend/embed/service.py`` without torch.

    The module import-guards its module-level ``import torch`` and tolerates its
    absence, so this loads cleanly in the API image. ``_configure_threads`` takes a torch
    module argument, which the tests below pass a stand-in for.
    """
    spec = importlib.util.spec_from_file_location("eva_embed_service_threads", SERVICE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["eva_embed_service_threads"] = module
    spec.loader.exec_module(module)
    return module


class FakeTorch:
    """Records the calls the service makes, so the test can assert the values."""

    def __init__(self) -> None:
        self.intra = None
        self.interop = None
        self.interop_raises = False

    def set_num_threads(self, n: int) -> None:
        self.intra = n

    def set_num_interop_threads(self, n: int) -> None:
        if self.interop_raises:
            raise RuntimeError("interop already configured")
        self.interop = n


# --- the cgroup read ---------------------------------------------------------

def test_effective_limit_reads_the_v2_quota(service, tmp_path) -> None:
    (tmp_path / "cpu.max").write_text("200000 100000\n")  # 2.0 CPUs
    assert service._effective_cpu_limit(str(tmp_path)) == 2


def test_effective_limit_rounds_a_fractional_quota_up(service, tmp_path) -> None:
    """A 1.5-CPU quota rounds up to 2 whole threads."""
    (tmp_path / "cpu.max").write_text("150000 100000\n")
    assert service._effective_cpu_limit(str(tmp_path)) == 2


def test_effective_limit_reads_the_v1_files(service, tmp_path) -> None:
    """No ``cpu.max`` present: fall through to the cgroup v1 quota/period pair."""
    cpu = tmp_path / "cpu"
    cpu.mkdir()
    (cpu / "cpu.cfs_quota_us").write_text("300000")
    (cpu / "cpu.cfs_period_us").write_text("100000")
    assert service._effective_cpu_limit(str(tmp_path)) == 3


def test_effective_limit_treats_max_as_unlimited(service, tmp_path) -> None:
    """``cpu.max`` of ``max`` means no cap; fall back to the constant, not 0."""
    (tmp_path / "cpu.max").write_text("max 100000\n")
    assert service._effective_cpu_limit(str(tmp_path)) == service.EMBED_CPU_THREADS


def test_effective_limit_falls_back_when_unreadable(service, tmp_path) -> None:
    """An empty cgroup root (unreadable quota) yields the constant, never a crash."""
    assert service._effective_cpu_limit(str(tmp_path)) == service.EMBED_CPU_THREADS


# --- the pinning -------------------------------------------------------------

def test_pinning_targets_the_limit_not_the_host_core_count(service, monkeypatch) -> None:
    """The core assertion and the mutation target.

    With 8 host cores and a 2-CPU quota, threads must be 2. ``_configure_threads``
    computes ``min(os.cpu_count(), _effective_cpu_limit())``; if it used
    ``os.cpu_count()`` alone (the defect) this would set 8 and fail.
    """
    monkeypatch.setattr(service.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(service, "_effective_cpu_limit", lambda *a: 2)
    fake = FakeTorch()

    target = service._configure_threads(fake)

    assert target == 2, "must pin to the cgroup cap, not the host core count"
    assert fake.intra == 2
    assert fake.interop == 1


def test_pinning_never_exceeds_available_cores(service, monkeypatch) -> None:
    """``min(cpu_count, limit)``: a quota larger than the host cannot over-subscribe."""
    monkeypatch.setattr(service.os, "cpu_count", lambda: 2)
    monkeypatch.setattr(service, "_effective_cpu_limit", lambda *a: 8)
    fake = FakeTorch()
    assert service._configure_threads(fake) == 2
    assert fake.intra == 2


def test_pinning_survives_a_second_interop_call(service, monkeypatch) -> None:
    """``set_num_interop_threads`` raises on a second call; the pinning must not."""
    fake = FakeTorch()
    fake.interop_raises = True
    monkeypatch.setattr(service.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(service, "_effective_cpu_limit", lambda *a: 2)

    assert service._configure_threads(fake) == 2
    assert fake.intra == 2


def test_module_imports_without_torch(service) -> None:
    """The API image imports this module with no torch; it must not blow up."""
    assert service._torch is None or hasattr(service._torch, "set_num_threads")
