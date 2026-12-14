import re

from django.conf import settings
from django.test import TestCase, override_settings
from django.urls import reverse

from .csp import policy


def directive(policy, name):
	return next(part for part in policy.split('; ') if part.startswith(name + ' '))


class ContentSecurityPolicyTests(TestCase):
	def test_pages_forbid_inline_scripts_and_eval(self):
		response = self.client.get('/')
		policy = response['Content-Security-Policy']
		self.assertNotIn('unsafe-inline', directive(policy, 'script-src'))
		self.assertNotIn('unsafe-eval', policy)
		self.assertIn("frame-ancestors 'none'", policy)
		report = response['Content-Security-Policy-Report-Only']
		for source in settings.CSP_WS_SOURCES:
			self.assertIn(source, directive(report, 'connect-src').split())
		for name in ('script-src', 'style-src', 'img-src', 'worker-src', 'manifest-src', 'frame-ancestors'):
			self.assertEqual(directive(policy, name), directive(report, name))
		# Фильтры [...] в hx-trigger htmx исполняет через eval — их быть не должно;
		# <script> из подгруженного HTML с 'strict-dynamic' запустился бы — htmx их не исполняет.
		self.assertContains(response, '"allowEval": false, "allowScriptTags": false')

	def test_scripts_carry_the_header_nonce(self):
		response = self.client.get('/')
		script_src = directive(response['Content-Security-Policy'], 'script-src')
		self.assertIn("'strict-dynamic'", script_src)
		nonce = re.search(r"'nonce-([^']+)'", script_src).group(1)
		# JSON-LD — данные, а не код: CSP его не касается.
		tags = [tag for tag in re.findall(r'<script\b[^>]*>', response.content.decode()) if 'application/ld+json' not in tag]
		self.assertTrue(tags)
		for tag in tags:
			self.assertIn(f'nonce="{nonce}"', tag)

	def test_nonce_is_new_for_each_response(self):
		first = directive(self.client.get('/')['Content-Security-Policy'], 'script-src')
		second = directive(self.client.get('/')['Content-Security-Policy'], 'script-src')
		self.assertNotEqual(first, second)

	def test_admin_local_scripts(self):
		response = self.client.get(reverse('admin:login'))
		self.assertContains(response, 'admin/js/theme')
		self.assertEqual(directive(response['Content-Security-Policy-Report-Only'], 'script-src'), "script-src 'self'")
		self.assertNotIn('strict-dynamic', response['Content-Security-Policy'])

	@override_settings(SMARTCAPTCHA_CLIENT_KEY='test', SMARTCAPTCHA_SERVER_KEY='test')
	def test_captcha_nonce_and_sources(self):
		response = self.client.get(reverse('account_signup'))
		policy = response['Content-Security-Policy-Report-Only']
		nonce = re.search(r"'nonce-([^']+)'", policy).group(1)
		self.assertContains(response, f'captcha.js" nonce="{nonce}"')
		for name in ('connect-src', 'frame-src'):
			self.assertIn('https://smartcaptcha.yandexcloud.net', directive(policy, name))
			self.assertIn('https://mc.yandex.ru', directive(policy, name))

	@override_settings(DEBUG=True)
	def test_debug_only_reports(self):
		response = self.client.get('/')
		self.assertIn('Content-Security-Policy-Report-Only', response)
		self.assertNotIn('Content-Security-Policy', response)

	@override_settings(
		SECURE_CSP=policy(['wss://stage.example.org:8443']),
		SECURE_CSP_REPORT_ONLY={},
		MIDDLEWARE=[item for item in settings.MIDDLEWARE if item != 'azzb.csp.legacy_enforcement'],
	)
	def test_builtin_middleware_in_isolation(self):
		response = self.client.get('/')
		self.assertNotIn('Content-Security-Policy-Report-Only', response)
		header = response['Content-Security-Policy']
		self.assertIn('wss://stage.example.org:8443', directive(header, 'connect-src'))
		nonce = re.search(r"'nonce-([^']+)'", directive(header, 'script-src')).group(1)
		self.assertContains(response, f'nonce="{nonce}"')
		admin = self.client.get(reverse('admin:login'))
		self.assertEqual(directive(admin['Content-Security-Policy'], 'script-src'), "script-src 'self'")
