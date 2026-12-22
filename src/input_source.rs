//! The popup owns a pipe to a separate process, so even a killed picker
//! releases the temporary keyboard selection when its end of the pipe closes.

#[cfg(target_os = "macos")]
pub use macos::{guard, start};

fn with_ascii<S: PartialEq>(
    current: impl Fn() -> Option<S>,
    ascii: impl FnOnce() -> Option<S>,
    select: impl Fn(&S) -> bool,
    wait: impl FnOnce(),
) {
    let (Some(original), Some(target)) = (current(), ascii()) else {
        return;
    };
    if original == target || !select(&target) {
        return;
    }
    wait();
    // A user may have picked another input source for search or preview input.
    if current().as_ref() == Some(&target) {
        select(&original);
    }
}

#[cfg(target_os = "macos")]
mod macos {
    use std::{
        ffi::c_void,
        io::{self, Read, Write},
        process::{Child, Command, Stdio},
        ptr::NonNull,
    };

    #[link(name = "Carbon", kind = "framework")]
    extern "C" {
        fn TISCopyCurrentKeyboardInputSource() -> *mut c_void;
        fn TISCopyCurrentASCIICapableKeyboardInputSource() -> *mut c_void;
        fn TISSelectInputSource(source: *mut c_void) -> i32;
    }
    #[link(name = "CoreFoundation", kind = "framework")]
    extern "C" {
        fn CFRelease(value: *const c_void);
        fn CFEqual(a: *const c_void, b: *const c_void) -> u8;
    }

    // Each TISCopy call returns an owned reference even for the same source.
    struct Source(NonNull<c_void>);
    impl Drop for Source {
        fn drop(&mut self) {
            unsafe { CFRelease(self.0.as_ptr()) }
        }
    }
    impl PartialEq for Source {
        fn eq(&self, other: &Self) -> bool {
            unsafe { CFEqual(self.0.as_ptr(), other.0.as_ptr()) != 0 }
        }
    }

    pub fn guard() {
        if unsafe { libc::setsid() } < 0 {
            return;
        }
        super::with_ascii(
            || NonNull::new(unsafe { TISCopyCurrentKeyboardInputSource() }).map(Source),
            || NonNull::new(unsafe { TISCopyCurrentASCIICapableKeyboardInputSource() }).map(Source),
            |source| unsafe { TISSelectInputSource(source.0.as_ptr()) == 0 },
            || {
                if io::stdout().write_all(b"\n").is_ok() {
                    let _ = io::stdin().read_exact(&mut [0]);
                }
            },
        );
    }

    pub struct Guard(Child);
    impl Drop for Guard {
        fn drop(&mut self) {
            // Child::wait closes stdin before waiting for restoration.
            let _ = self.0.wait();
        }
    }

    pub fn start(exe: &str) -> Option<Guard> {
        if std::env::var("HERDR_AGENT_PICKER_ASCII_INPUT").as_deref() == Ok("0") {
            return None;
        }
        let mut guard = Guard(
            Command::new(exe)
                .arg("--input-source-guard")
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()
                .ok()?,
        );
        // The first key should work as soon as fzf is visible. EOF means
        // the source was already ASCII or switching was unavailable.
        guard.0.stdout.take()?.read_exact(&mut [0]).ok()?;
        Some(guard)
    }
}

#[cfg(test)]
mod tests {
    use super::with_ascii;
    use std::cell::{Cell, RefCell};

    #[test]
    fn selects_once_and_restores_unless_changed_manually() {
        for manual in [false, true] {
            let current = Cell::new("Korean");
            let calls = RefCell::new(Vec::new());
            with_ascii(
                || Some(current.get()),
                || Some("ABC"),
                |&source| {
                    calls.borrow_mut().push(source);
                    current.set(source);
                    true
                },
                || {
                    assert_eq!(current.get(), "ABC");
                    if manual {
                        current.set("Japanese");
                    }
                },
            );
            if manual {
                assert_eq!(*calls.borrow(), ["ABC"]);
                assert_eq!(current.get(), "Japanese");
            } else {
                assert_eq!(*calls.borrow(), ["ABC", "Korean"]);
            }
        }
    }

    #[test]
    fn no_guard_for_ascii_missing_or_unselectable_sources() {
        for (old, new) in [(Some(1), Some(1)), (None, Some(1)), (Some(2), None)] {
            with_ascii(|| old, || new, |_| panic!("unexpected switch"), || panic!());
        }
        let attempts = Cell::new(0);
        with_ascii(
            || Some(2),
            || Some(1),
            |_| {
                attempts.set(attempts.get() + 1);
                false
            },
            || panic!("failed switch must not wait"),
        );
        assert_eq!(attempts.get(), 1);
    }
}
