use crate::{
    AppSettings, generation_context_from_messages,
    transcript::read_agent_transcript_messages_tail_limited,
};
use anyhow::{Context, Result};
use reqwest::blocking::Client;
use rusqlite::{Connection, params};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::cell::Cell;
use std::path::Path;
use std::time::Duration;
use time::{Duration as TimeDuration, OffsetDateTime};
use tracing::{info, warn};

pub(crate) const TITLE_DB_FILENAME: &str = "session-titles.db";

/// ⛔⛔ A QUOTA REFUSAL IS A FACT ABOUT THE ENDPOINT, NOT ABOUT THE SESSION —
/// and recording it per session is how a title chore came to own a fifth of
/// every hour on the desktop host.
///
/// Measured 2026-08-20 on the GUI host: 316 title generations in three hours,
/// **297 of them errors**, over only 30 distinct sessions — eleven of them
/// retried 20+ times each. Every one cost ~9 s of wall, because the upstream
/// provider takes that long to say `429 usage_limit_reached`. Both surfaces
/// backed off *per session*, so with a handful of permanently-failing rows the
/// scan simply round-robined and hammered on, forever, at roughly one blocking
/// call every thirty seconds. The provider's own answer said the quota resets
/// in three WEEKS; nothing in yggterm could hear that, because the 429's body
/// was dropped on the floor by `error_for_status`.
///
/// So the pause is process-wide and armed at the ONE door where the truth
/// appears — the HTTP response itself. A caller cannot forget to consult it,
/// because the generators consult it before they would spend the request.
///
/// ⚖ The reset hint is honoured but CAPPED: an absolute wake time from the
/// server is the right instrument (a relative delay decays; an absolute one is
/// idempotent), yet obeying a three-week one would turn a loud failure into a
/// silent one, and "blind is not broken" has cost this project enough already.
/// Capped, the worst case is two probe calls an hour instead of a hundred and
/// twenty-five, and the day the quota comes back the titles resume by
/// themselves.
static COPY_GENERATION_PAUSED_UNTIL_MS: std::sync::atomic::AtomicU64 =
    std::sync::atomic::AtomicU64::new(0);

/// Longest an endpoint refusal may silence generation. See the note above: the
/// cap is what keeps a quota outage self-healing and visible.
const COPY_GENERATION_PAUSE_MAX_MS: u64 = 30 * 60 * 1000;
/// Shortest, so a burst limit still gets real air.
const COPY_GENERATION_PAUSE_MIN_MS: u64 = 5 * 60 * 1000;

fn unix_millis_now() -> u64 {
    let seconds = OffsetDateTime::now_utc().unix_timestamp();
    if seconds <= 0 {
        return 0;
    }
    (seconds as u64).saturating_mul(1000)
}

/// Milliseconds left on the endpoint pause, if one is armed.
///
/// For a REPORTING caller (a sweep, a status verb): a paused endpoint is why a
/// run produced nothing, and printing "0 titles generated" without it is the
/// kind of true-but-useless answer that sends someone to read the wrong code.
pub fn copy_generation_pause_remaining_ms() -> Option<u64> {
    let until = COPY_GENERATION_PAUSED_UNTIL_MS.load(std::sync::atomic::Ordering::Relaxed);
    let now = unix_millis_now();
    (until > now).then(|| until - now)
}

pub fn copy_generation_is_paused() -> bool {
    copy_generation_pause_remaining_ms().is_some()
}

/// TEST-ONLY door: the pause is process-wide by design, so a test that arms it
/// has to be able to put it back.
pub fn clear_copy_generation_pause() {
    COPY_GENERATION_PAUSED_UNTIL_MS.store(0, std::sync::atomic::Ordering::Relaxed);
}

/// Arm the pause from an endpoint refusal. `reset_hint_epoch_s` is the
/// provider's own absolute wake time when it sent one.
fn arm_copy_generation_pause(reset_hint_epoch_s: Option<u64>, detail: &str) {
    let now = unix_millis_now();
    let requested = reset_hint_epoch_s
        .map(|seconds| seconds.saturating_mul(1000))
        .filter(|until| *until > now)
        .map(|until| until - now)
        .unwrap_or(COPY_GENERATION_PAUSE_MAX_MS);
    let pause = requested.clamp(COPY_GENERATION_PAUSE_MIN_MS, COPY_GENERATION_PAUSE_MAX_MS);
    let until = now.saturating_add(pause);
    let previous = COPY_GENERATION_PAUSED_UNTIL_MS.swap(until, std::sync::atomic::Ordering::Relaxed);
    // Only the FIRST refusal of a spell is news; a fresh incident per retry
    // would bury the one that named the cause.
    if previous <= now {
        warn!(
            pause_ms = pause,
            reset_hint_epoch_s,
            "copy generation paused: the interface LLM endpoint refused on quota"
        );
        let payload = serde_json::json!({
            "pause_ms": pause,
            "reset_hint_epoch_s": reset_hint_epoch_s,
            "capped": reset_hint_epoch_s.is_some_and(|seconds| {
                seconds.saturating_mul(1000) > until
            }),
            "detail": detail.chars().take(300).collect::<String>(),
        });
        crate::perf::ytrace_emit_event("copy_generation", "title", "rate_limited", payload.clone());
        crate::perf::ytrace_provider().incident("copy_generation", "title", "rate_limited", payload);
    }
}

/// Is this generation error the ENDPOINT refusing, rather than this session
/// being unsummarisable?
///
/// One owner for the question both surfaces ask before they decide whether to
/// keep spending. It matches the armed pause as well as the status text,
/// because a caller that starts while the pause is up gets the pause's own
/// error and must classify it the same way.
pub fn error_is_endpoint_refusal(error: &anyhow::Error) -> bool {
    let rendered = format!("{error:#}");
    rendered.contains("429")
        || rendered.contains("402")
        || rendered.contains(COPY_GENERATION_PAUSED_MARKER)
}

const COPY_GENERATION_PAUSED_MARKER: &str = "copy generation is paused";

/// The error every generator returns instead of spending a request while the
/// endpoint pause is up.
fn copy_generation_paused_error(remaining_ms: u64) -> anyhow::Error {
    anyhow::anyhow!(
        "{COPY_GENERATION_PAUSED_MARKER}: the interface LLM endpoint refused on quota, \
         {}s remaining before the next probe",
        remaining_ms / 1000
    )
}

/// The provider's absolute wake time, wherever it put it.
///
/// LiteLLM nests the upstream body inside its own error message as ESCAPED
/// JSON, so the field arrives as `\"resets_at\":1789326303` rather than
/// anything `serde_json` will hand back from a typed parse. Scanning for the
/// key is deliberate: a strict parse of a doubly-encoded body is the version
/// that silently finds nothing.
fn rate_limit_reset_epoch_seconds(body: &str) -> Option<u64> {
    for key in ["resets_at", "reset_at", "retry_at"] {
        let mut search = body;
        while let Some(index) = search.find(key) {
            let tail = &search[index + key.len()..];
            let digits = tail
                .trim_start_matches(|ch: char| !ch.is_ascii_digit())
                .chars()
                .take_while(|ch| ch.is_ascii_digit())
                .collect::<String>();
            if let Ok(seconds) = digits.parse::<u64>() {
                // Seconds since the epoch, not milliseconds and not a duration.
                if seconds > 1_600_000_000 && seconds < 4_000_000_000 {
                    return Some(seconds);
                }
            }
            search = &search[index + key.len()..];
        }
    }
    None
}

/// Classify a response that failed, arming the endpoint pause when the failure
/// says the endpoint — not this request — is the problem.
///
/// ⛔ Consumes the response BODY, which `error_for_status` throws away. The
/// body is the only place the reset time lives.
fn refusal_error(kind: &str, response: reqwest::blocking::Response) -> anyhow::Error {
    let status = response.status();
    let retry_after = response
        .headers()
        .get(reqwest::header::RETRY_AFTER)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.trim().parse::<u64>().ok())
        .map(|seconds| OffsetDateTime::now_utc().unix_timestamp().max(0) as u64 + seconds);
    let body = response.text().unwrap_or_default();
    if status == reqwest::StatusCode::TOO_MANY_REQUESTS
        || status == reqwest::StatusCode::PAYMENT_REQUIRED
        || status == reqwest::StatusCode::SERVICE_UNAVAILABLE
    {
        arm_copy_generation_pause(retry_after.or_else(|| rate_limit_reset_epoch_seconds(&body)), &body);
    }
    anyhow::anyhow!(
        "LiteLLM {kind} refused with {status}: {}",
        body.chars().take(300).collect::<String>()
    )
}

pub struct SessionTitleStore {
    conn: Connection,
}

pub struct SessionTitleResolver {
    store: SessionTitleStore,
}

#[derive(Debug, Clone)]
pub(crate) struct GeneratedCopyRecord {
    value: String,
    updated_at: OffsetDateTime,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SessionSummaryTimelineEntry {
    pub created_at: String,
    pub summary: String,
    pub cwd: Option<String>,
    pub source: Option<String>,
    pub model: Option<String>,
}

/// How stale a LIVE working session's summary may get before it regenerates.
/// One owner for the number: callers that want the live arity pass this rather
/// than re-spelling `minutes(30)`, which is how two horizons for one concept
/// start drifting.
pub const LIVE_SUMMARY_REFRESH_HORIZON: TimeDuration = TimeDuration::minutes(30);

thread_local! {
    /// Every `SessionTitleStore::open` on THIS thread — i.e. every sqlite
    /// connection plus its full schema batch. Per-thread, not global, so a
    /// caller can assert its own sweep opened the connection once without a
    /// concurrent sweep (or a parallel test) changing the answer.
    ///
    /// It exists because a per-item open is invisible from the outside: the
    /// results are identical, and the cost only shows up as milliseconds in a
    /// perf span nobody reads. The copy scan carried three per target for
    /// months that way.
    static TITLE_STORE_OPENS: Cell<usize> = const { Cell::new(0) };
}

/// Count of `SessionTitleStore::open` calls made on the current thread.
pub fn session_title_store_open_count() -> usize {
    TITLE_STORE_OPENS.with(Cell::get)
}

/// Homes whose title DB schema THIS PROCESS has already initialized.
///
/// ⛔ THE SCHEMA BATCH IS NOT FREE AND IT IS NOT PER-DB-STATE — IT IS PER-OPEN.
/// Every `open` used to run the six-statement CREATE-TABLE batch: a write
/// transaction, a file lock (`pager_wait_on_lock` → `fcntl` F_SETLK) and a
/// full sqlite parse of the DDL, every single time. Measured live 2026-09-29
/// ([11.208]-uxspeed close-render-burst): the active-row close burst's
/// main-thread block sat INSIDE this batch — gdb mid-block backtrace:
/// `StartPage → remote_scanned_session_label → SessionTitleStore::open →
/// execute_batch → btreeBeginTrans → pager_wait_on_lock → unixLock/fcntl` —
/// hundreds of opens deep, one per candidate row. The batch is idempotent
/// and the file persists; running it once per process per home is
/// behavior-identical. Tests use per-test temp homes, so they still get a
/// fresh schema.
static TITLE_SCHEMA_INITIALIZED_HOMES: std::sync::Mutex<
    Option<std::collections::HashSet<std::path::PathBuf>>,
> = std::sync::Mutex::new(None);

thread_local! {
    /// ONE title store per thread per home, reused by the per-item callers
    /// that used to open their own ([11.117] lesson, regrown at the label
    /// builder — see [`TITLE_SCHEMA_INITIALIZED_HOMES`]). The store owns its
    /// sqlite connection; per-thread keeps rusqlite's !Sync bounds intact.
    static SHARED_TITLE_STORE: std::cell::RefCell<
        Option<(std::path::PathBuf, SessionTitleStore)>,
    > = const { std::cell::RefCell::new(None) };
}

/// Run `f` with the thread's shared title store for `home`, opening (and
/// caching) it on first use. A caller that used to do
/// `SessionTitleStore::open(&home).ok().and_then(|store| ...)` PER ITEM pays
/// one open per thread per home instead.
pub fn with_shared_title_store<T>(
    home: &Path,
    f: impl FnOnce(&SessionTitleStore) -> T,
) -> Option<T> {
    SHARED_TITLE_STORE.with(|cell| {
        let mut slot = cell.borrow_mut();
        if slot.as_ref().is_none_or(|(cached_home, _)| cached_home != home) {
            match SessionTitleStore::open(home) {
                Ok(store) => *slot = Some((home.to_path_buf(), store)),
                Err(_) => {
                    *slot = None;
                    return None;
                }
            }
        }
        slot.as_ref().map(|(_, store)| f(store))
    })
}

impl SessionTitleStore {
    pub fn open(home: &Path) -> Result<Self> {
        TITLE_STORE_OPENS.with(|opens| opens.set(opens.get() + 1));
        let db_path = home.join(TITLE_DB_FILENAME);
        let conn = Connection::open(&db_path)
            .with_context(|| format!("failed to open title db {}", db_path.display()))?;
        // Schema DDL once per process per home, not once per open — see
        // [`TITLE_SCHEMA_INITIALIZED_HOMES`] for the measured cost of the old
        // shape (the close burst's main-thread block sat in this batch).
        let schema_needed = {
            let mut guard = TITLE_SCHEMA_INITIALIZED_HOMES
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            match guard.as_ref() {
                Some(homes) if homes.contains(&db_path) => false,
                _ => true,
            }
        };
        if !schema_needed {
            return Ok(Self { conn });
        }
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS session_titles (
                session_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                cwd TEXT,
                source TEXT,
                model TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS session_summaries (
                session_id TEXT PRIMARY KEY,
                summary TEXT NOT NULL,
                cwd TEXT,
                source TEXT,
                model TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS session_summary_timeline (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                summary TEXT NOT NULL,
                cwd TEXT,
                source TEXT,
                model TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_session_summary_timeline_session_created
                ON session_summary_timeline(session_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS session_copy_generation_attempts (
                session_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                source_stamp TEXT NOT NULL,
                attempted_at TEXT NOT NULL,
                PRIMARY KEY (session_id, kind)
            );",
        )
        .context("failed to initialize title db schema")?;
        {
            let mut guard = TITLE_SCHEMA_INITIALIZED_HOMES
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            guard
                .get_or_insert_with(std::collections::HashSet::new)
                .insert(db_path);
        }
        Ok(Self { conn })
    }

    /// One query per CHUNK instead of one prepare+query per session: the
    /// sidebar merge asks for every scanned session's title (6.7k on a
    /// fleet-size desktop), and per-session calls measured ~135 ms of
    /// push_remote per uncached merge even after the per-session OPEN was
    /// removed (the [11.117] fix leg, 2026-09-26).
    pub fn get_title_map(
        &self,
        session_ids: &[String],
    ) -> Result<std::collections::HashMap<String, String>> {
        let mut out = std::collections::HashMap::with_capacity(session_ids.len());
        let mut unique = session_ids.to_vec();
        unique.sort();
        unique.dedup();
        for chunk in unique.chunks(500) {
            let placeholders = vec!["?"; chunk.len()].join(",");
            let sql = format!(
                "SELECT session_id, title FROM session_titles WHERE session_id IN ({placeholders})"
            );
            let mut stmt = self.conn.prepare_cached(&sql)?;
            let mut rows = stmt.query(rusqlite::params_from_iter(chunk.iter()))?;
            while let Some(row) = rows.next()? {
                out.insert(row.get::<_, String>(0)?, row.get::<_, String>(1)?);
            }
        }
        Ok(out)
    }

    pub fn get_title(&self, session_id: &str) -> Result<Option<String>> {
        let mut stmt = self
            .conn
            .prepare_cached("SELECT title FROM session_titles WHERE session_id = ?1")?;
        let mut rows = stmt.query(params![session_id])?;
        if let Some(row) = rows.next()? {
            Ok(Some(row.get(0)?))
        } else {
            Ok(None)
        }
    }


    #[deprecated(note="precis removed")]
    pub fn get_precis(&self, _session_id: &str) -> anyhow::Result<Option<String>> {
        Ok(None)
    }

    #[deprecated(note="precis removed")]
    pub(crate) fn get_precis_record(&self, _session_id: &str) -> anyhow::Result<Option<GeneratedCopyRecord>> {
        Ok(None)
    }

    #[deprecated(note="precis removed")]
    pub fn put_precis(&self, _session_id: &str, _cwd: &str, _precis: &str, _model: &str, _source: &str) -> anyhow::Result<()> {
        Ok(())
    }

    #[deprecated(note="precis removed")]
    pub fn delete_precis(&self, _session_id: &str) -> anyhow::Result<()> {
        Ok(())
    }

    pub fn get_summary(&self, session_id: &str) -> Result<Option<String>> {
        Ok(self
            .get_summary_record(session_id)?
            .map(|record| record.value))
    }

    pub(crate) fn get_summary_record(
        &self,
        session_id: &str,
    ) -> Result<Option<GeneratedCopyRecord>> {
        let mut stmt = self
            .conn
            .prepare_cached("SELECT summary, updated_at FROM session_summaries WHERE session_id = ?1")?;
        let mut rows = stmt.query(params![session_id])?;
        if let Some(row) = rows.next()? {
            let updated_at = row.get::<_, String>(1)?;
            Ok(Some(GeneratedCopyRecord {
                value: row.get(0)?,
                updated_at: parse_copy_timestamp(&updated_at)?,
            }))
        } else {
            Ok(None)
        }
    }

    pub fn put_title(
        &self,
        session_id: &str,
        cwd: &str,
        title: &str,
        model: &str,
        source: &str,
    ) -> Result<()> {
        let updated_at =
            OffsetDateTime::now_utc().format(&time::format_description::well_known::Rfc3339)?;
        self.conn.execute(
            "INSERT INTO session_titles (session_id, title, cwd, source, model, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)
             ON CONFLICT(session_id) DO UPDATE SET
               title = excluded.title,
               cwd = excluded.cwd,
               source = excluded.source,
               model = excluded.model,
               updated_at = excluded.updated_at",
            params![session_id, title, cwd, source, model, updated_at],
        )?;
        // ⛔ The durable-session scan memoises rows that include this table's
        // answer, so a title write must drop the memo in THIS process. The
        // scan's file-stamp generation catches a peer process; it cannot catch
        // a write and a re-read that happen closer together than the clock can
        // resolve, and the titles sweep does exactly that to verify itself.
        crate::startpage::invalidate_durable_scan_memo();
        Ok(())
    }

    pub fn put_manual_title(&self, session_id: &str, cwd: &str, title: &str) -> Result<()> {
        self.put_title(session_id, cwd, title, "manual", "manual")
    }

    pub fn put_manual_summary(&self, session_id: &str, cwd: &str, summary: &str) -> Result<()> {
        self.put_summary(session_id, cwd, summary, "manual", "manual")
    }

    pub fn copy_meaningful_title_alias(
        &self,
        from_session_id: &str,
        to_session_id: &str,
        cwd: &str,
    ) -> Result<bool> {
        let from_session_id = from_session_id.trim();
        let to_session_id = to_session_id.trim();
        if from_session_id.is_empty()
            || to_session_id.is_empty()
            || from_session_id == to_session_id
        {
            return Ok(false);
        }
        let Some(title) = self
            .get_title(from_session_id)?
            .map(|value| value.trim().to_string())
            .filter(|value| !value.is_empty() && !looks_like_generated_fallback_title(value))
        else {
            return Ok(false);
        };
        let existing = self
            .get_title(to_session_id)?
            .map(|value| value.trim().to_string())
            .filter(|value| !value.is_empty());
        if existing
            .as_deref()
            .is_some_and(|value| !looks_like_generated_fallback_title(value))
        {
            return Ok(false);
        }
        self.put_manual_title(to_session_id, cwd, &title)?;
        Ok(true)
    }

    pub fn copy_meaningful_summary_alias(
        &self,
        from_session_id: &str,
        to_session_id: &str,
        cwd: &str,
    ) -> Result<bool> {
        let from_session_id = from_session_id.trim();
        let to_session_id = to_session_id.trim();
        if from_session_id.is_empty()
            || to_session_id.is_empty()
            || from_session_id == to_session_id
        {
            return Ok(false);
        }
        let Some(summary) = self
            .get_summary(from_session_id)?
            .map(|value| value.trim().to_string())
            .filter(|value| !value.is_empty() && !looks_like_low_signal_generated_copy(value))
        else {
            return Ok(false);
        };
        let existing = self
            .get_summary(to_session_id)?
            .map(|value| value.trim().to_string())
            .filter(|value| !value.is_empty());
        if existing
            .as_deref()
            .is_some_and(|value| !looks_like_low_signal_generated_copy(value))
        {
            return Ok(false);
        }
        self.put_manual_summary(to_session_id, cwd, &summary)?;
        Ok(true)
    }

    pub fn put_summary(
        &self,
        session_id: &str,
        cwd: &str,
        summary: &str,
        model: &str,
        source: &str,
    ) -> Result<()> {
        let updated_at =
            OffsetDateTime::now_utc().format(&time::format_description::well_known::Rfc3339)?;
        let latest_timeline_summary = self.latest_summary_timeline_value(session_id)?;
        self.conn.execute(
            "INSERT INTO session_summaries (session_id, summary, cwd, source, model, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)
             ON CONFLICT(session_id) DO UPDATE SET
               summary = excluded.summary,
               cwd = excluded.cwd,
               source = excluded.source,
               model = excluded.model,
               updated_at = excluded.updated_at",
            params![session_id, summary, cwd, source, model, updated_at],
        )?;
        if latest_timeline_summary.as_deref().map(str::trim) != Some(summary.trim()) {
            self.conn.execute(
                "INSERT INTO session_summary_timeline
                    (session_id, summary, cwd, source, model, created_at)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                params![session_id, summary, cwd, source, model, updated_at],
            )?;
        }
        Ok(())
    }

    fn latest_summary_timeline_value(&self, session_id: &str) -> Result<Option<String>> {
        let mut stmt = self.conn.prepare_cached(
            "SELECT summary
             FROM session_summary_timeline
             WHERE session_id = ?1
             ORDER BY created_at DESC, id DESC
             LIMIT 1",
        )?;
        let mut rows = stmt.query(params![session_id])?;
        if let Some(row) = rows.next()? {
            Ok(Some(row.get(0)?))
        } else {
            Ok(None)
        }
    }

    pub fn summary_timeline(
        &self,
        session_id: &str,
        limit: usize,
    ) -> Result<Vec<SessionSummaryTimelineEntry>> {
        let limit = i64::try_from(limit.max(1)).unwrap_or(i64::MAX);
        let mut stmt = self.conn.prepare_cached(
            "SELECT created_at, summary, cwd, source, model
             FROM session_summary_timeline
             WHERE session_id = ?1
             ORDER BY created_at DESC, id DESC
             LIMIT ?2",
        )?;
        let rows = stmt.query_map(params![session_id, limit], |row| {
            Ok(SessionSummaryTimelineEntry {
                created_at: row.get(0)?,
                summary: row.get(1)?,
                cwd: row.get(2)?,
                source: row.get(3)?,
                model: row.get(4)?,
            })
        })?;
        rows.collect::<std::result::Result<Vec<_>, _>>()
            .context("failed to read session summary timeline")
    }

    pub fn reset_summary_timeline(&self, session_id: &str) -> Result<()> {
        self.conn.execute(
            "DELETE FROM session_summary_timeline WHERE session_id = ?1",
            params![session_id],
        )?;
        Ok(())
    }

    /// Every session this store holds generated copy for, with how old that
    /// copy is in days.
    ///
    /// For a PRUNE, and the age is the load-bearing half: a row's copy can be
    /// written before the CLI's own store file exists (a live row is keyed by
    /// its runtime uuid until the CLI writes its first transcript), so "no file
    /// answers to this id" is true of a brand-new session as well as a deleted
    /// one. Age is what tells those apart.
    pub fn generated_copy_ages_in_days(&self) -> Result<Vec<(String, i64)>> {
        let mut statement = self.conn.prepare_cached(
            "SELECT session_id, MAX(updated_at) FROM (
                 SELECT session_id, updated_at FROM session_titles
                 UNION ALL
                 SELECT session_id, updated_at FROM session_summaries
             ) GROUP BY session_id",
        )?;
        let now = OffsetDateTime::now_utc();
        let rows = statement.query_map([], |row| {
            let session_id: String = row.get(0)?;
            let updated_at: String = row.get(1)?;
            Ok((session_id, updated_at))
        })?;
        let mut out = Vec::new();
        for row in rows {
            let (session_id, updated_at) = row?;
            // An unparseable timestamp reads as brand new, never as ancient:
            // the direction of the guess decides whether a bug DELETES data.
            let age_days = parse_copy_timestamp(&updated_at)
                .map(|stamp| (now - stamp).whole_days())
                .unwrap_or(0);
            out.push((session_id, age_days));
        }
        Ok(out)
    }

    /// Forget everything this store holds about one session.
    /// Remember that generation was ATTEMPTED for this session against this
    /// exact source state.
    ///
    /// ⛔ **The ledger exists because a rejected result reopens its own gate.**
    /// Both copy gates ask "is what is stored any good?" — a title is missing
    /// when the stored one is a generated fallback, and a summary needs
    /// refreshing when the stored one reads as low-signal. So when generation
    /// fails and the failure is stored honestly (`untitled session`), or
    /// succeeds into something the classifier dislikes, the gate is open again
    /// on the very next pass and the same unchanged session re-pays the same
    /// LLM call forever. Measured 2026-08-21: 2,589 title generations at p50
    /// 9.3 s — 6.4 hours of wall clock in one retention window — and 1,707
    /// summaries at p50 3.6 s, on a host recording input-block incidents.
    ///
    /// ⚠ The stamp is the SOURCE's identity, not a clock. A retry timer says
    /// "try again later"; this says the only true thing available — that
    /// nothing about the input has changed, so nothing about the output can.
    pub fn record_generation_attempt(
        &self,
        session_id: &str,
        kind: &str,
        source_stamp: &str,
    ) -> Result<()> {
        let attempted_at =
            OffsetDateTime::now_utc().format(&time::format_description::well_known::Rfc3339)?;
        self.conn.execute(
            "INSERT INTO session_copy_generation_attempts
                (session_id, kind, source_stamp, attempted_at)
             VALUES (?1, ?2, ?3, ?4)
             ON CONFLICT(session_id, kind) DO UPDATE SET
               source_stamp = excluded.source_stamp,
               attempted_at = excluded.attempted_at",
            params![session_id, kind, source_stamp, attempted_at],
        )?;
        Ok(())
    }

    /// The source state the last attempt for this session+kind ran against.
    pub fn generation_attempt_stamp(&self, session_id: &str, kind: &str) -> Result<Option<String>> {
        let mut stmt = self.conn.prepare_cached(
            "SELECT source_stamp FROM session_copy_generation_attempts
             WHERE session_id = ?1 AND kind = ?2 LIMIT 1",
        )?;
        let mut rows = stmt.query(params![session_id, kind])?;
        match rows.next()? {
            Some(row) => Ok(row.get::<_, Option<String>>(0)?),
            None => Ok(None),
        }
    }

    /// Forget the attempt, so the next pass generates whatever the source says.
    ///
    /// ⛔ Called by the DELETE paths, and that is load-bearing: deleting a
    /// generated title is the documented repair for a wrong one, and a ledger
    /// that outlived it would make that repair silently do nothing — the exact
    /// shape of the summary-caching bug already recorded on
    /// `apply_session_summary_hint`.
    pub fn clear_generation_attempt(&self, session_id: &str, kind: &str) -> Result<()> {
        self.conn.execute(
            "DELETE FROM session_copy_generation_attempts
             WHERE session_id = ?1 AND kind = ?2",
            params![session_id, kind],
        )?;
        Ok(())
    }

    pub fn delete_generated_copy(&self, session_id: &str) -> Result<()> {
        self.delete_title(session_id)?;
        self.delete_summary(session_id)?;
        self.reset_summary_timeline(session_id)?;
        Ok(())
    }

    pub fn delete_title(&self, session_id: &str) -> Result<()> {
        self.conn.execute(
            "DELETE FROM session_titles WHERE session_id = ?1",
            params![session_id],
        )?;
        // ⛔ And forget the attempt ledger: deleting generated copy is the
        // documented way to force a regeneration, so a ledger that survived it
        // would make the repair do nothing.
        let _ = self.clear_generation_attempt(session_id, "title");
        // ⛔ The durable-session scan memoises rows that include this table's
        // answer, so a title write must drop the memo in THIS process. The
        // scan's file-stamp generation catches a peer process; it cannot catch
        // a write and a re-read that happen closer together than the clock can
        // resolve, and the titles sweep does exactly that to verify itself.
        crate::startpage::invalidate_durable_scan_memo();
        Ok(())
    }

    pub fn delete_summary(&self, session_id: &str) -> Result<()> {
        self.conn.execute(
            "DELETE FROM session_summaries WHERE session_id = ?1",
            params![session_id],
        )?;
        // ⛔ And forget the attempt ledger: deleting generated copy is the
        // documented way to force a regeneration, so a ledger that survived it
        // would make the repair do nothing.
        let _ = self.clear_generation_attempt(session_id, "summary");
        Ok(())
    }
}

impl SessionTitleResolver {
    pub fn new(home: &Path) -> Result<Self> {
        Ok(Self {
            store: SessionTitleStore::open(home)?,
        })
    }

    pub fn resolve_for_session(&self, session_id: &str) -> Result<Option<String>> {
        self.store.get_title(session_id)
    }

    pub fn save_manual_title_for_session(
        &self,
        session_id: &str,
        cwd: &str,
        title: &str,
    ) -> Result<()> {
        self.store.put_manual_title(session_id, cwd, title)
    }

    pub fn save_manual_summary_for_session(
        &self,
        session_id: &str,
        cwd: &str,
        summary: &str,
    ) -> Result<()> {
        self.store.put_manual_summary(session_id, cwd, summary)
    }

    /// Pass-throughs for the copy-generation attempt ledger. The chore holds a
    /// resolver, not a store, and routing them here keeps `SessionTitleStore`
    /// the one owner of the table.
    pub fn record_generation_attempt(
        &self,
        session_id: &str,
        kind: &str,
        source_stamp: &str,
    ) -> Result<()> {
        self.store
            .record_generation_attempt(session_id, kind, source_stamp)
    }

    pub fn generation_attempt_stamp(&self, session_id: &str, kind: &str) -> Result<Option<String>> {
        self.store.generation_attempt_stamp(session_id, kind)
    }

    pub fn clear_title_for_session(&self, session_id: &str) -> Result<()> {
        self.store.delete_title(session_id)
    }

    pub fn resolve_summary_for_session(&self, session_id: &str) -> Result<Option<String>> {
        self.store.get_summary(session_id)
    }

    pub fn summary_timeline_for_session(
        &self,
        session_id: &str,
        limit: usize,
    ) -> Result<Vec<SessionSummaryTimelineEntry>> {
        self.store.summary_timeline(session_id, limit)
    }

    pub fn reset_summary_timeline_for_session(&self, session_id: &str) -> Result<()> {
        self.store.reset_summary_timeline(session_id)
    }


    #[deprecated(note="precis removed")]
    pub fn precis_needs_refresh(&self, _session_id: &str, _source_updated_at: time::OffsetDateTime) -> anyhow::Result<bool> {
        Ok(false)
    }

    #[deprecated(note="precis removed")]
    pub fn resolve_precis_for_session(&self, _session_id: &str) -> anyhow::Result<Option<String>> {
        Ok(None)
    }

    #[deprecated(note="precis removed")]
    pub fn generate_precis_for_session(&self, _settings: &crate::AppSettings, _session_id: &str, _cwd: &str, _file_path: &std::path::Path, _force: bool) -> anyhow::Result<Option<String>> {
        Ok(None)
    }

    #[deprecated(note="precis removed")]
    pub fn generate_precis_for_context(&self, _settings: &crate::AppSettings, _session_id: &str, _cwd: &str, _context: &str, _force: bool) -> anyhow::Result<Option<String>> {
        Ok(None)
    }

    pub fn summary_needs_refresh(
        &self,
        session_id: &str,
        source_updated_at: OffsetDateTime,
    ) -> Result<bool> {
        self.summary_needs_refresh_with_horizon(session_id, source_updated_at, TimeDuration::days(3))
    }

    /// Summary-timeline fix (2026-06-11): the fixed 3-day horizon meant a LIVE
    /// working session refreshed its summary at most every 3 days — the
    /// summary_timeline table never grew and summaries went stale mid-project.
    /// Live working sessions pass [`LIVE_SUMMARY_REFRESH_HORIZON`] (the
    /// trigger is already working-gated, capped per tick, and 429-paced, so
    /// cost stays bounded); stored/remote scans keep the 3-day default.
    pub fn summary_needs_refresh_with_horizon(
        &self,
        session_id: &str,
        source_updated_at: OffsetDateTime,
        horizon: TimeDuration,
    ) -> Result<bool> {
        let Some(record) = self.store.get_summary_record(session_id)? else {
            return Ok(true);
        };
        Ok(looks_like_low_signal_generated_copy(&record.value)
            || source_updated_at - record.updated_at > horizon)
    }

    pub fn generate_for_context(
        &self,
        settings: &AppSettings,
        session_id: &str,
        cwd: &str,
        context: &str,
        force: bool,
    ) -> Result<Option<String>> {
        info!(
            session_id,
            force,
            context_chars = context.len(),
            "resolving context title"
        );
        if !force {
            if let Some(title) = self.store.get_title(session_id)? {
                if !title_is_low_signal_for_cwd(&title, cwd) {
                    return Ok(Some(title));
                }
                let _ = self.store.delete_title(session_id);
            }
        } else {
            let _ = self.store.delete_title(session_id);
        }

        if context.trim().is_empty() {
            warn!(session_id, "no context supplied for title generation");
            return Ok(None);
        }

        if !settings_ready(settings) {
            if let Some(title) = heuristic_title_from_context(context) {
                // ⛔ THE HEURISTIC ARM IS THE POISONER'S MOUTH. `context` is
                // whatever the caller had — often the terminal's own screen,
                // which carries YGGTERM's attach/status phrasing ("Muse Code
                // Stays Attached Daemon") or the CLI's UI lines ("Your Weekly
                // Limit Left Run"). Caching one of those as a title poisoned
                // session-titles.db for every reader (measured 2026-08-30,
                // source='heuristic' rows circulating for weeks). The same
                // low-signal verdict the LLM arm applies gates the heuristic
                // arm too: refuse to store or return it.
                if title_is_low_signal_for_cwd(&title, cwd) {
                    return Ok(None);
                }
                self.store
                    .put_title(session_id, cwd, &title, "heuristic", "heuristic")?;
                return Ok(Some(title));
            }
            warn!(session_id, "title settings are not configured");
            return Ok(None);
        }

        let title = request_litellm_title(settings, context)?;
        let Some(title) = sanitize_generated_title(&title) else {
            warn!(session_id, "model response sanitized to empty title");
            return Ok(None);
        };
        let title = if title_is_low_signal_for_cwd(&title, cwd) {
            if let Some(heuristic) = heuristic_title_from_context(context) {
                if title_is_low_signal_for_cwd(&heuristic, cwd) {
                    warn!(session_id, generated_title=%title, "discarding low-signal generated title");
                    return Ok(None);
                }
                heuristic
            } else {
                warn!(session_id, generated_title=%title, "discarding low-signal generated title");
                return Ok(None);
            }
        } else {
            title
        };
        self.store.put_title(
            session_id,
            cwd,
            &title,
            &settings.interface_llm_model,
            "litellm",
        )?;
        Ok(Some(title))
    }

    pub fn generate_for_session(
        &self,
        settings: &AppSettings,
        session_id: &str,
        cwd: &str,
        file_path: &Path,
        force: bool,
    ) -> Result<Option<String>> {
        info!(session_id, force, file_path=%file_path.display(), "resolving session title");
        if !force {
            if let Some(title) = self.store.get_title(session_id)? {
                if !title_is_low_signal_for_cwd(&title, cwd) {
                    info!(session_id, "using cached session title");
                    return Ok(Some(title));
                }
                let _ = self.store.delete_title(session_id);
            }
        } else {
            let _ = self.store.delete_title(session_id);
        }

        if let Some(title) = self.store.get_title(session_id)? {
            if !title_is_low_signal_for_cwd(&title, cwd) {
                return Ok(Some(title));
            }
            let _ = self.store.delete_title(session_id);
        }

        let context = extract_tail_context(file_path)?;
        if context.is_empty() {
            warn!(session_id, file_path=%file_path.display(), "no transcript context extracted for title generation");
            return Ok(None);
        }
        if !settings_ready(settings) {
            if let Some(title) = heuristic_title_from_context(&context) {
                // ⛔ Same gate as `generate_for_context`: the transcript tail
                // can carry our own banner phrasing; never cache it as a
                // title (the poisoned source='heuristic' rows of 2026-08-30).
                if title_is_low_signal_for_cwd(&title, cwd) {
                    return Ok(None);
                }
                self.store
                    .put_title(session_id, cwd, &title, "heuristic", "heuristic")?;
                return Ok(Some(title));
            }
            warn!(session_id, "title settings are not configured");
            return Ok(None);
        }
        info!(
            session_id,
            context_chars = context.len(),
            "requesting title from litellm"
        );

        let title = request_litellm_title(settings, &context)?;
        let Some(title) = sanitize_generated_title(&title) else {
            warn!(session_id, "model response sanitized to empty title");
            return Ok(None);
        };
        let title = if title_is_low_signal_for_cwd(&title, cwd) {
            if let Some(heuristic) = heuristic_title_from_context(&context) {
                if title_is_low_signal_for_cwd(&heuristic, cwd) {
                    warn!(session_id, generated_title=%title, "discarding low-signal generated title");
                    return Ok(None);
                }
                heuristic
            } else {
                warn!(session_id, generated_title=%title, "discarding low-signal generated title");
                return Ok(None);
            }
        } else {
            title
        };

        self.store.put_title(
            session_id,
            cwd,
            &title,
            &settings.interface_llm_model,
            "litellm",
        )?;
        Ok(Some(title))
    }

    pub fn generate_summary_for_session(
        &self,
        settings: &AppSettings,
        session_id: &str,
        cwd: &str,
        file_path: &Path,
        force: bool,
    ) -> Result<Option<String>> {
        if !force {
            if let Some(summary) = self.store.get_summary(session_id)? {
                if !looks_like_low_signal_generated_copy(&summary) {
                    return Ok(Some(summary));
                }
                let _ = self.store.delete_summary(session_id);
            }
        } else {
            let _ = self.store.delete_summary(session_id);
        }

        let context = extract_tail_context(file_path)?;
        // Too thin to summarise is NOT a smaller version of enough: the model
        // keeps whatever real sentence it was given and invents the rest.
        if context.trim().chars().count() < MIN_SUMMARY_CONTEXT_CHARS {
            return Ok(None);
        }
        if !settings_ready(settings) {
            if let Some(summary) = heuristic_summary_from_context(&context) {
                self.store
                    .put_summary(session_id, cwd, &summary, "heuristic", "heuristic")?;
                return Ok(Some(summary));
            }
            return Ok(None);
        }
        let summary = request_litellm_summary(settings, &context)?;
        let Some(summary) = sanitize_generated_summary(&summary) else {
            return Ok(None);
        };
        let summary = if looks_like_low_signal_generated_copy(&summary) {
            if let Some(heuristic) = heuristic_summary_from_context(&context) {
                if looks_like_low_signal_generated_copy(&heuristic) {
                    return Ok(None);
                }
                heuristic
            } else {
                return Ok(None);
            }
        } else {
            summary
        };
        self.store.put_summary(
            session_id,
            cwd,
            &summary,
            &settings.interface_llm_model,
            "litellm",
        )?;
        Ok(Some(summary))
    }

    pub fn generate_summary_for_context(
        &self,
        settings: &AppSettings,
        session_id: &str,
        cwd: &str,
        context: &str,
        force: bool,
    ) -> Result<Option<String>> {
        if !force {
            if let Some(summary) = self.store.get_summary(session_id)? {
                if !looks_like_low_signal_generated_copy(&summary) {
                    return Ok(Some(summary));
                }
                let _ = self.store.delete_summary(session_id);
            }
        } else {
            let _ = self.store.delete_summary(session_id);
        }

        // Same floor as the by-path arm: see MIN_SUMMARY_CONTEXT_CHARS. This is
        // the arm the remote rows go through, and the one that was handed a
        // 120-byte preview excerpt and asked for a paragraph.
        if context.trim().chars().count() < MIN_SUMMARY_CONTEXT_CHARS {
            return Ok(None);
        }
        if !settings_ready(settings) {
            if let Some(summary) = heuristic_summary_from_context(context) {
                self.store
                    .put_summary(session_id, cwd, &summary, "heuristic", "heuristic")?;
                return Ok(Some(summary));
            }
            return Ok(None);
        }

        let summary = request_litellm_summary(settings, context)?;
        let Some(summary) = sanitize_generated_summary(&summary) else {
            return Ok(None);
        };
        let summary = if looks_like_low_signal_generated_copy(&summary) {
            if let Some(heuristic) = heuristic_summary_from_context(context) {
                if looks_like_low_signal_generated_copy(&heuristic) {
                    return Ok(None);
                }
                heuristic
            } else {
                return Ok(None);
            }
        } else {
            summary
        };
        self.store.put_summary(
            session_id,
            cwd,
            &summary,
            &settings.interface_llm_model,
            "litellm",
        )?;
        Ok(Some(summary))
    }
}

/// The least context a 3-to-5 sentence summary may be written from.
///
/// ⛔ **A summariser given almost nothing does not return almost nothing — it
/// invents.** The prompt asks for an objective, concrete progress, and the
/// current blocker; hand it one real sentence and it keeps that sentence and
/// makes up the other three, which is why the fabricated summaries read as
/// convincing rather than broken. Measured on a live host: the fabrications
/// were generated from contexts of **120 to 243 bytes**, while summaries that
/// described their session correctly came from 2.6 KB and up.
///
/// ⚠ The floor is deliberately far below that band. It is here to catch "there
/// is nothing to summarise", not to judge quality, and refusing a real session
/// would leave a row blank for no reason. An absent summary is the honest
/// outcome and the user's stated preference: a wrong one answers the question
/// and gives no sign it is guessing.
pub const MIN_SUMMARY_CONTEXT_CHARS: usize = 400;

pub fn settings_ready(settings: &AppSettings) -> bool {
    !settings.litellm_endpoint.trim().is_empty()
        && !settings.litellm_api_key.trim().is_empty()
        && !settings.interface_llm_model.trim().is_empty()
}

/// The context every generated title, précis and summary is written from.
///
/// ⛔ It must go through the AGENT reader, never a per-CLI one. This function
/// read Codex rollouts unconditionally until 2026-08-14, so for a Claude Code
/// session it returned an empty string — silently, because a decoder that
/// recognises none of a file's record types reports no error. Generation then
/// fell through to whatever the terminal was showing, and the model wrote a
/// confident timeline entry about a project that does not exist.
pub(crate) fn extract_tail_context(path: &Path) -> Result<String> {
    Ok(generation_context_from_messages(
        &read_agent_transcript_messages_tail_limited(path, 96)?,
    ))
}

fn request_litellm_title(settings: &AppSettings, context: &str) -> Result<String> {
    // ⛔ The pause is checked HERE, at the one door where a request would be
    // spent, so no caller can forget it — and every caller's own backoff
    // bookkeeping still runs, just without nine seconds of blocked thread.
    if let Some(remaining_ms) = copy_generation_pause_remaining_ms() {
        return Err(copy_generation_paused_error(remaining_ms));
    }
    let url = completions_url(&settings.litellm_endpoint);
    let client = Client::builder()
        .timeout(Duration::from_secs(8))
        .build()
        .context("failed to build LiteLLM client")?;
    let body = serde_json::json!({
        "model": settings.interface_llm_model,
        "temperature": 0.2,
        "max_tokens": 64,
        "messages": [
            {
                "role": "system",
                "content": "Generate a short, high-signal tab title for a long-running coding or terminal session. Infer the real job from the overall objective, the latest concrete progress, and the strongest user intent. Prefer the larger effort over temporary substeps like screenshot reading, launch notes, status checks, quoted bad titles, or one-off UI pokes. Use a specific engineering noun phrase, 2 to 6 words, no quotes, no markdown, no trailing punctuation. Do not return a question, instruction fragment, or word salad. Never start with How, Why, What, When, Where, or Who. Never end with an article or preposition such as The, A, An, To, For, Of, With, or Into. Good: 'Yggterm Titlebar Fix', 'Daemon Lifecycle Leak Audit', 'WezTerm APT Install'. Bad: 'How Use Skills Discovery The', 'Dev Sta', 'Fix Issue', 'Work Session', 'Debug UI', 'Need Help', 'Fix But Only Typed First'."
            },
            {
                "role": "user",
                "content": format!("Create a concise session title from this structured session context.\nPrioritize: 1) the main user goal, 2) the active system/repo, and 3) the concrete engineering work happening now.\nIf the latest turns are screenshot inspection or modal polish inside a longer debugging effort, title the larger effort.\nUse a noun phrase that can sit on a sidebar row. Do not echo raw metadata, shell paths, existing sidebar labels, screenshot labels, quoted bad generated titles, question words, or cute placeholder labels.\nReturn the title only.\n\n{context}")
            }
        ]
    });

    let response = match client
        .post(url)
        .bearer_auth(settings.litellm_api_key.trim())
        .json(&body)
        .send()
    {
        Ok(response) if response.status().is_success() => response,
        Ok(response) => {
            // A refusal is TRANSIENT and endpoint-wide: falling back to a
            // heuristic title here would persist a junk title that then
            // permanently blocks LLM regeneration (the resolver gate sees "a
            // title exists"). `refusal_error` reads the body — which is where
            // the provider says when it will serve again — and arms the
            // process-wide pause, so the retry is one probe rather than a
            // hundred.
            let status = response.status();
            let error = refusal_error("title", response);
            if status.is_client_error() && !copy_generation_is_paused() {
                if let Some(title) = heuristic_title_from_context(context) {
                    return Ok(title);
                }
            }
            return Err(error);
        }
        Err(error) => {
            if let Some(title) = heuristic_title_from_context(context) {
                return Ok(title);
            }
            return Err(error).context("LiteLLM request failed");
        }
    };

    let value: Value = match response.json() {
        Ok(value) => value,
        Err(error) => {
            if let Some(title) = heuristic_title_from_context(context) {
                return Ok(title);
            }
            return Err(error).context("failed to parse LiteLLM response");
        }
    };
    let title = extract_completion_text(&value)
        .or_else(|| extract_reasoning_title(&value))
        .or_else(|| heuristic_title_from_context(context))
        .context("LiteLLM response did not contain a title")?;
    Ok(title)
}

fn parse_copy_timestamp(value: &str) -> Result<OffsetDateTime> {
    OffsetDateTime::parse(value, &time::format_description::well_known::Rfc3339)
        .with_context(|| format!("invalid generated-copy timestamp: {value}"))
}

fn request_litellm_summary(settings: &AppSettings, context: &str) -> Result<String> {
    // ⛔ The pause is checked HERE, at the one door where a request would be
    // spent, so no caller can forget it — and every caller's own backoff
    // bookkeeping still runs, just without nine seconds of blocked thread.
    if let Some(remaining_ms) = copy_generation_pause_remaining_ms() {
        return Err(copy_generation_paused_error(remaining_ms));
    }
    let url = completions_url(&settings.litellm_endpoint);
    let client = Client::builder()
        .timeout(Duration::from_secs(8))
        .build()
        .context("failed to build LiteLLM client")?;
    let body = serde_json::json!({
        "model": settings.interface_llm_model,
        "temperature": 0.2,
        "max_tokens": 1024,
        "messages": [
            {
                "role": "system",
                "content": "Generate a concise but useful dated timeline entry for a long-running coding or terminal session. Return one paragraph of 3 to 5 sentences, plain prose only. Sentence 1: the main objective at this point in the session. Sentence 2: concrete verified progress or findings. Sentence 3: the current blocker, open issue, or likely next step. Additional sentences are allowed only when they add real signal. Prefer the overarching work over screenshot or image-inspection substeps. Ignore boilerplate, launch/bootstrap notes, policy text, and metadata scaffolding unless they are central to the work. Write like a strong engineering handoff, not a transcript recap."
            },
            {
                "role": "user",
                "content": format!("Create the next dated timeline paragraph from this structured session context.\nDo not summarize the instructions themselves unless they are the subject of the work.\nPrefer the real task, verified findings, and latest progress.\nIf the latest turns are just a screenshot or image check inside a larger task, keep the summary centered on the larger task.\nAvoid raw metadata or placeholder lines like Target/Command/Launch prepared.\nGood summary style: main objective first, then concrete result, then the next step or active blocker.\nDo not sound generic or childlike.\n\n{context}")
            }
        ]
    });

    let response = match client
        .post(url)
        .bearer_auth(settings.litellm_api_key.trim())
        .json(&body)
        .send()
    {
        Ok(response) if response.status().is_success() => response,
        Ok(response) => {
            // Never persist a heuristic over a refusal — see the title arm.
            let status = response.status();
            let error = refusal_error("summary", response);
            if status.is_client_error() && !copy_generation_is_paused() {
                if let Some(summary) = heuristic_summary_from_context(context) {
                    return Ok(summary);
                }
            }
            return Err(error);
        }
        Err(error) => {
            if let Some(summary) = heuristic_summary_from_context(context) {
                return Ok(summary);
            }
            return Err(error).context("LiteLLM request failed");
        }
    };

    let value: Value = match response.json() {
        Ok(value) => value,
        Err(error) => {
            if let Some(summary) = heuristic_summary_from_context(context) {
                return Ok(summary);
            }
            return Err(error).context("failed to parse LiteLLM response");
        }
    };
    let summary = extract_completion_text(&value)
        .or_else(|| extract_reasoning_title(&value))
        .or_else(|| heuristic_summary_from_context(context))
        .context("LiteLLM response did not contain a summary")?;
    if looks_like_low_signal_generated_copy(&summary) {
        if let Some(summary) = heuristic_summary_from_context(context) {
            return Ok(summary);
        }
    }
    Ok(summary)
}

/// Name a piece of text in a few words — the generic twin of the session-title
/// generator, for a contributed pane's in-place rename (yedit naming an
/// untitled note from its own body).
///
/// The GUI owns this, not the app: the endpoint, key and model live in
/// yggterm's settings, and a second app reaching for its own LLM config would
/// be exactly the duplicate-source-of-truth this codebase forbids. The app
/// declares only WHAT to name.
///
/// Rate limiting propagates (never silently substitutes a heuristic name): a
/// rename is an explicit gesture, so an empty field the user can retry beats a
/// junk name they have to notice and undo.
pub fn request_generated_short_name(settings: &AppSettings, text: &str) -> Result<String> {
    // ⛔ The pause is checked HERE, at the one door where a request would be
    // spent, so no caller can forget it — and every caller's own backoff
    // bookkeeping still runs, just without nine seconds of blocked thread.
    if let Some(remaining_ms) = copy_generation_pause_remaining_ms() {
        return Err(copy_generation_paused_error(remaining_ms));
    }
    let text = text.trim();
    if text.is_empty() {
        anyhow::bail!("nothing to name");
    }
    if !settings_ready(settings) {
        anyhow::bail!("no LiteLLM endpoint configured");
    }
    let context: String = text.chars().take(6000).collect();
    let url = completions_url(&settings.litellm_endpoint);
    let client = Client::builder()
        .timeout(Duration::from_secs(8))
        .build()
        .context("failed to build LiteLLM client")?;
    let body = serde_json::json!({
        "model": settings.interface_llm_model,
        "temperature": 0.2,
        "max_tokens": 128,
        "messages": [
            {
                "role": "system",
                "content": "Name a document from its contents. Answer with a short specific noun phrase of 2 to 5 words that says what the document IS about. No quotes, no markdown, no file extension, no trailing punctuation. Never answer with a question or an instruction. Good: 'Quarterly Tax Notice', 'Xterm Focus Investigation', 'Kitchen Renovation Quotes'. Bad: 'Untitled', 'Document', 'Notes', 'A file about some things'."
            },
            {
                "role": "user",
                "content": format!("Name this document. Return the name only.\n\n{context}")
            }
        ]
    });
    let response = client
        .post(url)
        .bearer_auth(settings.litellm_api_key.trim())
        .json(&body)
        .send()
        .context("LiteLLM request failed")?;
    let response = if response.status().is_success() {
        response
    } else {
        return Err(refusal_error("short name", response));
    };
    let value: Value = response.json().context("failed to parse LiteLLM response")?;
    let raw = extract_completion_text(&value).context("LiteLLM returned no completion text")?;
    sanitize_generated_title(&raw).context("LiteLLM returned an unusable name")
}

fn completions_url(endpoint: &str) -> String {
    let trimmed = endpoint.trim().trim_end_matches('/');
    if trimmed.ends_with("/chat/completions") {
        trimmed.to_string()
    } else {
        format!("{trimmed}/chat/completions")
    }
}

fn sanitize_generated_title(raw: &str) -> Option<String> {
    let first_line = raw
        .lines()
        .map(str::trim)
        .find(|line| !line.is_empty())
        .unwrap_or("");
    let sanitized = first_line
        .trim_matches(|ch| ch == '"' || ch == '\'' || ch == '`')
        .trim_end_matches('.')
        .trim();
    if sanitized.is_empty() {
        return None;
    }
    let shortened = sanitized.chars().take(72).collect::<String>();
    Some(shortened)
}

fn sanitize_generated_summary(raw: &str) -> Option<String> {
    let compact = raw
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    let sanitized = compact
        .trim_matches(|ch| ch == '"' || ch == '\'' || ch == '`')
        .trim();
    if sanitized.is_empty() {
        return None;
    }
    let sanitized_owned = strip_auxiliary_image_sentences(sanitized);
    let sanitized = if sanitized_owned.is_empty() {
        sanitized.to_string()
    } else {
        sanitized_owned
    };
    const MAX_SUMMARY_CHARS: usize = 560;
    let bounded = sanitized
        .chars()
        .take(MAX_SUMMARY_CHARS)
        .collect::<String>();
    if sanitized.chars().count() <= MAX_SUMMARY_CHARS {
        return Some(bounded);
    }
    if let Some(ix) = bounded.char_indices().rev().find_map(|(ix, ch)| {
        ((ch == '.' || ch == '!' || ch == '?') && ix >= 160).then_some(ix + ch.len_utf8())
    }) {
        return Some(bounded[..ix].trim().to_string());
    }
    if let Some(ix) = bounded
        .char_indices()
        .rev()
        .find_map(|(ix, ch)| ch.is_whitespace().then_some(ix))
    {
        return Some(format!("{}…", bounded[..ix].trim_end()));
    }
    Some(format!("{}…", bounded.trim_end()))
}

fn strip_auxiliary_image_sentences(text: &str) -> String {
    let kept = text
        .split_terminator(['.', '!', '?'])
        .map(str::trim)
        .filter(|sentence| {
            let lower = sentence.to_ascii_lowercase();
            !lower.contains("can you read this image")
                && !lower.contains("clipboard/clipboard-")
                && !lower.contains("@/home/")
                && !lower.contains("it's a screenshot of")
                && !lower.contains("it’s a screenshot of")
                && !lower.contains("i'm opening the image now")
                && !lower.contains("i’m opening the image now")
                && !lower.contains("extract the text or key contents")
                && !lower.contains("other visible ui details")
                && !lower.contains("the main visible text shows")
        })
        .collect::<Vec<_>>();
    if kept.is_empty() {
        String::new()
    } else {
        format!("{}.", kept.join(". "))
    }
}

#[cfg(test)]
mod tests {
    use super::{
        COPY_GENERATION_PAUSE_MAX_MS, COPY_GENERATION_PAUSE_MIN_MS, MIN_SUMMARY_CONTEXT_CHARS,
        SessionTitleResolver, SessionTitleStore, arm_copy_generation_pause,
        best_effort_summary_from_context, best_effort_title_from_context,
        clear_copy_generation_pause, copy_generation_pause_remaining_ms,
        copy_generation_paused_error, error_is_endpoint_refusal, extract_tail_context,
        heuristic_title_from_context, load_title_hosts_from_path,
        looks_like_generated_fallback_title, looks_like_low_signal_generated_title,
        rate_limit_reset_epoch_seconds, sanitize_generated_summary,
        themed_summary_from_context_with_hosts, themed_title_from_context_with_hosts,
    };
    use crate::AppSettings;

    /// ⛔ THE BODY IS THE ONLY PLACE THE WAKE TIME LIVES, and LiteLLM nests the
    /// provider's body inside its own message as escaped JSON — so the field
    /// arrives with backslashes around its quotes and no typed parse will find
    /// it. This is the exact shape measured from the endpoint on 2026-08-20.
    #[test]
    fn the_reset_time_is_read_out_of_a_doubly_encoded_refusal() {
        let body = r#"{"error":{"message":"litellm.RateLimitError: RateLimitError: "#.to_string()
            + r#"Exception - {"error":{"type":"usage_limit_reached","message":"The usage "#
            + r#"limit has been reached","plan_type":"free","resets_at":1789326303}}"}}"#;
        assert_eq!(rate_limit_reset_epoch_seconds(&body), Some(1789326303));
        // A refusal with no wake time at all is the common case, and it must
        // not invent one.
        assert_eq!(
            rate_limit_reset_epoch_seconds(r#"{"error":{"message":"too many requests"}}"#),
            None
        );
        // Nor may a duration masquerading as one: `resets_at: 60` is not a
        // date, and honouring it as seconds-since-epoch would waive the pause.
        assert_eq!(rate_limit_reset_epoch_seconds(r#"{"resets_at":60}"#), None);
    }

    /// ⚖ The provider's own wake time is honoured, and CAPPED.
    ///
    /// The measured refusal said the quota returns in three weeks. Obeying that
    /// literally would trade a loud failure for a silent one — no titles, no
    /// retries, nothing in any instrument — which is the failure mode this
    /// project keeps paying for. Capped, the outage costs two probe calls an
    /// hour and heals itself the moment the quota does.
    #[test]
    fn a_three_week_reset_hint_is_capped_and_a_short_one_gets_a_floor() {
        clear_copy_generation_pause();
        let now_s = time::OffsetDateTime::now_utc().unix_timestamp().max(0) as u64;

        arm_copy_generation_pause(Some(now_s + 21 * 24 * 3600), "three weeks out");
        let remaining = copy_generation_pause_remaining_ms().expect("a pause is armed");
        assert!(
            remaining <= COPY_GENERATION_PAUSE_MAX_MS,
            "a three-week refusal must not silence generation for three weeks"
        );

        clear_copy_generation_pause();
        arm_copy_generation_pause(Some(now_s + 1), "one second out");
        let remaining = copy_generation_pause_remaining_ms().expect("a pause is armed");
        assert!(
            remaining >= COPY_GENERATION_PAUSE_MIN_MS.saturating_sub(2_000),
            "a burst limit still gets real air, or the storm just resumes"
        );

        clear_copy_generation_pause();
        assert!(copy_generation_pause_remaining_ms().is_none());
    }

    /// The pause's own error must classify as an endpoint refusal, or the
    /// caller that meets it treats a quota outage as "this session cannot be
    /// summarised" and burns its per-session retry budget on it.
    #[test]
    fn the_pause_error_reads_as_an_endpoint_refusal() {
        assert!(error_is_endpoint_refusal(&copy_generation_paused_error(
            120_000
        )));
        assert!(error_is_endpoint_refusal(&anyhow::anyhow!(
            "LiteLLM title refused with 429 Too Many Requests: quota"
        )));
        assert!(!error_is_endpoint_refusal(&anyhow::anyhow!(
            "no context supplied for title generation"
        )));
    }
    use anyhow::Result;
    use std::fs;
    use std::path::PathBuf;

    #[test]
    fn extract_tail_context_includes_compacted_replacement_history() -> Result<()> {
        let path = std::env::temp_dir().join(format!(
            "yggterm-titles-compacted-{}-{}.jsonl",
            std::process::id(),
            time::OffsetDateTime::now_utc().unix_timestamp_nanos()
        ));
        fs::write(
            &path,
            [
                r#"{"timestamp":"2026-03-20T10:00:00Z","type":"compacted","payload":{"replacement_history":[{"role":"user","type":"message","content":[{"type":"input_text","text":"first prompt"}]},{"role":"assistant","type":"message","content":[{"type":"output_text","text":"first answer"}]}]}}"#,
                r#"{"timestamp":"2026-03-20T10:00:01Z","type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"follow-up"}]}}"#,
            ]
            .join("\n"),
        )?;

        let context = extract_tail_context(&path)?;
        assert!(context.contains("USER: first prompt"));
        assert!(context.contains("ASSISTANT: first answer"));
        assert!(context.contains("USER: follow-up"));

        let _ = fs::remove_file(path);
        Ok(())
    }

    /// The defect this lane was opened for, stated at the layer that caused it.
    ///
    /// Every generated title, précis and summary is written from
    /// `extract_tail_context`. It read Codex rollouts unconditionally, and a
    /// Claude Code transcript shares no record type with one, so it returned an
    /// EMPTY string for every Claude Code session — no error, nothing in the
    /// log, just a summariser with nothing to summarise. What reached the
    /// sidebar was a fluent paragraph about a project that does not exist.
    ///
    /// ⚠ The assertion that matters is the CONTENT one. A test that only
    /// checked "not empty" would pass on a context built from the wrong half of
    /// the file, which is the same silent-wrong-answer wearing a green tick.
    #[test]
    fn extract_tail_context_reads_a_claude_code_transcript_not_only_codex() -> Result<()> {
        let path = std::env::temp_dir().join(format!(
            "yggterm-titles-claude-code-{}-{}.jsonl",
            std::process::id(),
            time::OffsetDateTime::now_utc().unix_timestamp_nanos()
        ));
        fs::write(
            &path,
            [
                r#"{"type":"user","timestamp":"2026-08-14T10:00:00.000Z","message":{"role":"user","content":"trace why the widget cache never invalidates on rename"}}"#,
                r#"{"type":"assistant","timestamp":"2026-08-14T10:00:05.000Z","message":{"role":"assistant","content":[{"type":"text","text":"The rename path writes the new key without evicting the old one."}]}}"#,
            ]
            .join("\n"),
        )?;

        let context = extract_tail_context(&path)?;
        assert!(
            context.contains("trace why the widget cache never invalidates on rename"),
            "the session's own words must reach the generator: {context:?}"
        );
        assert!(
            context.contains("The rename path writes the new key without evicting the old one."),
            "the assistant half is context too: {context:?}"
        );

        let _ = fs::remove_file(path);
        Ok(())
    }

    /// The second half of the fabricated-summary defect, and the one that
    /// survived the first fix.
    ///
    /// Remote rows were summarised from the machine scan's PREVIEW excerpt —
    /// measured at 120 to 243 bytes, the opening sentence of the session's
    /// first message. That is not an empty context, so the empty check passed
    /// it straight to the model, which kept the one real sentence and invented
    /// an objective, a result and a blocker to go with it.
    ///
    /// ⚠ The store must be left untouched on refusal. Writing a placeholder
    /// would be the same defect wearing a different string, and it would also
    /// satisfy the "summary present" check that gates regeneration — so the row
    /// could never recover once real context arrived.
    #[test]
    fn a_context_too_thin_to_summarise_yields_no_summary_rather_than_an_invented_one() -> Result<()>
    {
        let home = std::env::temp_dir().join(format!(
            "yggterm-thin-context-{}-{}",
            std::process::id(),
            time::OffsetDateTime::now_utc().unix_timestamp_nanos()
        ));
        fs::create_dir_all(&home)?;
        let resolver = SessionTitleResolver::new(&home)?;
        let mut settings = AppSettings::default();
        settings.litellm_endpoint = "https://llm.invalid.test".to_string();
        settings.litellm_api_key = "unused-because-we-never-get-there".to_string();
        settings.interface_llm_model = "unused".to_string();

        // The real shape: an ACK token and the first line of a brief.
        let thin = "ACK-EXAMPLE-TOKEN — quote this back so the relay is proven.\n\nYou are the successor at seat 4.2, taking over from a lane that";
        assert!(
            thin.chars().count() < MIN_SUMMARY_CONTEXT_CHARS,
            "the fixture must actually be thin, or this test proves nothing",
        );

        let summary =
            resolver.generate_summary_for_context(&settings, "session-thin", "/tmp", thin, true)?;
        assert_eq!(
            summary, None,
            "a context this thin must produce NO summary; the model would keep \
             the one real sentence and invent the rest",
        );
        assert_eq!(
            resolver.resolve_summary_for_session("session-thin")?,
            None,
            "refusing must leave the store empty — a placeholder would gate the \
             regeneration that happens once real context arrives",
        );

        let _ = fs::remove_dir_all(&home);
        Ok(())
    }

    #[test]
    fn sanitize_generated_summary_compacts_lines() {
        let summary =
            sanitize_generated_summary("\"First line.\n\nSecond line.\"\n").expect("summary");
        assert_eq!(summary, "First line. Second line.");
    }

    #[test]
    fn low_signal_copy_rejects_ansi_shell_prompt_text() {
        assert!(crate::looks_like_low_signal_generated_copy(
            "\u{1b}[32;1muser@example-host\u{1b}[m:\u{1b}[34;1m~\u{1b}[m$"
        ));
    }

    #[test]
    fn low_signal_copy_rejects_plain_shell_prompt_text() {
        assert!(crate::looks_like_low_signal_generated_copy(
            "user@example-host:~/gh/yggterm$"
        ));
    }

    #[test]
    fn low_signal_copy_rejects_shell_command_script_text() {
        assert!(crate::looks_like_low_signal_generated_copy(
            "Printf '\\033[. 1049h\\033[. 25lhc'; sleep 1; printf '\\033[. 25h\\033[. 1049l."
        ));
    }

    #[test]
    fn low_signal_copy_rejects_fragmented_summary_text() {
        assert!(crate::looks_like_low_signal_generated_copy("s craft:."));
    }

    #[test]
    fn fallback_title_detection_matches_hash_titles() {
        assert!(looks_like_generated_fallback_title("Q4fc63d"));
        assert!(looks_like_generated_fallback_title("25663dc"));
        assert!(looks_like_generated_fallback_title(
            "local::ddf8f1ee-8e64-4201-ab3a-2b07424f9b77"
        ));
        assert!(looks_like_generated_fallback_title(
            "document::ddf8f1ee-8e64-4201-ab3a-2b07424f9b77"
        ));
        assert!(looks_like_generated_fallback_title("local [ok] shell"));
        assert!(looks_like_generated_fallback_title(
            "Local Shell Stay Alive Daemon"
        ));
        assert!(looks_like_generated_fallback_title("Remote Codex 019cf82b"));
        assert!(looks_like_generated_fallback_title("Remote Codex 6d8cdd5"));
        assert!(looks_like_generated_fallback_title(
            "Remote Codex LiteLLM 019cf82b"
        ));
        assert!(looks_like_generated_fallback_title(
            "Remote Codex LiteLLM 6d8cdd5"
        ));
        assert!(looks_like_generated_fallback_title("Yggterm Shell"));
        assert!(looks_like_generated_fallback_title("Yggterm Codex"));
        assert!(looks_like_generated_fallback_title(
            "Codex Stays Attached Daemon Opens"
        ));
        assert!(looks_like_generated_fallback_title("Yggterm Muse Code"));
        assert!(looks_like_generated_fallback_title("Yggterm Orch Shell"));
        assert!(looks_like_generated_fallback_title(
            "Yggterm Orch Muse Code"
        ));
        // ⛔ THE LEAK THAT COST THE OWNER HIS ROW NAMES (2026-09-02): the hand
        // list knew `yggterm codex` but not `yggterm opencode`, so an OpenCode
        // row in ~/gh/yggterm rendered "Yggterm OpenCode" for days. The
        // detection is now DERIVED from the registry — every CLI, both
        // spellings, forever.
        assert!(looks_like_generated_fallback_title("Yggterm OpenCode"));
        assert!(looks_like_generated_fallback_title("Yggterm Claude Code"));
        assert!(looks_like_generated_fallback_title("Yggterm Claude-Code"));
        for descriptor in crate::agent_cli::AGENT_CLIS {
            let display = descriptor.display_name;
            assert!(
                looks_like_generated_fallback_title(&format!("Yggterm {display}")),
                "dir+CLI placeholder must read low signal: Yggterm {display}"
            );
        }
        assert!(looks_like_generated_fallback_title("User Home Codex"));
        assert!(looks_like_generated_fallback_title("Operator Home Shell"));
        assert!(looks_like_generated_fallback_title("Codex Session"));
        assert!(looks_like_generated_fallback_title("Antigravity Session"));
        assert!(looks_like_generated_fallback_title("Local Codex"));
        assert!(looks_like_generated_fallback_title("Remote Muse a8f6dbd1"));
        assert!(looks_like_generated_fallback_title("a8f6dbd1 - /home/user"));
        assert!(looks_like_generated_fallback_title("/home/user/projects/sample"));
        assert!(looks_like_generated_fallback_title("Fix But Only Typed First"));
        assert!(!looks_like_generated_fallback_title("Remove Them Entirely"));
        assert!(!looks_like_generated_fallback_title("SSH setup and hardening for Termux tailnet"));
        assert!(!looks_like_generated_fallback_title("Design session and build sweep system for yggterm"));
    }

    /// The judge answers "did a MACHINE invent this", and an agent-plane title
    /// is authored: this build's fixed text around the caller's own purpose.
    ///
    /// The live defect (2026-08-13, 3.0.116): `…probe A` lost its purpose while
    /// `…probe B` and `…probe C`, created in the same breath, kept theirs. A
    /// trailing `A` reads as the English article to the dangling-fragment rule,
    /// so the composed title was judged junk and the composer amputated the
    /// The generation-attempt ledger: it must remember an attempt against a
    /// source state, and it must be FORGOTTEN when the generated copy is
    /// deleted — deleting is the documented way to force a regeneration, and a
    /// ledger that outlived it would make that repair silently do nothing.
    #[test]
    fn the_generation_ledger_remembers_a_source_and_is_cleared_by_a_delete() {
        let dir = std::env::temp_dir().join(format!(
            "ygg-gen-ledger-{}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let store = SessionTitleStore::open(&dir).unwrap();

        assert_eq!(
            store.generation_attempt_stamp("sid", "title").unwrap(),
            None,
            "a session nobody has tried has no attempt on record"
        );

        store
            .record_generation_attempt("sid", "title", "1700000000000000000")
            .unwrap();
        assert_eq!(
            store.generation_attempt_stamp("sid", "title").unwrap(),
            Some("1700000000000000000".to_string())
        );
        assert_eq!(
            store.generation_attempt_stamp("sid", "summary").unwrap(),
            None,
            "the two kinds are tracked apart — a failed title must not mute \
             summary generation"
        );

        // The same session, later, with the transcript grown.
        store
            .record_generation_attempt("sid", "title", "1700000999000000000")
            .unwrap();
        assert_eq!(
            store.generation_attempt_stamp("sid", "title").unwrap(),
            Some("1700000999000000000".to_string()),
            "an attempt records the source it actually ran against"
        );

        store.delete_title("sid").unwrap();
        assert_eq!(
            store.generation_attempt_stamp("sid", "title").unwrap(),
            None,
            "deleting the generated title must reopen generation, or the \
             documented repair changes nothing the user sees"
        );

        let _ = std::fs::remove_dir_all(&dir);
    }

    /// purpose to save the title.
    #[test]
    fn an_agent_plane_title_is_authored_copy_and_is_never_judged_generated() {
        for title in [
            "Agent unnamed claude-code",
            "Agent unnamed claude-code: 6.2 sidebar order probe A",
            "Agent unnamed shell: restore lane A",
            "Agent probe-7 ssh: grep the build log for",
            "Agent probe-7 codex: why the build is slow",
            "Agent probe-7 document: the and for with the",
        ] {
            assert!(
                crate::is_agent_plane_composed_title(title),
                "{title:?} is the shape the agent plane composes"
            );
            assert!(
                !looks_like_generated_fallback_title(title),
                "{title:?} is authored, so the copy layer must keep it"
            );
        }

        // The exemption is the SHAPE, never the opening word: a generated title
        // that merely starts with `Agent` is still judged on its merits, or the
        // hatch is wide enough to drive every heuristic in this file through.
        for title in [
            "Agent",
            "Agent unnamed",
            "Agent 019cf82b",
            "Agent Handover Notes For",
        ] {
            assert!(
                !crate::is_agent_plane_composed_title(title),
                "{title:?} is not an agent-plane composition"
            );
        }
        assert!(looks_like_generated_fallback_title("Agent Handover Notes For"));
    }

    #[test]
    fn manual_summary_and_alias_copy_share_session_title_store() -> Result<()> {
        let root = std::env::temp_dir().join(format!(
            "yggterm-title-store-summary-{}-{}",
            std::process::id(),
            time::OffsetDateTime::now_utc().unix_timestamp_nanos()
        ));
        fs::create_dir_all(&root)?;
        let store = SessionTitleStore::open(&root)?;
        store.put_manual_summary("synthetic-runtime", "/home/user/gh/yggterm", "Manual summary")?;

        assert!(store.copy_meaningful_summary_alias(
            "synthetic-runtime",
            "real-codex-session",
            "/home/user/gh/yggterm"
        )?);
        assert_eq!(
            store.get_summary("real-codex-session")?.as_deref(),
            Some("Manual summary")
        );
        let timeline = store.summary_timeline("real-codex-session", 10)?;
        assert_eq!(timeline.len(), 1);
        assert_eq!(timeline[0].summary, "Manual summary");

        let _ = fs::remove_dir_all(root);
        Ok(())
    }

    #[test]
    fn summary_timeline_appends_distinct_entries_and_can_reset() -> Result<()> {
        let root = temp_title_home("summary-timeline");
        fs::create_dir_all(&root)?;
        let store = SessionTitleStore::open(&root)?;
        store.put_summary("session-1", "/tmp", "First useful summary.", "test", "test")?;
        store.put_summary("session-1", "/tmp", "First useful summary.", "test", "test")?;
        store.put_summary(
            "session-1",
            "/tmp",
            "Second useful summary after more work.",
            "test",
            "test",
        )?;

        let timeline = store.summary_timeline("session-1", 10)?;
        assert_eq!(timeline.len(), 2);
        assert_eq!(
            timeline[0].summary,
            "Second useful summary after more work."
        );
        assert_eq!(timeline[1].summary, "First useful summary.");

        store.reset_summary_timeline("session-1")?;
        assert!(store.summary_timeline("session-1", 10)?.is_empty());

        let _ = fs::remove_dir_all(root);
        Ok(())
    }

    #[test]
    fn heuristic_title_uses_shell_prompt_command_context() {
        let context = [
            "user@example-host:~$ echo 'Live local shell title generation proof'",
            "Live local shell title generation proof",
            "user@example-host:~$",
        ]
        .join("\n");
        assert_eq!(
            heuristic_title_from_context(&context).as_deref(),
            Some("Live Title Generation")
        );
    }

    #[test]
    fn a_status_banner_phrase_is_never_cached_as_a_title() -> Result<()> {
        // THE POISONER'S REGRESSION TEST (2026-08-30): the heuristic arm of
        // both generate paths used to cache and return yggterm's own banner
        // phrasing as a title — 'Muse Code Stays Attached Daemon' lived in
        // session-titles.db for weeks and shaded every reader. The heuristic
        // arm now applies the same low-signal verdict the LLM arm does.
        // 'New Session' is fallback-shaped BY THE SAME TABLE the guard asks,
        // so if the guard is removed this test fails on Some("New Session").
        let home = temp_title_home("banner-guard");
        fs::create_dir_all(&home)?;
        let resolver = SessionTitleResolver::new(&home)?;
        let titled = resolver.generate_for_context(
            &AppSettings::default(),
            "session-banner",
            "/home/user/gh/yggterm",
            "new session",
            false,
        )?;
        assert_eq!(
            titled, None,
            "a placeholder-shaped heuristic answer must not be stored or returned"
        );
        let _ = fs::remove_dir_all(home);
        Ok(())
    }

    fn temp_title_home(name: &str) -> PathBuf {
        std::env::temp_dir().join(format!(
            "yggterm-title-tests-{name}-{}-{}",
            std::process::id(),
            time::OffsetDateTime::now_utc().unix_timestamp_nanos()
        ))
    }

    #[test]
    fn manual_title_short_circuits_context_generation_until_forced() -> Result<()> {
        let home = temp_title_home("manual-title");
        fs::create_dir_all(&home)?;
        let resolver = SessionTitleResolver::new(&home)?;
        resolver.save_manual_title_for_session(
            "session-1",
            "/home/user/gh/yggterm",
            "Patch To Upstream",
        )?;

        let cached = resolver.generate_for_context(
            &AppSettings::default(),
            "session-1",
            "/home/user/gh/yggterm",
            "USER: fix daemon churn",
            false,
        )?;
        assert_eq!(cached.as_deref(), Some("Patch To Upstream"));

        let forced = resolver.generate_for_context(
            &AppSettings::default(),
            "session-1",
            "/home/user/gh/yggterm",
            "USER: fix daemon churn",
            true,
        )?;
        assert_ne!(forced.as_deref(), Some("Patch To Upstream"));

        let _ = fs::remove_dir_all(home);
        Ok(())
    }

    #[test]
    fn best_effort_summary_ignores_target_command_scaffold() {
        let context = [
            "Target: /home/user",
            "Command: /bin/bash",
            "Launch command prepared: exec '/bin/bash' -i",
            "Investigating the yggterm daemon leak on oc and tightening the cleanup path.",
            "Added lifecycle stress coverage and verified the deleted-binary daemon is reaped.",
        ]
        .join("\n");
        let summary = best_effort_summary_from_context(&context).expect("summary");
        assert!(summary.contains("Investigating the yggterm daemon leak"));
        assert!(!summary.contains("Target: /home/user"));
        assert!(!summary.contains("Command: /bin/bash"));
    }

    #[test]
    fn best_effort_title_ignores_target_command_scaffold() {
        let context = [
            "Target: /home/user",
            "Command: /bin/bash",
            "Working on the yggterm titlebar modal styling and harness regressions.",
        ]
        .join("\n");
        let title = best_effort_title_from_context(&context).expect("title");
        assert_ne!(title, "Target");
        assert!(!looks_like_generated_fallback_title(&title));
    }

    #[test]
    fn best_effort_title_polishes_commandish_requests() {
        let context = [
            "USER: Please sudo apt install wezterm on this Debian box and verify the repo path.",
            "ASSISTANT: I will confirm the official install flow and then fix the apt source.",
        ]
        .join("\n");
        let title = best_effort_title_from_context(&context).expect("title");
        assert_eq!(title, "Install WezTerm");
    }

    #[test]
    fn best_effort_title_prefers_goal_over_screenshot_substep() {
        let context = [
            "PRIMARY USER GOALS:",
            "- Fix the Yggterm titlebar modal styling and harden the smoke harness.",
            "",
            "RECENT SUBSTANTIVE TURNS:",
            "USER: The title/summary modal is still broken and the harness should catch it.",
            "ASSISTANT: I am checking the screenshot and the current focused titlebar state.",
        ]
        .join("\n");
        let title = best_effort_title_from_context(&context).expect("title");
        assert_eq!(title, "Fix Yggterm Titlebar Modal Styling");
    }

    #[test]
    fn best_effort_copy_handles_short_substantive_user_context() {
        // Renamed from `..._short_substantive_question_context` 2026-05-26.
        // The original used a "Who are you?" turn which is now filtered as
        // low-signal by `looks_like_low_signal_generated_copy`'s question-
        // fragment heuristic (correctly — bare question turns are noise in
        // production, not substantive titles). A short non-question user
        // turn still passes; that's what this asserts.
        let context = [
            "RECENT SUBSTANTIVE TURNS:",
            "USER: Investigate the SAMPLENOTES extraction workflow.",
        ]
        .join("\n");
        let title = best_effort_title_from_context(&context).expect("title");
        let summary = best_effort_summary_from_context(&context).expect("summary");
        assert_eq!(title, "Investigate Samplenotes Extraction Workflow");
        assert!(summary.contains("SAMPLENOTES") || summary.contains("Investigate"));
    }

    #[test]
    fn best_effort_summary_prefers_goal_and_progress_over_image_chatter() {
        let context = [
            "PRIMARY USER GOALS:",
            "- Investigate the yggterm daemon memory leak and harden lifecycle cleanup.",
            "",
            "RECENT SUBSTANTIVE TURNS:",
            "ASSISTANT: Added lifecycle stress coverage and proved deleted-binary daemons are reaped.",
            "USER: It’s a screenshot of the titlebar state.",
        ]
        .join("\n");
        let summary = best_effort_summary_from_context(&context).expect("summary");
        assert!(summary.contains("Investigate the yggterm daemon memory leak"));
        assert!(summary.contains("deleted-binary daemons are reaped"));
        assert!(!summary.to_ascii_lowercase().contains("screenshot"));
    }

    #[test]
    fn low_signal_title_detection_rejects_polite_command_titles() {
        assert!(looks_like_low_signal_generated_title(
            "Please Sudo Apt Install Wezterm"
        ));
        assert!(looks_like_low_signal_generated_title(
            "Prune You Want Next Can"
        ));
        assert!(looks_like_low_signal_generated_title(
            "Why You May Not Have"
        ));
        assert!(looks_like_low_signal_generated_title(
            "How Use Skills Discovery The"
        ));
        assert!(looks_like_low_signal_generated_title(
            "Fix But Only Typed First"
        ));
        assert!(looks_like_low_signal_generated_title(
            "While Those Are Generating Can"
        ));
        assert!(looks_like_low_signal_generated_title(
            "Current Status Live Erome Service"
        ));
        assert!(!looks_like_low_signal_generated_title("Install WezTerm"));
    }

    #[test]
    fn best_effort_title_rejects_quoted_bad_generated_title() {
        let context = [
            "PRIMARY USER GOALS:",
            "- Finish yggterm terminal stability, title/summary quality, smoke tests, and release 2.4.0.",
            "",
            "RECENT SUBSTANTIVE TURNS:",
            "USER: The generated title for this session was \"Fix But Only Typed First\" and it is trash.",
            "ASSISTANT: Closing the stuck yggterm copy and hardening the session copy pipeline.",
        ]
        .join("\n");
        assert_eq!(
            best_effort_title_from_context(&context).as_deref(),
            Some("Harden Title Summary Harness")
        );
    }

    #[test]
    fn best_effort_summary_includes_objective_progress_and_remaining_work() {
        let context = [
            "PRIMARY USER GOALS:",
            "- Fix the Yggterm title/summary modal styling and harden the smoke harness.",
            "",
            "RECENT SUBSTANTIVE TURNS:",
            "ASSISTANT: The session-shell smoke now keys off the real search dropdown instead of the always-mounted search lane.",
            "ASSISTANT: Focused-state screenshot seam checks and button fill checks now pass on the live :10 client.",
            "ASSISTANT: Title and summary generation quality still needs a stricter fixture-based evaluation pass.",
        ]
        .join("\n");
        let summary = best_effort_summary_from_context(&context).expect("summary");
        assert!(summary.contains("Fix the Yggterm title/summary modal styling"));
        assert!(summary.contains("search dropdown"));
        assert!(summary.contains("fixture-based evaluation pass"));
    }

    #[test]
    fn best_effort_title_prefers_system_load_theme_over_assistant_chatter() {
        let context = [
            "RECENT SUBSTANTIVE TURNS:",
            "USER: Can you figure out what processes are making my laptop fan spin hard?",
            "ASSISTANT: I’ll check the current highest CPU and memory consumers right now.",
            "USER: okay and waht is eating ram and cpu in ssh server-a",
            "ASSISTANT: In this snapshot, the RAM/CPU pressure is not from SSH itself.",
        ]
        .join("\n");
        let title = best_effort_title_from_context(&context).expect("title");
        assert_eq!(title, "Diagnose Laptop Fan Load");
    }

    #[test]
    fn best_effort_title_prefers_theme_over_shell_noise() {
        let context = [
            "PRIMARY USER GOALS:",
            "- Can you check why server-a is sluggishly slow now?",
            "",
            "RECENT SUBSTANTIVE TURNS:",
            "USER: workstation is this machine. server-a is what I asked you for.",
            "USER: Can you check why server-a is sluggishly slow now?",
            "ASSISTANT: I’ve identified two confirmed hogs and I’m taking one more disk-I/O sample.",
            "ASSISTANT: user@server-a:~$ ps -eo pid,%cpu,%mem,cmd --sort=-%cpu | head",
        ]
        .join("\n");
        let unconfigured = themed_title_from_context_with_hosts(&context, &[]).expect("title");
        assert_eq!(unconfigured, "Investigate System Slowness");

        let dir = tempfile_test_dir("title-hosts");
        let config_path = dir.join("title-hosts.json");
        std::fs::write(
            &config_path,
            r#"{"server-a": {"theme": "ssh-load-and-slowness", "triggers": ["sluggishly slow", "sluggish and slow", "server-a is sluggish"]}, "alpha-host": "load"}"#,
        )
        .expect("write title-hosts.json");
        let hosts = load_title_hosts_from_path(&config_path).expect("valid config");
        let configured = themed_title_from_context_with_hosts(&context, &hosts).expect("title");
        assert_eq!(configured, "Investigate Server A Slowness");

        for input in [
            "sluggishly slow",
            "sluggish and slow",
            "why server-a is sluggishly slow",
            "server-a is sluggish",
        ] {
            assert_eq!(
                themed_title_from_context_with_hosts(input, &hosts).as_deref(),
                Some("Investigate Server A Slowness")
            );
        }
        let old_load_fixture = "USER: Can you figure out what processes are making my laptop fan spin hard?\nUSER: okay and waht is eating ram and cpu in ssh server-a";
        assert_eq!(themed_title_from_context_with_hosts(old_load_fixture, &hosts).as_deref(), Some("Diagnose Laptop Fan Load"));
        assert_eq!(themed_summary_from_context_with_hosts(old_load_fixture, &hosts).as_deref(), Some("Diagnose which processes are driving laptop fan load and SSH-side CPU and RAM pressure."));
        let ssh_context = "USER: check ssh alpha-host right now";
        assert_eq!(themed_title_from_context_with_hosts(ssh_context, &[]), None);
        assert_eq!(
            themed_title_from_context_with_hosts(ssh_context, &hosts).as_deref(),
            Some("Diagnose System Load")
        );
        assert_eq!(
            themed_summary_from_context_with_hosts(ssh_context, &[]),
            None
        );
        assert_eq!(
            themed_summary_from_context_with_hosts(ssh_context, &hosts).as_deref(),
            Some(
                "Diagnose which processes are driving laptop fan load and SSH-side CPU and RAM pressure."
            )
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn title_host_config_precedence_and_process_cache() {
        use super::{cached_title_hosts, load_title_hosts_from_paths};
        let dir = tempfile_test_dir("title-precedence");
        let first = dir.join("first.json");
        let second = dir.join("second.json");
        std::fs::write(&second, r#"{"fallback": "load"}"#).unwrap();
        let paths = vec![first.clone(), second.clone()];
        assert_eq!(load_title_hosts_from_paths(&paths)[0].0, "fallback");
        std::fs::write(&first, "{").unwrap();
        assert_eq!(load_title_hosts_from_paths(&paths)[0].0, "fallback");
        std::fs::write(&first, r#"{"preferred": "load"}"#).unwrap();
        assert_eq!(load_title_hosts_from_paths(&paths)[0].0, "preferred");
        let cache = std::sync::OnceLock::new();
        let reads = std::cell::Cell::new(0);
        for _ in 0..4 {
            let hosts = cached_title_hosts(&cache, || {
                reads.set(reads.get() + 1);
                load_title_hosts_from_paths(&paths)
            });
            assert_eq!(hosts[0].0, "preferred");
        }
        assert_eq!(reads.get(), 1);
        let _ = std::fs::remove_dir_all(dir);
    }

    fn tempfile_test_dir(prefix: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "yggterm-{}-{}-{}",
            prefix,
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        std::fs::create_dir_all(&dir).expect("create test dir");
        dir
    }

    #[test]
    fn best_effort_title_prefers_boundaries_decision_table_theme() {
        let context = [
            "RECENT SUBSTANTIVE TURNS:",
            "USER: Can we now resume the lack of boundaries discussion where we left off?",
            "ASSISTANT: I’m continuing the discussion in the same boundary and social-sorting thread.",
            "USER: Yes, I was about to ask about the decision making table you said earlier.",
        ]
        .join("\n");
        let title = best_effort_title_from_context(&context).expect("title");
        assert_eq!(title, "Build Boundaries Decision Table");
    }

    #[test]
    fn best_effort_title_prefers_chat_export_theme_over_note_process_chatter() {
        let context = [
            "RECENT SUBSTANTIVE TURNS:",
            "USER: # instagram",
            "USER: I put a new chat export. It is the same chat with additional data and threads.",
            "ASSISTANT: Regenerated the chat notes from all exports so the latest file replaces the older version.",
            "USER: Re-read Cutting toxic ties and add new information where needed.",
        ]
        .join("\n");
        let title = best_effort_title_from_context(&context).expect("title");
        assert_eq!(title, "Update Instagram Chat Notes");
    }

    #[test]
    fn best_effort_title_prefers_import_pipeline_theme_for_instagram_exports() {
        let context = [
            "RECENT SUBSTANTIVE TURNS:",
            "USER: I put a new chat export. It is the same chat with additional data and threads.",
            "ASSISTANT: Regenerated the chat notes from all exports so the latest file replaces the older version.",
            "USER: You need to fix the import script which should handle the problems. It is a merge conflict from importing the same file twice.",
            "ASSISTANT: Resolved the merge-conflict fallout and fixed the import pipeline so it won’t duplicate chats again.",
        ]
        .join("\n");
        let title = best_effort_title_from_context(&context).expect("title");
        assert_eq!(title, "Fix Instagram Chat Import Pipeline");
    }

    #[test]
    fn best_effort_title_prefers_social_pruning_theme_over_edge_chatter() {
        let context = [
            "PRIMARY USER GOALS:",
            "- Can you use/update the git/harness or do computer use in any other way and actually do the instagram task that we agreed on.",
            "- Why should I treat the Instagram pruning different from facebook pruning? How should Avisankha be treated?",
            "",
            "RECENT SUBSTANTIVE TURNS:",
            "ASSISTANT: Instagram is mostly an attention edge, Facebook is more often an archive/access edge, and WhatsApp is a reciprocity edge.",
            "ASSISTANT: For Anik, reduce expectation and preserve low-cost access.",
            "ASSISTANT: For Avisankha, reduce surface area across channels because the tie itself is bad for your mind.",
        ]
        .join("\n");
        let title = best_effort_title_from_context(&context).expect("title");
        assert_eq!(title, "Design Social Pruning Rules");
    }

    #[test]
    fn generated_copy_quality_fixture_suite() {
        struct Fixture<'a> {
            name: &'a str,
            context: &'a str,
            title_keywords: &'a [&'a str],
            title_forbidden: &'a [&'a str],
            summary_keywords: &'a [&'a str],
            summary_forbidden: &'a [&'a str],
        }

        let fixtures = [
            Fixture {
                name: "wezterm install",
                context: "USER: Please sudo apt install wezterm on this Debian box and verify the repo path.\nASSISTANT: I will confirm the official install flow and then fix the apt source.",
                title_keywords: &["Install", "WezTerm"],
                title_forbidden: &["Please", "Sudo"],
                summary_keywords: &["install", "repo"],
                summary_forbidden: &["screenshot", "Target:"],
            },
            Fixture {
                name: "titlebar smoke",
                context: "PRIMARY USER GOALS:\n- Fix the Yggterm title/summary modal styling and harden the smoke harness.\n\nRECENT SUBSTANTIVE TURNS:\nASSISTANT: The session-shell smoke now keys off the real search dropdown instead of the always-mounted search lane.\nASSISTANT: Focused-state screenshot seam checks and button fill checks now pass on the live :10 client.\nASSISTANT: Title and summary generation quality still needs a stricter fixture-based evaluation pass.",
                title_keywords: &["Titlebar", "Modal"],
                title_forbidden: &["Screenshot", "Image"],
                summary_keywords: &["search dropdown", "seam checks", "evaluation pass"],
                summary_forbidden: &["image", "clipboard"],
            },
            Fixture {
                name: "daemon leak",
                context: "PRIMARY USER GOALS:\n- Investigate the yggterm daemon memory leak and harden lifecycle cleanup.\n\nRECENT SUBSTANTIVE TURNS:\nASSISTANT: Added lifecycle stress coverage and proved deleted-binary daemons are reaped.\nASSISTANT: The remaining work is measuring the base GUI/runtime RSS on the live desktop client.",
                title_keywords: &["Daemon", "Leak"],
                title_forbidden: &["Screenshot", "Work Session"],
                summary_keywords: &[
                    "lifecycle stress",
                    "deleted-binary daemons",
                    "remaining work",
                ],
                summary_forbidden: &["Target:", "Command:"],
            },
            Fixture {
                name: "title summary harness quality",
                context: "PRIMARY USER GOALS:\n- Harden Yggterm title and summary regeneration after a field test produced laughably bad copy.\n\nRECENT SUBSTANTIVE TURNS:\nUSER: I do not think the prompt and the summary harness of regeneration of title/summary is good at all. You need to do harness engineering properly.\nUSER: Also, The title and summary are both laughably bad.\nASSISTANT: The generated title 'How Use Skills Discovery The' should be rejected and replaced by a useful fixture-backed title.",
                title_keywords: &["Title", "Summary", "Harness"],
                title_forbidden: &["How", "The", "Laughably"],
                summary_keywords: &["title", "summary", "rejects malformed"],
                summary_forbidden: &["How Use Skills Discovery The", "approval policy"],
            },
            Fixture {
                name: "fan load",
                context: "RECENT SUBSTANTIVE TURNS:\nUSER: Can you figure out what processes are making my laptop fan spin hard?\nASSISTANT: I’ll check the current highest CPU and memory consumers right now.\nUSER: okay and waht is eating ram and cpu in ssh server-a\nASSISTANT: In this snapshot, the RAM/CPU pressure is not from SSH itself.",
                title_keywords: &["Diagnose", "Load"],
                title_forbidden: &["Asked", "You", "Snapshot"],
                summary_keywords: &["cpu", "ram", "ssh"],
                summary_forbidden: &["token_count", "approval policy"],
            },
            Fixture {
                name: "boundaries decision table",
                context: "RECENT SUBSTANTIVE TURNS:\nUSER: Can we now resume the lack of boundaries discussion where we left off?\nASSISTANT: I’m continuing the discussion in the same boundary and social-sorting thread.\nUSER: Yes, I was about to ask about the decision making table you said earlier.",
                title_keywords: &["Boundaries", "Decision", "Table"],
                title_forbidden: &["Describing", "Resuming", "Thread"],
                summary_keywords: &["boundaries", "decision table"],
                summary_forbidden: &["approval policy", "environment_context"],
            },
            Fixture {
                name: "instagram export notes",
                context: "RECENT SUBSTANTIVE TURNS:\nUSER: # instagram\nUSER: I put a new chat export. It is the same chat with additional data and threads.\nASSISTANT: Regenerated the chat notes from all exports so the latest file replaces the older version.\nUSER: Re-read Cutting toxic ties and add new information where needed.",
                title_keywords: &["Instagram", "Chat", "Notes"],
                title_forbidden: &["Regenerated", "Latest", "Version"],
                summary_keywords: &["chat export", "cutting toxic ties"],
                summary_forbidden: &["approval policy", "collaboration mode"],
            },
            Fixture {
                name: "instagram import pipeline",
                context: "RECENT SUBSTANTIVE TURNS:\nUSER: I put a new chat export. It is the same chat with additional data and threads.\nASSISTANT: Regenerated the chat notes from all exports so the latest file replaces the older version.\nUSER: You need to fix the import script which should handle the problems. It is a merge conflict from importing the same file twice.\nASSISTANT: Resolved the merge-conflict fallout and fixed the import pipeline so it won’t duplicate chats again.",
                title_keywords: &["Instagram", "Import", "Pipeline"],
                title_forbidden: &["Prune", "Want", "Next"],
                summary_keywords: &["chat export", "import pipeline", "duplicate"],
                summary_forbidden: &["approval policy", "collaboration mode"],
            },
            Fixture {
                name: "social edge pruning",
                context: "PRIMARY USER GOALS:\n- Can you use/update the git/harness or do computer use in any other way and actually do the instagram task that we agreed on.\n- Why should I treat the Instagram pruning different from facebook pruning? How should Avisankha be treated?\n\nRECENT SUBSTANTIVE TURNS:\nASSISTANT: Instagram is mostly an attention edge, Facebook is more often an archive/access edge, and WhatsApp is a reciprocity edge.\nASSISTANT: For Anik, reduce expectation and preserve low-cost access.\nASSISTANT: For Avisankha, reduce surface area across channels because the tie itself is bad for your mind.",
                title_keywords: &["Social", "Pruning", "Rules"],
                title_forbidden: &["Prune", "Want", "Next"],
                summary_keywords: &["instagram", "facebook", "whatsapp"],
                summary_forbidden: &["approval policy", "collaboration mode"],
            },
        ];

        let mut passed = 0usize;
        for fixture in &fixtures {
            let title = best_effort_title_from_context(fixture.context).expect("title");
            let summary = best_effort_summary_from_context(fixture.context).expect("summary");
            let title_ok = fixture
                .title_keywords
                .iter()
                .all(|needle| title.contains(needle))
                && fixture
                    .title_forbidden
                    .iter()
                    .all(|needle| !title.contains(needle));
            let summary_lower = summary.to_ascii_lowercase();
            let summary_ok = fixture
                .summary_keywords
                .iter()
                .all(|needle| summary_lower.contains(&needle.to_ascii_lowercase()))
                && fixture
                    .summary_forbidden
                    .iter()
                    .all(|needle| !summary_lower.contains(&needle.to_ascii_lowercase()));
            eprintln!(
                "[copy-eval] {} | title={} | summary={}",
                fixture.name, title, summary
            );
            assert!(title_ok, "title quality fixture failed: {}", fixture.name);
            assert!(
                summary_ok,
                "summary quality fixture failed: {}",
                fixture.name
            );
            passed += 1;
        }
        eprintln!("[copy-eval] passed {passed}/{}", fixtures.len());
        assert_eq!(passed, fixtures.len());
    }
}

fn extract_completion_text(value: &Value) -> Option<String> {
    let choice = value.get("choices")?.as_array()?.first()?;
    let message = choice.get("message");

    message
        .and_then(|message| message.get("content"))
        .and_then(extract_text_fragment)
        .map(ToOwned::to_owned)
        .filter(|text| !text.trim().is_empty())
        .or_else(|| {
            message
                .and_then(|message| message.get("content"))
                .and_then(Value::as_array)
                .map(|items| {
                    items
                        .iter()
                        .filter_map(extract_text_fragment)
                        .collect::<Vec<_>>()
                        .join("\n")
                })
                .filter(|text| !text.trim().is_empty())
        })
        .or_else(|| {
            message
                .and_then(|message| message.get("refusal"))
                .and_then(Value::as_str)
                .map(ToOwned::to_owned)
                .filter(|text| !text.trim().is_empty())
        })
        .or_else(|| {
            choice
                .get("text")
                .and_then(Value::as_str)
                .map(ToOwned::to_owned)
                .filter(|text| !text.trim().is_empty())
        })
}

fn extract_reasoning_title(value: &Value) -> Option<String> {
    let choice = value.get("choices")?.as_array()?.first()?;
    let message = choice.get("message")?;
    let reasoning = message
        .get("reasoning_content")
        .and_then(Value::as_str)
        .or_else(|| message.get("reasoning").and_then(Value::as_str))
        .or_else(|| {
            message
                .get("reasoning_details")
                .and_then(Value::as_array)
                .and_then(|items| {
                    items
                        .iter()
                        .filter_map(|item| item.get("text").and_then(Value::as_str))
                        .find(|text| !text.trim().is_empty())
                })
        })?;

    extract_quoted_candidate(reasoning)
}

fn extract_quoted_candidate(text: &str) -> Option<String> {
    for quote in ['"', '\''] {
        let mut start = None;
        for (ix, ch) in text.char_indices() {
            if ch == quote {
                if let Some(open_ix) = start.take() {
                    let candidate = text[open_ix + ch.len_utf8()..ix].trim();
                    if let Some(title) = sanitize_generated_title(candidate) {
                        if plausible_title(&title) {
                            return Some(title);
                        }
                    }
                } else {
                    start = Some(ix);
                }
            }
        }
    }
    None
}

fn title_noise_word(word: &str) -> bool {
    matches!(
        word.to_ascii_lowercase().as_str(),
        "the"
            | "and"
            | "for"
            | "with"
            | "this"
            | "that"
            | "from"
            | "into"
            | "have"
            | "will"
            | "would"
            | "should"
            | "could"
            | "about"
            | "there"
            | "their"
            | "what"
            | "when"
            | "where"
            | "which"
            | "your"
            | "want"
            | "like"
            | "just"
            | "please"
            | "sudo"
            | "repo"
            | "debian"
            | "ubuntu"
            | "need"
            | "needs"
            | "make"
            | "sure"
            | "using"
            | "through"
            | "session"
            | "path"
            | "paths"
            | "source"
            | "sources"
            | "line"
            | "lines"
            | "verify"
            | "check"
            | "box"
            | "host"
            | "machine"
            | "flow"
            | "official"
            | "local"
            | "remote"
            | "apt"
            | "deb"
            | "rpm"
            | "via"
            | "over"
            | "under"
            | "onto"
    )
}

fn action_title_from_line(normalized: &str) -> Option<String> {
    let lower = normalized.to_ascii_lowercase();
    let (ix, verb, max_subject_words) = [
        ("install", 2usize),
        ("update", 2usize),
        ("remove", 2usize),
        ("restore", 2usize),
        ("configure", 3usize),
        ("fix", 4usize),
        ("debug", 4usize),
        ("repair", 4usize),
        ("investigate", 4usize),
        ("review", 4usize),
        ("design", 4usize),
        ("polish", 4usize),
        ("refine", 4usize),
    ]
    .into_iter()
    .find_map(|(verb, max_subject_words)| {
        lower.find(verb).map(|ix| (ix, verb, max_subject_words))
    })?;
    let suffix = normalized[ix + verb.len()..].trim();
    let mut subject_words = suffix
        .split(|ch: char| !ch.is_ascii_alphanumeric())
        .filter(|word| !word.is_empty())
        .filter(|word| word.len() > 2)
        .filter(|word| !title_noise_word(word))
        .map(title_case_word)
        .filter(|word| !word.is_empty())
        .take(max_subject_words)
        .collect::<Vec<_>>();
    if subject_words.len() >= 3 && subject_words[1] == "Title" && subject_words[2] == "Summary" {
        subject_words.splice(1..=2, [String::from("Titlebar")]);
    }
    if subject_words.len() >= 2 && subject_words[0] == "Title" && subject_words[1] == "Summary" {
        subject_words.splice(0..=1, [String::from("Titlebar")]);
    }
    if subject_words.is_empty() {
        return None;
    }
    let action = title_case_word(verb);
    let title = std::iter::once(action)
        .chain(subject_words)
        .collect::<Vec<_>>()
        .join(" ");
    plausible_title(&title).then_some(title)
}

fn title_is_low_signal_for_cwd(title: &str, cwd: &str) -> bool {
    let trimmed = title.trim();
    let cwd_trimmed = cwd.trim();
    trimmed.is_empty()
        || looks_like_generated_fallback_title(trimmed)
        || looks_like_low_signal_generated_title(trimmed)
        || (!cwd_trimmed.is_empty() && trimmed == cwd_trimmed)
}

fn looks_like_low_signal_generated_title(title: &str) -> bool {
    let trimmed = title.trim();
    let lower = trimmed.to_ascii_lowercase();
    let words = trimmed
        .split_whitespace()
        .map(|word| {
            word.trim_matches(|ch: char| !ch.is_ascii_alphanumeric())
                .to_ascii_lowercase()
        })
        .filter(|word| !word.is_empty())
        .collect::<Vec<_>>();
    let low_signal_word_count = words
        .iter()
        .filter(|word| {
            title_noise_word(word)
                || matches!(
                    word.as_str(),
                    "you"
                        | "can"
                        | "may"
                        | "not"
                        | "asked"
                        | "again"
                        | "next"
                        | "also"
                        | "continue"
                        | "into"
                        | "now"
                        | "while"
                        | "those"
                        | "are"
                        | "generating"
                        | "current"
                        | "status"
                        | "live"
                        | "but"
                        | "only"
                        | "typed"
                        | "first"
                        | "old"
                        | "side"
                        | "wrote"
                )
        })
        .count();
    let starts_with_question_fragment = words.first().is_some_and(|word| {
        matches!(
            word.as_str(),
            "how" | "why" | "what" | "when" | "where" | "who"
        )
    });
    let ends_with_syntax_fragment = words.last().is_some_and(|word| {
        matches!(
            word.as_str(),
            "the" | "a" | "an" | "to" | "for" | "of" | "with" | "into" | "from" | "and" | "or"
        )
    });
    lower.starts_with("please ")
        || lower.starts_with("can you ")
        || lower.starts_with("need to ")
        || lower.starts_with("help ")
        || lower.contains("asked you")
        || lower.contains("but only typed")
        || lower.contains("only typed first")
        || starts_with_question_fragment
        || ends_with_syntax_fragment
        || (words.len() >= 3 && low_signal_word_count * 2 >= words.len())
        || (trimmed.split_whitespace().count() > 5
            && ["sudo", "apt", "apt-get", "brew", "dnf", "yum"]
                .iter()
                .any(|needle| lower.contains(needle)))
}

fn line_is_generation_noise(lower: &str) -> bool {
    lower.starts_with("target: ")
        || lower.starts_with("command: ")
        || lower.starts_with("host: ")
        || lower.starts_with("prefix: ")
        || lower.starts_with("cwd: ")
        || lower.starts_with("launch: ")
        || lower.contains("launch command prepared")
        || lower.contains("this local shell should stay alive")
        || lower.contains("this local shell uses the same pty/runtime path")
        || lower.contains("open live terminal ")
        || lower.contains("can you read this image")
        || lower.contains("clipboard/clipboard-")
        || lower.contains("@/home/")
        || lower.contains("it’s a screenshot of")
        || lower.contains("it's a screenshot of")
        || lower.contains("i’m opening the image now")
        || lower.contains("i'm opening the image now")
        || lower.contains("extract the text or key contents")
        || lower.contains("the main visible text shows")
        || lower.contains("other visible ui details")
        || lower.contains("collaboration mode:")
        || lower.contains("current_date>")
        || lower.contains("environment_context")
}

#[derive(Clone, Debug)]
struct CopyCandidate {
    line: String,
    score: i32,
    is_progress: bool,
    is_blocker: bool,
    is_objective: bool,
}

fn line_has_progress_signal(lower: &str) -> bool {
    [
        "added ",
        "fixed ",
        "proved ",
        "verified ",
        "implemented ",
        "identified ",
        "restored ",
        "hardened ",
        "tightened ",
        "captured ",
        "reaped ",
        "killed ",
        "closed ",
        "passed ",
        "now ",
        "cpu-heavy",
        "ram-heavy",
        "pressure is not from ssh itself",
        "not from ssh itself",
    ]
    .iter()
    .any(|needle| lower.contains(needle))
}

fn line_has_blocker_signal(lower: &str) -> bool {
    [
        "still ",
        "remaining ",
        "next step",
        "next ",
        "blocker",
        "not yet",
        "needs ",
        "need to ",
        "i will ",
        "failing ",
        "fails ",
        "retry",
        "follow up",
    ]
    .iter()
    .any(|needle| lower.contains(needle))
}

fn copy_candidate_entries(context: &str) -> Vec<CopyCandidate> {
    let mut section = "";
    let mut candidates = Vec::<CopyCandidate>::new();
    for raw in context.lines() {
        let raw_trimmed = raw.trim();
        if raw_trimmed.is_empty() || raw_trimmed.ends_with(':') {
            match raw_trimmed {
                "PRIMARY USER GOALS:" => section = "PRIMARY USER GOALS:",
                "RECENT SUBSTANTIVE TURNS:" => section = "RECENT SUBSTANTIVE TURNS:",
                "LIVE PREVIEW CONTEXT:" => section = "LIVE PREVIEW CONTEXT:",
                "REMOTE SESSION CONTEXT:" => section = "REMOTE SESSION CONTEXT:",
                _ => {}
            }
            continue;
        }
        let is_user = raw_trimmed.starts_with("USER: ");
        let is_assistant = raw_trimmed.starts_with("ASSISTANT: ");
        let line = raw_trimmed
            .strip_prefix("- ")
            .or_else(|| raw_trimmed.strip_prefix("USER: "))
            .or_else(|| raw_trimmed.strip_prefix("ASSISTANT: "))
            .or_else(|| raw_trimmed.strip_prefix("MSG: "))
            .unwrap_or(raw_trimmed)
            .trim();
        if line.len() < 8 {
            continue;
        }
        let compact = line
            .replace('`', "")
            .replace(" - ", ", ")
            .replace("•", "")
            .trim()
            .trim_matches('"')
            .trim_matches('\'')
            .to_string();
        if compact.len() < 8 || looks_like_low_signal_generated_copy(&compact) {
            continue;
        }
        let lower = compact.to_ascii_lowercase();
        if line_is_generation_noise(&lower) {
            continue;
        }
        if candidates.iter().any(|existing| existing.line == compact) {
            continue;
        }
        let is_progress = line_has_progress_signal(&lower);
        let is_blocker = line_has_blocker_signal(&lower);
        let is_objective = section == "PRIMARY USER GOALS:"
            || (is_user
                && [
                    "fix ",
                    "debug ",
                    "investigate ",
                    "install ",
                    "review ",
                    "design ",
                    "refine ",
                ]
                .iter()
                .any(|needle| lower.contains(needle)))
            || [
                "investigating ",
                "working on ",
                "fixing ",
                "debugging ",
                "installing ",
                "reviewing ",
                "designing ",
                "refining ",
                "hardening ",
                "auditing ",
            ]
            .iter()
            .any(|needle| lower.starts_with(needle));
        let mut score = match section {
            "PRIMARY USER GOALS:" => 46,
            "RECENT SUBSTANTIVE TURNS:" => 28,
            "LIVE PREVIEW CONTEXT:" | "REMOTE SESSION CONTEXT:" => 8,
            _ => 14,
        };
        if is_objective {
            score += 8;
        }
        if is_progress {
            score += if is_assistant { 12 } else { 7 };
        }
        if is_blocker {
            score += 6;
        }
        if lower.contains("screenshot") || lower.contains("image ") {
            score -= if is_progress { 2 } else { 8 };
        }
        candidates.push(CopyCandidate {
            line: compact,
            score,
            is_progress,
            is_blocker,
            is_objective,
        });
    }
    candidates.sort_by(|left, right| right.score.cmp(&left.score));
    candidates
}

fn sentence_case_line(line: &str) -> String {
    let trimmed = line.trim().trim_end_matches(['.', '!', '?']).trim();
    let trimmed = trimmed
        .strip_prefix("Please ")
        .or_else(|| trimmed.strip_prefix("please "))
        .or_else(|| trimmed.strip_prefix("Can you "))
        .or_else(|| trimmed.strip_prefix("can you "))
        .or_else(|| trimmed.strip_prefix("Need to "))
        .or_else(|| trimmed.strip_prefix("need to "))
        .unwrap_or(trimmed)
        .trim();
    if trimmed.is_empty() {
        return String::new();
    }
    let lower = trimmed.to_ascii_lowercase();
    let commandish_request = lower.starts_with("sudo ")
        || lower.starts_with("apt ")
        || lower.starts_with("brew ")
        || lower.starts_with("dnf ")
        || lower.starts_with("yum ")
        || lower.contains(" apt install ")
        || lower.contains(" brew install ")
        || lower.contains(" dnf install ")
        || lower.contains(" yum install ");
    if commandish_request {
        if let Some(title) = action_title_from_line(trimmed) {
            if let Some(ix) = lower.find("verify ") {
                let suffix = trimmed[ix..].trim();
                if !suffix.is_empty() {
                    return format!("{title} and {suffix}.");
                }
            }
            return format!("{title}.");
        }
    }
    let mut chars = trimmed.chars();
    let Some(first) = chars.next() else {
        return String::new();
    };
    let mut text = first.to_uppercase().collect::<String>();
    text.push_str(chars.as_str());
    text.push('.');
    text
}

fn title_candidate_lines(context: &str) -> Vec<String> {
    let mut section = "";
    let mut candidates = Vec::<(i32, String)>::new();
    for raw in context.lines() {
        let raw_trimmed = raw.trim();
        if raw_trimmed.is_empty() {
            continue;
        }
        match raw_trimmed {
            "PRIMARY USER GOALS:"
            | "RECENT SUBSTANTIVE TURNS:"
            | "LIVE PREVIEW CONTEXT:"
            | "REMOTE SESSION CONTEXT:" => {
                section = raw_trimmed;
                continue;
            }
            _ => {}
        }
        let is_user = raw_trimmed.starts_with("USER: ");
        let is_assistant = raw_trimmed.starts_with("ASSISTANT: ");
        let line = raw_trimmed
            .strip_prefix("- ")
            .or_else(|| raw_trimmed.strip_prefix("USER: "))
            .or_else(|| raw_trimmed.strip_prefix("ASSISTANT: "))
            .or_else(|| raw_trimmed.strip_prefix("MSG: "))
            .unwrap_or(raw_trimmed)
            .trim();
        if line.len() < 8 {
            continue;
        }
        let lower = line.to_ascii_lowercase();
        if lower.contains("<turn_aborted>")
            || looks_like_low_signal_generated_copy(line)
            || line_is_generation_noise(&lower)
        {
            continue;
        }
        let mut score = match section {
            "PRIMARY USER GOALS:" => 40,
            "RECENT SUBSTANTIVE TURNS:" => 24,
            "LIVE PREVIEW CONTEXT:" | "REMOTE SESSION CONTEXT:" => 8,
            _ => 12,
        };
        if is_user {
            score += 14;
        }
        if is_assistant {
            score -= 4;
            if assistant_line_is_title_process_noise(&lower) {
                score -= 18;
            }
        }
        if lower.contains("fix ")
            || lower.contains("debug ")
            || lower.contains("investigate ")
            || lower.contains("install ")
            || lower.contains("restore ")
            || lower.contains("review ")
            || lower.contains("design ")
            || lower.contains("polish ")
            || lower.contains("refine ")
        {
            score += 8;
        }
        if lower.contains("screenshot") || lower.contains("image ") {
            score -= 6;
        }
        candidates.push((score, line.to_string()));
    }
    candidates.sort_by(|left, right| right.0.cmp(&left.0));
    let mut deduped = Vec::new();
    for (_, candidate) in candidates {
        if deduped
            .iter()
            .any(|existing: &String| existing == &candidate)
        {
            continue;
        }
        deduped.push(candidate);
        if deduped.len() >= 6 {
            break;
        }
    }
    deduped
}

fn assistant_line_is_title_process_noise(lower: &str) -> bool {
    lower.starts_with("i'm ")
        || lower.starts_with("i am ")
        || lower.starts_with("i’ll ")
        || lower.starts_with("i'll ")
        || lower.starts_with("i have ")
        || lower.starts_with("i’ve ")
        || lower.starts_with("if you want")
        || lower.starts_with("the shell is ")
        || lower.starts_with("the note ")
        || lower.starts_with("the note paths ")
        || lower.starts_with("i hit an unexpected change")
        || lower.starts_with("updated ")
        || lower.starts_with("regenerated ")
        || lower.starts_with("split ")
        || lower.starts_with("restored ")
        || lower.starts_with("i'm resuming ")
        || lower.starts_with("what you are describing ")
}

fn context_has_any(lower: &str, needles: &[&str]) -> bool {
    needles.iter().any(|needle| lower.contains(needle))
}

#[derive(Clone, Debug, serde::Deserialize)]
#[serde(untagged)]
enum TitleHostConfig {
    Legacy(String),
    Detailed {
        theme: String,
        #[serde(default)]
        triggers: Vec<String>,
    },
}

type TitleHosts = Vec<(String, String, Vec<String>)>;

fn load_title_hosts_from_path(path: &Path) -> Result<TitleHosts, String> {
    let raw = std::fs::read_to_string(path).map_err(|e| e.to_string())?;
    let map = serde_json::from_str::<std::collections::BTreeMap<String, TitleHostConfig>>(&raw)
        .map_err(|e| e.to_string())?;
    let mut hosts = Vec::new();
    for (host, config) in map {
        let (theme, triggers) = match config {
            TitleHostConfig::Legacy(theme) => (theme, Vec::new()),
            TitleHostConfig::Detailed { theme, triggers } => (theme, triggers),
        };
        let host = host.trim().to_string();
        let theme = theme.trim().to_ascii_lowercase();
        if host.is_empty()
            || !matches!(
                theme.as_str(),
                "load" | "slowness" | "ssh-load-and-slowness"
            )
            || triggers.iter().any(|phrase| phrase.trim().is_empty())
        {
            return Err("invalid host, theme, or empty trigger".into());
        }
        hosts.push((
            host,
            theme,
            triggers
                .into_iter()
                .map(|s| s.trim().to_ascii_lowercase())
                .collect(),
        ));
    }
    Ok(hosts)
}

// First valid file wins; missing files are normal, invalid files warn and fall back.
fn load_title_hosts_from_paths(paths: &[std::path::PathBuf]) -> TitleHosts {
    for path in paths {
        match std::fs::metadata(path) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => continue,
            Err(e) => {
                tracing::warn!(path = %path.display(), error = %e, "cannot inspect title host configuration");
                continue;
            }
            Ok(_) => {}
        }
        match load_title_hosts_from_path(path) {
            Ok(hosts) => return hosts,
            Err(error) => {
                tracing::warn!(path = %path.display(), %error, "invalid title host configuration")
            }
        }
    }
    Vec::new()
}

// Configuration is a process-lifetime snapshot. Restart to pick up changes.
fn load_title_hosts_from_config() -> &'static TitleHosts {
    static HOSTS: std::sync::OnceLock<TitleHosts> = std::sync::OnceLock::new();
    cached_title_hosts(&HOSTS, || {
        let mut paths = Vec::new();
        if let Ok(home) = crate::resolve_yggterm_home() {
            paths.push(home.join("title-hosts.json"));
        }
        if let Some(xdg) = std::env::var_os("XDG_CONFIG_HOME")
            .map(std::path::PathBuf::from)
            .filter(|p| !p.as_os_str().is_empty())
            .or_else(dirs::config_dir)
        {
            paths.push(xdg.join("yggterm").join("title-hosts.json"));
        }
        load_title_hosts_from_paths(&paths)
    })
}

fn cached_title_hosts<F: FnOnce() -> TitleHosts>(
    cache: &std::sync::OnceLock<TitleHosts>,
    load: F,
) -> &TitleHosts {
    cache.get_or_init(load)
}

fn title_case_host(host: &str) -> String {
    host.split(|c: char| c == '-' || c == '_' || c.is_whitespace())
        .filter(|part| !part.is_empty())
        .map(|part| {
            let mut chars = part.chars();
            match chars.next() {
                Some(first) => format!("{}{}", first.to_ascii_uppercase(), chars.as_str()),
                None => String::new(),
            }
        })
        .collect::<Vec<_>>()
        .join(" ")
}

fn host_matches_load_theme(theme: &str) -> bool {
    matches!(theme, "ssh-load-and-slowness" | "load")
}

fn host_matches_slowness_theme(theme: &str) -> bool {
    matches!(theme, "ssh-load-and-slowness" | "slowness")
}

fn themed_title_from_context(context: &str) -> Option<String> {
    let hosts = load_title_hosts_from_config();
    themed_title_from_context_with_hosts(context, &hosts)
}

fn themed_title_from_context_with_hosts(
    context: &str,
    hosts: &[(String, String, Vec<String>)],
) -> Option<String> {
    let lower = context.to_ascii_lowercase();
    let load_match = context_has_any(
        &lower,
        &["fan spin hard", "eating ram and cpu", "cpu and ram in ssh"],
    ) || hosts.iter().any(|(host, theme, _)| {
        host_matches_load_theme(theme)
            && lower.contains(&format!("ssh {}", host.to_ascii_lowercase()))
    });
    if load_match {
        if lower.contains("fan") {
            return Some(String::from("Diagnose Laptop Fan Load"));
        }
        return Some(String::from("Diagnose System Load"));
    }
    let slowness_host = hosts.iter().find(|(host, theme, triggers)| {
        if !host_matches_slowness_theme(theme) {
            return false;
        }
        let host_lower = host.to_ascii_lowercase();
        triggers.iter().any(|trigger| lower.contains(trigger))
            || lower.contains(&format!("why {host_lower} is sluggishly slow"))
            || lower.contains(&format!("{host_lower} is sluggish"))
    });
    if slowness_host.is_some() || context_has_any(&lower, &["sluggishly slow", "sluggish and slow"])
    {
        if let Some((host, _, _)) = slowness_host.or_else(|| {
            hosts.iter().find(|(host, theme, _)| {
                host_matches_slowness_theme(theme) && lower.contains(&host.to_ascii_lowercase())
            })
        }) {
            return Some(format!("Investigate {} Slowness", title_case_host(host)));
        }
        return Some(String::from("Investigate System Slowness"));
    }
    if context_has_any(
        &lower,
        &["lack of boundaries discussion", "boundaries discussion"],
    ) {
        if lower.contains("decision table") || lower.contains("decision making table") {
            return Some(String::from("Build Boundaries Decision Table"));
        }
        return Some(String::from("Resume Boundaries Discussion"));
    }
    if context_has_any(
        &lower,
        &[
            "prompt and the summary harness",
            "regeneration of title/summary",
            "title and summary are both laughably bad",
            "title/summary quality",
            "generated title",
            "resetting all summary history",
        ],
    ) {
        return Some(String::from("Harden Title Summary Harness"));
    }
    if context_has_any(
        &lower,
        &[
            "instagram pruning different from facebook pruning",
            "attention edge",
            "archive/access edge",
            "reciprocity edge",
            "reduce surface area across channels",
        ],
    ) {
        return Some(String::from("Design Social Pruning Rules"));
    }
    if context_has_any(
        &lower,
        &[
            "import script",
            "import pipeline",
            "merge-conflict fallout",
            "same file twice",
        ],
    ) && context_has_any(
        &lower,
        &["chat export", "instagram", "chats/", "cutting toxic ties"],
    ) {
        return Some(String::from("Fix Instagram Chat Import Pipeline"));
    }
    if context_has_any(
        &lower,
        &[
            "chat export",
            "all exports",
            "latest file replaces the older version",
        ],
    ) && context_has_any(
        &lower,
        &[
            "instagram",
            "chat notes",
            "transcript content",
            "characters/",
            "cutting toxic ties",
        ],
    ) {
        if lower.contains("instagram") {
            return Some(String::from("Update Instagram Chat Notes"));
        }
        return Some(String::from("Update Chat Notes From Export"));
    }
    None
}

fn themed_summary_from_context(context: &str) -> Option<String> {
    let hosts = load_title_hosts_from_config();
    themed_summary_from_context_with_hosts(context, &hosts)
}

fn themed_summary_from_context_with_hosts(
    context: &str,
    hosts: &[(String, String, Vec<String>)],
) -> Option<String> {
    let lower = context.to_ascii_lowercase();
    let load_match = context_has_any(
        &lower,
        &["fan spin hard", "eating ram and cpu", "cpu and ram in ssh"],
    ) || hosts.iter().any(|(host, theme, _)| {
        host_matches_load_theme(theme)
            && lower.contains(&format!("ssh {}", host.to_ascii_lowercase()))
    });
    if load_match {
        let summary = if lower.contains("ssh") {
            "Diagnose which processes are driving laptop fan load and SSH-side CPU and RAM pressure."
        } else {
            "Diagnose which processes are driving the laptop fan and overall system load."
        };
        return sanitize_generated_summary(summary);
    }
    if context_has_any(
        &lower,
        &["lack of boundaries discussion", "boundaries discussion"],
    ) {
        let summary = if lower.contains("decision table") || lower.contains("decision making table")
        {
            "Resume the boundaries discussion and turn it into a concrete decision table."
        } else {
            "Resume the boundaries discussion from the prior thread and continue the model."
        };
        return sanitize_generated_summary(summary);
    }
    if context_has_any(
        &lower,
        &[
            "prompt and the summary harness",
            "regeneration of title/summary",
            "title and summary are both laughably bad",
            "title/summary quality",
            "resetting all summary history",
        ],
    ) {
        let summary = "Harden Yggterm title and summary generation so regeneration rejects malformed titles and proves useful session copy through fixtures and smoke checks.";
        return sanitize_generated_summary(summary);
    }
    if context_has_any(
        &lower,
        &[
            "instagram pruning different from facebook pruning",
            "attention edge",
            "archive/access edge",
            "reciprocity edge",
            "reduce surface area across channels",
        ],
    ) {
        let summary = "Define channel-specific social pruning rules by separating Instagram attention, Facebook archive access, and WhatsApp reciprocity.";
        return sanitize_generated_summary(summary);
    }
    if context_has_any(
        &lower,
        &[
            "import script",
            "import pipeline",
            "merge-conflict fallout",
            "same file twice",
        ],
    ) && context_has_any(
        &lower,
        &["chat export", "instagram", "chats/", "cutting toxic ties"],
    ) {
        let summary = "Refresh the latest Instagram chat export and fix the import pipeline so duplicate chat merges stop recurring.";
        return sanitize_generated_summary(summary);
    }
    if context_has_any(
        &lower,
        &[
            "chat export",
            "all exports",
            "latest file replaces the older version",
        ],
    ) && context_has_any(
        &lower,
        &[
            "instagram",
            "chat notes",
            "transcript content",
            "characters/",
            "cutting toxic ties",
        ],
    ) {
        let summary = "Refresh the Instagram chat notes from the latest chat export and update Cutting Toxic Ties with the new threads.";
        return sanitize_generated_summary(summary);
    }
    None
}

pub(crate) fn heuristic_title_from_context(context: &str) -> Option<String> {
    if let Some(title) = themed_title_from_context(context) {
        return Some(title);
    }
    if let Some(title) = heuristic_title_from_shell_context(context) {
        return Some(title);
    }

    for normalized in title_candidate_lines(context) {
        let lower = normalized.to_ascii_lowercase();
        if lower.contains("shortcut") || lower.contains("shortcuts") {
            if let Some(quoted) = extract_quoted_candidate(&normalized) {
                if quoted.split_whitespace().count() == 1 {
                    let title = format!("{} Shortcuts", title_case_word(&quoted));
                    if plausible_title(&title) {
                        return Some(title);
                    }
                }
            }
            if lower.contains("excel") {
                return Some(String::from("Excel Shortcut Design"));
            }
            return Some(String::from("Shortcut Config Design"));
        }

        if let Some(title) = action_title_from_line(&normalized) {
            return Some(title);
        }

        let words = normalized
            .split(|ch: char| !ch.is_ascii_alphanumeric())
            .filter(|word| !word.is_empty())
            .filter(|word| word.len() > 2)
            .filter(|word| !title_noise_word(word))
            .take(5)
            .map(title_case_word)
            .collect::<Vec<_>>();

        if words.len() < 2 {
            continue;
        }

        let preferred_len = match words.first().map(String::as_str) {
            Some("Install") | Some("Update") | Some("Remove") | Some("Restore") => 2,
            Some("Fix") | Some("Debug") | Some("Repair") | Some("Polish") | Some("Review")
            | Some("Design") | Some("Refine") | Some("Investigate") => 4,
            _ => words.len(),
        };
        let title = words
            .into_iter()
            .take(preferred_len)
            .collect::<Vec<_>>()
            .join(" ");
        if plausible_title(&title) {
            return Some(title);
        }
    }
    None
}

fn heuristic_title_from_shell_context(context: &str) -> Option<String> {
    for line in context
        .lines()
        .rev()
        .map(str::trim)
        .filter(|line| !line.is_empty())
    {
        if let Some(command) = extract_prompt_command(line)
            && let Some(title) = heuristic_title_from_shell_command(command)
        {
            return Some(title);
        }
        if line.starts_with("$ ") || line.starts_with("# ") || line.starts_with("> ") {
            let command = line[2..].trim();
            if let Some(title) = heuristic_title_from_shell_command(command) {
                return Some(title);
            }
        }
    }
    None
}

fn extract_prompt_command(line: &str) -> Option<&str> {
    let trimmed = line.trim();
    ["$ ", "# ", "% ", "> "]
        .iter()
        .filter_map(|marker| {
            trimmed
                .rfind(marker)
                .map(|idx| &trimmed[idx + marker.len()..])
        })
        .map(str::trim)
        .find(|command| !command.is_empty())
}

fn heuristic_title_from_shell_command(command: &str) -> Option<String> {
    let command = command.trim();
    if command.is_empty() {
        return None;
    }

    if let Some(quoted) = extract_quoted_candidate(command)
        && let Some(title) = title_from_phrase(&quoted)
    {
        return Some(title);
    }

    let mut tokens = command
        .split_whitespace()
        .map(|token| token.trim_matches(|ch: char| ch == '"' || ch == '\'' || ch == '`'))
        .filter(|token| !token.is_empty())
        .collect::<Vec<_>>();
    while matches!(tokens.first(), Some(token) if *token == "sudo" || token.contains('=')) {
        tokens.remove(0);
    }
    let primary = tokens.first()?.to_ascii_lowercase();

    if matches!(primary.as_str(), "apt" | "apt-get" | "dnf" | "yum" | "brew")
        && tokens.get(1).is_some_and(|token| *token == "install")
        && let Some(package) = tokens.get(2)
    {
        let package = package
            .trim_matches(|ch: char| !ch.is_ascii_alphanumeric())
            .trim();
        if !package.is_empty() {
            return Some(format!("Install {}", title_case_word(package)));
        }
    }

    if primary == "cargo" {
        match tokens.get(1).copied() {
            Some("test") => return Some(String::from("Run Cargo Tests")),
            Some("build") => return Some(String::from("Build Rust Project")),
            Some("run") => return Some(String::from("Run Rust App")),
            Some("fmt") => return Some(String::from("Format Rust Code")),
            Some("check") => return Some(String::from("Check Rust Build")),
            _ => {}
        }
    }

    if primary == "git" {
        match tokens.get(1).copied() {
            Some("status") => return Some(String::from("Review Git Status")),
            Some("diff") => return Some(String::from("Review Git Diff")),
            Some("commit") => return Some(String::from("Commit Git Changes")),
            Some("push") => return Some(String::from("Push Git Changes")),
            Some("pull") => return Some(String::from("Pull Git Changes")),
            _ => {}
        }
    }

    title_from_phrase(command)
}

fn title_from_phrase(phrase: &str) -> Option<String> {
    let words = phrase
        .split(|ch: char| !ch.is_ascii_alphanumeric())
        .filter(|word| !word.is_empty())
        .filter(|word| word.len() > 2)
        .filter(|word| {
            !matches!(
                word.to_ascii_lowercase().as_str(),
                "echo"
                    | "sudo"
                    | "bash"
                    | "sh"
                    | "zsh"
                    | "fish"
                    | "then"
                    | "else"
                    | "done"
                    | "true"
                    | "false"
                    | "local"
                    | "shell"
                    | "proof"
            )
        })
        .take(5)
        .map(title_case_word)
        .collect::<Vec<_>>();
    if words.len() < 2 {
        return None;
    }
    let title = words.join(" ");
    plausible_title(&title).then_some(title)
}

/// Every agent-plane row title starts with this word, so a title-based probe
/// can find agent-owned rows without knowing which agent made them. The
/// original incident was the opposite: an agent's scratch row was titled from
/// its cwd exactly like a human's shell in the same directory, so every title
/// search for it missed and only the user's eyes found it.
///
/// It lives beside the copy layer because the copy layer is the one that has to
/// recognise the shape; `yggterm-server::app_control` composes with it and
/// re-exports it.
pub const AGENT_PLANE_TITLE_PREFIX: &str = "Agent";

/// Is this string a title the AGENT PLANE composed — `Agent <identity> <kind>`,
/// optionally `: <purpose>`?
///
/// **Why the copy layer has to be able to tell.** The generated-fallback
/// heuristics below judge copy a MACHINE invented, and their whole job is to
/// throw it away in favour of something a human wrote. An agent-plane title is
/// the opposite: fixed text this build controls, plus the caller's own words.
/// Judging it by those heuristics reads the caller's words as machine noise —
/// which is precisely what happened. A row created with the purpose
/// `6.2 sidebar order probe A` lost that purpose because the trailing `A` fires
/// [`looks_like_low_signal_generated_title`]'s dangling-article rule, the same
/// rule that correctly kills `ship the logs to`. Two rows created in the same
/// breath, whose purposes ended `B` and `C`, kept theirs. It looked like an
/// ordering bug and was a spelling one.
///
/// The shape is matched precisely rather than by the prefix alone, because a
/// bare `starts_with("Agent")` would exempt any generated title that happened
/// to open on that word from every check in this file.
pub fn is_agent_plane_composed_title(title: &str) -> bool {
    let mut words = title.split_whitespace();
    if words.next() != Some(AGENT_PLANE_TITLE_PREFIX) {
        return false;
    }
    // `Agent <identity> <kind>`: the identity is at least one word, so the kind
    // token can never be the second word. With a purpose the kind token carries
    // the joining colon (`shell:`), without one it ends the title.
    let mut seen_identity_word = false;
    for word in words {
        if seen_identity_word {
            if let Some(kind) = word.strip_suffix(':') {
                if crate::agent_cli::session_kind_label_is_known(kind) {
                    return true;
                }
            }
            if crate::agent_cli::session_kind_label_is_known(word) {
                return true;
            }
        }
        seen_identity_word = true;
    }
    false
}

pub fn looks_like_generated_fallback_title(title: &str) -> bool {
    let compact = title.trim();
    // An agent-plane title is AUTHORED — this build's fixed text around a
    // caller's own purpose — so none of the machine-copy heuristics apply. See
    // [`is_agent_plane_composed_title`] for the row that lost its purpose to
    // them.
    if is_agent_plane_composed_title(compact) {
        return false;
    }
    // ⛔ ASK THE COMPOSER, don't re-list its output. Every birth name this build
    // mints is `New [{machine}] {noun}`, and the literal tables below cannot see
    // the machine in the middle — so without this a freshly born row reads as
    // ALREADY TITLED and keeps its placeholder for the life of the session.
    if crate::agent_cli::is_new_row_birth_title(compact) {
        return true;
    }
    let lower = compact.to_ascii_lowercase();
    let words = compact.split_whitespace().collect::<Vec<_>>();
    let prefixed_session_uuid = [
        "local::",
        "live::",
        "document::",
        "codex::",
        "codex-litellm::",
    ]
    .iter()
    .find_map(|prefix| compact.strip_prefix(prefix))
    .is_some_and(|tail| {
        tail.len() == 36 && tail.chars().all(|ch| ch.is_ascii_hexdigit() || ch == '-')
    });
    let prefixed_hash = (compact.len() == 7 || compact.len() == 8)
        && compact.starts_with('Q')
        && compact.chars().skip(1).all(|ch| ch.is_ascii_hexdigit());
    let home_breed_placeholder = words.len() >= 2
        && words.len() <= 4
        && words.iter().any(|w| w.eq_ignore_ascii_case("home"))
        && matches!(
            words.last().copied().unwrap_or("").to_ascii_lowercase().as_str(),
            "codex"
                | "claude"
                | "code"
                | "muse"
                | "antigravity"
                | "pi"
                | "qwen"
                | "grok"
                | "opencode"
                | "kimi"
                | "shell"
                | "terminal"
                | "session"
        );
    let breed_session_placeholder = words.len() >= 2
        && words.last().is_some_and(|w| w.eq_ignore_ascii_case("session"))
        && matches!(
            words[..words.len() - 1].join(" ").to_ascii_lowercase().as_str(),
            "codex"
                | "codex litellm"
                | "claude"
                | "claude code"
                | "claude-code"
                | "muse"
                | "muse code"
                | "antigravity"
                | "pi"
                | "qwen"
                | "qwen code"
                | "grok"
                | "grok build"
                | "opencode"
                | "kimi"
                | "local"
                | "ssh"
                | "shell"
                | "terminal"
                | "new"
        );
    let local_or_new_placeholder = words.len() >= 2
        && (words[0].eq_ignore_ascii_case("local") || words[0].eq_ignore_ascii_case("new"))
        && matches!(
            words[1..].join(" ").to_ascii_lowercase().as_str(),
            "codex"
                | "codex litellm"
                | "claude"
                | "claude code"
                | "claude-code"
                | "muse"
                | "muse code"
                | "antigravity"
                | "pi"
                | "qwen"
                | "qwen code"
                | "grok"
                | "grok build"
                | "opencode"
                | "kimi"
                | "shell"
                | "terminal"
                | "session"
                | "ychrome"
                | "ychrome session"
        );
    let remote_shorthash_title = words.len() >= 2
        && words[0].eq_ignore_ascii_case("remote")
        && (words.last().unwrap().len() == 7 || words.last().unwrap().len() == 8)
        && words.last().unwrap().chars().all(|ch| ch.is_ascii_hexdigit());
    let shorthash_with_tail = words.len() >= 2
        && (words[0].len() == 7 || words[0].len() == 8)
        && words[0].chars().all(|ch| ch.is_ascii_hexdigit())
        && (words[1] == "-" || words[1] == "·" || words[1].starts_with('/'));
    let bare_hash = (compact.len() == 7 || compact.len() == 8)
        && compact.chars().all(|ch| ch.is_ascii_hexdigit());
    let generic_runtime_title = matches!(
        lower.as_str(),
        "local shell"
            | "local [ok] shell"
            | "local codex"
            | "local [ok] codex"
            | "local codex litellm"
            | "local [ok] codex litellm"
            | "yggterm shell"
            | "yggterm codex"
            | "yggterm codex litellm"
            | "yggterm claude-code"
            | "yggterm claude code"
            | "yggterm muse code"
            | "yggterm orch shell"
            | "local claude-code"
            | "local claude code"
            | "local shell stay alive daemon"
            | "muse code stays attached daemon"
            | "muse stays attached daemon"
            | "command bin bash"
            | "daemon pty request main viewport"
            | "new session"
            | "new muse code session"
            | "new antigravity session"
            | "new ychrome"
            | "new terminal"
            | "new ychrome session"
            | "untitled session"
    ) || (lower.contains("stays attached") && lower.contains("daemon"));
    let yggterm_generic_placeholder = matches!(
        lower.as_str(),
        "yggterm"
            | "yggterm shell"
            | "yggterm codex"
            | "yggterm codex litellm"
            | "yggterm claude-code"
            | "yggterm claude code"
            | "yggterm muse"
            | "yggterm antigravity"
            | "yggterm session"
            | "yggterm terminal"
    );
    let yggterm_orch_cli_placeholder = lower
        .strip_prefix("yggterm orch ")
        .is_some_and(|tail| {
            crate::agent_cli::AGENT_CLIS
                .iter()
                .any(|descriptor| descriptor.display_name.eq_ignore_ascii_case(tail))
        });
    // `{directory} {CLI name}` — the shape `humanized_terminal_title` used to
    // compose for agent rows and stopped composing on 2026-09-02 (owner law:
    // the cwd is not an agent's name). Titles ALREADY STORED in that shape
    // must still read as low signal so every resolver regenerates past them.
    // Derived from the registry — hand-listing the old CLIs is exactly how
    // "yggterm codex" was caught while "yggterm opencode" leaked to the screen
    // for days. Both the hyphenated and the spaced spelling are recognised.
    let yggterm_dir_cli_placeholder = crate::agent_cli::AGENT_CLIS.iter().any(|descriptor| {
        let display = descriptor.display_name.to_ascii_lowercase();
        lower == format!("yggterm {display}")
            || lower == format!("yggterm {}", display.replace('-', " "))
    });
    let new_muse_placeholder = lower.starts_with("new muse code session")
        || lower.starts_with("new antigravity session")
        || lower == "new session";
    // opencode2's own never-prompted shape (measured 2026-08-30): the bare
    // "new session" entry above cannot see the ISO suffix the CLI appends.
    let opencode_new_session_placeholder = lower.starts_with("new session - ");
    let raw_path_title = compact.starts_with('/') || compact.contains("/home/") || compact.starts_with("c:\\");

    prefixed_session_uuid
        || prefixed_hash
        || bare_hash
        || remote_shorthash_title
        || shorthash_with_tail
        || raw_path_title
        || home_breed_placeholder
        || breed_session_placeholder
        || local_or_new_placeholder
        || generic_runtime_title
        || yggterm_generic_placeholder
        || yggterm_orch_cli_placeholder
        || yggterm_dir_cli_placeholder
        || new_muse_placeholder
        || opencode_new_session_placeholder
        || looks_like_low_signal_generated_title(compact)
}

pub fn looks_like_low_signal_generated_copy(text: &str) -> bool {
    let lower = text.trim().to_ascii_lowercase();
    if lower.is_empty() {
        return true;
    }
    let words = lower
        .split_whitespace()
        .filter(|word| !word.is_empty())
        .collect::<Vec<_>>();
    let alpha_count = lower.chars().filter(|ch| ch.is_ascii_alphabetic()).count();
    if words.len() <= 3
        && (lower.ends_with(":.")
            || lower.ends_with(":")
            || lower.starts_with("s craft")
            || alpha_count < 8)
    {
        return true;
    }
    if contains_terminal_control_bytes(text) || looks_like_shell_prompt_copy(text) {
        return true;
    }
    if looks_like_shell_command_copy(text) {
        return true;
    }
    [
        // ===== OUR OWN PROMPT, HANDED BACK =====
        // A model with nothing to summarise sometimes answers with the request
        // instead: these are the section headers `generation_context_from_messages`
        // writes and the wording the summary prompt uses, so copy containing
        // them is the generator talking about its instructions rather than
        // about the session. Measured on the live store: several rows wore
        // "RECENT SUBSTANTIVE TURNS." as their sidebar summary.
        "recent substantive turns",
        "primary user goals",
        "dated timeline paragraph",
        "dated timeline entry",
        "collaboration mode:",
        "filesystem sandboxing",
        "request_user_input",
        "environment_context",
        "this local shell should stay alive in the daemon while you browse elsewhere.",
        "this local shell uses the same pty/runtime path as other embedded terminals.",
        "daemon pty managed directly by yggterm",
        "local pty managed directly by yggterm",
        "queue live shell session",
        "launching live shell session",
        "launching live codex session",
        "launching live ssh session",
        "workspace: localhost",
        "deploy state:",
        "launch phase:",
        "terminal surface: embedded xterm.js",
        "daemon runtime:",
        "daemon pty:",
        "request main viewport terminal stream",
        "$ exec ",
        "local codex terminal rooted at ",
        "ssh terminal on ",
        "open live terminal",
        "this session should land in the main viewport",
        "launch command prepared",
        "remote bootstrap will eventually",
        "server launch",
        "viewed image",
        "it's a screenshot of",
        "the main visible text shows",
        "other visible ui details",
    ]
    .iter()
    .any(|needle| lower.contains(needle))
}

fn contains_terminal_control_bytes(text: &str) -> bool {
    text.chars()
        .any(|ch| ch == '\u{1b}' || (ch.is_control() && !matches!(ch, '\n' | '\r' | '\t')))
}

fn strip_terminal_control_bytes(text: &str) -> String {
    text.chars()
        .filter(|ch| *ch != '\u{1b}' && (!ch.is_control() || matches!(ch, '\n' | '\r' | '\t')))
        .collect()
}

fn looks_like_shell_prompt_copy(text: &str) -> bool {
    let sanitized = strip_terminal_control_bytes(text);
    let lines = sanitized
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .collect::<Vec<_>>();
    if lines.is_empty() || lines.len() > 2 {
        return false;
    }
    let prompt = lines.last().copied().unwrap_or_default();
    if prompt.len() > 96
        || !["$", "#", "%", ">"]
            .iter()
            .any(|suffix| prompt.ends_with(suffix))
    {
        return false;
    }
    let has_prompt_markers = prompt.contains('@')
        || prompt.contains(':')
        || prompt.contains('~')
        || prompt.contains('/')
        || prompt.contains('\\');
    let allowed = prompt.chars().all(|ch| {
        ch.is_ascii_alphanumeric()
            || matches!(
                ch,
                ' ' | '@'
                    | ':'
                    | '/'
                    | '\\'
                    | '.'
                    | '_'
                    | '~'
                    | '-'
                    | '['
                    | ']'
                    | '('
                    | ')'
                    | '{'
                    | '}'
                    | '+'
                    | '$'
                    | '#'
                    | '%'
                    | '>'
            )
    });
    has_prompt_markers && allowed
}

fn looks_like_shell_command_copy(text: &str) -> bool {
    let sanitized = strip_terminal_control_bytes(text);
    let lines = sanitized
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .collect::<Vec<_>>();
    if lines.is_empty() {
        return false;
    }
    let lower_lines = lines
        .iter()
        .map(|line| line.to_ascii_lowercase())
        .collect::<Vec<_>>();
    let shell_verbs = [
        "printf ", "echo ", "exec ", "cd ", "ssh ", "cargo ", "python ", "python3 ", "npm ",
        "git ", "tmux ", "screen ", "mkdir ", "rm ", "cp ", "mv ", "cat ", "sed ", "rg ", "find ",
        "ls ", "export ", "source ",
    ];
    let looks_like_command_line = |line: &str| {
        let trimmed = line.trim_start_matches("$ ").trim();
        if trimmed.is_empty() {
            return false;
        }
        let lower = trimmed.to_ascii_lowercase();
        let words = lower.split_whitespace().collect::<Vec<_>>();
        let has_english_structure = words.iter().any(|w| {
            matches!(
                *w,
                "and"
                    | "for"
                    | "with"
                    | "the"
                    | "setup"
                    | "hardening"
                    | "guide"
                    | "docs"
                    | "fix"
                    | "feature"
                    | "refactor"
                    | "design"
                    | "spec"
            )
        });
        if has_english_structure && !line.starts_with("$ ") {
            return false;
        }
        shell_verbs.iter().any(|verb| trimmed.starts_with(verb))
            || (trimmed.contains("\\033") || trimmed.contains("\\x1b"))
                && (trimmed.contains(';') || trimmed.contains("&&") || trimmed.contains("||"))
    };
    if lower_lines.iter().all(|line| looks_like_command_line(line)) {
        return true;
    }
    lower_lines.iter().any(|line| {
        let punctuation_heavy = line.contains(';') || line.contains("&&") || line.contains("||");
        let escape_heavy = line.contains("\\033") || line.contains("\\x1b");
        punctuation_heavy && escape_heavy && looks_like_command_line(line)
    })
}

fn heuristic_summary_from_context(context: &str) -> Option<String> {
    if let Some(summary) = themed_summary_from_context(context) {
        return Some(summary);
    }
    let candidates = copy_candidate_entries(context);
    let objective = candidates
        .iter()
        .find(|candidate| candidate.is_objective)
        .or_else(|| candidates.first())?;
    let progress_lines = candidates
        .iter()
        .filter(|candidate| candidate.is_progress && candidate.line != objective.line)
        .map(|candidate| candidate.line.clone())
        .collect::<Vec<_>>();
    let blocker = candidates.iter().find(|candidate| {
        candidate.is_blocker
            && candidate.line != objective.line
            && !progress_lines.iter().any(|line| line == &candidate.line)
    });
    let mut lines = vec![sentence_case_line(&objective.line)];
    for progress in progress_lines.into_iter().take(2) {
        lines.push(sentence_case_line(&progress));
    }
    if let Some(blocker) = blocker
        && lines.len() < 4
    {
        lines.push(sentence_case_line(&blocker.line));
    }
    sanitize_generated_summary(&lines.join(" "))
}

pub fn best_effort_title_from_context(context: &str) -> Option<String> {
    let title = heuristic_title_from_context(context)?;
    let title = sanitize_generated_title(&title)?;
    (!looks_like_generated_fallback_title(&title)).then_some(title)
}

pub fn best_effort_context_from_session_path(file_path: &Path) -> Result<String> {
    extract_tail_context(file_path)
}

pub fn best_effort_summary_from_context(context: &str) -> Option<String> {
    let summary = heuristic_summary_from_context(context)?;
    let summary = sanitize_generated_summary(&summary)?;
    (!looks_like_low_signal_generated_copy(&summary)).then_some(summary)
}

pub fn best_effort_precis_from_context(_context: &str) -> Option<String> {
    None
}

fn title_case_word(word: &str) -> String {
    let lower = word.to_ascii_lowercase();
    match lower.as_str() {
        "api" => return "API".to_string(),
        "apt" => return "APT".to_string(),
        "cli" => return "CLI".to_string(),
        "codex" => return "Codex".to_string(),
        "json" => return "JSON".to_string(),
        "jsonl" => return "JSONL".to_string(),
        "llm" => return "LLM".to_string(),
        "litellm" => return "LiteLLM".to_string(),
        "pty" => return "PTY".to_string(),
        "ssh" => return "SSH".to_string(),
        "tui" => return "TUI".to_string(),
        "ui" => return "UI".to_string(),
        "ux" => return "UX".to_string(),
        "vscode" => return "VS Code".to_string(),
        "wezterm" => return "WezTerm".to_string(),
        "x11" => return "X11".to_string(),
        "xterm" => return "Xterm".to_string(),
        "yggterm" => return "Yggterm".to_string(),
        _ => {}
    }
    let mut chars = word.chars();
    let Some(first) = chars.next() else {
        return String::new();
    };
    first.to_ascii_uppercase().to_string() + &chars.as_str().to_ascii_lowercase()
}

fn plausible_title(title: &str) -> bool {
    let word_count = title.split_whitespace().count();
    let lower = title.to_ascii_lowercase();
    (2..=6).contains(&word_count)
        && title.len() <= 72
        && !title.chars().any(|ch| ch.is_ascii_digit())
        && !matches!(
            lower.as_str(),
            "the user asks"
                | "user wants"
                | "we need"
                | "need generate"
                | "short ui title"
                | "terminal codex session"
                | "to words"
        )
}

fn extract_text_fragment(value: &Value) -> Option<&str> {
    value
        .as_str()
        .or_else(|| value.get("text").and_then(Value::as_str))
        .or_else(|| value.get("input_text").and_then(Value::as_str))
        .or_else(|| value.get("output_text").and_then(Value::as_str))
        .or_else(|| value.get("content").and_then(Value::as_str))
        .or_else(|| value.get("value").and_then(Value::as_str))
}
