use std::{
    collections::BTreeSet,
    path::{Path, PathBuf},
};

use anyhow::{ensure, Context, Result};
use clap::Args;
use ctx_history_archive::{BatchRestoreReceipt, ImportBinding, RestoreOptions};
use serde_json::{json, Value};

#[derive(Debug, Args)]
pub struct RestoreArgs {
    #[arg(required = true)]
    pub archives: Vec<PathBuf>,
    /// Retain provider and session links for each independently authenticated origin.
    #[arg(long = "trusted-origin")]
    trusted_origins: Vec<String>,
    /// JSON object mapping member paths to exact old digests for one archive.
    #[arg(long)]
    expected_predecessors: Option<PathBuf>,
}

impl RestoreArgs {
    pub fn options(&self) -> Result<Vec<RestoreOptions>> {
        ensure!(
            self.archives.len() == 1 || self.expected_predecessors.is_none(),
            "--expected-predecessors requires exactly one archive"
        );
        let trusted: BTreeSet<_> = self.trusted_origins.iter().map(String::as_str).collect();
        let mut unmatched = trusted.clone();
        let options = self
            .archives
            .iter()
            .map(|archive| {
                let manifest = ctx_history_archive::verify(archive)?;
                let mut options = RestoreOptions::new(ImportBinding {
                    namespace: "personal".to_owned(),
                    identity: manifest.identity,
                });
                if !trusted.is_empty() {
                    let origin = options.binding.identity.origin.clone();
                    ensure!(
                        trusted.contains(origin.as_str()),
                        "trusted origin does not match the archive origin"
                    );
                    unmatched.remove(origin.as_str());
                    options = options.with_trusted_origin(origin)?;
                }
                if let Some(path) = &self.expected_predecessors {
                    options.expected_predecessors = serde_json::from_reader(
                        std::fs::File::open(path).context("open expected-predecessor file")?,
                    )
                    .context("read expected-predecessor mapping")?;
                }
                Ok(options)
            })
            .collect::<Result<Vec<_>>>()?;
        ensure!(
            unmatched.is_empty(),
            "trusted origin does not match an archive origin"
        );
        Ok(options)
    }
}

pub fn render_receipt(root: &Path, batch: &BatchRestoreReceipt) -> (Value, String) {
    let value = if let [receipt] = batch.receipts.as_slice() {
        json!({
            "schema_version": 1, "operation": "archive_restore", "receipt": receipt,
            "automatic_indexing": false, "automatic_source_discovery": false,
        })
    } else {
        json!({
            "schema_version": 1, "operation": "archive_restore", "batch_receipt": batch,
            "automatic_indexing": false, "automatic_source_discovery": false,
        })
    };
    let text = format!(
        "Restored retained history into {}\nAutomatic indexing and default provider discovery are off for this archive root.",
        root.display()
    );
    (value, text)
}
