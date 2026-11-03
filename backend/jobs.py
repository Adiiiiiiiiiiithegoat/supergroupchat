"""Windows Job Objects: every process of a run (agent turns, whatever they leave behind, services) goes in the run's
job. Terminating the job kills them all, even orphans `taskkill /T` can no longer reach because their parent died,
and KILL_ON_JOB_CLOSE means nothing outlives the backend if it crashes."""
import ctypes
from ctypes import wintypes

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateJobObjectW.restype = wintypes.HANDLE
k32.OpenProcess.restype = wintypes.HANDLE
k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
k32.CloseHandle.argtypes = [wintypes.HANDLE]


class _Basic(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _Extended(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


KILL_ON_JOB_CLOSE, EXTENDED_LIMIT_INFO = 0x2000, 9
PROCESS_SET_QUOTA, PROCESS_TERMINATE = 0x0100, 0x0001
_jobs: dict[int, int] = {}  # run_id -> job handle


def assign(run_id, pid):
    """Put a process in the run's job (created on first use). Children it starts later join automatically.
    ponytail: assigned just after spawn, so a child started in those microseconds could escape; Stop's taskkill /T
    still covers it while its parent lives."""
    job = _jobs.get(run_id)
    if not job:
        job = k32.CreateJobObjectW(None, None)
        info = _Extended()
        info.BasicLimitInformation.LimitFlags = KILL_ON_JOB_CLOSE
        k32.SetInformationJobObject(job, EXTENDED_LIMIT_INFO, ctypes.byref(info), ctypes.sizeof(info))
        _jobs[run_id] = job
    h = k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, pid)
    if not h:
        return False  # already gone
    try:
        return bool(k32.AssignProcessToJobObject(job, h))
    finally:
        k32.CloseHandle(h)


def kill(run_id):
    """Kill every process in the run's job."""
    job = _jobs.pop(run_id, None)
    if job:
        k32.TerminateJobObject(job, 1)
        k32.CloseHandle(job)


if __name__ == "__main__":
    import subprocess
    import time
    # an orphan: cmd starts a detached-from-parent ping, then cmd exits; the job must still kill the ping
    p = subprocess.Popen('cmd /c start "" /b ping -n 30 127.0.0.1 >nul', shell=False)
    assert assign(99, p.pid)
    p.wait()
    time.sleep(0.5)
    count = lambda: subprocess.run('tasklist /FI "IMAGENAME eq PING.EXE" /NH', capture_output=True, text=True).stdout.count("PING.EXE")
    before = count()
    assert before >= 1, "orphan ping didn't start"
    kill(99)
    time.sleep(0.5)
    assert count() == before - 1, (before, count())
    print("ok")
