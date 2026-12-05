"""The visitor's public IP address, for office-network attendance.

Browsers reach this API through the web app's proxy, so the connecting address is the proxy's. The proxy states
the visitor's address in X-Hirava-Client-IP together with the shared PROXY_SECRET; without a matching secret the
header is ignored, so a caller cannot claim to be on the office network by sending it directly.
"""
import hmac
import ipaddress

CLIENT_IP_HEADER = "x-hirava-client-ip"
PROXY_KEY_HEADER = "x-hirava-proxy-key"


def parse_ip(value):
    try:
        return ipaddress.ip_address((value or "").strip())
    except ValueError:
        return None


def client_ip(request, settings):
    secret = settings.proxy_secret.get_secret_value()
    stated = request.headers.get(CLIENT_IP_HEADER)
    if secret and stated and hmac.compare_digest(request.headers.get(PROXY_KEY_HEADER, ""), secret):
        address = parse_ip(stated)
        if address:
            return address
    return parse_ip(request.client.host if request.client else "")


def network(value):
    """A single address or CIDR range as typed by HR; returns the normalized network or raises ValueError."""
    text = (value or "").strip()
    parsed = ipaddress.ip_network(text, strict=False)
    if parsed.prefixlen < (16 if parsed.version == 4 else 32):
        raise ValueError("range too wide")
    return parsed


def matches(address, networks):
    if address is None:
        return False
    for item in networks or []:
        try:
            if address in ipaddress.ip_network(item.get("cidr", ""), strict=False):
                return True
        except (ValueError, TypeError, AttributeError):
            continue
    return False
