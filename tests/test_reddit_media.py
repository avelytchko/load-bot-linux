"""Reddit links: one metadata request, classified outcomes and chat-aware replies (offline).

The inspection tests run yt-dlp's real Reddit and generic extractors; only their network calls are
replaced, so a yt-dlp change in how posts are represented shows up here.
"""

import json
import os
import socket
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, PropertyMock, patch

from yt_dlp.extractor.generic import GenericIE
from yt_dlp.extractor.reddit import RedditIE
from yt_dlp.utils import ExtractorError

import downloads
import permissions
import video_utils
from video_utils import RedditPost

POST = 'https://www.reddit.com/r/test/comments/abc123/some_title/'
SHARE = 'https://www.reddit.com/r/test/s/AbCdEf123'
ORIGINAL = 'https://www.reddit.com/r/other/comments/orig99/original/'
HLS_FORMAT = {'url': 'https://v.redd.it/x/1.mp4', 'format_id': 'hls-1', 'ext': 'mp4', 'vcodec': 'h264', 'acodec': 'aac'}


def listing(url, **fields):
    return [
        {'data': {'children': [{'data': {'url': url, 'title': 'T', 'author': 'a', 'subreddit': 'test', **fields}}]}}
    ]


def video_listing(duration=30):
    video = {'fallback_url': 'https://v.redd.it/vid1/DASH_720.mp4', 'duration': duration, 'height': 720, 'width': 1280}
    return listing('https://v.redd.it/vid1', secure_media={'reddit_video': video})


def no_network(*_args, **_kwargs):
    raise AssertionError('test tried to open a network connection')


def inspect(url, posts, logged_in=False):
    """Run inspect_reddit_post with RedditIE answering from `posts` (post id -> listing or exception)."""

    def download_json(_ie, api_url, video_id, **_kwargs):
        answer = posts[video_id]
        if isinstance(answer, Exception):
            raise answer
        assert api_url.endswith(f'/comments/{video_id}/.json'), api_url
        return answer

    with (
        patch.object(socket.socket, 'connect', no_network),
        patch.object(RedditIE, '_real_initialize', lambda _ie: None),
        patch.object(RedditIE, '_request_webpage', lambda *_args, **_kwargs: None),
        patch.object(RedditIE, '_download_json', download_json),
        patch.object(RedditIE, '_is_logged_in', new_callable=PropertyMock, return_value=logged_in),
        patch.object(RedditIE, '_extract_m3u8_formats_and_subtitles', lambda *_a, **_k: ([dict(HLS_FORMAT)], {})),
        patch.object(RedditIE, '_extract_mpd_formats_and_subtitles', lambda *_a, **_k: ([], {})),
        patch.object(
            RedditIE, '_extract_m3u8_formats', lambda _ie, hls_url, *_a, **_k: [{**HLS_FORMAT, 'url': hls_url}]
        ),
        # A share link has no API form: the generic extractor follows its redirect to the post.
        patch.object(
            GenericIE, '_request_webpage', lambda *_a, **_k: SimpleNamespace(url=POST, headers={}, status=200)
        ),
    ):
        return video_utils.inspect_reddit_post(url)


def blocked_api():
    return ExtractorError('Failed to parse JSON', cause=json.JSONDecodeError('Expecting value', '<html>', 0))


class InspectRedditPostTests(unittest.TestCase):
    def test_reddit_video_is_media_with_its_duration(self):
        post = inspect(POST, {'abc123': video_listing()})
        self.assertEqual(post.outcome, 'media')
        self.assertEqual((post.info['id'], post.info['duration']), ('vid1', 30))
        self.assertIn('format_id', post.info)  # formats were already chosen, the CLI only downloads

    def test_text_post_with_embedded_videos_keeps_only_the_first(self):
        media = {
            name: {'id': name, 'e': 'RedditVideo', 'hlsUrl': f'https://v.redd.it/{name}/HLS.m3u8'}
            for name in ('v1', 'v2')
        }
        post = inspect(POST, {'abc123': listing(POST, media_metadata=media)})
        self.assertEqual(post.outcome, 'media')
        self.assertEqual((post.info['id'], post.info['webpage_url']), ('v1', POST))
        self.assertEqual(post.info['extractor_key'], 'Reddit')

    def test_posts_without_video_are_no_media(self):
        for name, url in (
            ('text', POST),
            ('image', 'https://i.redd.it/xyz.jpeg'),
            ('gallery', 'https://www.reddit.com/gallery/abc123'),
        ):
            with self.subTest(name):
                self.assertEqual(inspect(POST, {'abc123': listing(url)}), RedditPost('no_media'))

    def test_link_posts_keep_their_target(self):
        for target in ('https://www.dropbox.com/s/abc/x.com/file.mp4', 'https://www.youtube.com/shorts/xyz'):
            with self.subTest(target):
                self.assertEqual(inspect(POST, {'abc123': listing(target)}), RedditPost('external', target_url=target))

    def test_share_link_and_crosspost_are_inspected_as_the_post_they_point_to(self):
        self.assertEqual(inspect(SHARE, {'abc123': video_listing()}).outcome, 'media')
        self.assertEqual(inspect(POST, {'abc123': listing(ORIGINAL), 'orig99': video_listing()}).outcome, 'media')

    def test_redirects_are_followed_only_once(self):
        # After one hop, another Reddit target is not followed again (and is not "another site").
        loop = {'abc123': listing(ORIGINAL), 'orig99': listing(POST)}
        self.assertEqual(inspect(POST, loop), RedditPost('no_media'))

    def test_access_refusals_are_blocked(self):
        quarantined = {'error': 403, 'reason': 'quarantined'}
        for logged_in, answer in ((True, blocked_api()), (False, blocked_api()), (False, quarantined)):
            with self.subTest(logged_in=logged_in, answer=answer):
                self.assertEqual(inspect(POST, {'abc123': answer}, logged_in), RedditPost('blocked'))

    def test_other_errors_are_logged_without_the_link_or_error_text(self):
        failure = ExtractorError('HTTP Error 500 at https://www.reddit.com/r/test/comments/abc123/secret/')
        with self.assertLogs('logger', 'INFO') as logs:
            self.assertEqual(inspect(POST, {'abc123': failure}), RedditPost('error'))
        self.assertTrue(any('post=abc123' in line for line in logs.output))
        self.assertFalse(any('reddit.com' in line or 'HTTP Error' in line for line in logs.output))


class SupportedUrlTests(unittest.TestCase):
    def test_hosts_are_matched_by_name_not_substring(self):
        for url, supported in (
            ('https://x.com/user/status/1', True),
            ('https://mobile.x.com/user/status/1', True),
            ('https://www.youtube.com/shorts/xyz', True),
            ('https://www.youtube.com/watch?v=xyz', False),
            ('https://www.dropbox.com/s/abc/file.mp4', False),
            ('https://evil.example/?u=https://x.com/', False),
            ('https://notreddit.com/r/test/comments/abc123/', False),
        ):
            with self.subTest(url):
                self.assertEqual(permissions.is_supported_url(url), supported)
        self.assertTrue(video_utils.is_reddit_url('https://i.redd.it/xyz.jpeg'))
        self.assertFalse(video_utils.is_reddit_url('https://notreddit.com/r/test/'))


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


def fake_update(chat_type, text=POST):
    message = SimpleNamespace(text=text, message_id=5, entities=None, chat=SimpleNamespace(), reply_text=AsyncMock())
    return SimpleNamespace(message=message, effective_chat=SimpleNamespace(type=chat_type, id=1))


class RedditRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def route(self, post, chat_type='group', text=POST):
        update = fake_update(chat_type, text)
        with (
            patch.object(downloads, 'inspect_reddit_post', return_value=post) as inspected,
            patch.object(downloads, 'is_video_too_long_to_download', return_value=False) as metadata,
            patch.object(downloads, 'download_media', return_value=None) as download,
        ):
            await downloads.handle_download(update)
        return update.message.reply_text, inspected, metadata, download

    async def test_blocked_and_no_media_are_silent_in_groups(self):
        for outcome in ('blocked', 'no_media'):
            with self.subTest(outcome=outcome):
                replies, inspected, metadata, download = await self.route(RedditPost(outcome))
                replies.assert_not_awaited()
                inspected.assert_called_once_with(POST)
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
        _, inspected, metadata, download = await self.route(RedditPost('media', info=info))
        inspected.assert_called_once()
        metadata.assert_not_called()
        download.assert_called_once_with(POST, info)

    async def test_too_long_reddit_video_is_rejected_without_download(self):
        replies, _, _, download = await self.route(RedditPost('media', info={'duration': 1000}))
        self.assertIn('12', replies.await_args.args[0])
        download.assert_not_called()

    async def test_link_to_unsupported_site_replies_even_in_groups(self):
        for language, expected in (('uk', 'веде на інший сайт'), ('en', 'links to another site')):
            with self.subTest(language=language), patch.object(downloads, 'language', language):
                post = RedditPost('external', target_url='https://www.dropbox.com/s/abc/x.com/file.mp4')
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
        with patch.object(downloads, 'language', 'en'):
            replies, _, _, download = await self.route(RedditPost('error'))
        self.assertIn("Couldn't download", replies.await_args.args[0])
        download.assert_not_called()

    async def test_non_reddit_links_keep_the_previous_flow(self):
        replies, inspected, metadata, download = await self.route(
            RedditPost('media'), text='https://www.tiktok.com/@u/video/1'
        )
        inspected.assert_not_called()
        metadata.assert_called_once()
        download.assert_called_once_with('https://www.tiktok.com/@u/video/1', None)
        replies.assert_awaited()  # download_media returned None: generic failure, as before


if __name__ == '__main__':
    unittest.main()
