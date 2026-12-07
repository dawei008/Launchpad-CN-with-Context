//! Which arguments of a tool's call the installed policies read.
//!
//! An argument whose value has no Cedar form (`values.rs`) is left out of the event. That
//! is only safe when no rule looks at it: a rule that does would read "not there" behind
//! its `has` guard and let the call through. So the engine asks, per tool, which arguments
//! the installed statements refer to — itself, a field inside it, its elements, in a
//! condition or in a temporal predicate — and an unfit value in one of THOSE is the
//! evaluation error (a deny). In an argument nothing refers to it changes no decision.
//!
//! The answer errs one way only: **when it is not certain that a statement leaves an
//! argument alone, the argument is read.** A statement that uses `context` or
//! `context.input` as a whole, names a field in a way this module does not recognise, or
//! does not parse, reads every argument of every tool it covers.
//!
//! The same is asked of a tool's ANSWER. A recorded answer is short of a field whose
//! value has no Cedar form too, and a rule that looks back at it (`…::response{
//! output.classified: true }`) would read "it did not say so". The answer cannot be
//! refused — the tool has run — so the calls that rule decides are, for as long as the
//! rule looks back ([`InstalledReads::earlier_reader`]).
//!
//! Each statement is scanned twice — as it was installed and as Dogwood renders it with
//! every macro inlined — and BOTH scans are needed; neither is a spare. The rendering
//! shows what a macro hides. And only the rendering is free of comments: the outer grammar
//! takes a `temporal { … }` body as raw text, so `// c }` ends the block and a `when { … }`
//! on the same line is a condition, while the scan of the text as written takes the rest
//! of that line for the comment (`tests/typed_values.rs`,
//! `a_condition_behind_a_comment_that_closes_a_temporal_block_is_read`).

use std::collections::{BTreeMap, BTreeSet};

use dogwood_language::{ActionConstraint, ParsedPolicySet, ServiceSchema};

use crate::schema::{TARGET_GROUP_PREFIX, TOOL_SEPARATOR};

/// What some statements read of one tool's arguments.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
enum Reads {
    /// these arguments (top-level names)
    #[default]
    Nothing,
    Named(BTreeSet<String>),
    /// every argument
    All,
}

impl Reads {
    fn add(&mut self, other: &Reads) {
        *self = match (std::mem::take(self), other) {
            (Reads::All, _) | (_, Reads::All) => Reads::All,
            (Reads::Nothing, other) => other.clone(),
            (mine, Reads::Nothing) => mine,
            (Reads::Named(mut mine), Reads::Named(theirs)) => {
                mine.extend(theirs.iter().cloned());
                Reads::Named(mine)
            }
        };
    }

    fn name(&mut self, argument: &str) {
        self.add(&Reads::Named(BTreeSet::from([argument.to_string()])));
    }

    fn reads(&self, argument: &str) -> bool {
        match self {
            Reads::Nothing => false,
            Reads::Named(names) => names.contains(argument),
            Reads::All => true,
        }
    }
}

/// The arguments a set of statements reads, per tool.
#[derive(Debug, Clone, Default)]
pub struct ArgumentReads {
    /// by statements that cover every tool (an unconstrained scope, `CallTool`, `Mcp`)
    every: Reads,
    /// by statements that cover the tools of a target (`target:<t>`), by target
    targets: BTreeMap<String, Reads>,
    /// by statements that cover, or name in a temporal predicate, this tool
    tools: BTreeMap<String, Reads>,
}

impl ArgumentReads {
    /// What `statements` (each one policy's text) read.
    pub fn of<'a>(statements: impl IntoIterator<Item = &'a str>, service: &ServiceSchema) -> Self {
        let mut out = ArgumentReads::default();
        for text in statements {
            let Ok(set) = ParsedPolicySet::parse(text, service) else {
                out.every = Reads::All; // not certain of anything about this statement
                continue;
            };
            for q in set.policies() {
                // the text as written AND as Dogwood renders it with every macro inlined:
                // the second scan is the only one that sees behind a comment (module doc)
                let source = q.expanded_source();
                let mut reads = input_reads(text);
                reads.add(&input_reads(&source));
                // the actions it covers, and every action it names: a temporal predicate's
                // `input.<field>` is a field of the calls of the action the predicate names
                let covered = match q.scope().action() {
                    ActionConstraint::Any => vec![None],
                    ActionConstraint::Eq(uid) => vec![Some(uid.id().escaped().to_string())],
                    ActionConstraint::In(uids) => uids.iter().map(|uid| Some(uid.id().escaped().to_string())).collect(),
                };
                let named = named_actions(text).into_iter().chain(named_actions(&source));
                for action in covered.into_iter().chain(named) {
                    out.cover(action.as_deref()).add(&reads);
                }
            }
        }
        out
    }

    /// The reads of the statements that cover `action` — an action entity id; `None`: an
    /// unconstrained scope, or an id this module is not certain of.
    fn cover(&mut self, action: Option<&str>) -> &mut Reads {
        match action {
            None | Some("CallTool" | "Mcp") => &mut self.every,
            Some(id) if id.contains(['\\', '"']) => &mut self.every,
            Some(id) => match id.strip_prefix(TARGET_GROUP_PREFIX) {
                Some(target) => self.targets.entry(target.to_string()).or_default(),
                None => self.tools.entry(id.to_string()).or_default(),
            },
        }
    }

    /// Whether some statement reads `argument` of a call of `tool`.
    pub fn reads(&self, tool: &str, argument: &str) -> bool {
        // `<target>___<tool>`: the target is the first segment
        let target = tool.split_once(TOOL_SEPARATOR).map(|(target, _)| target);
        self.every.reads(argument)
            || self.tools.get(tool).is_some_and(|reads| reads.reads(argument))
            || target.and_then(|t| self.targets.get(t)).is_some_and(|reads| reads.reads(argument))
    }
}

/// The id of every action entity a statement's text names (`…Action::"<id>"`); `None` for
/// one written with an escape.
fn named_actions(text: &str) -> Vec<Option<String>> {
    let tokens = tokens(text);
    let mut out = Vec::new();
    for window in tokens.windows(4) {
        if let [Token::Word("Action"), Token::Mark(':'), Token::Mark(':'), Token::Text(id)] = window {
            out.push((!id.contains('\\')).then(|| id.to_string()));
        }
    }
    out
}

/// Who reads an argument of a call.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Reader {
    /// an ACTIVE statement: it decides
    Active,
    /// only LOG_ONLY statements: they decide nothing, and report what they would have
    LogOnly,
    /// no installed statement
    Nobody,
}

/// What one statement reads of the answers that went before a call it decides.
#[derive(Debug, Clone, PartialEq, Eq)]
struct Watcher {
    active: bool,
    /// the actions whose calls it decides (`None`: every action, or not certain which)
    covers: Vec<Option<String>>,
    /// whose answers it reads, and what of them: for each temporal predicate, the action
    /// it names and the `output` fields it reads (`…Action::"read"::response{ output.f: … }`)
    answers: Vec<(Option<String>, Reads)>,
    /// every action its text names, and the `output` fields it reads outside a predicate
    /// this module recognises — not certain whose: any of those actions'
    names: Vec<Option<String>>,
    loose: Reads,
    /// how far back it looks at most, in seconds: the sum of its windows (a window inside
    /// a window looks back from a moment already in the past). `None`: not certain.
    horizon_s: Option<i64>,
}

impl Watcher {
    /// What `statement` (one policy's text) watches — one watcher per policy in it.
    fn of(statement: &str, active: bool, service: &ServiceSchema) -> Vec<Watcher> {
        let Ok(set) = ParsedPolicySet::parse(statement, service) else {
            // not certain of anything about this statement
            return vec![Watcher { active, covers: vec![None], answers: Vec::new(), names: vec![None], loose: Reads::All, horizon_s: None }];
        };
        set.policies()
            .map(|q| {
                let source = q.expanded_source();
                let (mut answers, mut loose) = answers_read(statement);
                let (rendered, rendered_loose) = answers_read(&source);
                answers.extend(rendered);
                loose.add(&rendered_loose);
                let covers = match q.scope().action() {
                    ActionConstraint::Any => vec![None],
                    ActionConstraint::Eq(uid) => vec![Some(uid.id().escaped().to_string())],
                    ActionConstraint::In(uids) => uids.iter().map(|uid| Some(uid.id().escaped().to_string())).collect(),
                };
                let names = named_actions(statement).into_iter().chain(named_actions(&source)).collect();
                // the rendering is the statement Dogwood evaluates: every macro inlined
                // (a window is a number there, never a parameter) and no comment
                Watcher { active, covers, answers, names, loose, horizon_s: horizon_s(&source) }
            })
            .collect()
    }

    /// Whether one of `actions` (ids as a scope or a predicate writes them) is, or
    /// includes, `tool`.
    fn includes(actions: &[Option<String>], tool: &str) -> bool {
        let target = tool.split_once(TOOL_SEPARATOR).map(|(target, _)| target);
        actions.iter().any(|action| match action.as_deref() {
            None | Some("CallTool" | "Mcp") => true,
            Some(id) if id.contains(['\\', '"']) => true,
            Some(id) => match id.strip_prefix(TARGET_GROUP_PREFIX) {
                Some(group) => target == Some(group),
                None => id == tool,
            },
        })
    }

    /// Whether this statement, deciding a call of `action`, reads `field` of an answer
    /// `tool` gave `age_s` seconds before (`field` `None`: any field of it).
    fn reads_earlier(&self, action: &str, tool: &str, field: Option<&str>, age_s: i64) -> bool {
        // one second of grace: the answer's time is kept in whole seconds
        self.horizon_s.is_none_or(|horizon| age_s <= horizon.saturating_add(1))
            && Self::includes(&self.covers, action)
            && self.reads_answer(tool, field)
    }

    /// Whether this statement reads `field` of `tool`'s answers (`None`: any field): a
    /// predicate that names the tool reads it, or the statement reads it where it is not
    /// certain of which of the actions it names.
    fn reads_answer(&self, tool: &str, field: Option<&str>) -> bool {
        let wanted = |reads: &Reads| match field {
            Some(field) => reads.reads(field),
            None => *reads != Reads::Nothing,
        };
        self.answers.iter().any(|(action, reads)| wanted(reads) && Self::includes(std::slice::from_ref(action), tool))
            || (wanted(&self.loose) && Self::includes(&self.names, tool))
    }
}

/// What the installed set reads: its ACTIVE statements, and all of them (the shadow).
#[derive(Debug, Clone, Default)]
pub struct InstalledReads {
    active: ArgumentReads,
    all: ArgumentReads,
    /// what each statement reads of earlier answers
    watchers: Vec<Watcher>,
}

impl InstalledReads {
    /// `statements`: each installed policy's text and whether it is ACTIVE.
    pub fn of(statements: &[(&str, bool)], service: &ServiceSchema) -> Self {
        let texts = |active_only: bool| statements.iter().filter(move |(_, active)| *active || !active_only).map(|(text, _)| *text);
        InstalledReads {
            active: ArgumentReads::of(texts(true), service),
            all: ArgumentReads::of(texts(false), service),
            watchers: statements.iter().flat_map(|(text, active)| Watcher::of(text, *active, service)).collect(),
        }
    }

    /// Whether some statement — ACTIVE or not — reads `field` of `tool`'s answers
    /// (`None`: any field): an answer short of it is one to remember.
    pub fn reads_answer(&self, tool: &str, field: Option<&str>) -> bool {
        self.watchers.iter().any(|w| w.reads_answer(tool, field))
    }

    /// Who, deciding a call of `action`, reads `field` of an answer `tool` gave `age_s`
    /// seconds before (`field` `None`: any field of that answer).
    pub fn earlier_reader(&self, action: &str, tool: &str, field: Option<&str>, age_s: i64) -> Reader {
        let reads = |active: bool| self.watchers.iter().any(|w| w.active == active && w.reads_earlier(action, tool, field, age_s));
        if reads(true) {
            Reader::Active
        } else if reads(false) {
            Reader::LogOnly
        } else {
            Reader::Nobody
        }
    }

    /// The longest any statement looks back, in seconds; `None`: not certain (for ever).
    pub fn horizon_s(&self) -> Option<i64> {
        self.watchers.iter().try_fold(0i64, |longest, w| Some(longest.max(w.horizon_s?)))
    }

    pub fn reader(&self, tool: &str, argument: &str) -> Reader {
        if self.active.reads(tool, argument) {
            Reader::Active
        } else if self.all.reads(tool, argument) {
            Reader::LogOnly
        } else {
            Reader::Nobody
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
enum Token<'a> {
    Word(&'a str),
    /// a string literal: its text between the quotes, escapes as written
    Text(&'a str),
    Mark(char),
}

/// The words, string literals and marks of a statement (Cedar and Dogwood share them);
/// comments and whitespace are no token.
fn tokens(text: &str) -> Vec<Token<'_>> {
    let bytes = text.as_bytes();
    let (mut out, mut i) = (Vec::new(), 0);
    while i < bytes.len() {
        let start = i;
        match bytes[i] {
            b if b.is_ascii_whitespace() => i += 1,
            b'/' if bytes.get(i + 1) == Some(&b'/') => {
                // to the end of the line, as Cedar and Dogwood end one: `\n` or a bare `\r`
                while i < bytes.len() && !matches!(bytes[i], b'\n' | b'\r') {
                    i += 1;
                }
            }
            b'"' => {
                i += 1;
                while i < bytes.len() && bytes[i] != b'"' {
                    i += if bytes[i] == b'\\' { 2 } else { 1 };
                }
                out.push(Token::Text(&text[start + 1..i.min(text.len())]));
                i += 1;
            }
            b if b.is_ascii_alphabetic() || b == b'_' => {
                while i < bytes.len() && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                    i += 1;
                }
                out.push(Token::Word(&text[start..i]));
            }
            _ => {
                // one character, whatever its width
                let mark = text[i..].chars().next().expect("i is on a character boundary");
                out.push(Token::Mark(mark));
                i += mark.len_utf8();
            }
        }
    }
    out
}

/// The arguments a statement's text reads through `input`: `context.input.<a>`,
/// `context.input["a"]`, `context.input has a`, and a temporal predicate's `input.<a>`.
/// Anything else done with `input` or with `context` as a whole reads every argument.
fn input_reads(text: &str) -> Reads {
    let tokens = tokens(text);
    let mut reads = Reads::Nothing;
    // what follows `input` (at `at`) names the argument that is read
    let after_input = |at: usize, reads: &mut Reads| match tokens.get(at..) {
        Some([Token::Mark('.'), Token::Word(name), ..]) => reads.name(name),
        Some([Token::Mark('['), Token::Text(name), Token::Mark(']'), ..])
        | Some([Token::Word("has"), Token::Text(name), ..])
            if !name.contains('\\') =>
        {
            reads.name(name)
        }
        Some([Token::Word("has"), Token::Word(name), ..]) => reads.name(name),
        // `input` as a whole, or a name written with an escape
        _ => reads.add(&Reads::All),
    };
    for (i, token) in tokens.iter().enumerate() {
        match token {
            // `x has <path>`. Dogwood renders the first segment of the path as a string
            // (`context has "input".cents`) and reads the first name or string after `has`
            // as that segment whatever is wrapped around it, so the scan does not ask what
            // `x` is: a path that starts at `input` names an argument.
            Token::Word("has") => match tokens.get(i + 1..) {
                Some([Token::Word("input") | Token::Text("input"), path @ ..]) => match path {
                    [Token::Mark('.'), Token::Word(name), ..] => reads.name(name),
                    [Token::Mark('.'), Token::Text(name), ..] if !name.contains('\\') => reads.name(name),
                    // a path that goes on in a way that is no name (`input["x"].a`,
                    // `input().a`, `input::"x".a` are all read as the path `input.a`)
                    [Token::Mark('.' | '[' | '(' | ':'), ..] => reads.add(&Reads::All),
                    // `context has input`: whether there is an input at all — no argument
                    _ => {}
                },
                // another name (after `context.input` the `input` arm has named it);
                // one written with an escape may be `input`
                Some([Token::Text(name), ..]) if name.contains('\\') => reads.add(&Reads::All),
                Some([Token::Word(_) | Token::Text(_), ..]) => {}
                // `has` followed by what is no name
                _ => reads.add(&Reads::All),
            },
            // the `has` arm has dealt with a path that starts at `input`
            Token::Word("input") if i > 0 && tokens[i - 1] == Token::Word("has") => {}
            Token::Word("input") => after_input(i + 1, &mut reads),
            Token::Word("context") => match tokens.get(i + 1..) {
                Some([Token::Mark('.'), Token::Word(_), ..]) | Some([Token::Word("has"), ..]) => {}
                Some([Token::Mark('['), Token::Text("input"), Token::Mark(']'), ..]) => after_input(i + 4, &mut reads),
                Some([Token::Mark('['), Token::Text(group), Token::Mark(']'), ..]) if !group.contains('\\') => {}
                // `context` as a whole, or a group named with an escape
                _ => reads.add(&Reads::All),
            },
            _ => {}
        }
    }
    reads
}

/// Whose answers a statement's text reads, and what of them. A temporal predicate —
/// `…Action::"<tool>"::<kind>{ … }` and the field-injection blocks that follow it — reads
/// the fields it names of THAT tool's events; the statement's own scope, and the other
/// actions it mentions, are not thereby read. `output` anywhere else is read of nobody in
/// particular (the second value): of any action the statement names.
fn answers_read(text: &str) -> (Vec<(Option<String>, Reads)>, Reads) {
    let tokens = tokens(text);
    let (mut answers, mut loose) = (Vec::new(), Reads::Nothing);
    let (mut outside, mut i) = (0, 0);
    while i < tokens.len() {
        let [Token::Word("Action"), Token::Mark(':'), Token::Mark(':'), Token::Text(id), Token::Mark(':'), Token::Mark(':'), Token::Word(_), Token::Mark('{'), ..] =
            &tokens[i..]
        else {
            i += 1;
            continue;
        };
        loose.add(&output_reads(&tokens[outside..i]));
        // the predicate's block and every block that follows it at once; one that never
        // closes runs to the end
        let (start, mut end) = (i + 7, i + 7);
        while tokens.get(end) == Some(&Token::Mark('{')) {
            let mut depth = 0usize;
            while end < tokens.len() {
                match tokens[end] {
                    Token::Mark('{') => depth += 1,
                    Token::Mark('}') => depth -= 1,
                    _ => {}
                }
                end += 1;
                if depth == 0 {
                    break;
                }
            }
        }
        // (an action written with an escape: not certain which)
        answers.push(((!id.contains('\\')).then(|| id.to_string()), output_reads(&tokens[start..end])));
        (outside, i) = (end, end);
    }
    loose.add(&output_reads(&tokens[outside..]));
    (answers, loose)
}

/// The fields of an answer some tokens read: `output.<f>` (or `output["f"]`). Anything
/// else done with `output` — and a string that says `output`, which may be a path written
/// another way — reads every field.
fn output_reads(tokens: &[Token<'_>]) -> Reads {
    let mut reads = Reads::Nothing;
    for (i, token) in tokens.iter().enumerate() {
        match token {
            Token::Word("output") => match tokens.get(i + 1..) {
                Some([Token::Mark('.'), Token::Word(name), ..]) => reads.name(name),
                Some([Token::Mark('.'), Token::Text(name), ..])
                | Some([Token::Mark('['), Token::Text(name), Token::Mark(']'), ..])
                    if !name.contains('\\') =>
                {
                    reads.name(name)
                }
                _ => reads.add(&Reads::All),
            },
            // `"output"`, or a name written with an escape that may be it
            Token::Text(name) if *name == "output" || name.contains('\\') => {
                reads.add(&Reads::All)
            }
            _ => {}
        }
    }
    reads
}

/// How far back a statement looks at most, in seconds: the sum of its windows
/// (`formerly | previous | since within <n><s|m|h|d>` — the three operators that look
/// back, and `within` is mandatory after each) — one inside another looks back from a
/// moment that is in the past already. `None` when a window is written in a way this does
/// not read. Asked of Dogwood's rendering, which writes a window in no other way.
fn horizon_s(text: &str) -> Option<i64> {
    let tokens = tokens(text);
    let mut total = 0i64;
    for (i, token) in tokens.iter().enumerate() {
        // a window follows one of the three operators that look back; any other `within`
        // is a name (`output.within`, an argument called so)
        let looks_back = i > 0 && matches!(tokens[i - 1], Token::Word("formerly" | "previous" | "since"));
        if *token != Token::Word("within") || !looks_back {
            continue;
        }
        let mut at = i + 1;
        let mut count: Option<i64> = None;
        while let Some(Token::Mark(digit @ '0'..='9')) = tokens.get(at) {
            count = Some(count.unwrap_or(0).checked_mul(10)?.checked_add(*digit as i64 - '0' as i64)?);
            at += 1;
        }
        let unit = match tokens.get(at) {
            Some(Token::Word("s")) => 1,
            Some(Token::Word("m")) => 60,
            Some(Token::Word("h")) => 3600,
            Some(Token::Word("d")) => 86400,
            _ => return None,
        };
        total = total.checked_add(count?.checked_mul(unit)?)?;
    }
    Some(total)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn named<const N: usize>(names: [&str; N]) -> Reads {
        Reads::Named(names.into_iter().map(String::from).collect())
    }

    #[test]
    fn a_statement_reads_the_arguments_it_names() {
        for (text, reads) in [
            ("permit (principal, action, resource);", Reads::Nothing),
            ("when { context.input.cents > 5 }", named(["cents"])),
            ("when { context.input has cents && context.input.cents > 5 }", named(["cents"])),
            ("when { context . input\n . cents > 5 }", named(["cents"])),
            ("when { context.input // a comment\n .cents > 5 }", named(["cents"])),
            ("when { context.input[\"cents\"] > 5 }", named(["cents"])),
            ("when { context[\"input\"][\"cents\"] > 5 }", named(["cents"])),
            ("when { context[\"input\"] has \"cents\" }", named(["cents"])),
            ("when { context.input has \"a b\" }", named(["a b"])),
            // a field inside an argument, the elements of one: the argument is read
            ("when { context.input.memo.account == 13 }", named(["memo"])),
            ("when { context.input has memo.account }", named(["memo"])),
            // a `has` with a path, from the context down — as written, and as Dogwood
            // renders it (the first segment a string)
            ("when { context has input.cents }", named(["cents"])),
            ("when { context has input.memo.account }", named(["memo"])),
            ("when { context has \"input\".cents }", named(["cents"])),
            ("when { context has \"input\".memo.account }", named(["memo"])),
            ("when { !(context has \"input\".cents) && true }", named(["cents"])),
            ("when { context has \"input\".\"a b\" }", named(["a b"])),
            ("when { context.input has \"memo\".account }", named(["memo"])),
            // whether there is an input at all, in both spellings
            ("when { context has \"input\" && context.input has \"cents\" }", named(["cents"])),
            ("when { context has \"system\".local_hour && principal has \"role\" }", Reads::Nothing),
            ("when { if context has input.cents then true else false }", named(["cents"])),
            // a comment ends with its line, however the line ends
            ("when { true // c\r&& context.input.cents > 5 }", named(["cents"])),
            ("when { true // c \"\r\n&& context.input.cents > 5 }", named(["cents"])),
            ("when { context.input.batch.contains(13) }", named(["batch"])),
            ("when { context.input.to == context.input.from }", named(["to", "from"])),
            // a temporal predicate names the fields of the events it reads
            ("unless temporal { formerly within 1h AgentCore::Action::\"x\"::response{ output.limit: context.input.cents } }",
                named(["cents"])),
            ("when temporal { formerly AgentCore::Action::\"x\"::request{ input.force: true, input.cents: 13 } }",
                named(["force", "cents"])),
            ("when temporal { formerly AgentCore::Action::\"x\"::request{} }", Reads::Nothing),
            // other parts of the context, and whether there is an input at all, read no argument
            ("when { context.system.local_hour > 8 && context.launchpad.channel == \"chat\" }", Reads::Nothing),
            ("when { context has input && context.input has cents }", named(["cents"])),
            ("when { context[\"system\"][\"local_hour\"] > 8 }", Reads::Nothing),
            ("when { principal.role == \"input\" }", Reads::Nothing),
        ] {
            assert_eq!(input_reads(text), reads, "{text}");
        }
    }

    #[test]
    fn a_statement_reads_the_fields_of_the_answers_it_looks_back_at() {
        for (text, reads) in [
            ("permit (principal, action, resource);", Reads::Nothing),
            ("when { context.input.cents > 5 && context.input has output_format }", Reads::Nothing),
            ("when temporal { formerly within 1h AgentCore::Action::\"x\"::response{ output.classified: true } }",
                named(["classified"])),
            ("when temporal { formerly within 1h AgentCore::Action::\"x\"::response{ output.meta.secret: true, output.rows: 1 } }",
                named(["meta", "rows"])),
            ("when temporal { exists (n: Long). formerly within 1h AgentCore::Action::\"x\"::response{ output.limit: n } && n > 5 }",
                named(["limit"])),
            ("unless temporal { formerly within 1h AgentCore::Action::\"x\"::response{}{ output.limit: context.input.cents } }",
                named(["limit"])),
            ("when temporal { formerly within 1h AgentCore::Action::\"x\"::response{ output[\"limit\"]: 1 } }", named(["limit"])),
            ("when temporal { formerly within 1h AgentCore::Action::\"x\"::response{ output . // c\n limit: 1 } }", named(["limit"])),
            // not certainly one field: every field
            ("when temporal { formerly within 1h AgentCore::Action::\"x\"::response{ output: context.input } }", Reads::All),
            ("when temporal { formerly within 1h AgentCore::Action::\"x\"::response{ output.\"l\\u{69}mit\": 1 } }", Reads::All),
            ("when { context[\"output\"][\"limit\"] > 5 }", Reads::All),
            ("when { principal.role == \"a\\\"b\" }", Reads::All),
            ("when { output", Reads::All),
        ] {
            let (answers, mut all) = answers_read(text);
            answers.iter().for_each(|(_, of_one)| all.add(of_one));
            assert_eq!(all, reads, "{text}");
        }
    }

    #[test]
    fn a_predicate_reads_the_answers_of_the_action_it_names() {
        let read = |action: &str, reads: Reads| (Some(action.to_string()), reads);
        for (text, answers, loose) in [
            // the scope's action is named and not read; the predicate's is read
            ("forbid (principal, action == AgentCore::Action::\"send\", resource) when temporal { formerly within 1h AgentCore::Action::\"read\"::response{ output.classified: true } };",
                vec![read("read", named(["classified"]))], Reads::Nothing),
            // two predicates, each its own tool's fields; a predicate with none
            ("when temporal { formerly within 1h AgentCore::Action::\"a\"::response{ output.x: 1 } && !formerly within 1h AgentCore::Action::\"b\"::response{ output.y: 2, output.z: 3 } && formerly within 1h AgentCore::Action::\"c\"::request{} }",
                vec![read("a", named(["x"])), read("b", named(["y", "z"])), read("c", Reads::Nothing)], Reads::Nothing),
            // the blocks that follow a predicate are its own; nested braces stay inside
            ("when temporal { formerly within 1h AgentCore::Action::\"a\"::response{}{ output.x: {\"k\": 1} }{ output.y: 2 } && context.input.cents > 5 }",
                vec![read("a", named(["x", "y"]))], Reads::Nothing),
            // an action written with an escape: not certain which
            ("when temporal { formerly within 1h AgentCore::Action::\"r\\u{65}ad\"::response{ output.x: 1 } }",
                vec![(None, named(["x"]))], Reads::Nothing),
            // `output` outside any predicate: of nobody in particular
            ("when temporal { formerly within 1h AgentCore::Action::\"a\"::request{} } when { context.output.x == 1 }",
                vec![read("a", Reads::Nothing)], named(["x"])),
            ("when temporal { formerly within 1h ?seen{ output.x: 1 } }", vec![], named(["x"])),
            // a block that never closes runs to the end
            ("when temporal { formerly within 1h AgentCore::Action::\"a\"::response{ output.x: 1",
                vec![read("a", named(["x"]))], Reads::Nothing),
        ] {
            assert_eq!(answers_read(text), (answers, loose), "{text}");
        }
    }

    #[test]
    fn a_statement_looks_back_as_far_as_its_windows_add_up() {
        for (text, horizon) in [
            ("permit (principal, action, resource);", Some(0)),
            ("when temporal { formerly within 1h P }", Some(3600)),
            ("when temporal { formerly within 90s P }", Some(90)),
            ("when temporal { previous within 10m P }", Some(600)),
            ("when temporal { formerly within 2d P }", Some(172_800)),
            ("when temporal { formerly within 1 h P }", Some(3600)),
            // a window inside a window looks back from a moment already in the past
            ("when temporal { formerly within 10m (P && formerly within 2h Q) }", Some(600 + 7200)),
            ("when temporal { !P since within 30s Q && formerly within 1m R }", Some(90)),
            // a window written any other way: not certain how far
            ("when temporal { formerly within ?w P }", None),
            ("when temporal { formerly within 1w P }", None),
            ("when temporal { formerly within -1h P }", None),
            ("when temporal { formerly within h P }", None),
            ("when temporal { formerly within 99999999999999999999h P }", None),
            ("when temporal { formerly within", None),
            // a field or an argument that happens to be called `within` is no window
            ("when temporal { formerly within 1h P::response{ output.within: 5 } }", Some(3600)),
            ("when { context.input has within && context.input.within > 5 }", Some(0)),
        ] {
            assert_eq!(horizon_s(text), horizon, "{text}");
        }
    }

    #[test]
    fn an_action_is_itself_its_target_or_every_action() {
        let ids = |ids: &[Option<&str>]| ids.iter().map(|id| id.map(String::from)).collect::<Vec<_>>();
        for (actions, tool, included) in [
            (ids(&[Some("crm___read")]), "crm___read", true),
            (ids(&[Some("crm___read")]), "crm___write", false),
            (ids(&[Some("mail___send"), Some("crm___read")]), "crm___read", true),
            (ids(&[Some("target:crm")]), "crm___read", true),
            (ids(&[Some("target:crm")]), "mail___send", false),
            (ids(&[Some("CallTool")]), "mail___send", true),
            (ids(&[None]), "mail___send", true),
            (ids(&[Some("crm\\u{5f}__read")]), "mail___send", true),
            (ids(&[]), "mail___send", false),
        ] {
            assert_eq!(Watcher::includes(&actions, tool), included, "{actions:?} / {tool}");
        }
    }

    #[test]
    fn what_is_not_certainly_one_argument_is_every_argument() {
        for text in [
            // the input, or the context, as a whole
            "when { context.input == {\"to\": \"bob\"} }",
            "when { [context.input].contains(context.input) }",
            "when { context == context }",
            "when { foo(context) }",
            "when { context }",
            "when temporal { formerly AgentCore::Action::\"x\"::request{ input: context.input } }",
            // a name written with an escape is not compared: `\u{63}ents` is `cents`
            "when { context.input[\"\\u{63}ents\"] > 5 }",
            "when { context.input has \"\\u{63}ents\" }",
            "when { context[\"inp\\u{75}t\"][\"cents\"] > 5 }",
            // a path that is not a name, or goes on in a way that is none
            "when { context has input. }",
            "when { context has \"input\".7 }",
            "when { context has input[\"x\"].cents }",
            "when { context has \"input\"[\"cents\"] }",
            "when { context has input().cents }",
            "when { context has input::\"x\".cents }",
            "when { context has \"input\".\"c\\u{65}nts\" }",
            // the context in parentheses is the context as a whole
            "when { (context) has \"input\".cents }",
            // `has` followed by what is no name, or by a name written with an escape
            "when { context has (input).cents }",
            "when { context has [\"input\"].cents }",
            "when { context has \"inp\\u{75}t\".cents }",
            "when { context has",
            // nothing after it at all
            "when { context.input",
            "context",
        ] {
            assert_eq!(input_reads(text), Reads::All, "{text}");
        }
    }

    fn reads_of(statements: &[&str]) -> ArgumentReads {
        ArgumentReads::of(statements.iter().copied(), &crate::workspace::service_schema())
    }

    const PAY: &str = "AgentCore::Action::\"bank___pay\"";

    #[test]
    fn a_statement_reads_for_the_tools_it_covers_and_the_actions_it_names() {
        let one = format!("forbid (principal, action == {PAY}, resource) when {{ context.input has cents && context.input.cents > 5 }};");
        let reads = reads_of(&[&one]);
        assert!(reads.reads("bank___pay", "cents"));
        assert!(!reads.reads("bank___pay", "lat") && !reads.reads("bank___transfer", "cents"));
        // a list of actions, a target, every tool
        let list = "forbid (principal, action in [AgentCore::Action::\"a___x\", AgentCore::Action::\"b___y\"], resource) when { context.input.n > 5 };";
        let target = "forbid (principal, action in AgentCore::Action::\"target:hr-db\", resource) when { context.input.id == 1 };";
        let every = "forbid (principal, action in AgentCore::Action::\"CallTool\", resource) when { context.input.q == 1 };";
        let any = "forbid (principal, action, resource) when { context.input.z == 1 };";
        let reads = reads_of(&[list, target, every, any]);
        assert!(reads.reads("a___x", "n") && reads.reads("b___y", "n") && !reads.reads("c___z", "n"));
        assert!(reads.reads("hr-db___get", "id") && reads.reads("hr-db___a___b", "id"));
        assert!(!reads.reads("hr___get", "id") && !reads.reads("hr-db", "id"));
        for tool in ["a___x", "anything", ""] {
            assert!(reads.reads(tool, "q") && reads.reads(tool, "z") && !reads.reads(tool, "other"), "{tool}");
        }
        // a temporal predicate reads the fields of the action it names — and, not being
        // certain which of the statement's reads is whose, every action of the statement
        // is taken to read them all
        let temporal = format!("forbid (principal, action == AgentCore::Action::\"mail___send\", resource) when temporal {{ formerly within 1h {PAY}::request{{ input.cents: 13 }} }};");
        let reads = reads_of(&[&temporal]);
        assert!(reads.reads("bank___pay", "cents") && reads.reads("mail___send", "cents"));
        assert!(!reads.reads("bank___transfer", "cents"));
    }

    #[test]
    fn a_statement_that_is_not_understood_reads_everything() {
        // it does not parse: nothing is known of what it covers
        let reads = reads_of(&["forbid (principal, action ==", "permit (principal, action, resource);"]);
        assert!(reads.reads("any___tool", "any argument"));
        // an action id written with an escape is not compared
        let escaped = "forbid (principal, action == AgentCore::Action::\"bank___p\\u{61}y\", resource) when { context.input.cents > 5 };";
        assert!(reads_of(&[escaped]).reads("some___tool", "cents"));
        assert_eq!(named_actions("AgentCore::Action::\"a\" Action :: \"b\\n\" Action::c"), [Some("a".to_string()), None]);
    }

    #[test]
    fn who_reads_an_argument() {
        let active = format!("forbid (principal, action == {PAY}, resource) when {{ context.input has cents && context.input.cents > 5 }};");
        let log_only = format!("forbid (principal, action == {PAY}, resource) when {{ context.input has lat && context.input.cents > 5 }};");
        let reads = InstalledReads::of(&[(&active, true), (&log_only, false)], &crate::workspace::service_schema());
        assert_eq!(reads.reader("bank___pay", "cents"), Reader::Active);
        assert_eq!(reads.reader("bank___pay", "lat"), Reader::LogOnly);
        assert_eq!(reads.reader("bank___pay", "lng"), Reader::Nobody);
        assert_eq!(reads.reader("bank___transfer", "cents"), Reader::Nobody);
    }

    #[test]
    fn reads_add_up() {
        let mut reads = Reads::Nothing;
        reads.add(&named(["a"]));
        reads.add(&Reads::Nothing);
        reads.add(&named(["b"]));
        assert_eq!(reads, named(["a", "b"]));
        assert!(reads.reads("a") && !reads.reads("c"));
        reads.add(&Reads::All);
        reads.add(&named(["c"]));
        assert!(reads == Reads::All && reads.reads("anything"));
    }

    #[test]
    fn tokens_are_words_texts_and_marks() {
        assert_eq!(
            tokens("a_1 . \"x\\\"y\" // c \"\n ::é[\"\"]"),
            [Token::Word("a_1"), Token::Mark('.'), Token::Text("x\\\"y"), Token::Mark(':'), Token::Mark(':'),
             Token::Mark('é'), Token::Mark('['), Token::Text(""), Token::Mark(']')]
        );
        // an unterminated string ends with the text
        assert_eq!(tokens("\"abc"), [Token::Text("abc")]);
        assert_eq!(tokens("\"abc\\"), [Token::Text("abc\\")]);
    }
}
