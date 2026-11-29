import base64
import ipaddress

INTERFACE_FIELDS = set("""
Address DNS PrivateKey
Jc Jmin Jmax
S1 S2 S3 S4
H1 H2 H3 H4
I1 I2 I3 I4 I5
HeaderProtectionKey
RekeyAfterTime RekeyTimeout RejectAfterTime
KeepaliveTimeout MaxHandshakeAttempts
RandomTrailers DisableCookies
""".split())

PEER_FIELDS = set("""
PublicKey PresharedKey AllowedIPs
Endpoint PersistentKeepalive
""".split())


def parse_config(text):
    text = text.lstrip("\ufeff")

    if not text or len(text.encode("utf-8")) > 32768:
        raise ValueError("Invalid configuration size")

    if any(ord(c) > 126 or
           (ord(c) < 32 and c not in "\r\n\t")
           for c in text):
        raise ValueError("Invalid characters")

    sections = {}
    current = None

    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()

        if not line:
            continue

        if line in ("[Interface]", "[Peer]"):
            current = line[1:-1]

            if current in sections:
                raise ValueError("Duplicate section")

            sections[current] = {}
            continue

        if current is None or "=" not in line:
            raise ValueError("Invalid configuration format")

        key, value = map(str.strip, line.split("=", 1))

        allowed = (
            INTERFACE_FIELDS if current == "Interface"
            else PEER_FIELDS
        )

        if key not in allowed:
            raise ValueError("Unsupported configuration field")

        if key in sections[current] or not value:
            raise ValueError("Duplicate or empty field")

        sections[current][key] = value

    if set(sections) != {"Interface", "Peer"}:
        raise ValueError("Interface and Peer required")

    interface = sections["Interface"]
    peer = sections["Peer"]

    for key in ("Address", "PrivateKey"):
        if key not in interface:
            raise ValueError("Missing Interface field")

    for key in ("PublicKey", "AllowedIPs", "Endpoint"):
        if key not in peer:
            raise ValueError("Missing Peer field")

    keys = [interface["PrivateKey"], peer["PublicKey"]]

    if "PresharedKey" in peer:
        keys.append(peer["PresharedKey"])

    for key in keys:
        try:
            valid = len(base64.b64decode(
                key, validate=True
            )) == 32
        except Exception:
            valid = False

        if not valid:
            raise ValueError("Invalid VPN key")

    try:
        address = ipaddress.IPv4Interface(
            interface["Address"]
        )

        host, port = peer["Endpoint"].rsplit(":", 1)
        endpoint = ipaddress.IPv4Address(host)
        port = int(port)

    except ValueError:
        raise ValueError("Invalid address or endpoint") from None

    if address.network.prefixlen != 32:
        raise ValueError("IPv4 /32 required")

    if not endpoint.is_global or not 1 <= port <= 65535:
        raise ValueError("Invalid public endpoint")

    allowed_ips = {
        x.strip() for x in peer["AllowedIPs"].split(",")
    }

    if allowed_ips not in (
        {"0.0.0.0/0"},
        {"0.0.0.0/0", "::/0"}
    ):
        raise ValueError("Unsupported AllowedIPs")

    interface.pop("DNS", None)
    peer["AllowedIPs"] = "0.0.0.0/0"

    clean = ["[Interface]"]

    for key, value in interface.items():
        clean.append(f"{key} = {value}")

    clean.extend(["", "[Peer]"])

    for key, value in peer.items():
        clean.append(f"{key} = {value}")

    metadata = {
        "source": str(address.ip),
        "endpoint_ip": str(endpoint),
        "endpoint_port": port,
        "expected_ip": str(endpoint)
    }

    return "\n".join(clean) + "\n", metadata
