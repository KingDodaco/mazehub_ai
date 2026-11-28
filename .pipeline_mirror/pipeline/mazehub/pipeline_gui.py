import os
import sys
import re
import subprocess
import platform
import time
import threading
import queue
import collections
import webbrowser
import shutil
from pathlib import Path
from collections import defaultdict

from PySide6.QtCore import Qt, QThread, Signal, QObject, QDateTime, QTimer, QDate
from PySide6.QtGui import QFont, QColor, QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QLineEdit, QComboBox, QTableWidget,
    QTableWidgetItem, QStackedWidget, QTextEdit, QFrame,
    QHeaderView, QTreeWidget, QTreeWidgetItem, QStatusBar, QGroupBox,
    QFormLayout, QGridLayout, QScrollArea, QSplitter, QDialog, QTabWidget,
    QMenu, QCheckBox, QSpinBox, QProgressBar, QDateEdit,
    QMessageBox, QProgressDialog, QRadioButton, QToolButton, QInputDialog,
)

import updater

from pipeline_app import (
    find_project_root, find_pipeline_dir, setup_environment,
    load_apps_config, save_apps_config,
    resolve_app_exe, resolve_mplay,
    read_shot_meta, write_shot_meta, DEFAULT_SHOT_META,
    read_light_rig_meta, write_light_rig_meta, list_light_rigs,
    DEFAULT_LIGHT_RIG_META,
    read_asset_meta, write_asset_meta, DEFAULT_ASSET_META,
    APP_FILE_EXTENSIONS,
    build_context_env, _app_dir, APP_VERSION,
    discover_usd_files, discover_husk_passes, scan_main_layer_passes,
    classify_render_failure, failed_frames_by_pass, strip_log_time, sync_problem_count,
    list_processes, is_mplay_process, kill_processes, resource_snapshot, format_resources,
    resource_warnings, compact_frames, frame_range_mismatch, frame_runs, batch_log_path, machine_share,
    create_render_batch, list_render_batches, load_render_batch, write_machine_status,
    read_machine_status, slot_state, batch_slots, next_free_machine, batch_failed_frames,
    retry_batch_settings, delete_render_batch, batch_context_path, describe_share, describe_slot,
    resume_share, batch_pass_name,
    latest_machine_log, machine_host, BATCH_STATUS_INTERVAL, batch_jobs,
    clean_render_name, existing_render_names, render_versions,
    render_version_dir, render_output_path,
    discover_image_sequences,
    sync_usd_references, parse_usd_references,
    discover_hip_files, discover_hip_rops, find_hython, build_rop_render_cmd, is_renderer_rop,
    get_project_structure, set_project_structure,
    read_production, write_production, production_score,
    PRODUCTION_STATUSES, PRODUCTION_VALUES,
    ASSET_CATEGORIES, SHOT_CATEGORIES,
    list_backup_items, collect_backup_files, backup_total_size,
    scan_project_size, human_size, run_backup, BACKUP_RULES,
)


def _is_under_path(path, folder):
    try:
        Path(path).relative_to(folder)
        return True
    except ValueError:
        return False


def production_enabled(structure):
    """structure comes from get_project_structure(), which is already normalized."""
    return structure.get('production_tracking', True)


def production_schedule_url(root):
    """The project's schedule link, or '' when the button is turned off."""
    from settings import get_setting
    if not get_setting('production_schedule_enabled', False, root=root):
        return ''
    return (get_setting('production_schedule_url', '', root=root) or '').strip()


def schedule_button(root):
    url = production_schedule_url(root)
    if not url:
        return None
    btn = QPushButton('Production Schedule')
    btn.setMinimumHeight(32)
    btn.setCursor(Qt.PointingHandCursor)
    btn.setToolTip(url)
    btn.clicked.connect(lambda: webbrowser.open(url))
    return btn


def _score_color(score_str):
    if not score_str:
        return None
    pct = int(score_str.replace('%', ''))
    r = 220 if pct < 50 else int(220 * (1 - (pct - 50) / 50))
    g = int(180 * (pct / 50)) if pct < 50 else 180
    return QColor(min(r, 220), min(g, 180), 60)


def _status_color(status):
    colors = {
        'Not started': QColor(180, 60, 60),
        'Work in progress': QColor(200, 160, 40),
        'Pending review': QColor(60, 140, 200),
        'Finished': QColor(60, 180, 60),
        'Not applicable': QColor(120, 120, 120),
    }
    return colors.get(status, QColor(180, 180, 180))


def _open_in_explorer(path):
    if path is None:
        return
    path = Path(path)
    if path.is_file():
        subprocess.Popen(['explorer', '/select,', str(path)])
    elif path.is_dir():
        os.startfile(str(path))


def _add_explorer_action(menu, path):
    action = menu.addAction('Open in Explorer')
    action.triggered.connect(lambda: _open_in_explorer(path))
    return action


class _SortItem(QTableWidgetItem):
    def __init__(self, text, sort_value=None):
        super().__init__(text)
        self._sort_value = sort_value

    def __lt__(self, other):
        if self._sort_value is not None and isinstance(other, _SortItem) and other._sort_value is not None:
            return self._sort_value < other._sort_value
        return super().__lt__(other)

from recent_files import add_recent_file, get_recent_files as load_recent_files, clear_recent_files


SIDEBAR_ITEMS = [
    ('Home', 'Dashboard with project info and quick launch'),
    ('Launch Apps', 'Launch VFX applications'),
    ('Shot Explorer', 'Browse existing shots and create new ones'),
    ('Light Rigs', 'Manage and browse light rigs'),
    ('Asset Explorer', 'Browse existing assets and create new ones'),
    ('Production', 'Track production progress across shots and assets'),
    ('Render', 'Headless USD rendering with husk'),
    ('Preview', 'Preview image sequences in MPlay'),
    ('Projects', 'Manage projects and their settings'),
    ('Env Vars', 'View environment variables'),
    ('Settings', 'Global options: versions, husk path, screensaver, updates'),
    ('Log', 'View application and launch output'),
    ('Help', 'Complete user guide for MazeHub'),
]


class SidebarButton(QPushButton):
    def __init__(self, text, tooltip):
        super().__init__(text)
        self.setToolTip(tooltip)
        self.setFixedHeight(44)
        self.setCursor(Qt.PointingHandCursor)
        self.setCheckable(True)


class LogStream:
    def __init__(self):
        import threading
        self._buffer = ''
        self._queue = []
        self._lock = threading.Lock()

    def write(self, text):
        if not text:
            return
        self._buffer += text
        while '\n' in self._buffer:
            line, self._buffer = self._buffer.split('\n', 1)
            if line:
                ts = QDateTime.currentDateTime().toString('HH:mm:ss')
                with self._lock:
                    self._queue.append(f'[{ts}] {line}')
        if self._buffer and not text.endswith('\n'):
            ts = QDateTime.currentDateTime().toString('HH:mm:ss')
            with self._lock:
                self._queue.append(f'[{ts}] {self._buffer}')
            self._buffer = ''
            return
        if self._buffer:
            ts = QDateTime.currentDateTime().toString('HH:mm:ss')
            with self._lock:
                self._queue.append(f'[{ts}] {self._buffer}')
            self._buffer = ''

    def flush(self):
        if self._buffer:
            ts = QDateTime.currentDateTime().toString('HH:mm:ss')
            with self._lock:
                self._queue.append(f'[{ts}] {self._buffer}')
            self._buffer = ''

    def isatty(self):
        return False

    @property
    def encoding(self):
        return 'utf-8'

    def get_lines(self):
        with self._lock:
            lines = list(self._queue)
            self._queue.clear()
        return lines


_log_stream = None


def get_log_stream():
    global _log_stream
    if _log_stream is None:
        _log_stream = LogStream()
    return _log_stream


class AppLauncherThread(QThread):
    finished = Signal(str, bool)

    def __init__(self, config, pipeline_dir, project_root=None, context=None):
        super().__init__()
        self.config = config
        self.pipeline_dir = pipeline_dir
        self.project_root = project_root
        self.context = context

    def run(self):
        log = get_log_stream()
        try:
            bat_name = self.config.get('bat', self.config.get('executable', ''))
            exec_path = self.pipeline_dir / self.config['subdir'] / bat_name
            if not exec_path.exists():
                log.write(f'[launch] Bat file not found: {exec_path}')
                self.finished.emit(f'Bat file not found: {exec_path}', False)
                return

            if exec_path.suffix.lower() == '.bat' and platform.system() != 'Windows':
                log.write(f'[launch] Cannot launch .bat file on {platform.system()}: {exec_path.name}')
                log.write(f'[launch] Only Windows can run .bat files')
                self.finished.emit(f'.bat files cannot run on {platform.system()}', False)
                return

            launch_env = os.environ.copy()
            launch_env['MAZE_PIPELINE'] = str(self.pipeline_dir)
            if self.project_root:
                proj_pipeline = Path(self.project_root) / 'pipeline'
                launch_env['MAZE_PROJECT_PIPELINE'] = (
                    str(proj_pipeline) if proj_pipeline.is_dir() else '')
            exe_path = resolve_app_exe(self.config)
            if exe_path:
                launch_env['MAZE_EXE'] = exe_path
            if self.context and self.project_root:
                ctx = dict(self.context, app_name=self.config.get('_key', ''))
                ctx_env = build_context_env(ctx, self.project_root)
                launch_env.update(ctx_env)

            log.write(f'[launch] Starting {self.config["display_name"]}...')
            log.write(f'[launch] Bat={exec_path}')
            log.write(f'[launch] MAZE_EXE={launch_env.get("MAZE_EXE", "<not set>")}')
            if platform.system() == 'Windows':
                import tempfile
                bat_log = os.path.join(tempfile.gettempdir(), 'mazehub_launch.log')
                if os.path.exists(bat_log):
                    os.unlink(bat_log)
                proc = subprocess.Popen(
                    [str(exec_path)],
                    shell=True, env=launch_env,
                )
                proc.wait()
                time.sleep(0.5)
                try:
                    with open(bat_log, 'r') as f:
                        for line in f.read().strip().splitlines():
                            log.write(f'[launch] {line}')
                except FileNotFoundError:
                    log.write(f'[launch] No bat log found at {bat_log}')
                if os.path.exists(bat_log):
                    os.unlink(bat_log)
                if proc.returncode:
                    log.write(f'[launch] Bat exited with code {proc.returncode}')
                    self.finished.emit(
                        f'{self.config["display_name"]} launcher failed '
                        f'(exit code {proc.returncode}) — see Log', False)
                    return
            elif platform.system() == 'Darwin':
                subprocess.Popen(['open', str(exec_path)], env=launch_env)
            else:
                subprocess.Popen([str(exec_path)], shell=True, env=launch_env)
            log.write(f'[launch] {self.config["display_name"]} launched successfully')
            self.finished.emit(f'Launched {self.config["display_name"]}', True)
        except Exception as e:
            log.write(f'[launch] Failed to launch: {e}')
            self.finished.emit(f'Failed: {e}', False)


class FileOpenThread(QThread):
    finished = Signal(str, bool)

    def __init__(self, app_config, pipeline_dir, file_path, project_root=None, context=None,
                 manual_mode=False):
        super().__init__()
        self.config = dict(app_config)
        self.pipeline_dir = pipeline_dir
        self.file_path = file_path
        self.project_root = project_root
        self.context = context
        self.manual_mode = manual_mode

    def run(self):
        log = get_log_stream()
        try:
            bat_name = self.config.get('bat', self.config.get('executable', ''))
            exec_path = self.pipeline_dir / self.config['subdir'] / bat_name

            if exec_path.suffix.lower() == '.bat' and platform.system() != 'Windows':
                log.write(f'[open] Cannot launch .bat file on {platform.system()}: {exec_path.name}')
                self.finished.emit(f'.bat files cannot run on {platform.system()}', False)
                return

            launch_env = os.environ.copy()
            launch_env['MAZE_PIPELINE'] = str(self.pipeline_dir)
            if self.project_root:
                proj_pipeline = Path(self.project_root) / 'pipeline'
                launch_env['MAZE_PROJECT_PIPELINE'] = (
                    str(proj_pipeline) if proj_pipeline.is_dir() else '')
            exe_path = resolve_app_exe(self.config)
            if exe_path:
                launch_env['MAZE_EXE'] = exe_path
            if self.context and self.project_root:
                ctx = dict(self.context, app_name=self.config.get('_key', ''))
                ctx_env = build_context_env(ctx, self.project_root)
                launch_env.update(ctx_env)

            log.write(f'[open] Opening {self.file_path.name} with {self.config["display_name"]}...')
            log.write(f'[open] MAZE_EXE={launch_env.get("MAZE_EXE", "<not set>")}')
            log.write(f'[open] MAZE_PIPELINE={launch_env.get("MAZE_PIPELINE", "<not set>")}')
            log.write(f'[open] PIPELINE_DIR={launch_env.get("PIPELINE_DIR", "<not set>")}')
            log.write(f'[open] MAZE_CONTEXT_TYPE={launch_env.get("MAZE_CONTEXT_TYPE", "<not set>")}')
            log.write(f'[open] MAZE_CONTEXT_NAME={launch_env.get("MAZE_CONTEXT_NAME", "<not set>")}')
            log.write(f'[open] MAZE_CONTEXT_PATH={launch_env.get("MAZE_CONTEXT_PATH", "<not set>")}')
            log.write(f'[open] JOB={launch_env.get("JOB", "<not set>")}')
            log.write(f'[open] HOUDINI_JOB={launch_env.get("HOUDINI_JOB", "<not set>")}')
            log.write(f'[open] START_FRAME={launch_env.get("START_FRAME", "<not set>")}')
            log.write(f'[open] END_FRAME={launch_env.get("END_FRAME", "<not set>")}')
            log.write(f'[open] FRAME_RATE={launch_env.get("FRAME_RATE", "<not set>")}')
            launch_env['MAZE_OPEN_FILE'] = str(self.file_path)
            log.write(f'[open] MAZE_OPEN_FILE={launch_env.get("MAZE_OPEN_FILE", "<not set>")}')
            if self.manual_mode:
                launch_env['MAZE_HOUDINI_MANUAL'] = '1'
                log.write('[open] MAZE_HOUDINI_MANUAL=1 (opening in Manual update mode)')
            log.write(f'[open] Bat={exec_path}')
            if platform.system() == 'Windows':
                import tempfile
                bat_log = os.path.join(tempfile.gettempdir(), 'mazehub_launch.log')
                if os.path.exists(bat_log):
                    os.unlink(bat_log)
                proc = subprocess.Popen(
                    [str(exec_path), str(self.file_path)],
                    shell=True, env=launch_env,
                )
                proc.wait()
                time.sleep(0.5)
                try:
                    with open(bat_log, 'r') as f:
                        for line in f.read().strip().splitlines():
                            log.write(f'[open] {line}')
                except FileNotFoundError:
                    log.write(f'[open] No bat log found at {bat_log}')
                if os.path.exists(bat_log):
                    os.unlink(bat_log)
                if proc.returncode:
                    log.write(f'[open] Bat exited with code {proc.returncode}')
                    self.finished.emit(
                        f'{self.config["display_name"]} launcher failed '
                        f'(exit code {proc.returncode}) — see Log', False)
                    return
            elif platform.system() == 'Darwin':
                subprocess.Popen(['open', str(self.file_path)], env=launch_env)
            else:
                subprocess.Popen([str(exec_path), str(self.file_path)], shell=True, env=launch_env)
            log.write(f'[open] {self.file_path.name} opened with {self.config["display_name"]}')
            self.finished.emit(f'Opened {self.file_path.name} with {self.config["display_name"]}', True)
        except Exception as e:
            log.write(f'[open] Failed to open: {e}')
            self.finished.emit(f'Failed: {e}', False)


HIP_SUFFIXES = {'.hip', '.hipnc', '.hiplc'}
MANUAL_MODE_TIP = "Open the .hip with Houdini's update mode set to Manual, so nothing cooks on load."


def _is_hip_path(path):
    return bool(path) and Path(path).suffix.lower() in HIP_SUFFIXES


REVERSE_EXT_MAP = {}
for _app, exts in APP_FILE_EXTENSIONS.items():
    for ext in exts:
        REVERSE_EXT_MAP[ext] = _app


class FileBrowserPanel(QWidget):
    def __init__(self, project_root, apps_config, pipeline_dir, parent=None):
        super().__init__(parent)
        self.project_root = project_root
        self.apps_config = apps_config
        self.pipeline_dir = pipeline_dir
        self._current_path = None
        self._current_context = None
        self._file_map = {}
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        header = QHBoxLayout()
        self.path_label = QLabel('Select a shot or asset to browse files')
        self.path_label.setObjectName('browserPath')
        header.addWidget(self.path_label, 1)
        self.file_count_label = QLabel('')
        self.file_count_label.setObjectName('browserCount')
        header.addWidget(self.file_count_label)
        layout.addLayout(header)

        filter_row = QHBoxLayout()
        self.show_backups_cb = QCheckBox('Show backup files')
        self.show_backups_cb.setChecked(False)
        self.show_backups_cb.stateChanged.connect(lambda: self._refresh())
        filter_row.addWidget(self.show_backups_cb)
        filter_row.addStretch()
        layout.addLayout(filter_row)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(['File', 'Application', 'Path'])
        tree_header = self.tree.header()
        tree_header.setStretchLastSection(False)
        tree_header.setSectionResizeMode(0, QHeaderView.Stretch)
        tree_header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        tree_header.setSectionResizeMode(2, QHeaderView.Interactive)
        self.tree.setColumnWidth(2, 420)
        self.tree.setMinimumHeight(260)
        self.tree.setAlternatingRowColors(True)
        self.tree.itemDoubleClicked.connect(self._open_selected)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        layout.addWidget(self.tree)

        btn_row = QHBoxLayout()
        self.open_btn = QPushButton('Open Selected')
        self.open_btn.setMinimumHeight(32)
        self.open_btn.setCursor(Qt.PointingHandCursor)
        self.open_btn.setEnabled(False)
        self.open_btn.clicked.connect(self._open_selected)
        btn_row.addWidget(self.open_btn)

        self.version_combo = QComboBox()
        self.version_combo.setMinimumHeight(32)
        self.version_combo.setMinimumWidth(100)
        self.version_combo.setEnabled(False)
        self.version_combo.currentIndexChanged.connect(self._on_version_change)
        btn_row.addWidget(self.version_combo)

        self.manual_cb = QCheckBox('Manual mode')
        self.manual_cb.setToolTip(MANUAL_MODE_TIP)
        self.manual_cb.setVisible(False)
        btn_row.addWidget(self.manual_cb)

        self._selected_app_key = None
        self._selected_version_key = None

        btn_row.addStretch()
        layout.addLayout(btn_row)

        self.tree.itemSelectionChanged.connect(
            lambda: self._on_selection_change()
        )

    def set_directory(self, path, context=None):
        self._current_path = Path(path) if path else None
        self._current_context = context
        self._refresh()

    def clear(self):
        self._current_path = None
        self._current_context = None
        self.path_label.setText('Select a shot or asset to browse files')
        self.file_count_label.setText('')
        self.tree.clear()
        self._file_map.clear()
        self.open_btn.setEnabled(False)
        self.manual_cb.setVisible(False)
        self.version_combo.clear()
        self.version_combo.setEnabled(False)
        self._selected_app_key = None
        self._selected_version_key = None

    def _refresh(self):
        self.tree.clear()
        self._file_map.clear()
        self.open_btn.setEnabled(False)
        self.manual_cb.setVisible(False)

        if not self._current_path or not self._current_path.exists():
            self.path_label.setText('Directory not found')
            self.file_count_label.setText('')
            return

        self.path_label.setText(str(self._current_path.relative_to(self.project_root)))

        show_backups = self.show_backups_cb.isChecked()

        groups = {}
        for ext, app_name in sorted(REVERSE_EXT_MAP.items()):
            for fp in sorted(self._current_path.rglob(f'*{ext}')):
                parts = fp.relative_to(self._current_path).parts
                if any(p.startswith('_') or p.startswith('.') for p in parts):
                    continue
                if not show_backups and 'backup' in parts:
                    continue
                groups.setdefault(app_name, []).append(fp)

        idx = 1
        for app_name in sorted(groups):
            cfg = self.apps_config.get(app_name, {})
            display = cfg.get('file_label', cfg.get('display_name', app_name))
            parent = QTreeWidgetItem([f'{display}', '', ''])
            parent.setFlags(parent.flags() & ~Qt.ItemIsSelectable)
            font = parent.font(0)
            font.setBold(True)
            parent.setFont(0, font)
            self.tree.addTopLevelItem(parent)
            for fp in groups[app_name]:
                rel = fp.relative_to(self.project_root)
                child = QTreeWidgetItem([fp.name, app_name, str(rel.parent)])
                parent.addChild(child)
                self._file_map[idx] = (app_name, fp, rel, child)
                idx += 1
            parent.setExpanded(True)

        count = idx - 1
        self.file_count_label.setText(f'{count} file{"s" if count != 1 else ""}')

        if count == 0:
            item = QTreeWidgetItem(['No project files found in this directory', '', ''])
            self.tree.addTopLevelItem(item)

    def _on_selection_change(self):
        items = self.tree.selectedItems()
        self.open_btn.setEnabled(bool(items))
        if not items:
            self.manual_cb.setVisible(False)
            self.version_combo.clear()
            self.version_combo.setEnabled(False)
            self._selected_app_key = None
            self._selected_version_key = None
            return

        item = items[0]
        app_key = None
        selected_fp = None
        for idx, (app_name, fp, rel, tree_item) in self._file_map.items():
            if tree_item is item:
                app_key = app_name
                selected_fp = fp
                break
        self.manual_cb.setVisible(_is_hip_path(selected_fp))

        if not app_key:
            self.version_combo.clear()
            self.version_combo.setEnabled(False)
            self._selected_app_key = None
            self._selected_version_key = None
            return

        self._selected_app_key = app_key
        self.apps_config = load_apps_config()
        cfg = self.apps_config.get(app_key, {})
        versions = cfg.get('versions', {})

        self.version_combo.blockSignals(True)
        self.version_combo.clear()

        if len(versions) > 1:
            default_ver = cfg.get('default_version', next(iter(versions.keys()), ''))
            for vk, vd in versions.items():
                label = vd.get('label', vk) if isinstance(vd, dict) else vk
                self.version_combo.addItem(label, userData=vk)
            idx = self.version_combo.findData(default_ver)
            if idx >= 0:
                self.version_combo.setCurrentIndex(idx)
            self.version_combo.setEnabled(True)
            self._selected_version_key = self.version_combo.currentData()
        else:
            self.version_combo.setEnabled(False)
            self._selected_version_key = next(iter(versions.keys()), None)

        self.version_combo.blockSignals(False)

    def _on_version_change(self, index):
        self._selected_version_key = self.version_combo.currentData()

    def _open_selected(self):
        items = self.tree.selectedItems()
        if not items:
            return
        item = items[0]
        for idx, (app_name, fp, rel, tree_item) in self._file_map.items():
            if tree_item is item:
                cfg = self.apps_config.get(app_name)
                if not cfg:
                    window = self.window()
                    if hasattr(window, 'show_status'):
                        window.show_status(f'No config for {app_name}', False)
                    return
                cfg = dict(cfg)
                cfg['_key'] = app_name
                if self._selected_version_key:
                    cfg['default_version'] = self._selected_version_key
                self.thread = FileOpenThread(
                    cfg, self.pipeline_dir, fp,
                    project_root=self.project_root, context=self._current_context,
                    manual_mode=_is_hip_path(fp) and self.manual_cb.isChecked(),
                )
                self.thread.finished.connect(lambda msg, ok: self._result(msg, ok))
                self.thread.start()
                ctx_type = self._current_context.get('type', '') if self._current_context else ''
                ctx_name = self._current_context.get('name', '') if self._current_context else ''
                ctx_cat = self._current_context.get('category', '') if self._current_context else ''
                add_recent_file(fp, cfg.get('display_name', app_name), ctx_type, ctx_name, ctx_cat, app_key=app_name)
                return

    def _result(self, msg, ok):
        window = self.window()
        if hasattr(window, 'show_status'):
            window.show_status(msg, ok)

    def _context_menu(self, pos):
        items = self.tree.selectedItems()
        if not items:
            return
        item = items[0]
        path = None
        for idx, (app_name, fp, rel, tree_item) in self._file_map.items():
            if tree_item is item:
                path = fp
                break
        if path is None:
            path = self._current_path
        menu = QMenu(self)
        _add_explorer_action(menu, path)
        menu.exec(self.tree.viewport().mapToGlobal(pos))


class ShotDialog(QDialog):
    def __init__(self, parent=None, shot_name='', meta=None, project_root=None):
        super().__init__(parent)
        self.setWindowTitle('New Shot' if not shot_name else f'Edit Shot: {shot_name}')
        self.setMinimumWidth(500)
        self._result = None

        if meta is None:
            meta = DEFAULT_SHOT_META

        fr = meta.get('frame_range', DEFAULT_SHOT_META['frame_range'])
        parts = fr.split('-')
        frame_start = parts[0] if parts else ''
        frame_end = parts[1] if len(parts) > 1 else parts[0]

        focal = meta.get('focal_length', DEFAULT_SHOT_META['focal_length'])
        if focal.endswith('mm'):
            focal = focal[:-2]

        layout = QVBoxLayout(self)

        form = QFormLayout()
        self.name_edit = QLineEdit(shot_name)
        self.name_edit.setPlaceholderText('e.g. SH010')
        form.addRow('Shot Name:', self.name_edit)

        range_row = QHBoxLayout()
        self.fr_start = QLineEdit(frame_start)
        self.fr_start.setPlaceholderText('Start')
        range_row.addWidget(self.fr_start)
        range_row.addWidget(QLabel('—'))
        self.fr_end = QLineEdit(frame_end)
        self.fr_end.setPlaceholderText('End')
        range_row.addWidget(self.fr_end)
        form.addRow('Frame Range:', range_row)

        self.fps_edit = QLineEdit(meta.get('frame_rate', DEFAULT_SHOT_META['frame_rate']))
        self.fps_edit.setPlaceholderText('e.g. 24')
        form.addRow('Frame Rate:', self.fps_edit)

        self.date_edit = QDateEdit()
        self.date_edit.setCalendarPopup(True)
        self.date_edit.setDisplayFormat('yyyy-MM-dd')
        stored_date = meta.get('date', '')
        if stored_date:
            self.date_edit.setDate(QDate.fromString(stored_date, 'yyyy-MM-dd'))
        else:
            self.date_edit.setDate(QDate.currentDate())
        form.addRow('Date:', self.date_edit)

        self.focal_edit = QLineEdit(focal)
        self.focal_edit.setPlaceholderText('e.g. 50')
        form.addRow('Focal Length (mm):', self.focal_edit)

        self.iso_edit = QLineEdit(meta.get('iso', DEFAULT_SHOT_META['iso']))
        self.iso_edit.setPlaceholderText('e.g. 800')
        form.addRow('ISO:', self.iso_edit)

        self.nd_edit = QLineEdit(meta.get('nd_filter', DEFAULT_SHOT_META['nd_filter']))
        self.nd_edit.setPlaceholderText('e.g. 6')
        form.addRow('ND Filter (stops):', self.nd_edit)

        self.light_rig_combo = QComboBox()
        self.light_rig_combo.addItem('')
        if project_root:
            for rig_name in list_light_rigs(project_root):
                self.light_rig_combo.addItem(rig_name)
        current_rig = meta.get('light_rig', '')
        if current_rig:
            idx = self.light_rig_combo.findText(current_rig)
            if idx >= 0:
                self.light_rig_combo.setCurrentIndex(idx)
        form.addRow('Light Rig:', self.light_rig_combo)

        self.desc_edit = QLineEdit(meta.get('description', DEFAULT_SHOT_META['description']))
        self.desc_edit.setPlaceholderText('e.g. Establishing wide shot')
        form.addRow('Description:', self.desc_edit)
        layout.addLayout(form)

        self.error_label = QLabel('')
        self.error_label.setObjectName('dialogError')
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        save_btn = QPushButton('Save' if shot_name else 'Create')
        save_btn.setMinimumHeight(36)
        save_btn.clicked.connect(self._accept)
        btn_row.addWidget(save_btn)
        cancel_btn = QPushButton('Cancel')
        cancel_btn.setMinimumHeight(36)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

    def _accept(self):
        name = self.name_edit.text().strip()
        start = self.fr_start.text().strip()
        end = self.fr_end.text().strip()
        fps = self.fps_edit.text().strip()
        errors = []
        if not name:
            errors.append('Shot Name')
        if not start:
            errors.append('Frame Start')
        if not end:
            errors.append('Frame End')
        if not fps:
            errors.append('Frame Rate')
        if errors:
            self.error_label.setText(f'Required: {", ".join(errors)}')
            self.error_label.setVisible(True)
            return
        focal = self.focal_edit.text().strip()
        if focal and not focal.endswith('mm'):
            focal = f'{focal}mm'
        self._result = {
            'name': name,
            'frame_range': f'{start}-{end}',
            'frame_rate': fps,
            'date': self.date_edit.date().toString('yyyy-MM-dd'),
            'focal_length': focal,
            'iso': self.iso_edit.text().strip(),
            'nd_filter': self.nd_edit.text().strip(),
            'light_rig': self.light_rig_combo.currentText(),
            'description': self.desc_edit.text().strip(),
        }
        self.accept()

    def result_data(self):
        return self._result


class AssetDialog(QDialog):
    def __init__(self, parent=None, category='', asset_name='', meta=None):
        super().__init__(parent)
        self._editing = bool(asset_name)
        self.setWindowTitle('New Asset' if not self._editing else f'Edit Asset: {asset_name}')
        self.setMinimumWidth(450)
        self._result = None
        self._folder_edited = False

        if meta is None:
            meta = DEFAULT_ASSET_META

        from make_folders import NEW_ASSET_CATEGORY_LIST

        layout = QVBoxLayout(self)

        form = QFormLayout()
        self.cat_combo = QComboBox()
        self.cat_combo.addItems(NEW_ASSET_CATEGORY_LIST)
        if category:
            idx = self.cat_combo.findText(category)
            if idx >= 0:
                self.cat_combo.setCurrentIndex(idx)
        if self._editing:
            self.cat_combo.setEnabled(False)
        form.addRow('Category:', self.cat_combo)

        self.display_edit = QLineEdit(meta.get('display_name', ''))
        self.display_edit.setPlaceholderText('e.g. Main Character')
        form.addRow('Display Name:', self.display_edit)

        self.folder_edit = QLineEdit(meta.get('folder_name', ''))
        self.folder_edit.setPlaceholderText('e.g. main_character')
        if self._editing:
            self.folder_edit.setReadOnly(True)
        form.addRow('Folder Name:', self.folder_edit)

        if not self._editing:
            self.display_edit.textChanged.connect(self._auto_folder)

        layout.addLayout(form)

        self.error_label = QLabel('')
        self.error_label.setObjectName('dialogError')
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        save_btn = QPushButton('Save' if self._editing else 'Create')
        save_btn.setMinimumHeight(36)
        save_btn.clicked.connect(self._accept)
        btn_row.addWidget(save_btn)
        cancel_btn = QPushButton('Cancel')
        cancel_btn.setMinimumHeight(36)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

    def _auto_folder(self, text):
        if self._folder_edited:
            return
        folder = text.strip().lower().replace(' ', '_')
        self.folder_edit.setText(folder)

    def _accept(self):
        display_name = self.display_edit.text().strip()
        folder_name = self.folder_edit.text().strip()
        errors = []
        if not display_name:
            errors.append('Display Name')
        if not folder_name:
            errors.append('Folder Name')
        if errors:
            self.error_label.setText(f'Required: {", ".join(errors)}')
            self.error_label.setVisible(True)
            return
        self._result = {
            'category': self.cat_combo.currentText(),
            'display_name': display_name,
            'folder_name': folder_name,
        }
        self.accept()

    def result_data(self):
        return self._result


class LightRigDialog(QDialog):
    def __init__(self, parent=None, project_root=None, rig_name='', meta=None):
        super().__init__(parent)
        self.setWindowTitle('New Light Rig' if not rig_name else f'Edit Light Rig: {rig_name}')
        self.setMinimumWidth(500)
        self._result = None
        self._project_root = project_root

        if meta is None:
            meta = DEFAULT_LIGHT_RIG_META

        layout = QVBoxLayout(self)

        form = QFormLayout()
        self.name_edit = QLineEdit(rig_name or meta.get('name', ''))
        self.name_edit.setPlaceholderText('e.g. Sunset Key')
        form.addRow('Name:', self.name_edit)

        self.date_edit = QDateEdit()
        self.date_edit.setCalendarPopup(True)
        self.date_edit.setDisplayFormat('yyyy-MM-dd')
        stored_date = meta.get('date', '')
        if stored_date:
            self.date_edit.setDate(QDate.fromString(stored_date, 'yyyy-MM-dd'))
        else:
            self.date_edit.setDate(QDate.currentDate())
        form.addRow('Date:', self.date_edit)

        self.time_edit = QLineEdit(meta.get('time_of_day', ''))
        self.time_edit.setPlaceholderText('e.g. Golden Hour')
        form.addRow('Time of Day:', self.time_edit)

        self.desc_edit = QLineEdit(meta.get('lighting_description', ''))
        self.desc_edit.setPlaceholderText('e.g. Warm key, cool fill')
        form.addRow('Description:', self.desc_edit)

        hdri_row = QHBoxLayout()
        self.hdri_edit = QLineEdit(meta.get('hdri_path', ''))
        self.hdri_edit.setPlaceholderText('No HDRI selected')
        self.hdri_edit.setReadOnly(True)
        hdri_row.addWidget(self.hdri_edit, 1)
        self.hdri_browse_btn = QPushButton('Browse')
        self.hdri_browse_btn.setCursor(Qt.PointingHandCursor)
        self.hdri_browse_btn.clicked.connect(self._browse_hdri)
        hdri_row.addWidget(self.hdri_browse_btn)
        form.addRow('HDRI:', hdri_row)

        photogrammetry_row = QHBoxLayout()
        self.photogrammetry_edit = QLineEdit(meta.get('photogrammetry_path', ''))
        self.photogrammetry_edit.setPlaceholderText('No photogrammetry selected')
        self.photogrammetry_edit.setReadOnly(True)
        photogrammetry_row.addWidget(self.photogrammetry_edit, 1)
        self.photogrammetry_browse_btn = QPushButton('Browse')
        self.photogrammetry_browse_btn.setCursor(Qt.PointingHandCursor)
        self.photogrammetry_browse_btn.clicked.connect(self._browse_photogrammetry)
        photogrammetry_row.addWidget(self.photogrammetry_browse_btn)
        form.addRow('Photogrammetry:', photogrammetry_row)

        usd_row = QHBoxLayout()
        self.usd_scene_edit = QLineEdit(meta.get('usd_scene_path', ''))
        self.usd_scene_edit.setPlaceholderText('No USD scene selected')
        self.usd_scene_edit.setReadOnly(True)
        usd_row.addWidget(self.usd_scene_edit, 1)
        self.usd_scene_browse_btn = QPushButton('Browse')
        self.usd_scene_browse_btn.setCursor(Qt.PointingHandCursor)
        self.usd_scene_browse_btn.clicked.connect(self._browse_usd_scene)
        usd_row.addWidget(self.usd_scene_browse_btn)
        form.addRow('USD Scene:', usd_row)

        nuke_row = QHBoxLayout()
        self.nuke_edit = QLineEdit(meta.get('nuke_path', ''))
        self.nuke_edit.setPlaceholderText('No Nuke script selected')
        self.nuke_edit.setReadOnly(True)
        nuke_row.addWidget(self.nuke_edit, 1)
        self.nuke_browse_btn = QPushButton('Browse')
        self.nuke_browse_btn.setCursor(Qt.PointingHandCursor)
        self.nuke_browse_btn.clicked.connect(self._browse_nuke)
        nuke_row.addWidget(self.nuke_browse_btn)
        form.addRow('Nuke Script:', nuke_row)

        houdini_row = QHBoxLayout()
        self.houdini_edit = QLineEdit(meta.get('houdini_path', ''))
        self.houdini_edit.setPlaceholderText('No Houdini scene selected')
        self.houdini_edit.setReadOnly(True)
        houdini_row.addWidget(self.houdini_edit, 1)
        self.houdini_browse_btn = QPushButton('Browse')
        self.houdini_browse_btn.setCursor(Qt.PointingHandCursor)
        self.houdini_browse_btn.clicked.connect(self._browse_houdini)
        houdini_row.addWidget(self.houdini_browse_btn)
        form.addRow('Houdini Scene:', houdini_row)

        layout.addLayout(form)

        self.error_label = QLabel('')
        self.error_label.setObjectName('dialogError')
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        save_btn = QPushButton('Save' if rig_name else 'Create')
        save_btn.setMinimumHeight(36)
        save_btn.clicked.connect(self._accept)
        btn_row.addWidget(save_btn)
        cancel_btn = QPushButton('Cancel')
        cancel_btn.setMinimumHeight(36)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

    def _browse_hdri(self):
        from PySide6.QtWidgets import QFileDialog
        start_dir = str(self._project_root) if self._project_root else ''
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select HDRI File', start_dir,
            'HDRI Files (*.exr *.hdr *.png *.jpg *.jpeg);;All Files (*)'
        )
        if path:
            self.hdri_edit.setText(path)

    def _browse_photogrammetry(self):
        from PySide6.QtWidgets import QFileDialog
        start_dir = str(self._project_root) if self._project_root else ''
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select Photogrammetry File', start_dir,
            '3D Files (*.obj *.fbx *.ply *.stl *.scn);;All Files (*)'
        )
        if path:
            self.photogrammetry_edit.setText(path)

    def _browse_usd_scene(self):
        from PySide6.QtWidgets import QFileDialog
        start_dir = str(self._project_root) if self._project_root else ''
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select USD Scene File', start_dir,
            'USD Files (*.usd *.usda *.usdc);;All Files (*)'
        )
        if path:
            self.usd_scene_edit.setText(path)

    def _browse_nuke(self):
        from PySide6.QtWidgets import QFileDialog
        start_dir = str(self._project_root) if self._project_root else ''
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select Nuke Script', start_dir,
            'Nuke Scripts (*.nk);;All Files (*)'
        )
        if path:
            self.nuke_edit.setText(path)

    def _browse_houdini(self):
        from PySide6.QtWidgets import QFileDialog
        start_dir = str(self._project_root) if self._project_root else ''
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select Houdini Scene', start_dir,
            'Houdini Files (*.hip *.hiplc *.hipnc);;All Files (*)'
        )
        if path:
            self.houdini_edit.setText(path)

    def _accept(self):
        name = self.name_edit.text().strip()
        if not name:
            self.error_label.setText('Required: Name')
            self.error_label.setVisible(True)
            return
        self._result = {
            'name': name,
            'date': self.date_edit.date().toString('yyyy-MM-dd'),
            'time_of_day': self.time_edit.text().strip(),
            'lighting_description': self.desc_edit.text().strip(),
            'hdri_path': self.hdri_edit.text().strip(),
            'photogrammetry_path': self.photogrammetry_edit.text().strip(),
            'usd_scene_path': self.usd_scene_edit.text().strip(),
            'nuke_path': self.nuke_edit.text().strip(),
            'houdini_path': self.houdini_edit.text().strip(),
        }
        self.accept()

    def result_data(self):
        return self._result


class ProjectSizeWorker(QThread):
    result_ready = Signal(object)
    failed = Signal(str)

    def __init__(self, project_root, parent=None):
        super().__init__(parent)
        self.project_root = Path(project_root)
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            result = scan_project_size(
                self.project_root,
                cancel_check=lambda: self._cancelled)
        except Exception as e:
            self.failed.emit(str(e))
            return
        if not self._cancelled:
            self.result_ready.emit(result)


def _subdirs(path, sort=True, private=False):
    """Child folder names of path ('_' folders skipped unless private).

    os.scandir gets the entry type from the directory listing itself, so on a
    network drive this is one round trip instead of one stat per entry.
    """
    names = []
    with os.scandir(path) as it:
        for entry in it:
            try:
                if entry.is_dir() and (private or not entry.name.startswith('_')):
                    names.append(entry.name)
            except OSError:
                pass
    return sorted(names) if sort else names


# QIcon(path) decodes lazily on first paint and keeps the pixmap, so reusing
# the same QIcon across table rebuilds means each thumbnail decodes only once.
# UI thread only; keyed by path, replaced when the file's mtime/size changes.
_THUMB_ICONS = {}


def _thumb_key(folder):
    """Stat folder/_thumbnail.png (any thread); None if absent."""
    path = Path(folder) / '_thumbnail.png'
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_mtime_ns, st.st_size)


def _thumb_item(key):
    item = QTableWidgetItem()
    if key is not None:
        path, stamp = key[0], key[1:]
        cached = _THUMB_ICONS.get(path)
        if cached is None or cached[0] != stamp:
            cached = _THUMB_ICONS[path] = (stamp, QIcon(path))
        item.setIcon(cached[1])
    return item


class _PageScanWorker(QThread):
    """Runs a page's disk scan (no widget access) off the UI thread."""
    ready = Signal(int, object)
    failed = Signal(int, str)

    def __init__(self, job, generation):
        super().__init__()
        self.job = job
        self.generation = generation

    def run(self):
        try:
            self.ready.emit(self.generation, self.job())
        except Exception as e:
            self.failed.emit(self.generation, f'{type(e).__name__}: {e}')


# Unparented so a page can be deleted (project switch) while its scan finishes.
_LIVE_SCANS = set()


def _wait_for_scans():
    for worker in list(_LIVE_SCANS):
        worker.wait(5000)


class _BackgroundRefreshMixin:
    """Pages whose refresh reads many files on a project drive.

    Subclasses provide _scan_job() -> zero-arg callable that reads the disk and
    returns plain data (safe to run on any thread), and _populate(data) that
    fills the widgets. _refresh() stays synchronous for internal callers;
    refresh_async() (tab switches, startup) scans in the background and only
    rebuilds the table if the data changed.
    """
    _scan_gen = 0
    _scan_worker = None
    _shown = None

    def _refresh(self):
        self._scan_gen += 1
        data = self._scan_job()()
        self._shown = data
        self._populate(data)

    def refresh_async(self):
        self._scan_gen += 1
        worker = _PageScanWorker(self._scan_job(), self._scan_gen)
        worker.ready.connect(self._on_scan_ready)
        worker.failed.connect(self._on_scan_failed)
        if not _LIVE_SCANS:
            app = QApplication.instance()
            if app is not None and not getattr(app, '_mazehub_scan_hook', False):
                app.aboutToQuit.connect(_wait_for_scans)
                app._mazehub_scan_hook = True
        _LIVE_SCANS.add(worker)
        worker.finished.connect(lambda w=worker: (_LIVE_SCANS.discard(w), w.deleteLater()))
        self._scan_worker = worker
        worker.start()

    def _on_scan_ready(self, generation, data):
        if generation != self._scan_gen:
            return
        self._scan_worker = None
        if data == self._shown:
            return
        self._shown = data
        self._populate(data)

    def _on_scan_failed(self, generation, message):
        if generation != self._scan_gen:
            return
        self._scan_worker = None
        print(f'[{type(self).__name__}] refresh failed: {message}')


class DashboardPage(QWidget):
    def __init__(self, project_root, env_vars, apps_config, pipeline_dir, parent=None):
        super().__init__(parent)
        self.project_root = project_root
        self.env_vars = env_vars
        self.apps_config = apps_config
        self.pipeline_dir = pipeline_dir
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)

        header = QHBoxLayout()
        title = QLabel('Welcome to MazeHub Pipeline')
        title_font = QFont()
        title_font.setPointSize(18)
        title_font.setBold(True)
        title.setFont(title_font)
        header.addWidget(title)
        header.addStretch()
        schedule_btn = schedule_button(self.project_root)
        if schedule_btn:
            header.addWidget(schedule_btn)
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.setMinimumHeight(32)
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.clicked.connect(self._refresh_all)
        header.addWidget(self.refresh_btn)
        layout.addLayout(header)

        subtitle = QLabel(f'Project: {self.project_root.name}')
        subtitle_font = QFont()
        subtitle_font.setPointSize(12)
        subtitle.setFont(subtitle_font)
        layout.addWidget(subtitle)

        layout.addWidget(QLabel(f'Root: {self.project_root}'))
        layout.addSpacing(16)

        stats_layout = QHBoxLayout()
        seq_count = len([d for d in (self.project_root / 'sequence').iterdir() if d.is_dir() and not d.name.startswith('_')]) if (self.project_root / 'sequence').exists() else 0
        asset_count = 0
        asset_dir = self.project_root / 'asset'
        if asset_dir.exists():
            for cat_dir in asset_dir.iterdir():
                if cat_dir.is_dir() and not cat_dir.name.startswith('_'):
                    asset_count += len([d for d in cat_dir.iterdir() if d.is_dir() and not d.name.startswith('_')])
        stats_layout.addWidget(self._stat_card('Shots', str(seq_count)))
        stats_layout.addWidget(self._stat_card('Assets', str(asset_count)))
        stats_layout.addWidget(self._stat_card('Apps', str(len(self.apps_config))))
        if production_enabled(get_project_structure(self.project_root)):
            progress_score = self._calc_overall_score()
            progress_card = self._stat_card('Progress', progress_score if progress_score else '-')
            if progress_score:
                color = _score_color(progress_score)
                if color:
                    progress_card.findChild(QLabel).setStyleSheet(f'color: {color.name()};')
            stats_layout.addWidget(progress_card)
        self.size_card = self._stat_card('Size', '…')
        stats_layout.addWidget(self.size_card)
        stats_layout.addStretch()
        layout.addLayout(stats_layout)
        layout.addSpacing(16)
        self._size_cache = None
        self._size_worker = None

        quick_group = QGroupBox('Quick Launch')
        quick_layout = QVBoxLayout(quick_group)
        if self.apps_config:
            from make_folders import app_enabled
            structure = get_project_structure(self.project_root)
            grid = QGridLayout()
            row, col = 0, 0
            for name, cfg in self.apps_config.items():
                if not app_enabled(name, structure):
                    continue
                btn = QPushButton(cfg['display_name'])
                btn.setMinimumHeight(48)
                btn.setMinimumWidth(140)
                btn.setCursor(Qt.PointingHandCursor)
                btn.clicked.connect(lambda checked, n=name: self._quick_launch(n))
                grid.addWidget(btn, row, col)
                col += 1
                if col > 3:
                    col = 0
                    row += 1
            self.yt_screensaver_btn = QPushButton('YT Screensaver')
            self.yt_screensaver_btn.setMinimumHeight(48)
            self.yt_screensaver_btn.setMinimumWidth(140)
            self.yt_screensaver_btn.setCursor(Qt.PointingHandCursor)
            self.yt_screensaver_btn.clicked.connect(self._open_yt_screensaver)
            grid.addWidget(self.yt_screensaver_btn, row, col)
            quick_layout.addLayout(grid)
        else:
            quick_layout.addWidget(QLabel('No applications configured.'))
        layout.addWidget(quick_group)

        recent_group = QGroupBox('Recent Files')
        recent_layout = QVBoxLayout(recent_group)
        recent_layout.setSpacing(8)

        self.recent_table = QTableWidget()
        self.recent_table.setColumnCount(5)
        self.recent_table.setHorizontalHeaderLabels(['File', 'Path', 'Context', 'App', 'Opened'])
        self.recent_table.horizontalHeader().setStretchLastSection(True)
        self.recent_table.setAlternatingRowColors(True)
        self.recent_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.recent_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.recent_table.setMaximumHeight(180)
        self.recent_table.itemDoubleClicked.connect(self._open_recent_file)
        self.recent_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.recent_table.customContextMenuRequested.connect(self._show_recent_context_menu)
        self.recent_table.itemSelectionChanged.connect(self._on_recent_selection_change)
        recent_layout.addWidget(self.recent_table)

        self.empty_label = QLabel('No recent files')
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setStyleSheet('color: #888;')
        self.empty_label.setVisible(False)
        recent_layout.addWidget(self.empty_label)

        btn_row = QHBoxLayout()
        self.open_recent_btn = QPushButton('Open')
        self.open_recent_btn.setCursor(Qt.PointingHandCursor)
        self.open_recent_btn.setMinimumHeight(32)
        self.open_recent_btn.setEnabled(False)
        self.open_recent_btn.clicked.connect(self._open_selected_recent_file)
        btn_row.addWidget(self.open_recent_btn)
        self.recent_manual_cb = QCheckBox('Manual mode')
        self.recent_manual_cb.setToolTip(MANUAL_MODE_TIP)
        self.recent_manual_cb.setVisible(False)
        btn_row.addWidget(self.recent_manual_cb)
        btn_row.addStretch()
        clear_btn = QPushButton('Clear History')
        clear_btn.setCursor(Qt.PointingHandCursor)
        clear_btn.clicked.connect(self._clear_recent_files)
        btn_row.addWidget(clear_btn)
        recent_layout.addLayout(btn_row)
        layout.addWidget(recent_group)

        self._refresh_recent_files()
        self._refresh_size()

        layout.addStretch()

    def _stat_card(self, label, value):
        card = QFrame()
        card.setObjectName('statCard')
        card.setFixedSize(140, 80)
        cl = QVBoxLayout(card)
        cl.setAlignment(Qt.AlignCenter)
        v = QLabel(value)
        v_font = QFont()
        v_font.setPointSize(22)
        v_font.setBold(True)
        v.setFont(v_font)
        v.setAlignment(Qt.AlignCenter)
        cl.addWidget(v)
        l = QLabel(label)
        l.setAlignment(Qt.AlignCenter)
        cl.addWidget(l)
        return card

    def _calc_overall_score(self):
        from pipeline_app import read_production, production_score, SHOT_CATEGORIES
        all_scores = []
        seq_dir = self.project_root / 'sequence'
        if seq_dir.exists():
            for d in sorted(seq_dir.iterdir()):
                if d.is_dir() and not d.name.startswith('_'):
                    prod = read_production(d)
                    if not prod:
                        prod = {cat: 'Not started' for cat in SHOT_CATEGORIES}
                    vals = [PRODUCTION_VALUES.get(v, 0) for v in prod.values() if v != 'Not applicable']
                    if vals:
                        all_scores.append(sum(vals) / len(vals))
        asset_dir = self.project_root / 'asset'
        if asset_dir.exists():
            for cat_dir in sorted(asset_dir.iterdir()):
                if not cat_dir.is_dir() or cat_dir.name.startswith('_'):
                    continue
                for asset in sorted(cat_dir.iterdir()):
                    if asset.is_dir() and not asset.name.startswith('_'):
                        prod = read_production(asset)
                        if not prod:
                            continue
                        vals = [PRODUCTION_VALUES.get(v, 0) for v in prod.values() if v != 'Not applicable']
                        if vals:
                            all_scores.append(sum(vals) / len(vals))
        if all_scores:
            return f'{round(sum(all_scores) / len(all_scores))}%'
        return ''

    def _refresh_all(self):
        self._refresh_recent_files()
        self._refresh_size(force=True)

    def _refresh(self):
        self._refresh_recent_files()
        self._refresh_size()

    def _refresh_size(self, force=False):
        if self._size_worker is not None and self._size_worker.isRunning():
            return
        now = time.time()
        if self._size_cache and not force and \
                now - self._size_cache[0] < 60 and \
                self._size_cache[2] == str(self.project_root):
            self._apply_size_result(self._size_cache[1])
            return
        self.size_card.findChild(QLabel).setText('…')
        self._size_worker = ProjectSizeWorker(self.project_root, self)
        self._size_worker.result_ready.connect(self._on_size_result)
        self._size_worker.failed.connect(self._on_size_failed)
        self._size_worker.start()

    def _on_size_result(self, result):
        self._size_cache = (time.time(), result, str(self.project_root))
        self._apply_size_result(result)

    def _on_size_failed(self, message):
        self.size_card.findChild(QLabel).setText('?')
        self.size_card.setToolTip(f'Could not calculate project size: {message}')

    def _apply_size_result(self, result):
        value = self.size_card.findChild(QLabel)
        value.setText(human_size(result['bytes']))
        lines = [
            f"{result['count']:,} files · {human_size(result['bytes'])}",
        ]
        if result['online_count']:
            lines.append(
                f"{result['online_count']:,} online-only files "
                f"({human_size(result['online_bytes'])}) — sizes from "
                "cloud metadata")
        if result['unsized_count']:
            lines.append(
                f"{result['unsized_count']:,} files report 0 bytes — "
                'size unknown')
        lines.append(f"Updated {time.strftime('%H:%M')}")
        self.size_card.setToolTip('\n'.join(lines))

    def _refresh_recent_files(self):
        files = load_recent_files()[:8]
        self.recent_table.setRowCount(len(files))
        self.empty_label.setVisible(len(files) == 0)
        self.recent_table.setVisible(len(files) > 0)
        for i, f in enumerate(files):
            item0 = QTableWidgetItem(f.get('display_name', f.get('path', '')))
            item0.setData(Qt.UserRole, f.get('path', ''))
            self.recent_table.setItem(i, 0, item0)
            self.recent_table.setItem(i, 1, QTableWidgetItem(f.get('path', '')))
            ctx_type = f.get('context_type', '')
            ctx_name = f.get('context_name', '')
            ctx_cat = f.get('context_category', '')
            if ctx_type and ctx_name:
                if ctx_type.lower() == 'asset' and ctx_cat:
                    ctx_str = f'Asset: {ctx_cat}/{ctx_name}'
                else:
                    ctx_str = f'{ctx_type.title()}: {ctx_name}'
            else:
                ctx_str = ''
            self.recent_table.setItem(i, 2, QTableWidgetItem(ctx_str))
            self.recent_table.setItem(i, 3, QTableWidgetItem(f.get('app_name', '')))
            ts = f.get('timestamp', 0)
            date_str = time.strftime('%Y-%m-%d %H:%M', time.localtime(ts)) if ts else '-'
            self.recent_table.setItem(i, 4, QTableWidgetItem(date_str))
        self.recent_table.resizeColumnsToContents()
        self.open_recent_btn.setEnabled(False)
        self.recent_manual_cb.setVisible(False)

    def _selected_recent_path(self):
        items = self.recent_table.selectedItems()
        if not items:
            return None
        cell = self.recent_table.item(items[0].row(), 0)
        return cell.data(Qt.UserRole) if cell else None

    def _on_recent_selection_change(self):
        path = self._selected_recent_path()
        self.open_recent_btn.setEnabled(bool(path))
        self.recent_manual_cb.setVisible(_is_hip_path(path))

    def _show_recent_context_menu(self, pos):
        item = self.recent_table.itemAt(pos)
        if not item:
            return
        row = item.row()
        path = self.recent_table.item(row, 0).data(Qt.UserRole)
        menu = QMenu(self)
        _add_explorer_action(menu, path)
        menu.addSeparator()
        remove_action = menu.addAction('Remove from History')
        remove_action.triggered.connect(lambda: self._remove_recent_file(path))
        menu.exec(self.recent_table.viewport().mapToGlobal(pos))

    def _remove_recent_file(self, path):
        from recent_files import remove_recent_file
        remove_recent_file(path)
        self._refresh_recent_files()

    def _clear_recent_files(self):
        from recent_files import clear_recent_files
        clear_recent_files()
        self._refresh_recent_files()

    def _open_recent_file(self, item):
        row = item.row()
        path = self.recent_table.item(row, 0).data(Qt.UserRole)
        if not path or not os.path.exists(path):
            return
        # Find the full recent entry with context info
        recent_files = load_recent_files()
        entry = next((f for f in recent_files if f.get('path') == path), None)
        if not entry:
            window = self.window()
            if hasattr(window, 'show_status'):
                window.show_status(f'No context info for {path}', False)
            return
        
        app_key = entry.get('app_key', '')
        app_name = entry.get('app_name', '')
        self.apps_config = load_apps_config()
        cfg = None
        if app_key:
            cfg = self.apps_config.get(app_key)
        if not cfg:
            for key, c in self.apps_config.items():
                if c.get('display_name') == app_name:
                    cfg = c
                    app_key = key
                    break
        if not cfg:
            window = self.window()
            if hasattr(window, 'show_status'):
                window.show_status(f'No config for app: {app_name}', False)
            return
        
        ctx_type = entry.get('context_type', '')
        ctx_name = entry.get('context_name', '')
        context = None
        if ctx_type and ctx_name:
            if ctx_type == 'shot':
                context = {'type': 'shot', 'name': ctx_name, 'path': self.project_root / 'sequence' / ctx_name}
            elif ctx_type == 'asset':
                context = {'type': 'asset', 'name': ctx_name, 'path': self.project_root / 'asset' / entry.get('context_category', '') / ctx_name}
        
        cfg['_key'] = entry.get('app_key', app_name)
        self.thread = FileOpenThread(
            cfg, self.pipeline_dir, Path(path),
            project_root=self.project_root, context=context,
            manual_mode=_is_hip_path(path) and self.recent_manual_cb.isChecked(),
        )
        self.thread.finished.connect(lambda msg, ok: self._show_launch_result(msg, ok))
        self.thread.start()
        add_recent_file(
            path,
            cfg.get('display_name', app_name),
            ctx_type,
            ctx_name,
            entry.get('context_category', ''),
            app_key=app_key,
        )
        self._refresh_recent_files()

    def _open_selected_recent_file(self):
        items = self.recent_table.selectedItems()
        if items:
            self._open_recent_file(items[0])

    def _refresh(self):
        self._refresh_recent_files()

    def _quick_launch(self, app_name):
        # Re-read apps.json so a default version changed in Settings applies immediately.
        self.apps_config = load_apps_config()
        cfg = self.apps_config.get(app_name)
        if cfg:
            cfg['_key'] = app_name
            self._run_launch(cfg)

    def _run_launch(self, cfg):
        self.thread = AppLauncherThread(cfg, self.pipeline_dir, project_root=self.project_root)
        self.thread.finished.connect(lambda msg, ok: self._show_launch_result(msg, ok))
        self.thread.start()

    def _show_launch_result(self, msg, ok):
        window = self.window()
        if hasattr(window, 'show_status'):
            window.show_status(msg, ok)

    def _open_yt_screensaver(self):
        from settings import get_setting
        url = get_setting('yt_screensaver_url', '')
        if url:
            webbrowser.open(url)
        else:
            window = self.window()
            if hasattr(window, 'show_status'):
                window.show_status('No YouTube Screensaver URL configured. Set it in Settings.', False)


class LaunchAppsPage(QWidget):
    def __init__(self, apps_config, pipeline_dir, project_root, parent=None):
        super().__init__(parent)
        self.apps_config = apps_config
        self.pipeline_dir = pipeline_dir
        self.project_root = project_root
        self._context = None
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)

        header = QHBoxLayout()
        title = QLabel('Launch Application')
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title.setFont(title_font)
        header.addWidget(title)
        header.addStretch()
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.setMinimumHeight(32)
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.clicked.connect(self._refresh)
        header.addWidget(self.refresh_btn)
        layout.addLayout(header)
        layout.addSpacing(8)

        ctx_group = QGroupBox('Context (optional)')
        ctx_layout = QVBoxLayout(ctx_group)

        ctx_row = QHBoxLayout()
        ctx_row.addWidget(QLabel('Context:'))
        self.ctx_combo = QComboBox()
        self.ctx_combo.addItems(['None', 'Shot', 'Asset', 'Light Rig'])
        self.ctx_combo.currentTextChanged.connect(self._on_context_type_change)
        ctx_row.addWidget(self.ctx_combo)

        self.ctx_shot_combo = QComboBox()
        self.ctx_shot_combo.setVisible(False)
        self.ctx_shot_combo.currentTextChanged.connect(self._update_context)
        ctx_row.addWidget(self.ctx_shot_combo)

        self.ctx_cat_combo = QComboBox()
        self.ctx_cat_combo.setVisible(False)
        self.ctx_cat_combo.currentTextChanged.connect(self._on_category_change)
        ctx_row.addWidget(self.ctx_cat_combo)

        self.ctx_asset_combo = QComboBox()
        self.ctx_asset_combo.setVisible(False)
        self.ctx_asset_combo.currentTextChanged.connect(self._update_context)
        ctx_row.addWidget(self.ctx_asset_combo)

        self.ctx_lightrig_combo = QComboBox()
        self.ctx_lightrig_combo.setVisible(False)
        self.ctx_lightrig_combo.currentTextChanged.connect(self._update_context)
        ctx_row.addWidget(self.ctx_lightrig_combo)

        ctx_row.addStretch()
        ctx_layout.addLayout(ctx_row)

        self.ctx_info = QLabel('')
        self.ctx_info.setObjectName('hint')
        ctx_layout.addWidget(self.ctx_info)

        layout.addWidget(ctx_group)
        layout.addSpacing(8)

        body = QHBoxLayout()

        self._launch_scroll = QScrollArea()
        self._launch_scroll.setWidgetResizable(True)
        self._launch_scroll.setFrameShape(QFrame.NoFrame)

        container = QWidget()
        container.setObjectName('launchContainer')
        container_layout = QGridLayout(container)
        container_layout.setSpacing(12)

        self._version_menus = {}
        self._version_labels = {}
        self._version_buttons = {}
        self._app_configs = {}

        if self.apps_config:
            from make_folders import app_enabled
            structure = get_project_structure(self.project_root)
            row = 0
            col = 0
            for name, cfg in self.apps_config.items():
                if not app_enabled(name, structure):
                    continue
                cfg['_key'] = name
                self._app_configs[name] = cfg
                btn_row = QHBoxLayout()
                launch_btn = QPushButton(cfg['display_name'])
                launch_btn.setMinimumHeight(48)
                launch_btn.setCursor(Qt.PointingHandCursor)
                launch_btn.setObjectName('appLaunchBtn')
                launch_btn.clicked.connect(lambda checked, c=cfg: self._launch(c))
                btn_row.addWidget(launch_btn, 1)
                versions = cfg.get('versions', {})
                if len(versions) > 1:
                    default_ver = cfg.get('default_version', next(iter(versions.keys())))
                    ver_data = versions.get(default_ver, {})
                    display_label = ver_data.get('label', default_ver) if isinstance(ver_data, dict) else default_ver
                    self._version_labels[name] = default_ver
                    version_btn = QPushButton(display_label)
                    version_btn.setMinimumHeight(48)
                    version_btn.setMinimumWidth(32)
                    version_btn.setCursor(Qt.PointingHandCursor)
                    version_btn.setObjectName('appVersionBtn')
                    menu = QMenu()
                    for ver_key, ver_data in versions.items():
                        label = ver_data.get('label', ver_key) if isinstance(ver_data, dict) else ver_key
                        action = menu.addAction(label)
                        action.triggered.connect(lambda checked, k=name, vk=ver_key: self._select_version(k, vk))
                    version_btn.setMenu(menu)
                    self._version_menus[name] = menu
                    self._version_buttons[name] = version_btn
                    btn_row.addWidget(version_btn)
                container_layout.addLayout(btn_row, row, col)
                col += 1
                if col >= 2:
                    col = 0
                    row += 1
            yt_btn = QPushButton('YT Screensaver')
            yt_btn.setMinimumHeight(48)
            yt_btn.setCursor(Qt.PointingHandCursor)
            yt_btn.clicked.connect(self._open_yt_screensaver)
            container_layout.addWidget(yt_btn, row, col)
            container_layout.setRowStretch(row + 1, 1)
        else:
            container_layout.addWidget(QLabel('No applications configured.'), 0, 0, 1, 2)
            container_layout.setRowStretch(1, 1)
        self._launch_scroll.setWidget(container)
        body.addWidget(self._launch_scroll, 1)
        layout.addLayout(body, 1)

        self._file_panel = FileBrowserPanel(self.project_root, self.apps_config, self.pipeline_dir)
        self._file_panel.setVisible(False)
        layout.addWidget(self._file_panel)

        self._populate_contexts()

    def _rebuild_buttons(self):
        container = self._launch_scroll.widget()
        if not container:
            return
        layout = container.layout()
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
            else:
                sub = item.layout()
                if sub:
                    while sub.count():
                        sub_item = sub.takeAt(0)
                        sw = sub_item.widget()
                        if sw:
                            sw.deleteLater()

        self._version_menus.clear()
        self._version_labels.clear()
        self._version_buttons.clear()
        self._app_configs.clear()

        self.apps_config = load_apps_config()

        if not self.apps_config:
            layout.addWidget(QLabel('No applications configured.'), 0, 0, 1, 2)
            layout.setRowStretch(1, 1)
            return

        from make_folders import app_enabled
        structure = get_project_structure(self.project_root)
        row = 0
        col = 0
        for name, cfg in self.apps_config.items():
            if not app_enabled(name, structure):
                continue
            cfg['_key'] = name
            self._app_configs[name] = cfg
            btn_row = QHBoxLayout()
            launch_btn = QPushButton(cfg['display_name'])
            launch_btn.setMinimumHeight(48)
            launch_btn.setCursor(Qt.PointingHandCursor)
            launch_btn.setObjectName('appLaunchBtn')
            launch_btn.clicked.connect(lambda checked, c=cfg: self._launch(c))
            btn_row.addWidget(launch_btn, 1)
            versions = cfg.get('versions', {})
            if len(versions) > 1:
                default_ver = cfg.get('default_version', next(iter(versions.keys())))
                ver_data = versions.get(default_ver, {})
                display_label = ver_data.get('label', default_ver) if isinstance(ver_data, dict) else default_ver
                self._version_labels[name] = default_ver
                version_btn = QPushButton(display_label)
                version_btn.setMinimumHeight(48)
                version_btn.setMinimumWidth(32)
                version_btn.setCursor(Qt.PointingHandCursor)
                version_btn.setObjectName('appVersionBtn')
                menu = QMenu()
                for ver_key, vd in versions.items():
                    label = vd.get('label', ver_key) if isinstance(vd, dict) else ver_key
                    action = menu.addAction(label)
                    action.triggered.connect(lambda checked, k=name, vk=ver_key: self._select_version(k, vk))
                version_btn.setMenu(menu)
                self._version_menus[name] = menu
                self._version_buttons[name] = version_btn
                btn_row.addWidget(version_btn)
            layout.addLayout(btn_row, row, col)
            col += 1
            if col >= 2:
                col = 0
                row += 1
        yt_btn = QPushButton('YT Screensaver')
        yt_btn.setMinimumHeight(48)
        yt_btn.setCursor(Qt.PointingHandCursor)
        yt_btn.clicked.connect(self._open_yt_screensaver)
        layout.addWidget(yt_btn, row, col)
        layout.setRowStretch(row + 1, 1)

    def _refresh(self):
        self._populate_contexts()

    def _populate_contexts(self):
        seq_dir = self.project_root / 'sequence'
        shots = _subdirs(seq_dir) if seq_dir.exists() else []
        self.ctx_shot_combo.clear()
        self.ctx_shot_combo.addItems(shots)

        from make_folders import NEW_ASSET_CATEGORY_LIST
        self.ctx_cat_combo.clear()
        self.ctx_cat_combo.addItems(NEW_ASSET_CATEGORY_LIST)

    def _on_context_type_change(self, text):
        self.ctx_shot_combo.setVisible(text == 'Shot')
        self.ctx_cat_combo.setVisible(text == 'Asset')
        self.ctx_asset_combo.setVisible(text == 'Asset')
        self.ctx_lightrig_combo.setVisible(text == 'Light Rig')
        if text == 'Asset':
            self._on_category_change(self.ctx_cat_combo.currentText())
        if text == 'Light Rig':
            self._populate_light_rigs()
        self._update_context()

    def _on_category_change(self, category):
        self.ctx_asset_combo.clear()
        asset_dir = self.project_root / 'asset' / category
        if asset_dir.exists():
            self.ctx_asset_combo.addItems(_subdirs(asset_dir))
        self._update_context()

    def _populate_light_rigs(self):
        self.ctx_lightrig_combo.clear()
        lightrigs_dir = self.project_root / 'lightrigs'
        if lightrigs_dir.exists():
            self.ctx_lightrig_combo.addItems(_subdirs(lightrigs_dir))

    def _update_context(self):
        ctx_type = self.ctx_combo.currentText()
        if ctx_type == 'None':
            self._context = None
            self.ctx_info.setText('No context — app launches without asset/shot working directory.')
            self._file_panel.setVisible(False)
            return

        if ctx_type == 'Shot':
            name = self.ctx_shot_combo.currentText()
            if not name:
                self._context = None
                self.ctx_info.setText('No shots available.')
                return
            path = self.project_root / 'sequence' / name
        elif ctx_type == 'Light Rig':
            name = self.ctx_lightrig_combo.currentText()
            if not name:
                self._context = None
                self.ctx_info.setText('No light rigs available.')
                return
            path = self.project_root / 'lightrigs' / name
        else:
            cat = self.ctx_cat_combo.currentText()
            name = self.ctx_asset_combo.currentText()
            if not name:
                self._context = None
                self.ctx_info.setText('No assets available in this category.')
                return
            path = self.project_root / 'asset' / cat / name

        self._context = {'type': ctx_type.lower().replace(' ', '_'), 'name': name, 'path': path}
        if ctx_type == 'Asset':
            self._context['category'] = self.ctx_cat_combo.currentText()
        self.ctx_info.setText(f'Launch context: {ctx_type} — {name}  ({path})')
        self._file_panel.setVisible(True)
        self._file_panel.set_directory(path, self._context)

    def _launch(self, cfg):
        key = cfg.get('_key', '')
        if key in self._version_labels:
            version = self._version_labels[key]
            cfg = dict(cfg)
            cfg['default_version'] = version
        self.thread = AppLauncherThread(
            cfg, self.pipeline_dir,
            project_root=self.project_root, context=self._context,
        )
        self.thread.finished.connect(lambda msg, ok: self._result(msg, ok))
        self.thread.start()

    def _select_version(self, app_key, version):
        self._version_labels[app_key] = version
        btn = self._version_buttons.get(app_key)
        if btn:
            cfg = self._app_configs.get(app_key, {})
            ver_data = cfg.get('versions', {}).get(version, {})
            label = ver_data.get('label', version) if isinstance(ver_data, dict) else version
            btn.setText(label)

    def _result(self, msg, ok):
        window = self.window()
        if hasattr(window, 'show_status'):
            window.show_status(msg, ok)

    def _open_yt_screensaver(self):
        from settings import get_setting
        url = get_setting('yt_screensaver_url', '')
        if url:
            webbrowser.open(url)
        else:
            window = self.window()
            if hasattr(window, 'show_status'):
                window.show_status('No YouTube Screensaver URL configured. Set it in Settings.', False)


class ShotExplorerPage(_BackgroundRefreshMixin, QWidget):
    def __init__(self, project_root, apps_config, pipeline_dir, parent=None):
        super().__init__(parent)
        self.project_root = project_root
        self.apps_config = apps_config
        self.pipeline_dir = pipeline_dir
        self._tracking = production_enabled(get_project_structure(project_root))
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)

        header = QHBoxLayout()
        title = QLabel('Shot Explorer')
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title.setFont(title_font)
        header.addWidget(title)
        header.addStretch()
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.setMinimumHeight(32)
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.clicked.connect(self._refresh)
        header.addWidget(self.refresh_btn)
        layout.addLayout(header)
        layout.addSpacing(8)

        toolbar = QHBoxLayout()
        self.new_btn = QPushButton('New Shot')
        self.new_btn.setMinimumHeight(32)
        self.new_btn.setCursor(Qt.PointingHandCursor)
        self.new_btn.clicked.connect(self._new_shot)
        toolbar.addWidget(self.new_btn)

        self.edit_btn = QPushButton('Edit Selected')
        self.edit_btn.setMinimumHeight(32)
        self.edit_btn.setCursor(Qt.PointingHandCursor)
        self.edit_btn.setEnabled(False)
        self.edit_btn.clicked.connect(self._edit_shot)
        toolbar.addWidget(self.edit_btn)
        toolbar.addStretch()
        layout.addLayout(toolbar)

        self.table = QTableWidget()
        self.table.setColumnCount(13)
        self.table.setHorizontalHeaderLabels(
            ['', 'Shot', 'Progress', 'Path', 'Frame Range', 'Frame Rate', 'Date', 'Focal Length', 'ISO', 'ND Filter', 'Light Rig', 'Description', 'Working Dirs']
        )
        self.table.setColumnHidden(2, not self._tracking)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.setIconSize(QPixmap(64, 64).size())
        self.table.setColumnWidth(0, 72)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setSortingEnabled(True)
        self.table.itemSelectionChanged.connect(self._on_selection_change)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        layout.addWidget(self.table, 1)

        self.file_browser = QGroupBox('Shot Files')
        fb_layout = QVBoxLayout(self.file_browser)
        self._file_panel = FileBrowserPanel(
            self.project_root, self.apps_config, self.pipeline_dir
        )
        fb_layout.addWidget(self._file_panel)
        layout.addWidget(self.file_browser, 1)
        self.file_browser.setVisible(False)

        self.refresh_async()

    def _new_shot(self):
        dialog = ShotDialog(self, project_root=self.project_root)
        if dialog.exec() != QDialog.Accepted:
            return
        data = dialog.result_data()
        name = data['name']

        from make_folders import make_working_directory

        shot_path = self.project_root / 'sequence' / name
        if shot_path.exists():
            self._status(f'Shot already exists: {name}', False)
            return

        try:
            make_working_directory(str(shot_path), get_project_structure(self.project_root))
            write_shot_meta(shot_path, {
                'frame_range': data['frame_range'],
                'frame_rate': data['frame_rate'],
                'date': data['date'],
                'focal_length': data['focal_length'],
                'iso': data['iso'],
                'nd_filter': data['nd_filter'],
                'light_rig': data['light_rig'],
                'description': data['description'],
            })
            self._refresh()
            self._status(f'Shot created: {name}', True)
        except Exception as e:
            self._status(f'Error: {e}', False)

    def _edit_shot(self):
        items = self.table.selectedItems()
        if not items:
            return
        row = items[0].row()
        shot_name = self.table.item(row, 1).text()
        shot_path = self.project_root / 'sequence' / shot_name
        meta = read_shot_meta(shot_path)

        dialog = ShotDialog(self, shot_name=shot_name, meta=meta, project_root=self.project_root)
        if dialog.exec() != QDialog.Accepted:
            return
        data = dialog.result_data()

        write_shot_meta(shot_path, {
            'frame_range': data['frame_range'],
            'frame_rate': data['frame_rate'],
            'date': data['date'],
            'focal_length': data['focal_length'],
            'iso': data['iso'],
            'nd_filter': data['nd_filter'],
            'light_rig': data['light_rig'],
            'description': data['description'],
        })
        self._refresh()
        self._status(f'Metadata updated: {shot_name}', True)

    def _on_selection_change(self):
        items = self.table.selectedItems()
        self.edit_btn.setEnabled(bool(items))
        if items:
            row = items[0].row()
            shot_name = self.table.item(row, 1).text()
            shot_path = self.project_root / 'sequence' / shot_name
            ctx = {'type': 'shot', 'name': shot_name, 'path': shot_path}
            self._file_panel.set_directory(shot_path, context=ctx)
            self.file_browser.setTitle(f'Files: {shot_name}')
            self.file_browser.setVisible(True)
        else:
            self._file_panel.clear()
            self.file_browser.setVisible(False)

    def _scan_job(self):
        project_root, tracking = self.project_root, self._tracking

        def scan():
            seq_dir = project_root / 'sequence'
            if not seq_dir.exists():
                return None
            rows = []
            for name in _subdirs(seq_dir):
                shot_path = seq_dir / name
                meta = read_shot_meta(shot_path)
                score = ''
                if tracking:
                    prod = read_production(shot_path)
                    if not prod:
                        prod = {cat: 'Not started' for cat in SHOT_CATEGORIES}
                        write_production(shot_path, prod)
                    score = production_score(prod)
                working_count = len(_subdirs(shot_path, sort=False))
                rows.append((
                    name, _thumb_key(shot_path), score,
                    str(shot_path.relative_to(project_root)),
                    meta['frame_range'], meta['frame_rate'], meta.get('date', ''),
                    meta['focal_length'], meta['iso'], meta['nd_filter'],
                    meta.get('light_rig', ''), meta['description'], f'{working_count} dirs',
                ))
            return rows
        return scan

    def _populate(self, rows):
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        if rows is None:
            return
        self.table.setRowCount(len(rows))
        for i, (name, thumb, score, *cells) in enumerate(rows):
            self.table.setRowHeight(i, 64)
            self.table.setItem(i, 0, _thumb_item(thumb))
            self.table.setItem(i, 1, QTableWidgetItem(name))
            score_item = _SortItem(score, int(score.replace('%', '')) if score else None)
            color = _score_color(score)
            if color:
                score_item.setForeground(color)
            self.table.setItem(i, 2, score_item)
            for j, text in enumerate(cells, start=3):
                self.table.setItem(i, j, QTableWidgetItem(text))
        self.table.resizeColumnsToContents()
        self.table.setColumnWidth(0, 72)
        self.table.setColumnWidth(3, max(self.table.columnWidth(3), 200))
        self.table.setColumnWidth(12, max(self.table.columnWidth(12), 200))
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.setSortingEnabled(True)

    def _context_menu(self, pos):
        item = self.table.itemAt(pos)
        if not item:
            return
        row = item.row()
        shot_name = self.table.item(row, 1).text()
        shot_path = self.project_root / 'sequence' / shot_name
        prod = read_production(shot_path) if self._tracking else {}

        menu = QMenu(self)
        _add_explorer_action(menu, shot_path)
        menu.addSeparator()

        for cat in (SHOT_CATEGORIES if self._tracking else []):
            status = prod.get(cat, 'Not started')
            cat_menu = menu.addMenu(f'{cat}: {status}')
            for s in PRODUCTION_STATUSES + ['Not applicable']:
                action = cat_menu.addAction(s)
                action.setData((cat, s))
                if s == status:
                    font = action.font()
                    font.setBold(True)
                    action.setFont(font)

        menu.addSeparator()
        set_thumb = menu.addAction('Set Thumbnail...')
        thumb_path = shot_path / '_thumbnail.png'
        remove_thumb = None
        if thumb_path.exists():
            remove_thumb = menu.addAction('Remove Thumbnail')

        action = menu.exec(self.table.viewport().mapToGlobal(pos))
        if action and action.data():
            cat, status = action.data()
            prod[cat] = status
            write_production(shot_path, prod)
            self._refresh()
        elif action == set_thumb:
            self._set_thumbnail(shot_path)
        elif remove_thumb and action == remove_thumb:
            thumb_path.unlink()
            self._refresh()

    def _set_thumbnail(self, item_path):
        from PySide6.QtWidgets import QFileDialog
        file_path, _ = QFileDialog.getOpenFileName(
            self, 'Select Thumbnail', str(item_path),
            'Images (*.png *.jpg *.jpeg *.bmp *.tiff *.exr);;All Files (*)'
        )
        if not file_path:
            return
        from pipeline_app import convert_exr_to_png
        if file_path.lower().endswith('.exr'):
            if not convert_exr_to_png(file_path, item_path / '_thumbnail.png'):
                self._status('Failed to convert EXR file', False)
                return
        else:
            import shutil
            shutil.copy2(file_path, item_path / '_thumbnail.png')
        self._refresh()

    def _status(self, msg, ok=True):
        window = self.window()
        if hasattr(window, 'show_status'):
            window.show_status(msg, ok)


class LightRigsPage(_BackgroundRefreshMixin, QWidget):
    def __init__(self, project_root, apps_config, pipeline_dir, parent=None):
        super().__init__(parent)
        self.project_root = project_root
        self.apps_config = apps_config
        self.pipeline_dir = pipeline_dir
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)

        header = QHBoxLayout()
        title = QLabel('Light Rigs')
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title.setFont(title_font)
        header.addWidget(title)
        header.addStretch()
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.setMinimumHeight(32)
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.clicked.connect(self._refresh)
        header.addWidget(self.refresh_btn)
        layout.addLayout(header)
        layout.addSpacing(8)

        toolbar = QHBoxLayout()
        new_btn = QPushButton('New Light Rig')
        new_btn.setMinimumHeight(32)
        new_btn.setCursor(Qt.PointingHandCursor)
        new_btn.clicked.connect(self._new_rig)
        toolbar.addWidget(new_btn)
        self.edit_btn = QPushButton('Edit')
        self.edit_btn.setMinimumHeight(32)
        self.edit_btn.setCursor(Qt.PointingHandCursor)
        self.edit_btn.setEnabled(False)
        self.edit_btn.clicked.connect(self._edit_rig)
        toolbar.addWidget(self.edit_btn)
        toolbar.addStretch()
        layout.addLayout(toolbar)

        self.table = QTableWidget()
        self.table.setColumnCount(8)
        self.table.setHorizontalHeaderLabels(
            ['', 'Name', 'Date', 'Time of Day', 'Description', 'HDRI', 'Photogrammetry', 'USD Scene']
        )
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.setIconSize(QPixmap(64, 64).size())
        self.table.setColumnWidth(0, 72)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setSortingEnabled(True)
        self.table.itemSelectionChanged.connect(self._on_selection_change)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        layout.addWidget(self.table, 1)

        self.file_browser = QGroupBox('Light Rig Files')
        fb_layout = QVBoxLayout(self.file_browser)
        self._file_panel = FileBrowserPanel(
            self.project_root, self.apps_config, self.pipeline_dir
        )
        fb_layout.addWidget(self._file_panel)
        layout.addWidget(self.file_browser, 1)
        self.file_browser.setVisible(False)

        self.refresh_async()

    def _new_rig(self):
        dialog = LightRigDialog(self, project_root=self.project_root)
        if dialog.exec() != QDialog.Accepted:
            return
        data = dialog.result_data()
        name = data['name']

        from make_folders import make_light_rig_directory

        rig_path = self.project_root / 'lightrigs' / name
        if rig_path.exists():
            self._status(f'Light rig already exists: {name}', False)
            return

        try:
            make_light_rig_directory(str(rig_path), get_project_structure(self.project_root))
            hdri_src = data.get('hdri_path', '')
            hdri_rel = ''
            if hdri_src and os.path.isfile(hdri_src):
                hdri_dir = rig_path / 'hdri'
                hdri_filename = os.path.basename(hdri_src)
                hdri_dest = hdri_dir / hdri_filename
                shutil.copy2(hdri_src, str(hdri_dest))
                hdri_rel = f'hdri/{hdri_filename}'
                if hdri_src.lower().endswith('.exr'):
                    from pipeline_app import convert_exr_to_png
                    thumb_path = rig_path / '_thumbnail.png'
                    convert_exr_to_png(hdri_src, str(thumb_path))
            photogrammetry_src = data.get('photogrammetry_path', '')
            photogrammetry_rel = ''
            if photogrammetry_src and os.path.isfile(photogrammetry_src):
                photogrammetry_dir = rig_path / 'photogrammetry'
                photogrammetry_filename = os.path.basename(photogrammetry_src)
                photogrammetry_dest = photogrammetry_dir / photogrammetry_filename
                shutil.copy2(photogrammetry_src, str(photogrammetry_dest))
                photogrammetry_rel = f'photogrammetry/{photogrammetry_filename}'
            usd_src = data.get('usd_scene_path', '')
            usd_rel = ''
            if usd_src and os.path.isfile(usd_src):
                usd_dir = rig_path / 'usd_scene'
                usd_filename = os.path.basename(usd_src)
                usd_dest = usd_dir / usd_filename
                shutil.copy2(usd_src, str(usd_dest))
                usd_rel = f'usd_scene/{usd_filename}'
            write_light_rig_meta(rig_path, {
                'name': name,
                'date': data['date'],
                'time_of_day': data['time_of_day'],
                'lighting_description': data['lighting_description'],
                'hdri_path': hdri_rel,
                'photogrammetry_path': photogrammetry_rel,
                'usd_scene_path': usd_rel,
            })
            self._refresh()
            self._status(f'Light rig created: {name}', True)
        except Exception as e:
            self._status(f'Error: {e}', False)

    def _edit_rig(self):
        items = self.table.selectedItems()
        if not items:
            return
        row = items[0].row()
        rig_name = self.table.item(row, 1).text()
        rig_path = self.project_root / 'lightrigs' / rig_name
        meta = read_light_rig_meta(rig_path)

        dialog = LightRigDialog(
            self, project_root=self.project_root,
            rig_name=rig_name, meta=meta,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        data = dialog.result_data()

        hdri_src = data.get('hdri_path', '')
        hdri_rel = meta.get('hdri_path', '')
        if hdri_src and os.path.isfile(hdri_src) and not hdri_src.startswith(str(rig_path)):
            hdri_dir = rig_path / 'hdri'
            hdri_dir.mkdir(exist_ok=True)
            hdri_filename = os.path.basename(hdri_src)
            hdri_dest = hdri_dir / hdri_filename
            shutil.copy2(hdri_src, str(hdri_dest))
            hdri_rel = f'hdri/{hdri_filename}'
            if hdri_src.lower().endswith('.exr'):
                from pipeline_app import convert_exr_to_png
                thumb_path = rig_path / '_thumbnail.png'
                convert_exr_to_png(hdri_src, str(thumb_path))

        photogrammetry_src = data.get('photogrammetry_path', '')
        photogrammetry_rel = meta.get('photogrammetry_path', '')
        if photogrammetry_src and os.path.isfile(photogrammetry_src) and not photogrammetry_src.startswith(str(rig_path)):
            photogrammetry_dir = rig_path / 'photogrammetry'
            photogrammetry_dir.mkdir(exist_ok=True)
            photogrammetry_filename = os.path.basename(photogrammetry_src)
            photogrammetry_dest = photogrammetry_dir / photogrammetry_filename
            shutil.copy2(photogrammetry_src, str(photogrammetry_dest))
            photogrammetry_rel = f'photogrammetry/{photogrammetry_filename}'

        usd_src = data.get('usd_scene_path', '')
        usd_rel = meta.get('usd_scene_path', '')
        if usd_src and os.path.isfile(usd_src) and not usd_src.startswith(str(rig_path)):
            usd_dir = rig_path / 'usd_scene'
            usd_dir.mkdir(exist_ok=True)
            usd_filename = os.path.basename(usd_src)
            usd_dest = usd_dir / usd_filename
            shutil.copy2(usd_src, str(usd_dest))
            usd_rel = f'usd_scene/{usd_filename}'

        write_light_rig_meta(rig_path, {
            'name': data['name'],
            'date': data['date'],
            'time_of_day': data['time_of_day'],
            'lighting_description': data['lighting_description'],
            'hdri_path': hdri_rel,
            'photogrammetry_path': photogrammetry_rel,
            'usd_scene_path': usd_rel,
        })
        self._refresh()
        self._status(f'Light rig updated: {rig_name}', True)

    def _on_selection_change(self):
        items = self.table.selectedItems()
        self.edit_btn.setEnabled(bool(items))
        if items:
            row = items[0].row()
            rig_name = self.table.item(row, 1).text()
            rig_path = self.project_root / 'lightrigs' / rig_name
            ctx = {'type': 'light_rig', 'name': rig_name, 'path': rig_path}
            self._file_panel.set_directory(rig_path, context=ctx)
            self.file_browser.setTitle(f'Files: {rig_name}')
            self.file_browser.setVisible(True)
        else:
            self._file_panel.clear()
            self.file_browser.setVisible(False)

    def _context_menu(self, pos):
        item = self.table.itemAt(pos)
        if not item:
            return
        row = item.row()
        rig_name = self.table.item(row, 1).text()
        rig_path = self.project_root / 'lightrigs' / rig_name
        menu = QMenu(self)
        _add_explorer_action(menu, rig_path)
        menu.addSeparator()
        thumb_action = menu.addAction('Set Thumbnail...')
        edit_action = menu.addAction('Edit Light Rig...')
        action = menu.exec(self.table.viewport().mapToGlobal(pos))
        if action == thumb_action:
            self._set_thumbnail(rig_path)
        elif action == edit_action:
            self.table.selectRow(row)
            self._edit_rig()

    def _set_thumbnail(self, rig_path):
        from PySide6.QtWidgets import QFileDialog
        file_path, _ = QFileDialog.getOpenFileName(
            self, 'Select Thumbnail', str(rig_path),
            'Images (*.png *.jpg *.jpeg *.bmp *.tiff *.exr);;All Files (*)'
        )
        if not file_path:
            return
        from pipeline_app import convert_exr_to_png
        if file_path.lower().endswith('.exr'):
            if not convert_exr_to_png(file_path, rig_path / '_thumbnail.png'):
                self._status('Failed to convert EXR file', False)
                return
        else:
            import shutil
            shutil.copy2(file_path, rig_path / '_thumbnail.png')
        self._refresh()

    def _scan_job(self):
        project_root = self.project_root

        def scan():
            lightrigs_dir = project_root / 'lightrigs'
            if not lightrigs_dir.exists():
                return None
            rigs = _subdirs(lightrigs_dir)
            rows = []
            for name in rigs:
                rig_path = lightrigs_dir / name
                meta = read_light_rig_meta(rig_path)
                rows.append((
                    name, _thumb_key(rig_path),
                    meta.get('date', ''), meta.get('time_of_day', ''),
                    meta.get('lighting_description', ''), meta.get('hdri_path', ''),
                    meta.get('photogrammetry_path', ''), meta.get('usd_scene_path', ''),
                ))
            return rows
        return scan

    def _populate(self, rows):
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        if rows is None:
            return
        self.table.setRowCount(len(rows))
        for i, (name, thumb, *cells) in enumerate(rows):
            self.table.setRowHeight(i, 64)
            self.table.setItem(i, 0, _thumb_item(thumb))
            self.table.setItem(i, 1, QTableWidgetItem(name))
            for j, text in enumerate(cells, start=2):
                self.table.setItem(i, j, QTableWidgetItem(text))
        self.table.resizeColumnsToContents()
        self.table.setColumnWidth(0, 72)
        self.table.setColumnWidth(4, max(self.table.columnWidth(4), 250))
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.setSortingEnabled(True)

    def _status(self, msg, ok=True):
        window = self.window()
        if hasattr(window, 'show_status'):
            window.show_status(msg, ok)


class AssetExplorerPage(_BackgroundRefreshMixin, QWidget):
    def __init__(self, project_root, apps_config, pipeline_dir, parent=None):
        super().__init__(parent)
        self.project_root = project_root
        self.apps_config = apps_config
        self.pipeline_dir = pipeline_dir
        self._tracking = production_enabled(get_project_structure(project_root))
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)

        header = QHBoxLayout()
        title = QLabel('Asset Explorer')
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title.setFont(title_font)
        header.addWidget(title)
        header.addStretch()
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.setMinimumHeight(32)
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.clicked.connect(self._refresh)
        header.addWidget(self.refresh_btn)
        layout.addLayout(header)
        layout.addSpacing(8)

        toolbar = QHBoxLayout()
        self.new_btn = QPushButton('New Asset')
        self.new_btn.setMinimumHeight(32)
        self.new_btn.setCursor(Qt.PointingHandCursor)
        self.new_btn.clicked.connect(self._new_asset)
        toolbar.addWidget(self.new_btn)
        self.edit_btn = QPushButton('Edit')
        self.edit_btn.setMinimumHeight(32)
        self.edit_btn.setCursor(Qt.PointingHandCursor)
        self.edit_btn.setEnabled(False)
        self.edit_btn.clicked.connect(self._edit_asset)
        toolbar.addWidget(self.edit_btn)

        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel('Category:'))
        self.filter_combo = QComboBox()
        from make_folders import NEW_ASSET_CATEGORY_LIST
        self.filter_combo.addItems(['All'] + list(NEW_ASSET_CATEGORY_LIST))
        self.filter_combo.currentTextChanged.connect(self._refresh)
        filter_row.addWidget(self.filter_combo)
        toolbar.addLayout(filter_row)
        toolbar.addStretch()
        layout.addLayout(toolbar)

        self.table = QTableWidget()
        self.table.setColumnCount(7)
        self.table.setHorizontalHeaderLabels(['', 'Asset', 'Progress', 'Category', 'Path', 'Working Dirs', '_folder'])
        self.table.setColumnHidden(2, not self._tracking)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.setIconSize(QPixmap(64, 64).size())
        self.table.setColumnWidth(0, 72)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        self.table.setColumnHidden(6, True)
        self.table.setSortingEnabled(True)
        self.table.itemSelectionChanged.connect(self._on_selection_change)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        layout.addWidget(self.table, 1)

        self.file_browser = QGroupBox('Asset Files')
        fb_layout = QVBoxLayout(self.file_browser)
        self._file_panel = FileBrowserPanel(
            self.project_root, self.apps_config, self.pipeline_dir
        )
        fb_layout.addWidget(self._file_panel)
        layout.addWidget(self.file_browser, 1)
        self.file_browser.setVisible(False)

        self.refresh_async()

    def _new_asset(self):
        dialog = AssetDialog(self)
        if dialog.exec() != QDialog.Accepted:
            return
        data = dialog.result_data()
        category = data['category']
        folder_name = data['folder_name']
        display_name = data['display_name']

        from make_folders import make_working_directory

        asset_path = self.project_root / 'asset' / category / folder_name
        if asset_path.exists():
            self._status(f'Asset already exists: {category}/{folder_name}', False)
            return

        try:
            make_working_directory(str(asset_path), get_project_structure(self.project_root))
            write_asset_meta(asset_path, {
                'display_name': display_name,
                'folder_name': folder_name,
            })
            self._refresh()
            self._status(f'Asset created: {category}/{display_name}', True)
        except Exception as e:
            self._status(f'Error: {e}', False)

    def _edit_asset(self):
        items = self.table.selectedItems()
        if not items:
            return
        row = items[0].row()
        folder_name = self.table.item(row, 6).text()
        cat = self.table.item(row, 3).text()
        asset_path = self.project_root / 'asset' / cat / folder_name
        meta = read_asset_meta(asset_path)

        dialog = AssetDialog(self, category=cat, asset_name=folder_name, meta=meta)
        if dialog.exec() != QDialog.Accepted:
            return
        data = dialog.result_data()

        write_asset_meta(asset_path, {
            'display_name': data['display_name'],
            'folder_name': folder_name,
        })
        self._refresh()
        self._status(f'Asset updated: {folder_name}', True)

    def _on_selection_change(self):
        items = self.table.selectedItems()
        self.edit_btn.setEnabled(bool(items))
        if items:
            row = items[0].row()
            display_name = self.table.item(row, 1).text()
            cat = self.table.item(row, 3).text()
            folder_name = self.table.item(row, 6).text()
            asset_path = self.project_root / 'asset' / cat / folder_name
            ctx = {'type': 'asset', 'name': folder_name, 'path': asset_path, 'category': cat}
            self._file_panel.set_directory(asset_path, context=ctx)
            self.file_browser.setTitle(f'Files: {display_name}')
            self.file_browser.setVisible(True)
        else:
            self._file_panel.clear()
            self.file_browser.setVisible(False)

    def _scan_job(self):
        project_root, tracking = self.project_root, self._tracking
        selected = self.filter_combo.currentText()

        def scan():
            asset_dir = project_root / 'asset'
            if not asset_dir.exists():
                return None
            rows = []
            for cat_folder in _subdirs(asset_dir, sort=False):
                cat_dir = asset_dir / cat_folder
                if selected != 'All' and cat_dir.name != selected:
                    continue
                for asset_name in _subdirs(cat_dir):
                    asset = cat_dir / asset_name
                    meta = read_asset_meta(asset)
                    score = ''
                    if tracking:
                        prod = read_production(asset)
                        if not prod:
                            prod = {cat_name: 'Not applicable' if info == 'optional' else 'Not started'
                                    for cat_name, info in ASSET_CATEGORIES.items()}
                            write_production(asset, prod)
                        score = production_score(prod)
                    working_count = len(_subdirs(asset, sort=False, private=True))
                    rows.append((asset.name, meta.get('display_name', asset.name), cat_dir.name,
                                 str(asset.relative_to(project_root)), score, f'{working_count} dirs',
                                 _thumb_key(asset)))
            return rows
        return scan

    def _populate(self, rows):
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        if rows is None:
            return
        self.table.setRowCount(len(rows))
        for i, (folder_name, display_name, cat, path, score, count, thumb) in enumerate(rows):
            self.table.setRowHeight(i, 64)
            self.table.setItem(i, 0, _thumb_item(thumb))
            self.table.setItem(i, 1, QTableWidgetItem(display_name))
            score_item = _SortItem(score, int(score.replace('%', '')) if score else None)
            color = _score_color(score)
            if color:
                score_item.setForeground(color)
            self.table.setItem(i, 2, score_item)
            self.table.setItem(i, 3, QTableWidgetItem(cat))
            self.table.setItem(i, 4, QTableWidgetItem(path))
            self.table.setItem(i, 5, QTableWidgetItem(count))
            self.table.setItem(i, 6, QTableWidgetItem(folder_name))
        self.table.resizeColumnsToContents()
        self.table.setColumnWidth(0, 72)
        self.table.setColumnWidth(4, max(self.table.columnWidth(4), 300))
        self.table.setSortingEnabled(True)

    def _context_menu(self, pos):
        item = self.table.itemAt(pos)
        if not item:
            return
        row = item.row()
        folder_name = self.table.item(row, 6).text()
        cat = self.table.item(row, 3).text()
        asset_path = self.project_root / 'asset' / cat / folder_name
        prod = read_production(asset_path) if self._tracking else {}

        menu = QMenu(self)
        _add_explorer_action(menu, asset_path)
        menu.addSeparator()
        edit_action = menu.addAction('Edit Asset...')

        for cat_name, cat_type in (ASSET_CATEGORIES.items() if self._tracking else []):
            status = prod.get(cat_name, 'Not started')
            label = f'{cat_name} ({cat_type})' if cat_type == 'optional' else cat_name
            cat_menu = menu.addMenu(f'{label}: {status}')
            for s in PRODUCTION_STATUSES + ['Not applicable']:
                action = cat_menu.addAction(s)
                action.setData((cat_name, s))
                if s == status:
                    font = action.font()
                    font.setBold(True)
                    action.setFont(font)

        menu.addSeparator()
        set_thumb = menu.addAction('Set Thumbnail...')
        thumb_path = asset_path / '_thumbnail.png'
        remove_thumb = None
        if thumb_path.exists():
            remove_thumb = menu.addAction('Remove Thumbnail')

        action = menu.exec(self.table.viewport().mapToGlobal(pos))
        if action == edit_action:
            self.table.selectRow(row)
            self._edit_asset()
        elif action and action.data():
            cat_name, status = action.data()
            prod[cat_name] = status
            write_production(asset_path, prod)
            self._refresh()
        elif action == set_thumb:
            self._set_thumbnail(asset_path)
        elif remove_thumb and action == remove_thumb:
            thumb_path.unlink()
            self._refresh()

    def _set_thumbnail(self, item_path):
        from PySide6.QtWidgets import QFileDialog
        file_path, _ = QFileDialog.getOpenFileName(
            self, 'Select Thumbnail', str(item_path),
            'Images (*.png *.jpg *.jpeg *.bmp *.tiff *.exr);;All Files (*)'
        )
        if not file_path:
            return
        from pipeline_app import convert_exr_to_png
        if file_path.lower().endswith('.exr'):
            if not convert_exr_to_png(file_path, item_path / '_thumbnail.png'):
                self._status('Failed to convert EXR file', False)
                return
        else:
            import shutil
            shutil.copy2(file_path, item_path / '_thumbnail.png')
        self._refresh()

    def _status(self, msg, ok=True):
        window = self.window()
        if hasattr(window, 'show_status'):
            window.show_status(msg, ok)


CONTEXT_ENV_KEYS = [
    'MAZE_CONTEXT_TYPE', 'MAZE_CONTEXT_NAME', 'MAZE_CONTEXT_PATH',
    'PIPELINE_DIR', 'START_FRAME', 'END_FRAME', 'FRAME_RATE',
    'HOUDINI_JOB', 'JOB', 'MAYA_PROJECT',
]

ENV_DESCRIPTIONS = {
    'MZE': 'Root directory of the project (short alias)',
    'MAZE_PROJECT_ROOT': 'Root directory of the project',
    'MAZE_PROJECT': 'Project folder name',
    'MAZE_PIPELINE': 'Pipeline tools directory (main install)',
    'MAZE_PROJECT_PIPELINE': 'Project-level pipeline tools (overrides main)',
    'MAZE_ASSETS': 'Asset storage directory',
    'MAZE_SEQUENCES': 'Shot sequences directory',
    'MAZE_ONSET': 'On-set data directory',
    'MAZE_IO': 'Import/export directory',
    'MAZE_DEVELOPMENT': 'Development workspace',
    'MAZE_RND': 'Research and development directory',
    'MAZE_MISC': 'Miscellaneous files directory',
    'MAZE_CONTEXT_TYPE': 'Context type (shot or asset)',
    'MAZE_CONTEXT_NAME': 'Current shot or asset name',
    'MAZE_CONTEXT_PATH': 'Full path to the context directory',
    'PIPELINE_DIR': 'Pipeline root directory',
    'START_FRAME': 'Shot start frame',
    'END_FRAME': 'Shot end frame',
    'FRAME_RATE': 'Shot frame rate',
    'HOUDINI_JOB': 'Houdini job directory',
    'JOB': 'Generic job directory (Houdini)',
    'MAYA_PROJECT': 'Maya project directory',
}


import os
from recent_files import load_recent_files, clear_recent_files


class RecentFilesPage(QWidget):
    def __init__(self, project_root, parent=None):
        super().__init__(parent)
        self.project_root = project_root
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)

        header = QHBoxLayout()
        title = QLabel('Recent Files')
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title.setFont(title_font)
        header.addWidget(title)
        header.addStretch()
        refresh_btn = QPushButton('Refresh')
        refresh_btn.setMinimumHeight(32)
        refresh_btn.setCursor(Qt.PointingHandCursor)
        refresh_btn.clicked.connect(self._refresh)
        header.addWidget(refresh_btn)
        clear_btn = QPushButton('Clear History')
        clear_btn.setCursor(Qt.PointingHandCursor)
        clear_btn.clicked.connect(self._clear_history)
        header.addWidget(clear_btn)
        layout.addLayout(header)
        layout.addSpacing(8)

        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(['File', 'App', 'Context', 'Opened'])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.itemDoubleClicked.connect(self._open_file)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        layout.addWidget(self.table, 1)

        self._refresh()

    def _refresh(self):
        files = load_recent_files()
        self.table.setRowCount(len(files))
        for i, f in enumerate(files):
            item0 = QTableWidgetItem(f.get('display_name', f.get('path', '')))
            item0.setData(Qt.UserRole, f.get('path', ''))
            self.table.setItem(i, 0, item0)
            self.table.setItem(i, 1, QTableWidgetItem(f.get('app_name', '')))
            ctx = f.get('context_type', '')
            ctx_name = f.get('context_name', '')
            ctx_display = f'{ctx}: {ctx_name}' if ctx and ctx_name else (ctx or '-')
            self.table.setItem(i, 2, QTableWidgetItem(ctx_display))
            ts = f.get('timestamp', 0)
            date_str = time.strftime('%Y-%m-%d %H:%M', time.localtime(ts)) if ts else '-'
            self.table.setItem(i, 3, QTableWidgetItem(date_str))
        self.table.resizeColumnsToContents()

    def _open_file(self, item):
        path = item.data(Qt.UserRole)
        if path and os.path.exists(path):
            os.startfile(path) if os.name == 'nt' else subprocess.Popen(['xdg-open', path])

    def _clear_history(self):
        clear_recent_files()
        self._refresh()

    def _context_menu(self, pos):
        item = self.table.itemAt(pos)
        if not item:
            return
        path = item.data(Qt.UserRole)
        menu = QMenu(self)
        _add_explorer_action(menu, path)
        menu.exec(self.table.viewport().mapToGlobal(pos))


class PreviewPage(QWidget):
    def __init__(self, project_root, pipeline_dir, apps_config=None, parent=None):
        super().__init__(parent)
        self.project_root = project_root
        self.pipeline_dir = pipeline_dir
        self.apps_config = apps_config or {}
        self._sequences = []
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel('Preview')
        title.setObjectName('sectionTitle')
        header.addWidget(title)
        header.addStretch()
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.setMinimumHeight(32)
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.clicked.connect(self._refresh_contexts)
        header.addWidget(self.refresh_btn)
        layout.addLayout(header)

        # Same Shots / Assets picker as the Render tab.
        self.ctx_tabs = QTabWidget()
        shots_tab = QWidget()
        shot_row = QHBoxLayout(shots_tab)
        shot_row.addWidget(QLabel('Shot:'))
        self.shot_combo = QComboBox()
        self.shot_combo.setMinimumWidth(260)
        self.shot_combo.currentTextChanged.connect(self._on_context_changed)
        shot_row.addWidget(self.shot_combo, 1)
        self.ctx_tabs.addTab(shots_tab, 'Shots')

        from make_folders import NEW_ASSET_CATEGORY_LIST
        assets_tab = QWidget()
        asset_row = QHBoxLayout(assets_tab)
        asset_row.addWidget(QLabel('Category:'))
        self.asset_cat_combo = QComboBox()
        self.asset_cat_combo.addItems(NEW_ASSET_CATEGORY_LIST)
        self.asset_cat_combo.currentTextChanged.connect(self._on_asset_category_changed)
        asset_row.addWidget(self.asset_cat_combo)
        asset_row.addWidget(QLabel('Asset:'))
        self.asset_combo = QComboBox()
        self.asset_combo.setMinimumWidth(260)
        self.asset_combo.currentTextChanged.connect(self._on_context_changed)
        asset_row.addWidget(self.asset_combo, 1)
        self.ctx_tabs.addTab(assets_tab, 'Assets')

        from settings import get_setting
        if get_setting('preview_context_type', 'shot') == 'asset':
            self.ctx_tabs.setCurrentIndex(1)
        self.ctx_tabs.currentChanged.connect(self._on_context_tab_changed)
        layout.addWidget(self.ctx_tabs)

        self.seq_list = QTreeWidget()
        self.seq_list.setHeaderLabels(['Name', 'Format', 'Frames', 'Folder', 'Warning'])
        self.seq_list.setSelectionMode(QTreeWidget.SingleSelection)
        self.seq_list.setAlternatingRowColors(True)
        self.seq_list.itemDoubleClicked.connect(self._open_in_mplay)
        self.seq_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.seq_list.customContextMenuRequested.connect(self._context_menu)
        self.seq_list.setColumnWidth(0, 280)
        self.seq_list.setColumnWidth(2, 60)
        self.seq_list.setColumnWidth(3, 280)
        self.seq_list.header().setStretchLastSection(False)
        layout.addWidget(self.seq_list, 1)

        btn_row = QHBoxLayout()
        self.open_btn = QPushButton('Open in MPlay')
        self.open_btn.setMinimumHeight(36)
        self.open_btn.setCursor(Qt.PointingHandCursor)
        self.open_btn.setEnabled(False)
        self.open_btn.clicked.connect(self._open_in_mplay)
        btn_row.addWidget(self.open_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        self.status_label = QLabel('')
        self.status_label.setStyleSheet('color: #888;')
        layout.addWidget(self.status_label)

        self.seq_list.itemSelectionChanged.connect(
            lambda: self.open_btn.setEnabled(bool(self.seq_list.selectedItems()))
        )

        self._refresh_contexts()

    def _refresh_contexts(self):
        current = self.shot_combo.currentText()
        self.shot_combo.blockSignals(True)
        self.shot_combo.clear()
        seq_dir = self.project_root / 'sequence'
        if seq_dir.exists():
            shots = sorted(
                d.name for d in seq_dir.iterdir()
                if d.is_dir() and not d.name.startswith('_')
            )
            self.shot_combo.addItems(shots)
        idx = self.shot_combo.findText(current)
        if idx >= 0:
            self.shot_combo.setCurrentIndex(idx)
        self.shot_combo.blockSignals(False)
        self._fill_assets(self.asset_combo.currentText())
        self._on_context_changed()

    def _fill_assets(self, keep=''):
        self.asset_combo.blockSignals(True)
        self.asset_combo.clear()
        asset_dir = self.project_root / 'asset' / self.asset_cat_combo.currentText()
        if asset_dir.exists():
            self.asset_combo.addItems(_subdirs(asset_dir))
        idx = self.asset_combo.findText(keep) if keep else -1
        self.asset_combo.setCurrentIndex(idx if idx >= 0 else (0 if self.asset_combo.count() else -1))
        self.asset_combo.blockSignals(False)

    def _on_asset_category_changed(self, _category):
        self._fill_assets()
        self._on_context_changed()

    def _on_context_tab_changed(self, _index):
        from settings import set_setting
        set_setting('preview_context_type', self._context_type())
        self._on_context_changed()

    def _context_type(self):
        return 'asset' if self.ctx_tabs.currentIndex() == 1 else 'shot'

    def _context(self):
        """(type, name, path) of the active sub-tab's selection, or None."""
        if self._context_type() == 'asset':
            name = self.asset_combo.currentText()
            if not name:
                return None
            return 'asset', name, self.project_root / 'asset' / self.asset_cat_combo.currentText() / name
        name = self.shot_combo.currentText()
        if not name:
            return None
        return 'shot', name, self.project_root / 'sequence' / name

    def _on_context_changed(self, _text=''):
        self.seq_list.clear()
        self._sequences = []
        ctx = self._context()
        if not ctx:
            self.status_label.setText(f'No {self._context_type()} selected')
            return
        shot_path = ctx[2]
        try:
            sequences = discover_image_sequences(shot_path)
        except Exception as e:
            self.status_label.setText(f'Error discovering sequences: {e}')
            return
        self._sequences = sequences
        try:
            self._build_tree(sequences, shot_path)
        except Exception as e:
            self.status_label.setText(f'Error building tree: {e}')
            return
        self.seq_list.sortItems(0, Qt.AscendingOrder)
        self.status_label.setText(
            f'{len(sequences)} sequence{"s" if len(sequences) != 1 else ""} found'
            if sequences else 'No image sequences found'
        )

    def _build_tree(self, sequences, shot_path):
        software_items = {}
        name_items = {}
        version_parents = {}
        warned_versions = set()
        for i, seq in enumerate(sequences):
            sw = seq['software']
            if sw not in software_items:
                sw_item = QTreeWidgetItem(self.seq_list, [sw])
                sw_item.setFlags(sw_item.flags() & ~Qt.ItemIsSelectable)
                software_items[sw] = sw_item
            sw_item = software_items[sw]
            warning = seq.get('warning', None)
            base_prefix = seq['prefix']
            name_key = (sw, base_prefix)
            if name_key not in name_items:
                name_item = QTreeWidgetItem(sw_item, [base_prefix])
                name_item.setFlags(name_item.flags() & ~Qt.ItemIsSelectable)
                name_items[name_key] = name_item
            name_item = name_items[name_key]
            version = seq.get('version', '')
            fmt = seq.get('format', '')
            if version:
                vp_key = (sw, base_prefix, version)
                if vp_key not in version_parents:
                    v_parent = QTreeWidgetItem(name_item, [version])
                    v_parent.setFlags(v_parent.flags() & ~Qt.ItemIsSelectable)
                    version_parents[vp_key] = v_parent
                v_parent = version_parents[vp_key]
                if warning:
                    warned_versions.add(vp_key)
                v_item = QTreeWidgetItem(v_parent, [
                    seq['prefix'],
                    fmt,
                    str(seq['count']),
                    str(seq['folder'].relative_to(shot_path)),
                    '',
                ])
            else:
                v_item = QTreeWidgetItem(name_item, [
                    seq['prefix'],
                    fmt,
                    str(seq['count']),
                    str(seq['folder'].relative_to(shot_path)),
                    warning or '',
                ])
            v_item.setData(0, Qt.UserRole, i)
            if warning:
                for col in range(v_item.columnCount()):
                    v_item.setForeground(col, QColor('#ffa726'))
        for vp_key in warned_versions:
            v_parent = version_parents[vp_key]
            v_parent.setText(4, 'Duplicate files detected')
            for col in range(v_parent.columnCount()):
                v_parent.setForeground(col, QColor('#ffa726'))

    def _open_in_mplay(self, *args):
        items = self.seq_list.selectedItems()
        if not items:
            return
        idx = items[0].data(0, Qt.UserRole)
        if idx is None:
            return
        seq = self._sequences[idx]

        if Path(seq['first_frame']).suffix.lower() in ('.mov', '.mp4'):
            video_path = seq['folder'] / seq['first_frame']
            os.startfile(str(video_path))
            self.status_label.setText(f'Opened {seq["prefix"]}')
            return

        houdini_cfg = load_apps_config().get('Houdini', {})
        mplay_path = resolve_mplay(houdini_cfg)
        if not mplay_path:
            versions = houdini_cfg.get('versions', {})
            default_ver = houdini_cfg.get('default_version', '') or next(iter(versions), '')
            suffix = f' (default Houdini {default_ver})' if default_ver else ''
            self.status_label.setText(f'mplay not found{suffix}')
            return

        launch_env = os.environ.copy()
        ctx = self._context()
        if not ctx:
            return
        ctx_type, ctx_name, ctx_path = ctx
        ctx_env = build_context_env(
            {'type': ctx_type, 'name': ctx_name, 'path': str(ctx_path), 'app_name': 'Houdini'},
            self.project_root,
        )
        launch_env.update(ctx_env)
        houdini_roots = []
        project_houdini = Path(self.project_root) / 'pipeline' / 'Houdini'
        if project_houdini.is_dir():
            houdini_roots.append(str(project_houdini))
        houdini_roots.append(str(self.pipeline_dir / 'Houdini'))
        launch_env['HOUDINI_PATH'] = ';&;'.join(houdini_roots) + ';&;' + launch_env.get('HOUDINI_PATH', '')

        ocio_config = Path(self.project_root) / 'pipeline' / 'OCIO' / 'BU_nov2024_config.ocio'
        if not ocio_config.exists():
            ocio_config = self.pipeline_dir / 'OCIO' / 'BU_nov2024_config.ocio'
        if ocio_config.exists():
            launch_env['OCIO'] = str(ocio_config)
            launch_env['OCIO_ACTIVE_DISPLAYS'] = 'arri709 - Display:sRGB - Display'
            launch_env['OCIO_ACTIVE_VIEWS'] = 'arri709 - View:Raw'

        first = seq['first_frame']
        last = seq['last_frame']
        frame_match = re.search(r'(\d+)(?=\.\w+$)', first)
        if not frame_match:
            self.status_label.setText('Could not detect frame number')
            return
        start_frame = int(frame_match.group(1))
        pad = len(frame_match.group(1))
        end_frame = int(re.search(r'(\d+)(?=\.\w+$)', last).group(1))
        actual_name = first[:frame_match.start()] + f'$F{pad}' + first[frame_match.end():]
        seq_folder = seq['folder']
        fmt = seq.get('format', '').lower()
        if fmt:
            fmt_dir = seq_folder / fmt
            if fmt_dir.is_dir():
                seq_folder = fmt_dir
        pattern = str(seq_folder / actual_name)
        try:
            subprocess.Popen([str(mplay_path), '-f', str(start_frame), str(end_frame), '1', pattern], env=launch_env)
            self.status_label.setText(f'Opened {seq["prefix"]} in MPlay')
        except Exception as e:
            self.status_label.setText(f'Failed to launch MPlay: {e}')

    def _context_menu(self, pos):
        items = self.seq_list.selectedItems()
        if not items:
            return
        item = items[0]
        path = None
        idx = item.data(0, Qt.UserRole)
        if idx is not None and idx < len(self._sequences):
            seq = self._sequences[idx]
            path = seq['folder']
            fmt = seq.get('format', '').lower()
            if fmt:
                fmt_dir = path / fmt
                if fmt_dir.is_dir():
                    path = fmt_dir
        menu = QMenu(self)
        _add_explorer_action(menu, path)
        menu.exec(self.seq_list.viewport().mapToGlobal(pos))


class ProductionPage(_BackgroundRefreshMixin, QWidget):
    def __init__(self, project_root, pipeline_dir, parent=None):
        super().__init__(parent)
        self.project_root = project_root
        self.pipeline_dir = pipeline_dir
        self._shot_prod = {}
        self._asset_prod = {}
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        header = QHBoxLayout()
        title = QLabel('Production Tracking')
        title.setObjectName('sectionTitle')
        header.addWidget(title)
        header.addStretch()
        schedule_btn = schedule_button(self.project_root)
        if schedule_btn:
            header.addWidget(schedule_btn)
        refresh_btn = QPushButton('Refresh')
        refresh_btn.setMinimumHeight(32)
        refresh_btn.setCursor(Qt.PointingHandCursor)
        refresh_btn.clicked.connect(self._refresh)
        header.addWidget(refresh_btn)
        layout.addLayout(header)

        summary_group = QGroupBox('Progress')
        summary_layout = QVBoxLayout(summary_group)

        overall_row = QHBoxLayout()
        overall_row.addWidget(QLabel('Overall Progress'))
        self.overall_progress = QProgressBar()
        self.overall_progress.setTextVisible(False)
        self.overall_progress.setMinimumHeight(24)
        overall_row.addWidget(self.overall_progress, 1)
        self.overall_label = QLabel('')
        self.overall_label.setMinimumWidth(50)
        overall_row.addWidget(self.overall_label)
        summary_layout.addLayout(overall_row)

        self.cat_group = QGroupBox('Progress by Category')
        self.cat_group.setCheckable(True)
        self.cat_group.setFlat(True)
        self.cat_group.setChecked(False)
        self.cat_group.toggled.connect(self._toggle_cat_bars)
        cat_layout = QVBoxLayout(self.cat_group)

        self.cat_bars = {}
        asset_label = QLabel('Assets:')
        asset_label.setObjectName('hint')
        cat_layout.addWidget(asset_label)

        for cat_name in ASSET_CATEGORIES:
            row = QHBoxLayout()
            row.addWidget(QLabel(cat_name), 1)
            bar = QProgressBar()
            bar.setTextVisible(False)
            bar.setMinimumHeight(18)
            row.addWidget(bar, 2)
            pct_label = QLabel('')
            pct_label.setMinimumWidth(40)
            row.addWidget(pct_label)
            cat_layout.addLayout(row)
            self.cat_bars[cat_name] = (bar, pct_label)

        shot_sep = QLabel('Shots:')
        shot_sep.setObjectName('hint')
        cat_layout.addWidget(shot_sep)

        for cat in SHOT_CATEGORIES:
            row = QHBoxLayout()
            row.addWidget(QLabel(cat), 1)
            bar = QProgressBar()
            bar.setTextVisible(False)
            bar.setMinimumHeight(18)
            row.addWidget(bar, 2)
            pct_label = QLabel('')
            pct_label.setMinimumWidth(40)
            row.addWidget(pct_label)
            cat_layout.addLayout(row)
            self.cat_bars[cat] = (bar, pct_label)

        self._toggle_cat_bars(False)
        summary_layout.addWidget(self.cat_group)

        layout.addWidget(summary_group)

        tabs = QTabWidget()

        shot_tab = QWidget()
        shot_layout = QVBoxLayout(shot_tab)
        self.shot_table = QTableWidget()
        self.shot_table.setAlternatingRowColors(True)
        self.shot_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.shot_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.shot_table.verticalHeader().setVisible(False)
        self.shot_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.shot_table.customContextMenuRequested.connect(self._shot_context_menu)
        self.shot_table.setSortingEnabled(True)
        shot_layout.addWidget(self.shot_table)
        tabs.addTab(shot_tab, 'Shots')

        asset_tab = QWidget()
        asset_layout = QVBoxLayout(asset_tab)
        self.asset_table = QTableWidget()
        self.asset_table.setAlternatingRowColors(True)
        self.asset_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.asset_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.asset_table.verticalHeader().setVisible(False)
        self.asset_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.asset_table.customContextMenuRequested.connect(self._asset_context_menu)
        self.asset_table.setSortingEnabled(True)
        asset_layout.addWidget(self.asset_table)
        tabs.addTab(asset_tab, 'Assets')

        layout.addWidget(tabs)

        self.refresh_async()

    def _scan_job(self):
        project_root = self.project_root

        def scan():
            shots = None
            seq_dir = project_root / 'sequence'
            if seq_dir.exists():
                shots = []
                for name in _subdirs(seq_dir):
                    shot_path = seq_dir / name
                    prod = read_production(shot_path)
                    if not prod:
                        prod = {cat: 'Not started' for cat in SHOT_CATEGORIES}
                        write_production(shot_path, prod)
                    shots.append((name, prod))
            assets = None
            asset_dir = project_root / 'asset'
            if asset_dir.exists():
                assets = []
                for cat_folder in _subdirs(asset_dir):
                    cat_dir = asset_dir / cat_folder
                    for asset_name in _subdirs(cat_dir):
                        asset = cat_dir / asset_name
                        meta = read_asset_meta(asset)
                        prod = read_production(asset)
                        if not prod:
                            prod = {cat_name: 'Not applicable' if info == 'optional' else 'Not started'
                                    for cat_name, info in ASSET_CATEGORIES.items()}
                            write_production(asset, prod)
                        assets.append((asset.name, meta.get('display_name', asset.name), cat_dir.name, prod))
            return {'shots': shots, 'assets': assets}
        return scan

    def _populate(self, data):
        # The prod dicts are shared with self._shown, so in-place edits keep the
        # "what the table shows" snapshot accurate for the next background scan.
        self._shot_prod = dict(data['shots'] or [])
        self._asset_prod = {(cat, folder): prod for folder, _display, cat, prod in data['assets'] or []}
        self._fill_shots(data['shots'])
        self._fill_assets(data['assets'])
        self._refresh_summary()

    def _fill_shots(self, shots):
        self.shot_table.setSortingEnabled(False)
        self.shot_table.clear()
        if shots is None:
            return
        cols = ['Shot'] + SHOT_CATEGORIES + ['Progress']
        self.shot_table.setColumnCount(len(cols))
        self.shot_table.setHorizontalHeaderLabels(cols)
        self.shot_table.setRowCount(len(shots))
        for i, (name, prod) in enumerate(shots):
            self.shot_table.setItem(i, 0, QTableWidgetItem(name))
            self._set_shot_cells(i, name, prod)
        self.shot_table.resizeColumnsToContents()
        self.shot_table.setSortingEnabled(True)

    def _set_shot_cells(self, row, name, prod):
        for j, cat in enumerate(SHOT_CATEGORIES):
            status = prod.get(cat, 'Not started')
            item = _SortItem(status, PRODUCTION_VALUES.get(status, 0))
            item.setData(Qt.UserRole, (name, cat))
            item.setForeground(_status_color(status))
            self.shot_table.setItem(row, j + 1, item)
        self.shot_table.setItem(row, len(SHOT_CATEGORIES) + 1, self._score_item(prod))

    def _fill_assets(self, assets):
        self.asset_table.setSortingEnabled(False)
        self.asset_table.clear()
        if assets is None:
            return
        all_cats = list(ASSET_CATEGORIES.keys())
        cols = ['Asset', 'Category'] + all_cats + ['Progress']
        self.asset_table.setColumnCount(len(cols))
        self.asset_table.setHorizontalHeaderLabels(cols)
        self.asset_table.setRowCount(len(assets))
        for i, (folder, name, cat, prod) in enumerate(assets):
            name_item = QTableWidgetItem(name)
            name_item.setData(Qt.UserRole, folder)
            self.asset_table.setItem(i, 0, name_item)
            self.asset_table.setItem(i, 1, QTableWidgetItem(cat))
            self._set_asset_cells(i, name, cat, prod)
        self.asset_table.resizeColumnsToContents()
        self.asset_table.setSortingEnabled(True)

    def _set_asset_cells(self, row, name, cat, prod):
        all_cats = list(ASSET_CATEGORIES.keys())
        for j, cat_name in enumerate(all_cats):
            status = prod.get(cat_name, 'Not started')
            item = _SortItem(status, PRODUCTION_VALUES.get(status, 0))
            item.setData(Qt.UserRole, (name, cat, cat_name))
            item.setForeground(_status_color(status))
            self.asset_table.setItem(row, j + 2, item)
        self.asset_table.setItem(row, len(all_cats) + 2, self._score_item(prod))

    @staticmethod
    def _score_item(prod):
        score = production_score(prod)
        score_item = _SortItem(score, int(score.replace('%', '')) if score else None)
        color = _score_color(score)
        if color:
            score_item.setForeground(color)
        return score_item

    def _toggle_cat_bars(self, checked):
        layout = self.cat_group.layout()
        for i in range(layout.count()):
            item = layout.itemAt(i)
            if item and item.widget():
                item.widget().setVisible(checked)
            elif item and item.layout():
                for j in range(item.layout().count()):
                    child = item.layout().itemAt(j)
                    if child and child.widget():
                        child.widget().setVisible(checked)

    def _set_label_color(self, label, color):
        # setStyleSheet re-polishes the widget; skip it when the colour is unchanged.
        if label.property('mazehubColor') != color.name():
            label.setStyleSheet(f'color: {color.name()};')
            label.setProperty('mazehubColor', color.name())

    def _refresh_summary(self):
        """Recompute the progress bars from the in-memory model (no disk access)."""
        all_scores = []
        cat_values = {cat: [] for cat in SHOT_CATEGORIES}
        asset_cat_values = {cat: [] for cat in ASSET_CATEGORIES}

        for prod in self._shot_prod.values():
            vals = [PRODUCTION_VALUES.get(v, 0) for v in prod.values() if v != 'Not applicable']
            if vals:
                all_scores.append(sum(vals) / len(vals))
            for cat in SHOT_CATEGORIES:
                status = prod.get(cat, 'Not started')
                if status != 'Not applicable':
                    cat_values[cat].append(PRODUCTION_VALUES.get(status, 0))

        for prod in self._asset_prod.values():
            if not prod:
                continue
            vals = [PRODUCTION_VALUES.get(v, 0) for v in prod.values() if v != 'Not applicable']
            if vals:
                all_scores.append(sum(vals) / len(vals))
            for cat_name in ASSET_CATEGORIES:
                status = prod.get(cat_name, 'Not started')
                if status != 'Not applicable':
                    asset_cat_values[cat_name].append(PRODUCTION_VALUES.get(status, 0))

        if all_scores:
            avg = round(sum(all_scores) / len(all_scores))
            self.overall_progress.setValue(avg)
            self.overall_label.setText(f'{avg}%')
            color = _score_color(f'{avg}%')
            if color:
                self._set_label_color(self.overall_label, color)
        else:
            self.overall_progress.setValue(0)
            self.overall_label.setText('')

        for values in (cat_values, asset_cat_values):
            for cat, vals in values.items():
                bar, pct_label = self.cat_bars[cat]
                if vals:
                    avg = round(sum(vals) / len(vals))
                    bar.setValue(avg)
                    pct_label.setText(f'{avg}%')
                    color = _score_color(f'{avg}%')
                    if color:
                        self._set_label_color(pct_label, color)
                else:
                    bar.setValue(0)
                    pct_label.setText('')

    @staticmethod
    def _find_row(table, match):
        for row in range(table.rowCount()):
            if match(row):
                return row
        return -1

    def _status_menu(self, table, pos, item_path, current):
        menu = QMenu(self)
        _add_explorer_action(menu, item_path)
        menu.addSeparator()
        for s in PRODUCTION_STATUSES + ['Not applicable']:
            action = menu.addAction(s)
            action.setData(s)
            if s == current:
                font = action.font()
                font.setBold(True)
                action.setFont(font)
        action = menu.exec(table.viewport().mapToGlobal(pos))
        return action.data() if action and action.data() else None

    def _write_status(self, item_path, task, new_status, model_prod):
        """Re-read just this item's file (others may have edited it), set the
        task and write it back. Updates the model dict in place."""
        prod = read_production(item_path)
        previous = prod.get(task, 'Not started')
        prod[task] = new_status
        write_production(item_path, prod)
        model_prod.clear()
        model_prod.update(prod)
        return previous

    def _shot_context_menu(self, pos):
        item = self.shot_table.itemAt(pos)
        if not item:
            return
        row = item.row()
        shot_name = self.shot_table.item(row, 0).text()
        shot_path = self.project_root / 'sequence' / shot_name
        col = item.column()
        if col == 0:
            menu = QMenu(self)
            _add_explorer_action(menu, shot_path)
            menu.exec(self.shot_table.viewport().mapToGlobal(pos))
            return
        if col - 1 >= len(SHOT_CATEGORIES):
            return
        cat = SHOT_CATEGORIES[col - 1]
        model_prod = self._shot_prod.setdefault(shot_name, {})
        current = model_prod.get(cat, 'Not started')

        new_status = self._status_menu(self.shot_table, pos, shot_path, current)
        if new_status and new_status != current:
            previous = self._write_status(shot_path, cat, new_status, model_prod)
            # The menu runs an event loop, so a background refresh may have rebuilt the table.
            row = self._find_row(self.shot_table, lambda r: self.shot_table.item(r, 0).text() == shot_name)
            if row >= 0:
                self.shot_table.setSortingEnabled(False)
                self._set_shot_cells(row, shot_name, self._shot_prod[shot_name])
                # Only these two cells changed; a full resizeColumnsToContents is O(table).
                self.shot_table.resizeColumnToContents(col)
                self.shot_table.resizeColumnToContents(len(SHOT_CATEGORIES) + 1)
                self.shot_table.setSortingEnabled(True)
            self._refresh_summary()
            self._send_production_webhook('shot', shot_name, '', cat, previous, new_status)

    def _send_production_webhook(self, item_type, item_name, category, task, from_status, to_status):
        if to_status == 'Not applicable':
            return

        def send():
            # Settings live on the project drive; read them off the UI thread.
            try:
                from settings import get_setting
                url = get_setting('production_webhook_url', '')
                from pipeline_app import send_production_notification
            except Exception:
                return
            if url:
                send_production_notification(url, item_type, item_name, category, task, from_status, to_status)

        try:
            threading.Thread(target=send, daemon=True).start()
        except Exception:
            pass

    def _asset_context_menu(self, pos):
        item = self.asset_table.itemAt(pos)
        if not item:
            return
        row = item.row()
        asset_name = self.asset_table.item(row, 0).text()
        folder = self.asset_table.item(row, 0).data(Qt.UserRole) or asset_name
        cat = self.asset_table.item(row, 1).text()
        asset_path = self.project_root / 'asset' / cat / folder
        col = item.column()
        if col < 2:
            menu = QMenu(self)
            _add_explorer_action(menu, asset_path)
            menu.exec(self.asset_table.viewport().mapToGlobal(pos))
            return
        all_cats = list(ASSET_CATEGORIES.keys())
        if col - 2 >= len(all_cats):
            return
        cat_name = all_cats[col - 2]
        model_prod = self._asset_prod.setdefault((cat, folder), {})
        current = model_prod.get(cat_name, 'Not started')

        new_status = self._status_menu(self.asset_table, pos, asset_path, current)
        if new_status and new_status != current:
            previous = self._write_status(asset_path, cat_name, new_status, model_prod)
            row = self._find_row(self.asset_table, lambda r: (
                self.asset_table.item(r, 0).data(Qt.UserRole) == folder
                and self.asset_table.item(r, 1).text() == cat))
            if row >= 0:
                self.asset_table.setSortingEnabled(False)
                self._set_asset_cells(row, asset_name, cat, model_prod)
                self.asset_table.resizeColumnToContents(col)
                self.asset_table.resizeColumnToContents(len(all_cats) + 2)
                self.asset_table.setSortingEnabled(True)
            self._refresh_summary()
            self._send_production_webhook('asset', asset_name, cat, cat_name, previous, new_status)

class EnvVarsPage(QWidget):
    def __init__(self, env_vars, parent=None):
        super().__init__(parent)
        self.env_vars = env_vars
        self._build()

    def _refresh(self):
        base_vars = sorted(self.env_vars.items())
        self._fill_table(self.base_table, base_vars)

        ctx_pairs = [(k, os.environ.get(k, '') or '—') for k in CONTEXT_ENV_KEYS]
        self._fill_table(self.ctx_table, ctx_pairs)

    @staticmethod
    def _fill_table(table, pairs):
        table.setRowCount(len(pairs))
        for i, (key, value) in enumerate(pairs):
            table.setItem(i, 0, QTableWidgetItem(key))
            table.setItem(i, 1, QTableWidgetItem(value))
            table.setItem(i, 2, QTableWidgetItem(ENV_DESCRIPTIONS.get(key, '')))
        table.resizeColumnsToContents()

    def _make_table(self):
        table = QTableWidget()
        table.setColumnCount(3)
        table.setHorizontalHeaderLabels(['Variable', 'Value', 'Description'])
        table.horizontalHeader().setStretchLastSection(True)
        table.setAlternatingRowColors(True)
        table.setEditTriggers(QTableWidget.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectRows)
        return table

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)

        title = QLabel('Environment Variables')
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title.setFont(title_font)
        layout.addWidget(title)

        note = QLabel(
            'Base paths use MAZE_PROJECT_ROOT references. '
            'Context variables populate after launching an app with a context.'
        )
        note.setWordWrap(True)
        note.setObjectName('hint')
        layout.addWidget(note)
        layout.addSpacing(8)

        layout.addWidget(QLabel('Static Variables'))
        self.base_table = self._make_table()
        layout.addWidget(self.base_table)

        layout.addSpacing(12)

        layout.addWidget(QLabel('Context Variables'))
        self.ctx_table = self._make_table()
        layout.addWidget(self.ctx_table)

        self._refresh()


class LogPage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)

        title = QLabel('Log')
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title.setFont(title_font)
        layout.addWidget(title)
        layout.addSpacing(8)

        toolbar = QHBoxLayout()
        self.clear_btn = QPushButton('Clear Log')
        self.clear_btn.setCursor(Qt.PointingHandCursor)
        self.clear_btn.clicked.connect(self._clear)
        toolbar.addWidget(self.clear_btn)
        toolbar.addStretch()
        self.line_count_label = QLabel('')
        self.line_count_label.setObjectName('hint')
        toolbar.addWidget(self.line_count_label)
        layout.addLayout(toolbar)

        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setObjectName('renderLog')
        layout.addWidget(self.log_output, 1)

        self._line_count = 0

        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._poll_log)
        self._poll_timer.start(100)

    def _poll_log(self):
        log_stream = get_log_stream()
        for line in log_stream.get_lines():
            self._append_line(line)

    def _append_line(self, line):
        self.log_output.append(line)
        self._line_count += 1
        self.line_count_label.setText(f'{self._line_count} lines')
        sb = self.log_output.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _clear(self):
        self.log_output.clear()
        self._line_count = 0
        self.line_count_label.setText('')

    def _refresh(self):
        pass


class HelpPage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._build()

    def _add_section(self, layout, title, html, expanded=False):
        box = QGroupBox(title)
        box.setCheckable(True)
        box.setChecked(expanded)
        box.setFlat(False)
        inner = QVBoxLayout(box)
        inner.setContentsMargins(12, 12, 12, 12)
        label = QLabel(html)
        label.setWordWrap(True)
        label.setTextFormat(Qt.RichText)
        label.setOpenExternalLinks(False)
        label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.LinksAccessibleByMouse)
        inner.addWidget(label)
        # toggle visibility of contents via groupbox checked state (Qt handles checkable groupbox content enabled)
        # Use visiblity of inner widget
        def _toggled(checked, b=box):
            for i in range(b.layout().count()):
                w = b.layout().itemAt(i).widget()
                if w:
                    w.setVisible(checked)
            b.setFlat(not checked)
        # init visibility
        _toggled(expanded, box)
        box.toggled.connect(lambda c, b=box: _toggled(c, b))
        layout.addWidget(box)

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        outer.addWidget(scroll)
        container = QWidget()
        scroll.setWidget(container)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)

        title = QLabel('MazeHub User Guide')
        tf = QFont()
        tf.setPointSize(16)
        tf.setBold(True)
        title.setFont(tf)
        layout.addWidget(title)
        hint = QLabel('Click a section header to expand or collapse it.')
        hint.setWordWrap(True)
        hint.setObjectName('hint')
        layout.addWidget(hint)
        layout.addSpacing(8)

        self._add_section(layout, '1 — Overview', """
        <p><b>MazeHub</b> is your hub for the whole MAZE project. Open it to see your shots, assets and light rigs, launch Houdini, Maya, Nuke and more with the right context already loaded, and keep track of progress.</p>
        <p>Everything is organised by <b>Shots</b> (like SH010, SH020), <b>Assets</b> (characters, props), and <b>Light Rigs</b> (HDRI setups). MazeHub makes sure each app opens in the right place with the right settings, so you don't have to hunt for files.</p>
        """, expanded=True)

        self._add_section(layout, '2 — Projects & Extra Tools', """
        <p>One MazeHub install can open many projects. The project name at the top of the <b>sidebar</b> is a drop-down — pick another project and every page switches to it instantly. You can also manage projects in the <b>Projects</b> tab: <b>Open</b> (or double-click) switches, <b>Add Existing…</b> registers a folder, <b>Create New…</b> builds a fresh project, <b>Remove</b> unregisters one (the folder is never deleted), and <b>Project Settings…</b> edits the selected project's Teams webhook links, its optional <b>Production Schedule</b> link (when turned on, a Production Schedule button on Home and Production opens it in your browser) and repairs its folder structure — selecting or editing a project never switches it. On the very first launch MazeHub asks you to pick an existing project folder or create a new one.</p>
        <p><b>Project structure:</b> when creating a project — and later in <b>Project Settings…</b> — choose which <b>features</b> it uses (Shots, Assets, Light Rigs), whether <b>production tracking</b> is on (off hides the Production tab, the explorers' Progress columns and status menus, and the Home progress card), which <b>extra folders</b> to create (Onset, Development, R&amp;D, IO, MISC, DB) and which <b>software</b> it uses. Disabled features hide their tab; only enabled software gets folders inside shots, assets and light rigs, a project pipeline folder, and a launch button. <b>Repair File Structure</b> follows this selection. Turning something off never deletes existing folders.</p>
        <p><b>Project-level pipeline (extra plugins/tools):</b> new projects come with an empty <code>pipeline</code> skeleton mirroring the install layout — e.g. <code>MyProject\\pipeline\\Maya\\scripts</code>, <code>MyProject\\pipeline\\Houdini\\Packages</code>, <code>MyProject\\pipeline\\Nuke\\plugins</code>, <code>MyProject\\pipeline\\Blender\\scripts</code> — drop your project-specific scripts or plugins there. When MazeHub launches an app it searches <b>the project's pipeline folder first, then the main install folder</b>, so a file in the project overrides the same file in the main pipeline. A project OCIO config (<code>pipeline\\OCIO\\OCIO_set.bat</code> or <code>BU_nov2024_config.ocio</code>) overrides the studio one. MazeHub creates the empty skeleton on project create or repair, never deletes it, and executables/launchers always come from the install.</p>
        """)

        self._add_section(layout, '3 — Home', """
        <p>Your landing page. At the top you see how many shots and assets you have and how much is done overall.</p>
        <p><b>Quick Launch</b> — click a button to open an app quickly. The app launches with the default version set in <b>Settings</b>. <b>Recent Files</b> — double-click any file you opened recently to jump straight back in. When a Houdini <code>.hip</code> file is selected (here or in any file browser), tick <b>Manual mode</b> next to the open button to open it with Houdini's update mode set to Manual, so nothing cooks on load. Right-click to show it in Windows Explorer or remove it from the list.</p>
        """)

        self._add_section(layout, '4 — Launching Apps', """
        <p>Want to work on a specific shot, asset or light rig? Choose <b>Shot</b>, <b>Asset</b> or <b>Light Rig</b> at the top, pick the name from the list, then click the app you need.</p>
        <p>MazeHub opens the app with that context already set as the working area, with the correct frame range and colour settings. You can also choose <b>None</b> to just open an app without a context.</p>
        <p><b>Version Selection:</b> Apps with multiple versions show a small version button on the right of the launch button. Click it to choose which version to launch. The default version is set in Settings under Software Versions.</p>
        <p>The file list below shows you what's already in that folder and lets you open a file directly.</p>
        """)

        self._add_section(layout, '5 — Shots & Assets', """
        <p>See all your shots and assets in a table with a preview image, progress and basic info. Click a row to see the files inside that shot/asset.</p>
        <p><b>New Shot / New Asset</b> — give it a name, frame range and description. MazeHub creates all the folders you need.<br>
        <b>Edit</b> — change the name or frame settings.<br>
        <b>Right-click</b> a shot/asset to set a thumbnail image (you can pick a PNG, JPG or an EXR render) or to open its folder in Windows Explorer.<br>
        Double-click a file below to open it in the right app.</p>
        """)

        self._add_section(layout, '6 — Light Rigs', """
        <p>Manage your HDRI lighting setups. Each light rig can store an HDRI, photogrammetry, USD scene, Nuke script and Houdini scene.</p>
        <p><b>New Light Rig</b> — create a new light rig with name, date, time of day and description. Browse for files to associate with it.<br>
        <b>Edit</b> — modify an existing light rig's settings and files.<br>
        Click a row to see the files in that light rig's folder structure.</p>
        <p><b>Using as Context:</b> When launching apps, you can select "Light Rig" as the context type. This sets the app's working directory to the light rig folder and exposes light rig file paths as environment variables.</p>
        """)

        self._add_section(layout, '7 — Production Tracking', """
        <p>Keep track of where everything is. There are two tabs: <b>Shots</b> and <b>Assets</b>.</p>
        <p>Each column is a task - for shots that's things like Animation, Lighting, Compositing; for assets it's Modelling, Texturing, Lookdev, etc. Colours show the state: red = Not started, amber = Work in progress, blue = Pending review, green = Finished, grey = Not applicable.</p>
        <p><b>To update:</b> right-click a task cell and pick a new status. The progress bars at the top update automatically.</p>
        """)

        self._add_section(layout, '8 — Rendering', """
        <p>Render your USD scenes without opening Houdini.</p>
        <p><b>How to:</b> pick a Shot or Asset on the <b>Shots</b> / <b>Assets</b> tabs, pick the USD file, choose a version (it suggests the next one), select the Houdini version (22.0 or 21.0), choose Karma XPU or CPU (or <b>From USD render settings</b> to keep the delegate and engine saved in the USD), tick the passes you need, set the frame range and press <b>Render Selected Passes</b>.</p>
        <p><b>Name:</b> optional, like the descriptor in the Maya/Blender USD export. With a name, renders go to <code>render/&lt;shot&gt;_&lt;name&gt;_v001</code> and the files are called <code>&lt;shot&gt;_&lt;name&gt;_&lt;pass&gt;_v001_1001.exr</code>. Each name counts its own versions, so renders of different USD files don't overwrite each other. Leave it empty for <code>&lt;shot&gt;_v001</code>.</p>
        <p><b>Passes:</b> MazeHub looks for passes in the selected USD file only. If that file references other USD files, it asks before scanning them too, because on OneDrive that downloads them. Say no to use the passes from the main file; <b>Scan Referenced Files</b> does it later.</p>
        <p>Before husk renders, MazeHub downloads the files the USD references. If something fails to download or can't be found, choose <b>Render Anyway</b> or <b>Cancel Render</b>. <b>Skip Sync</b> stops a slow sync and renders with what's already on disk.</p>
        <p>You'll see progress for each frame and pass, with time estimates. You can pause or cancel at any time.</p>
        <p><b>Advanced:</b> save the render log, skip the confirmation after the USD sync, override the resolution for quick renders (an exact size or a percentage of the USD's; use a Name such as <code>preview</code> so full-res frames aren't overwritten), and keep the computer awake while rendering, so the YT Screensaver isn't needed. With MPlay on, <b>Restart MPlay every</b> closes the MPlay window every N frames (and before a retry), because MPlay keeps every frame in memory and on long renders that can fill the RAM. Each frame's log ends with a <code>[resources]</code> line (free RAM and GPU memory, MPlay and MazeHub memory) so you can see if something is growing. <b>Frame Range</b> comes from the USD file's own start/end by default (the shot's/asset's range when the USD has none), from the shot/asset, or can be typed in (Custom). Custom only applies to the current selection: picking another shot, asset or USD file goes back to the saved source. If the frames to render don't match the USD's or shot's range, Render and Create Batch warn you first, because frames outside the USD's range repeat its first or last frame. These settings are saved for you, per project.</p>
        <p><b>Render batches</b> split one render over several PCs. Set everything up, press <b>Create Batch…</b> and choose how many machines; the frames are shared out in turn (machine 1 gets the 1st, N+1th, … frame). On each other PC open <b>Batches…</b>, pick the batch and press <b>Render Next Free Machine</b>. A batch carries all the settings (including MPlay, keep awake and the render log), and each machine's log is saved with the batch. When every machine is done the batch moves to <b>Finished</b>; frames that failed on any machine can go into a new batch with <b>Re-render Failed Frames…</b>. Batches live in the project's <code>mazehub/render_batches</code> folder, so the PCs need the project synced.</p>
        <p><b>Failed frames:</b> if a frame fails (for example Karma XPU runs out of GPU memory, or the renderer crashes), MazeHub waits a few seconds and renders it once more with the same settings, then moves on. Frames that fail twice are listed at the end of the log with the reason and a list to re-render, and in the Teams notification.</p>
        """)

        self._add_section(layout, '9 — Preview', """
        <p>Want to check a render? Pick a shot or asset on the <b>Shots</b> / <b>Assets</b> tabs and MazeHub finds all the image sequences and videos for you.</p>
        <p>They're grouped by app, name and version. Double-click or press <b>Open in MPlay</b> to view them. Right-click to show the files in Windows Explorer.</p>
        """)

        self._add_section(layout, '10 — Environment Info', """
        <p>This page is just for reference. It shows the paths and shot settings MazeHub sets up for your apps (like where to find files and what frame range you're on). You don't need to change anything here - it's there if you need to check what MazeHub is doing behind the scenes.</p>
        """)

        self._add_section(layout, '11 — Settings', """
        <p>Everything on this page is global — the same for every project this install opens.</p>
        <p><b>Husk Render Binary:</b> Path to the husk executable for headless USD rendering. Usually found automatically. If not, use Browse or Auto-Detect.</p>
        <p><b>Software Versions:</b> manage all software versions and their executable paths. For each app you can:<br>
        &bull; <b>Add Version</b> — provide a version key (e.g. 23.0), display label (e.g. Houdini 23.0), and browse for the .exe<br>
        &bull; <b>Edit Version</b> — change the exe path or label of an existing version<br>
        &bull; <b>Remove Version</b> — remove a version (cannot remove the last one)<br>
        &bull; <b>Set Default</b> — choose which version launches by default</p>
        <p><b>YouTube Screensaver:</b> paste a YouTube link for the Home page button.</p>
        """)

        self._add_section(layout, '12 — Playblasts & Flipbooks (Houdini / Maya / Nuke)', """
        <p><b>Houdini:</b> open a shot, make a flipbook. It saves to the shot's flipbooks folder. Then in MPlay click <b>MAZE > Send to Dailies</b>, add a comment and it will be posted to Teams with your name.</p>
        <p><b>Maya:</b> open a shot, then <b>MAZE > Playblast</b>. Choose a comment and it renders a playblast and posts it for you.</p>
        <p><b>Nuke:</b> use <b>MAZE > Playblast</b> in the top menu or the Nodes toolbar to create a flipbook node, set the frame range and press <b>Create Flipbook</b>. It renders and posts to Teams. Make sure your script is saved first.</p>
        <p>The video needs to be in your project folder so Teams can link to it.</p>
        """)

        self._add_section(layout, '13 — Tips', """
        <p><b>No preview?</b> Try refreshing the page or check you picked the right shot.<br>
        <b>Can't post to Teams?</b> Make sure your scene/script is saved inside the project and that the Teams links are pasted in Projects → Project Settings…<br>
        <b>Houdini menu not showing?</b> Restart Houdini through MazeHub.<br>
        <b>Progress looks wrong?</b> Tasks set to "Not applicable" don't count - set them properly for the right percentage.<br>
        <b>Version not sticking?</b> Make sure you select the version from the dropdown button on the launch button, not from the context menu.</p>
        """)

        layout.addStretch()

    def _refresh(self):
        pass


class RenderThread(QThread):
    output = Signal(str)
    finished = Signal(int)
    progress = Signal(int, int)
    pass_changed = Signal(str)
    frame_started = Signal(int, int, int)
    frame_finished = Signal()
    bucket_progress = Signal(int)

    def __init__(self, commands, working_dir=None, env=None, job_meta=None,
                 mplay_restart_every=0, log_resources=True):
        super().__init__()
        # Close the MPlay windows this render opened every N frames (0 = never), so MPlay
        # doesn't hold every rendered frame in memory for the whole render.
        self.mplay_restart_every = int(mplay_restart_every or 0)
        self.log_resources = log_resources
        self._baseline_mplay = set()
        self.commands = commands
        # Optional per-command {'pass', 'frames'}: each command renders a whole
        # frame range and reports frames via MAZE_FRAME lines (hrender mode).
        self.job_meta = job_meta
        self.working_dir = working_dir
        self._env = env
        self._process = None
        self._cancel = False
        self._skip = False
        # Filled by run(): frames that failed twice, and frames the user skipped.
        self.failures = []
        self.skipped = []
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._paused = False
        # Read by the GUI's stall watchdog.
        self.last_output_time = 0.0
        self.last_line = ''
        self.current_label = ''

    @staticmethod
    def _cmd_pass(cmd):
        try:
            return cmd[cmd.index('--pass') + 1]
        except (ValueError, IndexError):
            return ''

    # Seconds to wait before retrying a failed command, so the OS/driver frees its memory.
    RETRY_DELAY = 3.0
    # Identical messages shown per attempt before the rest are counted and hidden.
    MAX_REPEATS = 3
    TAIL_LINES = 200

    def _wait_retry_delay(self):
        deadline = time.monotonic() + self.RETRY_DELAY
        while time.monotonic() < deadline and not self._cancel:
            time.sleep(0.05)

    def _run_attempt(self, cmd, cmd_env, meta, state):
        """Run one command to completion. Returns (code, skipped, tail lines).

        state carries frame bookkeeping for hrender jobs (MAZE_FRAME lines) between attempts.
        """
        tail = collections.deque(maxlen=self.TAIL_LINES)
        repeats = {}
        self._process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            cwd=self.working_dir,
            env=cmd_env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
        for line in self._iter_output(self._process):
            if self._cancel:
                self._process.terminate()
                break
            self._pause_event.wait()
            if self._cancel:
                self._process.terminate()
                break
            stripped = line.rstrip('\n')
            self.last_output_time = time.monotonic()
            self.last_line = stripped
            tail.append(stripped)
            key = strip_log_time(stripped).strip()
            if key:
                seen = repeats.get(key, 0) + 1
                repeats[key] = seen
                if seen <= self.MAX_REPEATS:
                    self.output.emit(stripped)
            else:
                self.output.emit(stripped)
            if meta and stripped.startswith('MAZE_FRAME'):
                m = re.match(r'MAZE_FRAME\s+(-?\d+)', stripped)
                if m:
                    if state['frame_open']:
                        self.frame_finished.emit()
                    state['done'] += 1
                    self.frame_started.emit(int(m.group(1)), state['count'], state['done'])
                    state['frame_open'] = True
            if 'ALF_PROGRESS' in stripped:
                m = re.search(r'ALF_PROGRESS\s+(\d+)', stripped)
                if m:
                    self.bucket_progress.emit(int(m.group(1)))
        self._process.wait()
        code = self._process.returncode
        self._process = None
        for key, seen in repeats.items():
            if seen > self.MAX_REPEATS:
                self.output.emit(f'[info] Hid {seen - self.MAX_REPEATS} more repeats of: {key[:200]}')
        skipped, self._skip = self._skip, False
        return code, skipped, list(tail)

    def _render_mplay_pids(self):
        """MPlay processes started since this render began (never the user's own windows)."""
        return [pid for pid, name, _rss in list_processes()
                if is_mplay_process(name) and pid not in self._baseline_mplay]

    def _close_render_mplay(self, why):
        pids = self._render_mplay_pids()
        if pids:
            kill_processes(pids)
            self.output.emit(f'[info] Closed MPlay ({len(pids)} window{"s" if len(pids) != 1 else ""}) '
                             f'{why}; it reopens with the next frame')

    def _emit_resources(self):
        if not self.log_resources:
            return
        try:
            snap = resource_snapshot()
        except Exception as e:  # diagnostics must never break a render
            self.output.emit(f'[resources] unavailable: {e}')
            return
        self.output.emit(format_resources(snap))
        for warning in resource_warnings(snap):
            self.output.emit(warning)

    def run(self):
        exit_code = 0
        total = len(self.commands)
        self.failures = []
        self.skipped = []
        if self.mplay_restart_every or self.log_resources:
            self._baseline_mplay = {pid for pid, name, _rss in list_processes() if is_mplay_process(name)}
        frames_since_restart = 0
        # Per-pass totals/progress, so frame-major order (passes interleaved) counts correctly.
        frames_per_pass = {}
        if not self.job_meta:
            for c in self.commands:
                name = self._cmd_pass(c)
                frames_per_pass[name] = frames_per_pass.get(name, 0) + 1
        done_per_pass = {}
        for i, cmd in enumerate(self.commands):
            if self._cancel:
                self.output.emit('[cancelled]')
                break
            self._pause_event.wait()
            if self._cancel:
                self.output.emit('[cancelled]')
                break
            meta = self.job_meta[i] if self.job_meta else None
            pass_name = ''
            frame_num = None
            state = {'frame_open': False, 'count': 0, 'done': 0}
            if meta:
                pass_name = meta['pass']
                state['count'] = meta['frames']
            else:
                pass_name = self._cmd_pass(cmd)
                try:
                    frame_num = int(cmd[cmd.index('-f') + 1])
                except (ValueError, IndexError):
                    frame_num = None
                state['count'] = frames_per_pass.get(pass_name, 0) if pass_name else 0
                state['done'] = done_per_pass.get(pass_name, 0) + 1
                done_per_pass[pass_name] = state['done']
            self.pass_changed.emit(pass_name)
            if meta:
                self.output.emit(f'[rendering job {i + 1}/{total}: {pass_name}]')
                label = pass_name
            else:
                self.frame_started.emit(frame_num or 0, state['count'], state['done'])
                state['frame_open'] = True
                self.output.emit(f'[rendering pass {i + 1}/{total}: {pass_name} frame {frame_num}]')
                label = f'{pass_name} frame {frame_num}'
            self.output.emit(f'  cmd: {" ".join(cmd)}')
            self.current_label = label
            cmd_env = os.environ.copy()
            if self._env:
                cmd_env.update(self._env)
            if pass_name:
                cmd_env['RENDERPASS'] = pass_name
            reasons = []
            for attempt in (1, 2):
                self.last_line = ''
                self.last_output_time = time.monotonic()
                try:
                    code, skipped, tail = self._run_attempt(cmd, cmd_env, meta, state)
                except Exception as e:
                    self._process = None
                    code, skipped, tail = 1, False, [f'error: {e}']
                    self.output.emit(f'[error: {e}]')
                if skipped:
                    exit_code = 1
                    self.output.emit(f'[skipped {label}]')
                    self.skipped.append({'pass': pass_name, 'frame': frame_num})
                    break
                if code == 0:
                    if attempt == 2:
                        self.output.emit(f'[info] {label} rendered on the retry')
                    break
                exit_code = code or 1
                self.output.emit(f'[warning: husk exited with code {code}]')
                if self._cancel:
                    break
                reason = classify_render_failure(code, tail)
                if not reasons or reasons[-1] != reason:
                    reasons.append(reason)
                if attempt == 1:
                    self.output.emit(f'[warning] {label} failed ({reason}), retrying once')
                    self._close_render_mplay('to free memory before the retry')
                    frames_since_restart = 0
                    self._emit_resources()
                    self._wait_retry_delay()
                    if self._cancel:
                        break
                    self.output.emit(f'[retrying {label}]')
                    if meta:
                        state['done'] = 0  # the job reports its frames again
                    continue
                failure = {'pass': pass_name, 'frame': frame_num, 'code': code,
                           'reason': '; retry: '.join(reasons), 'index': i}
                if meta:
                    failure['job'] = pass_name
                self.failures.append(failure)
                self.output.emit(f'[error] {label} failed twice ({failure["reason"]}), moving on')
            if state['frame_open']:
                self.frame_finished.emit()
            self.progress.emit(i + 1, total)
            if self._cancel:
                continue
            self._emit_resources()
            frames_since_restart += 1
            if (self.mplay_restart_every and frames_since_restart >= self.mplay_restart_every
                    and i + 1 < total):
                self._close_render_mplay(f'after {frames_since_restart} frames to free memory')
                frames_since_restart = 0
        self._emit_summary()
        self.finished.emit(exit_code)

    def _emit_summary(self):
        if not self.failures and not self.skipped:
            return
        self.output.emit('')
        if self.failures:
            n = len(self.failures)
            self.output.emit(f'[summary] {n} frame{"s" if n != 1 else ""} failed after a retry:')
            for f in self.failures:
                where = f['pass'] if f['frame'] is None else f'{f["pass"]} frame {f["frame"]}'
                self.output.emit(f'  {where}: {f["reason"]}')
            self.output.emit(f'[summary] Frames to re-render: {failed_frames_by_pass(self.failures)}')
        if self.skipped:
            self.output.emit(f'[summary] Skipped: {failed_frames_by_pass(self.skipped)}')

    def cancel(self):
        self._cancel = True
        self._pause_event.set()
        if self._process:
            try:
                self._process.terminate()
            except Exception:
                pass

    # Seconds to keep reading after the renderer exits before giving up on EOF.
    EXIT_DRAIN_SECONDS = 1.0
    _EOF = object()

    def _iter_output(self, process):
        """Yield the process's output lines until EOF, or until it has exited and gone quiet.

        A grandchild can inherit the stdout pipe and keep it open after the renderer
        exits (husk --mplay-monitor starts MPlay), so EOF alone would wait forever.
        """
        lines = queue.Queue()

        def reader():
            try:
                for line in process.stdout:
                    lines.put(line)
            except (OSError, ValueError):
                pass
            lines.put(self._EOF)

        threading.Thread(target=reader, daemon=True).start()
        quiet_since = None
        while True:
            try:
                item = lines.get(timeout=0.2)
            except queue.Empty:
                if self._cancel:
                    return
                if process.poll() is not None:
                    quiet_since = quiet_since or time.monotonic()
                    if time.monotonic() - quiet_since >= self.EXIT_DRAIN_SECONDS:
                        self.output.emit('[info] Renderer exited but a child process (e.g. MPlay) '
                                         'still holds its output — continuing')
                        return
                continue
            if item is self._EOF:
                return
            quiet_since = None
            yield item

    def skip_current(self):
        """Stop only the running command; the job continues with the next one."""
        process = self._process
        if process:
            self._skip = True
            try:
                process.terminate()
            except Exception:
                pass

    @property
    def process_running(self):
        return self._process is not None

    def pause(self):
        self._paused = True
        self._pause_event.clear()

    def resume(self):
        self._paused = False
        self._pause_event.set()

    @property
    def is_paused(self):
        return self._paused


class RenderProgressDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Rendering')
        self.setMinimumWidth(420)
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self._render_start = 0
        self._frame_start = 0
        self._current_pass = ''
        self._pass_times = {}
        self._frames_in_pass = 0
        self._frames_done = 0
        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(1000)
        self._clock_timer.timeout.connect(self._tick_clock)
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        self.shot_label = QLabel('Shot: —')
        shot_font = QFont()
        shot_font.setBold(True)
        self.shot_label.setFont(shot_font)
        layout.addWidget(self.shot_label)

        self.pass_label = QLabel('Pass: —')
        layout.addWidget(self.pass_label)

        self.frame_label = QLabel('Frame: —')
        layout.addWidget(self.frame_label)

        self.stall_label = QLabel('')
        self.stall_label.setWordWrap(True)
        self.stall_label.setStyleSheet('color: #ffa726;')
        self.stall_label.setVisible(False)
        layout.addWidget(self.stall_label)

        frame_progress_group = QGroupBox('Frame Progress')
        frame_progress_layout = QVBoxLayout(frame_progress_group)
        self.bucket_progress = QProgressBar()
        self.bucket_progress.setTextVisible(True)
        self.bucket_progress.setFormat('%p%')
        self.bucket_progress.setMaximum(100)
        frame_progress_layout.addWidget(self.bucket_progress)
        layout.addWidget(frame_progress_group)

        info_group = QGroupBox('Timing')
        self.info_layout = QGridLayout(info_group)

        self.info_layout.addWidget(QLabel('Total time:'), 0, 0)
        self.uptime_label = QLabel('0:00:00')
        self.info_layout.addWidget(self.uptime_label, 0, 1)

        self.info_layout.addWidget(QLabel('Frame time:'), 1, 0)
        self.frame_time_label = QLabel('—')
        self.info_layout.addWidget(self.frame_time_label, 1, 1)

        self.info_layout.addWidget(QLabel('Sync time:'), 2, 0)
        self.sync_time_label = QLabel('—')
        self.info_layout.addWidget(self.sync_time_label, 2, 1)

        self._avg_row = 3
        self._avg_labels = {}

        layout.addWidget(info_group)

        total_group = QGroupBox('Total Job')
        total_layout = QVBoxLayout(total_group)
        self.total_progress = QProgressBar()
        self.total_progress.setTextVisible(True)
        self.total_progress.setFormat('%v / %m')
        total_layout.addWidget(self.total_progress)
        layout.addWidget(total_group)

        btn_row = QHBoxLayout()
        self.pause_btn = QPushButton('Pause')
        self.pause_btn.setCursor(Qt.PointingHandCursor)
        self.pause_btn.clicked.connect(self._toggle_pause)
        btn_row.addWidget(self.pause_btn)
        self.skip_btn = QPushButton('Skip Frame')
        self.skip_btn.setCursor(Qt.PointingHandCursor)
        self.skip_btn.setToolTip('Stop the frame/job that is rendering now and continue with the next one.')
        btn_row.addWidget(self.skip_btn)
        self.cancel_btn = QPushButton('Cancel')
        self.cancel_btn.setCursor(Qt.PointingHandCursor)
        btn_row.addWidget(self.cancel_btn)
        self.yt_screensaver_btn = QPushButton('YT Screensaver')
        self.yt_screensaver_btn.setCursor(Qt.PointingHandCursor)
        self.yt_screensaver_btn.clicked.connect(self._open_yt_screensaver)
        btn_row.addWidget(self.yt_screensaver_btn)
        self.keep_awake_label = QLabel('Keeping this PC awake')
        self.keep_awake_label.setObjectName('hint')
        self.keep_awake_label.setToolTip(
            'MazeHub stops this computer sleeping while the render runs '
            '(Render tab > Advanced). The YT Screensaver is not needed for that.')
        self.keep_awake_label.setVisible(False)
        btn_row.addWidget(self.keep_awake_label)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        self.close_btn = QPushButton('Close')
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.setVisible(False)
        self.close_btn.clicked.connect(self.accept)
        layout.addWidget(self.close_btn)

    def start_render(self):
        self._render_start = time.monotonic()

    def set_sync_time(self, seconds):
        self.sync_time_label.setText(self._format_duration(max(seconds, 0)))
        self._clock_timer.start()
        self._tick_clock()

    def set_shot(self, name, label='Shot'):
        self.shot_label.setText(f'{label}: {name}')

    def set_pass(self, name):
        self._current_pass = name.split('/')[-1]
        self.pass_label.setText(f'Pass: {self._current_pass}')

    def init_passes(self, passes):
        self._pass_times = {p.split('/')[-1]: [] for p in passes}
        self._update_avg_pass()

    def start_frame(self, frame_num=0, frames_in_pass=0, frames_done=0):
        self._frame_start = time.monotonic()
        self._frames_in_pass = frames_in_pass
        self._frames_done = frames_done
        self.bucket_progress.setValue(0)
        if frames_in_pass:
            self.frame_label.setText(f'Frame: {frame_num} ({frames_done} of {frames_in_pass})')
        else:
            self.frame_label.setText(f'Frame: {frame_num}')

    def set_bucket_progress(self, percent):
        self.bucket_progress.setValue(min(percent, 100))

    def stop_frame(self):
        if self._frame_start:
            elapsed = time.monotonic() - self._frame_start
            self.frame_time_label.setText(self._format_duration(elapsed))
            if self._current_pass:
                self._pass_times.setdefault(self._current_pass, []).append(elapsed)
            self._update_avg_pass()
            self._frame_start = 0

    def _update_avg_pass(self):
        if not self._pass_times:
            return
        for pass_name, times in self._pass_times.items():
            if pass_name not in self._avg_labels:
                lbl_name = QLabel(f'{pass_name}:')
                lbl_name.setObjectName('hint')
                lbl_time = QLabel('-:--:--')
                lbl_time.setObjectName('hint')
                self.info_layout.addWidget(lbl_name, self._avg_row, 0)
                self.info_layout.addWidget(lbl_time, self._avg_row, 1)
                self._avg_labels[pass_name] = lbl_time
                self._avg_row += 1
            if times:
                avg = sum(times) / len(times)
                self._avg_labels[pass_name].setText(self._format_duration(avg))

    def set_total(self, current, total):
        self.total_progress.setMaximum(total)
        self.total_progress.setValue(current)

    def _tick_clock(self):
        if self._render_start:
            elapsed = time.monotonic() - self._render_start
            self.uptime_label.setText(self._format_duration(elapsed))
        if self._frame_start:
            elapsed = time.monotonic() - self._frame_start
            self.frame_time_label.setText(self._format_duration(elapsed))

    def _format_duration(self, seconds):
        h = int(seconds) // 3600
        m = (int(seconds) % 3600) // 60
        s = int(seconds) % 60
        return f'{h}:{m:02d}:{s:02d}'

    def _toggle_pause(self):
        thread = self._render_thread
        if not thread:
            return
        if thread.is_paused:
            thread.resume()
            self.pause_btn.setText('Pause')
        else:
            thread.pause()
            self.pause_btn.setText('Resume')

    def _open_yt_screensaver(self):
        from settings import get_setting
        url = get_setting('yt_screensaver_url', '')
        if url:
            webbrowser.open(url)

    def set_render_thread(self, thread):
        self._render_thread = thread

    def set_stall(self, text):
        self.stall_label.setText(text)
        self.stall_label.setVisible(bool(text))

    def finish_render(self):
        self._clock_timer.stop()
        self.pause_btn.setEnabled(False)
        self.skip_btn.setEnabled(False)
        self.cancel_btn.setEnabled(False)
        self.set_stall('')
        self.close_btn.setVisible(True)


class _PassDiscoveryWorker(QThread):
    ready = Signal(int, object, str)
    failed = Signal(int, str)

    """mode 'main': read only the main USD layer (scan_main_layer_passes) and emit its dict.
    mode 'full': husk --list-passes on the composed stage, which opens every referenced file."""

    def __init__(self, husk_path, usd_file, generation, parent=None, mode='main'):
        super().__init__(parent)
        self.husk_path = husk_path
        self.usd_file = usd_file
        self.generation = generation
        self.mode = mode

    def run(self):
        try:
            if self.mode == 'main':
                self.ready.emit(self.generation, scan_main_layer_passes(self.usd_file, self.husk_path), '')
            else:
                passes, raw_output = discover_husk_passes(self.husk_path, self.usd_file)
                self.ready.emit(self.generation, passes, raw_output or '')
        except Exception as e:
            self.failed.emit(self.generation, str(e))


class _RopDiscoveryWorker(QThread):
    ready = Signal(int, object, str)

    def __init__(self, hython, hip_file, generation, parent=None):
        super().__init__(parent)
        self.hython = hython
        self.hip_file = hip_file
        self.generation = generation

    def run(self):
        try:
            rops, raw_output = discover_hip_rops(self.hython, self.hip_file)
        except Exception as e:
            rops, raw_output = [], f'ROP discovery failed: {e}'
        self.ready.emit(self.generation, rops, raw_output or '')


class FocusWheelSpinBox(QSpinBox):
    """A spin box the mouse wheel only changes once it has been clicked into, so scrolling
    the page past it never edits the value."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setFocusPolicy(Qt.StrongFocus)

    def wheelEvent(self, event):
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()  # let the page scroll instead


class CollapsibleSection(QWidget):
    """A header button with an arrow that shows or hides its content widget."""
    toggled = Signal(bool)

    def __init__(self, title, parent=None, expanded=False):
        super().__init__(parent)
        self._title = title
        self._note = ''
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)
        self.header = QToolButton()
        self.header.setCheckable(True)
        self.header.setChecked(expanded)
        self.header.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.header.setAutoRaise(True)
        self.header.setCursor(Qt.PointingHandCursor)
        self.header.toggled.connect(self._on_toggled)
        outer.addWidget(self.header)
        self.content = QWidget()
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(18, 0, 0, 0)
        outer.addWidget(self.content)
        self._on_toggled(expanded, emit=False)

    def set_note(self, note):
        self._note = note
        self._update_header()

    def is_expanded(self):
        return self.header.isChecked()

    def set_expanded(self, expanded):
        self.header.setChecked(expanded)

    def _update_header(self):
        self.header.setText(f'{self._title} ({self._note})' if self._note else self._title)

    def _on_toggled(self, expanded, emit=True):
        self.header.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self.content.setVisible(expanded)
        self._update_header()
        if emit:
            self.toggled.emit(expanded)


class BatchesDialog(QDialog):
    """Active render batches: pick one and render a machine's share on this PC."""

    def __init__(self, page, parent=None):
        super().__init__(parent)
        self.page = page
        self.choice = None          # (batch, machine) to render after the dialog closes
        self._batches = []
        self._current = None
        self.setWindowTitle('Render Batches')
        self.resize(900, 620)
        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel('<b>Active batches</b>'))
        top.addStretch()
        self.new_btn = QPushButton('New Batch from Current Settings…')
        self.new_btn.clicked.connect(self._new_batch)
        top.addWidget(self.new_btn)
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.clicked.connect(self.refresh)
        top.addWidget(self.refresh_btn)
        layout.addLayout(top)

        self.active_table = self._make_table(['Batch', 'Shot / Asset', 'Passes', 'Frames', 'Machines', 'Created'])
        layout.addWidget(self.active_table, 2)
        self.empty_label = QLabel('No active batches. Use "New Batch from Current Settings…" or '
                                  'Create Batch… on the Render tab.')
        self.empty_label.setObjectName('hint')
        layout.addWidget(self.empty_label)

        self.finished = CollapsibleSection('Finished')
        self.finished_table = self._make_table(['Batch', 'Shot / Asset', 'Frames', 'Failed', 'Created'])
        self.finished.content_layout.addWidget(self.finished_table)
        layout.addWidget(self.finished)

        layout.addWidget(QLabel('<b>Machines</b>'))
        self.slots_table = self._make_table(['Machine', 'Frames', 'State', 'Latest log'])
        layout.addWidget(self.slots_table, 2)

        buttons = QHBoxLayout()
        self.next_btn = QPushButton('Render Next Free Machine')
        self.next_btn.setDefault(True)
        self.next_btn.clicked.connect(self._render_next)
        buttons.addWidget(self.next_btn)
        self.machine_btn = QPushButton('Render Machine…')
        self.machine_btn.clicked.connect(self._render_machine)
        buttons.addWidget(self.machine_btn)
        self.retry_btn = QPushButton('Re-render Failed Frames…')
        self.retry_btn.clicked.connect(self._retry)
        buttons.addWidget(self.retry_btn)
        self.logs_btn = QPushButton('Open Logs')
        self.logs_btn.clicked.connect(self._open_logs)
        buttons.addWidget(self.logs_btn)
        buttons.addStretch()
        self.delete_btn = QPushButton('Delete Batch')
        self.delete_btn.clicked.connect(self._delete)
        buttons.addWidget(self.delete_btn)
        close_btn = QPushButton('Close')
        close_btn.clicked.connect(self.reject)
        buttons.addWidget(close_btn)
        layout.addLayout(buttons)

        self.active_table.itemSelectionChanged.connect(lambda: self._on_select(self.active_table))
        self.finished_table.itemSelectionChanged.connect(lambda: self._on_select(self.finished_table))
        self.refresh()

    @staticmethod
    def _make_table(headers):
        t = QTableWidget(0, len(headers))
        t.setHorizontalHeaderLabels(headers)
        t.setSelectionBehavior(QTableWidget.SelectRows)
        t.setSelectionMode(QTableWidget.SingleSelection)
        t.setEditTriggers(QTableWidget.NoEditTriggers)
        t.verticalHeader().setVisible(False)
        t.horizontalHeader().setStretchLastSection(True)
        return t

    def _active(self):
        return [b for b in self._batches if b['_state'] == 'active']

    def _finished(self):
        return [b for b in self._batches if b['_state'] == 'finished']

    def refresh(self):
        keep = self._current['id'] if self._current else None
        self._batches = list_render_batches(self.page.project_root)
        self._fill(self.active_table, self._active(), active=True)
        self._fill(self.finished_table, self._finished(), active=False)
        self.empty_label.setVisible(not self._active())
        self.finished.set_note(str(len(self._finished())) if self._finished() else '')
        target = next((b for b in self._batches if b['id'] == keep), None)
        if target is None and len(self._active()) == 1:
            target = self._active()[0]
        self._select(target)

    def _fill(self, table, batches, active):
        table.blockSignals(True)
        table.setRowCount(len(batches))
        for row, b in enumerate(batches):
            frames = sorted({f for fr in batch_jobs(b).values() for f in fr})
            passes = ', '.join(k.split('|')[-1].rstrip('/').split('/')[-1] or k for k in batch_jobs(b))
            states = [s['state'] for s in b['_slots']]
            if active:
                summary = ' · '.join(f'{states.count(st)} {st}' for st in ('running', 'done', 'free', 'stale')
                                     if states.count(st))
                cells = [b['id'], b['context']['name'], passes, f'{compact_frames(frames)} ({len(frames)})',
                         f'{b["machine_count"]}: {summary}', f'{b.get("created_by", "")} on '
                         f'{b.get("created_on", "")}, {b.get("created_at", "")}']
            else:
                failed = len({(d['key'], d['frame']) for d in batch_failed_frames(b)[1]})
                cells = [b['id'], b['context']['name'], f'{len(frames)}', str(failed), b.get('created_at', '')]
            for col, text in enumerate(cells):
                table.setItem(row, col, QTableWidgetItem(str(text)))
        table.resizeColumnsToContents()
        table.blockSignals(False)

    def _select(self, batch):
        self._current = batch
        for table, group in ((self.active_table, self._active()), (self.finished_table, self._finished())):
            table.blockSignals(True)
            table.clearSelection()
            if batch is not None:
                for row, b in enumerate(group):
                    if b['id'] == batch['id']:
                        table.selectRow(row)
            table.blockSignals(False)
        self._show_slots()

    def _on_select(self, table):
        rows = {i.row() for i in table.selectedItems()}
        group = self._active() if table is self.active_table else self._finished()
        if rows:
            self._select(group[min(rows)])

    def _show_slots(self):
        b = self._current
        self.slots_table.setRowCount(0 if b is None else int(b['machine_count']))
        if b is not None:
            for row, slot in enumerate(b['_slots']):
                log = latest_machine_log(b, slot['machine'])
                cells = [str(slot['machine']), describe_share(b, slot['machine']), describe_slot(slot),
                         log.name if log else '']
                for col, text in enumerate(cells):
                    self.slots_table.setItem(row, col, QTableWidgetItem(text))
            self.slots_table.resizeColumnsToContents()
        active = b is not None and b['_state'] == 'active'
        self.next_btn.setEnabled(active and next_free_machine(b) is not None)
        self.machine_btn.setEnabled(active)
        self.retry_btn.setEnabled(b is not None and bool(batch_failed_frames(b)[0]))
        self.logs_btn.setEnabled(b is not None)
        self.delete_btn.setEnabled(b is not None)

    def _render_next(self):
        n = next_free_machine(self._current) if self._current else None
        if n is None:
            QMessageBox.information(self, 'Render batch', 'Every machine of this batch is taken or done.')
            self.refresh()
            return
        self.choice = (self._current, n)
        self.accept()

    def _ask_machine_number(self, batch):
        n, ok = QInputDialog.getInt(self, 'Render Machine', f'Machine (1-{batch["machine_count"]}):',
                                    1, 1, int(batch['machine_count']))
        return n if ok else None

    def _render_machine(self):
        if not self._current:
            return
        n = self._ask_machine_number(self._current)
        if n:
            self.choice = (self._current, n)
            self.accept()

    def _new_batch(self):
        batch = self.page._create_batch()
        if batch is None:
            return
        if self.page._ask_render_first_slot(batch):
            self.choice = (batch, 1)
            self.accept()
            return
        self._current = batch
        self.refresh()

    def _retry(self):
        if not self._current:
            return
        batch = self.page._create_retry_batch(self._current)
        if batch is None:
            return
        if self.page._ask_render_first_slot(batch):
            self.choice = (batch, 1)
            self.accept()
            return
        self._current = batch
        self.refresh()

    def _open_logs(self):
        if self._current:
            from PySide6.QtGui import QDesktopServices
            from PySide6.QtCore import QUrl
            logs = Path(self._current['_dir']) / 'logs'
            logs.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(logs)))

    def _confirm_delete(self, batch):
        reply = QMessageBox.question(
            self, 'Delete batch',
            f'Delete batch {batch["id"]}?\n\nRendered frames are not touched. The batch folder (settings, '
            'status and logs) is renamed to .deleted-… inside render_batches, not erased.',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return reply == QMessageBox.Yes

    def _delete(self):
        if self._current and self._confirm_delete(self._current):
            try:
                delete_render_batch(self._current)
            except OSError as e:
                QMessageBox.warning(self, 'Delete batch', f'Could not delete: {e}')
            self._current = None
            self.refresh()


class RenderPage(QWidget):
    def __init__(self, project_root, pipeline_dir, apps_config=None, parent=None):
        super().__init__(parent)
        self.project_root = project_root
        self.pipeline_dir = pipeline_dir
        self.apps_config = apps_config or {}
        self._render_thread = None
        self._render_dialog = None
        # Render batch this machine is rendering a slot of (None outside a batch).
        self._batch = None
        self._batch_machine = None
        self._batch_share = {}
        self._batch_full_share = {}
        self._batch_resume_note = ''
        self._batch_snapshot = None
        self._batch_last_status = 0.0
        self._batch_frames_done = 0
        self._build()

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        outer.addWidget(scroll)

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(24, 24, 24, 24)

        header = QHBoxLayout()
        title = QLabel('Render')
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title.setFont(title_font)
        header.addWidget(title)
        header.addStretch()
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.setMinimumHeight(32)
        self.refresh_btn.setCursor(Qt.PointingHandCursor)
        self.refresh_btn.clicked.connect(self._refresh_all)
        header.addWidget(self.refresh_btn)
        layout.addLayout(header)
        layout.addSpacing(8)

        self.batch_banner = QFrame()
        self.batch_banner.setObjectName('batchBanner')
        self.batch_banner.setStyleSheet(
            '#batchBanner { border: 1px solid #00c853; border-radius: 6px; padding: 4px; }')
        banner_row = QHBoxLayout(self.batch_banner)
        self.batch_banner_label = QLabel('')
        self.batch_banner_label.setWordWrap(True)
        banner_row.addWidget(self.batch_banner_label, 1)
        self.leave_batch_btn = QPushButton('Leave Batch')
        self.leave_batch_btn.setCursor(Qt.PointingHandCursor)
        self.leave_batch_btn.clicked.connect(self._leave_batch_clicked)
        banner_row.addWidget(self.leave_batch_btn)
        self.batch_banner.setVisible(False)
        layout.addWidget(self.batch_banner)

        # Only the picker lives in the sub-tabs; everything below is shared and
        # always follows the active tab's selection.
        self.ctx_tabs = QTabWidget()
        shots_tab = QWidget()
        shot_row = QHBoxLayout(shots_tab)
        shot_row.addWidget(QLabel('Shot:'))
        self.shot_combo = QComboBox()
        self.shot_combo.setMinimumWidth(260)
        self.shot_combo.currentTextChanged.connect(self._on_context_changed)
        shot_row.addWidget(self.shot_combo, 1)
        self.ctx_tabs.addTab(shots_tab, 'Shots')

        from make_folders import NEW_ASSET_CATEGORY_LIST
        assets_tab = QWidget()
        asset_row = QHBoxLayout(assets_tab)
        asset_row.addWidget(QLabel('Category:'))
        self.asset_cat_combo = QComboBox()
        self.asset_cat_combo.addItems(NEW_ASSET_CATEGORY_LIST)
        self.asset_cat_combo.currentTextChanged.connect(self._on_asset_category_changed)
        asset_row.addWidget(self.asset_cat_combo)
        asset_row.addWidget(QLabel('Asset:'))
        self.asset_combo = QComboBox()
        self.asset_combo.setMinimumWidth(260)
        self.asset_combo.currentTextChanged.connect(self._on_context_changed)
        asset_row.addWidget(self.asset_combo, 1)
        self.ctx_tabs.addTab(assets_tab, 'Assets')

        from settings import get_render_setting
        if get_render_setting('render_context_type', 'shot') == 'asset':
            self.ctx_tabs.setCurrentIndex(1)
        self.ctx_tabs.currentChanged.connect(self._on_context_tab_changed)
        layout.addWidget(self.ctx_tabs)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel('Render Mode:'))
        self.render_mode_combo = QComboBox()
        self.render_mode_combo.setMinimumWidth(260)
        self.render_mode_combo.addItem('husk (USD file)', 'husk')
        self.render_mode_combo.addItem('hrender (.hip file)', 'hrender')
        self.render_mode_combo.setToolTip(
            'husk renders an exported USD file. hrender renders ROPs straight from the shot .hip.')
        self.render_mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        mode_row.addWidget(self.render_mode_combo, 1)
        layout.addLayout(mode_row)

        self.usd_row_widget = QWidget()
        usd_row = QHBoxLayout(self.usd_row_widget)
        usd_row.setContentsMargins(0, 0, 0, 0)
        usd_row.addWidget(QLabel('USD File:'))
        self.usd_combo = QComboBox()
        self.usd_combo.setMinimumWidth(260)
        self.usd_combo.currentTextChanged.connect(self._on_usd_changed)
        usd_row.addWidget(self.usd_combo, 1)
        layout.addWidget(self.usd_row_widget)

        self.hip_row_widget = QWidget()
        hip_row = QHBoxLayout(self.hip_row_widget)
        hip_row.setContentsMargins(0, 0, 0, 0)
        hip_row.addWidget(QLabel('HIP File:'))
        self.hip_combo = QComboBox()
        self.hip_combo.setMinimumWidth(260)
        self.hip_combo.currentTextChanged.connect(self._on_usd_changed)
        hip_row.addWidget(self.hip_combo, 1)
        layout.addWidget(self.hip_row_widget)
        self.hip_row_widget.setVisible(False)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel('Name:'))
        self.render_name_combo = QComboBox()
        self.render_name_combo.setEditable(True)
        self.render_name_combo.setInsertPolicy(QComboBox.NoInsert)
        self.render_name_combo.setMinimumWidth(260)
        self.render_name_combo.lineEdit().setPlaceholderText('optional, e.g. lighting')
        self.render_name_combo.setToolTip(
            'Optional name added to the render folder and file names, like the descriptor\n'
            'in the Maya/Blender USD export: <shot>_<name>_v001. Each name has its own versions,\n'
            'so renders from different USD files don\'t overwrite each other. Leave empty for <shot>_v001.')
        self.render_name_combo.currentTextChanged.connect(self._on_render_name_changed)
        name_row.addWidget(self.render_name_combo, 1)
        name_row.addStretch()
        layout.addLayout(name_row)
        self.render_name_hint = QLabel('')
        self.render_name_hint.setObjectName('hint')
        self.render_name_hint.setWordWrap(True)
        self.render_name_hint.setVisible(False)
        layout.addWidget(self.render_name_hint)

        version_row = QHBoxLayout()
        version_row.addWidget(QLabel('Version:'))
        self.version_combo = QComboBox()
        self.version_combo.setMinimumWidth(260)
        version_row.addWidget(self.version_combo, 1)
        version_row.addStretch()
        layout.addLayout(version_row)

        houdini_version_row = QHBoxLayout()
        houdini_version_row.addWidget(QLabel('Houdini Version:'))
        self.houdini_version_combo = QComboBox()
        self.houdini_version_combo.setMinimumWidth(260)
        self.houdini_version_combo.addItems(['22.0', '21.0'])
        idx = self.houdini_version_combo.findText(str(get_render_setting('render_houdini_version', '22.0')))
        self.houdini_version_combo.setCurrentIndex(max(idx, 0))
        self.houdini_version_combo.currentTextChanged.connect(
            lambda v: self._save('render_houdini_version', v))
        houdini_version_row.addWidget(self.houdini_version_combo, 1)
        houdini_version_row.addStretch()
        layout.addLayout(houdini_version_row)

        self.engine_row_widget = QWidget()
        render_engine_row = QHBoxLayout(self.engine_row_widget)
        render_engine_row.setContentsMargins(0, 0, 0, 0)
        render_engine_row.addWidget(QLabel('Render Engine:'))
        self.render_engine_combo = QComboBox()
        self.render_engine_combo.setMinimumWidth(260)
        self.render_engine_combo.addItem('Karma XPU', 'xpu')
        self.render_engine_combo.addItem('Karma CPU', 'cpu')
        self.render_engine_combo.addItem('From USD render settings', 'usd')
        self.render_engine_combo.setItemData(
            2, "Don't override the engine: husk uses the render delegate and settings saved in "
               "the USD's render settings.", Qt.ToolTipRole)
        self.render_engine_combo.setToolTip(
            'Karma XPU / Karma CPU override the engine for this render.\n'
            "From USD render settings uses whatever the USD's render settings choose.")
        idx = self.render_engine_combo.findData(get_render_setting('render_engine', 'xpu'))
        self.render_engine_combo.setCurrentIndex(max(idx, 0))
        self.render_engine_combo.currentIndexChanged.connect(self._on_render_engine_changed)
        render_engine_row.addWidget(self.render_engine_combo, 1)
        render_engine_row.addStretch()
        layout.addWidget(self.engine_row_widget)

        order_row = QHBoxLayout()
        order_row.addWidget(QLabel('Render Order:'))
        self.render_order_combo = QComboBox()
        self.render_order_combo.setMinimumWidth(260)
        self.render_order_combo.addItem('Frame by frame, per pass', 'pass_major')
        self.render_order_combo.addItem('Pass by pass, per frame', 'frame_major')
        self.render_order_combo.setToolTip(
            'Frame by frame, per pass: every frame of the first pass, then the next pass.\n'
            'Pass by pass, per frame: every pass of frame 1, then frame 2, …\n'
            'husk mode only.')
        idx = self.render_order_combo.findData(get_render_setting('render_order', 'pass_major'))
        self.render_order_combo.setCurrentIndex(max(idx, 0))
        self.render_order_combo.currentIndexChanged.connect(self._on_render_order_changed)
        order_row.addWidget(self.render_order_combo, 1)
        order_row.addStretch()
        layout.addLayout(order_row)

        self.mplay_cb = QCheckBox('Show frames in MPlay while rendering')
        self.mplay_cb.setToolTip(
            'husk mode only: opens one MPlay window that updates as each frame renders. '
            'Closing MPlay stops the current frame.')
        self.mplay_cb.setChecked(bool(get_render_setting('render_mplay', False)))
        self.mplay_cb.toggled.connect(
            lambda on: (self._save('render_mplay', bool(on)), self._update_advanced_note()))
        layout.addWidget(self.mplay_cb)

        self._build_advanced(layout, get_render_setting)

        layout.addSpacing(8)

        passes_group = QGroupBox('Render Passes')
        passes_layout = QVBoxLayout(passes_group)

        passes_toolbar = QHBoxLayout()
        self.select_all_btn = QPushButton('Select All')
        self.select_all_btn.setMinimumHeight(32)
        self.select_all_btn.setCursor(Qt.PointingHandCursor)
        self.select_all_btn.clicked.connect(self._select_all_passes)
        passes_toolbar.addWidget(self.select_all_btn)
        self.deselect_all_btn = QPushButton('Deselect All')
        self.deselect_all_btn.setMinimumHeight(32)
        self.deselect_all_btn.setCursor(Qt.PointingHandCursor)
        self.deselect_all_btn.clicked.connect(self._deselect_all_passes)
        passes_toolbar.addWidget(self.deselect_all_btn)
        self.scan_refs_btn = QPushButton('Scan Referenced Files')
        self.scan_refs_btn.setMinimumHeight(32)
        self.scan_refs_btn.setCursor(Qt.PointingHandCursor)
        self.scan_refs_btn.setToolTip(
            'Also look for passes in the USD files the selected file references, using husk.\n'
            'On OneDrive this downloads those files first, which can take a long time.')
        self.scan_refs_btn.clicked.connect(self._scan_referenced_passes)
        self.scan_refs_btn.setVisible(False)
        passes_toolbar.addWidget(self.scan_refs_btn)
        passes_toolbar.addStretch()
        passes_layout.addLayout(passes_toolbar)

        self.passes_container = QWidget()
        self.passes_layout = QVBoxLayout(self.passes_container)
        self.passes_layout.setAlignment(Qt.AlignTop)
        passes_layout.addWidget(self.passes_container)

        self.no_passes_label = QLabel('No passes found. Select a USD file to discover passes.')
        self.no_passes_label.setObjectName('hint')
        passes_layout.addWidget(self.no_passes_label)
        self._no_passes_text = self.no_passes_label.text()
        self._discover_gen = 0
        self._pass_scan = None

        layout.addWidget(passes_group)

        layout.addSpacing(8)

        frame_group = QGroupBox('Frame Range')
        frame_outer = QVBoxLayout(frame_group)
        frame_layout = QHBoxLayout()
        frame_outer.addLayout(frame_layout)

        self.frame_source_combo = QComboBox()
        self.frame_source_combo.addItem('From shot', 'shot')
        self.frame_source_combo.addItem('From USD file', 'usd')
        self.frame_source_combo.addItem('Custom', 'custom')
        self.frame_source_combo.setToolTip(
            "From USD file (default): the start/end time codes saved in the selected USD file;\n"
            "the shot's or asset's range when the USD has none.\n"
            "From shot / asset: the frame range in the shot's or asset's info.\n"
            'Custom: type your own; typing in Start or End switches to Custom. Custom is not\n'
            'remembered: picking another shot, asset or USD file goes back to the saved source.')
        self.frame_source_combo.setCurrentIndex(self.frame_source_combo.findData(self._saved_frame_source()))
        self.frame_source_combo.currentIndexChanged.connect(self._on_frame_source_changed)
        frame_layout.addWidget(self.frame_source_combo)
        self._shot_range = None
        self._usd_range = None       # (start, end), 'none' or None while not read yet
        self._setting_frames = False
        self._frame_range_note = ''

        frame_layout.addWidget(QLabel('Start:'))
        self.start_frame_spin = FocusWheelSpinBox()
        self.start_frame_spin.setRange(0, 999999)
        self.start_frame_spin.setValue(1001)
        frame_layout.addWidget(self.start_frame_spin)

        frame_layout.addWidget(QLabel('End:'))
        self.end_frame_spin = FocusWheelSpinBox()
        self.end_frame_spin.setRange(0, 999999)
        self.end_frame_spin.setValue(1240)
        frame_layout.addWidget(self.end_frame_spin)

        frame_layout.addWidget(QLabel('Interval:'))
        self.interval_spin = FocusWheelSpinBox()
        self.interval_spin.setRange(1, 9999)
        self.interval_spin.setValue(1)
        self.interval_spin.setToolTip('Render every Nth frame (1 = every frame)')
        frame_layout.addWidget(self.interval_spin)

        frame_layout.addStretch()
        self.frame_source_hint = QLabel('')
        self.frame_source_hint.setObjectName('hint')
        self.frame_source_hint.setVisible(False)
        frame_outer.addWidget(self.frame_source_hint)
        self.start_frame_spin.valueChanged.connect(self._on_frame_edited)
        self.end_frame_spin.valueChanged.connect(self._on_frame_edited)
        layout.addWidget(frame_group)

        layout.addSpacing(8)

        btn_row = QHBoxLayout()
        self.render_btn = QPushButton('Render Selected Passes')
        self.render_btn.setMinimumHeight(36)
        self.render_btn.setCursor(Qt.PointingHandCursor)
        self.render_btn.clicked.connect(self._start_render)
        btn_row.addWidget(self.render_btn)
        self.cancel_btn = QPushButton('Cancel')
        self.cancel_btn.setMinimumHeight(36)
        self.cancel_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_render)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addStretch()
        self.create_batch_btn = QPushButton('Create Batch…')
        self.create_batch_btn.setMinimumHeight(36)
        self.create_batch_btn.setCursor(Qt.PointingHandCursor)
        self.create_batch_btn.setToolTip(
            'Split this render over several machines: saves these settings as a batch that other\n'
            'PCs open from Batches… and render their share of the frames.')
        self.create_batch_btn.clicked.connect(self._create_batch_clicked)
        btn_row.addWidget(self.create_batch_btn)
        self.batches_btn = QPushButton('Batches…')
        self.batches_btn.setMinimumHeight(36)
        self.batches_btn.setCursor(Qt.PointingHandCursor)
        self.batches_btn.setToolTip('Active render batches: render this machine\'s share of one.')
        self.batches_btn.clicked.connect(self._open_batches)
        btn_row.addWidget(self.batches_btn)
        layout.addLayout(btn_row)

        layout.addSpacing(8)

        log_group = QGroupBox('Output Log')
        log_layout = QVBoxLayout(log_group)
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        # Keep the widget small on long renders; the saved render log file has everything.
        self.log_output.document().setMaximumBlockCount(self.LOG_MAX_LINES)
        self.log_output.setObjectName('renderLog')
        self.log_output.setMinimumHeight(150)
        log_layout.addWidget(self.log_output)
        self.clear_log_btn = QPushButton('Clear Log')
        self.clear_log_btn.setCursor(Qt.PointingHandCursor)
        self.clear_log_btn.clicked.connect(self.log_output.clear)
        log_layout.addWidget(self.clear_log_btn)
        layout.addWidget(log_group)

        layout.addStretch()

        scroll.setWidget(container)
        self._keep_awake = None
        self._render_launched = False
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._stop_keep_awake)
        idx = self.render_mode_combo.findData(get_render_setting('render_mode', 'husk'))
        if idx > 0:
            self.render_mode_combo.setCurrentIndex(idx)  # runs _on_mode_changed
        self._update_advanced_note()
        self._refresh_contexts()

    # ---- Advanced section -------------------------------------------------
    def _build_advanced(self, layout, get_render_setting):
        self.advanced = CollapsibleSection(
            'Advanced', expanded=bool(get_render_setting('render_advanced_expanded', False)))
        self.advanced.toggled.connect(lambda on: self._save('render_advanced_expanded', bool(on)))
        adv = self.advanced.content_layout

        self.save_log_cb = QCheckBox('Save render log to the render folder')
        self.save_log_cb.setToolTip(
            'Writes the Output Log to render/<shot>[_<name>]_vNNN/<shot>[_<name>]_vNNN_render_<time>.log, '
            'next to the pass folders. Written as the render runs, so a hung render still leaves a log.')
        self.save_log_cb.setChecked(bool(get_render_setting('render_save_log', True)))
        self.save_log_cb.toggled.connect(self._on_save_log_toggled)
        adv.addWidget(self.save_log_cb)

        self.skip_sync_confirm_cb = QCheckBox(
            'Skip the confirmation after USD sync and render straight away')
        self.skip_sync_confirm_cb.setToolTip(
            'If the sync finds missing or failed files, MazeHub renders anyway and lists them in the log.')
        self.skip_sync_confirm_cb.setChecked(bool(get_render_setting('render_skip_sync_confirm', False)))
        self.skip_sync_confirm_cb.toggled.connect(
            lambda on: (self._save('render_skip_sync_confirm', bool(on)), self._update_advanced_note()))
        adv.addWidget(self.skip_sync_confirm_cb)

        mplay_restart_row = QHBoxLayout()
        mplay_restart_row.setContentsMargins(0, 0, 0, 0)
        self.mplay_restart_label = QLabel('Restart MPlay every')
        mplay_restart_row.addWidget(self.mplay_restart_label)
        self.mplay_restart_spin = QSpinBox()
        self.mplay_restart_spin.setRange(0, 9999)
        self.mplay_restart_spin.setSpecialValueText('never')
        self.mplay_restart_spin.setSuffix(' frames')
        self.mplay_restart_spin.setValue(int(get_render_setting('render_mplay_restart', 25)))
        self.mplay_restart_spin.setToolTip(
            'MPlay keeps every frame it is sent in memory. On long renders that can fill the RAM and\n'
            'make frames fail. MazeHub closes the MPlay window this render opened every N frames\n'
            '(and before retrying a failed frame); the next frame opens a fresh one.')
        self.mplay_restart_spin.valueChanged.connect(
            lambda v: (self._save('render_mplay_restart', int(v)), self._update_advanced_note()))
        mplay_restart_row.addWidget(self.mplay_restart_spin)
        self.mplay_restart_hint = QLabel('(when MPlay is on)')
        self.mplay_restart_hint.setObjectName('hint')
        mplay_restart_row.addWidget(self.mplay_restart_hint)
        mplay_restart_row.addStretch()
        adv.addLayout(mplay_restart_row)

        # Resolution override (husk only)
        self.res_widget = QWidget()
        res_row = QHBoxLayout(self.res_widget)
        res_row.setContentsMargins(0, 0, 0, 0)
        res_row.addWidget(QLabel('Resolution:'))
        self.res_mode_combo = QComboBox()
        self.res_mode_combo.addItem('From USD', 'usd')
        self.res_mode_combo.addItem('Custom size', 'size')
        self.res_mode_combo.addItem('Percentage', 'percent')
        self.res_mode_combo.setToolTip(
            'Override the resolution for quick renders (husk mode only).\n'
            'Output file names stay the same, so use a Name like "preview" to keep full-res frames.')
        res_row.addWidget(self.res_mode_combo)
        self.res_w_spin = QSpinBox()
        self.res_w_spin.setRange(16, 16384)
        self.res_w_spin.setValue(int(get_render_setting('render_res_width', 1920)))
        self.res_x_label = QLabel('×')
        self.res_h_spin = QSpinBox()
        self.res_h_spin.setRange(16, 16384)
        self.res_h_spin.setValue(int(get_render_setting('render_res_height', 1080)))
        self.res_pct_spin = QSpinBox()
        self.res_pct_spin.setRange(1, 400)
        self.res_pct_spin.setSuffix(' %')
        self.res_pct_spin.setValue(int(get_render_setting('render_res_percent', 50)))
        self.res_pct_buttons = []
        for w in (self.res_w_spin, self.res_x_label, self.res_h_spin, self.res_pct_spin):
            res_row.addWidget(w)
        for pct in (25, 50, 75):
            b = QPushButton(f'{pct}%')
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, v=pct: self.res_pct_spin.setValue(v))
            self.res_pct_buttons.append(b)
            res_row.addWidget(b)
        self.res_hint = QLabel('husk mode only')
        self.res_hint.setObjectName('hint')
        self.res_hint.setVisible(False)
        res_row.addWidget(self.res_hint)
        res_row.addStretch()
        idx = self.res_mode_combo.findData(get_render_setting('render_res_mode', 'usd'))
        self.res_mode_combo.setCurrentIndex(max(idx, 0))
        self.res_mode_combo.currentIndexChanged.connect(self._on_resolution_changed)
        self.res_w_spin.valueChanged.connect(self._on_resolution_changed)
        self.res_h_spin.valueChanged.connect(self._on_resolution_changed)
        self.res_pct_spin.valueChanged.connect(self._on_resolution_changed)
        adv.addWidget(self.res_widget)
        self._show_resolution_fields()

        self.keep_awake_cb = QCheckBox('Keep this computer awake while rendering')
        self.keep_awake_cb.setToolTip(
            'Stops the computer sleeping during the USD sync and the render, '
            'so you don\'t need the YT Screensaver for that.')
        self.keep_awake_cb.setChecked(bool(get_render_setting('render_keep_awake', True)))
        self.keep_screen_on_cb = QCheckBox('Keep the screen on too')
        self.keep_screen_on_cb.setToolTip('Also stops the screen turning off and the screensaver starting.')
        self.keep_screen_on_cb.setChecked(bool(get_render_setting('render_keep_screen_on', True)))
        self.keep_awake_cb.toggled.connect(self._on_keep_awake_toggled)
        self.keep_screen_on_cb.toggled.connect(lambda on: self._save('render_keep_screen_on', bool(on)))
        adv.addWidget(self.keep_awake_cb)
        screen_row = QHBoxLayout()
        screen_row.setContentsMargins(22, 0, 0, 0)
        screen_row.addWidget(self.keep_screen_on_cb)
        screen_row.addStretch()
        adv.addLayout(screen_row)
        self.keep_screen_on_cb.setEnabled(self.keep_awake_cb.isChecked())

        layout.addWidget(self.advanced)

    def _on_keep_awake_toggled(self, on):
        self._save('render_keep_awake', bool(on))
        self.keep_screen_on_cb.setEnabled(bool(on))
        self._update_advanced_note()

    def _show_resolution_fields(self):
        mode = self.res_mode_combo.currentData()
        for w in (self.res_w_spin, self.res_x_label, self.res_h_spin):
            w.setVisible(mode == 'size')
        for w in [self.res_pct_spin] + self.res_pct_buttons:
            w.setVisible(mode == 'percent')

    def _on_resolution_changed(self, *_):
        self._show_resolution_fields()
        self._save('render_res_mode', self.res_mode_combo.currentData())
        self._save('render_res_width', self.res_w_spin.value())
        self._save('render_res_height', self.res_h_spin.value())
        self._save('render_res_percent', self.res_pct_spin.value())
        self._update_advanced_note()

    def _resolution_args(self):
        """husk arguments for the resolution override, [] for none."""
        mode = self.res_mode_combo.currentData()
        if mode == 'size':
            return ['--res', str(self.res_w_spin.value()), str(self.res_h_spin.value())]
        if mode == 'percent':
            return ['--res-scale', str(self.res_pct_spin.value())]
        return []

    def _resolution_text(self):
        mode = self.res_mode_combo.currentData()
        if mode == 'size':
            return f'{self.res_w_spin.value()} x {self.res_h_spin.value()} (override)'
        if mode == 'percent':
            return f"{self.res_pct_spin.value()}% of the USD's resolution"
        return ''

    def _update_advanced_note(self):
        if not hasattr(self, 'advanced'):
            return
        notes = []
        mode = self.res_mode_combo.currentData()
        if mode == 'size':
            notes.append(f'resolution {self.res_w_spin.value()}x{self.res_h_spin.value()}')
        elif mode == 'percent':
            notes.append(f'resolution {self.res_pct_spin.value()}%')
        if self.skip_sync_confirm_cb.isChecked():
            notes.append('no sync confirmation')
        if not self.keep_awake_cb.isChecked():
            notes.append('may sleep')
        if self.mplay_cb.isChecked() and self.mplay_restart_spin.value() == 0:
            notes.append('MPlay never restarted')
        self.advanced.set_note(', '.join(notes))
        res = self._resolution_text() if self._render_mode() == 'husk' else ''
        self.render_btn.setToolTip(f'Resolution override: {res}' if res else '')

    # ---- Frame range source ------------------------------------------------
    FRAME_SOURCES = ('usd', 'shot')  # the saved choices; Custom is never remembered

    @classmethod
    def _saved_frame_source(cls):
        from settings import get_render_setting
        saved = get_render_setting('render_frame_source', 'usd')
        return saved if saved in cls.FRAME_SOURCES else 'usd'  # older versions saved 'custom'

    def _frame_source(self):
        source = self.frame_source_combo.currentData()
        if source == 'usd' and self._render_mode() == 'hrender':
            return 'shot'
        return source

    def _on_frame_source_changed(self, _index):
        source = self.frame_source_combo.currentData()
        if source in self.FRAME_SOURCES:
            self._save('render_frame_source', source)
        self._update_frame_range()

    def _on_frame_edited(self, _value):
        if self._batch is not None or self._setting_frames:
            return
        if self.frame_source_combo.currentData() != 'custom':
            self.frame_source_combo.blockSignals(True)
            self.frame_source_combo.setCurrentIndex(self.frame_source_combo.findData('custom'))
            self.frame_source_combo.blockSignals(False)
        self._update_frame_range()

    def _reset_custom_frame_source(self):
        """Custom applies to the current selection only: a new shot/asset/USD goes back to the
        saved source."""
        if self._batch is not None or self.frame_source_combo.currentData() != 'custom':
            return
        self.frame_source_combo.blockSignals(True)
        self.frame_source_combo.setCurrentIndex(self.frame_source_combo.findData(self._saved_frame_source()))
        self.frame_source_combo.blockSignals(False)

    def _set_frames(self, start, end):
        self._setting_frames = True
        try:
            self.start_frame_spin.setValue(int(start))
            self.end_frame_spin.setValue(int(end))
        finally:
            self._setting_frames = False

    def _known_usd_range(self):
        if self._render_mode() == 'hrender' or not isinstance(self._usd_range, tuple):
            return None
        return self._usd_range

    @staticmethod
    def _fmt_range(r):
        return f'{r[0]}-{r[1]}'

    def _update_frame_range(self):
        if self._batch is not None:
            return
        source = self._frame_source()
        hint = ''
        what = 'asset' if self._context_type() == 'asset' else 'shot'
        if source == 'shot':
            if self._shot_range:
                self._set_frames(*self._shot_range)
            elif self._context():
                hint = f'{what.capitalize()} has no frame range'
        elif source == 'usd':
            if isinstance(self._usd_range, tuple):
                self._set_frames(*self._usd_range)
            elif self._usd_range == 'none':
                if self._shot_range:
                    self._set_frames(*self._shot_range)
                    hint = f"USD file has no frame range: using the {what}'s {self._fmt_range(self._shot_range)}"
                else:
                    hint = f'USD file has no frame range, and neither does the {what}'
            elif self.usd_combo.currentText():
                if self._shot_range:
                    self._set_frames(*self._shot_range)
                hint = "Reading the USD file's frame range…"
            elif self._shot_range:
                self._set_frames(*self._shot_range)
        elif source == 'custom':
            current = (self.start_frame_spin.value(), self.end_frame_spin.value())
            others = []
            if self._shot_range and tuple(self._shot_range) != current:
                others.append(f'{what} is {self._fmt_range(self._shot_range)}')
            usd = self._known_usd_range()
            if usd and tuple(usd) != current:
                others.append(f'USD is {self._fmt_range(usd)}')
            if others:
                hint = ' · '.join(['Custom'] + others)
        self.frame_source_hint.setText(hint)
        self.frame_source_hint.setVisible(bool(hint))

    def _ask_frame_mismatch(self, message, fix_label):
        """'fix', 'continue' or 'cancel'. fix_label is None when there is nothing to switch to."""
        box = QMessageBox(self.window())
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle('Frame range mismatch')
        box.setText(message)
        fix_btn = box.addButton(fix_label, QMessageBox.AcceptRole) if fix_label else None
        go_btn = box.addButton('Continue Anyway', QMessageBox.DestructiveRole)
        cancel_btn = box.addButton(QMessageBox.Cancel)
        box.setDefaultButton(fix_btn or cancel_btn)
        box.exec()
        clicked = box.clickedButton()
        if fix_btn is not None and clicked is fix_btn:
            return 'fix'
        return 'continue' if clicked is go_btn else 'cancel'

    def _check_frame_range(self):
        """Warn when the range to render doesn't match the USD's or the shot's range.
        Returns False when the user cancels. Batch slots are never checked again."""
        self._frame_range_note = ''
        if self._batch is not None:
            return True
        render = (self.start_frame_spin.value(), self.end_frame_spin.value())
        usd = self._known_usd_range()
        what = 'asset' if self._context_type() == 'asset' else 'shot'
        message = frame_range_mismatch(render, usd, self._shot_range, what=what)
        if not message:
            return True
        target, source = (usd, 'usd') if usd else (self._shot_range, 'shot')
        label = 'USD' if source == 'usd' else what.capitalize()
        fix_label = (f'Use {label} Range ({self._fmt_range(target)})'
                     if target and tuple(target) != render else None)
        self._log(f'[warning] {message}')
        choice = self._ask_frame_mismatch(message, fix_label)
        if choice == 'cancel':
            self._log('[info] Cancelled: frame range mismatch')
            self._status('Cancelled: frame range mismatch', False)
            return False
        if choice == 'continue':
            self._frame_range_note = f'[warning] {message} Continued anyway.'
        if choice == 'fix':
            self.frame_source_combo.blockSignals(True)
            self.frame_source_combo.setCurrentIndex(self.frame_source_combo.findData(source))
            self.frame_source_combo.blockSignals(False)
            self._set_frames(*target)
            self._update_frame_range()
            self._log(f'[info] Using the {label} range {self._fmt_range(target)}')
        return True

    # ---- Keep awake --------------------------------------------------------
    def _start_keep_awake(self):
        if not self.keep_awake_cb.isChecked():
            return
        from pipeline_app import KeepAwake
        if self._keep_awake is None or not self._keep_awake.active:
            self._keep_awake = KeepAwake(screen_on=self.keep_screen_on_cb.isChecked())
            error = self._keep_awake.start()
            if error:
                self._log(f'[warning] Could not keep the computer awake: {error}')
                self._keep_awake = None
                return
            self._log('[info] Keeping this computer awake while rendering'
                      + (' (screen on)' if self._keep_awake.screen_on else ''))

    def _stop_keep_awake(self):
        if self._keep_awake is not None:
            self._keep_awake.stop()
            self._keep_awake = None

    # ---- Render batches ----------------------------------------------------
    def _batch_label(self):
        if self._batch is None:
            return ''
        return f'{self._batch["id"]} · machine {self._batch_machine} of {self._batch["machine_count"]}'

    def _collect_render_settings(self):
        """The current Render tab settings as a batch dict. Raises ValueError with a message."""
        ctx = self._context()
        if not ctx:
            raise ValueError(f'Select {self._context_article()} first')
        ctx_type, name, path = ctx
        try:
            rel_path = Path(path).relative_to(self.project_root).as_posix()
        except ValueError:
            raise ValueError(f'{path} is not inside the project')
        mode = self._render_mode()
        version = self.version_combo.currentData()
        if version is None:
            raise ValueError('Select a render version first')
        render_name, name_error = self._render_name()
        if name_error:
            raise ValueError(name_error)
        start, end = self.start_frame_spin.value(), self.end_frame_spin.value()
        interval = max(self.interval_spin.value(), 1)
        if start > end:
            raise ValueError('Start frame must be <= end frame')
        frames = list(range(start, end + 1, interval))
        settings = {
            'context': {'type': ctx_type, 'name': name, 'rel_path': rel_path,
                        'category': self.asset_cat_combo.currentText() if ctx_type == 'asset' else None},
            'mode': mode,
            'render_name': render_name,
            'version': int(version),
            'houdini_version': self.houdini_version_combo.currentText(),
            'engine': self.render_engine_combo.currentData(),
            'render_order': self.render_order_combo.currentData(),
            'resolution': {'mode': self.res_mode_combo.currentData(), 'width': self.res_w_spin.value(),
                           'height': self.res_h_spin.value(), 'percent': self.res_pct_spin.value()},
            'skip_sync_confirm': self.skip_sync_confirm_cb.isChecked(),
            'mplay': self.mplay_cb.isChecked(),
            'mplay_restart': self.mplay_restart_spin.value(),
            'keep_awake': self.keep_awake_cb.isChecked(),
            'keep_screen_on': self.keep_screen_on_cb.isChecked(),
            'save_log': self.save_log_cb.isChecked(),
            'usd_file': None, 'hip_file': None, 'jobs': {}, 'rop_jobs': {},
        }
        if mode == 'hrender':
            if not self.hip_combo.currentText():
                raise ValueError(f'Select {self._context_article()} and HIP file first')
            jobs = self._get_selected_rop_jobs()
            if not jobs:
                raise ValueError('Select at least one ROP / pass')
            settings['hip_file'] = self.hip_combo.currentText()
            settings['rop_jobs'] = {f'{rop}|{rp}': {'rop': rop, 'pass': rp, 'type': rt, 'frames': frames}
                                    for rop, rp, rt in jobs}
        else:
            if not self.usd_combo.currentText():
                raise ValueError(f'Select {self._context_article()} and USD file first')
            passes = self._get_selected_passes()
            if not passes:
                raise ValueError('Select at least one render pass')
            settings['usd_file'] = self.usd_combo.currentText()
            settings['jobs'] = {p: frames for p in passes}
        return settings

    def _ask_machine_count(self, settings, default=2, maximum=64, title='Create Render Batch'):
        """Machine count for a new batch, or None if cancelled. Shows the split as you change it."""
        dlg = QDialog(self.window())
        dlg.setWindowTitle(title)
        form = QVBoxLayout(dlg)
        row = QHBoxLayout()
        row.addWidget(QLabel('Machines:'))
        spin = QSpinBox()
        spin.setRange(1, maximum)
        spin.setValue(max(1, min(default, maximum)))
        row.addWidget(spin)
        row.addStretch()
        form.addLayout(row)
        summary = QLabel('')
        summary.setWordWrap(True)
        summary.setObjectName('hint')
        form.addWidget(summary)

        def update(count):
            preview = dict(settings, machine_count=count)
            lines = [f'Machine {n}: {describe_share(preview, n)}' for n in range(1, min(count, 6) + 1)]
            if count > 6:
                lines.append(f'… and {count - 6} more machines')
            summary.setText('\n'.join(lines))
        spin.valueChanged.connect(update)
        update(spin.value())
        buttons = QHBoxLayout()
        buttons.addStretch()
        ok = QPushButton('Create Batch')
        ok.setDefault(True)
        ok.clicked.connect(dlg.accept)
        cancel = QPushButton('Cancel')
        cancel.clicked.connect(dlg.reject)
        buttons.addWidget(ok)
        buttons.addWidget(cancel)
        form.addLayout(buttons)
        return spin.value() if dlg.exec() == QDialog.Accepted else None

    def _ask_render_first_slot(self, batch):
        reply = QMessageBox.question(
            self.window(), 'Batch created',
            f'Batch {batch["id"]} is ready for {batch["machine_count"]} machines.\n\n'
            'Render machine 1 on this PC now? Other PCs open Render > Batches… to take the others.',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        return reply == QMessageBox.Yes

    def _confirm_take_slot(self, batch, n, status):
        reply = QMessageBox.question(
            self.window(), 'Machine already running',
            f'Machine {n} of batch {batch["id"]} is being rendered on {status.get("host", "?")} '
            f'({status.get("user", "?")}), last update {status.get("updated", "?")}.\n\n'
            'Render it here as well?',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return reply == QMessageBox.Yes

    def _batch_error(self, message):
        self._log(f'[error] {message}')
        self._status(message, False)
        QMessageBox.warning(self.window(), 'Render batch', message)

    def _create_batch(self, settings=None, retry_of=None, default_count=2):
        """Create a batch from settings (default: the current Render tab). Returns it or None."""
        if settings is None:
            try:
                settings = self._collect_render_settings()
            except ValueError as e:
                self._batch_error(str(e))
                return None
        frame_count = len({f for fr in (settings.get('jobs') or {}).values() for f in fr}
                          | {f for j in (settings.get('rop_jobs') or {}).values() for f in j['frames']})
        count = self._ask_machine_count(settings, default=default_count,
                                        maximum=max(1, min(64, frame_count)),
                                        title='Re-render Failed Frames' if retry_of else 'Create Render Batch')
        if not count:
            return None
        try:
            batch = create_render_batch(self.project_root, settings, count, retry_of=retry_of)
        except (ValueError, OSError) as e:
            self._batch_error(f'Could not create the batch: {e}')
            return None
        self._log(f'[info] Created render batch {batch["id"]} for {count} machines')
        self._status(f'Batch {batch["id"]} created', True)
        return batch

    def _create_batch_clicked(self):
        if not self._check_frame_range():
            return
        batch = self._create_batch()
        if batch and self._ask_render_first_slot(batch):
            self._render_batch_slot(batch, 1)

    def _create_retry_batch(self, batch):
        settings = retry_batch_settings(batch)
        if settings is None:
            QMessageBox.information(self.window(), 'Render batch', 'No frames failed in this batch.')
            return None
        failed = len({f for fr in batch_failed_frames(batch)[0].values() for f in fr})
        return self._create_batch(settings, retry_of=batch['id'],
                                  default_count=min(int(batch['machine_count']), failed))

    def _open_batches(self):
        dlg = BatchesDialog(self, self.window())
        dlg.exec()
        if dlg.choice:
            self._render_batch_slot(*dlg.choice)

    # Widgets a batch controls: filled from the batch and locked while it renders.
    def _batch_locked_widgets(self):
        return [self.ctx_tabs, self.render_mode_combo, self.usd_combo, self.hip_combo,
                self.render_name_combo, self.version_combo, self.houdini_version_combo,
                self.render_engine_combo, self.render_order_combo, self.mplay_cb,
                self.frame_source_combo, self.start_frame_spin, self.end_frame_spin, self.interval_spin,
                self.select_all_btn, self.deselect_all_btn, self.scan_refs_btn, self.passes_container,
                self.save_log_cb, self.skip_sync_confirm_cb, self.mplay_restart_spin, self.res_mode_combo,
                self.res_w_spin, self.res_h_spin, self.res_pct_spin, *self.res_pct_buttons,
                self.keep_awake_cb, self.keep_screen_on_cb, self.create_batch_btn, self.batches_btn,
                self.refresh_btn]

    def _snapshot_settings(self):
        return {
            'tab': self.ctx_tabs.currentIndex(), 'shot': self.shot_combo.currentText(),
            'asset_cat': self.asset_cat_combo.currentText(), 'asset': self.asset_combo.currentText(),
            'mode': self.render_mode_combo.currentIndex(), 'usd': self.usd_combo.currentText(),
            'hip': self.hip_combo.currentText(), 'name': self.render_name_combo.currentText(),
            'version': self.version_combo.currentIndex(),
            'houdini': self.houdini_version_combo.currentIndex(),
            'engine': self.render_engine_combo.currentIndex(), 'order': self.render_order_combo.currentIndex(),
            'mplay': self.mplay_cb.isChecked(), 'mplay_restart': self.mplay_restart_spin.value(),
            'frame_source': self.frame_source_combo.currentData(),
            'start': self.start_frame_spin.value(), 'end': self.end_frame_spin.value(),
            'interval': self.interval_spin.value(),
            'save_log': self.save_log_cb.isChecked(), 'skip_sync': self.skip_sync_confirm_cb.isChecked(),
            'res_mode': self.res_mode_combo.currentIndex(), 'res_w': self.res_w_spin.value(),
            'res_h': self.res_h_spin.value(), 'res_pct': self.res_pct_spin.value(),
            'keep_awake': self.keep_awake_cb.isChecked(), 'keep_screen_on': self.keep_screen_on_cb.isChecked(),
        }

    def _restore_settings(self, snap):
        self.ctx_tabs.setCurrentIndex(snap['tab'])
        self.asset_cat_combo.setCurrentText(snap['asset_cat'])
        self.asset_combo.setCurrentText(snap['asset'])
        self.shot_combo.setCurrentText(snap['shot'])
        self.render_mode_combo.setCurrentIndex(snap['mode'])
        self.usd_combo.setCurrentText(snap['usd'])
        self.hip_combo.setCurrentText(snap['hip'])
        self.render_name_combo.setCurrentText(snap['name'])
        self.version_combo.setCurrentIndex(min(snap['version'], self.version_combo.count() - 1))
        for combo, key in ((self.houdini_version_combo, 'houdini'), (self.render_engine_combo, 'engine'),
                           (self.render_order_combo, 'order'), (self.res_mode_combo, 'res_mode')):
            combo.setCurrentIndex(snap[key])
        self.frame_source_combo.setCurrentIndex(max(self.frame_source_combo.findData(snap['frame_source']), 0))
        for cb, key in ((self.mplay_cb, 'mplay'), (self.save_log_cb, 'save_log'),
                        (self.skip_sync_confirm_cb, 'skip_sync'), (self.keep_awake_cb, 'keep_awake'),
                        (self.keep_screen_on_cb, 'keep_screen_on')):
            cb.setChecked(snap[key])
        for spin, key in ((self.mplay_restart_spin, 'mplay_restart'), (self.res_w_spin, 'res_w'),
                          (self.res_h_spin, 'res_h'), (self.res_pct_spin, 'res_pct'),
                          (self.interval_spin, 'interval')):
            spin.setValue(snap[key])
        self._set_frames(snap['start'], snap['end'])

    def _fill_batch_passes(self):
        batch = self._batch
        if batch.get('mode') == 'hrender':
            for key, job in (batch.get('rop_jobs') or {}).items():
                if not self._batch_share.get(key):
                    continue
                label = f'{job["rop"]} › {job["pass"]}' if job.get('pass') else f'{job["rop"]} ({job.get("type", "")})'
                cb = QCheckBox(label)
                cb.setChecked(True)
                cb.setProperty('rop', job['rop'])
                cb.setProperty('render_pass', job.get('pass') or '')
                cb.setProperty('rop_type', job.get('type') or '')
                self.passes_layout.addWidget(cb)
        else:
            for p in batch.get('jobs') or {}:
                if self._batch_share.get(p):
                    cb = QCheckBox(p)
                    cb.setChecked(True)
                    self.passes_layout.addWidget(cb)
        self.no_passes_label.setVisible(self.passes_layout.count() == 0)

    def _apply_batch(self, batch):
        """Fill the Render tab from the batch (signals still run, but nothing is saved or scanned)."""
        ctx = batch['context']
        if ctx['type'] == 'asset':
            self.ctx_tabs.setCurrentIndex(1)
            if ctx.get('category'):
                self.asset_cat_combo.setCurrentText(ctx['category'])
            self.asset_combo.setCurrentText(ctx['name'])
        else:
            self.ctx_tabs.setCurrentIndex(0)
            self.shot_combo.setCurrentText(ctx['name'])
        self.render_mode_combo.setCurrentIndex(self.render_mode_combo.findData(batch['mode']))
        if batch['mode'] == 'hrender':
            self.hip_combo.setCurrentText(batch.get('hip_file') or '')
        else:
            self.usd_combo.setCurrentText(batch.get('usd_file') or '')
        self.render_name_combo.setCurrentText(batch.get('render_name') or '')
        version = int(batch['version'])
        idx = self.version_combo.findData(version)
        if idx < 0:
            self.version_combo.addItem(f'v{version:03d}', version)
            idx = self.version_combo.count() - 1
        self.version_combo.setCurrentIndex(idx)
        idx = self.houdini_version_combo.findText(str(batch.get('houdini_version') or ''))
        if idx >= 0:
            self.houdini_version_combo.setCurrentIndex(idx)
        for combo, value in ((self.render_engine_combo, batch.get('engine')),
                             (self.render_order_combo, batch.get('render_order'))):
            idx = combo.findData(value)
            if idx >= 0:
                combo.setCurrentIndex(idx)
        res = batch.get('resolution') or {}
        self.res_mode_combo.setCurrentIndex(max(self.res_mode_combo.findData(res.get('mode', 'usd')), 0))
        self.res_w_spin.setValue(int(res.get('width', 1920)))
        self.res_h_spin.setValue(int(res.get('height', 1080)))
        self.res_pct_spin.setValue(int(res.get('percent', 50)))
        self.mplay_cb.setChecked(bool(batch.get('mplay')))
        self.mplay_restart_spin.setValue(int(batch.get('mplay_restart', 25)))
        self.skip_sync_confirm_cb.setChecked(bool(batch.get('skip_sync_confirm')))
        self.keep_awake_cb.setChecked(bool(batch.get('keep_awake', True)))
        self.keep_screen_on_cb.setChecked(bool(batch.get('keep_screen_on', True)))
        self.save_log_cb.setChecked(bool(batch.get('save_log', True)))
        mine = sorted({f for fr in self._batch_share.values() for f in fr})
        if mine:
            self._set_frames(mine[0], mine[-1])
        self._refresh_passes()

    def _enter_batch(self, batch, n, share=None, already_done=0):
        """Switch the Render tab to rendering machine n of batch (only the frames in share, by
        default the whole share). Raises ValueError."""
        full = machine_share(batch, n)
        share = full if share is None else share
        if not any(share.values()):
            raise ValueError(f'Machine {n} has no frames in this batch')
        ctx_path = batch_context_path(self.project_root, batch)
        if not ctx_path.is_dir():
            raise ValueError(f'{batch["context"]["name"]} is not in this project on this PC ({ctx_path})')
        if batch['mode'] == 'hrender':
            needed = ctx_path / 'houdini' / 'hip' / (batch.get('hip_file') or '')
        else:
            needed = ctx_path / 'houdini' / 'USD' / (batch.get('usd_file') or '')
        if not needed.is_file():
            raise ValueError(f'{needed.name} is not on this PC yet ({needed}). Let OneDrive sync it first.')
        self._batch_snapshot = self._snapshot_settings()
        self._batch = batch
        self._batch_machine = int(n)
        self._batch_share = share
        self._batch_full_share = full
        self._batch_frames_done = int(already_done)
        try:
            self._apply_batch(batch)
            if self.usd_combo.currentText() != (batch.get('usd_file') or '') and batch['mode'] == 'husk':
                raise ValueError(f'{batch.get("usd_file")} is not listed for {batch["context"]["name"]}')
        except Exception:
            self._leave_batch()
            raise
        for w in self._batch_locked_widgets():
            w.setEnabled(False)
        frames = sorted({f for fr in share.values() for f in fr})
        self.batch_banner_label.setText(
            f'<b>Batch</b> {batch["id"]} · <b>Machine {n} of {batch["machine_count"]}</b> · '
            f'frames {compact_frames(frames)} ({len(frames)})'
            + (f' · resuming, {already_done} already rendered' if already_done else ''))
        self.batch_banner.setVisible(True)
        self.leave_batch_btn.setEnabled(False)
        self.render_btn.setText(f'Render Machine {n} of {batch["machine_count"]}')

    def _leave_batch(self):
        snap = self._batch_snapshot
        self._batch = None
        self._batch_machine = None
        self._batch_share = {}
        self._batch_full_share = {}
        self._batch_resume_note = ''
        self._batch_snapshot = None
        self.batch_banner.setVisible(False)
        self.render_btn.setText('Render Selected Passes')
        for w in self._batch_locked_widgets():
            w.setEnabled(True)
        if snap:
            self._restore_settings(snap)
        self._on_mode_changed()
        self.keep_screen_on_cb.setEnabled(self.keep_awake_cb.isChecked())
        self._update_advanced_note()

    def _leave_batch_clicked(self):
        if self._render_launched:
            return
        if self._batch is not None:
            self._write_batch_status('cancelled')
        self._leave_batch()

    def _write_batch_status(self, state, failures=None, new_run=False):
        batch, n = self._batch, self._batch_machine
        if batch is None:
            return
        fields = {'state': state, 'frames_done': self._batch_frames_done,
                  'frames_total': sum(len(fr) for fr in (self._batch_full_share or self._batch_share).values())}
        if failures is not None:
            fields['failed'] = failures
        try:
            write_machine_status(batch, n, new_run=new_run, **fields)
            self._batch_last_status = time.monotonic()
        except OSError as e:
            self._log(f'[warning] Could not update the batch status: {e}')

    def _on_batch_frame_finished(self):
        if self._batch is None:
            return
        self._batch_frames_done += 1
        if time.monotonic() - self._batch_last_status >= BATCH_STATUS_INTERVAL:
            self._write_batch_status('running')

    def _batch_failures(self, failures):
        """RenderThread failures as batch status entries ({key, frame|frames, reason})."""
        out = []
        job_meta = (getattr(self, '_render_meta', None) or {}).get('job_meta') or []
        for f in failures:
            if f.get('frame') is not None:
                out.append({'key': f['pass'], 'frame': f['frame'], 'reason': f.get('reason', '')})
            elif f.get('index') is not None and f['index'] < len(job_meta):
                meta = job_meta[f['index']]
                out.append({'key': meta['key'], 'frames': meta['job_frames'], 'reason': f.get('reason', '')})
        return out

    def _render_batch_slot(self, batch, n):
        """Take machine n of batch on this PC and start rendering it."""
        if self._render_launched:
            self._batch_error('A render is already running on this PC')
            return
        try:
            batch = load_render_batch(batch['_dir'])  # latest copy from disk
        except ValueError as e:
            self._batch_error(str(e))
            return
        status = read_machine_status(batch, n) or {}
        state = slot_state(status)
        if state == 'running' and status.get('host') != machine_host():
            if not self._confirm_take_slot(batch, n, status):
                return
        share, skipped, rerender = None, 0, None
        if status and state != 'done':  # taken before: carry on from the render folder
            try:
                share, skipped, rerender = resume_share(self.project_root, batch, n)
            except (OSError, ValueError) as e:
                self._log(f'[warning] Could not check the render folder for finished frames: {e}')
        try:
            self._enter_batch(batch, n, share=share, already_done=skipped)
        except ValueError as e:
            self._batch_error(str(e))
            return
        self._batch_resume_note = ''
        if skipped or rerender:
            self._batch_resume_note = (
                f'[info] Resuming: {skipped} frame{"s" if skipped != 1 else ""} already in the '
                'render folder, skipped')
            if rerender:
                self._batch_resume_note += (f'; rendering {batch_pass_name(batch, rerender[0])} '
                                            f'frame {rerender[1]} again in case it was cut off')
        self._write_batch_status('running', new_run=True)
        self._start_render()
        if not self._render_launched and self._batch is not None:
            # Validation failed or the sync was cancelled: give the slot back.
            self._write_batch_status('cancelled')
            self._leave_batch()

    def _finish_batch_slot(self, failures, cancelled):
        batch, n = self._batch, self._batch_machine
        entries = self._batch_failures(failures)
        self._write_batch_status('cancelled' if cancelled else 'done', failures=entries)
        try:
            slots = batch_slots(batch)
        except Exception:
            slots = []
        self._leave_batch()
        if cancelled:
            self._status(f'Machine {n} cancelled · it can be taken again from Batches…', False)
            return
        done = sum(1 for s in slots if s['state'] == 'done')
        if slots and done == len(slots):
            failed = len({(d['key'], d['frame']) for d in batch_failed_frames(batch)[1]})
            msg = (f'Batch finished: {failed} failed frame{"s" if failed != 1 else ""} '
                   '(Batches… > Re-render Failed Frames)' if failed else 'Batch finished')
            self._log(f'[info] {msg}')
            self._status(msg, not failed)
        else:
            self._status(f'Machine {n} done · batch {done}/{len(slots)} machines done', True)

    def _refresh_all(self):
        self._refresh_contexts()

    def _refresh_contexts(self):
        current = self.shot_combo.currentText()
        self.shot_combo.blockSignals(True)
        self.shot_combo.clear()
        seq_dir = self.project_root / 'sequence'
        if seq_dir.exists():
            self.shot_combo.addItems(_subdirs(seq_dir))
        self.shot_combo.setCurrentIndex(self.shot_combo.findText(current) if current else -1)
        self.shot_combo.blockSignals(False)
        self._fill_assets(self.asset_combo.currentText())
        self._on_context_changed()

    def _fill_assets(self, keep=''):
        self.asset_combo.blockSignals(True)
        self.asset_combo.clear()
        asset_dir = self.project_root / 'asset' / self.asset_cat_combo.currentText()
        if asset_dir.exists():
            self.asset_combo.addItems(_subdirs(asset_dir))
        self.asset_combo.setCurrentIndex(self.asset_combo.findText(keep) if keep else -1)
        self.asset_combo.blockSignals(False)

    def _on_asset_category_changed(self, _category):
        self._fill_assets()
        self._on_context_changed()

    def _on_context_tab_changed(self, _index):
        from settings import set_render_setting
        set_render_setting('render_context_type', self._context_type())
        self._on_context_changed()

    def _context_type(self):
        return 'asset' if self.ctx_tabs.currentIndex() == 1 else 'shot'

    def _context_article(self):
        return 'an asset' if self._context_type() == 'asset' else 'a shot'

    def _context(self):
        """(type, name, path) of the active sub-tab's selection, or None."""
        if self._context_type() == 'asset':
            name = self.asset_combo.currentText()
            if not name:
                return None
            return 'asset', name, self.project_root / 'asset' / self.asset_cat_combo.currentText() / name
        name = self.shot_combo.currentText()
        if not name:
            return None
        return 'shot', name, self.project_root / 'sequence' / name

    def _on_context_changed(self, _text=''):
        ctx = self._context()
        shot_path = ctx[2] if ctx else None
        self.usd_combo.blockSignals(True)
        self.usd_combo.clear()
        self._shot_range = None
        self.frame_source_combo.setItemText(0, 'From asset' if self._context_type() == 'asset' else 'From shot')
        if ctx:
            meta = read_shot_meta(shot_path)
            fr = str(meta.get('frame_range', '') or '')
            m = re.match(r'^\s*(-?\d+)\s*-\s*(-?\d+)\s*$', fr)
            if m:
                self._shot_range = (int(m.group(1)), int(m.group(2)))
            usd_files = discover_usd_files(shot_path)
            self.usd_combo.addItems([f.name for f in usd_files])
        self.usd_combo.setCurrentIndex(-1)
        self.usd_combo.blockSignals(False)
        self.hip_combo.blockSignals(True)
        self.hip_combo.clear()
        if ctx:
            self.hip_combo.addItems([f.name for f in discover_hip_files(shot_path)])
        self.hip_combo.setCurrentIndex(-1)
        self.hip_combo.blockSignals(False)
        self._fill_render_names()
        self._refresh_versions()
        self._on_usd_changed('')
        self._update_frame_range()

    NO_RENDER_NAME = '(none)'
    LOG_MAX_LINES = 20000

    def _fill_render_names(self):
        """Existing render names of the selected shot/asset, keeping the typed one."""
        keep = self.render_name_combo.currentText()
        self.render_name_combo.blockSignals(True)
        self.render_name_combo.clear()
        self.render_name_combo.addItem(self.NO_RENDER_NAME)
        ctx = self._context()
        if ctx:
            self.render_name_combo.addItems(
                existing_render_names(ctx[2] / 'houdini' / 'render', ctx[1]))
        self.render_name_combo.setCurrentText('' if keep == self.NO_RENDER_NAME else keep)
        self.render_name_combo.blockSignals(False)

    def _render_name(self):
        """(name, error) from the Name field. '(none)' and empty both mean no name."""
        text = self.render_name_combo.currentText().strip()
        if text == self.NO_RENDER_NAME:
            return '', None
        return clean_render_name(text)

    def _on_render_name_changed(self, _text=''):
        name, error = self._render_name()
        typed = self.render_name_combo.currentText().strip()
        if error:
            self.render_name_hint.setText(error)
        elif name and name != typed:
            self.render_name_hint.setText(f'Saved as: {name}')
        else:
            self.render_name_hint.setText('')
        self.render_name_hint.setVisible(bool(self.render_name_hint.text()))
        self._refresh_versions()

    def _refresh_versions(self):
        self.version_combo.clear()
        ctx = self._context()
        if not ctx:
            return
        _ctx_type, shot_name, shot_path = ctx
        name, error = self._render_name()
        if error:
            return
        versions = render_versions(shot_path / 'houdini' / 'render', shot_name, name)
        next_version = (versions[-1] + 1) if versions else 1
        for v in versions:
            self.version_combo.addItem(f'v{v:03d}', v)
        self.version_combo.addItem(f'v{next_version:03d} (new)', next_version)
        self.version_combo.setCurrentIndex(-1)

    def _on_usd_changed(self, usd_name):
        self._reset_custom_frame_source()
        self._refresh_passes()

    def _render_mode(self):
        return self.render_mode_combo.currentData() or 'husk'

    def _on_mode_changed(self, _index=0):
        hrender = self._render_mode() == 'hrender'
        self.usd_row_widget.setVisible(not hrender)
        self.hip_row_widget.setVisible(hrender)
        self.engine_row_widget.setVisible(not hrender)
        self.mplay_cb.setEnabled(not hrender)
        self.render_order_combo.setEnabled(not hrender)
        self.res_mode_combo.setEnabled(not hrender)
        for w in (self.res_w_spin, self.res_h_spin, self.res_pct_spin, *self.res_pct_buttons):
            w.setEnabled(not hrender)
        self.res_hint.setVisible(hrender)
        item = self.frame_source_combo.model().item(1)
        if item is not None:
            item.setEnabled(not hrender)
        if _index is not None and hasattr(self, '_keep_awake'):
            self._save('render_mode', self._render_mode())
        self._update_advanced_note()
        self._no_passes_text = (
            'No passes found. Select a HIP file to discover ROPs and passes.' if hrender
            else 'No passes found. Select a USD file to discover passes.')
        self._refresh_passes()
        self._update_frame_range()

    def _resolve_husk(self):
        husk_path = self._resolve_husk_from_houdini(self.houdini_version_combo.currentText())
        if not husk_path:
            from settings import find_husk
            husk_path = find_husk()
        return husk_path

    def _refresh_rops(self):
        hip_name = self.hip_combo.currentText()
        ctx = self._context()
        if not ctx or not hip_name:
            return
        hip_file = ctx[2] / 'houdini' / 'hip' / hip_name
        hython = find_hython(self._resolve_husk())
        if not hython:
            self._log('[info] hython not found next to husk — configure husk in Settings')
            return
        self._log(f'[info] Discovering ROPs and passes in {hip_name} (loads the scene in hython)...')
        self.no_passes_label.setText('Discovering ROPs and passes… (loading .hip)')
        worker = _RopDiscoveryWorker(hython, hip_file, self._discover_gen, self)
        worker.ready.connect(self._on_rops_ready)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_rops_ready(self, generation, rops, raw_output):
        if generation != self._discover_gen:
            return
        if not rops:
            if raw_output:
                self._log(f'[hython output]\n{raw_output.strip()}')
            self._log('[info] No ROPs found')
            self.no_passes_label.setText(self._no_passes_text)
            self.no_passes_label.setVisible(True)
            return
        self.no_passes_label.setVisible(False)
        for r in rops:
            if r['parms']:
                self._log(f'[info] {r["rop"]} pass-related parms: {", ".join(r["parms"])}')
            checked = is_renderer_rop(r['type'])
            for render_pass in (r['passes'] or ['']):
                label = f'{r["rop"]} › {render_pass}' if render_pass else f'{r["rop"]} ({r["type"]})'
                cb = QCheckBox(label)
                cb.setChecked(checked)
                cb.setProperty('rop', r['rop'])
                cb.setProperty('render_pass', render_pass)
                cb.setProperty('rop_type', r['type'])
                self.passes_layout.addWidget(cb)
        count = sum(max(len(r['passes']), 1) for r in rops)
        self._log(f'[info] Found {len(rops)} ROPs, {count} renderable entries')

    def _get_selected_rop_jobs(self):
        jobs = []
        for i in range(self.passes_layout.count()):
            item = self.passes_layout.itemAt(i)
            w = item.widget() if item else None
            if isinstance(w, QCheckBox) and w.isChecked() and w.property('rop'):
                jobs.append((w.property('rop'), w.property('render_pass') or '', w.property('rop_type') or ''))
        return jobs

    def _clear_passes(self):
        while self.passes_layout.count():
            item = self.passes_layout.takeAt(0)
            w = item.widget()
            if w:
                w.setParent(None)
                w.deleteLater()
        self.no_passes_label.setText(self._no_passes_text)
        self.no_passes_label.setVisible(True)
        self._pass_scan = None
        self.scan_refs_btn.setVisible(False)

    def _resolve_husk_from_houdini(self, version_key=None):
        """Derive husk.exe path from the Houdini exe path in apps config."""
        houdini_cfg = self.apps_config.get('Houdini', {})
        versions = houdini_cfg.get('versions', {})
        if not versions:
            return None
        ver_key = version_key
        if not ver_key:
            ver_key = houdini_cfg.get('default_version', next(iter(versions.keys())))
        ver_data = versions.get(ver_key, {})
        houdini_exe = ver_data.get('exe', '') if isinstance(ver_data, dict) else ''
        if houdini_exe:
            husk = str(Path(houdini_exe).parent / 'husk.exe')
            if Path(husk).exists():
                return husk
        return None

    def _refresh_passes(self):
        self._discover_gen += 1
        self._clear_passes()
        self._usd_range = None
        if self._batch is not None:
            self._fill_batch_passes()
            return
        if self._render_mode() == 'hrender':
            self._refresh_rops()
            return
        usd_name = self.usd_combo.currentText()
        ctx = self._context()
        if not ctx or not usd_name:
            return
        usd_file = ctx[2] / 'houdini' / 'USD' / usd_name

        houdini_version = self.houdini_version_combo.currentText()
        husk_path = self._resolve_husk_from_houdini(houdini_version)
        if not husk_path:
            from settings import find_husk
            husk_path = find_husk()
        if not husk_path:
            self._log('[info] husk not found — configure in Settings')
            return

        self._pass_scan = {'usd_file': usd_file, 'husk_path': husk_path, 'refs': [], 'full_done': False}
        self._log(f'[info] Discovering passes in {usd_file.name} (main file only)')
        self.no_passes_label.setText('Discovering passes…')
        self._start_pass_worker('main')

    def _start_pass_worker(self, mode):
        scan = self._pass_scan
        worker = _PassDiscoveryWorker(scan['husk_path'], scan['usd_file'], self._discover_gen, self, mode=mode)
        worker.ready.connect(self._on_main_passes_ready if mode == 'main' else self._on_passes_ready)
        worker.failed.connect(self._on_passes_failed)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _listed_passes(self):
        return [w.text() for w in self.passes_container.findChildren(QCheckBox)
                if not w.property('rop')]

    def _add_pass_checkboxes(self, passes):
        """Add passes not already listed. Returns the ones added."""
        listed = set(self._listed_passes())
        added = [p for p in dict.fromkeys(passes) if p not in listed]
        for p in added:
            cb = QCheckBox(p)
            cb.setChecked(True)
            self.passes_layout.addWidget(cb)
        if self._listed_passes() or added:
            self.no_passes_label.setVisible(False)
        return added

    def _ask_scan_references(self, usd_file, refs, found):
        """Ask whether to look for passes in the referenced USD files too. True = scan them."""
        shown = '\n'.join(f'  {r}' for r in refs[:10])
        if len(refs) > 10:
            shown += f'\n  … and {len(refs) - 10} more'
        passes_line = (f'Found {found} pass{"es" if found != 1 else ""} in {usd_file.name}.' if found
                       else f'No passes found in {usd_file.name} itself.')
        box = QMessageBox(self.window())
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle('Scan referenced USD files?')
        box.setText(f'{passes_line}\n\nIt references {len(refs)} other USD '
                    f'file{"s" if len(refs) != 1 else ""}:\n{shown}\n\n'
                    'Look for passes in those as well?')
        box.setInformativeText('On OneDrive this downloads every referenced file first, '
                               'which can be very large. You can do it later with '
                               'Scan Referenced Files.')
        scan_btn = box.addButton('Scan Referenced Files', QMessageBox.YesRole)
        box.addButton('Use Main File Passes', QMessageBox.NoRole)
        box.exec()
        return box.clickedButton() is scan_btn

    def _ask_full_scan_fallback(self, usd_file, error):
        reply = QMessageBox.question(
            self.window(), 'Scan with husk?',
            f'{error}\n\nScan {usd_file.name} with husk instead? husk opens every file it '
            'references, so on OneDrive those are downloaded first.',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return reply == QMessageBox.Yes

    def _on_main_passes_ready(self, generation, result, _raw=''):
        if generation != self._discover_gen or not self._pass_scan:
            return
        scan = self._pass_scan
        usd_file = scan['usd_file']
        if result.get('start') is not None and result.get('end') is not None:
            self._usd_range = (result['start'], result['end'])
            self._log(f'[info] {usd_file.name} frame range: {result["start"]}-{result["end"]}')
        else:
            self._usd_range = 'none'
        self._update_frame_range()
        if result.get('error'):
            self._log(f'[warning] {result["error"]}')
            if self._ask_full_scan_fallback(usd_file, result['error']) and generation == self._discover_gen:
                self._scan_referenced_passes()
            else:
                self.no_passes_label.setVisible(True)
            return
        passes, refs = result.get('passes', []), result.get('layer_refs', [])
        scan['refs'] = refs
        self._add_pass_checkboxes(passes)
        self._log(f'[info] Found {len(passes)} passes in {usd_file.name} ({result.get("method")})'
                  + (f': {", ".join(passes)}' if passes else ''))
        if not refs:
            if not passes:
                self.no_passes_label.setText(f'No passes found in {usd_file.name}.')
                self.no_passes_label.setVisible(True)
            return
        self._log(f'[info] {usd_file.name} references {len(refs)} other USD files (not scanned)')
        self.scan_refs_btn.setVisible(True)
        if not passes:
            self.no_passes_label.setText(
                f'No passes in {usd_file.name} itself. Use Scan Referenced Files to look in the '
                'files it references.')
            self.no_passes_label.setVisible(True)
        ask = self._ask_scan_references(usd_file, refs, len(passes))
        if generation != self._discover_gen:
            return
        if ask:
            self._scan_referenced_passes()
        else:
            self._log(f'[info] Using {len(passes)} passes from the main file')

    def _scan_referenced_passes(self):
        scan = self._pass_scan
        if not scan or scan['full_done'] or self._render_mode() != 'husk':
            return
        scan['full_done'] = True
        self.scan_refs_btn.setVisible(False)
        self._log(f'[info] Discovering passes: {scan["husk_path"]} --list-passes '
                  f'{scan["usd_file"].name} (includes referenced files)')
        self.no_passes_label.setText('Discovering passes in referenced files…')
        self._start_pass_worker('full')

    def _on_passes_ready(self, generation, passes, raw_output):
        if generation != self._discover_gen:
            return
        if raw_output:
            self._log(f'[husk output]\n{raw_output.strip()}')
        added = self._add_pass_checkboxes(passes)
        self._log(f'[info] husk found {len(passes)} passes'
                  + (f', {len(added)} new: {", ".join(added)}' if added else ''))
        if not self._listed_passes():
            self.no_passes_label.setText(self._no_passes_text)
            self.no_passes_label.setVisible(True)

    def _on_passes_failed(self, generation, message):
        if generation != self._discover_gen:
            return
        self._log(f'[error] Pass discovery failed: {message}')
        self.no_passes_label.setVisible(True)

    def _get_selected_passes(self):
        passes = []
        for i in range(self.passes_layout.count()):
            item = self.passes_layout.itemAt(i)
            if item and item.widget() and isinstance(item.widget(), QCheckBox):
                if item.widget().isChecked():
                    passes.append(item.widget().text())
        return passes

    def _select_all_passes(self):
        for i in range(self.passes_layout.count()):
            item = self.passes_layout.itemAt(i)
            if item and item.widget() and isinstance(item.widget(), QCheckBox):
                item.widget().setChecked(True)

    def _deselect_all_passes(self):
        for i in range(self.passes_layout.count()):
            item = self.passes_layout.itemAt(i)
            if item and item.widget() and isinstance(item.widget(), QCheckBox):
                item.widget().setChecked(False)

    def _save(self, key, value):
        if getattr(self, '_batch', None) is not None:
            return  # batch settings never overwrite this person's own settings
        from settings import set_render_setting
        set_render_setting(key, value)

    def _on_render_engine_changed(self, _index):
        self._save('render_engine', self.render_engine_combo.currentData())

    def _on_render_order_changed(self, _index):
        self._save('render_order', self.render_order_combo.currentData())

    def _on_save_log_toggled(self, checked):
        self._save('render_save_log', bool(checked))

    def _log(self, text):
        """Append to the Output Log and, during a render, to the log file."""
        self.log_output.append(text)
        fh = getattr(self, '_log_fh', None)
        if fh:
            try:
                stamp = time.strftime('%H:%M:%S')
                for line in str(text).splitlines() or ['']:
                    fh.write(f'[{stamp}] {line}\n')
                fh.flush()
            except OSError:
                pass

    def _open_render_log(self, version_dir):
        self._close_render_log()
        if not self.save_log_cb.isChecked():
            return
        version_dir = Path(version_dir)
        if self._batch is not None:
            # Batch renders log with the batch, one file per machine run.
            path = batch_log_path(self._batch, self._batch_machine)
        else:
            path = version_dir / f'{version_dir.name}_render_{time.strftime("%Y%m%d_%H%M%S")}.log'
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._log_fh = open(path, 'a', encoding='utf-8')
        except OSError as e:
            self._log(f'[warning] Could not open render log file {path}: {e}')
            return
        self._log(f'[info] Saving render log to {path}')

    def _close_render_log(self):
        fh = getattr(self, '_log_fh', None)
        self._log_fh = None
        if fh:
            try:
                fh.close()
            except OSError:
                pass

    def _start_render(self):
        self._render_launched = False
        try:
            self._do_render()
        except Exception as e:
            import traceback
            self._log(f'[error] {e}')
            self._log(traceback.format_exc())
            self._status(f'Render error: {e}', False)
            self.render_btn.setEnabled(True)
            self.cancel_btn.setEnabled(False)
            self._close_render_log()
            self._render_launched = False
        if not self._render_launched:
            # Validation failed, the sync was cancelled, or an error: nothing is rendering.
            self._stop_keep_awake()

    def _do_render(self):
        if self._render_mode() == 'hrender':
            self._do_hrender()
            return
        ctx = self._context()
        usd_name = self.usd_combo.currentText()
        if not ctx or not usd_name:
            self._log(f'[error] Select {self._context_article()} and USD file first')
            self._status(f'Select {self._context_article()} and USD file first', False)
            return
        ctx_type, shot_name, shot_path = ctx

        passes = self._get_selected_passes()
        if not passes:
            self._log('[error] Select at least one render pass')
            self._status('Select at least one render pass', False)
            return

        houdini_version = self.houdini_version_combo.currentText()
        husk_path = self._resolve_husk_from_houdini(houdini_version)
        if not husk_path:
            from settings import find_husk
            husk_path = find_husk()
        if not husk_path:
            self._log('[error] husk binary not found — configure in Settings')
            self._status('husk binary not found — configure in Settings', False)
            return

        usd_file = shot_path / 'houdini' / 'USD' / usd_name
        if not usd_file.exists():
            self._log(f'[error] USD file not found: {usd_file}')
            self._status(f'USD file not found: {usd_file}', False)
            return

        if not self._check_frame_range():
            return
        start = self.start_frame_spin.value()
        end = self.end_frame_spin.value()
        interval = self.interval_spin.value()
        if start > end:
            self._log('[error] Start frame must be <= end frame')
            self._status('Start frame must be <= end frame', False)
            return

        version = self.version_combo.currentData()
        if version is None:
            self._log('[error] Select a render version first')
            self._status('Select a render version first', False)
            return

        render_engine = self.render_engine_combo.currentData()
        if not render_engine:
            self._log('[error] Select a render engine first')
            self._status('Select a render engine first', False)
            return

        render_name, name_error = self._render_name()
        if name_error:
            self._log(f'[error] {name_error}')
            self._status(name_error, False)
            return

        commands = []
        res_args = self._resolution_args()
        render_base = shot_path / 'houdini' / 'render'
        version_dir = render_version_dir(render_base, shot_name, render_name, version)
        render_order = self.render_order_combo.currentData()
        if self._batch is not None:
            share = self._batch_share
            frames = sorted({f for p in passes for f in share.get(p, [])})
            if render_order == 'frame_major':
                jobs = [(p, f) for f in frames for p in passes if f in share.get(p, [])]
            else:
                jobs = [(p, f) for p in passes for f in share.get(p, [])]
        else:
            frames = list(range(start, end + 1, max(interval, 1)))
            if render_order == 'frame_major':
                jobs = [(p, frame) for frame in frames for p in passes]
            else:
                jobs = [(p, frame) for p in passes for frame in frames]
        for p, frame in jobs:
            out_file = render_output_path(render_base, shot_name, render_name, version, p, frame)
            cmd = [husk_path]
            if render_engine != 'usd':
                cmd += ['--engine', render_engine]
            cmd += res_args
            cmd += [
                '--pass', p,
                '-f', str(frame),
                '-n', '1',
                '-o', str(out_file),
                '--make-output-path',
                '-V', '2a',
            ]
            if self.mplay_cb.isChecked():
                cmd += ['--mplay-monitor', '-', '--mplay-session', f'mazehub_{shot_name}']
            cmd.append(str(usd_file))
            commands.append(cmd)

        self.log_output.clear()
        self._open_render_log(version_dir)
        self._log(f'Rendering: {usd_name}')
        self._log(f'Output: {version_dir}')
        self._log(f'Passes: {", ".join(passes)}')
        if self._batch is not None:
            self._log(f'Batch: {self._batch["id"]} · machine {self._batch_machine} of '
                      f'{self._batch["machine_count"]} · frames {compact_frames(frames)}')
            if self._batch_resume_note:
                self._log(self._batch_resume_note)
        else:
            self._log(f'Frames: {start}-{end} (interval {interval})')
            if self._frame_range_note:
                self._log(self._frame_range_note)
        self._log("Engine: from the USD's render settings" if render_engine == 'usd'
                  else f'Engine: Karma {render_engine.upper()}')
        self._log(f'Order: {self.render_order_combo.currentText()}')
        if res_args:
            self._log(f'Resolution: {self._resolution_text()}')
        self._log(f'Commands: {len(commands)}')
        self._log('')
        self._start_keep_awake()

        auto_continue = self.skip_sync_confirm_cb.isChecked()
        self._log(f'[info] Syncing USD references for {usd_name}...')
        sync_dlg = SyncProgressDialog(usd_file, self.window(), husk_path=husk_path,
                                      project_root=self.project_root, auto_continue=auto_continue)
        sync_dlg.start()
        sync_accepted = sync_dlg.exec() == QDialog.Accepted
        sync_seconds = sync_dlg.elapsed()
        self._sync_resolved = list(sync_dlg.report.get('resolved', []))
        sync_time_str = sync_dlg._format_duration(sync_seconds)
        if sync_dlg.cancel_render:
            if sync_dlg.report:
                self._log_sync_report(sync_dlg.report, sync_time_str, len(frames) > 1)
            self._log(f'[info] Render cancelled after USD sync (sync time {sync_time_str})')
            self._status('Render cancelled', False)
            self._close_render_log()
            return
        for p in passes:
            render_output_path(render_base, shot_name, render_name, version, p, 0).parent.mkdir(
                parents=True, exist_ok=True)
        if not sync_accepted:
            self._log(
                f'[warning] USD sync skipped — rendering may fail (sync time {sync_time_str})')
        else:
            self._log_sync_report(sync_dlg.report, sync_time_str, len(frames) > 1)
            problems = sync_problem_count(sync_dlg.report)
            if auto_continue and problems:
                self._log(f'[warning] Rendering without confirmation: {problems} sync '
                          f'problem{"s" if problems != 1 else ""}, see above')

        self._render_meta = {
            'render_mode': 'husk',
            'resolution': self._resolution_text() if res_args else '',
            'shot': shot_name,
            'context_type': ctx_type,
            'context_path': str(shot_path),
            'usd_file': usd_name,
            'render_name': render_name,
            'passes': passes,
            'start_frame': start,
            'end_frame': end,
            'interval': interval,
            'version': version,
            'render_engine': render_engine,
            'render_order': render_order,
            'total_frames': len(jobs),
            'batch': self._batch_label(),
            'start_time': time.strftime('%Y-%m-%d %H:%M:%S'),
            'end_time': '',
            'sync_seconds': round(sync_seconds, 1),
        }
        self._launch_render(commands, ctx_type, shot_name, shot_path, passes, sync_seconds)

    # Stall watchdog: warn (never kill) when the renderer prints nothing for this long.
    STALL_SECONDS = 300
    STALL_CHECK_MS = 30000

    def _skip_frame(self):
        t = self._render_thread
        if t and t.process_running:
            self._log(f'[info] Skipping {t.current_label} (requested)')
            t.skip_current()

    def _check_stall(self):
        t = self._render_thread
        dlg = self._render_dialog
        if not t or not t.isRunning() or t.is_paused or not t.process_running:
            return
        idle = time.monotonic() - t.last_output_time
        if idle < self.STALL_SECONDS:
            if self._stall_warned:
                self._stall_warned = False
                if dlg:
                    dlg.set_stall('')
            return
        idle_str = f'{int(idle) // 60}:{int(idle) % 60:02d}'
        if dlg:
            dlg.set_stall(f'No output for {idle_str} on {t.current_label}. '
                          'Use Skip Frame if it is stuck.')
        if self._stall_warned:
            return
        self._stall_warned = True
        self._log(f'[warning] Renderer has printed nothing for {idle_str} on {t.current_label} '
                  f'— last output: {t.last_line or "<none>"}')
        from pipeline_app import needs_sync
        pending = [p for p in getattr(self, '_sync_resolved', []) if needs_sync(p)]
        if pending:
            self._log(f'[warning] {len(pending)} dependencies are still cloud-only placeholders '
                      '(OneDrive may be downloading them, or blocking):')
            for p in pending[:10]:
                self._log(f'    {p}')
            if len(pending) > 10:
                self._log(f'    ... and {len(pending) - 10} more')

    def _do_hrender(self):
        ctx = self._context()
        hip_name = self.hip_combo.currentText()
        if not ctx or not hip_name:
            self._log(f'[error] Select {self._context_article()} and HIP file first')
            self._status(f'Select {self._context_article()} and HIP file first', False)
            return
        ctx_type, shot_name, shot_path = ctx
        jobs = self._get_selected_rop_jobs()
        if not jobs:
            self._log('[error] Select at least one ROP / pass')
            self._status('Select at least one ROP / pass', False)
            return
        hython = find_hython(self._resolve_husk())
        if not hython:
            self._log('[error] hython not found — configure husk in Settings')
            self._status('hython not found — configure husk in Settings', False)
            return
        hip_file = shot_path / 'houdini' / 'hip' / hip_name
        if not hip_file.exists():
            self._log(f'[error] HIP file not found: {hip_file}')
            self._status(f'HIP file not found: {hip_file}', False)
            return
        if not self._check_frame_range():
            return
        start = self.start_frame_spin.value()
        end = self.end_frame_spin.value()
        interval = max(self.interval_spin.value(), 1)
        if start > end:
            self._log('[error] Start frame must be <= end frame')
            self._status('Start frame must be <= end frame', False)
            return
        version = self.version_combo.currentData()
        if version is None:
            self._log('[error] Select a render version first')
            self._status('Select a render version first', False)
            return
        render_name, name_error = self._render_name()
        if name_error:
            self._log(f'[error] {name_error}')
            self._status(name_error, False)
            return

        frame_count = len(range(start, end + 1, interval))
        render_base = shot_path / 'houdini' / 'render'
        version_dir = render_version_dir(render_base, shot_name, render_name, version)
        commands, job_meta, names, out_dirs = [], [], [], []
        for rop, render_pass, _rop_type in jobs:
            name = (render_pass or rop).rstrip('/').split('/')[-1]
            if name in names:
                name = f'{rop.rstrip("/").split("/")[-1]}_{name}'
            names.append(name)
            out_file = render_output_path(render_base, shot_name, render_name, version, name, '$F4')
            out_dir = out_file.parent
            out_dir.mkdir(parents=True, exist_ok=True)
            out_dirs.append(str(out_dir))
            key = f'{rop}|{render_pass}'
            if self._batch is not None:
                runs = frame_runs(self._batch_share.get(key, []))
            else:
                runs = [(start, end, interval)]
            for run_start, run_end, run_inc in runs:
                run_frames = list(range(run_start, run_end + 1, run_inc))
                commands.append(build_rop_render_cmd(
                    hython, hip_file, rop, render_pass, run_start, run_end, run_inc, out_file))
                job_meta.append({'pass': name, 'frames': len(run_frames), 'key': key,
                                 'job_frames': run_frames})

        self.log_output.clear()
        self._open_render_log(version_dir)
        self._log(f'Rendering (hrender): {hip_name}')
        self._log(f'Jobs: {", ".join(names)}')
        if self._batch is not None:
            self._log(f'Batch: {self._batch["id"]} · machine {self._batch_machine} of '
                      f'{self._batch["machine_count"]} · {len(commands)} ROP runs')
            if self._batch_resume_note:
                self._log(self._batch_resume_note)
        else:
            self._log(f'Frames: {start}-{end} (interval {interval})')
            if self._frame_range_note:
                self._log(self._frame_range_note)
        self._log('')
        self._start_keep_awake()

        self._render_meta = {
            'render_mode': 'hrender',
            'shot': shot_name,
            'context_type': ctx_type,
            'context_path': str(shot_path),
            'usd_file': hip_name,
            'render_name': render_name,
            'passes': names,
            'start_frame': start,
            'end_frame': end,
            'interval': interval,
            'version': version,
            'render_engine': ', '.join(sorted({t for _r, _p, t in jobs if t})) or 'rop',
            'total_frames': sum(m['frames'] for m in job_meta),
            'batch': self._batch_label(),
            'job_meta': job_meta,
            'start_time': time.strftime('%Y-%m-%d %H:%M:%S'),
            'start_ts': time.time(),
            'out_dirs': out_dirs,
            'end_time': '',
            'sync_seconds': 0,
        }
        self._sync_resolved = []
        self._launch_render(commands, ctx_type, shot_name, shot_path, names, 0, job_meta=job_meta)

    def _launch_render(self, commands, ctx_type, shot_name, shot_path, passes, sync_seconds, job_meta=None):
        self._render_launched = True
        self.render_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)

        render_env = {
            'MAZE_CONTEXT_NAME': shot_name,
            'MAZE_CONTEXT_TYPE': ctx_type,
            'JOB': str(shot_path),
        }

        mplay_on = job_meta is None and any('--mplay-monitor' in c for c in commands)
        self._render_thread = RenderThread(
            commands, working_dir=str(shot_path), env=render_env, job_meta=job_meta,
            mplay_restart_every=self.mplay_restart_spin.value() if mplay_on else 0)

        self._render_dialog = RenderProgressDialog(self.window())
        self._render_dialog.set_render_thread(self._render_thread)
        self._render_dialog.cancel_btn.clicked.connect(self._cancel_render)
        self._render_dialog.skip_btn.clicked.connect(self._skip_frame)
        self._stall_warned = False
        if not hasattr(self, '_stall_timer'):
            self._stall_timer = QTimer(self)
            self._stall_timer.timeout.connect(self._check_stall)
        self._stall_timer.start(self.STALL_CHECK_MS)
        self._render_dialog.set_total(0, len(commands))
        self._render_dialog.set_shot(shot_name, 'Asset' if ctx_type == 'asset' else 'Shot')
        self._render_dialog.init_passes(passes)
        self._render_dialog.set_sync_time(sync_seconds)
        self._render_dialog.keep_awake_label.setVisible(
            self._keep_awake is not None and self._keep_awake.active)

        self._render_thread.output.connect(self._on_render_output)
        self._render_thread.frame_finished.connect(self._on_batch_frame_finished)
        self._render_thread.finished.connect(self._on_render_finished)
        self._render_thread.progress.connect(self._render_dialog.set_total)
        self._render_thread.pass_changed.connect(self._render_dialog.set_pass)
        self._render_thread.frame_started.connect(self._render_dialog.start_frame)
        self._render_thread.frame_finished.connect(self._render_dialog.stop_frame)
        self._render_thread.bucket_progress.connect(self._render_dialog.set_bucket_progress)
        self._render_thread.start()

        self._render_dialog.open()
        self._render_dialog.start_render()

    def _rel(self, path):
        try:
            return str(Path(path).relative_to(self.project_root))
        except ValueError:
            return str(path)

    def _log_sync_report(self, report, sync_time_str, multi_frame):
        def log_list(items, limit=10):
            for item in items[:limit]:
                self._log(f'    {item}')
            if len(items) > limit:
                self._log(f'    ... and {len(items) - limit} more')

        if report.get('error'):
            self._log(f'[warning] USD sync failed: {report["error"]} — rendering may fail')
            return
        self._log(
            f'[info] USD references: {report.get("refs", 0)} found, '
            f'{report.get("synced", 0)}/{report.get("total", 0)} downloaded in {sync_time_str} '
            f'(sync time is tracked separately)')
        if report.get('scanner') == 'hython':
            self._log(f'[info] Dependency scan: hython (USD) in {report.get("scan_seconds", 0)}s')
        elif report.get('scanner') == 'text':
            self._log(f'[warning] Dependency scan: text fallback in {report.get("scan_seconds", 0)}s — '
                      'hython not found or its scan failed; this is slower and less accurate')
        unreadable = report.get('unreadable_layers', [])
        if unreadable:
            self._log(
                f'[warning] Could not read {len(unreadable)} USD layer(s) — their dependencies '
                f'(e.g. VDBs) were not synced and may render empty. No usdcat/hython found '
                f'next to husk?')
            log_list(unreadable)
        failed = report.get('failed', [])
        if failed:
            self._log(f'[warning] {len(failed)} file(s) failed to download:')
            log_list(failed)
        missing = report.get('missing', [])
        if missing:
            self._log(f'[warning] {len(missing)} referenced file(s) not found:')
            found = report.get('found_elsewhere', {})
            for group in report.get('missing_groups', []):
                where = ' — OUTSIDE the project' if group['outside_project'] else ''
                self._log(f'[warning]   {group["count"]} under {group["folder"]}{where}')
                if group['referenced_by']:
                    self._log(f'      referenced by: {", ".join(self._rel(p) for p in group["referenced_by"][:3])}'
                              + (f' (+{len(group["referenced_by"]) - 3} more)'
                                 if len(group['referenced_by']) > 3 else ''))
                for example in group['examples']:
                    self._log(f'      e.g. {example}')
                in_group = [f for f in found if _is_under_path(f, group['folder'])]
                if in_group:
                    sample = found[in_group[0]]
                    self._log(f'[info]   {len(in_group)} of these have a same-named file in the project '
                              f'(e.g. {self._rel(sample)}). The layers point at the exporter\'s '
                              'original location instead — re-export with project-relative paths '
                              'or re-path the references.')
            # The full list only goes to the saved log file.
            if getattr(self, '_log_fh', None):
                try:
                    self._log_fh.write('Full list of missing files:\n')
                    for m in missing:
                        self._log_fh.write(f'    {m}\n')
                    self._log_fh.flush()
                except OSError:
                    pass
        static = report.get('static_volumes', [])
        if static and multi_frame:
            self._log(
                f'[warning] {len(static)} VDB path(s) are not time-sampled — every frame will '
                f'show the same volume. Add $F to the volume save path in Houdini and re-export:')
            log_list(static)

    def _cancel_render(self):
        if self._render_thread:
            if hasattr(self, '_render_meta'):
                self._render_meta['cancelled'] = True
            self._render_thread.cancel()

    def _on_render_output(self, line):
        self._log(line)
        sb = self.log_output.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_render_finished(self, exit_code):
        self._render_launched = False
        self._stop_keep_awake()
        try:
            self._finish_render(exit_code)
        finally:
            if self._batch is not None:
                self._finish_batch_slot(failures=list(getattr(self._render_thread, 'failures', []) or []),
                                        cancelled=bool((getattr(self, '_render_meta', None) or {}).get('cancelled')))

    def _finish_render(self, exit_code):
        if hasattr(self, '_stall_timer'):
            self._stall_timer.stop()
        self.render_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        meta = getattr(self, '_render_meta', None)
        thread = self._render_thread
        failures = list(getattr(thread, 'failures', []) or [])
        skipped = list(getattr(thread, 'skipped', []) or [])
        total_jobs = len(getattr(thread, 'commands', []) or [])
        if meta is not None:
            meta['failures'], meta['skipped'], meta['total_jobs'] = failures, skipped, total_jobs

        render_time = ''
        if self._render_dialog:
            if self._render_dialog._render_start:
                elapsed = time.monotonic() - self._render_dialog._render_start
                h = int(elapsed) // 3600
                m = (int(elapsed) % 3600) // 60
                s = int(elapsed) % 60
                render_time = f'{h}:{m:02d}:{s:02d}'
            self._render_dialog.finish_render()

        if render_time or (meta and meta.get('sync_seconds')):
            self._log('')
            if meta and meta.get('sync_seconds'):
                ss = meta['sync_seconds']
                h, m, s = int(ss) // 3600, (int(ss) % 3600) // 60, int(ss) % 60
                self._log(
                    f'[info] Sync time: {h}:{m:02d}:{s:02d} (not counted in render time)')
            if render_time:
                self._log(
                    f'[info] Render time: {render_time} (excludes file sync)')

        if exit_code == 0:
            self._log('')
            self._log('[render complete]')
            self._status('Render complete', True)
        else:
            self._log('')
            self._log(f'[render finished with errors (exit code {exit_code})]')
            if failures:
                n = len(failures)
                self._status(f'Render finished: {n} frame{"s" if n != 1 else ""} failed (see log)', False)
            else:
                self._status('Render finished with errors', False)

        if meta and meta.get('render_mode') == 'hrender' and not meta.get('cancelled'):
            for out_dir in meta.get('out_dirs', []):
                try:
                    fresh = any(f.stat().st_mtime >= meta['start_ts'] for f in Path(out_dir).glob('*.exr'))
                except OSError:
                    fresh = False
                if not fresh:
                    self._log(
                        f'[warning] No new frames in {out_dir} — the ROP may have ignored the output '
                        f'override. Check its own output path.')

        if meta:
            meta['end_time'] = time.strftime('%Y-%m-%d %H:%M:%S')
            first_frame_path = ''
            if meta['passes']:
                first_frame_path = str(render_output_path(
                    Path(meta['context_path']) / 'houdini' / 'render', meta['shot'],
                    meta.get('render_name', ''), meta['version'], meta['passes'][0],
                    meta['start_frame']))
            from settings import get_setting
            from pipeline_app import send_teams_notification
            webhook_url = get_setting('teams_webhook_url', '')
            if webhook_url:
                send_teams_notification(
                    webhook_url=webhook_url,
                    shot=meta['shot'],
                    context_type=meta['context_type'],
                    usd_file=meta['usd_file'],
                    passes=meta['passes'],
                    start_frame=meta['start_frame'],
                    end_frame=meta['end_frame'],
                    interval=meta['interval'],
                    version=meta['version'],
                    render_engine=meta['render_engine'],
                    exit_code=exit_code,
                    render_time=render_time,
                    project_root=self.project_root,
                    cancelled=meta.get('cancelled', False),
                    start_time=meta.get('start_time', ''),
                    end_time=meta.get('end_time', ''),
                    failures=failures,
                    skipped=skipped,
                    total_jobs=total_jobs,
                    resolution=meta.get('resolution', ''),
                    batch=meta.get('batch', ''),
                    total_frames=meta.get('total_frames'),
                    first_frame_path=first_frame_path,
                )
        self._close_render_log()

    def _status(self, msg, ok=True):
        window = self.window()
        if hasattr(window, 'show_status'):
            window.show_status(msg, ok)

    def _refresh(self):
        self._refresh_contexts()


class VersionDialog(QDialog):
    def __init__(self, parent=None, apps_config=None, app_name='', version_key='', version_data=None):
        super().__init__(parent)
        self.setWindowTitle('Add Version' if not version_key else f'Edit Version: {version_key}')
        self.setMinimumWidth(500)
        self._result = None
        self._apps_config = apps_config or {}

        layout = QVBoxLayout(self)
        form = QFormLayout()

        self.app_combo = QComboBox()
        self.app_combo.addItems(self._apps_config.keys())
        if app_name:
            idx = self.app_combo.findText(app_name)
            if idx >= 0:
                self.app_combo.setCurrentIndex(idx)
            self.app_combo.setEnabled(False)
        form.addRow('App:', self.app_combo)

        self.key_edit = QLineEdit(version_key)
        self.key_edit.setPlaceholderText('e.g. 23.0')
        if version_key:
            self.key_edit.setEnabled(False)
        form.addRow('Version Key:', self.key_edit)

        self.label_edit = QLineEdit(version_data.get('label', version_key) if version_data else version_key)
        self.label_edit.setPlaceholderText('e.g. Houdini 23.0')
        form.addRow('Display Label:', self.label_edit)

        exe_row = QHBoxLayout()
        self.exe_edit = QLineEdit(version_data.get('exe', '') if version_data else '')
        self.exe_edit.setPlaceholderText('Path to .exe')
        exe_row.addWidget(self.exe_edit, 1)
        self.exe_browse_btn = QPushButton('Browse')
        self.exe_browse_btn.setCursor(Qt.PointingHandCursor)
        self.exe_browse_btn.clicked.connect(self._browse_exe)
        exe_row.addWidget(self.exe_browse_btn)
        form.addRow('Executable:', exe_row)

        self.default_cb = QCheckBox('Set as default')
        self.default_cb.setChecked(False)
        form.addRow('', self.default_cb)

        layout.addLayout(form)

        self.error_label = QLabel('')
        self.error_label.setObjectName('dialogError')
        self.error_label.setVisible(False)
        layout.addWidget(self.error_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        save_btn = QPushButton('Add' if not version_key else 'Save')
        save_btn.setMinimumHeight(36)
        save_btn.clicked.connect(self._accept)
        btn_row.addWidget(save_btn)
        cancel_btn = QPushButton('Cancel')
        cancel_btn.setMinimumHeight(36)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

    def _browse_exe(self):
        from PySide6.QtWidgets import QFileDialog
        start_dir = r'C:\Program Files'
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select Executable', start_dir,
            'Executables (*.exe *.cmd);;All Files (*)'
        )
        if path:
            self.exe_edit.setText(path)

    def _accept(self):
        app_name = self.app_combo.currentText()
        key = self.key_edit.text().strip()
        label = self.label_edit.text().strip()
        exe = self.exe_edit.text().strip()
        if not app_name:
            self.error_label.setText('Required: App')
            self.error_label.setVisible(True)
            return
        if not key:
            self.error_label.setText('Required: Version Key')
            self.error_label.setVisible(True)
            return
        if not exe:
            self.error_label.setText('Required: Executable')
            self.error_label.setVisible(True)
            return
        self._result = {
            'app_name': app_name,
            'version_key': key,
            'label': label or key,
            'exe': exe,
            'set_default': self.default_cb.isChecked(),
        }
        self.accept()

    def result_data(self):
        return self._result


class SyncProgressDialog(QDialog):
    def __init__(self, usd_file, parent=None, husk_path=None, project_root=None, auto_continue=False):
        super().__init__(parent)
        # Render straight away after the sync, even with problems (Render tab > Advanced).
        self.auto_continue = auto_continue
        self.husk_path = husk_path
        self.project_root = project_root
        self.report = {}
        self.setWindowTitle('Syncing USD References')
        self.setMinimumWidth(400)
        self.setModal(True)
        self.usd_file = Path(usd_file)
        layout = QVBoxLayout(self)
        self.status_label = QLabel(f'Scanning references in {self.usd_file.name}...')
        layout.addWidget(self.status_label)
        self.progress = QProgressBar()
        self.progress.setMinimum(0)
        self.progress.setMaximum(100)
        layout.addWidget(self.progress)
        self.detail_label = QLabel('')
        layout.addWidget(self.detail_label)
        self.sync_timer_label = QLabel('Sync time: 0:00:00')
        self.sync_timer_label.setObjectName('hint')
        layout.addWidget(self.sync_timer_label)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.continue_btn = QPushButton('Render Anyway')
        self.continue_btn.setCursor(Qt.PointingHandCursor)
        self.continue_btn.clicked.connect(self.accept)
        self.continue_btn.setVisible(False)
        btn_row.addWidget(self.continue_btn)
        self.cancel_btn = QPushButton('Skip Sync')
        self.cancel_btn.setToolTip('Stop syncing and render with whatever is already on disk.')
        self.cancel_btn.clicked.connect(self._cancel)
        btn_row.addWidget(self.cancel_btn)
        self.cancel_render_btn = QPushButton('Cancel Render')
        self.cancel_render_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_render_btn.setToolTip('Stop syncing and do not render.')
        self.cancel_render_btn.clicked.connect(self._cancel_render)
        btn_row.addWidget(self.cancel_render_btn)
        layout.addLayout(btn_row)
        # Set when the user chose not to render at all (rejected either way).
        self.cancel_render = False
        self._cancelled = False
        self._thread = None
        self._sync_start = 0
        self.sync_seconds = 0.0
        self._clock = QTimer(self)
        self._clock.setInterval(1000)
        self._clock.timeout.connect(self._tick_sync_clock)

    def start(self):
        from PySide6.QtCore import QThread, Signal
        self._sync_start = time.monotonic()
        self.sync_seconds = 0.0
        self.sync_timer_label.setText('Sync time: 0:00:00')
        self._clock.start()

        class Worker(QThread):
            progress = Signal(int, int, str)
            finished = Signal(object)

            def __init__(self, usd_file, husk_path, project_root):
                super().__init__()
                self.usd_file = usd_file
                self.husk_path = husk_path
                self.project_root = project_root
                self._cancelled = False

            def cancel(self):
                self._cancelled = True

            def run(self):
                from pipeline_app import sync_usd_references
                try:
                    report = sync_usd_references(
                        self.usd_file,
                        progress_callback=lambda done, total, name: (
                            None if self._cancelled
                            else self.progress.emit(done, total, name)),
                        cancel_check=lambda: self._cancelled,
                        husk_path=self.husk_path,
                        project_root=self.project_root,
                    )
                except Exception as e:
                    report = {'ok': False, 'error': str(e)}
                if self._cancelled:
                    report['cancelled'] = True
                self.finished.emit(report)

        self._thread = Worker(self.usd_file, self.husk_path, self.project_root)
        self._thread.progress.connect(self._on_progress)
        self._thread.finished.connect(self._on_finished)
        self._thread.start()

    def _on_progress(self, synced, total, current):
        if total == 0 and current:
            # Scanning: no count yet, so show a busy bar.
            self.progress.setRange(0, 0)
            self.detail_label.setText(current)
            return
        self.progress.setRange(0, 100)
        pct = int(synced / total * 100) if total > 0 else 0
        self.progress.setValue(pct)
        self.detail_label.setText(f'{synced}/{total} synced — {current}')

    def _tick_sync_clock(self):
        if self._sync_start:
            self.sync_timer_label.setText(
                f'Sync time: {self._format_duration(time.monotonic() - self._sync_start)}')

    def _stop_sync_clock(self):
        self._clock.stop()
        if self._sync_start:
            self.sync_seconds = time.monotonic() - self._sync_start
            self._sync_start = 0
            self.sync_timer_label.setText(
                f'Sync time: {self._format_duration(self.sync_seconds)}')

    def elapsed(self):
        if self._sync_start:
            return time.monotonic() - self._sync_start
        return self.sync_seconds

    def _format_duration(self, seconds):
        h = int(seconds) // 3600
        m = (int(seconds) % 3600) // 60
        s = int(seconds) % 60
        return f'{h}:{m:02d}:{s:02d}'

    # How long a clean sync summary stays up before the render starts.
    SUMMARY_SECONDS = 2

    def _on_finished(self, report):
        self._stop_sync_clock()
        self.report = report or {}
        self.progress.setRange(0, 100)
        if self.report.get('cancelled'):
            self.reject()
            return
        # Show the outcome so "nothing synced" is distinguishable from "couldn't read the layers".
        r = self.report
        self.progress.setValue(100)
        if r.get('error'):
            summary = f'Sync failed: {r["error"]}'
            problems = [summary]
        else:
            method = 'USD (hython)' if r.get('scanner') == 'hython' else 'text fallback'
            summary = (f'{r.get("refs", 0)} references found — '
                       f'{r.get("synced", 0)}/{r.get("total", 0)} downloaded from the cloud\n'
                       f'Scanned with {method} in {r.get("scan_seconds", 0)}s')
            problems = []
            if r.get('unreadable_layers'):
                problems.append(f'{len(r["unreadable_layers"])} USD layer(s) could not be read — '
                                'their files were not synced')
            if r.get('failed'):
                problems.append(f'{len(r["failed"])} file(s) failed to download')
            if r.get('missing'):
                line = f'{len(r["missing"])} referenced file(s) not found'
                groups = r.get('missing_groups') or []
                if groups:
                    top = groups[0]
                    where = ' — OUTSIDE the project' if top['outside_project'] else ''
                    line += f'\nmost under {top["folder"]}{where}'
                if r.get('found_elsewhere'):
                    line += f'\n({len(r["found_elsewhere"])} have a same-named copy in the project)'
                problems.append(line)
            if not r.get('refs') and not r.get('unreadable_layers'):
                problems.append('No referenced files found — fine only if everything is inside this USD')
        self.status_label.setText(summary)
        self.detail_label.setText('\n'.join(problems) if problems else 'All dependencies are on disk.')
        self.detail_label.setStyleSheet('color: #ffa726;' if problems else 'color: #00c853;')
        if self.auto_continue and not self.cancel_render:
            self.accept()
            return
        if problems:
            self.continue_btn.setVisible(True)
            self.continue_btn.setDefault(True)
            self.cancel_btn.setVisible(False)
        else:
            self.cancel_btn.setEnabled(False)
            self.cancel_render_btn.setEnabled(False)
            QTimer.singleShot(self.SUMMARY_SECONDS * 1000, self._auto_accept)

    def _auto_accept(self):
        if not self.cancel_render and self.isVisible():
            self.accept()

    def _cancel(self):
        if self._thread:
            self._thread.cancel()
        self._stop_sync_clock()
        self.reject()

    def _cancel_render(self):
        self.cancel_render = True
        self._cancel()

    def reject(self):
        # Esc / closing the window while sync problems are shown means "don't render".
        if self.continue_btn.isVisible():
            self.cancel_render = True
        super().reject()


class _BackupPreviewWorker(QThread):
    ready = Signal(int, object)

    def __init__(self, project_root, item_paths, rule_ids, generation, parent=None):
        super().__init__(parent)
        self.project_root = Path(project_root)
        self.item_paths = [Path(p) for p in item_paths]
        self.rule_ids = list(rule_ids)
        self.generation = generation
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        try:
            files = collect_backup_files(
                self.project_root, self.item_paths, self.rule_ids,
                cancel_check=lambda: self._cancelled)
            if self._cancelled:
                return
            result = backup_total_size(files)
        except Exception as e:
            result = {'error': str(e)}
        if not self._cancelled:
            self.ready.emit(self.generation, result)


class BackupProgressDialog(QDialog):
    def __init__(self, project_root, item_paths, rule_ids, dest, fmt, parent=None):
        super().__init__(parent)
        self.setWindowTitle('Backing Up Project')
        self.setMinimumWidth(480)
        self.setModal(True)
        self._project_root = Path(project_root)
        self._item_paths = [Path(p) for p in item_paths]
        self._rule_ids = list(rule_ids)
        self._dest = Path(dest)
        self._fmt = fmt
        self._thread = None
        self._result = None
        layout = QVBoxLayout(self)
        self.status_label = QLabel('Collecting files…')
        layout.addWidget(self.status_label)
        self.progress = QProgressBar()
        self.progress.setMinimum(0)
        self.progress.setMaximum(0)
        self.progress.setTextVisible(True)
        layout.addWidget(self.progress)
        self.detail_label = QLabel('')
        self.detail_label.setWordWrap(True)
        self.detail_label.setObjectName('hint')
        layout.addWidget(self.detail_label)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self.cancel_btn = QPushButton('Cancel')
        self.cancel_btn.setCursor(Qt.PointingHandCursor)
        self.cancel_btn.clicked.connect(self._cancel)
        btn_row.addWidget(self.cancel_btn)
        layout.addLayout(btn_row)
        self._start()

    def _start(self):
        project_root = self._project_root
        item_paths = self._item_paths
        rule_ids = self._rule_ids
        dest = self._dest
        fmt = self._fmt

        class Worker(QThread):
            progress = Signal(int, int, str)
            phase = Signal(str)
            done = Signal(object)

            def __init__(self):
                super().__init__()
                self._cancelled = False

            def cancel(self):
                self._cancelled = True

            def run(self):
                self.phase.emit('Collecting files…')
                files = collect_backup_files(
                    project_root, item_paths, rule_ids,
                    cancel_check=lambda: self._cancelled)
                if self._cancelled:
                    self.done.emit({
                        'done': 0, 'total': 0, 'errors': [],
                        'cancelled': True, 'dest': str(dest)})
                    return
                self.phase.emit(
                    'Copying files…' if fmt == 'copy' else 'Writing zip…')
                result = run_backup(
                    files, dest, fmt,
                    progress_cb=lambda d, t, cur: self.progress.emit(d, t, cur),
                    cancel_check=lambda: self._cancelled)
                self.done.emit(result)

        self._thread = Worker()
        self._thread.progress.connect(self._on_progress)
        self._thread.phase.connect(self.status_label.setText)
        self._thread.done.connect(self._on_done)
        self._thread.start()

    def _on_progress(self, done, total, current):
        if self.progress.maximum() != total:
            self.progress.setRange(0, max(total, 1))
        self.progress.setValue(done)
        self.detail_label.setText(f'{done}/{total} — {current}')

    def _on_done(self, result):
        self._result = result
        self.cancel_btn.setEnabled(False)
        self.accept()

    def result(self):
        return self._result or {
            'done': 0, 'total': 0, 'errors': [], 'cancelled': True,
            'dest': str(self._dest)}

    def _cancel(self):
        if self._thread is not None and self._thread.isRunning():
            self._thread.cancel()
            self.cancel_btn.setEnabled(False)
            self.status_label.setText('Cancelling…')
            return
        self.accept()

    def reject(self):
        if self._thread is not None and self._thread.isRunning():
            self._cancel()
            return
        super().reject()

    def closeEvent(self, event):
        if self._thread is not None and self._thread.isRunning():
            self._cancel()
            event.ignore()
            return
        super().closeEvent(event)


class BackupDialog(QDialog):
    def __init__(self, project_root, parent=None):
        super().__init__(parent)
        self.project_root = Path(project_root)
        self.setWindowTitle(f'Backup — {self.project_root.name}')
        self.setMinimumSize(780, 680)
        self._preview_gen = 0
        self._preview_thread = None
        self._dest_path = None
        self._backup_data = None
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        hint = QLabel(
            'Choose which folders to back up and what to include, pick a '
            'destination, then start. Sizes come from file metadata only — '
            'online-only cloud files are not downloaded during the preview '
            '(starting the backup downloads them as they are copied).')
        hint.setWordWrap(True)
        hint.setObjectName('hint')
        layout.addWidget(hint)

        top_split = QHBoxLayout()

        folders_group = QGroupBox('What to back up')
        folders_layout = QVBoxLayout(folders_group)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setUniformRowHeights(True)
        folders_layout.addWidget(self.tree)
        tree_btns = QHBoxLayout()
        all_btn = QPushButton('Select All')
        all_btn.setCursor(Qt.PointingHandCursor)
        all_btn.clicked.connect(lambda: self._set_all_checks(Qt.Checked))
        tree_btns.addWidget(all_btn)
        none_btn = QPushButton('Select None')
        none_btn.setCursor(Qt.PointingHandCursor)
        none_btn.clicked.connect(lambda: self._set_all_checks(Qt.Unchecked))
        tree_btns.addWidget(none_btn)
        tree_btns.addStretch()
        folders_layout.addLayout(tree_btns)
        top_split.addWidget(folders_group, 1)

        rules_group = QGroupBox('What to include')
        rules_layout = QVBoxLayout(rules_group)
        self.rule_checks = {}
        self._rule_other_checks = []
        for rule in BACKUP_RULES:
            cb = QCheckBox(rule['label'])
            cb.setChecked(bool(rule['default']))
            cb.setToolTip(rule['hint'])
            rules_layout.addWidget(cb)
            self.rule_checks[rule['id']] = cb
            if rule['id'] != 'everything':
                self._rule_other_checks.append(cb)
        self.rule_checks['everything'].toggled.connect(self._on_everything_toggled)
        rules_group.setMaximumWidth(320)
        top_split.addWidget(rules_group, 0)
        layout.addLayout(top_split)

        self.tree.blockSignals(True)
        for node in list_backup_items(self.project_root):
            self._add_tree_node(None, node)
        self.tree.blockSignals(False)

        format_group = QGroupBox('Format')
        format_layout = QHBoxLayout(format_group)
        self.copy_radio = QRadioButton('Copy to folder')
        self.zip_radio = QRadioButton('ZIP archive')
        self.zip_radio.setChecked(True)
        format_layout.addWidget(self.copy_radio)
        format_layout.addWidget(self.zip_radio)
        format_layout.addStretch()
        layout.addWidget(format_group)
        self.copy_radio.toggled.connect(self._on_format_changed)

        dest_group = QGroupBox('Destination')
        dest_layout = QHBoxLayout(dest_group)
        self.dest_edit = QLineEdit()
        self.dest_edit.setReadOnly(True)
        self.dest_edit.setPlaceholderText('Choose a destination…')
        dest_layout.addWidget(self.dest_edit, 1)
        browse_btn = QPushButton('Browse…')
        browse_btn.setCursor(Qt.PointingHandCursor)
        browse_btn.clicked.connect(self._browse_dest)
        dest_layout.addWidget(browse_btn)
        layout.addWidget(dest_group)

        self.preview_label = QLabel('Select folders to see a size preview.')
        self.preview_label.setWordWrap(True)
        self.preview_label.setObjectName('hint')
        layout.addWidget(self.preview_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton('Cancel')
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        self.start_btn = QPushButton('Start Backup')
        self.start_btn.setDefault(True)
        self.start_btn.setEnabled(False)
        self.start_btn.clicked.connect(self._start)
        btn_row.addWidget(self.start_btn)
        layout.addLayout(btn_row)

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.timeout.connect(self._start_preview)
        self.tree.itemChanged.connect(self._schedule_preview)
        self._schedule_preview()

    def _add_tree_node(self, parent_item, node):
        item = QTreeWidgetItem([node['label']])
        item.setData(0, Qt.UserRole, str(node['path']))
        item.setFlags(item.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
        item.setCheckState(0, Qt.Checked)
        if parent_item is None:
            self.tree.addTopLevelItem(item)
            if node['children']:
                item.setExpanded(True)
        else:
            parent_item.addChild(item)
        for child in node['children']:
            self._add_tree_node(item, child)

    def _set_all_checks(self, state):
        self.tree.blockSignals(True)

        def walk(item):
            item.setCheckState(0, state)
            for i in range(item.childCount()):
                walk(item.itemChild(i))

        for i in range(self.tree.topLevelItemCount()):
            walk(self.tree.topLevelItem(i))
        self.tree.blockSignals(False)
        self._schedule_preview()

    def _on_everything_toggled(self, checked):
        for cb in self._rule_other_checks:
            cb.setEnabled(not checked)

    def _on_format_changed(self, _):
        self._dest_path = None
        self.dest_edit.clear()
        self.start_btn.setEnabled(False)

    def _browse_dest(self):
        from PySide6.QtWidgets import QFileDialog
        default_name = f'{self.project_root.name}_backup_{time.strftime("%Y%m%d_%H%M%S")}'
        if self.zip_radio.isChecked():
            suggested = str(self.project_root.parent / f'{default_name}.zip')
            path, _ = QFileDialog.getSaveFileName(
                self, 'Save backup archive', suggested, 'ZIP Archives (*.zip)')
            if not path:
                return
            self._dest_path = Path(path)
        else:
            start = str(self.project_root.parent)
            if self._dest_path and self._dest_path.parent:
                start = str(self._dest_path.parent)
            parent = QFileDialog.getExistingDirectory(
                self, 'Choose backup destination folder', start)
            if not parent:
                return
            self._dest_path = Path(parent) / default_name
        self.dest_edit.setText(str(self._dest_path))
        self.start_btn.setEnabled(True)
        self._schedule_preview()

    def _selected_item_paths(self):
        paths = []

        def walk(item):
            if item.checkState(0) == Qt.Checked:
                p = item.data(0, Qt.UserRole)
                if p:
                    paths.append(Path(p))
                return
            for i in range(item.childCount()):
                walk(item.itemChild(i))

        for i in range(self.tree.topLevelItemCount()):
            walk(self.tree.topLevelItem(i))
        return paths

    def _enabled_rules(self):
        return [rid for rid, cb in self.rule_checks.items() if cb.isChecked()]

    def _schedule_preview(self, *_):
        self._preview_timer.start(300)

    def _start_preview(self):
        paths = self._selected_item_paths()
        rules = self._enabled_rules()
        if not paths or not rules:
            self.preview_label.setText(
                'Select at least one folder and one content rule to preview '
                'the backup size.')
            return
        self._preview_gen += 1
        self.preview_label.setText('Computing preview…')
        self._preview_thread = _BackupPreviewWorker(
            self.project_root, paths, rules, self._preview_gen, self)
        self._preview_thread.ready.connect(self._on_preview_ready)
        self._preview_thread.start()

    def _on_preview_ready(self, generation, result):
        if generation != self._preview_gen:
            return
        if isinstance(result, dict) and 'error' in result:
            self.preview_label.setText(f'Preview failed: {result["error"]}')
            return
        lines = [f"{result['count']:,} files · {human_size(result['bytes'])}"]
        if result['online_count']:
            lines.append(
                f"includes {result['online_count']:,} online-only files "
                f"({human_size(result['online_bytes'])}) — sizes from cloud "
                'metadata')
        if result['unsized_count']:
            lines.append(
                f"⚠ {result['unsized_count']:,} files report 0 bytes — "
                'size unknown without downloading')
        lines.append(
            'Note: starting the backup will download online-only files as '
            'they are copied.')
        self.preview_label.setText('\n'.join(lines))

    def _start(self):
        paths = self._selected_item_paths()
        rules = self._enabled_rules()
        if not paths:
            QMessageBox.warning(
                self, 'Backup', 'Select at least one folder to back up.')
            return
        if not rules:
            QMessageBox.warning(
                self, 'Backup', 'Select at least one content rule.')
            return
        if not self._dest_path:
            return
        try:
            dest = self._dest_path.expanduser().resolve()
            root = self.project_root.resolve()
            if dest == root or dest.is_relative_to(root):
                QMessageBox.warning(
                    self, 'Backup',
                    'The destination is inside the project. Choose a location '
                    'outside the project folder.')
                return
        except OSError:
            pass
        fmt = 'zip' if self.zip_radio.isChecked() else 'copy'
        dlg = BackupProgressDialog(
            self.project_root, paths, rules, self._dest_path, fmt, self)
        dlg.exec()
        result = dlg.result()
        self._backup_data = {'result': result, 'fmt': fmt}
        if result.get('cancelled'):
            return
        self.accept()

    def result_data(self):
        return self._backup_data

    def reject(self):
        if self._preview_thread is not None and self._preview_thread.isRunning():
            self._preview_thread.cancel()
            self._preview_thread.wait(3000)
        super().reject()


class ProjectSettingsDialog(QDialog):
    def __init__(self, root, parent=None):
        super().__init__(parent)
        self.root = Path(root)
        self.structure_changed = False
        self.setWindowTitle(f'Project Settings — {self.root.name}')
        self.setMinimumSize(620, 600)

        outer = QVBoxLayout(self)

        hint = QLabel(
            'Saved with this project in mazehub/shared_settings.json — '
            'editing these values does not switch the active project.')
        hint.setWordWrap(True)
        hint.setObjectName('hint')
        outer.addWidget(hint)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        outer.addWidget(scroll, 1)

        container = QWidget()
        scroll.setWidget(container)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)

        schedule_group = QGroupBox('Production Schedule')
        schedule_layout = QVBoxLayout(schedule_group)
        schedule_layout.setSpacing(12)
        self.schedule_cb = QCheckBox('Show a Production Schedule button on the Home and Production tabs')
        schedule_layout.addWidget(self.schedule_cb)
        schedule_url_row = QHBoxLayout()
        self.schedule_url_input = QLineEdit()
        self.schedule_url_input.setPlaceholderText('https://...')
        schedule_url_row.addWidget(self.schedule_url_input, 1)
        self.schedule_save_btn = QPushButton('Save')
        self.schedule_save_btn.setCursor(Qt.PointingHandCursor)
        self.schedule_save_btn.clicked.connect(self._save_schedule)
        schedule_url_row.addWidget(self.schedule_save_btn)
        schedule_layout.addLayout(schedule_url_row)
        self.schedule_status = QLabel('')
        self.schedule_status.setWordWrap(True)
        self.schedule_status.setObjectName('hint')
        schedule_layout.addWidget(self.schedule_status)
        layout.addWidget(schedule_group)

        teams_group = QGroupBox('Teams Notifications')
        teams_layout = QVBoxLayout(teams_group)
        teams_layout.setSpacing(16)

        teams_layout.addWidget(QLabel(
            'Optional webhooks saved with this project (they switch when '
            'you switch projects). Leave a field empty to turn that '
            'notification off.'
        ))

        render_label = QLabel('Render Channel')
        rf = QFont()
        rf.setBold(True)
        render_label.setFont(rf)
        teams_layout.addWidget(render_label)
        teams_layout.addWidget(QLabel(
            'Notifies when a render completes or fails.'
        ))
        teams_url_row = QHBoxLayout()
        self.teams_url_input = QLineEdit()
        self.teams_url_input.setPlaceholderText('https://outlook.office.com/webhook/...')
        teams_url_row.addWidget(self.teams_url_input, 1)
        self.teams_save_btn = QPushButton('Save')
        self.teams_save_btn.setCursor(Qt.PointingHandCursor)
        self.teams_save_btn.clicked.connect(self._save_teams_url)
        teams_url_row.addWidget(self.teams_save_btn)
        teams_layout.addLayout(teams_url_row)
        self.teams_status = QLabel('')
        self.teams_status.setWordWrap(True)
        self.teams_status.setObjectName('hint')
        teams_layout.addWidget(self.teams_status)

        sep1 = QFrame()
        sep1.setFrameShape(QFrame.HLine)
        sep1.setStyleSheet('color: #444;')
        teams_layout.addWidget(sep1)

        dailies_label = QLabel('Dailies Channel')
        df = QFont()
        df.setBold(True)
        dailies_label.setFont(df)
        teams_layout.addWidget(dailies_label)
        teams_layout.addWidget(QLabel(
            'Used by Houdini playblast tools.'
        ))
        dailies_url_row = QHBoxLayout()
        self.dailies_url_input = QLineEdit()
        self.dailies_url_input.setPlaceholderText('https://outlook.office.com/webhook/...')
        dailies_url_row.addWidget(self.dailies_url_input, 1)
        self.dailies_save_btn = QPushButton('Save')
        self.dailies_save_btn.setCursor(Qt.PointingHandCursor)
        self.dailies_save_btn.clicked.connect(self._save_dailies_url)
        dailies_url_row.addWidget(self.dailies_save_btn)
        teams_layout.addLayout(dailies_url_row)
        self.dailies_status = QLabel('')
        self.dailies_status.setWordWrap(True)
        self.dailies_status.setObjectName('hint')
        teams_layout.addWidget(self.dailies_status)

        self.production_webhook_widget = QWidget()
        prod_layout = QVBoxLayout(self.production_webhook_widget)
        prod_layout.setContentsMargins(0, 0, 0, 0)
        prod_layout.setSpacing(16)
        teams_layout.addWidget(self.production_webhook_widget)

        sep2 = QFrame()
        sep2.setFrameShape(QFrame.HLine)
        sep2.setStyleSheet('color: #444;')
        prod_layout.addWidget(sep2)

        prod_label = QLabel('Production Tracking Channel')
        pf = QFont()
        pf.setBold(True)
        prod_label.setFont(pf)
        prod_layout.addWidget(prod_label)
        prod_layout.addWidget(QLabel(
            'Notifies when a task status is changed in the Production tab.'
        ))
        production_url_row = QHBoxLayout()
        self.production_url_input = QLineEdit()
        self.production_url_input.setPlaceholderText('https://outlook.office.com/webhook/...')
        production_url_row.addWidget(self.production_url_input, 1)
        self.production_save_btn = QPushButton('Save')
        self.production_save_btn.setCursor(Qt.PointingHandCursor)
        self.production_save_btn.clicked.connect(self._save_production_url)
        production_url_row.addWidget(self.production_save_btn)
        prod_layout.addLayout(production_url_row)
        self.production_status = QLabel('')
        self.production_status.setWordWrap(True)
        self.production_status.setObjectName('hint')
        prod_layout.addWidget(self.production_status)
        self.production_webhook_widget.setVisible(
            production_enabled(get_project_structure(self.root)))

        teams_layout.addStretch()
        layout.addWidget(teams_group)

        structure_group = QGroupBox('Project Structure')
        structure_layout = QVBoxLayout(structure_group)
        self.structure_widget = ProjectStructureWidget(get_project_structure(self.root))
        structure_layout.addWidget(self.structure_widget)
        structure_btn_row = QHBoxLayout()
        self.structure_save_btn = QPushButton('Save Structure')
        self.structure_save_btn.setCursor(Qt.PointingHandCursor)
        self.structure_save_btn.clicked.connect(self._save_structure)
        structure_btn_row.addWidget(self.structure_save_btn)
        structure_btn_row.addStretch()
        structure_layout.addLayout(structure_btn_row)
        self.structure_status = QLabel('Turning something off never deletes existing folders.')
        self.structure_status.setWordWrap(True)
        self.structure_status.setObjectName('hint')
        structure_layout.addWidget(self.structure_status)
        layout.addWidget(structure_group)

        file_group = QGroupBox('File Structure')
        group_layout = QVBoxLayout(file_group)

        group_layout.addWidget(QLabel(
            'Check the project directory structure and create any missing folders.'
        ))

        self.repair_btn = QPushButton('Repair File Structure')
        self.repair_btn.setMinimumHeight(36)
        self.repair_btn.setCursor(Qt.PointingHandCursor)
        self.repair_btn.clicked.connect(self._repair)
        group_layout.addWidget(self.repair_btn)

        self.repair_result = QLabel('')
        self.repair_result.setWordWrap(True)
        self.repair_result.setObjectName('hint')
        group_layout.addWidget(self.repair_result)

        group_layout.addStretch()
        layout.addWidget(file_group)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        close_btn = QPushButton('Close')
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        outer.addLayout(btn_row)

        self._load_teams_url()
        self._load_dailies_url()
        self._load_production_url()
        self._load_schedule()

    def _save_teams_url(self):
        from settings import set_setting
        url = self.teams_url_input.text().strip()
        set_setting('teams_webhook_url', url, root=self.root)
        if url:
            self.teams_status.setText(f'Saved: {url}')
            self.teams_status.setStyleSheet('color: #00c853;')
        else:
            self.teams_status.setText('URL cleared.')
            self.teams_status.setStyleSheet('')

    def _load_teams_url(self):
        from settings import get_setting
        url = get_setting('teams_webhook_url', '', root=self.root)
        self.teams_url_input.setText(url)
        if url:
            self.teams_status.setText('')
            self.teams_status.setStyleSheet('')
        else:
            self.teams_status.setText('No webhook URL configured.')
            self.teams_status.setStyleSheet('color: #ffa726;')

    def _save_dailies_url(self):
        from settings import set_setting
        url = self.dailies_url_input.text().strip()
        set_setting('dailies_webhook_url', url, root=self.root)
        if url:
            self.dailies_status.setText(f'Saved: {url}')
            self.dailies_status.setStyleSheet('color: #00c853;')
        else:
            self.dailies_status.setText('URL cleared.')
            self.dailies_status.setStyleSheet('')

    def _load_dailies_url(self):
        from settings import get_setting
        url = get_setting('dailies_webhook_url', '', root=self.root)
        self.dailies_url_input.setText(url)
        if url:
            self.dailies_status.setText('')
            self.dailies_status.setStyleSheet('')
        else:
            self.dailies_status.setText('No webhook URL configured.')
            self.dailies_status.setStyleSheet('color: #ffa726;')

    def _save_production_url(self):
        from settings import set_setting
        url = self.production_url_input.text().strip()
        set_setting('production_webhook_url', url, root=self.root)
        if url:
            self.production_status.setText(f'Saved: {url}')
            self.production_status.setStyleSheet('color: #00c853;')
        else:
            self.production_status.setText('URL cleared.')
            self.production_status.setStyleSheet('')

    def _load_production_url(self):
        from settings import get_setting
        url = get_setting('production_webhook_url', '', root=self.root)
        self.production_url_input.setText(url)
        if url:
            self.production_status.setText('')
            self.production_status.setStyleSheet('')
        else:
            self.production_status.setText('No webhook URL configured.')
            self.production_status.setStyleSheet('color: #ffa726;')

    def _save_schedule(self):
        from settings import set_setting
        enabled = self.schedule_cb.isChecked()
        url = self.schedule_url_input.text().strip()
        if enabled and not url.lower().startswith(('http://', 'https://')):
            enabled = False
            self.schedule_cb.setChecked(False)
            self.schedule_status.setText(
                'Enter a link starting with http:// or https:// to show the button. '
                'The button was left off.')
            self.schedule_status.setStyleSheet('color: #ffa726;')
        elif enabled:
            self.schedule_status.setText(f'Saved. The button opens: {url}')
            self.schedule_status.setStyleSheet('color: #00c853;')
        else:
            self.schedule_status.setText('Saved. The button is off.')
            self.schedule_status.setStyleSheet('')
        set_setting('production_schedule_url', url, root=self.root)
        set_setting('production_schedule_enabled', enabled, root=self.root)
        # Rebuilds Home and Production when the dialog closes.
        self.structure_changed = True

    def _load_schedule(self):
        from settings import get_setting
        self.schedule_cb.setChecked(bool(get_setting('production_schedule_enabled', False, root=self.root)))
        self.schedule_url_input.setText(get_setting('production_schedule_url', '', root=self.root) or '')

    def _save_structure(self):
        structure = self.structure_widget.structure()
        set_project_structure(self.root, structure)
        self.production_webhook_widget.setVisible(structure['production_tracking'])
        self.structure_changed = True
        self.structure_status.setText('Saved. Existing folders were left untouched.')
        self.structure_status.setStyleSheet('color: #00c853;')
        answer = QMessageBox.question(
            self, 'Project Structure',
            'Create folders for newly enabled items now?\n\n'
            '(Runs Repair File Structure. Nothing is deleted.)')
        if answer == QMessageBox.Yes:
            self._repair()

    def _repair(self):
        from make_folders import repair_project_structure
        self.repair_btn.setEnabled(False)
        self.repair_btn.setText('Repairing...')
        self.repair_result.setText('')
        QApplication.processEvents()
        try:
            missing = repair_project_structure(self.root, get_project_structure(self.root))
            if missing:
                lines = '\n'.join(f'  - {p}' for p in missing[:20])
                extra = f' (+{len(missing) - 20} more)' if len(missing) > 20 else ''
                self.repair_result.setText(f'Created {len(missing)} missing folder(s):\n{lines}{extra}')
            else:
                self.repair_result.setText('All project directories exist — nothing to repair.')
        except Exception as e:
            self.repair_result.setText(f'Error: {e}')
        finally:
            self.repair_btn.setEnabled(True)
            self.repair_btn.setText('Repair File Structure')


class ProjectStructureWidget(QWidget):
    """Checkboxes for a project's enabled features, extra folders and software."""

    def __init__(self, structure=None, parent=None):
        super().__init__(parent)
        from make_folders import FEATURES, EXTRA_FOLDERS, SOFTWARE
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        def checkbox_grid(title, items, columns, hint=''):
            group = QGroupBox(title)
            group_layout = QVBoxLayout(group)
            if hint:
                label = QLabel(hint)
                label.setWordWrap(True)
                label.setObjectName('hint')
                group_layout.addWidget(label)
            grid = QGridLayout()
            boxes = {}
            for i, (key, info) in enumerate(items.items()):
                cb = QCheckBox(info['label'])
                boxes[key] = cb
                grid.addWidget(cb, i // columns, i % columns)
            group_layout.addLayout(grid)
            layout.addWidget(group)
            return group_layout, boxes

        _, self.feature_boxes = checkbox_grid(
            'Features', FEATURES, 4,
            'Disabled features hide their tab and their folders are not created.')
        _, tracking_boxes = checkbox_grid(
            'Production Tracking', {'production_tracking': {'label': 'Enable production tracking'}}, 1,
            'Progress columns in the explorers, the Home progress card, the Production tab '
            'and status menus.')
        self.tracking_cb = tracking_boxes['production_tracking']
        _, self.folder_boxes = checkbox_grid(
            'Extra Folders', EXTRA_FOLDERS, 6,
            'Optional top-level folders. mazehub/ and pipeline/ are always created.')
        sw_layout, self.software_boxes = checkbox_grid(
            'Software', SOFTWARE, 4,
            'Only enabled software gets folders in shots, assets and light rigs, a project '
            'pipeline folder, and a launch button.')
        sw_buttons = QHBoxLayout()
        for text, state in (('All', True), ('None', False)):
            btn = QPushButton(text)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda checked, v=state: [
                cb.setChecked(v) for cb in self.software_boxes.values()])
            sw_buttons.addWidget(btn)
        sw_buttons.addStretch()
        sw_layout.addLayout(sw_buttons)
        self.set_structure(structure)

    def set_structure(self, structure):
        from make_folders import normalize_structure
        s = normalize_structure(structure)
        for key, cb in self.feature_boxes.items():
            cb.setChecked(s['features'][key])
        for key, cb in self.folder_boxes.items():
            cb.setChecked(s['folders'][key])
        for key, cb in self.software_boxes.items():
            cb.setChecked(key in s['software'])
        self.tracking_cb.setChecked(s['production_tracking'])

    def structure(self):
        return {
            'features': {k: cb.isChecked() for k, cb in self.feature_boxes.items()},
            'folders': {k: cb.isChecked() for k, cb in self.folder_boxes.items()},
            'software': [k for k, cb in self.software_boxes.items() if cb.isChecked()],
            'production_tracking': self.tracking_cb.isChecked(),
        }


def _browse_create_parent(parent, line_edit):
    from PySide6.QtWidgets import QFileDialog
    path = QFileDialog.getExistingDirectory(
        parent, 'Select parent folder', line_edit.text() or str(Path.home()))
    if path:
        line_edit.setText(path)


def prompt_create_project(parent, default_parent):
    """Ask for a project name/location and create it.

    Returns (target, error): target is the new project root, or None if the
    dialog was cancelled or failed; error is a message to show, or ''.
    """
    dialog = QDialog(parent)
    dialog.setWindowTitle('Create New Project')
    dialog.setMinimumWidth(560)
    dlg_layout = QVBoxLayout(dialog)
    form = QFormLayout()
    name_input = QLineEdit()
    name_input.setPlaceholderText('MyProject')
    form.addRow('Project name:', name_input)
    parent_input = QLineEdit(str(default_parent))
    parent_row = QHBoxLayout()
    parent_row.addWidget(parent_input, 1)
    browse_btn = QPushButton('Browse')
    browse_btn.setCursor(Qt.PointingHandCursor)
    browse_btn.clicked.connect(lambda: _browse_create_parent(dialog, parent_input))
    parent_row.addWidget(browse_btn)
    form.addRow('Create in:', parent_row)
    dlg_layout.addLayout(form)
    structure_widget = ProjectStructureWidget(None, dialog)
    dlg_layout.addWidget(structure_widget)
    seed_check = QCheckBox(
        'Create sample shot / asset / shoot-day templates')
    seed_check.setChecked(True)
    dlg_layout.addWidget(seed_check)
    btn_row = QHBoxLayout()
    btn_row.addStretch()
    cancel_btn = QPushButton('Cancel')
    cancel_btn.clicked.connect(dialog.reject)
    btn_row.addWidget(cancel_btn)
    create_btn = QPushButton('Create')
    create_btn.setDefault(True)
    create_btn.clicked.connect(dialog.accept)
    btn_row.addWidget(create_btn)
    dlg_layout.addLayout(btn_row)

    if dialog.exec() != QDialog.Accepted:
        return None, ''
    return create_project(name_input.text(), parent_input.text(), seed_check.isChecked(),
                          structure_widget.structure())


def create_project(name, parent_dir, seed=True, structure=None):
    """Validate and create a project folder, then register it. Returns (target, error)."""
    name = name.strip()
    if not name:
        return None, 'Project name is required.'
    if any(c in name for c in '<>:"/\\|?*'):
        return None, 'Project name contains invalid characters.'
    parent = Path(parent_dir.strip()).expanduser()
    if not parent.is_dir():
        return None, f'Parent folder not found: {parent}'
    target = parent / name
    if target.exists():
        return None, f'Folder already exists: {target}'
    try:
        from make_folders import make_project
        make_project(name, str(parent), seed=seed, structure=structure)
    except Exception as e:
        return None, f'Could not create project: {e}'
    if structure is not None:
        set_project_structure(target, structure)
    from settings import add_project
    add_project(target)
    return target, ''


class ProjectsPage(QWidget):
    def __init__(self, project_root, parent=None):
        super().__init__(parent)
        self.project_root = project_root
        self._build()

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        outer.addWidget(scroll)

        container = QWidget()
        scroll.setWidget(container)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(24, 24, 24, 24)

        title = QLabel('Projects')
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title.setFont(title_font)
        layout.addWidget(title)
        layout.addSpacing(8)

        hint = QLabel(
            'Project folders this install can open. Selecting a row only '
            'selects it — press Open (or double-click) to switch, or '
            'Project Settings… to edit that project.')
        hint.setWordWrap(True)
        hint.setObjectName('hint')
        layout.addWidget(hint)
        self.size_label = QLabel('Active project size: …')
        self.size_label.setObjectName('hint')
        layout.addWidget(self.size_label)
        layout.addSpacing(16)

        self.projects_table = QTableWidget()
        self.projects_table.setColumnCount(2)
        self.projects_table.setHorizontalHeaderLabels(['Name', 'Path'])
        self.projects_table.setAlternatingRowColors(True)
        self.projects_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.projects_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.projects_table.verticalHeader().setVisible(False)
        self.projects_table.setSelectionMode(QTableWidget.SingleSelection)
        self.projects_table.horizontalHeader().setStretchLastSection(True)
        self.projects_table.doubleClicked.connect(lambda *_: self._open_project())
        layout.addWidget(self.projects_table)

        projects_toolbar = QHBoxLayout()
        open_proj_btn = QPushButton('Open')
        open_proj_btn.setMinimumHeight(32)
        open_proj_btn.setCursor(Qt.PointingHandCursor)
        open_proj_btn.clicked.connect(self._open_project)
        projects_toolbar.addWidget(open_proj_btn)
        add_proj_btn = QPushButton('Add Existing…')
        add_proj_btn.setMinimumHeight(32)
        add_proj_btn.setCursor(Qt.PointingHandCursor)
        add_proj_btn.clicked.connect(self._add_existing_project)
        projects_toolbar.addWidget(add_proj_btn)
        create_proj_btn = QPushButton('Create New…')
        create_proj_btn.setMinimumHeight(32)
        create_proj_btn.setCursor(Qt.PointingHandCursor)
        create_proj_btn.clicked.connect(self._create_new_project)
        projects_toolbar.addWidget(create_proj_btn)
        remove_proj_btn = QPushButton('Remove')
        remove_proj_btn.setMinimumHeight(32)
        remove_proj_btn.setCursor(Qt.PointingHandCursor)
        remove_proj_btn.clicked.connect(self._remove_project)
        projects_toolbar.addWidget(remove_proj_btn)
        proj_settings_btn = QPushButton('Project Settings…')
        proj_settings_btn.setMinimumHeight(32)
        proj_settings_btn.setCursor(Qt.PointingHandCursor)
        proj_settings_btn.clicked.connect(self._open_project_settings)
        projects_toolbar.addWidget(proj_settings_btn)
        backup_btn = QPushButton('Backup…')
        backup_btn.setMinimumHeight(32)
        backup_btn.setCursor(Qt.PointingHandCursor)
        backup_btn.clicked.connect(self._backup_project)
        projects_toolbar.addWidget(backup_btn)
        projects_toolbar.addStretch()
        layout.addLayout(projects_toolbar)

        self.projects_status = QLabel('')
        self.projects_status.setWordWrap(True)
        self.projects_status.setObjectName('hint')
        layout.addWidget(self.projects_status)

        layout.addStretch()

        self._size_cache = None
        self._size_worker = None

        self._load_projects_table()
        self._refresh_size()

    def _refresh(self):
        self._refresh_size()

    def _refresh_size(self, force=False):
        if self._size_worker is not None and self._size_worker.isRunning():
            return
        now = time.time()
        if self._size_cache and not force and \
                now - self._size_cache[0] < 60 and \
                self._size_cache[2] == str(self.project_root):
            self._apply_size_result(self._size_cache[1])
            return
        self.size_label.setText('Active project size: calculating…')
        self._size_worker = ProjectSizeWorker(self.project_root, self)
        self._size_worker.result_ready.connect(self._on_size_result)
        self._size_worker.failed.connect(self._on_size_failed)
        self._size_worker.start()

    def _on_size_result(self, result):
        self._size_cache = (time.time(), result, str(self.project_root))
        self._apply_size_result(result)

    def _on_size_failed(self, message):
        self.size_label.setText(f'Active project size: unavailable ({message})')

    def _apply_size_result(self, result):
        self.size_label.setText(
            f"Active project size: {human_size(result['bytes'])} · "
            f"{result['count']:,} files")
        lines = [
            f"{result['count']:,} files · {human_size(result['bytes'])}",
        ]
        if result['online_count']:
            lines.append(
                f"{result['online_count']:,} online-only files "
                f"({human_size(result['online_bytes'])}) — sizes from "
                'cloud metadata')
        if result['unsized_count']:
            lines.append(
                f"{result['unsized_count']:,} files report 0 bytes — "
                'size unknown')
        lines.append(f"Updated {time.strftime('%H:%M')}")
        self.size_label.setToolTip('\n'.join(lines))

    def _backup_project(self):
        dlg = BackupDialog(self.project_root, self)
        if dlg.exec() != QDialog.Accepted:
            return
        data = dlg.result_data()
        if not data:
            return
        res = data.get('result') or {}
        if res.get('cancelled'):
            self.projects_status.setText(
                f"Backup cancelled — {res.get('done', 0)} files written.")
            self.projects_status.setStyleSheet('color: #ffa726;')
            return
        dest = res.get('dest', '')
        if res.get('errors'):
            msg = (f"Backup finished with {len(res['errors'])} error(s) — "
                   f"{res.get('done', 0)} files written.\n"
                   f"First error: {res['errors'][0]}")
            self.projects_status.setText(msg.split('\n')[0])
            self.projects_status.setStyleSheet('color: #ff6b6b;')
            QMessageBox.warning(self, 'Backup', msg)
            return
        self.projects_status.setText(
            f"Backup complete: {res.get('done', 0)} files → {dest}")
        self.projects_status.setStyleSheet('color: #00c853;')
        QMessageBox.information(
            self, 'Backup Complete',
            f"{res.get('done', 0)} files backed up to:\n{dest}")

    def _load_projects_table(self):
        from settings import list_projects
        self.projects_table.setRowCount(0)
        active_row = -1
        for p in list_projects():
            row = self.projects_table.rowCount()
            self.projects_table.insertRow(row)
            self.projects_table.setItem(row, 0, QTableWidgetItem(p['name']))
            self.projects_table.setItem(row, 1, QTableWidgetItem(p['root']))
            try:
                if Path(p['root']).resolve() == self.project_root.resolve():
                    active_row = row
            except OSError:
                pass
        self.projects_table.resizeColumnsToContents()
        if active_row >= 0:
            self.projects_table.selectRow(active_row)

    def _selected_project_root(self):
        items = self.projects_table.selectedItems()
        if not items:
            return None
        return self.projects_table.item(items[0].row(), 1).text()

    def _open_project(self):
        root = self._selected_project_root()
        if not root:
            self.projects_status.setText('Select a project row first.')
            self.projects_status.setStyleSheet('color: #ffa726;')
            return
        w = self.window()
        if not hasattr(w, 'switch_project'):
            return
        if w.switch_project(root):
            self.projects_status.setText(f'Opened project: {root}')
            self.projects_status.setStyleSheet('color: #00c853;')

    def _add_existing_project(self):
        from PySide6.QtWidgets import QFileDialog
        start = str(self.project_root.parent) if self.project_root else str(Path.home())
        path = QFileDialog.getExistingDirectory(
            self, 'Add existing project folder', start)
        if not path:
            return
        from settings import add_project
        entry = add_project(path)
        self._load_projects_table()
        self.projects_status.setText(f'Added project: {entry["root"]}')
        self.projects_status.setStyleSheet('color: #00c853;')

    def _create_new_project(self):
        target, error = prompt_create_project(self, self.project_root.parent)
        if error:
            self.projects_status.setText(error)
            self.projects_status.setStyleSheet('color: #ff6b6b;')
            return
        if not target:
            return
        self._load_projects_table()
        w = self.window()
        if hasattr(w, 'switch_project'):
            w.switch_project(target)
        self.projects_status.setText(f'Created project: {target}')
        self.projects_status.setStyleSheet('color: #00c853;')

    def _remove_project(self):
        root = self._selected_project_root()
        if not root:
            self.projects_status.setText('Select a project row first.')
            self.projects_status.setStyleSheet('color: #ffa726;')
            return
        try:
            current = str(self.project_root.resolve())
            same = Path(root).resolve() == current
        except OSError:
            same = Path(root) == self.project_root
        if same:
            self.projects_status.setText(
                'Switch to another project before removing this one.')
            self.projects_status.setStyleSheet('color: #ffa726;')
            return
        reply = QMessageBox.question(
            self, 'Remove Project',
            f'Remove {root} from this install?\n\n'
            'The folder itself is not deleted.',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        from settings import remove_project
        remove_project(root)
        self._load_projects_table()
        self.projects_status.setText(f'Removed project: {root}')
        self.projects_status.setStyleSheet('color: #00c853;')

    def _open_project_settings(self):
        root = self._selected_project_root()
        if not root:
            self.projects_status.setText('Select a project row first.')
            self.projects_status.setStyleSheet('color: #ffa726;')
            return
        dlg = ProjectSettingsDialog(root, self)
        dlg.exec()
        if dlg.structure_changed:
            w = self.window()
            try:
                same = Path(root).resolve() == Path(self.project_root).resolve()
            except OSError:
                same = False
            if same and hasattr(w, 'reload_project_pages'):
                w.reload_project_pages()


class SettingsPage(QWidget):
    def __init__(self, project_root, parent=None):
        super().__init__(parent)
        self.project_root = project_root
        self._build()

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        outer.addWidget(scroll)

        container = QWidget()
        scroll.setWidget(container)

        layout = QVBoxLayout(container)
        layout.setContentsMargins(24, 24, 24, 24)

        title = QLabel('Settings')
        title_font = QFont()
        title_font.setPointSize(16)
        title_font.setBold(True)
        title.setFont(title_font)
        layout.addWidget(title)
        layout.addSpacing(16)

        global_header = QLabel('Global settings')
        global_header_font = QFont()
        global_header_font.setPointSize(13)
        global_header_font.setBold(True)
        global_header.setFont(global_header_font)
        layout.addWidget(global_header)
        global_hint = QLabel(
            'Per-device — the same for every project this install opens.')
        global_hint.setObjectName('hint')
        layout.addWidget(global_hint)
        layout.addSpacing(8)

        versions_group = QGroupBox('Software Versions')
        versions_layout = QVBoxLayout(versions_group)
        versions_layout.addWidget(QLabel(
            'Manage software versions and their executable paths.'
        ))

        self.versions_table = QTableWidget()
        self.versions_table.setColumnCount(3)
        self.versions_table.setHorizontalHeaderLabels(['App', 'Versions', 'Default'])
        self.versions_table.setAlternatingRowColors(True)
        self.versions_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.versions_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.versions_table.verticalHeader().setVisible(False)
        self.versions_table.setSelectionMode(QTableWidget.SingleSelection)
        self.versions_table.horizontalHeader().setStretchLastSection(True)
        versions_layout.addWidget(self.versions_table)

        versions_toolbar = QHBoxLayout()
        add_ver_btn = QPushButton('Add Version')
        add_ver_btn.setMinimumHeight(32)
        add_ver_btn.setCursor(Qt.PointingHandCursor)
        add_ver_btn.clicked.connect(self._add_version)
        versions_toolbar.addWidget(add_ver_btn)
        edit_ver_btn = QPushButton('Edit Version')
        edit_ver_btn.setMinimumHeight(32)
        edit_ver_btn.setCursor(Qt.PointingHandCursor)
        edit_ver_btn.clicked.connect(self._edit_version)
        versions_toolbar.addWidget(edit_ver_btn)
        remove_ver_btn = QPushButton('Remove Version')
        remove_ver_btn.setMinimumHeight(32)
        remove_ver_btn.setCursor(Qt.PointingHandCursor)
        remove_ver_btn.clicked.connect(self._remove_version)
        versions_toolbar.addWidget(remove_ver_btn)
        set_default_btn = QPushButton('Set Default')
        set_default_btn.setMinimumHeight(32)
        set_default_btn.setCursor(Qt.PointingHandCursor)
        set_default_btn.clicked.connect(self._set_default_version)
        versions_toolbar.addWidget(set_default_btn)
        versions_toolbar.addStretch()
        versions_layout.addLayout(versions_toolbar)

        self.versions_status = QLabel('')
        self.versions_status.setWordWrap(True)
        self.versions_status.setObjectName('hint')
        versions_layout.addWidget(self.versions_status)

        versions_layout.addStretch()
        layout.addWidget(versions_group)

        husk_group = QGroupBox('Husk Render Binary')
        husk_layout = QVBoxLayout(husk_group)

        husk_layout.addWidget(QLabel(
            'Path to the husk executable for headless USD rendering.'
        ))

        husk_path_row = QHBoxLayout()
        self.husk_path_input = QLineEdit()
        self.husk_path_input.setPlaceholderText('Auto-detected from Houdini install...')
        husk_path_row.addWidget(self.husk_path_input, 1)
        self.husk_browse_btn = QPushButton('Browse')
        self.husk_browse_btn.setCursor(Qt.PointingHandCursor)
        self.husk_browse_btn.clicked.connect(self._browse_husk)
        husk_path_row.addWidget(self.husk_browse_btn)
        husk_layout.addLayout(husk_path_row)

        husk_btn_row = QHBoxLayout()
        self.husk_save_btn = QPushButton('Save')
        self.husk_save_btn.setCursor(Qt.PointingHandCursor)
        self.husk_save_btn.clicked.connect(self._save_husk_path)
        husk_btn_row.addWidget(self.husk_save_btn)
        self.husk_detect_btn = QPushButton('Auto-Detect')
        self.husk_detect_btn.setCursor(Qt.PointingHandCursor)
        self.husk_detect_btn.clicked.connect(self._detect_husk)
        husk_btn_row.addWidget(self.husk_detect_btn)
        husk_btn_row.addStretch()
        husk_layout.addLayout(husk_btn_row)

        self.husk_status = QLabel('')
        self.husk_status.setWordWrap(True)
        self.husk_status.setObjectName('hint')
        husk_layout.addWidget(self.husk_status)

        husk_layout.addStretch()
        layout.addWidget(husk_group)

        yt_group = QGroupBox('YouTube Screensaver')
        yt_layout = QVBoxLayout(yt_group)

        yt_layout.addWidget(QLabel(
            'URL to open when the YT Screensaver button is clicked.'
        ))

        yt_url_row = QHBoxLayout()
        self.yt_url_input = QLineEdit()
        self.yt_url_input.setPlaceholderText('https://youtube.com/...')
        yt_url_row.addWidget(self.yt_url_input, 1)
        self.yt_save_btn = QPushButton('Save')
        self.yt_save_btn.setCursor(Qt.PointingHandCursor)
        self.yt_save_btn.clicked.connect(self._save_yt_url)
        yt_url_row.addWidget(self.yt_save_btn)
        yt_layout.addLayout(yt_url_row)

        self.yt_status = QLabel('')
        self.yt_status.setWordWrap(True)
        self.yt_status.setObjectName('hint')
        yt_layout.addWidget(self.yt_status)

        yt_layout.addStretch()
        layout.addWidget(yt_group)

        updates_group = QGroupBox('Updates')
        updates_layout = QVBoxLayout(updates_group)
        updates_layout.addWidget(QLabel(
            'MazeHub checks GitHub for new versions and updates itself. '
            'Your settings, app versions, and any local file changes are preserved.'
        ))

        self.upd_version_label = QLabel(f'Current version: v{APP_VERSION}')
        self.upd_version_label.setObjectName('hint')
        updates_layout.addWidget(self.upd_version_label)

        self.upd_last_label = QLabel('Never checked for updates.')
        self.upd_last_label.setWordWrap(True)
        self.upd_last_label.setObjectName('hint')
        updates_layout.addWidget(self.upd_last_label)

        self.upd_auto_check = QCheckBox('Check for updates on launch')
        self.upd_auto_check.setCursor(Qt.PointingHandCursor)
        self.upd_auto_check.toggled.connect(self._toggle_auto_check)
        updates_layout.addWidget(self.upd_auto_check)

        channel_row = QHBoxLayout()
        self.upd_channel_input = QLineEdit()
        self.upd_channel_input.setPlaceholderText(
            'GitHub releases (leave empty) or a folder/URL with manifest.json')
        channel_row.addWidget(self.upd_channel_input, 1)
        upd_channel_save = QPushButton('Save')
        upd_channel_save.setCursor(Qt.PointingHandCursor)
        upd_channel_save.clicked.connect(self._save_update_channel)
        channel_row.addWidget(upd_channel_save)
        updates_layout.addLayout(channel_row)

        self.upd_check_btn = QPushButton('Check for Updates')
        self.upd_check_btn.setMinimumHeight(36)
        self.upd_check_btn.setCursor(Qt.PointingHandCursor)
        self.upd_check_btn.clicked.connect(self._check_updates_now)
        updates_layout.addWidget(self.upd_check_btn)

        self.upd_status = QLabel('')
        self.upd_status.setWordWrap(True)
        self.upd_status.setObjectName('hint')
        updates_layout.addWidget(self.upd_status)

        updates_layout.addStretch()
        layout.addWidget(updates_group)

        layout.addStretch()

        self._load_husk_path()
        self._load_versions_table()
        self._load_yt_url()
        self.refresh_updates_section()

    def _load_versions_table(self):
        config = load_apps_config()
        self.versions_table.setRowCount(0)
        for app_name, cfg in config.items():
            versions = cfg.get('versions', {})
            if not versions:
                continue
            row = self.versions_table.rowCount()
            self.versions_table.insertRow(row)
            self.versions_table.setItem(row, 0, QTableWidgetItem(cfg.get('display_name', app_name)))
            version_labels = []
            for vk, vd in versions.items():
                label = vd.get('label', vk) if isinstance(vd, dict) else vk
                version_labels.append(label)
            self.versions_table.setItem(row, 1, QTableWidgetItem(', '.join(version_labels)))
            default = cfg.get('default_version', '')
            default_label = ''
            if default and default in versions:
                vd = versions[default]
                default_label = vd.get('label', default) if isinstance(vd, dict) else default
            self.versions_table.setItem(row, 2, QTableWidgetItem(default_label))
        self.versions_table.resizeColumnsToContents()

    def _add_version(self):
        dialog = VersionDialog(self, apps_config=load_apps_config())
        if dialog.exec() != QDialog.Accepted:
            return
        data = dialog.result_data()
        config = load_apps_config()
        app_name = data['app_name']
        if app_name not in config:
            self.versions_status.setText(f'Unknown app: {app_name}')
            self.versions_status.setStyleSheet('color: #ff6b6b;')
            return
        cfg = config[app_name]
        versions = cfg.setdefault('versions', {})
        if data['version_key'] in versions:
            self.versions_status.setText(f'Version {data["version_key"]} already exists for {app_name}')
            self.versions_status.setStyleSheet('color: #ff6b6b;')
            return
        versions[data['version_key']] = {'exe': data['exe'], 'label': data['label']}
        if data['set_default'] or len(versions) == 1:
            cfg['default_version'] = data['version_key']
        save_apps_config(config)
        self._load_versions_table()
        self.versions_status.setText(f'Added {data["label"]} to {app_name}')
        self.versions_status.setStyleSheet('color: #00c853;')
        self._refresh_launcher()

    def _edit_version(self):
        items = self.versions_table.selectedItems()
        if not items:
            self.versions_status.setText('Select a row to edit')
            self.versions_status.setStyleSheet('color: #ffa726;')
            return
        row = items[0].row()
        app_display = self.versions_table.item(row, 0).text()
        config = load_apps_config()
        app_name = ''
        for k, v in config.items():
            if v.get('display_name', k) == app_display:
                app_name = k
                break
        if not app_name:
            return
        cfg = config[app_name]
        versions = cfg.get('versions', {})
        if not versions:
            return
        items_list = []
        for vk, vd in versions.items():
            label = vd.get('label', vk) if isinstance(vd, dict) else vk
            items_list.append((vk, label))
        from PySide6.QtWidgets import QInputDialog
        labels = [f"{vk} — {vl}" for vk, vl in items_list]
        item, ok = QInputDialog.getItem(self, 'Edit Version', 'Select version:', labels, 0, False)
        if not ok:
            return
        idx = labels.index(item)
        vk = items_list[idx][0]
        vd = versions[vk]
        dialog = VersionDialog(
            self, apps_config=config, app_name=app_name,
            version_key=vk, version_data=vd,
        )
        if dialog.exec() != QDialog.Accepted:
            return
        data = dialog.result_data()
        old_key = data['version_key']
        new_exe = data['exe']
        new_label = data['label']
        versions[old_key] = {'exe': new_exe, 'label': new_label}
        if data['set_default']:
            cfg['default_version'] = old_key
        save_apps_config(config)
        self._load_versions_table()
        self.versions_status.setText(f'Updated {new_label} in {app_name}')
        self.versions_status.setStyleSheet('color: #00c853;')
        self._refresh_launcher()

    def _remove_version(self):
        items = self.versions_table.selectedItems()
        if not items:
            self.versions_status.setText('Select a row to remove a version from')
            self.versions_status.setStyleSheet('color: #ffa726;')
            return
        row = items[0].row()
        app_display = self.versions_table.item(row, 0).text()
        config = load_apps_config()
        app_name = ''
        for k, v in config.items():
            if v.get('display_name', k) == app_display:
                app_name = k
                break
        if not app_name:
            return
        cfg = config[app_name]
        versions = cfg.get('versions', {})
        if len(versions) <= 1:
            self.versions_status.setText('Cannot remove the last version of an app')
            self.versions_status.setStyleSheet('color: #ff6b6b;')
            return
        items_list = []
        for vk, vd in versions.items():
            label = vd.get('label', vk) if isinstance(vd, dict) else vk
            items_list.append((vk, label))
        from PySide6.QtWidgets import QInputDialog
        labels = [f"{vk} — {vl}" for vk, vl in items_list]
        item, ok = QInputDialog.getItem(self, 'Remove Version', 'Select version to remove:', labels, 0, False)
        if not ok:
            return
        idx = labels.index(item)
        vk = items_list[idx][0]
        from PySide6.QtWidgets import QMessageBox
        reply = QMessageBox.question(
            self, 'Remove Version',
            f'Are you sure you want to remove {vk} from {app_name}?',
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        del versions[vk]
        if cfg.get('default_version') == vk:
            cfg['default_version'] = next(iter(versions.keys()), '')
        save_apps_config(config)
        self._load_versions_table()
        self.versions_status.setText(f'Removed {vk} from {app_name}')
        self.versions_status.setStyleSheet('color: #00c853;')
        self._refresh_launcher()

    def _set_default_version(self):
        items = self.versions_table.selectedItems()
        if not items:
            self.versions_status.setText('Select a row to set the default version')
            self.versions_status.setStyleSheet('color: #ffa726;')
            return
        row = items[0].row()
        app_display = self.versions_table.item(row, 0).text()
        config = load_apps_config()
        app_name = ''
        for k, v in config.items():
            if v.get('display_name', k) == app_display:
                app_name = k
                break
        if not app_name:
            return
        cfg = config[app_name]
        versions = cfg.get('versions', {})
        items_list = []
        for vk, vd in versions.items():
            label = vd.get('label', vk) if isinstance(vd, dict) else vk
            items_list.append((vk, label))
        from PySide6.QtWidgets import QInputDialog
        labels = [f"{vk} — {vl}" for vk, vl in items_list]
        item, ok = QInputDialog.getItem(self, 'Set Default', 'Select default version:', labels, 0, False)
        if not ok:
            return
        idx = labels.index(item)
        vk = items_list[idx][0]
        cfg['default_version'] = vk
        save_apps_config(config)
        self._load_versions_table()
        label = items_list[idx][1]
        self.versions_status.setText(f'Set default to {label} for {app_name}')
        self.versions_status.setStyleSheet('color: #00c853;')
        self._refresh_launcher()

    def _refresh_launcher(self):
        w = self.window()
        if hasattr(w, 'refresh_launcher'):
            w.refresh_launcher()

    def refresh_updates_section(self):
        from settings import get_setting
        self.upd_version_label.setText(f'Current version: v{APP_VERSION}')
        last = get_setting('update_last_check') or ''
        known = get_setting('update_last_known_version') or ''
        if last:
            when = last.replace('T', ' ')[:16]
            text = f'Last checked: {when}'
            if known:
                text += f' — latest known: v{known}'
            self.upd_last_label.setText(text)
        self.upd_auto_check.blockSignals(True)
        self.upd_auto_check.setChecked(bool(get_setting('update_auto_check', True)))
        self.upd_auto_check.blockSignals(False)
        channel = get_setting('update_channel') or ''
        if self.upd_channel_input.text().strip() != channel.strip():
            self.upd_channel_input.setText(channel)
        w = self.window()
        info = getattr(w, '_last_update_info', None)
        if info is None:
            self.upd_status.setText('')
            self.upd_status.setStyleSheet('')
        elif info.is_newer:
            self.upd_status.setText(
                f'Version {info.version} is available — press '
                f'"Check for Updates" to install it.')
            self.upd_status.setStyleSheet('color: #00c853;')
        else:
            self.upd_status.setText(
                f'Up to date (latest release: {info.version}).')
            self.upd_status.setStyleSheet('color: #00c853;')

    def _toggle_auto_check(self, checked):
        from settings import set_setting
        set_setting('update_auto_check', bool(checked))

    def _save_update_channel(self):
        from settings import set_setting
        channel = self.upd_channel_input.text().strip()
        set_setting('update_channel', channel)
        if channel:
            self.upd_status.setText(f'Update channel saved: {channel}')
        else:
            self.upd_status.setText('Update channel cleared — using GitHub releases.')
        self.upd_status.setStyleSheet('color: #00c853;')

    def _check_updates_now(self):
        w = self.window()
        if hasattr(w, 'check_for_updates'):
            w.check_for_updates(manual=True)

    def _load_husk_path(self):
        from settings import get_setting, find_husk
        configured = get_setting('husk_path')
        if configured:
            self.husk_path_input.setText(configured)
        detected = find_husk()
        if configured:
            if configured == detected:
                self.husk_status.setText(f'OK: {detected}')
                self.husk_status.setStyleSheet('color: #00c853;')
            else:
                self.husk_status.setText(f'Saved: {configured}\nAuto-detected: {detected}')
                self.husk_status.setStyleSheet('')
        elif detected:
            self.husk_path_input.setText(detected)
            self.husk_status.setText(f'Auto-detected: {detected}')
            self.husk_status.setStyleSheet('color: #00c853;')
        else:
            self.husk_status.setText('husk not found. Install Houdini or set the path manually.')
            self.husk_status.setStyleSheet('color: #ff6b6b;')

    def _browse_husk(self):
        from PySide6.QtWidgets import QFileDialog
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select husk Binary', '',
            'All Files (*)' if platform.system() != 'Windows' else 'husk (*.exe);;All Files (*)'
        )
        if path:
            self.husk_path_input.setText(path)

    def _detect_husk(self):
        from settings import find_husk
        detected = find_husk()
        if detected:
            self.husk_path_input.setText(detected)
            self.husk_status.setText(f'Auto-detected: {detected}')
            self.husk_status.setStyleSheet('color: #00c853;')
        else:
            self.husk_status.setText('Could not auto-detect husk. Check your Houdini installation or HFS environment variable.')
            self.husk_status.setStyleSheet('color: #ff6b6b;')

    def _save_husk_path(self):
        from settings import set_setting
        path = self.husk_path_input.text().strip()
        if path and not Path(path).exists():
            self.husk_status.setText(f'Warning: File not found at {path}')
            self.husk_status.setStyleSheet('color: #ffa726;')
            return
        set_setting('husk_path', path)
        self._load_husk_path()

    def _save_yt_url(self):
        from settings import set_setting
        url = self.yt_url_input.text().strip()
        set_setting('yt_screensaver_url', url)
        if url:
            self.yt_status.setText(f'Saved: {url}')
            self.yt_status.setStyleSheet('color: #00c853;')
        else:
            self.yt_status.setText('URL cleared.')
            self.yt_status.setStyleSheet('')

    def _load_yt_url(self):
        from settings import get_setting
        url = get_setting('yt_screensaver_url', '')
        self.yt_url_input.setText(url)
        if url:
            self.yt_status.setText(f'Current: {url}')
            self.yt_status.setStyleSheet('')
        else:
            self.yt_status.setText('No URL configured.')
            self.yt_status.setStyleSheet('color: #ffa726;')

class UpdateSignals(QObject):
    checked = Signal(object)
    check_error = Signal(str)
    progressed = Signal(str, int, int, str)
    applied = Signal(object)
    failed = Signal(str)


class UpdateController(QObject):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.signals = UpdateSignals()
        self.busy = False
        self.manual = False

    def check(self, manual=False):
        if self.busy:
            return
        self.busy = True
        self.manual = manual

        def run():
            try:
                info = updater.check_for_update(APP_VERSION)
            except Exception as exc:
                self.signals.check_error.emit(str(exc))
                self.busy = False
                return
            updater.record_check(info.version if info else APP_VERSION)
            self.signals.checked.emit(info)
            self.busy = False

        threading.Thread(target=run, daemon=True).start()

    def apply(self, info):
        if self.busy:
            return
        install_root = updater.find_install_root()
        if not install_root:
            self.signals.failed.emit('Install folder could not be determined.')
            return
        self.busy = True

        def progress(phase, done, total, detail):
            self.signals.progressed.emit(phase, done, total, detail)

        def run():
            work = None
            try:
                release_dir, manifest, work = updater.stage_update(
                    info, progress_cb=progress)
                result = updater.apply_release(
                    install_root, release_dir, manifest, exe_mode='auto',
                    progress_cb=progress)
                self.signals.applied.emit(result)
            except Exception as exc:
                self.signals.failed.emit(str(exc))
            finally:
                self.busy = False
                if work:
                    shutil.rmtree(work, ignore_errors=True)

        threading.Thread(target=run, daemon=True).start()


class MainWindow(QMainWindow):
    def __init__(self, project_root, env_vars, apps_config, pipeline_dir):
        super().__init__()
        self.project_root = project_root
        self.env_vars = env_vars
        self.apps_config = apps_config
        self.pipeline_dir = pipeline_dir
        self._last_update_info = None
        self._update_progress = None
        self._update = UpdateController(self)
        self._update.signals.checked.connect(self._on_update_checked)
        self._update.signals.check_error.connect(self._on_update_check_failed)
        self._update.signals.progressed.connect(self._on_update_progress)
        self._update.signals.applied.connect(self._on_update_applied)
        self._update.signals.failed.connect(self._on_update_failed)
        self._build()

    def _build(self):
        self.setWindowTitle(f'MazeHub Pipeline - {self.project_root.name}')
        self.setMinimumSize(960, 640)
        self.resize(1100, 720)

        central = QWidget()
        self.setCentralWidget(central)
        main_layout = QHBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        self.sidebar = QFrame()
        self.sidebar.setFixedWidth(180)
        self.sidebar.setObjectName('sidebar')
        sidebar_layout = QVBoxLayout(self.sidebar)
        sidebar_layout.setContentsMargins(8, 12, 8, 12)
        sidebar_layout.setSpacing(4)

        logo_label = QLabel('MAZEHUB')
        logo_label.setAlignment(Qt.AlignCenter)
        logo_font = QFont()
        logo_font.setPointSize(14)
        logo_font.setBold(True)
        logo_label.setFont(logo_font)
        logo_label.setObjectName('logo')
        sidebar_layout.addWidget(logo_label)

        self.project_combo = QComboBox()
        self.project_combo.setObjectName('projectName')
        self.project_combo.setCursor(Qt.PointingHandCursor)
        self.project_combo.setToolTip('Switch project')
        sidebar_layout.addWidget(self.project_combo)

        sidebar_layout.addSpacing(16)

        self.sidebar_buttons = []
        self.pages = QStackedWidget()

        SIDEBAR_RENDER_IDX = 7
        for i, (label, tooltip) in enumerate(SIDEBAR_ITEMS):
            if label == 'Help':
                sidebar_layout.addStretch()
                sep = QFrame()
                sep.setFrameShape(QFrame.Shape.HLine)
                sep.setStyleSheet('color: #444; margin: 4px 12px;')
                sidebar_layout.addWidget(sep)
            btn = SidebarButton(label, tooltip)
            btn.clicked.connect(lambda checked, idx=i: self._switch_page(idx))
            self.sidebar_buttons.append(btn)
            sidebar_layout.addWidget(btn)

            if i == SIDEBAR_RENDER_IDX:
                sep = QFrame()
                sep.setFrameShape(QFrame.Shape.HLine)
                sep.setStyleSheet('color: #444; margin: 4px 12px;')
                sidebar_layout.addWidget(sep)

        self._create_pages()
        self._apply_project_features()
        self._sync_project_combo()
        self.project_combo.activated.connect(self._on_project_combo)

        main_layout.addWidget(self.sidebar)
        main_layout.addWidget(self.pages, 1)

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage(f'Project Root: {self.project_root}')

        version_label = QLabel(f'v{APP_VERSION}')
        version_label.setStyleSheet('color: #888; padding-right: 8px;')
        version_label.setCursor(Qt.PointingHandCursor)
        version_label.setToolTip('Check for updates in Settings → Updates')
        self.status_bar.addPermanentWidget(version_label)
        self.version_label = version_label

        self.sidebar_buttons[0].setChecked(True)

    def _create_pages(self):
        page_classes = [DashboardPage, LaunchAppsPage, ShotExplorerPage,
                        LightRigsPage, AssetExplorerPage, ProductionPage,
                        RenderPage, PreviewPage, ProjectsPage,
                        EnvVarsPage, SettingsPage, LogPage, HelpPage]
        page_args = [
            (self.project_root, self.env_vars, self.apps_config, self.pipeline_dir),
            (self.apps_config, self.pipeline_dir, self.project_root),
            (self.project_root, self.apps_config, self.pipeline_dir),
            (self.project_root, self.apps_config, self.pipeline_dir),
            (self.project_root, self.apps_config, self.pipeline_dir),
            (self.project_root, self.pipeline_dir),
            (self.project_root, self.pipeline_dir, self.apps_config),
            (self.project_root, self.pipeline_dir, self.apps_config),
            (self.project_root,),
            (self.env_vars,),
            (self.project_root,),
            (),
            (),
        ]

        while self.pages.count():
            page = self.pages.widget(0)
            self.pages.removeWidget(page)
            page.deleteLater()

        for i, (label, _tooltip) in enumerate(SIDEBAR_ITEMS):
            page = page_classes[i](*page_args[i])
            self.pages.addWidget(page)
            if label == 'Launch Apps':
                self._launch_page = page
            if label == 'Settings':
                self._settings_page = page

    # Sidebar tab -> structure feature it needs.
    FEATURE_TABS = {
        'Shot Explorer': 'shots',
        'Asset Explorer': 'assets',
        'Light Rigs': 'lightrigs',
        'Production': 'production_tracking',
        'Render': 'shots',
    }

    def _apply_project_features(self):
        structure = get_project_structure(self.project_root)
        for i, (label, _tooltip) in enumerate(SIDEBAR_ITEMS):
            feature = self.FEATURE_TABS.get(label)
            if feature == 'production_tracking':
                self.sidebar_buttons[i].setVisible(structure['production_tracking'])
            elif feature:
                self.sidebar_buttons[i].setVisible(structure['features'][feature])
        if self.sidebar_buttons[self.pages.currentIndex()].isHidden():
            self._switch_page(0)

    def reload_project_pages(self):
        """Rebuild pages after the active project's structure changed."""
        idx = self.pages.currentIndex()
        self._create_pages()
        self._apply_project_features()
        self._switch_page(idx if not self.sidebar_buttons[idx].isHidden() else 0)
        self.show_status('Project structure updated')

    def _sync_project_combo(self):
        from settings import list_projects
        current = str(self.project_root)
        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        current_row = -1
        for p in list_projects():
            self.project_combo.addItem(p['name'], p['root'])
            if Path(p['root']).resolve() == self.project_root.resolve():
                current_row = self.project_combo.count() - 1
        if current_row < 0:
            self.project_combo.insertItem(0, self.project_root.name, current)
            current_row = 0
        self.project_combo.insertSeparator(self.project_combo.count())
        self.project_combo.addItem('Manage projects…')
        self.project_combo.setCurrentIndex(current_row)
        self.project_combo.setToolTip(str(self.project_root))
        self.project_combo.blockSignals(False)

    def _on_project_combo(self, index):
        if index == self.project_combo.count() - 1:
            self._sync_project_combo()
            for i, (label, _tooltip) in enumerate(SIDEBAR_ITEMS):
                if label == 'Projects':
                    self._switch_page(i)
                    break
            return
        root = self.project_combo.itemData(index)
        if root:
            self.switch_project(root)
        self._sync_project_combo()

    def _running_page_threads(self):
        running = []
        for i in range(self.pages.count()):
            page = self.pages.widget(i)
            if page is None:
                continue
            for value in vars(page).values():
                if isinstance(value, _PageScanWorker):
                    continue
                if isinstance(value, QThread) and value.isRunning():
                    running.append(value)
        return running

    def switch_project(self, root):
        from settings import session_path, stale_copy, locate_project
        wanted = str(root)
        root = Path(session_path(wanted)).expanduser()
        if not root.is_dir():
            found = locate_project(wanted)
            if found is None:
                expected = stale_copy(wanted)
                if expected:
                    QMessageBox.warning(self, 'Project Not Synced Here',
                                        _stale_copy_message(wanted, expected))
                else:
                    QMessageBox.warning(self, 'Project Not Found',
                                        f"Can't reach the project folder:\n{root}")
                return False
            root = found
        try:
            root = root.resolve()
        except OSError:
            pass
        if root == self.project_root.resolve():
            return True
        if self._update.busy:
            QMessageBox.warning(
                self, 'Update in Progress',
                'Wait for the update to finish before switching projects.')
            return False
        if self._running_page_threads():
            QMessageBox.warning(
                self, 'Busy',
                'Wait for the current application launch or render to '
                'finish before switching projects.')
            return False

        from settings import set_active_project
        set_active_project(str(root))
        self.project_root = root
        self.pipeline_dir = find_pipeline_dir()
        self.env_vars = setup_environment(self.project_root, self.pipeline_dir)
        if str(self.project_root) not in sys.path:
            sys.path.insert(0, str(self.project_root))

        idx = self.pages.currentIndex()
        self._create_pages()
        self._apply_project_features()
        self._switch_page(idx if not self.sidebar_buttons[idx].isHidden() else 0)
        self.setWindowTitle(f'MazeHub Pipeline - {self.project_root.name}')
        self.status_bar.showMessage(f'Project Root: {self.project_root}')
        self._sync_project_combo()
        self.show_status(f'Switched to project: {self.project_root.name}')
        return True

    def _switch_page(self, idx):
        self.pages.setCurrentIndex(idx)
        for i, btn in enumerate(self.sidebar_buttons):
            btn.setChecked(i == idx)
        page = self.pages.currentWidget()
        if hasattr(page, 'refresh_async'):
            page.refresh_async()
        elif hasattr(page, '_refresh'):
            page._refresh()

    def show_status(self, message, ok=True):
        if ok:
            self.status_bar.showMessage(message, 5000)
        else:
            self.status_bar.showMessage(f'ERROR: {message}', 8000)

    def refresh_launcher(self):
        if hasattr(self, '_launch_page'):
            self._launch_page._rebuild_buttons()

    def check_for_updates(self, manual=False):
        if not manual:
            if not getattr(sys, 'frozen', False):
                return
            if not updater.get_pref('update_auto_check', True):
                return
        if self._update.busy:
            return
        self._last_update_info = None
        if manual and hasattr(self, '_settings_page'):
            self._settings_page.upd_status.setText('Checking for updates…')
            self._settings_page.upd_status.setStyleSheet('')
        self._update.check(manual=manual)

    def _on_update_checked(self, info):
        self._last_update_info = info
        if hasattr(self, '_settings_page'):
            self._settings_page.refresh_updates_section()
        if info is None:
            if self._update.manual:
                box = QMessageBox(self)
                box.setIcon(QMessageBox.Icon.Information)
                box.setWindowTitle('Updates')
                box.setText(
                    'No published release with an update package was found.\n\n'
                    'Releases are created automatically when a new version '
                    'is published. Check Settings → Updates to change the '
                    'update channel.'
                )
                box.exec()
            return
        if not info.is_newer:
            if self._update.manual:
                QMessageBox.information(
                    self, 'Updates',
                    f'MazeHub is up to date.\n\nCurrent version: v{APP_VERSION}')
            return
        skipped = str(updater.get_pref('update_skipped_version') or '')
        if not self._update.manual and skipped == info.version:
            return
        self.version_label.setText(f'v{APP_VERSION} → {info.version} available')
        self.version_label.setStyleSheet('color: #00c853; padding-right: 8px;')
        self.version_label.setToolTip(
            f'MazeHub {info.version} is available — click Settings → Updates')
        self._prompt_update(info)

    def _prompt_update(self, info):
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle('Update Available')
        text = (
            f'A new version of MazeHub is available.\n\n'
            f'Current: v{APP_VERSION}\n'
            f'Latest: v{info.version}'
        )
        notes = (info.notes or '').strip()
        if notes:
            text += f'\n\n{notes[:600]}'
        text += '\n\nYour local settings and file changes are preserved.'
        box.setText(text)
        btn_now = box.addButton('Update && Restart', QMessageBox.ButtonRole.AcceptRole)
        btn_later = box.addButton('Remind Me Later', QMessageBox.ButtonRole.RejectRole)
        box.addButton('Skip This Version', QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(btn_later)
        box.exec()
        clicked = box.clickedButton()
        if clicked == btn_now:
            self._begin_update(info)
        elif clicked is not None and 'Skip' in clicked.text():
            updater.set_pref('update_skipped_version', info.version)

    def _begin_update(self, info):
        self._update_progress = QProgressDialog(
            'Downloading update…', '', 0, 0, self)
        self._update_progress.setWindowTitle('Updating MazeHub')
        self._update_progress.setWindowModality(Qt.WindowModal)
        self._update_progress.setCancelButton(None)
        self._update_range_key = None
        self._update_dl_start = None
        self._update_progress.show()
        self._update.apply(info)

    def _on_update_progress(self, phase, done, total, detail):
        pd = self._update_progress
        if pd is None:
            return
        indeterminate = (
            phase in ('verify', 'prepare', 'exe', 'finalize')
            or total <= 0
        )
        key = (phase, 0) if indeterminate else (phase, total)
        if getattr(self, '_update_range_key', None) != key:
            pd.setRange(0, 0 if indeterminate else total)
            self._update_range_key = key
        if not indeterminate:
            pd.setValue(min(done, max(total, 0)))
        detail = detail or ''
        if len(detail) > 60:
            detail = '…' + detail[-59:]
        if phase == 'download':
            now = time.monotonic()
            if getattr(self, '_update_dl_start', None) is None:
                self._update_dl_start = now
            elapsed = max(now - self._update_dl_start, 0.001)
            timing = f'{int(elapsed)}s'
            if elapsed >= 1.5:
                rate = done / elapsed
                if rate >= 1048576:
                    timing += f', {rate / 1048576:.1f} MB/s'
                else:
                    timing += f', {rate / 1024:.0f} KB/s'
            if total >= 1048576:
                text = (f'Downloading update… '
                        f'{done // 1048576} / {total // 1048576} MB '
                        f'({timing})')
            elif total > 0:
                text = (f'Downloading update… '
                        f'{done // 1024} / {total // 1024} KB ({timing})')
            else:
                text = f'Downloading update… {done // 1048576} MB ({timing})'
        elif phase == 'verify':
            text = 'Verifying download…'
        elif phase == 'extract':
            text = f'Extracting… {done} / {total} files'
        elif phase == 'verify_files':
            text = f'Verifying files… {done} / {total}'
        elif phase == 'prepare':
            text = 'Preparing update…'
        elif phase == 'apply':
            text = f'Applying update… {done} / {total} files'
        elif phase == 'cleanup':
            text = f'Removing obsolete files… {done} / {total}'
        elif phase == 'exe':
            text = 'Updating executable…'
        elif phase == 'finalize':
            text = 'Finalizing update…'
        else:
            text = 'Updating…'
        if detail:
            text += f' — {detail}'
        pd.setLabelText(text)

    def _on_update_applied(self, result):
        if self._update_progress is not None:
            self._update_progress.close()
            self._update_progress = None
        install_root = updater.find_install_root()
        if result.exe_action == 'failed':
            QMessageBox.warning(
                self, 'Update',
                'Update applied with errors:\n\n'
                f'{result.summary()}\n\n'
                'Close any programs using pipeline files and try again.'
            )
            return
        if result.failed:
            QMessageBox.warning(
                self, 'Update',
                'Update applied with errors:\n\n'
                f'{result.summary()}\n\n'
                'MazeHub will restart to finish the update. Close any '
                'programs using pipeline files if problems persist.'
            )
        if result.exe_action == 'staged':
            try:
                helper = updater.write_update_helper(
                    install_root, result.staged_exe, os.getpid())
                updater.spawn_update_helper(helper)
            except Exception as exc:
                QMessageBox.warning(
                    self, 'Update',
                    f'Update files were applied but the restart helper '
                    f'could not start:\n{exc}\n\nRestart MazeHub manually.'
                )
                return
            QApplication.quit()
            return
        updater.relaunch()
        QApplication.quit()

    def _on_update_check_failed(self, message):
        if hasattr(self, '_settings_page'):
            self._settings_page.upd_status.setText(
                f'Update check failed: {message}')
            self._settings_page.upd_status.setStyleSheet('color: #ff6b6b;')
        if self._update.manual:
            QMessageBox.warning(
                self, 'Updates',
                f'Could not check for updates:\n\n{message}\n\n'
                'Check your internet connection or the update channel '
                'in Settings → Updates. If the message mentions an SSL '
                'certificate, check the system clock or ask IT about '
                'TLS-inspecting proxies.'
            )

    def _on_update_failed(self, message):
        if self._update_progress is not None:
            self._update_progress.close()
            self._update_progress = None
        if hasattr(self, '_settings_page'):
            self._settings_page.upd_status.setText(f'Update failed: {message}')
            self._settings_page.upd_status.setStyleSheet('color: #ff6b6b;')
        QMessageBox.warning(
            self, 'Update Failed',
            f'Could not complete the update:\n\n{message}'
        )

    def show_pending_update_report(self):
        install_root = updater.find_install_root()
        if not install_root:
            return
        mismatch = ''
        installed = updater.load_installed(install_root)
        if installed:
            inst_ver = str(installed.get('version') or '')
            if (inst_ver and updater.semver_key(inst_ver)
                    > updater.semver_key(APP_VERSION)):
                if updater.exe_drift(install_root):
                    mismatch = (
                        f'v{inst_ver} was downloaded but MazeHub is still '
                        f'running v{APP_VERSION}.\n\n'
                        'MazeHub.exe could not be replaced — the file was '
                        'locked, most likely by antivirus or sync software. '
                        'Check that MazeHub.exe was not quarantined, then '
                        'run the update again from Settings → Updates.\n\n'
                        'If it keeps failing, add an antivirus exclusion for '
                        'MazeHub.exe or move the install folder somewhere '
                        'else. The last swap attempt is logged in '
                        '%LOCALAPPDATA%\\MazeHub\\update_helper.log.'
                    )
                else:
                    mismatch = (
                        f'Installed files are v{inst_ver} but MazeHub is running '
                        f'v{APP_VERSION}.\n\n'
                        'The last update did not fully apply. Close all MazeHub '
                        'windows and any programs using pipeline files, then '
                        'start MazeHub again.\n\n'
                        'If it still shows the old version, extract the release '
                        'zip over your install folder (keep mazehub\\apps.json), '
                        'or delete the file .update\\installed_manifest.json in '
                        'your install folder and update once more.'
                    )
        report = updater.pop_report(install_root)
        if not report and not mismatch:
            return
        if mismatch:
            QMessageBox.warning(self, 'Update Incomplete', mismatch)
        if report:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Information)
            box.setWindowTitle('Update Applied')
            box.setText(updater.summary_from_report(report))
            box.exec()


def _load_styles(app, styles_dir):
    qss_path = Path(styles_dir) / 'styles.qss'
    if qss_path.exists():
        with open(qss_path) as f:
            app.setStyleSheet(f.read())
    else:
        fallback = '''
            QMainWindow { background-color: #1a1a2e; }
            QLabel { color: #e0e0e8; }
            QPushButton {
                background-color: #0f3460; color: #e0e0e8;
                border: none; border-radius: 6px; padding: 8px 16px;
            }
            QPushButton:hover { background-color: #1a5276; }
        '''
        app.setStyleSheet(fallback)


def _first_run_add_project():
    while True:
        box = QMessageBox()
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle('MazeHub')
        box.setText(
            'No project is configured for this MazeHub install yet.\n\n'
            'Add an existing project folder or create a new one to get started.'
        )
        add_btn = box.addButton('Add Existing Folder…', QMessageBox.AcceptRole)
        create_btn = box.addButton('Create New Project…', QMessageBox.AcceptRole)
        box.addButton('Quit', QMessageBox.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked == create_btn:
            target = _startup_create_project()
        elif clicked == add_btn:
            target = _startup_add_existing_project()
        else:
            return None
        if target:
            return target


def _startup_create_project():
    target, error = prompt_create_project(None, Path.home())
    if error:
        QMessageBox.warning(None, 'MazeHub', error)
    if not target:
        return None
    from settings import set_active_project
    set_active_project(str(target.resolve()))
    return target.resolve()


def _stale_copy_message(root, expected):
    name = re.split(r'[\\/]', str(root).rstrip('\\/'))[-1]
    return (f"{name} isn't in your OneDrive on this login yet:\n"
            f'{expected}\n\n'
            f'The copy at\n{root}\nis left over from an old Windows profile or '
            "OneDrive folder and no longer syncs, so MazeHub won't open it. "
            'Wait for OneDrive to finish syncing, or sync the library again, then retry.')


def _startup_add_existing_project():
    from PySide6.QtWidgets import QFileDialog
    path = QFileDialog.getExistingDirectory(
        None, 'Select MazeHub project folder', str(Path.home()))
    if not path:
        return None
    candidate = Path(path).expanduser()
    if not candidate.is_dir():
        QMessageBox.warning(None, 'MazeHub', f'Not a directory: {candidate}')
        return None
    from settings import add_project, set_active_project, stale_copy
    expected = stale_copy(str(candidate))
    if expected:
        QMessageBox.warning(None, 'MazeHub', _stale_copy_message(candidate, expected))
        return None
    add_project(candidate)
    set_active_project(str(candidate.resolve()))
    return candidate.resolve()


def _unreachable_projects_dialog(projects):
    """Projects are registered but none could be reached (drive not connected,
    or paths from another computer). Returns a project Path, 'retry' or None."""
    from PySide6.QtWidgets import QListWidget, QListWidgetItem
    from settings import stale_copy
    dlg = QDialog()
    dlg.setWindowTitle('MazeHub')
    dlg.setMinimumWidth(560)
    layout = QVBoxLayout(dlg)
    label = QLabel(
        "MazeHub couldn't reach any of your projects. If they are on a network "
        'or OneDrive folder, check it is connected and press Retry.')
    label.setWordWrap(True)
    layout.addWidget(label)
    project_list = QListWidget()
    for p in projects:
        expected = stale_copy(p['root'])
        if expected:
            item = QListWidgetItem(
                f"{p['name']}  —  {expected}  (not synced to this profile yet)")
        else:
            item = QListWidgetItem(f"{p['name']}  —  {p['root']}")
        item.setData(Qt.UserRole, p['root'])
        project_list.addItem(item)
    project_list.setCurrentRow(0)
    layout.addWidget(project_list)
    buttons = QHBoxLayout()
    choice = {}

    def pick(value):
        choice['value'] = value
        dlg.accept()

    for text, value in (('Retry', 'retry'), ('Open Selected', 'open'),
                        ('Add Existing Folder…', 'add'), ('Create New Project…', 'create')):
        btn = QPushButton(text)
        btn.clicked.connect(lambda _checked=False, v=value: pick(v))
        buttons.addWidget(btn)
    buttons.addStretch()
    quit_btn = QPushButton('Quit')
    quit_btn.clicked.connect(dlg.reject)
    buttons.addWidget(quit_btn)
    layout.addLayout(buttons)
    project_list.itemDoubleClicked.connect(lambda _item: pick('open'))

    if dlg.exec() != QDialog.Accepted:
        return None
    value = choice.get('value')
    if value == 'open':
        item = project_list.currentItem()
        wanted = item.data(Qt.UserRole) if item else None
        from settings import locate_project, set_active_project
        root = locate_project(wanted) if wanted else None
        if root is None:
            expected = stale_copy(wanted) if wanted else None
            QMessageBox.warning(None, 'MazeHub', _stale_copy_message(wanted, expected)
                                if expected else f"Still can't reach:\n{wanted}")
            return 'retry'
        set_active_project(str(root))
        return root
    if value == 'add':
        return _startup_add_existing_project() or 'retry'
    if value == 'create':
        return _startup_create_project() or 'retry'
    return 'retry'


def _choose_startup_project():
    """Shown when no project could be opened automatically."""
    from settings import list_projects, resolve_project_root, RegistryUnreadable, PROJECTS_PATH
    while True:
        try:
            projects = list_projects(strict=True)
        except RegistryUnreadable as e:
            # Offering "add a project" here would overwrite the whole list.
            box = QMessageBox()
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle('MazeHub')
            box.setText(
                f"MazeHub couldn't read its project list:\n{PROJECTS_PATH}\n\n"
                'It may be locked by OneDrive or another computer, or still syncing. '
                'Your projects have not been removed.')
            box.setDetailedText(str(e))
            retry_btn = box.addButton('Retry', QMessageBox.AcceptRole)
            box.addButton('Quit', QMessageBox.RejectRole)
            box.exec()
            if box.clickedButton() != retry_btn:
                return None
        else:
            if not projects:
                return _first_run_add_project()
            result = _unreachable_projects_dialog(projects)
            if result != 'retry':
                return result
        try:
            root = resolve_project_root()
        except RegistryUnreadable:
            root = None
        if root:
            return root


def main():
    app_dir = _app_dir()

    app = QApplication(sys.argv)
    app.setFont(QFont('Segoe UI', 10))
    icon_path = os.path.join(app_dir, 'icon.png')
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))
    _load_styles(app, app_dir)

    log_stream = get_log_stream()
    sys.stdout = log_stream
    sys.stderr = log_stream

    from settings import RegistryUnreadable
    try:
        project_root = find_project_root()
    except RegistryUnreadable as e:
        print(f'[startup] {e}')
        project_root = None
    if project_root is None:
        project_root = _choose_startup_project()
        if project_root is None:
            return

    pipeline_dir = find_pipeline_dir()
    env_vars = setup_environment(project_root, pipeline_dir)
    apps_config = load_apps_config()

    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

    window = MainWindow(project_root, env_vars, apps_config, pipeline_dir)
    window.show()

    if getattr(sys, 'frozen', False):
        QTimer.singleShot(1200, window.show_pending_update_report)
        QTimer.singleShot(3500, lambda: window.check_for_updates(manual=False))

    sys.exit(app.exec())


if __name__ == '__main__':
    main()
