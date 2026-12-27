from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse


class IntegrationsAIOStreamsTests(TestCase):
    """Tests for the AIOStreams addon URL on the integrations page."""

    def setUp(self):
        """Create and sign in a user with an API token."""
        self.credentials = {"username": "testuser", "password": "testpass123"}
        self.user = get_user_model().objects.create_user(**self.credentials)
        self.client.login(**self.credentials)

    def test_addon_url_follows_the_page_and_can_be_edited(self):
        """The addon URL is filled from the page and the field is editable."""
        response = self.client.get(reverse("integrations"))
        html = response.content.decode()
        path = reverse("api_aiostreams_manifest", kwargs={"token": self.user.token})

        self.assertEqual(response.status_code, 200)
        self.assertIn(f'data-path="{path}"', html)
        input_start = html.index('id="aiostreams-addon-url"')
        input_tag = html[html.rindex("<input", 0, input_start) : input_start]
        self.assertNotIn("readonly", input_tag)
        self.assertIn("aiostreams-addon-url", html)

    @override_settings(URLS=["https://configured.example"])
    def test_addon_url_falls_back_to_the_configured_origin(self):
        """Without JavaScript the field shows the configured app address."""
        response = self.client.get(reverse("integrations"))

        self.assertContains(
            response,
            "https://configured.example/api/v1/aiostreams/",
        )
