"""Limit the FreeRDP child to inherited RDP and local X11 Unix sockets."""

import errno
import os
import socket
import sys

import seccomp


def restrict_network():
    # A connection broker can request a new target. The client may use only
    # the authenticated channel inherited from the parent and X11 over UNIX.
    policy = seccomp.SyscallFilter(defaction=seccomp.ALLOW)
    policy.add_rule(
        seccomp.ERRNO(errno.EACCES),
        "socket",
        seccomp.Arg(0, seccomp.NE, socket.AF_UNIX),
    )
    policy.load()


if __name__ == "__main__":
    restrict_network()
    if sys.argv[1:] != ["--probe"]:
        os.execlp("xfreerdp3", "xfreerdp3", "/args-from:stdin")
