"""Shared output paths. Keep the copies in export, merge and pipeline identical."""
import ctypes
from pathlib import Path
import re
import sys
import uuid


def _windows_downloads():
    # FOLDERID_Downloads follows Explorer redirection, including OneDrive.
    class GUID(ctypes.Structure):
        _fields_ = [('data', ctypes.c_ubyte * 16)]
    folder = GUID.from_buffer_copy(uuid.UUID('374DE290-123F-4565-9164-39C4925E467B').bytes_le)
    result = ctypes.c_wchar_p()
    shell = ctypes.windll.shell32
    shell.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(GUID), ctypes.c_uint32,
                                           ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    shell.SHGetKnownFolderPath.restype = ctypes.c_long
    status = shell.SHGetKnownFolderPath(ctypes.byref(folder), 0, None, ctypes.byref(result))
    try:
        if status != 0 or not result.value:
            raise OSError('Cannot resolve Windows Downloads; specify an explicit output directory')
        return Path(result.value)
    finally:
        if result:
            ctypes.windll.ole32.CoTaskMemFree(ctypes.cast(result, ctypes.c_void_p))


def default_export_root():
    downloads = _windows_downloads() if sys.platform == 'win32' else Path.home() / 'Downloads'
    return downloads / '淘工厂导出'


def company_path_component(name, period, *, fallback='未知公司'):
    company = re.sub(r'[\\/:*?"<>|\s]+', '-', str(name).strip()) or fallback
    return f'{company}_{period}'


def workbook_path(directory, company, settlement):
    return Path(directory).expanduser() / (company_path_component(company, settlement, fallback='未命名') + '.xlsx')
