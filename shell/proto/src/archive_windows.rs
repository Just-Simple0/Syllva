//! Windows archive publication and cleanup by the open staging file handle.

use std::{
    ffi::{OsStr, OsString},
    fs::{File, OpenOptions},
    io,
    mem::{offset_of, size_of, size_of_val, MaybeUninit},
    os::windows::{
        ffi::{OsStrExt, OsStringExt},
        fs::OpenOptionsExt,
        io::{AsRawHandle, FromRawHandle},
    },
    path::{Path, PathBuf},
    ptr,
};
use windows_sys::Win32::{
    Foundation::{LocalFree, INVALID_HANDLE_VALUE},
    Security::{
        Authorization::ConvertStringSecurityDescriptorToSecurityDescriptorW, SECURITY_ATTRIBUTES,
    },
    Storage::FileSystem::{
        CreateFileW, FileDispositionInfo, FileRenameInfo, GetFileInformationByHandle,
        GetFinalPathNameByHandleW, GetVolumeInformationByHandleW, SetFileInformationByHandle,
        BY_HANDLE_FILE_INFORMATION, CREATE_NEW, DELETE, FILE_ADD_FILE, FILE_ATTRIBUTE_NORMAL,
        FILE_DISPOSITION_INFO, FILE_FLAG_BACKUP_SEMANTICS, FILE_GENERIC_WRITE,
        FILE_READ_ATTRIBUTES, FILE_RENAME_INFO, FILE_SHARE_READ, FILE_SHARE_WRITE, FILE_TRAVERSE,
    },
};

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

pub(super) fn create_stage(dir: &File, name: &str) -> io::Result<File> {
    // Reject filesystems that would ignore the file's private DACL (e.g. FAT).
    let mut fs_flags = 0;
    // SAFETY: the directory and flags output are live. Other outputs are optional.
    if unsafe {
        GetVolumeInformationByHandleW(
            dir.as_raw_handle(),
            ptr::null_mut(),
            0,
            ptr::null_mut(),
            ptr::null_mut(),
            &mut fs_flags,
            ptr::null_mut(),
            0,
        )
    } == 0
    {
        return Err(io::Error::last_os_error());
    }
    const PERSISTENT_ACLS: u32 = 0x00000008;
    if fs_flags & PERSISTENT_ACLS == 0 {
        return Err(io::Error::new(
            io::ErrorKind::PermissionDenied,
            "save folder does not support private file permissions",
        ));
    }

    let path = PathBuf::from(OsString::from_wide(&final_path(dir)?)).join(name);
    let path: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
    // A protected DACL: owner only, no inheritance from a shared parent.
    let sddl: Vec<u16> = "D:P(A;;GA;;;OW)".encode_utf16().chain(Some(0)).collect();
    let mut sd = ptr::null_mut();
    // SAFETY: NUL-terminated SDDL and output pointer are live. Win32 allocates sd.
    if unsafe {
        ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl.as_ptr(),
            1,
            &mut sd,
            ptr::null_mut(),
        )
    } == 0
    {
        return Err(io::Error::last_os_error());
    }
    let attrs = SECURITY_ATTRIBUTES {
        nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
        lpSecurityDescriptor: sd,
        bInheritHandle: 0,
    };
    // SAFETY: path and the descriptor remain live through CreateFileW. Exclusive
    // sharing blocks other opens or renames until this handle finishes saving.
    let handle = unsafe {
        CreateFileW(
            path.as_ptr(),
            FILE_GENERIC_WRITE | FILE_READ_ATTRIBUTES | DELETE,
            0,
            &attrs,
            CREATE_NEW,
            FILE_ATTRIBUTE_NORMAL,
            ptr::null_mut(),
        )
    };
    let error = (handle == INVALID_HANDLE_VALUE).then(io::Error::last_os_error);
    // SAFETY: sd came from the successful descriptor conversion and is no longer borrowed.
    unsafe { LocalFree(sd) };
    if let Some(error) = error {
        return Err(error);
    }
    // SAFETY: the successful raw handle is owned here and transferred to File.
    let file = unsafe { File::from_raw_handle(handle) };
    // The path lookup may have been retargeted. Do not write any PDF bytes
    // until the new handle's actual parent agrees with the selected directory.
    match stage_belongs_to(&file, dir) {
        Ok(true) => Ok(file),
        result => {
            clean_stage(&file);
            Err(result
                .err()
                .unwrap_or_else(|| io::Error::other("archive destination changed before staging")))
        }
    }
}

pub(super) fn stage_belongs_to(file: &File, dir: &File) -> io::Result<bool> {
    let actual = PathBuf::from(OsString::from_wide(&final_path(file)?));
    let parent = actual
        .parent()
        .ok_or_else(|| io::Error::other("missing staging parent"))?;
    Ok(directory_id(&open_directory(parent)?)? == directory_id(dir)?)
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

fn final_path(file: &File) -> io::Result<Vec<u16>> {
    let mut path = vec![0u16; 32_768];
    // SAFETY: file is live and the buffer contains the declared number of u16s.
    let written = unsafe {
        GetFinalPathNameByHandleW(
            file.as_raw_handle(),
            path.as_mut_ptr(),
            path.len() as u32,
            0,
        )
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
    Ok(path)
}

pub(super) fn publish(file: &File, dir: &File, name: &OsStr) -> io::Result<()> {
    let mut path = final_path(dir)?;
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
