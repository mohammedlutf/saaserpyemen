# Copyright (c) 2026, mohammedlutf and contributors
# For license information, please see license.txt
"""URL-based language routing and helpers for the Sahbix website."""

from __future__ import annotations

from urllib.parse import unquote

import frappe
from werkzeug.exceptions import HTTPException
from werkzeug.utils import redirect


SUPPORTED_LANGUAGES = ("en", "ar")
DEFAULT_LANGUAGE = "en"

# Cookie that remembers the visitor's explicit language choice. The language
# toggle in `public/js/saas.js` writes the same cookie, so the server and the
# browser always agree.
LANGUAGE_COOKIE = "preferred_language"

# Country codes (ISO 3166-1 alpha-2) that default to Arabic. This is the Arab
# League plus a few countries with a significant Arabic-speaking population.
ARAB_COUNTRIES = frozenset(
	{
		"SA", "AE", "QA", "KW", "BH", "OM", "YE", "JO", "LB", "SY", "IQ", "PS",
		"EG", "LY", "TN", "DZ", "MA", "SD", "SO", "MR", "DJ", "KM", "TD",
	}
)

# Paths that must never be redirected by language detection.
_LANGUAGE_EXCLUDED_PREFIXES = (
	"/api",
	"/app",
	"/assets",
	"/backups",
	"/files",
	"/private",
	"/website_script",
	"/.well-known",
	"/sitemap",
	"/robots.txt",
	"/suspended",
)

# Asset-like files (with an extension) are never language-redirected.
_SKIP_EXTENSIONS = (
	".css", ".js", ".json", ".map", ".png", ".jpg", ".jpeg", ".gif", ".svg",
	".webp", ".ico", ".woff", ".woff2", ".ttf", ".txt", ".xml", ".pdf", ".zip",
)


def _normalize_lang(lang: str | None) -> str:
	if not lang:
		return DEFAULT_LANGUAGE
	lang = str(lang).strip().lower()
	if lang.startswith("ar"):
		return "ar"
	if lang.startswith("en"):
		return "en"
	return DEFAULT_LANGUAGE


def _extract_lang_from_path(path: str) -> tuple[str, str]:
	"""Return (language, stripped_path). Unprefixed paths default to English."""
	if not path:
		return DEFAULT_LANGUAGE, "/"
	# Remove query string for path resolution
	path = path.split("?", 1)[0]
	path = path.split("#", 1)[0]
	if not path.startswith("/"):
		path = "/" + path

	parts = [p for p in path.strip("/").split("/") if p != ""]
	if parts and parts[0] in SUPPORTED_LANGUAGES:
		lang = parts[0]
		remaining = parts[1:]
		stripped = "/" + "/".join(remaining) if remaining else "/"
		return _normalize_lang(lang), stripped
	return DEFAULT_LANGUAGE, path


# ---------------------------------------------------------------------------
# First-visit language detection
# ---------------------------------------------------------------------------
def _request_cookies() -> dict:
	try:
		request = getattr(frappe.local, "request", None)
		cookies = getattr(request, "cookies", None) if request is not None else None
		if cookies is not None:
			return cookies
	except Exception:
		pass
	try:
		return frappe.request.cookies or {}
	except Exception:
		return {}


def _country_language() -> str | None:
	"""Countries are resolved from a proxy/CDN header or a local GeoIP DB.

	The app does not ship a GeoIP database, so the country hint is only
	available when the site sits behind Cloudflare (``CF-IPCountry``) or a
	similar proxy that forwards a country header. ``frappe.geoip`` is used as
	a fallback when the framework provides it.
	"""
	try:
		from frappe import get_request_header
	except Exception:
		get_request_header = None

	country = ""
	if get_request_header:
		for header in ("CF-IPCountry", "X-Country-Code", "X-Geo-Country"):
			try:
				country = (get_request_header(header) or "").strip().upper()
			except Exception:
				country = ""
			if country:
				break

	if not country:
		try:
			from frappe import geoip

			country = (geoip.get_country(getattr(frappe.local, "request_ip", None)) or "").upper()
		except Exception:
			country = ""

	if not country or country in ("XX", "T1"):
		return None
	if country in ARAB_COUNTRIES:
		return "ar"
	return "en"


def _browser_languages() -> list[str]:
	"""Return supported languages ordered by the browser's preference."""
	try:
		from frappe import get_request_header

		header = get_request_header("Accept-Language") or ""
	except Exception:
		header = ""

	weighted: list[tuple[float, int, str]] = []
	for index, part in enumerate(header.split(",")):
		part = part.strip()
		if not part:
			continue
		bits = part.split(";")
		primary = bits[0].strip().lower().split("-")[0]
		if primary not in SUPPORTED_LANGUAGES:
			# Other languages (French, German, ...) are ignored so that the
			# country hint can decide; they are not treated as English.
			continue
		quality = 1.0
		for bit in bits[1:]:
			bit = bit.strip()
			if bit.startswith("q="):
				try:
					quality = float(bit[2:])
				except ValueError:
					quality = 0.0
		if all(item[2] != primary for item in weighted):
			weighted.append((quality, index, primary))

	weighted.sort(key=lambda item: (-item[0], item[1]))
	return [item[2] for item in weighted]


def _is_language_neutral(path: str) -> bool:
	"""A path is language-neutral when it has no /en or /ar prefix.

	Asset-like paths return True so that the caller's prefix/exclusion checks
	stay simple; they are filtered out by the caller before this runs.
	"""
	if not path:
		return True
	parts = [p for p in path.lower().strip("/").split("/") if p]
	if parts and parts[0] in SUPPORTED_LANGUAGES:
		return False
	return True


def _auto_detect_enabled() -> bool:
	"""Whether language auto-detection is enabled in SaaS Settings.

	A Single DocType stores values as rows in ``tabSingles``. A missing row
	means the field was never saved, which must default to *enabled*; a stored
	``0`` means the admin explicitly turned it off. ``get_single_value`` returns
	``0`` for both cases, so the raw row is inspected to tell them apart.
	"""
	try:
		from frappe.utils import cint

		from saaserpyemen.utils import get_settings

		if cint(getattr(get_settings(), "auto_detect_language", 1)):
			return True

		rows = frappe.db.sql(
			"select value from `tabSingles` where doctype=%s and field=%s",
			("SaaS Settings", "auto_detect_language"),
		)
		if rows:
			return bool(cint(rows[0][0]))
		return True
	except Exception:
		return True


def _should_auto_detect() -> bool:
	"""Skip bots and non-website requests."""
	# Tenants are ERP workspaces and handle their own redirects.
	if frappe.conf.get("saas_tenant"):
		return False

	request = getattr(frappe.local, "request", None)
	if request is None:
		return False
	method = getattr(request, "method", "GET") or "GET"
	if method not in ("GET", "HEAD"):
		return False

	user_agent = ""
	try:
		from frappe import get_request_header

		user_agent = (get_request_header("User-Agent") or "").lower()
	except Exception:
		user_agent = ""
	if any(bot in user_agent for bot in ("bot", "spider", "crawl", "slurp", "facebookexternalhit", "preview")):
		return False

	return True


def detect_website_language() -> None:
	"""Send first-time visitors to the language that matches them.

	Order of precedence:

	1. A path that already contains ``/en`` or ``/ar`` is never redirected.
	2. A visitor's saved choice (``preferred_language`` cookie) is respected.
	3. A visitor from Yemen or another Arab country → Arabic
	   (everyone else gets English), when the country is known.
	4. Otherwise fall back to the browser's ``Accept-Language``.
	"""
	try:
		if not _should_auto_detect():
			return
	except Exception:
		return

	try:
		request = frappe.local.request
		raw_path = getattr(request, "path", None) or "/"
	except Exception:
		return

	for prefix in _LANGUAGE_EXCLUDED_PREFIXES:
		if raw_path == prefix or raw_path.startswith(prefix + "/"):
			return
	if raw_path.lower().endswith(_SKIP_EXTENSIONS):
		return
	if not _is_language_neutral(raw_path):
		return

	# The platform admin can turn detection off in SaaS Settings.
	if not _auto_detect_enabled():
		return

	cookies = _request_cookies()
	saved = ""
	if hasattr(cookies, "get"):
		try:
			saved = unquote(cookies.get(LANGUAGE_COOKIE) or "").strip().lower()
		except Exception:
			saved = ""

	target = None
	if saved.startswith("ar"):
		# Remembered Arabic choice: keep the /ar URL. English stays at the
		# root, so an "en" cookie needs no redirect.
		target = "ar"
	elif saved.startswith("en"):
		return

	if not target:
		# Country wins when it is known (Yemen/Arab countries → Arabic), then
		# the browser's most-preferred supported language decides.
		target = _country_language()
		if not target:
			browser = _browser_languages()
			if browser:
				target = browser[0]

	if not target:
		return

	# English lives at the root; only Arabic needs a redirect.
	if target == DEFAULT_LANGUAGE:
		return

	path = raw_path if raw_path.startswith("/") else "/" + raw_path
	query = ""
	try:
		raw_query = getattr(request, "query_string", b"") or b""
		query = raw_query.decode("utf-8", "ignore") if isinstance(raw_query, bytes) else str(raw_query)
	except Exception:
		query = ""

	target_path = f"/{target}" if path == "/" else f"/{target}{path}"
	if query:
		target_path = f"{target_path}?{query}"

	frappe.local.lang = target
	# Use the same redirect mechanism as `tenant_ops.before_request`: the
	# app-level exception handler only turns werkzeug HTTPExceptions into a
	# real redirect response.
	raise HTTPException(response=redirect(target_path))


def resolve_website_path(path: str):
	"""Website path resolver hook to support /en/ and /ar/ prefixes."""
	try:
		lang, stripped = _extract_lang_from_path(path)
		# Set language before resolving/rendering
		frappe.local.lang = lang
		try:
			frappe.form_dict._lang = lang
		except Exception:
			pass
		# Store for downstream use
		try:
			frappe.local.flags.saas_lang = lang
			frappe.local.flags.saas_path = stripped
		except Exception:
			pass

		# Delegate to the default resolver. Frappe's path resolver expects a
		# path without a leading slash (e.g. "plans"), and "" for the home page.
		from frappe.website import path_resolver

		internal = stripped.lstrip("/")
		if internal in ("index", "index.html"):
			internal = ""
		# Honour website redirects for localized URLs too, since Frappe runs
		# redirect matching before this hook using the still-prefixed path.
		try:
			path_resolver.resolve_redirect(internal)
		except frappe.Redirect:
			raise
		except Exception:
			pass

		resolved = path_resolver.resolve_path(internal)
		return resolved
	except Exception:
		# Fallback to default behavior
		from frappe.website import path_resolver

		return path_resolver.resolve_path(path)


def localized_url(path: str, lang: str | None = None) -> str:
	"""Return a localized URL for the given path."""
	if not path:
		path = "/"
	if path.startswith("http://") or path.startswith("https://") or path.startswith("mailto:") or path.startswith("tel:"):
		return path
	if path.startswith("#"):
		return path

	# Determine target language
	if lang is None:
		lang = getattr(frappe.local, "lang", None) or getattr(frappe.local.flags, "saas_lang", None) or DEFAULT_LANGUAGE
	lang = _normalize_lang(lang)

	# Split path and query
	query = ""
	fragment = ""
	if "?" in path:
		path, query = path.split("?", 1)
	if "#" in path:
		path, fragment = path.split("#", 1)

	if not path.startswith("/"):
		path = "/" + path

	# If already prefixed, strip and re-apply
	parts = [p for p in path.strip("/").split("/") if p != ""]
	if parts and parts[0] in SUPPORTED_LANGUAGES:
		parts = parts[1:]
		path = "/" + "/".join(parts) if parts else "/"

	# English at root (unprefixed), Arabic under /ar
	if lang == DEFAULT_LANGUAGE:
		localized = path if path != "" else "/"
	else:
		if path == "/":
			localized = f"/{lang}"
		else:
			localized = f"/{lang}{path}"

	if query:
		localized = f"{localized}?{query}"
	if fragment:
		localized = f"{localized}#{fragment}"
	return localized


def saas_url(path: str, lang: str | None = None) -> str:
	"""Jinja helper alias for localized_url."""
	return localized_url(path, lang)


def switch_language_url(current_lang: str | None = None) -> str:
	"""Return URL to switch to the other language."""
	if current_lang is None:
		current_lang = getattr(frappe.local, "lang", None) or getattr(frappe.local.flags, "saas_lang", None) or DEFAULT_LANGUAGE
	current_lang = _normalize_lang(current_lang)
	other = "ar" if current_lang == "en" else "en"

	# Get current path
	try:
		req = getattr(frappe.local, "request", None)
		if req:
			current_path = getattr(req, "full_path", None) or getattr(req, "path", "/") or "/"
		else:
			current_path = "/"
	except Exception:
		current_path = "/"

	# If full_path includes query string, preserve it
	query = ""
	if "?" in current_path:
		path_only, query = current_path.split("?", 1)
	else:
		path_only = current_path

	# Strip existing lang prefix
	lang, stripped = _extract_lang_from_path(path_only)
	if other == DEFAULT_LANGUAGE:
		target = stripped if stripped != "" else "/"
	else:
		if stripped == "/":
			target = f"/{other}"
		else:
			target = f"/{other}{stripped}"

	if query:
		target = f"{target}?{query}"
	return target


def localized_text(en_text: str, ar_text: str, lang: str | None = None) -> str:
	if lang is None:
		lang = getattr(frappe.local, "lang", None) or getattr(frappe.local.flags, "saas_lang", None) or DEFAULT_LANGUAGE
	lang = _normalize_lang(lang)
	if lang == "ar":
		return ar_text if ar_text is not None else en_text
	return en_text if en_text is not None else ar_text


def status_label(status: str, lang: str | None = None) -> str:
	"""Map common status values to localized labels."""
	if lang is None:
		lang = getattr(frappe.local, "lang", None) or getattr(frappe.local.flags, "saas_lang", None) or DEFAULT_LANGUAGE
	lang = _normalize_lang(lang)

	mapping_en = {
		"Trial": "Trial",
		"Pending": "Pending",
		"Pending Payment": "Pending Payment",
		"Active": "Active",
		"Past Due": "Past Due",
		"Suspended": "Suspended",
		"Expired": "Expired",
		"Provisioning": "Provisioning",
		"Failed": "Failed",
		"Draft": "Draft",
		"Cancelled": "Cancelled",
		"Pending Review": "Pending Review",
		"Paid": "Paid",
		"Rejected": "Rejected",
		"Refunded": "Refunded",
		"Unpaid": "Unpaid",
	}
	mapping_ar = {
		"Trial": "تجربة",
		"Pending": "قيد الانتظار",
		"Pending Payment": "بانتظار الدفع",
		"Active": "نشط",
		"Past Due": "متأخر السداد",
		"Suspended": "موقوف",
		"Expired": "منتهي",
		"Provisioning": "قيد الإعداد",
		"Failed": "فشل",
		"Draft": "مسودة",
		"Cancelled": "ملغي",
		"Pending Review": "بانتظار المراجعة",
		"Paid": "مدفوع",
		"Rejected": "مرفوض",
		"Refunded": "مسترد",
		"Unpaid": "غير مدفوع",
	}
	if lang == "ar":
		return mapping_ar.get(status, status)
	return mapping_en.get(status, status)
