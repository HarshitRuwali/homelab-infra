//! Admission control keyed by model name, with FIFO fairness.
//!
//! Waiters are admitted strictly from the head of one queue: the head enters when the
//! box is idle or already serves its model. A request therefore never overtakes an
//! earlier one that wants a different model.

use std::collections::VecDeque;
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;

use serde_json::Value;
use tokio::sync::oneshot;

struct Waiter {
    ticket: u64,
    model: Value,
    admit: oneshot::Sender<()>,
}

#[derive(Default)]
struct State {
    current: Option<Value>,
    active: usize,
    next_ticket: u64,
    queue: VecDeque<Waiter>,
}

impl State {
    /// Admit from the head of the queue for as long as the head may run now.
    fn pump(&mut self) {
        while let Some(head) = self.queue.front() {
            if self.active > 0 && self.current.as_ref() != Some(&head.model) {
                break;
            }
            let Some(waiter) = self.queue.pop_front() else {
                break;
            };
            if self.current.as_ref() != Some(&waiter.model) {
                info!("switching box to {}", display(&waiter.model));
            }
            self.current = Some(waiter.model);
            self.active += 1;
            // A receiver that is already gone releases the slot from its own drop.
            let _ = waiter.admit.send(());
        }
    }

    fn release(&mut self) {
        self.active = self.active.saturating_sub(1);
        if self.active == 0 {
            self.current = None;
        }
        self.pump();
    }
}

/// A model name as it appears in a log line: a string without its quotes.
pub fn display(model: &Value) -> String {
    model
        .as_str()
        .map_or_else(|| model.to_string(), str::to_owned)
}

#[derive(Default)]
pub struct Gate {
    state: Mutex<State>,
}

/// One admitted request. Dropping it gives the slot back.
pub struct Permit {
    gate: Arc<Gate>,
}

impl Drop for Permit {
    fn drop(&mut self) {
        self.gate.lock().release();
    }
}

/// A request that is waiting. Dropping it (timeout, client gone) leaves the queue, or
/// returns the slot if it was admitted in the meantime.
struct Queued<'a> {
    gate: &'a Gate,
    ticket: u64,
    armed: bool,
}

impl Drop for Queued<'_> {
    fn drop(&mut self) {
        if !self.armed {
            return;
        }
        let mut state = self.gate.lock();
        match state.queue.iter().position(|w| w.ticket == self.ticket) {
            Some(index) => {
                state.queue.remove(index);
                // Whoever was stuck behind this waiter may join the running batch now.
                state.pump();
            }
            None => state.release(),
        }
    }
}

impl Gate {
    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Wait for a slot for `model`. `None` when `timeout` passes first.
    pub async fn acquire(
        self: &Arc<Self>,
        model: Value,
        timeout: Option<Duration>,
    ) -> Option<Permit> {
        let (admit, mut admitted) = oneshot::channel();
        let ticket = {
            let mut state = self.lock();
            let ticket = state.next_ticket;
            state.next_ticket += 1;
            let swap = state
                .current
                .as_ref()
                .filter(|c| **c != model)
                .map(|c| (display(c), display(&model), state.active));
            state.queue.push_back(Waiter {
                ticket,
                model,
                admit,
            });
            state.pump();
            if let Some((current, wanted, active)) = swap {
                if state.queue.iter().any(|w| w.ticket == ticket) {
                    info!("queueing {wanted} behind in-flight {current} ({active} active)");
                }
            }
            ticket
        };
        let mut queued = Queued {
            gate: self,
            ticket,
            armed: true,
        };
        let outcome = match timeout {
            Some(limit) => tokio::time::timeout(limit, &mut admitted).await.ok()?,
            None => (&mut admitted).await,
        };
        outcome.ok()?;
        queued.armed = false;
        Some(Permit { gate: self.clone() })
    }

    /// `(current model, active requests, queued models)`
    pub fn snapshot(&self) -> (Option<Value>, usize, Vec<Value>) {
        let state = self.lock();
        let queued = state.queue.iter().map(|w| w.model.clone()).collect();
        (state.current.clone(), state.active, queued)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::future::Future;
    use std::pin::Pin;
    use std::task::{Context, Poll, Waker};

    type Acquire<'a> = Pin<Box<dyn Future<Output = Option<Permit>> + 'a>>;

    fn request<'a>(gate: &'a Arc<Gate>, model: &str) -> Acquire<'a> {
        Box::pin(gate.acquire(model.into(), None))
    }

    fn poll(future: &mut Acquire<'_>) -> Option<Permit> {
        match future
            .as_mut()
            .poll(&mut Context::from_waker(Waker::noop()))
        {
            Poll::Ready(permit) => Some(permit.expect("no timeout was set")),
            Poll::Pending => None,
        }
    }

    #[test]
    fn same_model_runs_concurrently() {
        let gate = Arc::new(Gate::default());
        let first = poll(&mut request(&gate, "a"));
        let second = poll(&mut request(&gate, "a"));
        assert!(first.is_some() && second.is_some());
        assert_eq!(gate.snapshot().1, 2);
        drop((first, second));
        assert_eq!(gate.snapshot(), (None, 0, vec![]));
    }

    #[test]
    fn waiting_model_is_not_starved() {
        let gate = Arc::new(Gate::default());
        let first = poll(&mut request(&gate, "a")).unwrap();
        let mut b = request(&gate, "b");
        let mut late_a = request(&gate, "a");
        assert!(poll(&mut b).is_none());
        assert!(poll(&mut late_a).is_none());
        assert_eq!(gate.snapshot().2, vec![Value::from("b"), Value::from("a")]);
        drop(first);
        let b = poll(&mut b).expect("b goes first");
        assert!(poll(&mut late_a).is_none());
        drop(b);
        assert!(poll(&mut late_a).is_some());
    }

    #[test]
    fn leaving_the_queue_unblocks_those_behind() {
        let gate = Arc::new(Gate::default());
        let _first = poll(&mut request(&gate, "a")).unwrap();
        let mut b = request(&gate, "b");
        let mut late_a = request(&gate, "a");
        assert!(poll(&mut b).is_none());
        assert!(poll(&mut late_a).is_none());
        drop(b);
        assert!(poll(&mut late_a).is_some());
    }

    #[test]
    fn admitted_but_abandoned_request_returns_its_slot() {
        let gate = Arc::new(Gate::default());
        let first = poll(&mut request(&gate, "a")).unwrap();
        let mut b = request(&gate, "b");
        assert!(poll(&mut b).is_none());
        drop(first); // b is admitted but never polled again
        assert_eq!(gate.snapshot().1, 1);
        drop(b);
        assert_eq!(gate.snapshot(), (None, 0, vec![]));
    }

    #[test]
    fn acquire_times_out_and_leaves_the_queue() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .unwrap();
        runtime.block_on(async {
            let gate = Arc::new(Gate::default());
            let held = gate.acquire("a".into(), None).await.unwrap();
            let limit = Some(Duration::from_millis(10));
            assert!(gate.acquire("b".into(), limit).await.is_none());
            assert_eq!(gate.snapshot(), (Some("a".into()), 1, vec![]));
            drop(held);
            let now = Some(Duration::ZERO);
            assert!(gate.acquire("b".into(), now).await.is_some());
        });
    }
}
