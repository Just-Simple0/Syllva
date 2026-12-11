//! Windows archive publication and cleanup by the open staging file handle.

use std::{
    ffi::OsStr,
    fs::{File, OpenOptions},
    io,
    mem::{offset_of, size_of, size_of_val, MaybeUninit},
    os::windows::{ffi::OsStrExt, fs::OpenOptionsExt, io::AsRawHandle},
    path::Path,
};
use windows_sys::Win32::Storage::FileSystem::{
    FileDispositionInfo, FileRenameInfo, GetFileInformationByHandle, GetFinalPathNameByHandleW,
    SetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION, DELETE, FILE_ADD_FILE,
    FILE_DISPOSITION_INFO, FILE_FLAG_BACKUP_SEMANTICS, FILE_GENERIC_WRITE, FILE_READ_ATTRIBUTES,
    FILE_RENAME_INFO, FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE, FILE_TRAVERSE,
};

const SHARE: u32 = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE;

pub(super) fn open_directory(path: &Path) -> io::Result<File> {
    let dir = OpenOptions::new()
        .access_mode(FILE_READ_ATTRIBUTES | FILE_TRAVERSE | FILE_ADD_FILE)
        .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS)
        .open(path)?;
    if !dir.metadata()?.is_dir() {
        return Err(io::Error::new(
            io::ErrorKind::NotADirectory,
            "not a save directory",
        ));
    }
    Ok(dir)
}

pub(super) fn create_stage(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .write(true)
        .access_mode(FILE_GENERIC_WRITE | DELETE)
        .share_mode(SHARE)
        .create_new(true)
        .open(path)
}

pub(super) fn directory_id(dir: &File) -> io::Result<(u32, u32, u32)> {
    let mut info = MaybeUninit::<BY_HANDLE_FILE_INFORMATION>::uninit();
    // SAFETY: dir is live; this API writes the full structure on success.
    if unsafe { GetFileInformationByHandle(dir.as_raw_handle(), info.as_mut_ptr()) } == 0 {
        return Err(io::Error::last_os_error());
    }
    let info = unsafe { info.assume_init() };
    Ok((
        info.dwVolumeSerialNumber,
        info.nFileIndexHigh,
        info.nFileIndexLow,
    ))
}

pub(super) fn publish(file: &File, dir: &File, name: &OsStr) -> io::Result<()> {
    let mut path = vec![0u16; 32_768];
    // SAFETY: dir is live and the buffer contains the declared number of u16s.
    let written = unsafe {
        GetFinalPathNameByHandleW(dir.as_raw_handle(), path.as_mut_ptr(), path.len() as u32, 0)
    } as usize;
    if written == 0 {
        return Err(io::Error::last_os_error());
    }
    if written >= path.len() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "archive destination path is too long",
        ));
    }
    path.truncate(written);
    if path.last() != Some(&92) {
        path.push(92); // backslash
    }
    let leaf: Vec<u16> = name.encode_wide().collect();
    if leaf.is_empty() || leaf.len() > 255 || leaf.iter().any(|c| [0, 58, 47, 92].contains(c)) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid archive filename",
        ));
    }
    path.extend(leaf);
    if path.len() >= 32_768 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "archive destination path is too long",
        ));
    }

    // The deployed Windows runner rejects a relative name with RootDirectory
    // (ERROR_INVALID_PARAMETER). Use the absolute DOS path of the already-open
    // directory, and keep RootDirectory and ReplaceIfExists zero.
    let offset = offset_of!(FILE_RENAME_INFO, FileName);
    let needed = size_of::<FILE_RENAME_INFO>().max(offset + (path.len() + 1) * 2);
    let mut storage = vec![0usize; needed.div_ceil(size_of::<usize>())];
    let lower = storage.as_mut_ptr();
    // SAFETY: the initialized allocation is pointer-aligned for FILE_RENAME_INFO
    // and large enough for its header plus the variable name and zero terminator.
    // The live source handle and storage remain valid through the synchronous call.
    let ok = unsafe {
        let args = lower.cast::<FILE_RENAME_INFO>();
        (*args).FileNameLength = (path.len() * 2) as u32;
        std::ptr::copy_nonoverlapping(
            path.as_ptr(),
            lower.cast::<u8>().add(offset).cast::<u16>(),
            path.len(),
        );
        SetFileInformationByHandle(
            file.as_raw_handle(),
            FileRenameInfo,
            lower.cast(),
            needed as u32,
        )
    };
    if ok == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

pub(super) fn clean_stage(file: &File) {
    let info = FILE_DISPOSITION_INFO { DeleteFile: true };
    // SAFETY: the staging handle remains open with DELETE access. Mark only
    // that file for removal on close, even if its old path was reused.
    unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle(),
            FileDispositionInfo,
            (&info as *const FILE_DISPOSITION_INFO).cast(),
            size_of_val(&info) as u32,
        );
    }
}
