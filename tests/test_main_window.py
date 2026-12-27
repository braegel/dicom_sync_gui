"""
Tests for gui.main_window — MainWindow menu, per-source service lifecycle, signal wiring.
"""

from unittest.mock import MagicMock, patch, PropertyMock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from gui.main_window import MainWindow
from core.config import AppConfig, PacsNode
from core.transfer_engine import TransferEngine


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — initialization
# ═══════════════════════════════════════════════════════════════════════════

class TestMainWindowInit:

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)
        self.config = populated_config

    def test_window_title(self):
        assert self.win.windowTitle() == "DICOM Sync"

    def test_has_tab_widget(self):
        assert self.win.tab_widget is not None

    def test_has_dashboards(self):
        assert len(self.win.dashboards) == 2  # ct and mri
        assert "ct" in self.win.dashboards
        assert "mri" in self.win.dashboards

    def test_has_log_window(self):
        assert self.win.log_window is not None

    def test_engines_starts_empty(self):
        assert self.win.engines == {}

    def test_storage_scps_starts_empty(self):
        assert self.win.storage_scps == {}

    def test_statusbar_ready(self):
        assert "Ready" in self.win.statusBar().currentMessage()

    def test_tab_count_matches_remotes(self):
        assert self.win.tab_widget.count() == 2

    def test_completions_window_uses_config_language(
            self, populated_config, qapp):
        """MainWindow must pass config.language into the
        LiveCompletionsWindow so the Copy button produces localized
        clipboard text."""
        populated_config.language = "de"
        win = MainWindow(populated_config)
        assert win.completions_window._language == "de"

    def test_study_completed_live_passes_image_count(self):
        """_on_study_completed_live must forward the image count that
        arrived WITH the study_completed signal to add_completion, so
        the Images and img/min columns can be populated.

        The engine already summed it when it decided the study was
        complete; re-deriving it here could only ever disagree with the
        count the engine actually acted on."""
        engine = MagicMock()
        engine.queue_snapshot.return_value = [
            MagicMock(study_uid="S1", status="done",
                      transferred_images=200, patient_name="A",
                      study_description="CT", study_time="080000",
                      institution_name="H"),
            MagicMock(study_uid="S1", status="done",
                      transferred_images=250, patient_name="A",
                      study_description="CT", study_time="080000",
                      institution_name="H"),
            MagicMock(study_uid="S2", status="done",
                      transferred_images=999, patient_name="B",
                      study_description="MR", study_time="090000",
                      institution_name="H"),
        ]
        engine.pop_study_wall_clock.return_value = 30.0

        with patch.object(
                self.win.completions_window, "add_completion") as mock_add:
            self.win._on_study_completed_live(engine, "S1", True, 450)

        mock_add.assert_called_once()
        kwargs = mock_add.call_args.kwargs
        assert kwargs["image_count"] == 450, (
            "image_count must be the count the engine emitted")
        assert kwargs["download_duration_seconds"] == 30.0

    def test_study_completed_live_forwards_threshold_below_min_images(self):
        """Studies whose total downloaded image count is below
        MIN_IMAGES_FOR_COMPLETIONS_ENTRY (10) must pass the threshold
        through to ``add_completion`` — the LiveCompletionsWindow
        applies the cutoff against the cumulative running total so
        late-arriving second-wave images can still create the row."""
        engine = MagicMock()
        engine.queue_snapshot.return_value = [
            MagicMock(study_uid="S1", status="done",
                      transferred_images=5, patient_name="A",
                      study_description="CT", study_time="080000",
                      institution_name="H"),
            MagicMock(study_uid="S1", status="done",
                      transferred_images=4, patient_name="A",
                      study_description="CT", study_time="080000",
                      institution_name="H"),
        ]
        engine.pop_study_wall_clock.return_value = 12.0

        with patch.object(
                self.win.completions_window, "add_completion") as mock_add:
            self.win._on_study_completed_live(engine, "S1", True, 9)

        mock_add.assert_called_once()
        kwargs = mock_add.call_args.kwargs
        assert kwargs["image_count"] == 9
        assert kwargs["min_images_threshold"] == 10

    def test_study_completed_live_forwards_threshold_just_below(self):
        """Boundary: 9 downloaded images forward the cutoff so the
        window can decide based on the cumulative count."""
        engine = MagicMock()
        engine.queue_snapshot.return_value = [
            MagicMock(study_uid="S1", status="done",
                      transferred_images=9, patient_name="A",
                      study_description="CT", study_time="080000",
                      institution_name="H"),
        ]
        engine.pop_study_wall_clock.return_value = 5.0

        with patch.object(
                self.win.completions_window, "add_completion") as mock_add:
            self.win._on_study_completed_live(engine, "S1", True, 9)

        mock_add.assert_called_once()
        kwargs = mock_add.call_args.kwargs
        assert kwargs["image_count"] == 9
        assert kwargs["min_images_threshold"] == 10

    def test_study_completed_live_includes_entry_at_threshold(self):
        """Boundary: exactly 10 downloaded images must appear."""
        engine = MagicMock()
        engine.queue_snapshot.return_value = [
            MagicMock(study_uid="S1", status="done",
                      transferred_images=10, patient_name="A",
                      study_description="CT", study_time="080000",
                      institution_name="H"),
        ]
        engine.pop_study_wall_clock.return_value = 5.0

        with patch.object(
                self.win.completions_window, "add_completion") as mock_add:
            self.win._on_study_completed_live(engine, "S1", True, 10)

        mock_add.assert_called_once()
        kwargs = mock_add.call_args.kwargs
        assert kwargs["image_count"] == 10

    def test_study_completed_live_passes_study_uid(self):
        """_on_study_completed_live must forward the study_uid to
        add_completion so the completions window can aggregate later
        emits for the same study into a single row."""
        engine = MagicMock()
        engine.queue_snapshot.return_value = [
            MagicMock(study_uid="S1", status="done",
                      transferred_images=100, patient_name="A",
                      study_description="CT", study_time="080000",
                      institution_name="H"),
        ]
        engine.pop_study_wall_clock.return_value = 12.0

        with patch.object(
                self.win.completions_window, "add_completion") as mock_add:
            self.win._on_study_completed_live(engine, "S1", True, 100)

        mock_add.assert_called_once()
        assert mock_add.call_args.kwargs["study_uid"] == "S1"

    def test_study_completed_live_passes_source(self):
        """_on_study_completed_live must forward the source-PACS key to
        add_completion so the completions window can separate delay /
        duration statistics per source."""
        engine = MagicMock()
        engine.queue_snapshot.return_value = [
            MagicMock(study_uid="S1", status="done",
                      transferred_images=100, patient_name="A",
                      study_description="CT", study_time="080000",
                      institution_name="H"),
        ]
        engine.pop_study_wall_clock.return_value = 12.0

        with patch.object(
                self.win.completions_window, "add_completion") as mock_add:
            self.win._on_study_completed_live(
                engine, "S1", True, 100, source="PACS-Nord")

        mock_add.assert_called_once()
        assert mock_add.call_args.kwargs["source"] == "PACS-Nord"

    def test_connect_engine_signals_forwards_remote_key_as_source(self):
        """The study_completed lambda wired in _connect_engine_signals
        is the single point where the source-PACS key reaches the
        completions window — pin that it actually passes
        ``source=remote_key`` (the parameter defaults to "", so losing
        it would regress silently)."""
        engine = MagicMock()
        dashboard = MagicMock()
        self.win._connect_engine_signals("PACS-Nord", engine, dashboard)

        with patch.object(self.win, "_on_study_completed_live") as live:
            for call in engine.signals.study_completed.connect \
                    .call_args_list:
                call.args[0]("UID1", "Inst", True, 42)

        live.assert_called_once_with(engine, "UID1", True, 42,
                                     source="PACS-Nord")

    def test_min_images_for_completions_entry_is_ten(self):
        """The threshold constant for Download Completions filtering
        must be exposed and equal 10.  Pinning it here so the value
        is not silently changed without updating the spec."""
        from gui.main_window import MIN_IMAGES_FOR_COMPLETIONS_ENTRY
        assert MIN_IMAGES_FOR_COMPLETIONS_ENTRY == 10

    def test_update_completions_progress_aggregates_engines(self):
        """_update_completions_progress must sum pending images and
        transfer rates across all running engines and forward them
        to the completions window's ETE countdown."""
        import time as _time
        from core.transfer_engine import SeriesJob, TransferStats

        now = _time.time()

        eng1 = MagicMock()
        eng1.is_running = True
        eng1.queue_snapshot.return_value = [
            SeriesJob(series_uid="1", remote_count=200,
                      local_count=0, status="queued"),
            SeriesJob(series_uid="2", remote_count=100,
                      local_count=100, status="done"),
        ]
        eng1.stats = TransferStats()
        eng1.stats.start_time = now - 60  # 60 s ago
        eng1.stats.total_images = 100     # → 100 img/min raw

        eng2 = MagicMock()
        eng2.is_running = True
        eng2.queue_snapshot.return_value = [
            SeriesJob(series_uid="3", remote_count=300,
                      local_count=0, status="queued"),
        ]
        eng2.stats = TransferStats()
        eng2.stats.start_time = now - 60
        eng2.stats.total_images = 200     # → 200 img/min raw

        self.win.engines = {"ct": eng1, "mri": eng2}

        with patch.object(
                self.win.completions_window,
                "update_transfer_progress") as mock_up:
            self.win._update_completions_progress()

        mock_up.assert_called_once()
        args = mock_up.call_args
        pending = args[0][0] if args[0] else args[1]["pending_images"]
        ipm = args[0][1] if len(args[0]) > 1 else args[1]["images_per_minute"]
        assert pending == 500, (
            "200 (eng1 queued) + 300 (eng2 queued) = 500 pending")
        # Raw rate: eng1 100/min + eng2 200/min ≈ 300/min
        assert 290 < ipm < 310, (
            f"aggregate raw rate should be ~300 img/min, got {ipm}")


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — no sources placeholder
# ═══════════════════════════════════════════════════════════════════════════

class TestMainWindowNoSources:

    @pytest.fixture(autouse=True)
    def _create(self, default_config, qapp):
        self.win = MainWindow(default_config)

    def test_placeholder_tab_shown(self):
        assert self.win.tab_widget.count() == 1
        assert "No Sources" in self.win.tab_widget.tabText(0)

    def test_dashboards_empty(self):
        assert len(self.win.dashboards) == 0


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — menu structure
# ═══════════════════════════════════════════════════════════════════════════

class TestMainWindowMenu:

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)

    def test_settings_menu_exists(self):
        menubar = self.win.menuBar()
        menus = [a.text() for a in menubar.actions()]
        assert "Settings" in menus

    def test_view_menu_exists(self):
        menubar = self.win.menuBar()
        menus = [a.text() for a in menubar.actions()]
        assert "View" in menus

    def test_tools_menu_exists(self):
        menubar = self.win.menuBar()
        menus = [a.text() for a in menubar.actions()]
        assert "Tools" in menus

    def test_settings_menu_has_pacs_config(self):
        menubar = self.win.menuBar()
        for action in menubar.actions():
            if action.text() == "Settings":
                menu = action.menu()
                texts = [a.text() for a in menu.actions()]
                assert "PACS Configuration..." in texts
                return
        pytest.fail("Settings menu not found")

    def test_settings_menu_has_filter_groups(self):
        menubar = self.win.menuBar()
        for action in menubar.actions():
            if action.text() == "Settings":
                menu = action.menu()
                texts = [a.text() for a in menu.actions()]
                assert "Manage Filter Groups..." in texts
                return
        pytest.fail("Settings menu not found")

    def test_settings_menu_has_quit(self):
        menubar = self.win.menuBar()
        for action in menubar.actions():
            if action.text() == "Settings":
                menu = action.menu()
                texts = [a.text() for a in menu.actions()]
                assert "Quit" in texts
                return
        pytest.fail("Settings menu not found")

    def test_view_menu_has_log(self):
        menubar = self.win.menuBar()
        for action in menubar.actions():
            if action.text() == "View":
                menu = action.menu()
                texts = [a.text() for a in menu.actions()]
                assert "Show Log Window" in texts
                return
        pytest.fail("View menu not found")

    def test_tools_menu_has_echo(self):
        menubar = self.win.menuBar()
        for action in menubar.actions():
            if action.text() == "Tools":
                menu = action.menu()
                texts = [a.text() for a in menu.actions()]
                assert "C-ECHO Test..." in texts
                return
        pytest.fail("Tools menu not found")


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — per-source service start/stop
# ═══════════════════════════════════════════════════════════════════════════

class TestMainWindowService:

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)
        self.config = populated_config

    @patch.object(MainWindow, '_ensure_storage_scp_for',
                  lambda self, rk: self._start_engine(rk, self._pending_start_params.pop(rk, {})))
    @patch("gui.main_window.TransferEngine")
    def test_start_creates_engine_for_source(self, MockEngine):
        mock_engine = MagicMock()
        mock_engine.signals = MagicMock()
        MockEngine.return_value = mock_engine

        self.win._on_start_service(
            "ct", {"hours": 6, "max_images": 500, "sync_interval": 120})

        MockEngine.assert_called_once_with(
            self.config, "ct", transfer_log=self.win._transfer_log)
        # parallel_transfers is absent from these params (a dict built
        # before the setting existed), so None goes through and the
        # engine falls back to the node's own value.
        mock_engine.start.assert_called_once_with(
            hours=6, max_images=500, sync_interval=120,
            selection_mode=False, parallel_transfers=None)

    @patch.object(MainWindow, '_ensure_storage_scp_for',
                  lambda self, rk: self._start_engine(rk, self._pending_start_params.pop(rk, {})))
    @patch("gui.main_window.TransferEngine")
    def test_start_passes_parallel_transfers_through(self, MockEngine):
        """The dashboard's per-source worker count reaches the engine."""
        mock_engine = MagicMock()
        mock_engine.signals = MagicMock()
        MockEngine.return_value = mock_engine

        self.win._on_start_service(
            "ct", {"hours": 6, "max_images": 500, "sync_interval": 120,
                   "parallel_transfers": 5})

        mock_engine.start.assert_called_once_with(
            hours=6, max_images=500, sync_interval=120,
            selection_mode=False, parallel_transfers=5)

    @patch.object(MainWindow, '_ensure_storage_scp_for')
    @patch("gui.main_window.TransferEngine")
    def test_start_calls_ensure_scp_for_source(self, MockEngine, mock_scp):
        mock_engine = MagicMock()
        mock_engine.signals = MagicMock()
        MockEngine.return_value = mock_engine

        self.win._on_start_service(
            "ct", {"hours": 3, "max_images": 0, "sync_interval": 60})

        mock_scp.assert_called_once_with("ct")

    @patch.object(MainWindow, '_ensure_storage_scp_for',
                  lambda self, rk: self._start_engine(rk, self._pending_start_params.pop(rk, {})))
    @patch("gui.main_window.TransferEngine")
    def test_start_connects_signals(self, MockEngine):
        mock_engine = MagicMock()
        mock_signals = MagicMock()
        mock_engine.signals = mock_signals
        MockEngine.return_value = mock_engine

        self.win._on_start_service(
            "ct", {"hours": 3, "max_images": 0, "sync_interval": 60})

        # queue_updated: dashboard + ETE countdown = 2 connections
        assert mock_signals.queue_updated.connect.call_count == 2
        # stats_updated: dashboard + ETE countdown = 2 connections
        assert mock_signals.stats_updated.connect.call_count == 2
        mock_signals.series_started.connect.assert_called_once()
        mock_signals.service_stopped.connect.assert_called_once()
        mock_signals.unknown_institution.connect.assert_called_once()

    def test_stop_without_engine(self):
        # Should not crash
        self.win._on_stop_service("ct")

    def test_stop_with_running_engine(self):
        mock_engine = MagicMock()
        mock_engine.is_running = True
        self.win.engines["ct"] = mock_engine
        self.win._on_stop_service("ct")
        mock_engine.stop.assert_called_once()

    def test_on_service_stopped_updates_dashboard(self):
        self.win._on_service_stopped("ct")
        assert self.win.dashboards["ct"].btn_start.isEnabled()
        assert "stopped" in self.win.statusBar().currentMessage().lower()

    def test_on_service_stopped_prunes_engine(self):
        """A stopped engine must be removed from window.engines so
        stale TransferEngine objects (with connected signal lambdas)
        don't accumulate over restart cycles."""
        mock_engine = MagicMock()
        mock_engine.is_running = False  # engine has wound down
        self.win.engines["ct"] = mock_engine

        self.win._on_service_stopped("ct", mock_engine)

        assert "ct" not in self.win.engines

    def test_on_service_stopped_prunes_without_emitter(self):
        """Direct calls without an emitter reference (engine=None)
        still prune whatever non-running engine is registered."""
        mock_engine = MagicMock()
        mock_engine.is_running = False
        self.win.engines["ct"] = mock_engine

        self.win._on_service_stopped("ct")

        assert "ct" not in self.win.engines

    def test_on_service_stopped_keeps_running_engine(self):
        """A late stopped-signal from a STALE engine must not evict a
        newer engine already registered (and running) under the same
        key — e.g. after a quick stop/start cycle."""
        old_engine = MagicMock()
        old_engine.is_running = False
        new_engine = MagicMock()
        new_engine.is_running = True
        self.win.engines["ct"] = new_engine

        self.win._on_service_stopped("ct", old_engine)

        assert self.win.engines["ct"] is new_engine

    def test_on_service_stopped_keeps_engine_still_running(self):
        """If the registered engine still reports is_running (signal
        raced ahead of the flag), it must not be pruned — closeEvent's
        any_running/join logic still needs it."""
        mock_engine = MagicMock()
        mock_engine.is_running = True
        self.win.engines["ct"] = mock_engine

        self.win._on_service_stopped("ct", mock_engine)

        assert self.win.engines["ct"] is mock_engine

    def test_start_invalid_key_does_nothing(self):
        # Should not crash
        self.win._on_start_service(
            "nonexistent", {"hours": 3, "max_images": 0, "sync_interval": 60})


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — settings dialog
# ═══════════════════════════════════════════════════════════════════════════

class TestMainWindowSettings:

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)

    @patch("gui.main_window.QMessageBox.information")
    def test_open_settings_blocked_when_running(self, mock_info):
        mock_engine = MagicMock()
        mock_engine.is_running = True
        self.win.engines["ct"] = mock_engine
        self.win._open_settings()
        mock_info.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — log window
# ═══════════════════════════════════════════════════════════════════════════

class TestMainWindowLog:

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)

    def test_log_appends_to_window(self):
        # ``_log`` routes through a Qt.QueuedConnection signal so the
        # append happens on the next event-loop iteration; pump
        # events so the assertion sees the result.
        self.win._log("Test message")
        QApplication.processEvents()
        text = self.win.log_window.log_text.toPlainText()
        assert "Test message" in text

    def test_log_has_timestamp(self):
        self.win._log("Timestamped message")
        QApplication.processEvents()
        text = self.win.log_window.log_text.toPlainText()
        # Should contain HH:MM:SS pattern
        assert "]" in text and "[" in text

    def test_show_log_window(self):
        self.win._show_log_window()
        assert self.win.log_window.isVisible()


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — unknown institution handling
# ═══════════════════════════════════════════════════════════════════════════

class TestMainWindowUnknownInstitution:

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)

    @staticmethod
    def _finished_handler(mock_popup):
        """Return the slot that ``_on_unknown_institution`` connected
        to the popup's ``finished`` signal."""
        return mock_popup.finished.connect.call_args[0][0]

    @patch("gui.main_window.UnknownInstitutionPopup")
    def test_popup_created_with_correct_args(self, MockPopup):
        mock_popup = MagicMock()
        MockPopup.return_value = mock_popup

        self.win._on_unknown_institution("New Hospital")
        MockPopup.assert_called_once_with(
            "New Hospital",
            self.win.config.filter_group_names,
            self.win,
        )

    @patch("gui.main_window.UnknownInstitutionPopup")
    def test_popup_is_non_modal(self, MockPopup):
        """The popup must be shown with show(), never exec() — a modal
        exec() spins a nested event loop inside an engine signal slot
        while engines keep emitting."""
        mock_popup = MagicMock()
        MockPopup.return_value = mock_popup

        self.win._on_unknown_institution("New Hospital")

        mock_popup.show.assert_called_once()
        mock_popup.exec.assert_not_called()
        # The assignment is deferred to the finished handler.
        mock_popup.finished.connect.assert_called_once()

    @patch("gui.main_window.UnknownInstitutionPopup")
    def test_assignment_saved_on_accept(self, MockPopup):
        mock_popup = MagicMock()
        mock_popup.assigned_group = "Group A"
        MockPopup.return_value = mock_popup

        self.win._on_unknown_institution("Brand New Hospital")
        # Simulate the user clicking OK: the dialog emits
        # finished(Accepted), which runs the connected handler.
        self._finished_handler(mock_popup)(MockPopup.Accepted)

        assert self.win.config.institution_assignments[
            "Brand New Hospital"] == "Group A"

    @patch("gui.main_window.UnknownInstitutionPopup")
    def test_accept_without_group_registers_unassigned(self, MockPopup):
        """OK with '(do not assign)' selected still registers the
        institution as known-but-unassigned (empty group)."""
        mock_popup = MagicMock()
        mock_popup.assigned_group = None
        MockPopup.return_value = mock_popup

        self.win._on_unknown_institution("Lone Hospital")
        self._finished_handler(mock_popup)(MockPopup.Accepted)

        assert self.win.config.institution_assignments[
            "Lone Hospital"] == ""

    @patch("gui.main_window.UnknownInstitutionPopup")
    def test_rejected_popup_saves_nothing(self, MockPopup):
        """Closing the dialog (Rejected) must not register the
        institution — same outcome as the old modal flow."""
        mock_popup = MagicMock()
        mock_popup.assigned_group = None
        MockPopup.return_value = mock_popup

        self.win._on_unknown_institution("Closed Hospital")
        self._finished_handler(mock_popup)(0)  # QDialog.Rejected

        assert "Closed Hospital" not in (
            self.win.config.institution_assignments)
        # Popup must still be deleted and the dedupe slot freed.
        mock_popup.deleteLater.assert_called_once()
        assert "Closed Hospital" not in self.win._open_institution_popups

    @patch("gui.main_window.UnknownInstitutionPopup")
    def test_second_emit_same_name_reuses_open_popup(self, MockPopup):
        """A second unknown_institution emit for the same name (e.g.
        from a second source) must NOT create a second popup — the
        existing one is raised instead."""
        mock_popup = MagicMock()
        MockPopup.return_value = mock_popup

        self.win._on_unknown_institution("Dup Hospital")
        self.win._on_unknown_institution("Dup Hospital")

        MockPopup.assert_called_once()
        mock_popup.raise_.assert_called_once()
        mock_popup.activateWindow.assert_called_once()

    @patch("gui.main_window.UnknownInstitutionPopup")
    def test_new_popup_allowed_after_previous_finished(self, MockPopup):
        """Once the popup for a name has finished, a later emit for
        the same name opens a fresh popup (the dedupe entry is
        cleared in the finished handler)."""
        mock_popup = MagicMock()
        MockPopup.return_value = mock_popup

        self.win._on_unknown_institution("Repeat Hospital")
        self._finished_handler(mock_popup)(0)  # dismissed
        assert "Repeat Hospital" not in self.win._open_institution_popups

        self.win._on_unknown_institution("Repeat Hospital")
        assert MockPopup.call_count == 2

    @patch("gui.main_window.UnknownInstitutionPopup")
    def test_distinct_names_get_distinct_popups(self, MockPopup):
        """Different institution names each get their own popup."""
        MockPopup.side_effect = lambda *a, **k: MagicMock()

        self.win._on_unknown_institution("Hospital A")
        self.win._on_unknown_institution("Hospital B")

        assert MockPopup.call_count == 2
        assert set(self.win._open_institution_popups) == {
            "Hospital A", "Hospital B"}


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — C-ECHO test
# ═══════════════════════════════════════════════════════════════════════════

class TestMainWindowCEcho:

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)

    @patch("gui.main_window.QMessageBox.warning")
    def test_echo_no_remotes_warns(self, mock_warning):
        self.win.config.remote_nodes = {}
        self.win._test_echo()
        mock_warning.assert_called_once()

    @patch("gui.main_window.QMessageBox.information")
    @patch("gui.main_window.DicomOperations")
    @patch("gui.main_window.threading.Thread")
    def test_echo_runs_for_all_remotes(
        self, MockThread, MockOps, mock_info
    ):
        mock_ops = MagicMock()
        mock_ops.c_echo.return_value = True
        MockOps.return_value = mock_ops

        # Capture the target function and run it synchronously
        def run_synchronously(**kwargs):
            thread = MagicMock()
            thread.start = lambda: kwargs["target"]()
            return thread
        MockThread.side_effect = run_synchronously

        self.win._test_echo()

        # Should call c_echo for each remote + each unique local dest
        # 2 remotes + 2 unique local (different AE/port) = 4 echo calls
        assert mock_ops.c_echo.call_count >= 3

    @patch("gui.main_window.QMessageBox.information")
    def test_on_echo_results_shows_info_dialog(self, mock_info):
        self.win._on_echo_results(["  ct (CT Scanner): Reachable"])
        mock_info.assert_called_once()
        assert "Reachable" in mock_info.call_args[0][2]


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — per-source SCP
# ═══════════════════════════════════════════════════════════════════════════

class TestMainWindowSCP:

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)

    @patch("gui.main_window.StorageSCP")
    def test_scp_started_when_local_unreachable(self, MockSCP):
        mock_scp = MagicMock()
        mock_scp.running = False
        MockSCP.return_value = mock_scp

        node = self.win.config.remote_nodes["ct"]
        params = {"hours": 3, "max_images": 0, "sync_interval": 60}
        self.win._pending_start_params = {"ct": params}
        self.win._on_scp_check_done("ct", True, False, node.to_dict())

        MockSCP.assert_called_once()
        mock_scp.start.assert_called_once()
        assert ("LOCAL_AE", 11112) in self.win.storage_scps

    @patch("gui.main_window.local_ip_for", return_value="10.168.20.14")
    @patch("gui.main_window.StorageSCP")
    def test_builtin_receiver_starts_even_when_local_reachable(
            self, MockSCP, _mock_ip):
        """The whole point of ``receive_with_builtin_scp`` is the case
        the fallback path cannot cover: the local PACS answers C-ECHO
        perfectly well but still rejects every image this source sends,
        so "local reachable" must NOT skip the SCP here."""
        mock_scp = MagicMock()
        mock_scp.running = False
        MockSCP.return_value = mock_scp

        node = self.win.config.remote_nodes["ct"]
        node.receive_with_builtin_scp = True
        node.fallback_folder = "/tmp/incoming"
        self.win._pending_start_params = {
            "ct": {"hours": 3, "max_images": 0, "sync_interval": 60}}
        self.win._on_scp_check_done("ct", True, True, node.to_dict())

        MockSCP.assert_called_once()
        mock_scp.start.assert_called_once()

    @patch("gui.main_window.local_ip_for", return_value="10.168.20.14")
    @patch("gui.main_window.StorageSCP")
    def test_builtin_receiver_binds_the_source_facing_address(
            self, MockSCP, _mock_ip):
        """Binding the wildcard would collide with the local PACS that
        already holds this port.  Binding the address that reaches THIS
        source takes precedence for its traffic while leaving the local
        PACS to serve its own address — which the engine still needs for
        its local C-FIND."""
        mock_scp = MagicMock()
        mock_scp.running = False
        MockSCP.return_value = mock_scp

        node = self.win.config.remote_nodes["ct"]
        node.receive_with_builtin_scp = True
        node.fallback_folder = "/tmp/incoming"
        self.win._pending_start_params = {
            "ct": {"hours": 3, "max_images": 0, "sync_interval": 60}}
        self.win._on_scp_check_done("ct", True, True, node.to_dict())

        assert MockSCP.call_args.kwargs["bind_address"] == "10.168.20.14"

    @patch("gui.main_window.StorageSCP")
    def test_builtin_receiver_refuses_without_fallback_folder(self, MockSCP):
        """Received images would have nowhere to go — starting an SCP
        that drops everything would be worse than not starting."""
        node = self.win.config.remote_nodes["ct"]
        node.receive_with_builtin_scp = True
        node.fallback_folder = ""
        self.win._pending_start_params = {
            "ct": {"hours": 3, "max_images": 0, "sync_interval": 60}}

        with patch.object(MainWindow, "_start_engine") as mock_start:
            self.win._on_scp_check_done("ct", True, True, node.to_dict())

        MockSCP.assert_not_called()
        mock_start.assert_not_called()

    @patch("gui.main_window.StorageSCP")
    def test_fallback_scp_still_binds_the_wildcard(self, MockSCP):
        """The classic fallback runs because the local PACS is DOWN, so
        there is no port to share and images may arrive on any
        interface — that path must keep its wildcard bind."""
        mock_scp = MagicMock()
        mock_scp.running = False
        MockSCP.return_value = mock_scp

        node = self.win.config.remote_nodes["ct"]
        node.fallback_folder = "/tmp/incoming"
        self.win._pending_start_params = {
            "ct": {"hours": 3, "max_images": 0, "sync_interval": 60}}
        self.win._on_scp_check_done("ct", True, False, node.to_dict())

        assert MockSCP.call_args.kwargs["bind_address"] == "0.0.0.0"

    def test_scp_skipped_when_local_reachable(self):
        node = self.win.config.remote_nodes["ct"]
        params = {"hours": 3, "max_images": 0, "sync_interval": 60}
        self.win._pending_start_params = {"ct": params}
        self.win._on_scp_check_done("ct", True, True, node.to_dict())

        assert len(self.win.storage_scps) == 0

    @patch("gui.main_window.TransferEngine")
    def test_scp_reuses_existing(self, MockEngine):
        mock_engine = MagicMock()
        mock_engine.signals = MagicMock()
        MockEngine.return_value = mock_engine

        existing_scp = MagicMock()
        existing_scp.running = True
        self.win.storage_scps[("LOCAL_AE", 11112)] = existing_scp

        params = {"hours": 3, "max_images": 0, "sync_interval": 60}
        self.win._pending_start_params = {"ct": params}
        # SCP already running → skips thread, jumps to _start_engine
        self.win._ensure_storage_scp_for("ct")

        assert len(self.win.storage_scps) == 1

    def test_scp_check_pops_pending_when_node_gone(self):
        """If the source has been removed between scheduling the SCP
        check and the check result coming back, the pending-start
        params must be dropped — otherwise they leak forever and may
        be consumed by a future same-keyed re-add."""
        params = {"hours": 3}
        self.win._pending_start_params = {"ct": params}

        # Pull the source out from under us.
        node_dict = self.win.config.remote_nodes["ct"].to_dict()
        del self.win.config.remote_nodes["ct"]

        self.win._on_scp_check_done("ct", True, True, node_dict)

        assert "ct" not in self.win._pending_start_params

    @patch("gui.main_window.StorageSCP")
    @patch.object(MainWindow, "_start_engine")
    def test_scp_bind_failure_is_handled(self, mock_start_engine, MockSCP):
        """When ``StorageSCP.start()`` raises (port already in use),
        the handler must log it, drop the pending-params entry, and
        NOT start the engine — otherwise the engine fires C-MOVEs to
        a dead local SCP."""
        mock_scp = MagicMock()
        mock_scp.start.side_effect = RuntimeError(
            "Storage SCP failed to bind on port 11112")
        MockSCP.return_value = mock_scp

        node = self.win.config.remote_nodes["ct"]
        params = {"hours": 3, "max_images": 0, "sync_interval": 60}
        self.win._pending_start_params = {"ct": params}
        # Must not raise out to the Qt event loop.
        self.win._on_scp_check_done("ct", True, False, node.to_dict())

        mock_start_engine.assert_not_called()
        assert "ct" not in self.win._pending_start_params
        # The (ae_title, port) key must not be left in storage_scps as
        # a half-built SCP — otherwise the next start would skip the
        # init path on a dead instance.
        assert ("LOCAL_AE", 11112) not in self.win.storage_scps


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — auto-restart retry loop on an unreachable PACS
# ═══════════════════════════════════════════════════════════════════════════

class TestAutoRestartRetry:
    """A watchdog-triggered auto-restart must keep retrying (with the
    siren) when the source PACS is unreachable, instead of aborting like
    a manual start does."""

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)

    def test_unreachable_manual_start_aborts(self):
        """A normal (non-auto) start to a down PACS aborts: no retry
        timer, params dropped."""
        node = self.win.config.remote_nodes["ct"]
        self.win._pending_start_params = {
            "ct": {"hours": 3, "max_images": 0, "sync_interval": 60,
                   "auto_restart": False}}
        with patch.object(MainWindow, "_play_siren"), \
                patch("gui.main_window.QMessageBox"):
            self.win._on_scp_check_done("ct", False, False, node.to_dict())
        assert "ct" not in self.win._auto_restart_retry_timers
        assert "ct" not in self.win._pending_start_params

    def test_unreachable_auto_restart_schedules_retry(self):
        """An auto-restart to a down PACS sounds the siren, keeps the
        params, and arms a retry timer instead of aborting."""
        node = self.win.config.remote_nodes["ct"]
        self.win._pending_start_params = {
            "ct": {"hours": 3, "max_images": 0, "sync_interval": 60,
                   "auto_restart": True}}
        with patch.object(MainWindow, "_play_siren") as mock_siren:
            self.win._on_scp_check_done("ct", False, False, node.to_dict())
        mock_siren.assert_called_once()
        assert "ct" in self.win._auto_restart_retry_timers
        assert "ct" in self.win._pending_start_params

    @patch("gui.main_window.StorageSCP")
    def test_auto_restart_fallback_scp_failure_schedules_retry(self, MockSCP):
        """When the built-in fallback SCP can't start during a watchdog
        auto-restart (e.g. the local port is still transiently bound right
        after the engine tore down its AE), the service must NOT land
        silently on 'Stopped'.  It must sound the siren, keep the params,
        and arm a retry timer — just like the unreachable-remote path."""
        mock_scp = MagicMock()
        mock_scp.running = False
        mock_scp.start.side_effect = RuntimeError(
            "Storage SCP failed to bind on port 11112")
        MockSCP.return_value = mock_scp

        node = self.win.config.remote_nodes["ct"]
        self.win._pending_start_params = {
            "ct": {"hours": 3, "max_images": 0, "sync_interval": 60,
                   "auto_restart": True}}
        with patch.object(MainWindow, "_play_siren") as mock_siren:
            # remote reachable, local unreachable → fallback SCP path,
            # whose start() raises.
            self.win._on_scp_check_done("ct", True, False, node.to_dict())

        mock_siren.assert_called_once()
        assert "ct" in self.win._auto_restart_retry_timers
        assert "ct" in self.win._pending_start_params

    @patch("gui.main_window.StorageSCP")
    def test_manual_fallback_scp_failure_does_not_retry(self, MockSCP):
        """A manual start whose fallback SCP fails to bind must still
        abort (no retry timer, params dropped) — only auto-restarts loop."""
        mock_scp = MagicMock()
        mock_scp.running = False
        mock_scp.start.side_effect = RuntimeError(
            "Storage SCP failed to bind on port 11112")
        MockSCP.return_value = mock_scp

        node = self.win.config.remote_nodes["ct"]
        self.win._pending_start_params = {
            "ct": {"hours": 3, "max_images": 0, "sync_interval": 60,
                   "auto_restart": False}}
        with patch.object(MainWindow, "_play_siren") as mock_siren:
            self.win._on_scp_check_done("ct", True, False, node.to_dict())

        mock_siren.assert_not_called()
        assert "ct" not in self.win._auto_restart_retry_timers
        assert "ct" not in self.win._pending_start_params

    def test_retry_stops_when_pacs_recovers(self):
        """Once the PACS answers, the retry loop is cancelled and the
        engine starts."""
        node = self.win.config.remote_nodes["ct"]
        self.win._pending_start_params = {
            "ct": {"hours": 3, "max_images": 0, "sync_interval": 60,
                   "auto_restart": True}}
        with patch.object(MainWindow, "_play_siren"):
            self.win._on_scp_check_done("ct", False, False, node.to_dict())
        assert "ct" in self.win._auto_restart_retry_timers

        # PACS now reachable (local too) → engine starts, loop ends.
        with patch.object(MainWindow, "_start_engine") as mock_start:
            self.win._on_scp_check_done("ct", True, True, node.to_dict())
        assert "ct" not in self.win._auto_restart_retry_timers
        mock_start.assert_called_once()

    def test_user_stop_cancels_retry(self):
        """Stopping the service during the retry loop ends it and clears
        the queued params."""
        node = self.win.config.remote_nodes["ct"]
        self.win._pending_start_params = {
            "ct": {"hours": 3, "max_images": 0, "sync_interval": 60,
                   "auto_restart": True}}
        with patch.object(MainWindow, "_play_siren"):
            self.win._on_scp_check_done("ct", False, False, node.to_dict())
        assert "ct" in self.win._auto_restart_retry_timers

        self.win._on_stop_service("ct")
        assert "ct" not in self.win._auto_restart_retry_timers
        assert "ct" not in self.win._pending_start_params

    @patch.object(MainWindow, "_start_engine")
    def test_remote_unreachable_aborts_start_and_warns(
            self, mock_start_engine):
        """When the source PACS does not answer the C-ECHO probe, the
        engine must NOT start, the user must get a warning popup, and
        the pending-start params must be dropped.

        The popup must be NON-modal — this runs in a signal slot, and a
        nested event loop there would re-enter every other queued engine
        signal."""
        node = self.win.config.remote_nodes["ct"]
        params = {"hours": 3, "max_images": 0, "sync_interval": 60}
        self.win._pending_start_params = {"ct": params}

        self.win._on_scp_check_done("ct", False, False, node.to_dict())

        mock_start_engine.assert_not_called()
        assert "ct" not in self.win._pending_start_params
        dialogs = self.win._open_warnings
        assert "pacs_unreachable:ct" in dialogs
        assert not dialogs["pacs_unreachable:ct"].isModal()

    @patch("gui.main_window.QMessageBox.warning")
    @patch("gui.main_window.StorageSCP")
    def test_remote_unreachable_does_not_start_fallback_scp(
            self, MockSCP, mock_warning):
        """A down source PACS must abort before any fallback SCP is
        created, even if the local side is also unreachable."""
        node = self.win.config.remote_nodes["ct"]
        params = {"hours": 3, "max_images": 0, "sync_interval": 60}
        self.win._pending_start_params = {"ct": params}

        self.win._on_scp_check_done("ct", False, False, node.to_dict())

        MockSCP.assert_not_called()
        assert len(self.win.storage_scps) == 0

    @patch("gui.main_window.QMessageBox.warning")
    def test_remote_unreachable_resets_dashboard(self, mock_warning):
        """The dashboard must fall back to its stopped state so the
        user can retry, rather than staying on 'Starting service…'."""
        node = self.win.config.remote_nodes["ct"]
        self.win._pending_start_params = {
            "ct": {"hours": 3, "max_images": 0, "sync_interval": 60}}
        dashboard = self.win.dashboards["ct"]

        with patch.object(dashboard, "set_service_running") as mock_set:
            self.win._on_scp_check_done(
                "ct", False, False, node.to_dict())

        mock_set.assert_called_once_with(False)


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — non-modal warnings
# ═══════════════════════════════════════════════════════════════════════════

class TestNonModalWarnings:
    """Warnings raised from engine-signal slots must never spin a nested
    event loop: the slot runs on the GUI thread while every engine keeps
    emitting into it, so a modal dialog re-enters all of those signals
    and a second warning stacks another loop behind the first."""

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)
        yield
        self.win.close()

    def test_connection_lost_shows_non_modal_dialog(self):
        self.win._on_connection_lost("ct", "timeout")
        dialogs = self.win._open_warnings
        assert "connection_lost:ct" in dialogs
        assert not dialogs["connection_lost:ct"].isModal()

    def test_second_emit_for_same_source_does_not_stack(self):
        self.win._on_connection_lost("ct", "timeout")
        first = self.win._open_warnings["connection_lost:ct"]
        self.win._on_connection_lost("ct", "timeout again")
        assert self.win._open_warnings["connection_lost:ct"] is first
        assert len(self.win._open_warnings) == 1

    def test_different_sources_get_their_own_dialog(self):
        self.win._on_connection_lost("ct", "timeout")
        self.win._on_connection_lost("mri", "timeout")
        assert set(self.win._open_warnings) == {
            "connection_lost:ct", "connection_lost:mri"}

    def test_dismissing_frees_the_dedupe_slot(self):
        self.win._on_connection_lost("ct", "timeout")
        self.win._on_warning_closed("connection_lost:ct")
        assert "connection_lost:ct" not in self.win._open_warnings
        self.win._on_connection_lost("ct", "again")
        assert "connection_lost:ct" in self.win._open_warnings

    def test_close_event_dismisses_open_warnings(self):
        self.win._on_connection_lost("ct", "timeout")
        self.win.closeEvent(MagicMock())
        assert self.win._open_warnings == {}


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — close event
# ═══════════════════════════════════════════════════════════════════════════

class TestMainWindowClose:

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)

    def test_close_no_engine(self):
        event = MagicMock()
        self.win.closeEvent(event)
        event.accept.assert_called_once()

    @patch("gui.main_window.QMessageBox.question",
           return_value=16384)  # Yes
    def test_close_with_running_engine_confirms(self, mock_question):
        mock_engine = MagicMock()
        mock_engine.is_running = True
        self.win.engines["ct"] = mock_engine
        event = MagicMock()
        self.win.closeEvent(event)
        mock_engine.stop.assert_called_once()
        event.accept.assert_called_once()

    @patch("gui.main_window.QMessageBox.question",
           return_value=16384)  # Yes
    def test_close_waits_for_engine_thread(self, mock_question):
        """After Quit-Anyway, the engine must be join()ed so the
        in-flight C-MOVE can finish — otherwise the daemon thread is
        killed mid-transfer and the SQLite log is inconsistent.

        Drive ``engine.join`` to report 'still running' once then
        'finished' so the responsive-join loop runs one slice and
        terminates."""
        mock_engine = MagicMock()
        mock_engine.is_running = True
        mock_engine.join.side_effect = [False, True]
        self.win.engines["ct"] = mock_engine
        event = MagicMock()
        self.win.closeEvent(event)
        mock_engine.stop.assert_called_once()
        assert mock_engine.join.called
        # Sanity: a finite, positive timeout was supplied (don't hang
        # forever).
        _, kwargs = mock_engine.join.call_args
        assert "timeout" in kwargs and kwargs["timeout"] > 0

    @patch("gui.main_window.QMessageBox.question",
           return_value=16384)  # Yes
    def test_close_skips_join_when_thread_already_dead(self, mock_question):
        """Don't call join on a thread that already finished."""
        mock_engine = MagicMock()
        mock_engine.is_running = True
        mock_engine._thread.is_alive.return_value = False
        self.win.engines["ct"] = mock_engine
        event = MagicMock()
        self.win.closeEvent(event)
        mock_engine._thread.join.assert_not_called()

    @patch("gui.main_window.QMessageBox.question",
           return_value=65536)  # No
    def test_close_with_running_engine_cancel(self, mock_question):
        mock_engine = MagicMock()
        mock_engine.is_running = True
        self.win.engines["ct"] = mock_engine
        event = MagicMock()
        self.win.closeEvent(event)
        event.ignore.assert_called_once()

    def test_close_stops_scps(self):
        mock_scp = MagicMock()
        mock_scp.running = True
        self.win.storage_scps[("LOCAL_AE", 11112)] = mock_scp
        event = MagicMock()
        self.win.closeEvent(event)
        mock_scp.stop.assert_called_once()
        event.accept.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════════
# MainWindow — fallback SCP bind failure
# ═══════════════════════════════════════════════════════════════════════════

class TestFallbackScpBindFailure:
    """A manual start whose built-in receiver cannot bind must not leave
    the dashboard claiming "Starting service…" for a service that will
    never come up — the failure has to reach the user, not just the log."""

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp, tmp_path):
        populated_config.remote_nodes["ct"].fallback_folder = str(tmp_path)
        self.win = MainWindow(populated_config)
        self.node = populated_config.remote_nodes["ct"]
        yield
        self.win.close()

    def _fail_scp(self):
        self.win._pending_start_params["ct"] = {
            "hours": 3, "max_images": 0, "sync_interval": 60}
        with patch("gui.main_window.StorageSCP") as MockSCP:
            MockSCP.return_value.start.side_effect = RuntimeError(
                "port already in use")
            self.win._on_scp_check_done(
                "ct", True, False, self.node.to_dict())

    def test_dashboard_returns_to_stopped(self):
        dashboard = self.win.dashboards["ct"]
        dashboard._on_start_clicked()
        assert "Starting" in dashboard.lbl_status.text()

        self._fail_scp()

        assert dashboard.lbl_status.text() == "Stopped", (
            "the dashboard must not keep advertising a start that failed")

    def test_user_gets_a_non_modal_warning(self):
        self._fail_scp()
        dialogs = self.win._open_warnings
        assert "scp_bind_failed:ct" in dialogs
        assert not dialogs["scp_bind_failed:ct"].isModal()

    def test_engine_is_not_started_and_params_are_dropped(self):
        self._fail_scp()
        assert "ct" not in self.win.engines
        assert "ct" not in self.win._pending_start_params

    def test_auto_restart_still_retries_instead_of_aborting(self):
        """The watchdog path must keep its retry-with-siren behaviour —
        only the manual path aborts."""
        self.win._pending_start_params["ct"] = {
            "hours": 3, "auto_restart": True}
        with patch("gui.main_window.StorageSCP") as MockSCP, \
                patch.object(MainWindow, "_play_siren"):
            MockSCP.return_value.start.side_effect = RuntimeError("busy")
            self.win._on_scp_check_done(
                "ct", True, False, self.node.to_dict())

        assert "ct" in self.win._auto_restart_retry_timers
        assert "scp_bind_failed:ct" not in self.win._open_warnings


class TestMainWindowTeardownReleasesResources:

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)

    def test_transfer_log_is_closed(self):
        """One SQLite connection is held for the whole app run; closing
        it checkpoints the WAL instead of leaving the sidecar for the
        next session to replay."""
        with patch.object(self.win._transfer_log, "close") as close:
            self.win._teardown_resources()
        close.assert_called_once()

    def test_teardown_survives_a_failing_close(self):
        """A broken log must not stop the window from shutting down."""
        import sqlite3
        with patch.object(self.win._transfer_log, "close",
                          side_effect=sqlite3.Error("boom")):
            self.win._teardown_resources()   # must not raise

    def test_config_is_flushed(self):
        """Safety net for the no-dashboard case: a queued background
        write must still land before the process goes away."""
        with patch.object(self.win.config, "flush") as flush:
            self.win._teardown_resources()
        flush.assert_called()


class TestMainWindowRebuildTabs:

    @pytest.fixture(autouse=True)
    def _create(self, populated_config, qapp):
        self.win = MainWindow(populated_config)

    def test_old_dashboards_are_destroyed(self):
        """clear() only detaches them.  With the cyclic GC disabled on
        3.14+, a detached dashboard caught in a reference cycle would
        keep its five QTimers running for the rest of the session."""
        old = list(self.win.dashboards.values())
        assert old, "fixture should provide at least one dashboard"
        with patch.object(type(old[0]), "deleteLater") as delete_later:
            self.win._rebuild_tabs()
        assert delete_later.call_count == len(old)


class TestFilterSharedAcrossDashboards:

    def test_change_on_one_tab_is_not_undone_by_another(
            self, populated_config, qapp):
        """The filter is global; a stale tab used to write its old
        selection back over the change made on the other tab."""
        win = MainWindow(populated_config)
        ct, mri = win.dashboards["ct"], win.dashboards["mri"]

        def action(dash, name):
            return next(a for a in dash.filter_menu.actions()
                        if a.text() == name)

        action(ct, "Group A").setChecked(False)
        action(ct, "Group B").setChecked(True)
        action(mri, "Group C").setChecked(True)
        assert populated_config.active_filter_groups == [
            "Group B", "Group C"]
        assert action(ct, "Group C").isChecked()

        ct.small_series_check.setChecked(True)
        ct.small_series_spin.setValue(7)
        ct.filter_enable_check.setChecked(False)
        assert not mri.filter_enable_check.isChecked()
        assert mri.small_series_check.isChecked()
        assert mri.small_series_spin.value() == 7
