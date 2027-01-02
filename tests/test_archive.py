import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from research_app import archive
from research_app import library_host, library_projects, library_transfer
from streamlit.testing.v1 import AppTest


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {"RESEARCH_ARCHIVE_DIR": str(Path(self.tmp.name) / 'archives'),
                                          "RESEARCH_DATA_DIR": str(Path(self.tmp.name) / 'data')})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.pid = "a" * 32

    def create_archive(self):
        path = Path(self.tmp.name) / 'archive'
        with archive.bind(self.pid, str(path)):
            pass
        return path

    def test_project_identity_and_existing_names(self):
        path = Path(self.tmp.name) / 'existing'
        path.mkdir()
        (path / 'original.txt').write_text('unchanged', encoding='utf-8')
        with archive.bind(self.pid, str(path)):
            pass
        self.assertEqual(archive.lookup(self.pid), path)
        self.assertEqual((path / 'original.txt').read_text(encoding='utf-8'), 'unchanged')
        self.assertEqual(set(archive.CATEGORIES), {p.name for p in path.iterdir() if p.is_dir()})
        with self.assertRaises(ValueError):
            with archive.bind('b' * 32, str(path)):
                pass
        self.assertIsNone(archive.lookup('b' * 32))

    def test_invalid_path_and_rollback(self):
        for path in ('relative', str(Path(self.tmp.name).anchor)):
            with self.assertRaises(ValueError):
                with archive.bind(self.pid, path):
                    pass
        path = Path(self.tmp.name) / 'existing'
        path.mkdir()
        (path / '视频').write_text('original', encoding='utf-8')
        with self.assertRaises(ValueError):
            with archive.bind(self.pid, str(path)):
                pass
        self.assertEqual((path / '视频').read_text(encoding='utf-8'), 'original')
        self.assertFalse((path / archive.MARKER).exists())
        self.assertIsNone(archive.lookup(self.pid))

    def test_rejects_application_data_and_project_directories(self):
        data = Path(self.tmp.name) / 'data'
        project_folder = data / 'unified' / 'projects' / self.pid
        for path in (data, project_folder, project_folder / 'originals', data / 'unified' / '.intake' / 'batch'):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, '应用数据目录'):
                with archive.bind(self.pid, str(path)):
                    pass
            self.assertIsNone(archive.lookup(self.pid))
        self.assertFalse(project_folder.exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows drive types')
    def test_rejects_mapped_network_drive(self):
        with patch.object(archive.ctypes.windll.kernel32, 'GetDriveTypeW', return_value=4):
            with self.assertRaisesRegex(ValueError, '网络驱动器'):
                archive.validate_path(str(Path(self.tmp.name) / 'network'))

    def test_rollback_when_project_creation_fails(self):
        path = Path(self.tmp.name) / 'new'
        with self.assertRaises(ValueError):
            with archive.bind(self.pid, str(path)):
                library_projects.create(Path(self.tmp.name) / 'data' / 'unified', '', 'question', project_id=self.pid)
        self.assertIsNone(archive.lookup(self.pid))
        self.assertFalse(path.exists())

    def test_package_import_does_not_transfer_local_path(self):
        data = Path(self.tmp.name) / 'data'
        root = data / 'unified'
        pid = library_projects.create(root, 'project', 'question')
        folder = Path(self.tmp.name) / 'private-archive'
        with archive.bind(pid, str(folder)):
            pass
        package = library_transfer.read_package(library_transfer.export_package(root))
        self.assertNotIn(str(folder), str(package.rows))
        destination = Path(self.tmp.name) / 'other-computer'
        with patch.dict(os.environ, {'RESEARCH_DATA_DIR': str(destination)}):
            local = destination / 'unified'
            plan = library_transfer.plan_import(local, package)
            self.assertFalse(plan.conflicts)
            library_transfer.import_package(local, plan, {})
            from contextlib import closing
            from research_app import storage
            with closing(storage.open_library(local / 'research.db')) as db:
                self.assertEqual(library_projects.project(db, pid)['name'], 'project')
            self.assertIsNone(archive.lookup(pid))

    def test_windows_names(self):
        for name in ('CON', 'aux.txt', ' x. ', 'a/b', '...'):
            result = archive.safe_name(name)
            self.assertNotIn('/', result)
            self.assertFalse(result.endswith((' ', '.')))
            self.assertNotEqual(result.upper(), 'CON')
        self.assertEqual(archive.safe_name('COM¹.txt'), '_COM¹.txt')

    def test_upload_validation_and_collision(self):
        folder = self.create_archive()
        self.assertEqual(archive.save_file(folder, '文字', 'a.txt', b'a').name, 'a.txt')
        self.assertEqual(archive.save_file(folder, '文字', 'a.txt', b'b').name, 'a (2).txt')
        self.assertEqual((folder / '文字' / 'a.txt').read_bytes(), b'a')
        long_name = 'a' * 180 + '.txt'
        first = archive.save_file(folder, '文字', long_name, b'first')
        second = archive.save_file(folder, '文字', long_name, b'second')
        self.assertEqual(first.suffix, '.txt')
        self.assertEqual(second.suffix, '.txt')
        self.assertNotEqual(first.name, second.name)
        self.assertEqual(first.read_bytes(), b'first')
        for name in ('../a.txt', r'..\a.txt', 'a.mp4'):
            with self.assertRaises(ValueError):
                archive.save_file(folder, '文字', name, b'a')
        with patch.object(archive, 'MAX_BYTES', 1), self.assertRaises(ValueError):
            archive.save_file(folder, '文字', 'b.txt', b'ab')
        for category, ext in [('视频', 'mp4'), ('音频', 'wav'), ('图片', 'heic')]:
            self.assertTrue(archive.save_file(folder, category, 'a.' + ext, b'x').exists())

    def test_links_validate_and_deduplicate(self):
        folder = self.create_archive()
        self.assertEqual(archive.add_links(folder, 'https://a.test\nhttp://b.test\nhttps://a.test'), 2)
        self.assertEqual(archive.add_links(folder, 'https://a.test'), 0)
        with self.assertRaises(ValueError):
            archive.add_links(folder, 'https://c.test\nfile:///x')
        self.assertEqual((folder / '网页链接' / '链接.txt').read_text(encoding='utf-8').splitlines(),
                         ['https://a.test', 'http://b.test'])

    def test_project_page_upload_and_rerun(self):
        data = Path(self.tmp.name) / 'data'
        archives = Path(self.tmp.name) / 'archives'
        with patch.dict(os.environ, {'RESEARCH_DATA_DIR': str(data), 'RESEARCH_ARCHIVE_DIR': str(archives),
                                     'RESEARCH_LOCAL_DEV': '1'}), \
                patch('research_app.chatgpt.check_login', return_value=('fixture', {})), \
                patch('research_app.claude.check_login', return_value=('fixture', {})):
            pid = library_projects.create(data / 'unified', 'old project', 'question')
            ui = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py'))
            ui.session_state['route'] = 'shared-project/' + pid
            ui.run()
            self.assertFalse(ui.exception)
            folder = archives / 'old project'
            self.assertFalse(folder.exists())
            ui.button(key='archive-create-' + pid).click().run()
            self.assertTrue(folder.is_dir())
            uploader = ui.file_uploader(key=f'archive-upload-{pid}-文字')
            uploader.upload('one.txt', b'hello', 'text/plain').run()
            self.assertFalse(ui.exception)
            ui.run()
            self.assertEqual([p.name for p in (folder / '文字').iterdir()], ['one.txt'])
            uploader = ui.file_uploader(key=f'archive-upload-{pid}-文字')
            uploader.upload('wrong.mp4', b'wrong', 'video/mp4').run()
            self.assertTrue(any('格式不属于' in e.value for e in ui.error))
            self.assertFalse((folder / '文字' / 'wrong.mp4').exists())
            for category, name in [('视频', 'film.mp4'), ('音频', 'sound.mp3'), ('图片', 'image.png')]:
                ui.file_uploader(key=f'archive-upload-{pid}-{category}').upload(
                    name, b'example', 'application/octet-stream').run()
                self.assertFalse(ui.exception)
                self.assertEqual((folder / category / name).read_bytes(), b'example')

    def test_online_project_has_no_archive(self):
        archives = Path(self.tmp.name) / 'archives'
        with patch.dict(os.environ, {'RESEARCH_ARCHIVE_DIR': str(archives), 'RESEARCH_LOCAL_DEV': '0'}):
            workspace = library_host.TemporaryWorkspace()
            self.addCleanup(workspace.close)
            pid = library_projects.create(workspace.root, 'online project', 'question')
            ui = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py'))
            ui.session_state['temporary-workspace'] = workspace
            ui.session_state['route'] = 'shared-project/' + pid
            ui.run()
            self.assertFalse(ui.exception)
            self.assertFalse(archives.exists())
            self.assertFalse(any(e.label == '原始资料分类文件夹' for e in ui.expander))

    def test_new_project_default_and_custom_path(self):
        data = Path(self.tmp.name) / 'data'
        archives = Path(self.tmp.name) / 'archives'
        with patch.dict(os.environ, {'RESEARCH_DATA_DIR': str(data), 'RESEARCH_ARCHIVE_DIR': str(archives),
                                     'RESEARCH_LOCAL_DEV': '1'}), \
                patch('research_app.chatgpt.check_login', return_value=('fixture', {})), \
                patch('research_app.claude.check_login', return_value=('fixture', {})):
            ui = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py')).run()
            ui.button(key='nav-new').click().run()
            ui.text_input[0].set_value('one').run()
            path = next(x for x in ui.text_input if x.label == '原始资料文件夹路径')
            self.assertEqual(path.value, str(archives / 'one'))
            custom = Path(self.tmp.name) / 'existing'
            custom.mkdir()
            (custom / 'untouched').write_text('original', encoding='utf-8')
            path.set_value(str(custom)).run()
            self.assertTrue(any('原有文件不动' in c.value for c in ui.caption))
            ui.text_input[0].set_value('two').run()
            self.assertEqual(next(x for x in ui.text_input if x.label == '原始资料文件夹路径').value, str(custom))
            next(x for x in ui.text_area if x.label == '研究问题').set_value('question')
            next(x for x in ui.button if x.label == '创建研究项目').click().run()
            self.assertFalse(ui.exception)
            from contextlib import closing
            from research_app import storage
            with closing(storage.open_library(data / 'unified' / 'research.db')) as db:
                pid = library_projects.list_projects(db)[0]['id']
            self.assertEqual(archive.lookup(pid), custom)
            self.assertEqual((custom / 'untouched').read_text(encoding='utf-8'), 'original')
            with patch.dict(os.environ, {'RESEARCH_DATA_DIR': str(data / 'other-computer')}):
                self.assertIsNone(archive.lookup(pid))

    def test_archive_error_does_not_block_project(self):
        data = Path(self.tmp.name) / 'data'
        with patch.dict(os.environ, {'RESEARCH_DATA_DIR': str(data), 'RESEARCH_LOCAL_DEV': '1'}), \
                patch('research_app.chatgpt.check_login', return_value=('fixture', {})), \
                patch('research_app.claude.check_login', return_value=('fixture', {})):
            pid = library_projects.create(data / 'unified', 'project', 'question')
            folder = Path(self.tmp.name) / 'archive'
            with archive.bind(pid, str(folder)):
                pass
            (folder / archive.MARKER).unlink()
            ui = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py'))
            ui.session_state['route'] = 'shared-project/' + pid
            ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(any('原始资料文件夹不可用' in e.value for e in ui.error))
            self.assertTrue(any(b.label == '1 相关信息' for b in ui.button))

    def test_unreadable_category_does_not_block_project(self):
        data = Path(self.tmp.name) / 'data'
        with patch.dict(os.environ, {'RESEARCH_DATA_DIR': str(data), 'RESEARCH_LOCAL_DEV': '1'}), \
                patch('research_app.chatgpt.check_login', return_value=('fixture', {})), \
                patch('research_app.claude.check_login', return_value=('fixture', {})):
            pid = library_projects.create(data / 'unified', 'project', 'question')
            folder = Path(self.tmp.name) / 'archive'
            with archive.bind(pid, str(folder)):
                pass
            original = Path.iterdir
            def blocked(path):
                if path == folder / '视频':
                    raise PermissionError('unavailable')
                return original(path)
            ui = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py'))
            ui.session_state['route'] = 'shared-project/' + pid
            with patch.object(Path, 'iterdir', blocked):
                ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(any('无法读取视频文件夹' in e.value for e in ui.error))
            self.assertTrue(any(b.label == '1 相关信息' for b in ui.button))

    def test_delete_without_archive_or_when_lookup_fails(self):
        data = Path(self.tmp.name) / 'data'
        archives = Path(self.tmp.name) / 'archives'
        with patch.dict(os.environ, {'RESEARCH_DATA_DIR': str(data), 'RESEARCH_ARCHIVE_DIR': str(archives),
                                     'RESEARCH_LOCAL_DEV': '1'}), \
                patch('research_app.chatgpt.check_login', return_value=('fixture', {})), \
                patch('research_app.claude.check_login', return_value=('fixture', {})):
            for fail_lookup in (False, True):
                pid = library_projects.create(data / 'unified', 'project', 'question')
                ui = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py')).run()
                if fail_lookup:
                    context = patch.object(archive, 'lookup', side_effect=PermissionError('unavailable'))
                else:
                    from contextlib import nullcontext
                    context = nullcontext()
                with context:
                    ui.button(key='shared-delete-' + pid).click().run()
                    self.assertFalse(ui.exception)
                    self.assertFalse(archives.exists())
                    ui.checkbox[0].check().run()
                    next(b for b in ui.button if b.label == '确认删除').click().run()
                    self.assertFalse(ui.exception)
                from contextlib import closing
                from research_app import storage
                with closing(storage.open_library(data / 'unified' / 'research.db')) as db:
                    self.assertNotIn(pid, [row['id'] for row in library_projects.list_projects(db)])

    def test_deleted_project_releases_folder_for_same_named_project(self):
        data = Path(self.tmp.name) / 'data'
        archives = Path(self.tmp.name) / 'archives'
        with patch.dict(os.environ, {'RESEARCH_DATA_DIR': str(data), 'RESEARCH_ARCHIVE_DIR': str(archives),
                                     'RESEARCH_LOCAL_DEV': '1'}), \
                patch('research_app.chatgpt.check_login', return_value=('fixture', {})), \
                patch('research_app.claude.check_login', return_value=('fixture', {})):
            pid = library_projects.create(data / 'unified', 'project', 'question')
            folder = archives / 'project'
            with archive.bind(pid, str(folder)):
                pass
            original = folder / '文字' / 'original.txt'
            original.write_text('keep', encoding='utf-8')
            ui = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py')).run()
            ui.button(key='shared-delete-' + pid).click().run()
            ui.checkbox[0].check().run()
            next(b for b in ui.button if b.label == '确认删除').click().run()
            self.assertFalse(ui.exception)
            self.assertIsNone(archive.lookup(pid))
            self.assertFalse((folder / archive.MARKER).exists())
            self.assertEqual(original.read_text(encoding='utf-8'), 'keep')
            ui.button(key='nav-new').click().run()
            next(x for x in ui.text_input if x.label == '项目名称').set_value('project').run()
            self.assertEqual(next(x for x in ui.text_input if x.label == '原始资料文件夹路径').value, str(folder))
            next(x for x in ui.text_area if x.label == '研究问题').set_value('question')
            next(b for b in ui.button if b.label == '创建研究项目').click().run()
            self.assertFalse(ui.exception)
            self.assertFalse(ui.error)
            self.assertEqual(original.read_text(encoding='utf-8'), 'keep')
            self.assertNotEqual((folder / archive.MARKER).read_text(encoding='utf-8'), pid)

    def test_release_inaccessible_folder_still_removes_mapping(self):
        folder = self.create_archive()
        original = Path.read_text
        def blocked(path, *args, **kwargs):
            if path == folder / archive.MARKER:
                raise PermissionError('unavailable')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_text', blocked), self.assertRaises(PermissionError):
            archive.release(self.pid)
        self.assertIsNone(archive.lookup(self.pid))
        self.assertTrue((folder / archive.MARKER).exists())

    def test_inaccessible_folder_does_not_block_project_deletion(self):
        from contextlib import closing
        from research_app import storage
        data = Path(self.tmp.name) / 'data'
        with patch.dict(os.environ, {'RESEARCH_DATA_DIR': str(data), 'RESEARCH_LOCAL_DEV': '1'}), \
                patch('research_app.chatgpt.check_login', return_value=('fixture', {})), \
                patch('research_app.claude.check_login', return_value=('fixture', {})):
            pid = library_projects.create(data / 'unified', 'project', 'question')
            folder = Path(self.tmp.name) / 'archive'
            with archive.bind(pid, str(folder)):
                pass
            ui = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py')).run()
            ui.button(key='shared-delete-' + pid).click().run()
            ui.checkbox[0].check().run()
            original = Path.read_text
            def blocked(path, *args, **kwargs):
                if path == folder / archive.MARKER:
                    raise PermissionError('unavailable')
                return original(path, *args, **kwargs)
            with patch.object(Path, 'read_text', blocked):
                next(b for b in ui.button if b.label == '确认删除').click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(any('无法完全释放' in x.value for x in ui.warning))
            self.assertIsNone(archive.lookup(pid))
            with closing(storage.open_library(data / 'unified' / 'research.db')) as db:
                self.assertNotIn(pid, [row['id'] for row in library_projects.list_projects(db)])

    def test_deletion_protects_legacy_archive_in_project_folder(self):
        data = Path(self.tmp.name) / 'data'
        with patch.dict(os.environ, {'RESEARCH_DATA_DIR': str(data), 'RESEARCH_LOCAL_DEV': '1'}), \
                patch('research_app.chatgpt.check_login', return_value=('fixture', {})), \
                patch('research_app.claude.check_login', return_value=('fixture', {})):
            pid = library_projects.create(data / 'unified', 'project', 'question')
            folder = library_projects.folder_for(data / 'unified', pid) / 'originals'
            (folder / '文字').mkdir(parents=True)
            original = folder / '文字' / 'original.txt'
            original.write_text('keep', encoding='utf-8')
            (folder / archive.MARKER).write_text(pid, encoding='utf-8')
            mapping = archive.mapping_path(pid)
            mapping.parent.mkdir(parents=True, exist_ok=True)
            mapping.write_text(str(folder), encoding='utf-8')
            ui = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py')).run()
            ui.button(key='shared-delete-' + pid).click().run()
            ui.checkbox[0].check().run()
            next(b for b in ui.button if b.label == '确认删除').click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(any('请先移出原始资料' in item.value for item in ui.error))
            self.assertEqual(original.read_text(encoding='utf-8'), 'keep')
            from contextlib import closing
            from research_app import storage
            with closing(storage.open_library(data / 'unified' / 'research.db')) as db:
                self.assertEqual(library_projects.project(db, pid)['name'], 'project')

    def test_deletion_protects_another_projects_legacy_archive(self):
        data = Path(self.tmp.name) / 'data'
        victim = library_projects.folder_for(data / 'unified', 'b' * 32)
        folder = victim / 'originals'
        folder.mkdir(parents=True)
        original = folder / 'source.txt'
        original.write_text('keep', encoding='utf-8')
        mapping = archive.mapping_path(self.pid)
        mapping.parent.mkdir(parents=True, exist_ok=True)
        mapping.write_text(str(folder), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '请先移出原始资料'):
            archive.check_project_delete(victim)
        self.assertEqual(original.read_text(encoding='utf-8'), 'keep')

    def test_deletion_does_not_ignore_unreadable_mapping_directory(self):
        mappings = archive.mapping_path(self.pid).parent
        mappings.mkdir(parents=True)
        original = Path.iterdir
        def blocked(path):
            if path == mappings:
                raise PermissionError('unavailable')
            return original(path)
        with patch.object(Path, 'iterdir', blocked), self.assertRaises(PermissionError):
            archive.check_project_delete(Path(self.tmp.name) / 'project')

    def test_folder_opener_disabled_on_non_windows(self):
        import sys
        data = Path(self.tmp.name) / 'data'
        with patch.dict(os.environ, {'RESEARCH_DATA_DIR': str(data), 'RESEARCH_LOCAL_DEV': '1'}), \
                patch('research_app.chatgpt.check_login', return_value=('fixture', {})), \
                patch('research_app.claude.check_login', return_value=('fixture', {})):
            pid = library_projects.create(data / 'unified', 'project', 'question')
            with archive.bind(pid, str(Path(self.tmp.name) / 'archive')):
                pass
            ui = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py'))
            ui.session_state['route'] = 'shared-project/' + pid
            with patch.object(sys, 'platform', 'linux'):
                ui.run()
            self.assertFalse(ui.exception)
            self.assertTrue(ui.button(key='archive-open-' + pid).disabled)
            self.assertTrue(any('当前系统不支持' in item.value for item in ui.caption))

    def test_release_does_not_remove_another_projects_marker(self):
        folder = self.create_archive()
        (folder / archive.MARKER).write_text('b' * 32, encoding='utf-8')
        with self.assertRaises(ValueError):
            archive.release(self.pid)
        self.assertEqual((folder / archive.MARKER).read_text(encoding='utf-8'), 'b' * 32)
        self.assertIsNone(archive.lookup(self.pid))

    def test_returning_to_new_project_restores_path(self):
        with patch.dict(os.environ, {'RESEARCH_LOCAL_DEV': '1'}), \
                patch('research_app.chatgpt.check_login', return_value=('fixture', {})), \
                patch('research_app.claude.check_login', return_value=('fixture', {})):
            ui = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'streamlit_app.py')).run()
            ui.button(key='nav-new').click().run()
            next(x for x in ui.text_input if x.label == '项目名称').set_value('project').run()
            next(x for x in ui.text_input if x.label == '原始资料文件夹路径').set_value(
                str(Path(self.tmp.name) / 'custom')).run()
            next(b for b in ui.button if b.label == '← 研究项目').click().run()
            ui.button(key='nav-new').click().run()
            self.assertFalse(ui.exception)
            self.assertTrue(next(x for x in ui.text_input if x.label == '原始资料文件夹路径').value)


if __name__ == '__main__':
    unittest.main()
