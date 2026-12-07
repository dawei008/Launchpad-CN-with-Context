//! The event a policy decides on holds what the tool's schema declares, at every depth of
//! the arguments, or there is no decision: the validator makes an author guard an optional
//! field with `has`, so a key that is just missing would turn a cap (`has x && x > limit`)
//! into "condition false", and a value handed over under another type makes `==` and
//! `.contains()` not match — either way the call the rule was written for goes through.
//! A value with no Cedar form of its declared type, in an argument some installed rule
//! reads, is an evaluation error — a deny; in an argument no rule reads it changes nothing.
//! History keeps the event (the call was made) without the argument, and the answer names it.
//! What a caller wrote under another JSON type is read as pydantic's lax mode reads it for
//! the tool (`500000.0`, `"500000"`), or refused.

use lp_dogwood::clock::{NANOS, SharedClock};
use lp_dogwood::engine::{POLICY_EVALUATION_ERROR, Shard, ShardConfig};
use lp_dogwood::wire::{DecideRequest, Install, RespondRequest};
use serde_json::{Value, json};

const GW: &str = r#"AgentCore::Gateway::"arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:gateway/launchpad-gw-exampleid0""#;
const ROLE: &str = r#"AgentCore::IamEntity::"arn:aws-cn:iam::123456789012:role/launchpad-agent-bank-ab12cd34""#;
const AGENT: &str = "ag_bank0001";

const PAY: &str = "bank___pay";
const TRANSFER: &str = "bank___transfer";
const SET_LIMIT: &str = "bank___set_limit";
const READ: &str = "crm___read";
const SEND: &str = "mail___send";

/// `pay`: every capped field is optional, so the validator refuses a cap without `has`.
const TOOLS: &str = r##"{"tools": [
  {"name": "bank___pay", "description": "pay",
   "inputSchema": {"type": "object", "required": ["to"],
     "$defs": {"Cents": {"type": "integer"}, "Money": {"type": "number"}},
     "properties": {
       "to": {"type": "string"},
       "cents": {"type": "integer"},
       "amount": {"type": "number"},
       "lat": {"type": "number"},
       "lng": {"type": "number"},
       "force": {"type": "boolean"},
       "limit": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
       "holder": {"anyOf": [{"type": "object", "properties": {"secret": {"type": "boolean"}}}, {"type": "null"}]},
       "kind": {"type": "string", "enum": ["wire", "cash"]},
       "ref_cents": {"$ref": "#/$defs/Cents"},
       "ref_money": {"$ref": "#/$defs/Money"},
       "batch": {"type": "array", "items": {"type": "integer"}},
       "memo": {"type": "object", "properties": {
         "account": {"type": "integer"},
         "codes": {"type": "array", "items": {"type": "integer"}},
         "geo": {"type": "object", "properties": {"lat": {"type": "number"}}}}},
       "free": {"type": "object"}}}},
  {"name": "bank___transfer", "description": "transfer",
   "inputSchema": {"type": "object", "required": ["cents"], "properties": {
     "cents": {"type": "integer"}}}},
  {"name": "bank___set_limit", "description": "set the limit",
   "inputSchema": {"type": "object", "properties": {"cents": {"type": "integer"}}},
   "outputSchema": {"type": "object", "properties": {
     "limit": {"type": "integer"}, "fee": {"type": "number"}}}},
  {"name": "crm___read", "description": "read a record",
   "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}},
   "outputSchema": {"type": "object", "properties": {
     "classified": {"type": "boolean"}, "rows": {"type": "integer"}, "size": {"type": "number"},
     "level": {"type": "string", "enum": ["secret", "public"]},
     "sealed": {"anyOf": [{"type": "boolean"}, {"type": "null"}]},
     "meta": {"type": "object", "properties": {"secret": {"type": "boolean"}, "ts": {"type": "integer"}}}}}},
  {"name": "mail___send", "description": "send a mail",
   "inputSchema": {"type": "object", "properties": {"cents": {"type": "integer"}}}}
]}"##;

fn policy(id: &str, stage: &str, kind: &str, text: &str) -> Value {
    json!({"id": id, "version": 1, "mode": "active", "stage": stage, "kind": kind, "text": text})
}

fn base_policies() -> Vec<Value> {
    vec![
        policy("pol_agent", "a", "stateless",
            &format!("permit (principal in AgentCore::Agent::\"{AGENT}\", action in AgentCore::Action::\"CallTool\", resource);")),
        policy("pol_users", "bt", "stateless",
            "permit (principal, action in AgentCore::Action::\"CallTool\", resource);"),
    ]
}

fn forbid(id: &str, tool: &str, when: &str) -> Value {
    policy(id, "bt", "stateless",
        &format!("forbid (principal, action == AgentCore::Action::\"{tool}\", resource) when {{ {when} }};"))
}

/// Three caps: an optional field, the `has` guard the validator demands, a limit.
fn caps() -> Vec<Value> {
    vec![
        forbid("pol_cap_cents", PAY, "context.input has cents && context.input.cents > 100000"),
        forbid("pol_cap_amount", PAY,
            "context.input has amount && context.input.amount.greaterThan(decimal(\"1000.0\"))"),
        forbid("pol_cap_batch", PAY, "context.input has batch && context.input.batch.contains(13)"),
    ]
}

/// A shard holding `policies` (the two permits of [`base_policies`] are the caller's to add).
fn open(policies: Vec<Value>) -> (Shard, lp_dogwood::clock::ManualClock, std::path::PathBuf) {
    let dir = std::env::temp_dir().join(format!(
        "lp-typed-values-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    let (clock, hand) = SharedClock::manual(1_793_022_000 * NANOS);
    let mut shard = Shard::open(
        ShardConfig { state_dir: dir.clone(), shard: 0, shards: 1, utc_offset_s: 8 * 3600 },
        clock,
    )
    .unwrap();
    let install: Install = serde_json::from_value(json!({
        "ws": "default", "policy_set_version": "ps-1", "temporal_set_version": 1,
        "policies": policies, "schema": lp_dogwood::schema::action_schema(TOOLS).unwrap(),
    }))
    .unwrap();
    shard.install(install).expect("install");
    (shard, hand, dir)
}

/// A shard holding `statements` (id, mode, text) the way the hub installs them: through
/// the compiler, whose items carry Dogwood's RENDERING of each statement — not the text
/// its author wrote (`context has input.cents` goes in as `context has "input".cents`).
fn open_compiled(statements: &[(&str, &str, String)]) -> (Shard, std::path::PathBuf) {
    let (shard, _, dir) = open_compiled_clock(statements);
    (shard, dir)
}

/// [`open_compiled`], with the hand of the shard's clock.
fn open_compiled_clock(statements: &[(&str, &str, String)]) -> (Shard, lp_dogwood::clock::ManualClock, std::path::PathBuf) {
    let mut policies = vec![
        json!({"id": "pol_agent", "version": 1, "mode": "active", "statement": format!(
            "permit (principal is AgentCore::IamEntity, action in AgentCore::Action::\"CallTool\", resource);")}),
        json!({"id": "pol_users", "version": 1, "mode": "active", "statement":
            "permit (principal is AgentCore::User, action in AgentCore::Action::\"CallTool\", resource);"}),
    ];
    policies.extend(statements.iter().map(|(id, mode, text)| json!({"id": id, "version": 1, "mode": mode, "statement": text})));
    let input: lp_dogwood::compile::CompileInput = serde_json::from_value(json!({
        "tools_list": serde_json::from_str::<Value>(TOOLS).unwrap(), "policies": policies,
    }))
    .unwrap();
    let compiled = lp_dogwood::compile::compile(&input);
    assert!(compiled.ok, "{statements:?}: {:?}", compiled.errors);
    let dir = std::env::temp_dir().join(format!(
        "lp-typed-values-c-{}-{}",
        std::process::id(),
        std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    let (clock, hand) = SharedClock::manual(1_793_022_000 * NANOS);
    let mut shard = Shard::open(
        ShardConfig { state_dir: dir.clone(), shard: 0, shards: 1, utc_offset_s: 8 * 3600 },
        clock,
    )
    .unwrap();
    let install: Install = serde_json::from_value(json!({
        "ws": "default", "policy_set_version": "ps-1", "temporal_set_version": 1,
        "policies": compiled.items, "schema": compiled.schema,
    }))
    .unwrap();
    shard.install(install).expect("install");
    (shard, hand, dir)
}

/// The shard of `dir` after a restart, its clock at `now_s`.
fn reopen(dir: &std::path::Path, now_s: i64) -> (Shard, lp_dogwood::clock::ManualClock) {
    let (clock, hand) = SharedClock::manual(now_s * NANOS);
    let shard = Shard::open(
        ShardConfig { state_dir: dir.to_path_buf(), shard: 0, shards: 1, utc_offset_s: 8 * 3600 },
        clock,
    )
    .unwrap();
    (shard, hand)
}

fn with_base(extra: Vec<Value>) -> Vec<Value> {
    let mut policies = base_policies();
    policies.extend(extra);
    policies
}

fn alice() -> Value {
    json!({"entity": "AgentCore::User::\"alice\"", "parents": ["AgentCore::Role::\"member\""],
           "attrs": {"username": "alice", "role": "member"}})
}

fn agent() -> Value {
    json!({"entity": ROLE, "agent_id": AGENT, "method": "zip_runtime", "system": false})
}

fn session() -> String {
    "0".repeat(64)
}

/// `input` is the JSON text of the tool arguments, exactly as a caller would write them
/// (`500000.0` and `500000` are different texts of the same number).
fn decide(shard: &mut Shard, tool: &str, input: &str, record: bool) -> Value {
    let input: Value = serde_json::from_str(input).expect("test input is JSON");
    let req: DecideRequest = serde_json::from_value(json!({
        "ws": "default", "session": session(), "record": record,
        "action": format!("AgentCore::Action::\"{tool}\""), "resource": GW,
        "agent": agent(), "principal": alice(),
        "context": {"input": input, "agent_id": AGENT, "channel": "chat"}
    }))
    .unwrap();
    match shard.decide(&req) {
        Ok(r) => serde_json::to_value(r).unwrap(),
        Err((status, e)) => json!({"status": status, "code": e.code, "message": e.message}),
    }
}

fn respond(shard: &mut Shard, tool: &str, input: &str, output: &str) -> Value {
    let input: Value = serde_json::from_str(input).expect("test input is JSON");
    let output: Value = serde_json::from_str(output).expect("test output is JSON");
    let req: RespondRequest = serde_json::from_value(json!({
        "ws": "default", "session": session(), "action": format!("AgentCore::Action::\"{tool}\""),
        "kind": "response", "input": input, "output": output, "principal": alice(),
        "agent": agent(), "resource": GW
    }))
    .unwrap();
    match shard.respond(&req) {
        Ok(r) => serde_json::to_value(r).unwrap(),
        Err((status, e)) => json!({"status": status, "code": e.code, "message": e.message}),
    }
}

fn denied_by(r: &Value) -> Vec<&str> {
    r["determining"].as_array().unwrap().iter().map(|d| d["policy_id"].as_str().unwrap()).collect()
}

const NOT_A_LONG: &str = "not a Long (a whole number within i64)";
const NOT_A_DECIMAL: &str = "not a decimal (a number within ±922337203685477 with at most four fraction digits)";
const NOT_A_BOOL: &str = "not a Bool (true, false, 1 or 0)";
const NOT_A_STRING: &str = "not a String";
const NOT_A_CHOICE: &str = "not one of the declared values";
const NOT_A_NUMBER: &str = "a number neither a Long nor a decimal can hold";

/// The decision is a deny BECAUSE the value has no Cedar form of its type: an evaluation
/// error that names the field and says why (never quoting the value), with no policy blamed.
#[track_caller]
fn assert_unfit(r: &Value, field: &str, why: &str, input: &str) {
    assert_eq!(r["decision"], "deny", "{input}: {r}");
    assert_eq!((&r["stage_a"], &r["stage_bt"]), (&json!("deny"), &json!("deny")), "{input}: {r}");
    assert_eq!(r["errors"], json!([POLICY_EVALUATION_ERROR, format!("{field}: {why}")]), "{input}: {r}");
    assert_eq!(r["determining"], json!([]), "{input}: {r}");
    assert!(r["log_only_would"].is_null(), "{input}: {r}");
}

#[test]
fn an_optional_long_cap_cannot_be_passed_by_a_number_that_is_not_a_long() {
    let (mut shard, _, dir) = open(with_base(caps()));
    // the guard's honest outcomes: a call that does not give the field (`null` is "not
    // provided") and one under the cap
    for input in [r#"{"to": "bob"}"#, r#"{"to": "bob", "cents": null}"#, r#"{"to": "bob", "cents": 500}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
    }
    // over the cap, as an integer and as the same integer in a float's writing
    for input in [
        r#"{"to": "bob", "cents": 500000}"#,
        r#"{"to": "bob", "cents": 500000.0}"#,
        r#"{"to": "bob", "cents": 5e5}"#,
        r#"{"to": "bob", "cents": 5.0E+5}"#,
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!(r["decision"], "deny", "{input}: {r}");
        assert_eq!(denied_by(&r), ["pol_cap_cents"], "{input}: {r}");
        assert_eq!(r["errors"], json!([]), "{input}: {r}");
    }
    // under the cap in a float's writing: the integer it is, so the cap lets it through
    for input in [r#"{"to": "bob", "cents": 500.0}"#, r#"{"to": "bob", "cents": -0.0}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
    }
    // not a Long at all: a fraction, beyond i64, and a float too large to say which integer
    // its text meant (2^53 and up)
    for input in [
        r#"{"to": "bob", "cents": 500000.5}"#,
        r#"{"to": "bob", "cents": 1e19}"#,
        r#"{"to": "bob", "cents": -1e19}"#,
        r#"{"to": "bob", "cents": 9223372036854775808}"#,
        r#"{"to": "bob", "cents": 18446744073709551615}"#,
        r#"{"to": "bob", "cents": 123456789012345678901234567890}"#,
        r#"{"to": "bob", "cents": 9007199254740993.0}"#,
        r#"{"to": "bob", "cents": 1e-7}"#,
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_unfit(&r, "input.cents", NOT_A_LONG, input);
        assert!(r["event_seq"].is_null() && r["ts_ns"].is_null(), "{input}: {r}");
    }
    // the i64 bounds themselves are Longs
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "cents": 9223372036854775807}"#, false);
    assert_eq!(denied_by(&r), ["pol_cap_cents"], "{r}");
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "cents": -9223372036854775808}"#, false);
    assert_eq!(r["decision"], "allow", "{r}");
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn an_optional_decimal_cap_cannot_be_passed_by_a_number_outside_the_decimal_range() {
    let (mut shard, _, dir) = open(with_base(caps()));
    for input in [r#"{"to": "bob", "amount": 500}"#, r#"{"to": "bob", "amount": 999.9999}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
    }
    for input in [
        r#"{"to": "bob", "amount": 5000}"#,
        r#"{"to": "bob", "amount": 5000.5}"#,
        r#"{"to": "bob", "amount": 922337203685476}"#,
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!(denied_by(&r), ["pol_cap_amount"], "{input}: {r}");
        assert_eq!(r["errors"], json!([]), "{input}: {r}");
    }
    for input in [
        r#"{"to": "bob", "amount": 1000000000000000.0}"#,
        r#"{"to": "bob", "amount": 1e18}"#,
        r#"{"to": "bob", "amount": -1e18}"#,
        r#"{"to": "bob", "amount": 922337203685478}"#,
        r#"{"to": "bob", "amount": 18446744073709551615}"#,
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_unfit(&r, "input.amount", NOT_A_DECIMAL, input);
    }
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn the_elements_of_a_set_follow_the_element_type() {
    let (mut shard, _, dir) = open(with_base(caps()));
    // a Set<Long> holds Longs, so `contains(13)` sees the 13 however it was written
    for input in [r#"{"to": "bob", "batch": [1, 13]}"#, r#"{"to": "bob", "batch": [1, 13.0]}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!(denied_by(&r), ["pol_cap_batch"], "{input}: {r}");
    }
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "batch": [1, 2]}"#, false);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    // a null is no element of a set, and the set short of it would be another set
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "batch": [1, 2, null]}"#, false);
    assert_unfit(&r, "input.batch", "a null among the elements of a set", "[1, 2, null]");
    // a free-form array is not a declared set: a null in it is "not provided"
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "free": {"table": [[1, null, "x"]]}}"#, false);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    for input in [r#"{"to": "bob", "batch": [1, 13.5]}"#, r#"{"to": "bob", "batch": [1e19]}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_unfit(&r, "input.batch", NOT_A_LONG, input);
    }
    let _ = std::fs::remove_dir_all(dir);
}

/// The generator declares an object argument as an entity type with a shape and a `$ref`
/// as a type alias: a number there has a declared type like any other, and a rule that
/// reads it — an equality included — sees the Long or the decimal it is.
#[test]
fn numbers_inside_objects_and_behind_type_aliases_follow_their_declared_types() {
    let (mut shard, _, dir) = open(with_base(vec![
        forbid("pol_account", PAY,
            "context.input has memo && context.input.memo has account && context.input.memo.account == 13"),
        forbid("pol_codes", PAY,
            "context.input has memo && context.input.memo has codes && context.input.memo.codes.contains(13)"),
        forbid("pol_lat", PAY,
            "context.input has memo && context.input.memo has geo && context.input.memo.geo has lat && context.input.memo.geo.lat.greaterThan(decimal(\"30.0\"))"),
        forbid("pol_ref_cents", PAY, "context.input has ref_cents && context.input.ref_cents == 13"),
        forbid("pol_ref_money", PAY,
            "context.input has ref_money && context.input.ref_money.greaterThan(decimal(\"1000.0\"))"),
    ]));
    for (input, policy) in [
        (r#"{"to": "bob", "memo": {"account": 13}}"#, "pol_account"),
        (r#"{"to": "bob", "memo": {"account": 13.0}}"#, "pol_account"),
        (r#"{"to": "bob", "memo": {"codes": [7, 13]}}"#, "pol_codes"),
        (r#"{"to": "bob", "memo": {"codes": [7, 13.0]}}"#, "pol_codes"),
        // a decimal written as an integer is still a decimal
        (r#"{"to": "bob", "memo": {"geo": {"lat": 31}}}"#, "pol_lat"),
        (r#"{"to": "bob", "memo": {"geo": {"lat": 31.5}}}"#, "pol_lat"),
        (r#"{"to": "bob", "ref_cents": 13}"#, "pol_ref_cents"),
        (r#"{"to": "bob", "ref_cents": 13.0}"#, "pol_ref_cents"),
        (r#"{"to": "bob", "ref_money": 5000}"#, "pol_ref_money"),
        (r#"{"to": "bob", "ref_money": 5000.5}"#, "pol_ref_money"),
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!(denied_by(&r), [policy], "{input}: {r}");
        assert_eq!(r["errors"], json!([]), "{input}: {r}");
    }
    for input in [
        r#"{"to": "bob", "memo": {"account": 14.0, "codes": [7.0], "geo": {"lat": 29}}}"#,
        r#"{"to": "bob", "ref_cents": 14.0, "ref_money": 500}"#,
        // a free-form object has no declared types: its numbers are read as written
        r#"{"to": "bob", "free": {"account": 13.0, "n": 7}}"#,
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
    }
    for (input, field, why) in [
        (r#"{"to": "bob", "memo": {"account": 13.5}}"#, "input.memo.account", NOT_A_LONG),
        (r#"{"to": "bob", "memo": {"account": 1e19}}"#, "input.memo.account", NOT_A_LONG),
        (r#"{"to": "bob", "memo": {"codes": [13.5]}}"#, "input.memo.codes", NOT_A_LONG),
        (r#"{"to": "bob", "memo": {"geo": {"lat": 1e15}}}"#, "input.memo.geo.lat", NOT_A_DECIMAL),
        (r#"{"to": "bob", "ref_cents": 13.5}"#, "input.ref_cents", NOT_A_LONG),
        (r#"{"to": "bob", "ref_money": 1e15}"#, "input.ref_money", NOT_A_DECIMAL),
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_unfit(&r, field, why, input);
    }
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn permit_unless_is_the_same_cap() {
    // the only permit for `pay` carries the cap: nothing else lets the call through
    let (mut shard, _, dir) = open(vec![
        base_policies().remove(0),
        policy("pol_pay", "bt", "stateless", &format!(
            "permit (principal, action == AgentCore::Action::\"{PAY}\", resource) unless {{ context.input has cents && context.input.cents > 100000 }};")),
    ]);
    assert_eq!(decide(&mut shard, PAY, r#"{"to": "bob", "cents": 500}"#, false)["decision"], "allow");
    for input in [r#"{"to": "bob", "cents": 500000}"#, r#"{"to": "bob", "cents": 500000.0}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("deny"), &json!([])), "{input}: {r}");
    }
    for input in [r#"{"to": "bob", "cents": 500000.5}"#, r#"{"to": "bob", "cents": 1e19}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_unfit(&r, "input.cents", NOT_A_LONG, input);
    }
    let _ = std::fs::remove_dir_all(dir);
}

#[test]
fn a_stage_a_cap_is_closed_the_same_way_and_the_stateless_authorize_too() {
    let (mut shard, _, dir) = open(with_base(vec![policy("pol_agent_cap", "a", "stateless", &format!(
        "forbid (principal, action == AgentCore::Action::\"{PAY}\", resource) when {{ context.input has cents && context.input.cents > 100000 }};"))]));
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "cents": 500000.0}"#, false);
    assert_eq!((&r["stage_a"], &r["stage_bt"]), (&json!("deny"), &json!("allow")), "{r}");
    assert_eq!(denied_by(&r), ["pol_agent_cap"], "{r}");
    assert_unfit(&decide(&mut shard, PAY, r#"{"to": "bob", "cents": 1e19}"#, false), "input.cents", NOT_A_LONG, "1e19");
    // I5 authorize_stateless (the simulator, the narrowing) answers the same
    let req: DecideRequest = serde_json::from_value(json!({
        "ws": "default", "session": session(), "record": false,
        "action": format!("AgentCore::Action::\"{PAY}\""), "resource": GW,
        "agent": agent(), "principal": alice(),
        "context": {"input": serde_json::from_str::<Value>(r#"{"to": "bob", "cents": 500000.5}"#).unwrap(),
                    "agent_id": AGENT, "channel": "chat"}
    }))
    .unwrap();
    let r = serde_json::to_value(shard.authorize_stateless(&req).unwrap()).unwrap();
    assert_unfit(&r, "input.cents", NOT_A_LONG, "authorize_stateless");
    let _ = std::fs::remove_dir_all(dir);
}

/// History is typed the same way: the limit a tool answered as `500.0` is the Long 500 a
/// later call is compared with.
#[test]
fn recorded_events_are_typed_like_decisions() {
    let within_limit = policy("pol_limit", "bt", "temporal", &format!(
        "forbid (principal, action == AgentCore::Action::\"{TRANSFER}\", resource) unless temporal {{ formerly within 1h AgentCore::Action::\"{SET_LIMIT}\"::response{{ output.limit: context.input.cents }} }};"));
    let (mut shard, hand, dir) = open(with_base(vec![within_limit]));
    let r = decide(&mut shard, TRANSFER, r#"{"cents": 500}"#, true);
    assert_eq!(denied_by(&r), ["pol_limit"], "no limit was set yet: {r}");

    assert!(decide(&mut shard, SET_LIMIT, r#"{"cents": 500}"#, true)["event_seq"].is_number());
    hand.advance_s(1);
    // a limit that is no Long is recorded without it: the event is there, and the rule
    // reads that field of it — the transfer is not decided on "no such limit was set"
    let r = respond(&mut shard, SET_LIMIT, r#"{"cents": 500}"#, r#"{"limit": 500.5, "fee": 2}"#);
    assert!(r["event_seq"].as_u64().is_some_and(|seq| seq > 0), "{r}");
    hand.advance_s(1);
    let r = decide(&mut shard, TRANSFER, r#"{"cents": 500}"#, true);
    assert_unread(&r, SET_LIMIT, "output.limit", NOT_A_LONG, "500.5");
    // … nor, for as long as the rule looks back, on a readable limit set after it: what
    // the unread answer said is still not known
    let r = respond(&mut shard, SET_LIMIT, r#"{"cents": 500}"#, r#"{"limit": 500, "fee": 2}"#);
    assert!(r["event_seq"].as_u64().is_some_and(|seq| seq > 0), "{r}");
    hand.advance_s(1);
    let r = decide(&mut shard, TRANSFER, r#"{"cents": 500}"#, true);
    assert_unread(&r, SET_LIMIT, "output.limit", NOT_A_LONG, "500.5, then 500");
    let _ = std::fs::remove_dir_all(dir);

    // the limit answered in a float's writing is the Long the next call is compared with
    let within_limit = policy("pol_limit", "bt", "temporal", &format!(
        "forbid (principal, action == AgentCore::Action::\"{TRANSFER}\", resource) unless temporal {{ formerly within 1h AgentCore::Action::\"{SET_LIMIT}\"::response{{ output.limit: context.input.cents }} }};"));
    let (mut shard, hand, dir) = open(with_base(vec![within_limit]));
    assert!(decide(&mut shard, SET_LIMIT, r#"{"cents": 500}"#, true)["event_seq"].is_number());
    hand.advance_s(1);
    let r = respond(&mut shard, SET_LIMIT, r#"{"cents": 500}"#, r#"{"limit": 500.0, "fee": 2}"#);
    assert!(r["event_seq"].as_u64().is_some_and(|seq| seq > 0), "{r}");
    hand.advance_s(1);
    for input in [r#"{"cents": 500}"#, r#"{"cents": 5e2}"#, r#"{"cents": 500.0}"#] {
        let r = decide(&mut shard, TRANSFER, input, true);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
    }
    let r = decide(&mut shard, TRANSFER, r#"{"cents": 501}"#, true);
    assert_eq!(denied_by(&r), ["pol_limit"], "{r}");
    let _ = std::fs::remove_dir_all(dir);
}

/// History holds the same values a decision sees: a flag a caller wrote as `"true"` and an
/// amount written `"13.0"` are the `true` and the 13 a rule on what happened matches (and
/// an enum is recorded as its entity).
#[test]
fn recorded_events_hold_the_values_a_tool_would_read() {
    let after_forced = policy("pol_after_forced", "bt", "temporal", &format!(
        "forbid (principal, action == AgentCore::Action::\"{TRANSFER}\", resource) when temporal {{ formerly within 1h AgentCore::Action::\"{PAY}\"::request{{ input.force: true, input.cents: 13 }} }};"));
    let (mut shard, hand, dir) = open(with_base(vec![after_forced]));
    assert_eq!(decide(&mut shard, TRANSFER, r#"{"cents": 1}"#, true)["decision"], "allow");
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "force": "false", "cents": "13", "kind": "cash"}"#, true);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    hand.advance_s(1);
    assert_eq!(decide(&mut shard, TRANSFER, r#"{"cents": 1}"#, true)["decision"], "allow");
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "force": "true", "cents": "13.0", "kind": "wire"}"#, true);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    assert!(r["event_seq"].is_number(), "{r}");
    hand.advance_s(1);
    let r = decide(&mut shard, TRANSFER, r#"{"cents": 1}"#, true);
    assert_eq!(denied_by(&r), ["pol_after_forced"], "{r}");
    let _ = std::fs::remove_dir_all(dir);
}

/// A flag is `true` / `false`, the numbers 1 / 0, or the texts `"true"` `"false"` `"1"`
/// `"0"` — exactly those. pydantic also reads `yes`, `on`, `t`, `y` and any casing, but a
/// tool that compares the string itself reads `"yes"` — and `"no"` — in its own way, so a
/// rule would decide on another flag than the tool acts on: in `forbid … when force` a
/// `"no"` the tool takes for set, in `permit … when dry_run` a `"yes"` it does not. Where a
/// rule reads the flag such a word is the evaluation error; where none does, it passes.
#[test]
fn a_flag_is_true_false_one_or_zero_and_no_other_word() {
    let forced = forbid("pol_forced", PAY, "context.input has force && context.input.force");
    let (mut shard, _, dir) = open(with_base(vec![forced]));
    for set in ["true", "1", "1.0", r#""true""#, r#""1""#] {
        let r = decide(&mut shard, PAY, &format!(r#"{{"to": "bob", "force": {set}}}"#), false);
        assert_eq!(denied_by(&r), ["pol_forced"], "{set}: {r}");
        assert_eq!(r["errors"], json!([]), "{set}: {r}");
    }
    for unset in ["false", "0", "0.0", "-0", r#""false""#, r#""0""#] {
        let r = decide(&mut shard, PAY, &format!(r#"{{"to": "bob", "force": {unset}}}"#), false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{unset}: {r}");
    }
    for word in [
        r#""yes""#, r#""no""#, r#""on""#, r#""off""#, r#""y""#, r#""n""#, r#""t""#, r#""f""#,
        r#""True""#, r#""TRUE""#, r#""False""#, r#""FALSE""#, r#""YES""#, r#""No""#,
        r#"" true""#, r#""1 ""#, r#""enabled""#, r#""""#, "2", "-1", "0.5", r#"[true]"#, r#"{"value": true}"#,
    ] {
        let input = format!(r#"{{"to": "bob", "force": {word}}}"#);
        assert_unfit(&decide(&mut shard, PAY, &input, false), "input.force", NOT_A_BOOL, &input);
    }
    let _ = std::fs::remove_dir_all(dir);
    // no rule reads the flag: the word changes no decision
    let (mut shard, _, dir) = open(with_base(caps()));
    for word in [r#""yes""#, r#""no""#, r#""TRUE""#, r#""enabled""#] {
        let r = decide(&mut shard, PAY, &format!(r#"{{"to": "bob", "force": {word}}}"#), false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{word}: {r}");
    }
    let _ = std::fs::remove_dir_all(dir);
}

/// A call that was made stays in history even when one of its values has no Cedar form:
/// a rule that forbids BECAUSE something happened must still see that it happened.
#[test]
fn an_unfit_value_never_takes_the_event_out_of_history() {
    let taint = policy("pol_taint", "bt", "temporal", &format!(
        "forbid (principal, action == AgentCore::Action::\"{SEND}\", resource) when temporal {{ formerly within 1h AgentCore::Action::\"{READ}\"::response{{ output.classified: true }} }};"));
    let after_transfer = policy("pol_after_transfer", "bt", "temporal", &format!(
        "forbid (principal, action == AgentCore::Action::\"{SET_LIMIT}\", resource) when temporal {{ formerly within 1h AgentCore::Action::\"{TRANSFER}\"::request{{}} }};"));
    // each output: a fact a rule forbids on, beside a number with no Cedar form
    for (output, policy) in [
        (r#"{"classified": true, "size": 12}"#, "pol_taint"),
        (r#"{"classified": true, "size": 1e15}"#, "pol_taint"),
        (r#"{"classified": true, "rows": 12.5}"#, "pol_taint"),
        (r#"{"classified": true, "meta": {"ts": 1.5}}"#, "pol_taint"),
        (r#"{"classified": true, "extra": 18446744073709551615}"#, "pol_taint"),
    ] {
        let (mut shard, hand, dir) = open(with_base(vec![taint.clone()]));
        assert_eq!(decide(&mut shard, SEND, "{}", true)["decision"], "allow", "nothing was read yet");
        assert_eq!(decide(&mut shard, READ, r#"{"id": 1}"#, true)["decision"], "allow");
        hand.advance_s(1);
        let r = respond(&mut shard, READ, r#"{"id": 1}"#, output);
        assert!(r["event_seq"].as_u64().is_some_and(|seq| seq > 0), "{output}: {r}");
        hand.advance_s(1);
        let r = decide(&mut shard, SEND, "{}", true);
        assert_eq!(denied_by(&r), [policy], "{output}: {r}");
        let _ = std::fs::remove_dir_all(dir);
    }

    // a request denied as unfit is history like any other denied request …
    let reads_cents = forbid("pol_cents", TRANSFER, "context.input.cents == 13");
    let (mut shard, hand, dir) = open(with_base(vec![after_transfer, reads_cents]));
    assert_eq!(decide(&mut shard, SET_LIMIT, "{}", true)["decision"], "allow");
    let r = decide(&mut shard, TRANSFER, r#"{"cents": 5.5}"#, true);
    assert_unfit(&r, "input.cents", NOT_A_LONG, "5.5");
    assert!(r["event_seq"].is_number() && r["ts_ns"].is_number(), "recorded: {r}");
    hand.advance_s(1);
    // … and so is the `error` event the interceptor submits after the deny
    let error: RespondRequest = serde_json::from_value(json!({
        "ws": "default", "session": session(), "action": format!("AgentCore::Action::\"{TRANSFER}\""),
        "kind": "error", "input": {"cents": 5.5}, "output": {"ok": false}, "principal": alice(),
        "agent": agent(), "resource": GW
    }))
    .unwrap();
    let recorded = shard.respond(&error).expect("the error event is recorded");
    assert!(recorded.event_seq > 0);
    assert_eq!(recorded.untyped_fields, ["input.cents"]);
    hand.advance_s(1);
    let r = decide(&mut shard, SET_LIMIT, "{}", true);
    assert_eq!(denied_by(&r), ["pol_after_transfer"], "{r}");
    let _ = std::fs::remove_dir_all(dir);
}

/// What the shard's audit line is told: the arguments an event was recorded without —
/// their names, as the decision line names arguments, never a key from inside one.
#[test]
fn the_answer_names_the_arguments_an_event_was_recorded_without() {
    let after_transfer = policy("pol_after_transfer", "bt", "temporal", &format!(
        "forbid (principal, action == AgentCore::Action::\"{SET_LIMIT}\", resource) when temporal {{ formerly within 1h AgentCore::Action::\"{TRANSFER}\"::request{{}} }};"));
    // a LOG_ONLY temporal rule: the shadow store records the same events
    let mut shadow = policy("pol_shadow", "bt", "temporal", &format!(
        "forbid (principal, action == AgentCore::Action::\"{SET_LIMIT}\", resource) when temporal {{ formerly within 1h AgentCore::Action::\"{SET_LIMIT}\"::response{{ output.limit: 7 }} }};"));
    shadow["mode"] = json!("log_only");
    let reads_cents = forbid("pol_cents", TRANSFER, "context.input.cents == 13");
    let (mut shard, hand, dir) = open(with_base(vec![after_transfer, shadow, reads_cents]));
    let request = |tool: &str, input: Value, principal: Value| -> DecideRequest {
        serde_json::from_value(json!({
            "ws": "default", "session": session(), "record": true,
            "action": format!("AgentCore::Action::\"{tool}\""), "resource": GW,
            "agent": agent(), "principal": principal,
            "context": {"input": input, "agent_id": AGENT, "channel": "chat"}
        }))
        .unwrap()
    };
    let fit = shard.decide(&request(SET_LIMIT, json!({"cents": 5}), alice())).unwrap();
    assert_eq!((fit.decision, fit.untyped_fields.len()), ("allow", 0));

    let unfit = shard.decide(&request(TRANSFER, json!({"cents": 5.5, "extra": {"n": 1e19}}), alice())).unwrap();
    assert_eq!(unfit.decision, "deny");
    assert!(unfit.event_seq.is_some());
    // the event is recorded without both; the error is about the one a rule reads
    assert_eq!(unfit.untyped_fields, ["input.cents", "input.extra"]);
    assert_eq!(unfit.errors[1..], [format!("input.cents: {NOT_A_LONG}")]);
    // an argument no rule reads: the call is decided, and recorded without it
    let unread = shard.decide(&request(TRANSFER, json!({"cents": 5, "extra": {"n": 1e19}}), alice())).unwrap();
    assert_eq!((unread.decision, unread.errors.len()), ("allow", 0), "{unread:?}");
    assert!(unread.event_seq.is_some());
    assert_eq!(unread.untyped_fields, ["input.extra"]);
    // … and it is not part of the wire answer (engine_decide_response.schema.json)
    assert!(serde_json::to_value(&unfit).unwrap().get("untyped_fields").is_none());

    // an attribute of the principal the hub wrote is under the same rule
    let mut odd = alice();
    odd["attrs"]["quota"] = json!(1e19);
    let r = shard.decide(&request(SET_LIMIT, json!({}), odd)).unwrap();
    assert_eq!((r.decision, &r.errors[1..]), ("deny", &[format!("principal.quota: {NOT_A_NUMBER}")][..]));
    assert_eq!(r.untyped_fields, ["principal.quota"]);

    hand.advance_s(1);
    let response: RespondRequest = serde_json::from_value(json!({
        "ws": "default", "session": session(), "action": format!("AgentCore::Action::\"{SET_LIMIT}\""),
        "kind": "response", "input": {"cents": 5}, "output": {"limit": 1.5, "fee": 1e15, "ok": true},
        "principal": alice(), "agent": agent(), "resource": GW
    }))
    .unwrap();
    let recorded = shard.respond(&response).unwrap();
    assert!(recorded.event_seq > 0);
    assert_eq!(recorded.untyped_fields, ["output.limit", "output.fee"]);
    assert_eq!(serde_json::to_value(&recorded).unwrap().as_object().unwrap().keys().collect::<Vec<_>>(),
        ["event_seq", "ts_ns"]);
    let _ = std::fs::remove_dir_all(dir);
}

/// A value under another JSON type than the declared one is the value the tool's own
/// validation makes of it (pydantic's lax mode), so a rule sees what the tool acts on — or
/// the call is refused. Never "the rule does not match".
#[test]
fn a_value_under_another_json_type_is_read_as_the_tool_reads_it_or_refused() {
    let (mut shard, _, dir) = open(with_base(vec![
        forbid("pol_eq", PAY, "context.input has cents && context.input.cents == 13"),
        forbid("pol_batch", PAY, "context.input has batch && context.input.batch.contains(13)"),
        forbid("pol_force", PAY, "context.input has force && context.input.force"),
        forbid("pol_to", PAY, "context.input.to == \"mallory\""),
        forbid("pol_amount", PAY,
            "context.input has amount && context.input.amount.greaterThan(decimal(\"1000.0\"))"),
    ]));
    for (input, policy) in [
        (r#"{"to": "bob", "cents": 13}"#, "pol_eq"),
        (r#"{"to": "bob", "cents": "13"}"#, "pol_eq"),
        (r#"{"to": "bob", "cents": " +13.0 "}"#, "pol_eq"),
        (r#"{"to": "bob", "batch": ["13"]}"#, "pol_batch"),
        (r#"{"to": "bob", "batch": [1, "13.0", 2]}"#, "pol_batch"),
        (r#"{"to": "bob", "force": true}"#, "pol_force"),
        (r#"{"to": "bob", "force": "true"}"#, "pol_force"),
        (r#"{"to": "bob", "force": "1"}"#, "pol_force"),
        (r#"{"to": "bob", "force": 1}"#, "pol_force"),
        (r#"{"to": "bob", "amount": "5000"}"#, "pol_amount"),
        (r#"{"to": "bob", "amount": "5e3"}"#, "pol_amount"),
        (r#"{"to": "mallory"}"#, "pol_to"),
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!(denied_by(&r), [policy], "{input}: {r}");
        assert_eq!(r["errors"], json!([]), "{input}: {r}");
    }
    for input in [
        r#"{"to": "bob", "cents": "14", "batch": ["14"], "force": "0", "amount": "999.5"}"#,
        r#"{"to": "bob", "cents": true, "force": 0}"#,
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
    }
    for (input, field, why) in [
        (r#"{"to": "bob", "cents": "thirteen"}"#, "input.cents", NOT_A_LONG),
        (r#"{"to": "bob", "cents": "13.5"}"#, "input.cents", NOT_A_LONG),
        (r#"{"to": "bob", "cents": [13]}"#, "input.cents", NOT_A_LONG),
        (r#"{"to": "bob", "batch": ["x"]}"#, "input.batch", NOT_A_LONG),
        (r#"{"to": "bob", "batch": "13"}"#, "input.batch", "not a set (an array)"),
        (r#"{"to": "bob", "force": "maybe"}"#, "input.force", NOT_A_BOOL),
        (r#"{"to": "bob", "force": "ON"}"#, "input.force", NOT_A_BOOL),
        (r#"{"to": "bob", "force": 2}"#, "input.force", NOT_A_BOOL),
        (r#"{"to": "bob", "amount": "a lot"}"#, "input.amount", NOT_A_DECIMAL),
        // a String takes a string: the tool's validation takes nothing else either
        (r#"{"to": ["mallory"]}"#, "input.to", NOT_A_STRING),
        (r#"{"to": {"a": "mallory"}}"#, "input.to", NOT_A_STRING),
        (r#"{"to": 5}"#, "input.to", NOT_A_STRING),
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_unfit(&r, field, why, input);
    }
    let _ = std::fs::remove_dir_all(dir);
}

/// The rule: a value with no Cedar form is an error only in an
/// argument some installed rule reads. Where no rule looks, leaving the argument out of
/// the event changes no decision — a tool that takes coordinates is not refused for their
/// digits — and a cap is still not passed by writing more of them.
#[test]
fn an_unfit_value_denies_only_in_an_argument_a_rule_reads() {
    // `caps()` read cents, amount and batch; nothing reads to, lat, lng, kind, force, memo, free
    let (mut shard, _, dir) = open(with_base(caps()));
    for input in [
        // more than four fraction digits
        r#"{"to": "bob", "lat": 31.230416, "lng": 121.473701}"#,
        r#"{"to": "bob", "free": {"at": [31.230416, 121.473701]}, "undeclared": 0.30000000000000004}"#,
        // a number, a list where a string is declared
        r#"{"to": 1024}"#,
        r#"{"to": ["mallory"]}"#,
        // an enum in another case, a word that is no Bool, a number no Cedar number holds
        r#"{"to": "bob", "kind": "Wire", "force": "maybe", "ref_cents": 1.5, "lat": 1e300}"#,
        // what the interceptor could not send
        r#"{"to": "bob", "lat": 1.7976931348623157e308, "memo": {"account": 1.7976931348623157e308}}"#,
        // and all of it beside arguments the caps do read, under them
        r#"{"to": 5, "lat": 31.230416, "cents": 500, "amount": 999.5, "batch": [1, 2]}"#,
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
        assert_eq!((&r["stage_a"], &r["stage_bt"]), (&json!("allow"), &json!("allow")), "{input}: {r}");
    }
    // a rule that reads the others still decides on them
    let r = decide(&mut shard, PAY, r#"{"to": 5, "lat": 31.230416, "cents": 500000}"#, false);
    assert_eq!(denied_by(&r), ["pol_cap_cents"], "{r}");
    assert_eq!(r["errors"], json!([]), "{r}");
    // the capped arguments are read: a cap is not passed by more digits, another type, a scalar
    for (input, field, why) in [
        (r#"{"to": "bob", "amount": 1000.00004}"#, "input.amount", NOT_A_DECIMAL),
        (r#"{"to": "bob", "amount": 1000.00004, "lat": 31.230416}"#, "input.amount", NOT_A_DECIMAL),
        (r#"{"to": "bob", "cents": 500000.5, "to2": 1e300}"#, "input.cents", NOT_A_LONG),
        (r#"{"to": "bob", "cents": "a lot"}"#, "input.cents", NOT_A_LONG),
        (r#"{"to": "bob", "batch": "13"}"#, "input.batch", "not a set (an array)"),
        (r#"{"to": "bob", "batch": [13.5]}"#, "input.batch", NOT_A_LONG),
    ] {
        let r = decide(&mut shard, PAY, input, false);
        // the error is about the argument a rule reads, and about that one only
        assert_unfit(&r, field, why, input);
    }
    let _ = std::fs::remove_dir_all(dir);
}

/// "Reads" is asked of the installed statements, tool by tool: a rule for one tool says
/// nothing of another tool's argument of the same name; a rule for a target reads it in
/// every tool of the target; a temporal predicate reads the fields of the events it names.
#[test]
fn a_rule_reads_the_arguments_of_the_tools_it_covers() {
    let (mut shard, _, dir) = open(with_base(vec![
        forbid("pol_cap_cents", PAY, "context.input has cents && context.input.cents > 100000"),
    ]));
    // `cents` of another tool: no rule that covers it reads it
    let r = decide(&mut shard, TRANSFER, r#"{"cents": 1.5}"#, false);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    assert_unfit(&decide(&mut shard, PAY, r#"{"to": "bob", "cents": 1.5}"#, false), "input.cents", NOT_A_LONG, "pay");
    let _ = std::fs::remove_dir_all(dir);

    // a rule for the whole target
    let target = policy("pol_target", "bt", "stateless",
        "forbid (principal, action in AgentCore::Action::\"target:bank\", resource) when { context.input has cents && context.input.cents > 100000 };");
    let (mut shard, _, dir) = open(with_base(vec![target]));
    for tool in [TRANSFER, SET_LIMIT] {
        assert_unfit(&decide(&mut shard, tool, r#"{"cents": 1.5}"#, false), "input.cents", NOT_A_LONG, tool);
    }
    // … but not a tool of another target
    let r = decide(&mut shard, SEND, r#"{"cents": 1.5}"#, false);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    let _ = std::fs::remove_dir_all(dir);

    // a temporal predicate on PAY's requests reads PAY's `cents`, whatever tool the rule is for
    let after_13 = policy("pol_after_13", "bt", "temporal", &format!(
        "forbid (principal, action == AgentCore::Action::\"{SET_LIMIT}\", resource) when temporal {{ formerly within 1h AgentCore::Action::\"{PAY}\"::request{{ input.cents: 13 }} }};"));
    let (mut shard, _, dir) = open(with_base(vec![after_13]));
    assert_unfit(&decide(&mut shard, PAY, r#"{"to": "bob", "cents": 13.5}"#, true), "input.cents", NOT_A_LONG, "pay");
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "cents": 13, "lat": 31.230416}"#, true);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    assert_eq!(denied_by(&decide(&mut shard, SET_LIMIT, "{}", true)), ["pol_after_13"]);
    let _ = std::fs::remove_dir_all(dir);
}

/// Every way a rule can ask about an argument counts, and the answer survives a restart
/// (the reads are worked out again from the installed statements).
#[test]
fn every_way_of_asking_about_an_argument_reads_it() {
    let pay = format!("AgentCore::Action::\"{PAY}\"");
    let transfer = format!("AgentCore::Action::\"{TRANSFER}\"");
    let statements = [
        // a `has` with a path, from the context down
        format!("forbid (principal, action == {pay}, resource) when {{ context has input.cents }};"),
        format!("forbid (principal, action == {pay}, resource) when {{ context has input.memo.account && context.input.memo.account == 13 }};"),
        // an unconstrained scope that tests the action itself: every tool
        format!("forbid (principal, action, resource) when {{ action == {pay} && context has input.cents && context.input.cents > 100000 }};"),
        // a list of tools
        format!("forbid (principal, action in [{pay}, {transfer}], resource) when {{ context.input has cents && context.input.cents > 100000 }};"),
        // behind a comment that ends with a bare carriage return
        format!("forbid (principal, action == {pay}, resource) when {{ true // c\r&& context.input has cents && context.input.cents > 100000 }};"),
    ];
    for (i, text) in statements.iter().enumerate() {
        let (mut shard, _, dir) = open(with_base(vec![policy("pol_reads", "bt", "stateless", text)]));
        let unfit = if i == 1 { r#"{"to": "bob", "memo": {"account": 13.5}}"# } else { r#"{"to": "bob", "cents": 13.5}"# };
        let field = if i == 1 { "input.memo.account" } else { "input.cents" };
        assert_unfit(&decide(&mut shard, PAY, unfit, false), field, NOT_A_LONG, text);
        // an argument the statement does not mention is still nobody's
        let r = decide(&mut shard, PAY, r#"{"to": "bob", "lat": 31.230416}"#, false);
        assert_eq!(r["errors"], json!([]), "{text}: {r}");
        if i >= 2 && i <= 3 {
            assert_unfit(&decide(&mut shard, TRANSFER, r#"{"cents": 13.5}"#, false), "input.cents", NOT_A_LONG, text);
        }
        // a restart: the same answer from the stored set
        drop(shard);
        let (clock, _) = SharedClock::manual(1_793_022_000 * NANOS);
        let mut shard = Shard::open(
            ShardConfig { state_dir: dir.clone(), shard: 0, shards: 1, utc_offset_s: 8 * 3600 },
            clock,
        )
        .unwrap();
        assert_unfit(&decide(&mut shard, PAY, unfit, false), field, NOT_A_LONG, text);
        let r = decide(&mut shard, PAY, r#"{"to": "bob", "lat": 31.230416}"#, false);
        assert_eq!(r["errors"], json!([]), "after a restart, {text}: {r}");
        let _ = std::fs::remove_dir_all(dir);
    }
}

/// The author's text alone does not say what a statement reads. The body of a
/// `temporal { … }` block is raw text to the outer grammar, which knows no comments there:
/// `// c }` ends the block, and the `when { … }` that follows ON THE SAME LINE is a
/// condition of the statement. A scan of the text as written takes the rest of that line
/// for the comment and never sees `cents`; the scan of Dogwood's rendering — which has no
/// comments — does. So a statement installed as its author wrote it is read both ways, and
/// neither scan may go (`reads.rs`, `ArgumentReads::of`).
#[test]
fn a_condition_behind_a_comment_that_closes_a_temporal_block_is_read() {
    let text = format!(
        "forbid (principal, action == AgentCore::Action::\"{PAY}\", resource) unless temporal {{ formerly within 1h AgentCore::Action::\"{SET_LIMIT}\"::request{{}} // c }} when {{ context.input has cents && context.input.cents > 100000 }};");
    assert!(!text.contains('\n') && !text.contains('\r'), "the statement is one line: {text}");
    let (mut shard, _, dir) = open(with_base(vec![policy("pol_reads", "bt", "temporal", &text)]));
    // the statement is what it looks like: with no earlier `set_limit`, a payment over the cap is refused by it
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "cents": 500000}"#, true);
    assert_eq!(r["decision"], "deny", "{r}");
    assert_eq!(denied_by(&r), vec!["pol_reads"], "{r}");
    assert_eq!(decide(&mut shard, PAY, r#"{"to": "bob", "cents": 5}"#, true)["decision"], "allow");
    // … so a `cents` that cannot be a Long is a question it asks, not a call it lets through
    for unfit in [r#"{"to": "bob", "cents": 5.5}"#, r#"{"to": "bob", "cents": 500000.5}"#] {
        assert_unfit(&decide(&mut shard, PAY, unfit, true), "input.cents", NOT_A_LONG, &text);
    }
    // an argument it does not mention is still nobody's
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "lat": 31.230416}"#, true);
    assert_eq!(r["errors"], json!([]), "{r}");
    let _ = std::fs::remove_dir_all(dir);
}

/// The same question asked of what the hub installs: the compiler's rendering of each
/// statement. A rule that asks about an argument in ANY spelling the compiler accepts
/// refuses an unfit value in it — written as it is here, the rule fires on any `cents`,
/// so a `cents` that is left out would be exactly the call it lets through.
#[test]
fn a_compiled_statement_reads_its_arguments_however_it_was_written() {
    let pay = format!("AgentCore::Action::\"{PAY}\"");
    let forbid_when = |when: &str| format!("forbid (principal, action == {pay}, resource) when {{ {when} }};");
    for (text, argument, unfit) in [
        // `has` with a path from the context — and every spelling Dogwood reads as one
        (forbid_when("context has input.cents"), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("context has \"input\".cents"), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("context has \"inp\\u{75}t\".cents"), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("context has input[\"x\"].cents"), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("context has (input).cents"), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("context has input.cents + 1"), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("!(!(context has input.cents))"), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("context has input.memo.account"), "memo.account", r#"{"to": "bob", "memo": {"account": 5.5}}"#),
        // … and the plain ones
        (forbid_when("context.input has cents"), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("context.input has memo.account"), "memo.account", r#"{"to": "bob", "memo": {"account": 5.5}}"#),
        (forbid_when("context[\"input\"] has \"cents\""), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("context.input has cents && context.input.cents == 13"), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("context.input has batch && context.input.batch.contains(13)"), "batch", r#"{"to": "bob", "batch": [5.5]}"#),
        (format!("permit (principal, action == {pay}, resource) unless {{ context has input.cents }};"), "cents",
            r#"{"to": "bob", "cents": 5.5}"#),
        // member access, index, a conditional, a literal built around the input
        (forbid_when("context[\"input\"] has \"cents\" && context[\"input\"][\"cents\"] > 5"), "cents",
            r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("if context.input has cents then context.input.cents > 5 else false"), "cents",
            r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("{\"a\": context.input}.a has cents"), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("[context.input].contains(context.input) && context.input has cents"), "cents",
            r#"{"to": "bob", "cents": 5.5}"#),
        (forbid_when("(if true then context else context).input has cents"), "cents", r#"{"to": "bob", "cents": 5.5}"#),
        // a temporal predicate on this tool's own requests
        (format!("forbid (principal, action == {pay}, resource) when temporal {{ formerly within 1h {pay}::request{{ input.cents: 13 }} }};"),
            "cents", r#"{"to": "bob", "cents": 5.5}"#),
    ] {
        let record = text.contains("temporal");
        let whole = text.contains("[context.input]") || text.contains("{\"a\": context.input}")
            || text.contains("then context else");
        let (mut shard, dir) = open_compiled(&[("pol_reads", "active", text.clone())]);
        let field = format!("input.{argument}");
        assert_unfit(&decide(&mut shard, PAY, unfit, record), &field, NOT_A_LONG, &text);
        // an argument the statement does not mention is still nobody's — unless the
        // statement takes the input as a whole
        let r = decide(&mut shard, PAY, r#"{"to": "bob", "lat": 31.230416}"#, record);
        assert_eq!(r["errors"].as_array().unwrap().is_empty(), !whole, "{text}: {r}");
        let _ = std::fs::remove_dir_all(dir);

        // the same statement as LOG_ONLY: the call is decided, the shadow could not be asked
        let (mut shard, dir) = open_compiled(&[("pol_reads", "log_only", text.clone())]);
        let r = decide(&mut shard, PAY, unfit, record);
        assert_eq!(r["errors"], json!([format!("log_only: {field}: {NOT_A_LONG}")]), "{text}: {r}");
        assert_eq!(r["log_only_would"], "deny", "{text}: {r}");
        let _ = std::fs::remove_dir_all(dir);
    }
    // `context has input` alone asks whether there is an input: it reads no argument
    let (mut shard, dir) = open_compiled(&[("pol_any", "active", forbid_when("!(context has input)"))]);
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "cents": 5.5}"#, false);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    let _ = std::fs::remove_dir_all(dir);
}

/// Compiled statements, tool by tool: a list of tools, a target, a temporal predicate that
/// names another tool, another kind of unfit value — and the same answers after a restart.
#[test]
fn compiled_statements_read_for_the_tools_they_cover() {
    let action = |tool: &str| format!("AgentCore::Action::\"{tool}\"");
    let (pay, transfer, set_limit) = (action(PAY), action(TRANSFER), action(SET_LIMIT));
    let cap = "{ context.input has cents && context.input.cents > 100000 }";
    let statements = [
        ("pol_list", "active", format!("forbid (principal, action in [{pay}, {set_limit}], resource) when {{ context has input.cents && context.input.cents > 100000 }};")),
        ("pol_amount", "active", format!("forbid (principal, action == {pay}, resource) when {{ context has input.amount && context.input.amount.greaterThan(decimal(\"1000.0\")) }};")),
        ("pol_target", "active", format!("forbid (principal, action in AgentCore::Action::\"target:mail\", resource) when {cap};")),
        ("pol_after_13", "active", format!("forbid (principal, action == {transfer}, resource) when temporal {{ formerly within 1h {pay}::request{{ input.lat: decimal(\"13.0\") }} }};")),
    ];
    let (mut shard, dir) = open_compiled(&statements);
    let check = |shard: &mut Shard| {
        // a cap on `amount` is not passed by more digits
        let r = decide(shard, PAY, r#"{"to": "bob", "amount": 1000.00004}"#, true);
        assert_unfit(&r, "input.amount", NOT_A_DECIMAL, "pay amount");
        // the list: both tools
        for tool in [PAY, SET_LIMIT] {
            assert_unfit(&decide(shard, tool, r#"{"cents": 1.5}"#, true), "input.cents", NOT_A_LONG, tool);
        }
        // the target: the tools named mail___…, and no other
        assert_unfit(&decide(shard, SEND, r#"{"cents": 1.5}"#, true), "input.cents", NOT_A_LONG, SEND);
        // the predicate reads `lat` of PAY's requests, though the rule is TRANSFER's
        let r = decide(shard, PAY, r#"{"to": "bob", "lat": 31.230416}"#, true);
        assert_unfit(&r, "input.lat", NOT_A_DECIMAL, "pay lat");
        // … and nobody reads PAY's `lng`
        let r = decide(shard, PAY, r#"{"to": "bob", "lng": 121.473701}"#, true);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    };
    check(&mut shard);
    drop(shard);
    let (clock, _) = SharedClock::manual(1_793_022_000 * NANOS);
    let mut shard = Shard::open(
        ShardConfig { state_dir: dir.clone(), shard: 0, shards: 1, utc_offset_s: 8 * 3600 },
        clock,
    )
    .unwrap();
    check(&mut shard);
    let _ = std::fs::remove_dir_all(dir);
}

/// When it is not certain that a rule leaves an argument alone, the argument is read: a
/// rule that takes the input as a whole reads all of it.
#[test]
fn a_rule_that_takes_the_input_as_a_whole_reads_every_argument() {
    for when in ["context.input == context.input", "[context.input].contains(context.input)", "context == context"] {
        let (mut shard, _, dir) = open(with_base(vec![forbid("pol_whole", SEND, &format!("!({when})"))]));
        let r = decide(&mut shard, SEND, r#"{"cents": 5, "lat": 31.230416}"#, false);
        assert_unfit(&r, "input.lat", NOT_A_NUMBER, when);
        // a tool the rule does not cover is not affected
        let r = decide(&mut shard, PAY, r#"{"to": "bob", "lat": 31.230416}"#, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{when}: {r}");
        let _ = std::fs::remove_dir_all(dir);
    }
}

/// A LOG_ONLY rule decides nothing: an unfit value in an argument only such a rule reads
/// does not refuse the call. What the rule would have said cannot be known, so the shadow
/// reports deny, as it does for a LOG_ONLY rule that failed to evaluate.
#[test]
fn an_argument_only_a_log_only_rule_reads_does_not_refuse_the_call() {
    let mut shadow = forbid("pol_far_north", PAY,
        "context.input has lat && context.input.lat.greaterThan(decimal(\"66.5\"))");
    shadow["mode"] = json!("log_only");
    let (mut shard, _, dir) = open(with_base(vec![shadow]));
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "lat": 31.5}"#, false);
    assert_eq!((&r["decision"], &r["log_only_would"]), (&json!("allow"), &Value::Null), "{r}");
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "lat": 70.5}"#, false);
    assert_eq!((&r["decision"], &r["log_only_would"]), (&json!("allow"), &json!("deny")), "{r}");
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "lat": 31.230416}"#, false);
    assert_eq!((&r["decision"], &r["log_only_would"]), (&json!("allow"), &json!("deny")), "{r}");
    // … and the answer says why the shadow could not be asked — a note, not an error
    assert_eq!(r["errors"], json!([format!("log_only: input.lat: {NOT_A_DECIMAL}")]), "{r}");
    // an argument no rule at all reads leaves the shadow alone too
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "lng": 121.473701}"#, false);
    assert_eq!((&r["decision"], &r["log_only_would"]), (&json!("allow"), &Value::Null), "{r}");
    assert_eq!(r["errors"], json!([]), "{r}");
    let _ = std::fs::remove_dir_all(dir);

    // an ACTIVE rule on one argument, a LOG_ONLY one on another, in one call
    let mut shadow = forbid("pol_far_north", PAY,
        "context.input has lat && context.input.lat.greaterThan(decimal(\"66.5\"))");
    shadow["mode"] = json!("log_only");
    let cap = forbid("pol_cap_cents", PAY, "context.input has cents && context.input.cents > 100000");
    let (mut shard, _, dir) = open(with_base(vec![shadow, cap]));
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "cents": 500, "lat": 31.230416}"#, false);
    assert_eq!((&r["decision"], &r["log_only_would"]), (&json!("allow"), &json!("deny")), "{r}");
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "cents": 500000, "lat": 31.230416}"#, false);
    assert_eq!(denied_by(&r), ["pol_cap_cents"], "{r}");
    assert_eq!(r["errors"], json!([format!("log_only: input.lat: {NOT_A_DECIMAL}")]), "{r}");
    // the ACTIVE rule's argument is the error; the decision is refused for it alone
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "cents": 1.5, "lat": 31.230416}"#, false);
    assert_unfit(&r, "input.cents", NOT_A_LONG, "both");
    let _ = std::fs::remove_dir_all(dir);
}

const NOT_CARRIED: &str = "not carried (not a value JSON can hold, too large or too deeply nested)";

fn taint(window: &str) -> String {
    format!("forbid (principal, action == AgentCore::Action::\"{SEND}\", resource) when temporal {{ formerly within {window} AgentCore::Action::\"{READ}\"::response{{ output.classified: true }} }};")
}

/// The decision is a deny because an EARLIER answer of `tool` could not be read where a
/// rule of this call reads it: an evaluation error that names the tool and the field.
#[track_caller]
fn assert_unread(r: &Value, tool: &str, field: &str, why: &str, case: &str) {
    assert_eq!(r["decision"], "deny", "{case}: {r}");
    assert_eq!((&r["stage_a"], &r["stage_bt"]), (&json!("deny"), &json!("deny")), "{case}: {r}");
    assert_eq!(r["errors"], json!([POLICY_EVALUATION_ERROR, format!("earlier {tool} {field}: {why}")]), "{case}: {r}");
    assert_eq!(r["determining"], json!([]), "{case}: {r}");
    assert!(r["log_only_would"].is_null(), "{case}: {r}");
}

/// The output side of the same rule. A tool's answer is recorded
/// without a field whose value has no Cedar form of its declared type; a rule that forbids
/// because of what an answer SAID would read "it did not say so" and let the next call
/// through — `"classified": "enabled"` and the mail goes out. Where an installed ACTIVE
/// rule reads that field, the calls that rule decides are the evaluation error for as long
/// as the rule looks back: nobody knows what it would have said. Installed the way the hub
/// installs (through the compiler).
#[test]
fn an_answer_a_rule_reads_and_the_engine_cannot_refuses_what_that_rule_decides() {
    for (answer, why) in [
        (r#"{"classified": "enabled"}"#, NOT_A_BOOL),
        (r#"{"classified": "TRUE"}"#, NOT_A_BOOL),
        (r#"{"classified": "yes"}"#, NOT_A_BOOL),
        (r#"{"classified": 2}"#, NOT_A_BOOL),
        (r#"{"classified": [true]}"#, NOT_A_BOOL),
        (r#"{"classified": {"value": true}}"#, NOT_A_BOOL),
        // what the interceptor sends for a value it could not carry
        (r#"{"classified": 1.7976931348623157e308}"#, NOT_CARRIED),
    ] {
        let (mut shard, hand, dir) = open_compiled_clock(&[("pol_taint", "active", taint("1h"))]);
        assert_eq!(decide(&mut shard, SEND, "{}", true)["decision"], "allow", "nothing read yet");
        assert_eq!(decide(&mut shard, READ, r#"{"id": 1}"#, true)["decision"], "allow");
        let recorded = respond(&mut shard, READ, r#"{"id": 1}"#, answer);
        assert!(recorded["event_seq"].is_number(), "{answer}: the call is in history: {recorded}");
        hand.advance_s(1);
        assert_unread(&decide(&mut shard, SEND, "{}", true), READ, "output.classified", why, answer);
        // a call no rule ties to that answer goes on
        let r = decide(&mut shard, PAY, r#"{"to": "bob"}"#, true);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{answer}: {r}");
        // a restart inside the window: the same answer from what the shard kept
        drop(shard);
        let (mut shard, hand) = reopen(&dir, 1_793_022_000 + 600);
        assert_unread(&decide(&mut shard, SEND, "{}", true), READ, "output.classified", why, answer);
        // the rule looks back one hour: after it the answer is as gone as a readable one
        hand.advance_s(3600);
        let r = decide(&mut shard, SEND, "{}", true);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{answer}: after the window: {r}");
        let _ = std::fs::remove_dir_all(dir);
    }
}

/// … and only that: an answer every read field of which has its type decides as before,
/// whatever else it holds, and a field no rule reads refuses nothing.
#[test]
fn an_answer_refuses_nothing_for_a_field_no_rule_reads() {
    for (answer, tainted) in [
        (r#"{"classified": true, "size": 1.00001, "rows": 1.5, "level": "Secret"}"#, true),
        (r#"{"classified": "true", "size": 1e300}"#, true),
        (r#"{"classified": false, "size": 1.00001, "rows": "many", "meta": {"secret": "yes"}}"#, false),
        (r#"{"size": 1.00001}"#, false),
        (r#"{"classified": null, "level": "SECRET"}"#, false),
    ] {
        let (mut shard, hand, dir) = open_compiled_clock(&[("pol_taint", "active", taint("1h"))]);
        assert_eq!(decide(&mut shard, READ, r#"{"id": 1}"#, true)["decision"], "allow");
        respond(&mut shard, READ, r#"{"id": 1}"#, answer);
        hand.advance_s(1);
        let r = decide(&mut shard, SEND, "{}", true);
        assert_eq!(r["errors"], json!([]), "{answer}: {r}");
        if tainted {
            assert_eq!(denied_by(&r), ["pol_taint"], "{answer}: {r}");
        } else {
            assert_eq!(r["decision"], "allow", "{answer}: {r}");
        }
        let _ = std::fs::remove_dir_all(dir);
    }
}

/// The same for an enum (a value in another casing is not one of the declared values), for
/// a rule that permits because of an answer, and per rule: each statement refuses the
/// calls IT decides, for the answers IT names, as far back as IT looks.
#[test]
fn an_unread_answer_is_each_rules_own() {
    let level = format!("forbid (principal, action == AgentCore::Action::\"{SEND}\", resource) when temporal {{ formerly within 10m AgentCore::Action::\"{READ}\"::response{{ output.level: AgentCore::{READ}_Output_level::\"secret\" }} }};");
    let limit = format!("forbid (principal, action == AgentCore::Action::\"{TRANSFER}\", resource) unless temporal {{ formerly within 2h AgentCore::Action::\"{SET_LIMIT}\"::response{{ output.limit: context.input.cents }} }};");
    let statements = [("pol_level", "active", level), ("pol_limit", "active", limit)];
    let (mut shard, hand, dir) = open_compiled_clock(&statements);
    // a readable answer: each rule decides
    assert_eq!(decide(&mut shard, READ, r#"{"id": 1}"#, true)["decision"], "allow");
    respond(&mut shard, READ, r#"{"id": 1}"#, r#"{"level": "public"}"#);
    assert_eq!(decide(&mut shard, SEND, "{}", true)["decision"], "allow");
    assert_eq!(denied_by(&decide(&mut shard, TRANSFER, r#"{"cents": 7}"#, true)), ["pol_limit"]);
    // an enum in another casing; the limit's rule does not read `crm___read`
    hand.advance_s(1);
    assert_eq!(decide(&mut shard, READ, r#"{"id": 1}"#, true)["decision"], "allow");
    respond(&mut shard, READ, r#"{"id": 1}"#, r#"{"level": "Secret", "classified": "enabled"}"#);
    hand.advance_s(1);
    assert_unread(&decide(&mut shard, SEND, "{}", true), READ, "output.level", NOT_A_CHOICE, "Secret");
    assert_eq!(denied_by(&decide(&mut shard, TRANSFER, r#"{"cents": 7}"#, true)), ["pol_limit"]);
    // a limit that is no Long: the transfer is not decided on "no limit was set"
    assert_eq!(decide(&mut shard, SET_LIMIT, r#"{"cents": 7}"#, true)["decision"], "allow");
    respond(&mut shard, SET_LIMIT, r#"{"cents": 7}"#, r#"{"limit": "seven", "fee": 0.5}"#);
    hand.advance_s(1);
    assert_unread(&decide(&mut shard, TRANSFER, r#"{"cents": 7}"#, true), SET_LIMIT, "output.limit", NOT_A_LONG, "seven");
    // ten minutes on, the level's rule no longer looks at that answer; the limit's (2h) does
    hand.advance_s(601);
    let r = decide(&mut shard, SEND, "{}", true);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    assert_unread(&decide(&mut shard, TRANSFER, r#"{"cents": 7}"#, true), SET_LIMIT, "output.limit", NOT_A_LONG, "seven");
    hand.advance_s(2 * 3600);
    assert_eq!(denied_by(&decide(&mut shard, TRANSFER, r#"{"cents": 7}"#, true)), ["pol_limit"]);
    let _ = std::fs::remove_dir_all(dir);
}

const NOT_AN_OBJECT: &str = "not an object";

/// A field declared with several types (`anyOf`, a nullable — pydantic's `Optional[bool]`)
/// is a record of `typeChoice<n>` in the schema, and a rule on its value reads
/// `….typeChoice0`. Handed over bare, the value would leave such a rule on a tool's
/// ANSWER unmatched (`"sealed": true` would let the mail out), unevaluated on an ARGUMENT,
/// and a temporal predicate on an argument unmatched as well. So the value goes under
/// the one member it belongs to and is
/// read as that member's type is read everywhere else — so every kind of rule on it
/// decides, and what does not fit is the refusal it is for any other field.
#[test]
fn a_field_declared_with_several_types_is_read_as_the_member_it_belongs_to() {
    let sealed = format!("forbid (principal, action == AgentCore::Action::\"{SEND}\", resource) when temporal {{ formerly within 1h AgentCore::Action::\"{READ}\"::response{{ output.sealed.typeChoice0: true }} }};");
    let after = |answer: &str| {
        let (mut shard, hand, dir) = open_compiled_clock(&[("pol_sealed", "active", sealed.clone())]);
        assert_eq!(decide(&mut shard, READ, r#"{"id": 1}"#, true)["decision"], "allow");
        respond(&mut shard, READ, r#"{"id": 1}"#, answer);
        hand.advance_s(1);
        let r = decide(&mut shard, SEND, "{}", true);
        let _ = std::fs::remove_dir_all(dir);
        r
    };
    // an answer the rule is about: it fires
    for answer in [r#"{"sealed": true}"#, r#"{"sealed": 1}"#, r#"{"sealed": "true"}"#] {
        let r = after(answer);
        assert_eq!((denied_by(&r), &r["errors"]), (vec!["pol_sealed"], &json!([])), "{answer}: {r}");
    }
    // one it is not about, `null` ("not provided") and no field at all
    for answer in [r#"{"sealed": false}"#, r#"{"sealed": null}"#, r#"{"rows": 1}"#] {
        let r = after(answer);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{answer}: {r}");
    }
    // one that is no Bool: the refusal of every other unread answer
    for answer in [r#"{"sealed": "enabled"}"#, r#"{"sealed": {"value": true}}"#, r#"{"sealed": [true]}"#, r#"{"sealed": {"typeChoice0": true}}"#] {
        assert_unread(&after(answer), READ, "output.sealed", NOT_A_BOOL, answer);
    }

    // an argument, a rule on its value
    let capped = format!("forbid (principal, action == AgentCore::Action::\"{PAY}\", resource) when {{ context.input has limit && context.input.limit has typeChoice0 && context.input.limit.typeChoice0 > 5 }};");
    let (mut shard, dir) = open_compiled(&[("pol_limit", "active", capped)]);
    for input in [r#"{"to": "bob", "limit": 7}"#, r#"{"to": "bob", "limit": "7"}"#, r#"{"to": "bob", "limit": 7.0}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert!(r["errors"] == json!([]) && r["decision"] == "deny" && denied_by(&r).iter().all(|id| *id == "pol_limit"), "{input}: {r}");
    }
    for input in [r#"{"to": "bob", "limit": 3}"#, r#"{"to": "bob", "limit": null}"#, r#"{"to": "bob"}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
    }
    for input in [r#"{"to": "bob", "limit": "seven"}"#, r#"{"to": "bob", "limit": 7.5}"#, r#"{"to": "bob", "limit": {"typeChoice0": 7}}"#] {
        assert_unfit(&decide(&mut shard, PAY, input, false), "input.limit", NOT_A_LONG, input);
    }
    let _ = std::fs::remove_dir_all(dir);

    // a rule that asks only whether it was given ("a limit must be named")
    let required = format!("forbid (principal, action == AgentCore::Action::\"{PAY}\", resource) unless {{ context.input has limit }};");
    let (mut shard, dir) = open_compiled(&[("pol_required", "active", required)]);
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "limit": 7}"#, false);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    for input in [r#"{"to": "bob", "limit": null}"#, r#"{"to": "bob"}"#] {
        // (a statement without a principal type is installed in both stages)
        let r = decide(&mut shard, PAY, input, false);
        assert!(r["errors"] == json!([]) && r["decision"] == "deny" && denied_by(&r).iter().all(|id| *id == "pol_required"), "{input}: {r}");
    }
    let _ = std::fs::remove_dir_all(dir);

    // a temporal predicate on the argument: the call is in history as the rule reads it
    let after_seven = format!("forbid (principal, action == AgentCore::Action::\"{SEND}\", resource) when temporal {{ formerly within 1h AgentCore::Action::\"{PAY}\"::request{{ input.limit.typeChoice0: 7 }} }};");
    let (mut shard, hand, dir) = open_compiled_clock(&[("pol_after_seven", "active", after_seven)]);
    assert_eq!(decide(&mut shard, PAY, r#"{"to": "bob", "limit": 3}"#, true)["decision"], "allow");
    hand.advance_s(1);
    assert_eq!(decide(&mut shard, SEND, "{}", true)["decision"], "allow");
    assert_eq!(decide(&mut shard, PAY, r#"{"to": "bob", "limit": "7"}"#, true)["decision"], "allow");
    hand.advance_s(1);
    let r = decide(&mut shard, SEND, "{}", true);
    assert_eq!((denied_by(&r), &r["errors"]), (vec!["pol_after_seven"], &json!([])), "{r}");
    let _ = std::fs::remove_dir_all(dir);

    // an object member: the object is that member, its fields read as declared
    let secret = format!("forbid (principal, action == AgentCore::Action::\"{PAY}\", resource) when {{ context.input has holder && context.input.holder has typeChoice0 && context.input.holder.typeChoice0 has secret && context.input.holder.typeChoice0.secret }};");
    let (mut shard, dir) = open_compiled(&[("pol_secret", "active", secret)]);
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "holder": {"secret": true}}"#, false);
    assert!(r["errors"] == json!([]) && r["decision"] == "deny" && denied_by(&r).iter().all(|id| *id == "pol_secret"), "{r}");
    for input in [r#"{"to": "bob", "holder": {"secret": false}}"#, r#"{"to": "bob", "holder": {}}"#, r#"{"to": "bob", "holder": null}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
    }
    assert_unfit(&decide(&mut shard, PAY, r#"{"to": "bob", "holder": {"secret": "enabled"}}"#, false), "input.holder.secret", NOT_A_BOOL, "enabled");
    assert_unfit(&decide(&mut shard, PAY, r#"{"to": "bob", "holder": "bob"}"#, false), "input.holder", NOT_AN_OBJECT, "bob");
    let _ = std::fs::remove_dir_all(dir);

    // no rule at all: nobody's business
    let (mut shard, _, dir) = open(with_base(caps()));
    for input in [r#"{"to": "bob", "limit": "seven"}"#, r#"{"to": "bob", "holder": 5}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
    }
    let _ = std::fs::remove_dir_all(dir);

    // an object argument given as something that is no object
    let account = forbid("pol_account", PAY, "context.input has memo && context.input.memo has account && context.input.memo.account == 13");
    let (mut shard, _, dir) = open(with_base(vec![account]));
    for input in [r#"{"to": "bob", "memo": 13}"#, r#"{"to": "bob", "memo": "{\"account\": 13}"}"#, r#"{"to": "bob", "memo": [{"account": 13}]}"#] {
        assert_unfit(&decide(&mut shard, PAY, input, false), "input.memo", NOT_AN_OBJECT, input);
    }
    let _ = std::fs::remove_dir_all(dir);
}

/// The mark is as old as the EVENT it stands for. The store stamps an event after the last
/// one when the clock is behind it; a mark stamped from the clock alone would then be
/// older than its event and stop refusing while the statement still looks at the event.
#[test]
fn an_unread_answer_is_as_old_as_its_event_when_the_clock_stepped_back() {
    let (mut shard, hand, dir) = open_compiled_clock(&[("pol_taint", "active", taint("1h"))]);
    let read = decide(&mut shard, READ, r#"{"id": 1}"#, true);
    assert_eq!(read["decision"], "allow");
    hand.advance_s(-120);
    let recorded = respond(&mut shard, READ, r#"{"id": 1}"#, r#"{"classified": "enabled"}"#);
    let event_s = recorded["ts_ns"].as_i64().unwrap() / NANOS;
    assert!(event_s >= read["ts_ns"].as_i64().unwrap() / NANOS, "the event is stamped after its request");
    // 3570 s after the event: a readable `true` there still forbids the mail
    hand.advance_s(120 + 3570);
    assert_unread(&decide(&mut shard, SEND, "{}", true), READ, "output.classified", NOT_A_BOOL, "3570 s after the event");
    let _ = std::fs::remove_dir_all(dir);
}

/// How long: through the statement's window and one second of grace, not a second less.
#[test]
fn an_unread_answer_refuses_through_the_whole_window() {
    let (mut shard, hand, dir) = open_compiled_clock(&[("pol_taint", "active", taint("10m"))]);
    assert_eq!(decide(&mut shard, READ, r#"{"id": 1}"#, true)["decision"], "allow");
    respond(&mut shard, READ, r#"{"id": 1}"#, r#"{"classified": "enabled"}"#);
    hand.advance_s(599);
    assert_unread(&decide(&mut shard, SEND, "{}", true), READ, "output.classified", NOT_A_BOOL, "599 s");
    hand.advance_s(2);
    assert_unread(&decide(&mut shard, SEND, "{}", true), READ, "output.classified", NOT_A_BOOL, "601 s");
    hand.advance_s(2);
    let r = decide(&mut shard, SEND, "{}", true);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "603 s: {r}");
    let _ = std::fs::remove_dir_all(dir);
}

/// What a statement reads of earlier answers is taken from Dogwood's rendering as well as
/// from the text it was installed as — and only the rendering shows what stands behind a
/// comment that closes a `temporal { … }` block (see
/// `a_condition_behind_a_comment_that_closes_a_temporal_block_is_read`): here the answer's
/// field, the tool that gave it, the window that looks at it, and the argument of another
/// tool's call. Installed as written, on one line.
#[test]
fn what_a_statement_reads_behind_a_comment_is_read_off_the_rendering() {
    let text = format!(
        "forbid (principal, action == AgentCore::Action::\"{SEND}\", resource) unless temporal {{ formerly within 1m AgentCore::Action::\"{SET_LIMIT}\"::request{{}} // c }} when temporal {{ formerly within 1h AgentCore::Action::\"{READ}\"::response{{ output.classified: true }} }};");
    assert!(!text.contains('\n') && !text.contains('\r'));
    let (mut shard, hand, dir) = open(with_base(vec![policy("pol_taint", "bt", "temporal", &text)]));
    assert_eq!(decide(&mut shard, READ, r#"{"id": 1}"#, true)["decision"], "allow");
    respond(&mut shard, READ, r#"{"id": 1}"#, r#"{"classified": "enabled"}"#);
    // past the one window the text as written shows (1m), inside the one it hides (1h)
    hand.advance_s(120);
    assert_unread(&decide(&mut shard, SEND, "{}", true), READ, "output.classified", NOT_A_BOOL, &text);
    let _ = std::fs::remove_dir_all(dir);

    // the argument of the call a hidden predicate names
    let text = format!(
        "forbid (principal, action == AgentCore::Action::\"{SEND}\", resource) unless temporal {{ formerly within 1m AgentCore::Action::\"{SET_LIMIT}\"::request{{}} // c }} when temporal {{ formerly within 1h AgentCore::Action::\"{PAY}\"::request{{ input.cents: 13 }} }};");
    let (mut shard, _, dir) = open(with_base(vec![policy("pol_after_13", "bt", "temporal", &text)]));
    assert_unfit(&decide(&mut shard, PAY, r#"{"to": "bob", "cents": 13.5}"#, true), "input.cents", NOT_A_LONG, &text);
    let _ = std::fs::remove_dir_all(dir);
}

/// A statement reads the answers of the tool its predicate NAMES — not of the tool it
/// decides, nor of any other tool its text mentions. An answer of the decided tool that was
/// not read in full (plain text: the marker under no name) is nobody's: the rule
/// `forbid send when … read::response{ output.classified: true }` reads `read`'s answers,
/// and `send` answering "Sent." must not refuse the next `send` for the
/// rest of the window.
#[test]
fn an_unread_answer_is_the_business_of_the_statement_that_reads_that_tools_answers() {
    const UNREAD: &str = r#"{"ok": true, "": 1.7976931348623157e308}"#;
    let limit = format!("forbid (principal, action == AgentCore::Action::\"{TRANSFER}\", resource) unless temporal {{ formerly within 2h AgentCore::Action::\"{SET_LIMIT}\"::response{{ output.limit: context.input.cents }} }};");
    let statements = [("pol_taint", "active", taint("1h")), ("pol_limit", "active", limit)];
    let (mut shard, hand, dir) = open_compiled_clock(&statements);
    // the decided tools answer text: neither statement reads THEIR answers
    for tool in [SEND, TRANSFER, PAY] {
        let input = if tool == PAY { r#"{"to": "bob"}"# } else { "{}" };
        let _ = decide(&mut shard, tool, input, true);
        respond(&mut shard, tool, input, UNREAD);
    }
    hand.advance_s(1);
    let r = decide(&mut shard, SEND, "{}", true);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    assert_eq!(denied_by(&decide(&mut shard, TRANSFER, r#"{"cents": 7}"#, true)), ["pol_limit"]);
    // the tool one statement reads answers text: that statement's calls, and only those
    assert_eq!(decide(&mut shard, READ, r#"{"id": 1}"#, true)["decision"], "allow");
    respond(&mut shard, READ, r#"{"id": 1}"#, UNREAD);
    hand.advance_s(1);
    assert_unread(&decide(&mut shard, SEND, "{}", true), READ, "output", NOT_CARRIED, "read answered text");
    assert_eq!(denied_by(&decide(&mut shard, TRANSFER, r#"{"cents": 7}"#, true)), ["pol_limit"]);
    let r = decide(&mut shard, READ, r#"{"id": 1}"#, true);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    let _ = std::fs::remove_dir_all(dir);
}

/// A LOG_ONLY rule decides nothing, and an answer only it reads refuses nothing: the
/// shadow says deny and the answer notes why it could not be asked.
#[test]
fn an_unread_answer_only_a_log_only_rule_reads_does_not_refuse_the_call() {
    let (mut shard, hand, dir) = open_compiled_clock(&[("pol_taint", "log_only", taint("1h"))]);
    assert_eq!(decide(&mut shard, READ, r#"{"id": 1}"#, true)["decision"], "allow");
    respond(&mut shard, READ, r#"{"id": 1}"#, r#"{"classified": "enabled"}"#);
    hand.advance_s(1);
    let r = decide(&mut shard, SEND, "{}", true);
    assert_eq!((&r["decision"], &r["log_only_would"]), (&json!("allow"), &json!("deny")), "{r}");
    assert_eq!(r["errors"], json!([format!("log_only: earlier {READ} output.classified: {NOT_A_BOOL}")]), "{r}");
    let _ = std::fs::remove_dir_all(dir);
}

/// An answer the interceptor had to shorten to send at all — it says so with the marker
/// under no name: which fields went is not known, so every field of that answer a rule
/// reads is one it could not read.
#[test]
fn a_shortened_answer_is_unread_in_every_field() {
    let (mut shard, hand, dir) = open_compiled_clock(&[("pol_taint", "active", taint("1h"))]);
    assert_eq!(decide(&mut shard, READ, r#"{"id": 1}"#, true)["decision"], "allow");
    let recorded = respond(&mut shard, READ, r#"{"id": 1}"#, r#"{"rows": 1, "": 1.7976931348623157e308}"#);
    assert!(recorded["event_seq"].is_number(), "{recorded}");
    hand.advance_s(1);
    assert_unread(&decide(&mut shard, SEND, "{}", true), READ, "output", NOT_CARRIED, "shortened");
    let r = decide(&mut shard, PAY, r#"{"to": "bob"}"#, true);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{r}");
    let _ = std::fs::remove_dir_all(dir);
}

/// A request names the wire level it needs. An engine that speaks less does not serve it:
/// it would take the uncarried marker for a number and drop the argument — the engine of
/// 0.1.0, which knows no `wire` field, refuses the field itself (every body is closed to
/// unknown fields; `backend/tests/policy_principal/test_interceptor_real_engine.py` runs
/// the interceptor against such an engine).
#[test]
fn a_request_that_needs_a_newer_wire_level_is_not_served() {
    let (mut shard, _, dir) = open(with_base(caps()));
    let request = |wire: Value| -> DecideRequest {
        let mut req = json!({
            "ws": "default", "session": session(), "record": false,
            "action": format!("AgentCore::Action::\"{PAY}\""), "resource": GW,
            "agent": agent(), "principal": alice(),
            "context": {"input": {"to": "bob", "cents": 1.7976931348623157e308}, "agent_id": AGENT, "channel": "chat"}
        });
        if !wire.is_null() {
            req["wire"] = wire;
        }
        serde_json::from_value(req).unwrap()
    };
    for wire in [Value::Null, json!(1), json!(lp_dogwood::wire::WIRE)] {
        let r = serde_json::to_value(shard.decide(&request(wire.clone())).unwrap()).unwrap();
        assert_unfit(&r, "input.cents", NOT_CARRIED, &wire.to_string());
    }
    let (status, e) = shard.decide(&request(json!(lp_dogwood::wire::WIRE + 1))).unwrap_err();
    assert_eq!((status, e.code), (400, "bad_request"), "{:?}", e.message);
    // an answer names no level: its body takes no such field (an event is recorded by
    // whatever engine there is)
    let answer = serde_json::from_value::<RespondRequest>(json!({
        "ws": "default", "session": session(), "action": format!("AgentCore::Action::\"{PAY}\""),
        "kind": "response", "input": {}, "output": {}, "principal": alice(), "agent": agent(),
        "resource": GW, "wire": lp_dogwood::wire::WIRE
    }));
    assert!(answer.is_err(), "the respond body is closed to `wire`");
    assert_eq!(lp_dogwood::wire::WIRE, 2, "the interceptor asks for this level by number (core.WIRE_UNCARRIED)");
    let _ = std::fs::remove_dir_all(dir);
}

/// A decimal has four fraction digits. A number with more is not rounded to them — the
/// policy would decide on another number than the tool receives — it has no decimal form.
#[test]
fn a_number_with_more_than_four_fraction_digits_is_not_rounded() {
    let (mut shard, _, dir) = open(with_base(caps()));
    for input in [r#"{"to": "bob", "amount": 1000}"#, r#"{"to": "bob", "amount": 999.9999}"#,
                  r#"{"to": "bob", "amount": 0.1}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
    }
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "amount": 1000.0001}"#, false);
    assert_eq!(denied_by(&r), ["pol_cap_amount"], "{r}");
    for input in [
        r#"{"to": "bob", "amount": 1000.00004}"#,
        r#"{"to": "bob", "amount": 0.00004}"#,
        r#"{"to": "bob", "amount": 0.30000000000000004}"#,
        r#"{"to": "bob", "amount": "1000.00004"}"#,
    ] {
        let r = decide(&mut shard, PAY, input, false);
        assert_unfit(&r, "input.amount", NOT_A_DECIMAL, input);
    }
    // where no number type is declared a float is a decimal too, and is not rounded either
    // (`free` is read here: the rule compares it as a whole)
    let (mut shard, _, dir2) = open(with_base(vec![
        forbid("pol_free", PAY, "context.input has free && context.input.free == context.input.free"),
    ]));
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "free": {"lat": 31.230416}}"#, false);
    assert_unfit(&r, "input.free", NOT_A_NUMBER, "free");
    let _ = std::fs::remove_dir_all(dir2);
    let _ = std::fs::remove_dir_all(dir);
}

/// The generator declares a string `enum` as an enum entity type, so the only rule the
/// validator accepts compares with an entity of it: the engine hands over that entity.
#[test]
fn a_rule_on_a_string_enum_matches() {
    let wire = "AgentCore::bank___pay_Input_kind::\"wire\"";
    let (mut shard, _, dir) = open(with_base(vec![
        forbid("pol_wire", PAY, &format!("context.input has kind && context.input.kind == {wire}")),
    ]));
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "kind": "wire"}"#, false);
    assert_eq!(denied_by(&r), ["pol_wire"], "{r}");
    assert_eq!(r["errors"], json!([]), "{r}");
    for input in [r#"{"to": "bob", "kind": "cash"}"#, r#"{"to": "bob"}"#, r#"{"to": "bob", "kind": null}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
    }
    for input in [r#"{"to": "bob", "kind": "WIRE"}"#, r#"{"to": "bob", "kind": "cheque"}"#,
                  r#"{"to": "bob", "kind": ["wire"]}"#, r#"{"to": "bob", "kind": 1}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_unfit(&r, "input.kind", NOT_A_CHOICE, input);
    }
    let _ = std::fs::remove_dir_all(dir);
}

/// A call that gives no argument still has an `input`: a `has` guard answers "not there"
/// instead of failing to evaluate, in both stages.
#[test]
fn a_call_without_arguments_has_an_empty_input() {
    let (mut shard, _, dir) = open(with_base(vec![
        policy("pol_agent_cap", "a", "stateless", &format!(
            "forbid (principal, action == AgentCore::Action::\"{PAY}\", resource) when {{ context.input has cents && context.input.cents > 100000 }};")),
        forbid("pol_cap_cents", PAY, "context.input has cents && context.input.cents > 100000"),
        forbid("pol_to", TRANSFER, "context.input.cents == 13"),
    ]));
    for input in ["{}", r#"{"cents": null}"#, r#"{"to": null, "amount": null}"#] {
        let r = decide(&mut shard, PAY, input, false);
        assert_eq!((&r["decision"], &r["errors"]), (&json!("allow"), &json!([])), "{input}: {r}");
        assert_eq!((&r["stage_a"], &r["stage_bt"]), (&json!("allow"), &json!("allow")), "{input}: {r}");
    }
    // what `tools/list` filtering asks: no arguments, Stage A alone
    let probe: DecideRequest = serde_json::from_value(json!({
        "ws": "default", "session": session(), "record": false,
        "action": format!("AgentCore::Action::\"{PAY}\""), "resource": GW,
        "agent": agent(), "principal": alice(),
        "context": {"input": {}, "agent_id": AGENT, "channel": "list"}
    }))
    .unwrap();
    let r = shard.authorize_stateless(&probe).unwrap();
    assert_eq!((r.stage_a, r.errors.len()), ("allow", 0), "{r:?}");
    // a rule that reads a REQUIRED argument still cannot be evaluated without it
    let r = decide(&mut shard, TRANSFER, "{}", false);
    assert_eq!(r["decision"], "deny", "{r}");
    assert_eq!(r["errors"], json!([POLICY_EVALUATION_ERROR,
        "a policy did not evaluate: the event has no attribute `cents`"]), "{r}");
    let _ = std::fs::remove_dir_all(dir);
}

/// `errors` goes to the caller and to the logs: it names fields and says why, and never
/// quotes a value of the call — Cedar's own messages do (the operands of an overflow).
#[test]
fn errors_never_quote_a_value_of_the_call() {
    let overflow = "context.input has cents && context.input.cents * 9223372036854775807 > 0";
    let (mut shard, hand, dir) = open(with_base(vec![
        forbid("pol_overflow", PAY, overflow),
        policy("pol_overflow_t", "bt", "temporal", &format!(
            "forbid (principal, action == AgentCore::Action::\"{TRANSFER}\", resource) when {{ {overflow} }} unless temporal {{ formerly within 1h AgentCore::Action::\"{SET_LIMIT}\"::request{{}} }};")),
    ]));
    let expected = json!([POLICY_EVALUATION_ERROR, "a policy did not evaluate: integer overflow"]);
    let r = decide(&mut shard, PAY, r#"{"to": "bob", "cents": 12345}"#, false);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("deny"), &expected), "{r}");
    hand.advance_s(1);
    // the recorded path (the durable store's evaluation) says the same
    let r = decide(&mut shard, TRANSFER, r#"{"cents": 12345}"#, true);
    assert_eq!((&r["decision"], &r["errors"]), (&json!("deny"), &expected), "{r}");
    let _ = std::fs::remove_dir_all(dir);
}

/// The console simulator (`launchpad-policy-engine replay`) takes the live path: the
/// capped payments in every writing of the number, as the simulator answers them.
#[test]
fn the_simulator_answers_like_the_gateway() {
    let replay = |input: &str, policies: Value| -> Value {
        let sim: lp_dogwood::simulate::SimInput = serde_json::from_value(json!({
            "tools_list": serde_json::from_str::<Value>(TOOLS).unwrap(),
            "policies": policies,
            "agent": {"entity": ROLE, "agent_id": AGENT, "method": "zip_runtime", "system": false},
            "history": [],
            "request": {"tool": PAY, "kind": "request", "principal": alice(),
                        "input": serde_json::from_str::<Value>(input).unwrap(), "at_s": 1_800_000_000},
            "ws": "pe_x"
        }))
        .unwrap();
        lp_dogwood::simulate::replay(&sim)
    };
    let set = |cap: &str| {
        json!([
            {"id": "pol_permit", "version": 1, "mode": "active", "statement": "permit(principal, action, resource);"},
            {"id": "pol_cap", "version": 1, "mode": "active", "statement": format!(
                "forbid(principal, action == AgentCore::Action::\"{PAY}\", resource) when {{ {cap} }};")}
        ])
    };
    let cents = "context.input has cents && context.input.cents > 100000";
    let amount = "context.input has amount && context.input.amount.greaterThan(decimal(\"1000.0\"))";
    for (cap, input, verdict, error) in [
        (cents, r#"{"to": "bob", "cents": 500}"#, "allow", false),
        (cents, r#"{"to": "bob", "cents": 500000}"#, "deny", false),
        (cents, r#"{"to": "bob", "cents": 500000.0}"#, "deny", false),
        (cents, r#"{"to": "bob", "cents": 500000.5}"#, "deny", true),
        (cents, r#"{"to": "bob", "cents": 9223372036854775808}"#, "deny", true),
        (amount, r#"{"to": "bob", "amount": 500}"#, "allow", false),
        (amount, r#"{"to": "bob", "amount": 5000}"#, "deny", false),
        (amount, r#"{"to": "bob", "amount": 1000000000000000.0}"#, "deny", true),
        (amount, r#"{"to": "bob", "amount": 922337203685478}"#, "deny", true),
    ] {
        let out = replay(input, set(cap));
        assert_eq!(out["ok"], true, "{input}: {out}");
        let decision = &out["decision"];
        assert_eq!(decision["decision"], verdict, "{input}: {out}");
        let errors = decision["errors"].as_array().unwrap();
        assert_eq!(errors.first().is_some_and(|e| e == POLICY_EVALUATION_ERROR), error, "{input}: {out}");
    }
}
