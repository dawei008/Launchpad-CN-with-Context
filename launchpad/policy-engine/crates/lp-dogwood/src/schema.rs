//! Action schema + event schema for one workspace's Gateway.

use std::collections::BTreeMap;

use serde_json::Value;

/// The Launchpad template stub: Global's `AgentCore` names (per-tool actions, `Gateway`,
/// `IamEntity`) plus Launchpad's principal types, in the single namespace the MCP schema
/// generator allows.
pub const TEMPLATE: &str = include_str!("../assets/launchpad-template.cedarschema");

/// Global's temporal-session semantics: history pinned to (session id, caller principal).
pub const EVENT_SCHEMA: &str = include_str!("../assets/launchpad-events.dwschema");

#[derive(Debug, thiserror::Error)]
pub enum SchemaError {
    #[error("tools/list manifest: {0}")]
    Manifest(String),
    #[error("tool names {0:?} and {1:?} collide once made identifiers")]
    Collision(String, String),
    #[error("schema generation: {0}")]
    Generate(String),
}

/// The action schema (`.cedarschema` text) for a `tools/list` manifest — one action per
/// tool, typed `context.input` / `context.output` (a JSON Schema `integer` is a `Long`, a
/// `number` a `decimal`), every action in `Action::"CallTool"`.
///
/// Gateway tool names are `<target>___<tool>` and targets may contain `-` (a target named
/// `hr-database`, say), which the generator cannot turn into type names. Each name
/// is generated under an identifier-safe alias (`-` → `_`) and the **action ids are
/// restored** to the real tool names afterwards, so policies say
/// `AgentCore::Action::"hr-database___create_payout"` exactly like Global; only the
/// generated record type names keep the alias.
pub fn action_schema(tools_list_json: &str) -> Result<String, SchemaError> {
    let (manifest, aliases) = alias_manifest(tools_list_json)?;
    let mut schema = dogwood_language::mcp_to_cedar_schema_with_template(&manifest, TEMPLATE)
        .map_err(SchemaError::Generate)?;
    let mut targets = std::collections::BTreeSet::new();
    for (alias, original) in &aliases {
        let group = original.split_once(TOOL_SEPARATOR).map(|(t, _)| t.to_string());
        let parents = match &group {
            Some(t) => {
                targets.insert(t.clone());
                format!("in [Action::\"CallTool\", Action::\"{TARGET_GROUP_PREFIX}{t}\"]")
            }
            None => "in [Action::\"CallTool\"]".to_string(),
        };
        schema = schema.replace(
            &format!("action \"{alias}\" in [Action::\"CallTool\"]"),
            &format!("action \"{original}\" {parents}"),
        );
    }
    // one group action per Gateway target: `action in AgentCore::Action::"target:<t>"`
    // keeps `<target>___*` rules expressible
    let groups: String = targets
        .iter()
        .map(|t| format!("  action \"{TARGET_GROUP_PREFIX}{t}\" in [Action::\"CallTool\"];\n"))
        .collect();
    if let Some(end) = schema.rfind('}') {
        schema.insert_str(end, &groups);
    }
    shadowed_types(&schema)?;
    Ok(schema)
}

/// The type names Cedar resolves (primitives and extension types) and the two entity types
/// the generator keeps for itself.
const BUILT_IN_TYPES: [&str; 10] =
    ["Long", "String", "Bool", "Boolean", "decimal", "datetime", "duration", "ipaddr", "Unknown", "Null"];

/// The generator names the type of a string `enum` (or an object) shared by several tools
/// after the property alone, and Cedar resolves a type name to an entity type before a
/// built-in one: a property called `Long` would make every `Long` of every tool that
/// type. Such a manifest is refused, by name.
fn shadowed_types(schema: &str) -> Result<(), SchemaError> {
    let (fragment, _warnings) =
        cedar_policy::SchemaFragment::from_cedarschema_str(schema).map_err(|e| SchemaError::Generate(e.to_string()))?;
    let json = fragment.to_json_value().map_err(|e| SchemaError::Generate(e.to_string()))?;
    let mut shadowed = std::collections::BTreeSet::new();
    for body in json.as_object().into_iter().flat_map(|namespaces| namespaces.values()) {
        for section in ["entityTypes", "commonTypes"] {
            for (name, definition) in body.get(section).and_then(Value::as_object).into_iter().flatten() {
                // `Unknown` and `Null` are the generator's own, as bare entities
                let own = section == "entityTypes"
                    && matches!(name.as_str(), "Unknown" | "Null")
                    && definition.as_object().is_some_and(serde_json::Map::is_empty);
                if BUILT_IN_TYPES.contains(&name.as_str()) && !own {
                    shadowed.insert(name.clone());
                }
            }
        }
    }
    if shadowed.is_empty() {
        return Ok(());
    }
    let names = shadowed.into_iter().collect::<Vec<_>>().join(", ");
    Err(SchemaError::Generate(format!(
        "a tool property named like a built-in type ({names}) would redefine that type for every tool: rename it"
    )))
}

/// `<target>___<tool>` — the Gateway's tool-name separator.
pub const TOOL_SEPARATOR: &str = "___";
/// Prefix of the per-target action groups.
pub const TARGET_GROUP_PREFIX: &str = "target:";

/// The Gateway's tool-name grammar: `<target>___<tool>` or a bare tool, every
/// `___`-separated segment 1-128 of `[A-Za-z0-9_-]`, never a quote, backslash or other
/// character that could escape the generated schema's string literals. The tool part may
/// itself carry `___`: an MCP-server target prefixes the remote server's own
/// `<server>___<tool>` names with its target name (`sales___sales-data___detect_anomaly`),
/// so a gateway's manifest has nested separators. The target (group) is always the FIRST segment; the action id is the full name.
/// An empty segment is refused.
pub fn valid_tool_name(name: &str) -> bool {
    let part = |p: &str| (1..=128).contains(&p.len()) && p.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-');
    name.split(TOOL_SEPARATOR).all(part)
}

/// The identifier-safe alias of a tool name.
pub fn alias(tool_name: &str) -> String {
    tool_name.replace('-', "_")
}

fn alias_manifest(tools_list_json: &str) -> Result<(String, BTreeMap<String, String>), SchemaError> {
    let mut doc: Value =
        serde_json::from_str(tools_list_json).map_err(|e| SchemaError::Manifest(e.to_string()))?;
    // accept a bare `tools/list` result, a JSON-RPC response, or a `{tools: [...]}` object
    if doc.get("result").is_none() {
        doc = serde_json::json!({ "result": doc });
    }
    let tools = doc
        .pointer_mut("/result/tools")
        .and_then(Value::as_array_mut)
        .ok_or_else(|| SchemaError::Manifest("no result.tools array".into()))?;
    let mut aliases: BTreeMap<String, String> = BTreeMap::new();
    for tool in tools.iter_mut() {
        let name = tool
            .get("name")
            .and_then(Value::as_str)
            .ok_or_else(|| SchemaError::Manifest("a tool without a name".into()))?
            .to_string();
        if !valid_tool_name(&name) {
            return Err(SchemaError::Manifest(format!(
                "tool name {:?} is outside the Gateway grammar [A-Za-z0-9_-] (segments split by ___, none empty)",
                name.chars().take(80).collect::<String>()
            )));
        }
        let safe = alias(&name);
        if let Some(previous) = aliases.get(&safe) {
            if previous != &name {
                return Err(SchemaError::Collision(previous.clone(), name));
            }
        }
        aliases.insert(safe.clone(), name);
        tool["name"] = Value::String(safe);
    }
    Ok((doc.to_string(), aliases))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn manifest(property: &str) -> String {
        let tool = |name: &str| serde_json::json!({"name": name, "description": "x", "inputSchema": {
            "type": "object", "properties": {property: {"type": "string", "enum": ["u", "v"]}}}});
        serde_json::json!({"tools": [tool("a___x"), tool("b___y"),
            {"name": "bank___pay", "description": "pay", "inputSchema": {
                "type": "object", "properties": {"cents": {"type": "integer"}, "any": {}}}}]})
        .to_string()
    }

    #[test]
    fn a_property_named_like_a_built_in_type_is_refused_by_name() {
        // two tools sharing a string enum: the generator names its entity type after the
        // property alone, and `entity Long enum […]` would retype every Long of the gateway
        for name in ["Long", "String", "Bool", "decimal", "Unknown", "Null"] {
            let Err(SchemaError::Generate(message)) = action_schema(&manifest(name)) else {
                panic!("{name}: the manifest was accepted")
            };
            assert!(message.contains(&format!("({name})")), "{name}: {message}");
        }
        // any other shared enum, and the generator's own `Unknown`, are fine; so are the
        // words of the schema syntax, which name no type
        let schema = action_schema(&manifest("kind")).unwrap();
        assert!(schema.contains("entity kind enum") && schema.contains("entity Unknown;"), "{schema}");
        for name in ["Set", "Record", "Entity", "Extension"] {
            action_schema(&manifest(name)).unwrap_or_else(|e| panic!("{name}: {e}"));
        }
        // a shared object takes the bare name too
        let shared = |name: &str| serde_json::json!({"name": name, "description": "x", "inputSchema": {
            "type": "object", "properties": {"Long": {"type": "object", "properties": {"n": {"type": "integer"}}}}}});
        let tools = serde_json::json!({"tools": [shared("a___x"), shared("b___y")]}).to_string();
        assert!(matches!(action_schema(&tools), Err(SchemaError::Generate(m)) if m.contains("(Long)")));
        // a property of ONE tool is named after the tool: nothing is shadowed
        let single = serde_json::json!({"tools": [{"name": "a___x", "description": "x", "inputSchema": {
            "type": "object", "properties": {
                "Long": {"type": "string", "enum": ["u", "v"]}, "String": {"type": "integer"}}}}]});
        let schema = action_schema(&single.to_string()).unwrap();
        assert!(schema.contains("entity a___x_Input_Long enum"), "{schema}");
    }
}
