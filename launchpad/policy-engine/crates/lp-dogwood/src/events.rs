//! Engine requests → Dogwood events (contract "Vocabulary and event facts").

use std::collections::BTreeMap;

use dogwood_language::{Event, EventBuilder, Value};
use serde_json::Value as Json;

use crate::reads::{InstalledReads, Reader};
use crate::unread::Mark;
use crate::values::{NOT_CARRIED, NO_FORM, SHORTENED, SchemaTypes, UNCARRIED, Unfits, undeclared_fields};
use crate::wire::{AgentRef, DecideRequest, PrincipalRef, RespondRequest};

pub const ACTION_NS: [&str; 2] = ["AgentCore", "Action"];
const ACTION_PREFIX: &str = "AgentCore::Action::\"";

/// `AgentCore::Action::"hr-database___get_employee"` → `hr-database___get_employee`.
pub fn action_id(action: &str) -> Option<&str> {
    action.strip_prefix(ACTION_PREFIX)?.strip_suffix('"')
}

fn agent_uid(agent_id: &str) -> String {
    format!("AgentCore::Agent::\"{agent_id}\"")
}

/// The scope + entity store + Launchpad context every event of this call carries.
fn base(
    action: &str,
    kind: &str,
    principal: &PrincipalRef,
    agent: &AgentRef,
    ws: &str,
    resource: &str,
    session: &str,
    channel: &str,
    now_s: i64,
    local: (i64, i64),
    unfits: &mut Unfits,
) -> EventBuilder {
    let ws = agent.workspace_id.as_deref().unwrap_or(ws);
    let principal_attrs = undeclared_fields("principal", &principal.attrs, unfits);
    let b = Event::builder_for(&ACTION_NS, action, kind)
        .principal(&principal.entity)
        .resource(resource)
        .entity(&principal.entity, principal_attrs.iter().map(|(k, v)| (k.as_str(), v.clone())))
        .entity_parents(&principal.entity, principal.parents.iter().map(String::as_str))
        // the agent chain: IamEntity -> Agent -> Workspace (Stage A rules and `in Agent`)
        .entity(&agent.entity, [("agent_id", Value::String(agent.agent_id.clone()))])
        .entity_parents(&agent.entity, [agent_uid(&agent.agent_id).as_str()])
        .entity(
            &agent_uid(&agent.agent_id),
            [("method", Value::String(agent.method.clone())), ("system", Value::Bool(agent.system))],
        )
        .entity_parents(
            &agent_uid(&agent.agent_id),
            [format!("AgentCore::Workspace::\"{ws}\"").as_str()],
        )
        .request_context("launchpad", "sessionId", Value::String(session.into()))
        .request_context("launchpad", "agent_id", Value::String(agent.agent_id.clone()))
        .request_context("launchpad", "channel", Value::String(channel.into()))
        .request_context("system", "now_epoch_s", Value::Int(now_s))
        .request_context("system", "local_hour", Value::Int(local.0))
        .request_context("system", "local_weekday", Value::Int(local.1))
        .logged_field("sessionId", Value::String(session.into()));
    b.logged_field("requestId", Value::String(String::new()))
}

/// The two request events of one decision, and what of the call has no Cedar form.
pub struct RequestEvents {
    /// Stage A: the principal is the calling agent's IamEntity
    pub agent: EventBuilder,
    /// Stage BT: the principal is the token's
    pub principal: EventBuilder,
    /// Unfit values in arguments an ACTIVE statement reads (and in the principal's
    /// attributes). Not empty: there is no decision to make on these events — the rule
    /// would read "not there" (`Shard::decide`).
    pub unfit: Unfits,
    /// … in arguments only LOG_ONLY statements read: what those would have said is not
    /// known.
    pub log_only_unfit: Unfits,
    /// Every argument left out of both events (also those no statement reads, which
    /// change no decision), for the audit line of a recorded event.
    pub left_out: Vec<String>,
}

/// The request events for one decision. `reads`: who reads which argument of this tool.
pub fn request_events(
    req: &DecideRequest,
    action: &str,
    types: &SchemaTypes,
    reads: &InstalledReads,
    now_s: i64,
    local: (i64, i64),
) -> RequestEvents {
    let agent_principal = PrincipalRef {
        entity: req.agent.entity.clone(),
        parents: vec![agent_uid(&req.agent.agent_id)],
        attrs: serde_json::Map::from_iter([(
            "agent_id".to_string(),
            Json::String(req.agent.agent_id.clone()),
        )]),
    };
    // an argument's unfit values go to whoever reads the argument
    let mut sorted = [Unfits::default(), Unfits::default(), Unfits::default()];
    let input = types.fields_sorted(action, "input", &req.context.input, &mut sorted, |argument| {
        match reads.reader(action, argument) {
            Reader::Active => 0,
            Reader::LogOnly => 1,
            Reader::Nobody => 2,
        }
    });
    let [mut unfit, log_only_unfit, _nobody] = sorted;
    let mut event = |principal: &PrincipalRef| {
        let mut b = base(
            action, "request", principal, &req.agent, &req.ws, &req.resource, &req.session,
            &req.context.channel, now_s, local, &mut unfit,
        )
        // `context.input` is there whatever the call gives: with no argument (or only
        // `null`s) a `has` guard answers "not there" instead of failing to evaluate
        .request_context_field("input", Value::Object(BTreeMap::new()));
        for (k, v) in &input {
            b = b.field("input", k, v.clone()).request_context("input", k, v.clone());
        }
        b
    };
    let (agent, principal) = (event(&agent_principal), event(&req.principal));
    // what of the principal, then the arguments in the order the caller wrote them (at
    // most eight, then a count)
    let attributes = undeclared_fields("principal", &req.principal.attrs, &mut Unfits::default());
    let mut left_out = Unfits::left_out("principal", &req.principal.attrs, &attributes);
    left_out.extend(Unfits::left_out("input", &req.context.input, &input));
    RequestEvents { agent, principal, unfit, log_only_unfit, left_out }
}

/// The response / error event recorded after the call; the fields left out of it because
/// their value has no Cedar form; and, of those, the fields of the answer some installed
/// statement reads — what the session must be remembered not to have been told
/// (`unread.rs`).
pub fn response_event(
    req: &RespondRequest,
    action: &str,
    types: &SchemaTypes,
    reads: &InstalledReads,
    now_s: i64,
    local: (i64, i64),
) -> (EventBuilder, Unfits, Vec<Mark>) {
    let mut unfit = Unfits::default();
    let mut b = base(
        action, &req.kind, &req.principal, &req.agent, &req.ws, &req.resource, &req.session,
        "", now_s, local, &mut unfit,
    );
    for (k, v) in types.fields(action, "input", &req.input, &mut unfit) {
        b = b.field("input", &k, v);
    }
    let mut unread = Vec::new();
    if req.kind == "response" {
        let output = types.fields(action, "output", &req.output, &mut unfit);
        let mark = |field: Option<&str>, reason: &str| Mark {
            tool: action.to_string(),
            field: field.map(String::from),
            reason: reason.to_string(),
            at_s: now_s,
        };
        for (key, _) in req.output.iter().filter(|(key, item)| !item.is_null() && !output.contains_key(*key)) {
            if reads.reads_answer(action, Some(key)) {
                unread.push(mark(Some(key), unfit.reason_of("output", key).unwrap_or(NO_FORM)));
            }
        }
        // a shortened answer (the interceptor says so with the marker under no name):
        // any field may be the one that went
        let shortened = req.output.get(SHORTENED).and_then(Json::as_f64) == Some(UNCARRIED);
        if shortened && reads.reads_answer(action, None) {
            unread.push(mark(None, NOT_CARRIED));
        }
        for (k, v) in output {
            b = b.field("output", &k, v);
        }
    }
    (b, unfit, unread)
}
