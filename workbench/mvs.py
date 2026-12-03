"""Small binding to Hikrobot's locally installed MvCameraControl C SDK."""

from __future__ import annotations

import ctypes as C
import logging
import os
import platform
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtGui import QImage

MODEL_PREFIX = "MV-"
VIDEO_FPS = 30
USB_DEVICE = 4  # MV_USB_DEVICE
MONO8 = 0x01080001  # PixelType_Gvsp_Mono8
BAYER_GR8 = 0x01080008  # PixelType_Gvsp_BayerGR8
BAYER_RG8 = 0x01080009  # PixelType_Gvsp_BayerRG8
BAYER_GB8 = 0x0108000A  # PixelType_Gvsp_BayerGB8
BAYER_BG8 = 0x0108000B  # PixelType_Gvsp_BayerBG8
RGB8_PACKED = 0x02180014  # PixelType_Gvsp_RGB8_Packed
BGR8_PACKED = 0x02180015  # PixelType_Gvsp_BGR8_Packed
PREFERRED_PIXEL_FORMATS = (
    RGB8_PACKED,
    BGR8_PACKED,
    BAYER_RG8,
    BAYER_GB8,
    BAYER_GR8,
    BAYER_BG8,
    MONO8,
)
NO_DATA = 0x80000007  # MV_E_NODATA
USB_DRIVER_ERROR = 0x80000305  # MV_E_USB_DRIVER
DOWNLOAD_URL = "https://www.hikrobotics.com/cn/machinevision/service/download/"
# The macOS header combines -1 with unsigned custom pixel values.
# Clang uses an 8-byte enum for that range. The Windows enum is 4 bytes.
PIXEL_TYPE = C.c_uint64 if sys.platform == "darwin" else C.c_uint32

_custom_library_path = ""


class MvsError(RuntimeError):
    def __init__(self, message, code=0):
        self.code = code
        super().__init__(f"{message}（MVS 0x{code:08X}）" if code else message)


@dataclass(frozen=True)
class MvsDevice:
    model: str
    serial: str

    def id(self):
        return b"mvs:usb:" + self.serial.encode("utf-8")

    def description(self):
        return f"海康 {self.model} · {self.serial}"


@dataclass(frozen=True)
class FloatControl:
    value: float | None = None
    writable: bool = False
    minimum: float = 0.0
    maximum: float = 0.0

    def clamp(self, value):
        return min(self.maximum, max(self.minimum, value))


@dataclass(frozen=True)
class CameraSettings:
    exposure: FloatControl = FloatControl()
    gain: FloatControl = FloatControl()
    gamma_enabled: bool | None = None
    candling: bool = False

    @property
    def supports_candling(self):
        return self.exposure.writable and self.gain.writable


@dataclass(frozen=True)
class SettingsChange:
    exposure_us: float | None = None
    gain_db: float | None = None
    candling: bool | None = None


# Layouts from the MVS 4.x CameraParams.h. We read only the USB member of
# MV_CC_DEVICE_INFO and pass its original, SDK-owned address to CreateHandle.
class UsbDeviceInfo(C.Structure):
    _fields_ = [
        ("endpoints", C.c_ubyte * 4),
        ("vendor_id", C.c_uint16),
        ("product_id", C.c_uint16),
        ("device_number", C.c_uint32),
        ("guid", C.c_char * 64),
        ("vendor", C.c_char * 64),
        ("model", C.c_char * 64),
        ("family", C.c_char * 64),
        ("version", C.c_char * 64),
        ("manufacturer", C.c_char * 64),
        ("serial", C.c_char * 64),
        ("user_name", C.c_char * 64),
        ("usb_version", C.c_uint32),
        ("address", C.c_uint32),
        ("reserved", C.c_uint32 * 2),
    ]


class UsbDeviceEntry(C.Structure):
    _fields_ = [
        ("major", C.c_uint16),
        ("minor", C.c_uint16),
        ("mac", C.c_uint32 * 2),
        ("transport", C.c_uint32),
        ("device_type_and_reserved", C.c_uint32 * 4),
        ("usb", UsbDeviceInfo),
    ]


class DeviceList(C.Structure):
    _fields_ = [("count", C.c_uint32), ("entries", C.c_void_p * 256)]


class FrameInfo(C.Structure):
    _fields_ = [
        ("width", C.c_uint16),
        ("height", C.c_uint16),
        ("pixel_type", PIXEL_TYPE),
        ("frame_number", C.c_uint32),
        ("device_timestamp", C.c_uint32 * 2),
        ("reserved_0", C.c_uint32),
        ("host_timestamp", C.c_int64),
        ("length", C.c_uint32),
        ("second_count", C.c_uint32),
        ("cycle_count", C.c_uint32),
        ("cycle_offset", C.c_uint32),
        ("gain", C.c_float),
        ("exposure", C.c_float),
        ("average_brightness", C.c_uint32),
        ("white_balance", C.c_uint32 * 3),
        ("frame_counter", C.c_uint32),
        ("trigger_index", C.c_uint32),
        ("input", C.c_uint32),
        ("output", C.c_uint32),
        ("roi", C.c_uint16 * 4),
        ("lost_packets", C.c_uint32),
        ("unparsed_chunk_count", C.c_uint32),
        ("unparsed_chunk_list", C.c_uint64),
        ("extended_width", C.c_uint32),
        ("extended_height", C.c_uint32),
        ("extended_length", C.c_uint64),
        ("extra_type", C.c_uint32),
        ("subimage_count", C.c_uint32),
        ("subimage_list", C.c_uint64),
        ("user_ptr", C.c_uint64),
        ("first_line_encoder_count", C.c_uint32),
        ("last_line_encoder_count", C.c_uint32),
        ("reserved", C.c_uint32 * 24),
    ]


class FrameOut(C.Structure):
    _fields_ = [("data", C.c_void_p), ("info", FrameInfo), ("reserved", C.c_uint32 * 16)]


class FloatValue(C.Structure):
    _fields_ = [
        ("current", C.c_float),
        ("maximum", C.c_float),
        ("minimum", C.c_float),
        ("reserved", C.c_uint32 * 4),
    ]


class IntValueEx(C.Structure):
    _fields_ = [
        ("current", C.c_int64),
        ("maximum", C.c_int64),
        ("minimum", C.c_int64),
        ("increment", C.c_int64),
        ("reserved", C.c_uint32 * 16),
    ]


class PixelConvertParamEx(C.Structure):
    _fields_ = [
        ("width", C.c_uint32),
        ("height", C.c_uint32),
        ("src_pixel_type", PIXEL_TYPE),
        ("src_data", C.c_void_p),
        ("src_data_len", C.c_uint32),
        ("dst_pixel_type", PIXEL_TYPE),
        ("dst_buffer", C.c_void_p),
        ("dst_len", C.c_uint32),
        ("dst_buffer_size", C.c_uint32),
        ("reserved", C.c_uint32 * 4),
    ]


class PixelConvertParam(C.Structure):
    _fields_ = [
        ("width", C.c_uint16),
        ("height", C.c_uint16),
        ("src_pixel_type", PIXEL_TYPE),
        ("src_data", C.c_void_p),
        ("src_data_len", C.c_uint32),
        ("dst_pixel_type", PIXEL_TYPE),
        ("dst_buffer", C.c_void_p),
        ("dst_len", C.c_uint32),
        ("dst_buffer_size", C.c_uint32),
        ("reserved", C.c_uint32 * 4),
    ]


def normalize_library_path(raw):
    path = Path(str(raw).strip()).expanduser()
    if sys.platform == "darwin" and path.is_dir() and (path / "MvCameraControl").is_file():
        path = path / "MvCameraControl"
    return path.resolve()


def set_custom_library_path(path):
    global _custom_library_path
    _custom_library_path = str(path).strip() if path else ""
    return _custom_library_path


def get_custom_library_path():
    return _custom_library_path


def platform_guide():
    arch = platform.machine().lower()
    if sys.platform == "darwin":
        if arch in ("arm64", "aarch64"):
            return (
                "当前系统：macOS Apple Silicon (arm64)。请在海康官网下载 MVS 客户端 "
                "macOS arm64 版本并安装（默认安装至 /Library/Frameworks/MvCameraControl.framework）。"
            )
        return (
            "当前系统：macOS Intel (x86_64)。请在海康官网下载 MVS 客户端 "
            "macOS x86_64 版本并安装（默认安装至 /Library/Frameworks/MvCameraControl.framework）。"
        )
    if sys.platform == "win32":
        return (
            "当前系统：Windows x64。请在海康官网下载 MVS 客户端 Windows 64 位安装包，"
            "安装时请勾选 USB3 Vision 驱动。"
        )
    return "当前系统暂未提供海康 MVS 接入，仍可正常使用普通 USB 摄像头。"


def library_location():
    override = os.environ.get("VANNUS_MVS_LIBRARY", "").strip()
    if override:
        return normalize_library_path(override), "env"
    if _custom_library_path:
        return normalize_library_path(_custom_library_path), "custom"
    if sys.platform == "darwin":
        return Path("/Library/Frameworks/MvCameraControl.framework/MvCameraControl"), "default"
    if sys.platform == "win32":
        for variable in ("CommonProgramFiles(x86)", "CommonProgramW6432", "CommonProgramFiles"):
            root = os.environ.get(variable)
            if root:
                path = Path(root) / "MVS" / "Runtime" / "Win64_x64" / "MvCameraControl.dll"
                if path.is_file():
                    return path, "default"
        return Path("MvCameraControl.dll"), "default"
    return None, "unsupported"


def _library_path():
    path, _ = library_location()
    if path is None:
        raise MvsError("当前系统未提供海康 MVS 接入")
    return path


def _check(code, message):
    if code:
        raise MvsError(message, code & 0xFFFFFFFF)


class MvsSdk:
    def __init__(self):
        path = _library_path()
        self.dll_directory = None
        try:
            if sys.platform == "win32":
                if path.is_absolute():
                    self.dll_directory = os.add_dll_directory(str(path.parent))
                self.lib = C.WinDLL(str(path))
            else:
                self.lib = C.CDLL(str(path))
            self._bind()
        except (OSError, AttributeError) as error:
            self.close()
            if path.is_absolute() and not path.exists():
                raise MvsError(
                    "未找到海康 MVS SDK，请下载安装 MVS 或在「设置」中指定本地 SDK 路径"
                ) from error
            raise MvsError(
                "无法加载海康 MVS SDK，请安装匹配系统架构的 MVS 和 USB3 Vision 驱动"
            ) from error

    def _bind(self):
        handle, key, uint, ptr = C.c_void_p, C.c_char_p, C.c_uint32, C.POINTER
        signatures = {
            "Initialize": (),
            "Finalize": (),
            "EnumDevices": (uint, ptr(DeviceList)),
            "CreateHandle": (ptr(handle), handle),
            "OpenDevice": (handle, uint, C.c_uint16),
            "CloseDevice": (handle,),
            "DestroyHandle": (handle,),
            "StartGrabbing": (handle,),
            "StopGrabbing": (handle,),
            "GetImageBuffer": (handle, ptr(FrameOut), uint),
            "FreeImageBuffer": (handle, ptr(FrameOut)),
            "SetEnumValue": (handle, key, uint),
            "SetEnumValueByString": (handle, key, key),
            "GetIntValueEx": (handle, key, ptr(IntValueEx)),
            "SetIntValueEx": (handle, key, C.c_int64),
            "GetFloatValue": (handle, key, ptr(FloatValue)),
            "SetFloatValue": (handle, key, C.c_float),
            "GetBoolValue": (handle, key, ptr(C.c_bool)),
            "SetBoolValue": (handle, key, C.c_bool),
        }
        for name, args in signatures.items():
            function = getattr(self.lib, "MV_CC_" + name)
            function.argtypes = args
            function.restype = C.c_int
            setattr(self, name, function)
        self.ConvertPixelTypeEx = getattr(self.lib, "MV_CC_ConvertPixelTypeEx", None)
        if self.ConvertPixelTypeEx is not None:
            self.ConvertPixelTypeEx.argtypes = (handle, ptr(PixelConvertParamEx))
            self.ConvertPixelTypeEx.restype = C.c_int
        self.ConvertPixelType = getattr(self.lib, "MV_CC_ConvertPixelType", None)
        if self.ConvertPixelType is not None:
            self.ConvertPixelType.argtypes = (handle, ptr(PixelConvertParam))
            self.ConvertPixelType.restype = C.c_int
        self.is_connected = self.lib.MV_CC_IsDeviceConnected
        self.is_connected.argtypes = (handle,)
        self.is_connected.restype = C.c_bool
        self.node_access = self.lib.MV_XML_GetNodeAccessMode
        self.node_access.argtypes = (handle, key, ptr(C.c_int))
        self.node_access.restype = C.c_int

    def close(self):
        if self.dll_directory is not None:
            self.dll_directory.close()
            self.dll_directory = None

    def devices(self):
        devices = DeviceList()
        _check(self.EnumDevices(USB_DEVICE, C.byref(devices)), "无法枚举海康 USB3 Vision 设备")
        for address in devices.entries[: devices.count]:
            if not address:
                continue
            entry = UsbDeviceEntry.from_address(address)
            if entry.transport != USB_DEVICE:
                continue
            model = entry.usb.model.decode("utf-8", errors="replace").strip()
            serial = (entry.usb.serial or entry.usb.guid).decode("utf-8", errors="replace").strip()
            if model.upper().startswith(MODEL_PREFIX) and serial:
                yield MvsDevice(model, serial), address


def pixel_format_label(image):
    fmt = image.format()
    if fmt == QImage.Format.Format_Grayscale8:
        return "Mono8"
    if fmt == QImage.Format.Format_BGR888:
        return "BGR8"
    return "RGB8"


def _frame_dimensions(info):
    width = info.extended_width or info.width
    height = info.extended_height or info.height
    length = info.extended_length or info.length
    return width, height, length


def frame_image(frame, converter=None):
    info = frame.info
    width, height, length = _frame_dimensions(info)
    if width <= 0 or height <= 0 or not frame.data:
        raise MvsError("海康相机返回的画面数据无效，请检查相机配置")
    pixel_type = info.pixel_type & 0xFFFFFFFF
    if pixel_type == MONO8:
        expected = width * height
        if length < expected:
            raise MvsError("海康相机返回的 Mono8 画面数据不完整，请检查相机配置")
        pixels = (C.c_ubyte * expected).from_address(frame.data)
        return QImage(memoryview(pixels), width, height, width, QImage.Format.Format_Grayscale8).copy()
    if pixel_type in (RGB8_PACKED, BGR8_PACKED):
        expected = width * height * 3
        if length < expected:
            raise MvsError("海康相机返回的彩色画面数据不完整，请检查相机配置")
        pixels = (C.c_ubyte * expected).from_address(frame.data)
        fmt = QImage.Format.Format_RGB888 if pixel_type == RGB8_PACKED else QImage.Format.Format_BGR888
        return QImage(memoryview(pixels), width, height, width * 3, fmt).copy()
    if converter is not None:
        return converter(frame, width, height, length)
    raise MvsError(f"海康相机返回的像素格式（0x{pixel_type:08X}）暂不支持，请检查相机配置")


class MvsCamera:
    """Synchronous SDK operations, serialized by the stream's worker pool."""

    def __init__(self):
        self.sdk = None
        self.handle = C.c_void_p()
        self.opened = False
        self.grabbing = False
        self.settings = CameraSettings()
        self._manual_gain = False
        self._normal_settings = None
        self._convert_buffer = None

    def _initialize(self):
        sdk = MvsSdk()
        try:
            _check(sdk.Initialize(), "海康 MVS SDK 初始化失败")
        except MvsError:
            sdk.close()
            raise
        self.sdk = sdk

    def devices(self):
        temporary = self.sdk is None
        if temporary:
            self._initialize()
        try:
            return [device for device, _ in self.sdk.devices()]
        finally:
            if temporary:
                self.close()

    def open(self, device):
        self._initialize()
        sdk, handle = self.sdk, self.handle
        try:
            address = next((address for found, address in sdk.devices() if found.id() == device.id()), None)
            if address is None:
                raise MvsError("海康相机已断开，请连接设备后刷新")
            _check(sdk.CreateHandle(C.byref(handle), address), "无法创建海康相机连接")
            code = sdk.OpenDevice(handle, 1, 0)  # MV_ACCESS_Exclusive
            if code & 0xFFFFFFFF == USB_DRIVER_ERROR:
                _check(code, "无法打开海康相机，请检查 MVS USB3 Vision 驱动")
            _check(code, "无法打开海康相机，请关闭占用相机的 MVS 客户端或其他应用并检查 USB 连接")
            self.opened = True
            for node, value in (
                (b"TriggerMode", b"Off"),
                (b"AcquisitionMode", b"Continuous"),
            ):
                _check(sdk.SetEnumValueByString(handle, node, value), f"无法设置海康相机 {node.decode()}")
            self._configure_pixel_format()
            self._configure_full_frame()
            self._limit_frame_rate()
            _check(
                sdk.SetEnumValueByString(handle, b"ExposureAuto", b"Off"),
                "无法关闭海康相机自动曝光",
            )
            self._manual_gain = not sdk.SetEnumValueByString(handle, b"GainAuto", b"Off")
            self.settings = self._read_settings()
            self._start_grabbing()
        except Exception:
            self.close()
            raise

    def _configure_pixel_format(self):
        for pixel_type in PREFERRED_PIXEL_FORMATS:
            if not self.sdk.SetEnumValue(self.handle, b"PixelFormat", pixel_type):
                return

    def _max_dimension(self, max_node, node):
        value = IntValueEx()
        if not self.sdk.GetIntValueEx(self.handle, max_node, C.byref(value)) and value.current > 0:
            return value.current
        value = IntValueEx()
        if not self.sdk.GetIntValueEx(self.handle, node, C.byref(value)) and value.maximum > 0:
            return value.maximum
        return 0

    def _configure_full_frame(self):
        for node in (b"OffsetX", b"OffsetY"):
            if self._writable(node):
                _check(self.sdk.SetIntValueEx(self.handle, node, 0), f"无法设置海康相机 {node.decode()}")
        for max_node, node in ((b"WidthMax", b"Width"), (b"HeightMax", b"Height")):
            size = self._max_dimension(max_node, node)
            if size and self._writable(node):
                _check(self.sdk.SetIntValueEx(self.handle, node, size), f"无法设置海康相机 {node.decode()}")

    def _convert_to_rgb8(self, frame, width, height, length):
        expected = width * height * 3
        if self._convert_buffer is None or len(self._convert_buffer) < expected:
            self._convert_buffer = (C.c_ubyte * expected)()
        if self.sdk.ConvertPixelTypeEx is not None:
            param = PixelConvertParamEx(
                width=width,
                height=height,
                src_pixel_type=frame.info.pixel_type,
                src_data=frame.data,
                src_data_len=length,
                dst_pixel_type=RGB8_PACKED,
                dst_buffer=C.addressof(self._convert_buffer),
                dst_buffer_size=expected,
            )
            _check(
                self.sdk.ConvertPixelTypeEx(self.handle, C.byref(param)),
                "海康相机画面像素格式转换失败，请检查相机配置",
            )
        elif self.sdk.ConvertPixelType is not None and width <= 0xFFFF and height <= 0xFFFF:
            param = PixelConvertParam(
                width=width,
                height=height,
                src_pixel_type=frame.info.pixel_type,
                src_data=frame.data,
                src_data_len=length,
                dst_pixel_type=RGB8_PACKED,
                dst_buffer=C.addressof(self._convert_buffer),
                dst_buffer_size=expected,
            )
            _check(
                self.sdk.ConvertPixelType(self.handle, C.byref(param)),
                "海康相机画面像素格式转换失败，请检查相机配置",
            )
        else:
            raise MvsError(
                f"海康相机返回的像素格式（0x{frame.info.pixel_type & 0xFFFFFFFF:08X}）暂不支持，请检查相机配置"
            )
        return QImage(
            memoryview(self._convert_buffer)[:expected],
            width,
            height,
            width * 3,
            QImage.Format.Format_RGB888,
        ).copy()

    def _start_grabbing(self):
        _check(self.sdk.StartGrabbing(self.handle), "海康相机启动取流失败")
        self.grabbing = True

    def _limit_frame_rate(self):
        sdk, handle = self.sdk, self.handle
        node = b"AcquisitionFrameRate"
        if sdk.SetBoolValue(handle, b"AcquisitionFrameRateEnable", True):
            return
        rate = FloatValue()
        if not sdk.GetFloatValue(handle, node, C.byref(rate)):
            sdk.SetFloatValue(handle, node, min(rate.maximum, max(rate.minimum, VIDEO_FPS)))

    def _writable(self, node):
        access = C.c_int()
        return not self.sdk.node_access(self.handle, node, C.byref(access)) and access.value in (2, 4)

    def _read_float(self, node, error_message=None):
        value = FloatValue()
        code = self.sdk.GetFloatValue(self.handle, node, C.byref(value))
        if code:
            if error_message:
                _check(code, error_message)
            return FloatControl()
        return FloatControl(value.current, self._writable(node), value.minimum, value.maximum)

    def _read_settings(self, candling=False):
        gamma = C.c_bool()
        has_gamma = self._writable(b"GammaEnable") and not self.sdk.GetBoolValue(
            self.handle, b"GammaEnable", C.byref(gamma)
        )
        return CameraSettings(
            exposure=self._read_float(b"ExposureTime", "无法读取海康相机曝光时间"),
            gain=self._read_float(b"Gain") if self._manual_gain else FloatControl(),
            gamma_enabled=gamma.value if has_gamma else None,
            candling=candling,
        )

    def _apply_settings(self, change):
        current = self.settings
        normal = self._normal_settings
        exposure, gain, gamma = change.exposure_us, change.gain_db, None
        if change.candling is True:
            if not current.supports_candling:
                return "当前海康相机无法手动设置曝光和增益"
            normal = normal or current
            gain = 0.0 if gain is None else gain
            gamma = False if current.gamma_enabled is not None else None
        elif change.candling is False and normal is not None:
            exposure, gain, gamma = normal.exposure.value, normal.gain.value, normal.gamma_enabled
            normal = None

        sdk, handle = self.sdk, self.handle
        writes = []
        try:
            for node, value, control, label in (
                (b"ExposureTime", exposure, current.exposure, "曝光时间"),
                (b"Gain", gain, current.gain, "增益"),
            ):
                if value is None:
                    continue
                if not control.writable:
                    raise MvsError(f"当前海康相机无法设置{label}")
                _check(sdk.SetFloatValue(handle, node, control.clamp(value)), f"无法设置海康相机{label}")
                writes.append((sdk.SetFloatValue, node, control.value))
            if gamma is not None and gamma != current.gamma_enabled:
                _check(sdk.SetBoolValue(handle, b"GammaEnable", gamma), "无法设置海康相机 Gamma")
                writes.append((sdk.SetBoolValue, b"GammaEnable", current.gamma_enabled))
            updated = self._read_settings(candling=normal is not None)
            if gain is not None and updated.gain.value is None:
                raise MvsError("无法读取海康相机增益")
            if gamma is not None and updated.gamma_enabled != gamma:
                raise MvsError("无法确认海康相机 Gamma 设置")
        except MvsError as error:
            for setter, node, value in reversed(writes):
                _check(setter(handle, node, value), "无法恢复海康相机参数，请重新连接")
            return str(error)

        self.settings = updated
        self._normal_settings = normal
        return ""

    def read(self, change):
        error = ""
        if change is not None:
            _check(self.sdk.StopGrabbing(self.handle), "无法暂停海康相机取流以更新参数")
            self.grabbing = False
            error = self._apply_settings(change)
            self._start_grabbing()
        frame = FrameOut()
        code = self.sdk.GetImageBuffer(self.handle, C.byref(frame), 80)
        if code and not self.sdk.is_connected(self.handle):
            raise MvsError("海康相机已断开，请连接设备后刷新并重连")
        if code & 0xFFFFFFFF == NO_DATA:
            return None, self.settings, error
        _check(code, "海康相机取流失败，请检查 USB 连接")
        try:
            image = frame_image(frame, self._convert_to_rgb8)
        finally:
            _check(self.sdk.FreeImageBuffer(self.handle, C.byref(frame)), "无法释放海康图像缓冲区")
        return (image, time.monotonic()), self.settings, error

    def close(self):
        if self.sdk is None:
            return
        if self.grabbing:
            self.sdk.StopGrabbing(self.handle)
        if self._normal_settings is not None and self.sdk.is_connected(self.handle):
            try:
                error = self._apply_settings(SettingsChange(candling=False))
                if error:
                    logging.warning("%s", error)
            except MvsError:
                logging.exception("无法恢复海康相机参数")
        if self.opened:
            self.sdk.CloseDevice(self.handle)
        if self.handle:
            self.sdk.DestroyHandle(self.handle)
        self.sdk.Finalize()
        self.sdk.close()
        self.handle = C.c_void_p()
        self.opened = self.grabbing = False
        self.settings = CameraSettings()
        self._normal_settings = None
        self._convert_buffer = None
        self.sdk = None
