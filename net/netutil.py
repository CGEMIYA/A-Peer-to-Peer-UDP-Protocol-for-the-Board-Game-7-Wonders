"""Small socket helpers."""
import socket


def guess_local_ip():
    """Best-effort LAN IP of this machine (no packet is actually sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def _disable_udp_connreset(sock):
    # Windows: an ICMP "port unreachable" otherwise makes recvfrom() raise
    # ConnectionResetError for the whole socket.
    if hasattr(socket, "SIO_UDP_CONNRESET"):
        try:
            sock.ioctl(socket.SIO_UDP_CONNRESET, False)
        except (OSError, ValueError):
            pass


def make_game_socket(bind_host="0.0.0.0", port=0):
    """The single UDP socket used for all post-lobby game traffic (Section 4)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((bind_host, port))
    _disable_udp_connreset(s)
    return s


def make_lobby_socket(lobby_port):
    """Shared, broadcast-capable socket every idle client binds (Section 7.1)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):          # Linux/macOS: several peers per machine
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind(("", lobby_port))
    _disable_udp_connreset(s)
    return s
