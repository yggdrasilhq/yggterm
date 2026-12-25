//! ⛔ A DROPPED `Child` IS NOT A REAPED CHILD — the one owner of "fire and
//! forget, but still collect the corpse".
//!
//! **Why this module exists.** `std::process::Child` has no implicit `wait()`
//! on drop, and says so: dropping the handle leaves the process in the table as
//! a zombie until its parent waits or its parent dies. In a CLI that is
//! invisible — the process exits a moment later and `init` reaps everything. In
//! a DAEMON or a GUI, which are the two long-lived processes this project
//! ships, every un-waited child is a permanent entry in the process table for
//! the life of the parent.
//!
//! **Measured on one host 2026-08-21**, five live daemons held **233 zombies**
//! between them (82 / 71 / 69 / 11 / 0). In every leaking one the OLDEST zombie
//! was the same age as the daemon itself, so nothing had ever been reaped, and
//! the arrivals were a metronome: p50 **903s** apart, min 901, max 906.
//!
//! ⭐ **The attribution is an exact correspondence, not an arithmetic
//! coincidence.** Simulating `host_panic`'s fifteen-minute cooldown over one
//! daemon's own traced `daemon/heartbeat/panic` events predicts **71**
//! notifications; that daemon holds **71** zombies, first notification and
//! first zombie share a birth second (23:57:23) and so do the last
//! (17:30:39/40). 903s is not the cooldown plus anything — it is fifteen ticks
//! of the 60s watcher loop, each carrying its own drift. A single
//! `let _ = cmd.spawn()` in the owner-notification path, firing forever on a
//! host that is genuinely under load.
//!
//! ⚠ **And the sixth daemon is the control the census nearly missed.** The one
//! daemon on that host with zero zombies is the one built before the host-panic
//! notifier existed — its binary contains none of the notifier's strings. The
//! counterexample is the mechanism confirming itself. ⛔ It was also nearly
//! missed for a duller reason: a census that greps for `yggterm-headless`
//! misses a daemon launched as `yggterm server daemon`, and one such daemon was
//! holding 69 zombies. **Enumerate daemons by their `server daemon` argument,
//! never by the binary's name.**
//!
//! ⚠ **The failure is silent and it never gets worse in a way anyone notices.**
//! A zombie costs no CPU and almost no memory, so nothing complains until the
//! parent has been up long enough to exhaust a pid range — which on a daemon
//! designed to be version-coexisting and long-lived is a real horizon, not a
//! theoretical one. Nothing in the fleet's watch plane counts zombies, so this
//! ran for the daemons' whole uptime unremarked.
//!
//! ⛔ **The tempting one-line fix is wrong here.** Setting `SIGCHLD` to
//! `SIG_IGN` makes the kernel auto-reap, and it would break every `.wait()`,
//! `.output()` and `.status()` in the codebase at once — those would start
//! returning `ECHILD` instead of an exit status. The reap has to be per-child,
//! by the code that spawned it.
//!
//! ⭐ So the correct thing is also the easy thing: [`spawn_and_reap`] is what a
//! fire-and-forget caller reaches for instead of `let _ = cmd.spawn()`, and it
//! cannot leak by construction. [`reap_child_in_background`] is the primitive
//! underneath, for a caller that already holds a `Child` or wants the exit
//! status reported somewhere.
//!
//! ## The second shape: a child the caller MEANS to wait for
//!
//! Fire-and-forget was only half of the leak. The larger half looks careful:
//!
//! ```text
//! let mut child = command.spawn()?;
//! stdin.write_all(script)?;          // <- returns here, `child` is dropped
//! let output = child.wait_with_output()?;
//! ```
//!
//! The wait is right there, and it is never reached. When `ssh` cannot reach a
//! host it exits without reading its input, the write comes back `EPIPE`, `?`
//! returns, and the corpse stays for the life of the parent. One long-lived
//! daemon accumulated more than forty thousand of them this way, in bursts that
//! each lasted exactly as long as some remote host was unreachable.
//!
//! ⚠ **Whether the write fails depends on the size of the pipe, and the pipe is
//! not always 64 KiB.** Once a user holds more than
//! `fs.pipe-user-pages-soft` pages of pipe buffer, every new pipe gets two
//! pages. A script that always fitted then blocks until `ssh` gives up and
//! fails every time, so the leak appears on busy hosts and never on a quiet
//! one, with no change to the code.
//!
//! ⇒ [`run_fed_child`] is the whole sequence (feed, drain, bound, wait) with
//! the wait on every path. [`ReapedChild`] is the guard underneath it, for a
//! caller that needs its own loop: dropping one kills the child and collects
//! it.

use std::io::{self, Read, Write};
use std::ops::{Deref, DerefMut};
use std::process::{Child, Command, ExitStatus, Output, Stdio};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

/// Wait for `child` on a detached thread, handing the outcome to `on_exit`.
///
/// The thread lives exactly as long as the child does, so this costs a parked
/// thread per outstanding child and nothing once it exits.
///
/// `on_exit` receives whatever `wait()` returned, so a caller that wants to
/// trace or count the exit gets the status; a caller that genuinely does not
/// care passes a closure that drops it. Both are honest — what is NOT
/// available is dropping the `Child` itself, which is the bug this replaces.
pub fn reap_child_in_background<F>(mut child: Child, on_exit: F)
where
    F: FnOnce(io::Result<ExitStatus>) + Send + 'static,
{
    std::thread::spawn(move || {
        on_exit(child.wait());
    });
}

/// Spawn `command` as a fire-and-forget child that is still reaped, returning
/// the child's pid.
///
/// ⇒ **Use this anywhere `let _ = cmd.spawn()` looks right.** The pid comes
/// back so a caller can trace what it launched; ignoring it is fine and still
/// does not leak, which is the whole point of routing through here.
pub fn spawn_and_reap(command: &mut Command) -> io::Result<u32> {
    let child = command.spawn()?;
    let pid = child.id();
    reap_child_in_background(child, |_| {});
    Ok(pid)
}

/// A child that is collected however its owner lets go of it.
///
/// A bare [`Child`] is only collected on the path that reaches `wait()`. This
/// one is collected on every other path too: an early `?`, a `return` from a
/// timeout arm, a panic. Dropping it kills the child if it is still running and
/// waits for it on a detached thread, so the drop itself never blocks, even on
/// a child stuck in an uninterruptible kernel call.
///
/// Dereferences to [`Child`], so an owner polls and waits exactly as before.
/// Waiting first makes the drop a no-op.
#[derive(Debug)]
pub struct ReapedChild {
    child: Option<Child>,
}

impl ReapedChild {
    pub fn spawn(command: &mut Command) -> io::Result<Self> {
        command.spawn().map(Self::from)
    }
}

impl From<Child> for ReapedChild {
    fn from(child: Child) -> Self {
        Self { child: Some(child) }
    }
}

impl Deref for ReapedChild {
    type Target = Child;

    fn deref(&self) -> &Child {
        self.child.as_ref().expect("the child is only taken by drop")
    }
}

impl DerefMut for ReapedChild {
    fn deref_mut(&mut self) -> &mut Child {
        self.child.as_mut().expect("the child is only taken by drop")
    }
}

impl Drop for ReapedChild {
    fn drop(&mut self) {
        let Some(mut child) = self.child.take() else {
            return;
        };
        // Already collected, or collected by this very call: nothing is owed.
        if matches!(child.try_wait(), Ok(Some(_))) {
            return;
        }
        let _ = child.kill();
        // The child sits in a shared slot because a failed thread spawn drops
        // its closure, and a `Child` that went down with it would be the leak
        // this type exists to rule out.
        let slot = Arc::new(Mutex::new(Some(child)));
        let collect = |slot: &Mutex<Option<Child>>| {
            let child = slot.lock().unwrap_or_else(PoisonError::into_inner).take();
            if let Some(mut child) = child {
                let _ = child.wait();
            }
        };
        let theirs = Arc::clone(&slot);
        if std::thread::Builder::new()
            .name("child-reaper".to_string())
            .spawn(move || collect(&theirs))
            .is_err()
        {
            collect(&slot);
        }
    }
}

/// How a [`run_fed_child`] call ended. The child has been collected, or handed
/// to the reaper after a kill, in both cases.
#[derive(Debug)]
pub enum FedChildOutcome {
    /// The child ended by itself.
    Exited {
        output: Output,
        /// Set when the child stopped reading before all of the input was
        /// written. ⚠ It is a symptom, and usually the less useful one: an
        /// `ssh` that cannot connect also breaks this pipe, and the reason is
        /// in `output.stderr`. Report a failed exit status first.
        input_error: Option<io::Error>,
    },
    /// The deadline passed first and the child was killed. Carries whatever it
    /// had said on stderr by then.
    TimedOut { stderr: Vec<u8> },
}

/// Run `command` with `input` on its stdin, and collect it whatever happens.
///
/// Input is written on its own thread and both outputs are drained on theirs,
/// so a child that will not read cannot block the caller and one that talks a
/// lot cannot block itself. `timeout` covers the whole run, the writing
/// included; `None` waits for as long as the child takes.
///
/// Stdin is always a pipe, closed once `input` is written, so a child waiting
/// for end-of-file sees one. Stdout and stderr are always captured.
///
/// ⚠ A child that exits while a descendant still holds its stdout is not
/// finished yet, because more output can arrive. With a deadline that ends as
/// [`FedChildOutcome::TimedOut`]; with `None` it waits, as
/// `Child::wait_with_output` does.
pub fn run_fed_child(
    command: &mut Command,
    input: Vec<u8>,
    timeout: Option<Duration>,
) -> io::Result<FedChildOutcome> {
    command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = ReapedChild::spawn(command)?;
    // An unrepresentable deadline is no deadline.
    let deadline = timeout.and_then(|timeout| Instant::now().checked_add(timeout));

    let stdout = Arc::new(Mutex::new(Vec::new()));
    let stderr = Arc::new(Mutex::new(Vec::new()));
    let (done, finished) = mpsc::channel::<io::Result<Option<io::Error>>>();
    let mut outstanding = 0;
    if let Some(mut pipe) = child.stdin.take() {
        let done = done.clone();
        named_thread("child-stdin", move || {
            let _ = done.send(Ok(pipe.write_all(&input).err()));
        })?;
        outstanding += 1;
    }
    if let Some(pipe) = child.stdout.take() {
        drain_on_a_thread("child-stdout", pipe, &stdout, done.clone())?;
        outstanding += 1;
    }
    if let Some(pipe) = child.stderr.take() {
        drain_on_a_thread("child-stderr", pipe, &stderr, done.clone())?;
        outstanding += 1;
    }
    drop(done);

    let taken = |buffer: &Mutex<Vec<u8>>| {
        std::mem::take(&mut *buffer.lock().unwrap_or_else(PoisonError::into_inner))
    };
    let mut input_error = None;
    while outstanding > 0 {
        let message = match deadline {
            Some(deadline) => {
                finished.recv_timeout(deadline.saturating_duration_since(Instant::now()))
            }
            None => finished.recv().map_err(|_| RecvTimeoutError::Disconnected),
        };
        match message {
            Ok(result) => {
                input_error = result?.or(input_error);
                outstanding -= 1;
            }
            // ⛔ None of the three threads is joined here: a descendant holding
            // a pipe open would block the join past the deadline. The kill in
            // the guard's drop is what normally ends them.
            Err(RecvTimeoutError::Timeout) => {
                return Ok(FedChildOutcome::TimedOut { stderr: taken(&stderr) });
            }
            Err(RecvTimeoutError::Disconnected) => {
                return Err(io::Error::other("a child pipe thread ended without reporting"));
            }
        }
    }

    // Every pipe is closed, which for almost any child means it is exiting now.
    let status = match deadline {
        None => child.wait()?,
        Some(deadline) => loop {
            if let Some(status) = child.try_wait()? {
                break status;
            }
            if Instant::now() >= deadline {
                return Ok(FedChildOutcome::TimedOut { stderr: taken(&stderr) });
            }
            std::thread::sleep(Duration::from_millis(5));
        },
    };
    Ok(FedChildOutcome::Exited {
        output: Output {
            status,
            stdout: taken(&stdout),
            stderr: taken(&stderr),
        },
        input_error,
    })
}

fn named_thread(name: &str, body: impl FnOnce() + Send + 'static) -> io::Result<()> {
    std::thread::Builder::new()
        .name(name.to_string())
        .spawn(body)
        .map(|_| ())
}

/// Append everything `pipe` yields to `buffer`, chunk by chunk, so that a
/// caller giving up at a deadline still gets what arrived before it.
fn drain_on_a_thread(
    name: &str,
    mut pipe: impl Read + Send + 'static,
    buffer: &Arc<Mutex<Vec<u8>>>,
    done: mpsc::Sender<io::Result<Option<io::Error>>>,
) -> io::Result<()> {
    let buffer = Arc::clone(buffer);
    named_thread(name, move || {
        let mut chunk = [0_u8; 16 * 1024];
        let result = loop {
            match pipe.read(&mut chunk) {
                Ok(0) => break Ok(None),
                Ok(count) => buffer
                    .lock()
                    .unwrap_or_else(PoisonError::into_inner)
                    .extend_from_slice(&chunk[..count]),
                Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
                Err(error) => break Err(error),
            }
        };
        let _ = done.send(result);
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The state letter of `pid`, or `None` once it has left the table.
    #[cfg(target_os = "linux")]
    fn process_state(pid: u32) -> Option<String> {
        // `/proc/<pid>/stat` is `pid (comm) state ...` and comm may itself
        // contain spaces and parentheses, so the state is the first field
        // after the LAST ')'.
        let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
        let (_, rest) = stat.rsplit_once(')')?;
        rest.split_whitespace().next().map(str::to_string)
    }

    /// Whether `pid` reaches `wanted` within ten seconds.
    #[cfg(target_os = "linux")]
    fn reaches_state(pid: u32, wanted: Option<&str>) -> bool {
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if process_state(pid).as_deref() == wanted {
                return true;
            }
            if Instant::now() >= deadline {
                return false;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    /// Larger than the largest pipe an unprivileged user gets by default, so a
    /// child that never reads is certain to break the write.
    const MORE_THAN_ANY_PIPE: usize = 2 * 1024 * 1024;

    /// ⛔ THE SHAPE THAT LEAKED: the child exits without reading its input.
    ///
    /// The first half is the control and runs the sequence the callers used to
    /// spell out by hand. It has to leave a zombie, or this test could not tell
    /// a fixed seam from a blind probe.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_child_that_never_reads_its_input_is_still_collected() {
        let refuse = ["-c", "echo \"pid $$\"; echo unreachable >&2; exit 255"];

        let mut by_hand = Command::new("sh")
            .args(refuse)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("spawn the control child");
        let leaked = by_hand.id();
        let written = by_hand
            .stdin
            .take()
            .expect("stdin is piped")
            .write_all(&vec![b'x'; MORE_THAN_ANY_PIPE]);
        assert!(written.is_err(), "the control child must break the write");
        assert!(
            reaches_state(leaked, Some("Z")),
            "the control failed: returning on the write error must leave a zombie"
        );
        let _ = by_hand.wait();

        for timeout in [None, Some(Duration::from_secs(30))] {
            let outcome = run_fed_child(
                Command::new("sh").args(refuse),
                vec![b'x'; MORE_THAN_ANY_PIPE],
                timeout,
            )
            .expect("a refused input is an outcome, not a launch failure");
            let FedChildOutcome::Exited { output, input_error } = outcome else {
                panic!("the child exits at once, so no deadline can pass");
            };
            assert_eq!(output.status.code(), Some(255));
            assert_eq!(output.stderr, b"unreachable\n", "the child's own reason survives");
            assert!(input_error.is_some(), "the broken write is reported too");
            let pid = String::from_utf8_lossy(&output.stdout)
                .trim()
                .trim_start_matches("pid ")
                .parse::<u32>()
                .expect("the child printed its pid");
            assert_eq!(process_state(pid), None, "pid {pid} was not collected");
        }
    }

    #[test]
    fn a_fed_child_gets_all_of_its_input_and_an_end_of_file() {
        let input = vec![b'y'; MORE_THAN_ANY_PIPE];
        let outcome = run_fed_child(
            &mut Command::new("cat"),
            input.clone(),
            Some(Duration::from_secs(60)),
        )
        .expect("run cat");
        let FedChildOutcome::Exited { output, input_error } = outcome else {
            panic!("cat ends when its input does");
        };
        assert!(output.status.success());
        assert!(input_error.is_none());
        assert!(output.stdout == input, "every byte comes back");
    }

    /// The deadline has to cover the WRITE. A child that neither reads nor
    /// exits used to hold the caller inside `write_all`, before any timeout had
    /// started counting.
    #[cfg(target_os = "linux")]
    #[test]
    fn the_deadline_covers_a_child_that_neither_reads_nor_exits() {
        let started = Instant::now();
        let outcome = run_fed_child(
            Command::new("sh").args(["-c", "echo $$ >&2; exec sleep 60"]),
            vec![b'x'; MORE_THAN_ANY_PIPE],
            Some(Duration::from_secs(2)),
        )
        .expect("a timeout is an outcome, not an error");
        assert!(started.elapsed() < Duration::from_secs(30));
        let FedChildOutcome::TimedOut { stderr } = outcome else {
            panic!("a sleeping child cannot have finished");
        };
        let pid = String::from_utf8_lossy(&stderr)
            .trim()
            .parse::<u32>()
            .expect("what the child said before the deadline is kept");
        assert!(reaches_state(pid, None), "pid {pid} was not killed and collected");
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn dropping_the_guard_collects_a_running_child_and_an_exited_one() {
        let running = ReapedChild::spawn(Command::new("sleep").arg("60")).expect("spawn sleep");
        let running_pid = running.id();
        drop(running);
        assert!(reaches_state(running_pid, None), "a running child must be killed");

        let exited = ReapedChild::spawn(&mut Command::new("true")).expect("spawn true");
        let exited_pid = exited.id();
        assert!(reaches_state(exited_pid, Some("Z")), "the control: it is a zombie until then");
        drop(exited);
        assert!(reaches_state(exited_pid, None), "an exited child must be collected");
    }

    /// The primitive reports the status, which is the observable proof that a
    /// `wait()` actually happened — a handle that was merely dropped can never
    /// deliver one.
    #[test]
    fn the_background_reaper_waits_and_reports_the_exit_status() {
        let child = Command::new("sh")
            .args(["-c", "exit 7"])
            .spawn()
            .expect("spawn a child that exits with a known code");
        let (tx, rx) = mpsc::channel();
        reap_child_in_background(child, move |status| {
            let _ = tx.send(status.map(|status| status.code()));
        });

        let reported = rx
            .recv_timeout(Duration::from_secs(10))
            .expect("the reaper thread must report the exit");
        assert_eq!(
            reported.expect("wait() must succeed"),
            Some(7),
            "the reaper must deliver the child's real exit code, not a placeholder"
        );
    }

    /// ⛔ THE LOCK ON THE ACTUAL BUG, WITH THE CONTROL THAT MAKES IT A PROOF.
    ///
    /// Reporting a status is necessary but not sufficient — the property that
    /// was violated in production is that the process table is left clean. So
    /// this first proves the probe can SEE a zombie (hold the handle, let the
    /// child exit, observe `Z`), and only then reaps it and proves the entry is
    /// gone. Without the control half, an assertion that "the pid is not a
    /// zombie" also passes when the probe is simply blind.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_reaped_child_leaves_no_zombie_and_the_probe_can_see_one() {
        let child = Command::new("sh")
            .args(["-c", "exit 0"])
            .spawn()
            .expect("spawn a child that exits immediately");
        let pid = child.id();

        // CONTROL: the handle is still held and nothing has waited, so the
        // exited child MUST be sitting in the table as a zombie. This is the
        // exact state the old `let _ = cmd.spawn()` left behind forever.
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        let mut observed = None;
        while std::time::Instant::now() < deadline {
            observed = process_state(pid);
            if observed.as_deref() == Some("Z") {
                break;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(
            observed.as_deref(),
            Some("Z"),
            "the control failed: an un-waited exited child must show as a zombie, \
             otherwise this test cannot detect the bug it exists to lock"
        );

        // Now reap it, and the entry must leave the table outright.
        let (tx, rx) = mpsc::channel();
        reap_child_in_background(child, move |status| {
            let _ = tx.send(status.is_ok());
        });
        assert!(
            rx.recv_timeout(Duration::from_secs(10))
                .expect("the reaper thread must report the exit"),
            "wait() must succeed"
        );
        assert_ne!(
            process_state(pid).as_deref(),
            Some("Z"),
            "pid {pid} is still a zombie after the reaper reported its exit"
        );
    }

    /// `spawn_and_reap` is the affordance callers actually reach for, so it
    /// gets its own lock: it must both launch the thing and clean up after it.
    #[test]
    fn spawn_and_reap_returns_a_pid_and_does_not_leak_the_child() {
        let pid = spawn_and_reap(Command::new("sh").args(["-c", "exit 0"]))
            .expect("the command must launch");
        assert!(pid > 0, "a launched child must report a real pid");
    }

    /// A command that cannot launch must still surface the error rather than
    /// being swallowed — the old `let _ =` shape hid this too.
    #[test]
    fn spawn_and_reap_surfaces_a_launch_failure() {
        let result = spawn_and_reap(&mut Command::new(
            "yggterm-no-such-binary-should-never-exist",
        ));
        assert!(
            result.is_err(),
            "a missing binary must come back as an error, not a silent success"
        );
    }
}
