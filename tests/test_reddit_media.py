"""Reddit links: one metadata request, classified outcomes and chat-aware replies (offline)."""

import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import yt_dlp

import downloads
import video_utils
from video_utils import RedditPost

POST = 'https://www.reddit.com/r/test/comments/abc123/some_title/'


def fake_update(chat_type, text=POST):
    message = SimpleNamespace(text=text, message_id=5, entities=None, chat=SimpleNamespace(), reply_text=AsyncMock())
    return SimpleNamespace(message=message, effective_chat=SimpleNamespace(type=chat_type, id=1))


class FakeYDL:
    """Stands in for yt_dlp.YoutubeDL: returns a canned extraction or raises a canned error."""

    calls = []

    def __init__(self, options, outcome):
        self.options = options
        self.outcome = outcome

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download, process):
        FakeYDL.calls.append(('extract', url, download, process))
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    def process_ie_result(self, result, download):
        FakeYDL.calls.append(('process', result, download))
        return {**result, 'requested_formats': ['best']}

    @staticmethod
    def sanitize_info(info):
        return info


def inspect_with(outcome):
    FakeYDL.calls = []
    with patch.object(video_utils.yt_dlp, 'YoutubeDL', lambda options: FakeYDL(options, outcome)):
        return video_utils.inspect_reddit_post(POST)


class InspectRedditPostTests(unittest.TestCase):
    def test_blocked_and_no_media_errors_are_classified_from_fixed_extractor_messages(self):
        for message, outcome in (
            ('ERROR: [Reddit] abc123: Your IP address is unable to access the Reddit API', 'blocked'),
            ('ERROR: [Reddit] abc123: Account authentication is required. Use --cookies', 'blocked'),
            ('ERROR: [Reddit] abc123: Private subreddit; an account that has been approved is required', 'blocked'),
            ('ERROR: [Reddit] abc123: No media found', 'no_media'),
            ('ERROR: [Reddit] abc123: HTTP Error 500: Internal Server Error', 'error'),
        ):
            with self.subTest(outcome=outcome, message=message):
                post = inspect_with(yt_dlp.utils.DownloadError(message))
                self.assertEqual(post.outcome, outcome)
                self.assertIsNone(post.info)

    def test_metadata_is_requested_once_without_following_link_posts(self):
        post = inspect_with({'_type': 'url_transparent', 'url': 'https://news.example/article', 'id': 'abc123'})
        self.assertEqual(post, RedditPost('external', target_url='https://news.example/article'))
        self.assertEqual(FakeYDL.calls, [('extract', POST, False, False)])

    def test_reddit_video_is_processed_for_reuse(self):
        post = inspect_with({'id': 'abc123', 'title': 't', 'duration': 30, 'formats': [{'url': 'u'}]})
        self.assertEqual(post.outcome, 'media')
        self.assertEqual(post.info['duration'], 30)
        self.assertEqual([call[0] for call in FakeYDL.calls], ['extract', 'process'])

    def test_embedded_video_playlist_uses_first_entry_with_parent_keys(self):
        post = inspect_with(
            {
                '_type': 'playlist',
                'extractor': 'Reddit',
                'webpage_url': POST,
                'entries': [None, {'id': 'v1', 'title': 't', 'formats': [{'url': 'u'}]}, {'id': 'v2'}],
            }
        )
        self.assertEqual(post.outcome, 'media')
        self.assertEqual((post.info['id'], post.info['extractor'], post.info['webpage_url']), ('v1', 'Reddit', POST))

    def test_empty_playlist_is_no_media(self):
        self.assertEqual(inspect_with({'_type': 'playlist', 'entries': []}).outcome, 'no_media')


class DownloadFromInfoTests(unittest.TestCase):
    def test_cli_reuses_extracted_info_instead_of_the_url(self):
        captured = {}

        def run(command, **_kwargs):
            captured['command'] = command
            path = command[command.index('--load-info-json') + 1]
            with open(path, encoding='utf-8') as info_file:
                captured['info'] = json.load(info_file)
            raise video_utils.subprocess.CalledProcessError(1, command, stderr='')

        with patch.object(video_utils.subprocess, 'run', side_effect=run):
            self.assertIsNone(video_utils.download_media(POST, {'id': 'abc123', 'duration': 5}))
        self.assertNotIn(POST, captured['command'])
        self.assertEqual(captured['info'], {'id': 'abc123', 'duration': 5})
        # The temp dir holding info.json is removed with the failed download.
        self.assertFalse(os.path.exists(os.path.dirname(captured['command'][captured['command'].index('-o') + 1])))

    def test_too_long_check_uses_extracted_duration(self):
        self.assertFalse(video_utils.is_info_too_long({'duration': 720}))
        self.assertTrue(video_utils.is_info_too_long({'duration': 721}))
        self.assertFalse(video_utils.is_info_too_long({}))


class RedditRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def route(self, post, chat_type='group', text=POST):
        update = fake_update(chat_type, text)
        with (
            patch.object(downloads, 'inspect_reddit_post', return_value=post) as inspect,
            patch.object(downloads, 'is_video_too_long_to_download', return_value=False) as metadata,
            patch.object(downloads, 'download_media', return_value=None) as download,
        ):
            await downloads.handle_download(update)
        return update.message.reply_text, inspect, metadata, download

    async def test_blocked_and_no_media_are_silent_in_groups(self):
        for outcome in ('blocked', 'no_media'):
            with self.subTest(outcome=outcome):
                replies, inspect, metadata, download = await self.route(RedditPost(outcome))
                replies.assert_not_awaited()
                inspect.assert_called_once_with(POST)
                metadata.assert_not_called()
                download.assert_not_called()

    async def test_private_chat_gets_the_reason_in_both_languages(self):
        for language, outcome, expected in (
            ('uk', 'blocked', 'Reddit зараз блокує доступ бота'),
            ('en', 'blocked', "Reddit is currently blocking the bot's access"),
            ('uk', 'no_media', 'У цьому пості Reddit немає відео'),
            ('en', 'no_media', 'This Reddit post has no video'),
        ):
            with self.subTest(language=language, outcome=outcome), patch.object(downloads, 'language', language):
                replies, _, _, download = await self.route(RedditPost(outcome), 'private')
                self.assertIn(expected, replies.await_args.args[0])
                download.assert_not_called()

    async def test_media_downloads_once_from_extracted_info(self):
        info = {'id': 'abc123', 'duration': 30}
        _, inspect, metadata, download = await self.route(RedditPost('media', info=info))
        inspect.assert_called_once()
        metadata.assert_not_called()
        download.assert_called_once_with(POST, info)

    async def test_too_long_reddit_video_is_rejected_without_download(self):
        replies, _, _, download = await self.route(RedditPost('media', info={'duration': 1000}))
        self.assertIn('12', replies.await_args.args[0])
        download.assert_not_called()

    async def test_link_to_unsupported_site_replies_even_in_groups(self):
        for language, expected in (('uk', 'веде на інший сайт'), ('en', 'links to another site')):
            with self.subTest(language=language), patch.object(downloads, 'language', language):
                post = RedditPost('external', target_url='https://news.example/article')
                replies, _, metadata, download = await self.route(post)
                self.assertIn(expected, replies.await_args.args[0])
                metadata.assert_not_called()
                download.assert_not_called()

    async def test_link_to_supported_site_downloads_the_target(self):
        target = 'https://www.youtube.com/shorts/xyz'
        _, _, metadata, download = await self.route(RedditPost('external', target_url=target))
        metadata.assert_called_once_with(target)
        download.assert_called_once_with(target, None)

    async def test_other_metadata_errors_reply_with_the_generic_failure(self):
        replies, _, _, download = await self.route(RedditPost('error'))
        self.assertIn(
            'Не вдалося завантажити' if downloads.language == 'uk' else "Couldn't download", replies.await_args.args[0]
        )
        download.assert_not_called()

    async def test_non_reddit_links_keep_the_previous_flow(self):
        replies, inspect, metadata, download = await self.route(
            RedditPost('media'), text='https://www.tiktok.com/@u/video/1'
        )
        inspect.assert_not_called()
        metadata.assert_called_once()
        download.assert_called_once_with('https://www.tiktok.com/@u/video/1', None)
        replies.assert_awaited()  # download_media returned None: generic failure, as before


if __name__ == '__main__':
    unittest.main()
