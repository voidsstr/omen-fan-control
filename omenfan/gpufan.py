"""NVIDIA GPU fans through NVML (libnvidia-ml, part of the driver). Pure ctypes.

Reading works for any user; changing a fan needs root. No X server or Coolbits.
"""

import ctypes as C


class GpuFanError(Exception):
    pass


class Nvml:
    def __init__(self, lib=None):
        try:
            self.n = lib or C.CDLL("libnvidia-ml.so.1")
            self.n.nvmlErrorString.restype = C.c_char_p
        except (OSError, AttributeError) as e:
            raise GpuFanError(f"NVML not available: {e}") from e
        self._call("nvmlInit_v2")

    def _call(self, name, *args):
        fn = getattr(self.n, name, None)
        if fn is None:
            raise GpuFanError(f"this driver has no {name}")
        rc = fn(*args)
        if rc:
            raise GpuFanError(f"{name}: {self.n.nvmlErrorString(rc).decode()}")

    def _uint(self, name, *args):
        value = C.c_uint()
        self._call(name, *args, C.byref(value))
        return value.value

    def _text(self, name, dev):
        buf = C.create_string_buffer(96)
        self._call(name, dev, buf, C.c_uint(96))
        return buf.value.decode()

    def close(self):
        try:
            self._call("nvmlShutdown")
        except GpuFanError:
            pass

    def gpus(self):
        """All GPUs with controllable fans, as GpuFans."""
        found = []
        for i in range(self._uint("nvmlDeviceGetCount_v2")):
            dev = C.c_void_p()
            self._call("nvmlDeviceGetHandleByIndex_v2", C.c_uint(i), C.byref(dev))
            try:
                count = self._uint("nvmlDeviceGetNumFans", dev)
                lo, hi = C.c_uint(), C.c_uint()
                self._call("nvmlDeviceGetMinMaxFanSpeed", dev, C.byref(lo), C.byref(hi))
            except GpuFanError:
                continue        # passively cooled, or a driver without fan control
            if count:
                name = self._text("nvmlDeviceGetName", dev)
                for word in ("NVIDIA ", "GeForce "):
                    name = name.replace(word, "")
                found.append(GpuFans(self, dev, i, name, self._text("nvmlDeviceGetUUID", dev),
                                     count, lo.value, hi.value))
        return found


class GpuFans:
    """All the fans of one GPU, driven together."""

    def __init__(self, nvml, dev, index, name, uuid, count, lo, hi):
        self.nvml, self.dev, self.index, self.name, self.uuid = nvml, dev, index, name, uuid
        self.count, self.lo, self.hi = count, lo, hi

    def status(self):
        u, fans = self.nvml._uint, [C.c_uint(i) for i in range(self.count)]
        return {
            "pct": max(u("nvmlDeviceGetFanSpeed_v2", self.dev, f) for f in fans),
            "targets": [u("nvmlDeviceGetTargetFanSpeed", self.dev, f) for f in fans],
            "manual": [bool(u("nvmlDeviceGetFanControlPolicy_v2", self.dev, f)) for f in fans],
            "temp": u("nvmlDeviceGetTemperature", self.dev, C.c_uint(0)),
        }

    def clamp(self, pct):
        return max(self.lo, min(self.hi, pct))

    def set_manual(self, pct):
        for i in range(self.count):
            self.nvml._call("nvmlDeviceSetFanSpeed_v2", self.dev, C.c_uint(i),
                            C.c_uint(self.clamp(pct)))

    def set_auto(self):
        for i in range(self.count):
            self.nvml._call("nvmlDeviceSetDefaultFanSpeed_v2", self.dev, C.c_uint(i))
