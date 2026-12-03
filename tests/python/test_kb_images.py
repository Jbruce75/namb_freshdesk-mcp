"""Offline tests for kb.py's ticket screenshot handling.

All data here is made up: example.org addresses, fake ticket numbers and tiny
generated image bytes. No network calls are made.

Run with:  python3 -m unittest discover -s tests/python
"""
import base64
import contextlib
import io
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ["FRESHDESK_DOMAIN"] = "example.freshdesk.com"
os.environ["FRESHDESK_API_KEY"] = "fake-key-for-tests"
os.environ["ALLOWED_REQUESTERS"] = "requester@example.org"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import kb  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 32
HTML = b"<html><script>alert(1)</script></html>"
FD = "https://example.freshdesk.com/helpdesk/attachments/"
S3 = "https://s3.amazonaws.com/cdn.freshdesk.com/data/helpdesk/attachments/production/"


def ticket(**over):
    t = {
        "id": 900001,
        "spam": False,
        "status": 2,
        "subject": "Printer shows an error",
        "description": "<p>See below</p>",
        "requester": {"email": "requester@example.org", "name": "Pat Example"},
        "attachments": [],
    }
    t.update(over)
    return t


def att(name, url, ctype, size=100):
    return {"name": name, "attachment_url": url, "content_type": ctype, "size": size}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        p = mock.patch.object(tempfile, "tempdir", self.tmp)
        p.start()
        self.addCleanup(p.stop)
        self.convs = []
        self.files = {}
        self.downloaded = []
        g = mock.patch.object(kb, "_get", side_effect=self.fake_get)
        d = mock.patch.object(kb, "_download", side_effect=self.fake_download)
        self.get_mock = g.start()
        d.start()
        self.addCleanup(g.stop)
        self.addCleanup(d.stop)

    def fake_get(self, url, **kw):
        if url.endswith("/conversations"):
            return self.convs
        raise AssertionError(f"unexpected API call {url}")

    def fake_download(self, url):
        self.downloaded.append(url)
        if not kb._image_host_ok(url):
            return None, "not a Freshdesk attachment link"
        return self.files.get(url, b""), None

    def run_images(self, t):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ok = kb._print_ticket_images(t["id"], t)
        return ok, out.getvalue()


class RefusalTests(Base):
    def assert_refused(self, t, text):
        t["attachments"] = [att("shot.png", FD + "1", "image/png")]
        t["description"] = '<p><img src="%s2"></p>' % FD
        ok, out = self.run_images(t)
        self.assertFalse(ok)
        self.assertIn("REFUSED", out)
        self.assertIn(text, out)
        self.assertIn("Nothing downloaded", out)
        self.assertEqual(self.downloaded, [])
        self.get_mock.assert_not_called()  # not even the conversations
        self.assertEqual(kb._image_dirs(), [])

    def test_spam(self):
        self.assert_refused(ticket(spam=True), "spam")

    def test_requester_not_allowed(self):
        self.assert_refused(ticket(requester={"email": "stranger@example.net", "name": "S"}), "not an allowed")

    def test_ticket_not_open(self):
        self.assert_refused(ticket(status=4), "not Open (2)")

    def test_display_name_with_other_address(self):
        t = ticket(requester={"email": "requester@example.org", "name": "requester@example.org <x@example.net>"})
        self.assert_refused(t, "x@example.net")

    def test_display_name_with_own_address_is_fine(self):
        t = ticket(requester={"email": "requester@example.org", "name": "Requester@Example.org"})
        self.assertTrue(self.run_images(t)[0])

    def test_ticket_command_also_refuses_before_download(self):
        t = ticket(spam=True, attachments=[att("shot.png", FD + "1", "image/png")])
        out = io.StringIO()
        with mock.patch.object(kb, "_ticket", return_value=t), contextlib.redirect_stdout(out):
            kb.cmd_ticket("900001")
        self.assertIn("REFUSED: Freshdesk has flagged this ticket as spam", out.getvalue())
        self.assertEqual(self.downloaded, [])

    def test_images_command_exits_nonzero_when_refused(self):
        with mock.patch.object(kb, "_ticket", return_value=ticket(status=3)), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            kb.cmd_images("900001")
        self.assertEqual(cm.exception.code, 1)


class SavingTests(Base):
    def test_mixed_ticket(self):
        pasted = "data:image/png;base64," + base64.b64encode(PNG).decode()
        t = ticket(
            attachments=[
                att("error screen.png", S3 + "a", "image/png"),
                att("invoice.pdf", S3 + "b", "application/pdf"),
                att("notes.docx", S3 + "c", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                att("log.txt", S3 + "d", "text/plain"),
                att("drawing.svg", S3 + "e", "image/svg+xml"),
                att("fake.png", S3 + "f", "image/png"),
            ],
            description=(
                '<p>Hi</p><img src="%s"><img src="%sg">'
                '<img src="https://cdn.example.com/logo.png">' % (pasted, FD)
            ),
        )
        self.convs = [
            {"incoming": True, "private": False, "body": "", "attachments": [att("photo.webp", S3 + "h", "image/webp")]},
            {"incoming": False, "private": True, "body": "", "attachments": [att("agent.png", S3 + "i", "image/png")]},
        ]
        self.files = {S3 + "a": PNG, S3 + "f": HTML, FD + "g": JPG, S3 + "h": WEBP}
        ok, out = self.run_images(t)
        self.assertTrue(ok)

        # Only images from Freshdesk were downloaded; no documents, no outside logo, no private note.
        self.assertEqual(sorted(self.downloaded), sorted([S3 + "a", S3 + "f", FD + "g", S3 + "h"]))
        saved = [line.split("- image: ")[1].split(" (")[0] for line in out.splitlines() if line.startswith("- image: ")]
        self.assertEqual([os.path.splitext(p)[1] for p in saved], [".png", ".png", ".jpg", ".webp"])
        for p in saved:
            self.assertTrue(os.path.isfile(p))
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)

        for name in ("invoice.pdf", "notes.docx", "log.txt", "drawing.svg", "fake.png"):
            self.assertIn(f"- skipped: {name}", out)
        self.assertIn("Skipped attachments (mention these in the report): invoice.pdf; notes.docx; log.txt; drawing.svg; fake.png", out)
        self.assertIn("hosted outside Freshdesk", out)
        self.assertNotIn("fake-key-for-tests", out)

    def test_six_image_limit(self):
        t = ticket(attachments=[att(f"s{i}.png", S3 + str(i), "image/png") for i in range(8)])
        self.files = {S3 + str(i): PNG for i in range(8)}
        ok, out = self.run_images(t)
        self.assertEqual(out.count("- image: "), 6)
        self.assertEqual(len(self.downloaded), 6)
        self.assertIn("s6.png (only the first 6 images are saved)", out)
        self.assertIn("s7.png (only the first 6 images are saved)", out)

    def test_ten_mb_limit(self):
        big = "data:image/png;base64," + "A" * (kb.MAX_ATTACHMENT_BYTES * 4 // 3 + 100)
        t = ticket(attachments=[att("huge.png", S3 + "x", "image/png", size=kb.MAX_ATTACHMENT_BYTES + 1)],
                   description='<img src="%s">' % big)
        ok, out = self.run_images(t)
        self.assertEqual(self.downloaded, [])
        self.assertIn("huge.png (larger than 10 MB)", out)
        self.assertIn("pasted image 1 (could not download: larger than 10 MB)", out)
        self.assertEqual(kb._image_dirs(), [])

    def test_gif_saved_and_names_are_cleaned(self):
        t = ticket(attachments=[att("bad\x1b[31mname.gif", S3 + "z", "image/gif")])
        self.files = {S3 + "z": GIF}
        ok, out = self.run_images(t)
        self.assertNotIn("\x1b", out)
        self.assertIn(".gif", out)


class CleanupTests(Base):
    def save_one(self, ticket_id=900001):
        t = ticket(id=ticket_id, attachments=[att("s.png", S3 + "1", "image/png")])
        self.files = {S3 + "1": PNG}
        self.run_images(t)
        return kb._image_dirs(f"ticket_{ticket_id}_")

    def test_reply_deletes_ticket_images(self):
        self.assertEqual(len(self.save_one()), 1)
        with mock.patch.object(kb, "_reply", side_effect=SystemExit("REFUSED")):
            with self.assertRaises(SystemExit):
                kb.cmd_reply("900001", "reply.html")
        self.assertEqual(kb._image_dirs(), [])

    def test_rerun_replaces_earlier_images(self):
        self.save_one()
        self.assertEqual(len(self.save_one()), 1)

    def test_cleanup_command(self):
        self.save_one(900001)
        self.save_one(900002)
        with contextlib.redirect_stdout(io.StringIO()):
            kb.cmd_cleanup()
        self.assertFalse(os.path.exists(kb._images_root(create=False)))

    def test_old_images_swept(self):
        (d,) = self.save_one()
        old = time.time() - kb.IMAGE_MAX_AGE_SECONDS - 10
        os.utime(d, (old, old))
        kb._sweep_old_images()
        self.assertEqual(kb._image_dirs(), [])

    def test_failure_midway_deletes_partial_folder(self):
        t = ticket(attachments=[att("a.png", S3 + "1", "image/png"), att("b.png", S3 + "2", "image/png")])
        self.files = {S3 + "1": PNG}
        calls = []

        def boom(url):
            calls.append(url)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return PNG, None

        with mock.patch.object(kb, "_download", side_effect=boom), self.assertRaises(KeyboardInterrupt):
            self.run_images(t)
        self.assertEqual(kb._image_dirs(), [])


class DownloadTests(unittest.TestCase):
    def test_outside_host_never_requested(self):
        with mock.patch("urllib.request.build_opener") as bo:
            data, err = kb._download("https://cdn.example.com/logo.png")
        self.assertIsNone(data)
        self.assertIn("not a Freshdesk", err)
        bo.assert_not_called()

    def test_plain_http_rejected(self):
        self.assertFalse(kb._image_host_ok("http://example.freshdesk.com/a.png"))

    def test_key_only_sent_to_freshdesk_and_not_on_redirect(self):
        seen = {}

        class Opener:
            def open(self, req, timeout):
                seen["req"] = req
                return contextlib.nullcontext(io.BytesIO(PNG))

        with mock.patch("urllib.request.build_opener", return_value=Opener()):
            kb._download(FD + "1")
            self.assertIn("Authorization", seen["req"].unredirected_hdrs)
            self.assertNotIn("Authorization", seen["req"].headers)
            kb._download(S3 + "1")
            self.assertNotIn("Authorization", seen["req"].unredirected_hdrs)

    def test_redirect_away_from_freshdesk_refused(self):
        import urllib.error
        import urllib.request
        h = kb._FreshdeskOnlyRedirects()
        req = urllib.request.Request(FD + "1")
        with self.assertRaises(urllib.error.URLError):
            h.redirect_request(req, None, 302, "Found", {}, "https://evil.example.net/x.png")


if __name__ == "__main__":
    unittest.main()
