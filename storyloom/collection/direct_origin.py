"""Direct-origin fetch adapter (standard library only, no DNS resolution).

Ported from the legacy offline NML direct-origin fetch helper. URLs are
approved by explicit hostname allowlist; the adapter never resolves DNS
itself and never follows redirects.
"""
from __future__ import annotations

import ipaddress
import http.client
import re
import ssl
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any

DIRECT_ORIGIN_USER_AGENT = "NML/1.0 (authorized collection)"


class DirectOriginError(ValueError):
    """Safe failure classification for direct-origin fetch."""

    def __init__(self, reason: str, message: str | None = None):
        self.reason = reason
        super().__init__(message or reason)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _VisibleHTMLText(HTMLParser):
    BLOCK_TAGS = {"address", "article", "blockquote", "br", "caption", "dd", "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "p", "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul"}
    SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "canvas", "iframe", "object", "embed", "nav", "header", "footer", "aside", "form"}
    VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title_parts: list[str] = []
        self.title_depth = 0
        self.head_depth = 0
        self.ignored: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.casefold()
        if self.ignored:
            if tag not in self.VOID_TAGS:
                self.ignored.append(tag)
            return
        if tag == "title":
            self.title_depth += 1
            return
        if tag in self.SKIP_TAGS:
            if tag not in self.VOID_TAGS:
                self.ignored.append(tag)
            return
        if tag == "head":
            self.head_depth += 1
            return
        if self.head_depth:
            return
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n\n" if tag != "br" else "\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        if self.ignored:
            for index in range(len(self.ignored) - 1, -1, -1):
                if self.ignored[index] == tag:
                    del self.ignored[index:]
                    break
            return
        if tag == "title" and self.title_depth:
            self.title_depth -= 1
            return
        if tag == "head" and self.head_depth:
            self.head_depth -= 1
            return
        if not self.head_depth and tag in self.BLOCK_TAGS:
            self.parts.append("\n\n" if tag != "br" else "\n")

    def handle_data(self, data: str) -> None:
        if self.ignored:
            return
        if self.title_depth:
            self.title_parts.append(data)
        elif not self.head_depth:
            self.parts.append(data)

    @staticmethod
    def clean_parts(parts: list[str]) -> str:
        text = "".join(parts)
        lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines()]
        text = "\n".join(lines)
        text = re.sub(r"\n{3,}", "\n\n", text).strip()
        return text

    def text(self) -> str:
        title = self.clean_parts(self.title_parts)
        body = self.clean_parts(self.parts)
        if title and body:
            return title + "\n\n" + body
        return title or body


def decode_http_body(raw: bytes, content_type: str = "", header_charset: str | None = None) -> str:
    if not header_charset:
        content_charset = re.search(r"(?:^|;)\s*charset\s*=\s*[\"']?([a-zA-Z0-9._-]+)", content_type, re.IGNORECASE)
        if content_charset:
            header_charset = content_charset.group(1)
    meta_charset = None
    prefix = raw[:8192].decode("ascii", errors="ignore")
    match = re.search(r"<meta\b[^>]*\bcharset\s*=\s*[\"']?([a-zA-Z0-9._-]+)", prefix, re.IGNORECASE)
    if not match:
        match = re.search(r"<meta\b[^>]*\bcontent\s*=\s*[\"'][^\"']*?charset\s*=\s*([a-zA-Z0-9._-]+)", prefix, re.IGNORECASE)
    if match:
        meta_charset = match.group(1)
    candidates = []
    for candidate in (header_charset, meta_charset, "utf-8-sig"):
        if candidate and candidate.casefold() not in {item.casefold() for item in candidates}:
            candidates.append(candidate)
    for encoding in candidates:
        try:
            return raw.decode(encoding, errors="strict")
        except (LookupError, UnicodeDecodeError):
            continue
    raise DirectOriginError("decode_error", "unable to decode response body using header/meta charset or UTF-8; body not ingested")


def response_text(raw: bytes, content_type: str = "", header_charset: str | None = None) -> str:
    decoded = decode_http_body(raw, content_type, header_charset)
    media_type = content_type.partition(";")[0].strip().casefold()
    prefix = decoded.lstrip("\ufeff \t\r\n")[:8192]
    looks_html = bool(re.search(r"(?is)(?:<!doctype\s+html\b|<(?:html|head|body|title|meta|script|style|div|p|main|article|section|h[1-6]|ul|ol|li|table|br)\b)", prefix))
    if media_type == "text/html" or looks_html:
        parser = _VisibleHTMLText()
        parser.feed(decoded)
        parser.close()
        return parser.text()
    return decoded


def validate_direct_origin_url(url: str, allowed_domains: list[str] | None = None) -> urllib.parse.SplitResult:
    """Reject unsafe URL forms without performing DNS resolution.

    The hostname must appear verbatim (case/trailing-dot normalized) in the
    explicit allowlist. An empty or missing allowlist rejects every host.
    """
    if not isinstance(url, str) or not url or url != url.strip() or re.search(r"[\x00-\x1f\x7f\s]", url):
        raise DirectOriginError("invalid_url")
    try:
        parsed = urllib.parse.urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise DirectOriginError("invalid_url") from None
    if parsed.scheme != "https" or not hostname or parsed.username is not None or parsed.password is not None or port not in {None, 443} or parsed.fragment:
        raise DirectOriginError("invalid_url")
    hostname = hostname.rstrip(".").casefold()
    if not hostname or hostname == "localhost" or hostname.endswith((".localhost", ".local", ".internal")):
        raise DirectOriginError("blocked")
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        raise DirectOriginError("blocked")
    if allowed_domains is None:
        allowed_domains = []
    if not isinstance(allowed_domains, list):
        raise DirectOriginError("blocked")
    normalized_allowlist = set()
    for domain in allowed_domains:
        if not isinstance(domain, str):
            raise DirectOriginError("blocked")
        domain = domain.strip().rstrip(".").casefold()
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", domain):
            raise DirectOriginError("blocked")
        try:
            ipaddress.ip_address(domain)
        except ValueError:
            normalized_allowlist.add(domain)
        else:
            raise DirectOriginError("blocked")
    if hostname not in normalized_allowlist:
        raise DirectOriginError("blocked")
    return parsed


def _response_header_values(headers: Any) -> tuple[str, str | None]:
    content_type = ""
    header_charset: str | None = None
    if headers is None:
        return content_type, header_charset
    getter = getattr(headers, "get", None)
    if callable(getter):
        try:
            value = getter("Content-Type", "")
        except Exception:
            value = ""
        if isinstance(value, str):
            content_type = value
    charset_getter = getattr(headers, "get_content_charset", None)
    if callable(charset_getter):
        try:
            value = charset_getter()
        except Exception:
            value = None
        if isinstance(value, str):
            header_charset = value
    return content_type, header_charset


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, pinned_ip: str, timeout: float):
        super().__init__(host, 443, timeout=timeout, context=ssl.create_default_context())
        self.pinned_ip = pinned_ip

    def connect(self) -> None:
        raw_sock = socket.create_connection((self.pinned_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            raw_sock.close()
            raise


def _default_transport(url: str, headers: dict[str, str], timeout: float, max_bytes: int, *, connection_factory: Any = None) -> tuple[int, str, Any, bytes]:
    host = urllib.parse.urlsplit(url).hostname
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(item[4][0] for item in infos))
        if not addresses:
            raise DirectOriginError("dns_error")
        for address in addresses:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
                raise DirectOriginError("blocked")
    except DirectOriginError:
        raise
    except Exception:
        raise DirectOriginError("dns_error") from None
    pinned_ip = addresses[0]
    parsed = urllib.parse.urlsplit(url)
    path = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    factory = connection_factory or _PinnedHTTPSConnection
    connection = None
    try:
        connection = factory(host, pinned_ip, timeout)
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        return response.status, url, response.headers, response.read(max_bytes + 1)
    except (socket.timeout, TimeoutError):
        raise DirectOriginError("timeout") from None
    except OSError as error:
        if isinstance(error, (socket.timeout, TimeoutError)):
            raise DirectOriginError("timeout") from None
        raise DirectOriginError("network_error") from None
    except Exception:
        raise DirectOriginError("network_error") from None
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


def direct_origin_fetch(
    approved_url: str,
    *,
    allowed_domains: list[str] | None = None,
    timeout: float = 15.0,
    max_bytes: int = 2_000_000,
    transport: Any = None,
) -> dict[str, Any]:
    validate_direct_origin_url(approved_url, allowed_domains)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise DirectOriginError("blocked")
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise DirectOriginError("blocked")
    request_headers = {"User-Agent": DIRECT_ORIGIN_USER_AGENT}
    if transport is None:
        status, final_url, response_headers, raw = _default_transport(approved_url, request_headers, timeout, max_bytes)
    else:
        try:
            result = transport(approved_url, request_headers, timeout)
        except DirectOriginError:
            raise
        except (socket.timeout, TimeoutError):
            raise DirectOriginError("timeout") from None
        except Exception:
            raise DirectOriginError("network_error") from None
        if not isinstance(result, tuple) or len(result) != 4:
            raise DirectOriginError("network_error")
        status, final_url, response_headers, raw = result
    if isinstance(status, bool) or not isinstance(status, int):
        raise DirectOriginError("network_error")
    if 300 <= status < 400:
        raise DirectOriginError("redirect_blocked")
    if status != 200:
        raise DirectOriginError("http_status=" + str(status))
    if final_url != approved_url:
        raise DirectOriginError("redirect_blocked")
    if not isinstance(raw, (bytes, bytearray)):
        raise DirectOriginError("network_error")
    raw = bytes(raw)
    if len(raw) > max_bytes:
        raise DirectOriginError("content_too_large")
    content_type, header_charset = _response_header_values(response_headers)
    text = response_text(raw, content_type, header_charset)
    if not text.strip():
        raise DirectOriginError("empty_content")
    return {
        "requested_url": approved_url,
        "resolved_url": final_url,
        "text": text,
        "content_type": content_type,
        "bytes": len(raw),
    }
