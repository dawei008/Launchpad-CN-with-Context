//! The answers a session was given that the engine could not read where a statement reads.
//!
//! A tool's answer is recorded without a field whose value has no Cedar form of its
//! declared type (`values.rs`) — the tool has run, the call is history. A statement that
//! looks back at that field would read "the answer did not say so": after
//! `"classified": "enabled"` the rule that forbids sending what was classified lets the
//! mail out. So the shard remembers, per session, which field of which tool's answer it
//! could not read and when; `Shard::decide` asks `reads.rs` whether a statement of the
//! call it is deciding reads that field that far back, and if one does the decision is
//! the evaluation error of an unfit argument — nobody knows what the statement would have
//! said.
//!
//! The marks are part of the session's history and are as durable: one file beside the
//! temporal store, written before the answer is recorded (a mark with no event refuses
//! too much for a while; an event with no mark would let a call through).

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

use crate::engine::write_atomic;

const FILE: &str = "unread.json";

/// One field of one tool's answers that could not be read.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Mark {
    /// the tool that answered
    pub tool: String,
    /// the field of its `output` (a top-level name); `None`: which fields went is not
    /// known — the answer was shortened to be sent at all
    pub field: Option<String>,
    /// why it has no Cedar form: one of the fixed phrases of `values.rs`, never a value
    pub reason: String,
    /// when the answer was recorded (unix seconds, the shard's clock)
    pub at_s: i64,
}

impl Mark {
    /// `earlier <tool> output.<field>: <why>` — for a decision's `errors`. Names and a
    /// fixed phrase only.
    pub fn message(&self) -> String {
        let shown = |name: &str| name.chars().map(|c| if crate::values::name_char(c) { c } else { '?' }).collect::<String>();
        match &self.field {
            Some(field) => format!("earlier {} output.{}: {}", shown(&self.tool), shown(field), self.reason),
            None => format!("earlier {} output: {}", shown(&self.tool), self.reason),
        }
    }
}

#[derive(Debug, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Stored {
    sessions: BTreeMap<String, Vec<Mark>>,
}

/// The marks of one workspace on one shard.
#[derive(Debug)]
pub struct Unread {
    path: PathBuf,
    stored: Stored,
}

impl Unread {
    /// The marks kept in `dir` (none when nothing was ever kept there). A file that does
    /// not read is an error: history that cannot be trusted is not served.
    pub fn open(dir: &Path) -> Result<Self, String> {
        let path = dir.join(FILE);
        let stored = match std::fs::read(&path) {
            Ok(bytes) => serde_json::from_slice(&bytes).map_err(|e| format!("read {}: {e}", path.display()))?,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Stored::default(),
            Err(e) => return Err(format!("read {}: {e}", path.display())),
        };
        Ok(Unread { path, stored })
    }

    /// What `session` was answered that could not be read.
    pub fn of(&self, session: &str) -> &[Mark] {
        self.stored.sessions.get(session).map_or(&[], Vec::as_slice)
    }

    /// Remember `marks` for `session`, durably, before returning. A later mark of the
    /// same tool and field takes the place of the earlier one (it is the one looked back
    /// at longest). `horizon_s`: the longest any installed statement looks back — a mark
    /// older than that is no statement's any more and is dropped (`None`: none is).
    pub fn keep(&mut self, session: &str, marks: Vec<Mark>, now_s: i64, horizon_s: Option<i64>) -> Result<(), String> {
        if marks.is_empty() {
            return Ok(());
        }
        let kept = self.stored.sessions.entry(session.to_string()).or_default();
        for mark in marks {
            kept.retain(|old| (&old.tool, &old.field) != (&mark.tool, &mark.field));
            kept.push(mark);
        }
        if let Some(horizon) = horizon_s {
            // the same second of grace as `reads.rs`
            self.stored.sessions.retain(|_, marks| {
                marks.retain(|mark| now_s.saturating_sub(mark.at_s) <= horizon.saturating_add(1));
                !marks.is_empty()
            });
        }
        let bytes = serde_json::to_vec(&self.stored).map_err(|e| e.to_string())?;
        write_atomic(&self.path, &bytes)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("lp-unread-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn mark(tool: &str, field: Option<&str>, at_s: i64) -> Mark {
        Mark { tool: tool.into(), field: field.map(String::from), reason: "not a Bool".into(), at_s }
    }

    #[test]
    fn marks_are_kept_across_a_restart_one_per_tool_and_field() {
        let dir = dir("kept");
        let mut unread = Unread::open(&dir).unwrap();
        assert!(unread.of("s1").is_empty());
        unread.keep("s1", vec![mark("crm___read", Some("classified"), 100), mark("crm___read", None, 100)], 100, Some(3600)).unwrap();
        unread.keep("s2", vec![mark("crm___read", Some("level"), 150)], 150, Some(3600)).unwrap();
        // the same field again: the later answer is the one looked back at longest
        unread.keep("s1", vec![mark("crm___read", Some("classified"), 200)], 200, Some(3600)).unwrap();
        let reopened = Unread::open(&dir).unwrap();
        assert_eq!(reopened.of("s1"), [mark("crm___read", None, 100), mark("crm___read", Some("classified"), 200)]);
        assert_eq!(reopened.of("s2"), [mark("crm___read", Some("level"), 150)]);
        assert!(reopened.of("s3").is_empty());
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn a_mark_no_statement_looks_back_at_any_more_is_dropped() {
        let dir = dir("dropped");
        let mut unread = Unread::open(&dir).unwrap();
        unread.keep("old", vec![mark("crm___read", Some("classified"), 100)], 100, Some(3600)).unwrap();
        unread.keep("new", vec![mark("crm___read", Some("classified"), 3701)], 3701, Some(3600)).unwrap();
        assert_eq!(unread.of("old").len(), 1, "one second of grace");
        unread.keep("new", vec![mark("crm___read", Some("level"), 3702)], 3702, Some(3600)).unwrap();
        assert!(unread.of("old").is_empty());
        assert_eq!(Unread::open(&dir).unwrap().of("new").len(), 2);
        // not certain how far a statement looks back: nothing is dropped
        unread.keep("new", vec![mark("crm___read", Some("rows"), 999_999)], 999_999, None).unwrap();
        assert_eq!(unread.of("new").len(), 3);
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn a_file_that_does_not_read_is_not_served() {
        let dir = dir("torn");
        std::fs::write(dir.join(FILE), b"{\"sessions\": {\"s1\": [{\"tool\"").unwrap();
        assert!(Unread::open(&dir).unwrap_err().contains("unread.json"));
        std::fs::write(dir.join(FILE), b"{\"sessions\": {}, \"more\": 1}").unwrap();
        assert!(Unread::open(&dir).is_err());
        let _ = std::fs::remove_dir_all(dir);
    }

    #[test]
    fn a_message_holds_names_and_the_fixed_phrase() {
        assert_eq!(mark("crm___read", Some("classified"), 1).message(), "earlier crm___read output.classified: not a Bool");
        assert_eq!(mark("crm___read", None, 1).message(), "earlier crm___read output: not a Bool");
        assert_eq!(mark("a b]", Some("x\ny"), 1).message(), "earlier a?b? output.x?y: not a Bool");
    }
}
