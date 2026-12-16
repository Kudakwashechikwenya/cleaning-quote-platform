import os
import re
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from PIL import Image
from app import database_query, get_connection, provider_checks, serves_location

from app import account_token, app, business_profile, business_review_summary, get_business, get_business_by_email, get_default_business_id, get_feedback, get_quote_request, get_quote_requests, init_db, limiter


class QuotePlatformTests(unittest.TestCase):
    def test_service_areas_match_whole_cities_and_explicit_zip_codes(self):
        profile = {"service_areas": "Dallas, Fort Worth TX, and ZIP 75201", "service_zips": ["75034"]}
        for location in ("Dallas, TX", "Fort Worth", "75201", "75034-1234"):
            self.assertTrue(serves_location(profile, location), location)
        for location in ("Fort", "Worth", "7520", "75035", "Frisco"):
            self.assertFalse(serves_location(profile, location), location)

    def setUp(self):
        app.config["TESTING"] = True
        app.config["WTF_CSRF_ENABLED"] = False
        app.config["DEFAULT_BUSINESS_ID"] = None
        self.database_directory = TemporaryDirectory()
        app.config["DATABASE_PATH"] = str(Path(self.database_directory.name) / "test.db")
        limiter.reset()
        init_db()
        self.client = app.test_client()
        with self.client.session_transaction() as active_session:
            active_session["business_id"] = get_default_business_id()

    def tearDown(self):
        self.database_directory.cleanup()

    def test_health_endpoint(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["status"], "ok")

    def test_conversion_diagnostic_requires_platform_owner_and_csrf(self):
        path = "/developer/conversion-test"
        with patch.dict(os.environ, {"DEVELOPER_EMAIL": "someone-else@example.invalid"}):
            self.assertEqual(self.client.get(path).status_code, 404)
            self.assertEqual(self.client.post(path, data={"country": "US"}).status_code, 404)
        with patch.dict(os.environ, {"DEVELOPER_EMAIL": "demo@clean.co"}):
            self.assertEqual(app.test_client().get(path).status_code, 404)
            self.assertEqual(self.client.get(path).headers["Cache-Control"], "no-store")
            app.config["WTF_CSRF_ENABLED"] = True
            try:
                self.assertEqual(self.client.post(path, data={"country": "US"}).status_code, 400)
            finally:
                app.config["WTF_CSRF_ENABLED"] = False

    def test_conversion_diagnostic_exercises_both_countries_without_production_side_effects(self):
        path = "/developer/conversion-test"
        with self.client.session_transaction() as state:
            state["quote_conversion_id"] = 999
        with patch.dict(os.environ, {
            "DEVELOPER_EMAIL": "demo@clean.co",
            "GOOGLE_ADS_QUOTE_CONVERSION_LABEL": "test-label",
            "RESEND_API_KEY": "test-key",
            "MAIL_FROM": "owner@example.invalid",
        }), patch("app.urlopen") as outbound:
            for country, currency in (("US", "USD"), ("CA", "CAD")):
                for flow, rows in (("single", 1), ("multiple", 2)):
                    for scenario in ("success", "invalid", "duplicate"):
                        with self.subTest(country=country, flow=flow, scenario=scenario):
                            response = self.client.post(path, data={
                                "country": country, "flow": flow, "scenario": scenario,
                            })
                            self.assertEqual(response.status_code, 303)
                            response = self.client.get(response.location)
                            self.assertEqual(response.status_code, 200)
                            self.assertIn(b"Scenario passed", response.data)
                            self.assertNotIn(b"gtag('event', 'conversion'", response.data)
                            if scenario == "invalid":
                                self.assertIn(b"HTTP 400", response.data)
                                self.assertNotIn(b"quote_conversion_diagnostic", response.data)
                            else:
                                self.assertEqual(response.data.count(b"event: 'quote_conversion_diagnostic'"), 1)
                                self.assertIn(b"AW-18590848715/test-label", response.data)
                                self.assertIn(f"{rows} ({currency})".encode(), response.data)
                            if scenario == "duplicate":
                                self.assertIn(b"Repeat produced a conversion</dt><dd>No", response.data)
                            self.assertNotIn(b"quote_conversion_diagnostic", self.client.get(path).data)
            outbound.assert_not_called()
        self.assertEqual(get_quote_requests(), [])
        self.assertIsNone(get_business_by_email("cleaner-1@example.invalid"))
        with get_connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM activity_totals").fetchone()[0], 0)
        with self.client.session_transaction() as state:
            self.assertEqual(state["quote_conversion_id"], 999)

    def test_conversion_diagnostic_accepts_browser_form_over_proxied_https(self):
        origin = "https://getcleaningquote.co"
        path = "/developer/conversion-test"
        client = app.test_client()
        request_options = {
            "base_url": origin,
            "environ_overrides": {"wsgi.url_scheme": "http"},
        }
        proxy_headers = {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "getcleaningquote.co"}
        with patch.dict(app.config, {"SESSION_COOKIE_SECURE": True, "WTF_CSRF_ENABLED": True,
                                     "WTF_CSRF_SSL_STRICT": True}), patch.dict(
            os.environ, {"DEVELOPER_EMAIL": "demo@clean.co", "GOOGLE_ADS_QUOTE_CONVERSION_LABEL": "test-label"}
        ):
            with client.session_transaction(base_url=origin) as state:
                state["business_id"] = get_default_business_id()
            for query in ("", "?_dbg=1"):
                with self.subTest(query=query):
                    page = client.get(path + query, headers=proxy_headers, **request_options)
                    self.assertEqual(page.status_code, 200)
                    self.assertIn("Strict-Transport-Security", page.headers)
                    self.assertEqual(page.headers["Cache-Control"], "no-store")
                    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
                    data = {"csrf_token": token, "country": "CA", "flow": "single", "scenario": "success"}
                    for referer in (None, "https://tagassistant.google.com/"):
                        headers = dict(proxy_headers)
                        if referer:
                            headers["Referer"] = referer
                        rejected = client.post(path + query, data=data, headers=headers, **request_options)
                        self.assertEqual(rejected.status_code, 400)
                    browser_headers = dict(proxy_headers)
                    if page.headers["Referrer-Policy"] != "no-referrer":
                        browser_headers["Referer"] = origin + path + query
                    invalid_token = client.post(path + query, data={**data, "csrf_token": "invalid"},
                                                headers=browser_headers, **request_options)
                    self.assertEqual(invalid_token.status_code, 400)
                    submitted = client.post(path + query, data=data, headers=browser_headers, **request_options)
                    self.assertEqual(submitted.status_code, 303, submitted.text)
                    self.assertEqual(page.headers["Referrer-Policy"], "same-origin")
                    result = client.get(submitted.location, headers=proxy_headers, **request_options)
                    self.assertIn(b"Scenario passed", result.data)
                    self.assertIn(b"quote_conversion_diagnostic", result.data)

    def test_site_activity_counts_visits_and_chat_without_exposing_messages(self):
        visitor = app.test_client()
        for _ in range(2):
            page = visitor.get("/", headers={"User-Agent": "Mozilla/5.0 Chrome/120.0"})
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"googletagmanager", page.data)
            self.assertIn("https://www.googletagmanager.com", page.headers["Content-Security-Policy"])
        with patch("app.ollama_support_reply", side_effect=["A reply", None]):
            for _ in range(2):
                self.assertEqual(visitor.post("/support/chat", data={"message": "Private test text"}).status_code, 200)
        with patch.dict(os.environ, {"DEVELOPER_EMAIL": "demo@clean.co", "RENDER": "true",
                                    "DEVELOPER_TOTP_SECRET": ""}):
            self.assertEqual(visitor.get("/developer/activity").status_code, 404)
            report = self.client.get("/developer/activity")
            self.assertEqual(report.status_code, 200)
            self.assertEqual(report.headers["Cache-Control"], "no-store")
            self.assertNotIn(b"googletagmanager", report.data)
            self.assertNotIn(b"Private test text", report.data)
            self.assertIn(b"Landing pages", report.data)
        with get_connection() as connection:
            totals = {row["event"]: row["total"] for row in connection.execute(
                "SELECT event, total FROM activity_totals"
            ).fetchall()}
        self.assertEqual(totals, {"Browser page views: Home": 2, "Estimated browser visits": 1,
                                  "Landing pages | Home": 1, "Traffic sources | Direct or unknown": 1,
                                  "Devices | Desktop or other": 1,
                                  "Chat messages sent": 2, "Ollama replies": 1, "Ollama unavailable": 1})

    def test_activity_distinguishes_owner_traffic_and_filters_known_automated_clients(self):
        with patch.dict(os.environ, {"DEVELOPER_EMAIL": "demo@clean.co"}):
            self.client.get("/", headers={"User-Agent": "Mozilla/5.0 Chrome/120.0"})
            visitor = app.test_client()
            visitor.get("/", headers={"User-Agent": "Go-http-client/2.0"})
            visitor.get("/for-cleaners", headers={
                "User-Agent": "Mozilla/5.0 iPhone Mobile", "Referer": "https://www.google.com/search?q=private",
            })
            visitor.get("/", headers={"User-Agent": "Mozilla/5.0 iPhone Mobile"})
            report = self.client.get("/developer/activity?days=7")
        self.assertIn(b"Owner: Landing pages", report.data)
        self.assertIn(b"For Cleaners \xe2\x86\x92 Home", report.data)
        self.assertIn(b">Google<", report.data)
        self.assertNotIn(b"q=private", report.data)
        with get_connection() as connection:
            total = connection.execute(
                "SELECT total FROM activity_totals WHERE event = 'Browser page views: Home'"
            ).fetchone()["total"]
        self.assertEqual(total, 1)

    @patch.dict(os.environ, {"SUPPORT_HUMAN_HANDOFF": "true"})
    def test_support_chat_handoff_and_private_inbox(self):
        with patch("app.ollama_support_reply", return_value="Select a city to find cleaners.") as ai:
            first = self.client.post("/support/chat", data={"message": "How do I find a cleaner?"})
            self.assertEqual(first.json["messages"][-1]["role"], "ai")
            self.assertEqual(self.client.post("/support/chat", data={"action": "handoff"}).json["mode"], "human")
            self.client.post("/support/chat", data={"message": "I need help with my profile."})
            ai.assert_called_once()
        with self.client.session_transaction() as state:
            token = state["support_chat"]
        stranger = app.test_client()
        self.assertEqual(stranger.get(f"/support/chat?chat={token}").json["messages"], [])
        self.assertEqual(stranger.get("/developer/support").status_code, 404)
        with patch.dict(os.environ, {"DEVELOPER_EMAIL": "demo@clean.co"}):
            reply = self.client.post("/developer/support", data={"chat": token, "message": "I can help."})
            self.assertEqual(reply.status_code, 302)
        self.assertEqual(self.client.get("/support/chat").json["messages"][-1],
                         {"role": "support", "text": "I can help."})

    def test_daily_digest_observes_central_time_and_skips_duplicate_sends(self):
        runner = app.test_cli_runner()
        with patch.dict(os.environ, {"DEVELOPER_EMAIL": "demo@clean.co"}), patch("app.datetime") as clock, patch(
            "app.send_email", return_value=True
        ) as send:
            for utc_evening in (datetime(2026, 7, 10, 23, tzinfo=timezone.utc),
                                datetime(2026, 12, 11, 0, tzinfo=timezone.utc)):
                clock.now.side_effect = lambda zone: utc_evening.astimezone(zone)
                for _ in range(2):
                    result = runner.invoke(args=["send-activity-digest"])
                    self.assertEqual(result.exit_code, 0, result.output)
                clock.now.side_effect = lambda zone: (utc_evening - timedelta(hours=1)).astimezone(zone)
                self.assertEqual(runner.invoke(args=["send-activity-digest"]).exit_code, 0)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[0], "demo@clean.co")
            self.assertIn("2026-12-09 (UTC)", send.call_args.args[2])

    def test_support_chat_saves_message_when_ollama_is_unavailable(self):
        with patch.dict(os.environ, {"SUPPORT_HUMAN_HANDOFF": "false"}), patch(
            "app.ollama_support_reply", side_effect=[None, "I can help."]
        ):
            result = self.client.post("/support/chat", data={"message": "Can you help?"})
            self.assertEqual(result.json, {"mode": "ai", "handoff_enabled": False,
                                          "messages": [{"role": "visitor", "text": "Can you help?"}]})
            self.assertEqual(self.client.post("/support/chat", data={"action": "handoff"}).status_code, 409)
            retry = self.client.post("/support/chat", data={"message": "Trying again"})
            self.assertEqual(retry.json["messages"][-1]["role"], "ai")

    def test_chat_cleanup_keeps_recent_conversations(self):
        now = datetime.now(timezone.utc)
        with get_connection() as connection:
            for token, age in (("expired", 31), ("recent", 29)):
                connection.execute(*database_query(
                    "INSERT INTO support_chats (token, mode, transcript, updated_at) VALUES (?, ?, ?, ?)",
                    (token, "ai", "[]", (now - timedelta(days=age)).isoformat()),
                ))
        run = app.test_cli_runner().invoke(args=["purge-support-chats"])
        self.assertEqual(run.exit_code, 0, run.output)
        with get_connection() as connection:
            rows = connection.execute("SELECT token FROM support_chats").fetchall()
        self.assertEqual([row["token"] for row in rows], ["recent"])

    def test_cleaner_can_publish_and_remove_a_profile_photo(self):
        business = get_business(get_default_business_id())
        upload = BytesIO()
        Image.new("RGB", (16, 16), "green").save(upload, "PNG")
        upload.seek(0)
        response = self.client.post("/settings/photos/profile", data={"photo": (upload, "profile.png")})
        self.assertIn("photo_saved=1", response.location)
        path = f"/profile-photos/{business.id}/profile"
        photo = self.client.get(path)
        self.assertEqual(photo.mimetype, "image/jpeg")
        self.assertIn(path.encode(), self.client.get(f"/q/{business.slug}").data)
        invalid = self.client.post("/settings/photos/profile", data={"photo": (BytesIO(b"<svg/>"), "fake.jpg")})
        self.assertIn("photo_error=", invalid.location)
        self.assertEqual(self.client.get(path).data, photo.data)
        self.client.post("/settings/photos/profile", data={"action": "remove"})
        self.assertEqual(self.client.get(path).status_code, 404)

    def test_favicon_is_available(self):
        response = self.client.get("/static/favicon.svg")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/svg+xml")

    def test_language_switcher_supports_english_and_spanish_safely(self):
        response = self.client.get("/language/es?next=/register")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.location, "/register")
        spanish = self.client.get("/register")
        self.assertIn(b"Crea tu cuenta de proveedor", spanish.data)
        self.assertIn(b"Idioma del espacio de trabajo", spanish.data)
        unsafe = self.client.get("/language/en?next=https://malicious.example")
        self.assertEqual(unsafe.location, "/")

    def test_provider_can_save_spanish_workspace_preference(self):
        with self.client.session_transaction() as active_session:
            active_session.clear()
        self.client.post("/register", data={"provider_type": "independent", "preferred_language": "es", "name": "Limpieza Rosa", "email": "rosa@example.com", "password": "secure1234"})
        dashboard = self.client.get("/dashboard")
        self.assertIn(b"Solicitudes de cotizaci", dashboard.data)
        business = get_business_by_email("rosa@example.com")
        self.assertEqual(business_profile(business)["interface_language"], "es")

    def test_dashboard_requires_login(self):
        with self.client.session_transaction() as active_session:
            active_session.clear()
        response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.location)

    def test_settings_requires_login(self):
        with self.client.session_transaction() as active_session:
            active_session.clear()
        response = self.client.get("/settings")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.location)

    def test_business_can_register_and_login(self):
        with self.client.session_transaction() as active_session:
            active_session.clear()
        response = self.client.post("/register", data={"name": "Bright Homes", "email": "owner@bright.test", "password": "secure1234"})
        self.assertEqual(response.status_code, 302)
        self.client.post("/logout")
        response = self.client.post("/login", data={"email": "owner@bright.test", "password": "secure1234"})
        self.assertEqual(response.status_code, 302)

    def test_independent_cleaner_can_choose_account_type(self):
        with self.client.session_transaction() as active_session:
            active_session.clear()
        response = self.client.post("/register", data={
            "provider_type": "independent",
            "name": "Jamie Clean",
            "email": "jamie@example.com",
            "password": "secure1234",
        })
        self.assertEqual(response.status_code, 302)
        business = get_business_by_email("jamie@example.com")
        self.assertEqual(business_profile(business)["provider_type"], "independent")
        public_page = self.client.get(f"/q/{business.slug}")
        self.assertIn(b"Independent cleaner", public_page.data)

    def test_new_business_can_verify_owner_email(self):
        with self.client.session_transaction() as active_session:
            active_session.clear()
        with patch("app.send_email", return_value=True):
            self.client.post("/register", data={"name": "Verified Clean", "email": "verify@example.com", "password": "secure1234"})
        business = get_business_by_email("verify@example.com")
        self.assertFalse(business.email_verified)
        token = account_token(business.email, "verify-email")
        response = self.client.get(f"/verify-email/{token}")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(get_business(business.id).email_verified)

    def test_owner_can_reset_password_with_expiring_token(self):
        business = get_business(get_default_business_id())
        token = account_token(business.email, "reset-password")
        response = self.client.post(f"/reset-password/{token}", data={"password": "replacement-password"})
        self.assertEqual(response.status_code, 302)
        response = self.client.post("/login", data={"email": business.email, "password": "replacement-password"})
        self.assertEqual(response.status_code, 302)

    def test_account_deletion_requires_confirmation_and_removes_tenant_data(self):
        business_id = get_default_business_id()
        self.client.post("/quote-requests", data={"business_id": business_id, "customer_name": "Alex", "email": "alex@example.com", "phone": "555-0100", "property_type": "home", "bedrooms": "2", "bathrooms": "1", "frequency": "one-off", "consent": "yes"})
        rejected = self.client.post("/settings/delete", data={"confirmation": "delete", "current_password": "demo-password"})
        self.assertEqual(rejected.status_code, 400)
        response = self.client.post("/settings/delete", data={"confirmation": "DELETE", "current_password": "demo-password"})
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(get_business(business_id))
        self.assertEqual(get_quote_requests(), [])

    def test_business_has_public_quote_page(self):
        business_id = get_default_business_id()
        business = get_business(business_id)
        response = self.client.get(f"/q/{business.slug}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Request a quote", response.data)

    def test_root_is_platform_homepage_not_a_tenant_quote_page(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Find and compare local cleaners", response.data)
        self.assertIn(b"/for-cleaners", response.data)
        self.assertNotIn(b"Coming soon: AI-assisted cleaning requests", response.data)
        self.assertNotIn(b'href="/register"', response.data)
        provider_page = self.client.get("/for-cleaners")
        self.assertEqual(provider_page.status_code, 200)
        self.assertIn(b'href="/register"', provider_page.data)
        self.assertIn(b'href="/login"', provider_page.data)
        self.assertNotIn(b'action="/cleaners"', provider_page.data)
        self.assertIn(b"Own a cleaning business?", provider_page.data)
        self.assertNotIn(b'name="business_id"', response.data)
        self.assertIn(b'<link rel="canonical" href="https://getcleaningquote.co/">', response.data)
        self.assertIn(b'"@type": "WebSite"', response.data)
        self.assertIn(b'action="/cleaners"', response.data)
        self.assertIn(b"How comparison works", response.data)
        self.assertIn(b"Select up to three Cleaning Market profiles", response.data)
        self.assertIn(b"Finding cleaners\xe2\x80\xa6", response.data)
        self.assertIn(b">Find a cleaner</a>", provider_page.data)
        self.assertIn(b">For cleaning businesses</a>", response.data)
        self.assertIn(b">Feedback</button>", response.data)
        self.assertIn(b">Sign in</a>", provider_page.data)

    def test_visitor_can_submit_private_feedback(self):
        with self.client.session_transaction() as active_session:
            active_session.clear()
        response = self.client.post("/feedback", data={
            "name": "Jordan",
            "email": "jordan@example.com",
            "rating": "5",
            "message": "The quote workflow was simple to understand.",
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn("feedback=sent", response.location)
        feedback = get_feedback()
        self.assertEqual(len(feedback), 1)
        self.assertEqual(feedback[0].rating, 5)

    def test_feedback_rejects_invalid_submission(self):
        response = self.client.post("/feedback", data={"rating": "7", "message": "Too short"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(get_feedback(), [])

    def test_feedback_view_is_developer_only(self):
        self.client.post("/feedback", data={"rating": "4", "message": "A private feedback message."})
        with patch.dict(os.environ, {"DEVELOPER_EMAIL": "another@example.com"}):
            self.assertEqual(self.client.get("/developer/feedback").status_code, 404)
        with patch.dict(os.environ, {"DEVELOPER_EMAIL": "demo@clean.co"}):
            response = self.client.get("/developer/feedback")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"A private feedback message.", response.data)

    def test_search_engine_discovery_endpoints(self):
        robots = self.client.get("/robots.txt")
        self.assertEqual(robots.status_code, 200)
        self.assertIn(b"Allow: /", robots.data)
        self.assertIn(b"Disallow: /dashboard", robots.data)
        self.assertIn(b"Sitemap: https://getcleaningquote.co/sitemap.xml", robots.data)

        sitemap = self.client.get("/sitemap.xml")
        self.assertEqual(sitemap.status_code, 200)
        self.assertIn(b"https://getcleaningquote.co</loc>", sitemap.data)
        self.assertIn(b"https://getcleaningquote.co/privacy</loc>", sitemap.data)
        self.assertIn(b"https://getcleaningquote.co/cleaners</loc>", sitemap.data)

    def test_cleaner_directory_has_consumer_search(self):
        response = self.client.get("/cleaners")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Find cleaners near you", response.data)
        self.assertIn(b'name="location"', response.data)
        self.assertIn(b'name="provider_type"', response.data)
        self.assertIn(b'name="max_price"', response.data)
        self.assertIn(b"Searching for local cleaners", response.data)
        self.assertIn(b'href="/#feedback">Feedback</a>', response.data)

    def test_cleaner_directory_displays_live_google_results(self):
        places = [{
            "place_id": "place-1",
            "name": "Bright Home Cleaning",
            "address": "Dallas, TX",
            "rating": 4.8,
            "review_count": 42,
            "maps_url": "https://maps.google.com/example",
            "website": "https://bright.example",
            "phone": "(555) 010-1000",
            "source": "google",
            "provider_label": "Google business listing",
            "price_label": "Pricing not provided",
        }]
        with patch("app.search_cleaners", return_value=(places, None)) as mocked_search:
            response = self.client.get("/cleaners?location=Dallas%2C+TX&service=home")
        self.assertEqual(response.status_code, 200)
        mocked_search.assert_called_once_with("Dallas, TX, United States", "home")
        self.assertIn(b"Bright Home Cleaning", response.data)
        self.assertIn(b"4.8", response.data)
        self.assertIn(b"42 Google reviews", response.data)
        self.assertIn(b"Compare cleaners", response.data)

    def test_directory_filters_registered_independent_cleaners_by_price(self):
        self.client.post("/settings", data={
            "name": "Jamie Clean",
            "email": "demo@clean.co",
            "current_password": "demo-password",
            "profile_fields_present": "yes",
            "provider_type": "independent",
            "description": "Independent home cleaner.",
            "services": ["home"],
            "service_areas": "Dallas and Plano",
            "availability": "accepting",
            "years_experience": "5",
            "hourly_rate": "42",
            "public_phone": "(555) 010-2020",
            "website_url": "",
            "photo_urls": "",
        })
        with patch("app.search_cleaners") as mocked_search:
            response = self.client.get(
                "/cleaners?location=Dallas&service=home&provider_type=independent&max_price=50"
            )
        mocked_search.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Jamie Clean", response.data)
        self.assertIn(b"Independent cleaner", response.data)
        self.assertIn(b"From $42/hour", response.data)
        self.assertIn(b"View profile", response.data)
        self.assertIn(b"Request quotes", response.data)

        response = self.client.get(
            "/cleaners?location=Dallas&service=home&provider_type=independent&max_price=40"
        )
        self.assertNotIn(b"Jamie Clean", response.data)

    def test_customer_can_send_one_request_to_multiple_registered_providers(self):
        first_business_id = get_default_business_id()
        with self.client.session_transaction() as active_session:
            active_session.clear()
        self.client.post("/register", data={
            "provider_type": "company",
            "name": "Second Cleaning Co",
            "email": "second@example.com",
            "password": "secure1234",
        })
        second_business = get_business_by_email("second@example.com")

        selection = self.client.get(
            f"/request-quotes?business={first_business_id}&business={second_business.id}"
        )
        self.assertEqual(selection.status_code, 200)
        self.assertIn(b"Clean Co.", selection.data)
        self.assertIn(b"Second Cleaning Co", selection.data)
        self.assertIn(b"Send to 2 providers", selection.data)

        with patch("app.send_email", return_value=True) as mocked_email, patch.dict(
            os.environ, {"GOOGLE_ADS_QUOTE_CONVERSION_LABEL": "test-label"}
        ):
            response = self.client.post("/quote-requests/multiple", data={
                "business_id": [str(first_business_id), str(second_business.id)],
                "customer_name": "Taylor Homeowner",
                "email": "taylor@example.com",
                "phone": "(555) 010-1111",
                "property_type": "home",
                "bedrooms": "3",
                "bathrooms": "2",
                "frequency": "biweekly",
                "notes": "Please focus on the kitchen.",
                "consent": "yes",
            })
            self.assertEqual(response.status_code, 303)
            confirmation = self.client.get(response.location)
            self.assertIn(b'/quote-conversion', confirmation.data)
            conversion = self.client.get("/quote-conversion")
            self.assertIn(b'AW-18590848715/test-label', conversion.data)
            self.assertNotIn(b'taylor@example.com', conversion.data)
            self.assertEqual(self.client.get("/quote-conversion").status_code, 204)
            self.assertNotIn(b'/quote-conversion', self.client.get(response.location).data)
        response = confirmation
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Your cleaning details were sent separately to 2 providers", response.data)
        requests = get_quote_requests()
        self.assertEqual(len(requests), 2)
        self.assertEqual({item.business_id for item in requests}, {first_business_id, second_business.id})
        self.assertEqual(mocked_email.call_count, 3)
        comparison_path = f"/compare-quotes/{requests[0].comparison_token}"
        self.assertTrue(requests[0].comparison_token)
        self.assertEqual(requests[0].comparison_token, requests[1].comparison_token)
        self.assertIn(comparison_path.encode(), response.data)
        self.assertIn(comparison_path, mocked_email.call_args.args[2])
        self.assertIn(b"Waiting for a quote", self.client.get(comparison_path).data)
        self.assertEqual(self.client.get("/compare-quotes/unknown").status_code, 404)

        for item, price in zip(requests, ("130", "160")):
            with self.client.session_transaction() as active_session:
                active_session["business_id"] = item.business_id
            dashboard = self.client.get("/dashboard")
            self.assertNotIn(comparison_path.encode(), dashboard.data)
            with patch("app.send_email", return_value=True):
                self.client.post(f"/quote-requests/{item.id}/proposal/send", data={
                    "proposal": "Kitchen and bathrooms included.",
                    "offer_price": price,
                    "offer_date": "2027-01-01",
                    "offer_extras": "Oven cleaning costs extra.",
                })
        with self.client.session_transaction() as active_session:
            active_session.clear()
        comparison = self.client.get(comparison_path)
        self.assertEqual(comparison.headers["Cache-Control"], "no-store")
        self.assertIn(b"$130.00", comparison.data)
        self.assertIn(b"$160.00", comparison.data)
        self.assertIn(b"Oven cleaning costs extra.", comparison.data)
        first, second = [get_quote_request(item.id) for item in requests]
        accepted = self.client.post(f"/request-received/{first.confirmation_token}/accept", data={
            "offer_version": first.proposal_sent_at,
        })
        self.assertTrue(accepted.location.endswith(comparison_path))
        self.assertEqual(get_quote_request(first.id).status, "accepted")
        self.assertEqual(get_quote_request(second.id).status, "closed")
        self.assertEqual(self.client.post(f"/request-received/{second.confirmation_token}/accept").status_code, 404)

    def test_cleaner_directory_handles_missing_api_configuration(self):
        with patch.dict(os.environ, {}, clear=True):
            response = self.client.get("/cleaners?location=75201&service=office")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Directory search is not configured yet", response.data)

    def test_private_pages_are_not_indexable(self):
        login = self.client.get("/login")
        self.assertEqual(login.headers["X-Robots-Tag"], "noindex, nofollow")
        self.assertNotIn("X-Robots-Tag", self.client.get("/").headers)

    def test_legal_pages_are_public(self):
        self.assertIn(b"We do not provide cleaning services", self.client.get("/privacy").data)
        self.assertIn(b"We are not a cleaning company", self.client.get("/terms").data)

    def test_quote_request_requires_privacy_consent(self):
        response = self.client.post("/quote-requests", data={"business_id": get_default_business_id(), "customer_name": "Alex", "email": "alex@example.com", "phone": "555-0100", "property_type": "home", "bedrooms": "2", "bathrooms": "1", "frequency": "one-off"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(get_quote_requests(), [])

    def test_registration_creates_unique_tenant_quote_page(self):
        with self.client.session_transaction() as active_session:
            active_session.clear()
        response = self.client.post("/register", data={"name": "Sparkle Cleaning", "email": "sparkle@example.com", "password": "secure1234"})
        self.assertEqual(response.status_code, 302)
        business = get_business_by_email("sparkle@example.com")
        self.assertEqual(business.slug, "sparkle-cleaning")
        quote_page = self.client.get(f"/q/{business.slug}")
        self.assertEqual(quote_page.status_code, 200)
        self.assertIn(b"Sparkle Cleaning", quote_page.data)

    def test_customer_request_creates_estimate(self):
        business_id = get_default_business_id()
        response = self.client.post("/quote-requests", data={"business_id": business_id, "customer_name": "Alex", "email": "alex@example.com", "phone": "555-0100", "property_type": "home", "bedrooms": "3", "bathrooms": "2", "frequency": "weekly", "notes": "Kitchen priority", "consent": "yes"})
        self.assertEqual(response.status_code, 302)
        self.assertNotEqual("/request-received/1", response.location)
        quote_request = get_quote_requests()[0]
        self.assertIsNone(quote_request.preferred_date)
        self.assertEqual(quote_request.estimated_price, 119)
        self.assertTrue(quote_request.confirmation_token)
        self.assertEqual(self.client.get(f"/request-received/{quote_request.id}").status_code, 404)
        self.assertEqual(self.client.get(response.location).status_code, 200)

    def test_new_request_notifies_owner_and_customer(self):
        business_id = get_default_business_id()
        with patch("app.send_email", return_value=True) as mocked_send:
            response = self.client.post("/quote-requests", data={"business_id": business_id, "customer_name": "Taylor", "email": "taylor@example.com", "phone": "555-0110", "property_type": "home", "bedrooms": "2", "bathrooms": "1", "frequency": "monthly", "consent": "yes"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(mocked_send.call_count, 2)
        recipients = [call.args[0] for call in mocked_send.call_args_list]
        self.assertIn("demo@clean.co", recipients)
        self.assertIn("taylor@example.com", recipients)

    def test_proposal_generation_updates_request(self):
        business_id = get_default_business_id()
        self.client.post("/quote-requests", data={"business_id": business_id, "customer_name": "Alex", "email": "alex@example.com", "phone": "555-0100", "property_type": "home", "bedrooms": "2", "bathrooms": "1", "frequency": "one-off", "consent": "yes"})
        quote_request = get_quote_requests()[0]
        response = self.client.post(f"/api/quote-requests/{quote_request.id}/proposal")
        self.assertEqual(response.status_code, 200)
        updated_request = get_quote_request(quote_request.id)
        self.assertEqual(updated_request.status, "quoted")
        self.assertIn("Alex", updated_request.proposal)
        self.assertTrue(updated_request.proposal.endswith("Clean Co."))

    def test_owner_can_edit_and_save_proposal(self):
        business_id = get_default_business_id()
        self.client.post("/quote-requests", data={"business_id": business_id, "customer_name": "Alex", "email": "alex@example.com", "phone": "555-0100", "property_type": "home", "bedrooms": "2", "bathrooms": "1", "frequency": "one-off", "consent": "yes"})
        quote_request = get_quote_requests()[0]
        response = self.client.post(f"/quote-requests/{quote_request.id}/proposal/save", data={"proposal": "A custom proposal draft."})
        self.assertEqual(response.status_code, 302)
        updated_request = get_quote_request(quote_request.id)
        self.assertEqual(updated_request.proposal, "A custom proposal draft.")
        self.assertEqual(updated_request.status, "quoted")

    def test_owner_can_email_proposal_and_mark_it_sent(self):
        business_id = get_default_business_id()
        self.client.post("/quote-requests", data={"business_id": business_id, "customer_name": "Alex", "email": "alex@example.com", "phone": "555-0100", "property_type": "home", "bedrooms": "2", "bathrooms": "1", "frequency": "one-off", "consent": "yes"})
        quote_request = get_quote_requests()[0]
        with patch("app.send_email", return_value=True) as mocked_send:
            response = self.client.post(f"/quote-requests/{quote_request.id}/proposal/send", data={"proposal": "Your final proposal."})
        self.assertEqual(response.status_code, 302)
        mocked_send.assert_called_once()
        self.assertEqual(mocked_send.call_args.args[0], "alex@example.com")
        updated_request = get_quote_request(quote_request.id)
        self.assertEqual(updated_request.status, "sent")
        self.assertEqual(updated_request.proposal, "Your final proposal.")

    def test_failed_email_does_not_mark_proposal_sent(self):
        business_id = get_default_business_id()
        self.client.post("/quote-requests", data={"business_id": business_id, "customer_name": "Alex", "email": "alex@example.com", "phone": "555-0100", "property_type": "home", "bedrooms": "2", "bathrooms": "1", "frequency": "one-off", "consent": "yes"})
        quote_request = get_quote_requests()[0]
        with patch("app.send_email", return_value=False):
            response = self.client.post(f"/quote-requests/{quote_request.id}/proposal/send", data={"proposal": "Your final proposal."})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(get_quote_request(quote_request.id).status, "new")

    def test_customer_can_accept_sent_proposal_using_private_token(self):
        business_id = get_default_business_id()
        self.client.post("/quote-requests", data={"business_id": business_id, "customer_name": "Alex", "email": "alex@example.com", "phone": "555-0100", "property_type": "home", "bedrooms": "2", "bathrooms": "1", "frequency": "one-off", "consent": "yes"})
        quote_request = get_quote_requests()[0]
        with patch("app.send_email", return_value=True):
            self.client.post(f"/quote-requests/{quote_request.id}/proposal/send", data={"proposal": "Your final proposal."})
        response = self.client.post(f"/request-received/{quote_request.confirmation_token}/accept")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(get_quote_request(quote_request.id).status, "accepted")
        self.assertEqual(self.client.post(f"/request-received/{quote_request.confirmation_token}/decline").status_code, 404)
        self.client.post(f"/quote-requests/{quote_request.id}/proposal/send", data={"proposal": "Changed after acceptance."})
        self.assertEqual(get_quote_request(quote_request.id).status, "accepted")
        dashboard = self.client.get("/dashboard")
        self.assertIn(b"accepted and is now read-only", dashboard.data)
        self.assertNotIn(b"Changed after acceptance", dashboard.data)

    def test_booking_requires_confirmation_before_two_way_reviews(self):
        business_id = get_default_business_id()
        self.client.post("/quote-requests", data={"business_id": business_id, "customer_name": "Alex", "email": "alex@example.com", "phone": "555-0100", "property_type": "home", "bedrooms": "2", "bathrooms": "1", "frequency": "one-off", "preferred_date": "2026-12-10", "consent": "yes"})
        quote_request = get_quote_requests()[0]
        self.assertEqual(quote_request.preferred_date, "2026-12-10")
        with patch("app.send_email", return_value=True):
            self.client.post(f"/quote-requests/{quote_request.id}/proposal/send", data={"proposal": "A complete proposal."})
        customer = app.test_client()
        request_url = f"/request-received/{quote_request.confirmation_token}"
        customer.post(f"{request_url}/accept")
        self.assertEqual(customer.get(f"{request_url}/review").status_code, 409)
        provider_url = f"/quote-requests/{quote_request.id}/booking"
        starts_at = (datetime.now(timezone.utc) + timedelta(days=1)).replace(second=0, microsecond=0)
        with patch("app.send_email", return_value=True):
            proposal = self.client.post(provider_url, data={
                "action": "propose", "starts_at": starts_at.strftime("%Y-%m-%dT%H:%M"), "time_zone": "UTC",
            })
            self.assertIn("Booking+updated", proposal.location)
            with get_connection() as connection:
                booking = connection.execute(*database_query(
                    "SELECT version FROM cleaning_bookings WHERE quote_id = ?", (quote_request.id,)
                )).fetchone()
            version = booking["version"]
            changed = customer.post(f"{request_url}/booking", data={"action": "confirm", "version": "stale"})
            self.assertIn("booking_changed", changed.location)
            self.assertIn(b"Confirm time", customer.get(request_url).data)
            customer.post(f"{request_url}/booking", data={"action": "confirm", "version": version})
            refused = self.client.post(provider_url, data={"action": "finish", "version": version})
            self.assertIn("error=", refused.location)
            with patch("app.datetime", wraps=datetime) as clock:
                clock.now.return_value = starts_at + timedelta(hours=1)
                self.client.post(provider_url, data={"action": "finish", "version": version})
                customer.post(f"{request_url}/booking", data={"action": "complete", "version": version})
        self.client.post(provider_url, data={"action": "review", "rating": "5", "comment": "The instructions were clear."})
        self.assertIn(b"The instructions were clear.", customer.get(request_url).data)
        response = customer.post(f"{request_url}/review", data={"rating": "5", "comment": "The provider was punctual and thorough."})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(business_review_summary(business_id), {"count": 1, "average": 5.0})
        self.assertEqual(self.client.get(f"/request-received/{quote_request.confirmation_token}/review").status_code, 302)
        profile = self.client.get(f"/q/{get_business(business_id).slug}")
        self.assertIn(b"The provider was punctual and thorough.", profile.data)
        self.assertNotIn(b"The instructions were clear.", profile.data)

    def test_verification_needs_developer_approval_and_expires(self):
        business = get_business(get_default_business_id())
        profile_url = f"/q/{business.slug}"
        self.client.post("/settings/verification/insurance")
        self.assertNotIn(b"Insurance verified", self.client.get(profile_url).data)
        check = provider_checks(business)["insurance"]
        decision_url = f"/developer/verification/{business.id}/insurance"
        decision = {"decision": "approved", "revision": check["revision"], "checked": "yes",
                    "expires_on": (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()}
        self.assertEqual(app.test_client().post(decision_url, data=decision).status_code, 404)
        with patch.dict(os.environ, {"DEVELOPER_EMAIL": business.email, "DEVELOPER_TOTP_SECRET": ""}):
            self.assertEqual(self.client.post(decision_url, data=decision).status_code, 302)
        self.assertIn(b"Insurance verified", self.client.get(profile_url).data)
        with patch("app.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(timezone.utc) + timedelta(days=2)
            self.assertNotIn(b"Insurance verified", self.client.get(profile_url).data)

    def test_quote_draft_only_sends_notes_and_does_not_create_request(self):
        with patch.dict(os.environ, {"OLLAMA_QUOTE_MODEL": "test-model", "OLLAMA_API_KEY": "test-key"}):
            self.assertIn(b"Draft with AI", self.client.get(f"/request-quotes?business={get_default_business_id()}").data)
            with patch("app.ollama_reply", return_value="Please clean the kitchen.") as model:
                result = self.client.post("/quote-requests/draft", data={
                    "notes": "kitchen needs cleaning", "email": "private@example.com",
                })
                self.assertEqual(result.json, {"draft": "Please clean the kitchen."})
                self.assertEqual(model.call_args.args[2], [{"role": "user", "content": "kitchen needs cleaning"}])
        self.assertEqual(get_quote_requests(), [])

    def test_nearest_sort_uses_coordinates_and_keeps_unknown_distances_last(self):
        google_results = [
            {"name": name, "source": "google", "place_id": name, "rating": None,
             "maps_url": "https://maps.google.com/", "coordinates": point}
            for name, point in [("Unknown cleaner", None), ("Far cleaner", (33, -97)), ("Near cleaner", (32, -97))]
        ]
        with patch("app.search_cleaners", return_value=(google_results, None)), patch("app.geocode_search_area", return_value=(32, -97)):
            response = self.client.get("/cleaners?location=Dallas&sort=distance")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertLess(html.index("Near cleaner"), html.index("Far cleaner"))
        self.assertLess(html.index("Far cleaner"), html.index("Unknown cleaner"))

    def test_nearest_sort_geocodes_cleaner_service_base(self):
        business = get_business(get_default_business_id())
        saved = self.client.post("/settings", data={
            "name": business.name, "email": business.email, "current_password": "demo-password",
            "profile_fields_present": "yes", "services": "home", "service_base": "75034",
            "service_areas": "Dallas",
        })
        self.assertEqual(saved.status_code, 302)
        self.assertIn(b'name="service_base"', self.client.get("/settings").data)
        self.assertNotIn(b'name="service_latitude"', self.client.get("/settings").data)
        with patch("app.geocode_search_area", side_effect=lambda location, country: {
            "Dallas": (32.78, -96.80), "75034": (33.15, -96.86),
        }[location]) as geocode:
            response = self.client.get("/cleaners?location=Dallas&provider_type=company&sort=distance")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([call.args[0] for call in geocode.call_args_list], ["Dallas", "75034"])
        self.assertIn(b"mi away", response.data)

    def test_visitor_can_privately_report_a_profile(self):
        business = get_business(get_default_business_id())
        response = self.client.post(f"/q/{business.slug}/report", data={"reason": "incorrect", "details": "The displayed service area appears to be incorrect.", "reporter_email": "visitor@example.com"})
        self.assertEqual(response.status_code, 302)
        with patch.dict(os.environ, {"DEVELOPER_EMAIL": business.email}):
            admin = self.client.get("/developer/feedback")
        self.assertIn(b"Profile safety reports", admin.data)
        self.assertIn(b"displayed service area", admin.data)

    def test_owner_can_update_business_identity_and_password(self):
        business_id = get_default_business_id()
        response = self.client.post("/settings", data={
            "name": "Fresh Start Cleaning",
            "email": "owner@freshstart.test",
            "current_password": "demo-password",
            "new_password": "new-secure-password",
        })
        self.assertEqual(response.status_code, 302)
        updated_business = get_business(business_id)
        self.assertEqual(updated_business.name, "Fresh Start Cleaning")
        self.assertEqual(updated_business.email, "owner@freshstart.test")

        self.client.post("/logout")
        old_login = self.client.post("/login", data={"email": "demo@clean.co", "password": "demo-password"})
        self.assertEqual(old_login.status_code, 401)
        new_login = self.client.post("/login", data={"email": "owner@freshstart.test", "password": "new-secure-password"})
        self.assertEqual(new_login.status_code, 302)

    def test_owner_can_create_detailed_public_profile(self):
        business_id = get_default_business_id()
        response = self.client.post("/settings", data={
            "name": "Clean Co.",
            "email": "demo@clean.co",
            "current_password": "demo-password",
            "new_password": "",
            "profile_fields_present": "yes",
            "provider_type": "independent",
            "description": "Family-owned cleaning for busy Dallas households.",
            "services": ["home", "deep-cleaning"],
            "service_areas": "Dallas, Plano, and Frisco",
            "availability": "limited",
            "years_experience": "8",
            "hourly_rate": "42",
            "public_phone": "(555) 010-2020",
            "website_url": "https://clean.example",
            "marketplace_taskrabbit": "https://taskrabbit.example/jamie-clean",
            "marketplace_nextdoor": "https://nextdoor.com/pages/jamie-clean",
            "marketplace_thumbtack": "https://thumbtack.example/jamie-clean",
            "photo_urls": "https://images.example/team.jpg\nhttps://images.example/kitchen.jpg",
        })
        self.assertEqual(response.status_code, 302)
        business = get_business(business_id)
        profile = business_profile(business)
        self.assertEqual(profile["years_experience"], 8)
        self.assertEqual(profile["hourly_rate"], 42)
        self.assertEqual(profile["services"], ["home", "deep-cleaning"])
        self.assertEqual(profile["marketplace_links"]["taskrabbit"], "https://taskrabbit.example/jamie-clean")
        public_page = self.client.get(f"/q/{business.slug}")
        self.assertIn(b"Family-owned cleaning", public_page.data)
        self.assertIn(b"Dallas, Plano, and Frisco", public_page.data)
        self.assertIn(b"Deep cleaning", public_page.data)
        self.assertIn(b"$42/hour", public_page.data)
        self.assertIn(b"TaskRabbit", public_page.data)
        self.assertIn(b"Nextdoor", public_page.data)
        self.assertIn(b"Thumbtack", public_page.data)
        self.assertIn(b'rel="nofollow noopener noreferrer"', public_page.data)
        self.assertIn(b"https://images.example/team.jpg", public_page.data)

    def test_profile_rejects_insecure_photo_links(self):
        response = self.client.post("/settings", data={
            "name": "Clean Co.",
            "email": "demo@clean.co",
            "current_password": "demo-password",
            "profile_fields_present": "yes",
            "services": ["home"],
            "availability": "accepting",
            "photo_urls": "http://images.example/not-secure.jpg",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"complete HTTPS photo links", response.data)

    def test_canadian_profile_search_and_quote_use_cad(self):
        business_id = get_default_business_id()
        settings = self.client.post("/settings", data={
            "name": "Toronto Clean Co.",
            "email": "demo@clean.co",
            "current_password": "demo-password",
            "profile_fields_present": "yes",
            "provider_type": "independent",
            "services": ["home"],
            "service_country": "CA",
            "service_areas": "Toronto",
            "service_zips": "m5v2t6, M5V 3A8",
            "availability": "accepting",
            "hourly_rate": "42",
        })
        self.assertEqual(settings.status_code, 302)
        for location in ("m5v2t6", "Toronto,+ON"):
            result = self.client.get(f"/cleaners?country=CA&location={location}&provider_type=independent")
            self.assertIn(b"Toronto Clean Co.", result.data)
            self.assertIn(b"From $42/hour CAD", result.data)
        other_country = self.client.get("/cleaners?country=US&location=Toronto&provider_type=independent")
        self.assertNotIn(b"Toronto Clean Co.", other_country.data)
        self.client.get(f"/q/{get_business(business_id).slug}")
        with patch("app.send_email", return_value=True), patch.dict(
            os.environ, {"GOOGLE_ADS_QUOTE_CONVERSION_LABEL": "test-label"}
        ):
            form = {
                "business_id": business_id, "customer_name": "Alex", "email": "alex@example.com",
                "phone": "555-0100", "property_type": "home", "bedrooms": "2", "bathrooms": "1",
                "frequency": "one-off", "consent": "yes",
                "submission_nonce": "a" * 32,
            }
            invalid = self.client.post("/quote-requests", data={**form, "consent": ""})
            self.assertEqual(invalid.status_code, 400)
            self.assertEqual(self.client.get("/quote-conversion").status_code, 204)
            submitted = self.client.post("/quote-requests", data=form)
            self.assertIn(b"/quote-conversion", self.client.get(submitted.location).data)
            quote = get_quote_requests()[0]
            conversion = self.client.get("/quote-conversion")
            self.assertIn(f'transaction_id: "{quote.id}"'.encode(), conversion.data)
            self.assertNotIn(b"alex@example.com", conversion.data)
            duplicate = self.client.post("/quote-requests", data=form)
            self.assertEqual(duplicate.location, submitted.location)
            self.assertEqual(len(get_quote_requests()), 1)
            self.assertNotIn(b"/quote-conversion", self.client.get(submitted.location).data)
            self.assertEqual(self.client.get("/quote-conversion").status_code, 204)
        self.assertEqual(submitted.status_code, 302)
        self.assertEqual(get_quote_requests()[0].currency, "CAD")
        self.assertIn(b" CAD", self.client.get(submitted.location).data)

    def test_settings_rejects_incorrect_current_password(self):
        business_id = get_default_business_id()
        response = self.client.post("/settings", data={
            "name": "Wrong Update",
            "email": "wrong@example.com",
            "current_password": "incorrect",
            "new_password": "",
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(get_business(business_id).name, "Clean Co.")

    def test_business_pricing_applies_only_to_new_quotes(self):
        business_id = get_default_business_id()
        quote_data = {
            "business_id": business_id,
            "customer_name": "Alex",
            "email": "alex@example.com",
            "phone": "555-0100",
            "property_type": "home",
            "bedrooms": "3",
            "bathrooms": "2",
            "frequency": "weekly",
            "consent": "yes",
        }
        self.client.post("/quote-requests", data=quote_data)
        original_quote = get_quote_requests()[0]
        self.assertEqual(original_quote.estimated_price, 119)

        response = self.client.post("/settings", data={
            "name": "Clean Co.",
            "email": "demo@clean.co",
            "current_password": "demo-password",
            "new_password": "",
            "home": "200",
            "apartment": "150",
            "office": "300",
            "airbnb": "175",
            "extra_bedroom": "25",
            "extra_bathroom": "30",
            "weekly_discount": "20",
            "biweekly_discount": "12",
            "monthly_discount": "5",
        })
        self.assertEqual(response.status_code, 302)

        self.client.post("/quote-requests", data=quote_data)
        quotes = get_quote_requests()
        self.assertEqual(quotes[0].estimated_price, 204)
        self.assertEqual(get_quote_request(original_quote.id).estimated_price, 119)

    def test_settings_rejects_out_of_range_pricing(self):
        response = self.client.post("/settings", data={
            "name": "Clean Co.",
            "email": "demo@clean.co",
            "current_password": "demo-password",
            "new_password": "",
            "home": "10",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn(b"Enter valid prices", response.data)

    def test_quote_request_survives_new_database_connection(self):
        business_id = get_default_business_id()
        self.client.post("/quote-requests", data={"business_id": business_id, "customer_name": "Morgan", "email": "morgan@example.com", "phone": "555-0101", "property_type": "apartment", "bedrooms": "1", "bathrooms": "1", "frequency": "monthly", "consent": "yes"})
        stored_request = get_quote_requests()[0]
        reloaded_request = get_quote_request(stored_request.id)
        self.assertEqual(reloaded_request.customer_name, "Morgan")

    def test_invalid_quote_input_returns_400(self):
        response = self.client.post("/quote-requests", data={"business_id": get_default_business_id(), "customer_name": "Alex", "email": "not-an-email", "phone": "555-0100", "property_type": "invalid", "bedrooms": "lots", "bathrooms": "1", "frequency": "weekly"})
        self.assertEqual(response.status_code, 400)

    def test_post_without_csrf_token_is_rejected(self):
        app.config["WTF_CSRF_ENABLED"] = True
        try:
            response = self.client.post("/logout")
            self.assertEqual(response.status_code, 400)
        finally:
            app.config["WTF_CSRF_ENABLED"] = False

    def test_security_headers_are_present(self):
        response = self.client.get("/")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])


if __name__ == "__main__":
    unittest.main()
