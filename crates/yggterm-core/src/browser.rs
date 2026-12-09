// Incident identifiers are redacted; resolve them through local session records.
// Fixture identifiers marked redacted are synthetic and resolved within each test.
use crate::{SessionKind, SessionNode, SessionNodeKind, WorkspaceDocumentKind, WorkspaceGroupKind};
use dirs::home_dir;
use std::collections::{HashMap, HashSet};
use std::hash::{Hash, Hasher};
use std::path::Path;
use std::time::Instant;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BrowserRowKind {
    Group,
    Separator,
    Session,
    Document,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BrowserRow {
    pub kind: BrowserRowKind,
    pub full_path: String,
    pub label: String,
    pub detail_label: String,
    pub document_kind: Option<WorkspaceDocumentKind>,
    pub group_kind: Option<WorkspaceGroupKind>,
    pub session_title: Option<String>,
    pub depth: usize,
    pub host_label: String,
    pub descendant_sessions: usize,
    pub expanded: bool,
    pub session_id: Option<String>,
    pub session_cwd: Option<String>,
    /// Authoritative kind tag for sessions. When `Some`, callers should prefer
    /// this over path-prefix heuristics — it is set by row builders that
    /// originate from a `ManagedSessionView` (where `kind` is the SSOT). For
    /// rows synthesized from file paths or stored metadata where kind cannot
    /// be known without parsing, this stays `None` and callers fall back to
    /// path-prefix dispatch. See [[spec-unify-local-remote]].
    pub session_kind: Option<SessionKind>,
}

impl BrowserRow {
    /// Whether this row represents a first-class agent CLI session (Codex, Claude Code, Muse, etc.)
    pub fn is_agent_session(&self) -> bool {
        if self.kind != BrowserRowKind::Session {
            return false;
        }
        if let Some(kind) = self.session_kind {
            return kind.is_agent();
        }
        if self.full_path.ends_with(".jsonl") {
            return true;
        }
        crate::agent_scheme::session_kind_for_path(&self.full_path)
            .map(|k| k.is_agent())
            .unwrap_or(false)
    }

    /// Whether this row is a second-class plain shell terminal (Shell or SshShell).
    pub fn is_plain_shell(&self) -> bool {
        if self.kind != BrowserRowKind::Session {
            return false;
        }
        if let Some(kind) = self.session_kind {
            return matches!(kind, SessionKind::Shell | SessionKind::SshShell);
        }
        matches!(
            crate::agent_scheme::session_kind_for_path(&self.full_path),
            Some(SessionKind::Shell | SessionKind::SshShell)
        ) || self.full_path.starts_with("local://")
            || self.full_path.starts_with("live::")
            || self.full_path.starts_with("ssh://")
    }

    /// Whether this row is a resumable startpage candidate — a first-class
    /// agent session, the same universe `server startpage ls` counts.
    pub fn is_start_page_candidate(&self) -> bool {
        // A workspace document — a terminal recipe included — is not RECENT
        // WORK. Recipes stay reachable from the sidebar tree; counting one on
        // the start page made the page header disagree with `server startpage
        // ls`'s `durable_count` by exactly the number of recipes, forever, and
        // the page's universe must be the same one the verbs count: durable
        // agent sessions.
        if self.kind == BrowserRowKind::Document {
            return false;
        }
        self.is_agent_session()
    }
}

#[derive(Debug, Clone)]
pub struct SessionBrowserState {
    root: SessionNode,
    filter_query: String,
    expanded_paths: HashSet<String>,
    // Groups the user has explicitly collapsed (mirror of the shell's persisted
    // user_collapsed_synthetic_paths SSOT). Subtracted from the default level-one
    // seeding on every restore_ui_state so an explicit collapse of a level-one
    // local group (e.g. the "local" machine root) outranks the default-open and
    // survives restarts — same guarantee synthetic groups already had.
    collapsed_paths: HashSet<String>,
    rows: Vec<BrowserRow>,
    // [s55-projection] The all-rows projection (the expensive whole-tree walk
    // behind `all_rows()`) built at most once per instance. `root` never
    // mutates after construction — the constructor-only initialization is
    // enforced by the source-scan gate in the shell suite — so the projection
    // is immutable for the instance's life and sharing one Arc across callers
    // is always fresh. NEVER hand-mutate the cached Vec; a caller that needs
    // owned rows clones explicitly at its own site. The Cell counts
    // initializations for the falsifier's exact-one bar (the state is only
    // ever touched behind the shell's state lock, so Cell suffices; a Clone
    // of the browser carries its own counter, matching its own fresh cache).
    all_rows_projection: std::sync::OnceLock<std::sync::Arc<Vec<BrowserRow>>>,
    projection_inits: std::cell::Cell<usize>,
    // [s56-merge-key] Cached merge-key fingerprints for the two row-walk
    // inputs. Both are CONTENT identity (the same field-by-field hash the
    // key fn computes over a fresh hasher), never a pointer identity: equal
    // trees carry equal fingerprints. The projection's is set inside the
    // projection's own cold window; the rows' is recomputed by rebuild_rows.
    all_rows_merge_fp: std::sync::OnceLock<u64>,
    rows_merge_fp: std::cell::Cell<Option<u64>>,
    selected_path: Option<String>,
    metrics: BrowserMetrics,
}

#[derive(Debug, Clone, Copy, Default)]
pub struct BrowserMetrics {
    pub row_count: usize,
    pub rebuild_count: usize,
    pub last_rebuild_ms: f32,
}

impl SessionBrowserState {
    pub fn new(root: SessionNode) -> Self {
        let expanded_paths = default_level_one_expanded_paths(&root);
        let mut this = Self {
            root,
            filter_query: String::new(),
            expanded_paths,
            collapsed_paths: HashSet::new(),
            rows: Vec::new(),
            all_rows_projection: std::sync::OnceLock::new(),
            projection_inits: std::cell::Cell::new(0),
            all_rows_merge_fp: std::sync::OnceLock::new(),
            rows_merge_fp: std::cell::Cell::new(None),
            selected_path: None,
            metrics: BrowserMetrics::default(),
        };
        this.rebuild_rows();
        this.selected_path = first_session_path(&this.root);
        this
    }

    pub fn rows(&self) -> &[BrowserRow] {
        &self.rows
    }

    pub fn search_rows(&self) -> Vec<BrowserRow> {
        let filter = self.filter_query.to_ascii_lowercase();
        let short_ids = unique_session_short_ids(&self.root);
        let mut expanded_paths = HashSet::new();
        collect_group_paths(&self.root, &mut expanded_paths);
        let mut rows = Vec::new();
        flatten_rows(
            &self.root,
            0,
            &filter,
            &expanded_paths,
            &short_ids,
            &mut rows,
            true,
        );
        rows
    }

    /// The tree's own rows with every group expanded and no filter — the
    /// full projection, independent of expansion state and search query.
    ///
    /// [s55-projection] The walk behind this used to run fresh on EVERY call,
    /// and `ShellState::snapshot()` calls it on every cache-miss merge — a
    /// 50-115ms whole-tree traversal on the UI thread once the cwd tree
    /// materializes (s54 phase profile). `root` is immutable per instance, so
    /// the projection is built at most once and shared as an Arc. The cached
    /// Vec is never mutated; callers borrow through the Arc (`as_slice()` /
    /// `.iter()`) and clone explicitly only where they need owned rows.
    pub fn all_rows(&self) -> std::sync::Arc<Vec<BrowserRow>> {
        if let Some(cached) = self.all_rows_projection.get() {
            return std::sync::Arc::clone(cached);
        }
        self.all_rows_projection
            .get_or_init(|| {
                self.projection_inits
                    .set(self.projection_inits.get() + 1);
                // [s56-merge-key] The fingerprint rides the same cold window
                // that builds the projection: one instance, one walk, one
                // hash — the per-window key computation borrows it instead of
                // re-walking the whole tree every frame.
                let rows = Self::build_all_rows_projection(&self.root);
                self.all_rows_merge_fp
                    .set(projection_rows_merge_fingerprint(&rows));
                std::sync::Arc::new(rows)
            })
            .clone()
    }

    /// [s56-merge-key] The projection input's merge-key sub-hash. Computed
    /// inside the projection's own cold window (see [`Self::all_rows`]); the
    /// fallback only serves a caller that arrived before the build. It MUST
    /// equal what [`projection_rows_merge_fingerprint`] computes over
    /// [`Self::all_rows`] at any instant — one definition in this module
    /// guarantees it.
    pub fn all_rows_merge_fingerprint(&self) -> u64 {
        if let Some(&fp) = self.all_rows_merge_fp.get() {
            return fp;
        }
        let fp = projection_rows_merge_fingerprint(&self.all_rows());
        self.all_rows_merge_fp.set(fp);
        fp
    }

    /// [s56-merge-key] The visible-rows input's merge-key sub-hash. `rows` is
    /// written only by [`Self::rebuild_rows`], which recomputes the
    /// fingerprint there — so this value is always exactly the hash of
    /// [`Self::rows`].
    pub fn rows_merge_fingerprint(&self) -> u64 {
        if let Some(fp) = self.rows_merge_fp.get() {
            return fp;
        }
        let fp = stored_rows_merge_fingerprint(&self.rows);
        self.rows_merge_fp.set(Some(fp));
        fp
    }

    /// The pure function of `root` behind [`Self::all_rows`]. Kept separate so
    /// the cache wrapper stays auditable at a glance.
    fn build_all_rows_projection(root: &SessionNode) -> Vec<BrowserRow> {
        let short_ids = unique_session_short_ids(root);
        let mut expanded_paths = HashSet::new();
        collect_group_paths(root, &mut expanded_paths);
        let mut rows = Vec::new();
        flatten_rows(root, 0, "", &expanded_paths, &short_ids, &mut rows, true);
        rows
    }

    /// How many times this instance initialized the all-rows projection.
    /// The falsifier's exact-one bar: any demanded instance reports at most
    /// one, and only when some caller actually asked.
    pub fn projection_init_count(&self) -> usize {
        self.projection_inits.get()
    }

    pub fn root(&self) -> &SessionNode {
        &self.root
    }

    pub fn filter_query(&self) -> &str {
        &self.filter_query
    }

    pub fn set_filter_query(&mut self, query: impl Into<String>) {
        self.filter_query = query.into();
        self.rebuild_rows();
        self.ensure_selection();
    }

    pub fn selected_path(&self) -> Option<&str> {
        self.selected_path.as_deref()
    }

    pub fn expanded_paths(&self) -> Vec<String> {
        let mut paths = self.expanded_paths.iter().cloned().collect::<Vec<_>>();
        paths.sort();
        paths
    }

    pub fn expanded_path_set(&self) -> HashSet<String> {
        self.expanded_paths.clone()
    }

    pub fn selected_row(&self) -> Option<&BrowserRow> {
        self.selected_path
            .as_deref()
            .and_then(|path| self.rows.iter().find(|row| row.full_path == path))
            .or_else(|| self.rows.first())
    }

    pub fn metrics(&self) -> BrowserMetrics {
        self.metrics
    }

    pub fn select_path(&mut self, path: impl Into<String>) {
        let path = path.into();
        if self.rows.iter().any(|row| row.full_path == path) {
            self.selected_path = Some(path);
        }
    }

    pub fn clear_selection(&mut self) {
        self.selected_path = None;
    }

    /// Mirror of the shell's persisted user-collapse set. Subtracted from the
    /// default level-one seeding in `restore_ui_state` so an explicit collapse
    /// of a level-one local group survives rebuilds and restarts.
    pub fn set_collapsed_paths(&mut self, paths: HashSet<String>) {
        self.collapsed_paths = paths;
    }

    /// True when `path` is force-expanded by the default seeding — i.e. the tree
    /// ROOT itself or a level-one group child (exactly the set
    /// `default_level_one_expanded_paths` opens). The shell uses this to decide
    /// which non-synthetic collapses to persist: those are precisely the groups
    /// the default would otherwise re-open on every restore. NOTE the root is
    /// included — on a local-only tree the "local" machine row IS `root.path`
    /// (not a level-one child), so a child-only check missed it and the local
    /// tree re-expanded on restart (finding-sidebar-collapse-not-persisted).
    pub fn is_default_open_group(&self, path: &str) -> bool {
        default_level_one_expanded_paths(&self.root).contains(path)
    }

    pub fn restore_ui_state(&mut self, expanded_paths: &[String], selected_path: Option<&str>) {
        self.expanded_paths = default_level_one_expanded_paths(&self.root);
        self.expanded_paths.extend(
            expanded_paths
                .iter()
                .filter(|path| {
                    is_level_one_group_path(&self.root, path) || is_virtual_group_path(path)
                })
                .cloned(),
        );
        // An explicit user collapse outranks the default-open seeding above.
        self.expanded_paths
            .retain(|path| !self.collapsed_paths.contains(path));
        if let Some(path) = selected_path
            && selected_path_should_expand_ancestors(path)
        {
            for ancestor in Path::new(path).ancestors().skip(1) {
                self.expanded_paths.insert(ancestor.display().to_string());
            }
        }
        self.rebuild_rows();
        if let Some(path) = selected_path {
            self.select_path(path.to_string());
        }
        self.ensure_selection();
    }

    pub fn restore_ui_state_preserving_expanded_paths(
        &mut self,
        expanded_paths: &[String],
        selected_path: Option<&str>,
    ) {
        self.expanded_paths = default_level_one_expanded_paths(&self.root);
        self.expanded_paths.extend(expanded_paths.iter().cloned());
        // An explicit user collapse outranks the default-open seeding above.
        self.expanded_paths
            .retain(|path| !self.collapsed_paths.contains(path));
        self.rebuild_rows();
        if let Some(path) = selected_path {
            self.select_path(path.to_string());
        }
        self.ensure_selection();
    }

    pub fn toggle_group(&mut self, path: &str) {
        if !self.expanded_paths.remove(path) {
            self.expanded_paths.insert(path.to_string());
        }
        self.rebuild_rows();
        self.ensure_selection();
    }

    pub fn toggle_virtual_group(&mut self, path: &str) {
        if !self.expanded_paths.remove(path) {
            self.expanded_paths.insert(path.to_string());
        }
    }

    pub fn ensure_expanded_paths<I>(&mut self, paths: I)
    where
        I: IntoIterator<Item = String>,
    {
        let mut changed = false;
        for path in paths {
            changed |= self.expanded_paths.insert(path);
        }
        if changed {
            self.rebuild_rows();
            self.ensure_selection();
        }
    }

    pub fn ensure_visible_path(&mut self, path: &str) {
        let mut changed = false;
        // Filesystem-ancestor expansion only makes sense for real file paths;
        // URL-ish session keys (remote-cc://…) and synthetic groups (__…)
        // would otherwise litter expanded_paths with junk like "remote-cc:".
        if selected_path_should_expand_ancestors(path) {
            for ancestor in Path::new(path).ancestors().skip(1) {
                changed |= self.expanded_paths.insert(ancestor.display().to_string());
            }
        }
        if changed {
            self.rebuild_rows();
            self.ensure_selection();
        }
        self.select_path(path.to_string());
    }

    pub fn total_sessions(&self) -> usize {
        self.rows
            .iter()
            .filter(|row| matches!(row.kind, BrowserRowKind::Session | BrowserRowKind::Document))
            .count()
    }

    pub fn total_session_count(&self) -> usize {
        count_leaf_sessions(&self.root)
    }

    pub fn selected_index(&self) -> Option<usize> {
        let path = self.selected_path.as_deref()?;
        self.rows.iter().position(|row| row.full_path == path)
    }

    pub fn selected_session_index(&self) -> Option<usize> {
        self.selected_path.as_deref().and_then(|path| {
            self.rows.iter().position(|row| {
                matches!(row.kind, BrowserRowKind::Session | BrowserRowKind::Document)
                    && row.full_path == path
            })
        })
    }

    pub fn select_next_session(&mut self) -> Option<usize> {
        self.select_session_relative(1)
    }

    pub fn select_previous_session(&mut self) -> Option<usize> {
        self.select_session_relative(-1)
    }

    fn ensure_selection(&mut self) {
        let selected_missing = self
            .selected_path
            .as_deref()
            .is_none_or(|path| !self.rows.iter().any(|row| row.full_path == path));
        if selected_missing {
            self.selected_path = self
                .rows
                .iter()
                .find(|row| matches!(row.kind, BrowserRowKind::Session | BrowserRowKind::Document))
                .map(|row| row.full_path.clone());
        }
    }

    fn rebuild_rows(&mut self) {
        let started_at = Instant::now();
        self.rows.clear();
        let filter = self.filter_query.to_ascii_lowercase();
        let short_ids = unique_session_short_ids(&self.root);
        flatten_rows(
            &self.root,
            0,
            &filter,
            &self.expanded_paths,
            &short_ids,
            &mut self.rows,
            true,
        );
        self.metrics.row_count = self.rows.len();
        self.metrics.rebuild_count += 1;
        self.metrics.last_rebuild_ms = started_at.elapsed().as_secs_f32() * 1000.0;
        // [s56-merge-key] rows() is written only here, so the fingerprint is
        // recomputed with the rows and never drifts from hash(rows()).
        self.rows_merge_fp
            .set(Some(stored_rows_merge_fingerprint(&self.rows)));
    }

    fn select_session_relative(&mut self, delta: isize) -> Option<usize> {
        let session_indexes = self
            .rows
            .iter()
            .enumerate()
            .filter_map(|(ix, row)| {
                matches!(row.kind, BrowserRowKind::Session | BrowserRowKind::Document).then_some(ix)
            })
            .collect::<Vec<_>>();
        if session_indexes.is_empty() {
            return None;
        }

        let current_position = self
            .selected_session_index()
            .and_then(|selected_ix| session_indexes.iter().position(|ix| *ix == selected_ix))
            .unwrap_or(0);

        let len = session_indexes.len() as isize;
        let next_position = (current_position as isize + delta).rem_euclid(len) as usize;
        let next_ix = session_indexes[next_position];
        self.selected_path = Some(self.rows[next_ix].full_path.clone());
        Some(next_ix)
    }
}

/// Whether selecting `path` should expand its ancestor folders.
///
/// A path inside a CLI's OWN store is a transcript, not a tree folder: its
/// ancestors are the CLI's storage dirs (codex's `2026/07/25`, CC's encoded
/// project dir), which are not nodes the user navigates.
///
/// ⚠ Covers the codex stores only. Claude Code's store is a RECORDED HOLE
/// (`KNOWN_STORE_PREDICATE_HOLES`) — a CC leaf's `path` is its real
/// `~/.claude/projects/…jsonl` file, so it takes the folder branch today.
/// Closing it changes what the tree expands on a CC click, which is a
/// user-visible change and belongs to a phase that can prove it live, not to
/// this refactor.
fn selected_path_should_expand_ancestors(path: &str) -> bool {
    // ⚠ Was `!codex_family_store_path(path)` — the codex forks only. A store
    // path is not a place in the user's filesystem tree, it is where a CLI
    // keeps its transcripts, so expanding its ancestors walks the sidebar into
    // `~/.claude/projects/…` or `~/.qwen/projects/…`. Every registered store
    // has that property; hand-listing two of them meant the third onwards was
    // wrong, which is what `KNOWN_STORE_PREDICATE_HOLES` recorded for CC.
    !path.contains("://") && !path.starts_with("__") && !agent_cli_store_path(path)
}

/// True when `path` is inside ANY registered agent CLI's session store.
fn agent_cli_store_path(path: &str) -> bool {
    crate::agent_cli::AGENT_CLIS
        .iter()
        .any(|descriptor| descriptor.store_path_is_under_root(path))
}


fn default_level_one_expanded_paths(root: &SessionNode) -> HashSet<String> {
    let mut expanded_paths = HashSet::new();
    if !root.children.is_empty() {
        expanded_paths.insert(root.path.display().to_string());
        for child in &root.children {
            if child.kind == SessionNodeKind::Group {
                expanded_paths.insert(child.path.display().to_string());
            }
        }
    }
    expanded_paths
}

fn is_level_one_group_path(root: &SessionNode, path: &str) -> bool {
    root.children.iter().any(|child| {
        child.kind == SessionNodeKind::Group && child.path.display().to_string() == path
    })
}

fn is_virtual_group_path(path: &str) -> bool {
    path.starts_with("__")
}

fn first_session_path(node: &SessionNode) -> Option<String> {
    if node.kind != SessionNodeKind::Group && node.session_id.is_some() {
        return Some(node.path.display().to_string());
    }

    for child in &node.children {
        if let Some(path) = first_session_path(child) {
            return Some(path);
        }
    }

    None
}

/// [s56-merge-key] The stored-rows input of the sidebar merge key, defined
/// here ONCE so the shell's key fallback and the per-instance fingerprints
/// can never drift apart. A cached fingerprint is only sound while it equals
/// the slice-hash the fallback computes. The field order is the shell key's
/// historical order — keep the two in lockstep by construction, not by luck.
pub fn write_stored_rows_merge_hash(
    hasher: &mut std::collections::hash_map::DefaultHasher,
    rows: &[BrowserRow],
) {
    for row in rows {
        match row.kind {
            BrowserRowKind::Group => 1_u8,
            BrowserRowKind::Separator => 2_u8,
            BrowserRowKind::Session => 3_u8,
            BrowserRowKind::Document => 4_u8,
        }
        .hash(hasher);
        row.full_path.hash(hasher);
        row.label.hash(hasher);
        row.detail_label.hash(hasher);
        row.document_kind.hash(hasher);
        row.group_kind.hash(hasher);
        row.session_title.hash(hasher);
        row.depth.hash(hasher);
        row.host_label.hash(hasher);
        row.descendant_sessions.hash(hasher);
        row.expanded.hash(hasher);
        row.session_id.hash(hasher);
        row.session_cwd.hash(hasher);
        0xfe_u8.hash(hasher);
    }
}

/// [s56-merge-key] The projection-rows input of the sidebar merge key — the
/// same one-definition law as [`write_stored_rows_merge_hash`].
pub fn write_projection_rows_merge_hash(
    hasher: &mut std::collections::hash_map::DefaultHasher,
    rows: &[BrowserRow],
) {
    for row in rows {
        match row.kind {
            BrowserRowKind::Group => 1_u8,
            BrowserRowKind::Separator => 2_u8,
            BrowserRowKind::Session => 3_u8,
            BrowserRowKind::Document => 4_u8,
        }
        .hash(hasher);
        row.full_path.hash(hasher);
        row.label.hash(hasher);
        row.group_kind.hash(hasher);
        row.session_cwd.hash(hasher);
        0xef_u8.hash(hasher);
    }
}

/// The stored-rows fingerprint over a fresh hasher: the value the merge key's
/// per-input slot carries.
pub fn stored_rows_merge_fingerprint(rows: &[BrowserRow]) -> u64 {
    let mut hasher = std::collections::hash_map::DefaultHasher::new();
    write_stored_rows_merge_hash(&mut hasher, rows);
    hasher.finish()
}

/// The projection-rows fingerprint over a fresh hasher: the value the merge
/// key's per-input slot carries.
pub fn projection_rows_merge_fingerprint(rows: &[BrowserRow]) -> u64 {
    let mut hasher = std::collections::hash_map::DefaultHasher::new();
    write_projection_rows_merge_hash(&mut hasher, rows);
    hasher.finish()
}

fn collect_group_paths(node: &SessionNode, expanded_paths: &mut HashSet<String>) {
    if node.kind == SessionNodeKind::Group {
        expanded_paths.insert(node.path.display().to_string());
    }
    for child in &node.children {
        collect_group_paths(child, expanded_paths);
    }
}

fn flatten_rows(
    node: &SessionNode,
    depth: usize,
    filter: &str,
    expanded_paths: &HashSet<String>,
    short_ids: &HashMap<String, String>,
    rows: &mut Vec<BrowserRow>,
    include_root: bool,
) -> bool {
    let is_leaf = node.kind != SessionNodeKind::Group;
    let full_path = node.path.display().to_string();
    if !matches_filter(node, filter) || (is_leaf && node.session_id.is_none()) {
        return false;
    }

    let descendant_sessions = count_leaf_sessions(node);
    if depth > 0
        && !is_leaf
        && node.group_kind != Some(WorkspaceGroupKind::Separator)
        && descendant_sessions == 0
        && node.title.is_none()
        && !has_workspace_visible_descendant(node)
    {
        return false;
    }
    let expanded = is_leaf || !filter.is_empty() || expanded_paths.contains(&full_path);

    if include_root {
        // Per [[spec-cwd-tree-agent-cli-unified]]: agent-CLI session leaves
        // carry their `SessionKind` and optional `detail` through to the
        // `BrowserRow`. When `node.detail` is `None`, fall back to the
        // default `short_id · cwd` form computed by `detail_label_for_row`.
        let detail_label = node
            .detail
            .clone()
            .unwrap_or_else(|| detail_label_for_row(node, &full_path, is_leaf));
        rows.push(BrowserRow {
            kind: if is_leaf {
                match node.kind {
                    SessionNodeKind::CodexSession => BrowserRowKind::Session,
                    SessionNodeKind::Document => BrowserRowKind::Document,
                    SessionNodeKind::Group => BrowserRowKind::Group,
                }
            } else if node.group_kind == Some(WorkspaceGroupKind::Separator) {
                BrowserRowKind::Separator
            } else {
                BrowserRowKind::Group
            },
            label: format_row_label(node, short_ids, &full_path, is_leaf),
            detail_label,
            session_title: if is_leaf { node.title.clone() } else { None },
            document_kind: node.document_kind,
            group_kind: node.group_kind,
            full_path: full_path.clone(),
            depth,
            host_label: host_label_for_row(node, depth),
            descendant_sessions,
            expanded,
            session_id: node.session_id.clone(),
            session_cwd: node.cwd.clone(),
            session_kind: node.session_kind,
        });
    }

    if !is_leaf && expanded {
        for child in &node.children {
            flatten_rows(
                child,
                depth + 1,
                filter,
                expanded_paths,
                short_ids,
                rows,
                true,
            );
        }
    }

    true
}

fn has_workspace_visible_descendant(node: &SessionNode) -> bool {
    node.group_kind.is_some()
        || node.document_kind.is_some()
        || node.title.is_some()
        || node.children.iter().any(has_workspace_visible_descendant)
}

fn format_row_label(
    node: &SessionNode,
    short_ids: &HashMap<String, String>,
    full_path: &str,
    is_session: bool,
) -> String {
    if is_session {
        match node.kind {
            SessionNodeKind::Document => node.title.clone().unwrap_or_else(|| node.name.clone()),
            SessionNodeKind::CodexSession => node.title.clone().unwrap_or_else(|| {
                short_ids
                    .get(full_path)
                    .cloned()
                    .or_else(|| {
                        node.session_id
                            .as_deref()
                            .map(|id| session_id_suffix(id, 7))
                    })
                    .unwrap_or_else(|| node.name.clone())
            }),
            SessionNodeKind::Group => node.title.clone().unwrap_or_else(|| node.name.clone()),
        }
    } else {
        node.title.clone().unwrap_or_else(|| node.name.clone())
    }
}

fn detail_label_for_row(node: &SessionNode, full_path: &str, is_session: bool) -> String {
    if is_session {
        if node.kind == SessionNodeKind::Document {
            return String::new();
        }
        let path_label = node
            .cwd
            .as_deref()
            .map(browser_display_path)
            .unwrap_or_else(|| browser_display_path(full_path));
        if node.title.is_some() {
            let short_id = node
                .session_id
                .as_deref()
                .map(|id| session_id_suffix(id, 7))
                .unwrap_or_default();
            if short_id.is_empty() {
                path_label
            } else {
                format!("{short_id} · {path_label}")
            }
        } else {
            path_label
        }
    } else {
        if full_path.starts_with("live::") {
            "remote runtime".to_string()
        } else {
            String::new()
        }
    }
}

fn matches_filter(node: &SessionNode, filter: &str) -> bool {
    if filter.is_empty() {
        return true;
    }

    let name = node.name.to_ascii_lowercase();
    let path = node.path.display().to_string().to_ascii_lowercase();
    if name.contains(filter) || path.contains(filter) {
        return true;
    }

    node.children
        .iter()
        .any(|child| matches_filter(child, filter))
}

fn count_leaf_sessions(node: &SessionNode) -> usize {
    if node.children.is_empty() {
        return usize::from(node.session_id.is_some());
    }

    node.children.iter().map(count_leaf_sessions).sum()
}

fn host_label_for_row(node: &SessionNode, depth: usize) -> String {
    if depth == 0 || depth == 1 {
        return String::new();
    }
    if node.path.display().to_string().starts_with("live::") {
        return "live".to_string();
    }
    String::new()
}

fn browser_display_path(path: &str) -> String {
    let normalized = if path == "/" {
        String::from("/")
    } else if path.starts_with('/') {
        format!("/{}", path.trim_start_matches('/'))
    } else {
        path.to_string()
    };

    if normalized == "/" {
        return normalized;
    }

    if let Some(home) = home_dir() {
        let home = home.to_string_lossy().to_string();
        if normalized == home {
            return String::from("~");
        }
        let with_slash = format!("{home}/");
        if let Some(rest) = normalized.strip_prefix(&with_slash) {
            return format!("~/{rest}");
        }
    }

    let path = Path::new(&normalized);
    let mut parts = path
        .components()
        .map(|component| component.as_os_str().to_string_lossy().to_string())
        .collect::<Vec<_>>();
    if parts.len() > 4 {
        let tail = parts.split_off(parts.len() - 4);
        return format!("…/{}", tail.join("/"));
    }

    normalized
}

fn unique_session_short_ids(root: &SessionNode) -> HashMap<String, String> {
    let mut sessions = Vec::<(String, String)>::new();
    collect_session_ids(root, &mut sessions);

    unique_session_short_ids_for_pairs(&sessions)
}

/// Resolve the shortest visible per-session identifier that is unique within the
/// current session set.
///
/// The UI starts from the compact trailing hash users already recognize, but it
/// must widen until unique. If two sessions still collide all the way through
/// the shared tail, this falls back to the full session id rather than letting
/// two visible rows share the same short hash.
///
/// Keep this rule portable: `codex-session-tui` and any future browser/tree UI
/// should use the same widening behavior so placeholder hash titles never
/// collide in one visible list.
pub fn unique_session_short_ids_for_pairs(
    sessions: &[(String, String)],
) -> HashMap<String, String> {
    let mut out = HashMap::new();
    if sessions.is_empty() {
        return out;
    }

    let min_widths = sessions
        .iter()
        .map(|(_, session_id)| 7usize.min(session_id.chars().count()).max(1))
        .collect::<Vec<_>>();
    let max_id_len = sessions
        .iter()
        .map(|(_, session_id)| session_id.chars().count())
        .max()
        .unwrap_or(0);
    let mut unresolved = (0..sessions.len()).collect::<Vec<_>>();

    for width in 1..=max_id_len {
        let mut counts = HashMap::<String, usize>::new();
        for &ix in &unresolved {
            if width < min_widths[ix] {
                continue;
            }
            let suffix = session_id_suffix(&sessions[ix].1, width);
            *counts.entry(suffix).or_insert(0) += 1;
        }

        let mut next_unresolved = Vec::with_capacity(unresolved.len());
        for ix in unresolved {
            if width < min_widths[ix] {
                next_unresolved.push(ix);
                continue;
            }
            let suffix = session_id_suffix(&sessions[ix].1, width);
            if counts.get(&suffix).copied().unwrap_or_default() == 1
                || width >= sessions[ix].1.chars().count()
            {
                out.insert(sessions[ix].0.clone(), suffix);
            } else {
                next_unresolved.push(ix);
            }
        }
        unresolved = next_unresolved;
        if unresolved.is_empty() {
            break;
        }
    }

    for ix in unresolved {
        out.insert(sessions[ix].0.clone(), sessions[ix].1.clone());
    }

    out
}

fn collect_session_ids(node: &SessionNode, out: &mut Vec<(String, String)>) {
    if node.children.is_empty() {
        if let Some(session_id) = node.session_id.as_ref() {
            out.push((node.path.display().to_string(), session_id.clone()));
        }
        return;
    }

    for child in &node.children {
        collect_session_ids(child, out);
    }
}

fn session_id_suffix(id: &str, width: usize) -> String {
    let chars = id.chars().collect::<Vec<_>>();
    let start = chars.len().saturating_sub(width);
    chars[start..].iter().collect::<String>()
}

#[cfg(test)]
mod tests {
    use super::{
        BrowserRowKind, SessionBrowserState, selected_path_should_expand_ancestors,
        unique_session_short_ids_for_pairs,
    };
    use crate::{SessionKind, SessionNode, SessionNodeKind, WorkspaceGroupKind};
    use std::path::PathBuf;

    // The store-keyed twin of phase 0's scheme locks: this predicate must
    // answer for every registered CLI store or record why it doesn't, and a
    // hole that stops reproducing fails until its table row is deleted.
    #[test]
    fn selected_path_expansion_covers_every_agent_cli_store_or_records_the_hole() {
        crate::agent_cli::assert_store_predicate_coverage(
            "selected_path_should_expand_ancestors",
            |path| !selected_path_should_expand_ancestors(path),
        );
    }

    // The shipped behavior the lock above is calibrated against — kept explicit
    // so it is legible without running the generic lock.
    //
    // ⚖ CHANGED 2026-08-08, and the change is the point: a CC transcript used
    // to expand its ancestors while a codex one did not, which was the single
    // row in `KNOWN_STORE_PREDICATE_HOLES`. A CLI's store is not a place in the
    // user's tree for ANY CLI, so selecting a transcript must not walk the
    // sidebar into `~/.claude/projects` any more than into `~/.codex/sessions`.
    // The predicate now reads the registry, so the six CLIs added the same day
    // are covered by construction and the hole table is empty.
    #[test]
    fn no_agent_cli_transcript_expands_its_store_as_if_it_were_a_folder() {
        assert!(!selected_path_should_expand_ancestors(
            "/home/user/.codex/sessions/2026/07/25/rollout-abc.jsonl"
        ));
        assert!(!selected_path_should_expand_ancestors(
            "/home/user/.codex-litellm/sessions/2026/07/25/rollout-abc.jsonl"
        ));
        assert!(!selected_path_should_expand_ancestors(
            "/home/user/.claude/projects/-home-user-gh-yggterm/abc.jsonl"
        ));
        assert!(!selected_path_should_expand_ancestors(
            "/home/user/.pi/agent/sessions/--home-user-gh-yggterm--/2026_abc.jsonl"
        ));
        assert!(!selected_path_should_expand_ancestors(
            "/home/user/.qwen/projects/-home-user-gh-yggterm/chats/abc.jsonl"
        ));
        assert!(!selected_path_should_expand_ancestors(
            "/home/user/.gemini/antigravity-cli/conversations/abc.db"
        ));
        // A real directory still expands — the exclusion is stores, not
        // dotfiles.
        assert!(selected_path_should_expand_ancestors("/home/user/gh/yggterm"));
    }

    /// The start page's RECENT WORK universe is durable agent sessions — the
    /// same universe `server startpage ls` reports as `durable_count`. A
    /// workspace document (terminal recipe included) rendering and counting on
    /// that list put the page header one ahead of the verb per recipe, which
    /// is a permanent, unexplainable disagreement between two surfaces that
    /// claim one source of truth. Recipes remain reachable in the sidebar tree.
    #[test]
    fn a_workspace_document_is_not_a_start_page_candidate() {
        let recipe = super::BrowserRow {
            kind: BrowserRowKind::Document,
            full_path: "/home/user/recipes/build-shell".to_string(),
            label: "build shell recipe".to_string(),
            detail_label: String::new(),
            document_kind: Some(crate::WorkspaceDocumentKind::TerminalRecipe),
            group_kind: None,
            session_title: None,
            depth: 3,
            host_label: String::new(),
            descendant_sessions: 0,
            expanded: false,
            session_id: None,
            session_cwd: Some("/home/user".to_string()),
            session_kind: None,
        };
        assert!(!recipe.is_start_page_candidate());
        let agent = super::BrowserRow {
            kind: BrowserRowKind::Session,
            full_path: "remote-cc://buildbox/cafef00d-beef-4ace-8bad-c0ffeecafe01".to_string(),
            label: "fix login race".to_string(),
            detail_label: String::new(),
            document_kind: None,
            group_kind: None,
            session_title: None,
            depth: 2,
            host_label: "buildbox".to_string(),
            descendant_sessions: 0,
            expanded: false,
            session_id: Some("cafef00d-beef-4ace-8bad-c0ffeecafe01".to_string()),
            session_cwd: Some("/home/user/proj".to_string()),
            session_kind: Some(SessionKind::ClaudeCode),
        };
        assert!(agent.is_start_page_candidate());
    }

    #[test]
    fn unique_session_short_ids_widen_only_colliding_suffixes() {
        let sessions = vec![
            ("a".to_string(), "alpha-01234567".to_string()),
            ("b".to_string(), "beta-11234567".to_string()),
            ("c".to_string(), "xyz99999999999".to_string()),
        ];
        let ids = unique_session_short_ids_for_pairs(&sessions);
        assert_eq!(ids.get("c").map(String::as_str), Some("9999999"));
        assert_eq!(ids.get("a").map(String::as_str), Some("01234567"));
        assert_eq!(ids.get("b").map(String::as_str), Some("11234567"));
    }

    #[test]
    fn unique_session_short_ids_fall_back_to_full_id_for_exact_duplicates() {
        let sessions = vec![
            ("a".to_string(), "duplicate-id".to_string()),
            ("b".to_string(), "duplicate-id".to_string()),
        ];
        let ids = unique_session_short_ids_for_pairs(&sessions);
        assert_eq!(ids.get("a").map(String::as_str), Some("duplicate-id"));
        assert_eq!(ids.get("b").map(String::as_str), Some("duplicate-id"));
    }

    /// Regression: per [[spec-cwd-tree-agent-cli-unified]] every agent-CLI
    /// session leaf must carry its `SessionKind` through to `BrowserRow.session_kind`.
    /// Caught the case where the prior `inject_file_backed_cc_session_rows`
    /// path set `session_kind: None`, forcing display dispatch to fall back
    /// to path-prefix heuristics — a Spec 2 violation.
    #[test]
    fn flatten_rows_carries_session_kind_through_to_browser_row() {
        let cc_leaf = SessionNode {
            kind: SessionNodeKind::CodexSession,
            name: "cc-leaf".to_string(),
            path: PathBuf::from("/home/user/.claude/projects/-home-user/abc.jsonl"),
            session_id: Some("cc-id".to_string()),
            cwd: Some("/home/user".to_string()),
            session_kind: Some(SessionKind::ClaudeCode),
            detail: Some("first user message".to_string()),
            ..Default::default()
        };
        let codex_leaf = SessionNode {
            kind: SessionNodeKind::CodexSession,
            name: "codex-leaf".to_string(),
            path: PathBuf::from("/home/user/.codex/sessions/2026/05/26/x.jsonl"),
            session_id: Some("codex-id".to_string()),
            cwd: Some("/home/user".to_string()),
            session_kind: Some(SessionKind::Codex),
            ..Default::default()
        };
        let home_pi = SessionNode {
            kind: SessionNodeKind::Group,
            name: "/home/user".to_string(),
            title: Some("/home/user".to_string()),
            group_kind: Some(WorkspaceGroupKind::Folder),
            path: PathBuf::from("/home/user"),
            children: vec![codex_leaf, cc_leaf],
            ..Default::default()
        };
        let root = SessionNode {
            kind: SessionNodeKind::Group,
            name: "local".to_string(),
            title: Some("local".to_string()),
            group_kind: Some(WorkspaceGroupKind::Folder),
            path: PathBuf::from("local"),
            children: vec![home_pi],
            ..Default::default()
        };
        let browser = SessionBrowserState::new(root);
        let rows = browser.all_rows();
        let cc_row = rows
            .iter()
            .find(|r| r.session_id.as_deref() == Some("cc-id"))
            .expect("cc-id row must be present");
        let codex_row = rows
            .iter()
            .find(|r| r.session_id.as_deref() == Some("codex-id"))
            .expect("codex-id row must be present");
        assert_eq!(
            cc_row.session_kind,
            Some(SessionKind::ClaudeCode),
            "CC leaf must carry its SessionKind into BrowserRow"
        );
        assert_eq!(
            codex_row.session_kind,
            Some(SessionKind::Codex),
            "Codex leaf must carry its SessionKind into BrowserRow"
        );
        assert_eq!(
            cc_row.detail_label, "first user message",
            "CC leaf's `detail` must propagate into BrowserRow.detail_label"
        );
    }

    /// Regression: per [[spec-cwd-tree-agent-cli-unified]] CC and Codex
    /// sessions must respect expand/collapse uniformly. Caught the case
    /// where post-hoc CC injection bypassed expand state and rendered CC
    /// rows at child depth while their parent group was collapsed
    /// (visually orphaned bug reported 2026-05-26). The real tree shape is
    /// `local -> / -> /home/user -> sessions`, so the test mirrors that;
    /// only `local` and `/` are auto-expanded at level 1, leaving
    /// `/home/user` collapsed by default.
    #[test]
    fn collapsed_parent_hides_agent_sessions_uniformly() {
        let cc_leaf = SessionNode {
            kind: SessionNodeKind::CodexSession,
            name: "cc".to_string(),
            path: PathBuf::from("/home/user/.claude/projects/-home-user/x.jsonl"),
            session_id: Some("cc-id".to_string()),
            cwd: Some("/home/user".to_string()),
            session_kind: Some(SessionKind::ClaudeCode),
            ..Default::default()
        };
        let codex_leaf = SessionNode {
            kind: SessionNodeKind::CodexSession,
            name: "codex".to_string(),
            path: PathBuf::from("/home/user/.codex/sessions/x.jsonl"),
            session_id: Some("codex-id".to_string()),
            cwd: Some("/home/user".to_string()),
            session_kind: Some(SessionKind::Codex),
            ..Default::default()
        };
        let home_pi = SessionNode {
            kind: SessionNodeKind::Group,
            name: "/home/user".to_string(),
            title: Some("/home/user".to_string()),
            group_kind: Some(WorkspaceGroupKind::Folder),
            path: PathBuf::from("/home/user"),
            children: vec![codex_leaf, cc_leaf],
            ..Default::default()
        };
        let slash = SessionNode {
            kind: SessionNodeKind::Group,
            name: "/".to_string(),
            title: Some("/".to_string()),
            group_kind: Some(WorkspaceGroupKind::Folder),
            path: PathBuf::from("/"),
            children: vec![home_pi],
            ..Default::default()
        };
        let root = SessionNode {
            kind: SessionNodeKind::Group,
            name: "local".to_string(),
            title: Some("local".to_string()),
            group_kind: Some(WorkspaceGroupKind::Folder),
            path: PathBuf::from("local"),
            children: vec![slash],
            ..Default::default()
        };
        let mut browser = SessionBrowserState::new(root);
        // Default expansion is level-1 only (local + /). /home/user is level-2
        // so it stays collapsed. Both agent-CLI children MUST be hidden.
        let rows = browser.rows();
        assert!(
            !rows
                .iter()
                .any(|r| r.session_id.as_deref() == Some("cc-id")),
            "CC session must be hidden when its parent group is collapsed"
        );
        assert!(
            !rows
                .iter()
                .any(|r| r.session_id.as_deref() == Some("codex-id")),
            "Codex session must be hidden when its parent group is collapsed"
        );

        // Now expand /home/user explicitly. Both kinds must appear together.
        browser.ensure_expanded_paths(["/home/user".to_string()]);
        let rows = browser.rows();
        assert!(
            rows.iter()
                .any(|r| r.session_id.as_deref() == Some("cc-id")),
            "CC session must appear when its parent group is expanded"
        );
        assert!(
            rows.iter()
                .any(|r| r.session_id.as_deref() == Some("codex-id")),
            "Codex session must appear when its parent group is expanded"
        );
    }

    #[test]
    fn root_group_stays_visible_when_sidebar_is_otherwise_empty() {
        let root = SessionNode {
            kind: SessionNodeKind::Group,
            name: "local [ok]".to_string(),
            title: Some("local".to_string()),
            document_kind: None,
            group_kind: Some(WorkspaceGroupKind::Folder),
            path: PathBuf::from("local"),
            children: Vec::new(),
            session_id: None,
            cwd: None,
            ..Default::default()
        };
        let browser = SessionBrowserState::new(root);
        let rows = browser.rows();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].kind, BrowserRowKind::Group);
        assert_eq!(rows[0].label, "local");
        assert_eq!(rows[0].full_path, "local");
    }

    #[test]
    fn restore_ui_state_preserves_virtual_group_expansions() {
        let root = SessionNode {
            kind: SessionNodeKind::Group,
            name: "root".to_string(),
            title: None,
            document_kind: None,
            group_kind: None,
            path: PathBuf::from("/"),
            children: vec![SessionNode {
                kind: SessionNodeKind::Group,
                name: "local".to_string(),
                title: Some("local".to_string()),
                document_kind: None,
                group_kind: Some(WorkspaceGroupKind::Folder),
                path: PathBuf::from("local"),
                children: Vec::new(),
                session_id: None,
                cwd: None,
                ..Default::default()
            }],
            session_id: None,
            cwd: None,
            ..Default::default()
        };
        let mut browser = SessionBrowserState::new(root);
        browser.restore_ui_state(
            &[
                "__live_sessions__".to_string(),
                "__remote_machine__/example-host".to_string(),
            ],
            None,
        );
        let expanded = browser.expanded_paths();
        assert!(expanded.iter().any(|path| path == "__live_sessions__"));
        assert!(
            expanded
                .iter()
                .any(|path| path == "__remote_machine__/example-host")
        );
    }

    #[test]
    fn restore_ui_state_honors_collapsed_level_one_local_group() {
        // finding-sidebar-collapse-not-persisted: the "local" machine row is the
        // tree ROOT itself (root.path == "local") on a local-only tree, which the
        // default seeding force-opens on every restore — so a user collapse never
        // stuck (it re-expanded on restart). The live verification on redacted host proved a
        // child-only "level-one" check missed the root; is_default_open_group must
        // match the root too. An explicit collapse must outrank the default-open.
        let make_root = || SessionNode {
            kind: SessionNodeKind::Group,
            name: "local".to_string(),
            title: Some("local".to_string()),
            document_kind: None,
            group_kind: Some(WorkspaceGroupKind::Folder),
            path: PathBuf::from("local"),
            children: vec![SessionNode {
                kind: SessionNodeKind::Group,
                name: "/".to_string(),
                title: Some("/".to_string()),
                document_kind: None,
                group_kind: Some(WorkspaceGroupKind::Folder),
                path: PathBuf::from("/"),
                children: Vec::new(),
                session_id: None,
                cwd: None,
                ..Default::default()
            }],
            session_id: None,
            cwd: None,
            ..Default::default()
        };
        // The root "local" and its level-one child "/" are both force-open groups.
        let probe = SessionBrowserState::new(make_root());
        assert!(probe.is_default_open_group("local"), "the tree root must count as a default-open group");
        assert!(probe.is_default_open_group("/"), "a level-one child group must count too");
        // Baseline: with no collapse, the default seeding expands the local root.
        let mut browser = SessionBrowserState::new(make_root());
        browser.restore_ui_state(&[], None);
        assert!(browser.expanded_path_set().contains("local"));
        // With the local root in the collapse override, restore keeps it collapsed
        // — even though the default seeding would otherwise force it open.
        let mut browser = SessionBrowserState::new(make_root());
        browser.set_collapsed_paths(std::collections::HashSet::from(["local".to_string()]));
        browser.restore_ui_state(&[], None);
        assert!(!browser.expanded_path_set().contains("local"),
            "an explicit collapse of the local root must survive restore (was the restart bug)");
        // Expanding again (cleared from the override) restores the default-open.
        browser.set_collapsed_paths(std::collections::HashSet::new());
        browser.restore_ui_state(&[], None);
        assert!(browser.expanded_path_set().contains("local"));
    }

    #[test]
    fn restore_ui_state_expands_ancestors_for_selected_deep_path() {
        let selected = "/home/user/folder-rename-target";
        let root = SessionNode {
            kind: SessionNodeKind::Group,
            name: "root".to_string(),
            title: None,
            document_kind: None,
            group_kind: None,
            path: PathBuf::from("local"),
            children: vec![SessionNode {
                kind: SessionNodeKind::Group,
                name: "/".to_string(),
                title: Some("/".to_string()),
                document_kind: None,
                group_kind: Some(WorkspaceGroupKind::Folder),
                path: PathBuf::from("/"),
                session_id: None,
                cwd: None,
                children: vec![SessionNode {
                    kind: SessionNodeKind::Group,
                    name: "home".to_string(),
                    title: Some("home".to_string()),
                    document_kind: None,
                    group_kind: Some(WorkspaceGroupKind::Folder),
                    path: PathBuf::from("/home"),
                    session_id: None,
                    cwd: None,
                    children: vec![SessionNode {
                        kind: SessionNodeKind::Group,
                        name: "pi".to_string(),
                        title: Some("pi".to_string()),
                        document_kind: None,
                        group_kind: Some(WorkspaceGroupKind::Folder),
                        path: PathBuf::from("/home/user"),
                        session_id: None,
                        cwd: None,
                        children: vec![SessionNode {
                            kind: SessionNodeKind::Group,
                            name: "New Folder".to_string(),
                            title: Some("New Folder".to_string()),
                            document_kind: None,
                            group_kind: Some(WorkspaceGroupKind::Folder),
                            path: PathBuf::from(selected),
                            children: Vec::new(),
                            session_id: None,
                            cwd: None,
                            ..Default::default()
                        }],
                        ..Default::default()
                    }],
                    ..Default::default()
                }],
                ..Default::default()
            }],
            session_id: None,
            cwd: None,
            ..Default::default()
        };
        let mut browser = SessionBrowserState::new(root);
        browser.restore_ui_state(&[], Some(selected));
        let expanded = browser.expanded_paths();
        assert!(expanded.iter().any(|path| path == "/"));
        assert!(expanded.iter().any(|path| path == "/home"));
        assert!(expanded.iter().any(|path| path == "/home/user"));
        assert!(browser.rows().iter().any(|row| row.full_path == selected));
    }

    #[test]
    fn all_rows_keeps_empty_workspace_folder_parent_chain() {
        let selected = "/__remote_folder__/practice/home/user/folder-abc";
        let root = SessionNode {
            kind: SessionNodeKind::Group,
            name: "root".to_string(),
            title: None,
            document_kind: None,
            group_kind: None,
            path: PathBuf::from("local"),
            children: vec![SessionNode {
                kind: SessionNodeKind::Group,
                name: "/".to_string(),
                title: Some("/".to_string()),
                document_kind: None,
                group_kind: Some(WorkspaceGroupKind::Folder),
                path: PathBuf::from("/"),
                session_id: None,
                cwd: None,
                children: vec![SessionNode {
                    kind: SessionNodeKind::Group,
                    name: "__remote_folder__".to_string(),
                    title: None,
                    document_kind: None,
                    group_kind: None,
                    path: PathBuf::from("/__remote_folder__"),
                    session_id: None,
                    cwd: None,
                    children: vec![SessionNode {
                        kind: SessionNodeKind::Group,
                        name: "practice/home/user".to_string(),
                        title: None,
                        document_kind: None,
                        group_kind: None,
                        path: PathBuf::from("/__remote_folder__/practice/home/user"),
                        session_id: None,
                        cwd: None,
                        children: vec![SessionNode {
                            kind: SessionNodeKind::Group,
                            name: "New Folder".to_string(),
                            title: Some("New Folder".to_string()),
                            document_kind: None,
                            group_kind: Some(WorkspaceGroupKind::Folder),
                            path: PathBuf::from(selected),
                            children: Vec::new(),
                            session_id: None,
                            cwd: None,
                            ..Default::default()
                        }],
                        ..Default::default()
                    }],
                    ..Default::default()
                }],
                ..Default::default()
            }],
            session_id: None,
            cwd: None,
            ..Default::default()
        };
        let browser = SessionBrowserState::new(root);
        let all_rows = browser.all_rows();
        assert!(
            all_rows
                .iter()
                .any(|row| row.full_path == "/__remote_folder__/practice/home/user")
        );
        assert!(all_rows.iter().any(|row| row.full_path == selected));
    }

    #[test]
    fn restore_ui_state_preserving_expanded_paths_does_not_open_selected_ancestors() {
        let selected = "/home/user/.codex/sessions/2026/04/26/rollout.jsonl";
        let root = SessionNode {
            kind: SessionNodeKind::Group,
            name: "root".to_string(),
            title: None,
            document_kind: None,
            group_kind: None,
            path: PathBuf::from("local"),
            children: vec![SessionNode {
                kind: SessionNodeKind::Group,
                name: "/".to_string(),
                title: Some("/".to_string()),
                document_kind: None,
                group_kind: Some(WorkspaceGroupKind::Folder),
                path: PathBuf::from("/"),
                session_id: None,
                cwd: None,
                children: vec![SessionNode {
                    kind: SessionNodeKind::Group,
                    name: "home".to_string(),
                    title: Some("home".to_string()),
                    document_kind: None,
                    group_kind: Some(WorkspaceGroupKind::Folder),
                    path: PathBuf::from("/home"),
                    session_id: None,
                    cwd: None,
                    children: vec![SessionNode {
                        kind: SessionNodeKind::Group,
                        name: "pi".to_string(),
                        title: Some("pi".to_string()),
                        document_kind: None,
                        group_kind: Some(WorkspaceGroupKind::Folder),
                        path: PathBuf::from("/home/user"),
                        session_id: None,
                        cwd: None,
                        children: vec![SessionNode {
                            kind: SessionNodeKind::Group,
                            name: ".codex".to_string(),
                            title: Some(".codex".to_string()),
                            document_kind: None,
                            group_kind: Some(WorkspaceGroupKind::Folder),
                            path: PathBuf::from("/home/user/.codex"),
                            session_id: None,
                            cwd: None,
                            children: vec![SessionNode {
                                kind: SessionNodeKind::CodexSession,
                                name: "rollout.jsonl".to_string(),
                                title: Some("Renamed Session".to_string()),
                                document_kind: None,
                                group_kind: None,
                                path: PathBuf::from(selected),
                                children: Vec::new(),
                                session_id: Some("session-1".to_string()),
                                cwd: Some("/home/user".to_string()),
                                ..Default::default()
                            }],
                            ..Default::default()
                        }],
                        ..Default::default()
                    }],
                    ..Default::default()
                }],
                ..Default::default()
            }],
            session_id: None,
            cwd: None,
            ..Default::default()
        };
        let mut browser = SessionBrowserState::new(root);
        browser.restore_ui_state_preserving_expanded_paths(
            &["/".to_string(), "/home".to_string(), "/home/user".to_string()],
            Some(selected),
        );
        let expanded = browser.expanded_paths();
        assert!(expanded.iter().any(|path| path == "/"));
        assert!(expanded.iter().any(|path| path == "/home"));
        assert!(expanded.iter().any(|path| path == "/home/user"));
        assert!(!expanded.iter().any(|path| path == "/home/user/.codex"));
        assert!(!browser.rows().iter().any(|row| row.full_path == selected));
    }

    #[test]
    fn restore_ui_state_does_not_auto_expand_selected_codex_storage_path() {
        let selected = "/home/user/.codex/sessions/2026/04/26/rollout.jsonl";
        let root = SessionNode {
            kind: SessionNodeKind::Group,
            name: "root".to_string(),
            title: None,
            document_kind: None,
            group_kind: None,
            path: PathBuf::from("local"),
            children: vec![SessionNode {
                kind: SessionNodeKind::Group,
                name: "/".to_string(),
                title: Some("/".to_string()),
                document_kind: None,
                group_kind: Some(WorkspaceGroupKind::Folder),
                path: PathBuf::from("/"),
                session_id: None,
                cwd: None,
                children: vec![SessionNode {
                    kind: SessionNodeKind::Group,
                    name: "home".to_string(),
                    title: Some("home".to_string()),
                    document_kind: None,
                    group_kind: Some(WorkspaceGroupKind::Folder),
                    path: PathBuf::from("/home"),
                    session_id: None,
                    cwd: None,
                    children: vec![SessionNode {
                        kind: SessionNodeKind::Group,
                        name: "pi".to_string(),
                        title: Some("pi".to_string()),
                        document_kind: None,
                        group_kind: Some(WorkspaceGroupKind::Folder),
                        path: PathBuf::from("/home/user"),
                        session_id: None,
                        cwd: None,
                        children: vec![SessionNode {
                            kind: SessionNodeKind::Group,
                            name: ".codex".to_string(),
                            title: Some(".codex".to_string()),
                            document_kind: None,
                            group_kind: Some(WorkspaceGroupKind::Folder),
                            path: PathBuf::from("/home/user/.codex"),
                            session_id: None,
                            cwd: None,
                            children: vec![SessionNode {
                                kind: SessionNodeKind::CodexSession,
                                name: "rollout.jsonl".to_string(),
                                title: Some("Renamed Session".to_string()),
                                document_kind: None,
                                group_kind: None,
                                path: PathBuf::from(selected),
                                children: Vec::new(),
                                session_id: Some("session-1".to_string()),
                                cwd: Some("/home/user".to_string()),
                                ..Default::default()
                            }],
                            ..Default::default()
                        }],
                        ..Default::default()
                    }],
                    ..Default::default()
                }],
                ..Default::default()
            }],
            session_id: None,
            cwd: None,
            ..Default::default()
        };
        let mut browser = SessionBrowserState::new(root);
        browser.restore_ui_state(&[], Some(selected));
        let expanded = browser.expanded_paths();
        assert!(!expanded.iter().any(|path| path == "/home/user/.codex"));
        assert!(!browser.rows().iter().any(|row| row.full_path == selected));
    }
}
