import functools
import http.server
import json
import shutil
import socket
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from yt_transcriber import core


def wav(path, seconds=2):
    with wave.open(str(path), "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(16000)
        file.writeframes(b"\x00\x00" * 16000 * seconds)


class CoreTests(unittest.TestCase):
    def test_source_local_and_url(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "файл.mp3"
            path.touch()
            self.assertEqual(core.source_kind(f'"{path}"'), ("file", path.resolve()))
            self.assertEqual(core.source_kind("https://example.test/video"),
                             ("url", "https://example.test/video"))
            with self.assertRaises(core.TranscriptionError):
                core.source_kind("несуществующий файл")
            with self.assertRaises(core.TranscriptionError):
                core.source_kind("file:///private.txt")

    def test_query_multi_and_fixed(self):
        for language in ("multi", "ru", "tr", "ka"):
            params = parse_qs(urlsplit(core.deepgram_query(language)).query)
            self.assertEqual(params["language"], [language])
            self.assertEqual(params["model"], ["nova-3"])
            self.assertEqual(params["smart_format"], ["true"])
            self.assertEqual(params["punctuate"], ["true"])
            self.assertEqual(params["paragraphs"], ["true"])

    def test_paragraph_and_plain_response(self):
        def data(alt):
            return {"results": {"channels": [{"alternatives": [alt]}]}}
        self.assertEqual(core.response_text(data({"transcript": "Hello."})), "Hello.")
        self.assertEqual(core.response_text(data({"transcript": "One. Two.",
            "paragraphs": {"transcript": "One.\n\nTwo."}})), "One.\n\nTwo.")
        self.assertEqual(core.response_text(data({"transcript": ""})), "")
        with self.assertRaises(core.TranscriptionError):
            core.response_text({})

    def test_save_unicode_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            first = core.save_unique(folder, "Привет: мир?", "Привет, мир!")
            second = core.save_unique(folder, "Привет: мир?", "Good day.")
            self.assertNotEqual(first, second)
            self.assertEqual(first.read_text(encoding="utf-8"), "Привет, мир!\n")
            self.assertEqual(second.read_text(encoding="utf-8"), "Good day.\n")
            self.assertEqual(core.safe_title("CON"), "_CON")
            self.assertLessEqual(len(core.safe_title("あ" * 150).encode()), 220)

    def test_cancel_socket(self):
        token = core.Cancellation()
        a, b = socket.socketpair()
        try:
            token.attach_socket(a)
            token.cancel()
            self.assertEqual(b.recv(1), b"")
            with self.assertRaises(core.Cancelled):
                token.check()
        finally:
            a.close()
            b.close()

    def test_reject_playlist_live_and_age_limited(self):
        for info in ({"_type": "playlist"}, {"is_live": True}, {"age_limit": 18}):
            with self.assertRaises(core.TranscriptionError):
                core._valid_video(info)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg missing")
    def test_ffmpeg_segmentation(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            input_file = folder / "test.wav"
            wav(input_file, 3)
            segments = core.prepare_audio(input_file, folder, core.Cancellation(),
                                          lambda _: None, segment_seconds=1)
            self.assertGreaterEqual(len(segments), 3)
            self.assertTrue(all(p.read_bytes().startswith(b"fLaC") for p in segments))

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg missing")
    def test_local_pipeline_mock_deepgram(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            input_file = folder / "Тест.wav"
            wav(input_file)
            def fake(path, api_key, language, *args):
                self.assertEqual(api_key, "fake")
                self.assertEqual(language, "ru")
                self.assertTrue(path.read_bytes().startswith(b"fLaC"))
                return "Проверка, один два."
            with patch.object(core, "transcribe_segment", side_effect=fake):
                result = core.run_job(core.Job(str(input_file), "fake", "ru", folder),
                                      core.Cancellation(), lambda _: None, lambda _: None)
            self.assertEqual(result.text, "Проверка, один два.")
            self.assertEqual(result.file_path.read_text(encoding="utf-8"), result.text + "\n")
            self.assertTrue(input_file.exists())

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg missing")
    def test_url_pipeline_local_http_mock_deepgram(self):
        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *_):
                pass
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            wav(folder / "speech.wav")
            factory = functools.partial(Handler, directory=d)
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), factory)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/speech.wav"
                with patch.object(core, "transcribe_segment", return_value="Тест URL."):
                    result = core.run_job(core.Job(url, "fake", "multi", folder),
                                          core.Cancellation(), lambda _: None, lambda _: None)
                self.assertEqual(result.text, "Тест URL.")
                self.assertTrue(result.file_path.is_file())
                self.assertTrue((folder / "speech.wav").is_file())
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_http_upload_streaming(self):
        class MockResponse:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *_):
                pass
            def read(self, *_):
                return json.dumps({"results": {"channels": [
                    {"alternatives": [{"transcript": "Hello!"}]}
                ]}}).encode()
        class MockConnection:
            def __init__(self):
                self.sock = None
                self.headers = {}
                self.sent = []
                self.request = None
                self.closed = False
            def connect(self): pass
            def putrequest(self, method, url):
                self.request = (method, url)
            def putheader(self, name, value):
                self.headers[name] = value
            def endheaders(self): pass
            def send(self, data):
                self.sent.append(data)
            def getresponse(self):
                return MockResponse()
            def close(self):
                self.closed = True
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "mock.flac"
            raw = b"fLaC" + b"x" * (core.UPLOAD_BLOCK + 5)
            p.write_bytes(raw)
            connection = MockConnection()
            with patch.object(core.http.client, "HTTPSConnection", return_value=connection):
                result = core.transcribe_segment(p, "fake", "multi", core.Cancellation(),
                                                lambda _: None, lambda _: None, 1, 1)
            self.assertEqual(result, "Hello!")
            self.assertEqual(connection.headers["Authorization"], "Token fake")
            self.assertEqual(connection.headers["Content-Length"], str(len(raw)))
            self.assertEqual(b"".join(connection.sent), raw)
            self.assertGreater(len(connection.sent), 1)
            self.assertTrue(connection.closed)


class YouTubeSessionTests(unittest.TestCase):
    def test_cookie_options_only_for_https_youtube(self):
        self.assertEqual(core._youtube_cookie_options("https://www.youtube.com/watch?v=test", "firefox"),
                         {"cookiesfrombrowser": ("firefox",)})
        self.assertEqual(core._youtube_cookie_options("https://youtu.be/test", "edge"),
                         {"cookiesfrombrowser": ("edge",)})
        for url in ("http://youtube.com/watch?v=test", "https://youtube.com.invalid/test",
                    "https://evil.invalid/?next=https://youtube.com", "file:///test"):
            self.assertEqual(core._youtube_cookie_options(url, "firefox"), {})
        self.assertEqual(core._youtube_cookie_options("https://youtube.com/watch?v=test", ""), {})

    def test_cookie_jar_contains_only_youtube_domains(self):
        from http.cookiejar import Cookie, CookieJar
        jar = CookieJar()
        for domain in (".youtube.com", "www.youtube.com", ".google.com",
                       ".example.test", ".youtube.com.example.test", "youtu.be"):
            jar.set_cookie(Cookie(
                0, "test", "fake", None, False, domain, True, domain.startswith("."),
                "/", True, True, None, True, None, None, {}, False,
            ))
        core._restrict_youtube_cookies(jar)
        self.assertEqual({cookie.domain for cookie in jar},
                         {".youtube.com", "www.youtube.com", "youtu.be"})

    def test_download_session_mock_no_cookie_export(self):
        from http.cookiejar import Cookie, CookieJar
        calls = []
        with tempfile.TemporaryDirectory() as d:
            work = Path(d)
            class FakeYDL:
                def __init__(self, opts):
                    self.opts = opts
                    self.cookiejar = CookieJar()
                    for domain in (".youtube.com", ".other.example"):
                        self.cookiejar.set_cookie(Cookie(
                            0, "test", "fake", None, False, domain, True, True,
                            "/", True, True, None, True, None, None, {}, False,
                        ))
                    calls.append(opts)
                def __enter__(self): return self
                def __exit__(self, *_): pass
                def extract_info(self, url, download):
                    self_outer.assertEqual([cookie.domain for cookie in self.cookiejar], [".youtube.com"])
                    if download:
                        (work / "source.webm").write_bytes(b"fake")
                    return {"title": "Test", "age_limit": 0, "availability": "public"}
            self_outer = self
            with patch("yt_dlp.YoutubeDL", side_effect=FakeYDL):
                result, title = core.download_audio("https://youtube.com/watch?v=test", work,
                    core.Cancellation(), lambda _: None, lambda _: None, youtube_browser="firefox")
            self.assertEqual(title, "Test")
            self.assertTrue(result.is_file())
            for opts in calls:
                self.assertEqual(opts["cookiesfrombrowser"], ("firefox",))
                self.assertNotIn("cookiefile", opts)

    def test_explicit_restricted_video_rejected(self):
        for info in ({"availability": "private"}, {"availability": "premium_only"},
                     {"availability": "subscriber_only"}, {"age_limit": 18}):
            with self.assertRaises(core.TranscriptionError):
                core._valid_video(info)


class WebsiteSupportTests(unittest.TestCase):
    def test_installed_extractors_match_individual_media_urls(self):
        from yt_dlp.extractor import gen_extractor_classes
        examples = [
            ("TikTok", "https://www.tiktok.com/@example/video/1234567890123456789"),
            ("TikTokVM", "https://vm.tiktok.com/ZMExample/"),
            ("TikTokVM", "https://vt.tiktok.com/ZMExample/"),
            ("VK", "https://vkvideo.ru/video-123456_123456789"),
            ("Rutube", "https://rutube.ru/video/0123456789abcdef0123456789abcdef/"),
            ("Vimeo", "https://vimeo.com/123456789"),
            ("Dailymotion", "https://www.dailymotion.com/video/x123abc"),
            ("Instagram", "https://www.instagram.com/reel/C0ExampleId/"),
            ("Soundcloud", "https://soundcloud.com/example/sample"),
            ("TwitchVod", "https://www.twitch.tv/videos/1234567890"),
        ]
        extractors = gen_extractor_classes()
        for expected, url in examples:
            with self.subTest(extractor=expected, url=url):
                self.assertEqual(core.source_kind(url), ("url", url))
                actual = next(ie.ie_key() for ie in extractors if ie.suitable(url))
                self.assertEqual(actual, expected)
                self.assertEqual(core._youtube_cookie_options(url, "firefox"), {})

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg missing")
    def test_video_only_download_format_fallback(self):
        """A generic website provides a combined video/audio file (not audio-only)."""
        import subprocess
        class Handler(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *_):
                pass
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            video = folder / "test.mp4"
            # Create an original synthetic test video; no external media or protected content.
            subprocess.run([
                shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "color=c=black:s=64x64:r=5",
                "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                "-t", "1", "-c:v", "mpeg4", "-c:a", "aac", str(video),
            ], check=True)
            server = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0), functools.partial(Handler, directory=d))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def fake(path, api_key, language, *args):
                    self.assertTrue(path.read_bytes().startswith(b"fLaC"))
                    return "Тест."
                url = f"http://127.0.0.1:{server.server_port}/test.mp4"
                with patch.object(core, "transcribe_segment", side_effect=fake):
                    result = core.run_job(core.Job(url, "fake", "multi", folder, "firefox"),
                        core.Cancellation(), lambda _: None, lambda _: None)
                self.assertEqual(result.text, "Тест.")
                self.assertTrue(result.file_path.is_file())
                self.assertTrue(video.is_file())
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
