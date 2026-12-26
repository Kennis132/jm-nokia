"""Guarded HTTPS transport and jmcomic client construction for the optional online mode."""
import ipaddress
import json
import socket
from urllib.parse import urljoin, urlsplit

from curl_cffi import requests as curl_requests
from jmcomic import JmModuleConfig, JmOption, Postmans, disable_jm_log
from jmcomic.common import Postman

POSTMAN_KEY = "jm-nokia-guarded"
MAX_REDIRECTS = 3
MAX_METADATA_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
REDIRECTS = (301, 302, 303, 307, 308)


class NetworkPolicyError(ValueError):
    """An upstream URL or transport operation violates the online safety policy."""


def validate_url(url, *, resolve=True):
    if not isinstance(url, str):
        raise NetworkPolicyError("upstream URL must be text")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise NetworkPolicyError("invalid upstream URL") from exc
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise NetworkPolicyError("upstream must be HTTPS")
    if parts.username is not None or parts.password is not None:
        raise NetworkPolicyError("upstream credentials are not allowed")
    if port not in (None, 443):
        raise NetworkPolicyError("upstream port must be 443")
    host = parts.hostname.rstrip(".").lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise NetworkPolicyError("upstream host is not public")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _is_public(literal):
            raise NetworkPolicyError("upstream address is not public")
        return
    if not resolve:
        return
    try:
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise NetworkPolicyError("upstream DNS lookup failed") from exc
    if not addresses:
        raise NetworkPolicyError("upstream DNS lookup returned no addresses")
    for address in addresses:
        text = address[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(text)
        except ValueError as exc:
            raise NetworkPolicyError("upstream resolved to an invalid address") from exc
        if not _is_public(ip):
            raise NetworkPolicyError("upstream address is not public")


def _is_public(ip):
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global


class _Response:
    def __init__(self, response, url, redirect_count, content):
        self.status_code = int(response.status_code)
        self.url = url
        self.redirect_count = redirect_count
        self.headers = dict(response.headers)
        self.content = content
        try:
            encoding = (getattr(response, "charset_encoding", None)
                        or getattr(response, "encoding", None) or "utf-8")
            self.text = content.decode(encoding, errors="replace")
        except (LookupError, TypeError):
            self.text = content.decode("utf-8", errors="replace")
        try:
            self.cookies = dict(response.cookies)
        except (TypeError, ValueError):
            self.cookies = {}

    def json(self):
        return json.loads(self.text)


class GuardedPostman(Postman):
    """Manual redirects with HTTPS/public-address validation and bounded responses."""

    postman_key = POSTMAN_KEY

    def _request(self, method, url, **kwargs):
        options = self.before_request(kwargs)
        impersonate = options.pop("impersonate", None) or "chrome"
        options.pop("trust_env", None)
        options.pop("max_redirects", None)
        options["allow_redirects"] = False
        options["verify"] = True
        options["proxies"] = dict(options.get("proxies") or {})
        options["timeout"] = options.get("timeout") or 8
        options["stream"] = True
        current = url
        redirects = 0
        while True:
            validate_url(current)
            session = curl_requests.Session(impersonate=impersonate, trust_env=False)
            try:
                response = session.request(method, current, **options)
                status = response.status_code
                if status in REDIRECTS:
                    location = response.headers.get("location")
                else:
                    limit = (MAX_IMAGE_BYTES if "/media/photos/" in urlsplit(current).path
                             else MAX_METADATA_BYTES)
                    chunks = []
                    total = 0
                    for chunk in response.iter_content():
                        total += len(chunk)
                        if total > limit:
                            raise NetworkPolicyError("upstream response too large")
                        chunks.append(chunk)
                    return _Response(response, current, redirects, b"".join(chunks))
            finally:
                session.close()
            if not location:
                raise NetworkPolicyError("upstream redirect has no location")
            if redirects >= MAX_REDIRECTS:
                raise NetworkPolicyError("too many upstream redirects")
            next_url = urljoin(current, location)
            validate_url(next_url)
            if status == 303 or (status in (301, 302) and method.upper() != "GET"):
                method = "GET"
                for key in ("data", "json", "content", "files"):
                    options.pop(key, None)
            current = next_url
            redirects += 1

    def get(self, url, **kwargs):
        return self._request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._request("POST", url, **kwargs)


def create_client(domains=None, timeout=8.0, retry_times=1):
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 1 <= timeout <= 20:
        raise ValueError("timeout must be between 1 and 20 seconds")
    retry_times = max(0, min(int(retry_times), 3))
    if domains is None:
        domains = [
            domain if "://" in str(domain) else f"https://{domain}"
            for domain in JmModuleConfig.DOMAIN_API_LIST
        ]
    elif isinstance(domains, str):
        domains = [domains]
    else:
        domains = list(domains)
    domains = [str(domain).rstrip("/") for domain in domains]
    if not domains:
        raise NetworkPolicyError("at least one explicit HTTPS API domain is required")
    for domain in domains:
        validate_url(domain, resolve=False)
    disable_jm_log()
    JmModuleConfig.FLAG_API_CLIENT_AUTO_UPDATE_DOMAIN = False
    Postmans.register(GuardedPostman)
    option = JmOption.construct({
        "log": False,
        "client": {
            "impl": "api",
            "domain": domains,
            "retry_times": retry_times,
            "postman": {
                "type": POSTMAN_KEY,
                "meta_data": {
                    "impersonate": "chrome",
                    "timeout": float(timeout),
                    "proxies": {},
                },
            },
        },
    })
    # jmcomic deep-merges defaults, where an empty proxies dict keeps the
    # system-proxy default. Clear it again after merging to make the
    # documented explicit-empty-proxy policy effective.
    option.client.postman.meta_data["proxies"] = {}
    return option.new_jm_client()
