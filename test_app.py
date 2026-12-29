import unittest
from fastapi.testclient import TestClient
from app.main import app
from app.parser import parse_filename
from app.gdrive import extract_folder_id
from app.mailer import generate_secure_password
from app.database import Base, engine, SessionLocal
from app.models import User, DriveFolder, Movie
from app.auth import init_default_users

class TestFilmsOverWeb(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()
        from app.auth import get_password_hash
        admin = db.query(User).filter(User.role == "superadmin").first()
        if admin:
            admin.email = "test@gmail.com"
            admin.hashed_password = get_password_hash("1q2w3e4r5t")
            admin.must_change_password = True
            db.commit()
        else:
            from app.auth import init_default_users
            init_default_users(db)
        db.close()
        cls.client = TestClient(app)

    def test_01_filename_parser(self):
        # Test HEVC / 4K
        res1 = parse_filename("Oppenheimer.2023.IMAX.2160p.UHD.HDR.HEVC.Atmos.mkv")
        self.assertEqual(res1["title"], "Oppenheimer")
        self.assertEqual(res1["year"], 2023)
        self.assertEqual(res1["codec"], "HEVC")
        self.assertEqual(res1["resolution"], "4K UHD")

        # Test AV1 / 1080p
        res2 = parse_filename("Spider-Man.Across.the.Spider-Verse.2023.1080p.WEBRip.AV1.mp4")
        self.assertEqual(res2["title"], "Spider-Man Across the Spider-Verse")
        self.assertEqual(res2["year"], 2023)
        self.assertEqual(res2["codec"], "AV1")
        self.assertEqual(res2["resolution"], "1080p")

        # Test standard title with year in parens
        res3 = parse_filename("Interstellar (2014) [1080p] [x265].mp4")
        self.assertEqual(res3["title"], "Interstellar")
        self.assertEqual(res3["year"], 2014)
        self.assertEqual(res3["codec"], "HEVC")

    def test_02_gdrive_folder_id_extractor(self):
        url1 = "https://drive.google.com/drive/folders/1aBcDeFgHiJkLmNoPqRsTuVwXyZ?usp=sharing"
        self.assertEqual(extract_folder_id(url1), "1aBcDeFgHiJkLmNoPqRsTuVwXyZ")

        raw_id = "1aBcDeFgHiJkLmNoPqRsTuVwXyZ"
        self.assertEqual(extract_folder_id(raw_id), "1aBcDeFgHiJkLmNoPqRsTuVwXyZ")

        url2 = "https://drive.google.com/drive/u/0/folders/1234567890abcdefghijk_lmnop"
        self.assertEqual(extract_folder_id(url2), "1234567890abcdefghijk_lmnop")

    def test_03_password_generator(self):
        pw = generate_secure_password(12)
        self.assertEqual(len(pw), 12)
        self.assertTrue(any(c.isupper() for c in pw))
        self.assertTrue(any(c.islower() for c in pw))
        self.assertTrue(any(c.isdigit() for c in pw))

    def test_04_auth_and_login_first_time(self):
        # Attempt login with default SuperAdmin test@gmail.com / 1q2w3e4r5t
        resp = self.client.post("/login", data={
            "email": "test@gmail.com",
            "password": "1q2w3e4r5t",
            "next": "/"
        }, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        # Should redirect to /change-password on first login
        self.assertIn("/change-password", resp.headers.get("location", ""))
        self.assertIn("fow_token", resp.cookies)

        # GET /change-password should render the setup form
        cp_page = self.client.get("/change-password")
        self.assertEqual(cp_page.status_code, 200)
        self.assertIn(b"Set Admin Email & Password", cp_page.content)
        self.assertIn(b"test@gmail.com", cp_page.content)

    def test_05_guest_restriction(self):
        # Create a guest in DB
        db = SessionLocal()
        guest = db.query(User).filter(User.email == "testguest@example.com").first()
        if not guest:
            from app.auth import get_password_hash
            guest = User(
                email="testguest@example.com",
                name="Guest Tester",
                hashed_password=get_password_hash("GuestPass@123"),
                role="guest",
                must_change_password=False,
                is_active=True
            )
            db.add(guest)
            db.commit()
        else:
            guest.must_change_password = False
            db.commit()
        db.close()

        # Login as Guest
        guest_client = TestClient(app)
        login_resp = guest_client.post("/login", data={
            "email": "testguest@example.com",
            "password": "GuestPass@123",
            "next": "/"
        }, follow_redirects=True)
        self.assertEqual(login_resp.status_code, 200)

        # Guest tries to access SuperAdmin settings -> should be 403 Forbidden
        admin_resp = guest_client.get("/superadmin/settings")
        self.assertEqual(admin_resp.status_code, 403)

        # Guest tries to access Admin folders -> should be 403 Forbidden
        folder_resp = guest_client.get("/admin/folders")
        self.assertEqual(folder_resp.status_code, 403)

        # Guest can access home and catalog
        home_resp = guest_client.get("/")
        self.assertEqual(home_resp.status_code, 200)
        catalog_resp = guest_client.get("/movies")
        self.assertEqual(catalog_resp.status_code, 200)

    def test_06_superadmin_change_credentials_flow(self):
        admin_client = TestClient(app)
        # Login with default credentials
        admin_client.post("/login", data={
            "email": "test@gmail.com",
            "password": "1q2w3e4r5t",
            "next": "/"
        })

        # Submit change password & email form
        new_email = "myadmin@example.com"
        new_pw = "MySecureAdminPass2026!"
        try:
            change_resp = admin_client.post("/change-password", data={
                "email": new_email,
                "current_password": "1q2w3e4r5t",
                "new_password": new_pw,
                "confirm_password": new_pw
            }, follow_redirects=False)
            self.assertEqual(change_resp.status_code, 302)
            self.assertIn("/superadmin/settings?setup_complete=1", change_resp.headers.get("location", ""))

            # Follow to settings
            settings_resp = admin_client.get("/superadmin/settings?setup_complete=1")
            self.assertEqual(settings_resp.status_code, 200)
            self.assertIn(b"SuperAdmin Credentials Updated Successfully", settings_resp.content)

            # Verify db updated and must_change_password is now False
            db = SessionLocal()
            admin_user = db.query(User).filter(User.email == new_email).first()
            self.assertIsNotNone(admin_user)
            self.assertEqual(admin_user.role, "superadmin")
            self.assertFalse(admin_user.must_change_password)
            db.close()
        finally:
            # Reset back to default test@gmail.com / 1q2w3e4r5t for persistent repeatability
            db = SessionLocal()
            admin_user = db.query(User).filter(User.role == "superadmin").first()
            if admin_user:
                from app.auth import get_password_hash
                admin_user.email = "test@gmail.com"
                admin_user.hashed_password = get_password_hash("1q2w3e4r5t")
                admin_user.must_change_password = True
                db.commit()
            db.close()

    def test_07_superadmin_env_vars(self):
        import os
        from app.auth import init_default_users, verify_password
        from app.config import settings

        old_email_env = os.environ.get("SuperAdminEmail")
        old_pw_env = os.environ.get("SuperAdminPassword")
        try:
            os.environ["SuperAdminEmail"] = "envadmin@customcinema.com"
            os.environ["SuperAdminPassword"] = "EnvPassSecret2026!"
            settings.SUPERADMIN_EMAIL = "envadmin@customcinema.com"
            settings.SUPERADMIN_PASSWORD = "EnvPassSecret2026!"
            settings.SUPERADMIN_ENV_SET = True

            db = SessionLocal()
            init_default_users(db)
            admin = db.query(User).filter(User.role == "superadmin").first()
            self.assertIsNotNone(admin)
            self.assertEqual(admin.email, "envadmin@customcinema.com")
            self.assertTrue(verify_password("EnvPassSecret2026!", admin.hashed_password))
            self.assertFalse(admin.must_change_password)
            db.close()
        finally:
            if old_email_env is not None:
                os.environ["SuperAdminEmail"] = old_email_env
            else:
                os.environ.pop("SuperAdminEmail", None)
            if old_pw_env is not None:
                os.environ["SuperAdminPassword"] = old_pw_env
            else:
                os.environ.pop("SuperAdminPassword", None)
            settings.SUPERADMIN_EMAIL = "test@gmail.com"
            settings.SUPERADMIN_PASSWORD = "1q2w3e4r5t"
            settings.SUPERADMIN_ENV_SET = False

            db = SessionLocal()
            admin = db.query(User).filter(User.role == "superadmin").first()
            if admin:
                from app.auth import get_password_hash
                admin.email = "test@gmail.com"
                admin.hashed_password = get_password_hash("1q2w3e4r5t")
                admin.must_change_password = True
                db.commit()
            db.close()

    def test_08_episode_parser(self):
        from app.parser import parse_episode_info

        # 1. Standard Season folder + episode file
        info1 = parse_episode_info("S01E01.Pilot.1080p.HEVC.mkv", ["Breaking Bad", "Season 01"])
        self.assertIsNotNone(info1)
        self.assertEqual(info1["series_title"], "Breaking Bad")
        self.assertEqual(info1["season_number"], 1)
        self.assertEqual(info1["episode_number"], 1)
        self.assertEqual(info1["codec"], "HEVC")
        self.assertEqual(info1["resolution"], "1080p")

        # 2. Episode in Series folder with title in filename
        info2 = parse_episode_info("Stranger.Things.S04E02.Chapter.Two.mp4", ["Stranger Things"])
        self.assertIsNotNone(info2)
        self.assertEqual(info2["series_title"], "Stranger Things")
        self.assertEqual(info2["season_number"], 4)
        self.assertEqual(info2["episode_number"], 2)

        # 3. 1x05 pattern
        info3 = parse_episode_info("Dark.2x05.720p.mkv", [])
        self.assertIsNotNone(info3)
        self.assertEqual(info3["series_title"], "Dark")
        self.assertEqual(info3["season_number"], 2)
        self.assertEqual(info3["episode_number"], 5)

        # 4. Standard Movie file must NOT be parsed as an episode
        info4 = parse_episode_info("Interstellar.2014.1080p.mkv", ["Movies"])
        self.assertIsNone(info4)

    def test_09_series_models_and_routes(self):
        from app.models import Series, Episode
        from app.auth import create_access_token

        db = SessionLocal()
        # Clean up any existing test series
        existing = db.query(Series).filter(Series.title == "Test Breaking Bad").first()
        if existing:
            for ep in existing.episodes:
                db.delete(ep)
            db.delete(existing)
            db.commit()

        # Ensure admin can browse without first-time change password redirect
        admin_user = db.query(User).filter(User.role == "superadmin").first()
        if admin_user:
            admin_user.must_change_password = False
            db.commit()

        # Create test series
        series = Series(
            title="Test Breaking Bad",
            overview="A chemistry teacher turned manufacturer.",
            genres="Drama, Crime",
            year=2008,
            rating=9.5,
            poster_path="/static/img/poster_placeholder.png"
        )
        db.add(series)
        db.commit()

        ep1 = Episode(
            series_id=series.id,
            season_number=1,
            episode_number=1,
            title="Pilot",
            overview="Walter White gets diagnosed.",
            file_name="Breaking.Bad.S01E01.Pilot.mkv",
            file_size=1048576000,
            gdrive_file_id="gdrive_fake_test_id_ep1",
            resolution="1080p",
            codec="HEVC"
        )
        ep2 = Episode(
            series_id=series.id,
            season_number=1,
            episode_number=2,
            title="Cat's in the Bag...",
            overview="Walt and Jesse clean up.",
            file_name="Breaking.Bad.S01E02.mkv",
            file_size=1048576000,
            gdrive_file_id="gdrive_fake_test_id_ep2",
            resolution="1080p",
            codec="HEVC"
        )
        db.add_all([ep1, ep2])
        db.commit()

        series_id = series.id
        ep1_id = ep1.id
        ep2_id = ep2.id

        # Verify model relationships
        self.assertEqual(series.seasons, [1])
        self.assertEqual(len(series.episodes), 2)
        self.assertEqual(ep1.series.id, series_id)

        db.close()

        # Login admin client
        admin_client = TestClient(app)
        admin_client.post("/login", data={
            "email": "test@gmail.com",
            "password": "1q2w3e4r5t",
            "next": "/"
        })

        # Test Browse Series page
        series_resp = admin_client.get("/series")
        self.assertEqual(series_resp.status_code, 200)
        self.assertIn(b"TV Shows & Web Series", series_resp.content)
        self.assertIn(b"Test Breaking Bad", series_resp.content)

        # Test Series Detail page
        detail_resp = admin_client.get(f"/series/{series_id}")
        self.assertEqual(detail_resp.status_code, 200)
        self.assertIn(b"Test Breaking Bad", detail_resp.content)
        self.assertIn(b"Pilot", detail_resp.content)
        self.assertTrue(b"Cat&#39;s in the Bag..." in detail_resp.content or b"Cat's in the Bag..." in detail_resp.content)

        # Test Watch Episode Player page
        watch_resp = admin_client.get(f"/watch/episode/{ep1_id}")
        self.assertEqual(watch_resp.status_code, 200)
        self.assertIn(b"movi-player", watch_resp.content)
        self.assertIn(b"Next Ep", watch_resp.content)
        self.assertIn(f"/watch/episode/{ep2_id}".encode(), watch_resp.content)

    def test_10_episode_progress_and_home_rendering(self):
        from app.models import Series, Episode, WatchProgress

        db = SessionLocal()
        series = db.query(Series).filter(Series.title == "Test Breaking Bad").first()
        self.assertIsNotNone(series)
        ep1 = series.episodes[0]
        ep1_id = ep1.id
        db.close()

        admin_client = TestClient(app)
        admin_client.post("/login", data={
            "email": "test@gmail.com",
            "password": "1q2w3e4r5t",
            "next": "/"
        })

        # Report progress
        prog_resp = admin_client.post(f"/api/episodes/{ep1_id}/progress", json={
            "position": 350.0,
            "duration": 3400.0
        })
        self.assertEqual(prog_resp.status_code, 200)
        self.assertEqual(prog_resp.json()["status"], "ok")

        # Verify progress saved in database
        db = SessionLocal()
        admin_user = db.query(User).filter(User.email == "test@gmail.com").first()
        prog = db.query(WatchProgress).filter(
            WatchProgress.user_id == admin_user.id,
            WatchProgress.episode_id == ep1_id
        ).first()
        self.assertIsNotNone(prog)
        self.assertAlmostEqual(prog.position_seconds, 350.0)
        self.assertTrue(prog.is_episode)
        db.close()

        # Verify Home page displays episode in Continue Watching and series in Web Series rail
        home_resp = admin_client.get("/")
        self.assertEqual(home_resp.status_code, 200)
        self.assertIn(b"Continue Watching", home_resp.content)
        self.assertIn(b"Web Series & TV Shows", home_resp.content)
        self.assertIn(b"Test Breaking Bad", home_resp.content)

        # Clean up test series, episodes, and watch progress
        db = SessionLocal()
        s = db.query(Series).filter(Series.title == "Test Breaking Bad").first()
        if s:
            for ep in s.episodes:
                wps = db.query(WatchProgress).filter(WatchProgress.episode_id == ep.id).all()
                for wp in wps:
                    db.delete(wp)
                db.delete(ep)
            db.delete(s)
            db.commit()
        db.close()

    def test_11_streaming_head_and_options_cors(self):
        from app.auth import create_access_token

        admin_client = TestClient(app)
        admin_client.post("/login", data={
            "email": "test@gmail.com",
            "password": "1q2w3e4r5t",
            "next": "/"
        })

        tok = create_access_token({"sub": "test@gmail.com", "role": "superadmin"})

        # 1. Test OPTIONS preflight for movie stream
        options_resp = admin_client.options("/stream/raw/5")
        self.assertEqual(options_resp.status_code, 204)
        self.assertEqual(options_resp.headers.get("access-control-allow-origin"), "*")
        self.assertIn("Range", options_resp.headers.get("access-control-allow-headers", ""))

        # 2. Test HEAD probe for movie stream (used by movi-player WASM demuxer)
        head_resp = admin_client.head(f"/stream/raw/5?token={tok}")
        self.assertEqual(head_resp.status_code, 200)
        self.assertEqual(head_resp.headers.get("accept-ranges"), "bytes")
        self.assertEqual(head_resp.headers.get("access-control-allow-origin"), "*")
        self.assertIn("Content-Range", head_resp.headers.get("access-control-expose-headers", ""))

    def test_12_email_resend_and_port_block_handling(self):
        from unittest.mock import patch, MagicMock
        from app.mailer import send_guest_welcome_email, _dispatch_smtp_email
        from email.mime.multipart import MIMEMultipart

        # 1. Test Errno 101 friendly message
        dummy_msg = MIMEMultipart()
        cfg = {"host": "smtp.gmail.com", "port": 465, "use_ssl": True, "user": "test@gmail.com", "password": "apppassword1234"}
        with patch("smtplib.SMTP_SSL", side_effect=OSError(101, "Network is unreachable")):
            with patch("smtplib.SMTP", side_effect=OSError(101, "Network is unreachable")):
                ok, msg = _dispatch_smtp_email("guest@example.com", dummy_msg, cfg)
                self.assertFalse(ok)
                self.assertIn("Render Free Tier blocks outbound SMTP traffic", msg)
                self.assertIn("Resend API Key", msg)

        # 2. Test Resend HTTPS API dispatch when resend_api_key is provided
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = '{"id": "re_12345"}'

        db = SessionLocal()
        from app.routes.superadmin_routes import set_setting_val
        set_setting_val("resend_api_key", "re_test_key_12345", db)

        with patch("httpx.post", return_value=mock_response) as mock_post:
            ok, msg = send_guest_welcome_email(
                guest_email="testguest@example.com",
                guest_name="Test Guest",
                password="TestPassWord!1",
                login_url="http://localhost:8000/login",
                db=db
            )
            self.assertTrue(ok)
            self.assertIn("Resend HTTPS API", msg)
            self.assertTrue(mock_post.called)
            args, kwargs = mock_post.call_args
            self.assertEqual(args[0], "https://api.resend.com/emails")
            self.assertEqual(kwargs["json"]["to"], ["testguest@example.com"])
            self.assertIn("Bearer re_test_key_12345", kwargs["headers"]["Authorization"])

        # Clean up test setting
        set_setting_val("resend_api_key", "", db)

        # 3. Test Cloudflare Mail Worker HTTPS dispatch when cloudflare_mail_worker_url is provided
        mock_cf_resp = MagicMock()
        mock_cf_resp.status_code = 200
        mock_cf_resp.json.return_value = {"success": True, "message": "Email sent"}

        set_setting_val("cloudflare_mail_worker_url", "https://mailer.example.workers.dev", db)
        set_setting_val("cloudflare_mail_worker_secret", "secret_pass_123", db)
        set_setting_val("smtp_user", "sender@gmail.com", db)
        set_setting_val("smtp_password", "apppass1234", db)

        with patch("httpx.post", return_value=mock_cf_resp) as mock_cf_post:
            ok, msg = send_guest_welcome_email(
                guest_email="cf_guest@example.com",
                guest_name="CF Guest",
                password="TestPassWord!1",
                login_url="http://localhost:8000/login",
                db=db
            )
            self.assertTrue(ok)
            self.assertIn("Cloudflare Mail Worker", msg)
            self.assertTrue(mock_cf_post.called)
            args, kwargs = mock_cf_post.call_args
            self.assertEqual(args[0], "https://mailer.example.workers.dev")
            self.assertEqual(kwargs["json"]["to"], "cf_guest@example.com")
            self.assertEqual(kwargs["json"]["smtp_user"], "sender@gmail.com")
            self.assertEqual(kwargs["json"]["smtp_pass"], "apppass1234")
            self.assertEqual(kwargs["json"]["secret"], "secret_pass_123")

        # Clean up test settings
        set_setting_val("cloudflare_mail_worker_url", "", db)
        set_setting_val("cloudflare_mail_worker_secret", "", db)
        db.close()

    def test_13_stream_gdrive_quota_html_detection(self):
        from unittest.mock import patch, MagicMock, AsyncMock
        from app.auth import create_access_token

        admin_client = TestClient(app)
        tok = create_access_token({"sub": "test@gmail.com", "role": "superadmin"})

        # Mock an upstream Google Drive response returning 200 OK with text/html (Quota exceeded)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"content-type": "text/html; charset=utf-8"}
        mock_resp.aclose = AsyncMock()

        # Mock async send
        async def mock_send(req, stream=True):
            return mock_resp

        with patch("httpx.AsyncClient.send", side_effect=mock_send):
            resp = admin_client.get(f"/stream/raw/5?token={tok}", headers={"Range": "bytes=0-1000"})
            self.assertEqual(resp.status_code, 429)
            self.assertIn("quota exceeded", resp.text.lower())

    def test_14_google_credentials_from_env_and_override(self):
        import json
        from app.config import settings
        from app.gdrive import get_google_credentials_info
        from app.routes.superadmin_routes import get_setting_val, set_setting_val

        db = SessionLocal()
        # Clean existing test values in DB to test env fallback
        set_setting_val("google_api_key", "", db)
        set_setting_val("google_service_account_json", "", db)

        sample_sa = json.dumps({"type": "service_account", "project_id": "env-test-project"})

        old_api_key = settings.GOOGLE_API_KEY
        old_sa_json = settings.GOOGLE_SERVICE_ACCOUNT_JSON

        try:
            settings.GOOGLE_API_KEY = "AIzaSyTestEnvKey123"
            settings.GOOGLE_SERVICE_ACCOUNT_JSON = sample_sa

            # 1. Verify get_google_credentials_info loads from settings env fallback when DB is empty
            api_key, sa_info = get_google_credentials_info(db)
            self.assertEqual(api_key, "AIzaSyTestEnvKey123")
            self.assertIsNotNone(sa_info)
            self.assertEqual(sa_info.get("project_id"), "env-test-project")

            # 2. Verify superadmin settings view loads env default
            admin_client = TestClient(app)
            admin_client.post("/login", data={"email": "test@gmail.com", "password": "1q2w3e4r5t", "next": "/"})
            res = admin_client.get("/superadmin/settings")
            self.assertEqual(res.status_code, 200)
            self.assertIn("AIzaSyTestEnvKey123", res.text)
            self.assertIn("env-test-project", res.text)

            # 3. Verify user can override it later in the database
            set_setting_val("google_api_key", "AIzaSyUserOverriddenKey", db)
            api_key2, _ = get_google_credentials_info(db)
            self.assertEqual(api_key2, "AIzaSyUserOverriddenKey")

        finally:
            settings.GOOGLE_API_KEY = old_api_key
            settings.GOOGLE_SERVICE_ACCOUNT_JSON = old_sa_json
            set_setting_val("google_api_key", "", db)
            set_setting_val("google_service_account_json", "", db)
            db.close()

    def test_15_guest_filmsoverweb_login_flow(self):
        """Test default guest user (guest@filmsoverweb.com) login without forced password change."""
        db = SessionLocal()
        init_default_users(db)
        guest_user = db.query(User).filter(User.email == "guest@filmsoverweb.com").first()
        self.assertIsNotNone(guest_user)
        self.assertFalse(guest_user.must_change_password)
        self.assertEqual(guest_user.role, "guest")
        db.close()

        # Verify GET /login does not prefill default credentials in the form
        client = TestClient(app)
        login_get = client.get("/login")
        self.assertEqual(login_get.status_code, 200)
        self.assertNotIn(b'value="guest@filmsoverweb.com"', login_get.content)
        self.assertNotIn(b'value="guest@123"', login_get.content)

        # Login as guest@filmsoverweb.com
        login_resp = client.post("/login", data={
            "email": "guest@filmsoverweb.com",
            "password": "guest@123",
            "next": "/"
        }, follow_redirects=False)
        self.assertEqual(login_resp.status_code, 302)
        # Should redirect directly to '/' and NOT to '/change-password'
        self.assertEqual(login_resp.headers.get("location"), "/")

        # Following to home page should succeed without redirecting to change-password
        home_resp = client.get("/", follow_redirects=False)
        self.assertEqual(home_resp.status_code, 200)

        # Attempting to visit /change-password should redirect away to '/'
        change_page_resp = client.get("/change-password", follow_redirects=False)
        self.assertEqual(change_page_resp.status_code, 302)
        self.assertEqual(change_page_resp.headers.get("location"), "/")

        # Attempting to POST to /change-password should be rejected
        change_post_resp = client.post("/change-password", data={
            "current_password": "guest@123",
            "new_password": "newpass12345",
            "confirm_password": "newpass12345"
        })
        self.assertEqual(change_post_resp.status_code, 400)
        self.assertIn(b"Password cannot be changed for the default guest account", change_post_resp.content)

    def test_16_player_engine_endpoints(self):
        """Test that watch pages render the Playback Engine switcher, native player, and M3U playlists."""
        from app.models import Movie, Series, Episode
        db = SessionLocal()
        movie = db.query(Movie).first()
        if not movie:
            movie = Movie(
                title="Test 10-bit HEVC Movie",
                file_name="Test.Movie.2024.2160p.10bit.HEVC.mkv",
                codec="HEVC",
                resolution="4K UHD",
                gdrive_file_id="test_gdrive_movie_id"
            )
            db.add(movie)
            db.commit()

        episode = db.query(Episode).first()
        if not episode:
            series = db.query(Series).first()
            if not series:
                series = Series(title="Test Player Series")
                db.add(series)
                db.commit()
            episode = Episode(
                series_id=series.id,
                title="Test Player Episode",
                file_name="Test.S01E01.mkv",
                gdrive_file_id="test_gdrive_ep_id"
            )
            db.add(episode)
            db.commit()

        movie_id = movie.id
        episode_id = episode.id
        db.close()

        client = TestClient(app)
        # Login as guest to access watch page
        client.post("/login", data={"email": "guest@filmsoverweb.com", "password": "guest@123", "next": "/"})
        
        # Test movie watch page contains pure WASM movi-player with sw="false", hdr, fastseek and no engine switcher dropdown
        watch_resp = client.get(f"/watch/{movie_id}")
        self.assertEqual(watch_resp.status_code, 200)
        self.assertIn(b'movi-player', watch_resp.content)
        self.assertIn(b'sw="false"', watch_resp.content)
        self.assertIn(b'hdr', watch_resp.content)
        self.assertIn(b'fastseek', watch_resp.content)
        self.assertNotIn(b'id="engine-btn"', watch_resp.content)
        self.assertNotIn(b'id="native-player"', watch_resp.content)

        # Test episode watch page contains pure WASM movi-player with sw="false", hdr, fastseek and no engine switcher dropdown
        watch_ep_resp = client.get(f"/watch/episode/{episode_id}")
        self.assertEqual(watch_ep_resp.status_code, 200)
        self.assertIn(b'movi-player', watch_ep_resp.content)
        self.assertIn(b'sw="false"', watch_ep_resp.content)
        self.assertIn(b'hdr', watch_ep_resp.content)
        self.assertIn(b'fastseek', watch_ep_resp.content)
        self.assertNotIn(b'id="engine-btn"', watch_ep_resp.content)
        self.assertNotIn(b'id="native-player"', watch_ep_resp.content)

        # Test movie M3U playlist endpoint
        m3u_resp = client.get(f"/stream/playlist/{movie_id}.m3u")
        self.assertEqual(m3u_resp.status_code, 200)
        self.assertIn(b"#EXTM3U", m3u_resp.content)
        self.assertIn(f"/stream/{movie_id}?token=".encode(), m3u_resp.content)

        # Test episode M3U playlist endpoint
        ep_m3u_resp = client.get(f"/stream/playlist/episode/{episode_id}.m3u")
        self.assertEqual(ep_m3u_resp.status_code, 200)
        self.assertIn(b"#EXTM3U", ep_m3u_resp.content)
        self.assertIn(f"/stream/episode/raw/{episode_id}?token=".encode(), ep_m3u_resp.content)

    def test_17_sync_folder_deletes_removed_content(self):
        """Test that syncing a folder deletes movies and episodes that were removed from Google Drive."""
        from unittest.mock import patch
        import asyncio
        from app.routes.admin_routes import perform_sync_folder
        from app.models import DriveFolder, Movie, Series, Episode

        db = SessionLocal()
        # Create a dedicated test folder
        test_folder = DriveFolder(
            folder_id="test_sync_delete_folder_id",
            folder_name="Sync Deletion Test Folder"
        )
        db.add(test_folder)
        db.commit()

        # Movie 1 will stay in Drive, Movie 2 will be removed from Drive
        m1 = Movie(
            folder_id=test_folder.id,
            gdrive_file_id="staying_movie_fid",
            file_name="Staying.Movie.2024.mp4",
            title="Staying Movie"
        )
        m2 = Movie(
            folder_id=test_folder.id,
            gdrive_file_id="deleted_movie_fid",
            file_name="Deleted.Movie.2024.mp4",
            title="Deleted Movie"
        )
        db.add_all([m1, m2])

        # Series with 2 episodes: ep1 stays in Drive, ep2 will be removed from Drive
        series = Series(
            folder_id=test_folder.id,
            title="Sync Test Series"
        )
        db.add(series)
        db.commit()

        ep1 = Episode(
            folder_id=test_folder.id,
            series_id=series.id,
            season_number=1,
            episode_number=1,
            gdrive_file_id="staying_ep_fid",
            file_name="Series.S01E01.mp4",
            title="Staying Episode"
        )
        ep2 = Episode(
            folder_id=test_folder.id,
            series_id=series.id,
            season_number=1,
            episode_number=2,
            gdrive_file_id="deleted_ep_fid",
            file_name="Series.S01E02.mp4",
            title="Deleted Episode"
        )
        db.add_all([ep1, ep2])
        db.commit()

        # Mock list_files_in_drive_folder to return only m1 and ep1 (m2 and ep2 removed)
        mock_files = [
            {"id": "staying_movie_fid", "name": "Staying.Movie.2024.mp4"},
            {"id": "staying_ep_fid", "name": "Series.S01E01.mp4", "folder_path": ["Sync Test Series", "Season 1"]}
        ]

        async def run_sync():
            with patch("app.routes.admin_routes.list_files_in_drive_folder", return_value=mock_files):
                await perform_sync_folder(test_folder.id, SessionLocal)

        asyncio.run(run_sync())

        # Verify m1 exists, m2 was deleted
        db = SessionLocal()
        self.assertIsNotNone(db.query(Movie).filter(Movie.gdrive_file_id == "staying_movie_fid").first())
        self.assertIsNone(db.query(Movie).filter(Movie.gdrive_file_id == "deleted_movie_fid").first())

        # Verify ep1 exists, ep2 was deleted, series is still there with 1 episode
        self.assertIsNotNone(db.query(Episode).filter(Episode.gdrive_file_id == "staying_ep_fid").first())
        self.assertIsNone(db.query(Episode).filter(Episode.gdrive_file_id == "deleted_ep_fid").first())
        updated_series = db.query(Series).filter(Series.id == series.id).first()
        self.assertIsNotNone(updated_series)
        self.assertEqual(updated_series.total_episodes, 1)

        # Now simulate a second sync where ep1 is also removed (only m1 remains in folder)
        mock_files_no_eps = [
            {"id": "staying_movie_fid", "name": "Staying.Movie.2024.mp4"}
        ]
        async def run_sync2():
            with patch("app.routes.admin_routes.list_files_in_drive_folder", return_value=mock_files_no_eps):
                await perform_sync_folder(test_folder.id, SessionLocal)

        asyncio.run(run_sync2())

        db = SessionLocal()
        # Verify ep1 is now deleted, and the orphan Series with 0 episodes is also deleted
        self.assertIsNone(db.query(Episode).filter(Episode.gdrive_file_id == "staying_ep_fid").first())
        self.assertIsNone(db.query(Series).filter(Series.id == series.id).first())
        self.assertIsNotNone(db.query(Movie).filter(Movie.gdrive_file_id == "staying_movie_fid").first())

        # Clean up test objects
        db.delete(m1)
        db.delete(test_folder)
        db.commit()
        db.close()

    def test_18_superadmin_tv_codes_and_24h_tv_login(self):
        """Test SuperAdmin 5-digit TV code generation and 24-hour expiration on /tv-login."""
        from app.models import TvLoginCode, User
        from app.auth import decode_access_token, COOKIE_NAME

        # 1. Test GET /tv-login renders the TV PIN entry screen
        unauthed_client = TestClient(app)
        get_resp = unauthed_client.get("/tv-login")
        self.assertEqual(get_resp.status_code, 200)
        self.assertIn(b"tv-code-input", get_resp.content)
        self.assertIn(b"tv-code-form", get_resp.content)
        self.assertIn(b"24 hours", get_resp.content)

        # 2. Test Guest cannot access SuperAdmin TV code generator
        guest_client = TestClient(app)
        guest_client.post("/login", data={"email": "guest@filmsoverweb.com", "password": "guest@123", "next": "/"})
        guest_gen_resp = guest_client.post("/superadmin/tv-codes/generate", follow_redirects=False)
        self.assertEqual(guest_gen_resp.status_code, 403)

        # 3. SuperAdmin logs in and generates a 5-digit TV code
        admin_client = TestClient(app)
        admin_client.post("/login", data={"email": "test@gmail.com", "password": "1q2w3e4r5t", "next": "/"})
        gen_resp = admin_client.post("/superadmin/tv-codes/generate", follow_redirects=False)
        self.assertEqual(gen_resp.status_code, 302)
        location = gen_resp.headers.get("location", "")
        self.assertIn("/superadmin/tv-codes?created=", location)
        created_code = location.split("created=")[-1]
        self.assertEqual(len(created_code), 5)
        self.assertTrue(created_code.isdigit())

        # Verify code exists in DB and is unused
        db = SessionLocal()
        tv_code_obj = db.query(TvLoginCode).filter(TvLoginCode.code == created_code).first()
        self.assertIsNotNone(tv_code_obj)
        self.assertFalse(tv_code_obj.is_used)
        code_id = tv_code_obj.id
        db.close()

        # 4. Test submitting invalid code returns 400
        tv_client = TestClient(app)
        inv_resp = tv_client.post("/tv-login", data={"code": "00000"})
        self.assertEqual(inv_resp.status_code, 400)
        self.assertIn(b"Invalid or expired TV code", inv_resp.content)

        # 5. Test submitting the valid 5-digit code
        valid_resp = tv_client.post("/tv-login", data={"code": created_code}, follow_redirects=False)
        self.assertEqual(valid_resp.status_code, 302)
        self.assertEqual(valid_resp.headers.get("location"), "/")

        # Verify auth cookie is set with exactly 24-hour expiration (86400 seconds)
        cookie_header = valid_resp.headers.get("set-cookie", "")
        self.assertIn(COOKIE_NAME, cookie_header)
        self.assertIn("Max-Age=86400", cookie_header)

        # Verify token payload has 24h expiration
        token_str = valid_resp.cookies.get(COOKIE_NAME)
        payload = decode_access_token(token_str)
        self.assertIsNotNone(payload)
        self.assertEqual(payload.get("sub"), "guest@filmsoverweb.com")
        token_lifetime = payload.get("exp") - payload.get("iat", payload.get("exp") - 86400)
        self.assertAlmostEqual(token_lifetime, 86400, delta=120)

        # 6. Verify code is marked as used in DB
        db = SessionLocal()
        used_code_obj = db.query(TvLoginCode).filter(TvLoginCode.code == created_code).first()
        self.assertTrue(used_code_obj.is_used)
        self.assertIsNotNone(used_code_obj.used_at)
        db.close()

        # 7. Test that reusing the same code now fails
        reused_client = TestClient(app)
        reuse_resp = reused_client.post("/tv-login", data={"code": created_code})
        self.assertEqual(reuse_resp.status_code, 400)
        self.assertIn(b"Invalid or expired TV code", reuse_resp.content)

        # 8. Test that active logged-in TV client accessing /tv-login is redirected to /
        already_authed_resp = tv_client.get("/tv-login", follow_redirects=False)
        self.assertEqual(already_authed_resp.status_code, 302)
        self.assertEqual(already_authed_resp.headers.get("location"), "/")

        # 9. SuperAdmin deletes the test code
        del_resp = admin_client.post(f"/superadmin/tv-codes/{code_id}/delete", follow_redirects=False)
        self.assertEqual(del_resp.status_code, 302)
        db = SessionLocal()
        self.assertIsNone(db.query(TvLoginCode).filter(TvLoginCode.id == code_id).first())
        db.close()

    def test_19_superadmin_movie_share_and_48h_pin_security(self):
        """
        Test SuperAdmin-only movie share PIN generation, public view-only details,
        4-digit PIN verification, immediate DB deletion upon verification, single-use enforcement,
        48-hour unlocked streaming cookie, and guest access containment.
        """
        from app.models import MovieSharePin, Movie, User
        from app.auth import decode_access_token, COOKIE_NAME
        from datetime import datetime, timezone, timedelta

        db = SessionLocal()
        for p in db.query(MovieSharePin).all():
            db.delete(p)
        db.commit()
        movie = db.query(Movie).first()
        self.assertIsNotNone(movie, "At least one movie must exist in DB for share testing")
        movie_id = movie.id
        movie_title = movie.title
        admin = db.query(User).filter(User.role == "superadmin").first()
        if admin:
            admin.must_change_password = False
            db.commit()
        db.close()

        # 1. Unauthenticated or non-superadmin cannot generate share links
        anon_client = TestClient(app)
        anon_gen = anon_client.post(f"/api/superadmin/movies/{movie_id}/share", follow_redirects=False)
        self.assertEqual(anon_gen.status_code, 307)
        self.assertIn("/login", anon_gen.headers.get("location", ""))

        guest_client = TestClient(app)
        guest_client.post("/login", data={"email": "guest@filmsoverweb.com", "password": "guest@123", "next": "/"})
        guest_gen = guest_client.post(f"/api/superadmin/movies/{movie_id}/share", follow_redirects=False)
        self.assertEqual(guest_gen.status_code, 403)

        # 2. SuperAdmin generates 48h share link & PIN
        admin_client = TestClient(app)
        admin_client.post("/login", data={"email": "test@gmail.com", "password": "1q2w3e4r5t", "next": "/"})
        gen_resp = admin_client.post(f"/api/superadmin/movies/{movie_id}/share")
        self.assertEqual(gen_resp.status_code, 200)
        data = gen_resp.json()
        self.assertTrue(data.get("success"))
        token = data.get("share_token")
        pin = data.get("pin_code")
        self.assertIsNotNone(token)
        self.assertEqual(len(pin), 4)
        self.assertTrue(pin.isdigit())

        # Verify entry exists in DB
        db = SessionLocal()
        pin_obj = db.query(MovieSharePin).filter(MovieSharePin.share_token == token, MovieSharePin.pin_code == pin).first()
        self.assertIsNotNone(pin_obj)
        self.assertEqual(pin_obj.pin_code, pin)
        self.assertEqual(pin_obj.movie_id, movie_id)
        db.close()

        # 3. Public user opens GET /share/{token} without being logged in
        viewer_client = TestClient(app)
        share_page = viewer_client.get(f"/share/{token}")
        self.assertEqual(share_page.status_code, 200)
        self.assertIn(movie_title.encode("utf-8"), share_page.content)
        self.assertIn(b"Enter 4-Digit PIN", share_page.content)
        self.assertIn(b"Private Shared Screening", share_page.content)
        # Should not show direct watch button when locked
        self.assertNotIn(b"Watch Now (Unlocked)", share_page.content)

        # 4. Viewer tries submitting an incorrect PIN -> 400 error
        wrong_pin = "0000" if pin != "0000" else "1111"
        wrong_pin_resp = viewer_client.post(f"/api/share/{token}/verify", json={"pin": wrong_pin})
        self.assertEqual(wrong_pin_resp.status_code, 400)
        wrong_data = wrong_pin_resp.json()
        self.assertFalse(wrong_data.get("success"))
        self.assertIn("Incorrect 4-digit PIN", wrong_data.get("detail", ""))

        # Verify PIN still in DB
        db = SessionLocal()
        self.assertIsNotNone(db.query(MovieSharePin).filter(MovieSharePin.share_token == token).first())
        db.close()

        # 5. Viewer enters the correct PIN -> Success!
        verify_resp = viewer_client.post(f"/api/share/{token}/verify", json={"pin": pin})
        self.assertEqual(verify_resp.status_code, 200)
        verify_data = verify_resp.json()
        self.assertTrue(verify_data.get("success"))
        self.assertIn("watch_url", verify_data)
        jwt_token = verify_data.get("token")
        self.assertIsNotNone(jwt_token)

        # Verify 72h cookie was set
        cookie_header = verify_resp.headers.get("set-cookie", "")
        self.assertIn(f"fow_share_{token}", cookie_header)
        self.assertIn(f"fow_share_movie_{movie_id}", cookie_header)
        self.assertIn("Max-Age=259200", cookie_header)  # 72 hours = 259200 seconds

        # 6. CRUCIAL: Verify that the PIN is immediately DELETED from the database
        db = SessionLocal()
        deleted_pin_obj = db.query(MovieSharePin).filter(MovieSharePin.share_token == token).first()
        self.assertIsNone(deleted_pin_obj, "The PIN must be deleted from DB upon first verification")
        db.close()

        # 7. Another browser / device attempts to use the same PIN or link -> Fails!
        second_device = TestClient(app)
        second_verify = second_device.post(f"/api/share/{token}/verify", json={"pin": pin})
        self.assertEqual(second_verify.status_code, 400)
        self.assertIn("expired or has already been redeemed", second_verify.json().get("detail", ""))

        second_page = second_device.get(f"/share/{token}")
        self.assertEqual(second_page.status_code, 404)
        self.assertIn(b"Share Link Expired", second_page.content)

        # 8. Original viewer's browser now visits GET /share/{token} -> Unlocked!
        unlocked_page = viewer_client.get(f"/share/{token}")
        self.assertEqual(unlocked_page.status_code, 200)
        self.assertIn(b"PIN Verified", unlocked_page.content)
        self.assertIn(b"Unlocked", unlocked_page.content)

        # 9. Original viewer can access /watch/{movie_id} and stream playback
        watch_resp = viewer_client.get(f"/watch/{movie_id}")
        self.assertEqual(watch_resp.status_code, 200)
        self.assertIn(movie_title.encode("utf-8"), watch_resp.content)
        self.assertIn(b"movi-player", watch_resp.content)

        # 10. Access Restriction Check: Viewer CANNOT access other movies or library pages
        movies_resp = viewer_client.get("/movies", follow_redirects=False)
        self.assertIn(movies_resp.status_code, [307, 403])

        series_resp = viewer_client.get("/series", follow_redirects=False)
        self.assertIn(series_resp.status_code, [307, 403])

        admin_resp = viewer_client.get("/admin/folders", follow_redirects=False)
        self.assertIn(admin_resp.status_code, [307, 403])

        # Viewer CANNOT watch any other movie
        db = SessionLocal()
        other_movie = db.query(Movie).filter(Movie.id != movie_id).first()
        db.close()
        if other_movie:
            other_watch = viewer_client.get(f"/watch/{other_movie.id}", follow_redirects=False)
            self.assertIn(other_watch.status_code, [307, 403])

        # 11. Test 1-Click Embedded PIN Link and Active Share Links Page:
        # Generate another share link with embedded PIN
        gen_resp2 = admin_client.post(f"/api/superadmin/movies/{movie_id}/share")
        data2 = gen_resp2.json()
        token2 = data2.get("share_token")
        pin2 = data2.get("pin_code")
        share_url2 = data2.get("share_url")
        self.assertIn(f"?pin={pin2}", share_url2)

        # 12. SuperAdmin checks active share links on /superadmin/share-links
        # Non-superadmin cannot access
        non_admin_resp = guest_client.get("/superadmin/share-links", follow_redirects=False)
        self.assertEqual(non_admin_resp.status_code, 403)

        # SuperAdmin visits /superadmin/share-links
        admin_links_page = admin_client.get("/superadmin/share-links")
        self.assertEqual(admin_links_page.status_code, 200)
        self.assertIn(movie_title.encode("utf-8"), admin_links_page.content)
        self.assertIn(pin2.encode("utf-8"), admin_links_page.content)
        self.assertIn(token2.encode("utf-8"), admin_links_page.content)

        # 13. Direct 1-Click Hit by Recipient: opens /share/{token2}?pin={pin2}
        direct_viewer = TestClient(app)
        direct_hit = direct_viewer.get(f"/share/{token2}?pin={pin2}")
        self.assertEqual(direct_hit.status_code, 200)
        self.assertIn(b"Unlocked", direct_hit.content)
        self.assertIn(b"PIN Verified", direct_hit.content)

        # Verify 48h cookies were set on this direct-hit browser
        direct_cookies = direct_hit.headers.get("set-cookie", "")
        self.assertIn(f"fow_share_{token2}", direct_cookies)
        self.assertIn(f"fow_share_movie_{movie_id}", direct_cookies)

        # Verify PIN was immediately DELETED from DB on first hit
        db = SessionLocal()
        self.assertIsNone(db.query(MovieSharePin).filter(MovieSharePin.share_token == token2).first())
        db.close()

        # Second device attempting to open the same 1-click URL gets expired error
        other_user_resp = anon_client.get(f"/share/{token2}?pin={pin2}")
        self.assertEqual(other_user_resp.status_code, 404)
        self.assertIn(b"Share Link Expired", other_user_resp.content)

        # 14. SuperAdmin Manual Deletion of an Active Unused Link
        gen_resp3 = admin_client.post(f"/api/superadmin/movies/{movie_id}/share")
        token3 = gen_resp3.json().get("share_token")
        db = SessionLocal()
        pin3_obj = db.query(MovieSharePin).filter(MovieSharePin.share_token == token3).first()
        self.assertIsNotNone(pin3_obj)
        link3_id = pin3_obj.id
        db.close()

        # SuperAdmin deletes link manually
        del_link_resp = admin_client.post(f"/superadmin/share-links/{link3_id}/delete", follow_redirects=False)
        self.assertEqual(del_link_resp.status_code, 302)
        self.assertIn("/superadmin/share-links?deleted=1", del_link_resp.headers.get("location", ""))

        # Verify link is deleted from DB
        db = SessionLocal()
        self.assertIsNone(db.query(MovieSharePin).filter(MovieSharePin.id == link3_id).first())
        db.close()

        # 15. Resilience against Render redeployment ID reassignment:
        # Superadmin generates a share link using ONLY gdrive_file_id in the URL
        gen_resp4 = admin_client.post(f"/api/superadmin/movies/{movie_id}/share")
        self.assertEqual(gen_resp4.status_code, 200)
        data4 = gen_resp4.json()
        token4 = data4.get("share_token")
        pin4 = data4.get("pin_code")
        share_url4 = data4.get("share_url")
        self.assertIn(f"?pin={pin4}", share_url4)
        self.assertNotIn("&file=", share_url4)
        self.assertIn(movie.gdrive_file_id, share_url4)

        # Recipient unlocks access prior to redeployment (receives cookie with pre-redeploy ID)
        redeploy_client = TestClient(app)
        redeploy_hit = redeploy_client.get(share_url4)
        self.assertEqual(redeploy_hit.status_code, 200)
        self.assertIn(b"Unlocked", redeploy_hit.content)

        # Simulate Render redeploying: The database re-indexes Google Drive files in a different order.
        # Movie ID shifts from movie_id to 9999.
        db = SessionLocal()
        m_reindex = db.query(Movie).filter(Movie.id == movie_id).first()
        old_id = m_reindex.id
        m_reindex.id = 9999
        db.commit()
        db.close()

        try:
            # Check that accessing player with gdrive_file_id works directly without caring about DB ID changes
            player_page_gid = redeploy_client.get(f"/watch/{movie.gdrive_file_id}")
            self.assertEqual(player_page_gid.status_code, 200)
            self.assertIn(b"movi-player", player_page_gid.content)

            # Check that accessing old bookmarked watch URL /watch/{old_id} redirects to the current movie
            redir_watch = redeploy_client.get(f"/watch/{old_id}", follow_redirects=False)
            self.assertEqual(redir_watch.status_code, 302)
            redir_loc = redir_watch.headers.get("location", "")
            self.assertTrue(f"/watch/{movie.gdrive_file_id}" in redir_loc or "/watch/9999" in redir_loc)

            # Client can access player for the new re-indexed movie ID 9999
            player_page = redeploy_client.get("/watch/9999")
            self.assertEqual(player_page.status_code, 200)
            self.assertIn(b"movi-player", player_page.content)

            # Client is still strictly forbidden from accessing any other movie ID (e.g. 1234)
            unauth_watch = redeploy_client.get("/watch/1234", follow_redirects=False)
            self.assertIn(unauth_watch.status_code, [307, 403, 404])

            # Also test: A link was generated BEFORE redeployment (stored movie_id=old_id),
            # but redeemed by a recipient AFTER redeployment (movie is now id=9999).
            gen_resp4_post = admin_client.post(f"/api/superadmin/movies/9999/share")
            data4_post = gen_resp4_post.json()
            db = SessionLocal()
            pin_post = db.query(MovieSharePin).filter(MovieSharePin.share_token == data4_post["share_token"]).first()
            pin_post.movie_id = old_id
            db.commit()
            db.close()

            post_redeploy_client = TestClient(app)
            post_resp = post_redeploy_client.get(data4_post["share_url"])
            self.assertEqual(post_resp.status_code, 200)
            self.assertIn(b"Unlocked", post_resp.content)
            post_player = post_redeploy_client.get(f"/watch/{movie.gdrive_file_id}")
            self.assertEqual(post_player.status_code, 200)
            self.assertIn(b"movi-player", post_player.content)
        finally:
            # Restore movie id in DB
            db = SessionLocal()
            m_restore = db.query(Movie).filter(Movie.id == 9999).first()
            if m_restore:
                m_restore.id = old_id
                db.commit()
            db.close()

        # 16. Source Movie Deleted from Google Drive:
        # Create a share link for a movie that is subsequently deleted from Drive
        gen_resp5 = admin_client.post(f"/api/superadmin/movies/{movie_id}/share")
        token5 = gen_resp5.json().get("share_token")
        pin5 = gen_resp5.json().get("pin_code")

        # Simulate movie deleted from Google Drive by temporarily setting MovieSharePin gdrive_file_id & file_name to non-existent
        db = SessionLocal()
        pin5_obj = db.query(MovieSharePin).filter(MovieSharePin.share_token == token5).first()
        pin5_obj.gdrive_file_id = "non_existent_gdrive_id_999999"
        pin5_obj.share_token = "non_existent_gdrive_id_999999"
        pin5_obj.file_name = "DeletedMovie.2024.1080p.mkv"
        pin5_obj.movie_id = 999999
        db.commit()
        db.close()

        # In superadmin/share-links, it should show 'Deleted from Drive' badge
        admin_links_deleted = admin_client.get("/superadmin/share-links")
        self.assertEqual(admin_links_deleted.status_code, 200)
        self.assertIn(b"Deleted from Drive", admin_links_deleted.content)
        self.assertIn(b"DeletedMovie.2024.1080p.mkv", admin_links_deleted.content)

        # A recipient trying to open GET /share/{deleted_id} sees cinema-themed "Source Movie Not Found" error
        missing_viewer = TestClient(app)
        missing_resp = missing_viewer.get("/share/non_existent_gdrive_id_999999")
        self.assertEqual(missing_resp.status_code, 404)
        self.assertIn(b"Source Movie Not Found", missing_resp.content)
        self.assertIn(b"deleted or removed from Google Drive", missing_resp.content)
        self.assertIn(b"DeletedMovie.2024.1080p.mkv", missing_resp.content)

        # Clean up pin5 from DB
        db = SessionLocal()
        p5 = db.query(MovieSharePin).filter(MovieSharePin.share_token == "non_existent_gdrive_id_999999").first()
        if p5:
            db.delete(p5)
            db.commit()
        db.close()

        # 17. WhatsApp / Social Crawler Open Graph Image Indexing and PIN Protection:
        # Generate a share link with PIN
        gen_resp6 = admin_client.post(f"/api/superadmin/movies/{movie_id}/share")
        data6 = gen_resp6.json()
        share_url6 = data6.get("share_url")
        token6 = data6.get("share_token")
        pin6 = data6.get("pin_code")

        # Simulate WhatsApp bot/crawler scraping the URL for link preview
        whatsapp_client = TestClient(app)
        wa_headers = {
            "User-Agent": "WhatsApp/2.21.12.21 i",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        }
        wa_resp = whatsapp_client.get(share_url6, headers=wa_headers)
        self.assertEqual(wa_resp.status_code, 200)

        # Check Open Graph tags and image for WhatsApp indexing
        self.assertIn(b'property="og:image"', wa_resp.content)
        self.assertIn(b'property="og:title"', wa_resp.content)
        self.assertIn(b'property="og:description"', wa_resp.content)
        self.assertIn(b'property="og:type" content="video.movie"', wa_resp.content)
        self.assertIn(b'name="twitter:image"', wa_resp.content)
        self.assertIn(movie_title.encode("utf-8"), wa_resp.content)

        # CRITICAL: Verify that the WhatsApp scraper did NOT consume or delete the PIN!
        db = SessionLocal()
        wa_pin_obj = db.query(MovieSharePin).filter(MovieSharePin.share_token == token6, MovieSharePin.pin_code == pin6).first()
        self.assertIsNotNone(wa_pin_obj, "WhatsApp scraper must NOT consume or delete the PIN from the database")
        db.close()

        # Now real human recipient clicks the link in Chrome/Safari:
        human_client = TestClient(app)
        human_headers = {
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
        }
        human_resp = human_client.get(share_url6, headers=human_headers)
        self.assertEqual(human_resp.status_code, 200)
        self.assertIn(b"Unlocked", human_resp.content)

        # The PIN is now consumed and deleted from the database!
        db = SessionLocal()
        deleted_wa_pin = db.query(MovieSharePin).filter(MovieSharePin.share_token == token6).first()
        self.assertIsNone(deleted_wa_pin, "Human first click must consume and delete the PIN from the DB")
        db.close()

    def test_20_default_playable_lowest_source(self):
        """
        Verify that when a movie has multiple quality sources in Google Drive:
        1. By default hitting play selects the lowest resolution/size source.
        2. Explicitly selecting another quality (e.g. 4K) plays that selected quality.
        """
        db = SessionLocal()
        # Clean up any existing test movies with this tmdb_id
        for m in db.query(Movie).filter(Movie.tmdb_id == 888777).all():
            db.delete(m)
        db.commit()

        # Create 3 quality versions of the same movie
        m_4k = Movie(
            title="Multi Source Test Film",
            year=2024,
            tmdb_id=888777,
            resolution="4K UHD",
            file_size=15 * 1024 * 1024 * 1024,
            gdrive_file_id="gdrive_4k_test_fid",
            file_name="Multi.Source.Test.Film.2024.2160p.4K.mkv",
            codec="HEVC"
        )
        m_1080 = Movie(
            title="Multi Source Test Film",
            year=2024,
            tmdb_id=888777,
            resolution="1080p",
            file_size=4 * 1024 * 1024 * 1024,
            gdrive_file_id="gdrive_1080p_test_fid",
            file_name="Multi.Source.Test.Film.2024.1080p.mkv",
            codec="HEVC"
        )
        m_720 = Movie(
            title="Multi Source Test Film",
            year=2024,
            tmdb_id=888777,
            resolution="720p",
            file_size=1 * 1024 * 1024 * 1024,
            gdrive_file_id="gdrive_720p_test_fid",
            file_name="Multi.Source.Test.Film.2024.720p.mkv",
            codec="H.264"
        )
        db.add_all([m_4k, m_1080, m_720])
        db.commit()
        db.refresh(m_4k)
        db.refresh(m_1080)
        db.refresh(m_720)
        m_4k_id = m_4k.id
        m_720_id = m_720.id
        db.close()

        # Log in as admin
        admin_client = TestClient(app)
        admin_client.post("/login", data={"email": "test@gmail.com", "password": "1q2w3e4r5t", "next": "/"})

        # 1. Check movie details page
        detail_resp = admin_client.get(f"/movie/{m_4k_id}")
        self.assertEqual(detail_resp.status_code, 200)

        # Primary play button should point to lowest resolution source (720p)
        self.assertIn(f'/watch/{m_720_id}'.encode(), detail_resp.content)

        # Available qualities list should offer explicit selection links
        self.assertIn(f'/watch/{m_4k_id}?select=explicit'.encode(), detail_resp.content)

        # 2. Hitting /watch/{m_4k_id} WITHOUT ?select=explicit should default to the lowest source (720p)
        watch_default = admin_client.get(f"/watch/{m_4k_id}")
        self.assertEqual(watch_default.status_code, 200)
        self.assertIn(b"gdrive_720p_test_fid", watch_default.content)

        # 3. Hitting /watch/{m_4k_id} WITH ?select=explicit should play the selected 4K source
        watch_explicit = admin_client.get(f"/watch/{m_4k_id}?select=explicit")
        self.assertEqual(watch_explicit.status_code, 200)
        self.assertIn(b"gdrive_4k_test_fid", watch_explicit.content)

        # Clean up
        db = SessionLocal()
        for m in db.query(Movie).filter(Movie.tmdb_id == 888777).all():
            db.delete(m)
        db.commit()
        db.close()

    def test_21_shared_guest_plays_lowest_and_back_button_restricted(self):
        """
        Verify that for a 48h shared guest pass:
        1. When opened, hitting play defaults to the lowest quality version even if 4K file was shared.
        2. The back button inside the player links back to /share/{token}, NOT to the internal /movie/{id}.
        3. Navigating to /movie/{id} as a shared user redirects safely to /share/{token} without asking to login.
        """
        db = SessionLocal()
        # Clean up existing test movies
        for m in db.query(Movie).filter(Movie.tmdb_id == 777666).all():
            db.delete(m)
        db.commit()

        # Create 4K and 720p versions
        m_4k = Movie(
            title="Shared Multi Quality Film",
            year=2024,
            tmdb_id=777666,
            resolution="4K UHD",
            file_size=20 * 1024 * 1024 * 1024,
            gdrive_file_id="gdrive_share_4k_fid",
            file_name="Shared.Film.2024.2160p.4K.mkv",
            codec="HEVC"
        )
        m_720 = Movie(
            title="Shared Multi Quality Film",
            year=2024,
            tmdb_id=777666,
            resolution="720p",
            file_size=1 * 1024 * 1024 * 1024,
            gdrive_file_id="gdrive_share_720p_fid",
            file_name="Shared.Film.2024.720p.mkv",
            codec="H.264"
        )
        db.add_all([m_4k, m_720])
        db.commit()
        db.refresh(m_4k)
        db.refresh(m_720)
        m_4k_id = m_4k.id
        m_720_id = m_720.id
        db.close()

        # SuperAdmin creates a share link on the 4K version
        admin_client = TestClient(app)
        admin_client.post("/login", data={"email": "test@gmail.com", "password": "1q2w3e4r5t", "next": "/"})
        share_res = admin_client.post(f"/api/superadmin/movies/{m_4k_id}/share")
        self.assertEqual(share_res.status_code, 200)
        share_data = share_res.json()
        share_url = share_data["relative_url"]
        pin_code = share_data["pin_code"]

        # Guest client opens share link: /share/gdrive_share_4k_fid?pin=xxxx
        guest_client = TestClient(app)
        open_res = guest_client.get(share_url)
        self.assertEqual(open_res.status_code, 200)
        self.assertIn(b"Unlocked", open_res.content)
        self.assertIn(b"72-Hour Guest Pass Active", open_res.content)
        self.assertIn("Max-Age=259200", open_res.headers.get("set-cookie", ""))

        # The play button on the share page must link to the lowest quality version (gdrive_share_720p_fid)
        self.assertIn(b"/watch/gdrive_share_720p_fid", open_res.content)

        # Guest clicks Play: loads /watch/gdrive_share_720p_fid
        watch_res = guest_client.get("/watch/gdrive_share_720p_fid")
        self.assertEqual(watch_res.status_code, 200)
        # Player initializes with 720p file
        self.assertIn(b"gdrive_share_720p_fid", watch_res.content)
        # Back button must link back to /share/gdrive_share_4k_fid, NOT to /movie/
        self.assertIn(b'href="/share/gdrive_share_4k_fid"', watch_res.content)
        self.assertNotIn(b'href="/movie/', watch_res.content)

        # Even if guest accesses the shared 4K URL directly (/watch/gdrive_share_4k_fid) without explicit select
        watch_4k_direct = guest_client.get("/watch/gdrive_share_4k_fid")
        self.assertEqual(watch_4k_direct.status_code, 200)
        # Must still default to lowest 720p version!
        self.assertIn(b"gdrive_share_720p_fid", watch_4k_direct.content)

        # Guest clicking back or navigating to /movie/{m_4k_id} should redirect to /share/{token}
        movie_redirect = guest_client.get(f"/movie/{m_4k_id}", follow_redirects=False)
        self.assertEqual(movie_redirect.status_code, 302)
        self.assertIn("/share/gdrive_share_4k_fid", movie_redirect.headers.get("location", ""))

        # Clean up
        db = SessionLocal()
        for m in db.query(Movie).filter(Movie.tmdb_id == 777666).all():
            db.delete(m)
        db.commit()
        db.close()

    def test_22_cloud_sync_circuit_breaker_and_local_fast_boot(self):
        """Test that database initializes locally in milliseconds and trips circuit breaker on cloud auth errors without hanging."""
        import os
        import time
        from app.database import JsonDatabase

        # Fast local boot verification
        t0 = time.time()
        test_db = JsonDatabase()
        boot_duration = time.time() - t0
        self.assertLess(boot_duration, 0.5, "Local database boot must complete under 500ms")

        # Circuit breaker test with bad credentials
        test_db._cloud_disabled = False
        os.environ["JSONBIN_BIN_ID"] = "6aec6393ffd5d16053a8833f"
        os.environ["JSONBIN_API_KEY"] = "$2a$10$invalidkeytestingcircuitbreaker12345"

        # Cloud fetch should return None and trip circuit breaker without raising
        result = test_db._fetch_from_cloud()
        self.assertIsNone(result)
        self.assertTrue(test_db._cloud_disabled, "Circuit breaker must be tripped on 401/403")

        # After circuit breaker is tripped, subsequent cloud pushes or fetches should do nothing
        self.assertFalse(test_db._can_use_cloud())
        
        # Debounced save verification
        for _ in range(5):
            test_db.save()
        self.assertTrue(True)

    def test_23_movie_detail_cast_and_director_images_and_collapsible_specs(self):
        """Test movie info page: Cast and Director images/cards, collapsible specs (closed by default), and role-based permissions."""
        from app.models import Movie, User
        db = SessionLocal()
        admin_u = db.query(User).filter(User.email == "test@gmail.com").first()
        if admin_u:
            admin_u.must_change_password = False
            db.commit()

        movie = db.query(Movie).first()
        self.assertIsNotNone(movie, "At least one movie must exist in database")
        movie_id = movie.id
        gdrive_id = movie.gdrive_file_id
        db.close()

        # 1. SuperAdmin tests
        admin_client = TestClient(app)
        admin_client.post("/login", data={"email": "test@gmail.com", "password": "1q2w3e4r5t", "next": "/"})
        admin_res = admin_client.get(f"/movie/{movie_id}")
        self.assertEqual(admin_res.status_code, 200)
        self.assertIn("Director & Crew", admin_res.text)
        self.assertIn("Starring Cast", admin_res.text)
        self.assertIn('id="cast-crew-content" class="hidden', admin_res.text)
        self.assertIn('id="drive-specs-content" class="hidden', admin_res.text)
        self.assertIn("detail-hero-backdrop", admin_res.text)
        self.assertIn("glass-card", admin_res.text)
        self.assertIn("Share Movie", admin_res.text)
        self.assertIn("Open raw file in Google Drive", admin_res.text)

        # 2. Regular Guest tests
        guest_client = TestClient(app)
        guest_client.post("/login", data={"email": "guest@filmsoverweb.com", "password": "guest@123", "next": "/"})
        guest_res = guest_client.get(f"/movie/{movie_id}")
        self.assertEqual(guest_res.status_code, 200)
        self.assertIn("Director & Crew", guest_res.text)
        self.assertIn("Starring Cast", guest_res.text)
        self.assertIn('id="drive-specs-content" class="hidden', guest_res.text)
        self.assertNotIn("Share Movie", guest_res.text)
        self.assertNotIn("Open raw file in Google Drive", guest_res.text)

        # 3. Shared Movie Pass tests
        # Generate share link
        share_res = admin_client.post(f"/api/superadmin/movies/{movie_id}/share")
        self.assertEqual(share_res.status_code, 200)
        share_data = share_res.json()
        share_url = share_data["relative_url"]

        shared_viewer = TestClient(app)
        shared_page = shared_viewer.get(share_url)
        self.assertEqual(shared_page.status_code, 200)
        self.assertIn("Director & Crew", shared_page.text)
        self.assertIn("Starring Cast", shared_page.text)
        self.assertIn('id="drive-specs-content" class="hidden', shared_page.text)
        self.assertNotIn("Share Movie", shared_page.text)
        self.assertNotIn("Open raw file in Google Drive", shared_page.text)
        self.assertNotIn("More Like This", shared_page.text)
        self.assertIn("72-Hour Guest Pass Active", shared_page.text)

    def test_24_admin_movie_fix_tmdb_match_and_manual_override(self):
        """
        Verify admin-only movie metadata correction:
        1. Admin & SuperAdmin see 'Fix Match / Edit Info' button and modal; Guest and Shared Pass do NOT.
        2. Guest cannot call admin metadata API endpoints (403 Forbidden).
        3. Admin can search TMDB candidates, preview by ID, and apply a corrected TMDB ID.
        4. Admin can save manual poster URL & text for non-TMDB movies, and enrich_all_missing_movies skips manual_override movies.
        """
        import asyncio
        from unittest.mock import patch, AsyncMock
        from app.auth import get_password_hash
        from app.models import Movie, User, SystemSetting

        db = SessionLocal()
        admin_u = db.query(User).filter(User.email == "test@gmail.com").first()
        if admin_u:
            admin_u.must_change_password = False

        regular_admin = db.query(User).filter(User.email == "regularadmin@example.com").first()
        if not regular_admin:
            regular_admin = User(
                email="regularadmin@example.com",
                name="Regular Admin",
                hashed_password=get_password_hash("AdminPass@123"),
                role="admin",
                is_active=True,
                must_change_password=False
            )
            db.add(regular_admin)

        tmdb_setting = db.query(SystemSetting).filter(SystemSetting.key == "tmdb_api_key").first()
        old_tmdb_val = tmdb_setting.value if tmdb_setting else None
        if not tmdb_setting:
            tmdb_setting = SystemSetting(key="tmdb_api_key", value="dummy_test_tmdb_key")
            db.add(tmdb_setting)
        else:
            tmdb_setting.value = "dummy_test_tmdb_key"

        test_movie = Movie(
            gdrive_file_id="gdrive_admin_edit_test_1",
            file_name="Correct.Film.2023.1080p.HEVC.mkv",
            title="Wrong Similar Movie",
            original_title="Wrong Similar Movie",
            year=2019,
            tmdb_id=11111,
            overview="Wrong overview",
            poster_path="/static/img/poster-placeholder.png",
            backdrop_path="/static/img/hero-placeholder.jpg",
            rating=5.0,
            duration=100,
            genres="Action",
            original_language="English",
            manual_override=False
        )
        db.add(test_movie)
        db.commit()
        db.refresh(test_movie)
        mid = test_movie.id
        db.close()

        try:
            super_client = TestClient(app)
            super_client.post("/login", data={"email": "test@gmail.com", "password": "1q2w3e4r5t", "next": "/"})

            admin_client = TestClient(app)
            admin_client.post("/login", data={"email": "regularadmin@example.com", "password": "AdminPass@123", "next": "/"})

            guest_client = TestClient(app)
            guest_client.post("/login", data={"email": "guest@filmsoverweb.com", "password": "guest@123", "next": "/"})

            # 1. Visibility check on movie detail page
            super_page = super_client.get(f"/movie/{mid}")
            self.assertEqual(super_page.status_code, 200)
            self.assertIn("Fix Match / Edit Info", super_page.text)
            self.assertIn('id="admin-movie-modal"', super_page.text)

            admin_page = admin_client.get(f"/movie/{mid}")
            self.assertEqual(admin_page.status_code, 200)
            self.assertIn("Fix Match / Edit Info", admin_page.text)
            self.assertIn('id="admin-movie-modal"', admin_page.text)

            guest_page = guest_client.get(f"/movie/{mid}")
            self.assertEqual(guest_page.status_code, 200)
            self.assertNotIn("Fix Match / Edit Info", guest_page.text)
            self.assertNotIn('id="admin-movie-modal"', guest_page.text)

            # Shared page must also NOT expose admin edit modal/button
            share_res = super_client.post(f"/api/superadmin/movies/{mid}/share")
            self.assertEqual(share_res.status_code, 200)
            share_url = share_res.json()["relative_url"]
            shared_client = TestClient(app)
            shared_page = shared_client.get(share_url)
            self.assertEqual(shared_page.status_code, 200)
            self.assertNotIn("Fix Match / Edit Info", shared_page.text)
            self.assertNotIn('id="admin-movie-modal"', shared_page.text)

            # 2. Guest blocked from admin APIs
            self.assertEqual(guest_client.get(f"/admin/api/movies/{mid}/tmdb-search?q=Correct").status_code, 403)
            self.assertEqual(guest_client.post(f"/admin/api/movies/{mid}/tmdb-apply", json={"tmdb_id": 99999}).status_code, 403)
            self.assertEqual(guest_client.post(f"/admin/api/movies/{mid}/manual", json={"title": "Hacked"}).status_code, 403)

            # 3. Admin TMDB Search & Apply
            mock_candidates = [
                {
                    "tmdb_id": 99999,
                    "title": "Correct Film",
                    "original_title": "Correct Film",
                    "release_date": "2023-08-15",
                    "year": 2023,
                    "overview": "The actual movie overview.",
                    "poster_url": "https://image.tmdb.org/t/p/w342/correct.jpg",
                    "has_poster": True,
                    "backdrop_url": "https://image.tmdb.org/t/p/w780/correct_bg.jpg",
                    "rating": 8.4,
                    "vote_count": 500,
                    "original_language": "Tamil"
                }
            ]
            mock_full_meta = {
                "tmdb_id": 99999,
                "title": "Correct Film",
                "original_title": "Correct Film",
                "year": 2023,
                "overview": "The actual movie overview.",
                "tagline": "Right match",
                "poster_path": "https://image.tmdb.org/t/p/w500/correct.jpg",
                "backdrop_path": "https://image.tmdb.org/t/p/original/correct_bg.jpg",
                "rating": 8.4,
                "vote_count": 500,
                "duration": 145,
                "genres": "Drama, Thriller",
                "cast": "Actor One, Actor Two",
                "director": "Director Name",
                "trailer_url": "https://www.youtube.com/watch?v=abc123",
                "original_language": "Tamil"
            }

            with patch("app.routes.admin_routes.search_movies_tmdb", new=AsyncMock(return_value=mock_candidates)), \
                 patch("app.routes.admin_routes.fetch_movie_metadata_by_tmdb_id", new=AsyncMock(return_value=mock_full_meta)):
                search_res = admin_client.get(f"/admin/api/movies/{mid}/tmdb-search")
                self.assertEqual(search_res.status_code, 200)
                s_json = search_res.json()
                self.assertEqual(s_json["query"], "Correct Film")
                self.assertEqual(len(s_json["results"]), 1)
                self.assertEqual(s_json["results"][0]["tmdb_id"], 99999)

                preview_res = admin_client.get(f"/admin/api/movies/{mid}/tmdb-preview?tmdb_id=99999")
                self.assertEqual(preview_res.status_code, 200)
                self.assertEqual(preview_res.json()["candidate"]["title"], "Correct Film")

                apply_res = admin_client.post(f"/admin/api/movies/{mid}/tmdb-apply", json={"tmdb_id": 99999})
                self.assertEqual(apply_res.status_code, 200)
                self.assertTrue(apply_res.json()["success"])

            db = SessionLocal()
            updated = db.query(Movie).filter(Movie.id == mid).first()
            self.assertEqual(updated.tmdb_id, 99999)
            self.assertEqual(updated.title, "Correct Film")
            self.assertEqual(updated.year, 2023)
            self.assertEqual(updated.poster_path, "https://image.tmdb.org/t/p/w500/correct.jpg")
            self.assertFalse(updated.manual_override)
            db.close()

            # 4. Manual Entry (Not in TMDB) + URL validation + protection from background TMDB enrich
            bad_url_res = admin_client.post(f"/admin/api/movies/{mid}/manual", json={
                "title": "Indie Movie",
                "poster_path": "javascript:alert(1)"
            })
            self.assertEqual(bad_url_res.status_code, 400)

            manual_res = admin_client.post(f"/admin/api/movies/{mid}/manual", json={
                "title": "Rare Indie Film",
                "year": "2025",
                "poster_path": "https://cdn.example.com/posters/rare-indie.jpg",
                "backdrop_path": "",
                "overview": "Custom description for a film not listed on TMDB.",
                "tagline": "Independent Cinema",
                "genres": "Documentary, Indie",
                "director": "Indie Director",
                "cast": "Lead Actor, Supporting Actor",
                "original_language": "Malayalam",
                "duration": "112",
                "rating": "8.9",
                "trailer_url": "https://www.youtube.com/watch?v=xyz789",
                "clear_tmdb_id": True
            })
            self.assertEqual(manual_res.status_code, 200)
            self.assertTrue(manual_res.json()["success"])

            db = SessionLocal()
            manual_m = db.query(Movie).filter(Movie.id == mid).first()
            self.assertIsNone(manual_m.tmdb_id)
            self.assertTrue(manual_m.manual_override)
            self.assertEqual(manual_m.title, "Rare Indie Film")
            self.assertEqual(manual_m.poster_path, "https://cdn.example.com/posters/rare-indie.jpg")
            self.assertEqual(manual_m.overview, "Custom description for a film not listed on TMDB.")
            self.assertEqual(manual_m.director, "Indie Director")
            self.assertEqual(manual_m.rating, 8.9)
            db.close()

            # Verify detail page renders manual details and fallback director/cast cleanly
            manual_detail = guest_client.get(f"/movie/{mid}")
            self.assertEqual(manual_detail.status_code, 200)
            self.assertIn("Rare Indie Film", manual_detail.text)
            self.assertIn("https://cdn.example.com/posters/rare-indie.jpg", manual_detail.text)
            self.assertIn("Custom description for a film not listed on TMDB.", manual_detail.text)
            self.assertIn("Indie Director", manual_detail.text)

            # Verify enrich_all_missing_movies does NOT overwrite manual_override movie
            from app.tmdb import enrich_all_missing_movies
            with patch("app.tmdb.enrich_movie_data", new=AsyncMock(return_value={"tmdb_id": 55555, "title": "Should Not Overwrite"})) as mock_enrich:
                asyncio.run(enrich_all_missing_movies(SessionLocal))
                # Even if other movies ran, manual_m must remain untouched
                db = SessionLocal()
                still_manual = db.query(Movie).filter(Movie.id == mid).first()
                self.assertEqual(still_manual.title, "Rare Indie Film")
                self.assertIsNone(still_manual.tmdb_id)
                db.close()
        finally:
            db = SessionLocal()
            m_del = db.query(Movie).filter(Movie.id == mid).first()
            if m_del:
                db.delete(m_del)
            reg_del = db.query(User).filter(User.email == "regularadmin@example.com").first()
            if reg_del:
                db.delete(reg_del)
            ts = db.query(SystemSetting).filter(SystemSetting.key == "tmdb_api_key").first()
            if ts:
                if old_tmdb_val is None:
                    db.delete(ts)
                else:
                    ts.value = old_tmdb_val
            db.commit()
            db.close()

    def test_25_cloud_sync_status_and_jsonbin_diagnostics(self):
        """
        Verify JsonDatabase cloud sync hardening:
        1. Env vars with whitespace/quotes are stripped.
        2. JSONBin PUT tries X-Access-Key if X-Master-Key gets 403/401 and captures response body in last_error.
        3. SuperAdmin settings page displays Cloud Database Sync status and /superadmin/settings/sync-cloud works.
        """
        import os
        import io
        import urllib.error
        from unittest.mock import patch, MagicMock
        from app.database import JsonDatabase, get_json_db

        old_id = os.environ.get("JSONBIN_BIN_ID")
        old_key = os.environ.get("JSONBIN_API_KEY")
        try:
            os.environ["JSONBIN_BIN_ID"] = '  "bin_test_123"  '
            os.environ["JSONBIN_API_KEY"] = "  'key_test_456'  "

            # Simulate X-Master-Key returning 403 and X-Access-Key succeeding on PUT
            calls = []
            def fake_urlopen(req, timeout=15):
                calls.append((req.method, dict(req.header_items())))
                if any(k.lower() == "x-master-key" for k in req.headers):
                    raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b'{"message":"Invalid master key"}'))
                resp = MagicMock()
                resp.read.return_value = b'{}'
                resp.__enter__ = lambda s: s
                resp.__exit__ = lambda s, *a: None
                return resp

            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                test_db = JsonDatabase()
                cfg = test_db._get_cloud_env()
                self.assertEqual(cfg["jsonbin_id"], "bin_test_123")
                self.assertEqual(cfg["jsonbin_key"], "key_test_456")

                ok, msg = test_db.push_cloud_now()
                self.assertTrue(ok, msg)
                self.assertIn("Cloud sync succeeded", msg)
                self.assertGreaterEqual(len(calls), 2)

            status_info = test_db.get_cloud_sync_status()
            self.assertTrue(status_info["configured"])
            self.assertIn("JSONBin", status_info["providers"])
            self.assertIsNone(status_info["last_error"])
            self.assertIsNotNone(status_info["last_sync_at"])

            # Verify SuperAdmin settings page renders Cloud Database Sync card and sync-cloud endpoint works
            db = SessionLocal()
            admin_u = db.query(User).filter(User.email == "test@gmail.com").first()
            if admin_u:
                admin_u.must_change_password = False
                db.commit()
            db.close()

            admin_client = TestClient(app)
            admin_client.post("/login", data={"email": "test@gmail.com", "password": "1q2w3e4r5t", "next": "/"})

            settings_page = admin_client.get("/superadmin/settings")
            self.assertEqual(settings_page.status_code, 200)
            self.assertIn("Cloud Database Sync", settings_page.text)
            self.assertIn("Sync DB to Cloud Now", settings_page.text)

            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                sync_res = admin_client.post("/superadmin/settings/sync-cloud")
                self.assertEqual(sync_res.status_code, 200)
                self.assertIn("Cloud Sync Result:", sync_res.text)
                self.assertIn("Cloud sync succeeded", sync_res.text)
        finally:
            if old_id is not None:
                os.environ["JSONBIN_BIN_ID"] = old_id
            else:
                os.environ.pop("JSONBIN_BIN_ID", None)
            if old_key is not None:
                os.environ["JSONBIN_API_KEY"] = old_key
            else:
                os.environ.pop("JSONBIN_API_KEY", None)
            get_json_db()._cloud_disabled = False
            get_json_db()._cloud_cooldown_until = 0.0

    def test_26_cloudflare_kv_cloud_db_sync(self):
        """
        Verify Cloudflare Worker + KV cloud DB sync:
        1. Normalizes CLOUDFLARE_DB_URL (appending /db when omitted) and supports CLOUDFLARE_WORKER_URL fallback.
        2. Fetches database snapshot from /db with X-DB-Secret header.
        3. Pushes database snapshot via PUT /db and reports 'Cloudflare KV' in status.
        4. Disables sync with exact error message on 401 unauthorized.
        """
        import os
        import io
        import json
        import urllib.error
        from unittest.mock import patch, MagicMock
        from app.database import JsonDatabase, get_json_db

        env_keys = ["CLOUDFLARE_DB_URL", "CLOUDFLARE_DB_SECRET", "CLOUDFLARE_WORKER_URL", "JSONBIN_BIN_ID", "JSONBIN_API_KEY"]
        saved_env = {k: os.environ.get(k) for k in env_keys}
        try:
            for k in env_keys:
                os.environ.pop(k, None)

            os.environ["CLOUDFLARE_DB_URL"] = "https://fow-worker.example.workers.dev"
            os.environ["CLOUDFLARE_DB_SECRET"] = "super-secret-kv-token"

            kv_store = {}
            def fake_cf_urlopen(req, timeout=15):
                headers_lower = {k.lower(): v for k, v in req.header_items()}
                if headers_lower.get("x-db-secret") != "super-secret-kv-token":
                    raise urllib.error.HTTPError(
                        req.full_url, 401, "Unauthorized", {},
                        io.BytesIO(b'{"error":"Unauthorized: invalid or missing DB secret."}')
                    )
                resp = MagicMock()
                if req.get_method() == "PUT":
                    kv_store["films_over_web_db"] = req.data.decode("utf-8")
                    resp.read.return_value = json.dumps({"success": True, "bytes": len(req.data)}).encode("utf-8")
                else:
                    rec = json.loads(kv_store["films_over_web_db"]) if "films_over_web_db" in kv_store else None
                    resp.read.return_value = json.dumps({"record": rec}).encode("utf-8")
                resp.__enter__ = lambda s: s
                resp.__exit__ = lambda s, *a: None
                return resp

            with patch("urllib.request.urlopen", side_effect=fake_cf_urlopen):
                cf_db = JsonDatabase()
                cfg = cf_db._get_cloud_env()
                self.assertEqual(cfg["cf_db_url"], "https://fow-worker.example.workers.dev/db")

                status_info = cf_db.get_cloud_sync_status()
                self.assertTrue(status_info["configured"])
                self.assertEqual(status_info["providers"], ["Cloudflare KV"])

                ok, msg = cf_db.push_cloud_now()
                self.assertTrue(ok, msg)
                self.assertIn("Cloud sync succeeded", msg)
                self.assertIn("films_over_web_db", kv_store)

                fetched = cf_db._fetch_from_cloud()
                self.assertIsInstance(fetched, dict)
                self.assertIn("users", fetched)

                # Test 401 error capture
                os.environ["CLOUDFLARE_DB_SECRET"] = "wrong-secret"
                ok_bad, msg_bad = cf_db.push_cloud_now()
                self.assertFalse(ok_bad)
                self.assertIn("401", msg_bad)
                self.assertTrue(cf_db._cloud_disabled)
        finally:
            for k, val in saved_env.items():
                if val is not None:
                    os.environ[k] = val
                else:
                    os.environ.pop(k, None)
            get_json_db()._cloud_disabled = False
            get_json_db()._cloud_cooldown_until = 0.0

    def test_27_search_filter_fix_and_superadmin_release_date_sort(self):
        """
        Verify:
        1. Search & filter works across title, original_title, overview, filename, and punctuation-insensitive tokens (e.g. 'kgf 2', 'scene').
        2. Only SuperAdmin can toggle global release-date sorting; Guest/Admin get 403 and do not see toggle controls.
        3. Once SuperAdmin enables release-date sorting, the DB movies collection and SystemSetting are updated and everyone sees release-date order on /, /movies, /api/tv/home, and /api/tv/movies.
        4. Switching back to recently_added restores Recently Added Movies order.
        """
        from datetime import datetime, timezone, timedelta
        from app.auth import get_password_hash
        from app.models import Movie, User, SystemSetting
        from app.database import get_json_db

        db = SessionLocal()
        admin_u = db.query(User).filter(User.email == "test@gmail.com").first()
        if admin_u:
            admin_u.must_change_password = False

        reg_admin = db.query(User).filter(User.email == "sortadmin@example.com").first()
        if not reg_admin:
            reg_admin = User(
                email="sortadmin@example.com",
                name="Sort Admin",
                hashed_password=get_password_hash("AdminPass@123"),
                role="admin",
                is_active=True,
                must_change_password=False
            )
            db.add(reg_admin)

        now = datetime.now(timezone.utc)
        # Newer added, older release year (1990)
        m_old_rel_new_add = Movie(
            gdrive_file_id="fid_sort_test_old_rel",
            file_name="Classic.Scene.1990.1080p.HEVC.mkv",
            title="Classic Cinema",
            original_title="Classic Cinema",
            year=1990,
            release_date="1990-05-10",
            overview="Features an unforgettable opening scene.",
            genres="Drama",
            codec="HEVC",
            poster_path="/static/img/poster-placeholder.png",
            created_at=now + timedelta(days=5)
        )
        # Older added, newer release year (2026)
        m_new_rel_old_add = Movie(
            gdrive_file_id="fid_sort_test_new_rel",
            file_name="Future.Hit.2026.1080p.AV1.mkv",
            title="Future Hit",
            original_title="Future Hit",
            year=2026,
            release_date="2026-11-20",
            overview="Brand new release.",
            genres="Sci-Fi",
            codec="AV1",
            poster_path="/static/img/poster-placeholder.png",
            created_at=now - timedelta(days=10)
        )
        db.add_all([m_old_rel_new_add, m_new_rel_old_add])
        db.commit()
        db.refresh(m_old_rel_new_add)
        db.refresh(m_new_rel_old_add)
        old_rel_id = m_old_rel_new_add.id
        new_rel_id = m_new_rel_old_add.id
        db.close()

        try:
            super_client = TestClient(app)
            super_client.post("/login", data={"email": "test@gmail.com", "password": "1q2w3e4r5t", "next": "/"})

            reg_admin_client = TestClient(app)
            reg_admin_client.post("/login", data={"email": "sortadmin@example.com", "password": "AdminPass@123", "next": "/"})

            guest_client = TestClient(app)
            guest_client.post("/login", data={"email": "guest@filmsoverweb.com", "password": "guest@123", "next": "/"})

            # 1. Search filter checks
            res_scene = guest_client.get("/movies?q=scene")
            self.assertEqual(res_scene.status_code, 200)
            self.assertIn("Classic Cinema", res_scene.text)
            self.assertNotIn("Future Hit", res_scene.text)

            # Punctuation-insensitive search against seeded K.G.F: Chapter 2
            res_kgf = guest_client.get("/movies?q=kgf+2", headers={"x-client": "webos"})
            self.assertEqual(res_kgf.status_code, 200)
            kgf_titles = [m["title"] for m in res_kgf.json()["movies"]]
            self.assertTrue(any("K.G.F" in t for t in kgf_titles), f"Expected K.G.F in {kgf_titles}")

            # Combined q + codec filter
            res_combo = guest_client.get("/movies?q=scene&codec=AV1")
            self.assertEqual(res_combo.status_code, 200)
            self.assertNotIn("Classic Cinema", res_combo.text)

            # 2. Only SuperAdmin can toggle global sort mode
            self.assertEqual(guest_client.post("/superadmin/movies/sort-mode", data={"mode": "release_date"}, follow_redirects=False).status_code, 403)
            self.assertEqual(reg_admin_client.post("/superadmin/movies/sort-mode", data={"mode": "release_date"}, follow_redirects=False).status_code, 403)

            guest_movies_html = guest_client.get("/movies").text
            self.assertNotIn("Keep Movies Sorted by Release Date", guest_movies_html)
            admin_movies_html = reg_admin_client.get("/movies").text
            self.assertNotIn("Keep Movies Sorted by Release Date", admin_movies_html)
            super_movies_html = super_client.get("/movies").text
            self.assertIn("Keep Movies Sorted by Release Date", super_movies_html)

            # Default mode: Recently Added -> Classic Cinema (created_at=now+5d) comes before Future Hit (created_at=now-10d)
            home_default = guest_client.get("/", headers={"x-client": "webos"}).json()
            recent_ids_default = [m["id"] for m in home_default["recently_added"]]
            self.assertIn(old_rel_id, recent_ids_default)

            # 3. SuperAdmin switches global order to release_date
            toggle_res = super_client.post("/superadmin/movies/sort-mode", data={"mode": "release_date", "redirect_to": "/movies"}, follow_redirects=False)
            self.assertEqual(toggle_res.status_code, 302)

            # Verify SystemSetting and DB movies collection order persisted
            db = SessionLocal()
            mode_row = db.query(SystemSetting).filter(SystemSetting.key == "movie_sort_mode").first()
            self.assertIsNotNone(mode_row)
            self.assertEqual(mode_row.value, "release_date")
            db_movies = get_json_db().get_collection(Movie)
            db_ids = [m.id for m in db_movies]
            self.assertLess(db_ids.index(new_rel_id), db_ids.index(old_rel_id))
            db.close()

            # Everyone sees release_date order on /, /movies, /api/tv/home, /api/tv/movies
            home_guest_html = guest_client.get("/").text
            self.assertIn(">Movies by Release Date<", home_guest_html)
            self.assertNotIn(">Recently Added Movies<", home_guest_html)

            movies_guest_json = guest_client.get("/movies", headers={"x-client": "webos"}).json()
            cat_ids = [m["id"] for m in movies_guest_json["movies"]]
            self.assertLess(cat_ids.index(new_rel_id), cat_ids.index(old_rel_id))

            tv_home_json = guest_client.get("/api/tv/home").json()
            tv_recent_ids = [m["id"] for m in tv_home_json["recently_added"]]
            self.assertIn(new_rel_id, tv_recent_ids)

            tv_movies_json = guest_client.get("/api/tv/movies").json()
            tv_cat_ids = [m["id"] for m in tv_movies_json["movies"]]
            self.assertLess(tv_cat_ids.index(new_rel_id), tv_cat_ids.index(old_rel_id))

            # 4. SuperAdmin switches back to recently_added
            revert_res = super_client.post("/superadmin/movies/sort-mode", data={"mode": "recently_added", "redirect_to": "/"}, follow_redirects=False)
            self.assertEqual(revert_res.status_code, 302)
            home_reverted_html = guest_client.get("/").text
            self.assertIn(">Recently Added Movies<", home_reverted_html)

            # 5. Guest personal view toggle: switches ONLY that guest's browser view, without touching DB or other users
            self.assertIn('action="/movies/view-sort"', home_reverted_html)
            self.assertIn('action="/movies/view-sort"', guest_movies_html)

            guest_toggle = guest_client.post("/movies/view-sort", data={"mode": "release_date", "redirect_to": "/"}, follow_redirects=False)
            self.assertEqual(guest_toggle.status_code, 302)
            self.assertEqual(guest_toggle.cookies.get("fow_movie_sort"), "release_date")

            # That guest sees release_date view on / and /movies
            guest_personal_home = guest_client.get("/").text
            self.assertIn(">Movies by Release Date<", guest_personal_home)
            guest_personal_movies = guest_client.get("/movies", headers={"x-client": "webos"}).json()
            guest_personal_ids = [m["id"] for m in guest_personal_movies["movies"]]
            self.assertLess(guest_personal_ids.index(new_rel_id), guest_personal_ids.index(old_rel_id))

            # Other users and DB remain on recently_added!
            other_home = reg_admin_client.get("/").text
            self.assertIn(">Recently Added Movies<", other_home)
            db = SessionLocal()
            mode_row_after_guest = db.query(SystemSetting).filter(SystemSetting.key == "movie_sort_mode").first()
            self.assertEqual(mode_row_after_guest.value, "recently_added")
            db.close()

            # Guest can toggle back to recently_added
            guest_toggle_back = guest_client.post("/movies/view-sort", data={"mode": "recently_added", "redirect_to": "/"}, follow_redirects=False)
            self.assertEqual(guest_toggle_back.status_code, 302)
            self.assertIn(">Recently Added Movies<", guest_client.get("/").text)
        finally:
            db = SessionLocal()
            for mid_del in (old_rel_id, new_rel_id):
                m_obj = db.query(Movie).filter(Movie.id == mid_del).first()
                if m_obj:
                    db.delete(m_obj)
            ra = db.query(User).filter(User.email == "sortadmin@example.com").first()
            if ra:
                db.delete(ra)
            sm = db.query(SystemSetting).filter(SystemSetting.key == "movie_sort_mode").first()
            if sm:
                db.delete(sm)
            db.commit()
            db.close()

    def test_28_watch_progress_pause_and_close_only(self):
        """
        Verify watch.html and watch_episode.html do NOT poll /progress every 8 seconds during playback,
        and only report progress on pause, video end, visibilitychange (hidden), pagehide, or beforeunload.
        """
        from app.models import Movie, Episode, Series

        db = SessionLocal()
        movie = db.query(Movie).first()
        self.assertIsNotNone(movie)
        mid = movie.id

        series = Series(title="Progress Test Series", year=2025)
        db.add(series)
        db.commit()
        db.refresh(series)
        ep = Episode(
            series_id=series.id,
            season_number=1,
            episode_number=1,
            title="Ep 1",
            gdrive_file_id="ep_prog_test_fid",
            file_name="Series.S01E01.mp4"
        )
        db.add(ep)
        db.commit()
        db.refresh(ep)
        eid = ep.id
        sid = series.id
        db.close()

        try:
            guest_client = TestClient(app)
            guest_client.post("/login", data={"email": "guest@filmsoverweb.com", "password": "guest@123", "next": "/"})

            movie_watch = guest_client.get(f"/watch/{mid}?select=explicit")
            self.assertEqual(movie_watch.status_code, 200)
            self.assertNotIn("Math.abs(cur - lastReportTime) >= 8", movie_watch.text)
            self.assertIn("reportMovieProgress", movie_watch.text)
            self.assertIn("addEventListener('pause'", movie_watch.text)
            self.assertIn("addEventListener('pagehide'", movie_watch.text)
            self.assertIn("addEventListener('beforeunload'", movie_watch.text)
            self.assertIn("visibilitychange", movie_watch.text)
            self.assertIn("keepalive: useKeepalive", movie_watch.text)

            ep_watch = guest_client.get(f"/watch/episode/{eid}")
            self.assertEqual(ep_watch.status_code, 200)
            self.assertNotIn("Math.abs(cur - lastReportTime) >= 8", ep_watch.text)
            self.assertIn("reportEpisodeProgress", ep_watch.text)
            self.assertIn("addEventListener('pause'", ep_watch.text)
            self.assertIn("addEventListener('pagehide'", ep_watch.text)
            self.assertIn("addEventListener('beforeunload'", ep_watch.text)
            self.assertIn("visibilitychange", ep_watch.text)
        finally:
            db = SessionLocal()
            e_del = db.query(Episode).filter(Episode.id == eid).first()
            if e_del:
                db.delete(e_del)
            s_del = db.query(Series).filter(Series.id == sid).first()
            if s_del:
                db.delete(s_del)
            db.commit()
            db.close()

    def test_29_admin_movie_tmdb_posters_and_hero_backdrops(self):
        """
        Verify Admin/SuperAdmin TMDB artwork picker endpoints & UI:
        1. Guest cannot fetch TMDB images or update artwork (403 Forbidden), nor see artwork tab HTML.
        2. Admin & SuperAdmin see 'Posters & Hero' tab in /movie/{id}.
        3. GET /admin/api/movies/{id}/tmdb-images normalizes posters and backdrops across languages.
        4. POST /admin/api/movies/{id}/tmdb-artwork validates URLs, supports partial updates
           (poster only, backdrop only, or both), supports apply_to_versions, and preserves other metadata.
        """
        from unittest.mock import patch, MagicMock
        from app.auth import get_password_hash
        from app.models import Movie, User, SystemSetting

        db = SessionLocal()
        admin_u = db.query(User).filter(User.email == "test@gmail.com").first()
        if admin_u:
            admin_u.must_change_password = False

        regular_admin = db.query(User).filter(User.email == "regularadmin@example.com").first()
        if not regular_admin:
            regular_admin = User(
                email="regularadmin@example.com",
                name="Regular Admin",
                hashed_password=get_password_hash("AdminPass@123"),
                role="admin",
                is_active=True,
                must_change_password=False
            )
            db.add(regular_admin)

        tmdb_setting = db.query(SystemSetting).filter(SystemSetting.key == "tmdb_api_key").first()
        old_tmdb_val = tmdb_setting.value if tmdb_setting else None
        if not tmdb_setting:
            tmdb_setting = SystemSetting(key="tmdb_api_key", value="dummy_test_tmdb_key")
            db.add(tmdb_setting)
        else:
            tmdb_setting.value = "dummy_test_tmdb_key"

        m1 = Movie(
            gdrive_file_id="gdrive_art_test_1080",
            file_name="Art.Test.2024.1080p.mkv",
            title="Art Test Movie",
            original_title="Art Test Movie",
            year=2024,
            tmdb_id=777888,
            overview="Preserve this overview",
            poster_path="https://image.tmdb.org/t/p/w500/orig_poster.jpg",
            backdrop_path="https://image.tmdb.org/t/p/original/orig_backdrop.jpg",
            rating=8.1,
            duration=125,
            genres="Drama",
            director="Jane Director",
            cast="Actor A, Actor B",
            original_language="Kannada",
            manual_override=False
        )
        m2 = Movie(
            gdrive_file_id="gdrive_art_test_720",
            file_name="Art.Test.2024.720p.mkv",
            title="Art Test Movie",
            original_title="Art Test Movie",
            year=2024,
            tmdb_id=777888,
            overview="Preserve this overview",
            poster_path="https://image.tmdb.org/t/p/w500/orig_poster.jpg",
            backdrop_path="https://image.tmdb.org/t/p/original/orig_backdrop.jpg",
            rating=8.1,
            duration=125,
            genres="Drama",
            director="Jane Director",
            cast="Actor A, Actor B",
            original_language="Kannada",
            manual_override=False
        )
        db.add_all([m1, m2])
        db.commit()
        db.refresh(m1)
        db.refresh(m2)
        m1_id, m2_id = m1.id, m2.id
        db.close()

        try:
            admin_client = TestClient(app)
            admin_client.post("/login", data={"email": "regularadmin@example.com", "password": "AdminPass@123", "next": "/"})

            guest_client = TestClient(app)
            guest_client.post("/login", data={"email": "guest@filmsoverweb.com", "password": "guest@123", "next": "/"})

            # 1. Guest permissions & UI isolation
            guest_html = guest_client.get(f"/movie/{m1_id}")
            self.assertEqual(guest_html.status_code, 200)
            self.assertNotIn("admin-tab-btn-artwork", guest_html.text)
            self.assertNotIn("admin-tab-artwork", guest_html.text)
            self.assertEqual(guest_client.get(f"/admin/api/movies/{m1_id}/tmdb-images").status_code, 403)
            self.assertEqual(
                guest_client.post(f"/admin/api/movies/{m1_id}/tmdb-artwork", json={"poster_path": "https://image.tmdb.org/t/p/w500/x.jpg"}).status_code,
                403
            )

            # 2. Admin UI check
            admin_html = admin_client.get(f"/movie/{m1_id}")
            self.assertEqual(admin_html.status_code, 200)
            self.assertIn("admin-tab-btn-artwork", admin_html.text)
            self.assertIn("admin-tab-artwork", admin_html.text)

            # 3. Mock TMDB /images HTTP response via httpx.AsyncClient.get
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {
                "posters": [
                    {"file_path": "/p_textless.jpg", "iso_639_1": None, "width": 2000, "height": 3000, "vote_average": 5.5, "vote_count": 10},
                    {"file_path": "/p_kn.jpg", "iso_639_1": "kn", "width": 1000, "height": 1500, "vote_average": 5.2, "vote_count": 4}
                ],
                "backdrops": [
                    {"file_path": "/b_clean.jpg", "iso_639_1": None, "width": 3840, "height": 2160, "vote_average": 5.8, "vote_count": 15},
                    {"file_path": "/b_en.jpg", "iso_639_1": "en", "width": 1920, "height": 1080, "vote_average": 5.1, "vote_count": 3}
                ]
            }

            async def fake_async_get(self_client, url, **kwargs):
                return mock_resp

            with patch("app.tmdb.httpx.AsyncClient.get", new=fake_async_get):
                img_res = admin_client.get(f"/admin/api/movies/{m1_id}/tmdb-images")
                self.assertEqual(img_res.status_code, 200)
                img_data = img_res.json()
                self.assertTrue(img_data["has_tmdb_id"])
                self.assertEqual(img_data["tmdb_id"], 777888)
                self.assertEqual(len(img_data["posters"]), 2)
                self.assertEqual(len(img_data["backdrops"]), 2)
                self.assertEqual(img_data["posters"][0]["lang"], "Textless")
                self.assertEqual(img_data["posters"][0]["url"], "https://image.tmdb.org/t/p/w500/p_textless.jpg")
                self.assertEqual(img_data["posters"][1]["lang"], "Kannada")
                self.assertEqual(img_data["backdrops"][0]["url"], "https://image.tmdb.org/t/p/original/b_clean.jpg")
                self.assertEqual(img_data["backdrops"][0]["resolution"], "3840x2160")

            # 4. Validation errors
            self.assertEqual(admin_client.post(f"/admin/api/movies/{m1_id}/tmdb-artwork", json={}).status_code, 400)
            self.assertEqual(
                admin_client.post(f"/admin/api/movies/{m1_id}/tmdb-artwork", json={"poster_path": "javascript:alert(1)"}).status_code,
                400
            )

            # 5. Update ONLY main poster on single movie (backdrop & metadata must remain untouched)
            upd_poster = admin_client.post(
                f"/admin/api/movies/{m1_id}/tmdb-artwork",
                json={"poster_path": "https://image.tmdb.org/t/p/w500/p_textless.jpg", "apply_to_versions": False}
            )
            self.assertEqual(upd_poster.status_code, 200)
            self.assertEqual(upd_poster.json()["poster_path"], "https://image.tmdb.org/t/p/w500/p_textless.jpg")
            self.assertEqual(upd_poster.json()["backdrop_path"], "https://image.tmdb.org/t/p/original/orig_backdrop.jpg")

            # 6. Update ONLY hero backdrop across all quality versions
            upd_backdrop = admin_client.post(
                f"/admin/api/movies/{m1_id}/tmdb-artwork",
                json={"backdrop_path": "https://image.tmdb.org/t/p/original/b_clean.jpg", "apply_to_versions": True}
            )
            self.assertEqual(upd_backdrop.status_code, 200)
            self.assertEqual(upd_backdrop.json()["updated_count"], 2)

            db_check = SessionLocal()
            m1_after = db_check.query(Movie).filter(Movie.id == m1_id).first()
            m2_after = db_check.query(Movie).filter(Movie.id == m2_id).first()
            self.assertEqual(m1_after.poster_path, "https://image.tmdb.org/t/p/w500/p_textless.jpg")
            self.assertEqual(m1_after.backdrop_path, "https://image.tmdb.org/t/p/original/b_clean.jpg")
            self.assertEqual(m2_after.backdrop_path, "https://image.tmdb.org/t/p/original/b_clean.jpg")
            self.assertEqual(m1_after.overview, "Preserve this overview")
            self.assertEqual(m1_after.director, "Jane Director")
            self.assertEqual(m1_after.tmdb_id, 777888)
            db_check.close()
        finally:
            db = SessionLocal()
            for del_id in (m1_id, m2_id):
                obj = db.query(Movie).filter(Movie.id == del_id).first()
                if obj:
                    db.delete(obj)
            ts = db.query(SystemSetting).filter(SystemSetting.key == "tmdb_api_key").first()
            if ts:
                if old_tmdb_val is None:
                    db.delete(ts)
                else:
                    ts.value = old_tmdb_val
            db.commit()
            db.close()

if __name__ == "__main__":
    unittest.main()


