import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok.ui.qt.MainWindow import MainWindow, game_starting_or_started, request_pyappify_shutdown


class TestMainWindowStartupTab(unittest.TestCase):
    def test_app_workbench_is_preferred_and_task_board_handles_navigation(self):
        start, board = object(), object()
        window = SimpleNamespace(start_tab=start, tasks_page=board, switch_to=Mock())
        self.assertIs(MainWindow.startup_task_tab(window), start)
        MainWindow.navigate_tab(window, 'onetime')
        window.switch_to.assert_called_once_with(board)
        MainWindow.navigate_tab(window, 'start')
        window.switch_to.assert_called_with(start)

    def test_non_windows_keeps_tasks_without_loading_windows_schedules(self):
        task = SimpleNamespace(support_schedule_task=True)
        window = SimpleNamespace(executor=SimpleNamespace(onetime_tasks=[task]), schedule_tab=None,
                                 add_page=Mock())
        with patch('ok.ui.qt.MainWindow.IS_WINDOWS', False), \
                patch('ok.ui.qt.tasks.schedule_index_sync.resolve_current_schedule_task') as resolve, \
                patch('ok.ui.qt.tasks.ScheduleTaskTab.ScheduleTaskTab') as schedule:
            MainWindow._add_schedule_tab(window)
        schedule.assert_not_called()
        resolve.assert_not_called()
        window.add_page.assert_not_called()
        self.assertIsNone(window.schedule_tab)
        self.assertTrue(task.support_schedule_task)

    def test_windows_adds_schedule_for_hidden_schedulable_task(self):
        task = SimpleNamespace(support_schedule_task=True, visible=False)
        window = SimpleNamespace(executor=SimpleNamespace(onetime_tasks=[task]), schedule_tab=None,
                                 add_page=Mock(), config={}, tr=str)
        with patch('ok.ui.qt.MainWindow.IS_WINDOWS', True), \
                patch('ok.ui.qt.tasks.schedule_index_sync.resolve_current_schedule_task') as resolve, \
                patch('ok.ui.qt.tasks.ScheduleTaskTab.ScheduleTaskTab') as schedule:
            MainWindow._add_schedule_tab(window)
        resolve.assert_called_once_with()
        schedule.assert_called_once_with(config=window.config)
        window.add_page.assert_called_once_with(schedule.return_value, 'calendar', 'Schedule', 'run')

    def test_idle_game_allows_update_check(self):
        self.assertFalse(game_starting_or_started(
            start_controller=SimpleNamespace(starting=False), executor=SimpleNamespace(paused=True)))

    def test_auto_start_skips_update_check(self):
        self.assertTrue(game_starting_or_started(auto_start_enabled=True))

    def test_start_task_argument_skips_update_check(self):
        self.assertTrue(game_starting_or_started(start_task_requested=True))

    def test_starting_game_skips_update_check(self):
        self.assertTrue(game_starting_or_started(start_controller=SimpleNamespace(starting=True)))

    def test_started_executor_skips_update_check(self):
        self.assertTrue(game_starting_or_started(executor=SimpleNamespace(paused=False)))

    @staticmethod
    def _window(starting):
        about_tab = SimpleNamespace(update_card=object(), check_for_updates=Mock())
        return SimpleNamespace(about_tab=about_tab, _game_starting_or_started=lambda: starting)

    def test_startup_update_check_runs_immediately_when_idle(self):
        window = self._window(starting=False)

        MainWindow._startup_update_check(window)

        window.about_tab.check_for_updates.assert_called_once_with(automatic=True)

    def test_startup_update_check_skipped_when_game_starting(self):
        window = self._window(starting=True)

        MainWindow._startup_update_check(window)

        window.about_tab.check_for_updates.assert_not_called()

    @patch("ok.ui.qt.MainWindow.pyappify.kill_pyappify")
    @patch("ok.ui.qt.MainWindow.pyappify.is_package_install", return_value=True, create=True)
    def test_portable_shutdown_leaves_the_launcher_alone(self, _portable, kill_pyappify):
        self.assertIsNone(request_pyappify_shutdown())
        kill_pyappify.assert_not_called()

    @patch("ok.ui.qt.MainWindow.pyappify.kill_pyappify")
    def test_pyappify_shutdown_does_not_block_gui_thread(self, kill_pyappify):
        thread = request_pyappify_shutdown()

        self.assertTrue(thread.daemon)
        thread.join(1)
        kill_pyappify.assert_called_once_with()

    def test_prefers_the_tasks_page(self):
        tasks_page = object()
        window = SimpleNamespace(tasks_page=tasks_page, imported_tabs={"tasks.okscript": object()})

        self.assertIs(tasks_page, MainWindow.startup_task_tab(window))

    def test_uses_imported_task_tab_without_tasks_page(self):
        imported_tab = object()
        window = SimpleNamespace(tasks_page=None, imported_tabs={"tasks.okscript": imported_tab})

        self.assertIs(imported_tab, MainWindow.startup_task_tab(window))

    def test_falls_back_to_imported_custom_page(self):
        page = object()
        window = SimpleNamespace(tasks_page=None, imported_tabs={},
                                 _imported_tab_controller=SimpleNamespace(custom_tabs={"demo": [page]}))

        self.assertIs(page, MainWindow.startup_task_tab(window))

    def test_nothing_to_start_on(self):
        window = SimpleNamespace(tasks_page=None, imported_tabs={})

        self.assertIsNone(MainWindow.startup_task_tab(window))


if __name__ == "__main__":
    unittest.main()
