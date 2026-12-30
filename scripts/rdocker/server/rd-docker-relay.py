#!/usr/bin/env python3
"""Docker's API on a socket in the pool user's own runtime folder: rd-docker-relay.py <listen> [<docker socket>].

Tailscale's ssh server forwards only sockets in the user's own folders, never /var/run/docker.sock.
systemd-socket-proxyd closes both ways as soon as one side has finished sending, which loses the output
and exit code of `docker exec`, so each direction is ended on its own here. Threads, not asyncio streams:
those drop a connection that is only waiting for docker's answer (tests/test_docker_relay.py)."""
import os
import socket
import sys
import threading


def copy(source, target):
    """Everything `source` sends, then the end of it. A side that went away ends the copy."""
    try:
        while True:
            data = source.recv(1 << 16)
            if not data:
                break
            target.sendall(data)
        target.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def serve(client, docker_socket):
    docker = socket.socket(socket.AF_UNIX)
    try:
        docker.connect(docker_socket)
        upload = threading.Thread(target=copy, args=(client, docker), daemon=True)
        upload.start()
        copy(docker, client)        # until docker has answered in full and closed: nothing more can follow
        for s in (client, docker):
            try:
                s.shutdown(socket.SHUT_RDWR)        # wakes the upload copy
            except OSError:
                pass
        upload.join()
    except OSError:
        pass
    finally:
        client.close()
        docker.close()


def main(listen, docker_socket):
    try:
        os.unlink(listen)
    except FileNotFoundError:
        pass
    os.umask(0o177)
    threading.stack_size(256 * 1024)
    server = socket.socket(socket.AF_UNIX)
    server.bind(listen)
    server.listen(512)
    while True:
        client, _ = server.accept()
        threading.Thread(target=serve, args=(client, docker_socket), daemon=True).start()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "/var/run/docker.sock")
