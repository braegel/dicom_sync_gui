"""
Tests for core.transfer_engine — SeriesJob, TransferStats, TransferEngine.
"""

import time
import threading
from collections import deque
from unittest.mock import MagicMock, patch, PropertyMock

import pytest

from core.config import (
    DEFAULT_PARALLEL_TRANSFERS, MAX_PARALLEL_TRANSFERS, AppConfig, PacsNode)
from core.transfer_engine import (
    SeriesJob, TransferStats, TransferEngine, TransferSignals,
    SeriesCompletionRecord, MAX_INCOMPLETE_QUERY_CYCLES,
    MAX_TRACKED_STUDIES, MAX_SERIES_TRANSFER_ATTEMPTS,
)
from core.dicom_ops import PacsConnectionError
from core.transfer_log import TransferLog


# ═══════════════════════════════════════════════════════════════════════════
# SeriesJob
# ═══════════════════════════════════════════════════════════════════════════

class TestSeriesJob:

    def test_default_values(self):
        job = SeriesJob()
        assert job.patient_name == ""
        assert job.patient_id == ""
        assert job.study_description == ""
        assert job.series_description == ""
        assert job.modality == ""
        assert job.series_number == ""
        assert job.study_uid == ""
        assert job.series_uid == ""
        assert job.remote_count == 0
        assert job.local_count == 0
        assert job.status == "queued"
        assert job.institution_name == ""
        assert job.images_per_minute == 0.0

    def test_to_transfer_positive(self):
        job = SeriesJob(remote_count=100, local_count=30)
        assert job.to_transfer == 70

    def test_to_transfer_zero_when_complete(self):
        job = SeriesJob(remote_count=100, local_count=100)
        assert job.to_transfer == 0

    def test_to_transfer_zero_when_local_exceeds(self):
        job = SeriesJob(remote_count=50, local_count=60)
        assert job.to_transfer == 0

    def test_to_transfer_all_missing(self):
        job = SeriesJob(remote_count=200, local_count=0)
        assert job.to_transfer == 200

    def test_to_dict_contains_all_fields(self):
        job = SeriesJob(
            patient_name="Doe^John",
            patient_id="12345",
            study_description="CT Head",
            series_description="Axial",
            modality="CT",
            series_number="3",
            study_uid="1.2.3.4",
            series_uid="1.2.3.4.5",
            remote_count=100,
            local_count=10,
            status="transferring",
            institution_name="Hospital Alpha",
            images_per_minute=120.5,
        )
        d = job.to_dict()
        assert d["patient_name"] == "Doe^John"
        assert d["patient_id"] == "12345"
        assert d["study_description"] == "CT Head"
        assert d["series_description"] == "Axial"
        assert d["modality"] == "CT"
        assert d["series_number"] == "3"
        assert d["study_uid"] == "1.2.3.4"
        assert d["series_uid"] == "1.2.3.4.5"
        assert d["remote_count"] == 100
        assert d["local_count"] == 10
        assert d["status"] == "transferring"
        assert d["institution_name"] == "Hospital Alpha"
        assert d["images_per_minute"] == 120.5

    def test_to_dict_keys(self):
        job = SeriesJob()
        d = job.to_dict()
        expected = {
            "patient_name", "patient_id", "study_description",
            "series_description", "modality", "series_number",
            "study_uid", "series_uid", "remote_count", "local_count",
            "status", "institution_name", "accession_number",
            "images_per_minute", "transferred_images",
            "duration_seconds", "study_date", "study_time",
            "series_date", "series_time",
            "is_prior",
        }
        assert set(d.keys()) == expected

    def test_to_dict_carries_per_series_totals(self):
        """transferred_images / duration_seconds must travel in the dict
        so a GUI consumer can sum per-series totals without reaching
        back into the engine's live jobs."""
        job = SeriesJob(transferred_images=42, duration_seconds=12.5)
        d = job.to_dict()
        assert d["transferred_images"] == 42
        assert d["duration_seconds"] == 12.5

    def test_study_date_time_defaults(self):
        job = SeriesJob()
        assert job.study_date == ""
        assert job.study_time == ""

    def test_study_date_time_in_to_dict(self):
        job = SeriesJob(study_date="20260401", study_time="143000")
        d = job.to_dict()
        assert d["study_date"] == "20260401"
        assert d["study_time"] == "143000"

    def test_is_prior_defaults_false(self):
        assert SeriesJob().is_prior is False

    def test_is_prior_in_to_dict(self):
        assert SeriesJob(is_prior=True).to_dict()["is_prior"] is True

    def test_series_date_time_defaults_and_to_dict(self):
        job = SeriesJob(series_date="20260615", series_time="143005")
        d = job.to_dict()
        assert d["series_date"] == "20260615"
        assert d["series_time"] == "143005"
        assert SeriesJob().series_date == ""
        assert SeriesJob().series_time == ""


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine._series_datetime — SeriesDate/Time with study fallback
# ═══════════════════════════════════════════════════════════════════════════

class TestSeriesDateTime:

    def test_uses_series_values_when_present(self):
        ser = MagicMock()
        ser.SeriesDate = "20260615"
        ser.SeriesTime = "143005"
        assert TransferEngine._series_datetime(
            ser, "20260101", "090000") == ("20260615", "143005")

    def test_trims_fractional_seconds(self):
        ser = MagicMock()
        ser.SeriesDate = "20260615"
        ser.SeriesTime = "143005.500000"
        assert TransferEngine._series_datetime(
            ser, "", "") == ("20260615", "143005")

    def test_falls_back_to_study_when_series_missing(self):
        ser = MagicMock()
        ser.SeriesDate = ""
        ser.SeriesTime = ""
        assert TransferEngine._series_datetime(
            ser, "20260101", "090000") == ("20260101", "090000")


# ═══════════════════════════════════════════════════════════════════════════
# SeriesCompletionRecord
# ═══════════════════════════════════════════════════════════════════════════

class TestSeriesCompletionRecord:

    def test_default_values(self):
        rec = SeriesCompletionRecord()
        assert rec.series_uid == ""
        assert rec.image_count == 0
        assert rec.duration_seconds == 0.0
        assert rec.images_per_minute == 0.0

    def test_custom_values(self):
        rec = SeriesCompletionRecord(
            series_uid="1.2.3", image_count=120,
            duration_seconds=60.0, images_per_minute=120.0)
        assert rec.series_uid == "1.2.3"
        assert rec.image_count == 120
        assert rec.duration_seconds == 60.0
        assert rec.images_per_minute == 120.0


# ═══════════════════════════════════════════════════════════════════════════
# TransferStats
# ═══════════════════════════════════════════════════════════════════════════

class TestTransferStats:

    def test_initial_state(self):
        stats = TransferStats()
        assert stats.total_images == 0
        assert stats.start_time == 0.0
        assert stats.completed_count == 0

    def test_start_session_resets(self):
        stats = TransferStats()
        stats.total_images = 42
        stats._completed_series.append(
            SeriesCompletionRecord(image_count=42))
        stats.start_session()
        assert stats.total_images == 0
        assert stats.start_time > 0
        assert stats.completed_count == 0

    def test_record_series_increments_total(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 60, 30.0)
        assert stats.total_images == 60
        stats.record_series("1.2", 40, 20.0)
        assert stats.total_images == 100

    def test_record_series_increments_count(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 60, 30.0)
        assert stats.completed_count == 1
        stats.record_series("1.2", 40, 20.0)
        assert stats.completed_count == 2

    def test_record_series_computes_ipm(self):
        stats = TransferStats()
        stats.start_session()
        # 120 images in 60 seconds = 120 img/min
        stats.record_series("1.1", 120, 60.0)
        assert stats._completed_series[-1].images_per_minute == 120.0

    def test_record_series_zero_duration(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 100, 0.0)
        assert stats._completed_series[-1].images_per_minute == 0.0

    def test_last_series_ipm_empty(self):
        stats = TransferStats()
        assert stats.last_series_ipm() == 0.0

    def test_last_series_ipm(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 120, 60.0)  # 120 ipm
        stats.record_series("1.2", 60, 60.0)   # 60 ipm
        assert stats.last_series_ipm() == 60.0

    def test_median_n_ipm_empty(self):
        stats = TransferStats()
        assert stats.median_n_ipm(5) == 0.0

    def test_median_n_ipm_single(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 120, 60.0)  # 120 ipm
        assert stats.median_n_ipm(5) == 120.0

    def test_median_n_ipm_odd_count(self):
        stats = TransferStats()
        stats.start_session()
        # 3 series with ipm: 60, 120, 180
        stats.record_series("1.1", 60, 60.0)    # 60 ipm
        stats.record_series("1.2", 120, 60.0)   # 120 ipm
        stats.record_series("1.3", 180, 60.0)   # 180 ipm
        # median of [60, 120, 180] = 120
        assert stats.median_n_ipm(5) == 120.0

    def test_median_n_ipm_even_count(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 60, 60.0)    # 60 ipm
        stats.record_series("1.2", 120, 60.0)   # 120 ipm
        stats.record_series("1.3", 180, 60.0)   # 180 ipm
        stats.record_series("1.4", 240, 60.0)   # 240 ipm
        # median of [60, 120, 180, 240] = (120+180)/2 = 150
        assert stats.median_n_ipm(5) == 150.0

    def test_median_n_ipm_limits_to_last_n(self):
        stats = TransferStats()
        stats.start_session()
        # 6 series, request median of last 3
        stats.record_series("1.1", 10, 60.0)    # 10 ipm
        stats.record_series("1.2", 20, 60.0)    # 20 ipm
        stats.record_series("1.3", 30, 60.0)    # 30 ipm
        stats.record_series("1.4", 300, 60.0)   # 300 ipm
        stats.record_series("1.5", 600, 60.0)   # 600 ipm
        stats.record_series("1.6", 900, 60.0)   # 900 ipm
        # last 3: [300, 600, 900] → median = 600
        assert stats.median_n_ipm(3) == 600.0

    def test_median_all_ipm_empty(self):
        stats = TransferStats()
        assert stats.median_all_ipm() == 0.0

    def test_median_all_ipm(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 60, 60.0)    # 60 ipm
        stats.record_series("1.2", 120, 60.0)   # 120 ipm
        stats.record_series("1.3", 180, 60.0)   # 180 ipm
        assert stats.median_all_ipm() == 120.0

    def test_overall_images_per_minute_delegates(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 120, 60.0)   # 120 ipm
        stats.record_series("1.2", 240, 60.0)   # 240 ipm
        # median_all = (120+240)/2 = 180
        assert stats.overall_images_per_minute() == 180.0

    def test_overall_images_per_minute_no_data(self):
        stats = TransferStats()
        assert stats.overall_images_per_minute() == 0.0

    def test_median_static_method(self):
        assert TransferStats._median([]) == 0.0
        assert TransferStats._median([5.0]) == 5.0
        assert TransferStats._median([1.0, 3.0]) == 2.0
        assert TransferStats._median([1.0, 2.0, 3.0]) == 2.0
        assert TransferStats._median([3.0, 1.0, 2.0]) == 2.0  # unsorted input
        assert TransferStats._median([1.0, 2.0, 3.0, 4.0]) == 2.5

    def test_min_images_for_stats_default(self):
        stats = TransferStats()
        assert stats.MIN_IMAGES_FOR_STATS == 10


# ═══════════════════════════════════════════════════════════════════════════
# TransferStats — MIN_IMAGES_FOR_STATS threshold
# ═══════════════════════════════════════════════════════════════════════════

class TestTransferStatsThreshold:
    """Series with fewer than MIN_IMAGES_FOR_STATS images are excluded
    from speed statistics but still counted in total_images."""

    def test_small_series_excluded_from_last_ipm(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 120, 60.0)  # 120 ipm, qualifies
        stats.record_series("1.2", 5, 5.0)     # 60 ipm, too small
        # last qualifying is still series 1.1
        assert stats.last_series_ipm() == 120.0

    def test_small_series_excluded_from_median_all(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 60, 60.0)    # 60 ipm
        stats.record_series("1.2", 3, 1.0)      # 180 ipm, too small
        stats.record_series("1.3", 120, 60.0)   # 120 ipm
        # median of [60, 120] = 90  (the 3-image series is excluded)
        assert stats.median_all_ipm() == 90.0

    def test_small_series_excluded_from_median_n(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 60, 60.0)    # 60 ipm
        stats.record_series("1.2", 2, 1.0)      # excluded
        stats.record_series("1.3", 120, 60.0)   # 120 ipm
        stats.record_series("1.4", 4, 2.0)      # excluded
        stats.record_series("1.5", 180, 60.0)   # 180 ipm
        # qualifying: [60, 120, 180] → median last 2 = [120, 180] → 150
        assert stats.median_n_ipm(2) == 150.0

    def test_only_small_series_returns_zero(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 5, 5.0)
        stats.record_series("1.2", 3, 1.0)
        assert stats.last_series_ipm() == 0.0
        assert stats.median_all_ipm() == 0.0
        assert stats.median_n_ipm(5) == 0.0
        assert stats.overall_images_per_minute() == 0.0

    def test_small_series_still_counted_in_total(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 5, 5.0)
        assert stats.total_images == 5
        assert stats.completed_count == 1

    def test_exactly_threshold_qualifies(self):
        stats = TransferStats()
        stats.start_session()
        # Exactly 10 images → should qualify
        stats.record_series("1.1", 10, 60.0)  # 10 ipm
        assert stats.last_series_ipm() == 10.0
        assert stats.median_all_ipm() == 10.0

    def test_one_below_threshold_excluded(self):
        stats = TransferStats()
        stats.start_session()
        # 9 images → should be excluded
        stats.record_series("1.1", 9, 60.0)
        assert stats.last_series_ipm() == 0.0

    def test_mix_small_and_large_total_images(self):
        stats = TransferStats()
        stats.start_session()
        stats.record_series("1.1", 100, 60.0)  # qualifies
        stats.record_series("1.2", 3, 1.0)     # excluded from stats
        stats.record_series("1.3", 200, 60.0)  # qualifies
        assert stats.total_images == 303
        assert stats.completed_count == 3
        # Only 2 qualifying series for stats
        assert len(stats._stats_series) == 2


# ═══════════════════════════════════════════════════════════════════════════
# TransferStats — thread safety
# ═══════════════════════════════════════════════════════════════════════════

class TestTransferStatsThreadSafety:
    """TransferStats is mutated on the engine's service-loop thread and
    read concurrently from the GUI thread (the ``stats_updated`` signal
    emits the live object).  The internal lock must keep concurrent
    writers and readers from crashing or corrupting state."""

    def test_concurrent_record_and_read(self):
        stats = TransferStats()
        stats.start_session()
        errors = []
        n_writes = 500

        def writer():
            # Hammer record_series so _completed_series grows while the
            # reader thread iterates/sorts it.
            try:
                for i in range(n_writes):
                    stats.record_series(f"1.{i}", 60, 30.0)
            except Exception as e:  # pragma: no cover - failure path
                errors.append(e)

        def reader():
            # Mirror what the dashboard QTimer does every tick.
            try:
                for _ in range(n_writes):
                    stats.median_all_ipm()
                    stats.median_n_ipm(5)
                    stats.last_series_ipm()
                    stats.raw_images_per_minute()
                    _ = stats.completed_count
            except Exception as e:  # pragma: no cover - failure path
                errors.append(e)

        threads = [threading.Thread(target=writer),
                   threading.Thread(target=reader)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not errors, f"concurrent access raised: {errors}"
        # No lost updates: every write must be reflected in the totals.
        assert stats.completed_count == n_writes
        assert stats.total_images == n_writes * 60
        # All series identical (60 img / 30 s = 120 ipm) → median exact.
        assert stats.median_all_ipm() == 120.0


# ═══════════════════════════════════════════════════════════════════════════
# TransferSignals
# ═══════════════════════════════════════════════════════════════════════════

class TestTransferSignals:
    """Verify all expected signals exist on TransferSignals."""

    @pytest.fixture(autouse=True)
    def _create(self, qapp):
        self.signals = TransferSignals()

    def test_queue_updated_signal(self):
        assert hasattr(self.signals, "queue_updated")

    def test_series_started_signal(self):
        assert hasattr(self.signals, "series_started")

    def test_series_progress_signal(self):
        assert hasattr(self.signals, "series_progress")

    def test_series_completed_signal(self):
        assert hasattr(self.signals, "series_completed")

    def test_series_error_signal(self):
        assert hasattr(self.signals, "series_error")

    def test_stats_updated_signal(self):
        assert hasattr(self.signals, "stats_updated")

    def test_cycle_started_signal(self):
        assert hasattr(self.signals, "cycle_started")

    def test_cycle_finished_signal(self):
        assert hasattr(self.signals, "cycle_finished")

    def test_service_started_signal(self):
        assert hasattr(self.signals, "service_started")

    def test_service_stopped_signal(self):
        assert hasattr(self.signals, "service_stopped")

    def test_log_message_signal(self):
        assert hasattr(self.signals, "log_message")

    def test_unknown_institution_signal(self):
        assert hasattr(self.signals, "unknown_institution")


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine._do_move — series_progress throttling
# ═══════════════════════════════════════════════════════════════════════════

class TestProgressThrottle:
    """pynetdicom yields a status per image; emitting series_progress for
    every image of a large series floods the GUI event queue and pins it
    at 100% CPU.  _do_move throttles emits to PROGRESS_EMIT_INTERVAL_S,
    but always emits the final (completed >= total) update."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.engine = TransferEngine(self.config, "ct")
        self.emits = []
        self.engine.signals.series_progress.connect(
            lambda uid, c, t: self.emits.append((c, t)))

    def _run_move(self, n_images, clock):
        """Drive _do_move with a c_move that fires one progress tick per
        image, advancing the patched clock by *clock* seconds per tick."""
        job = SeriesJob(study_uid="S1", series_uid="S1.1",
                        remote_count=n_images)

        def fake_c_move(study_uid, series_uid, progress_cb=None):
            for i in range(1, n_images + 1):
                progress_cb(i, n_images)
            return (True, n_images)

        ops = MagicMock()
        ops.c_move_series.side_effect = fake_c_move

        # Deterministic, monotonically advancing clock: each time.time()
        # call returns the next value, advancing by *clock* seconds.
        # _do_move calls time.time() once for t_start, once per progress
        # tick, and once at the end — generously oversized so it never
        # raises StopIteration.
        counter = {"n": 0}

        def fake_time():
            v = 1000.0 + counter["n"] * clock
            counter["n"] += 1
            return v

        with patch("core.transfer_engine.time.time",
                   side_effect=fake_time):
            self.engine._do_move(ops, job)

    def test_fast_ticks_are_throttled(self):
        """100 images arriving faster than the interval collapse to just
        a handful of emits (plus the guaranteed final one)."""
        # 0.01 s/image → 100 images in ~1 s; at 0.5 s interval that's
        # roughly 2-3 emits, not 100.
        self._run_move(100, clock=0.01)
        assert len(self.emits) <= 5, (
            f"expected throttled emits, got {len(self.emits)}")

    def test_final_image_always_emits(self):
        """The last update (completed >= total) is emitted even if it
        falls inside the throttle window."""
        self._run_move(100, clock=0.01)
        assert self.emits[-1] == (100, 100)

    def test_slow_ticks_each_emit(self):
        """When images arrive slower than the interval, every tick gets
        its own emit (no throttling penalty for slow transfers)."""
        # 1.0 s/image > 0.5 s interval → every tick emits.
        self._run_move(4, clock=1.0)
        assert len(self.emits) == 4


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — Institution Filter
# ═══════════════════════════════════════════════════════════════════════════

class TestInstitutionFilter:
    """Test _passes_institution_filter logic."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.engine = TransferEngine(self.config, "ct")

    def test_filter_disabled_always_passes(self):
        self.config.filter_groups_enabled = False
        assert self.engine._passes_institution_filter("Anything") is True

    def test_filter_enabled_no_active_groups_passes(self):
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = []
        assert self.engine._passes_institution_filter("Hospital Alpha") is True

    def test_known_institution_in_active_group_passes(self):
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A"]
        # Hospital Alpha is assigned to Group A
        assert self.engine._passes_institution_filter("Hospital Alpha") is True

    def test_known_institution_in_inactive_group_fails(self):
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A"]
        # Clinic Beta is assigned to Group B (not active)
        assert self.engine._passes_institution_filter("Clinic Beta") is False

    def test_unknown_institution_passes_and_emits_signal(self):
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A"]
        emitted = []
        self.engine.signals.unknown_institution.connect(
            lambda name: emitted.append(name))
        # "New Clinic" is not in assignments
        assert self.engine._passes_institution_filter("New Clinic") is True
        assert emitted == ["New Clinic"]

    def test_unknown_institution_emits_only_once(self):
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A"]
        emitted = []
        self.engine.signals.unknown_institution.connect(
            lambda name: emitted.append(name))
        self.engine._passes_institution_filter("New Clinic")
        self.engine._passes_institution_filter("New Clinic")  # second time
        assert len(emitted) == 1

    def test_empty_institution_name_passes(self):
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A"]
        # Empty institution name → passes (unassigned)
        assert self.engine._passes_institution_filter("") is True

    def test_unassigned_institution_with_empty_group_passes(self):
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A"]
        # "Unknown Clinic" is in assignments but has group=""
        assert self.engine._passes_institution_filter("Unknown Clinic") is True

    def test_multiple_active_groups(self):
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A", "Group B"]
        assert self.engine._passes_institution_filter("Hospital Alpha") is True
        assert self.engine._passes_institution_filter("Clinic Beta") is True


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — filter changes mid-cycle
# ═══════════════════════════════════════════════════════════════════════════

class TestFilterChangeMidCycle:
    """A job is filtered once when the queue is built.  If the user
    narrows the active groups while that cycle's transfers are still
    running, jobs already sitting in ``self._queue`` for a
    now-inactive group must not still go out — see
    ``_job_still_passes_filter`` and its use in ``_transfer_queue``."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.engine = TransferEngine(self.config, "ct")

    def _job(self, institution_name, remote_count=10):
        return SeriesJob(
            study_uid="S1", series_uid="SE1", patient_id="P1",
            patient_name="X", remote_count=remote_count,
            institution_name=institution_name)

    def test_job_still_passes_when_group_still_active(self):
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A"]
        job = self._job("Hospital Alpha")  # assigned to Group A
        assert self.engine._job_still_passes_filter(job) is True

    def test_job_fails_once_its_group_is_deactivated(self):
        self.config.filter_groups_enabled = True
        # Queued while Group B was active...
        job = self._job("Clinic Beta")  # assigned to Group B
        self.config.active_filter_groups = ["Group B"]
        assert self.engine._job_still_passes_filter(job) is True
        # ...then the user narrows the selection to Group A only.
        self.config.active_filter_groups = ["Group A"]
        assert self.engine._job_still_passes_filter(job) is False

    def test_small_series_exception_still_honored_on_recheck(self):
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A"]
        self.config.filter_allow_small_series = True
        self.config.filter_small_series_max = 20
        job = self._job("Clinic Beta", remote_count=5)  # Group B, inactive
        assert self.engine._job_still_passes_filter(job) is True

    def test_small_series_exception_does_not_cover_large_series(self):
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A"]
        self.config.filter_allow_small_series = True
        self.config.filter_small_series_max = 20
        job = self._job("Clinic Beta", remote_count=50)  # over the cap
        assert self.engine._job_still_passes_filter(job) is False

    def test_transfer_queue_skips_job_whose_group_was_deactivated(self):
        ops = MagicMock()
        ops.c_move_series.return_value = (True, 10)
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A", "Group B"]
        allowed = self._job("Hospital Alpha")
        stale = self._job("Clinic Beta")
        jobs = [allowed, stale]

        # The filter narrows to Group A only after the queue was built,
        # before _transfer_queue works through it.
        self.config.active_filter_groups = ["Group A"]
        moved = self.engine._transfer_queue(jobs, ops)

        assert stale.status == "skipped"
        assert allowed.status == "done"
        assert ops.c_move_series.call_count == 1
        assert moved == 10


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — lifecycle
# ═══════════════════════════════════════════════════════════════════════════

class TestTransferEngineLifecycle:

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.engine = TransferEngine(self.config, "ct")

    def test_initial_state(self):
        assert self.engine.is_running is False
        assert self.engine._queue == []

    def test_remote_key_stored(self):
        assert self.engine.remote_key == "ct"

    def test_start_sets_running(self):
        with patch.object(self.engine, '_service_loop'):
            self.engine.start(hours=3, max_images=0, sync_interval=60)
            # Thread starts, running should be True
            assert self.engine._running is True
            self.engine.stop()

    def test_start_twice_does_nothing(self):
        with patch.object(self.engine, '_service_loop'):
            self.engine._running = True
            self.engine.start(hours=3, max_images=0, sync_interval=60)
            # _thread should still be None (start early-returned)
            assert self.engine._thread is None

    def test_stop_sets_cancel(self):
        self.engine._cancel.clear()
        self.engine.stop()
        assert self.engine._cancel.is_set()

    def test_make_dicom_ops(self):
        ops = self.engine._make_dicom_ops()
        assert ops is not None

    def test_notified_institutions_starts_empty(self):
        assert self.engine._notified_institutions == set()


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — studies_queried signal
# ═══════════════════════════════════════════════════════════════════════════

class TestStudiesQueriedEmission:
    """studies_queried must carry institution_name resolved at series level,
    not the (often empty) study-level InstitutionName."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.config.filter_groups_enabled = False  # no filtering
        self.engine = TransferEngine(self.config, "ct")

    def _make_study_ds(self, study_uid, institution_name=""):
        """Fake DICOM study-level dataset (no InstitutionName)."""
        from datetime import datetime
        now = datetime.now()
        ds = MagicMock()
        ds.StudyInstanceUID = study_uid
        ds.StudyDate = now.strftime("%Y%m%d")
        ds.StudyTime = now.strftime("%H%M%S")
        ds.PatientName = "Doe^John"
        ds.PatientID = "P1"
        ds.StudyDescription = "CT Head"
        ds.InstitutionName = institution_name
        return ds

    def _make_series_ds(self, series_uid, institution_name="",
                        num_instances=10):
        """Fake DICOM series-level dataset."""
        ds = MagicMock()
        ds.SeriesInstanceUID = series_uid
        ds.SeriesDescription = "Axial"
        ds.Modality = "CT"
        ds.SeriesNumber = "1"
        ds.NumberOfSeriesRelatedInstances = num_instances
        ds.InstitutionName = institution_name
        return ds

    def test_institution_from_series_fallback(self):
        """When study-level InstitutionName is empty, the emitted dict
        must carry the institution resolved from the first series."""
        study_ds = self._make_study_ds("1.2.3", institution_name="")
        series_ds = self._make_series_ds("1.2.3.1",
                                         institution_name="Hospital Alpha")

        mock_ops = MagicMock()
        mock_ops.c_find_studies.return_value = [study_ds]
        mock_ops.c_find_series_checked.return_value = (True, [series_ds])
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        received = []
        self.engine.signals.studies_queried.connect(received.append)

        from datetime import datetime, timedelta
        cutoff = datetime.now() - timedelta(hours=1)
        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=mock_ops):
            self.engine._query_source(
                "20260401", cutoff, max_images=0, seen_series=set())

        assert len(received) == 1
        studies = received[0]
        assert len(studies) == 1
        assert studies[0]["institution_name"] == "Hospital Alpha"

    def test_institution_from_study_level_when_present(self):
        """When study-level InstitutionName IS present, it must be used."""
        study_ds = self._make_study_ds("1.2.3",
                                       institution_name="Clinic Beta")
        series_ds = self._make_series_ds("1.2.3.1",
                                         institution_name="Clinic Beta")

        mock_ops = MagicMock()
        mock_ops.c_find_studies.return_value = [study_ds]
        mock_ops.c_find_series_checked.return_value = (True, [series_ds])
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        received = []
        self.engine.signals.studies_queried.connect(received.append)

        from datetime import datetime, timedelta
        cutoff = datetime.now() - timedelta(hours=1)
        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=mock_ops):
            self.engine._query_source(
                "20260401", cutoff, max_images=0, seen_series=set())

        studies = received[0]
        assert studies[0]["institution_name"] == "Clinic Beta"

    def test_studies_queried_deduplicates_by_study_uid(self):
        """Multiple series from the same study must emit one entry."""
        study_ds = self._make_study_ds("1.2.3", institution_name="")
        series1 = self._make_series_ds("1.2.3.1",
                                       institution_name="Hospital Alpha")
        series2 = self._make_series_ds("1.2.3.2",
                                       institution_name="Hospital Alpha")

        mock_ops = MagicMock()
        mock_ops.c_find_studies.return_value = [study_ds]
        mock_ops.c_find_series_checked.return_value = (True, [series1, series2])
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        received = []
        self.engine.signals.studies_queried.connect(received.append)

        from datetime import datetime, timedelta
        cutoff = datetime.now() - timedelta(hours=1)
        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=mock_ops):
            self.engine._query_source(
                "20260401", cutoff, max_images=0, seen_series=set())

        studies = received[0]
        assert len(studies) == 1
        assert studies[0]["study_uid"] == "1.2.3"

    def test_filtered_out_studies_still_emitted(self):
        """Studies rejected by the institution filter must still appear
        in studies_queried — the signal counts all query results."""
        # Enable filtering: only Group A is active
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A"]
        self.config.filter_group_names = ["Group A", "Group B"]
        self.config.institution_assignments = {
            "Hospital Alpha": "Group A",
            "Clinic Beta": "Group B",  # Group B is NOT active → filtered
        }
        engine = TransferEngine(self.config, "ct")

        study_a = self._make_study_ds("1.1", institution_name="Hospital Alpha")
        study_b = self._make_study_ds("1.2", institution_name="Clinic Beta")
        series_a = self._make_series_ds("1.1.1",
                                        institution_name="Hospital Alpha")
        series_b = self._make_series_ds("1.2.1",
                                        institution_name="Clinic Beta")

        mock_ops = MagicMock()
        mock_ops.c_find_studies.return_value = [study_a, study_b]
        mock_ops.c_find_series_checked.side_effect = [
            (True, [series_a]), (True, [series_b])]
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        received = []
        engine.signals.studies_queried.connect(received.append)

        from datetime import datetime, timedelta
        cutoff = datetime.now() - timedelta(hours=1)
        with patch.object(engine, '_make_dicom_ops',
                          return_value=mock_ops):
            jobs = engine._query_source(
                "20260401", cutoff, max_images=0, seen_series=set())

        # Only Group A study should produce jobs
        assert all(j.institution_name == "Hospital Alpha" for j in jobs)
        # But BOTH studies must appear in the signal
        studies = received[0]
        uids = {s["study_uid"] for s in studies}
        assert "1.1" in uids
        assert "1.2" in uids
        institutions = {s["institution_name"] for s in studies}
        assert "Hospital Alpha" in institutions
        assert "Clinic Beta" in institutions

    def test_time_filtered_studies_still_emitted(self):
        """Studies outside the engine's time cutoff (but returned by the
        PACS query) must still appear in studies_queried — the dashboard
        applies its own 60-minute window."""
        from datetime import datetime, timedelta
        now = datetime.now()

        # recent study: inside cutoff
        recent = self._make_study_ds("1.1", institution_name="Hospital Alpha")
        # old study: outside cutoff (3 hours ago)
        old = MagicMock()
        old.StudyInstanceUID = "1.2"
        old.StudyDate = (now - timedelta(hours=3)).strftime("%Y%m%d")
        old.StudyTime = (now - timedelta(hours=3)).strftime("%H%M%S")
        old.PatientName = "Old^Patient"
        old.PatientID = "P2"
        old.StudyDescription = "Old CT"
        old.InstitutionName = "Clinic Beta"

        series_recent = self._make_series_ds(
            "1.1.1", institution_name="Hospital Alpha")

        mock_ops = MagicMock()
        # c_find_studies returns BOTH (PACS returns all for date range)
        mock_ops.c_find_studies.return_value = [recent, old]
        # series query only runs for the recent one (old filtered by time)
        mock_ops.c_find_series_checked.return_value = (True, [series_recent])
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        received = []
        self.engine.signals.studies_queried.connect(received.append)

        # cutoff = 1 hour ago → "old" study won't pass time filter
        cutoff = now - timedelta(hours=1)
        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=mock_ops):
            jobs = self.engine._query_source(
                "20260401", cutoff, max_images=0, seen_series=set())

        # Only the recent study should produce jobs
        assert len(jobs) == 1
        assert jobs[0].study_uid == "1.1"

        # But BOTH studies must appear in the signal
        studies = received[0]
        uids = {s["study_uid"] for s in studies}
        assert "1.1" in uids, "Recent study missing from signal"
        assert "1.2" in uids, "Time-filtered study missing from signal"


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — patient_studies_completed signal
# ═══════════════════════════════════════════════════════════════════════════

class TestPatientStudiesCompleted:
    """After the last series for a patient finishes (including priors),
    a patient_studies_completed signal must fire."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.config.filter_groups_enabled = False
        self.engine = TransferEngine(self.config, "ct")

    def test_signal_exists(self):
        assert hasattr(self.engine.signals, "patient_studies_completed")

    def test_fires_when_all_series_done(self):
        """Signal fires after the last series of a patient completes."""
        self.engine._queue = [
            SeriesJob(patient_id="P1", study_uid="S1", series_uid="1.1",
                      status="done", institution_name="Hospital Alpha"),
            SeriesJob(patient_id="P1", study_uid="S1", series_uid="1.2",
                      status="transferring", institution_name="Hospital Alpha"),
        ]
        received = []
        self.engine.signals.patient_studies_completed.connect(
            lambda pid, inst: received.append((pid, inst)))

        # Simulate the last series finishing
        self.engine._queue[1].status = "done"
        self.engine._check_patient_complete("P1")

        assert len(received) == 1
        assert received[0] == ("P1", "Hospital Alpha")

    def test_does_not_fire_while_series_pending(self):
        """Signal must NOT fire if any series is still queued/transferring."""
        self.engine._queue = [
            SeriesJob(patient_id="P1", study_uid="S1", series_uid="1.1",
                      status="done", institution_name="Hospital Alpha"),
            SeriesJob(patient_id="P1", study_uid="S1", series_uid="1.2",
                      status="queued", institution_name="Hospital Alpha"),
        ]
        received = []
        self.engine.signals.patient_studies_completed.connect(
            lambda pid, inst: received.append((pid, inst)))

        self.engine._check_patient_complete("P1")
        assert len(received) == 0

    def test_includes_prior_studies(self):
        """Prior studies (different study_uid, same patient) must all be
        done before the signal fires."""
        self.engine._queue = [
            SeriesJob(patient_id="P1", study_uid="S1", series_uid="1.1",
                      status="done", institution_name="Hospital Alpha"),
            SeriesJob(patient_id="P1", study_uid="S2", series_uid="2.1",
                      status="done",
                      study_description="[Prior] Old CT",
                      institution_name="Hospital Alpha"),
        ]
        received = []
        self.engine.signals.patient_studies_completed.connect(
            lambda pid, inst: received.append((pid, inst)))

        self.engine._check_patient_complete("P1")
        assert len(received) == 1

    def test_does_not_fire_twice_for_same_patient(self):
        """Signal must fire only once per patient per cycle."""
        self.engine._queue = [
            SeriesJob(patient_id="P1", study_uid="S1", series_uid="1.1",
                      status="done", institution_name="Hospital Alpha"),
        ]
        received = []
        self.engine.signals.patient_studies_completed.connect(
            lambda pid, inst: received.append((pid, inst)))

        self.engine._check_patient_complete("P1")
        self.engine._check_patient_complete("P1")
        assert len(received) == 1

    def test_error_series_does_not_block(self):
        """Errored series count as finished — don't block the signal."""
        self.engine._queue = [
            SeriesJob(patient_id="P1", study_uid="S1", series_uid="1.1",
                      status="done", institution_name="Hospital Alpha"),
            SeriesJob(patient_id="P1", study_uid="S1", series_uid="1.2",
                      status="error", institution_name="Hospital Alpha"),
        ]
        received = []
        self.engine.signals.patient_studies_completed.connect(
            lambda pid, inst: received.append((pid, inst)))

        self.engine._check_patient_complete("P1")
        assert len(received) == 1


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — study_completed re-emits when more images arrive
# ═══════════════════════════════════════════════════════════════════════════

class TestStudyCompletedReEmit:
    """``_check_study_complete`` must fire again when a later completion
    adds MORE THAN ``MIN_IMAGES_TO_REFRESH_COMPLETION`` new images (a
    late-arriving series, or a small series that crossed the threshold),
    so the Download Completions row's timestamp — and the Copy button
    behind it — advances to the latest image arrival.  A re-check with no
    new images, or with only a handful of straggler images (retries /
    re-sends), stays silent so it does not falsify the completion time."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp, tmp_path):
        self.config = populated_config
        self.config.filter_groups_enabled = False
        # Own SQLite file — some of these tests go through
        # _record_success, which persists to the transfer log.
        self.engine = TransferEngine(
            self.config, "ct",
            transfer_log=TransferLog(str(tmp_path / "transfer_log.sqlite")))

    def _received(self):
        received = []
        self.engine.signals.study_completed.connect(
            lambda uid, inst, full, images: received.append(images))
        return received

    def _arrived(self, study_uid: str, images: int) -> None:
        """Simulate *images* further images actually arriving for a study
        — what ``_record_success`` does with the count the PACS reported."""
        self.engine._study_images_transferred[study_uid] = (
            self.engine._study_images_transferred.get(study_uid, 0) + images)

    def test_reemits_when_more_images_arrive(self):
        """All series terminal at 100 images → emit.  Then a previously
        non-done series completes (total 150) → emit again."""
        self.engine._queue = [
            SeriesJob(study_uid="S1", series_uid="1.1", status="done",
                      transferred_images=100, remote_count=100),
            SeriesJob(study_uid="S1", series_uid="1.2", status="error",
                      transferred_images=0, remote_count=3),
        ]
        self._arrived("S1", 100)
        received = self._received()

        self.engine._check_study_complete("S1")
        assert received == [100]

        # Late series finally lands.
        self.engine._queue[1].status = "done"
        self.engine._queue[1].transferred_images = 50
        self._arrived("S1", 50)
        self.engine._check_study_complete("S1")
        assert received == [100, 150]

    def test_no_reemit_when_image_count_unchanged(self):
        """A second check with the same image count is a no-op."""
        self.engine._queue = [
            SeriesJob(study_uid="S1", series_uid="1.1", status="done",
                      transferred_images=100, remote_count=100),
        ]
        self._arrived("S1", 100)
        received = self._received()

        self.engine._check_study_complete("S1")
        self.engine._check_study_complete("S1")
        assert received == [100]

    def test_no_reemit_for_straggler_images(self):
        """A handful of late straggler images (≤ the threshold) must NOT
        re-fire — single-image retries / re-sends would otherwise move
        the completion time."""
        self.engine._queue = [
            SeriesJob(study_uid="S1", series_uid="1.1", status="done",
                      transferred_images=100, remote_count=100),
            SeriesJob(study_uid="S1", series_uid="1.2", status="error",
                      transferred_images=0, remote_count=3),
        ]
        self._arrived("S1", 100)
        received = self._received()

        self.engine._check_study_complete("S1")
        assert received == [100]

        # Exactly 5 more images land — at the threshold, NOT above it.
        self.engine._queue[1].status = "done"
        self.engine._queue[1].transferred_images = 5
        self._arrived("S1", 5)
        self.engine._check_study_complete("S1")
        assert received == [100], (
            "a straggler wave of 5 images (≤ threshold) must not re-fire")

    def test_reemits_when_new_wave_exceeds_threshold(self):
        """More than the threshold of new images re-fires."""
        self.engine._queue = [
            SeriesJob(study_uid="S1", series_uid="1.1", status="done",
                      transferred_images=100, remote_count=100),
            SeriesJob(study_uid="S1", series_uid="1.2", status="error",
                      transferred_images=0, remote_count=6),
        ]
        self._arrived("S1", 100)
        received = self._received()

        self.engine._check_study_complete("S1")
        assert received == [100]

        # 6 more images (> threshold of 5) → re-fire.
        self.engine._queue[1].status = "done"
        self.engine._queue[1].transferred_images = 6
        self._arrived("S1", 6)
        self.engine._check_study_complete("S1")
        assert received == [100, 106]

    def test_survives_cycle_start(self):
        """A fresh cycle must NOT reset the per-study memory: retrying the
        same stragglers cycle after cycle would otherwise refresh the
        completion timestamp for free."""
        self.engine._queue = [
            SeriesJob(study_uid="S1", series_uid="1.1", status="done",
                      transferred_images=100, remote_count=100),
        ]
        self._arrived("S1", 100)
        received = self._received()
        self.engine._check_study_complete("S1")
        assert received == [100]

        self.engine._completed_patients.clear()   # what a cycle DOES reset
        self.engine._check_study_complete("S1")
        assert received == [100], (
            "a new cycle must not re-fire a completion on its own")

    def test_retry_cycle_without_new_images_stays_silent(self):
        """The reported bug: a later cycle re-queues the study's missing
        series, the retry moves NOTHING, and the completion time jumped to
        "now" anyway.  Only the queue is rebuilt — no images arrive — so
        there must be no second emit."""
        self.engine._queue = [
            SeriesJob(study_uid="S1", series_uid="1.1", status="done",
                      transferred_images=400, remote_count=400),
            SeriesJob(study_uid="S1", series_uid="1.2", status="error",
                      transferred_images=0, remote_count=200),
        ]
        self._arrived("S1", 400)
        received = self._received()
        self.engine._check_study_complete("S1")
        assert received == [400]

        # Next cycle: only the still-missing series is queued, it is
        # retried, and it fails again (no _record_success → no arrivals).
        self.engine._queue = [
            SeriesJob(study_uid="S1", series_uid="1.2", status="error",
                      transferred_images=0, remote_count=200),
        ]
        self.engine._check_study_complete("S1")
        assert received == [400], (
            "a failed retry cycle must not advance the completion time")

    def test_success_reporting_zero_images_does_not_refresh(self):
        """A C-MOVE that answers "success" but moved zero sub-operations
        must not count as an arrival, even though the job's image count
        is rounded up to ``to_transfer`` for stats and display."""
        job = SeriesJob(study_uid="S1", series_uid="1.2",
                        remote_count=200, local_count=0)
        self.engine._queue = [job]
        self.engine._study_images_transferred["S1"] = 400
        self.engine._completed_studies["S1"] = 400
        received = self._received()

        self.engine._record_success(job, images=0, t_elapsed=1.0,
                                    to_transfer=200)

        assert job.transferred_images == 200, (
            "display/stats keep the optimistic rounding-up")
        assert self.engine._study_images_transferred["S1"] == 400, (
            "zero reported sub-operations must not count as arrivals")
        assert received == []

    def test_record_success_counts_reported_images(self):
        """Images the PACS really reported do count, and push the study
        over the refresh threshold."""
        job = SeriesJob(study_uid="S1", series_uid="1.2",
                        remote_count=60, local_count=0)
        self.engine._queue = [job]
        self.engine._study_images_transferred["S1"] = 400
        self.engine._completed_studies["S1"] = 400
        received = self._received()

        self.engine._record_success(job, images=60, t_elapsed=1.0,
                                    to_transfer=60)

        assert self.engine._study_images_transferred["S1"] == 460
        assert received == [60]


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — priors must respect institution filter
# ═══════════════════════════════════════════════════════════════════════════

class TestPriorsInstitutionFilter:
    """Prior studies must be filtered by institution group, just like
    current studies.  If a prior belongs to an institution in an inactive
    group, it must be skipped."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        # Group A active, Group B inactive
        self.config.filter_groups_enabled = True
        self.config.active_filter_groups = ["Group A"]
        self.config.institution_assignments = {
            "Hospital Alpha": "Group A",
            "Clinic Beta": "Group B",
        }
        self.config.prior_studies_count = 2
        self.config.prior_studies_same_modality = False
        self.config.filter_allow_small_series = False
        self.engine = TransferEngine(self.config, "ct")

    def _make_study_ds(self, study_uid, patient_id="P1",
                       study_date="20260401", study_time="120000",
                       institution_name="", modalities="CT"):
        ds = MagicMock()
        ds.StudyInstanceUID = study_uid
        ds.StudyDate = study_date
        ds.StudyTime = study_time
        ds.PatientName = "Doe^John"
        ds.PatientID = patient_id
        ds.StudyDescription = "CT Head"
        ds.InstitutionName = institution_name
        ds.ModalitiesInStudy = modalities
        return ds

    def _make_series_ds(self, series_uid, institution_name="",
                        num_instances=50):
        ds = MagicMock()
        ds.SeriesInstanceUID = series_uid
        ds.SeriesDescription = "Axial"
        ds.Modality = "CT"
        ds.SeriesNumber = "1"
        ds.NumberOfSeriesRelatedInstances = num_instances
        ds.InstitutionName = institution_name
        return ds

    def test_priors_from_inactive_group_are_skipped(self):
        """A prior study whose institution belongs to an inactive group
        must NOT be downloaded."""
        # Current study is at Hospital Alpha (active Group A)
        current = [self._make_study_ds(
            "1.1", institution_name="Hospital Alpha")]

        # Prior study is at Clinic Beta (inactive Group B)
        prior_ds = self._make_study_ds(
            "2.1", study_date="20260301",
            institution_name="Clinic Beta")
        prior_series = self._make_series_ds(
            "2.1.1", institution_name="Clinic Beta")

        mock_ops = MagicMock()
        # c_find_studies(patient_id=...) returns current + prior
        mock_ops.c_find_studies.return_value = [
            current[0], prior_ds]
        mock_ops.c_find_series_checked.return_value = (True, [prior_series])
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        jobs = self.engine._resolve_priors(
            mock_ops, current, seen_series=set(), max_images=0)

        assert len(jobs) == 0, (
            "Prior from inactive group should be skipped")

    def test_priors_from_active_group_are_downloaded(self):
        """A prior study whose institution belongs to an active group
        must be downloaded."""
        current = [self._make_study_ds(
            "1.1", institution_name="Hospital Alpha")]

        prior_ds = self._make_study_ds(
            "2.1", study_date="20260301",
            institution_name="Hospital Alpha")
        prior_series = self._make_series_ds(
            "2.1.1", institution_name="Hospital Alpha")

        mock_ops = MagicMock()
        mock_ops.c_find_studies.return_value = [
            current[0], prior_ds]
        mock_ops.c_find_series_checked.return_value = (True, [prior_series])
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        jobs = self.engine._resolve_priors(
            mock_ops, current, seen_series=set(), max_images=0)

        assert len(jobs) == 1
        assert jobs[0].series_uid == "2.1.1"

    def test_prior_jobs_are_marked_is_prior(self):
        """Every job built for a prior study must carry ``is_prior``
        so the queue ordering can keep priors behind current
        studies."""
        current = [self._make_study_ds(
            "1.1", institution_name="Hospital Alpha")]
        prior_ds = self._make_study_ds(
            "2.1", study_date="20260301",
            institution_name="Hospital Alpha")
        prior_series = self._make_series_ds(
            "2.1.1", institution_name="Hospital Alpha")

        mock_ops = MagicMock()
        mock_ops.c_find_studies.return_value = [current[0], prior_ds]
        mock_ops.c_find_series_checked.return_value = (True, [prior_series])
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        jobs = self.engine._resolve_priors(
            mock_ops, current, seen_series=set(), max_images=0)

        assert jobs and all(j.is_prior for j in jobs)

    def test_priors_from_unknown_institution_are_downloaded(self):
        """A prior study from an unknown (unassigned) institution should
        still be downloaded — same rule as current studies."""
        current = [self._make_study_ds(
            "1.1", institution_name="Hospital Alpha")]

        prior_ds = self._make_study_ds(
            "2.1", study_date="20260301",
            institution_name="Brand New Hospital")
        prior_series = self._make_series_ds(
            "2.1.1", institution_name="Brand New Hospital")

        mock_ops = MagicMock()
        mock_ops.c_find_studies.return_value = [
            current[0], prior_ds]
        mock_ops.c_find_series_checked.return_value = (True, [prior_series])
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        jobs = self.engine._resolve_priors(
            mock_ops, current, seen_series=set(), max_images=0)

        assert len(jobs) == 1, (
            "Unknown institution should be downloaded (same as current)")

    def test_priors_unfiltered_when_filtering_disabled(self):
        """With filtering disabled, all priors should be downloaded."""
        self.config.filter_groups_enabled = False

        current = [self._make_study_ds(
            "1.1", institution_name="Hospital Alpha")]

        prior_ds = self._make_study_ds(
            "2.1", study_date="20260301",
            institution_name="Clinic Beta")
        prior_series = self._make_series_ds(
            "2.1.1", institution_name="Clinic Beta")

        mock_ops = MagicMock()
        mock_ops.c_find_studies.return_value = [
            current[0], prior_ds]
        mock_ops.c_find_series_checked.return_value = (True, [prior_series])
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        jobs = self.engine._resolve_priors(
            mock_ops, current, seen_series=set(), max_images=0)

        assert len(jobs) == 1

    def _query(self, window, history, series):
        """Run a query cycle.  *series* maps study UID → series list."""
        from datetime import datetime
        ops = MagicMock()
        ops.c_find_studies.side_effect = (
            lambda study_date=None, patient_id=None:
            history if patient_id else window)
        ops.c_find_series_checked.side_effect = (
            lambda uid: (True, series[uid]))
        ops.c_find_local_series_checked.return_value = (True, [])
        return self.engine._query_source(
            "20260401-20260401", datetime(2026, 4, 1), 0, set(), ops)

    def test_no_priors_for_patient_whose_current_study_is_filtered(self):
        cur = self._make_study_ds("CUR", institution_name="Clinic Beta")
        for prior_inst in ("Hospital Alpha", ""):
            prior = self._make_study_ds("OLD", study_date="20250101",
                                        institution_name=prior_inst)
            assert self._query([cur], [cur, prior], {
                "CUR": [self._make_series_ds("C1")],
                "OLD": [self._make_series_ds("O1")]}) == []

    def test_one_admitted_study_is_enough_for_priors(self):
        """...and the filtered study in the window must not come back
        in as a prior."""
        blocked = self._make_study_ds("B", institution_name="Clinic Beta")
        ok = self._make_study_ds("OK", institution_name="Hospital Alpha")
        prior = self._make_study_ds("OLD", study_date="20250101",
                                    institution_name="Hospital Alpha")
        jobs = self._query([blocked, ok], [blocked, ok, prior], {
            "B": [self._make_series_ds("B1")],
            "OK": [self._make_series_ds("K1")],
            "OLD": [self._make_series_ds("O1")]})
        assert {j.study_uid for j in jobs} == {"OK", "OLD"}

    def test_prior_is_rechecked_against_changed_filter(self):
        cur = self._make_study_ds("CUR", institution_name="Hospital Alpha")
        prior = self._make_study_ds("OLD", study_date="20250101",
                                    institution_name="Hospital Alpha")
        jobs = self._query([cur], [cur, prior], {
            "CUR": [self._make_series_ds("C1")],
            "OLD": [self._make_series_ds("O1", num_instances=3)]})
        old = next(j for j in jobs if j.is_prior)
        assert old.institution_name == "Hospital Alpha"
        self.config.active_filter_groups = ["Group B"]
        assert self.engine._job_still_passes_filter(old) is False
        # Priors are never admitted via the small-series exception.
        self.config.filter_allow_small_series = True
        assert self.engine._job_still_passes_filter(old) is False

    def test_institution_found_beyond_first_series(self):
        """A nameless SR listed first must not bypass the filter."""
        cur = self._make_study_ds("CUR")
        assert self._query([cur], [cur], {"CUR": [
            self._make_series_ds("SR", ""),
            self._make_series_ds("CT", "Clinic Beta")]}) == []

    def test_gleamer_series_always_load_but_do_not_admit_the_study(self):
        """Listed first and in a filtered study: only the AI series
        loads, and it survives the pre-transfer recheck."""
        cur = self._make_study_ds("CUR")
        jobs = self._query([cur], [cur], {"CUR": [
            self._make_series_ds("AI", "Gleamer"),
            self._make_series_ds("CR", "Clinic Beta")]})
        assert [j.series_uid for j in jobs] == ["AI"]
        assert jobs[0].institution_name == "Clinic Beta"
        assert self.engine._job_still_passes_filter(jobs[0]) is True

    def test_gleamer_only_study_loads_even_if_its_group_is_inactive(self):
        self.config.institution_assignments["GLEAMER"] = "Group B"
        cur = self._make_study_ds("CUR")
        jobs = self._query([cur], [cur], {"CUR": [
            self._make_series_ds("AI", "GLEAMER")]})
        assert [j.series_uid for j in jobs] == ["AI"]
        assert self.engine._job_still_passes_filter(jobs[0]) is True

    def test_gleamer_series_of_a_filtered_prior_loads(self):
        cur = self._make_study_ds("CUR", institution_name="Hospital Alpha")
        prior = self._make_study_ds("OLD", study_date="20250101")
        jobs = self._query([cur], [cur, prior], {
            "CUR": [self._make_series_ds("C1")],
            "OLD": [self._make_series_ds("CR", "Clinic Beta"),
                    self._make_series_ds("AI", "GLEAMER")]})
        assert {j.series_uid for j in jobs} == {"C1", "AI"}


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — retry blacklist after 2 failed attempts
# ═══════════════════════════════════════════════════════════════════════════

class TestRetryBlacklist:
    """Small series (1-5 images) sometimes can't be retrieved from the
    source PACS. The engine re-queues them every sync cycle forever
    otherwise. After MAX_SERIES_TRANSFER_ATTEMPTS (3) failed C-MOVE
    attempts a series must be marked "unavailable": kept in the queue
    for visibility but never re-attempted."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp, tmp_path):
        from core.transfer_log import TransferLog
        self.config = populated_config
        self.config.filter_groups_enabled = False
        self.engine = TransferEngine(self.config, "ct")
        # Swap the engine's transfer log for one pointing at a tmp DB
        # so tests never touch the user's real log.
        self.engine._transfer_log.close()
        self.engine._transfer_log = TransferLog(
            str(tmp_path / "transfer_log.sqlite"))

    def _make_study_ds(self, study_uid="1.2.3"):
        from datetime import datetime
        now = datetime.now()
        ds = MagicMock()
        ds.StudyInstanceUID = study_uid
        ds.StudyDate = now.strftime("%Y%m%d")
        ds.StudyTime = now.strftime("%H%M%S")
        ds.PatientName = "Doe^John"
        ds.PatientID = "P1"
        ds.StudyDescription = "CT Head"
        ds.InstitutionName = "Hospital Alpha"
        ds.AccessionNumber = "ACC1"
        return ds

    def _make_series_ds(self, series_uid="1.2.3.1", num_instances=3):
        ds = MagicMock()
        ds.SeriesInstanceUID = series_uid
        ds.SeriesDescription = "Tiny localizer"
        ds.Modality = "CT"
        ds.SeriesNumber = "1"
        ds.NumberOfSeriesRelatedInstances = num_instances
        ds.InstitutionName = "Hospital Alpha"
        return ds

    def _make_local_series_ds(self, series_uid="1.2.3.1", count=3):
        """A SERIES-level result as the LOCAL PACS returns it — only the
        UID and the instance count, which is all the local inventory
        query asks for."""
        ds = MagicMock()
        ds.SeriesInstanceUID = series_uid
        ds.NumberOfSeriesRelatedInstances = count
        return ds

    def _mock_ops(self, study_ds, series_ds, c_move_success=False):
        ops = MagicMock()
        ops.c_find_studies.return_value = [study_ds]
        ops.c_find_series_checked.return_value = (True, [series_ds])
        ops.c_find_local_series_checked.return_value = (True, [])
        ops.c_move_series.return_value = (
            c_move_success,
            0 if not c_move_success
            else series_ds.NumberOfSeriesRelatedInstances)
        return ops

    def test_failing_transfer_records_failure_in_log(self):
        """A failed C-MOVE must call record_series_failure so the
        attempt count is persisted for the next cycle."""
        study = self._make_study_ds("1.2.3")
        series = self._make_series_ds("1.2.3.1")
        ops = self._mock_ops(study, series, c_move_success=False)

        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=ops):
            self.engine._run_one_cycle(hours=24, max_images=0)

        assert self.engine._transfer_log.get_series_failure_count(
            source_pacs="ct", series_uid="1.2.3.1") == 1

    def test_two_cycles_of_failure_increment_to_two(self):
        study = self._make_study_ds("1.2.3")
        series = self._make_series_ds("1.2.3.1")
        ops = self._mock_ops(study, series, c_move_success=False)

        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=ops):
            self.engine._run_one_cycle(hours=24, max_images=0)
            self.engine._run_one_cycle(hours=24, max_images=0)

        assert self.engine._transfer_log.get_series_failure_count(
            source_pacs="ct", series_uid="1.2.3.1") == 2

    def test_blacklisted_series_is_not_retried_on_fourth_cycle(self):
        """After 3 failures, a 4th cycle must NOT C-MOVE the same
        series — but it stays in the queue with status 'unavailable'
        so the user can see it could not be retrieved."""
        study = self._make_study_ds("1.2.3")
        series = self._make_series_ds("1.2.3.1")
        ops = self._mock_ops(study, series, c_move_success=False)

        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=ops):
            self.engine._run_one_cycle(hours=24, max_images=0)
            self.engine._run_one_cycle(hours=24, max_images=0)
            self.engine._run_one_cycle(hours=24, max_images=0)
            ops.c_move_series.reset_mock()
            self.engine._run_one_cycle(hours=24, max_images=0)

        assert ops.c_move_series.call_count == 0, (
            "blacklisted series must not be retried")
        # Still present, but flagged unavailable (not silently dropped).
        unavailable = [j for j in self.engine._queue
                       if j.series_uid == "1.2.3.1"]
        assert len(unavailable) == 1
        assert unavailable[0].status == "unavailable"

    def test_blacklist_does_not_affect_other_series(self):
        """A blacklisted series must not prevent healthy siblings in
        the same study from being transferred."""
        study = self._make_study_ds("1.2.3")
        bad = self._make_series_ds("1.2.3.bad", num_instances=3)
        good = self._make_series_ds("1.2.3.good", num_instances=300)

        ops = MagicMock()
        ops.c_find_studies.return_value = [study]
        ops.c_find_series_checked.return_value = (True, [bad, good])
        ops.c_find_local_series_checked.return_value = (True, [])

        def c_move_side_effect(study_uid, series_uid, progress_cb=None):
            if series_uid == "1.2.3.bad":
                return (False, 0)
            return (True, 300)
        ops.c_move_series.side_effect = c_move_side_effect

        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=ops):
            self.engine._run_one_cycle(hours=24, max_images=0)
            self.engine._run_one_cycle(hours=24, max_images=0)
            self.engine._run_one_cycle(hours=24, max_images=0)
            ops.c_move_series.reset_mock()
            self.engine._run_one_cycle(hours=24, max_images=0)

        attempted = [call.args[1]
                     for call in ops.c_move_series.call_args_list]
        assert "1.2.3.bad" not in attempted
        # The bad series stays visible as unavailable; the good one is
        # done.
        bad_jobs = [j for j in self.engine._queue
                    if j.series_uid == "1.2.3.bad"]
        assert len(bad_jobs) == 1
        assert bad_jobs[0].status == "unavailable"

    def test_arrival_at_the_local_pacs_clears_prior_failures(self):
        """A series that previously failed and then actually ARRIVES
        locally resets the failure counter, so a later failure isn't
        inherited.

        Two cycles, deliberately: the success itself proves nothing (see
        the next test) — it is the following cycle's local query, which
        now reports the images, that settles the verdict.
        """
        self.engine._transfer_log.record_series_failure(
            source_pacs="ct", series_uid="1.2.3.1")
        assert self.engine._transfer_log.get_series_failure_count(
            source_pacs="ct", series_uid="1.2.3.1") == 1

        study = self._make_study_ds("1.2.3")
        series = self._make_series_ds("1.2.3.1")
        ops = self._mock_ops(study, series, c_move_success=True)

        with patch("core.transfer_engine.LOCAL_IMPORT_GRACE_S", 0), \
                patch.object(self.engine, '_make_dicom_ops',
                             return_value=ops):
            self.engine._run_one_cycle(hours=24, max_images=0)
            # Second cycle: the local PACS now holds the series.
            ops.c_find_local_series_checked.return_value = (
                True, [self._make_local_series_ds("1.2.3.1", count=10)])
            self.engine._run_one_cycle(hours=24, max_images=0)

        assert self.engine._transfer_log.get_series_failure_count(
            source_pacs="ct", series_uid="1.2.3.1") == 0

    def test_success_without_local_arrival_counts_as_a_failed_attempt(self):
        """The regression this whole mechanism exists for.

        A series the local PACS silently discards — an OsiriX
        ROI/Annotation SR is the real-world case — is answered with
        SUCCESS by the source PACS on every C-MOVE while the local
        SERIES-level query keeps reporting nothing.  The old code
        cleared the failure streak on every such "success", so the
        series was re-fetched every cycle forever (measured: 625 pulls
        of one series in a single day).  Now each fruitless round trip
        counts, and the series retires as 'unavailable'.
        """
        study = self._make_study_ds("1.2.3")
        series = self._make_series_ds("1.2.3.1")
        # c_find_local_series keeps answering "nothing here" — the
        # default from _mock_ops — no matter how often the C-MOVE says
        # it succeeded.
        ops = self._mock_ops(study, series, c_move_success=True)

        # Grace period off so the cycles are not collapsed into one; it
        # delays this verdict, it does not change it.
        with patch("core.transfer_engine.LOCAL_IMPORT_GRACE_S", 0), \
                patch.object(self.engine, '_make_dicom_ops',
                             return_value=ops):
            for _ in range(MAX_SERIES_TRANSFER_ATTEMPTS + 1):
                self.engine._run_one_cycle(hours=24, max_images=0)

        assert self.engine._transfer_log.is_series_blacklisted(
            source_pacs="ct", series_uid="1.2.3.1",
            max_attempts=MAX_SERIES_TRANSFER_ATTEMPTS), (
            "a C-MOVE that reports success but never lands anything "
            "locally must eventually retire the series")
        # And the wasted round trips are bounded by the retry budget
        # instead of repeating once per cycle forever.
        assert (ops.c_move_series.call_count
                <= MAX_SERIES_TRANSFER_ATTEMPTS)

    def test_grace_period_holds_back_a_just_transferred_series(self):
        """A local PACS that imports asynchronously has not caught up
        one cycle later.  Re-pulling the series then is pure waste — on
        a live source with a 15-second interval it cost 12 304 seconds
        of re-transferred series larger than 100 images."""
        study = self._make_study_ds("1.2.3")
        series = self._make_series_ds("1.2.3.1")
        ops = self._mock_ops(study, series, c_move_success=True)

        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=ops):
            self.engine._run_one_cycle(hours=24, max_images=0)
            self.engine._run_one_cycle(hours=24, max_images=0)
            self.engine._run_one_cycle(hours=24, max_images=0)

        assert ops.c_move_series.call_count == 1, (
            "a series transferred seconds ago must not be pulled again "
            "before the local PACS has had a chance to import it")

    def test_grace_period_does_not_score_a_no_progress_attempt(self):
        """Held back is not the same as judged.  A series waiting to be
        imported must keep its full retry budget — otherwise a short
        sync interval alone would blacklist perfectly healthy series."""
        study = self._make_study_ds("1.2.3")
        series = self._make_series_ds("1.2.3.1")
        ops = self._mock_ops(study, series, c_move_success=True)

        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=ops):
            for _ in range(5):
                self.engine._run_one_cycle(hours=24, max_images=0)

        assert self.engine._transfer_log.get_series_failure_count(
            source_pacs="ct", series_uid="1.2.3.1") == 0

    def test_series_is_reconsidered_once_the_grace_period_lapses(self):
        study = self._make_study_ds("1.2.3")
        series = self._make_series_ds("1.2.3.1")
        ops = self._mock_ops(study, series, c_move_success=True)

        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=ops):
            self.engine._run_one_cycle(hours=24, max_images=0)
            # Age the armed attempt past the grace window.
            with patch("core.transfer_engine.LOCAL_IMPORT_GRACE_S", 0):
                self.engine._run_one_cycle(hours=24, max_images=0)

        assert ops.c_move_series.call_count == 2

    def test_preseeded_blacklist_skips_first_cycle(self):
        """If the DB already says this series has 3 failures from a
        previous app session, the very first cycle after restart must
        not re-transfer it — it shows up as 'unavailable' instead."""
        for _ in range(3):
            self.engine._transfer_log.record_series_failure(
                source_pacs="ct", series_uid="1.2.3.1")

        study = self._make_study_ds("1.2.3")
        series = self._make_series_ds("1.2.3.1")
        ops = self._mock_ops(study, series, c_move_success=False)

        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=ops):
            self.engine._run_one_cycle(hours=24, max_images=0)

        assert ops.c_move_series.call_count == 0
        jobs = [j for j in self.engine._queue
                if j.series_uid == "1.2.3.1"]
        assert len(jobs) == 1
        assert jobs[0].status == "unavailable"

    def test_study_with_blacklisted_series_still_reaches_fully_complete(self):
        """A study with one blacklisted and one healthy series must
        still emit study_completed(fully_complete=True). The
        blacklisted series is excluded from 'total remote series' —
        otherwise the live completions window would silently drop
        every study that ever contained a tiny-and-stuck series.

        Pinned to one worker: this asserts on a directly-connected
        signal, which only stays synchronous while the emit happens on
        the calling thread.  Parallel delivery is covered by
        TestParallelTransfers."""
        self.engine._parallel_transfers = 1
        study = self._make_study_ds("1.2.3")
        bad = self._make_series_ds("1.2.3.bad", num_instances=3)
        good = self._make_series_ds("1.2.3.good", num_instances=300)

        # Pre-blacklist "bad" so we can test the positive path in a
        # single cycle rather than orchestrating several cycles.
        for _ in range(3):
            self.engine._transfer_log.record_series_failure(
                source_pacs="ct", series_uid="1.2.3.bad")

        ops = MagicMock()
        ops.c_find_studies.return_value = [study]
        ops.c_find_series_checked.return_value = (True, [bad, good])
        ops.c_find_local_series_checked.return_value = (True, [])
        ops.c_move_series.return_value = (True, 300)

        received = []
        self.engine.signals.study_completed.connect(
            lambda uid, inst, full, images: received.append((uid, full)))

        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=ops):
            self.engine._run_one_cycle(hours=24, max_images=0)

        assert ("1.2.3", True) in received, (
            "study with a blacklisted series must still fire "
            "study_completed with fully_complete=True")


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — _fetch_local_series_counts must not silently swallow errors
# ═══════════════════════════════════════════════════════════════════════════

class TestFetchLocalSeriesCounts:
    """A failing local PACS query (timeout, AE rejection, network blip)
    must be logged, and must return ``None`` rather than an empty dict:
    an empty dict would make the engine think nothing is locally stored
    and re-download the whole study every cycle — wasting bandwidth
    (and re-triggering completion notifications) every time the local
    PACS is briefly busy, e.g. mid-import."""

    def test_returns_none_on_exception(self, caplog):
        ops = MagicMock()
        ops.c_find_local_series_checked.side_effect = RuntimeError("timeout")
        result = TransferEngine._fetch_local_series_counts(
            ops, study_uid="1.2.3")
        assert result is None

    def test_logs_warning_on_exception(self, caplog):
        import logging
        ops = MagicMock()
        ops.c_find_local_series_checked.side_effect = RuntimeError(
            "AE rejected association")
        with caplog.at_level(logging.WARNING, logger="dicom_sync"):
            TransferEngine._fetch_local_series_counts(
                ops, study_uid="1.2.3.4")
        assert any("Local PACS query failed" in rec.message
                   for rec in caplog.records), (
            "_fetch_local_series_counts must log a WARNING when the "
            "local query fails — otherwise re-downloads happen silently")
        # Study UID should appear in the log so the user can pinpoint
        # which study failed.
        assert any("1.2.3.4" in rec.message for rec in caplog.records)

    def test_returns_counts_on_success(self):
        ops = MagicMock()
        s1 = MagicMock()
        s1.SeriesInstanceUID = "1.2.3.1"
        s1.NumberOfSeriesRelatedInstances = 50
        s2 = MagicMock()
        s2.SeriesInstanceUID = "1.2.3.2"
        s2.NumberOfSeriesRelatedInstances = 100
        ops.c_find_local_series_checked.return_value = (True, [s1, s2])
        result = TransferEngine._fetch_local_series_counts(
            ops, study_uid="1.2.3")
        assert result == {"1.2.3.1": 50, "1.2.3.2": 100}

    def test_empty_but_complete_answer_means_nothing_local_yet(self):
        """The legitimate empty case must keep working — a study that
        genuinely has not arrived returns ``{}``, not ``None``, so its
        series get queued."""
        ops = MagicMock()
        ops.c_find_local_series_checked.return_value = (True, [])
        assert TransferEngine._fetch_local_series_counts(
            ops, study_uid="1.2.3") == {}

    def test_incomplete_answer_returns_none(self):
        """An endpoint with no Find presentation context — the built-in
        Storage SCP — establishes the association and then answers
        nothing.  That is NOT "nothing has arrived"; believing it
        re-downloads the whole time window every cycle."""
        ops = MagicMock()
        ops.c_find_local_series_checked.return_value = (False, [])
        assert TransferEngine._fetch_local_series_counts(
            ops, study_uid="1.2.3") is None

    def test_incomplete_answer_discards_partial_results(self):
        """A query that broke off mid-stream saw only part of the
        study.  Its partial counts would understate what is local and
        re-queue series that are already there."""
        ops = MagicMock()
        s1 = MagicMock()
        s1.SeriesInstanceUID = "1.2.3.1"
        s1.NumberOfSeriesRelatedInstances = 50
        ops.c_find_local_series_checked.return_value = (False, [s1])
        assert TransferEngine._fetch_local_series_counts(
            ops, study_uid="1.2.3") is None

    def test_logs_warning_on_incomplete_answer(self, caplog):
        import logging
        ops = MagicMock()
        ops.c_find_local_series_checked.return_value = (False, [])
        with caplog.at_level(logging.WARNING, logger="dicom_sync"):
            TransferEngine._fetch_local_series_counts(
                ops, study_uid="1.2.3.4")
        assert any("did not complete" in rec.message
                   for rec in caplog.records)
        assert any("1.2.3.4" in rec.message for rec in caplog.records)


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — a study is skipped for the cycle, not re-downloaded,
# when its local-availability check fails
# ═══════════════════════════════════════════════════════════════════════════

class TestSkipStudyOnLocalQueryFailure:
    """A local PACS that is briefly unreachable (busy importing, network
    blip) must not make the engine believe a study has nothing local
    yet.  Both the current-study and prior-study builders must return no
    jobs for that study this cycle rather than queue it as if empty
    locally — the next cycle re-queries once the local PACS recovers."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.config.filter_groups_enabled = False  # no filtering
        self.engine = TransferEngine(self.config, "ct")

    def _make_study_ds(self, study_uid):
        from datetime import datetime
        now = datetime.now()
        ds = MagicMock()
        ds.StudyInstanceUID = study_uid
        ds.StudyDate = now.strftime("%Y%m%d")
        ds.StudyTime = now.strftime("%H%M%S")
        ds.PatientName = "Doe^John"
        ds.PatientID = "P1"
        ds.StudyDescription = "CT Head"
        ds.InstitutionName = "Hospital Alpha"
        return ds

    def _make_series_ds(self, series_uid, num_instances=10):
        ds = MagicMock()
        ds.SeriesInstanceUID = series_uid
        ds.SeriesDescription = "Axial"
        ds.Modality = "CT"
        ds.SeriesNumber = "1"
        ds.NumberOfSeriesRelatedInstances = num_instances
        ds.InstitutionName = "Hospital Alpha"
        return ds

    def test_build_study_jobs_returns_none_jobs_on_local_query_failure(self):
        study_ds = self._make_study_ds("1.2.3")
        series_ds = self._make_series_ds("1.2.3.1")

        mock_ops = MagicMock()
        mock_ops.c_find_series_checked.return_value = (True, [series_ds])
        mock_ops.c_find_local_series_checked.side_effect = RuntimeError(
            "Association with kleditsch@10.0.0.1:11112 was not "
            "established (rejected or timed out)")

        jobs = self.engine._build_study_jobs(
            mock_ops, study_ds, seen_series=set(), max_images=0)

        assert jobs == []

    def test_build_study_jobs_queues_normally_once_local_query_recovers(self):
        """Same study, next cycle: local query succeeds and reports the
        series not yet present — it must be queued as usual."""
        study_ds = self._make_study_ds("1.2.3")
        series_ds = self._make_series_ds("1.2.3.1")

        mock_ops = MagicMock()
        mock_ops.c_find_series_checked.return_value = (True, [series_ds])
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        jobs = self.engine._build_study_jobs(
            mock_ops, study_ds, seen_series=set(), max_images=0)

        assert len(jobs) == 1
        assert jobs[0].series_uid == "1.2.3.1"

    def test_build_prior_jobs_returns_none_jobs_on_local_query_failure(self):
        ps = self._make_study_ds("1.2.3")
        series_ds = self._make_series_ds("1.2.3.1")

        mock_ops = MagicMock()
        mock_ops.c_find_series_checked.return_value = (True, [series_ds])
        mock_ops.c_find_local_series_checked.side_effect = RuntimeError("timeout")

        jobs = self.engine._build_prior_jobs_for_study(
            mock_ops, ps, pid="P1", seen_series=set(), max_images=0)

        assert jobs == []


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — one DicomOperations (AE) per cycle, not per series
# ═══════════════════════════════════════════════════════════════════════════

class TestSingleAEPerCycle:
    """The engine must reuse a single DicomOperations (= one pynetdicom AE)
    across all cycles.  Creating fresh AEs causes a segfault: the AE's
    reactor threads outlive the GC'd object and crash in mark_stacks."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp, tmp_path):
        from core.transfer_log import TransferLog
        self.config = populated_config
        self.config.filter_groups_enabled = False
        self.engine = TransferEngine(self.config, "ct")
        self.engine._transfer_log.close()
        self.engine._transfer_log = TransferLog(
            str(tmp_path / "transfer_log.sqlite"))

    def _make_study_ds(self):
        from datetime import datetime
        now = datetime.now()
        ds = MagicMock()
        ds.StudyInstanceUID = "1.2.3"
        ds.StudyDate = now.strftime("%Y%m%d")
        ds.StudyTime = now.strftime("%H%M%S")
        ds.PatientName = "Doe^John"
        ds.PatientID = "P1"
        ds.StudyDescription = "CT Head"
        ds.InstitutionName = "Hospital"
        ds.AccessionNumber = "ACC1"
        return ds

    def _make_series_ds(self, series_uid, num=100):
        ds = MagicMock()
        ds.SeriesInstanceUID = series_uid
        ds.SeriesDescription = "Axial"
        ds.Modality = "CT"
        ds.SeriesNumber = "1"
        ds.NumberOfSeriesRelatedInstances = num
        ds.InstitutionName = "Hospital"
        return ds

    def test_make_dicom_ops_called_once_across_cycles(self):
        """_make_dicom_ops must be called exactly once even across
        multiple cycles — the AE is reused for the engine's lifetime."""
        study = self._make_study_ds()
        s1 = self._make_series_ds("1.2.3.1")
        s2 = self._make_series_ds("1.2.3.2")
        s3 = self._make_series_ds("1.2.3.3")

        ops = MagicMock()
        ops.c_find_studies.return_value = [study]
        ops.c_find_series_checked.return_value = (True, [s1, s2, s3])
        ops.c_find_local_series_checked.return_value = (True, [])
        ops.c_move_series.return_value = (True, 100)

        # Grace period off: this test is about AE reuse across cycles,
        # and the freshly-transferred series would otherwise be held
        # back on the second one.
        with patch("core.transfer_engine.LOCAL_IMPORT_GRACE_S", 0), \
                patch.object(self.engine, '_make_dicom_ops',
                             return_value=ops) as mock_make:
            self.engine._run_one_cycle(hours=24, max_images=0)
            self.engine._run_one_cycle(hours=24, max_images=0)

        assert mock_make.call_count == 1, (
            f"_make_dicom_ops called {mock_make.call_count} times "
            f"but must be called exactly once — reactor threads from "
            f"GC'd AEs cause a segfault in mark_stacks")
        # All 3 series should have been transferred in each cycle
        assert ops.c_move_series.call_count == 6


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — per-study wall clock under interleaved queue order
# ═══════════════════════════════════════════════════════════════════════════

class TestConnectionLost:
    """When the PACS becomes unreachable mid-query or mid-download the
    engine must surface it once (connection_lost), keep the cycle from
    hammering a dead host, and recover (connection_restored) on the
    next successful association."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        # No priors so a successful query touches only c_find_studies.
        self.config.prior_studies_count = 0
        self.engine = TransferEngine(
            self.config, "ct", transfer_log=MagicMock())
        self.lost = []
        self.restored = []
        self.engine.signals.connection_lost.connect(
            lambda rk, d: self.lost.append((rk, d)))
        self.engine.signals.connection_restored.connect(
            self.restored.append)

    def _job(self, series_uid):
        return SeriesJob(
            study_uid="S1", series_uid=series_uid, patient_id="P1",
            patient_name="X", remote_count=10)

    def test_query_connection_loss_emits_once_and_returns_empty(self):
        ops = MagicMock()
        ops.c_find_studies.side_effect = PacsConnectionError("down")

        jobs = self.engine._query_and_build_queue(3, 0, ops)

        assert jobs == []
        assert self.lost == [("ct", "down")]
        assert self.engine._connection_lost_notified is True

    def test_repeated_query_loss_does_not_spam(self):
        ops = MagicMock()
        ops.c_find_studies.side_effect = PacsConnectionError("down")

        self.engine._query_and_build_queue(3, 0, ops)
        self.engine._query_and_build_queue(3, 0, ops)

        assert len(self.lost) == 1, (
            "only one popup per outage, not one per failed cycle")

    def test_successful_query_after_loss_emits_restored(self):
        ops = MagicMock()
        ops.c_find_studies.side_effect = PacsConnectionError("down")
        self.engine._query_and_build_queue(3, 0, ops)

        # PACS recovers: the query now succeeds (no studies).
        ops.c_find_studies.side_effect = None
        ops.c_find_studies.return_value = []
        self.engine._query_and_build_queue(3, 0, ops)

        assert self.restored == ["ct"]
        assert self.engine._connection_lost_notified is False

        # A later outage must notify again.
        ops.c_find_studies.side_effect = PacsConnectionError("down again")
        self.engine._query_and_build_queue(3, 0, ops)
        assert len(self.lost) == 2

    def test_transfer_queue_aborts_remaining_on_connection_loss(self):
        """Sequential path: exactly one series is attempted.

        Pinned to one worker so the "only the FIRST series pays the
        connect timeout" guarantee is stated precisely; the parallel
        equivalent (at most one wave) is asserted separately below."""
        self.engine._parallel_transfers = 1
        ops = MagicMock()
        ops.c_move_series.side_effect = PacsConnectionError("down")
        jobs = [self._job("S1.1"), self._job("S1.2"), self._job("S1.3")]

        moved = self.engine._transfer_queue(jobs, ops)

        assert moved == 0
        # Only the first series was attempted; the rest stay queued for
        # the next cycle instead of each burning the connect timeout.
        assert ops.c_move_series.call_count == 1
        assert jobs[0].status == "error"
        assert jobs[1].status == "queued"
        assert jobs[2].status == "queued"
        assert self.lost == [("ct", "down")]

    def test_parallel_transfer_queue_stops_after_the_first_wave(self):
        """Parallel path: the outage costs at most one wave of workers.

        Whichever series were already in flight fail, but nothing that
        was still queued behind them is started — otherwise a dead PACS
        would burn a connect timeout for the whole queue, which is the
        very thing the abort exists to prevent."""
        self.engine._parallel_transfers = 2
        ops = MagicMock()
        ops.c_move_series.side_effect = PacsConnectionError("down")
        jobs = [self._job(f"S1.{i}") for i in range(1, 9)]

        moved = self.engine._transfer_queue(jobs, ops)

        assert moved == 0
        assert ops.c_move_series.call_count <= 2, (
            "the abort must stop the queue after the in-flight wave")
        assert sum(j.status == "error" for j in jobs) <= 2
        # Everything not attempted is left for the next cycle.
        assert sum(j.status == "queued" for j in jobs) >= len(jobs) - 2

    def test_connection_lost_fires_once_across_parallel_workers(self, qapp):
        """One outage, one popup — even when several workers hit it.

        The latch is tested and set under a lock; without it each
        in-flight series raises its own connection_lost."""
        self.engine._parallel_transfers = 4
        ops = MagicMock()
        ops.c_move_series.side_effect = PacsConnectionError("down")
        jobs = [self._job(f"S1.{i}") for i in range(1, 5)]

        self.engine._transfer_queue(jobs, ops)
        # Emits from worker threads are queued; drain them.
        qapp.processEvents()

        assert len(self.lost) == 1, (
            f"expected exactly one connection_lost, got {self.lost}")


class TestStudyWallClock:
    """The study wall clock must count only the study's OWN series'
    transfer time.  The axial fast-lane interleaves series of
    different studies in the queue, so a first-start-to-last-end span
    would include other studies' downloads and corrupt the Download
    Duration column, img/min, and the SQLite study log."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.log = MagicMock()
        self.engine = TransferEngine(
            populated_config, "ct", transfer_log=self.log)

    def _job(self, study_uid, series_uid, patient_id="P1"):
        return SeriesJob(
            study_uid=study_uid, series_uid=series_uid,
            patient_id=patient_id, patient_name="X", remote_count=10)

    def test_wall_clock_excludes_interleaved_foreign_series(self):
        """Queue order A.1, B.1, A.2 (axial tier interleaving): A's
        wall clock is 10s + 5s, NOT the span that includes B's 99s."""
        a1 = self._job("A", "A.1", "P1")
        b1 = self._job("B", "B.1", "P2")
        a2 = self._job("A", "A.2", "P1")
        self.engine._queue = [a1, b1, a2]

        self.engine._record_success(
            a1, images=10, t_elapsed=10.0, to_transfer=10)
        self.engine._record_success(
            b1, images=10, t_elapsed=99.0, to_transfer=10)
        self.engine._record_success(
            a2, images=10, t_elapsed=5.0, to_transfer=10)

        assert self.engine.pop_study_wall_clock("A") == pytest.approx(15.0)
        assert self.engine.pop_study_wall_clock("B") == pytest.approx(99.0)

    def test_wall_clock_persisted_to_study_log(self):
        a1 = self._job("A", "A.1")
        b1 = self._job("B", "B.1", "P2")
        a2 = self._job("A", "A.2")
        self.engine._queue = [a1, b1, a2]
        self.engine._record_success(
            a1, images=10, t_elapsed=10.0, to_transfer=10)
        self.engine._record_success(
            b1, images=10, t_elapsed=99.0, to_transfer=10)
        self.engine._record_success(
            a2, images=10, t_elapsed=5.0, to_transfer=10)

        study_calls = {c.kwargs["study_uid"]: c.kwargs
                       for c in self.log.record_study.call_args_list}
        assert study_calls["A"]["wall_clock_seconds"] == pytest.approx(15.0)

    def test_failed_attempt_time_counts_toward_wall_clock(self):
        """Time spent on a failed C-MOVE of the study's own series
        still counts — the engine was busy with this study."""
        a1 = self._job("A", "A.1")
        a2 = self._job("A", "A.2")
        self.engine._queue = [a1, a2]

        self.engine._record_failure(a2, t_elapsed=7.0)
        self.engine._record_success(
            a1, images=10, t_elapsed=10.0, to_transfer=10)

        assert self.engine.pop_study_wall_clock("A") == pytest.approx(17.0)


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — priority series ordering
# ═══════════════════════════════════════════════════════════════════════════

class TestPrioritySeriesOrdering:
    """``_apply_priority_ordering`` reorders the per-cycle job list so
    studies whose series descriptions match a configured term float to
    the top, in the order the terms appear in
    ``PacsNode.priority_series_terms``."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.engine = TransferEngine(self.config, "ct")
        # Tests configure priority_series_terms directly per case so
        # they are independent of the default-population logic.
        self.config.remote_nodes["ct"].priority_series_terms = []

    def _make_job(self, study_uid, series_uid, series_description,
                  remote_count=100, is_prior=False, patient_id="PID"):
        return SeriesJob(
            study_uid=study_uid,
            series_uid=series_uid,
            series_description=series_description,
            patient_name="P",
            patient_id=patient_id,
            modality="CT",
            remote_count=remote_count,
            is_prior=is_prior,
        )

    def test_empty_priority_list_keeps_original_order(self):
        """Regression sentinel: with no terms configured and no axial
        series in the queue, ordering is a no-op."""
        self.config.remote_nodes["ct"].priority_series_terms = []
        jobs = [
            self._make_job("S1", "S1.1", "Coronal"),
            self._make_job("S2", "S2.1", "CCT brain"),
            self._make_job("S3", "S3.1", "Sagittal"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        assert [j.series_uid for j in out] == ["S1.1", "S2.1", "S3.1"]

    def test_study_with_matching_series_floats_above_unmatched(self):
        self.config.remote_nodes["ct"].priority_series_terms = [
            {"term": "cct", "is_regex": False},
        ]
        jobs = [
            self._make_job("S1", "S1.1", "Axial"),
            self._make_job("S2", "S2.1", "CCT brain"),
            self._make_job("S3", "S3.1", "Sagittal"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        # Matched study S2 comes first; the rest preserve order.
        assert [j.study_uid for j in out] == ["S2", "S1", "S3"]

    def test_priority_order_within_matched_studies(self):
        """``cct`` (index 0) outranks ``perfusion`` (index 5)."""
        self.config.remote_nodes["ct"].priority_series_terms = [
            {"term": "cct", "is_regex": False},
            {"term": "cta", "is_regex": False},
            {"term": "ct-a", "is_regex": False},
            {"term": "angio", "is_regex": False},
            {"term": "nevas", "is_regex": False},
            {"term": "perfusion", "is_regex": False},
        ]
        jobs = [
            self._make_job("S1", "S1.1", "Perfusion map"),
            self._make_job("S2", "S2.1", "Axial"),
            self._make_job("S3", "S3.1", "CCT brain"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        assert [j.study_uid for j in out] == ["S3", "S1", "S2"]

    def test_unmatched_studies_preserve_relative_order_at_end(self):
        self.config.remote_nodes["ct"].priority_series_terms = [
            {"term": "cct", "is_regex": False},
        ]
        jobs = [
            self._make_job("S1", "S1.1", "Axial"),
            self._make_job("S2", "S2.1", "Sagittal"),
            self._make_job("S3", "S3.1", "Coronal"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        # No matches → list returns unchanged.
        assert [j.study_uid for j in out] == ["S1", "S2", "S3"]

    def test_regex_entry_matches_when_is_regex_true(self):
        self.config.remote_nodes["ct"].priority_series_terms = [
            {"term": r"^CT[AP]\b", "is_regex": True},
        ]
        jobs = [
            self._make_job("S1", "S1.1", "Axial"),
            self._make_job("S2", "S2.1", "CTA Carotis"),   # match
            self._make_job("S3", "S3.1", "Some CTAxial"),  # no match (no boundary)
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        assert out[0].study_uid == "S2"

    def test_substring_match_is_case_insensitive(self):
        self.config.remote_nodes["ct"].priority_series_terms = [
            {"term": "ANGIO", "is_regex": False},
        ]
        jobs = [
            self._make_job("S1", "S1.1", "Axial"),
            self._make_job("S2", "S2.1", "carotid angio max"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        assert out[0].study_uid == "S2"

    def test_all_series_of_priority_study_stay_grouped_together(self):
        """One series of study X matches; the other two don't → all
        three still ride together at the top, contiguous."""
        self.config.remote_nodes["ct"].priority_series_terms = [
            {"term": "cct", "is_regex": False},
        ]
        jobs = [
            self._make_job("S0", "S0.1", "Axial"),       # unmatched
            self._make_job("SX", "SX.1", "Localizer"),   # study X, no match
            self._make_job("SX", "SX.2", "CCT brain"),   # study X, MATCH
            self._make_job("SX", "SX.3", "Bone window"), # study X, no match
            self._make_job("SY", "SY.1", "Coronal"),     # unmatched
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        # All three SX series come first; SX stays internally ordered.
        assert [j.series_uid for j in out[:3]] == [
            "SX.1", "SX.2", "SX.3"]
        # Unmatched studies follow in original order.
        assert [j.study_uid for j in out[3:]] == ["S0", "SY"]

    def test_prior_with_matching_term_stays_below_current_studies(self):
        """A Voruntersuchung whose series matches a priority term must
        NOT float above current studies — priors always download with
        lower priority than every current study."""
        self.config.remote_nodes["ct"].priority_series_terms = [
            {"term": "cct", "is_regex": False},
        ]
        jobs = [
            self._make_job("PR1", "PR1.1", "CCT brain",
                           is_prior=True),               # prior, MATCH
            self._make_job("S1", "S1.1", "Axial"),       # current, no match
            self._make_job("S2", "S2.1", "CCT brain"),   # current, MATCH
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        assert [j.study_uid for j in out] == ["S2", "S1", "PR1"], (
            "current studies must always precede priors; within the "
            "current block the priority term decides")

    def test_priority_terms_still_order_priors_among_themselves(self):
        """Within the prior block the configured term order applies
        again — the lowered priority only ranks priors as a group
        below current studies."""
        self.config.remote_nodes["ct"].priority_series_terms = [
            {"term": "cct", "is_regex": False},
        ]
        jobs = [
            self._make_job("PR1", "PR1.1", "Axial", is_prior=True),
            self._make_job("PR2", "PR2.1", "CCT brain", is_prior=True),
            self._make_job("S1", "S1.1", "Sagittal"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        assert [j.study_uid for j in out] == ["S1", "PR2", "PR1"]

    def test_axial_series_float_to_front_across_patients(self):
        """The first >10-image series of each study leads (across studies
        AND patients); the axial fast-lane then orders what remains."""
        self.config.remote_nodes["ct"].priority_series_terms = []
        jobs = [
            self._make_job("S1", "S1.1", "Topogramm", patient_id="P1"),
            self._make_job("S1", "S1.2", "Axial 3mm", patient_id="P1"),
            self._make_job("S2", "S2.1", "Sagittal", patient_id="P2"),
            self._make_job("S2", "S2.2", "AX T2", patient_id="P2"),
            self._make_job("S3", "S3.1", "Coronal", patient_id="P3"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        # first-substantial lane (one per study, original order) leads;
        # then the remaining axial series; then the rest.
        assert [j.series_uid for j in out] == [
            "S1.1", "S2.1", "S3.1", "S1.2", "S2.2"], (
            "each study's first >10-image series leads across patients, "
            "then the leftover axial series, then the rest")

    def test_axial_match_is_case_insensitive(self):
        self.config.remote_nodes["ct"].priority_series_terms = []
        jobs = [
            self._make_job("S1", "S1.1", "Coronal"),
            self._make_job("S2", "S2.1", "t2 AX kontrast"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        assert out[0].series_uid == "S2.1"

    def test_word_merely_containing_ax_is_not_prioritized(self):
        """"ax" only counts at a word start — "Thorax" (and e.g.
        "max") must NOT jump the queue."""
        self.config.remote_nodes["ct"].priority_series_terms = []
        jobs = [
            self._make_job("S1", "S1.1", "Coronal"),
            self._make_job("S2", "S2.1", "Thorax nativ"),
            self._make_job("S3", "S3.1", "Axial 3mm"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        assert [j.series_uid for j in out] == ["S3.1", "S1.1", "S2.1"], (
            "only the true axial series floats; Thorax keeps its "
            "original position")

    def test_axial_tier_is_subordinate_to_priority_terms(self):
        """A priority-term study (e.g. stroke CCT) keeps its whole
        block ahead of other patients; within that block its first
        >10-image series leads, then its axial series."""
        self.config.remote_nodes["ct"].priority_series_terms = [
            {"term": "cct", "is_regex": False},
        ]
        jobs = [
            self._make_job("S1", "S1.1", "Axial 3mm", patient_id="P1"),
            self._make_job("SX", "SX.1", "CCT brain", patient_id="P2"),
            self._make_job("SX", "SX.2", "CCT ax weich", patient_id="P2"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        # Whole priority block first; inside it SX.1 is the study's first
        # >10-image series so it leads, then its axial SX.2; the routine
        # patient's study trails.
        assert [j.series_uid for j in out] == ["SX.1", "SX.2", "S1.1"], (
            "the priority study's first substantial series first, then "
            "its axial series, then the routine patient's study")

    def test_axial_priors_stay_behind_current_studies(self):
        """The fast-lanes must not override the priors-last rule:
        a Voruntersuchung still waits for all current series."""
        self.config.remote_nodes["ct"].priority_series_terms = []
        jobs = [
            self._make_job("PR1", "PR1.1", "Axial alt", is_prior=True),
            self._make_job("S1", "S1.1", "Coronal"),
            self._make_job("S1", "S1.2", "Axial neu"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        # S1.1 is the study's first >10-image series → leads; S1.2 axial
        # next; the prior trails regardless of being axial.
        assert [j.series_uid for j in out] == ["S1.1", "S1.2", "PR1.1"]

    def test_engine_reads_from_its_own_remote_node(self):
        """The ``mri`` engine must NOT honour the ``ct`` engine's
        priority list — each engine reads its own PacsNode."""
        self.config.remote_nodes["ct"].priority_series_terms = [
            {"term": "cct", "is_regex": False},
        ]
        self.config.remote_nodes["mri"].priority_series_terms = []
        mri_engine = TransferEngine(self.config, "mri")
        jobs = [
            self._make_job("S1", "S1.1", "Axial"),
            self._make_job("S2", "S2.1", "CCT brain"),
        ]
        out = mri_engine._apply_priority_ordering(list(jobs))
        # No reordering on mri engine.
        assert [j.study_uid for j in out] == ["S1", "S2"]

    # ── First-substantial-series fast-lane ────────────────────────────

    def test_first_substantial_series_leads_across_patients(self):
        """Each study's first >10-image series is pulled before any
        other series of any patient."""
        self.config.remote_nodes["ct"].priority_series_terms = []
        jobs = [
            self._make_job("S1", "S1.1", "Localizer",
                           remote_count=5, patient_id="P1"),
            self._make_job("S1", "S1.2", "Coronal",
                           remote_count=200, patient_id="P1"),
            self._make_job("S2", "S2.1", "Sagittal",
                           remote_count=180, patient_id="P2"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        # S1.1 is too small (5 ≤ 10); S1.2 is S1's first substantial
        # series, S2.1 is S2's — both lead, then the small S1.1.
        assert [j.series_uid for j in out] == ["S1.2", "S2.1", "S1.1"]

    def test_only_first_substantial_series_per_study_leads(self):
        """Only ONE series per study joins the fast-lane — the first to
        clear the threshold, not every large series."""
        self.config.remote_nodes["ct"].priority_series_terms = []
        jobs = [
            self._make_job("S1", "S1.1", "Coronal",
                           remote_count=100, patient_id="P1"),
            self._make_job("S1", "S1.2", "Sagittal",
                           remote_count=100, patient_id="P1"),
            self._make_job("S2", "S2.1", "Coronal",
                           remote_count=100, patient_id="P2"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        # Lane = {S1.1, S2.1}; S1.2 is not in the lane and keeps its
        # original (post-lane) position.
        assert [j.series_uid for j in out] == ["S1.1", "S2.1", "S1.2"]

    def test_exactly_ten_images_does_not_qualify(self):
        """The threshold is strict (> 10), so a 10-image series is not
        substantial enough to lead."""
        self.config.remote_nodes["ct"].priority_series_terms = []
        jobs = [
            self._make_job("S1", "S1.1", "Coronal",
                           remote_count=10, patient_id="P1"),
            self._make_job("S1", "S1.2", "Sagittal",
                           remote_count=11, patient_id="P1"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        # S1.1 (=10) does not qualify; S1.2 (=11) is the first that does.
        assert [j.series_uid for j in out] == ["S1.2", "S1.1"]

    def test_study_with_only_small_series_keeps_order(self):
        """A study whose series are all ≤10 images contributes nothing
        to the fast-lane and keeps its original order."""
        self.config.remote_nodes["ct"].priority_series_terms = []
        jobs = [
            self._make_job("S1", "S1.1", "Localizer",
                           remote_count=3, patient_id="P1"),
            self._make_job("S1", "S1.2", "Scout",
                           remote_count=5, patient_id="P1"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        assert [j.series_uid for j in out] == ["S1.1", "S1.2"]

    def test_first_substantial_leads_priority_and_axial(self):
        """The first-substantial lane sits ABOVE the axial lane within a
        tier: a study's first big series leads even its own axial."""
        self.config.remote_nodes["ct"].priority_series_terms = []
        jobs = [
            self._make_job("S1", "S1.1", "Coronal",
                           remote_count=100, patient_id="P1"),
            self._make_job("S1", "S1.2", "Axial 3mm",
                           remote_count=100, patient_id="P1"),
        ]
        out = self.engine._apply_priority_ordering(list(jobs))
        # S1.1 is the first substantial series → leads, even though S1.2
        # is axial.
        assert [j.series_uid for j in out] == ["S1.1", "S1.2"]


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — truncated series C-FIND defers the completion verdict
# ═══════════════════════════════════════════════════════════════════════════

class TestIncompleteSeriesQuery:
    """A series C-FIND that broke off mid-stream yields a SHORT series
    list.  Building the queue from it and then declaring the study
    "fully complete" would sign off on series the PACS never
    enumerated — so the completion verdict is deferred to the next
    cycle, which re-queries the study."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.config.filter_groups_enabled = False
        self.config.prior_studies_count = 0
        self.engine = TransferEngine(self.config, "ct")

    def _study_ds(self, study_uid="S1", patient_id="P1"):
        from datetime import datetime
        now = datetime.now()
        ds = MagicMock()
        ds.StudyInstanceUID = study_uid
        ds.StudyDate = now.strftime("%Y%m%d")
        ds.StudyTime = now.strftime("%H%M%S")
        ds.PatientName = "Doe^John"
        ds.PatientID = patient_id
        ds.StudyDescription = "CT Head"
        ds.InstitutionName = "Hospital Alpha"
        return ds

    def _series_ds(self, series_uid="S1.1", num_instances=100):
        ds = MagicMock()
        ds.SeriesInstanceUID = series_uid
        ds.SeriesDescription = "Axial"
        ds.Modality = "CT"
        ds.SeriesNumber = "1"
        ds.NumberOfSeriesRelatedInstances = num_instances
        ds.InstitutionName = "Hospital Alpha"
        return ds

    def _query(self, complete: bool, series):
        from datetime import datetime, timedelta
        mock_ops = MagicMock()
        mock_ops.c_find_studies.return_value = [self._study_ds()]
        mock_ops.c_find_series_checked.return_value = (complete, series)
        mock_ops.c_find_local_series_checked.return_value = (True, [])
        cutoff = datetime.now() - timedelta(hours=1)
        # Drop the cached ops so each call gets THIS cycle's mock — the
        # engine reuses one DicomOperations for its whole lifetime.
        self.engine._dicom_ops = None
        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=mock_ops):
            return self.engine._query_source(
                "20260401", cutoff, max_images=0, seen_series=set())

    def test_complete_query_leaves_no_mark(self):
        jobs = self._query(True, [self._series_ds()])
        assert len(jobs) == 1
        assert self.engine._incomplete_series_queries == set()

    def test_truncated_query_marks_the_study(self):
        jobs = self._query(False, [self._series_ds()])
        # The partial results are still queued — what arrived is real
        # work, it just isn't the whole study.
        assert len(jobs) == 1
        assert self.engine._incomplete_series_queries == {"S1"}

    def test_marked_study_does_not_emit_study_completed(self):
        self._query(False, [self._series_ds()])
        with self.engine._queue_lock:
            self.engine._queue = [
                SeriesJob(study_uid="S1", series_uid="S1.1", status="done",
                          transferred_images=100, remote_count=100)]
        self.engine._study_images_transferred["S1"] = 100

        received = []
        self.engine.signals.study_completed.connect(
            lambda *a: received.append(a))
        self.engine._check_study_complete("S1")

        assert received == [], (
            "a study whose series query was truncated must not be "
            "declared complete from the partial list")
        assert "S1" not in self.engine._completed_studies, (
            "no completion mark either — the next cycle must decide")

    def test_next_complete_cycle_clears_the_mark_and_emits(self):
        self._query(False, [self._series_ds()])
        assert self.engine._incomplete_series_queries == {"S1"}

        # Next cycle: the series query succeeds.
        self._query(True, [self._series_ds()])
        assert self.engine._incomplete_series_queries == set()

        with self.engine._queue_lock:
            self.engine._queue = [
                SeriesJob(study_uid="S1", series_uid="S1.1", status="done",
                          transferred_images=100, remote_count=100)]
        self.engine._study_images_transferred["S1"] = 100
        received = []
        self.engine.signals.study_completed.connect(
            lambda *a: received.append(a))
        self.engine._check_study_complete("S1")

        assert len(received) == 1
        assert received[0][0] == "S1"
        assert received[0][2] is True

    def test_other_studies_are_unaffected(self):
        self.engine._incomplete_series_queries.add("S1")
        with self.engine._queue_lock:
            self.engine._queue = [
                SeriesJob(study_uid="S2", series_uid="S2.1", status="done",
                          transferred_images=10, remote_count=10)]
        received = []
        self.engine.signals.study_completed.connect(
            lambda *a: received.append(a))
        self.engine._check_study_complete("S2")
        assert len(received) == 1

    def test_prior_studies_are_marked_too(self):
        """Priors reach _check_study_complete the same way, so a
        truncated prior series query must defer as well."""
        self.config.prior_studies_count = 1
        self.config.prior_studies_same_modality = False
        prior = self._study_ds(study_uid="S0")
        mock_ops = MagicMock()
        mock_ops.c_find_studies.return_value = [prior]
        mock_ops.c_find_series_checked.return_value = (
            False, [self._series_ds("S0.1")])
        mock_ops.c_find_local_series_checked.return_value = (True, [])

        self.engine._build_prior_jobs_for_study(
            mock_ops, prior, "P1", seen_series=set(), max_images=0)

        assert self.engine._incomplete_series_queries == {"S0"}

    def test_connection_error_still_propagates(self):
        """PacsConnectionError must not be swallowed by the new path —
        the engine still needs its unreachable-PACS handling."""
        from datetime import datetime, timedelta
        mock_ops = MagicMock()
        mock_ops.c_find_studies.return_value = [self._study_ds()]
        mock_ops.c_find_series_checked.side_effect = PacsConnectionError(
            "down")
        cutoff = datetime.now() - timedelta(hours=1)
        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=mock_ops):
            with pytest.raises(PacsConnectionError):
                self.engine._query_source(
                    "20260401", cutoff, max_images=0, seen_series=set())


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — _query_source step helpers
# ═══════════════════════════════════════════════════════════════════════════

class TestQuerySourceHelpers:
    """The pieces extracted out of _query_source keep their exact
    behavior — including the deliberate quirks."""

    def _ds(self, uid, date="20260401", time_="120000", institution=""):
        ds = MagicMock()
        ds.StudyInstanceUID = uid
        ds.StudyDate = date
        ds.StudyTime = time_
        ds.InstitutionName = institution
        return ds

    def test_time_filter_keeps_studies_at_or_after_cutoff(self):
        from datetime import datetime
        cutoff = datetime(2026, 4, 1, 12, 0, 0)
        kept = TransferEngine._filter_studies_by_time(
            [self._ds("A", time_="115959"),
             self._ds("B", time_="120000"),
             self._ds("C", time_="120001")], cutoff)
        assert [getattr(s, 'StudyInstanceUID') for s in kept] == ["B", "C"]

    def test_time_filter_keeps_unparseable_timestamps(self):
        """Dropping a study because its PACS sent garbage would silently
        skip real work."""
        from datetime import datetime
        cutoff = datetime(2026, 4, 1, 12, 0, 0)
        kept = TransferEngine._filter_studies_by_time(
            [self._ds("A", date="", time_="")], cutoff)
        assert len(kept) == 1

    def test_metadata_seed_trims_time_and_dedups(self):
        meta = TransferEngine._seed_study_metadata([
            self._ds("A", time_="120000.500", institution=" Alpha "),
            self._ds("A", time_="130000"),
            self._ds("", time_="140000"),
        ])
        assert list(meta) == ["A"]
        assert meta["A"]["study_time"] == "120000"
        assert meta["A"]["institution_name"] == "Alpha"

    def test_metadata_seed_covers_time_filtered_studies(self, qapp,
                                                        populated_config):
        """Seeding runs on the RAW results, so the dashboard study rate
        sees studies the engine itself filtered out."""
        raw = [self._ds("A"), self._ds("B")]
        meta = TransferEngine._seed_study_metadata(raw)
        assert set(meta) == {"A", "B"}


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — series-level persistence helper
# ═══════════════════════════════════════════════════════════════════════════

class TestPersistSeriesRecord:
    """_persist_series_record mirrors _persist_study_record: both writes
    are best-effort and must never abort a transfer that already
    succeeded on the wire."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.log = MagicMock()
        self.engine = TransferEngine(self.config, "ct",
                                     transfer_log=self.log)
        self.job = SeriesJob(study_uid="S1", series_uid="S1.1",
                             patient_id="P1", modality="CT",
                             remote_count=100, local_count=0)

    def test_records_and_arms_the_local_progress_check(self):
        self.engine._persist_series_record(self.job, 100, 12.5)
        kwargs = self.log.record_series.call_args.kwargs
        assert kwargs["source_pacs"] == "ct"
        assert kwargs["series_uid"] == "S1.1"
        assert kwargs["image_count"] == 100
        assert kwargs["duration_seconds"] == 12.5
        # Arms with the PRE-transfer local count, which is what the next
        # cycle compares against to decide whether anything arrived.
        self.log.arm_local_progress_check.assert_called_once_with(
            source_pacs="ct", series_uid="S1.1", local_count=0)
        # A success on the wire is explicitly NOT a reason to wipe the
        # streak any more — only real local arrival is.
        self.log.clear_series_failures.assert_not_called()

    def test_arms_the_check_even_if_record_write_fails(self):
        import sqlite3
        self.log.record_series.side_effect = sqlite3.Error("disk full")
        self.engine._persist_series_record(self.job, 100, 1.0)
        self.log.arm_local_progress_check.assert_called_once()

    def test_sqlite_errors_do_not_abort_the_transfer(self):
        import sqlite3
        self.log.record_series.side_effect = sqlite3.Error("disk full")
        self.log.arm_local_progress_check.side_effect = sqlite3.Error(
            "locked")
        self.engine._queue = [self.job]
        received = []
        self.engine.signals.series_completed.connect(
            lambda uid, images: received.append((uid, images)))

        result = self.engine._record_success(
            self.job, images=100, t_elapsed=1.0, to_transfer=100)

        assert result == 100
        assert received == [("S1.1", 100)]

    def test_record_success_logs_the_rounded_up_count(self):
        """The log records what the series is worth, not what a possibly
        under-reporting SCP claimed — while the raw report is what feeds
        the arrival counter."""
        self.engine._queue = [self.job]
        self.engine._record_success(
            self.job, images=90, t_elapsed=1.0, to_transfer=100)
        assert self.log.record_series.call_args.kwargs["image_count"] == 100
        assert self.engine._study_images_transferred["S1"] == 90


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — bounded growth of the cross-cycle study history
# ═══════════════════════════════════════════════════════════════════════════

class TestStudyHistoryPruning:
    """``_completed_studies`` / ``_study_images_transferred`` must
    survive across cycles (that is what keeps retried stragglers from
    refreshing the completion timestamp), so they can only be bounded,
    never cleared."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.engine = TransferEngine(self.config, "ct")

    def _fill(self, n, start=0):
        for i in range(start, start + n):
            uid = f"S{i}"
            self.engine._completed_studies[uid] = i
            self.engine._study_images_transferred[uid] = i

    def test_no_eviction_below_the_cap(self):
        self._fill(10)
        self.engine._prune_study_history([])
        assert len(self.engine._completed_studies) == 10
        assert len(self.engine._study_images_transferred) == 10

    def test_evicts_least_recently_active_above_the_cap(self):
        self._fill(MAX_TRACKED_STUDIES + 5)
        self.engine._prune_study_history([])
        assert len(self.engine._completed_studies) == MAX_TRACKED_STUDIES
        # The five oldest entries went first.
        assert "S0" not in self.engine._completed_studies
        assert "S4" not in self.engine._completed_studies
        assert "S5" in self.engine._completed_studies

    def test_evicts_from_both_dicts_together(self):
        """Half-evicting would either fake a first completion or
        suppress every future refresh."""
        self._fill(MAX_TRACKED_STUDIES + 1)
        self.engine._prune_study_history([])
        assert "S0" not in self.engine._completed_studies
        assert "S0" not in self.engine._study_images_transferred

    def test_queued_studies_are_never_evicted(self):
        """Losing the mark of a study that can still complete this cycle
        would make its completion look like a FIRST completion and
        wrongly refresh its Download Completions timestamp."""
        self._fill(MAX_TRACKED_STUDIES + 10)
        self.engine._prune_study_history(["S0", "S1", "S0"])
        assert "S0" in self.engine._completed_studies
        assert "S1" in self.engine._completed_studies
        assert len(self.engine._completed_studies) == MAX_TRACKED_STUDIES

    def test_queue_activity_refreshes_recency(self):
        """A study that keeps showing up in the queue survives an
        arbitrary number of later studies; its long-idle peers go
        first."""
        self._fill(10)                                  # S0..S9, early
        self.engine._prune_study_history(["S0"])        # cycle N
        self._fill(MAX_TRACKED_STUDIES, start=100)      # later cycles
        self.engine._prune_study_history(["S0"])        # cycle N+1
        assert "S0" in self.engine._completed_studies
        assert "S1" not in self.engine._completed_studies, (
            "an idle old study is the one that goes")

    def test_cross_cycle_guarantee_survives_pruning(self):
        """End to end: a completed study that is re-queued next cycle
        keeps its history, so the retry stays silent."""
        job = SeriesJob(study_uid="S1", series_uid="S1.1", status="done",
                        transferred_images=100, remote_count=100)
        with self.engine._queue_lock:
            self.engine._queue = [job]
        self.engine._study_images_transferred["S1"] = 100
        received = []
        self.engine.signals.study_completed.connect(
            lambda *a: received.append(a))
        self.engine._check_study_complete("S1")
        assert len(received) == 1

        # Next cycle re-queues the same study; pruning runs with it
        # active and must not forget it.
        self.engine._prune_study_history(["S1"])
        self.engine._check_study_complete("S1")
        assert len(received) == 1, (
            "pruning must not turn a retry into a fresh completion")

    def test_run_one_cycle_prunes(self):
        self._fill(MAX_TRACKED_STUDIES + 3)
        with patch.object(self.engine, '_make_dicom_ops',
                          return_value=MagicMock()), \
             patch.object(self.engine, '_query_and_build_queue',
                          return_value=[]):
            assert self.engine._run_one_cycle(hours=3, max_images=0) == 0
        assert len(self.engine._completed_studies) == MAX_TRACKED_STUDIES


# ═══════════════════════════════════════════════════════════════════════════
# Incomplete series queries — deferral must be bounded
# ═══════════════════════════════════════════════════════════════════════════

class TestIncompleteQueryDeferral:
    """Deferring the completion verdict on a truncated series list is
    right for a blip, but a source that truncates every cycle would
    defer forever and the study would silently never reach Download
    Completions."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp, tmp_path):
        self.config = populated_config
        self.config.filter_groups_enabled = False
        self.engine = TransferEngine(
            self.config, "ct",
            transfer_log=TransferLog(str(tmp_path / "log.sqlite")))

    def test_complete_query_never_defers(self):
        self.engine._note_series_query_result("S1", True)
        assert self.engine._completion_deferred("S1") is False

    def test_first_truncation_defers(self):
        self.engine._note_series_query_result("S1", False)
        assert self.engine._completion_deferred("S1") is True

    def test_deferral_gives_up_after_the_limit(self):
        for _ in range(MAX_INCOMPLETE_QUERY_CYCLES):
            self.engine._note_series_query_result("S1", False)
        assert self.engine._completion_deferred("S1") is False, (
            "a persistently truncating source must not withhold the "
            "study indefinitely")

    def test_a_good_cycle_resets_the_streak(self):
        """Only CONSECUTIVE truncations count — an occasional blip must
        never accumulate towards the limit."""
        for _ in range(MAX_INCOMPLETE_QUERY_CYCLES - 1):
            self.engine._note_series_query_result("S1", False)
        self.engine._note_series_query_result("S1", True)
        self.engine._note_series_query_result("S1", False)
        assert self.engine._completion_deferred("S1") is True

    def test_streak_is_per_study(self):
        for _ in range(MAX_INCOMPLETE_QUERY_CYCLES):
            self.engine._note_series_query_result("S1", False)
        self.engine._note_series_query_result("S2", False)
        assert self.engine._completion_deferred("S1") is False
        assert self.engine._completion_deferred("S2") is True

    def test_check_study_complete_stays_silent_while_deferred(self):
        self.engine._queue = [
            SeriesJob(study_uid="S1", series_uid="1.1", status="done",
                      transferred_images=100, remote_count=100),
        ]
        self.engine._study_images_transferred["S1"] = 100
        received = []
        self.engine.signals.study_completed.connect(
            lambda uid, inst, full, imgs: received.append(imgs))

        self.engine._note_series_query_result("S1", False)
        self.engine._check_study_complete("S1")
        assert received == []

        # Two more truncated cycles → the deferral gives up and fires.
        self.engine._note_series_query_result("S1", False)
        self.engine._note_series_query_result("S1", False)
        self.engine._check_study_complete("S1")
        assert received == [100]

    def test_streak_is_pruned_with_the_other_study_history(self):
        for i in range(MAX_TRACKED_STUDIES + 20):
            self.engine._incomplete_query_streak[f"S{i}"] = 1
        self.engine._prune_study_history([])
        assert len(self.engine._incomplete_query_streak) == MAX_TRACKED_STUDIES


class TestServiceLoopCancelWait:
    """The inter-cycle wait blocks on the cancel event rather than
    polling it once a second — stop() must take effect immediately, and
    an idle engine must not wake ``sync_interval`` times per cycle."""

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.engine = TransferEngine(populated_config, "ct")

    def test_wait_is_used_for_the_inter_cycle_sleep(self):
        engine = self.engine
        calls = []

        class _SpyEvent(threading.Event):
            def wait(self, timeout=None):
                calls.append(timeout)
                self.set()             # end the loop after one cycle
                return True

        engine._cancel = _SpyEvent()
        with patch.object(engine, "_run_one_cycle", return_value=0):
            engine._service_loop(hours=1, max_images=0, sync_interval=42)
        assert calls == [42], (
            f"expected one wait(42) for the inter-cycle sleep, got {calls}")

    def test_no_per_second_sleeping(self):
        """The old loop called time.sleep(1) ``sync_interval`` times."""
        engine = self.engine
        engine._cancel = threading.Event()

        def one_cycle(*_a, **_kw):
            engine._cancel.set()
            return 0

        with patch.object(engine, "_run_one_cycle", side_effect=one_cycle), \
                patch("core.transfer_engine.time.sleep") as sleep:
            engine._service_loop(hours=1, max_images=0, sync_interval=30)
        sleep.assert_not_called()


# ═══════════════════════════════════════════════════════════════════════════
# TransferEngine — parallel transfers
#
# One C-MOVE at a time leaves most of the link idle (measured: 23 Mbit/s
# of payload on a line carrying 69 Mbit/s over a single TCP stream at the
# same latency, with the receive queues never backing up).  These tests
# pin the behaviour that recovers it: the queue really is worked
# concurrently, the worker count is per source and configurable, and the
# bookkeeping the workers share stays correct under concurrency.
# ═══════════════════════════════════════════════════════════════════════════

class TestParallelTransfers:

    @pytest.fixture(autouse=True)
    def _setup(self, populated_config, qapp):
        self.config = populated_config
        self.config.prior_studies_count = 0
        self.engine = TransferEngine(
            self.config, "ct", transfer_log=MagicMock())

    def _job(self, series_uid, study_uid="S1", images=10):
        return SeriesJob(
            study_uid=study_uid, series_uid=series_uid, patient_id="P1",
            patient_name="X", remote_count=images)

    @staticmethod
    def _concurrency_tracking_ops(hold_s=0.05):
        """A DicomOperations mock whose C-MOVE records how many calls
        were in flight at once."""
        state = {"now": 0, "peak": 0}
        lock = threading.Lock()

        def c_move(*_a, **_kw):
            with lock:
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
            time.sleep(hold_s)
            with lock:
                state["now"] -= 1
            return True, 10

        ops = MagicMock()
        ops.c_move_series.side_effect = c_move
        return ops, state

    def test_the_queue_is_worked_concurrently(self):
        """Three workers must have three series in flight at once."""
        self.engine._parallel_transfers = 3
        ops, state = self._concurrency_tracking_ops()
        jobs = [self._job(f"S1.{i}") for i in range(6)]

        self.engine._transfer_queue(jobs, ops)

        assert state["peak"] == 3, (
            f"expected 3 concurrent transfers, peaked at {state['peak']}")
        assert all(j.status == "done" for j in jobs)

    def test_one_worker_never_overlaps(self):
        """parallel_transfers=1 keeps the strictly sequential path."""
        self.engine._parallel_transfers = 1
        ops, state = self._concurrency_tracking_ops(hold_s=0.01)
        jobs = [self._job(f"S1.{i}") for i in range(4)]

        self.engine._transfer_queue(jobs, ops)

        assert state["peak"] == 1, (
            "one worker must never run two C-MOVEs at once")

    def test_workers_never_exceed_the_queue_length(self):
        """A 2-job queue with 5 workers uses 2, not 5 — no idle threads
        and no pool larger than the work."""
        self.engine._parallel_transfers = 5
        ops, state = self._concurrency_tracking_ops()
        jobs = [self._job(f"S1.{i}") for i in range(2)]

        self.engine._transfer_queue(jobs, ops)

        assert state["peak"] <= 2

    def test_every_series_is_transferred_exactly_once(self):
        """Concurrency must not drop or duplicate work."""
        self.engine._parallel_transfers = 4
        seen = []
        lock = threading.Lock()

        def c_move(_study, series_uid, **_kw):
            with lock:
                seen.append(series_uid)
            return True, 10

        ops = MagicMock()
        ops.c_move_series.side_effect = c_move
        jobs = [self._job(f"S1.{i}") for i in range(25)]

        self.engine._transfer_queue(jobs, ops)

        assert sorted(seen) == sorted(j.series_uid for j in jobs)

    def test_total_images_is_summed_across_workers(self):
        self.engine._parallel_transfers = 3
        ops = MagicMock()
        ops.c_move_series.return_value = (True, 10)
        jobs = [self._job(f"S1.{i}", images=10) for i in range(6)]

        assert self.engine._transfer_queue(jobs, ops) == 60

    def test_stats_survive_concurrent_completion(self):
        """TransferStats is fed from every worker; nothing may be lost."""
        self.engine._parallel_transfers = 4
        ops = MagicMock()
        ops.c_move_series.return_value = (True, 10)
        jobs = [self._job(f"S1.{i}", images=10) for i in range(20)]

        self.engine._transfer_queue(jobs, ops)

        assert self.engine.stats.completed_count == 20
        assert self.engine.stats.total_images == 200

    def test_study_completes_once_when_its_series_finish_together(self, qapp):
        """Several series of one study landing at the same moment must
        still produce a single study_completed emit — the completion
        check is read-modify-write and runs on the workers."""
        self.engine._parallel_transfers = 4
        completions = []
        self.engine.signals.study_completed.connect(
            lambda uid, inst, full, images: completions.append(uid))

        ops = MagicMock()
        ops.c_move_series.return_value = (True, 10)
        jobs = [self._job(f"S1.{i}", study_uid="S1") for i in range(4)]
        # _check_study_complete reads the engine queue, not the local list.
        self.engine._queue = jobs

        self.engine._transfer_queue(jobs, ops)
        qapp.processEvents()

        assert completions.count("S1") == 1, (
            f"expected one study_completed for S1, got {completions}")

    def test_queue_snapshots_are_built_and_emitted_under_the_record_lock(
            self):
        """The GUI applies queue_updated payloads in the order they were
        POSTED.  If a worker could build its snapshot, lose the CPU to a
        sibling that records its own series and posts a newer snapshot,
        and only then post, the GUI would end the cycle showing the
        sibling still "Transferring..." -- the older payload lands last.

        Holding ``_record_lock`` across build-and-post rules that out,
        because the done/error transitions take the same lock: a
        snapshot posted later was also built later, and saw everything
        the earlier one saw.  Asserted deterministically by probing the
        lock from a second thread at every emit -- it must be held every
        time, whatever the scheduling."""
        self.engine._parallel_transfers = 3
        ops = MagicMock()
        ops.c_move_series.return_value = (True, 10)
        jobs = [self._job(f"S1.{i}") for i in range(6)]
        lock_was_free = []

        def probe_lock(_payload):
            seen = []

            def _try_from_another_thread():
                got = self.engine._record_lock.acquire(blocking=False)
                if got:
                    self.engine._record_lock.release()
                seen.append(got)

            t = threading.Thread(target=_try_from_another_thread)
            t.start()
            t.join()
            lock_was_free.append(seen[0])

        self.engine.signals = MagicMock()
        self.engine.signals.queue_updated.emit.side_effect = probe_lock

        self.engine._transfer_queue(jobs, ops)

        assert len(lock_was_free) == len(jobs)
        assert not any(lock_was_free), (
            "queue_updated was emitted without _record_lock held")

    def test_a_skipped_job_does_not_stop_the_others(self):
        """A mid-queue filter rejection must not cost the rest of the
        queue its transfer."""
        self.engine._parallel_transfers = 3
        ops = MagicMock()
        ops.c_move_series.return_value = (True, 10)
        jobs = [self._job(f"S1.{i}") for i in range(4)]

        def only_the_odd_ones(job):
            return job.series_uid != "S1.1"

        with patch.object(self.engine, "_job_still_passes_filter",
                          side_effect=only_the_odd_ones):
            self.engine._transfer_queue(jobs, ops)

        assert jobs[1].status == "skipped"
        assert [j.status for j in jobs if j is not jobs[1]] == ["done"] * 3

    def test_cancel_stops_the_remaining_workers(self):
        self.engine._parallel_transfers = 2
        self.engine._cancel.set()
        ops = MagicMock()
        jobs = [self._job(f"S1.{i}") for i in range(5)]

        assert self.engine._transfer_queue(jobs, ops) == 0
        ops.c_move_series.assert_not_called()

    # ── the worker count itself ──────────────────────────────────────

    def test_start_takes_the_worker_count_from_the_node(self):
        self.config.remote_nodes["ct"].parallel_transfers = 6
        with patch.object(self.engine, "_service_loop"):
            self.engine.start(hours=1, max_images=0, sync_interval=30)
        assert self.engine._parallel_transfers == 6
        self.engine.stop()

    def test_an_explicit_worker_count_beats_the_node(self):
        self.config.remote_nodes["ct"].parallel_transfers = 6
        with patch.object(self.engine, "_service_loop"):
            self.engine.start(hours=1, max_images=0, sync_interval=30,
                              parallel_transfers=2)
        assert self.engine._parallel_transfers == 2
        self.engine.stop()

    def test_an_out_of_range_worker_count_is_clamped(self):
        """A hand-edited config must not spawn 500 associations."""
        with patch.object(self.engine, "_service_loop"):
            self.engine.start(hours=1, max_images=0, sync_interval=30,
                              parallel_transfers=500)
        assert self.engine._parallel_transfers == MAX_PARALLEL_TRANSFERS
        self.engine.stop()

    def test_a_removed_source_falls_back_to_the_default(self):
        """start() must not blow up when the node is already gone."""
        del self.config.remote_nodes["ct"]
        with patch.object(self.engine, "_service_loop"):
            self.engine.start(hours=1, max_images=0, sync_interval=30)
        assert self.engine._parallel_transfers == DEFAULT_PARALLEL_TRANSFERS
        self.engine.stop()
