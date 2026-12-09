"""Provide the sealed x86_64 seccomp deny list of the code.run sandbox (ADR-209 §5.4)."""

import errno
import fcntl
import hashlib
import os
import platform
import struct
import sys
from contextlib import contextmanager

AUDIT_ARCH_X86_64 = 0xC000003E
X32_SYSCALL_BIT = 0x40000000
THREAD_FLAGS = 0x10900  # CLONE_VM | CLONE_SIGHAND | CLONE_THREAD
SYS_CLONE = 56
SYS_CLONE3 = 435
RET_KILL_PROCESS = 0x80000000
RET_ERRNO = 0x50000
RET_ALLOW = 0x7FFF0000
LD_ABS_W = 0x20
JEQ_K = 0x15
JSET_K = 0x45
AND_K = 0x54
RET_K = 0x06
# Refused with EPERM. Grouped as in ADR-209 §5.4; the numbers are x86_64 syscall numbers.
DENIED = (
    # processes and namespaces
    57,  # fork
    58,  # vfork
    101,  # ptrace
    310,  # process_vm_readv
    311,  # process_vm_writev
    312,  # kcmp
    438,  # pidfd_getfd
    272,  # unshare
    308,  # setns
    # mounts
    165,  # mount
    166,  # umount2
    155,  # pivot_root
    161,  # chroot
    428,  # open_tree
    429,  # move_mount
    430,  # fsopen
    431,  # fsconfig
    432,  # fsmount
    433,  # fspick
    442,  # mount_setattr
    # network
    41,  # socket
    53,  # socketpair
    # anonymous memory files: memfd pages outside RLIMIT_AS would bypass the memory budget
    319,  # memfd_create
    # keys and kernel interfaces
    250,  # keyctl
    248,  # add_key
    249,  # request_key
    321,  # bpf
    298,  # perf_event_open
    323,  # userfaultfd
    425,  # io_uring_setup
    426,  # io_uring_enter
    427,  # io_uring_register
    # modules and system
    175,  # init_module
    313,  # finit_module
    176,  # delete_module
    246,  # kexec_load
    320,  # kexec_file_load
    169,  # reboot
    167,  # swapon
    168,  # swapoff
    163,  # acct
    164,  # settimeofday
    227,  # clock_settime
    159,  # adjtimex
    305,  # clock_adjtime
    103,  # syslog
    179,  # quotactl
    303,  # name_to_handle_at
    304,  # open_by_handle_at
    172,  # iopl
    173,  # ioperm
    154,  # modify_ldt
    153,  # vhangup
)


def instructions():
    """Return the classic BPF program as (code, jt, jf, k) tuples.

    Layout: kill a foreign architecture, refuse the x32 ABI, return ENOSYS for clone3 so
    glibc falls back to clone, allow clone only with the thread flags, refuse every denied
    number with EPERM, allow the rest.
    """
    program = [
        (LD_ABS_W, 0, 0, 4),
        (JEQ_K, 1, 0, AUDIT_ARCH_X86_64),
        (RET_K, 0, 0, RET_KILL_PROCESS),
        (LD_ABS_W, 0, 0, 0),
        (JSET_K, 0, 1, X32_SYSCALL_BIT),
        (RET_K, 0, 0, RET_ERRNO | errno.ENOSYS),
        (JEQ_K, 0, 1, SYS_CLONE3),
        (RET_K, 0, 0, RET_ERRNO | errno.ENOSYS),
    ]
    for number in DENIED:
        program += [(JEQ_K, 0, 1, number), (RET_K, 0, 0, RET_ERRNO | errno.EPERM)]
    program += [
        (JEQ_K, 1, 0, SYS_CLONE),
        (RET_K, 0, 0, RET_ALLOW),
        # clone: the low 32 bits of the first argument hold the flags.
        (LD_ABS_W, 0, 0, 16),
        (AND_K, 0, 0, THREAD_FLAGS),
        (JEQ_K, 1, 0, THREAD_FLAGS),
        (RET_K, 0, 0, RET_ERRNO | errno.EPERM),
        (RET_K, 0, 0, RET_ALLOW),
    ]
    return tuple(program)


INSTRUCTIONS = instructions()
FILTER_BYTES = b"".join(struct.pack("<HBBI", *value) for value in INSTRUCTIONS)
FILTER_SHA256 = hashlib.sha256(FILTER_BYTES).hexdigest()
REQUIRED_SEALS = (
    fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE | fcntl.F_SEAL_SEAL
)


class CodeSeccompError(RuntimeError):
    """A finite seccomp setup failure."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def supported():
    """Return whether this host can load the filter (Linux on x86_64 only)."""
    return sys.platform == "linux" and platform.machine() == "x86_64"


@contextmanager
def code_filter():
    """Own one sealed memfd holding the filter until the sandbox has started and joined."""
    if not supported():
        raise CodeSeccompError("code_seccomp_unsupported")
    descriptor = None
    try:
        try:
            descriptor = os.memfd_create(
                "code-run-policy", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING
            )
            offset = 0
            while offset < len(FILTER_BYTES):
                count = os.write(descriptor, FILTER_BYTES[offset:])
                if count <= 0:
                    raise OSError("code_filter_write_failed")
                offset += count
            os.lseek(descriptor, 0, os.SEEK_SET)
            fcntl.fcntl(descriptor, fcntl.F_ADD_SEALS, REQUIRED_SEALS)
            if fcntl.fcntl(descriptor, fcntl.F_GET_SEALS) != REQUIRED_SEALS:
                raise OSError("code_filter_seals_missing")
        except OSError:
            raise CodeSeccompError("code_seccomp_unavailable") from None
        yield descriptor
    finally:
        if descriptor is not None:
            os.close(descriptor)
