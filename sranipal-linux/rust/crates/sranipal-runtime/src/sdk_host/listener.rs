//! Own one cancellable accept loop and its bounded set of connection threads.
use crate::master_listener::MasterListener;
use std::{
    io,
    os::fd::{AsFd, BorrowedFd, OwnedFd},
    sync::Arc,
    thread::{self, JoinHandle},
};

struct Admission {
    listener: Arc<MasterListener>,
    token: u64,
    fd: OwnedFd,
}

impl Drop for Admission {
    fn drop(&mut self) {
        self.listener.release(self.token);
    }
}

pub(super) struct Endpoint {
    listener: Arc<MasterListener>,
    worker: Option<JoinHandle<io::Result<()>>>,
}

impl Endpoint {
    pub(super) fn start(
        listener: MasterListener,
        name: &'static str,
        serve: impl Fn(BorrowedFd<'_>) -> io::Result<()> + Send + Sync + 'static,
    ) -> io::Result<Self> {
        let listener = Arc::new(listener);
        let accept = listener.clone();
        let serve = Arc::new(serve);
        let worker = thread::Builder::new().name(name.into()).spawn(move || {
            let mut peers: Vec<JoinHandle<()>> = Vec::new();
            let result = loop {
                let (token, fd) = match accept.accept() {
                    Ok(Some(peer)) => peer,
                    Ok(None) => break Ok(()),
                    Err(error) => break Err(error),
                };
                // Finished threads have released their admissions. Reap their
                // handles so client churn cannot grow the shutdown list.
                peers.retain(|worker| !worker.is_finished());
                let peer = Admission {
                    listener: accept.clone(),
                    token,
                    fd,
                };
                let serve = serve.clone();
                if let Ok(worker) = thread::Builder::new().name(name.into()).spawn(move || {
                    let _ = serve(peer.fd.as_fd());
                    drop(peer);
                }) {
                    peers.push(worker);
                }
                // On spawn failure the closure is dropped, releasing the fd and token.
            };
            accept.stop();
            for peer in peers {
                let _ = peer.join();
            }
            result
        })?;
        Ok(Self {
            listener,
            worker: Some(worker),
        })
    }

    pub(super) fn port(&self) -> u16 {
        self.listener.port()
    }

    pub(super) fn running(&self) -> bool {
        self.worker
            .as_ref()
            .is_some_and(|worker| !worker.is_finished())
    }

    pub(super) fn stop(&self) {
        self.listener.stop();
    }

    pub(super) fn join(&mut self) -> io::Result<()> {
        self.stop();
        match self.worker.take() {
            Some(worker) => worker
                .join()
                .map_err(|_| io::Error::other("SDK listener panicked"))?,
            None => Ok(()),
        }
    }
}

impl Drop for Endpoint {
    fn drop(&mut self) {
        let _ = self.join();
    }
}
