import asyncio
import tempfile
import threading
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch

import tomlkit
from backend.config import read_config, collect_icon_updates, apply_icon_updates, load_site, download_icon, fetch_icon_data
from backend.main import fingerprint, LiveSite, initial_document, seconds_until_icon_refresh


def config_text(items):
    return '[[sections]]\ntitle = "Public"\n' + ''.join(
        '\n[[sections.items]]\nname = "' + name + '"\nurl = "https://example.com"\n' +
        (f'icon = "{icon}"\n' if icon is not None else '') for name, icon in items
    )


class IconTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'config.toml'

    def test_missing_owned_and_custom_icons(self):
        self.path.write_text(config_text([('Missing', None), ('Owned', '/icons/services/Owned.ico'), ('Manual', 'custom.svg'), ('Failed', 'Failed.png')]), encoding='utf-8')
        read_config(self.path, self.root)
        with patch('backend.config.download_icon', side_effect=lambda url, name, directory: None if name == 'Failed' else name + '.png') as fetch:
            original, updates = collect_icon_updates(self.path, self.root)
        self.assertEqual({call.args[1] for call in fetch.call_args_list}, {'Missing', 'Owned', 'Failed'})
        apply_icon_updates(self.path, original, updates)
        items = read_config(self.path, self.root).sections[0].items
        self.assertEqual([item.icon for item in items], ['Missing.png', 'Owned.png', 'custom.svg', ''])
        self.assertNotIn('icon', tomlkit.parse(self.path.read_text())['sections'][0]['items'][3])
        self.assertNotIn('error', load_site(self.path, self.root)['sections'][0]['items'][0])

    def test_failed_missing_icon_stays_missing(self):
        self.path.write_text(config_text([('Missing', None)]), encoding='utf-8')
        with patch('backend.config.download_icon', return_value=None):
            original, updates = collect_icon_updates(self.path, self.root)
        apply_icon_updates(self.path, original, updates)
        self.assertNotIn('icon', tomlkit.parse(self.path.read_text())['sections'][0]['items'][0])

    def test_legacy_uri_migrates_without_losing_manual_choice(self):
        self.path.write_text(config_text([('Manual', 'custom.svg')]).replace('icon =', 'uri ='), encoding='utf-8')
        self.assertEqual(read_config(self.path, self.root).sections[0].items[0].icon, 'custom.svg')
        content = self.path.read_text()
        self.assertIn('icon = "custom.svg"', content)
        self.assertNotIn('uri =', content)

    def test_icon_wins_over_legacy_uri_and_migration_is_idempotent(self):
        self.path.write_text(config_text([('Manual', 'chosen.svg')]) + 'uri = "old.svg"\n', encoding='utf-8')
        first = read_config(self.path, self.root)
        self.assertEqual(first.sections[0].items[0].icon, 'chosen.svg')
        self.assertNotIn('uri', first.sections[0].items[0].model_dump())
        normalized = self.path.read_text()
        read_config(self.path, self.root)
        self.assertEqual(self.path.read_text(), normalized)
        self.assertNotIn('uri =', normalized)

    def test_refresh_migrates_legacy_manual_icons_too(self):
        self.path.write_text(config_text([('Auto', None), ('Manual', 'custom.svg')]).replace('icon =', 'uri ='), encoding='utf-8')
        with patch('backend.config.download_icon', return_value='Auto.png'):
            original, updates = collect_icon_updates(self.path, self.root)
        apply_icon_updates(self.path, original, updates)
        items = read_config(self.path, self.root).sections[0].items
        self.assertEqual([item.icon for item in items], ['Auto.png', 'custom.svg'])

    def test_invalid_config_keeps_previous_site_and_recovers(self):
        live = LiveSite(self.root, self.path)
        self.path.write_text(config_text([('First', None)]))
        live.refresh()
        for broken in ('sections = 42', '[[sections]]\ntitle="x"\n[[sections.items]]\nname="x"\nurl=123'):
            self.path.write_text(broken)
            with self.assertLogs("uvicorn.error", level="WARNING"):
                live.refresh()
            self.assertEqual(live.site['sections'][0]['items'][0]['name'], 'First')
            self.assertEqual(self.path.read_text(), broken)
        self.path.write_text(config_text([('Next', None)]))
        live.refresh()
        self.assertIsNone(live.error)
        self.assertEqual(live.site['sections'][0]['items'][0]['name'], 'Next')

    def test_new_edit_is_not_overwritten(self):
        self.path.write_text(config_text([('Before', None)]), encoding='utf-8')
        original = self.path.read_text()
        edited = config_text([('After', 'manual.svg')])
        self.path.write_text(edited, encoding='utf-8')
        self.assertIsNone(apply_icon_updates(self.path, original, [(0, 0, 'Before.png')]))
        self.assertEqual(self.path.read_text(), edited)

    def test_image_signature_overrides_wrong_mime_and_suffix(self):
        from email.message import Message
        from io import BytesIO
        class Response(BytesIO):
            def __init__(self, data, mime, url):
                super().__init__(data)
                self.headers = Message()
                self.headers['Content-Type'] = mime
                self.url = url
        with patch('backend.config.build_opener') as opener:
            opener.return_value.open.side_effect = [
                Response(b'<html></html>', 'text/html', 'https://example.com'),
                Response(b'\x89PNG\r\n\x1a\nimage', 'text/plain', 'https://example.com/favicon.ico'),
            ]
            self.assertEqual(download_icon('https://example.com', 'Name', self.root), 'Name.png')
        self.assertTrue((self.root / 'Name.png').is_file())

    def test_temporary_icon_failure_retries_with_page_referer(self):
        from email.message import Message
        from io import BytesIO
        from unittest.mock import Mock
        class Response(BytesIO):
            def __init__(self, body, mime, url):
                super().__init__(body)
                self.headers = Message()
                self.headers['Content-Type'] = mime
                self.url = url
        page = 'https://example.com/login'
        opener = Mock()
        opener.open.side_effect = [
            Response(b'<link rel="icon" href="/logo/favicon.ico">', 'text/html', page),
            TimeoutError('temporary'),
            Response(b'\x00\x00\x01\x00image', 'image/x-icon', 'https://example.com/logo/favicon.ico'),
        ]
        with patch('backend.config.build_opener', return_value=opener), patch('backend.config.time.sleep'):
            self.assertEqual(download_icon(page, 'Name', self.root), 'Name.ico')
        self.assertEqual(opener.open.call_count, 3)
        self.assertEqual(opener.open.call_args.args[0].get_header('Referer'), page)

    def test_html_with_inline_svg_is_not_saved_as_an_icon(self):
        page = 'https://example.com/'
        with patch('backend.config.fetch_icon_data', side_effect=[
            (b'<link rel="icon" href="/bad">', 'text/html', page),
            (b'<html><svg /></html>', 'text/html', page),
            (b'<svg xmlns="http://www.w3.org/2000/svg"/>', 'text/plain', page),
        ]), self.assertLogs('uvicorn.error', level='WARNING'):
            self.assertEqual(download_icon(page, 'Card', self.root), 'Card.svg')
        self.assertTrue((self.root / 'Card.svg').read_bytes().startswith(b'<svg'))

    def test_not_found_does_not_retry(self):
        from unittest.mock import Mock
        from urllib.error import HTTPError
        opener = Mock()
        opener.open.side_effect = HTTPError('https://example.com/missing', 404, 'Missing', {}, None)
        with patch('backend.config.time.sleep') as sleep:
            with self.assertRaises(HTTPError):
                fetch_icon_data(opener, 'https://example.com/missing', 100)
        self.assertEqual(opener.open.call_count, 1)
        sleep.assert_not_called()

    def test_temporary_failures_are_bounded(self):
        from unittest.mock import Mock
        opener = Mock()
        opener.open.side_effect = TimeoutError('temporary')
        with patch('backend.config.time.sleep'):
            with self.assertRaises(TimeoutError):
                fetch_icon_data(opener, 'https://example.com/icon', 100)
        self.assertEqual(opener.open.call_count, 3)


class ScheduleTests(unittest.TestCase):
    def test_beijing_one_am(self):
        tz = timezone(timedelta(hours=8))
        self.assertEqual(seconds_until_icon_refresh(datetime(2026, 10, 16, 0, 59, 59, tzinfo=tz)), 1)
        self.assertEqual(seconds_until_icon_refresh(datetime(2026, 10, 16, 1, tzinfo=tz)), 86400)
        self.assertEqual(seconds_until_icon_refresh(datetime(2026, 10, 15, 16, 59, 59, tzinfo=timezone.utc)), 1)


class LiveIconTests(unittest.IsolatedAsyncioTestCase):
    async def test_inflight_requests_are_queued(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / 'config.toml'
            path.write_text(config_text([('Card', None)]), encoding='utf-8')
            live = LiveSite(root, path)
            live.refresh()
            started, release = threading.Event(), threading.Event()
            calls = []
            def collect(path, root):
                calls.append(1)
                started.set()
                release.wait(5)
                return path.read_text(encoding='utf-8'), [(0, 0, 'Card.png')]
            with patch('backend.main.collect_icon_updates', side_effect=collect):
                live.queue_icon_download()
                await asyncio.to_thread(started.wait, 3)
                live.queue_icon_download()
                release.set()
                await asyncio.wait_for(live.icon_download, 5)
            self.assertEqual(len(calls), 2)
            self.assertEqual(live.known_config_fingerprint, fingerprint([path]))

    async def test_upload_publishes_without_refetch_and_config_edit_refetches(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / 'config.toml'
            path.write_text(config_text([('Card', 'manual.svg')]), encoding='utf-8')
            live = LiveSite(root, path)
            live.refresh()
            live.remember_config()
            with patch.object(live, 'queue_icon_download') as queue:
                watcher = asyncio.create_task(live.watch())
                try:
                    await asyncio.sleep(.9)
                    before = live.revision
                    icons = root / 'frontend/icons/services'
                    icons.mkdir(parents=True)
                    (icons / 'manual.svg').write_text('<svg/>')
                    await asyncio.sleep(1.2)
                    self.assertGreater(live.revision, before)
                    queue.assert_not_called()
                    path.write_text(config_text([('Edited', None)]), encoding='utf-8')
                    await asyncio.sleep(1.2)
                    queue.assert_called_once()
                    # 保存相同内容也可手动触发一轮重抓。
                    queue.reset_mock()
                    path.write_text(path.read_text(encoding='utf-8'), encoding='utf-8')
                    await asyncio.sleep(1.2)
                    queue.assert_called_once()
                finally:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)


class FallbackTests(unittest.TestCase):
    def test_links_are_present_without_javascript_and_colors_cross_sections(self):
        items = [{'name': '<Card>', 'url': 'https://example.com/?a=1&b=2', 'type': 'link', 'icon': 'custom.svg'} for _ in range(4)]
        sections = [{'title': 'One', 'visibility': 'public', 'items': items}, {'title': 'Two', 'visibility': 'public', 'items': items}]
        data = {'site': {'appearance': {'title': 'Title', 'kicker': 'ACM', 'description': ''}, 'sections': sections}, 'revision': '1', 'visit_count': 0}
        source = initial_document(Path('frontend/index.html').read_text(), data)
        self.assertEqual(source.count('class="nav-card '), 8)
        self.assertIn('href="https://example.com/?a=1&amp;b=2"', source)
        self.assertIn('&lt;Card&gt;', source)
        self.assertIn('/icons/services/custom.svg?v=1', source)
        import re
        colors = re.findall(r'--accent:(#[0-9a-f]+)', source)
        self.assertEqual(colors[:3], colors[5:])
        self.assertNotEqual(colors[0], colors[4])


if __name__ == '__main__':
    unittest.main()
