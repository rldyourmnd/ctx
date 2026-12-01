//! Complete event selection and whole-conversation scope on one pinned reader.

pub mod summary;

use crate::{
    checked_add, hex, invalid, ArchiveIdentity, ExportReceipt, Result, Selection, StableEntityId,
    VerifiedIndex,
};
use ctx_history_index::{
    CoreEventRangeDomain, CoreEventRangeFilters, CoreEventRangeSelection,
    DEFAULT_CORE_EVENT_PAGE_BUDGET,
};
use rusqlite::{params, Connection};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::{Path, PathBuf},
};
use summary::{ConversationPreview, ExportPreview, ScopeCounts};

const PAGE_SIZE: usize = 64;
pub const DEFAULT_PREVIEW_CONVERSATIONS: usize = 100;
pub const MAX_PREVIEW_CONVERSATIONS: usize = 1_000;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PreviewOptions {
    pub limit: usize,
    pub after: Option<String>,
}

impl Default for PreviewOptions {
    fn default() -> Self {
        Self {
            limit: DEFAULT_PREVIEW_CONVERSATIONS,
            after: None,
        }
    }
}

impl PreviewOptions {
    pub fn validate(&self) -> Result<()> {
        if !(1..=MAX_PREVIEW_CONVERSATIONS).contains(&self.limit) {
            return Err(invalid(format!(
                "preview limit must be between 1 and {MAX_PREVIEW_CONVERSATIONS}"
            )));
        }
        if let Some(after) = &self.after {
            if !crate::is_digest(after) {
                return Err(invalid(
                    "preview --after requires a full lowercase Core session digest",
                ));
            }
        }
        Ok(())
    }
}

pub struct ExportPlan {
    root: PathBuf,
    index: VerifiedIndex,
    explicit: Selection,
    filtered: bool,
    db: Connection,
    preview: ExportPreview,
}

impl ExportPlan {
    pub fn preview(&self) -> &ExportPreview {
        &self.preview
    }

    /// Publication uses the same immutable generation and exact resolved set.
    pub fn export(&self, destination: &Path) -> Result<ExportReceipt> {
        if self.preview.selected_conversations == 0 {
            return Err(invalid("no matching conversations; no archive created"));
        }
        crate::retained::export_pinned(
            &self.root,
            &self.index,
            destination,
            self.preview.identity.clone(),
            &crate::selection::SessionSelection {
                explicit: &self.explicit,
                resolved: Some(&self.db),
                filtered: self.filtered,
            },
        )
    }
}

pub fn plan_export(
    root: &Path,
    identity: ArchiveIdentity,
    explicit: &Selection,
    query: &CoreEventRangeSelection,
) -> Result<ExportPlan> {
    plan_export_with_options_and_control(
        root,
        identity,
        explicit,
        query,
        &PreviewOptions::default(),
        || Ok(()),
    )
}

pub fn plan_export_with_options(
    root: &Path,
    identity: ArchiveIdentity,
    explicit: &Selection,
    query: &CoreEventRangeSelection,
    options: &PreviewOptions,
) -> Result<ExportPlan> {
    plan_export_with_options_and_control(root, identity, explicit, query, options, || Ok(()))
}

/// Any interrupted traversal fails without returning a partial selection.
pub fn plan_export_with_control(
    root: &Path,
    identity: ArchiveIdentity,
    explicit: &Selection,
    query: &CoreEventRangeSelection,
    control: impl FnMut() -> Result<()>,
) -> Result<ExportPlan> {
    plan_export_with_options_and_control(
        root,
        identity,
        explicit,
        query,
        &PreviewOptions::default(),
        control,
    )
}

/// Any interrupted traversal fails without returning a partial selection.
pub fn plan_export_with_options_and_control(
    root: &Path,
    identity: ArchiveIdentity,
    explicit: &Selection,
    query: &CoreEventRangeSelection,
    options: &PreviewOptions,
    mut control: impl FnMut() -> Result<()>,
) -> Result<ExportPlan> {
    identity.validate()?;
    explicit.validate()?;
    options.validate()?;
    control()?;
    let index = VerifiedIndex::open_pinned(root.join("search/lexical"))?;
    let owned_sources = original_sources(root, &index, &identity, explicit)?;
    let identities: BTreeSet<_> = owned_sources
        .identities
        .values()
        .map(|i| (i.origin.clone(), i.view.clone()))
        .collect();
    if !identities.is_empty()
        && !identities.contains(&(identity.origin.clone(), identity.view.clone()))
    {
        return Err(invalid("--origin and --view must select an original identity retained in this archive-owned root; restored history cannot be relabeled"));
    }
    let excluded_identities = identities
        .into_iter()
        .filter(|(origin, view)| origin != &identity.origin || view != &identity.view)
        .map(|(origin, view)| ArchiveIdentity { origin, view })
        .collect();
    // SQLite's temporary database uses OS delete-on-close semantics, including
    // abrupt process termination. Its bounded cache can still spill to disk.
    let db = Connection::open("")?;
    db.execute_batch("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-2048;
        CREATE TABLE selected_sessions(id TEXT PRIMARY KEY, source TEXT NOT NULL, stable TEXT NOT NULL, matches INTEGER NOT NULL);
        CREATE INDEX selected_sources ON selected_sessions(source); BEGIN;")?;
    let mut cursor = None;
    loop {
        control()?;
        let page = index.core_event_range_page_with_budget(
            query,
            cursor.as_ref(),
            PAGE_SIZE,
            DEFAULT_CORE_EVENT_PAGE_BUDGET,
        )?;
        for event in page.items {
            control()?;
            let record = &event.core_record;
            if !explicit.includes_source(&record.source)
                || !explicit.includes_session(record.session_id)
                || owned_sources
                    .identities
                    .get(&record.source.identity().digest())
                    .is_some_and(|origin| origin != &identity)
            {
                continue;
            }
            db.execute(
                "INSERT INTO selected_sessions VALUES (?1,?2,?3,1)
                ON CONFLICT(id) DO UPDATE SET matches=matches+1",
                params![
                    hex(&record.session_id.digest()),
                    hex(&record.source.identity().digest()),
                    serde_json::to_string(&record.session_id)?
                ],
            )?;
        }
        if page.terminal {
            break;
        }
        cursor = Some(
            page.next_cursor
                .ok_or_else(|| invalid("incomplete event selection: no continuation cursor"))?,
        );
    }
    db.execute_batch("COMMIT")?;
    let mut preview = ExportPreview {
        generation_id: index.generation_id().to_owned(),
        identity,
        excluded_identities,
        workspace: query.filters().workspace.clone(),
        since_unix_ms: query.since_unix_ms(),
        until_unix_ms: query.until_unix_ms(),
        selection_complete: true,
        selected_conversations: 0,
        member_bytes: 0,
        scope: ScopeCounts::default(),
        conversations: Vec::new(),
        conversations_truncated: false,
        next_after: None,
    };
    let mut has_more = false;
    {
        let mut sessions =
            db.prepare("SELECT id,source,stable,matches FROM selected_sessions ORDER BY id")?;
        let mut rows = sessions.query([])?;
        while let Some(row) = rows.next()? {
            control()?;
            let id: String = row.get(0)?;
            let source_digest: String = row.get(1)?;
            let session: StableEntityId = serde_json::from_str(&row.get::<_, String>(2)?)?;
            let mut conversation =
                ConversationPreview::new(session, id.clone(), source_digest, row.get(3)?);
            let mut cursor = None;
            let mut native_member_bytes = 0_u64;
            loop {
                control()?;
                let page = index.core_session_event_page_with_budget(
                    session.as_uuid(),
                    cursor.as_ref(),
                    PAGE_SIZE,
                    DEFAULT_CORE_EVENT_PAGE_BUDGET,
                )?;
                let page_bytes = u64::try_from(page.encoded_core_bytes)
                    .ok()
                    .and_then(|bytes| bytes.checked_add(page.items.len() as u64))
                    .ok_or_else(|| invalid("archive count overflow"))?;
                checked_add(&mut native_member_bytes, page_bytes)?;
                for event in page.items {
                    control()?;
                    conversation.observe(&event, query);
                }
                if page.terminal {
                    break;
                }
                cursor = Some(page.next_cursor.ok_or_else(|| {
                    invalid("incomplete conversation scope: no continuation cursor")
                })?);
            }
            conversation.member_bytes = if owned_sources.owned {
                *owned_sources
                    .member_bytes
                    .get(&session.source_digest())
                    .ok_or_else(|| {
                        invalid("committed original member is missing from its owned inventory")
                    })?
            } else {
                native_member_bytes
            };
            preview.selected_conversations += 1;
            checked_add(&mut preview.member_bytes, conversation.member_bytes)?;
            preview.scope.add(&conversation.scope);
            if options
                .after
                .as_deref()
                .is_none_or(|after| id.as_str() > after)
            {
                if preview.conversations.len() < options.limit {
                    preview.conversations.push(conversation);
                } else {
                    has_more = true;
                }
            }
        }
    }
    if has_more {
        preview.next_after = preview
            .conversations
            .last()
            .map(|conversation| conversation.core_session_digest.clone());
    }
    preview.conversations_truncated =
        (preview.conversations.len() as u64) < preview.selected_conversations;
    control()?;
    Ok(ExportPlan {
        root: root.to_owned(),
        index,
        explicit: explicit.clone(),
        filtered: query.domain() != CoreEventRangeDomain::All
            || query.filters() != &CoreEventRangeFilters::default(),
        db,
        preview,
    })
}

struct OwnedSources {
    owned: bool,
    identities: BTreeMap<[u8; 32], ArchiveIdentity>,
    member_bytes: BTreeMap<[u8; 32], u64>,
}

fn original_sources(
    root: &Path,
    index: &VerifiedIndex,
    requested_identity: &ArchiveIdentity,
    explicit: &Selection,
) -> Result<OwnedSources> {
    let owned = crate::is_archive_root(root)?;
    let mut identities = BTreeMap::new();
    let mut needed_by_snapshot: BTreeMap<String, Vec<([u8; 32], String, String)>> = BTreeMap::new();
    for certificate in &index.try_manifest()?.sources {
        let observation = certificate.observation();
        if !owned {
            if observation.source().source_format() == "ctx_archive_v1" {
                return Err(invalid(
                    "restored history requires its archive-owned root for faithful export",
                ));
            }
            continue;
        }
        if observation.source().source_format() != "ctx_archive_v1"
            || !matches!(
                observation.revision_kind(),
                crate::retained::OBSERVATION_KIND | crate::provenance::OBSERVATION_KIND
            )
        {
            return Err(invalid(
                "archive-owned export requires committed original-member references",
            ));
        }
        let member = crate::retained::OwnedMember::decode(observation)?;
        if !crate::is_digest(&member.snapshot)
            || !member
                .member
                .strip_prefix("members/")
                .and_then(|s| s.strip_suffix(".jsonl"))
                .is_some_and(crate::is_digest)
        {
            return Err(invalid("invalid committed original-member reference"));
        }
        let identity = if let Some(identity) = member.identity {
            identity
        } else {
            let manifest = crate::io::read_manifest(&root.join("archives").join(&member.snapshot))?;
            if manifest.snapshot_id()? != member.snapshot {
                return Err(invalid(
                    "owned archive manifest differs from committed snapshot",
                ));
            }
            manifest.identity
        };
        let source_digest = observation.source().identity().digest();
        if &identity == requested_identity && explicit.includes_source(observation.source()) {
            needed_by_snapshot
                .entry(member.snapshot)
                .or_default()
                .push((
                    source_digest,
                    member.member,
                    hex(certificate.content_digest()),
                ));
        }
        identities.insert(source_digest, identity);
    }
    let mut member_bytes = BTreeMap::new();
    for (snapshot, sources) in needed_by_snapshot {
        let archive = root.join("archives").join(&snapshot);
        let manifest = crate::io::read_manifest(&archive)?;
        if manifest.snapshot_id()? != snapshot || manifest.identity != *requested_identity {
            return Err(invalid(
                "owned archive manifest differs from committed snapshot",
            ));
        }
        let mut entries = BTreeMap::new();
        crate::io::visit_members(&archive, |entry| {
            entries.insert(entry.path, (entry.sha256, entry.bytes));
            Ok(())
        })?;
        for (source_digest, path, expected_sha256) in sources {
            let Some((actual_sha256, bytes)) = entries.get(&path) else {
                return Err(invalid(
                    "committed original member is missing from its owned inventory",
                ));
            };
            if actual_sha256 != &expected_sha256 {
                return Err(invalid("owned member differs from committed revision"));
            }
            member_bytes.insert(source_digest, *bytes);
        }
    }
    Ok(OwnedSources {
        owned,
        identities,
        member_bytes,
    })
}
