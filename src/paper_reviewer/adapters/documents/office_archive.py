"""Preflight checks shared by local Office file readers."""

from __future__ import annotations

import io
import zipfile

MAX_ARCHIVE_ENTRIES = 10_000
MAX_ARCHIVE_EXPANDED_BYTES = 100 * 1024 * 1024


def preflight_office_archive(raw: bytes, *, required_entry: str) -> None:
    # Reject pathological central directories before ``ZipFile`` allocates an
    # object for every entry. Office payloads do not legitimately contain this
    # many central-file headers.
    if raw.count(b"PK\x01\x02") > MAX_ARCHIVE_ENTRIES:
        raise ValueError("Office 文件包含过多容器条目")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            infos = archive.infolist()
            names = {item.filename.replace("\\", "/") for item in infos}
            if len(infos) > MAX_ARCHIVE_ENTRIES:
                raise ValueError("Office 文件包含过多容器条目")
            if sum(item.file_size for item in infos) > MAX_ARCHIVE_EXPANDED_BYTES:
                raise ValueError("Office 文件解压后超过 100 MiB 安全限制")
            if any(item.flag_bits & 0x1 for item in infos):
                raise ValueError("Office 文件包含加密容器条目")
            if "[Content_Types].xml" not in names or required_entry not in names:
                raise ValueError("Office 文件容器结构不正确")
            if any(name.casefold().endswith("vbaproject.bin") for name in names):
                raise ValueError("不接受包含宏项目的 Office 文件")
    except zipfile.BadZipFile as error:
        raise ValueError("Office 文件容器已损坏或格式伪装") from error
