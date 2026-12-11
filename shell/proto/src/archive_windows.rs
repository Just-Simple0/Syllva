//! Windows archive publication and cleanup by the open staging file handle.

use std::{
    ffi::OsStr,
    fs::{File, OpenOptions},
    io,
    mem::{offset_of, size_of_val, MaybeUninit},
    os::windows::{ffi::OsStrExt, fs::OpenOptionsExt, io::AsRawHandle},
    path::Path,
};
use windows_sys::Win32::{
    Foundation::HANDLE,
    Storage::FileSystem::{
        FileDispositionInfo, FileRenameInfo, GetFileInformationByHandle,
        SetFileInformationByHandle, BY_HANDLE_FILE_INFORMATION, DELETE, FILE_ADD_FILE,
        FILE_DISPOSITION_INFO, FILE_FLAG_BACKUP_SEMANTICS, FILE_GENERIC_WRITE,
        FILE_READ_ATTRIBUTES, FILE_RENAME_INFO, FILE_SHARE_DELETE, FILE_SHARE_READ,
        FILE_SHARE_WRITE, FILE_TRAVERSE,
    },
};

const SHARE: u32 = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE;

pub(super) fn open_directory(path: &Path) -> io::Result<File> {
    let dir = OpenOptions::new()
        .access_mode(FILE_READ_ATTRIBUTES | FILE_TRAVERSE | FILE_ADD_FILE)
        .share_mode(SHARE)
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

#[repr(C)]
struct Rename {
    replace: u32, // FILE_RENAME_INFO's ReplaceIfExists/Flags union, all zeros.
    root: HANDLE,
    name_bytes: u32,
    name: [u16; 256], // A single filename component, plus its terminator.
}

const _: () = assert!(offset_of!(Rename, name) == offset_of!(FILE_RENAME_INFO, FileName));

pub(super) fn publish(file: &File, dir: &File, name: &OsStr) -> io::Result<()> {
    let mut args = Rename {
        replace: 0,
        root: dir.as_raw_handle(),
        name_bytes: 0,
        name: [0; 256],
    };
    let mut count = 0;
    for ch in name.encode_wide() {
        if count == args.name.len() - 1 || [0, 58, 47, 92].contains(&ch) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid archive filename",
            ));
        }
        args.name[count] = ch;
        count += 1;
    }
    args.name_bytes = (count * 2) as u32;
    // SAFETY: Rename has the verified Win32 C layout with an inline wide name;
    // both handles are live and the initialized buffer outlives this sync call.
    let ok = unsafe {
        SetFileInformationByHandle(
            file.as_raw_handle(),
            FileRenameInfo,
            (&args as *const Rename).cast(),
            size_of_val(&args) as u32,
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
