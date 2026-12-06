"""NVIDIA GPU detection without torch (the core app never imports torch).

Primary: DXGI adapter enumeration via ctypes (vendor id 0x10DE = NVIDIA). Fallback: nvidia-smi present.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
from dataclasses import dataclass

log = logging.getLogger("atlasmusic.backend.runtime.gpu")

NVIDIA_VENDOR_ID = 0x10DE
_DXGI_ERROR_NOT_FOUND = 0x887A0002
_IID_IDXGIFactory1 = "770aae78-f26f-4dba-a829-253c83d1b387"


@dataclass
class Adapter:
    name: str
    vendor_id: int
    vram_mib: int
    software: bool


def dxgi_adapters() -> list[Adapter]:
    """All DXGI adapters (empty list if DXGI is unavailable)."""
    if sys.platform != "win32":
        return []
    import ctypes
    import uuid
    from ctypes import POINTER, WINFUNCTYPE, byref, c_long, c_size_t, c_uint, c_void_p, c_wchar

    class LUID(ctypes.Structure):
        _fields_ = [("LowPart", ctypes.c_ulong), ("HighPart", c_long)]

    class DESC1(ctypes.Structure):
        _fields_ = [("Description", c_wchar * 128), ("VendorId", c_uint), ("DeviceId", c_uint),
                    ("SubSysId", c_uint), ("Revision", c_uint), ("DedicatedVideoMemory", c_size_t),
                    ("DedicatedSystemMemory", c_size_t), ("SharedSystemMemory", c_size_t),
                    ("AdapterLuid", LUID), ("Flags", c_uint)]

    def method(obj, index, *argtypes):
        vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
        return WINFUNCTYPE(c_long, c_void_p, *argtypes)(vtbl[index])

    out: list[Adapter] = []
    try:
        dxgi = ctypes.windll.dxgi
        iid = (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(_IID_IDXGIFactory1).bytes_le)
        factory = c_void_p()
        if dxgi.CreateDXGIFactory1(byref(iid), byref(factory)) != 0 or not factory:
            return out
        try:
            i = 0
            while i < 16:
                adapter = c_void_p()
                hr = method(factory, 12, c_uint, POINTER(c_void_p))(factory, i, byref(adapter))  # EnumAdapters1
                if hr != 0 or not adapter:
                    break
                try:
                    d = DESC1()
                    if method(adapter, 10, POINTER(DESC1))(adapter, byref(d)) == 0:  # GetDesc1
                        out.append(Adapter(d.Description, int(d.VendorId), int(d.DedicatedVideoMemory // 2 ** 20),
                                           bool(d.Flags & 2)))
                finally:
                    method(adapter, 2)(adapter)  # Release
                i += 1
        finally:
            method(factory, 2)(factory)
    except Exception as e:
        log.debug("DXGI enumeration failed: %s", type(e).__name__)
    return out


def _nvidia_smi_present() -> bool:
    if shutil.which("nvidia-smi"):
        return True
    sysroot = os.environ.get("SystemRoot", r"C:\Windows")
    return os.path.isfile(os.path.join(sysroot, "System32", "nvidia-smi.exe"))


def detect_nvidia() -> Adapter | None:
    """The first NVIDIA hardware adapter, or a placeholder if only nvidia-smi is found; None otherwise."""
    for a in dxgi_adapters():
        if a.vendor_id == NVIDIA_VENDOR_ID and not a.software:
            return a
    if _nvidia_smi_present():
        return Adapter("NVIDIA GPU (nvidia-smi)", NVIDIA_VENDOR_ID, 0, False)
    return None
