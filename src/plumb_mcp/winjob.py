"""Windows Job Object over ctypes: kill-on-close, per-process commit cap, accounting (PLAN 3.4 step 2).

Written from what scripts/doctor.py proved in SP5/SP9. Jobs nest (Windows 8+): a process that already sits in
an outer job (the Phase 5 bench driver's accounting job) can be assigned to a new, empty job, which then becomes
a child of the outer one. The outer job's accounting includes the nested job's processes, closing the inner
job kills only its own processes, and closing the outer job kills everything below it.
"""
import ctypes
from ctypes import wintypes

_KILL_ON_JOB_CLOSE = 0x2000
_LIMIT_PROCESS_MEMORY = 0x100
_EXTENDED_LIMIT_INFORMATION = 9
_BASIC_AND_IO_ACCOUNTING_INFORMATION = 8


class _IO(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in
                ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes", "OtherBytes")]


class _BasicLimit(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _ExtLimit(ctypes.Structure):
    _fields_ = [("Basic", _BasicLimit), ("Io", _IO), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _Accounting(ctypes.Structure):
    _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                ("PeriodUser", ctypes.c_int64), ("PeriodKernel", ctypes.c_int64), ("PageFaults", wintypes.DWORD),
                ("TotalProcesses", wintypes.DWORD), ("ActiveProcesses", wintypes.DWORD),
                ("TerminatedProcesses", wintypes.DWORD)]


class _AccountingIO(ctypes.Structure):
    _fields_ = [("Basic", _Accounting), ("Io", _IO)]


def _k32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                            ctypes.c_void_p]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


class Job:
    """mem_mb caps each process's commit charge (not RSS); None means no cap. Kill-on-close is always set."""

    def __init__(self, mem_mb=None):
        self._k = _k32()
        self.mem_mb = mem_mb
        self.handle = self._k.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        info = _ExtLimit()
        info.Basic.LimitFlags = _KILL_ON_JOB_CLOSE | (_LIMIT_PROCESS_MEMORY if mem_mb else 0)
        info.ProcessMemoryLimit = int(mem_mb or 0) * 2**20
        self._check(self._k.SetInformationJobObject(self.handle, _EXTENDED_LIMIT_INFORMATION,
                                                    ctypes.byref(info), ctypes.sizeof(info)))

    def _check(self, ok):
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())

    def assign(self, popen):
        """Assign a subprocess.Popen. Its later children inherit the job."""
        self._check(self._k.AssignProcessToJobObject(self.handle, int(popen._handle)))

    def stats(self):
        ext, acc = _ExtLimit(), _AccountingIO()
        self._check(self._k.QueryInformationJobObject(self.handle, _EXTENDED_LIMIT_INFORMATION,
                                                      ctypes.byref(ext), ctypes.sizeof(ext), None))
        self._check(self._k.QueryInformationJobObject(self.handle, _BASIC_AND_IO_ACCOUNTING_INFORMATION,
                                                      ctypes.byref(acc), ctypes.sizeof(acc), None))
        return {"peak_process_commit_mb": round(ext.PeakProcessMemoryUsed / 2**20, 1),
                "peak_job_commit_mb": round(ext.PeakJobMemoryUsed / 2**20, 1),
                "cpu_user_s": acc.Basic.TotalUserTime / 1e7, "cpu_kernel_s": acc.Basic.TotalKernelTime / 1e7,
                "io_read_bytes": acc.Io.ReadBytes, "io_write_bytes": acc.Io.WriteBytes,
                "processes_total": acc.Basic.TotalProcesses, "processes_active": acc.Basic.ActiveProcesses}

    def close(self):
        """Closing the last handle kills every process in the job (and in jobs nested under it)."""
        if self.handle:
            self._k.CloseHandle(self.handle)
            self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
