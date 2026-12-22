import ipaddress


def visitor_network(ip_addr: str) -> str:
    """The addresses to treat as one visitor, for bans, lockouts and limits.

    One IPv6 customer usually controls a whole /64, so changing address within it must not help.
    """
    ip = ipaddress.ip_address(ip_addr)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is None:
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ipaddress.ip_network(ip))
