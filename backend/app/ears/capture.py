"""Capturing the sound of ONE program, with Windows' documented process-loopback API (ActivateAudioInterfaceAsync on the virtual device
"VAD\\Process_Loopback", Windows 10 build 20348 or later), written with ctypes: nothing to install and no native add-on for Smart App Control to
block. Only the audio the target program (and the programs it started) plays is captured: nothing else on the PC, and no microphone.

It records 48 kHz 16-bit stereo (a format the API always accepts), turns it into 16 kHz mono as it arrives (every three frames are averaged:
plenty for speech) and keeps the last ``MAX_SECONDS`` seconds. ``take()`` hands over what has come in since the last call.
"""
from __future__ import annotations

import io
import sys
import threading
import uuid
import wave
from array import array
from typing import Any

MAX_SECONDS = 40
RATE = 16_000
VT_BLOB = 65
LOOPBACK_FLAGS = 0x00020000 | 0x80000000 | 0x08000000 | 0x00040000  # LOOPBACK | AUTOCONVERTPCM | SRC_DEFAULT_QUALITY | EVENTCALLBACK
E_NOINTERFACE = -2147467262


class AudioError(Exception):
    """The sound could not be captured; the message is safe to show in the panel."""


def wav_bytes(pcm: bytes, rate: int = RATE) -> bytes:
    """A mono 16-bit WAV file of these samples."""
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return out.getvalue()


def loudness(pcm: bytes) -> float:
    """Root-mean-square level of mono 16-bit samples, 0 (silence) to 32768 (as loud as it gets). Every fourth sample is enough."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    picked = samples[::4]
    if not picked:
        return 0.0
    return (sum(s * s for s in picked) / len(picked)) ** 0.5


def to_16k_mono(raw: bytes, carry: array) -> tuple[bytes, array]:
    """48 kHz stereo 16-bit frames -> 16 kHz mono (three frames averaged). ``carry`` is the (up to two) frames left over from the last call."""
    samples = array("h")
    samples.frombytes(raw[: len(raw) // 4 * 4])
    stereo = carry + samples
    frames = len(stereo) // 2
    usable = frames // 3 * 3
    left, right = stereo[0:usable * 2:2], stereo[1:usable * 2:2]
    mono = array("h", [(left[i] + right[i] + left[i + 1] + right[i + 1] + left[i + 2] + right[i + 2]) // 6 for i in range(0, usable, 3)])
    return mono.tobytes(), stereo[usable * 2:]


class ProcessAudioCapture:
    """Records what the program with this process id plays. ``start()`` raises AudioError if Windows will not do it."""

    def __init__(self, pid: int) -> None:
        self.pid = int(pid)
        self._lock = threading.Lock()
        self._pcm = bytearray()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._error: str | None = None
        self._thread: threading.Thread | None = None
        self.packets = 0
        self.silent_packets = 0  # packets Windows flagged as silent (the program was playing nothing)

    # ------------------------------------------------------------------ public
    def start(self, timeout: float = 8.0) -> None:
        if sys.platform != "win32":
            raise AudioError("listening only works on Windows")
        self._thread = threading.Thread(target=self._run, name=f"ears-{self.pid}", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            self.stop()
            raise AudioError("Windows did not start the audio capture in time")
        if self._error:
            self.stop()
            raise AudioError(self._error)

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3.0)

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def take(self, max_seconds: float = 30.0) -> bytes:
        """The audio that arrived since the last call, at most the newest ``max_seconds`` of it."""
        with self._lock:
            data = bytes(self._pcm)
            self._pcm.clear()
        keep = int(max_seconds * RATE) * 2
        return data[-keep:] if len(data) > keep else data

    # ------------------------------------------------------------------ the capture thread (all COM calls happen here)
    def _run(self) -> None:
        import ctypes
        from ctypes import POINTER, Structure, WINFUNCTYPE, byref, c_int, c_int64, c_long, c_uint32, c_uint64, c_ulong, c_ushort, c_void_p, c_wchar_p

        ole32, kernel32, mmdevapi = ctypes.windll.ole32, ctypes.windll.kernel32, ctypes.windll.mmdevapi
        initialised = False
        client = capture = event = 0
        started = False

        def call(obj: int, index: int, restype: Any, argtypes: list[Any], *args: Any) -> Any:
            """Call method number ``index`` of the COM object at address ``obj``."""
            vtable = ctypes.cast(c_void_p(obj), POINTER(POINTER(c_void_p)))[0]
            return WINFUNCTYPE(restype, c_void_p, *argtypes)(vtable[index])(c_void_p(obj), *args)

        try:
            hr = ole32.CoInitializeEx(None, 0)  # this thread joins the multi-threaded apartment
            initialised = hr in (0, 1)

            class GUID(Structure):
                _fields_ = [("bytes", ctypes.c_ubyte * 16)]

            def guid(text: str) -> Any:
                return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)

            iid_client = guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2")
            iid_capture = guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317")
            known = [bytes(guid(g).bytes) for g in ("00000000-0000-0000-C000-000000000046", "41D949AB-9862-444A-80F6-C261334DA5EB",
                                                    "94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90")]  # IUnknown, the completion handler, IAgileObject

            # --- the completion handler (a COM object made of four callbacks)
            done = threading.Event()
            box: dict[str, int] = {}
            holder: dict[str, Any] = {}

            def query_interface(this: Any, iid: Any, out: Any) -> int:
                if bytes(iid.contents.bytes) in known:
                    out[0] = holder["iface"]
                    return 0
                out[0] = None
                return E_NOINTERFACE

            def add_ref(this: Any) -> int:
                return 1

            def completed(this: Any, operation: Any) -> int:
                call(operation, 1, c_ulong, [])  # AddRef: the result is read after this callback returns
                box["op"] = operation
                done.set()
                return 0

            callbacks = [WINFUNCTYPE(c_long, c_void_p, POINTER(GUID), POINTER(c_void_p))(query_interface), WINFUNCTYPE(c_ulong, c_void_p)(add_ref),
                         WINFUNCTYPE(c_ulong, c_void_p)(add_ref), WINFUNCTYPE(c_long, c_void_p, c_void_p)(completed)]
            vtable = (c_void_p * 4)(*[ctypes.cast(cb, c_void_p).value for cb in callbacks])
            obj = c_void_p(ctypes.addressof(vtable))  # a COM object is a pointer to its table of functions
            holder["iface"] = ctypes.addressof(obj)

            class Params(Structure):
                _fields_ = [("activation_type", c_int), ("process_id", c_ulong), ("mode", c_int)]

            class Blob(Structure):
                _fields_ = [("size", c_ulong), ("data", c_void_p)]

            class PropVariant(Structure):
                _fields_ = [("vt", c_ushort), ("r1", c_ushort), ("r2", c_ushort), ("r3", c_ushort), ("blob", Blob)]

            params = Params(1, self.pid, 0)  # PROCESS_LOOPBACK, include this process and the ones it started
            variant = PropVariant(VT_BLOB, 0, 0, 0, Blob(ctypes.sizeof(params), ctypes.addressof(params)))
            operation = c_void_p()
            mmdevapi.ActivateAudioInterfaceAsync.restype = c_long
            hr = mmdevapi.ActivateAudioInterfaceAsync(c_wchar_p("VAD\\Process_Loopback"), byref(iid_client), byref(variant), ctypes.c_void_p(holder["iface"]),
                                                      byref(operation))
            if hr != 0:
                raise AudioError(f"Windows refused the audio capture (0x{hr & 0xFFFFFFFF:08X}); it needs Windows 10 build 20348 or later")
            if not done.wait(8.0):
                raise AudioError("Windows did not answer the audio capture request")
            result, unknown = c_long(), c_void_p()
            call(box["op"], 3, c_long, [POINTER(c_long), POINTER(c_void_p)], byref(result), byref(unknown))
            call(box["op"], 2, c_ulong, [])
            if result.value != 0 or not unknown.value:
                raise AudioError(f"that program's sound could not be opened (0x{result.value & 0xFFFFFFFF:08X}): is it still running?")
            client = unknown.value

            class WaveFormat(Structure):
                _pack_ = 1
                _fields_ = [("tag", c_ushort), ("channels", c_ushort), ("rate", c_ulong), ("bytes_per_s", c_ulong), ("align", c_ushort),
                            ("bits", c_ushort), ("extra", c_ushort)]

            fmt = WaveFormat(1, 2, 48000, 48000 * 4, 4, 16, 0)
            hr = call(client, 3, c_long, [c_int, c_ulong, c_int64, c_int64, c_void_p, c_void_p], 0, LOOPBACK_FLAGS, 2_000_000, 0, ctypes.addressof(fmt), None)
            if hr != 0:
                raise AudioError(f"the audio capture could not be set up (0x{hr & 0xFFFFFFFF:08X})")
            event = kernel32.CreateEventW(None, False, False, None)
            call(client, 13, c_long, [c_void_p], event)  # SetEventHandle
            got = c_void_p()
            hr = call(client, 14, c_long, [POINTER(GUID), POINTER(c_void_p)], byref(iid_capture), byref(got))  # GetService
            if hr != 0 or not got.value:
                raise AudioError(f"the audio capture could not be read (0x{hr & 0xFFFFFFFF:08X})")
            capture = got.value
            if call(client, 10, c_long, []) != 0:  # Start
                raise AudioError("the audio capture would not start")
            started = True
            self._ready.set()

            carry = array("h")
            while not self._stop.is_set():
                kernel32.WaitForSingleObject(event, 100)
                while not self._stop.is_set():
                    size = c_uint32()
                    if call(capture, 5, c_long, [POINTER(c_uint32)], byref(size)) != 0 or size.value == 0:
                        break
                    data, frames, flags = c_void_p(), c_uint32(), c_ulong()
                    if call(capture, 3, c_long, [POINTER(c_void_p), POINTER(c_uint32), POINTER(c_ulong), POINTER(c_uint64), POINTER(c_uint64)],
                            byref(data), byref(frames), byref(flags), None, None) != 0:
                        break
                    self.silent_packets += 1 if flags.value & 0x2 else 0
                    raw = bytes(frames.value * 4) if flags.value & 0x2 else ctypes.string_at(data.value, frames.value * 4)  # 0x2 = silent
                    call(capture, 4, c_long, [c_uint32], frames.value)  # ReleaseBuffer
                    pcm, carry = to_16k_mono(raw, carry)
                    self.packets += 1
                    with self._lock:
                        self._pcm += pcm
                        del self._pcm[: max(0, len(self._pcm) - MAX_SECONDS * RATE * 2)]
        except AudioError as exc:
            self._error = str(exc)
        except Exception as exc:  # noqa: BLE001 - nothing here may take the bot down: it is reported as the reason listening does not work
            self._error = f"the audio capture failed ({exc.__class__.__name__}: {str(exc)[:80]})"
        finally:
            # Stop and release everything BEFORE the apartment goes away: leaving them to Windows crashed the process at exit.
            try:
                if started:
                    call(client, 11, c_long, [])  # Stop
                if capture:
                    call(capture, 2, c_ulong, [])  # Release
                if client:
                    call(client, 2, c_ulong, [])
                if event:
                    kernel32.CloseHandle(event)
            except Exception:  # noqa: BLE001 - cleaning up must never raise
                pass
            self._ready.set()
            if initialised:
                ole32.CoUninitialize()
