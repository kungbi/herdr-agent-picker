//! The popup owns a pipe to a separate process, so even a killed picker
//! releases the temporary keyboard selection when its end of the pipe closes.

#[cfg(target_os = "macos")]
pub use macos::{guard, start};

fn with_ascii<S: PartialEq>(
    current: impl Fn() -> Option<S>,
    ascii: impl FnOnce() -> Option<S>,
    select: impl Fn(&S) -> bool,
    wait: impl FnOnce(&mut dyn FnMut()),
) {
    let (Some(original), Some(target)) = (current(), ascii()) else {
        return;
    };
    if original == target || !select(&target) {
        return;
    }
    // A user can switch away for search, then explicitly return to ASCII.
    // Once a different source has been observed, leave the final choice alone.
    let mut changed = false;
    wait(&mut || {
        changed = changed || current().is_some_and(|source| source != target);
    });
    if !changed && current().as_ref() == Some(&target) {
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
        static kCFRunLoopDefaultMode: *const c_void;
        fn CFRunLoopRunInMode(mode: *const c_void, seconds: f64, return_after_source: u8) -> i32;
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

    fn current() -> Option<Source> {
        // Carbon caches the selected source until the main run loop processes
        // changes from other apps. Drain pending events even on the final read.
        unsafe {
            CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.0, 0);
            NonNull::new(TISCopyCurrentKeyboardInputSource()).map(Source)
        }
    }

    fn wait_for_close(check_source: &mut dyn FnMut()) {
        if io::stdout().write_all(b"\n").is_err() {
            return;
        }
        // Pipe hangup wakes poll immediately, including after SIGKILL.
        let mut pipe = libc::pollfd {
            fd: libc::STDIN_FILENO,
            events: libc::POLLIN,
            revents: 0,
        };
        loop {
            match unsafe { libc::poll(&mut pipe, 1, 80) } {
                0 => check_source(),
                -1 if io::Error::last_os_error().kind() == io::ErrorKind::Interrupted => continue,
                _ => return,
            }
        }
    }

    pub fn guard() {
        if unsafe { libc::setsid() } < 0 {
            return;
        }
        super::with_ascii(
            current,
            || NonNull::new(unsafe { TISCopyCurrentASCIICapableKeyboardInputSource() }).map(Source),
            |source| unsafe { TISSelectInputSource(source.0.as_ptr()) == 0 },
            wait_for_close,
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
                |check_source| {
                    assert_eq!(current.get(), "ABC");
                    check_source();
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
    fn manual_return_to_ascii_cancels_restoration() {
        let current = Cell::new("Korean");
        with_ascii(
            || Some(current.get()),
            || Some("ABC"),
            |&source| {
                current.set(source);
                true
            },
            |check_source| {
                current.set("Korean");
                check_source();
                current.set("ABC");
                check_source();
            },
        );
        assert_eq!(current.get(), "ABC");
    }

    #[test]
    fn no_guard_for_ascii_missing_or_unselectable_sources() {
        for (old, new) in [(Some(1), Some(1)), (None, Some(1)), (Some(2), None)] {
            with_ascii(
                || old,
                || new,
                |_| panic!("unexpected switch"),
                |_| panic!(),
            );
        }
        let attempts = Cell::new(0);
        with_ascii(
            || Some(2),
            || Some(1),
            |_| {
                attempts.set(attempts.get() + 1);
                false
            },
            |_| panic!("failed switch must not wait"),
        );
        assert_eq!(attempts.get(), 1);
    }
}
