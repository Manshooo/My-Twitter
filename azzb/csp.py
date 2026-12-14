"""Политика Django и временная защита на время проверки Report-Only."""
from django.conf import settings
from django.middleware.csp import get_nonce
from django.urls import reverse
from django.utils.csp import CSP
from django.views.decorators.csp import csp_override, csp_report_only_override

METRIKA = ('https://mc.yandex.ru', 'https://mc.yandex.com', 'https://yastatic.net')
CAPTCHA = ('https://smartcaptcha.yandexcloud.net',)


def policy(websockets):
	return {
		'default-src': [CSP.SELF],
		'script-src': [CSP.NONCE, CSP.STRICT_DYNAMIC, CSP.SELF, *METRIKA, *CAPTCHA],
		# В шаблонах есть style="…", htmx вставляет свой <style>.
		'style-src': [CSP.SELF, CSP.UNSAFE_INLINE],
		'img-src': [CSP.SELF, 'data:', 'blob:', *METRIKA],
		'font-src': [CSP.SELF],
		'connect-src': [CSP.SELF, *websockets, *METRIKA, *CAPTCHA],
		'frame-src': [*CAPTCHA, *METRIKA],
		'worker-src': [CSP.SELF],
		'manifest-src': [CSP.SELF],
		'object-src': [CSP.NONE],
		'base-uri': [CSP.SELF],
		'form-action': [CSP.SELF],
		'frame-ancestors': [CSP.NONE],
	}


def admin_policy(get_response):
	# Media виджетов админки может подключать локальные скрипты без nonce.
	override = csp_override if settings.SECURE_CSP else csp_report_only_override
	config = settings.SECURE_CSP or settings.SECURE_CSP_REPORT_ONLY
	admin_response = override({**config, 'script-src': [CSP.SELF]})(get_response)

	def middleware(request):
		if request.path_info.startswith(reverse('admin:index')):
			return admin_response(request)
		return get_response(request)

	return middleware


def build_policy(request, nonce=None):
	directives = policy([f'wss://{request.get_host()}'])
	scripts = (f"'nonce-{nonce}'", "'strict-dynamic'") if nonce else ()
	directives['script-src'] = [*scripts, CSP.SELF, *METRIKA, *CAPTCHA]
	return '; '.join(f"{name} {' '.join(sources)}" for name, sources in directives.items())


def legacy_enforcement(get_response):
	"""До проверки внешних интеграций сохраняем блокировку, используя общий nonce Django."""
	def middleware(request):
		response = get_response(request)
		if not settings.DEBUG and response.get('Content-Type', '').startswith('text/html'):
			nonce = get_nonce(request)
			if request.path_info.startswith(reverse('admin:index')):
				nonce = None
			response.setdefault('Content-Security-Policy', build_policy(request, nonce or None))
		return response

	return middleware
