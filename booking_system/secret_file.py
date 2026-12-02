"""Store the development session-signing key with owner access."""

import os
import secrets
import time
from contextlib import contextmanager


def private_key(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        return _windows_key(path)
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        for _ in range(20):
            with os.fdopen(os.open(path, flags), "r+", encoding="utf-8") as key_file:
                os.fchmod(key_file.fileno(), 0o600)
                if key := key_file.read().strip():
                    return key
            time.sleep(0.025)
        raise RuntimeError("The session-signing key file is empty") from None
    key = secrets.token_hex(32)
    with os.fdopen(fd, "w", encoding="utf-8") as key_file:
        key_file.write(key)
    return key


@contextmanager
def _handle(handle):
    try:
        yield handle
    finally:
        handle.Close()


def _windows_key(path):
    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32security
    import winerror

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    with _handle(token):
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
    dacl = win32security.ACL()
    dacl.AddAccessAllowedAce(win32security.ACL_REVISION, win32con.GENERIC_ALL, sid)
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR.SetSecurityDescriptorDacl(True, dacl, False)
    attributes.SECURITY_DESCRIPTOR.SetSecurityDescriptorControl(
        win32security.SE_DACL_PROTECTED, win32security.SE_DACL_PROTECTED)
    access = win32con.GENERIC_READ | win32con.GENERIC_WRITE | win32con.WRITE_DAC
    flags = win32con.FILE_ATTRIBUTE_NORMAL | 0x00200000  # FILE_FLAG_OPEN_REPARSE_POINT
    for _ in range(20):
        try:
            with _handle(win32file.CreateFile(str(path), access, 0, attributes,
                                             win32con.CREATE_NEW, flags, None)) as handle:
                key = secrets.token_hex(32)
                win32file.WriteFile(handle, key.encode())
                return key
        except pywintypes.error as err:
            if err.winerror not in {winerror.ERROR_FILE_EXISTS, winerror.ERROR_SHARING_VIOLATION}:
                raise
        try:
            with _handle(win32file.CreateFile(str(path), access, 0, None,
                                             win32con.OPEN_EXISTING, flags, None)) as handle:
                if win32file.GetFileInformationByHandle(handle)[0] & (
                        win32con.FILE_ATTRIBUTE_DIRECTORY | win32con.FILE_ATTRIBUTE_REPARSE_POINT):
                    raise RuntimeError("The session-signing key must be a regular file")
                win32security.SetSecurityInfo(
                    handle, win32security.SE_FILE_OBJECT,
                    win32security.DACL_SECURITY_INFORMATION
                    | win32security.PROTECTED_DACL_SECURITY_INFORMATION, None, None, dacl, None)
                _, payload = win32file.ReadFile(handle, 1024)
                if key := payload.decode().strip():
                    return key
                raise RuntimeError("The session-signing key file is empty")
        except pywintypes.error as err:
            if err.winerror != winerror.ERROR_SHARING_VIOLATION:
                raise
            time.sleep(0.025)
    raise RuntimeError("Could not open the session-signing key file")
