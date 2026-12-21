//! Registers off-UI startup ownership before spawn. AppKit may skip
//! ExitRequested and go straight to Exit, so cleanup cannot await a UI task.
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Condvar, Mutex, MutexGuard,
};

struct State<T> {
    opening: bool,
    ready: Option<Arc<T>>,
}

pub struct Ownership<T> {
    cancelled: AtomicBool,
    live: Mutex<State<T>>,
    idle: Condvar,
}

impl<T> Default for Ownership<T> {
    fn default() -> Self {
        Self {
            cancelled: AtomicBool::new(false),
            live: Mutex::new(State {
                opening: false,
                ready: None,
            }),
            idle: Condvar::new(),
        }
    }
}

pub struct Opening<'app, T>(&'app Ownership<T>);

impl<T> Ownership<T> {
    fn lock(&self) -> MutexGuard<'_, State<T>> {
        self.live
            .lock()
            .unwrap_or_else(|poison| poison.into_inner())
    }

    pub fn begin(&self) -> Option<Opening<'_, T>> {
        let mut live = self.lock();
        if self.cancelled() || live.opening || live.ready.is_some() {
            return None;
        }
        live.opening = true;
        Some(Opening(self))
    }

    pub fn cancelled(&self) -> bool {
        self.cancelled.load(Ordering::SeqCst)
    }

    pub fn cancel(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
    }

    pub fn current(&self) -> Option<Arc<T>> {
        if self.cancelled() {
            return None;
        }
        self.lock().ready.as_ref().map(Arc::clone)
    }

    /// Main-thread Exit may block here, but the startup owner works entirely
    /// on a blocking worker and never waits for a main-thread callback.
    pub fn cancel_and_take(&self) -> Option<Arc<T>> {
        self.cancel();
        let mut live = self.lock();
        while live.opening {
            live = self
                .idle
                .wait(live)
                .unwrap_or_else(|poison| poison.into_inner());
        }
        live.ready.take()
    }
}

impl<T> Opening<'_, T> {
    pub fn publish(&self, value: T) -> bool {
        let mut live = self.0.lock();
        if self.0.cancelled() {
            drop(live);
            drop(value); // cleanup *before* Opening drops and signals Exit
            return false;
        }
        live.ready = Some(Arc::new(value));
        true
    }
}

impl<T> Drop for Opening<'_, T> {
    fn drop(&mut self) {
        self.0.lock().opening = false;
        self.0.idle.notify_all();
    }
}
