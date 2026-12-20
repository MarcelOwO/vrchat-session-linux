//! Allocate handles in the same durable sequence used by the Python producer.
//! SQLite locking and filesystem I/O run outside the acquisition thread.
use std::{
    ffi::{c_char, c_int, c_void, CStr, CString},
    io,
    os::unix::ffi::OsStrExt,
    path::{Path, PathBuf},
    ptr,
    sync::mpsc::{sync_channel, Receiver, SyncSender, TryRecvError},
    thread::{self, JoinHandle},
};

type Callback =
    unsafe extern "C" fn(*mut c_void, c_int, *mut *mut c_char, *mut *mut c_char) -> c_int;

#[link(name = "sqlite3")]
unsafe extern "C" {
    fn sqlite3_open_v2(
        name: *const c_char,
        db: *mut *mut c_void,
        flags: c_int,
        vfs: *const c_char,
    ) -> c_int;
    fn sqlite3_close(db: *mut c_void) -> c_int;
    fn sqlite3_busy_timeout(db: *mut c_void, ms: c_int) -> c_int;
    fn sqlite3_exec(
        db: *mut c_void,
        sql: *const c_char,
        callback: Callback,
        data: *mut c_void,
        error: *mut *mut c_char,
    ) -> c_int;
}

struct Connection(*mut c_void);

impl Drop for Connection {
    fn drop(&mut self) {
        if !self.0.is_null() {
            // No statements escape sqlite3_exec. Closing rolls back any failed transaction.
            unsafe {
                sqlite3_close(self.0);
            }
        }
    }
}

// SQLite runs this only for RETURNING rows. A missing row means that the
// previous counter was corrupt or exhausted and must never be reset.
unsafe extern "C" fn record_handle(
    data: *mut c_void,
    n: c_int,
    values: *mut *mut c_char,
    _: *mut *mut c_char,
) -> c_int {
    if n != 1 || values.is_null() || unsafe { (*values).is_null() } {
        return 1;
    }
    let parsed = unsafe { CStr::from_ptr(*values) }
        .to_str()
        .ok()
        .and_then(|s| s.parse::<i32>().ok());
    match parsed {
        Some(handle) if handle > 0 => {
            // data is the unique, live handle output passed for this synchronous call.
            unsafe {
                *data.cast::<i32>() = handle;
            }
            0
        }
        _ => 1,
    }
}

fn reserve(path: &Path) -> Option<i32> {
    let name = CString::new(path.as_os_str().as_bytes()).ok()?;
    let mut db = Connection(ptr::null_mut());
    // SQLITE_OPEN_READWRITE | CREATE | NOFOLLOW. The parent directory and
    // endpoint are already owned by this user.
    if unsafe { sqlite3_open_v2(name.as_ptr(), &mut db.0, 0x01000006, ptr::null()) } != 0
        || unsafe { sqlite3_busy_timeout(db.0, 200) } != 0
    {
        return None;
    }
    let sql = c"BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS allocation (id INTEGER PRIMARY KEY CHECK (id=1), last_handle INTEGER NOT NULL);
        INSERT INTO allocation(id,last_handle) VALUES(1, 268435456 + (random() & 1073741823))
        ON CONFLICT(id) DO UPDATE SET last_handle=last_handle+1
        WHERE typeof(last_handle)='integer' AND last_handle BETWEEN 1 AND 2147483646
        RETURNING last_handle;
        COMMIT;";
    let mut handle: i32 = 0;
    // The SQL contains no client input. A handle is visible only after COMMIT succeeds.
    let status = unsafe {
        sqlite3_exec(
            db.0,
            sql.as_ptr(),
            record_handle,
            (&raw mut handle).cast(),
            ptr::null_mut(),
        )
    };
    (status == 0 && handle > 0).then_some(handle)
}

pub(super) struct Allocator {
    work: Option<SyncSender<()>>,
    results: Receiver<Option<i32>>,
    thread: Option<JoinHandle<()>>,
}

impl Allocator {
    pub(super) fn new(directory: &Path) -> io::Result<Self> {
        let db: PathBuf = directory.join("calibration-handles.sqlite3");
        let (work, jobs) = sync_channel(1);
        let (out, results) = sync_channel(1);
        let thread = thread::Builder::new()
            .name("eye-calib-handle".into())
            .spawn(move || {
                while jobs.recv().is_ok() {
                    if out.send(reserve(&db)).is_err() {
                        break;
                    }
                }
            })?;
        Ok(Self {
            work: Some(work),
            results,
            thread: Some(thread),
        })
    }

    pub(super) fn begin(&self) -> bool {
        self.work.as_ref().is_some_and(|tx| tx.try_send(()).is_ok())
    }

    pub(super) fn completion(&self) -> Option<Option<i32>> {
        match self.results.try_recv() {
            Ok(handle) => Some(handle),
            Err(TryRecvError::Empty) => None,
            Err(TryRecvError::Disconnected) => Some(None),
        }
    }
}

impl Drop for Allocator {
    fn drop(&mut self) {
        self.work.take();
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}
