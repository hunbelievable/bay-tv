"""Where each DXGI output sits on the desktop, so the screen GSPro's window is on can be
matched to ffmpeg's ddagrab output index.

ddagrab's output_idx counts the outputs of adapter 0 in DXGI's enumeration order (the
order IDXGIAdapter::EnumOutputs gives). That order is not the monitor order Windows shows,
and two screens can share a size, so the index is found by position: the output whose
desktop rectangle holds the centre of GSPro's window.

Standard library only (ctypes). Reads COM interfaces through their vtables:
IDXGIFactory1::EnumAdapters1 = 12, IDXGIAdapter::EnumOutputs = 7,
IDXGIOutput::GetDesc = 7, IUnknown::Release = 2.
"""
import ctypes
import ctypes.wintypes as wt

_dxgi = ctypes.WinDLL("dxgi")

DXGI_ERROR_NOT_FOUND = -2005270526          # 0x887A0002 as a signed HRESULT

_IID_IDXGIFactory1 = (
    ctypes.c_ubyte * 16
)(0x78, 0xAE, 0x0A, 0x77,   # 770aae78-f26f-4dba-a829-253c83d1b387 (little-endian Data1..Data3)
  0x6F, 0xF2, 0xBA, 0x4D,
  0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87)


class _OutputDesc(ctypes.Structure):
    _fields_ = [("DeviceName", ctypes.c_wchar * 32),
                ("DesktopCoordinates", wt.RECT),
                ("AttachedToDesktop", wt.BOOL),
                ("Rotation", ctypes.c_int),
                ("Monitor", ctypes.c_void_p)]


def _method(obj, index, *argtypes):
    """Call vtable slot `index` of the COM object at address obj (HRESULT-returning)."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    fn = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtable[index])
    return fn


def _release(obj):
    if obj.value:
        _method(obj, 2)(obj)


def outputs():
    """Adapter 0's outputs in ddagrab's order: a list of dicts {index, left, top, width,
    height, attached, device}, in physical pixels (the process must be DPI-aware, see
    gspro_window.dpi_aware). Raises OSError when DXGI cannot be read."""
    factory = ctypes.c_void_p()
    hr = _dxgi.CreateDXGIFactory1(ctypes.byref(_IID_IDXGIFactory1), ctypes.byref(factory))
    if hr != 0:
        raise OSError("CreateDXGIFactory1 failed: 0x%08X" % (hr & 0xFFFFFFFF))
    found = []
    try:
        adapter = ctypes.c_void_p()
        hr = _method(factory, 12, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))(
            factory, 0, ctypes.byref(adapter))
        if hr != 0:
            raise OSError("EnumAdapters1(0) failed: 0x%08X" % (hr & 0xFFFFFFFF))
        try:
            i = 0
            while True:
                output = ctypes.c_void_p()
                hr = _method(adapter, 7, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))(
                    adapter, i, ctypes.byref(output))
                if hr == DXGI_ERROR_NOT_FOUND:
                    break
                if hr != 0:
                    raise OSError("EnumOutputs(%d) failed: 0x%08X" % (i, hr & 0xFFFFFFFF))
                try:
                    desc = _OutputDesc()
                    hr = _method(output, 7, ctypes.POINTER(_OutputDesc))(output, ctypes.byref(desc))
                    if hr != 0:
                        raise OSError("GetDesc(%d) failed: 0x%08X" % (i, hr & 0xFFFFFFFF))
                    r = desc.DesktopCoordinates
                    found.append({"index": i, "left": r.left, "top": r.top,
                                  "width": r.right - r.left, "height": r.bottom - r.top,
                                  "attached": bool(desc.AttachedToDesktop),
                                  "device": desc.DeviceName})
                finally:
                    _release(output)
                i += 1
        finally:
            _release(adapter)
    finally:
        _release(factory)
    return found


def output_holding(found, rect):
    """Index of the one attached output whose desktop area holds the centre of rect (a window
    rect in the same physical pixels as `found`), or None when no output or more than one
    holds it. rect: {left, top, width, height}."""
    cx = rect["left"] + rect["width"] // 2
    cy = rect["top"] + rect["height"] // 2
    hits = [o for o in found
            if o["attached"]
            and o["left"] <= cx < o["left"] + o["width"]
            and o["top"] <= cy < o["top"] + o["height"]]
    return hits[0]["index"] if len(hits) == 1 else None
