from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kira.google_photos_web import GooglePhotosWebError, GooglePhotosWebService
from kira.google_signin import GoogleSignInError


class FakePayload:
    counter = 0

    def __init__(self, kind: str, **values: object) -> None:
        type(self).counter += 1
        self.kind = kind
        self.payload_id = f"payload-{type(self).counter}"
        for key, value in values.items():
            setattr(self, key, value)


class FakePayloads:
    @staticmethod
    def GetAlbumsPage(page_id=None, page_size=100):
        return FakePayload("albums", page_id=page_id, page_size=page_size)

    @staticmethod
    def GetAlbumPage(media_key, page_id=None):
        return FakePayload("members", media_key=media_key, page_id=page_id)

    @staticmethod
    def RemoveItemsFromAlbum(keys):
        return FakePayload("remove", keys=keys)

    @staticmethod
    def GetItemInfo(media_key):
        return FakePayload("info", media_key=media_key)

    @staticmethod
    def GetItemInfoExt(media_key):
        return FakePayload("info_ext", media_key=media_key)

    @staticmethod
    def AddItemsToExistingAlbum(media_keys, album_media_key):
        return FakePayload("add_existing", media_keys=media_keys, album_media_key=album_media_key)

    @staticmethod
    def AddItemsToExistingSharedAlbum(media_keys, album_media_key):
        return FakePayload("add_shared", media_keys=media_keys, album_media_key=album_media_key)

    @staticmethod
    def AddItemsToNewAlbum(media_keys, album_title):
        return FakePayload("add_new", media_keys=media_keys, album_title=album_title)

    @staticmethod
    def CreateAlbum(album_title):
        return FakePayload("create_album", album_title=album_title)

    @staticmethod
    def SetArchive(dedup_keys):
        return FakePayload("archive", dedup_keys=dedup_keys)

    @staticmethod
    def GetRemoteMatchesByHash(hashes):
        return FakePayload("remote_matches", hashes=hashes)


class FakeSession:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeClient:
    instances = []
    include_existing_album = True
    duplicate_existing_album = False
    existing_album_shared = False
    membership_visibility_delay = 0
    archive_visibility_delay = 0

    def __init__(self, cookies_path, account_index=0) -> None:
        self.cookies = Path(cookies_path).read_text(encoding="utf-8")
        self.account_index = account_index
        self.global_data = {"oPEP7c": "photographer@example.com"}
        self.session = FakeSession()
        self.added_album = False
        self.members = {"old": "album-old", "manual": "album-manual"}
        self.album_title = "Trips"
        self.album_exists = type(self).include_existing_album
        self.archived = False
        self.calls = []
        self.request_batches = []
        type(self).instances.append(self)

    def send_api_request(self, payloads):
        many = isinstance(payloads, list)
        values = payloads if many else [payloads]
        self.request_batches.append([payload.kind for payload in values])
        responses = []
        for payload in values:
            self.calls.append(payload)
            if payload.kind == "albums":
                data = SimpleNamespace(
                    items=(
                        [
                            SimpleNamespace(
                                media_key="album-1",
                                title=self.album_title,
                                item_count=4,
                                is_shared=type(self).existing_album_shared,
                            )
                        ]
                        + (
                            [
                                SimpleNamespace(
                                    media_key="album-2", title=self.album_title, item_count=2, is_shared=False
                                )
                            ]
                            if type(self).duplicate_existing_album
                            else []
                        )
                    )
                    if self.album_exists
                    else [],
                    next_page_id=None,
                )
            elif payload.kind == "members":
                data = SimpleNamespace(
                    media_key="album-1",
                    title=self.album_title,
                    auth_key=None,
                    next_page_id=None,
                    items=[SimpleNamespace(dedup_key=k, media_key=v) for k, v in self.members.items()],
                )
            elif payload.kind == "remove":
                self.members = {k: v for k, v in self.members.items() if v not in payload.keys}
                data = []
            elif payload.kind == "info":
                archived = self.archived
                if archived and type(self).archive_visibility_delay:
                    type(self).archive_visibility_delay -= 1
                    archived = False
                data = SimpleNamespace(dedup_key=f"dedup:{payload.media_key}", is_archived=archived)
            elif payload.kind == "info_ext":
                album_visible = self.added_album
                if album_visible and type(self).membership_visibility_delay:
                    type(self).membership_visibility_delay -= 1
                    album_visible = False
                data = SimpleNamespace(
                    albums=[SimpleNamespace(media_key="album-1", title=self.album_title)] if album_visible else []
                )
            elif payload.kind == "create_album":
                self.album_exists = True
                self.album_title = payload.album_title
                data = [["album-1"]]
            elif payload.kind in {"add_existing", "add_shared", "add_new"}:
                self.added_album = True
                for key in payload.media_keys:
                    self.members[key] = f"album-{key}"
                if payload.kind == "add_new":
                    self.album_title = payload.album_title
                data = []
            elif payload.kind == "archive":
                self.archived = True
                data = []
            elif payload.kind == "remote_matches":
                data = [
                    SimpleNamespace(hash=value, media_key=f"media:{value}", dedup_key=f"dedup:{value}")
                    for value in payload.hashes
                    if not value.startswith("missing")
                ]
            else:
                raise AssertionError(payload.kind)
            responses.append(SimpleNamespace(response_id=payload.payload_id, data=data))
        return responses if many else responses[0]


class GooglePhotosWebServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.service = GooglePhotosWebService(self.root, FakeClient, FakePayloads)
        self.cookies = self.root / "cookies.txt"
        self.cookies.write_text(
            "# Netscape HTTP Cookie File\n.google.com\tTRUE\t/\tTRUE\t0\tSID\tsecret-session\n", encoding="utf-8"
        )
        FakeClient.instances.clear()
        FakeClient.include_existing_album = True
        FakeClient.duplicate_existing_album = False
        FakeClient.existing_album_shared = False
        FakeClient.membership_visibility_delay = 0
        FakeClient.archive_visibility_delay = 0

    def tearDown(self) -> None:
        self.service.close()
        self.temp.cleanup()

    def test_original_download_checks_identity_type_size_and_quality(self) -> None:
        payload = b"original"
        digest = base64.urlsafe_b64encode(hashlib.sha1(payload).digest()).decode().rstrip("=")
        item = {"media_key": "a", "dedup_key": digest, "size": len(payload), "original_quality": True}
        cancelled = threading.Event()
        url = "https://lh3.google.com/download"

        def rpc(requests):
            return [
                SimpleNamespace(
                    response_id=request.payload_id,
                    data=SimpleNamespace(
                        media_key=request.media_key,
                        dedup_key=digest,
                        trash_timestamp=None,
                        download_original_url=url,
                        download_url="alternate",
                        live_photo_video_download_url="video" if request.media_key == "live" else None,
                    ),
                )
                for request in reversed(requests)
            ]

        with patch.object(self.service, "_client") as client:
            client.return_value.__enter__.return_value = (SimpleNamespace(send_api_request=rpc), FakePayloads)
            changed = {**item, "media_key": "b", "dedup_key": "old"}
            self.assertEqual(
                list(self.service.original_batches([item, changed], cancelled)), [[(item, url), (changed, "")]]
            )
            live = {**item, "media_key": "live"}
            self.assertEqual(
                list(self.service.original_batches([live], cancelled)),
                [[({**live, "live": True}, url), ({**live, "motion": True}, "video")]],
            )
        with patch.object(self.service, "_media_session") as session:
            response = session.return_value.get.return_value.__enter__.return_value
            response.status_code = 200
            response.headers = {"Content-Type": "image/jpeg"}
            response.iter_content.return_value = [payload[:3], payload[3:]]

            def download(name, **changes):
                return self.service.download_original({**item, **changes}, url, self.root / name, cancelled)

            self.assertEqual(download("full"), (hashlib.sha256(payload).hexdigest(), True))
            self.assertEqual((self.root / "full").read_bytes(), payload)
            with self.assertRaises(GooglePhotosWebError):
                download("short", size=100)
            with self.assertRaises(GooglePhotosWebError):
                download("changed", dedup_key="different")
            self.assertFalse(download("compressed", dedup_key="different", original_quality=False)[1])
            self.assertTrue(download("still.jpg", size=100, live=True)[1])
            response.headers = {"Content-Type": "video/quicktime", "Content-Length": str(len(payload))}
            self.assertFalse(download("clip.mov", size=100, motion=True)[1])
            response.headers = {"Content-Type": "text/html"}
            with self.assertRaises(GooglePhotosWebError):
                download("signin")
            self.assertFalse((self.root / "signin").exists())

    def test_video_download_resolves_verified_base_url_and_checks_video_bytes(self) -> None:
        data = b"original video"
        base = "https://photos.fife.usercontent.google.com/media"
        digest = base64.urlsafe_b64encode(hashlib.sha1(data).digest()).decode().rstrip("=")
        item = {
            "media_key": "clip",
            "dedup_key": digest,
            "video": True,
            "thumbnail_url": base,
            "size": len(data),
            "original_quality": True,
        }
        cancelled = threading.Event()

        def rpc(requests):
            return [
                SimpleNamespace(
                    response_id=req.payload_id,
                    data=SimpleNamespace(
                        media_key=req.media_key,
                        dedup_key=digest,
                        trash_timestamp=None,
                        download_original_url=None,
                        download_url=None,
                        live_photo_video_download_url=None,
                    ),
                )
                for req in reversed(requests)
            ]

        with patch.object(self.service, "_client") as client:
            client.return_value.__enter__.return_value = (SimpleNamespace(send_api_request=rpc), FakePayloads)
            stale = {**item, "media_key": "stale", "dedup_key": "old"}
            self.assertEqual(
                list(self.service.original_batches([item, stale], cancelled)), [[(item, base + "=dv"), (stale, "")]]
            )
        with patch.object(self.service, "_media_session") as session:
            response = session.return_value.get.return_value.__enter__.return_value
            response.status_code = 200
            response.headers = {"Content-Type": "video/mp4", "Content-Length": str(len(data))}
            response.iter_content.return_value = [data]

            def download(name, **changes):
                return self.service.download_original({**item, **changes}, base + "=dv", self.root / name, cancelled)

            self.assertEqual(download("clip.mp4"), (hashlib.sha256(data).hexdigest(), True))
            with self.assertRaisesRegex(GooglePhotosWebError, "match the original"):
                download("changed.mp4", dedup_key="changed")
            with self.assertRaisesRegex(GooglePhotosWebError, "unreadable video"):
                download("invalid.mp4", dedup_key="changed", original_quality=False)
            response.iter_content.return_value = [data[:-1]]
            with self.assertRaisesRegex(GooglePhotosWebError, "Incomplete"):
                download("short.mp4", original_quality=False)
            response.headers = {"Content-Type": "image/jpeg"}
            with self.assertRaisesRegex(GooglePhotosWebError, "requested media"):
                download("still.mp4")

    def test_recompressed_videos_are_checked_by_structure_without_the_decoder(self) -> None:
        def atom(name: bytes, body: bytes) -> bytes:
            return (len(body) + 8).to_bytes(4, "big") + name + body

        def movie(handler: bytes) -> bytes:
            return atom(b"moov", atom(b"trak", atom(b"mdia", atom(b"hdlr", bytes(8) + handler + bytes(12)))))

        head, media = atom(b"ftyp", b"isom" + bytes(4)), atom(b"mdat", b"frames" * 50)
        clip = self.root / "clip.mp4"
        with patch.dict("sys.modules", {"av": None}):
            for good in (head + movie(b"vide") + media, head + media + movie(b"vide")):
                clip.write_bytes(good)
                self.service._check_video(clip)
            whole = head + movie(b"vide") + media
            for bad in (whole[:-1], (head + media + movie(b"vide"))[:-1], head + movie(b"soun") + media, head, b"no"):
                clip.write_bytes(bad)
                with self.assertRaisesRegex(GooglePhotosWebError, "unreadable video"):
                    self.service._check_video(clip)

    def test_browser_sign_in_verifies_and_encrypts_the_session(self) -> None:
        browser = SimpleNamespace(
            wait_until_closed=lambda _deadline: True,
            session=lambda: (
                [{"domain": ".google.com", "name": "SID", "value": "automatic-session", "session": True}],
                2,
            ),
        )
        with (
            patch("kira.google_photos_web.find_browser", return_value="chrome.exe"),
            patch("kira.google_photos_web.GoogleSignInBrowser") as factory,
        ):
            factory.return_value.__enter__.return_value = browser
            self.service.start_sign_in()
            self.service._signin_thread.join(timeout=3)
        self.assertEqual(self.service.sign_in_status(), {"status": "completed"})
        self.assertTrue(self.service.status()["connected"])
        self.assertEqual(self.service.status()["account_index"], 2)
        self.assertNotIn("automatic-session", self.service.session_path.read_text(encoding="utf-8"))
        self.assertEqual(list(self.root.glob(".kira-google-web-*.txt")), [])

    def test_cookies_google_rotates_are_saved_back_into_the_session(self) -> None:
        from http.cookiejar import Cookie

        def cookie(domain: str, name: str, value: str) -> Cookie:
            return Cookie(0, name, value, None, False, domain, True, True, "/", True, True, None, False, None, None, {})

        self.service.import_session(self.cookies)
        before = self.service.session_path.read_text(encoding="utf-8")
        self.assertFalse(self.service._save_cookies([cookie(".google.com", "SID", "secret-session")]))
        self.assertEqual(self.service.session_path.read_text(encoding="utf-8"), before)
        rotated = [cookie(".google.com", "__Secure-1PSIDTS", "fresh"), cookie(".example.com", "SID", "foreign")]
        self.assertTrue(self.service._save_cookies(rotated))
        self.assertNotIn("fresh", self.service.session_path.read_text(encoding="utf-8"))
        raw, _ = self.service._load_session()
        self.assertIn(b"__Secure-1PSIDTS	fresh", raw)
        self.assertIn(b"SID	secret-session", raw)
        self.assertNotIn(b"foreign", raw)
        self.assertEqual(self.service.status()["account_index"], 0)
        self.assertFalse(self.service.refresh_session(force=True))  # an injected client never calls Google

    def test_host_and_dotted_cookie_are_sent_only_once_per_path(self) -> None:
        raw = (
            b"# Netscape HTTP Cookie File\n"
            b"#HttpOnly_photos.google.com\tFALSE\t/\tTRUE\t0\tOSID\told\n"
            b"photos.google.com\tFALSE\t/u\tTRUE\t0\tOSID\tother-path\n"
            b".photos.google.com\tTRUE\t/\tTRUE\t0\tOSID\tnew\n"
        )
        with self.service._temporary_cookie_file(raw) as path:
            normalized = path.read_bytes()
        self.assertNotIn(b"old", normalized)
        self.assertIn(b"other-path", normalized)
        self.assertIn(b"new", normalized)

    def test_ipad_archive_rechecks_account_favorite_visibility_and_selection(self) -> None:
        pair = {
            "old": {"media_key": "a", "dedup_key": "da"},
            "new": {"media_key": "b", "dedup_key": "db"},
            "description": "Trip / Shot",
        }
        info = {
            k: SimpleNamespace(
                media_key=k,
                dedup_key="d" + k,
                is_archived=False,
                is_partial_upload=False,
                is_favorite=False,
                description_full="Trip / Shot",
                timestamp=123,
                trash_timestamp=None,
                live_photo_duration=None,
                video_duration=None,
                is_original_quality=True,
                res_width=w,
                res_height=w,
            )
            for k, w in (("a", 500), ("b", 2000))
        }
        archived = []

        def rpc(requests):
            if not isinstance(requests, list):
                archived.extend(requests.dedup_keys)
                info["a"].is_archived = True
                return
            return [SimpleNamespace(response_id=r.payload_id, data=info[r.media_key]) for r in reversed(requests)]

        client = SimpleNamespace(send_api_request=rpc, global_data={"oPEP7c": "account"})
        with patch.object(self.service, "_client") as context:
            context.return_value.__enter__.return_value = (client, FakePayloads)
            archive = self.service.archive_ipad_previews
            with self.assertRaises(GooglePhotosWebError):
                archive([pair], "other", bool)
            for key, field, value in (
                ("a", "is_favorite", True),
                ("b", "is_archived", True),
                ("b", "trash_timestamp", 1),
                ("b", "timestamp", 999),
                ("b", "is_partial_upload", True),
                ("a", "description_full", "personal"),
                ("b", "dedup_key", "other"),
                ("b", "res_width", 400),
            ):
                with patch.object(info[key], field, value):
                    self.assertEqual(archive([pair], "account", bool), [])
            self.assertEqual(archive([pair], "account", lambda _: False), [])
            self.assertEqual(archived, [])
            self.assertEqual(archive([pair], "account", bool), ["a"])
            self.assertEqual(archived, ["da"])

    def test_disconnect_during_verification_cannot_restore_the_connection(self) -> None:
        verifying, release = threading.Event(), threading.Event()
        browser = SimpleNamespace(
            wait_until_closed=lambda _deadline: True,
            session=lambda: (
                [{"domain": ".google.com", "name": "SID", "value": "cancelled-session", "session": True}],
                0,
            ),
        )
        verify = self.service._verified_session

        def delayed_verification(*args):
            wrapper = verify(*args)
            verifying.set()
            release.wait(3)
            return wrapper

        with (
            patch("kira.google_photos_web.find_browser", return_value="chrome.exe"),
            patch("kira.google_photos_web.GoogleSignInBrowser") as factory,
            patch.object(self.service, "_verified_session", side_effect=delayed_verification),
        ):
            factory.return_value.__enter__.return_value = browser
            self.service.start_sign_in()
            try:
                self.assertTrue(verifying.wait(3))
                original_thread = self.service._signin_thread
                self.service.start_sign_in()
                self.assertIs(self.service._signin_thread, original_thread)
                self.service.disconnect()
            finally:
                release.set()
                self.service._signin_thread.join(timeout=3)
        self.assertEqual(self.service.sign_in_status()["status"], "cancelled")
        self.assertFalse(self.service.session_path.exists())

    def test_browser_failure_leaves_existing_connection_intact(self) -> None:
        self.service.import_session(self.cookies)
        stored = self.service.session_path.read_bytes()
        with (
            patch("kira.google_photos_web.find_browser", return_value="chrome.exe"),
            patch("kira.google_photos_web.GoogleSignInBrowser") as factory,
        ):
            factory.return_value.__enter__.side_effect = GoogleSignInError("Browser could not open.")
            self.service.start_sign_in()
            self.service._signin_thread.join(timeout=3)
        self.assertEqual(self.service.sign_in_status(), {"status": "failed", "error": "Browser could not open."})
        self.assertEqual(self.service.session_path.read_bytes(), stored)

    def test_sign_in_reports_a_missing_browser(self) -> None:
        with patch("kira.google_photos_web.find_browser", return_value=None):
            with self.assertRaisesRegex(GooglePhotosWebError, "Install Google Chrome or Microsoft Edge"):
                self.service.start_sign_in()

    def test_session_import_is_verified_and_stored_without_plaintext_cookie(self) -> None:
        status = self.service.import_session(self.cookies, account_index=1)

        self.assertTrue(status["connected"])
        self.assertEqual(status["account"], "photographer@example.com")
        self.assertEqual(status["account_index"], 1)
        stored = self.service.session_path.read_text(encoding="utf-8")
        self.assertNotIn("secret-session", stored)
        self.assertNotIn(str(self.cookies), stored)
        self.assertTrue(FakeClient.instances[0].session.closed)
        self.assertEqual(list(self.root.glob(".kira-google-web-*.txt")), [])

    def test_json_cookie_export_is_normalized_without_persisting_plaintext(self) -> None:
        json_export = self.root / "photos.google.com.json"
        json_export.write_text(
            json.dumps(
                {
                    "cookies": [
                        {
                            "domain": ".google.com",
                            "expirationDate": 2_000_000_000,
                            "hostOnly": False,
                            "httpOnly": True,
                            "name": "SID",
                            "path": "/",
                            "secure": True,
                            "session": False,
                            "value": "json-secret-session",
                        },
                        {"domain": ".example.com", "name": "unrelated", "path": "/", "value": "excluded-secret"},
                    ]
                }
            ),
            encoding="utf-8",
        )

        status = self.service.import_session(json_export)

        self.assertTrue(status["connected"])
        temporary_cookie_text = FakeClient.instances[0].cookies
        self.assertTrue(temporary_cookie_text.startswith("# Netscape HTTP Cookie File"))
        self.assertIn("#HttpOnly_.google.com\tTRUE\t/\tTRUE\t2000000000", temporary_cookie_text)
        self.assertNotIn("excluded-secret", temporary_cookie_text)
        stored = self.service.session_path.read_text(encoding="utf-8")
        self.assertNotIn("json-secret-session", stored)
        self.assertEqual(list(self.root.glob(".kira-google-web-*.txt")), [])

    def test_list_albums_uses_encrypted_session(self) -> None:
        self.service.import_session(self.cookies)
        albums = self.service.list_albums()

        self.assertEqual(albums, [{"media_key": "album-1", "title": "Trips", "item_count": 4, "shared": False}])

    def test_remote_hash_matching_is_content_based_and_batched(self) -> None:
        self.service.import_session(self.cookies)
        self.service.HASH_BATCH_SIZE = 2

        matches = self.service.find_remote_matches(["hash-a", "missing-b", "hash-c", "hash-a"])

        self.assertEqual([item["content_hash"] for item in matches], ["hash-a", "hash-c"])
        calls = [call for call in FakeClient.instances[-1].calls if call.kind == "remote_matches"]
        self.assertEqual([call.hashes for call in calls], [["hash-a", "missing-b"], ["hash-c"]])

    def test_organize_adds_to_album_then_archives_and_verifies(self) -> None:
        self.service.import_session(self.cookies)
        result = self.service.organize(["media-1", "media-2", "media-1"], "Trips", archive=True)

        self.assertEqual(result["album"], {"title": "Trips", "media_key": "album-1"})
        self.assertEqual([item["google_media_key"] for item in result["items"]], ["media-1", "media-2"])
        self.assertTrue(all(item["album_added"] and item["archived"] for item in result["items"]))
        calls = FakeClient.instances[-1].calls
        add_call = next(call for call in calls if call.kind == "add_existing")
        archive_call = next(call for call in calls if call.kind == "archive")
        self.assertEqual(add_call.media_keys, ["media-1", "media-2"])
        self.assertEqual(archive_call.dedup_keys, ["dedup:media-1", "dedup:media-2"])
        self.assertLess(
            next(index for index, call in enumerate(calls) if call.kind == "add_existing"),
            next(index for index, call in enumerate(calls) if call.kind == "archive"),
        )

    def test_organize_batches_metadata_reads_but_mutates_once(self) -> None:
        self.service.import_session(self.cookies)
        keys = [f"media-{index}" for index in range(205)]

        self.service.organize(keys, "Trips", archive=True)

        client = FakeClient.instances[-1]
        info_batches = [batch for batch in client.request_batches if batch[0] == "info"]
        extended_batches = [batch for batch in client.request_batches if batch[0] == "info_ext"]
        self.assertEqual([len(batch) for batch in info_batches], [100, 100, 5, 100, 100, 5])
        self.assertEqual([len(batch) for batch in extended_batches], [100, 100, 5])
        self.assertEqual(sum(call.kind == "add_existing" for call in client.calls), 1)
        self.assertEqual(sum(call.kind == "archive" for call in client.calls), 1)

    def test_organize_waits_for_google_read_visibility_without_repeating_mutations(self) -> None:
        self.service.import_session(self.cookies)
        self.service.VERIFY_INTERVAL_SECONDS = 0
        FakeClient.membership_visibility_delay = 1
        FakeClient.archive_visibility_delay = 1

        result = self.service.organize(["media-1"], "Trips", archive=True)

        client = FakeClient.instances[-1]
        self.assertEqual(result["items"][0]["status"], "complete")
        self.assertEqual(sum(call.kind == "add_existing" for call in client.calls), 1)
        self.assertEqual(sum(call.kind == "archive" for call in client.calls), 1)
        self.assertEqual(sum(call.kind == "info_ext" for call in client.calls), 2)

    def test_organize_creates_missing_album_with_first_add(self) -> None:
        self.service.import_session(self.cookies)
        FakeClient.include_existing_album = False
        result = self.service.organize(["media-1"], "New album", archive=False)

        self.assertEqual(result["album"], {"title": "New album", "media_key": "album-1"})
        self.assertFalse(result["items"][0]["archived"])
        calls = [call.kind for call in FakeClient.instances[-1].calls]
        self.assertIn("create_album", calls)
        self.assertIn("add_existing", calls)

    def test_import_skips_shared_or_ambiguous_albums(self) -> None:
        self.service.import_session(self.cookies)
        for option in ("duplicate_existing_album", "existing_album_shared"):
            with self.subTest(option=option), patch.object(FakeClient, option, True):
                with self.assertRaisesRegex(GooglePhotosWebError, "shared or ambiguous"):
                    self.service.organize(["media-1"], "Trips", archive=True)
                self.assertFalse(
                    {"add_shared", "add_existing", "archive"} & {call.kind for call in FakeClient.instances[-1].calls}
                )

    def test_duplicate_album_titles_use_existing_album(self) -> None:
        self.service.import_session(self.cookies)
        FakeClient.duplicate_existing_album = True

        album = self.service.ensure_album("Trips")

        self.assertEqual(album["media_key"], "album-1")

    def test_final_album_verifies_before_pruning_only_managed_album_items(self) -> None:
        self.service.import_session(self.cookies)
        previous = {"album": "album-1", "keys": ["old"]}
        result = self.service.sync_final_album("Trips", {"new": "new"}, previous, prune=True)
        client = FakeClient.instances[-1]
        self.assertEqual((result["added"], result["removed"]), (1, 1))
        self.assertEqual(client.members, {"new": "album-new", "manual": "album-manual"})
        self.assertEqual([call.keys for call in client.calls if call.kind == "remove"], [["album-old"]])
        self.assertEqual(
            [call.kind for call in client.calls], ["albums", "members", "add_existing", "members", "remove", "members"]
        )
        self.service.sync_final_album("Trips", {"old": "old"}, previous, prune=True)
        self.assertEqual([c.kind for c in FakeClient.instances[-1].calls], ["albums", "members"])
        self.service.VERIFY_ATTEMPTS = 1
        with self.assertRaisesRegex(GooglePhotosWebError, "did not confirm"):
            self.service.sync_final_album("Trips", {"unconfirmed": "new"}, previous, prune=True)
        self.assertFalse(any(c.kind == "remove" for c in FakeClient.instances[-1].calls))

    def test_final_album_refuses_shared_ambiguous_or_unrelated_album(self) -> None:
        self.service.import_session(self.cookies)
        for option in ("duplicate_existing_album", "existing_album_shared"):
            with patch.object(FakeClient, option, True), self.assertRaises(GooglePhotosWebError):
                self.service.sync_final_album("Trips", {"new": "new"}, {}, prune=True)
        with self.assertRaisesRegex(GooglePhotosWebError, "other photos"):
            self.service.sync_final_album("Trips", {"new": "new"}, {}, prune=True)

    def test_shared_existing_album_uses_shared_add_call(self) -> None:
        self.service.import_session(self.cookies)
        FakeClient.existing_album_shared = True

        self.service.organize(["media-1"], "Trips", archive=False)

        self.assertIn("add_shared", [call.kind for call in FakeClient.instances[-1].calls])

    def test_disconnect_removes_stored_session(self) -> None:
        self.service.import_session(self.cookies)
        status = self.service.disconnect()

        self.assertFalse(status["connected"])
        self.assertFalse(self.service.session_path.exists())

    def test_stored_session_metadata_contains_no_cookie_source_path(self) -> None:
        self.service.import_session(self.cookies)
        wrapper = json.loads(self.service.session_path.read_text(encoding="utf-8"))
        self.assertNotIn("cookies_path", wrapper)

    def test_expired_session_has_clear_error(self) -> None:
        self.service.import_session(self.cookies)

        class ExpiredClient:
            def __init__(self, *_args, **_kwargs):
                raise IndexError("missing signed-in page data")

        self.service._client_factory = ExpiredClient
        with self.assertRaisesRegex(GooglePhotosWebError, "session expired"):
            self.service.list_albums()
        # A saved but rejected session no longer counts as connected until the next sign-in.
        self.assertEqual((self.service.status()["connected"], self.service.status()["expired"]), (False, True))
        self.service._client_factory = FakeClient
        self.service.import_session(self.cookies)
        self.assertEqual((self.service.status()["connected"], self.service.status()["expired"]), (True, False))

    def test_check_verifies_imported_cookie_json(self) -> None:
        self.service.import_session(self.cookies)
        self.service.check()

    def test_check_reports_missing_and_unreadable_cookie_json(self) -> None:
        with self.assertRaisesRegex(GooglePhotosWebError, "Sign in to Google Photos"):
            self.service.check()
        self.service.session_path.write_text("{broken", encoding="utf-8")
        self.assertFalse(self.service.status()["connected"])
        with self.assertRaisesRegex(GooglePhotosWebError, "unreadable"):
            self.service.check()

    def test_check_rejects_raw_cookie_export_saved_as_session(self) -> None:
        self.service.session_path.write_text(
            json.dumps(
                {
                    "url": "https://photos.google.com",
                    "cookies": [{"domain": ".google.com", "name": "SID", "value": "x"}],
                }
            ),
            encoding="utf-8",
        )
        self.assertFalse(self.service.status()["connected"])
        with self.assertRaisesRegex(GooglePhotosWebError, "cookie export"):
            self.service.check()


class PhotosPageParsingTests(unittest.TestCase):
    def test_page_data_is_read_without_lxml_and_signed_out_pages_raise(self) -> None:
        from gpwc import Client

        page = '<html><script nonce="x">var a;</script><script data-id="_gd" nonce="n">window.WIZ_global_data = {"oPEP7c":"me@example.com"};</script></html>'
        self.assertEqual(Client.parse_main_page(None, page), {"oPEP7c": "me@example.com"})
        with self.assertRaises(IndexError):  # Kira reports this as an expired session
            Client.parse_main_page(None, "<html><body>About Google Photos</body></html>")


class NameAndTimeMatchTests(unittest.TestCase):
    def test_timeline_uses_capture_offset_in_milliseconds(self) -> None:
        capture = GooglePhotosWebService._remote_capture_time
        for timestamp, offset, expected in [
            (1_796_472_132_000, -18_000_000, "2026:12:05 07:02:12"),
            ("1796472132999", "-18000000", "2026:12:05 07:02:12"),
            (1_767_225_600_000, -12_600_000, "2025:12:31 20:30:00"),
            (1_767_225_600_000 - 1, 20_700_000, "2026:01:01 05:44:59"),
            (1_767_225_600_000, None, "2026:01:01 00:00:00"),
            (-1, 0, "1969:12:31 23:59:59"),
            (86_400_000, 0, "1970:01:02 00:00:00"),
            (None, 0, None),
            ("invalid", 0, None),
            (float("inf"), 0, None),
            (1_767_225_600_000, 86_400_000, None),
        ]:
            with self.subTest(timestamp=timestamp, offset=offset):
                self.assertEqual(capture(timestamp, offset), expected)

    def test_repeated_timeline_page_does_not_return_a_partial_scan(self) -> None:
        page = SimpleNamespace(items=[], next_page_id="stuck", last_item_timestamp=123)
        with patch.object(GooglePhotosWebService, "_client") as client:
            client.return_value.__enter__.return_value = (
                SimpleNamespace(send_api_request=lambda payload: SimpleNamespace(data=page)),
                SimpleNamespace(GetLibraryPageByTakenDate=lambda **kwargs: kwargs),
            )
            with self.assertRaisesRegex(GooglePhotosWebError, "repeated"):
                GooglePhotosWebService(Path(tempfile.gettempdir())).library_items()

    def test_parallel_metadata_reads_merge_all_batches_and_progress(self) -> None:
        service = GooglePhotosWebService(Path(tempfile.gettempdir()))
        service.INFO_BATCH_SIZE = 2
        gate = threading.Barrier(3)
        progress = []

        def read(batch):
            gate.wait(timeout=4)
            return SimpleNamespace(data=[SimpleNamespace(media_key=key, file_name=f"{key}.jpg") for key in batch])

        @contextmanager
        def client():
            yield SimpleNamespace(send_api_request=read), SimpleNamespace(GetBatchMediaInfo=lambda keys: keys)

        with patch.object(service, "_client", client):
            details = service.media_details(list("abcdef"), lambda done, total: progress.append((done, total)))
        self.assertCountEqual(details, list("abcdef"))
        self.assertEqual(progress, [(2, 6), (4, 6), (6, 6)])

    def test_matches_by_filename_near_capture_time_and_skips_ambiguous_or_missing(self) -> None:
        base = 1_783_159_260_000
        library = [
            ("k-exact", "IMG_0101.JPG", base + 300),
            ("k-dupe-far", "IMG_0101.JPG", base + 3 * 60 * 60 * 1000),
            ("k-other", "IMG_0200.JPG", base),
            ("k-twin-a", "IMG_0300.JPG", base + 500),
            ("k-twin-b", "IMG_0300.JPG", base + 600),
            ("k-shifted", "IMG_0400.HEIC", base - 7 * 60 * 60 * 1000),
        ]
        pages = [library[:3], library[3:]]

        class Client:
            def send_api_request(self, payload):
                if payload.kind == "page":
                    index = 0 if payload.page_id is None else 1
                    items = [
                        SimpleNamespace(media_key=key, dedup_key=f"d-{key}", timestamp=ms)
                        for key, _, ms in pages[index]
                    ]
                    return SimpleNamespace(
                        data=SimpleNamespace(
                            items=items,
                            next_page_id="p2" if index == 0 else None,
                            last_item_timestamp=items[-1].timestamp,
                        )
                    )
                names = {key: name for key, name, _ in library}
                return SimpleNamespace(
                    data=[SimpleNamespace(media_key=key, file_name=names[key]) for key in payload.media_keys]
                )

        payloads = SimpleNamespace(
            GetLibraryPageByTakenDate=lambda **values: SimpleNamespace(kind="page", **values),
            GetBatchMediaInfo=lambda keys: SimpleNamespace(kind="info", media_keys=keys),
        )

        @contextmanager
        def client():
            yield Client(), payloads

        service = GooglePhotosWebService(Path(tempfile.gettempdir()))
        with patch.object(service, "_client", client):
            found = service.find_by_name_and_time(
                [
                    {"name": "img_0101.jpg", "time_ms": base},
                    {"name": "IMG_0300.JPG", "time_ms": base},
                    {"name": "IMG_0400.HEIC", "time_ms": base},
                    {"name": "IMG_0999.JPG", "time_ms": base},
                ]
            )
        self.assertEqual(found, {0: {"media_key": "k-exact", "dedup_key": "d-k-exact"}})


if __name__ == "__main__":
    unittest.main()
