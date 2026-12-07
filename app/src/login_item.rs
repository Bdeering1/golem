//! Starts the app at login. The login item is turned on once per install, so a user who turns
//! it off in System Settings keeps it off.

use std::path::{Path, PathBuf};

use objc2_service_management::SMAppService;

use crate::ledger;

const FILE_NAME: &str = "app-login-item";

fn file_path() -> PathBuf {
    ledger::state_directory().join(FILE_NAME)
}

pub fn enable_once() {
    enable_once_at(&file_path(), register_main_app);
}

fn register_main_app() -> bool {
    // SAFETY: registerAndReturnError takes no arguments and is safe to call from any thread.
    unsafe { SMAppService::mainAppService().registerAndReturnError() }.is_ok()
}

fn enable_once_at(marker_path: &Path, register: impl FnOnce() -> bool) {
    if marker_path.exists() || !register() {
        return;
    }
    if let Some(directory) = marker_path.parent() {
        let _ = std::fs::create_dir_all(directory);
    }
    let _ = std::fs::write(marker_path, "");
}

#[cfg(test)]
mod tests {
    use std::cell::Cell;

    use super::*;

    fn marker_in_new_directory(name: &str) -> PathBuf {
        std::env::temp_dir()
            .join(format!("golem-app-{name}-{}", std::process::id()))
            .join(FILE_NAME)
    }

    fn remove_directory_of(marker_path: &Path) {
        let _ = std::fs::remove_dir_all(marker_path.parent().unwrap());
    }

    #[test]
    fn first_launch_registers_once_and_writes_the_marker() {
        let marker_path = marker_in_new_directory("login-first");
        remove_directory_of(&marker_path);
        let calls = Cell::new(0);
        enable_once_at(&marker_path, || {
            calls.set(calls.get() + 1);
            true
        });
        let marker_exists = marker_path.exists();
        remove_directory_of(&marker_path);
        assert_eq!(calls.get(), 1);
        assert!(marker_exists);
    }

    #[test]
    fn later_launches_leave_the_login_item_alone() {
        let marker_path = marker_in_new_directory("login-later");
        std::fs::create_dir_all(marker_path.parent().unwrap()).unwrap();
        std::fs::write(&marker_path, "").unwrap();
        let calls = Cell::new(0);
        enable_once_at(&marker_path, || {
            calls.set(calls.get() + 1);
            true
        });
        remove_directory_of(&marker_path);
        assert_eq!(calls.get(), 0);
    }

    #[test]
    fn failed_registration_is_retried_next_launch() {
        let marker_path = marker_in_new_directory("login-failed");
        remove_directory_of(&marker_path);
        enable_once_at(&marker_path, || false);
        let marker_exists = marker_path.exists();
        remove_directory_of(&marker_path);
        assert!(!marker_exists);
    }
}
