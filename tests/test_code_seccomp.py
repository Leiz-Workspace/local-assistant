"""Pin the code.run seccomp filter: bytes, deny list, layout and sealing (ADR-209 §5.4)."""

import errno
import fcntl
import os
import struct

import pytest

from src.infrastructure import code_seccomp
from src.infrastructure.code_seccomp import (
    DENIED,
    FILTER_BYTES,
    FILTER_SHA256,
    INSTRUCTIONS,
    REQUIRED_SEALS,
    CodeSeccompError,
    code_filter,
)

PINNED_SHA256 = "c89021f9ab078871a683db28ed0d2311e48e7968b1bfc83cd8b75539e502cb6c"
EXPECTED_DENIED = {
    57, 58, 101, 310, 311, 312, 438, 272, 308,
    165, 166, 155, 161, 428, 429, 430, 431, 432, 433, 442,
    41, 53,
    319,
    250, 248, 249, 321, 298, 323, 425, 426, 427,
    175, 313, 176, 246, 320, 169, 167, 168, 163, 164, 227, 159, 305, 103, 179, 303,
    304, 172, 173, 154, 153,
}  # fmt: skip


def run_filter(nr, arch=0xC000003E, arg0=0):
    """Interpret the classic BPF program over one seccomp_data record."""
    data = struct.pack("<iIQ6Q", nr, arch, 0, arg0, 0, 0, 0, 0, 0)
    accumulator, pc = 0, 0
    while True:
        code, jt, jf, k = INSTRUCTIONS[pc]
        if code == 0x20:
            accumulator = struct.unpack_from("<I", data, k)[0]
        elif code == 0x54:
            accumulator &= k
        elif code == 0x15:
            pc += jt if accumulator == k else jf
        elif code == 0x45:
            pc += jt if accumulator & k else jf
        elif code == 0x06:
            return k
        else:
            raise AssertionError(code)
        pc += 1


def test_filter_bytes_are_pinned():
    assert FILTER_SHA256 == PINNED_SHA256
    assert len(FILTER_BYTES) == 8 * len(INSTRUCTIONS) < 4096 * 8


def test_deny_list_is_exactly_the_adr_list():
    assert set(DENIED) == EXPECTED_DENIED
    assert len(DENIED) == len(EXPECTED_DENIED)


@pytest.mark.parametrize("number", sorted(EXPECTED_DENIED))
def test_denied_syscalls_get_eperm(number):
    assert run_filter(number) == 0x50000 | errno.EPERM


def test_layout_kills_foreign_arch_refuses_x32_and_clone3():
    assert run_filter(0, arch=0x40000003) == 0x80000000
    assert run_filter(0x40000000 | 1) == 0x50000 | errno.ENOSYS
    assert run_filter(435) == 0x50000 | errno.ENOSYS
    for allowed in (0, 1, 2, 59, 322, 60, 231, 9, 12):
        assert run_filter(allowed) == 0x7FFF0000


def test_clone_is_allowed_only_for_threads():
    thread = 0x10900 | 0x3D0F00  # glibc pthread_create flags include the thread triple
    assert run_filter(56, arg0=thread) == 0x7FFF0000
    assert run_filter(56, arg0=0x11) == 0x50000 | errno.EPERM  # fork-like SIGCHLD clone
    assert run_filter(56, arg0=0x4111) == 0x50000 | errno.EPERM  # vfork-like
    assert run_filter(56, arg0=0x10000000 | 0x10900) == 0x7FFF0000


@pytest.mark.skipif(not code_seccomp.supported(), reason="x86_64 Linux only")
def test_filter_memfd_is_sealed_and_closed():
    with code_filter() as descriptor:
        assert fcntl.fcntl(descriptor, fcntl.F_GET_SEALS) == REQUIRED_SEALS
        assert os.pread(descriptor, len(FILTER_BYTES) + 1, 0) == FILTER_BYTES
        assert os.lseek(descriptor, 0, os.SEEK_CUR) == 0
        with pytest.raises(PermissionError):
            os.write(descriptor, b"x")
        assert not os.get_inheritable(descriptor)
    with pytest.raises(OSError):
        os.fstat(descriptor)


def test_unsupported_platform_fails_closed(monkeypatch):
    monkeypatch.setattr(code_seccomp, "supported", lambda: False)
    with pytest.raises(CodeSeccompError) as error:
        with code_filter():
            pass
    assert error.value.code == "code_seccomp_unsupported"


def test_check_filter_is_unchanged():
    from src.infrastructure import check_seccomp

    assert (
        check_seccomp.FILTER_SHA256 != FILTER_SHA256
        and len(check_seccomp.INSTRUCTIONS) == 20
    )
