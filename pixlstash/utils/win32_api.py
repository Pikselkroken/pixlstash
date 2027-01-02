"""The Windows API calls PixlStash makes through ``ctypes``, in one binding.

Each function carries its ``argtypes`` and ``restype``, so a pointer or handle
is never truncated to a C ``int``. Only Windows code calls :func:`win32`.
"""

import ctypes
import functools
import types


@functools.lru_cache(maxsize=1)
def win32() -> types.SimpleNamespace:
    """The DLL functions with explicit signatures, resolved on first use.

    A function returning ``HRESULT`` raises ``OSError`` when it fails.

    Raises ``AttributeError`` off Windows, where ``ctypes`` has no ``WinDLL``.
    """
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32")
    shell32 = ctypes.WinDLL("shell32")
    void_p = ctypes.c_void_p
    out_p = ctypes.POINTER(ctypes.c_void_p)
    dword = ctypes.c_uint32
    bool_ = ctypes.c_int

    def bind(dll, name, restype, *argtypes):
        function = getattr(dll, name)
        function.restype = restype
        function.argtypes = list(argtypes)
        return function

    return types.SimpleNamespace(
        GetNamedSecurityInfoW=bind(
            advapi32,
            "GetNamedSecurityInfoW",
            dword,
            ctypes.c_wchar_p,
            ctypes.c_int,
            dword,
            out_p,
            out_p,
            out_p,
            out_p,
            out_p,
        ),
        GetAclInformation=bind(
            advapi32, "GetAclInformation", bool_, void_p, void_p, dword, ctypes.c_int
        ),
        GetAce=bind(advapi32, "GetAce", bool_, void_p, dword, out_p),
        IsValidSid=bind(advapi32, "IsValidSid", bool_, void_p),
        ConvertSidToStringSidW=bind(
            advapi32, "ConvertSidToStringSidW", bool_, void_p, out_p
        ),
        OpenProcessToken=bind(
            advapi32, "OpenProcessToken", bool_, void_p, dword, out_p
        ),
        GetTokenInformation=bind(
            advapi32,
            "GetTokenInformation",
            bool_,
            void_p,
            ctypes.c_int,
            void_p,
            dword,
            ctypes.POINTER(dword),
        ),
        GetLengthSid=bind(advapi32, "GetLengthSid", dword, void_p),
        ConvertStringSidToSidW=bind(
            advapi32, "ConvertStringSidToSidW", bool_, ctypes.c_wchar_p, out_p
        ),
        InitializeAcl=bind(advapi32, "InitializeAcl", bool_, void_p, dword, dword),
        AddAccessAllowedAceEx=bind(
            advapi32,
            "AddAccessAllowedAceEx",
            bool_,
            void_p,
            dword,
            dword,
            dword,
            void_p,
        ),
        GetSecurityDescriptorControl=bind(
            advapi32,
            "GetSecurityDescriptorControl",
            bool_,
            void_p,
            ctypes.POINTER(ctypes.c_uint16),
            ctypes.POINTER(dword),
        ),
        InitializeSecurityDescriptor=bind(
            advapi32, "InitializeSecurityDescriptor", bool_, void_p, dword
        ),
        SetSecurityDescriptorDacl=bind(
            advapi32, "SetSecurityDescriptorDacl", bool_, void_p, bool_, void_p, bool_
        ),
        SetSecurityDescriptorControl=bind(
            advapi32,
            "SetSecurityDescriptorControl",
            bool_,
            void_p,
            ctypes.c_uint16,
            ctypes.c_uint16,
        ),
        CreateFileW=bind(
            kernel32,
            "CreateFileW",
            void_p,
            ctypes.c_wchar_p,
            dword,
            dword,
            void_p,
            dword,
            dword,
            void_p,
        ),
        GetFileInformationByHandle=bind(
            kernel32, "GetFileInformationByHandle", bool_, void_p, void_p
        ),
        GetSecurityInfo=bind(
            advapi32,
            "GetSecurityInfo",
            dword,
            void_p,
            ctypes.c_int,
            dword,
            out_p,
            out_p,
            out_p,
            out_p,
            out_p,
        ),
        SetSecurityInfo=bind(
            advapi32,
            "SetSecurityInfo",
            dword,
            void_p,
            ctypes.c_int,
            dword,
            void_p,
            void_p,
            void_p,
            void_p,
        ),
        CreateDirectoryW=bind(
            kernel32, "CreateDirectoryW", bool_, ctypes.c_wchar_p, void_p
        ),
        GetCurrentProcess=bind(kernel32, "GetCurrentProcess", void_p),
        CloseHandle=bind(kernel32, "CloseHandle", bool_, void_p),
        GetFinalPathNameByHandleW=bind(
            kernel32,
            "GetFinalPathNameByHandleW",
            dword,
            void_p,
            ctypes.c_wchar_p,
            dword,
            dword,
        ),
        SetFileInformationByHandle=bind(
            kernel32,
            "SetFileInformationByHandle",
            bool_,
            void_p,
            ctypes.c_int,
            void_p,
            dword,
        ),
        LocalFree=bind(kernel32, "LocalFree", void_p, void_p),
        GetVolumePathNameW=bind(
            kernel32,
            "GetVolumePathNameW",
            bool_,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            dword,
        ),
        GetDriveTypeW=bind(kernel32, "GetDriveTypeW", dword, ctypes.c_wchar_p),
        GetVolumeInformationW=bind(
            kernel32,
            "GetVolumeInformationW",
            bool_,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            dword,
            ctypes.POINTER(dword),
            ctypes.POINTER(dword),
            ctypes.POINTER(dword),
            ctypes.c_wchar_p,
            dword,
        ),
        GetVolumeNameForVolumeMountPointW=bind(
            kernel32,
            "GetVolumeNameForVolumeMountPointW",
            bool_,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            dword,
        ),
        CoCreateInstance=bind(
            ole32,
            "CoCreateInstance",
            ctypes.HRESULT,
            void_p,
            void_p,
            dword,
            void_p,
            out_p,
        ),
        CoInitializeEx=bind(ole32, "CoInitializeEx", ctypes.HRESULT, void_p, dword),
        CoUninitialize=bind(ole32, "CoUninitialize", None),
        CoTaskMemFree=bind(ole32, "CoTaskMemFree", None, void_p),
        SHParseDisplayName=bind(
            shell32,
            "SHParseDisplayName",
            ctypes.HRESULT,
            ctypes.c_wchar_p,
            void_p,
            out_p,
            dword,
            ctypes.POINTER(dword),
        ),
        SHCreateItemFromParsingName=bind(
            shell32,
            "SHCreateItemFromParsingName",
            ctypes.HRESULT,
            ctypes.c_wchar_p,
            void_p,
            void_p,
            out_p,
        ),
        SHOpenFolderAndSelectItems=bind(
            shell32,
            "SHOpenFolderAndSelectItems",
            ctypes.HRESULT,
            void_p,
            ctypes.c_uint,
            void_p,
            dword,
        ),
    )
