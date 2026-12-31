"""newbox's one way out to the internet: an HTTP proxy QEMU runs for each connection the guest opens to
10.0.2.10:3128, speaking on stdin and stdout. It serves CONNECT and plain http:// requests to public addresses
only, so nothing on the host or its network answers the agent through it."""
import ipaddress
import os
import select
import socket
import sys


def out(b):
    while b:
        b = b[os.write(1, b):]


def refuse(code, why):
    out(f"HTTP/1.1 {code} {why}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
    sys.exit(0)


def public(host, port):
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        refuse(502, "cannot resolve")
    for fam, _, _, _, addr in sorted(infos, key=lambda i: i[0] != socket.AF_INET):
        if ipaddress.ip_address(addr[0]).is_global:
            return fam, addr
    refuse(403, "only public addresses")


def main():
    head = b""
    while b"\r\n\r\n" not in head:
        b = os.read(0, 65536)
        if not b:
            return
        head += b
        if len(head) > 65536:
            refuse(431, "header too large")
    line = head.split(b"\r\n", 1)[0].decode("latin-1")
    try:
        method, target, _ = line.split(" ", 2)
    except ValueError:
        refuse(400, "bad request")
    if method == "CONNECT":
        host, _, port = target.rpartition(":")
        rest = head[head.index(b"\r\n\r\n") + 4:]
    elif target.startswith("http://"):
        hostport = target[7:].split("/", 1)[0]
        host, _, port = hostport.rpartition(":") if ":" in hostport else (hostport, "", "80")
        rest = head
    else:
        refuse(400, "proxy requests only")
    host = host.strip("[]")
    try:
        port = int(port)
    except ValueError:
        refuse(400, "bad port")
    fam, addr = public(host, port)
    s = socket.socket(fam, socket.SOCK_STREAM)
    s.settimeout(20)
    try:
        s.connect(addr)
    except OSError:
        refuse(502, "connect failed")
    s.settimeout(None)
    if method == "CONNECT":
        out(b"HTTP/1.1 200 Connection established\r\n\r\n")
    if rest:
        s.sendall(rest)
    fds = [0, s]
    while fds:
        for r in select.select(fds, [], [])[0]:
            if r == 0:
                b = os.read(0, 65536)
                if not b:
                    s.shutdown(socket.SHUT_WR)
                    fds.remove(0)
                else:
                    s.sendall(b)
            else:
                b = s.recv(65536)
                if not b:
                    return
                out(b)


if __name__ == "__main__":
    main()
