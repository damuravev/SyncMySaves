from __future__ import annotations

import io
import logging
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from core.logger import setup_logging
from sync_my_saves import main


class LoggingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.addCleanup(self.close_handlers)
        output = patch('sys.stderr', io.StringIO())
        output.start()
        self.addCleanup(output.stop)

    def close_handlers(self):
        logger = logging.getLogger('syncmysaves')
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            handler.close()

    def setup_logger(self, **overrides):
        settings = dict(directory=self.root, level='INFO', max_bytes=1048576,
                        backup_count=5, retention_days=14)
        settings.update(overrides)
        return setup_logging(**settings)

    def logfile(self, name, days=0):
        file = self.root / name
        file.write_text('прежняя запись\n', encoding='utf-8')
        stamp = time.time() - days * 86400
        os.utime(file, (stamp, stamp))
        return file

    def test_expired_native_logs_are_removed_and_fresh_logs_survive(self):
        old = self.logfile('syncmysaves.log', 15)
        expired = self.logfile('syncmysaves.log.2', 15)
        fresh = self.logfile('syncmysaves.log.1', 13)
        self.setup_logger().info('Новая запись')
        self.assertNotIn('прежняя запись', old.read_text(encoding='utf-8'))
        self.assertFalse(expired.exists())
        self.assertTrue(fresh.exists())

    def test_only_exact_log_names_are_managed(self):
        names = ('syncmysaves.log.notes', 'syncmysaves.log.0', 'syncmysaves.log.01',
                 'syncmysaves.log.1.bak', 'syncmysaves.logger', 'savesync.log', 'savesync.log.1')
        files = [self.logfile(name, 365) for name in names]
        (self.root / 'syncmysaves.log.3').mkdir()
        self.setup_logger()
        self.assertTrue(all(file.exists() for file in files))
        self.assertTrue((self.root / 'syncmysaves.log.3').is_dir())

    def test_rotation_obeys_size_and_count(self):
        logger = self.setup_logger(max_bytes=300, backup_count=2)
        for number in range(40):
            logger.info('Запись %s %s', number, 'x' * 100)
        files = sorted(self.root.glob('syncmysaves.log*'))
        self.assertEqual([file.name for file in files],
                         ['syncmysaves.log', 'syncmysaves.log.1', 'syncmysaves.log.2'])
        self.assertTrue(all(file.stat().st_size < 300 for file in files))

    def test_reconfiguration_closes_handles_before_cleanup_and_applies_settings(self):
        logger = self.setup_logger()
        handler = logger.handlers[0]
        stream = handler.stream
        file = self.root / 'syncmysaves.log'
        stamp = time.time() - 31 * 86400
        os.utime(file, (stamp, stamp))
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == file:
                self.assertTrue(stream.closed)  # Windows forbids unlinking an open log.
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', unlink):
            same = self.setup_logger(level='DEBUG', max_bytes=400, backup_count=2, retention_days=7)
        self.assertIs(same, logger)
        self.assertIsNone(handler.stream)
        self.assertEqual(logger.level, logging.DEBUG)
        self.assertEqual(logger.handlers[0].maxBytes, 400)
        self.assertEqual(logger.handlers[0].backupCount, 2)
        self.assertEqual(len(logger.handlers), 2)
        logger.debug('Настройки применены')
        self.assertIn('Настройки применены', file.read_text(encoding='utf-8'))

    def test_decreasing_count_removes_surplus_rotations_immediately(self):
        for number in range(1, 8):
            self.logfile(f'syncmysaves.log.{number}')
        self.setup_logger(backup_count=2)
        self.assertTrue((self.root / 'syncmysaves.log.2').exists())
        self.assertFalse((self.root / 'syncmysaves.log.3').exists())
        self.assertFalse((self.root / 'syncmysaves.log.7').exists())

    def test_access_error_during_cleanup_keeps_log_and_logging_works(self):
        old = self.logfile('syncmysaves.log.1', 365)
        real_unlink = Path.unlink

        def unlink(path, *args, **kwargs):
            if path == old:
                raise PermissionError('Файл занят')
            return real_unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', unlink):
            logger = self.setup_logger()
        self.assertTrue(old.exists())
        logger.info('Журнал доступен')
        self.assertIn('Журнал доступен', (self.root / 'syncmysaves.log').read_text(encoding='utf-8'))

    def test_log_symlink_is_rejected_without_touching_target(self):
        target = self.logfile('outside.txt', 365)
        link = self.root / 'syncmysaves.log.1'
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest('Создание символических ссылок недоступно')
        before = target.read_bytes()
        with self.assertRaisesRegex(ValueError, 'не должен быть ссылкой'):
            self.setup_logger()
        self.assertEqual(target.read_bytes(), before)
        self.assertTrue(link.is_symlink())

    def test_dry_run_writes_diagnostics_and_manages_logs_without_removing_data(self):
        shared = self.root / 'shared'
        shared.mkdir()
        config = self.root / 'config.yaml'
        device = self.root / 'device.yaml'
        config.write_text('games: {}\n', encoding='utf-8')
        device.write_text('runtime: {platform: windows}\nstorage: {mode: local}\n'
                          f"paths: {{local_sync_root: '{shared}'}}\n"
                          f"logging: {{directory: '{self.root}'}}\ngames: {{}}\n", encoding='utf-8')
        old = self.logfile('syncmysaves.log.1', 365)
        with patch('sys.argv', ['run', '--config', str(config), '--dry-run']), \
                patch('sys.stdout', io.StringIO()):
            self.assertEqual(main(), 0)
        self.assertFalse(old.exists())
        self.assertIn('Пробный запуск', (self.root / 'syncmysaves.log').read_text(encoding='utf-8'))

    def test_downloaded_logging_policy_is_applied_in_current_run(self):
        shared = self.root / 'shared/.syncmysaves'
        shared.mkdir(parents=True)
        config = self.root / 'config.yaml'
        config.write_text('config_sync: {enabled: true}\ngames: {}\n', encoding='utf-8')
        (self.root / 'device.yaml').write_text(
            'runtime: {platform: windows}\nstorage: {mode: local}\n'
            f"paths: {{local_sync_root: '{shared.parent}'}}\n"
            f"logging: {{directory: '{self.root}'}}\ngames: {{}}\n", encoding='utf-8')
        (shared / 'config.yaml').write_text('config_sync: {enabled: true}\ngames: {}\n'
                                          'logging: {level: DEBUG, max_bytes: 400, backup_count: 2, retention_days: 7}\n', encoding='utf-8')
        os.utime(config, (0, 0))
        with patch('sys.argv', ['run', '--config', str(config), '--config-sync-only']), \
                patch('sys.stdout', io.StringIO()):
            self.assertEqual(main(), 0)
        logger = logging.getLogger('syncmysaves')
        self.assertEqual(logger.level, logging.DEBUG)
        self.assertEqual(logger.handlers[0].maxBytes, 400)
        self.assertEqual(logger.handlers[0].backupCount, 2)
