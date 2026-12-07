"""Run a private LibreOffice CLI process tree for a portable document preview."""
import ctypes as ct
from ctypes import wintypes as wt
import math
import os
import subprocess
import time


class _BasicLimits(ct.Structure):
    _fields_ = [('process_time', ct.c_int64), ('job_time', ct.c_int64), ('flags', wt.DWORD),
                ('working_set_min', ct.c_size_t), ('working_set_max', ct.c_size_t),
                ('active_limit', wt.DWORD), ('affinity', ct.c_size_t),
                ('priority', wt.DWORD), ('scheduling', wt.DWORD)]


class _ExtendedLimits(ct.Structure):
    _fields_ = [('basic', _BasicLimits), ('io_counters', ct.c_uint64 * 6),
                ('memory_limits', ct.c_size_t * 4)]


class _Accounting(ct.Structure):
    _fields_ = [('cpu_times', ct.c_int64 * 4), ('page_faults', wt.DWORD),
                ('total', wt.DWORD), ('active', wt.DWORD), ('terminated', wt.DWORD)]


class _StartupInfo(ct.Structure):
    _fields_ = [('cb', wt.DWORD), ('reserved', wt.LPWSTR), ('desktop', wt.LPWSTR),
                ('title', wt.LPWSTR), ('position_size_flags', wt.DWORD * 8),
                ('show', wt.WORD), ('reserved2_size', wt.WORD),
                ('reserved2', ct.c_void_p), ('stdin', wt.HANDLE),
                ('stdout', wt.HANDLE), ('stderr', wt.HANDLE)]


class _StartupInfoEx(ct.Structure):
    _fields_ = [('base', _StartupInfo), ('attributes', ct.c_void_p)]


class _ProcessInfo(ct.Structure):
    _fields_ = [('process', wt.HANDLE), ('thread', wt.HANDLE),
                ('pid', wt.DWORD), ('tid', wt.DWORD)]


def run_office(command, timeout=90):
    """Wait for the new conversion and all of its descendants, or stop the isolated job."""
    if os.name != 'nt':
        subprocess.run(command, timeout=timeout, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    ptr = ct.c_void_p
    def api(name, result, *params):
        fn = getattr(kernel,name)
        fn.restype, fn.argtypes = result, params
        return fn
    def check(ok):
        if not ok:
            raise ct.WinError(ct.get_last_error())

    create_job = api('CreateJobObjectW', wt.HANDLE, ptr, wt.LPCWSTR)
    set_job = api('SetInformationJobObject', wt.BOOL, wt.HANDLE, ct.c_int, ptr, wt.DWORD)
    query_job = api('QueryInformationJobObject', wt.BOOL, wt.HANDLE, ct.c_int, ptr, wt.DWORD, ptr)
    init = api('InitializeProcThreadAttributeList', wt.BOOL, ptr, wt.DWORD, wt.DWORD, ptr)
    update = api('UpdateProcThreadAttribute', wt.BOOL, ptr, wt.DWORD, ct.c_size_t, ptr, ct.c_size_t, ptr, ptr)
    free = api('DeleteProcThreadAttributeList', None, ptr)
    create = api('CreateProcessW', wt.BOOL, wt.LPCWSTR, wt.LPWSTR, ptr, ptr, wt.BOOL,
                 wt.DWORD, ptr, wt.LPCWSTR, ptr, ptr)
    close = api('CloseHandle', wt.BOOL, wt.HANDLE)
    wait = api('WaitForSingleObject', wt.DWORD, wt.HANDLE, wt.DWORD)
    exit_code = api('GetExitCodeProcess', wt.BOOL, wt.HANDLE, ptr)

    job = wt.HANDLE(create_job(None, None))
    check(job)
    process = _ProcessInfo()
    attributes = None
    try:
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        check(set_job(job, 9, ct.byref(limits), ct.sizeof(limits)))
        count = ct.c_size_t()
        init(None, 1, 0, ct.byref(count))
        check(count.value)
        buf = ct.create_string_buffer(count.value)
        check(init(buf, 1, 0, ct.byref(count)))
        attributes = buf
        # Set JOB_LIST at process creation so cancellation cannot strand an unassigned child.
        check(update(buf, 0, 0x2000D, ct.byref(job), ct.sizeof(job), None, None))
        startup = _StartupInfoEx()
        startup.base.cb = ct.sizeof(startup)
        startup.attributes = ct.cast(buf, ptr)
        args = [os.fspath(a) for a in command]
        cmdline = ct.create_unicode_buffer(subprocess.list2cmdline(args))
        flags = subprocess.CREATE_NO_WINDOW | 0x80000  # EXTENDED_STARTUPINFO_PRESENT
        check(create(args[0], cmdline, None, None, False, flags, None, None,
                     ct.byref(startup), ct.byref(process)))
        close(process.thread)
        deadline = time.monotonic() + timeout
        state = wait(process.process, int(math.ceil(timeout * 1000)))
        if state == 258:  # WAIT_TIMEOUT
            raise subprocess.TimeoutExpired(args, timeout)
        check(state == 0)
        status = wt.DWORD()
        check(exit_code(process.process, ct.byref(status)))
        if status.value:
            raise subprocess.CalledProcessError(status.value, args)
        # A launcher can exit before its private soffice.bin has finished the PDF.
        info = _Accounting()
        while True:
            check(query_job(job, 1, ct.byref(info), ct.sizeof(info), None))
            if info.active == 0:
                break
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(args, timeout)
            time.sleep(.025)
    finally:
        # No inherited job handle: abrupt renderer termination also closes the last handle.
        close(job)
        if process.process:
            wait(process.process, 1500)
            close(process.process)
        if attributes is not None:
            free(attributes)
