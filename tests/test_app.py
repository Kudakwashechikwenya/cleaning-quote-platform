import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app import account_token, app, business_profile, business_review_summary, get_business, get_business_by_email, get_default_business_id, get_feedback, get_quote_request, get_quote_requests, init_db, limiter


class QuotePlatformTests(unittest.TestCase):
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
        self.assertIn(b"Find and compare local cleaning companies", response.data)
        self.assertIn(b"Search locally", response.data)
        self.assertIn(b"Own a cleaning business?", response.data)
        self.assertNotIn(b'name="business_id"', response.data)
        self.assertIn(b'<link rel="canonical" href="https://getcleaningquote.co/">', response.data)
        self.assertIn(b'"@type": "WebSite"', response.data)
        self.assertIn(b'action="/cleaners"', response.data)
        self.assertIn(b"How comparison works", response.data)
        self.assertIn(b"Select \xe2\x80\x9cCompare\xe2\x80\x9d on two or three", response.data)
        self.assertIn(b"Finding cleaners\xe2\x80\xa6", response.data)
        self.assertIn(b">Find cleaners</a>", response.data)
        self.assertIn(b">For cleaning businesses</a>", response.data)
        self.assertIn(b">Feedback</button>", response.data)
        self.assertIn(b">Log in</a>", response.data)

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
        self.assertIn(b"Searching for local cleaning companies", response.data)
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
        mocked_search.assert_called_once_with("Dallas, TX", "home")
        self.assertIn(b"Bright Home Cleaning", response.data)
        self.assertIn(b"4.8", response.data)
        self.assertIn(b"42 Google reviews", response.data)
        self.assertIn(b"Compare companies", response.data)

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

        with patch("app.send_email", return_value=True) as mocked_email:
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
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Your cleaning details were sent separately to 2 providers", response.data)
        requests = get_quote_requests()
        self.assertEqual(len(requests), 2)
        self.assertEqual({item.business_id for item in requests}, {first_business_id, second_business.id})
        self.assertEqual(mocked_email.call_count, 3)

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

    def test_accepted_customer_can_submit_one_verified_review(self):
        business_id = get_default_business_id()
        self.client.post("/quote-requests", data={"business_id": business_id, "customer_name": "Alex", "email": "alex@example.com", "phone": "555-0100", "property_type": "home", "bedrooms": "2", "bathrooms": "1", "frequency": "one-off", "preferred_date": "2026-12-10", "consent": "yes"})
        quote_request = get_quote_requests()[0]
        self.assertEqual(quote_request.preferred_date, "2026-12-10")
        with patch("app.send_email", return_value=True):
            self.client.post(f"/quote-requests/{quote_request.id}/proposal/send", data={"proposal": "A complete proposal."})
        self.client.post(f"/request-received/{quote_request.confirmation_token}/accept")
        response = self.client.post(f"/request-received/{quote_request.confirmation_token}/review", data={"rating": "5", "comment": "The provider was punctual and thorough."})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(business_review_summary(business_id), {"count": 1, "average": 5.0})
        self.assertEqual(self.client.get(f"/request-received/{quote_request.confirmation_token}/review").status_code, 302)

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
